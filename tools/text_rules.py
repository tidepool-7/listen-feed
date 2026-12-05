"""Turn model and article text into speech-safe plain text.

No dash characters. The words "percent" and "dollars" instead of signs.
"""
import re

# Hyphen, non-breaking hyphen, figure dash, en dash, em dash, horizontal bar,
# minus, small hyphen, fullwidth hyphen.
_DASH_CHARS = "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe58\ufe63\uff0d"


def _money(match):
    whole = match.group(1).replace(",", "")
    cents = match.group(2)
    if cents:
        return f"{whole} dollars and {int(cents)} cents"
    return f"{whole} dollars"


def strip_markdown(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"\[(\d+)\]", "", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"(?m)^#{1,6}\s*", "", text)
    text = re.sub(r"(?m)^\s*[-*•]\s+", "", text)
    text = text.replace("**", "").replace("__", "").replace("*", "")
    return text


def prepare_spoken(text):
    """Plain speech. Does not touch meaning beyond the house style."""
    text = strip_markdown(text or "")
    text = re.sub(
        r"\$(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{2}))?",
        _money,
        text,
    )
    text = re.sub(r"(\d+(?:\.\d+)?)\s*%", r"\1 percent", text)
    for ch in _DASH_CHARS:
        text = text.replace(ch, ", ")
    text = re.sub(r"(?<=\d)\s*-\s*(?=\d)", " to ", text)
    text = re.sub(r"(?<=[A-Za-z])\s*-\s*(?=[A-Za-z])", " ", text)
    text = re.sub(r"\s+-\s+", ", ", text)
    text = text.replace("-", " ")
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r",(?:\s*,)+", ",", text)
    text = re.sub(r"\s+,", ",", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def has_dash(text):
    if "-" in text:
        return True
    return any(ch in text for ch in _DASH_CHARS)
