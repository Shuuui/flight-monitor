"""去哪儿机票：httpx 优先 + 浏览器兜底（混合模式）

针对去哪儿 touchInnerList 接口的 Ctrip ubtrms / chloroFp 风控：
- Bella token + caf7be/pre 等指纹头 + cookies 由浏览器跑风控 JS 生成，
  无法纯 httpx 离线生成（服务端校验指纹自洽性后下发 token）
- token 本身可复用（实测有效期 >5分钟，可能 24h）
- 但接口有全局频率限流（约5分钟/次），与航线无关，httpx 连续请求必 1999

混合策略（省约50%浏览器开销）：
1. 每轮第一条航线优先 httpx（用缓存的 token）
2. httpx 成功 → 直接返回；后续航线也尝试 httpx，失败则回退浏览器
3. httpx 1999/无token/异常 → 浏览器单条查（拦请求刷新 token + 解析响应拿价）
4. 浏览器每次跑都会刷新 token，供下次 httpx 使用

实测：浏览器握手后立即 httpx 可拿到真实价格（minPrice 与 DOM 一致）；
但 httpx 第二次（5分钟内）必被风控，故多航线场景第二条起回退浏览器。
"""
import os
import re
import json
import time
import urllib.parse
from typing import List, Optional

import httpx

from core.cities import CITY_NAMES, resolve_city_name
from core.models import (FlightPrice, parse_duration, resolve_duration)
from .base import BaseCrawler


