"""Nightly Listen and read-aloud publisher.

Public logs get counts only. Email bodies, episode scripts, titles of held
items, and the read-aloud path are not printed.

  python3 tools/nightly.py            # real run
  python3 tools/nightly.py --dry-run  # count the queues, change nothing
"""
import argparse
import html
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from audio import AudioError, preflight, synthesize_listen, synthesize_script
from feed_readaloud import add_title as add_read_title
from feed_readaloud import build as build_read_feed
from feed_readaloud import record_source as record_read_source
from feed_readaloud import valid_secret
from gmail_client import (
    GmailClient,
    GmailError,
    QUERY_LISTEN_READY,
    QUERY_LISTEN_REQUEST,
    QUERY_READ_ALOUD,
    QUERY_READALOUD_REQUEST,
    READALOUD_MAIL_LIMIT,
    READALOUD_REQUEST_LIMIT,
    READALOUD_REQUESTS_PER_NIGHT,
    SOURCE_LABEL_LISTEN,
    SOURCE_LABEL_READ_ALOUD,
    has_label,
    is_readaloud_request,
    is_summary_subject,
    is_transcript_subject,
    keep_listen,
    norm_title,
    parse_request,
    private_summary,
    public_summary,
    readaloud_request_text,
    readaloud_request_title,
    readaloud_request_url,
    script_title,
    urls_in,
)
from listen_queue import (
    clear_failure,
    message_hash,
    note_failure,
    note_slot,
    select_batch,
    should_park,
    slots_remaining,
)
from logutil import log
from perplexity import PerplexityClient, PerplexityError
import prune_audio
import validate_feed
from readaloud import (
    canonical_url,
    fill_text,
    listing_for_source,
    load_config,
    select_for_night,
    spoken_script,
)
from readaloud import Item
from scrub import load_private_names, scrub_text
from slugutil import slugify
from text_rules import has_dash, prepare_spoken
from toronto import gate_decision, night_date, toronto_now
from write_episode import load_prompt, opening_line, write_episode

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = "https://tidepool-7.github.io/listen-feed/"
QUOTA_PATH = os.path.join(ROOT, "state", "listen-quota.json")
SEEN_PATH = os.path.join(ROOT, "state", "readaloud-seen.json")
# Stop starting new episodes after this long so the commit step always runs.
NIGHT_BUDGET_SECONDS = int(os.environ.get("NIGHT_BUDGET_MINUTES") or 110) * 60
# A request still unpublished after this many nights is flagged.
WAITING_NIGHTS_FLAG = 2


class DeferredLabels:
    """Hold "published" labels until the audio is pushed.

    The Actions job used to label mail published before the commit and push.
    A failed push then lost the audio and the request with it. When
    LABEL_ACTIONS_PATH is set, those labels go to a file, and
    tools/finalize_labels.py applies them after a successful push. Held labels
    are still applied at once; they lose nothing.
    """

    def __init__(self, gmail, path):
        self._gmail = gmail
        self._path = path
        self.actions = []

    def __getattr__(self, name):
        return getattr(self._gmail, name)

    def _note(self, how, uid):
        self.actions.append({"how": how, "uid": str(uid)})
        os.makedirs(os.path.dirname(os.path.abspath(self._path)), exist_ok=True)
        tmp = self._path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.actions, fh)
        os.replace(tmp, self._path)

    def mark_listen_published(self, uid):
        self._note("listen_published", uid)

    def mark_readaloud_published(self, uid):
        self._note("readaloud_published", uid)


def _load(path, default):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _save(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=1, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)


def _truthy(value):
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _toronto_date(now=None):
    """The night this run belongs to (see toronto.night_date). Late runs share it."""
    return night_date(toronto_now(now)).isoformat()


def _add_listen_title(slug, title):
    path = os.path.join(ROOT, "titles.json")
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    data[slug] = title
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, ensure_ascii=False)
        fh.write("\n")


def _rebuild_listen_feed():
    script = os.path.join(ROOT, "build_feed.py")
    env = os.environ.copy()
    env["TZ"] = "UTC"
    env["LISTEN_FEED_DIR"] = ROOT
    import subprocess
    subprocess.run([sys.executable, script, BASE], check=True, cwd=ROOT, env=env)


def _names():
    try:
        return load_private_names()
    except SystemExit as exc:
        raise PerplexityError(str(exc) or "private names missing") from None


class Options:
    def __init__(self, dry_run=False, force=False, feed="both", event_name="workflow_dispatch"):
        self.dry_run = dry_run
        self.force = force
        self.feed = feed
        self.event_name = event_name


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Publish Listen and read-aloud audio.")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--feed", choices=("both", "listen", "readaloud"), default=None)
    args = parser.parse_args(argv)
    dry = args.dry_run or _truthy(os.environ.get("DRY_RUN"))
    force = args.force or _truthy(os.environ.get("FORCE"))
    feed = args.feed or os.environ.get("NIGHTLY_FEED") or "both"
    event = os.environ.get("GITHUB_EVENT_NAME") or "workflow_dispatch"
    return Options(dry_run=dry, force=force, feed=feed, event_name=event)


