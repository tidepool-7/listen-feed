"""Commit published audio without printing private paths or text.

Only episodes, the Listen feed files, the quota and seen-set, and the
read-aloud directory (when the path secret is valid) are staged.
"""
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from feed_readaloud import valid_secret
from logutil import log

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _run(args):
    return subprocess.run(
        args,
        cwd=ROOT,
        capture_output=True,
        text=True,
    )


def main():
    add = ["git", "add", "--", "episodes", "titles.json", "feed.xml", "published.json", "state"]
    result = _run(add)
    if result.returncode != 0:
        log("git add failed")
        return 1
    secret = os.environ.get("READALOUD_PATH_SECRET", "")
    if valid_secret(secret) and os.path.isdir(os.path.join(ROOT, secret)):
        result = _run(["git", "add", "--", secret])
        if result.returncode != 0:
            log("git add failed")
            return 1
    quiet = _run(["git", "diff", "--cached", "--quiet"])
    if quiet.returncode == 0:
        log("nothing to publish")
        return 0
    committed = _run([
        "git",
        "-c", "user.name=listen-feed bot",
        "-c", "user.email=listen-feed-bot@users.noreply.github.com",
        "commit", "-q", "-m", "Publish nightly audio",
    ])
    if committed.returncode != 0:
        log("git commit failed")
        return 1
    log("committed nightly audio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
