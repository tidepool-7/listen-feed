"""Nightly Listen and read-aloud publisher.

Public logs get counts only. Email bodies, episode scripts, titles of held
items, and the read-aloud path are not printed.

  python3 tools/nightly.py            # real run
  python3 tools/nightly.py --dry-run  # count the queues, change nothing
"""
import argparse
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from audio import AudioError, synthesize_listen, synthesize_script
from feed_readaloud import add_title as add_read_title
from feed_readaloud import build as build_read_feed
from feed_readaloud import valid_secret
from gmail_client import (
    GmailClient,
    GmailError,
    QUERY_LISTEN_READY,
    QUERY_LISTEN_REQUEST,
    QUERY_READ_ALOUD,
    parse_request,
    private_summary,
    public_summary,
    script_title,
    urls_in,
)
from listen_queue import (
    clear_failure,
    note_failure,
    note_slot,
    select_batch,
    should_park,
    slots_remaining,
)
from logutil import log
from perplexity import PerplexityClient, PerplexityError
from readaloud import (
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
from toronto import gate_decision, toronto_now
from write_episode import load_prompt, write_episode

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = "https://tidepool-7.github.io/listen-feed/"
QUOTA_PATH = os.path.join(ROOT, "state", "listen-quota.json")
SEEN_PATH = os.path.join(ROOT, "state", "readaloud-seen.json")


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
    return toronto_now(now).date().isoformat()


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

    listen_items = []
    email_items = []
    if gmail is not None:
        try:
            # Dry counts are already Items. Live read-aloud rows are dicts and
            # only that branch may build email_items from them.
            listen_items, email_items = _load_mailbox(gmail, dry)
        except GmailError as exc:
            log(exc.public_message)
            stats["listen_stopped"] = 1
            listen_items, email_items = [], []
    else:
        log("gmail not configured")

    if do_listen:
        _run_listen(
            options, gmail, client, tts, probe, concat, today, quota, stats, notes, listen_items, dry,
        )
    if do_read:
        _run_readaloud(
            options, gmail, fetch, tts, seen, stats, notes, email_items, dry,
        )

    log(public_summary(stats))
    if not dry and gmail is not None and _should_mail(stats):
        try:
            gmail.send_summary(private_summary(stats, notes))
            log("summary sent")
        except GmailError as exc:
            log(exc.public_message)
    if not dry:
        _save(QUOTA_PATH, quota)
        _save(SEEN_PATH, {"ids": sorted(seen)})
    return 0 if not stats["listen_stopped"] else 1


def _should_mail(stats):
    return any(stats.values())


def _load_mailbox(gmail, dry):
    """Return (listen dicts, read-aloud Items).

    A dry run must not touch the live-only row list. That list does not exist
    on the dry path, and converting the dry Items again would drop the count.
    """
    if dry:
        return _dry_counts(gmail)
    listen_items, email_rows = gmail.queue()
    return listen_items, [_email_item(row) for row in email_rows]


def _dry_counts(gmail):
    """Count without downloading bodies."""
    requests = gmail.search(QUERY_LISTEN_REQUEST)
    scripts = gmail.search(QUERY_LISTEN_READY)
    reads = gmail.search(QUERY_READ_ALOUD)
    # Placeholders carry only a date so the queue math can run. No subjects.
    listen = [{"kind": "request", "date": index, "uid": uid, "message_id": uid, "dry": True}
              for index, uid in enumerate(requests)]
    listen += [{"kind": "script", "date": index, "uid": uid, "message_id": uid, "dry": True}
               for index, uid in enumerate(scripts)]
    email_items = []
    for uid in reads:
        email_items.append(Item("gmail", "Email", "gmail://" + uid, "email", from_email=True))
    return listen, email_items


def _run_listen(options, gmail, client, tts, probe, concat, today, quota, stats, notes, items, dry):
    if not os.environ.get("PERPLEXITY_API_KEY") and client is None:
        if any(item.get("kind") == "request" for item in items):
            log("requests skipped: perplexity not configured")
            items = [item for item in items if item.get("kind") != "request"]
    limit = slots_remaining(quota, today, force=options.force)
    batch = select_batch(items, limit)
    stats["listen_left"] = max(0, len(items) - len(batch))
    if dry:
        log(f"dry-run listen queue {len(items)} would take {len(batch)}")
        return
    if client is None and any(item.get("kind") == "request" for item in batch):
        client = PerplexityClient()
    for item in batch:
        if item.get("dry"):
            continue
        try:
            outcome = _one_listen(item, gmail, client, tts, probe, concat, notes)
        except (PerplexityError, AudioError, GmailError) as exc:
            note_failure(quota, item.get("message_id"))
            if should_park(quota, item.get("message_id")) and gmail is not None:
                gmail.mark_listen_held(item["uid"])
                note_slot(quota, today)
                stats["listen_held"] += 1
                notes.append("One Listen item was parked after repeated failures.")
                log("listen parked after repeated failures")
                continue
            stats["listen_stopped"] = 1
            log(getattr(exc, "public_message", "listen stopped"))
            # Stop. Do not skip ahead in the queue.
            break
        except Exception:
            stats["listen_stopped"] = 1
            log("listen stopped: unexpected error")
            break
        else:
            if outcome == "listen_duplicate":
                clear_failure(quota, item.get("message_id"))
                continue
            stats[outcome] = stats.get(outcome, 0) + 1
            if outcome in ("listen_published", "listen_held"):
                note_slot(quota, today)
            if outcome == "listen_published":
                clear_failure(quota, item.get("message_id"))
    else:
        return
    # Loop broke on a failure. Items not started stay in the Gmail queue.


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
        spoken_body = re.sub(r"(?is)^for your run\..*(?:\n+|$)", "", spoken_body).strip()
        if len(spoken_body.split()) < 200:
            _hold_listen(gmail, item, notes, ["short"])
            return "listen_held"
        title = scrubbed_title
        slug = slugify(title)
        dest = os.path.join(ROOT, "episodes", slug + ".mp3")
        if os.path.exists(dest):
            _add_listen_title(slug, title)
            _rebuild_listen_feed()
            if gmail is not None:
                gmail.mark_listen_published(item["uid"])
            log("listen already on the feed")
            return "listen_duplicate"
        synthesize_listen(spoken_body, dest, tts=tts, probe=probe, concat=concat)
        _add_listen_title(slug, title)
        _rebuild_listen_feed()
        if gmail is not None:
            gmail.mark_listen_published(item["uid"])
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
    if os.path.exists(dest):
        _add_listen_title(slug, title)
        _rebuild_listen_feed()
        if gmail is not None:
            gmail.mark_listen_published(item["uid"])
        log("listen already on the feed")
        return "listen_duplicate"
    synthesize_script(script, dest, tts=tts)
    _add_listen_title(slug, title)
    _rebuild_listen_feed()
    if gmail is not None:
        gmail.mark_listen_published(item["uid"])
    log("listen published 1")
    return "listen_published"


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


def _run_readaloud(options, gmail, fetch, tts, seen, stats, notes, email_items, dry):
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
    if dry:
        count = len(email_items)
        for source in config["sources"]:
            if not source.get("enabled", True):
                continue
            try:
                listed = listing_for_source(source, fetch)
            except RuntimeError:
                log(f"read-aloud source unavailable: {source['id']}")
                continue
            count += len(listed)
        cap = int(config.get("max_per_night") or 2)
        log(f"dry-run readaloud candidates {count} cap {cap}")
        return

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

    try:
        chosen, remember = select_for_night(
            groups, seen, cap, readable, bootstrap=config.get("bootstrap") or "newest",
        )
    except Exception:
        log("read-aloud collect failed")
        return
    for ident in remember:
        seen.add(ident)
    stats["readaloud_skipped"] += skips["n"]

    published_ok = []
    for item in chosen:
        script, details = scrub_text(spoken_script(item), names, hold_words)
        if details:
            stats["readaloud_held"] += 1
            notes.append(f"Read-aloud held: {item.title} ({', '.join(details)}).")
            log("read-aloud held 1")
            uid = getattr(item, "gmail_uid", None)
            if uid and gmail is not None:
                gmail.mark_readaloud_held(uid)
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
        log("read-aloud published 1")

    if gmail is not None:
        done = set(id(item) for item in published_ok)
        for item in email_items:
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
