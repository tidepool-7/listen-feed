"""Strip web and newsletter clutter from article text before it is spoken.

Plain Python, no model and no network. It only removes whole lines that are
site furniture (menus, share buttons, image file names, sign-up prompts,
footers) and cuts a comments or "related posts" tail. It never rewrites the
author's sentences. If cleaning would remove most of the text, the original
is returned, because that means the rules misread the page.

Paywall checks run on the text before this cleaner, so a removed "subscribe"
line can never make a paywalled teaser look free.
"""
import re

# Whole lines that are never part of an article (compared case-folded and trimmed).
_DROP_EXACT = {
    "skip to content", "skip to main content", "all articles", "menu", "search",
    "share", "share this", "share this post", "share this post:", "share this article",
    "tweet", "save", "email", "print", "like this:", "loading…", "loading...", "loading",
    "reply", "prev", "next", "previous article", "next article", "read more",
    "advertisement", "sponsored", "ad", "subscribe", "subscribe now", "sign up",
    "view in browser", "view this email in your browser", "view online",
    "listen to this article", "share0tweetsaveemailprintlike this:loading…",
}

_DROP_PATTERNS = [
    re.compile(p, re.I) for p in (
        r"^[\w.\-]+\.(?:jpe?g|png|gif|webp|svg|avif)(?:\.webp)?$",  # image file names
        r"^\d+\s+(?:comments?|responses?|replies)$",
        r"^share\d*\s*tweet",  # run-together share bars
        r"^(?:©|\(c\)|copyright\b).{0,120}$",
        r"^all rights reserved\.?$",
        r"^(?:forwarded this email|was this email forwarded)",
        r"^(?:unsubscribe|manage (?:your )?(?:preferences|subscription)|update your preferences)",
        r"^this site uses akismet",
        r"^(?:click here to |tap here to )?(?:subscribe|sign up) (?:to|for) (?:our|the|my) (?:newsletter|email)",
        r"^(?:sponsored by|presented by|this (?:post|issue|newsletter) is sponsored by)\b.{0,120}$",
    )
]

# A line that starts the comments or the "more to read" tail.
_TAIL_PATTERNS = [
    re.compile(p, re.I) for p in (
        r"^\d+\s+(?:comments?|responses?|replies)$",
        r"^(?:leave a reply|leave a comment|join the discussion|comments)$",
        r"^(?:related posts?|related articles?|you may also like|more from .{1,40}|read next|recommended)$",
        r"^share this (?:post|article):?$",
        r"^previous article$",
        r"^this site uses akismet",
    )
]


def _norm(line):
    """Trim stray bullets, bars, colons and full stops at either end.

    Headings now end in a full stop (so the voice pauses), and "Related posts."
    must still count as "Related posts".
    """
    return re.sub(r"^[\s\u2022\u00b7|]+|[\s\u2022\u00b7|:.]+$", "", line or "")


def _is_nav_line(line):
    """A row of short menu items such as "Articles • Topics • Books • Music"."""
    parts = [p.strip() for p in re.split(r"\s*[•|·]\s*", line) if p.strip()]
    if len(parts) < 3:
        return False
    return all(len(p.split()) <= 3 for p in parts)


def _drop(line):
    folded = _norm(line).casefold()
    if not folded:
        return False
    if folded in _DROP_EXACT:
        return True
    if any(p.search(folded) for p in _DROP_PATTERNS):
        return True
    return _is_nav_line(line.strip())


def clean_article_text(text, min_keep=0.25):
    """Return article text with site clutter removed."""
    original = text or ""
    text = original.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace(" ", "\n").replace(" ", "\n\n")
    lines = text.split("\n")

    # Cut the tail at the first comments or "related" marker past the first 30 percent.
    total = sum(len(line) + 1 for line in lines)
    seen = 0
    cut_at = None
    for index, line in enumerate(lines):
        if seen > total * 0.3 and any(p.search(_norm(line)) for p in _TAIL_PATTERNS):
            cut_at = index
            break
        seen += len(line) + 1
    if cut_at is not None:
        lines = lines[:cut_at]

    kept = []
    for line in lines:
        stripped = line.strip()
        if _drop(stripped):
            continue
        # A bullet left in front of a byline ("• Bob Kauflin").
        stripped = re.sub(r"^[•·]\s+", "", stripped)
        kept.append(stripped)

    cleaned = "\n".join(kept)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    if len(original.strip()) >= 400 and len(cleaned) < len(original.strip()) * min_keep:
        return original.strip()
    return cleaned
