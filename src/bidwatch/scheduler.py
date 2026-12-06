"""排程：晚上尖峰時段每 5 分鐘檢查一次，其他時間每 15 分鐘。

實測社團晚上 6 點到 12 點大約每小時 15 篇新貼文，競標和直購也集中在晚上，
所以晚上看得比較勤；其他時間放慢，降低帳號被 FB 限制的風險。
每次檢查會隨機晚 0～60 秒，不要每次都剛好整點。
另外每分鐘檢查一次有沒有到期的 Telegram 提醒（行事曆失敗時的備案）。
"""

from __future__ import annotations

from datetime import datetime, timedelta


def parse_hours(expr: str) -> set[int]:
    """把 "19-23" 或 "8,12,19-23" 轉成 {19, 20, 21, 22, 23}。"""
    hours: set[int] = set()
    for part in expr.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            start, end = (int(x) for x in part.split("-"))
            hours.update(range(start, end + 1))
        else:
            hours.add(int(part))
    if not hours or min(hours) < 0 or max(hours) > 23:
        raise ValueError(f"PEAK_HOURS 格式不對：{expr}")
    return hours


def other_hours(peak_expr: str) -> str:
    return ",".join(str(h) for h in sorted(set(range(24)) - parse_hours(peak_expr)))


def build_scheduler(cfg, agent):
    from apscheduler.schedulers.blocking import BlockingScheduler
    from apscheduler.triggers.cron import CronTrigger

    from .config import TZ

    sched = BlockingScheduler(timezone=TZ)
    job_options = {"max_instances": 1, "coalesce": True, "misfire_grace_time": 120}
    sched.add_job(
        agent.run_cycle,
        CronTrigger(hour=cfg.peak_hours, minute=f"*/{cfg.peak_interval_min}", timezone=TZ, jitter=60),
        id="check_peak",
        **job_options,
    )
    normal = other_hours(cfg.peak_hours)
    if normal:
        sched.add_job(
            agent.run_cycle,
            CronTrigger(hour=normal, minute=f"*/{cfg.normal_interval_min}", timezone=TZ, jitter=60),
            id="check_normal",
            **job_options,
        )
    sched.add_job(agent.send_due_reminders, "interval", minutes=1, id="reminders", **job_options)
    # 啟動後 10 秒先檢查一次
    sched.add_job(agent.run_cycle, "date", run_date=datetime.now(TZ) + timedelta(seconds=10), id="check_first")
    return sched
