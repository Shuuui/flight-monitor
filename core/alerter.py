"""低价提醒 + 微信推送（跨平台同航班去重 + 价格/时长筛选 + 去抖）

处理流程：
    原始报价
      → 1. 按"航班号 + 起飞时刻"跨平台归并，同一班次只保留最低价
           （价格相同时按 PLATFORM_PRIORITY 决定归属，飞猪优先级最高）
      → 2. 按价格上限、总行程时长上限筛选
      → 3. 按航线/日期去抖，决定是否真的推送
"""
import logging
from typing import Iterable, List, Optional

from .models import FlightPrice, Route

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


def dedupe_cross_platform(prices: Iterable[FlightPrice]) -> List[FlightPrice]:
    """同一航班在多个平台出现时只保留最低价，价格相同则飞猪优先。

    归并键见 FlightPrice.flight_key（航班号 + 起飞时刻）;
    平台没给航班号的报价无法判断是否同一班次，各自保留。
    """
    best: dict = {}
    free: List[FlightPrice] = []
    for p in prices:
        key = p.flight_key
        if not key:
            free.append(p)
            continue
        cur = best.get(key)
        if cur is None:
            best[key] = p
            continue
        if p.price < cur.price:
            best[key] = p
        elif p.price == cur.price and _platform_rank(p.platform) < _platform_rank(cur.platform):
            best[key] = p
    return list(best.values()) + free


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

    # ---------- 主入口 ----------
    def check_and_alert(self, route: Route, prices: List[FlightPrice]):
        if not prices:
            return
        # 同一航班跨平台只留最低价
        merged = dedupe_cross_platform(prices)
        saved = len(prices) - len(merged)
        if saved > 0:
            self.logger.info("[去重] %s->%s 跨平台合并掉 %d 条重复航班报价",
                             route.from_name, route.to_name, saved)

        self._compare_platforms(route, prices)
        self._compare_dates(route, merged)

        max_price = route.alert_threshold or self.max_price
        passed = self._filter(route, merged, max_price)
        if not passed:
            self.logger.info("[筛选] %s->%s 没有航班同时满足价格/时长条件",
                             route.from_name, route.to_name)
            return
        self._push_if_worthy(route, passed, max_price)

    # ---------- 筛选 ----------
    def _filter(self, route: Route, prices: List[FlightPrice],
                max_price: float) -> List[FlightPrice]:
        # 单条航线可以覆盖全局时长上限
        max_dur = route.max_duration_minutes or self.max_duration_minutes
        out: List[FlightPrice] = []
        for p in prices:
            if max_price and p.price >= max_price:
                continue
            if max_dur:
                if p.duration_minutes <= 0:
                    continue  # 时长未知，无法确认是否达标，不推
                if p.duration_minutes >= max_dur:
                    continue
            if self.max_stops >= 0 and p.stops > self.max_stops:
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

    # ---------- 去抖 + 推送 ----------
    def _push_if_worthy(self, route: Route, passed: List[FlightPrice],
                        max_price: float):
        # 去抖状态按航线+日期记录"上次推送时的最低价"
        best_by_date = {}
        for p in passed:
            cur = best_by_date.get(p.depart_date)
            if cur is None or p.price < cur.price:
                best_by_date[p.depart_date] = p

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
                "推送" if should_push else f"跳过({reason})",
            )

            if should_push and self.notifier:
                ok = self._push(route, date, flights, bp, last, max_price)
                if ok and self.storage:
                    self.storage.set_alert_state(route_key, bp.price)

    def _should_push(self, cur: float, last: Optional[float]):
        if last is None:
            return True, "首次"
        diff = cur - last
        if diff <= -self.push_drop_min:
            return True, f"降¥{-diff:.0f}"
        if diff >= self.push_rise_min:
            return True, f"涨¥{diff:.0f}"
        return False, f"波动¥{diff:+.0f}(<阈值)"

    # ---------- 消息体 ----------
    def _push(self, route: Route, date: str, flights: List[FlightPrice],
              best: FlightPrice, last: Optional[float], max_price: float) -> bool:
        emoji = "✈️"
        diff_txt = ""
        if last is not None:
            diff = best.price - last
            if diff <= 0:
                emoji = "📉"
                diff_txt = f"（较上次降 ¥{-diff:.0f}）"
            else:
                emoji = "📈"
                diff_txt = f"（较上次涨 ¥{diff:.0f}）"

        title = (f"{emoji} {route.from_name}→{route.to_name} {date} "
                 f"¥{best.price:.0f} 起 · {len(flights)} 个航班达标{diff_txt}")

        conds = [f"价格 < ¥{max_price:.0f}" if max_price else "价格不限"]
        max_dur = route.max_duration_minutes or self.max_duration_minutes
        if max_dur:
            conds.append(f"总时长 < {self._fmt_duration(max_dur)}")
        if self.max_stops >= 0:
            conds.append("直飞" if self.max_stops == 0 else f"经停 ≤ {self.max_stops} 次")

        desp = (
            f"## 机票低价提醒\n\n"
            f"- **航线**：{route.from_name}（{route.from_code}） → "
            f"{route.to_name}（{route.to_code}）\n"
            f"- **日期**：{date}\n"
            f"- **筛选条件**：{'；'.join(conds)}\n"
            f"- **达标航班**：{len(flights)} 个\n"
        )
        if last is not None:
            desp += f"- **上次推送价**：¥{last:.0f}\n"
        desp += "\n"

        for i, p in enumerate(flights, 1):
            parts = [f"¥{p.price:.0f}"]
            if p.airline or p.flight_no:
                parts.append(f"{p.airline}{p.flight_no}".strip())
            if p.depart_time and p.arrive_time:
                parts.append(f"{p.depart_time}→{p.arrive_time}")
            if p.duration_minutes:
                parts.append(self._fmt_duration(p.duration_minutes))
            parts.append("直飞" if p.stops == 0 else f"经停{p.stops}次")
            parts.append(PLATFORM_NAMES.get(p.platform, p.platform))
            desp += f"{i}. " + " · ".join(parts) + "\n"

        view_url = self._build_view_url(route, date, best.platform)
        desp += f"\n[👉 在 {PLATFORM_NAMES.get(best.platform, best.platform)} 查看详情]({view_url})\n"
        return self.notifier.send(title, desp)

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
            return (
                "https://touch.qunar.com/ncs/page/flightlist"
                f"?depCity={route.from_name}&arrCity={route.to_name}"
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