def run(options, gmail=None, client=None, fetch=None, tts=None, probe=None, concat=None, now=None):
    """Do one night. Returns a process exit code. Logs counts only."""
    if options.event_name != "workflow_dispatch" and not gate_decision(options.event_name, now):
        log("skip: outside Toronto evening window")
        return 0

    dry = options.dry_run
    today = _toronto_date(now)
    quota = _load(QUOTA_PATH, {"toronto_date": "", "slots_used": 0, "fail_counts": {}})
    seen = set(_load(SEEN_PATH, {"ids": []}).get("ids") or [])
    stats = {
        "listen_published": 0,
        "listen_held": 0,
        "listen_left": 0,
        "listen_stopped": 0,
        "readaloud_published": 0,
        "readaloud_skipped": 0,
        "readaloud_held": 0,
        "readaloud_aborted": 0,
        "audio_pruned": 0,
        "audio_kept": 0,
        "audio_deferred": 0,
    }
    notes = []  # private email only

    do_listen = options.feed in ("both", "listen")
    do_read = options.feed in ("both", "readaloud")

    if gmail is None:
        address = os.environ.get("GMAIL_ADDRESS", "")
        password = os.environ.get("GMAIL_APP_PASSWORD", "")
        if address and password:
            gmail = GmailClient(address, password)
        else:
            gmail = None
    label_path = os.environ.get("LABEL_ACTIONS_PATH", "")
    if gmail is not None and label_path and not dry:
        gmail = DeferredLabels(gmail, label_path)

    attention = []  # private email only; also turns the run red
    started = time.time()
    voice_ok = True
    if not dry and tts is None:
        try:
            preflight()
        except AudioError as exc:
            voice_ok = False
            log("voice check failed: " + exc.public_message)
            attention.append(
                "The voice (Kokoro) failed its one sentence check, so no audio was made "
                "and no mail was touched. Everything waits for the next run."
            )

    listen_items = []
    listen_queue_rows = []
    email_items = []
    read_mail_count = 0
    read_label_missing = False
    read_aborted = False
    request_items = []
    request_info = {"count": 0, "over_limit": False}
    if gmail is not None:
        try:
            gmail.ensure_pipeline_labels()
            if do_listen:
                listen_items = _gather_listen(
                    gmail, options.force, _published_titles(ROOT), dry, today, quota, stats,
                    queue_rows=listen_queue_rows,
                )
            if do_read:
                email_items, read_mail_count, read_label_missing, read_aborted = _gather_readaloud_mail(
                    gmail, dry,
                )
                request_items, request_info = _gather_readaloud_requests(gmail, dry)
        except GmailError as exc:
            log(exc.public_message)
            stats["listen_stopped"] = 1
            attention.append(f"Gmail could not be read ({exc.public_message}). Nothing was taken.")
            listen_items, email_items, request_items = [], [], []
        except Exception as exc:  # noqa: BLE001
            log(f"mail read failed: {type(exc).__name__}")
            stats["listen_stopped"] = 1
            attention.append(f"Reading Gmail hit an error ({type(exc).__name__}). Nothing was taken.")
            listen_items, email_items, request_items = [], [], []
    else:
        log("gmail not configured")
        if not dry:
            attention.append("Gmail is not configured (GMAIL_ADDRESS or GMAIL_APP_PASSWORD secret).")

    outcomes = {}
    if not voice_ok:
        listen_items, email_items, request_items = [], [], []
        do_read = False
    if do_listen and (gmail is None or not dry):
        _run_listen(
            options, gmail, client, tts, probe, concat, today, quota, stats, notes, listen_items, dry,
            outcomes=outcomes, attention=attention, started=started,
        )
    if do_listen and not dry and gmail is not None:
        _health_check(listen_queue_rows, outcomes, today, notes, attention)
    if do_read:
        try:
            outcome = _run_readaloud(
                options, gmail, fetch, tts, seen, stats, notes, email_items, dry,
                mail_count=read_mail_count, label_missing=read_label_missing, aborted=read_aborted,
                request_items=request_items, request_info=request_info,
                quota=quota, today=today, started=started,
            )
        except Exception as exc:  # noqa: BLE001
            # Read-aloud must never take the Listen results or the report down with it.
            outcome = None
            log(f"read-aloud failed: {type(exc).__name__}")
            attention.append(f"Read-aloud hit an error ({type(exc).__name__}). Listen was not affected.")
        if outcome == "aborted":
            stats["readaloud_aborted"] = 1
            notes.append("Read-aloud mail was over the safety limit and was not read.")

    secret = os.environ.get("READALOUD_PATH_SECRET", "")
    used_tonight = int(quota.get("audio_pruned_count") or 0) if quota.get("prune_night") == today else 0
    try:
        pruned = prune_audio.prune(
            ROOT,
            gmail=gmail,
            dry_run=dry,
            limit=max(0, prune_audio.MAX_PER_NIGHT - used_tonight),
            secret=secret,
            do_listen=do_listen,
            do_read=do_read,
            rebuild_listen=_rebuild_listen_feed,
            rebuild_read=lambda: build_read_feed(ROOT, secret, BASE),
        )
    except Exception as exc:  # noqa: BLE001
        # A prune error must not hide the episodes already made tonight.
        log(f"prune failed: {type(exc).__name__}")
        attention.append(f"Pruning audio hit an error ({type(exc).__name__}). Existing audio was left in place.")
        pruned = {"deleted": [], "kept": [], "deferred": [], "notes": []}
    stats["audio_pruned"] = len(pruned["deleted"])
    stats["audio_kept"] = len(pruned["kept"])
    stats["audio_deferred"] = len(pruned["deferred"])
    notes.extend(pruned["notes"])
    if not dry:
        quota["prune_night"] = today
        quota["audio_pruned_count"] = used_tonight + len(pruned["deleted"])
    if not dry and pruned["deleted"]:
        problems = list(validate_feed.validate(ROOT, BASE))
        read_root = os.path.join(ROOT, secret)
        if valid_secret(secret) and os.path.isdir(read_root):
            problems.extend(validate_feed.validate(read_root, BASE + secret + "/"))
        if problems:
            log(f"feed check after prune failed: {len(problems)}")
            attention.append("The feed check failed after pruning, so this run should not be pushed.")

    gap = _missed_nights(quota.get("last_run_night"), today)
    if gap:
        notes.insert(0, f"No run reached {gap}. GitHub started those runs too late or not at all. "
                        "This run picked up everything that was waiting.")
    if not dry:
        quota["last_run_night"] = today

    log(public_summary(stats))
    if attention:
        log(f"needs a look: {len(attention)}")
    if not dry and gmail is not None and (_should_mail(stats) or attention or gap):
        try:
            body_notes = (["NEEDS A LOOK:"] + attention + [""] if attention else []) + notes
            try:
                gmail.send_summary(private_summary(stats, body_notes), attention=bool(attention))
            except TypeError:  # a test double without the attention flag
                gmail.send_summary(private_summary(stats, body_notes))
            log("summary sent")
        except GmailError as exc:
            log(exc.public_message)
    if not dry:
        _save(QUOTA_PATH, quota)
        _save(SEEN_PATH, {"ids": sorted(seen)})
    if stats["listen_stopped"] or stats["readaloud_aborted"] or attention:
        # A red run is the second alarm: GitHub mails the repo owner on failure.
        return 1
    return 0


