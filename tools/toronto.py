"""America/Toronto clock gate for the nightly workflow.

GitHub Actions cron is UTC and does not follow daylight saving time.
7:45 PM in Toronto is 23:45 UTC while daylight time is in effect, and
00:45 UTC while standard time is in effect. The workflow fires at both
hours. This gate keeps only the run that actually lands in the evening
window, with room for a late Actions start.
"""
import os
import sys
from datetime import datetime

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

# 7:30 PM through 8:40 PM. The 7:45 PM run still counts if Actions is late.
# 8:45 PM is the other season's cron and must not pass.
WINDOW_START = 19 * 60 + 30
WINDOW_END = 20 * 60 + 40


def toronto_now(now=None):
    if now is not None:
        return now
    if ZoneInfo is None:
        raise RuntimeError("timezone data unavailable")
    return datetime.now(ZoneInfo("America/Toronto"))


def in_evening_window(dt):
    minutes = dt.hour * 60 + dt.minute
    return WINDOW_START <= minutes <= WINDOW_END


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
