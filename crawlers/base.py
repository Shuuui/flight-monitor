"""爬虫基类：Playwright 持久化上下文 + 反爬基础处理 + XHR拦截"""
import os
import random
import time
import logging
from contextlib import contextmanager
from typing import List, Optional

from playwright.sync_api import sync_playwright, BrowserContext, Page, Response

from core.models import FlightPrice


# 桌面/手机 UA
DESKTOP_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
              "AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/126.0.0.0 Safari/537.36")
MOBILE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) "
             "AppleWebKit/605.1.15 (KHTML, like Gecko) "
             "Version/16.6 Mobile/15E148 Safari/604.1")


class BaseCrawler:
    name: str = "base"
    # 子类覆盖：是否使用手机端模拟
    use_mobile: bool = False

    def __init__(self, config: dict, logger: logging.Logger):
        self.config = config
        self.logger = logger
        self.headless: bool = config.get("headless", True)
        self.timeout_ms: int = int(config.get("timeout_seconds", 45)) * 1000
        self.delay_min: float = float(config.get("delay_min", 2))
        self.delay_max: float = float(config.get("delay_max", 5))
        self.debug: bool = bool(config.get("debug", False))
        self.debug_dir: str = config.get("debug_dir", "debug")
        self.user_data_root: str = config.get("user_data_dir", "user_data")
        # 本轮是否已被判定为风控；一旦命中就跳过剩余日期，别再白等
        self._blocked_round: bool = False
        # 出口代理，形如 http://user:pass@host:port 或 socks5://host:port
        # 云服务器 IP 被平台风控时，挂一个住宅代理是唯一稳定的解法
        self.proxy_url: str = str(config.get("proxy") or "").strip()

    def mark_blocked(self, reason: str):
        """标记本轮已被风控，后续日期直接跳过。"""
        if not self._blocked_round:
            self._blocked_round = True
            self.logger.warning("[%s] %s —— 本轮剩余日期将跳过", self.name, reason)

    def is_blocked(self) -> bool:
        return self._blocked_round

    @staticmethod
    def looks_like_challenge(page) -> bool:
        """页面是不是人机验证/风控拦截页（而不是正常列表页）。"""
        try:
            text = (page.content() or "")[:200000]
        except Exception:
            return False
        markers = (
            "captcha", "人机验证", "滑动验证", "安全验证", "验证码",
            "访问过于频繁", "请稍后再试", "unusual traffic",
            "rgv587", "x5sec", "aliyun_waf", "_waf_",
        )
        low = text.lower()
        return any(m in low for m in markers)

    @property
    def playwright_proxy(self):
        """把代理 URL 拆成 Playwright 需要的 {server, username, password}。"""
        if not self.proxy_url:
            return None
        try:
            from urllib.parse import urlsplit, unquote
            u = urlsplit(self.proxy_url)
            if not u.hostname:
                return None
            scheme = u.scheme or "http"
            server = f"{scheme}://{u.hostname}"
            if u.port:
                server += f":{u.port}"
            proxy = {"server": server}
            if u.username:
                proxy["username"] = unquote(u.username)
            if u.password:
                proxy["password"] = unquote(u.password)
            return proxy
        except Exception:
            return None

    def http_proxy(self):
        """httpx 用的代理参数；没配代理时返回 None。"""
        return self.proxy_url or None

    # ---------- 浏览器 ----------
    @property
    def user_data_dir(self) -> str:
        # 不同平台不同目录，避免互相污染
        path = os.path.join(self.user_data_root, self.name)
        os.makedirs(path, exist_ok=True)
        return path

    def _ua(self) -> str:
        if self.use_mobile:
            return self.config.get("mobile_user_agent") or MOBILE_UA
        return self.config.get("user_agent") or DESKTOP_UA

    def _viewport(self) -> dict:
        if self.use_mobile:
            return {"width": 390, "height": 844}
        return {"width": 1366, "height": 900}

    @contextmanager
    def browser(self, headless: Optional[bool] = None):
        """启动持久化浏览器上下文。headless=None 时使用配置。"""
        hl = self.headless if headless is None else headless
        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(
                user_data_dir=self.user_data_dir,
                headless=hl,
                user_agent=self._ua(),
                viewport=self._viewport(),
                locale="zh-CN",
                timezone_id="Asia/Shanghai",
                is_mobile=self.use_mobile,
                has_touch=self.use_mobile,
                proxy=self.playwright_proxy,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                ],
            )
            ctx.add_init_script(
                "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
            )
            try:
                yield ctx
            finally:
                try:
                    ctx.close()
                except Exception:
                    pass

    def new_page(self, ctx: BrowserContext) -> Page:
        page = ctx.new_page()
        page.set_default_timeout(self.timeout_ms)
        page.set_default_navigation_timeout(self.timeout_ms)
        return page

    # ---------- 工具 ----------
    def _sleep(self):
        time.sleep(random.uniform(self.delay_min, self.delay_max))

    def _debug_snapshot(self, page: Page, tag: str):
        if not self.debug:
            return
        try:
            os.makedirs(self.debug_dir, exist_ok=True)
            base = os.path.join(self.debug_dir, f"{self.name}_{tag}")
            try:
                page.screenshot(path=base + ".png", full_page=True)
            except Exception:
                pass
            try:
                with open(base + ".html", "w", encoding="utf-8") as f:
                    f.write(page.content())
            except Exception:
                pass
            self.logger.info("[%s] 已保存调试快照: %s.{png,html}", self.name, base)
        except Exception as e:
            self.logger.warning("[%s] 保存快照失败: %s", self.name, e)

    # ---------- XHR 拦截：通用工具 ----------
    _BINARY_CT_PREFIXES = ("image/", "font/", "video/", "audio/")

    @classmethod
    def _is_text_like_response(cls, resp: Response) -> bool:
        ct = ((resp.headers or {}).get("content-type") or "").lower()
        if not ct:
            return True
        if any(ct.startswith(p) for p in cls._BINARY_CT_PREFIXES):
            return False
        if "octet-stream" in ct or "text/css" in ct:
            return False
        return True

    def attach_xhr_collector(self, page: Page, url_patterns: List[str]):
        """监听匹配的 XHR/Fetch 响应，缓存其文本（保留兼容接口，推荐用 xhr_collector 上下文）。"""
        captured: list = []

        def on_response(resp: Response):
            try:
                url = resp.url
                if not any(p in url for p in url_patterns):
                    return
                if not self._is_text_like_response(resp):
                    return
                try:
                    text = resp.text()
                except Exception:
                    return
                captured.append({"url": url, "text": text})
            except Exception:
                pass

        page.on("response", on_response)
        return captured

    @contextmanager
    def xhr_collector(self, page: Page, url_patterns: List[str]):
        """上下文管理器版 XHR 监听，退出时自动解绑，避免多日期循环下监听泄漏和响应串台。"""
        captured: list = []

        def on_response(resp: Response):
            try:
                url = resp.url
                if not any(p in url for p in url_patterns):
                    return
                if not self._is_text_like_response(resp):
                    return
                try:
                    text = resp.text()
                except Exception:
                    return
                captured.append({"url": url, "text": text})
            except Exception:
                pass

        page.on("response", on_response)
        try:
            yield captured
        finally:
            try:
                page.remove_listener("response", on_response)
            except Exception:
                pass

    def wait_for_xhr(self, page: Page, captured: list,
                     max_wait_ms: int = 12000, poll_ms: int = 500,
                     settle_scrolls: int = 2, scroll_wait_ms: int = 800):
        """等待目标 XHR 返回后做少量滚动收尾，避免固定死等十几秒。"""
        waited = 0
        scrolled_early = False
        while waited < max_wait_ms and not captured:
            page.wait_for_timeout(poll_ms)
            waited += poll_ms
            if not scrolled_early and waited >= 2500:
                scrolled_early = True
                try:
                    page.mouse.wheel(0, 1200)
                except Exception:
                    pass

        for _ in range(settle_scrolls):
            prev_len = len(captured)
            try:
                page.mouse.wheel(0, 2000)
            except Exception:
                pass
            page.wait_for_timeout(scroll_wait_ms)
            if captured and len(captured) == prev_len:
                break

    # ---------- 子类必须实现 ----------
    def fetch(self, from_city: str, to_city: str, dates: List[str],
              from_name: str = "", to_name: str = "") -> List[FlightPrice]:
        raise NotImplementedError

    def login_url(self) -> str:
        """登录引导页 URL，被 --login 模式使用。"""
        raise NotImplementedError

    # ---------- 公共调用入口 ----------
    def safe_fetch(self, from_city: str, to_city: str, dates: List[str],
                   from_name: str = "", to_name: str = "") -> List[FlightPrice]:
        try:
            self.logger.info("[%s] 开始抓取 %s->%s 日期=%s",
                             self.name, from_city, to_city, dates)
            results = self.fetch(from_city, to_city, dates,
                                 from_name=from_name, to_name=to_name) or []
            self.logger.info("[%s] 抓取完成，得到 %d 条记录", self.name, len(results))
            return results
        except Exception as e:
            self.logger.exception("[%s] 抓取失败: %s", self.name, e)
            return []

    # ---------- 登录模式 ----------
    def interactive_login(self):
        """打开可见浏览器引导用户登录，按回车后保存会话退出。"""
        url = self.login_url()
        self.logger.info("[%s] 启动登录浏览器：%s", self.name, url)
        with self.browser(headless=False) as ctx:
            page = self.new_page(ctx)
            page.goto(url, wait_until="domcontentloaded")
            print()
            print("=" * 60)
            print(f"  请在浏览器里完成 [{self.name}] 登录（手机号验证码等）。")
            print(f"  登录完成后回到这里，按 Enter 保存会话并关闭浏览器。")
            print("=" * 60)
            try:
                input(">>> 完成后按 Enter：")
            except EOFError:
                time.sleep(60)
            self.logger.info("[%s] 会话已保存到 %s", self.name, self.user_data_dir)
