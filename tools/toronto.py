"""America/Toronto clock gate for the nightly workflow.

GitHub Actions cron is UTC and does not follow daylight saving time.
7:45 PM in Toronto is 23:45 UTC while daylight time is in effect, and
00:45 UTC while standard time is in effect. The workflow fires at both
hours. This gate keeps only the run that actually lands in the evening
window, with room for a late Actions start.

GitHub does not promise when a scheduled run starts. In December 2026 the
7:45 PM runs started between 11:18 PM and 3:58 AM Toronto time, so a narrow
7:30 to 8:40 PM window threw every scheduled night away. The window was then
widened to 7:30 PM until 6 AM, but on Dec 10 all three runs started between
6:35 AM and 11:50 AM and every one skipped, so nothing was published.

A run now does its work whatever time it starts. All runs between noon and
the next noon share one "night" (see night_date), so the nightly caps still
hold across late, early and duplicate runs. in_evening_window is kept for
reference only.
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
    """True when this run should do work. Always true: a late run must never be thrown away.

    The per-night caps (shared by every run of one night) keep extra runs from
    publishing more.
    """
    return True


def main():
    event = os.environ.get("GITHUB_EVENT_NAME", "")
    run = gate_decision(event)
    line = "run=true\n" if run else "run=false\n"
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(line)
    sys.stdout.write("run: night of " + night_date(toronto_now()).isoformat() + "\n" if run else "skip\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
