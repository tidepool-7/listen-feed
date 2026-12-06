"""Make an episode script safe for the public feed.
Usage: python3 tools/scrub.py in.txt out.txt

Swaps private names for generic words. Exit 3 when the text still needs a
human look (possible initials, or a hold word).

Names live in tools/private_names.json, which is gitignored, or in the
PRIVATE_NAMES_JSON environment variable (the GitHub Actions secret).
The secret wins when it is set. Never commit the names file.
Format: {"names": {"Name": "replacement", ...}, "hold_words": ["Word", ...]}
"""
import json
import os
import re
import sys

# Two capital letters on their own look like a student's initials. Anything
# not on this list holds the episode so a human can look before it goes public.
ALLOW = set(
    "AI OK TV PD IO AQ MC US UK UN EU TO UP IT IN OR AM PM CO MP PE IQ GP ER ID OT NT BC ON QC NO SO DO GO".split()
)


def names_path():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "private_names.json")


def load_private_names():
    """Env PRIVATE_NAMES_JSON, otherwise the local gitignored file."""
    raw = os.environ.get("PRIVATE_NAMES_JSON")
    if raw is not None and raw.strip():
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            raise SystemExit("PRIVATE_NAMES_JSON is not valid JSON.")
    else:
        path = names_path()
        if not os.path.exists(path):
            raise SystemExit(
                "private names are missing: set PRIVATE_NAMES_JSON or create "
                "tools/private_names.json locally. Never commit that file."
            )
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    if not isinstance(data, dict) or not isinstance(data.get("names"), dict):
        raise SystemExit("private names must be a JSON object with a names object.")
    holds = data.get("hold_words") or []
    if not isinstance(holds, list):
        raise SystemExit("hold_words must be a list.")
    return data["names"], [str(w) for w in holds]


def _heading(match):
    sentence = match.group(0).strip().rstrip(".:").lower()
    return sentence[0].upper() + sentence[1:] + "."


def scrub_text(text, names, hold_words, check_initials=True):
    """Return (scrubbed_text, hold_reasons).

    hold_reasons is empty when the text can be published. Reasons are for the
    private summary email, not for Actions logs. check_initials is for the
    owner's own writing. Public articles pass False.
    """
    updated = text
    for key in sorted(names, key=len, reverse=True):
        updated = re.sub(
            r"\b" + re.escape(key) + r"(?!\w)",
            names[key],
            updated,
            flags=re.IGNORECASE,
        )
    # "your" at a sentence start becomes "Your"
    updated = re.sub(
        r"(^|[.!?]\s+)your\b",
        lambda m: m.group(1) + "Your",
        updated,
        flags=re.M,
    )
    # All-caps heading lines become a sentence, so they are not read as initials.
    updated = re.sub(
        r"(?m)^(?=.*[A-Z]{3})[A-Z0-9 ,.:'\"!?&-]{8,}$",
        _heading,
        updated,
    )
    if check_initials:
        initials = sorted(set(re.findall(r"\b[A-Z]{2}\b", updated)) - ALLOW)
    else:
        initials = []
    folded = updated.casefold()
    held_words = [w for w in hold_words if w.casefold() in folded]
    reasons = []
    if initials:
        reasons.append("initials")
    if held_words:
        reasons.append("hold word")
    # The specific tokens stay available to the caller for the private email.
    details = initials + held_words
    return updated, details if (initials or held_words) else []


def _quiet():
    return bool(os.environ.get("GITHUB_ACTIONS"))


def main(argv):
    if len(argv) != 3:
        raise SystemExit("usage: python3 tools/scrub.py in.txt out.txt")
    names, hold_words = load_private_names()
    with open(argv[1], encoding="utf-8") as fh:
        source = fh.read()
    updated, details = scrub_text(source, names, hold_words)
    with open(argv[2], "w", encoding="utf-8") as fh:
        fh.write(updated)
    if details:
        if _quiet():
            print("HOLD: needs a look")
        else:
            print("HOLD: " + ", ".join(details))
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
