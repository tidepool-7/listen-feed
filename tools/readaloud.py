"""Collect free read-aloud items. No paid or paywalled sources.

RSS items and the two optional HTML sources are listed in sources/readaloud.json.
Gmail messages labeled "Read aloud" are handled by the caller and passed in.

On the first night a source is seen, only its newest item is eligible. Older
items are marked seen so a backlog is not read night after night. Later nights
take new items only, up to max_per_night.
"""
import hashlib
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

from clean_text import clean_article_text
from text_rules import prepare_spoken

CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "sources", "readaloud.json"
)
UA = "listen-feed/1.0 (personal read-aloud; contact via the repository)"

PAYWALL_PHRASES = (
    "subscribe to continue",
    "subscribe to read",
    "sign in to continue reading",
    "this content is for subscribers",
    "already a subscriber",
    "to continue reading, subscribe",
    "register to continue reading",
    "you've reached your limit",
    "you have reached your limit",
    "this article is available to subscribers",
)

CONTENT_NS = {
    "content": "http://purl.org/rss/1.0/modules/content/",
    "dc": "http://purl.org/dc/elements/1.1/",
}


class Item:
    def __init__(self, source_id, source_name, url, title, author="", published=0, text="", from_email=False):
        self.source_id = source_id
        self.source_name = source_name
        self.url = url or ""
        self.title = (title or "").strip()
        self.author = (author or "").strip()
        self.published = published or 0
        self.text = text or ""
        self.from_email = from_email

    @property
    def identity(self):
        key = self.url or (self.source_id + "\n" + self.title + "\n" + self.text[:240])
        return hashlib.sha256(key.encode("utf-8")).hexdigest()


def load_config(path=None):
    with open(path or CONFIG_PATH, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data.get("sources"), list):
        raise ValueError("sources config is missing its list")
    return data


def canonical_url(url):
    if not url:
        return ""
    from gmail_client import unwrap_redirect
    parts = urllib.parse.urlsplit(unwrap_redirect(url))
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=False)
    kept = [(k, v) for k, v in query if not k.lower().startswith("utm_") and k.lower() not in ("at_medium", "at_campaign")]
    return urllib.parse.urlunsplit((
        parts.scheme.lower(),
        parts.netloc.lower(),
        parts.path.rstrip("/") or "/",
        urllib.parse.urlencode(kept),
        "",
    ))


def _text_of(node):
    if node is None or node.text is None:
        return ""
    return re.sub(r"\s+", " ", node.text).strip()


def _local(tag):
    return tag.rsplit("}", 1)[-1] if tag else ""


_HEADING = re.compile(r"(?is)<h([1-6])\b[^>]*>(.*?)</h\1\s*>")


def _heading_line(match):
    """A heading on its own line, ending in a stop so the voice pauses after it."""
    inner = re.sub(r"(?s)<[^>]+>", " ", match.group(2))
    inner = re.sub(r"\s+", " ", inner).strip()
    if not inner:
        return "\n\n"
    if inner[-1] not in ".!?:":
        inner += "."
    return "\n\n" + inner + "\n\n"


def html_to_text(fragment, headings=False):
    """Plain text from HTML. headings=True puts each heading on its own line."""
    fragment = re.sub(r"(?is)<script\b.*?</script>", " ", fragment or "")
    if headings:
        fragment = _HEADING.sub(_heading_line, fragment)
    fragment = re.sub(r"(?is)<style\b.*?</style>", " ", fragment or "")
    fragment = re.sub(r"(?i)<br\s*/?>", "\n", fragment)
    fragment = re.sub(r"(?i)</p>", "\n\n", fragment)
    fragment = re.sub(r"(?s)<[^>]+>", " ", fragment)
    fragment = re.sub(r"&nbsp;", " ", fragment)
    # Named entities that show up constantly. html.unescape covers the rest.
    import html as html_lib
    fragment = html_lib.unescape(fragment)
    fragment = re.sub(r"[ \t]+\n", "\n", fragment)
    fragment = re.sub(r"\n{3,}", "\n\n", fragment)
    fragment = re.sub(r"[ \t]{2,}", " ", fragment)
    return fragment.strip()


def looks_paywalled(text):
    folded = (text or "").casefold()
    return any(phrase in folded for phrase in PAYWALL_PHRASES)


