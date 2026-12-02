"""飞猪 (Fliggy/淘宝旅行) 机票：纯 httpx 逆向，无需浏览器。

逆向要点 (实测 2026-12):
  - 走阿里 MTOP h5 网关: https://h5api.m.taobao.com/h5/{api}/{ver}/
  - 列表 API: mtop.trip.flight.listingsearch v2.2 (POST, data=JSON)
      旧版 mtop.trip.flight.flightSearch v1.0 仍返回 ret=["SUCCESS::调用成功"]，
      但 data.msgCode=NOT_SUPPORT、msgInfo="亲，老版本已经不支持新功能..."，
      success=false。接口是业务侧下线的，换 ttid / h5Version / 客户端指纹都救不回来，
      所以改走新版 listingsearch。
  - 签名: sign = md5(token + "&" + t + "&" + appKey + "&" + data)
      token = cookie _m_h5_tk 的第一段 (下划线前)。
      首次无 token 调用会返回 FAIL_SYS_TOKEN_EMPTY 并下发 _m_h5_tk cookie, 重签后即可。
  - appKey = 12574478 (h5 淘宝默认), ttid = 201300@travel_h5_3.1.0。
  - 返回 data.items[] 按 itemType 分组：
      FLIGHT_DIRECT / FLIGHT_TRANSFER 是真实航班，data[] 每项含
        priceInfo.adultPrice  (单位: 分, 54000 = ¥540)
        flightInfos[0].depTime / arrTime / flightSegments[].marketingFlightNo
      ECONOMY_RECOMMEND / LOW_PRICE_MONITOR / TITLE 是推荐位/广告位，必须丢弃
      （里面会混进"邻近城市中转 ¥369"这类诱导价）。
    data.lowestPrice 为全日最低价，单位元。
  - 城市名 (depCityName / arrCityName) 可以传空串或直接省略，接口按三字码检索，
    所以不需要维护城市名映射表。

"hoop": 一圈一圈重试 (可设上限), 直到真正拿到真实价格 (items/lowestPrice) 才停止。
"""
from __future__ import annotations

import os
import hashlib
import json
import threading
import time
from typing import Any, List, Optional

import httpx

from core.models import FlightPrice, parse_duration, resolve_duration
from .base import BaseCrawler

UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1"
)

APPKEY = "12574478"
MTOP_GW = "https://h5api.m.taobao.com/h5/{api}/{ver}/"
SEARCH_API = "mtop.trip.flight.listingsearch"
SEARCH_VER = "2.2"
TTID = "201300@travel_h5_3.1.0"
SPM = "181.7437871"
REFERER = "https://market.m.taobao.com/app/trip/rx-traffic-search/pages/index?biz=flight"

# 真实航班分组。ECONOMY_RECOMMEND / LOW_PRICE_MONITOR / TITLE 是推荐位，不含可订航班。
_FLIGHT_ITEM_TYPES = {"FLIGHT_DIRECT", "FLIGHT_TRANSFER"}


