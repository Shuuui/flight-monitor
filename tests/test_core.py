"""核心模块单元测试：models / cities / alerter / storage / scheduler / main"""
import logging
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta

from core.alerter import Alerter, dedupe_cross_platform
from core.cities import resolve_city_name
from core.models import FlightPrice, Route, duration_from_times, parse_duration, resolve_duration
from core.scheduler import build_scheduler, parse_times
from core.storage import PriceStorage
from main import build_routes, filter_active_dates


class TestModelsAndCities(unittest.TestCase):
    def test_flight_key_includes_date(self):
        p1 = FlightPrice("fliggy", "SZX", "KMG", "2026-09-30", 500, flight_no="ca 1234", depart_time="08:00")
        p2 = FlightPrice("fliggy", "SZX", "KMG", "2026-10-01", 600, flight_no="CA1234", depart_time="08:00")
        self.assertEqual(p1.flight_key, "2026-09-30|CA1234@08:00")
        self.assertNotEqual(p1.flight_key, p2.flight_key)

    def test_flight_key_empty_without_flight_no(self):
        p = FlightPrice("ctrip", "SZX", "KMG", "2026-09-30", 500)
        self.assertEqual(p.flight_key, "")

    def test_parse_and_resolve_duration(self):
        self.assertEqual(parse_duration("2h35m"), 155)
        self.assertEqual(parse_duration("2时15分"), 135)
        self.assertEqual(parse_duration("1天2时"), 1560)
        self.assertEqual(parse_duration("155"), 155)
        self.assertEqual(duration_from_times("22:30", "01:10"), 160)
        # 平台时长明显小于起降时差，按起降时刻纠正
        self.assertEqual(resolve_duration("08:00", "11:00", 60), 180)
        # 平台时长大于起降时差（跨天中转），保留平台值
        self.assertEqual(resolve_duration("08:00", "10:00", 1560), 1560)

    def test_resolve_city_name(self):
        self.assertEqual(resolve_city_name("LZO"), "泸州")
        self.assertEqual(resolve_city_name("LZO", "LZO"), "泸州")
        self.assertEqual(resolve_city_name("SZX", "深圳宝安"), "深圳宝安")
        self.assertEqual(resolve_city_name("XXX"), "XXX")


class TestAlerter(unittest.TestCase):
    def setUp(self):
        self.logger = logging.getLogger("test_alerter")
        self.logger.addHandler(logging.NullHandler())

    def test_dedupe_preserves_different_dates(self):
        prices = [
            FlightPrice("fliggy", "LZO", "BJS", "2026-09-30", 500, flight_no="CA1234", depart_time="08:00", duration_minutes=150),
            FlightPrice("fliggy", "LZO", "BJS", "2026-10-01", 650, flight_no="CA1234", depart_time="08:00", duration_minutes=150),
            FlightPrice("qunar", "LZO", "BJS", "2026-10-01", 620, flight_no="CA1234", depart_time="08:00", duration_minutes=150),
        ]
        merged = dedupe_cross_platform(prices)
        self.assertEqual(len(merged), 2)
        by_date = {p.depart_date: p for p in merged}
        self.assertEqual(by_date["2026-09-30"].price, 500)
        self.assertEqual(by_date["2026-10-01"].price, 620)
        self.assertEqual(by_date["2026-10-01"].platform, "qunar")

    def test_dedupe_backfills_missing_duration_from_cluster(self):
        prices = [
            FlightPrice("fliggy", "SZX", "KMG", "2026-09-25", 480, flight_no="CZ3456", depart_time="09:00", duration_minutes=0),
            FlightPrice("tongcheng", "SZX", "KMG", "2026-09-25", 500, airline="南方航空", flight_no="CZ3456",
                        depart_time="09:00", arrive_time="11:20", duration_minutes=140, stops=0),
        ]
        merged = dedupe_cross_platform(prices)
        self.assertEqual(len(merged), 1)
        winner = merged[0]
        self.assertEqual(winner.platform, "fliggy")
        self.assertEqual(winner.price, 480)
        self.assertEqual(winner.duration_minutes, 140)
        self.assertEqual(winner.airline, "南方航空")
        self.assertEqual(winner.arrive_time, "11:20")

        # 补全时长后，不应被时长过滤器误杀
        alerter = Alerter(self.logger, max_price=600, max_duration_minutes=180)
        route = Route("SZX", "深圳", "KMG", "昆明", ["2026-09-25"])
        passed = alerter._filter(route, merged, alerter._effective_max_price(route))
        self.assertEqual(len(passed), 1)

    def test_route_zero_overrides_global_limits(self):
        alerter = Alerter(self.logger, max_price=600, max_duration_minutes=180, max_stops=0)
        p = FlightPrice("fliggy", "SZX", "KMG", "2026-09-25", 900, flight_no="MU1111",
                        depart_time="10:00", duration_minutes=300, stops=1)
        # 继承全局 -> 被过滤
        route_inherit = Route("SZX", "深圳", "KMG", "昆明", ["2026-09-25"])
        self.assertEqual(alerter._filter(route_inherit, [p], alerter._effective_max_price(route_inherit)), [])

        # 显式设 0 / -1 -> 解除全局限制
        route_override = Route("SZX", "深圳", "KMG", "昆明", ["2026-09-25"],
                               alert_threshold=0, max_duration_minutes=0, max_stops=-1)
        passed = alerter._filter(route_override, [p], alerter._effective_max_price(route_override))
        self.assertEqual(len(passed), 1)

    def test_day_suffix_with_and_without_duration(self):
        p_overnight_unknown = FlightPrice("qunar", "SZX", "KMG", "2026-09-25", 500,
                                          depart_time="21:15", arrive_time="09:25", duration_minutes=0)
        self.assertEqual(Alerter._day_suffix(p_overnight_unknown), "+1天")

        p_sameday_unknown = FlightPrice("qunar", "SZX", "KMG", "2026-09-25", 500,
                                        depart_time="08:00", arrive_time="10:30", duration_minutes=0)
        self.assertEqual(Alerter._day_suffix(p_sameday_unknown), "")

        p_two_days = FlightPrice("fliggy", "SZX", "KMG", "2026-09-25", 500,
                                 depart_time="21:15", arrive_time="09:25", duration_minutes=2170)
        self.assertEqual(Alerter._day_suffix(p_two_days), "+2天")

    def test_qunar_view_url_is_percent_encoded(self):
        alerter = Alerter(self.logger)
        route = Route("LZO", "泸州", "BJS", "北京", ["2026-09-30"])
        url = alerter._build_view_url(route, "2026-09-30", "qunar")
        self.assertIn("depCity=%E6%B3%B8%E5%B7%9E", url)
        self.assertIn("arrCity=%E5%8C%97%E4%BA%AC", url)
        self.assertNotIn("泸州", url)

    def test_should_push_debounce(self):
        alerter = Alerter(self.logger, push_drop_min=30, push_rise_min=50)
        self.assertTrue(alerter._should_push(500, None)[0])
        self.assertFalse(alerter._should_push(480, 500)[0])
        self.assertTrue(alerter._should_push(470, 500)[0])
        self.assertFalse(alerter._should_push(540, 500)[0])
        self.assertTrue(alerter._should_push(550, 500)[0])


