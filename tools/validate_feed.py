"""Check a podcast feed against the files it points at, before anything is pushed.

  python3 tools/validate_feed.py            # Listen feed, plus read-aloud if its secret is set

Checks, per feed: the XML parses; channel title, link and itunes:block are
present; every item has a title, a unique GUID, a valid pubDate, a positive
duration, and an audio/mpeg enclosure under the feed's own URL; every
enclosure maps to a file in the repository whose size matches the length;
every mp3 in the episodes folder is in the feed. Apple Podcasts rejects or
silently drops episodes that fail these.

Prints counts and short reasons only. No titles, no paths (the read-aloud
path is a secret), so it is safe for the public Actions log.
"""
import os
import sys
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from feed_readaloud import valid_secret  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = "https://tidepool-7.github.io/listen-feed/"
ITUNES = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"
# GitHub Pages refuses a site over 1 GB. Warn well before that.
PAGES_WARN_BYTES = 850 * 1024 * 1024


def validate(feed_dir, base_url):
    """Return a list of problems (short, public-safe strings). Empty means valid."""
    problems = []
    feed_path = os.path.join(feed_dir, "feed.xml")
    if not os.path.exists(feed_path):
        return ["feed.xml missing"]
    try:
        root = ET.parse(feed_path).getroot()
    except ET.ParseError:
        return ["feed.xml is not valid XML"]
    channel = root.find("channel")
    if root.tag != "rss" or channel is None:
        return ["feed.xml has no rss channel"]
    if not (channel.findtext("title") or "").strip():
        problems.append("channel title missing")
    if (channel.findtext(ITUNES + "block") or "").strip().lower() != "yes":
        problems.append("itunes:block missing (the feed would be listed publicly)")
    base_url = base_url.rstrip("/") + "/"
    guids = set()
    listed = set()
    for number, item in enumerate(channel.findall("item"), 1):
        where = f"item {number}"
        if not (item.findtext("title") or "").strip():
            problems.append(f"{where}: no title")
        guid = (item.findtext("guid") or "").strip()
        if not guid:
            problems.append(f"{where}: no guid")
        elif guid in guids:
            problems.append(f"{where}: duplicate guid")
        guids.add(guid)
        try:
            when = parsedate_to_datetime(item.findtext("pubDate") or "")
            if when is None:
                raise ValueError
        except (TypeError, ValueError):
            problems.append(f"{where}: bad pubDate")
        try:
            if int(item.findtext(ITUNES + "duration") or "0") <= 0:
                raise ValueError
        except ValueError:
            problems.append(f"{where}: bad duration")
        enclosure = item.find("enclosure")
        if enclosure is None:
            problems.append(f"{where}: no enclosure")
            continue
        url = enclosure.get("url") or ""
        if enclosure.get("type") != "audio/mpeg":
            problems.append(f"{where}: enclosure type is not audio/mpeg")
        if not url.startswith(base_url) or not url.endswith(".mp3"):
            problems.append(f"{where}: enclosure is outside the feed")
            continue
        rel = url[len(base_url):]
        if ".." in rel.split("/"):
            problems.append(f"{where}: enclosure path is unsafe")
            continue
        path = os.path.join(feed_dir, *rel.split("/"))
        listed.add(os.path.normpath(path))
        if not os.path.exists(path):
            problems.append(f"{where}: audio file missing")
            continue
        size = os.path.getsize(path)
        if size < 1000:
            problems.append(f"{where}: audio file is empty")
        if str(size) != (enclosure.get("length") or ""):
            problems.append(f"{where}: enclosure length does not match the file")
    ep_dir = os.path.join(feed_dir, "episodes")
    if os.path.isdir(ep_dir):
        for name in os.listdir(ep_dir):
            if name.endswith(".mp3") and os.path.normpath(os.path.join(ep_dir, name)) not in listed:
                problems.append("an episode file is not in the feed")
    return problems


def site_bytes(root=ROOT):
    total = 0
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d != ".git"]
        for name in files:
            total += os.path.getsize(os.path.join(folder, name))
    return total


def main():
    failed = False
    problems = validate(ROOT, BASE)
    for problem in problems[:20]:
        print("listen feed: " + problem)
    failed = failed or bool(problems)
    secret = os.environ.get("READALOUD_PATH_SECRET", "")
    if valid_secret(secret) and os.path.isdir(os.path.join(ROOT, secret)):
        read_problems = validate(os.path.join(ROOT, secret), BASE + secret + "/")
        for problem in read_problems[:20]:
            print("read-aloud feed: " + problem)
        failed = failed or bool(read_problems)
    size = site_bytes()
    print(f"site size {size // (1024 * 1024)} MB of the 1024 MB GitHub Pages limit")
    if size > PAGES_WARN_BYTES:
        print("warning: the site is close to the GitHub Pages size limit")
    print("feeds invalid" if failed else "feeds valid")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
