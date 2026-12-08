"""Apply the "published" Gmail labels after the audio is safely pushed.

nightly.py writes them to LABEL_ACTIONS_PATH instead of labeling at once.
This runs only after a successful push. If the push failed, the mail stays
unlabeled, the request is still in the queue, and the next run makes it again
(titles already on the feed are skipped, so nothing is published twice).

Counts only in the log.
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from gmail_client import GmailClient, GmailError  # noqa: E402
from logutil import log  # noqa: E402


def apply(actions, gmail):
    done = failed = 0
    for action in actions:
        how = action.get("how")
        uid = action.get("uid")
        if not uid:
            continue
        for attempt in range(3):
            try:
                if how == "listen_published":
                    gmail.mark_listen_published(uid)
                elif how == "readaloud_published":
                    gmail.mark_readaloud_published(uid)
                else:
                    break
                done += 1
                break
            except GmailError:
                if attempt == 2:
                    failed += 1
                else:
                    time.sleep(5 * (attempt + 1))
    return done, failed


def main():
    path = os.environ.get("LABEL_ACTIONS_PATH", "")
    if not path or not os.path.exists(path):
        log("labels: nothing to apply")
        return 0
    with open(path, encoding="utf-8") as fh:
        actions = json.load(fh)
    gmail = GmailClient(os.environ.get("GMAIL_ADDRESS", ""), os.environ.get("GMAIL_APP_PASSWORD", ""))
    done, failed = apply(actions, gmail)
    log(f"labels applied {done} failed {failed}")
    # A label that failed is harmless: the title is on the feed now, so the
    # next run drops that mail as already published.
    return 0


if __name__ == "__main__":
    sys.exit(main())
