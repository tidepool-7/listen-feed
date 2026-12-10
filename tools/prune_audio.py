"""Drop episode audio that is old enough to have been heard, once a copy of the words exists.

Listen audio goes only when Gmail still has the script (a "Listen transcript:"
mail from this job, or the original "Listen:" script). Read-aloud audio goes
only when the article URL was recorded. Public articles stay on the web, so
the URL is the transcript. Anything we cannot confirm stays, and the nightly
report names it.

At most MAX_PER_NIGHT files are removed. Counts only in the log. Titles go
back to the caller for the private report, and are not printed here.
"""
import json
import os
import re
import time

from feed_readaloud import valid_secret
from gmail_client import (
    QUERY_LISTEN_SCRIPTS,
    QUERY_LISTEN_TRANSCRIPTS,
    GmailError,
    is_summary_subject,
    is_transcript_subject,
    norm_title,
    transcript_subject,
)
from logutil import log

MAX_PER_NIGHT = 30
MIN_AGE_SECONDS = 14 * 24 * 60 * 60
# A subject match is not enough. The mail has to be the spoken script.
MIN_SCRIPT_WORDS = 200
# A parenthetical in the subject ("1 Cor 7:35") may add a few words.
MAX_EXTRA_WORDS = 6


def subject_title(subject):
    """Title text from a transcript mail or an original Listen script mail."""
    text = (subject or "").strip()
    text = re.sub(r"(?i)^(re|fw|fwd):\s*", "", text)
    text = re.sub(r"(?i)^listen transcript:\s*", "", text)
    text = re.sub(r"(?i)^listen:\s*", "", text)
    return text.strip()


def _is_subsequence(needle, haystack):
    index = 0
    for word in haystack:
        if index < len(needle) and word == needle[index]:
            index += 1
    return index == len(needle)


def titles_match(episode_title, subject):
    """True when the mail subject is this episode, allowing a short insertion.

    "Undivided Devotion (1 Cor 7:35) for a Married Man..." matches
    "Undivided Devotion, for a Married Man...". "part one" does not match
    "part two".
    """
    episode = norm_title(episode_title)
    mail = norm_title(subject_title(subject))
    if not episode or not mail:
        return False
    if episode == mail:
        return True
    episode_words = episode.split()
    mail_words = mail.split()
    if len(episode_words) < 5:
        return False
    if len(mail_words) > len(episode_words) + MAX_EXTRA_WORDS:
        return False
    return _is_subsequence(episode_words, mail_words)


def script_body_ok(body):
    """The spoken script starts with the run line and is a full episode."""
    text = body or ""
    if "for your run" not in text.lower():
        return False
    return len(text.split()) >= MIN_SCRIPT_WORDS


def _load_json(path):
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    return data if isinstance(data, dict) else {}


def _write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)


def _stamp(value):
    if isinstance(value, (int, float)):
        return float(value)
    return None


def listen_candidates(repo, now):
    """Listen mp3s published more than 14 days ago. Oldest first."""
    published = _load_json(os.path.join(repo, "published.json"))
    titles = _load_json(os.path.join(repo, "titles.json"))
    folder = os.path.join(repo, "episodes")
    found = []
    if not os.path.isdir(folder):
        return found
    for name in os.listdir(folder):
        if not name.endswith(".mp3"):
            continue
        slug = name[:-4]
        stamp = _stamp(published.get(slug))
        if stamp is None or now - stamp <= MIN_AGE_SECONDS:
            continue
        found.append({
            "feed": "listen",
            "slug": slug,
            "title": titles.get(slug) or slug.replace("-", " "),
            "path": os.path.join(folder, name),
            "published": stamp,
        })
    found.sort(key=lambda item: item["published"])
    return found


def readaloud_candidates(repo, secret, now):
    """Read-aloud mp3s published more than 14 days ago. Oldest first."""
    if not valid_secret(secret):
        return []
    root = os.path.join(repo, secret)
    folder = os.path.join(root, "episodes")
    if not os.path.isdir(folder):
        return []
    published = _load_json(os.path.join(root, "published.json"))
    titles = _load_json(os.path.join(root, "titles.json"))
    sources = _load_json(os.path.join(root, "sources.json"))
    found = []
    for name in os.listdir(folder):
        if not name.endswith(".mp3"):
            continue
        slug = name[:-4]
        stamp = _stamp(published.get(slug))
        if stamp is None or now - stamp <= MIN_AGE_SECONDS:
            continue
        url = sources.get(slug) or ""
        found.append({
            "feed": "readaloud",
            "slug": slug,
            "title": titles.get(slug) or slug.replace("-", " "),
            "path": os.path.join(folder, name),
            "published": stamp,
            "url": url if str(url).lower().startswith("http") else "",
        })
    found.sort(key=lambda item: item["published"])
    return found


def _request_subject(subject):
    text = re.sub(r"(?i)^(re|fw|fwd):\s*", "", (subject or "").strip()).lower()
    return text.startswith("listen request:")


def _script_subject(subject):
    """Original finished-episode mail, subject 'Listen: <title>'."""
    text = re.sub(r"(?i)^(re|fw|fwd):\s*", "", (subject or "").strip()).lower()
    return text.startswith("listen:")