# Counts that describe what is still waiting, not what this run did. A run that
# only has these to say sends no mail, so extra runs in one night stay quiet.
_QUIET_STATS = ("listen_left", "audio_kept", "audio_deferred")


def _should_mail(stats):
    return any(value for key, value in stats.items() if key not in _QUIET_STATS)


def _missed_nights(last_night, today):
    """Plain words for nights with no run between last_night and today, or ""."""
    from datetime import date, timedelta
    try:
        last = date.fromisoformat(str(last_night))
        now = date.fromisoformat(str(today))
    except ValueError:
        return ""
    missed = []
    day = last + timedelta(days=1)
    while day < now and len(missed) < 8:
        missed.append(day)
        day += timedelta(days=1)
    if not missed:
        return ""
    words = [d.strftime("%b %-d") for d in missed]
    if len(words) == 1:
        return f"the night of {words[0]}"
    return "the nights of " + ", ".join(words[:-1]) + " and " + words[-1]


def _published_titles(repo):
    """Titles already on the Listen feed. Channel title is ignored."""
    found = set()
    titles_path = os.path.join(repo, "titles.json")
    if os.path.exists(titles_path):
        with open(titles_path, encoding="utf-8") as fh:
            data = json.load(fh)
        for value in data.values():
            token = norm_title(str(value))
            if token:
                found.add(token)
    feed_path = os.path.join(repo, "feed.xml")
    if os.path.exists(feed_path):
        with open(feed_path, encoding="utf-8") as fh:
            text = fh.read()
        for match in re.finditer(r"<item>.*?<title>(.*?)</title>", text, re.S):
            token = norm_title(html.unescape(match.group(1)))
            if token:
                found.add(token)
    return found


def _listen_title(subject, kind):
    if kind == "request":
        return re.sub(r"(?i)^listen request:\s*", "", subject or "").strip()
    return re.sub(r"(?i)^listen:\s*", "", subject or "").strip()


