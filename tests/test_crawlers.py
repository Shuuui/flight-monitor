"""爬虫解析与复用机制单元测试（不发起真实网络/浏览器请求）"""
import json
import logging
import unittest
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from crawlers.base import BaseCrawler
from crawlers.fliggy import FliggyCrawler
from crawlers.qunar import QunarCrawler
from crawlers.tongcheng import TongchengCrawler


class _DummyResponse:
    def __init__(self, url: str, body: str, content_type: str = "application/json"):
        self.url = url
        self._body = body
        self.headers = {"content-type": content_type}

    def text(self):
        return self._body


class _DummyPage:
    def __init__(self):
        self.listeners = {}
        self.waits = []
        self.mouse = MagicMock()

    def on(self, event, fn):
        self.listeners.setdefault(event, []).append(fn)

    def remove_listener(self, event, fn):
        if event in self.listeners and fn in self.listeners[event]:
            self.listeners[event].remove(fn)

    def emit(self, event, arg):
        for fn in list(self.listeners.get(event, [])):
            fn(arg)

    def wait_for_timeout(self, ms):
        self.waits.append(ms)


class TestBaseCrawlerTools(unittest.TestCase):
    def setUp(self):
        self.logger = logging.getLogger("test_base")
        self.logger.addHandler(logging.NullHandler())
        self.crawler = BaseCrawler({}, self.logger)

    def test_xhr_collector_filters_binary_and_detaches_listener(self):
        page = _DummyPage()
        with self.crawler.xhr_collector(page, ["book1/flights"]) as captured:
            self.assertEqual(len(page.listeners.get("response", [])), 1)
            page.emit("response", _DummyResponse("https://m.ly.com/book1/flights.png", "bin", "image/png"))
            page.emit("response", _DummyResponse("https://m.ly.com/book1/flights", '{"ok":1}', "application/json"))
            self.assertEqual(len(captured), 1)
            self.assertEqual(captured[0]["text"], '{"ok":1}')

        # 退出上下文后监听已清理，不会泄漏
        self.assertEqual(len(page.listeners.get("response", [])), 0)

    def test_wait_for_xhr_exits_early_when_captured(self):
        page = _DummyPage()
        captured = [{"url": "u", "text": "{}"}]
        self.crawler.wait_for_xhr(page, captured, max_wait_ms=12000, poll_ms=500, settle_scrolls=2, scroll_wait_ms=800)
        # 已有数据时不进 12s 轮询，仅做一次滚动收尾即退出
        self.assertEqual(page.waits, [800])


