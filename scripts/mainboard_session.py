"""Resolve GitHub triggers before accessing any credentials or market data."""
from datetime import datetime
import os
from zoneinfo import ZoneInfo


SCHEDULES = {
    "40 3 * * 1-5": "noon",
    "12 4 * * 1-5": "noon",
    "30 7 * * 1-5": "close",
    "18 8 * * 1-5": "close",
}


def resolve(event, cron, selection, now):
    if event == "workflow_dispatch":
        return selection
    if event != "schedule":
        raise ValueError("Unexpected trigger")
    # Scheduled runs can carry the manual form's default selection.
    slot = SCHEDULES.get(" ".join(cron.split()))
    if slot:
        return slot
    # Missing schedule metadata must never default an intraday run to close.
    if 1130 <= now.hour * 100 + now.minute < 1300:
        return "noon"
    if now.hour >= 15:
        return "close"
    raise ValueError("Unknown schedule outside both market windows")


if __name__ == "__main__":
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    event = os.environ["GITHUB_EVENT_NAME"]
    cron = os.getenv("TRIGGER_CRON", "")
    slot = resolve(event, cron, os.getenv("MANUAL_SESSION", ""), now)
    print(f"Trigger={event} cron={cron!r} Shanghai={now:%F %T} session={slot}")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print(f"session={slot}", file=output)
        print(f"key=mainboard-sent-{now:%Y%m%d}-{slot}", file=output)