def _gather_listen(gmail, force, feed_titles, dry, today, quota, stats, queue_rows=None):
    """Header-only Listen queue. Old mail and titles already on the feed are dropped.

    Bodies are fetched only for a live batch, after this filter.
    """
    names = gmail.ensure_pipeline_labels()
    request_uids = list(gmail.search(QUERY_LISTEN_REQUEST))
    if has_label(names, SOURCE_LABEL_LISTEN):
        ready_uids = list(gmail.search(QUERY_LISTEN_READY))
        ready_missing = False
    else:
        ready_uids = []
        ready_missing = True
    kind_of = {}
    order = []
    for uid in request_uids:
        if uid not in kind_of:
            order.append(uid)
            kind_of[uid] = "request"
    for uid in ready_uids:
        if uid not in kind_of:
            order.append(uid)
            kind_of[uid] = "script"
    headers = gmail.fetch_headers(order) if order else {}
    kept = []
    before = on_feed = reports = transcripts = 0
    for uid in order:
        meta = headers.get(str(uid)) or headers.get(uid) or {}
        when = meta.get("date")
        subject = meta.get("subject") or ""
        if is_summary_subject(subject):
            # This workflow's own report, labeled Listen by a Gmail filter. Not an episode.
            reports += 1
            continue
        if is_transcript_subject(subject):
            # The script we mailed back. Not a new episode, even if a filter labels it Listen.
            transcripts += 1
            continue
        decision = keep_listen(when, _listen_title(subject, kind_of[uid]), feed_titles, force)
        if decision == "before-cutoff":
            before += 1
            continue
        if decision == "on-feed":
            on_feed += 1
            continue
        stamp = int(when.timestamp()) if when is not None else 0
        kept.append({
            "uid": uid,
            "message_id": uid,
            "kind": kind_of[uid],
            "date": stamp,
            "subject": subject,
            "dry": True,
        })
    limit = slots_remaining(quota, today, force=force)
    take = len(select_batch(kept, limit))
    prefix = "dry-run " if dry else ""
    missing = " label-missing" if ready_missing else ""
    log(
        f"{prefix}listen queue {len(kept)} would take {take} "
        f"request {len(request_uids)} ready {len(ready_uids)}{missing} "
        f"before-cutoff {before} already-on-feed {on_feed} "
        f"reports-ignored {reports} transcripts-ignored {transcripts}"
    )
    if queue_rows is not None:
        queue_rows.extend(kept)
    stats["listen_left"] = max(0, len(kept) - take)
    if dry:
        return kept
    full = []
    for item in select_batch(kept, limit):
        fetched = gmail.fetch(item["uid"])
        fetched["kind"] = item["kind"]
        fetched["date"] = item["date"]
        fetched["message_id"] = fetched.get("message_id") or item["uid"]
        full.append(fetched)
    return full


def _gather_readaloud_mail(gmail, dry):
    """Read-aloud mail, or an empty queue when its label does not exist.

    Returns (items, count, label_missing, aborted). A count over the sanity
    limit aborts. Bodies are not fetched on a dry run or after an abort.
    """
    names = gmail.ensure_pipeline_labels()
    if not has_label(names, SOURCE_LABEL_READ_ALOUD):
        return [], 0, True, False
    uids = list(gmail.search(QUERY_READ_ALOUD))
    if len(uids) > READALOUD_MAIL_LIMIT:
        return [], len(uids), False, True
    if dry:
        return [], len(uids), False, False
    items = []
    for uid in uids:
        items.append(_email_item(gmail.fetch(uid)))
    return items, len(uids), False, False


def _gather_readaloud_requests(gmail, dry):
    """Self-sent "Read-aloud request:" mail. One article link each, or the article pasted in.

    Returns (items, info). Over the limit only the oldest READALOUD_REQUEST_LIMIT
    are read and the rest wait for a later run, so a long queue never freezes.
    Bodies are not fetched on a dry run. A mail from anyone but the mailbox owner
    is ignored.
    """
    uids = list(gmail.search(QUERY_READALOUD_REQUEST))
    if all(str(uid).isdigit() for uid in uids):
        uids.sort(key=int)  # IMAP UIDs grow with time: oldest first
    info = {"count": len(uids), "over_limit": len(uids) > READALOUD_REQUEST_LIMIT}
    uids = uids[:READALOUD_REQUEST_LIMIT]
    if dry:
        return [], info
    owner = (getattr(gmail, "address", "") or os.environ.get("GMAIL_ADDRESS", "")).strip().lower()
    items = []
    for uid in uids:
        row = gmail.fetch(uid)
        if not is_readaloud_request(row.get("subject")):
            continue
        sender = str(row.get("from") or "").lower()
        if owner and "from" in row and owner not in sender:
            continue
        url = readaloud_request_url(row.get("body"))
        title = readaloud_request_title(row.get("subject"))
        pasted = "" if url else readaloud_request_text(row.get("body"))
        item = Item("gmail-request", "", canonical_url(url), title, text=pasted, from_email=False)
        item.gmail_uid = uid
        item.is_request = True
        item.pasted = bool(pasted)
        item.no_link = not url and not pasted
        items.append(item)
    return items, info