def parse_rss(xml_text, source):
    """Return Item shells (text may be the feed body when it is already long)."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    items = []
    for node in root.iter():
        if _local(node.tag) != "item":
            continue
        title = author = link = body = ""
        published = 0
        for child in list(node):
            name = _local(child.tag)
            if name == "title" and not title:
                title = "".join(child.itertext()).strip()
            elif name == "link" and not link:
                link = (child.text or "").strip()
            elif name in ("creator", "author") and not author:
                author = "".join(child.itertext()).strip()
            elif name == "pubDate" and child.text:
                try:
                    published = int(parsedate_to_datetime(child.text).timestamp())
                except (TypeError, ValueError, OverflowError):
                    published = 0
            elif name in ("encoded", "description"):
                candidate = html_to_text("".join(child.itertext()), headings=True)
                if len(candidate) > len(body):
                    body = candidate
        link = canonical_url(link)
        skip = source.get("skip_url_contains") or []
        if any(piece in link for piece in skip):
            continue
        if not link or not title:
            continue
        item = Item(source["id"], source["name"], link, title, author, published, text=body)
        items.append(item)
    items.sort(key=lambda item: item.published, reverse=True)
    return items


def extract_div(html, class_needle):
    """Return the inner HTML of the first div whose class contains class_needle."""
    pattern = re.compile(
        r"""<div\b[^>]*class=["'][^"']*""" + re.escape(class_needle) + r"""[^"']*["'][^>]*>""",
        re.I,
    )
    match = pattern.search(html or "")
    if not match:
        return ""
    start = match.end()
    depth = 1
    index = start
    token = re.compile(r"</?div\b[^>]*>", re.I)
    while depth and index < len(html):
        found = token.search(html, index)
        if not found:
            break
        tag = found.group(0)
        index = found.end()
        depth += -1 if tag.lower().startswith("</") else 1
    return html[start:index if depth == 0 else index]


def parse_html_index(html, source):
    """Article links from a listing page. Newest is first in the document."""
    host = (source.get("link_host") or "").lower()
    path_re = re.compile(source.get("link_path_regex") or r"/20\d{2}/")
    items = []
    seen = set()
    for match in re.finditer(r'<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>', html or "", re.I | re.S):
        href, inner = match.group(1), match.group(2)
        href = href.replace("&amp;", "&")
        if href.startswith("/"):
            href = urllib.parse.urljoin(source["url"], href)
        parts = urllib.parse.urlsplit(href)
        if host and parts.netloc.lower() != host:
            continue
        if not path_re.search(parts.path):
            continue
        url = canonical_url(href)
        if url in seen:
            continue
        title = re.sub(r"\s+", " ", html_to_text(inner)).strip()
        if len(title) < 8:
            # aria-label often holds the real headline on card markup.
            tag = match.group(0)
            aria = re.search(r'aria-label="([^"]+)"', tag)
            title = html_to_text(aria.group(1)) if aria else title
        if len(title) < 8:
            continue
        seen.add(url)
        items.append(Item(source["id"], source["name"], url, title))
    return items


def parse_page_obituaries(html, source):
    """Western Ontario District lists full notices on one page."""
    items = []
    # Each notice is a heading plus the following obituary-description block.
    pattern = re.compile(
        r"<h[12][^>]*>\s*(?:<b>)?\s*([^<]{3,120}?)\s*(?:</b>)?\s*</h[12]>\s*"
        r"(?:<div[^>]*>\s*)*<div\b[^>]*class=\"[^\"]*obituary-description[^\"]*\"[^>]*>(.*?)</div>\s*</div>",
        re.I | re.S,
    )
    # The markup nests several divs. Fall back to a looser split if needed.
    headings = list(re.finditer(r"<h2[^>]*>(.*?)</h2>", html or "", re.I | re.S))
    for index, heading in enumerate(headings):
        title = re.sub(r"\s+", " ", html_to_text(heading.group(1))).strip()
        if not title or title.casefold() in ("homegoings", "homegoing"):
            continue
        end = headings[index + 1].start() if index + 1 < len(headings) else heading.end() + 8000
        chunk = (html or "")[heading.end():end]
        body_html = extract_div(chunk, "obituary-description") or chunk
        text = html_to_text(body_html)
        if len(text) < 200:
            continue
        url = canonical_url(source["url"]) + "#" + hashlib.sha256(title.encode("utf-8")).hexdigest()[:12]
        items.append(Item(source["id"], source["name"], url, title, text=text))
    if items:
        return items
    # Last resort for a fixture that uses the simple pattern.
    for match in pattern.finditer(html or ""):
        title = re.sub(r"\s+", " ", html_to_text(match.group(1))).strip()
        text = html_to_text(match.group(2))
        if title and len(text) >= 80:
            url = canonical_url(source["url"]) + "#" + hashlib.sha256(title.encode()).hexdigest()[:12]
            items.append(Item(source["id"], source["name"], url, title, text=text))
    return items


def article_from_html(html):
    for needle in ("entry-content", "article-body", "article-body-commercial-selector"):
        chunk = extract_div(html, needle)
        if chunk:
            text = html_to_text(chunk, headings=True)
            if len(text) >= 200:
                return _cut_boilerplate(text)
    article = re.search(r"(?is)<article\b[^>]*>(.*?)</article>", html or "")
    if article:
        text = html_to_text(article.group(1), headings=True)
        if len(text) >= 200:
            return _cut_boilerplate(text)
    return ""


def _cut_boilerplate(text):
    for marker in (
        "function onNewsletter",
        "Sign up for",
        "Related stories",
        "More on this story",
        "topics Christianity Today",
    ):
        index = text.find(marker)
        if index > 400:
            text = text[:index]
    return text.strip()


