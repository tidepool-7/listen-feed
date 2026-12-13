"""Daily read-aloud picks from Challies "A La Carte". No AI, no cost.

Two jobs, both off unless the repository variable PICKS_ENABLED is "true":

  post     Read today's A La Carte post from the Challies RSS feed, keep the
           Recommended Reading, Reader Recommendations and What I'm Enjoying
           links, and file one "Read-aloud picks: Dec 14"
           mail in this mailbox under the "Challies picks" label. It is filed
           read and out of the inbox, so the phone does not ping. One mail a
           day at most.

  replies  Find the owner's replies to a picks mail ("1 3" or "1, 3"). For each
           number, file one ordinary "Read-aloud request: <title>" mail whose
           body is only the link. The nightly run already reads those. The
           reply is then labelled Read-aloud-published so it is used once.

Nothing here sends mail to anyone. Both jobs only write into the same mailbox.
"""
import argparse
import html
import os
import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

FEED_URL = "https://www.challies.com/feed/"
PICKS_LABEL = "Challies picks"
PICKS_PREFIX = "Read-aloud picks:"
REQUEST_PREFIX = "Read-aloud request:"
DONE_LABEL = "Read-aloud-published"
SECTIONS = ("recommended reading", "reader recommendations", "enjoying")
MAX_PICKS = 10
BLURB_WORDS = 14
MAX_REPLY_PICKS = 6
PAYWALLED = (
    "nytimes.com", "wsj.com", "ft.com", "economist.com", "newyorker.com",
    "theatlantic.com", "washingtonpost.com", "thetimes.co.uk", "telegraph.co.uk",
    "bloomberg.com",
)
SKIP_HOSTS = ("challies.com",)
QUERY_REPLIES = f'subject:"Re: {PICKS_PREFIX}" -label:{DONE_LABEL}'


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _host(url):
    host = (urlparse(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def _host_matches(host, domains):
    return any(host == d or host.endswith("." + d) for d in domains)


def short_date(day):
    return f"{day.strftime('%b')} {day.day}"


# ---------------------------------------------------------------- feed


def alacarte_from_feed(xml_text, day):
    """The HTML of the A La Carte post published on `day` (Toronto), or ""."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return ""
    zone = _toronto_zone()
    for node in root.iter():
        if _local(node.tag) != "item":
            continue
        title = body = ""
        published = None
        for child in list(node):
            name = _local(child.tag)
            if name == "title":
                title = "".join(child.itertext()).strip()
            elif name == "pubDate" and child.text:
                try:
                    published = parsedate_to_datetime(child.text)
                except (TypeError, ValueError, OverflowError):
                    published = None
            elif name == "encoded":
                body = "".join(child.itertext())
        if "a la carte" not in html.unescape(title).lower():
            continue
        if published is None:
            continue
        local = published.astimezone(zone)
        if local.date() == day:
            return body
    return ""


def _toronto_zone():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("America/Toronto")
    except Exception:  # pragma: no cover
        from datetime import timezone, timedelta
        return timezone(timedelta(hours=-5))


# ---------------------------------------------------------------- post body


class _SectionLinks(HTMLParser):
    """Collect picks inside the wanted h2 sections only.

    Weekday posts open each paragraph with the article's bold link, then a
    short note. Weekend posts put one or more bold links in the middle of a
    longer paragraph. A paragraph that opens with a link gives one pick. Any
    other paragraph gives one pick per bold link, with the paragraph's opening
    words as the note.
    """

    def __init__(self, sections):
        super().__init__(convert_charrefs=True)
        self.sections = sections
        self.in_h2 = False
        self.h2_text = []
        self.active = False
        self.in_p = False
        self.p_text = []
        self.links = []  # [href, text, bold, opens_paragraph]
        self.link = None
        self.bold_depth = 0
        self.entries = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "h2":
            self.in_h2 = True
            self.h2_text = []
        elif tag == "p" and self.active:
            self.in_p = True
            self.p_text = []
            self.links = []
            self.link = None
            self.bold_depth = 0
        elif tag in ("strong", "b") and self.in_p:
            self.bold_depth += 1
            if self.link is not None:
                self.link[2] = True
        elif tag == "a" and self.in_p and self.link is None:
            opens = not "".join(self.p_text).strip()
            self.link = [attrs.get("href") or "", "", self.bold_depth > 0, opens]
            self.links.append(self.link)

    def handle_endtag(self, tag):
        if tag == "h2" and self.in_h2:
            self.in_h2 = False
            text = " ".join("".join(self.h2_text).split()).lower()
            self.active = any(name in text for name in self.sections)
        elif tag in ("strong", "b") and self.in_p:
            self.bold_depth = max(0, self.bold_depth - 1)
        elif tag == "a" and self.link is not None:
            self.link[1] = " ".join(self.link[1].split())
            self.link = None
        elif tag == "p" and self.in_p:
            self.in_p = False
            self._finish_paragraph()

    def _finish_paragraph(self):
        text = " ".join("".join(self.p_text).split())
        links = [l for l in self.links if l[0] and l[1]]
        if not links:
            return
        first = links[0]
        if first[3]:
            title = first[1]
            blurb = text[len(title):] if text.startswith(title) else text
            self.entries.append({"url": first[0].strip(), "title": title.strip(" .:"),
                                 "blurb": blurb.strip(" .,;:-|\u2014\u2013")})
            return
        for href, title, bold, _ in links:
            if bold:
                self.entries.append({"url": href.strip(), "title": title.strip(" .:"),
                                     "blurb": text.strip(" .,;:-|\u2014\u2013")})

    def handle_data(self, data):
        if self.in_h2:
            self.h2_text.append(data)
        if self.in_p:
            self.p_text.append(data)
            if self.link is not None:
                self.link[1] += data


def shorten(text, words=BLURB_WORDS):
    parts = text.split()
    if len(parts) <= words:
        return " ".join(parts)
    return " ".join(parts[:words]).rstrip(",;:.!?") + "..."


def parse_picks(post_html, sections=SECTIONS, limit=MAX_PICKS):
    """Ordered picks: dicts with url, title, site, blurb, paywall."""
    parser = _SectionLinks(sections)
    parser.feed(post_html or "")
    parser.close()
    picks, seen = [], set()
    for entry in parser.entries:
        url = entry["url"]
        if not url.startswith(("https://", "http://")):
            continue
        host = _host(url)
        if not host or _host_matches(host, SKIP_HOSTS):
            continue
        lowered = (entry["title"] + " " + entry["blurb"]).lower()
        if "sponsor" in lowered:
            continue
        key = url.split("#", 1)[0].rstrip("/")
        if key in seen:
            continue
        seen.add(key)
        picks.append({
            "url": url,
            "title": entry["title"],
            "site": host,
            "blurb": shorten(entry["blurb"]),
            "paywall": _host_matches(host, PAYWALLED),
        })
        if len(picks) >= limit:
            break
    return picks


def picks_body(picks):
    lines = ["Today's picks from Challies A La Carte.", ""]
    for number, pick in enumerate(picks, 1):
        note = " (maybe paywalled)" if pick["paywall"] else ""
        lines.append(f"{number}. {pick['title']} ({pick['site']}){note}")
        if pick["blurb"]:
            lines.append(f"   {pick['blurb']}")
        lines.append(f"   {pick['url']}")
        lines.append("")
    lines.append("Reply with the numbers you want read aloud, like: 1 3")
    return "\n".join(lines) + "\n"


def picks_subject(day):
    return f"{PICKS_PREFIX} {short_date(day)}"


# ---------------------------------------------------------------- replies


def reply_numbers(body, top=MAX_PICKS):
    """Numbers from the reply's own lines, before any quoted text."""
    numbers = []
    for line in (body or "").splitlines():
        stripped = line.strip()
        if stripped.startswith(">"):
            break
        # Quote headers, wrapped or not: "On Mon, Dec 14, 2026 at 6:40 AM ... wrote:"
        if re.match(r"^On\b.*(\b\d{4}\b|wrote:)", stripped) or stripped.startswith("-----"):
            break
        if stripped.lower().startswith(("sent from my", "get outlook")):
            break
        if PICKS_PREFIX.lower() in stripped.lower():
            break
        for match in re.findall(r"\b(\d{1,2})\b", stripped):
            value = int(match)
            if 1 <= value <= top and value not in numbers:
                numbers.append(value)
    return numbers[:MAX_REPLY_PICKS]


def listed_picks(body):
    """Map number -> (title, url) from a picks mail body."""
    found = {}
    current = None
    for line in (body or "").splitlines():
        head = re.match(r"^(\d{1,2})\. (.+?) \(([^()]+)\)( \(maybe paywalled\))?\s*$", line.strip())
        if head:
            current = int(head.group(1))
            found[current] = [head.group(2), ""]
            continue
        stripped = line.strip()
        if current and stripped.startswith(("https://", "http://")) and not found[current][1]:
            found[current][1] = stripped
    return {n: (t, u) for n, (t, u) in found.items() if u}


def request_message(address, title, url):
    message = EmailMessage()
    clean = " ".join(title.split())[:150]
    message["Subject"] = f"{REQUEST_PREFIX} {clean}"
    message["From"] = address
    message["To"] = address
    message.set_content(url + "\n")
    return message


# ---------------------------------------------------------------- jobs


def run_post(gmail, fetch, day, dry=False):
    """File today's picks mail. Returns a short log line."""
    if day.weekday() == 6:
        return "picks: Sunday, no A La Carte"
    subject = picks_subject(day)
    if gmail.search(f'subject:"{subject}"'):
        return "picks: already filed today"
    status, xml_text = fetch(FEED_URL)
    if status != 200 or not xml_text:
        return f"picks: feed unavailable ({status})"
    post_html = alacarte_from_feed(xml_text, day)
    if not post_html:
        return "picks: no A La Carte in the feed for today yet"
    picks = parse_picks(post_html)
    if not picks:
        return "picks: post found but no Recommended Reading links parsed"
    if dry:
        return f"picks: dry run, would file {len(picks)} picks"
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = gmail.address
    message["To"] = gmail.address
    message.set_content(picks_body(picks))
    if not gmail._file_quietly(message, PICKS_LABEL):
        return "picks: Gmail did not take the picks mail"
    return f"picks: filed {len(picks)} picks"


def run_replies(gmail, dry=False):
    """Turn owner replies into read-aloud requests. Returns a short log line."""
    owner = (gmail.address or "").strip().lower()
    uids = list(gmail.search(QUERY_REPLIES))
    made = 0
    for uid in uids:
        row = gmail.fetch(uid)
        subject = row.get("subject") or ""
        if not subject.lower().startswith("re:") or PICKS_PREFIX.lower() not in subject.lower():
            continue
        if not owner or owner not in str(row.get("from") or "").lower():
            continue
        numbers = reply_numbers(row.get("body"))
        original_subject = subject[subject.lower().index(PICKS_PREFIX.lower()):]
        listed = {}
        for original_uid in gmail.search(f'subject:"{original_subject}" -subject:"Re:"'):
            original = gmail.fetch(original_uid)
            if (original.get("subject") or "").strip() == original_subject.strip():
                listed = listed_picks(original.get("body"))
                break
        if dry:
            made += len([n for n in numbers if n in listed])
            continue
        for number in numbers:
            if number not in listed:
                continue
            title, url = listed[number]
            if gmail._file_quietly(request_message(gmail.address, title, url)):
                made += 1
        gmail.store_labels(uid, add=(DONE_LABEL,))
    return f"picks: {len(uids)} replies, {made} requests filed"


def preview(fetch=None, day=None):
    """Print what today's picks mail would list. Reads the public feed only."""
    from readaloud import http_get
    from toronto import toronto_now
    fetch = fetch or http_get
    day = day or toronto_now().date()
    status, xml_text = fetch(FEED_URL)
    print(f"feed status {status}, {len(xml_text or '')} chars")
    post_html = alacarte_from_feed(xml_text or "", day)
    if not post_html:
        print(f"no A La Carte for {day} in the feed")
        return 0
    found = parse_picks(post_html)
    print(f"{len(found)} picks for {short_date(day)}")
    print(picks_body(found))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("job", choices=("post", "replies", "preview"))
    parser.add_argument("--dry-run", action="store_true")
    options = parser.parse_args(argv)
    if options.job == "preview":
        return preview()
    if os.environ.get("PICKS_ENABLED", "").strip().lower() != "true":
        print("picks: off (PICKS_ENABLED is not true)")
        return 0
    from gmail_client import GmailClient
    from readaloud import http_get
    from toronto import toronto_now
    address = os.environ.get("GMAIL_ADDRESS", "")
    password = os.environ.get("GMAIL_APP_PASSWORD", "")
    if not address or not password:
        print("picks: Gmail secrets missing")
        return 1
    gmail = GmailClient(address, password)
    if options.job == "post":
        print(run_post(gmail, http_get, toronto_now().date(), dry=options.dry_run))
    else:
        print(run_replies(gmail, dry=options.dry_run))
    return 0


if __name__ == "__main__":
    sys.exit(main())
