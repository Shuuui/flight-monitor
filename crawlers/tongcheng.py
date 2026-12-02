"""同程旅行机票：m.ly.com H5 + 手机UA + XHR 拦截

同程旅行（17u / ly.com）与智行同源，价格与携程/飞猪存在差异。
H5 入口为 m.ly.com 机票预订页 book1，列表通过 XHR 异步加载。

首跑请保持 debug=true，解析不到价格会把所有捕获的 XHR dump 到
debug/tongcheng_xhr_<date>.txt，据此再精确化字段解析。
"""
import os
import json
import urllib.parse
from typing import List

from core.cities import CITY_NAMES, resolve_city_name
from core.models import FlightPrice, parse_duration, resolve_duration
from .base import BaseCrawler


class TongchengCrawler(BaseCrawler):
    name = "tongcheng"
    use_mobile = True

    # 同程旅行 H5 机票单程预订页（用户提供的真实入口）
    URL_TPL = (
        "https://m.ly.com/ft/touch/book1"
        "?date={date}&childticket=0,0&an=1&cn=0&baby=0"
        "&fromCity={from_name}&toCity={to_name}"
        "&fromcitycode={from_city}&fromCode={from_city}"
        "&tocitycode={to_city}&toCode={to_city}"
        "&acn={to_name}&dcn={from_name}"
        "&refId=&cabin=0&platcode=518&direct=0&thirdMemberId="
        "&fPassType=&nametype=0,0&frompage=HOME&outrefid="
    )

    # 同程机票真实列表接口（book1/flights）。connection/flights 是中转，单列即可
    XHR_KEYS = [
        "flightbffv2/book1/flights",
    ]

    CITY_NAME = CITY_NAMES

    def login_url(self) -> str:
        return "https://m.ly.com/member/login.html"

    def fetch(self, from_city: str, to_city: str, dates: List[str],
              from_name: str = "", to_name: str = "") -> List[FlightPrice]:
        results: List[FlightPrice] = []
        fc, tc = from_city.upper(), to_city.upper()
        dep_name = resolve_city_name(fc, from_name)
        arr_name = resolve_city_name(tc, to_name)
        with self.browser() as ctx:
            page = self.new_page(ctx)
            for idx, date in enumerate(dates):
                if self.is_blocked():
                    self.logger.warning("[tongcheng] 本轮已被风控，跳过剩余日期")
                    break
                url = self.URL_TPL.format(
                    from_city=fc,
                    to_city=tc,
                    from_name=urllib.parse.quote(dep_name),
                    to_name=urllib.parse.quote(arr_name),
                    date=date,
                )
                self.logger.info("[tongcheng] GET %s", url)
                try:
                    with self.xhr_collector(page, self.XHR_KEYS) as captured:
                        page.goto(url, wait_until="domcontentloaded")
                        self.wait_for_xhr(page, captured)

                    flights = self._extract_flights(captured)
                    self._dump_xhr(captured, f"tongcheng_xhr_{date}")
                    if flights:
                        for f in flights:
                            results.append(FlightPrice(
                                platform=self.name,
                                from_city=from_city, to_city=to_city,
                                depart_date=date, price=f["price"],
                                airline=f.get("airline") or "",
                                flight_no=f.get("flight_no") or "",
                                depart_time=f.get("depart_time") or "",
                                arrive_time=f.get("arrive_time") or "",
                                duration_minutes=f.get("duration_minutes") or 0,
                                stops=f.get("stops") or 0,
                            ))
                        self.logger.info("[tongcheng] %s 共 %d 个航班，最低 ¥%.0f",
                                         date, len(flights),
                                         min(f["price"] for f in flights))
                    else:
                        # 拿不到逐航班数据时退回只取最低价
                        prices: list = []
                        for item in captured:
                            prices.extend(self._extract_prices(item.get("text", "")))
                        prices = [p for p in prices if 100 <= p <= 50000]
                        if prices:
                            results.append(FlightPrice(
                                platform=self.name,
                                from_city=from_city, to_city=to_city,
                                depart_date=date, price=float(min(prices)),
                            ))
                            self.logger.info("[tongcheng] %s 最低价 ¥%.0f (仅总价)",
                                             date, min(prices))
                        else:
                            self.logger.warning("[tongcheng] %s 未解析到价格", date)
                            self._debug_snapshot(page, f"nopx_{date}")
                            if self.looks_like_challenge(page):
                                self.mark_blocked("页面出现人机验证/风控拦截（出口 IP 可能被限）")
                except Exception as e:
                    self.logger.exception("[tongcheng] %s 抓取异常: %s", date, e)
                if idx + 1 < len(dates):
                    self._sleep()
        return results

    @classmethod
    def _extract_flights(cls, captured: list) -> list:
        """解析 book1/flights，逐航班返回 {price, flight_no, depart_time, ...}。

        只采纳有余票（brs[].al != 0）的报价，避免无票占位价。
        """
        out: list = []
        for item in captured:
            obj = cls._load_json(item.get("text", ""))
            if not isinstance(obj, dict):
                continue
            data = obj.get("data")
            if not isinstance(data, dict):
                continue
            fl = data.get("fl")
            if not isinstance(fl, list):
                continue
            for flt in fl:
                if not isinstance(flt, dict):
                    continue
                dept = (flt.get("dst") or "").strip()
                arr = (flt.get("ast") or "").strip()
                dur = resolve_duration(dept, arr, parse_duration(flt.get("td")))
                no = (flt.get("fn") or "").strip()
                airline = (flt.get("asn") or "").strip()
                # 经停/中转：同程在本条记录上给 stopInfo / transferCity 时才算出经停，
                # 纯直飞（即使跨天）不应误判。
                stops = 0
                if str(flt.get("transferCity") or "").strip():
                    stops = 1
                elif isinstance(flt.get("stopInfo"), dict) and flt["stopInfo"]:
                    stops = 1
                elif isinstance(flt.get("transInfo"), dict):
                    tinfo = flt.get("transInfo") or {}
                    if str(tinfo.get("transCity") or "").strip():
                        stops = 1
                cheapest = None
                for policy in flt.get("lps") or []:
                    if not isinstance(policy, dict):
                        continue
                    if not cls._has_ticket(policy.get("brs")):
                        continue
                    try:
                        v = int(float(policy.get("atp")))
                    except Exception:
                        continue
                    if not (100 <= v <= 50000):
                        continue
                    if cheapest is None or v < cheapest:
                        cheapest = v
                if cheapest is None:
                    continue
                out.append({
                    "price": float(cheapest),
                    "airline": airline,
                    "flight_no": no,
                    "depart_time": dept,
                    "arrive_time": arr,
                    "duration_minutes": dur,
                    "stops": stops,
                })
        # 同航班号同起飞时刻只留最便宜的一条
        best: dict = {}
        for f in out:
            key = (f["flight_no"], f["depart_time"])
            cur = best.get(key)
            if cur is None or f["price"] < cur["price"]:
                best[key] = f
        return list(best.values())

    @staticmethod
    def _load_json(text: str):
        if not text:
            return None
        try:
            return json.loads(text)
        except Exception:
            pass
        # 响应里偶尔带 JSONP 包裹或前后杂字，退一步从第一个 { 开始解析
        i = text.find("{")
        if i < 0:
            return None
        try:
            obj, _ = json.JSONDecoder().raw_decode(text[i:])
            return obj
        except Exception:
            return None

    @staticmethod
    def _extract_prices(text: str) -> list:
        """解析同程 book1/flights 接口 JSON。

        权威最低价为 data.lp（当前查询日期最低价）。
        同时遍历 data.fl[] 取每个航班的 atp（含税总价）做交叉校验，
        但只采纳"有票"航班：lps[].brs[].al（余票数）> 0。
        注意：data.pc[] 是价格日历，含其它日期价格，必须排除。
        """
        if not text:
            return []
        try:
            obj = json.loads(text)
        except Exception:
            return []

        data = obj.get("data")
        if not isinstance(data, dict):
            return []

        prices: list = []

        # 1) 权威字段：当前查询日期最低价
        lp = data.get("lp")
        try:
            lpv = int(float(lp))
            if 100 <= lpv <= 50000:
                prices.append(lpv)
        except Exception:
            pass

        # 2) 航班列表交叉校验：仅取有余票航班的最低价
        fl = data.get("fl")
        if isinstance(fl, list):
            for flt in fl:
                if not isinstance(flt, dict):
                    continue
                lps = flt.get("lps")
                if not isinstance(lps, list):
                    continue
                for policy in lps:
                    if not isinstance(policy, dict):
                        continue
                    atp = policy.get("atp")
                    has_ticket = TongchengCrawler._has_ticket(policy.get("brs"))
                    if not has_ticket:
                        continue
                    try:
                        v = int(float(atp))
                        if 100 <= v <= 50000:
                            prices.append(v)
                    except Exception:
                        pass

        return prices

    @staticmethod
    def _has_ticket(brs) -> bool:
        """brs[].al 为余票数，-1 表示充足，>0 表示有票，0 表示无票。"""
        if not isinstance(brs, list) or not brs:
            return True  # 无余票信息时不误杀
        for b in brs:
            if isinstance(b, dict):
                al = b.get("al")
                try:
                    if al is None or int(al) != 0:
                        return True
                except Exception:
                    return True
        return False

    def _dump_xhr(self, captured: list, tag: str):
        if not self.debug or not captured:
            return
        os.makedirs(self.debug_dir, exist_ok=True)
        path = os.path.join(self.debug_dir, tag + ".txt")
        try:
            with open(path, "w", encoding="utf-8") as f:
                for i, item in enumerate(captured):
                    f.write(f"\n----- [{i}] {item['url']} -----\n")
                    f.write((item.get("text") or "")[:200000])
                    f.write("\n")
            self.logger.info("[tongcheng] 已保存 XHR: %s", path)
        except Exception:
            pass