class FliggyCrawler(BaseCrawler):
    name = "fliggy"
    use_mobile = True

    RATE_MAX = 3
    RATE_WINDOW = 60.0

    def __init__(self, config: dict, logger):
        super().__init__(config, logger)
        self.max_attempts: int = int(config.get("max_attempts", 5))
        self.max_poll: int = int(config.get("fliggy_max_poll", 3))
        self.backoff_s: float = float(config.get("backoff_seconds", 5))
        self.rate_limit: bool = bool(config.get("rate_limit", True))
        self._success_times: list = []
        self._rate_lock = threading.Lock()
        self._api_dead = False

    def login_url(self) -> str:
        return "https://login.taobao.com/member/login.jhtml"

    def _rate_acquire(self):
        while True:
            with self._rate_lock:
                now = time.time()
                self._success_times[:] = [t for t in self._success_times if now - t < self.RATE_WINDOW]
                if len(self._success_times) < self.RATE_MAX:
                    return
                wait = self.RATE_WINDOW - (now - self._success_times[0]) + 0.5
            time.sleep(min(wait, 30))

    def _rate_record(self):
        with self._rate_lock:
            self._success_times.append(time.time())

    @staticmethod
    def _sign(token: str, t: str, data: str) -> str:
        return hashlib.md5(f"{token}&{t}&{APPKEY}&{data}".encode("utf-8")).hexdigest()

    @staticmethod
    def _token(client: httpx.Client) -> str:
        tk = client.cookies.get("_m_h5_tk", "") or ""
        return tk.split("_")[0] if tk else ""

    @staticmethod
    def _payload(dep: str, arr: str, date: str,
                 dep_name: str = "", arr_name: str = "") -> dict:
        """listingsearch 2.2 的请求体。城市名可选，接口按三字码检索。"""
        seg: dict = {"depCityCode": dep, "arrCityCode": arr, "depDate": date}
        if dep_name:
            seg["depCityName"] = dep_name
        if arr_name:
            seg["arrCityName"] = arr_name
        return {
            "searchType": 1,
            "fetchType": 3,
            "leaveDate": date,
            "tripType": 1,          # 单程
            "searchMode": 0,
            "adultPassengerNum": 1,
            "childPassengerNum": 0,
            "infantPassengerNum": 0,
            "showOptionSelected": json.dumps(
                {"showOptionStatusMap": {"AFTER_PROMOTION_PRICE": False}},
                separators=(",", ":"),
            ),
            "searchSegments": json.dumps([seg], ensure_ascii=False, separators=(",", ":")),
            "extOptionJson": json.dumps(
                {"ALLOW_MULTI_TOP_BAR": True,
                 "MARKET_LIFECYCLE_ID": str(int(time.time() * 1000))},
                separators=(",", ":"),
            ),
            "spm": SPM,
            "mtopVersion": SEARCH_VER,
        }

    def _mtop_post(self, client: httpx.Client, api: str, ver: str, data_obj: dict) -> httpx.Response:
        data = json.dumps(data_obj, ensure_ascii=False, separators=(",", ":"))
        t = str(int(time.time() * 1000))
        token = self._token(client)
        params = {
            "jsv": "2.7.0", "appKey": APPKEY, "t": t, "sign": self._sign(token, t, data),
            "api": api, "v": ver, "type": "originaljson", "dataType": "json",
            "data": data, "ttid": TTID,
        }
        return client.post(MTOP_GW.format(api=api, ver=ver), params=params, timeout=25)

    @staticmethod
    def _hm(v: Any) -> str:
        """'2026-12-20 23:05:00' -> '23:05'；已经是 HH:MM 就原样返回。"""
        s = str(v or "").strip()
        if not s:
            return ""
        if " " in s:
            s = s.split(" ", 1)[1]
        return s[:5]

    @classmethod
    def _parse_valid_response(cls, body: str) -> tuple[Optional[dict], List[dict]]:
        """一次性解析并校验 MTOP 响应，避免重复 json.loads 与 _parse_offers。"""
        if not body or "SUCCESS" not in body:
            return None, []
        try:
            obj = json.loads(body)
        except Exception:
            return None, []
        if "SUCCESS" not in str(obj.get("ret", "")):
            return None, []
        data = obj.get("data") or {}
        if not data.get("success") or data.get("emptyItemList"):
            return None, []
        offers = cls._parse_offers(obj)
        if offers or data.get("lowestPrice"):
            return obj, offers
        return None, []

    @classmethod
    def _looks_like_real_price(cls, body: str) -> bool:
        obj, _ = cls._parse_valid_response(body)
        return obj is not None

    def _new_client(self) -> httpx.Client:
        return httpx.Client(
            headers={
                "User-Agent": self._ua() or UA,
                "Accept-Language": "zh-CN,zh;q=0.9",
                "Referer": REFERER,
                "Content-Type": "application/x-www-form-urlencoded",
                "sec-ch-ua-platform": '"iOS"',
                "sec-ch-ua-mobile": "?1",
            },
            timeout=25,
            follow_redirects=True,
            proxy=self.http_proxy(),
        )

    def _one_attempt(self, depart_code, arrive_code, depart_date,
                     client: Optional[httpx.Client] = None):
        owns_client = client is None
        if owns_client:
            client = self._new_client()
        try:
            data_obj = self._payload(depart_code, arrive_code, depart_date)
            last = ""
            blocked = False
            for _ in range(max(self.max_poll, 2)):
                r = self._mtop_post(client, SEARCH_API, SEARCH_VER, data_obj)
                last = r.text
                if r.status_code != 200:
                    # 网关 5xx / 连接抖动：等一会儿重试，不算风控
                    time.sleep(1.2)
                    continue
                obj, offers = self._parse_valid_response(last)
                if obj is not None:
                    return True, obj, offers, blocked
                if "NOT_SUPPORT" in last:
                    self._api_dead = True
                    self.logger.error(
                        "[fliggy] 接口 %s v%s 已被下线 (NOT_SUPPORT)，需重新逆向新版接口",
                        SEARCH_API, SEARCH_VER)
                    return False, None, [], blocked
                if "TOKEN_EMPTY" in last or "TOKEN_EXPIRED" in last or "令牌" in last:
                    time.sleep(0.4)
                    continue
                if "FAIL_SYS_ILLEGAL_ACCESS" in last or "x5sec" in last or "RGV587" in last:
                    blocked = True
                    if "RGV587" in last or "x5sec" in last:
                        # 滑块风控：本轮继续重试只会把封禁时间拉长，直接跳出等冷却。
                        self.logger.warning(
                            "[fliggy] 触发 MTOP 风控 (RGV587/x5sec)，本 IP 需冷却后再试")
                        break
                time.sleep(1.0)
            return False, None, [], blocked
        except Exception as ex:
            self.logger.warning("[fliggy] 请求异常: %s", ex)
            return False, None, [], False
        finally:
            if owns_client:
                client.close()

    def _hoop(self, fc, tc, date,
              client: Optional[httpx.Client] = None) -> tuple[Optional[dict], List[dict], bool]:
        attempt = 0
        while True:
            attempt += 1
            if self.rate_limit:
                self._rate_acquire()
            ok, raw, offers, blocked = self._one_attempt(fc, tc, date, client=client)
            if ok:
                if self.rate_limit:
                    self._rate_record()
                self.logger.info("[fliggy] %s 第 %d 圈拿到真实价格", date, attempt)
                return raw, offers, False
            if self._api_dead:
                # 接口已被业务下线，重试没有意义，整个爬虫停手。
                return None, [], False
            if blocked:
                # 风控状态下继续重试只会加重封禁，直接放弃这一天。
                self.logger.warning("[fliggy] %s 命中风控，跳过（本 IP 需冷却）", date)
                return None, [], True
            if self.max_attempts and attempt >= self.max_attempts:
                self.logger.warning("[fliggy] %s 达到最大重试圈数 %d 仍未拿到价格",
                                     date, self.max_attempts)
                return None, [], False
            time.sleep(self.backoff_s)

    def fetch(self, from_city: str, to_city: str, dates: List[str],
              from_name: str = "", to_name: str = "") -> List[FlightPrice]:
        results: List[FlightPrice] = []
        fc, tc = from_city.upper(), to_city.upper()
        # 复用同一个 Client 保留 _m_h5_tk cookie，避免每个日期都多打一次 TOKEN_EMPTY 握手
        with self._new_client() as client:
            for idx, date in enumerate(dates):
                if self._api_dead:
                    break
                raw, offers, blocked = self._hoop(fc, tc, date, client=client)
                self._dump_raw(raw, f"fliggy_raw_{date}")
                if self._api_dead:
                    break
                if blocked:
                    # RGV587/x5sec 为整 IP 冷却，本轮剩余日期不再继续请求
                    self.logger.warning("[fliggy] IP 级风控冷却中，终止本轮剩余日期抓取")
                    self.mark_blocked("触发 MTOP 风控 (RGV587/x5sec)")
                    break
                if raw is None:
                    self.logger.warning("[fliggy] %s 未拿到真实价格", date)
                    if idx + 1 < len(dates):
                        self._sleep()
                    continue

                priced = [o for o in offers if o.get("price")]
                if priced:
                    for o in priced:
                        results.append(FlightPrice(
                            platform=self.name,
                            from_city=from_city, to_city=to_city,
                            depart_date=date, price=float(o["price"]),
                            airline=o.get("airline") or "",
                            flight_no=o.get("flight_no") or "",
                            depart_time=o.get("depart_time") or "",
                            arrive_time=o.get("arrive_time") or "",
                            duration_minutes=int(o.get("duration_minutes") or 0),
                            stops=int(o.get("transfer_count") or 0),
                        ))
                    best = self._lowest_offer(offers)
                    self.logger.info("[fliggy] %s 共 %d 个航班，最低 ¥%.0f (%s %s)",
                                     date, len(priced), best["price"],
                                     best.get("airline") or "",
                                     best.get("flight_no") or "")
                else:
                    lp = self._lowest_price_yuan(raw)
                    if lp:
                        results.append(FlightPrice(
                            platform=self.name, from_city=from_city, to_city=to_city,
                            depart_date=date, price=lp,
                        ))
                        self.logger.info("[fliggy] %s 最低价 ¥%.0f (lowestPrice)", date, lp)
                    else:
                        self.logger.warning("[fliggy] %s 未解析到价格", date)
                if idx + 1 < len(dates):
                    self._sleep()
        return results

    @staticmethod
    def _to_price(v: Any) -> Optional[float]:
        try:
            f = float(v)
            return f if f > 0 else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _lowest_price_yuan(raw: Optional[dict]) -> Optional[float]:
        """data.lowestPrice 单位是元。"""
        if not raw:
            return None
        data = raw.get("data", raw) or {}
        v = FliggyCrawler._to_price(data.get("lowestPrice"))
        return v

    @staticmethod
    def _price_scale(raw_prices: List[float], lowest_yuan: Optional[float]) -> float:
        """确定 adultPrice 的单位换算系数。

        新版接口实测为「分」(54000 = ¥540)。这里用 lowestPrice(元) 做交叉校验：
        若两者量级相差约 100 倍就按分处理，若量级相当则说明已经是元。
        两个都拿不到时按分处理（已实测确认）。
        """
        if not raw_prices:
            return 100.0
        if not lowest_yuan:
            return 100.0
        ratio = min(raw_prices) / lowest_yuan
        if 10.0 <= ratio <= 1000.0:
            return 100.0
        if 0.1 <= ratio < 10.0:
            return 1.0
        return 100.0

    @classmethod
    def _parse_offers(cls, raw: Optional[dict]) -> List[dict]:
        if not raw:
            return []
        data = raw.get("data", raw) or {}
        items = data.get("items") or []

        collected: List[dict] = []
        raw_prices: List[float] = []
        for group in items:
            item_type = group.get("itemType")
            if item_type not in _FLIGHT_ITEM_TYPES:
                continue
            for ent in group.get("data") or []:
                infos = ent.get("flightInfos") or []
                fi = infos[0] if infos else {}
                segs = fi.get("flightSegments") or []
                flight_no = "/".join(
                    str(s.get("marketingFlightNo") or "") for s in segs
                ).strip("/")
                if not flight_no:
                    continue
                price = cls._to_price((ent.get("priceInfo") or {}).get("adultPrice"))
                if price:
                    raw_prices.append(price)
                airline = ""
                if segs:
                    airline = segs[0].get("marketingAirlineName") or ""
                stops = fi.get("transferCount")
                if stops is None:
                    stops = fi.get("stopQuantity") or 0
                duration = resolve_duration(
                    cls._hm(fi.get("depTime")), cls._hm(fi.get("arrTime")),
                    parse_duration(fi.get("duration")))
                collected.append({
                    "airline": airline,
                    "flight_no": flight_no,
                    "depart_time": cls._hm(fi.get("depTime")),
                    "arrive_time": cls._hm(fi.get("arrTime")),
                    "price": price,                       # 原值，稍后统一换算
                    "transfer_count": stops,
                    "duration_minutes": duration,
                })

        scale = cls._price_scale(raw_prices, cls._lowest_price_yuan(raw))
        offers: List[dict] = []
        seen = set()
        for o in collected:
            if o["price"]:
                o["price"] = round(o["price"] / scale, 2)
            key = (o["flight_no"], o["depart_time"], o["price"])
            if key not in seen:
                seen.add(key)
                offers.append(o)
        return offers

    @staticmethod
    def _lowest_offer(offers: List[dict]) -> Optional[dict]:
        priced = [o for o in offers if o.get("price")]
        return min(priced, key=lambda o: o["price"]) if priced else None

    def _dump_raw(self, raw: Optional[dict], tag: str):
        if not self.debug or not raw:
            return
        os.makedirs(self.debug_dir, exist_ok=True)
        path = os.path.join(self.debug_dir, tag + ".json")
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(raw, f, ensure_ascii=False, indent=2)
            self.logger.info("[fliggy] 已保存原始响应: %s", path)
        except Exception:
            pass
