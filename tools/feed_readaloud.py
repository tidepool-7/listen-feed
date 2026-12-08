"""Build the unlisted read-aloud feed.

The directory name is the READALOUD_PATH_SECRET. It is not written here.
The feed carries itunes:block, and the directory index asks crawlers not to index it.
Descriptions are a fixed line. Article text is not copied into the feed.
"""
import email.utils
import html
import json
import os
import re
import subprocess
import time

RESERVED = {
    "episodes", "tools", "tests", "prompts", "sources", "state",
    "inbox", "transcripts", ".github", "readaloud",
}


def valid_secret(secret):
    if not secret or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{15,80}", secret):
        return False
    return secret.lower() not in RESERVED and ".." not in secret


def index_html():
    return """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="robots" content="noindex, nofollow">
<meta name="googlebot" content="noindex, nofollow">
<title>Not listed</title>
</head>
<body></body>
</html>
"""


def build(repo_root, secret, base_url, probe=None):
    """Write feed.xml, index.html, and published.json under the secret path.

    Episode mp3 files are already in <secret>/episodes/. Returns the item count.
    """
    if not valid_secret(secret):
        raise RuntimeError("read-aloud path is missing or invalid")
    root = os.path.join(repo_root, secret)
    ep_dir = os.path.join(root, "episodes")
    os.makedirs(ep_dir, exist_ok=True)
    meta_path = os.path.join(root, "published.json")
    meta = {}
    if os.path.exists(meta_path):
        with open(meta_path, encoding="utf-8") as fh:
            meta = json.load(fh)
    titles_path = os.path.join(root, "titles.json")
    titles = {}
    if os.path.exists(titles_path):
        with open(titles_path, encoding="utf-8") as fh:
            titles = json.load(fh)
    items = []
    for name in sorted(os.listdir(ep_dir)):
        if not name.endswith(".mp3"):
            continue
        slug = name[:-4]
        path = os.path.join(ep_dir, name)
        if probe is None:
            dur = _probe(path)
        else:
            dur = probe(path)
        if slug not in meta:
            meta[slug] = time.time() + len(meta)
        title = titles.get(slug) or slug.replace("-", " ")
        items.append((meta[slug], slug, title, os.path.getsize(path), int(dur)))
    with open(meta_path, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=1)
        fh.write("\n")
    items.sort(reverse=True)
    base = base_url.rstrip("/") + "/"
    show = base + secret + "/"
    cover = show + "cover.jpg"
    escape = html.escape
    out = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" '
        'xmlns:googleplay="http://www.google.com/schemas/play-podcasts/1.0" '
        'xmlns:content="http://purl.org/rss/1.0/modules/content/">',
        "<channel>",
        "<title>Andrew's Read-Aloud</title>",
        f"<link>{escape(show)}</link>",
        "<language>en-ca</language>",
        "<description>Personal read-aloud. Not listed.</description>",
        "<itunes:author>Andrew's Read-Aloud</itunes:author>",
        "<itunes:explicit>false</itunes:explicit>",
        "<itunes:block>Yes</itunes:block>",
        "<googleplay:block>yes</googleplay:block>",
        # Show art sits beside this feed. The Listen cover.jpg is a different show.
        f'<itunes:image href="{escape(cover)}"/>',
        f"<image><url>{escape(cover)}</url><title>Andrew's Read-Aloud</title>"
        f"<link>{escape(show)}</link></image>",
        '<itunes:category text="Society &amp; Culture"/>',
    ]
    for ts, slug, title, size, dur in items:
        url = show + "episodes/" + slug + ".mp3"
        out += [
            "<item>",
            f"<title>{escape(title)}</title>",
            "<description>A read-aloud episode.</description>",
            f'<enclosure url="{escape(url)}" length="{size}" type="audio/mpeg"/>',
            f'<guid isPermaLink="false">readaloud-{escape(slug)}</guid>',
            f"<pubDate>{email.utils.formatdate(ts)}</pubDate>",
            f"<itunes:duration>{dur}</itunes:duration>",
            "<itunes:block>Yes</itunes:block>",
            f'<itunes:image href="{escape(cover)}"/>',
            "</item>",
        ]
    out += ["</channel>", "</rss>", ""]
    with open(os.path.join(root, "feed.xml"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(out))
    with open(os.path.join(root, "index.html"), "w", encoding="utf-8") as fh:
        fh.write(index_html())
    return len(items)


def _probe(path):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
        capture_output=True,
        text=True,
        check=True,
    )
    return float(result.stdout.strip())


def record_source(repo_root, secret, slug, url):
    """Remember the article URL for one read-aloud episode.

    A public article stays on the web, so the URL is the transcript. No article
    text is stored. Mail with no article link is not recorded, and its audio
    is kept until a URL exists.
    """
    if not valid_secret(secret):
        return
    url = (url or "").strip()
    if not url.lower().startswith("http"):
        return
    path = os.path.join(repo_root, secret, "sources.json")
    data = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    data[slug] = url
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)


def add_title(repo_root, secret, slug, title):
    path = os.path.join(repo_root, secret, "titles.json")
    data = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    data[slug] = title
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, ensure_ascii=False)
        fh.write("\n")
