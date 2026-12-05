"""Episode slugs. ASCII, hyphenated, at most 70 characters.

Matches the historical shell publisher for plain English titles.
"""
import re
import unicodedata


def slugify(title):
    text = unicodedata.normalize("NFKD", title or "")
    text = text.encode("ascii", "ignore").decode("ascii").lower()
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    text = text[:70].strip("-")
    return text or "episode"