def _run_listen(options, gmail, client, tts, probe, concat, today, quota, stats, notes, items, dry,
                outcomes=None, attention=None, started=None):
    """One episode at a time. One failure does not end the night for the rest.

    A failed item keeps its mail unlabeled, so it is tried again next run.
    Only a content failure (the episode came back unusable) counts toward
    parking it for a human. Outages and voice errors never park anything.
    """
    outcomes = outcomes if outcomes is not None else {}
    attention = attention if attention is not None else []
    started = started or time.time()
    if not os.environ.get("PERPLEXITY_API_KEY") and client is None:
        if any(item.get("kind") == "request" for item in items):
            log("requests skipped: perplexity not configured")
            attention.append("Listen requests are waiting, but PERPLEXITY_API_KEY is not set.")
            for item in items:
                if item.get("kind") == "request":
                    outcomes[_queue_key(item)] = "perplexity not configured"
            items = [item for item in items if item.get("kind") != "request"]
    limit = slots_remaining(quota, today, force=options.force)
    batch = select_batch(items, limit)
    if dry:
        log(f"dry-run listen queue {len(items)} would take {len(batch)}")
        return
    if client is None and any(item.get("kind") == "request" for item in batch):
        client = PerplexityClient()
    requests_blocked = None
    audio_failures = 0
    for item in batch:
        if item.get("dry"):
            continue
        key = _queue_key(item)
        if time.time() - started > NIGHT_BUDGET_SECONDS:
            outcomes[key] = "out of time tonight"
            log("listen: out of time, the rest waits for the next run")
            continue
        if item.get("kind") == "request" and requests_blocked:
            outcomes[key] = requests_blocked
            continue
        if audio_failures >= 2:
            outcomes[key] = "voice failing tonight"
            continue
        try:
            if hasattr(client, "reset"):
                client.reset()  # the Perplexity call cap is per episode, not per night
            outcome = _one_listen(item, gmail, client, tts, probe, concat, notes)
        except PerplexityError as exc:
            message = exc.public_message
            kind = getattr(exc, "kind", "other")
            log(message)
            stats["listen_stopped"] = 1
            outcomes[key] = message
            if kind == "account":
                requests_blocked = message
                attention.append(
                    f"Perplexity refused the key or the balance ({message}). "
                    "Check the API key and top up the prepaid credit. Requests wait until then."
                )
            elif kind == "transient":
                requests_blocked = message
                attention.append(f"Perplexity stayed busy or unreachable after retries ({message}).")
            else:
                if _content_failure(quota, gmail, item, today, stats, notes):
                    continue
                attention.append(f"A Listen request failed ({message}). It will be tried again.")
            continue
        except AudioError as exc:
            log(exc.public_message)
            stats["listen_stopped"] = 1
            audio_failures += 1
            outcomes[key] = exc.public_message
            attention.append(f"The voice failed on a Listen episode ({exc.public_message}). It will be tried again.")
            continue
        except GmailError as exc:
            log(exc.public_message)
            stats["listen_stopped"] = 1
            outcomes[key] = exc.public_message
            attention.append(f"Gmail failed during a Listen episode ({exc.public_message}).")
            continue
        except Exception as exc:  # noqa: BLE001
            # Class name only. A message could carry a title or a path.
            log(f"listen item failed: {type(exc).__name__}")
            stats["listen_stopped"] = 1
            outcomes[key] = f"unexpected {type(exc).__name__}"
            attention.append(f"A Listen item hit an unexpected error ({type(exc).__name__}). It will be tried again.")
            continue
        outcomes[key] = outcome
        if outcome == "listen_duplicate":
            clear_failure(quota, item.get("message_id"))
            continue
        stats[outcome] = stats.get(outcome, 0) + 1
        if outcome in ("listen_published", "listen_held"):
            note_slot(quota, today)
        if outcome == "listen_published":
            clear_failure(quota, item.get("message_id"))


def _queue_key(item):
    """Stable, private key for one queued mail: a hash of its Gmail uid."""
    return message_hash("uid:" + str(item.get("uid")))


def _content_failure(quota, gmail, item, today, stats, notes):
    """Count a content failure. Park the mail only after repeated nights. True when parked."""
    note_failure(quota, item.get("message_id"))
    if should_park(quota, item.get("message_id")) and gmail is not None:
        gmail.mark_listen_held(item["uid"])
        note_slot(quota, today)
        stats["listen_held"] += 1
        subject = (item.get("subject") or "").strip()
        notes.append(f"Parked after failing on several nights: {subject}. Remove the Listen-held label to try again.")
        log("listen parked after repeated failures")
        return True
    return False


