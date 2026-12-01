"""基于 APScheduler 的定时调度

两种模式，二选一：
  * times   —— 每天在固定的几个时间点各跑一次（如 ["09:00", "21:00"]），最省请求；
  * interval —— 每隔 N 分钟跑一次，可加随机扰动，适合积累价格走势数据。
配置里同时给了 times 时以 times 为准。
"""
import logging
from datetime import datetime
from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger


def _parse_hhmm(text: str):
    """"09:00" / "9:0" / "0900" -> (9, 0)，非法返回 None。"""
    s = str(text or "").strip().replace("：", ":")
    if not s:
        return None
    if ":" in s:
        parts = s.split(":")
    elif len(s) == 4 and s.isdigit():
        parts = [s[:2], s[2:]]
    else:
        return None
    if len(parts) != 2:
        return None
    try:
        h, m = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return None
    return h, m


def parse_times(raw) -> list:
    """把配置里的时间点列表清洗成 [(h, m), ...]，去重并按时间排序。"""
    if not raw:
        return []
    if isinstance(raw, str):
        raw = [x for x in raw.replace(",", " ").split() if x]
    out = []
    for item in raw:
        hm = _parse_hhmm(item)
        if hm is None:
            logging.getLogger("jipiao").warning("忽略无法识别的推送时间点: %r", item)
            continue
        if hm not in out:
            out.append(hm)
    return sorted(out)


def build_scheduler(job, interval_minutes: int = 0, run_on_start: bool = True,
                    jitter_minutes: int = 0, times=None):
    """构造 APScheduler 调度器与包装后的任务函数（便于测试和启动）。

    times:            [(h, m), ...] 每天固定时间点；非空时忽略 interval_minutes
    interval_minutes: 基础间隔(分钟)
    jitter_minutes:   每次执行额外的随机扰动(±jitter)，降低被识别为定时任务的概率
    """
    sched = BlockingScheduler(timezone="Asia/Shanghai")
    logger = logging.getLogger("jipiao")
    times = list(times or [])

    def wrapped():
        try:
            job()
        except Exception as e:
            logger.exception("任务执行失败: %s", e)

    now = datetime.now(sched.timezone)
    if times:
        # 每个时间点单独建一个 cron job：hour 和 minute 写在一起会变成笛卡尔积
        # （"9,21" + "0,30" 会跑出 09:00/09:30/21:00/21:30 四个时间点）。
        for i, (h, m) in enumerate(times):
            trigger = CronTrigger(hour=h, minute=m, timezone=sched.timezone)
            sched.add_job(
                wrapped,
                trigger=trigger,
                id=f"price_monitor_{i}",
                max_instances=1,
                coalesce=True,
                next_run_time=trigger.get_next_fire_time(None, now),
            )
        desc = "、".join(f"{h:02d}:{m:02d}" for h, m in times)
        logger.info("按每日时间点调度：%s（每天各抓一次并推送）", desc)
    else:
        safe_interval = max(1, int(interval_minutes or 30))
        jitter_sec = None
        if jitter_minutes and jitter_minutes > 0:
            # 保证实际间隔至少为 1 分钟
            max_jitter_sec = max(0, (safe_interval - 1) * 60)
            capped = min(int(jitter_minutes * 60), max_jitter_sec)
            if capped > 0:
                jitter_sec = capped
        trigger = IntervalTrigger(
            minutes=safe_interval,
            jitter=jitter_sec,
            timezone=sched.timezone,
        )
        sched.add_job(
            wrapped,
            trigger=trigger,
            id="price_monitor",
            max_instances=1,
            coalesce=True,
            next_run_time=trigger.get_next_fire_time(None, now),
        )

    return sched, wrapped


def run_scheduler(job, interval_minutes: int = 0, run_on_start: bool = True,
                  jitter_minutes: int = 0, times=None):
    """启动阻塞式定时调度。"""
    logger = logging.getLogger("jipiao")
    if run_on_start:
        logger.info("run_on_start=true，先立即跑一次")
        try:
            job()
        except Exception as e:
            logger.exception("首次任务执行失败: %s", e)

    sched, _ = build_scheduler(
        job,
        interval_minutes=interval_minutes,
        run_on_start=False,
        jitter_minutes=jitter_minutes,
        times=times,
    )
    for j in sched.get_jobs():
        nrt = getattr(j, "next_run_time", None)
        if nrt:
            logger.info("首次计划运行: %s", nrt.strftime("%Y-%m-%d %H:%M:%S"))
    sched.start()
