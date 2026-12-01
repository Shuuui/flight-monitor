"""低价提醒 + 微信推送（跨平台同航班去重 + 价格/时长筛选 + 去抖）

处理流程：
    原始报价
      → 1. 按"航班号 + 起飞时刻"跨平台归并，同一班次只保留最低价
           （价格相同时按 PLATFORM_PRIORITY 决定归属，飞猪优先级最高）
      → 2. 按价格上限、总行程时长上限筛选
      → 3. 按航线/日期去抖，决定是否真的推送
"""
import logging
import urllib.parse
from dataclasses import dataclass, replace
from typing import Iterable, List, Optional, Tuple

from .models import FlightPrice, Route


@dataclass
class AlertItem:
    """单条待推送的「航线 + 日期」达标汇总项。"""
    route: Route
    date: str
    route_key: str
    flights: List[FlightPrice]
    best: FlightPrice
    last: Optional[float]
    max_price: float

# 同价时的平台优先顺序（越靠前越优先）
PLATFORM_PRIORITY = ("fliggy", "tongcheng", "qunar", "ctrip", "tuniu")

PLATFORM_NAMES = {
    "fliggy": "飞猪",
    "qunar": "去哪儿",
    "tongcheng": "同程",
    "ctrip": "携程",
    "tuniu": "途牛",
}


def _platform_rank(platform: str) -> int:
    try:
        return PLATFORM_PRIORITY.index(platform)
    except ValueError:
        return len(PLATFORM_PRIORITY)


def _enrich_from_cluster(winner: FlightPrice, cluster: List[FlightPrice]) -> FlightPrice:
    """若最低价胜出记录缺少时长/航司/起降时刻等元数据，从同簇其他平台补全。

    防止某平台报价低但没给 duration_minutes，把同班次有完整时长的报价合并掉后，
    自己又因为 duration_minutes=0 被时长过滤器整条误杀。
    """
    if len(cluster) <= 1:
        return winner

    donors = sorted(
        (p for p in cluster if p is not winner),
        key=lambda p: (p.price, _platform_rank(p.platform)),
    )
    updates = {}
    if not winner.duration_minutes:
        for d in donors:
            if d.duration_minutes:
                updates["duration_minutes"] = d.duration_minutes
                if not winner.stops and d.stops:
                    updates["stops"] = d.stops
                break
    if not winner.airline:
        for d in donors:
            if d.airline:
                updates["airline"] = d.airline
                break
    if not winner.depart_time:
        for d in donors:
            if d.depart_time:
                updates["depart_time"] = d.depart_time
                break
    if not winner.arrive_time:
        for d in donors:
            if d.arrive_time:
                updates["arrive_time"] = d.arrive_time
                break
    return replace(winner, **updates) if updates else winner


def dedupe_cross_platform(prices: Iterable[FlightPrice]) -> List[FlightPrice]:
    """同一航班在多个平台出现时只保留最低价，价格相同则飞猪优先。

    归并键见 FlightPrice.flight_key（出发日期 + 航班号 + 起飞时刻）；
    平台没给航班号的报价无法判断是否同一班次，各自保留。

    例外：同一个「出发日期 + 航班号 + 起飞时刻」下如果出现时长明显不同的几条，
    说明它们其实是不同行程（例如中转衔接到了第二天的航班），
    这时按「时长分组」各自归并，避免把便宜的错行程当成同班次、
    反而把真正达标的那条挤掉。
    """
    # 先按 flight_key 分组，再在组内按时长聚簇
    groups: dict = {}
    free: List[FlightPrice] = []
    for p in prices:
        key = p.flight_key
        if not key:
            free.append(p)
            continue
        groups.setdefault(key, []).append(p)

    best: List[FlightPrice] = []
    for key, lst in groups.items():
        for cluster in _split_by_duration(lst):
            winner = cluster[0]
            for p in cluster[1:]:
                if p.price < winner.price:
                    winner = p
                elif p.price == winner.price and _platform_rank(p.platform) < _platform_rank(winner.platform):
                    winner = p
            best.append(_enrich_from_cluster(winner, cluster))
    return best + free