class QunarCrawler(BaseCrawler):
    name = "qunar"
    use_mobile = True

    # 去哪儿单程列表 H5（用户提供的真实入口）
    URL_TPL = (
        "https://touch.qunar.com/ncs/page/flightlist"
        "?depCity={from_name}&arrCity={to_name}"
        "&goDate={date}&from=touch_index_search"
        "&child=0&baby=0&cabinType=0"
    )

    CITY_NAME = CITY_NAMES

    # 反自动化指纹脚本：让设备指纹与 iPhone UA 自洽，骗过 chloroFp 服务端校验
    # 关键：Ctrip 风控发现「iPhone UA + Win32/NVIDIA WebGL」矛盾会拒发指纹 token
    _STEALTH_JS = r"""
    (function(){
      const define = (obj, prop, val) => {
        try { Object.defineProperty(obj, prop, {get: () => val, configurable: true}); } catch(e){}
      };
      // 基础导航器：对齐 iPhone Safari
      define(navigator, 'webdriver', undefined);
      define(navigator, 'languages', ['zh-CN','zh']);
      define(navigator, 'platform', 'iPhone');
      define(navigator, 'maxTouchPoints', 5);
      define(navigator, 'hardwareConcurrency', 6);
      define(navigator, 'vendor', 'Apple Computer, Inc.');
      try { delete navigator.deviceMemory; } catch(e){}
      // plugins 真机 Safari 为空
      define(navigator, 'plugins', []);
      window.chrome = undefined;

      // WebGL：把 NVIDIA/ANGLE 伪装成 Apple GPU
      const APPLE_VENDOR = 'Apple Inc.';
      const APPLE_RENDERER = 'Apple GPU';
      const patchGL = (proto) => {
        if (!proto || !proto.getParameter) return;
        const orig = proto.getParameter;
        proto.getParameter = function(p){
          // UNMASKED_VENDOR_WEBGL=37445, UNMASKED_RENDERER_WEBGL=37446
          if (p === 37445) return APPLE_VENDOR;
          if (p === 37446) return APPLE_RENDERER;
          // VENDOR=7936, RENDERER=7937
          if (p === 7936) return 'WebKit';
          if (p === 7937) return 'WebKit WebGL';
          return orig.call(this, p);
        };
      };
      try { patchGL(WebGLRenderingContext.prototype); } catch(e){}
      try { patchGL(WebGL2RenderingContext.prototype); } catch(e){}

      // 触摸事件支持标记
      try {
        define(window, 'ontouchstart', null);
      } catch(e){}
    })();
    """

    # 去哪儿单程列表真实数据接口
    API_URL = "https://touch.qunar.com/flight/api/touchInnerList"

    # 风控占位响应特征
    RISK_CODE = 1999
    # token 有效期（保守取 20h，实际约 24h）
    TOKEN_TTL_S = 20 * 3600

    def login_url(self) -> str:
        # 触屏版登录入口，登录后 cookie 作用于 touch.qunar.com，与抓取同源
        return "https://user.qunar.com/mobile/login.jsp"

    # ==================== 主流程 ====================
    def fetch(self, from_city: str, to_city: str, dates: List[str],
              from_name: str = "", to_name: str = "") -> List[FlightPrice]:
        results: List[FlightPrice] = []
        browser_cm = None
        browser_ctx = None

        def get_browser_ctx():
            nonlocal browser_cm, browser_ctx
            if browser_ctx is None:
                browser_cm = self.browser()
                browser_ctx = browser_cm.__enter__()
                try:
                    browser_ctx.add_init_script(self._STEALTH_JS)
                except Exception:
                    pass
            return browser_ctx

        try:
            for idx, date in enumerate(dates):
                try:
                    flights = self._fetch_flights_one(
                        from_city, to_city, date,
                        from_name=from_name, to_name=to_name,
                        get_ctx=get_browser_ctx,
                    )
                except Exception as e:
                    self.logger.exception("[qunar] %s 抓取异常: %s", date, e)
                    flights = []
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
                    self.logger.info("[qunar] %s 共 %d 个航班，最低 ¥%.0f", date,
                                     len(flights), min(f["price"] for f in flights))
                else:
                    self.logger.warning("[qunar] %s 未解析到价格", date)
                if idx + 1 < len(dates):
                    self._sleep()
        finally:
            if browser_cm is not None:
                try:
                    browser_cm.__exit__(None, None, None)
                except Exception:
                    pass
        return results

    def _fetch_flights_one(self, from_city: str, to_city: str, date: str,
                           from_name: str = "", to_name: str = "",
                           get_ctx=None) -> list:
        """单日期抓取：优先 httpx，失败回退浏览器，返回逐航班列表。"""
        flights = self._flights_via_httpx(
            from_city, to_city, date, from_name=from_name, to_name=to_name)
        if flights:
            self.logger.info("[qunar] httpx 命中，省去浏览器")
            return flights
        self.logger.info("[qunar] httpx 未命中，回退浏览器")
        flights = self._flights_via_browser(
            from_city, to_city, date,
            from_name=from_name, to_name=to_name, get_ctx=get_ctx)
        if flights:
            return flights
        # 浏览器可能只拦到请求、刷到了新 token 但没等到响应；
        # 再拿这个新鲜 token 走一次 httpx，通常就能命中。
        flights = self._flights_via_httpx(
            from_city, to_city, date, from_name=from_name, to_name=to_name)
        if flights:
            self.logger.info("[qunar] 用浏览器刷新的 token 补抓成功")
        return flights

    def _flights_via_httpx(self, from_city: str, to_city: str, date: str,
                           from_name: str = "", to_name: str = "") -> list:
        text = self._post_token_api(
            from_city, to_city, date,
            from_name=from_name, to_name=to_name, tag_prefix="httpx")
        if not text:
            return []
        return self._extract_qunar_flights(text)

    def _post_token_api(self, from_city: str, to_city: str, date: str,
                        from_name: str = "", to_name: str = "",
                        tag_prefix: str = "httpx") -> Optional[str]:
        """用缓存 token 请求 touchInnerList，返回原始响应文本（风控返回 None）。"""
        token = self._load_token()
        if not token:
            return None

        dep_name = resolve_city_name(from_city, from_name)
        arr_name = resolve_city_name(to_city, to_name)

        # 基于模板构造新 body：替换城市/日期/时间戳，保留 Bella
        body = dict(token["body_template"])
        body["depCity"] = dep_name
        body["arrCity"] = arr_name
        body["goDate"] = date
        body["firstRequest"] = True
        body["startNum"] = 0
        body["sort"] = 5
        body["_v"] = 2
        body["underageOption"] = ""
        now_ms = int(time.time() * 1000)
        body["r"] = now_ms
        body["st"] = now_ms - 1

        headers = dict(token["headers"])
        headers["referer"] = "https://touch.qunar.com/ncs/page/flightlist"
        cookies = dict(token["cookies"])

        try:
            r = httpx.post(
                self.API_URL,
                headers=headers,
                content=json.dumps(body, ensure_ascii=False, separators=(",", ":")),
                cookies=cookies,
                timeout=25,
                proxy=self.http_proxy(),
            )
        except Exception as e:
            self.logger.warning("[qunar] httpx 请求异常: %s", e)
            return None

        if r.status_code != 200:
            self.logger.warning("[qunar] httpx status=%d", r.status_code)
            return None

        text = r.text
        self._dump_raw_text(text, f"{tag_prefix}_{dep_name}_{arr_name}_{date}")

        if self._is_risk_text(text):
            self.logger.warning("[qunar] httpx 命中风控(1999)，可能是限流或token过期")
            return None
        return text

    @staticmethod
    def _is_risk_text(text: str) -> bool:
        try:
            obj = json.loads(text)
        except Exception:
            return False
        bstatus = obj.get("bstatus") or {}
        if bstatus.get("code") == QunarCrawler.RISK_CODE:
            return True
        if obj.get("ret") is False and obj.get("data") is None:
            return True
        return False

    # ==================== 浏览器单条查（兜底 + 刷新 token） ====================
    def _flights_via_browser(self, from_city: str, to_city: str, date: str,
                             from_name: str = "", to_name: str = "",
                             get_ctx=None) -> list:
        """浏览器跑一次页面：拦请求刷新 token + 解析响应拿逐航班价格。

        一次浏览器调用同时完成三件事：
        1. 拦截 touchInnerList 请求，存 token（headers+cookies+body模板含 Bella）
        2. 拦截响应，解析逐航班价格
        3. 返回航班列表
        """
        dep_name = resolve_city_name(from_city, from_name)
        arr_name = resolve_city_name(to_city, to_name)
        url = self.URL_TPL.format(
            from_name=urllib.parse.quote(dep_name),
            to_name=urllib.parse.quote(arr_name),
            date=date,
        )
        self.logger.info("[qunar] 浏览器 GET %s", url)

        snap = {
            "headers": None, "body_template": None,
            "cookies": None, "response_text": None,
        }

        def run_on_ctx(ctx):
            page = self.new_page(ctx)
            try:
                def on_request(req):
                    if "touchInnerList" in req.url and snap["headers"] is None:
                        snap["headers"] = dict(req.headers)
                        try:
                            snap["body_template"] = json.loads(req.post_data or "{}")
                        except Exception:
                            snap["body_template"] = {}
                        self.logger.info("[qunar] 拦截请求，Bella长度=%d",
                                        len(snap["body_template"].get("Bella", "")))

                def on_response(resp):
                    if "touchInnerList" in resp.url and snap["response_text"] is None:
                        try:
                            snap["response_text"] = resp.text()
                        except Exception:
                            pass

                page.on("request", on_request)
                page.on("response", on_response)

                try:
                    page.goto(url, wait_until="load")
                    # 按 500ms 轮询等待响应，拿到立即退出，避免白等
                    for step in range(48):
                        if snap["response_text"] is not None:
                            break
                        page.wait_for_timeout(500)
                        if step % 4 == 3:
                            try:
                                page.mouse.wheel(0, 1500)
                            except Exception:
                                pass
                except Exception as e:
                    self.logger.warning("[qunar] 浏览器页面异常: %s", e)

                # 导出 cookies
                try:
                    ck = ctx.cookies()
                    snap["cookies"] = {c["name"]: c["value"] for c in ck}
                except Exception:
                    snap["cookies"] = {}
            finally:
                try:
                    page.close()
                except Exception:
                    pass

        if get_ctx is not None:
            run_on_ctx(get_ctx())
        else:
            with self.browser() as ctx:
                try:
                    ctx.add_init_script(self._STEALTH_JS)
                except Exception:
                    pass
                run_on_ctx(ctx)

        # 存 token（供下次 httpx）
        if snap["headers"] and snap["body_template"] and snap["body_template"].get("Bella"):
            self._save_token(snap)
            self.logger.info("[qunar] token 已刷新，有效期 %dh", self.TOKEN_TTL_S // 3600)

        # 解析响应
        if snap["response_text"]:
            self._dump_raw_text(snap["response_text"], f"browser_{dep_name}_{arr_name}_{date}")
            flights = self._extract_qunar_flights(snap["response_text"])
            if flights:
                self.logger.info("[qunar] 浏览器解析到 %d 个航班", len(flights))
                return flights
        return []

    # ==================== token 持久化 ====================
    @property
    def _token_path(self) -> str:
        return os.path.join(self.user_data_root, self.name, "token.json")

    def _load_token(self) -> Optional[dict]:
        try:
            with open(self._token_path, "r", encoding="utf-8") as f:
                obj = json.load(f)
        except Exception:
            return None
        updated_at = obj.get("updated_at", 0)
        if time.time() - updated_at > self.TOKEN_TTL_S:
            return None
        return obj

    def _save_token(self, snap: dict):
        os.makedirs(os.path.dirname(self._token_path), exist_ok=True)
        data = {
            "headers": snap["headers"],
            "body_template": snap["body_template"],
            "cookies": snap["cookies"],
            "updated_at": time.time(),
        }
        try:
            with open(self._token_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            self.logger.warning("[qunar] 保存 token 失败: %s", e)

    def _dump_raw_text(self, text: str, tag: str):
        """保存原始响应文本到 debug 目录，用于排查价格异常。"""
        if not self.debug or not text:
            return
        os.makedirs(self.debug_dir, exist_ok=True)
        safe_tag = re.sub(r'[^\w]', '_', tag)
        path = os.path.join(self.debug_dir, f"qunar_raw_{safe_tag}.txt")
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
            self.logger.info("[qunar] 已保存响应: %s (len=%d)", path, len(text))
        except Exception:
            pass

    # ==================== 价格解析 ====================
    @staticmethod
    def _qunar_data(text: str):
        """取出 data 字段（可能是 dict，也可能是被服务端截断的字符串）。"""
        if not text:
            return None
        try:
            obj = json.loads(text)
        except Exception:
            return None
        if not isinstance(obj, dict):
            return None
        data = obj.get("data")
        if isinstance(data, str):
            try:
                return json.loads(data)
            except Exception:
                return data          # 解析失败就当乱字符串，交给正则处理
        return data if isinstance(data, dict) else None

    @classmethod
    def _extract_qunar_flights(cls, text: str) -> list:
        """逐航班解析 touchInnerList，返回 [{price, flight_no, ...}]。

        实测该接口的 data 是个「半截 JSON + 尾部混淆 JS」的字符串，
        整体 json.loads 会失败，所以只能用正则在原文上切。

        data 里有两类互补的片段，必须分别提取再按航班号 JOIN：
        1. `"binfo":{...}` —— 航班时刻表（airCode/depTime/arrTime/name/
           totalDuration/transCity），完整但不含价格；
        2. `"code":"8L9890",...,"minPrice":"540"` —— 价格，但没有时刻。
           它出现在 binfo 之外，位置不固定，且**早于**所有 binfo 出现。
        早期实现按「binfo 窗口内找 minPrice」配对，结果时刻和价格错位，
        航班号也对不上（把所有价格都配到了窗口里出现的第一个航班号上）。
        """
        data = cls._qunar_data(text)
        if isinstance(data, dict):
            # 正常 JSON 的情况（少数时段/接口会返回完整对象）
            return cls._flights_from_dict(data)
        if not isinstance(data, str) or '"binfo"' not in data:
            return []

        # ---- 1) 从完整 binfo 记录里取时刻表 ----
        marks = [m.start() for m in re.finditer(r'"binfo"\s*:\s*\{', data)]
        sched: dict = {}
        for idx, start in enumerate(marks):
            end = marks[idx + 1] if idx + 1 < len(marks) else len(data)
            win = data[start:end]
            # 同一航班会出现两份，前面那份字段被截断，用完整性判据筛掉
            if '"totalDuration"' not in win or '"name":[' not in win:
                continue
            air_arr = re.search(r'"airCode"\s*:\s*\[([^\]]+)\]', win)
            dep = re.search(r'"depTime"\s*:\s*"(\d{1,2}:\d{2})"', win)
            arr = re.search(r'"arrTime"\s*:\s*"(\d{1,2}:\d{2})"', win)
            dur = re.search(r'"totalDuration"\s*:\s*"([^"]+)"', win)
            cross = re.search(r'"crossDayDesc"\s*:\s*"([^"]*)"', win)
            name = re.search(r'"name"\s*:\s*\[\s*"([^"]*)"', win)
            trans = re.search(r'"transCity"\s*:\s*"([^"]*)"', win)
            if not (air_arr and dep and arr):
                continue
            codes = re.findall(r'"([A-Z0-9]{2,8})"', air_arr.group(1))
            if not codes:
                continue
            flight_no = "/".join(codes)
            dep_t = cls._pad_time(dep.group(1))
            if (flight_no, dep_t) in sched:
                continue            # 同航班同起飞时刻只留首次（完整）那条
            arr_t = cls._pad_time(arr.group(1))
            cross_days = 1 if (cross and "+" in cross.group(1)) else 0
            minutes = resolve_duration(
                dep_t, arr_t, parse_duration(dur.group(1)) if dur else 0, cross_days)
            stops = max(len(codes) - 1, 1 if (trans and trans.group(1).strip()) else 0)
            sched[(flight_no, dep_t)] = {
                "depart_time": dep_t,
                "arrive_time": arr_t,
                "duration_minutes": minutes,
                # 经停/中转看航段数或 transCity，跨天不算
                "stops": stops,
                "airline": cls._airline_from_name(
                    name.group(1) if name else "", codes[0]),
            }

        # ---- 2) 取 code → minPrice 价格表 ----
        prices: dict = {}
        for m in re.finditer(
                r'"code"\s*:\s*"([A-Z0-9]{2,8}(?:[/|,-][A-Z0-9]{2,8})*)"[^{}]{0,200}?'
                r'"minPrice"\s*:\s*"?(\d{2,6})', data):
            code_norm = cls._normalize_flight_no(m.group(1))
            pv = int(m.group(2))
            if not (100 <= pv <= 50000):
                continue
            cur = prices.get(code_norm)
            if cur is None or pv < cur:
                prices[code_norm] = pv

        # ---- 3) JOIN：只有两边都有的航班才可信 ----
        flights = []
        for (flight_no, _dep_t), s in sched.items():
            pv = prices.get(flight_no)
            if pv is None and "/" in flight_no:
                # 少数中转记录的 code 仅写第一段航班号
                pv = prices.get(flight_no.split("/", 1)[0])
            if pv is None:
                continue
            flights.append({
                "price": float(pv),
                "airline": s["airline"],
                "flight_no": flight_no,
                "depart_time": s["depart_time"],
                "arrive_time": s["arrive_time"],
                "duration_minutes": s["duration_minutes"],
                "stops": s["stops"],
            })
        return flights

    @staticmethod
    def _normalize_flight_no(code: str) -> str:
        """把中转航班号里的分隔符统一成 /（与飞猪保持一致）。"""
        parts = [p.strip().upper() for p in re.split(r"[/|,-]+", str(code or "")) if p.strip()]
        return "/".join(parts)

    @staticmethod
    def _pad_time(t: str) -> str:
        """补成 HH:MM，兼容 H:MM、HH:MM、HMM、HHMM。"""
        t = (t or "").strip()
        if not t:
            return ""
        m = re.match(r"^(\d{1,2}):(\d{2})$", t)
        if m:
            return f"{int(m.group(1)):02d}:{m.group(2)}"
        if t.isdigit() and len(t) in (3, 4):
            h, mm = int(t[:-2]), int(t[-2:])
            if 0 <= h <= 23 and 0 <= mm <= 59:
                return f"{h:02d}:{mm:02d}"
        return t

    @staticmethod
    def _airline_from_name(name: str, flight_no: str) -> str:
        """从 binfo.name[0]（如 "新海航｜祥鹏航空8L9890"）里剥出航司名。"""
        if not name:
            return ""
        text = name
        if flight_no:
            text = text.replace(flight_no, "")
        # 平台会在航司前加"新海航｜/海航｜"这类集团前缀，取最后一段
        for sep in ("｜", "|"):
            if sep in text:
                text = text.split(sep)[-1]
        return text.strip()

    @classmethod
    def _flights_from_dict(cls, data: dict) -> list:
        """data 是正常 dict 时，递归找含 binfo + minPrice 的节点。"""
        flights: list = []

        def walk(node):
            if isinstance(node, dict):
                bi = node.get("binfo")
                if isinstance(bi, dict) and "minPrice" in node:
                    try:
                        pv = int(float(node.get("minPrice")))
                    except Exception:
                        pv = 0
                    if 100 <= pv <= 50000:
                        codes = [str(c).strip() for c in (bi.get("airCode") or []) if str(c).strip()]
                        if len(codes) > 1:
                            flight_no = "/".join(codes)
                        else:
                            flight_no = cls._normalize_flight_no(
                                str(node.get("code") or (codes[0] if codes else ""))
                            )
                        names = bi.get("name") or []
                        airline = cls._airline_from_name(
                            str(names[0]) if names else "", codes[0] if codes else flight_no)
                        dep_t = cls._pad_time(bi.get("depTime") or "")
                        arr_t = cls._pad_time(bi.get("arrTime") or "")
                        cross_days = 1 if "+" in str(bi.get("crossDayDesc") or "") else 0
                        minutes = resolve_duration(
                            dep_t, arr_t, parse_duration(bi.get("totalDuration")), cross_days)
                        stops = max(len(codes) - 1, 1 if str(bi.get("transCity") or "").strip() else 0)
                        flights.append({
                            "price": float(pv),
                            "airline": airline,
                            "flight_no": flight_no,
                            "depart_time": dep_t,
                            "arrive_time": arr_t,
                            "duration_minutes": minutes,
                            "stops": stops,
                        })
                for v in node.values():
                    if isinstance(v, (dict, list)):
                        walk(v)
            elif isinstance(node, list):
                for v in node:
                    walk(v)

        walk(data)
        # 同一航班在响应里会出现两份（截断版 + 完整版），按航班号+起飞时刻去重
        best: dict = {}
        for f in flights:
            key = (f["flight_no"], f["depart_time"])
            cur = best.get(key)
            if cur is None or f["price"] < cur["price"]:
                best[key] = f
        return list(best.values())