def intro_line(item):
    title = prepare_spoken(item.title).rstrip(".")
    source = prepare_spoken(item.source_name).rstrip(".")
    line = f"{title}. From {source}."
    if item.author:
        author = prepare_spoken(item.author).rstrip(".")
        if author:
            line = f"{title}. From {source}. By {author}."
    return line


def spoken_script(item):
    body = prepare_spoken(clean_article_text(item.text))
    return intro_line(item) + "\n\n" + body


def _source_has_history(source_id, seen_ids, items):
    """Known once a marker was stored, or any current item was already handled."""
    if f"source:{source_id}" in seen_ids:
        return True
    return any(item.identity in seen_ids for item in items)


def select_for_night(groups, seen_ids, limit, readable, bootstrap="newest", max_tries=6):
    """Choose up to `limit` readable items.

    groups is a sequence of (source_id, items). An empty source_id is an
    explicit queue (Gmail) and is never collapsed on first contact.
    readable(item) returns "ok", "skip" (paywalled or too thin), or "later"
    (try again another night).

    On the first night a source is seen, publish at most one readable item
    and remember the rest, so an old archive is not read night after night.
    Returns (chosen, ids_to_remember).
    """
    chosen = []
    remember = set()

    def consider(item):
        if item.identity in seen_ids or any(c.identity == item.identity for c in chosen):
            return "dup"
        status = readable(item)
        if status == "ok" and len(chosen) < limit:
            chosen.append(item)
            remember.add(item.identity)
            return "ok"
        if status == "skip":
            remember.add(item.identity)
            return "skip"
        return "later"

    for source_id, items in groups:
        if source_id:
            continue
        for item in items:
            if len(chosen) >= limit:
                break
            consider(item)

    for source_id, items in groups:
        if not source_id or len(chosen) >= limit:
            continue
        fresh = [item for item in items if item.identity not in seen_ids]
        known = _source_has_history(source_id, seen_ids, items)
        if bootstrap == "newest" and not known:
            # First contact: publish one readable item, remember the archive.
            # If every attempt is a network miss, leave the source unknown.
            published_here = 0
            tries = 0
            decided = False
            for item in fresh:
                if published_here >= 1 or (decided and tries >= max_tries):
                    remember.add(item.identity)
                    continue
                if tries >= max_tries:
                    continue
                tries += 1
                result = consider(item)
                if result == "ok":
                    published_here += 1
                    decided = True
                elif result == "skip":
                    decided = True
            if decided:
                remember.add(f"source:{source_id}")
            continue
        for item in fresh:
            if len(chosen) >= limit:
                break
            consider(item)
    return chosen, remember


def http_get(url, timeout=25):
    request = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(2_000_000)
            charset = response.headers.get_content_charset() or "utf-8"
            return response.status, raw.decode(charset, "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, ""
    except (urllib.error.URLError, TimeoutError, OSError):
        return 0, ""


def listing_for_source(source, fetch):
    status, body = fetch(source["url"])
    if status != 200 or not body:
        if source.get("optional"):
            return []
        raise RuntimeError(f"source unavailable: {source['id']}")
    kind = source.get("kind")
    if kind == "rss":
        return parse_rss(body, source)
    if kind == "html-index":
        return parse_html_index(body, source)
    if kind == "html-obituaries":
        return parse_page_obituaries(body, source)
    return []


def fill_text(item, fetch):
    """Attach free article text.

    Returns "ok", "skip" (not free, or too short to be the article), or
    "later" when the network failed and the item should stay in the queue.
    """
    if len(item.text or "") >= 400 and not looks_paywalled(item.text):
        return "ok"
    if "#" in (item.url or "") and item.text:
        if len(item.text) >= 200 and not looks_paywalled(item.text):
            return "ok"
        return "skip"
    if not item.url or item.url.startswith("mailto:"):
        if len(item.text or "") >= 400 and not looks_paywalled(item.text):
            return "ok"
        return "skip"
    try:
        status, html = fetch(item.url.split("#", 1)[0])
    except Exception:
        return "later"
    if status == 0:
        return "later"
    # A busy or broken site is not a paywall. Try again another night.
    if status == 429 or status >= 500:
        return "later"
    if status in (401, 402, 403, 451) or status != 200:
        return "skip"
    text = article_from_html(html)
    if not text or len(text) < 400 or looks_paywalled(text):
        return "skip"
    item.text = text
    return "ok"


def email_item(subject, body, urls_fetcher):
    """Build a read-aloud item from a Gmail message the listener labeled.

    Prefer a freely readable linked article. Otherwise use the forwarded text.
    """
    title = re.sub(r"(?i)^(re|fw|fwd):\s*", "", subject or "").strip() or "Read aloud"
    text = (body or "").strip()
    # Drop a short forward header block if the rest is the article.
    text = re.sub(r"(?is)^-+ ?forwarded message ?-+.*?\n\n", "", text, count=1)
    linked = None
    for url in urls_fetcher(text):
        linked = url
        break
    item = Item("gmail", "Email", canonical_url(linked or ""), title, text=text, from_email=True)
    return item
