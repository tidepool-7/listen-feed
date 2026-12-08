"""America/Toronto clock gate for the nightly workflow.

GitHub Actions cron is UTC and does not follow daylight saving time.
7:45 PM in Toronto is 23:45 UTC while daylight time is in effect, and
00:45 UTC while standard time is in effect. The workflow fires at both
hours. This gate keeps only the run that actually lands in the evening
window, with room for a late Actions start.

GitHub does not promise when a scheduled run starts. In December 2026 the
7:45 PM runs started between 11:18 PM and 3:58 AM Toronto time, so a narrow
7:30 to 8:40 PM window threw every scheduled night away. A scheduled run now
counts any time from 7:30 PM until 6 AM. All of those runs share one "night"
(the evening's date), so the 3 a night cap still holds across late and
duplicate runs.
"""
import os
import sys
from datetime import datetime, timedelta

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

# 7:30 PM through 5:59 AM. A late scheduled run still does the night's work.
# The 6:45 PM run (the other season's cron) is still too early and skips.
WINDOW_START = 19 * 60 + 30
WINDOW_END = 6 * 60  # next morning, exclusive
# A run before noon belongs to the previous evening's night.
NIGHT_ROLLOVER_HOUR = 12


def toronto_now(now=None):
    if now is not None:
        return now
    if ZoneInfo is None:
        raise RuntimeError("timezone data unavailable")
    return datetime.now(ZoneInfo("America/Toronto"))


def in_evening_window(dt):
    minutes = dt.hour * 60 + dt.minute
    return minutes >= WINDOW_START or minutes < WINDOW_END


def night_date(dt):
    """The evening a run belongs to. 2 AM on the 8th is the night of the 7th."""
    if dt.hour < NIGHT_ROLLOVER_HOUR:
        return (dt - timedelta(days=1)).date()
    return dt.date()


def gate_decision(event_name, now=None):
    """True when this run should do work."""
    if event_name == "workflow_dispatch":
        return True
    return in_evening_window(toronto_now(now))


def main():
    event = os.environ.get("GITHUB_EVENT_NAME", "")
    run = gate_decision(event)
    line = "run=true\n" if run else "run=false\n"
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(line)
    sys.stdout.write("window open\n" if run else "skip: outside Toronto evening window\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