# 时长差在这个范围内视为同一行程（各平台四舍五入/取整会差几分钟）
_DURATION_TOLERANCE = 15


def _split_by_duration(prices: List[FlightPrice]) -> List[List[FlightPrice]]:
    """把一个航班号下的报价按时长聚成若干"行程"。

    时长未知（0）的报价和谁都可能是同一行程，单独成簇后由价格决定；
    时长已知的按时长差聚类，超过容差就认为是不同行程。
    """
    known = [p for p in prices if p.duration_minutes]
    unknown = [p for p in prices if not p.duration_minutes]
    if not known:
        return [prices] if prices else []

    known.sort(key=lambda p: p.duration_minutes)
    clusters: List[List[FlightPrice]] = []
    for p in known:
        if clusters and p.duration_minutes - clusters[-1][-1].duration_minutes <= _DURATION_TOLERANCE:
            clusters[-1].append(p)
        else:
            clusters.append([p])
    if unknown:
        # 时长未知的并入最小那簇，交给价格决定胜者
        clusters[0].extend(unknown)
    return clusters


class Alerter:
    def __init__(self, logger: logging.Logger, notifier=None, storage=None,
                 push_drop_min: float = 30, push_rise_min: float = 50,
                 max_price: float = 0, max_duration_minutes: int = 0,
                 max_stops: int = -1):
        """
        notifier:             推送器（None 表示不推送）
        storage:              用于读写 alert_state（去抖）
        push_drop_min:        触发"再次推送"的最小降幅(¥)
        push_rise_min:        触发"再次推送"的最小涨幅(¥)
        max_price:            只推送价格低于此值的航班（元，0 表示不限）
        max_duration_minutes: 只推送总行程时间低于此值的航班（分钟，0 表示不限）
        max_stops:            只推送经停/中转次数不超过此值的航班（-1 表示不限）
        """
        self.logger = logger
        self.notifier = notifier
        self.storage = storage
        self.push_drop_min = push_drop_min
        self.push_rise_min = push_rise_min
        self.max_price = max_price
        self.max_duration_minutes = max_duration_minutes
        self.max_stops = max_stops

    def _effective_max_price(self, route: Route) -> float:
        if route.alert_threshold is not None:
            return float(route.alert_threshold)
        return self.max_price

    def _effective_max_duration(self, route: Route) -> int:
        if route.max_duration_minutes is not None:
            return int(route.max_duration_minutes)
        return self.max_duration_minutes

    def _effective_max_stops(self, route: Route) -> int:
        if route.max_stops is not None:
            return int(route.max_stops)
        return self.max_stops

    # ---------- 主入口 ----------
    def check_and_alert(self, route: Route, prices: List[FlightPrice]) -> bool:
        """单航线入口：仍按单轮合并汇总逻辑一次推送。"""
        return self.check_round([(route, prices)])

    def check_round(self, route_prices: List[Tuple[Route, List[FlightPrice]]]) -> bool:
        """整轮抓取汇总入口：收集所有航线、所有日期的达标项，合并成 1 条推送发出。"""
        pending: List[AlertItem] = []
        for route, prices in route_prices:
            pending.extend(self.evaluate_route(route, prices))
        if not pending:
            return False
        return self.push_round(pending)

    def evaluate_route(self, route: Route, prices: List[FlightPrice]) -> List[AlertItem]:
        """对单条航线执行去重、对比日志、条件筛选与去抖，返回需要纳入本轮汇总推送的条目。"""
        if not prices:
            return []
        # 同一航班跨平台只留最低价
        merged = dedupe_cross_platform(prices)
        saved = len(prices) - len(merged)
        if saved > 0:
            self.logger.info("[去重] %s->%s 跨平台合并掉 %d 条重复航班报价",
                             route.from_name, route.to_name, saved)

        self._compare_platforms(route, prices)
        self._compare_dates(route, merged)

        max_price = self._effective_max_price(route)
        passed = self._filter(route, merged, max_price)
        if not passed:
            self.logger.info("[筛选] %s->%s 没有航班同时满足价格/时长条件",
                             route.from_name, route.to_name)
            return []
        return self._collect_worthy(route, passed, max_price)

    # ---------- 筛选 ----------
    def _filter(self, route: Route, prices: List[FlightPrice],
                max_price: float) -> List[FlightPrice]:
        # 单条航线可以覆盖全局时长/经停上限（0 或 -1 表示明确不限）
        max_dur = self._effective_max_duration(route)
        max_stops = self._effective_max_stops(route)
        out: List[FlightPrice] = []
        for p in prices:
            if max_price and p.price >= max_price:
                continue
            if max_dur:
                if p.duration_minutes <= 0:
                    continue  # 时长未知，无法确认是否达标，不推
                if p.duration_minutes >= max_dur:
                    continue
            if max_stops >= 0 and p.stops > max_stops:
                continue
            out.append(p)
        out.sort(key=lambda x: (x.price, _platform_rank(x.platform)))
        return out

    # ---------- 控制台对比 ----------
    def _compare_platforms(self, route: Route, prices: List[FlightPrice]):
        by_date = {}
        for p in prices:
            by_date.setdefault(p.depart_date, []).append(p)
        for date, lst in sorted(by_date.items()):
            lst = sorted(lst, key=lambda x: x.price)
            per_platform = {}
            for p in lst:
                cur = per_platform.get(p.platform)
                if cur is None or p.price < cur:
                    per_platform[p.platform] = p.price
            line = " | ".join(f"{k}: ¥{v:.0f}" for k, v in per_platform.items())
            best = lst[0]
            self.logger.info(
                "[对比] %s->%s %s 最低=%s ¥%.0f  (%s)",
                route.from_name, route.to_name, date,
                best.platform, best.price, line,
            )

    def _compare_dates(self, route: Route, prices: List[FlightPrice]):
        if len(route.dates) <= 1:
            return
        best_by_date = {}
        for p in prices:
            cur = best_by_date.get(p.depart_date)
            if cur is None or p.price < cur.price:
                best_by_date[p.depart_date] = p
        ordered = sorted(best_by_date.items(), key=lambda kv: kv[1].price)
        if not ordered:
            return
        cheapest_date, cheapest_p = ordered[0]
        self.logger.info(
            "[多日期] %s->%s 最便宜日期=%s ¥%.0f (%s)",
            route.from_name, route.to_name, cheapest_date,
            cheapest_p.price, cheapest_p.platform,
        )

    # ---------- 去抖 + 单轮汇总推送 ----------
    def _collect_worthy(self, route: Route, passed: List[FlightPrice],
                        max_price: float) -> List[AlertItem]:
        # 去抖状态按航线+日期记录"上次推送时的最低价"
        best_by_date = {}
        for p in passed:
            cur = best_by_date.get(p.depart_date)
            if cur is None or p.price < cur.price:
                best_by_date[p.depart_date] = p

        items: List[AlertItem] = []
        for date, bp in sorted(best_by_date.items()):
            route_key = f"{route.from_code}-{route.to_code}-{date}"
            flights = [p for p in passed if p.depart_date == date]

            last = self.storage.get_alert_state(route_key) if self.storage else None
            should_push, reason = self._should_push(bp.price, last)

            self.logger.warning(
                "[低价] %s->%s %s 共 %d 个航班达标，最低 ¥%.0f (上限¥%.0f, 上次推送¥%s) -> %s",
                route.from_name, route.to_name, date, len(flights),
                bp.price, max_price,
                f"{last:.0f}" if last else "-",
                "纳入汇总推送" if should_push else f"跳过({reason})",
            )

            if should_push:
                items.append(AlertItem(
                    route=route,
                    date=date,
                    route_key=route_key,
                    flights=flights,
                    best=bp,
                    last=last,
                    max_price=max_price,
                ))
        return items

    def push_round(self, items: List[AlertItem]) -> bool:
        """将本轮所有达标项合并为 1 条推送，成功后统一更新各条目的去抖状态。"""
        if not items or not self.notifier:
            return False
        title, desp = self._build_summary_message(items)
        ok = self.notifier.send(title, desp)
        if ok and self.storage:
            for item in items:
                self.storage.set_alert_state(item.route_key, item.best.price)
        return ok

    def _should_push(self, cur: float, last: Optional[float]):
        if last is None:
            return True, "首次"
        diff = cur - last
        if diff == 0 and self.push_drop_min <= 0:
            return True, "持平"
        if diff <= -self.push_drop_min:
            return True, f"降¥{-diff:.0f}"
        if diff >= self.push_rise_min:
            return True, f"涨¥{diff:.0f}"
        return False, f"波动¥{diff:+.0f}(<阈值)"

    # ---------- 消息体 ----------
    @staticmethod
    def _diff_badge(cur: float, last: Optional[float]) -> Tuple[str, str]:
        if last is None:
            return "✈️", ""
        diff = cur - last
        if diff < 0:
            return "📉", f"（较上次降 ¥{-diff:.0f}）"
        if diff > 0:
            return "📈", f"（较上次涨 ¥{diff:.0f}）"
        return "✈️", "（与上次持平）"

    def _format_item_section(self, item: AlertItem, heading: Optional[str] = None) -> str:
        route = item.route
        conds = [f"价格 < ¥{item.max_price:.0f}" if item.max_price else "价格不限"]
        max_dur = self._effective_max_duration(route)
        max_stops = self._effective_max_stops(route)
        if max_dur:
            conds.append(f"总时长 < {self._fmt_duration(max_dur)}")
        if max_stops >= 0:
            conds.append("直飞" if max_stops == 0 else f"经停 ≤ {max_stops} 次")

        lines = []
        if heading:
            lines.append(heading)
            lines.append("")
        lines.append(
            f"- **航线**：{route.from_name}（{route.from_code}） → "
            f"{route.to_name}（{route.to_code}）"
        )
        lines.append(f"- **日期**：{item.date}")
        lines.append(f"- **筛选条件**：{'；'.join(conds)}")
        lines.append(f"- **达标航班**：{len(item.flights)} 个")
        if item.last is not None:
            _, diff_txt = self._diff_badge(item.best.price, item.last)
            lines.append(f"- **上次推送价**：¥{item.last:.0f}{diff_txt}")
        lines.append("")

        for i, p in enumerate(item.flights, 1):
            parts = [f"¥{p.price:.0f}"]
            if p.airline or p.flight_no:
                parts.append(f"{p.airline}{p.flight_no}".strip())
            if p.depart_time and p.arrive_time:
                parts.append(f"{p.depart_time}→{p.arrive_time}{self._day_suffix(p)}")
            if p.duration_minutes:
                parts.append(self._fmt_duration(p.duration_minutes))
            parts.append("直飞" if p.stops == 0 else f"经停{p.stops}次")
            parts.append(PLATFORM_NAMES.get(p.platform, p.platform))
            lines.append(f"{i}. " + " · ".join(parts))

        view_url = self._build_view_url(route, item.date, item.best.platform)
        plat_name = PLATFORM_NAMES.get(item.best.platform, item.best.platform)
        lines.append(f"\n[👉 在 {plat_name} 查看详情]({view_url})")
        return "\n".join(lines) + "\n"

    def _build_summary_message(self, items: List[AlertItem]) -> Tuple[str, str]:
        if len(items) == 1:
            it = items[0]
            emoji, diff_txt = self._diff_badge(it.best.price, it.last)
            title = (
                f"{emoji} {it.route.from_name}→{it.route.to_name} {it.date} "
                f"¥{it.best.price:.0f} 起 · {len(it.flights)} 班{diff_txt}"
            )
            desp = "## 机票低价提醒\n\n" + self._format_item_section(it)
            return title, desp

        # 多条航线/日期合并为一条汇总消息
        min_price = min(it.best.price for it in items)
        total_flights = sum(len(it.flights) for it in items)
        diffs = [it.best.price - it.last for it in items if it.last is not None]
        if any(d < 0 for d in diffs):
            emoji = "📉"
        elif diffs and all(d > 0 for d in diffs):
            emoji = "📈"
        else:
            emoji = "✈️"

        unique_routes = {(it.route.from_code, it.route.to_code) for it in items}
        if len(unique_routes) == 1:
            r0 = items[0].route
            title = (
                f"{emoji} {r0.from_name}→{r0.to_name} {len(items)}天达标 · "
                f"最低 ¥{min_price:.0f} 起"
            )
        else:
            title = (
                f"{emoji} 机票低价汇总 · {len(items)}项达标 · "
                f"最低 ¥{min_price:.0f} 起（共{total_flights}班）"
            )

        overview = ["## 机票低价汇总提醒\n"]
        for it in items:
            _, diff_txt = self._diff_badge(it.best.price, it.last)
            overview.append(
                f"- **{it.route.from_name}→{it.route.to_name} {it.date}**："
                f"最低 ¥{it.best.price:.0f}（{len(it.flights)} 班达标）{diff_txt}"
            )

        sections = []
        for idx, it in enumerate(items, 1):
            heading = f"### {idx}. {it.route.from_name}→{it.route.to_name} · {it.date}"
            sections.append(self._format_item_section(it, heading=heading))

        desp = "\n".join(overview) + "\n\n---\n\n" + "\n---\n\n".join(sections)
        return title, desp

    @staticmethod
    def _day_suffix(p) -> str:
        """起飞到到达跨天时补 +1/+2，避免 21:15→09:25 看着像只有几小时。"""
        try:
            dh, dm = (int(x) for x in p.depart_time.split(":"))
            ah, am = (int(x) for x in p.arrive_time.split(":"))
        except Exception:
            return ""
        dep_min = dh * 60 + dm
        arr_min = ah * 60 + am
        # 时长已知就按「起飞时刻 + 时长」算出真实天数，否则按到达不晚于起飞推断跨天
        if p.duration_minutes:
            days = (dep_min + p.duration_minutes) // (24 * 60)
        else:
            days = 1 if arr_min <= dep_min else 0
        return f"+{days}天" if days else ""

    @staticmethod
    def _fmt_duration(minutes: int) -> str:
        if not minutes:
            return "-"
        h, m = divmod(int(minutes), 60)
        if h and m:
            return f"{h}小时{m}分"
        if h:
            return f"{h}小时"
        return f"{m}分"

    def _build_view_url(self, route: Route, date: str, platform: str) -> str:
        if platform == "ctrip":
            return (
                "https://m.ctrip.com/html5/flight/taro/first?from=inner"
                "&tripType=ONE_WAY"
                f"&dcity={route.from_code}&acity={route.to_code}&ddate={date}"
            )
        if platform == "tongcheng":
            return (
                "https://m.ly.com/ft/touch/book1"
                f"?date={date}&an=1&cn=0&baby=0"
                f"&fromcitycode={route.from_code}&fromCode={route.from_code}"
                f"&tocitycode={route.to_code}&toCode={route.to_code}"
                "&cabin=0&platcode=518&frompage=HOME"
            )
        if platform == "qunar":
            dep = urllib.parse.quote(route.from_name or route.from_code)
            arr = urllib.parse.quote(route.to_name or route.to_code)
            return (
                "https://touch.qunar.com/ncs/page/flightlist"
                f"?depCity={dep}&arrCity={arr}"
                f"&goDate={date}&from=touch_index_search"
                "&child=0&baby=0&cabinType=0"
            )
        if platform == "tuniu":
            return (
                "https://m.tuniu.com/flight/domestic/new/"
                f"{route.from_code}_{route.to_code}_OW_1_0_0"
                f"?deptDate={date}&isGo=0"
            )
        # fliggy 默认走飞猪 H5（新版入口 rx-traffic-search，旧 rx-flight-eco 已下线）
        return (
            "https://market.m.taobao.com/app/trip/rx-traffic-search/pages/index"
            f"?biz=flight&depCityCode={route.from_code}&arrCityCode={route.to_code}"
            f"&leaveDate={date}&adultPassengerNum=1&searchType=1"
        )