class TestQunarCrawler(unittest.TestCase):
    def setUp(self):
        self.logger = logging.getLogger("test_qunar")
        self.logger.addHandler(logging.NullHandler())
        self.crawler = QunarCrawler({"delay_min": 0, "delay_max": 0}, self.logger)

    def test_pad_time(self):
        self.assertEqual(QunarCrawler._pad_time("9:30"), "09:30")
        self.assertEqual(QunarCrawler._pad_time("09:30"), "09:30")
        self.assertEqual(QunarCrawler._pad_time("0930"), "09:30")
        self.assertEqual(QunarCrawler._pad_time("930"), "09:30")
        self.assertEqual(QunarCrawler._pad_time("23:05"), "23:05")
        self.assertEqual(QunarCrawler._pad_time(""), "")

    def test_extract_qunar_flights_direct_and_transfer_string(self):
        # 模拟去哪儿半截 JSON + 尾部乱码的字符串 data
        raw_data = (
            '{"prices":['
            '{"code":"8L9890","minPrice":"540"},'
            '{"code":"3U6796|3U6619","minPrice":"680"}'
            '],'
            '"list":['
            '{"binfo":{"airCode":["8L9890"],"depTime":"9:30","arrTime":"11:45",'
            '"totalDuration":"2时15分","name":["新海航｜祥鹏航空8L9890"],"transCity":""}},'
            '{"binfo":{"airCode":["3U6796","3U6619"],"depTime":"07:10","arrTime":"14:20",'
            '"totalDuration":"7时10分","name":["四川航空3U6796"],"transCity":"成都"}}'
            ']}GARBAGE_JS()'
        )
        payload = json.dumps({"ret": True, "data": raw_data})
        flights = QunarCrawler._extract_qunar_flights(payload)
        self.assertEqual(len(flights), 2)
        by_no = {f["flight_no"]: f for f in flights}

        self.assertIn("8L9890", by_no)
        self.assertEqual(by_no["8L9890"]["depart_time"], "09:30")
        self.assertEqual(by_no["8L9890"]["price"], 540.0)
        self.assertEqual(by_no["8L9890"]["airline"], "祥鹏航空")
        self.assertEqual(by_no["8L9890"]["stops"], 0)

        self.assertIn("3U6796/3U6619", by_no)
        self.assertEqual(by_no["3U6796/3U6619"]["price"], 680.0)
        self.assertEqual(by_no["3U6796/3U6619"]["stops"], 1)

    def test_flights_from_dict_transfer_and_time_pad(self):
        obj = {
            "data": {
                "flights": [
                    {
                        "code": "3U6796-3U6619",
                        "minPrice": 710,
                        "binfo": {
                            "airCode": ["3U6796", "3U6619"],
                            "name": ["四川航空3U6796"],
                            "depTime": "8:05",
                            "arrTime": "15:10",
                            "totalDuration": "7时5分",
                            "transCity": "成都",
                        },
                    }
                ]
            }
        }
        flights = QunarCrawler._extract_qunar_flights(json.dumps(obj))
        self.assertEqual(len(flights), 1)
        self.assertEqual(flights[0]["flight_no"], "3U6796/3U6619")
        self.assertEqual(flights[0]["depart_time"], "08:05")
        self.assertEqual(flights[0]["stops"], 1)

    def test_fetch_reuses_single_browser_context_across_dates(self):
        browser_launches = []

        @contextmanager
        def fake_browser():
            browser_launches.append(1)
            ctx = MagicMock()
            yield ctx

        def fake_browser_fetch(fc, tc, date, from_name="", to_name="", get_ctx=None):
            ctx = get_ctx()
            self.assertIsNotNone(ctx)
            return [{"price": 500.0, "flight_no": "CA1234", "depart_time": "08:00"}]

        with patch.object(self.crawler, "browser", fake_browser), \
             patch.object(self.crawler, "_flights_via_httpx", return_value=[]), \
             patch.object(self.crawler, "_flights_via_browser", side_effect=fake_browser_fetch):
            res = self.crawler.fetch("LZO", "BJS", ["2026-09-30", "2026-10-01", "2026-10-02"],
                                     from_name="泸州", to_name="北京")
        self.assertEqual(len(res), 3)
        self.assertEqual(len(browser_launches), 1)


class TestFliggyCrawler(unittest.TestCase):
    def setUp(self):
        self.logger = logging.getLogger("test_fliggy")
        self.logger.addHandler(logging.NullHandler())
        self.crawler = FliggyCrawler({"delay_min": 0, "delay_max": 0, "rate_limit": False}, self.logger)

    def test_parse_offers_filters_ads_and_scales_fen(self):
        raw = {
            "ret": ["SUCCESS::调用成功"],
            "data": {
                "success": True,
                "lowestPrice": 540,
                "items": [
                    {
                        "itemType": "ECONOMY_RECOMMEND",
                        "data": [{
                            "priceInfo": {"adultPrice": 36900},
                            "flightInfos": [{"flightSegments": [{"marketingFlightNo": "FAKE1"}]}],
                        }],
                    },
                    {
                        "itemType": "FLIGHT_TRANSFER",
                        "data": [{
                            "priceInfo": {"adultPrice": 54000},
                            "flightInfos": [{
                                "depTime": "2026-09-30 08:15:00",
                                "arrTime": "2026-09-30 14:30:00",
                                "duration": 375,
                                "transferCount": 1,
                                "flightSegments": [
                                    {"marketingFlightNo": "3U6796", "marketingAirlineName": "四川航空"},
                                    {"marketingFlightNo": "3U6619", "marketingAirlineName": "四川航空"},
                                ],
                            }],
                        }],
                    },
                ],
            },
        }
        offers = FliggyCrawler._parse_offers(raw)
        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0]["flight_no"], "3U6796/3U6619")
        self.assertEqual(offers[0]["price"], 540.0)
        self.assertEqual(offers[0]["transfer_count"], 1)

    def test_fetch_reuses_client_and_stops_on_block(self):
        calls = []

        def fake_hoop(fc, tc, date, client=None):
            calls.append((date, id(client)))
            if date == "2026-09-30":
                return {"data": {"success": True}}, [{"flight_no": "CA1", "price": 500.0, "depart_time": "08:00"}], False
            # 第二天命中风控，应立刻终止，不再请求第三天
            return None, [], True

        with patch.object(self.crawler, "_hoop", side_effect=fake_hoop):
            res = self.crawler.fetch("LZO", "BJS", ["2026-09-30", "2026-10-01", "2026-10-02"])

        self.assertEqual(len(res), 1)
        self.assertEqual(len(calls), 2)
        # 两次调用共享同一个 httpx.Client 实例
        self.assertEqual(calls[0][1], calls[1][1])