def _health_check(queue_rows, outcomes, today, notes, attention):
    """Every Listen item still waiting is tracked by hash, and flagged when it lingers."""
    # Listen mail still waiting, by message hash only (the repository is public).
    pending_path = os.path.join(ROOT, "state", "listen-pending.json")
    pending = _load(pending_path, {})
    by_key = {_queue_key(row): row for row in queue_rows}
    fresh = {}
    for key, row in by_key.items():
        outcome = outcomes.get(key)
        if outcome in ("listen_published", "listen_held", "listen_duplicate"):
            continue  # done, or with a person now
        entry = dict(pending.get(key) or {"first_night": today, "nights": 0})
        if entry.get("last_night") != today:
            entry["nights"] = int(entry.get("nights") or 0) + 1
            entry["last_night"] = today
        if outcome:
            entry["last_error"] = str(outcome)[:80]
        fresh[key] = entry
        subject = (row.get("subject") or "").strip()
        if outcome:
            notes.append(f"Not published yet, will retry: {subject} ({outcome}).")
        if entry["nights"] >= WAITING_NIGHTS_FLAG and entry.get("flagged_night") != today:
            entry["flagged_night"] = today
            attention.append(
                f"Still waiting after {entry['nights']} nights: {subject}"
                + (f" (last error: {entry['last_error']})" if entry.get("last_error") else "")
                + "."
            )
    _save(pending_path, fresh)


def _one_listen(item, gmail, client, tts, probe, concat, notes):
    names, hold_words = _names()
    if item["kind"] == "request":
        parsed = parse_request(item["subject"], item["body"])
        scrubbed_brief, details = scrub_text(parsed["brief"], names, hold_words)
        scrubbed_title, title_details = scrub_text(parsed["title"], names, hold_words)
        if details or title_details:
            _hold_listen(gmail, item, notes, details + title_details)
            return "listen_held"
        if client is None:
            raise PerplexityError("perplexity not configured")
        draft = write_episode(
            scrubbed_brief,
            title=scrubbed_title,
            minutes=parsed["minutes"],
            deep=parsed["deep"],
            client=client,
            prompt=load_prompt(),
        )
        spoken_body, details = scrub_text(draft.body, names, hold_words)
        if details:
            _hold_listen(gmail, item, notes, details)
            return "listen_held"
        if has_dash(spoken_body):
            spoken_body = prepare_spoken(spoken_body)
        # Drop a leaked "For your run. About N minutes." first line only. The old
        # pattern ran with re.S, so ".*" ate the whole episode and every draft
        # that began with that line was held as "short".
        spoken_body = re.sub(r"(?i)\Afor your run\.[^\n]*\n*", "", spoken_body.lstrip()).strip()
        if len(spoken_body.split()) < 200:
            # Not a privacy hold: the mail stays queued and is written again next run.
            raise PerplexityError("episode came back too short", kind="content")
        title = scrubbed_title
        slug = slugify(title)
        dest = os.path.join(ROOT, "episodes", slug + ".mp3")
        created = not os.path.exists(dest)
        if created:
            minutes = synthesize_listen(spoken_body, dest, tts=tts, probe=probe, concat=concat)
            script = opening_line(minutes) + "\n\n" + spoken_body
        else:
            script = "For your run.\n\n" + spoken_body
        _commit_listen(gmail, item, title, slug, dest, script, created)
        if not created:
            log("listen already on the feed")
            return "listen_duplicate"
        log("listen published 1")
        return "listen_published"

    # Already written episode. TTS the script as it arrived, after the scrub.
    title = script_title(item["subject"], item["body"])
    script, details = scrub_text(item["body"], names, hold_words)
    if len(script.strip()) < 40:
        _hold_listen(gmail, item, notes, details or ["empty"])
        return "listen_held"
    if details:
        _hold_listen(gmail, item, notes, details)
        return "listen_held"
    title, _ = scrub_text(title, names, hold_words)
    slug = slugify(title)
    dest = os.path.join(ROOT, "episodes", slug + ".mp3")
    created = not os.path.exists(dest)
    if created:
        synthesize_script(script, dest, tts=tts)
    _commit_listen(gmail, item, title, slug, dest, script, created)
    if not created:
        log("listen already on the feed")
        return "listen_duplicate"
    log("listen published 1")
    return "listen_published"


def _commit_listen(gmail, item, title, slug, dest, script, created):
    """Mail the full script, then put the episode on the feed.

    The mail goes out before the episode counts as published. If it fails,
    a file this call just created is removed so the feed stays valid and the
    request is tried again. A file that was already on the feed stays.
    """
    if gmail is not None:
        try:
            gmail.send_transcript(title, script)
        except GmailError:
            if created and os.path.exists(dest):
                try:
                    os.remove(dest)
                except OSError:
                    pass
            raise
    _add_listen_title(slug, title)
    _rebuild_listen_feed()
    if gmail is not None:
        gmail.mark_listen_published(item["uid"])


def _hold_listen(gmail, item, notes, details):
    if gmail is not None:
        gmail.mark_listen_held(item["uid"])
    # Subject stays in the private note, never in the log.
    subject = (item.get("subject") or "").strip()
    why = ", ".join(details) if details else "needs a look"
    notes.append(f"Held: {subject} ({why}).")
    log("listen held 1")