def confirmed_slugs(gmail, items):
    """Slugs whose script is in Gmail. Raises GmailError if the mailbox cannot be read.

    Headers narrow the search. Bodies are fetched only for a subject match,
    and only a mail that is actually the script counts.
    """
    if not items:
        return set()
    if gmail is None:
        raise GmailError("gmail not configured")
    uids = []
    seen = set()
    for query in (QUERY_LISTEN_SCRIPTS, QUERY_LISTEN_TRANSCRIPTS):
        for uid in gmail.search(query):
            if uid not in seen:
                seen.add(uid)
                uids.append(uid)
    headers = gmail.fetch_headers(uids) if uids else {}
    pending = {}
    for uid, meta in headers.items():
        subject = (meta or {}).get("subject") or ""
        if is_summary_subject(subject) or _request_subject(subject):
            continue
        if not (is_transcript_subject(subject) or _script_subject(subject)):
            continue
        for item in items:
            if titles_match(item["title"], subject):
                pending.setdefault(item["slug"], []).append(uid)
    confirmed = set()
    for slug, matches in pending.items():
        for uid in matches:
            row = gmail.fetch(uid)
            if script_body_ok(row.get("body")):
                confirmed.add(slug)
                break
    return confirmed


def _drop_from_json(path, slug):
    data = _load_json(path)
    if slug in data:
        del data[slug]
        _write_json(path, data)


def _delete_listen(repo, item):
    os.remove(item["path"])
    _drop_from_json(os.path.join(repo, "titles.json"), item["slug"])
    _drop_from_json(os.path.join(repo, "published.json"), item["slug"])


def _delete_readaloud(repo, secret, item):
    os.remove(item["path"])
    root = os.path.join(repo, secret)
    _drop_from_json(os.path.join(root, "titles.json"), item["slug"])
    _drop_from_json(os.path.join(root, "published.json"), item["slug"])
    # sources.json keeps the article URL. That URL is why the audio can go.


def prune(repo, gmail=None, now=None, dry_run=False, limit=MAX_PER_NIGHT, secret="",
          do_listen=True, do_read=True, rebuild_listen=None, rebuild_read=None):
    """Remove up to `limit` old audio files. Returns a result dict.

    dry_run changes nothing. A Gmail failure keeps every Listen file.
    """
    now = time.time() if now is None else now
    listen = listen_candidates(repo, now) if do_listen else []
    readaloud = readaloud_candidates(repo, secret, now) if do_read else []
    confirmed = set()
    gmail_note = ""
    if listen:
        try:
            confirmed = confirmed_slugs(gmail, listen)
        except GmailError as exc:
            confirmed = set()
            gmail_note = exc.public_message
    deleted = []
    kept = []
    deferred = []
    freed = 0
    # One cap for both feeds. Oldest publish date first.
    ordered = sorted(listen + readaloud, key=lambda item: item["published"])
    for item in ordered:
        if item["feed"] == "listen" and gmail_note:
            kept.append({**item, "reason": "gmail not checked"})
            continue
        if item["feed"] == "listen":
            ok = item["slug"] in confirmed
            reason = "no transcript email"
        else:
            ok = bool(item.get("url"))
            reason = "no article url"
        if not ok:
            kept.append({**item, "reason": reason})
            continue
        if len(deleted) >= limit:
            deferred.append(item)
            continue
        size = os.path.getsize(item["path"]) if os.path.exists(item["path"]) else 0
        if not dry_run:
            if item["feed"] == "listen":
                _delete_listen(repo, item)
            else:
                _delete_readaloud(repo, secret, item)
        freed += size
        deleted.append({**item, "bytes": size})
    if not dry_run and deleted:
        if any(item["feed"] == "listen" for item in deleted) and rebuild_listen is not None:
            rebuild_listen()
        if any(item["feed"] == "readaloud" for item in deleted) and rebuild_read is not None:
            rebuild_read()
    prefix = "dry-run " if dry_run else ""
    log(
        f"{prefix}pruned {len(deleted)} kept {len(kept)} "
        f"deferred {len(deferred)} freed {freed // (1024 * 1024)} MB"
    )
    notes = []
    if gmail_note:
        notes.append(f"Listen audio was kept because Gmail could not be checked ({gmail_note}).")
    for item in deleted:
        if item["feed"] == "listen":
            notes.append(f"Removed Listen audio (script is in Gmail): {item['title']}.")
        else:
            notes.append(f"Removed read-aloud audio (article URL is recorded): {item['title']}.")
    # Kept and deferred audio is the same list every night, so it is one count
    # line each, not a title per file.
    kept_counts = {}
    for item in kept:
        if item["reason"] == "gmail not checked":
            key = "Kept Listen audio (Gmail could not be checked)"
        elif item["feed"] == "listen":
            key = "Kept older Listen audio (no transcript email to fall back on)"
        else:
            key = "Kept older read-aloud audio (no article link recorded)"
        kept_counts[key] = kept_counts.get(key, 0) + 1
    for key, count in kept_counts.items():
        notes.append(f"{key}: {count}.")
    if deferred:
        notes.append(f"Old audio left for a later night (cap {limit} a night): {len(deferred)}.")
    return {
        "deleted": deleted,
        "kept": kept,
        "deferred": deferred,
        "freed": freed,
        "notes": notes,
    }