class TestTongchengCrawler(unittest.TestCase):
    def test_extract_flights_filters_sold_out(self):
        captured = [{
            "url": "https://m.ly.com/flightbffv2/book1/flights",
            "text": json.dumps({
                "data": {
                    "fl": [
                        {
                            "fn": "CZ3456",
                            "asn": "南方航空",
                            "dst": "09:00",
                            "ast": "11:20",
                            "td": "2h20m",
                            "lps": [
                                {"atp": "300", "brs": [{"al": 0}]},   # 无票诱饵价，应过滤
                                {"atp": "520", "brs": [{"al": -1}]},  # 充足余票
                            ],
                        }
                    ]
                }
            }),
        }]
        flights = TongchengCrawler._extract_flights(captured)
        self.assertEqual(len(flights), 1)
        self.assertEqual(flights[0]["price"], 520.0)
        self.assertEqual(flights[0]["duration_minutes"], 140)
        self.assertEqual(flights[0]["stops"], 0)


class TestProxyAndBlockState(unittest.TestCase):
    def setUp(self):
        self.logger = logging.getLogger("test_proxy")
        self.logger.addHandler(logging.NullHandler())

    def test_proxy_parsing(self):
        c = BaseCrawler({"proxy": "http://u:p%40ss@host.example:3128"}, self.logger)
        self.assertEqual(c.playwright_proxy, {
            "server": "http://host.example:3128",
            "username": "u",
            "password": "p@ss",
        })
        self.assertEqual(c.http_proxy(), "http://u:p%40ss@host.example:3128")

    def test_no_proxy_means_none(self):
        c = BaseCrawler({}, self.logger)
        self.assertIsNone(c.playwright_proxy)
        self.assertIsNone(c.http_proxy())

    def test_blocked_round_skips_remaining_dates(self):
        crawler = FliggyCrawler(
            {"delay_min": 0, "delay_max": 0, "rate_limit": False}, self.logger)
        dates_called = []

        def fake_hoop(fc, tc, date, client=None):
            dates_called.append(date)
            crawler.mark_blocked("模拟风控")
            return None, [], True

        with patch.object(crawler, "_hoop", side_effect=fake_hoop):
            crawler.fetch("LZO", "BJS", ["2026-09-30", "2026-10-01", "2026-10-02"])

        self.assertEqual(dates_called, ["2026-09-30"])
        self.assertTrue(crawler.is_blocked())

    def test_looks_like_challenge_detects_waf_page(self):
        page = MagicMock()
        page.content.return_value = "<html>请稍后再试 访问过于频繁</html>"
        self.assertTrue(BaseCrawler.looks_like_challenge(page))
        page.content.return_value = "<html><div>航班列表</div></html>"
        self.assertFalse(BaseCrawler.looks_like_challenge(page))


if __name__ == "__main__":
    unittest.main()