def _email_item(row):
    title = re.sub(r"(?i)^(re|fw|fwd):\s*", "", row.get("subject") or "").strip()
    item = Item(
        "gmail",
        "Email",
        "",
        title or "Read aloud",
        text=row.get("body") or "",
        from_email=True,
    )
    item.gmail_uid = row.get("uid")
    return item


def _readaloud_used(quota, today):
    """Read-aloud picks already made this night. Late and backup runs share the cap."""
    night = quota.get("readaloud_night")
    if night != today:
        return 0, 0
    return int(quota.get("readaloud_rss_used") or 0), int(quota.get("readaloud_requests_used") or 0)


def _note_readaloud(quota, today, rss=0, requests=0):
    if quota.get("readaloud_night") != today:
        quota["readaloud_night"] = today
        quota["readaloud_rss_used"] = 0
        quota["readaloud_requests_used"] = 0
    quota["readaloud_rss_used"] = int(quota.get("readaloud_rss_used") or 0) + rss
    quota["readaloud_requests_used"] = int(quota.get("readaloud_requests_used") or 0) + requests


def _run_readaloud(options, gmail, fetch, tts, seen, stats, notes, email_items, dry,
                   mail_count=0, label_missing=False, aborted=False,
                   request_items=None, request_info=None, quota=None, today=None, started=None):
    request_items = request_items or []
    request_info = request_info or {"count": 0, "over_limit": False}
    if aborted:
        log(f"read-aloud aborted: mail {mail_count} over limit {READALOUD_MAIL_LIMIT}")
        return "aborted"
    secret = os.environ.get("READALOUD_PATH_SECRET", "")
    if not dry and not valid_secret(secret):
        log("read-aloud skipped: path secret missing or invalid")
        return
    try:
        config = load_config()
    except (OSError, ValueError):
        log("read-aloud skipped: sources config unreadable")
        return
    fetch = fetch or __import__("readaloud").http_get
    prefix = "dry-run " if dry else ""
    if label_missing:
        log(f"{prefix}readaloud mail 0 label-missing")
    else:
        log(f"{prefix}readaloud mail {mail_count}")
    log(f"{prefix}readaloud requests {request_info['count']}")
    if request_info["over_limit"]:
        log(f"read-aloud requests over limit {READALOUD_REQUEST_LIMIT}")
        notes.append(
            f"{request_info['count']} read-aloud requests are waiting. The oldest "
            f"{READALOUD_REQUEST_LIMIT} were looked at; the rest wait for the next run."
        )
    if dry:
        count = (0 if label_missing else mail_count) + request_info["count"]
        for source in config["sources"]:
            if not source.get("enabled", True):
                continue
            try:
                listed = listing_for_source(source, fetch)
            except RuntimeError:
                log(f"read-aloud source unavailable: {source['id']}")
                continue
            log(f"dry-run readaloud source {source['id']} {len(listed)}")
            count += len(listed)
        cap = int(config.get("max_per_night") or 2)
        log(f"dry-run readaloud candidates {count} cap {cap}")
        return None

    try:
        names, hold_words = _names()
    except PerplexityError as exc:
        log(exc.public_message)
        return

    groups = []
    if email_items:
        groups.append(("", email_items))
    for source in config["sources"]:
        if not source.get("enabled", True):
            continue
        try:
            listed = listing_for_source(source, fetch)
        except RuntimeError:
            log(f"read-aloud source unavailable: {source['id']}")
            continue
        groups.append((source["id"], listed))

    cap = int(config.get("max_per_night") or 2)
    quota = quota if quota is not None else {}
    rss_used, requests_used = _readaloud_used(quota, today)
    cap = max(0, cap - rss_used)
    requests_cap = max(0, READALOUD_REQUESTS_PER_NIGHT - requests_used)
    skips = {"n": 0}

    def readable(item):
        if item.from_email:
            status = _email_readable(item, fetch, config)
        else:
            status = fill_text(item, fetch)
        item.last_status = status
        if status == "skip":
            skips["n"] += 1
        return status

    # Requests are his picks. They have their own nightly cap, apart from the RSS cap.
    pending = []
    pending_ids = set()
    for item in request_items:
        if item.no_link:
            notes.append(f"Read-aloud skipped (no link and no article text in the request): {item.title}.")
            _mark_request(gmail, item, "published")
        elif item.identity in pending_ids:
            # The same article sent twice in one batch. The first copy carries it.
            notes.append(f"Read-aloud skipped (sent more than once): {item.title}.")
            _mark_request(gmail, item, "published")
        elif item.identity in seen:
            notes.append(f"Read-aloud skipped (already read): {item.title}.")
            _mark_request(gmail, item, "published")
        else:
            if getattr(item, "pasted", False):
                item.source_name = "your pasted text"
            else:
                item.source_name = _source_name(item.url, config) or ""
                if not item.source_name or item.source_name == "Email":
                    item.source_name = _host_name(item.url)
            pending.append(item)
            pending_ids.add(item.identity)
    try:
        chosen_requests, remember = select_for_night(
            [("", pending if requests_cap else [])], seen, requests_cap, readable,
        )
        chosen, remember_rss = select_for_night(
            groups if cap else [], seen, cap, readable, bootstrap=config.get("bootstrap") or "newest",
        )
    except Exception:
        log("read-aloud collect failed")
        return
    remember = set(remember) | set(remember_rss)
    chosen = chosen_requests + chosen
    for ident in remember:
        seen.add(ident)
    stats["readaloud_skipped"] += skips["n"]

    published_ok = []
    for item in chosen:
        if started is not None and time.time() - started > NIGHT_BUDGET_SECONDS:
            # Leave room for the commit. Unread items stay open for the next run.
            seen.discard(item.identity)
            notes.append(f"Read-aloud left for the next run (out of time): {item.title}.")
            continue
        script, details = scrub_text(
            spoken_script(item), names, hold_words,
            check_initials=item.from_email or getattr(item, "pasted", False),
        )
        if details:
            stats["readaloud_held"] += 1
            notes.append(f"Read-aloud held: {item.title} ({', '.join(details)}).")
            log("read-aloud held 1")
            uid = getattr(item, "gmail_uid", None)
            if uid and gmail is not None:
                gmail.mark_readaloud_held(uid)
            # Public articles stay eligible. A hold must not stick them in the seen set.
            if not item.from_email:
                seen.discard(item.identity)
            continue
        if has_dash(script):
            script = prepare_spoken(script)
        slug = slugify(item.title)
        dest_dir = os.path.join(ROOT, secret, "episodes")
        dest = os.path.join(dest_dir, slug + ".mp3")
        if os.path.exists(dest):
            slug = slugify(item.title + " " + item.identity[:6])
            dest = os.path.join(dest_dir, slug + ".mp3")
        try:
            synthesize_script(script, dest, tts=tts)
            add_read_title(ROOT, secret, slug, item.title)
            record_read_source(ROOT, secret, slug, item.url)
            build_read_feed(ROOT, secret, BASE)
        except AudioError as exc:
            log(exc.public_message)
            seen.discard(item.identity)
            continue
        except Exception:
            # Do not log the exception: the path and the filename can carry the secret or a title.
            log("read-aloud item failed")
            seen.discard(item.identity)
            continue
        stats["readaloud_published"] += 1
        published_ok.append(item)
        if getattr(item, "is_request", False):
            _note_readaloud(quota, today, requests=1)
        else:
            _note_readaloud(quota, today, rss=1)
        log("read-aloud published 1")

    if gmail is not None:
        done = set(id(item) for item in published_ok)
        for item in list(email_items) + pending:
            uid = getattr(item, "gmail_uid", None)
            if not uid:
                continue
            try:
                if id(item) in done:
                    gmail.mark_readaloud_published(uid)
                elif getattr(item, "last_status", None) == "skip":
                    gmail.mark_readaloud_published(uid)
                    notes.append(f"Read-aloud skipped (not free to read): {item.title}.")
            except GmailError as exc:
                log(exc.public_message)