class TestStorage(unittest.TestCase):
    def test_batch_save_wal_and_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "prices.db")
            st = PriceStorage(db_path)

            # WAL 模式应已启用
            con = sqlite3.connect(db_path)
            mode = con.execute("PRAGMA journal_mode").fetchone()[0]
            con.close()
            self.assertEqual(mode.lower(), "wal")

            old_ts = (datetime.now() - timedelta(days=100)).strftime("%Y-%m-%d %H:%M:%S")
            new_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            st.save_many([
                FlightPrice("fliggy", "SZX", "KMG", "2026-09-25", 500, fetched_at=old_ts),
                FlightPrice("qunar", "SZX", "KMG", "2026-09-25", 520, fetched_at=new_ts),
            ])
            st.save_many([])  # 空列表不应报错

            deleted = st.cleanup_old_records(keep_days=90)
            self.assertEqual(deleted, 1)

            con = sqlite3.connect(db_path)
            cnt = con.execute("SELECT COUNT(*) FROM flight_prices").fetchone()[0]
            con.close()
            self.assertEqual(cnt, 1)

            # alert_state 读写
            self.assertIsNone(st.get_alert_state("SZX-KMG-2026-09-25"))
            st.set_alert_state("SZX-KMG-2026-09-25", 499.0)
            self.assertEqual(st.get_alert_state("SZX-KMG-2026-09-25"), 499.0)


class TestSchedulerAndMain(unittest.TestCase):
    def test_parse_times(self):
        self.assertEqual(parse_times(["21:00", "9:0", "0900", "bad", "25:00"]), [(9, 0), (21, 0)])

    def test_interval_scheduler_has_valid_next_run_time(self):
        # 无扰动 + run_on_start=False，之前会被 next_run_time=None 永久暂停
        sched, _ = build_scheduler(lambda: None, interval_minutes=30, run_on_start=False, jitter_minutes=0)
        jobs = sched.get_jobs()
        self.assertEqual(len(jobs), 1)
        self.assertIsNotNone(jobs[0].next_run_time)

        # 带扰动且 jitter >= interval 时不应崩溃且有有效触发时间
        sched2, _ = build_scheduler(lambda: None, interval_minutes=10, run_on_start=False, jitter_minutes=15)
        jobs2 = sched2.get_jobs()
        self.assertEqual(len(jobs2), 1)
        self.assertIsNotNone(jobs2[0].next_run_time)
        self.assertEqual(jobs2[0].trigger.jitter, 9 * 60)

    def test_times_scheduler_creates_distinct_jobs(self):
        sched, _ = build_scheduler(lambda: None, times=[(9, 0), (21, 30)])
        jobs = sched.get_jobs()
        self.assertEqual(len(jobs), 2)
        for j in jobs:
            self.assertIsNotNone(j.next_run_time)

    def test_build_routes_and_filter_active_dates(self):
        cfg = {
            "routes": [
                {"from": "LZO", "to": "BJS", "dates": ["2026-09-30"], "alert_threshold": 0},
                {"from": "SZX", "to": "KMG", "dates": ["2026-10-01"]},
            ]
        }
        routes = build_routes(cfg)
        self.assertEqual(routes[0].from_name, "泸州")
        self.assertEqual(routes[0].to_name, "北京")
        self.assertEqual(routes[0].alert_threshold, 0.0)
        self.assertIsNone(routes[1].alert_threshold)
        self.assertIsNone(routes[1].max_duration_minutes)

        active, expired = filter_active_dates(["2026-11-30", "2026-12-01", "2026-12-05"], today="2026-12-01")
        self.assertEqual(active, ["2026-12-01", "2026-12-05"])
        self.assertEqual(expired, ["2026-11-30"])


if __name__ == "__main__":
    unittest.main()
