"""Resolve GitHub triggers before accessing any credentials or market data."""
from datetime import datetime
import os
from zoneinfo import ZoneInfo


SCHEDULES = {
    "40 11 * * 1-5": "noon",
    "12 12 * * 1-5": "noon",
    "30 15 * * 1-5": "close",
    "18 16 * * 1-5": "close",
}


def active_slot(now):
    """Local start windows for automatic runs, including delayed deliveries."""
    if now.weekday() < 5:
        clock = now.hour * 100 + now.minute
        if 1140 <= clock < 1300:
            return "noon"
        if 1530 <= clock < 1800:
            return "close"
    return "skip"


def resolve(event, cron, selection, now):
    if event == "workflow_dispatch":
        return selection
    if event != "schedule":
        raise ValueError("Unexpected trigger")
    # A cron label identifies the intended session, not the actual start time.
    current = active_slot(now)
    cron = " ".join(cron.split())
    if not cron:
        return current
    if SCHEDULES.get(cron) != current:
        return "skip"
    minute, hour = map(int, cron.split()[:2])
    return current if (now.hour, now.minute) >= (hour, minute) else "skip"


if __name__ == "__main__":
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    event = os.environ["GITHUB_EVENT_NAME"]
    cron = os.getenv("TRIGGER_CRON", "")
    slot = resolve(event, cron, os.getenv("MANUAL_SESSION", ""), now)
    print(f"Trigger={event} cron={cron!r} Shanghai={now:%F %T} session={slot}")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print(f"session={slot}", file=output)
        if slot in ("noon", "close"):
            print(f"key=mainboard-sent-{now:%Y%m%d}-{slot}", file=output)