def _mark_request(gmail, item, how):
    if gmail is None:
        return
    uid = getattr(item, "gmail_uid", None)
    if not uid:
        return
    try:
        if how == "held":
            gmail.mark_readaloud_held(uid)
        else:
            gmail.mark_readaloud_published(uid)
    except GmailError as exc:
        log(exc.public_message)


def _host_name(url):
    host = url.split("/")[2] if "://" in url else ""
    return host[4:] if host.startswith("www.") else host


def _email_readable(item, fetch, config):
    """Prefer a free linked article. Fall back to a long forwarded body."""
    from readaloud import canonical_url, looks_paywalled
    body = item.text or ""
    for url in urls_in(body):
        probe = Item(item.source_id, item.source_name, canonical_url(url), item.title, from_email=True)
        status = fill_text(probe, fetch)
        if status == "ok":
            item.url = probe.url
            item.text = probe.text
            item.source_name = _source_name(probe.url, config)
            return "ok"
        if status == "later":
            break
    if len(body) >= 400 and not looks_paywalled(body):
        item.text = body
        return "ok"
    return "skip"


def _source_name(url, config):
    host = url.split("/")[2] if "://" in url else ""
    for source in config.get("sources") or []:
        if host and host in (source.get("url") or ""):
            return source["name"]
    return "Email"


def main(argv=None):
    options = parse_args(argv if argv is not None else sys.argv[1:])
    # Live Gmail items need their uid kept after the article URL replaces item.url.
    # queue() returns dicts for email; adapt them here when not injected.
    return run(options)


if __name__ == "__main__":
    sys.exit(main())
