"""机票价格监控 主入口

默认采用单次执行模式（跑完一轮抓取并合并汇总推送后即退出），适合配合 crontab / 计划任务触发：
    python3 main.py                # 立即跑一轮后退出（推荐用 crontab 定时调用）
    python3 main.py -c other.yaml  # 指定配置文件
    python3 main.py --daemon       # 可选：启用内置定时调度常驻运行

crontab 示例（每天 09:00 和 21:00 各跑一轮）：
    0 9,21 * * * cd /path/to/flight-monitor && /path/to/.venv/bin/python main.py >> logs/cron.log 2>&1
"""
import argparse
import os
import sys
from datetime import date as date_cls
from pathlib import Path
from typing import Optional, Tuple

import yaml

from core.cities import resolve_city_name
from core.logger import setup_logger
from core.models import Route
from core.storage import PriceStorage
from core.alerter import Alerter
from core.notifier import build_notifier
from crawlers import REGISTRY


def load_config(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def build_routes(cfg: dict):
    routes = []
    for r in cfg.get("routes", []):
        # 单条航线只有显式配置时才覆盖全局 alert 条件（0/-1 表示明确不限），
        # 未配置则保持 None 继承全局值。
        threshold = (
            float(r["alert_threshold"])
            if "alert_threshold" in r and r["alert_threshold"] is not None
            else None
        )
        max_dur = (
            int(r["max_duration_minutes"])
            if "max_duration_minutes" in r and r["max_duration_minutes"] is not None
            else None
        )
        max_stops = (
            int(r["max_stops"])
            if "max_stops" in r and r["max_stops"] is not None
            else None
        )
        routes.append(Route(
            from_code=r["from"],
            from_name=resolve_city_name(r["from"], r.get("from_name", "")),
            to_code=r["to"],
            to_name=resolve_city_name(r["to"], r.get("to_name", "")),
            dates=list(r.get("dates", [])),
            alert_threshold=threshold,
            max_duration_minutes=max_dur,
            max_stops=max_stops,
        ))
    return routes


def filter_active_dates(dates: list, today: Optional[str] = None) -> Tuple[list, list]:
    """拆分未过期日期与已过期日期（格式 YYYY-MM-DD 按字典序比较）。"""
    today_str = today or date_cls.today().isoformat()
    active, expired = [], []
    for d in dates:
        ds = str(d).strip()
        if not ds:
            continue
        if len(ds) == 10 and ds[4] == "-" and ds[7] == "-" and ds < today_str:
            expired.append(ds)
        else:
            active.append(ds)
    return active, expired


def make_job(cfg: dict, logger, storage: PriceStorage, alerter: Alerter):
    crawler_cfg = cfg.get("crawler", {})
    out_cfg = cfg.get("output") or {}
    retention_days = int(out_cfg.get("retention_days", 90) or 0)
    platforms = cfg.get("platforms", ["ctrip", "fliggy", "tongcheng"])
    routes = build_routes(cfg)

    crawlers = []
    for name in platforms:
        cls = REGISTRY.get(name)
        if cls is None:
            logger.warning("未知平台: %s，已跳过", name)
            continue
        crawlers.append(cls(crawler_cfg, logger))

    def job():
        logger.info("===== 开始一轮抓取 =====")
        round_results = []
        for route in routes:
            active_dates, expired_dates = filter_active_dates(route.dates)
            if expired_dates:
                logger.info("[过期] %s->%s 跳过已过期日期: %s",
                            route.from_name, route.to_name, ", ".join(expired_dates))
            if not active_dates:
                logger.info("[跳过] %s->%s 没有未过期的出发日期",
                            route.from_name, route.to_name)
                continue
            all_prices = []
            for c in crawlers:
                prices = c.safe_fetch(
                    route.from_code, route.to_code, active_dates,
                    from_name=route.from_name, to_name=route.to_name,
                )
                storage.save_many(prices)
                all_prices.extend(prices)
            round_results.append((route, all_prices))
        if round_results:
            # 整轮所有航线、所有日期的达标结果合并为一条汇总推送
            alerter.check_round(round_results)
        if retention_days > 0:
            deleted = storage.cleanup_old_records(retention_days)
            if deleted:
                logger.info("[清理] 已清理 %d 条超过 %d 天的历史记录",
                            deleted, retention_days)
        logger.info("===== 本轮抓取结束 =====")

    return job


def main():
    ap = argparse.ArgumentParser(description="机票价格监控工具（默认单次执行，配合 crontab 使用）")
    ap.add_argument("-c", "--config", default="config.yaml", help="配置文件路径")
    ap.add_argument("--once", action="store_true",
                    help="单次运行后退出（已是默认行为，保留兼容）")
    ap.add_argument("--daemon", action="store_true",
                    help="常驻模式：使用内置 APScheduler 按 config.yaml 的 schedule 配置定时运行")
    ap.add_argument("--login", metavar="PLATFORM",
                    help="登录指定平台(ctrip/fliggy/tongcheng/qunar)，弹出可见浏览器，登录完成后回车保存会话")
    args = ap.parse_args()

    cfg_path = Path(args.config)
    if not cfg_path.exists():
        print(f"配置文件不存在: {cfg_path}", file=sys.stderr)
        sys.exit(1)
    cfg = load_config(str(cfg_path))

    out = cfg.get("output", {})
    logger = setup_logger(out.get("log_path", "logs/monitor.log"))
    logger.info("flight-monitor 启动（代码版本 %s）",
                os.environ.get("FLIGHT_MONITOR_SHA") or "本地运行")
    storage = PriceStorage(out.get("db_path", "data/prices.db"))
    notifier = build_notifier(cfg.get("notifier"), logger)
    if notifier:
        logger.info("已启用推送: %s", type(notifier).__name__)
    notify_cfg = cfg.get("notifier") or {}
    alert_cfg = cfg.get("alert") or {}
    alerter = Alerter(
        logger,
        notifier=notifier,
        storage=storage,
        push_drop_min=float(notify_cfg.get("push_drop_min", 30)),
        push_rise_min=float(notify_cfg.get("push_rise_min", 50)),
        max_price=float(alert_cfg.get("max_price", 0) or 0),
        max_duration_minutes=int(alert_cfg.get("max_duration_minutes", 0) or 0),
        max_stops=int(alert_cfg.get("max_stops", -1)),
    )

    # ---- 登录模式 ----
    if args.login:
        name = args.login.strip().lower()
        cls = REGISTRY.get(name)
        if cls is None:
            print(f"未知平台: {name}，可选: {list(REGISTRY)}", file=sys.stderr)
            sys.exit(2)
        crawler = cls(cfg.get("crawler", {}), logger)
        crawler.interactive_login()
        return

    job = make_job(cfg, logger, storage, alerter)

    # 默认单次执行模式（适合 crontab / 计划任务触发）
    if not args.daemon or args.once:
        job()
        return

    from core.scheduler import run_scheduler, parse_times

    sched_cfg = cfg.get("schedule", {})
    interval = int(sched_cfg.get("interval_minutes", 30))
    jitter = int(sched_cfg.get("jitter_minutes", 0))
    run_on_start = bool(sched_cfg.get("run_on_start", True))
    times = parse_times(sched_cfg.get("times"))
    if times:
        logger.info("启动每日定时调度，时间点：%s",
                    "、".join(f"{h:02d}:{m:02d}" for h, m in times))
    else:
        logger.info("启动间隔调度，每 %d 分钟一次 (±%d 分钟随机扰动, 首次立即运行=%s)",
                    interval, jitter, run_on_start)
    try:
        run_scheduler(job, interval, run_on_start, jitter_minutes=jitter, times=times)
    except (KeyboardInterrupt, SystemExit):
        logger.info("收到退出信号，停止监控")


if __name__ == "__main__":
    main()
