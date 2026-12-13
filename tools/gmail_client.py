"""Read the Listen mailbox over IMAP. Read-only except labels and one summary.

The summary is sent only to GMAIL_ADDRESS. Message bodies are never logged.
"""
import email
import imaplib
import re
import smtplib
import time
from datetime import datetime, timezone
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parsedate_to_datetime

IMAP_HOST = "imap.gmail.com"
SMTP_HOST = "smtp.gmail.com"

# Source labels are created by hand. A search for a label that does not exist
# matches every message in the mailbox, so those searches are never sent unless
# IMAP LIST shows the label. Pipeline labels are created here when missing,
# before any search, so -label: exclusions are real labels rather than
# "match everything" queries.
SOURCE_LABEL_LISTEN = "Listen"
SOURCE_LABEL_READ_ALOUD = "Read aloud"
PIPELINE_LABELS = (
    "Listen-published",
    "Listen-held",
    "Read-aloud-published",
    "Read-aloud-held",
)
# Go-live of this publisher. Older Listen mail was already spoken.
LISTEN_GO_LIVE = datetime(2026, 12, 5, 20, 0, tzinfo=timezone.utc)
READALOUD_MAIL_LIMIT = 50
# The nightly report. It must not start with "Listen": Andrew's Gmail filter
# (from and to himself, subject "Listen:") labels it Listen, and the next night
# read the old "Listen nightly" report as a finished episode, held it for the
# initials in it, and spent one of the 3 nightly slots on it.
SUMMARY_SUBJECT = "Podcast nightly report"
SUMMARY_SUBJECT_ATTENTION = "Podcast nightly report: needs a look"
# Quiet reports are filed under this label, already read and out of the inbox,
# so they do not ping his phone. A "needs a look" report is still sent normally.
QUIET_REPORT_LABEL = "Podcast reports"
# Reports sent by this workflow, old and new. Never queued as an episode.
SUMMARY_SUBJECTS = ("listen nightly", "podcast nightly report")
# The spoken script, mailed to the mailbox owner before an episode is published.
# It must not be queued as a new episode if a filter labels it Listen.
TRANSCRIPT_SUBJECT_PREFIX = "listen transcript:"
# Transcripts go to this address and nowhere else.
TRANSCRIPT_RECIPIENT = "andrewdyck95@gmail.com"
# Original finished-episode scripts ("Listen: <title>") and the copies this job sends.
QUERY_LISTEN_SCRIPTS = 'subject:"Listen:" -subject:"Listen request:" -subject:"Listen nightly"'
QUERY_LISTEN_TRANSCRIPTS = 'subject:"Listen transcript:"'
# Read-aloud requests: a self-sent mail with one article link. Found by subject,
# like a Listen request, so no Gmail label or filter is needed.
READALOUD_REQUEST_PREFIX = "read-aloud request:"
# At most this many requests are fetched in one run, oldest first. The rest wait.
READALOUD_REQUEST_LIMIT = 40
# He can send six a day, so three a night let the queue grow without end.
READALOUD_REQUESTS_PER_NIGHT = 8

# Gmail label search uses hyphens for the spaced "Read aloud" label.
# imaplib does not quote arguments, so search() wraps each query.
QUERY_LISTEN_REQUEST = 'subject:"Listen request:" -label:Listen-published -label:Listen-held'
QUERY_LISTEN_READY = "label:Listen -label:Listen-published -label:Listen-held"
QUERY_READ_ALOUD = "label:read-aloud -label:read-aloud-published -label:read-aloud-held"
QUERY_READALOUD_REQUEST = (
    'subject:"Read-aloud request:" -label:Read-aloud-published -label:Read-aloud-held'
)
SEARCH_QUERIES = (QUERY_LISTEN_REQUEST, QUERY_LISTEN_READY, QUERY_READ_ALOUD)


def imap_quote(text):
    """One IMAP quoted-string (RFC 3501). Escapes backslash and double quote."""
    escaped = (text or "").replace("\\", "\\\\").replace('"', '\\"')
    return '"' + escaped + '"'


def mailbox_names(rows):
    """Label names from IMAP LIST data. The mailbox is the last quoted string."""
    names = set()
    for row in rows or []:
        if not row:
            continue
        text = row.decode("utf-8", "replace") if isinstance(row, bytes) else str(row)
        quoted = re.findall(r'"((?:\\.|[^"\\])*)"', text)
        if not quoted:
            continue
        name = quoted[-1].replace('\\"', '"').replace("\\\\", "\\")
        names.add(name)
        if "/" in name:
            names.add(name.rsplit("/", 1)[-1])
    return names


def has_label(names, label):
    return label in (names or set())


def _mailbox_arg(name):
    if re.search(r'[\s()"\\{*%]', name):
        return imap_quote(name)
    return name


def norm_title(text):
    """Compare a subject and a feed title without punctuation or the Listen prefix."""
    cleaned = re.sub(r"(?i)^(listen request|listen)\s*[:.]\s*", "", text or "")
    cleaned = cleaned.casefold()
    cleaned = re.sub(r"[^a-z0-9]+", " ", cleaned).strip()
    if cleaned in ("", "listen"):
        return ""
    return cleaned


def is_summary_subject(subject):
    text = re.sub(r"\s+", " ", (subject or "").strip().lower())
    text = re.sub(r"^(re|fw|fwd):\s*", "", text)
    return any(text.startswith(prefix) for prefix in SUMMARY_SUBJECTS)


def transcript_subject(title):
    """One line, so a title cannot add a second header."""
    clean = " ".join((title or "").split())
    return "Listen transcript: " + clean


def is_transcript_subject(subject):
    text = re.sub(r"\s+", " ", (subject or "").strip().lower())
    text = re.sub(r"^(re|fw|fwd):\s*", "", text)
    return text.startswith(TRANSCRIPT_SUBJECT_PREFIX)


def unwrap_redirect(url):
    """Follow Gmail and Google click-tracking wrappers to the real article.

    https://www.google.com/url?q=https://example.com/a&source=gmail&... is what
    a link pasted into Gmail on a phone can become. Fetching the wrapper gets a
    "Redirect Notice" page, which looked like a too-short article, so every
    Read-aloud request on 7 Dec 2026 was closed as "not free to read".
    """
    import html as _html
    import urllib.parse as _parse
    text = _html.unescape((url or "").strip())
    for _ in range(3):
        parts = _parse.urlsplit(text)
        host = (parts.hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        if not (host.startswith("google.") and parts.path == "/url"):
            break
        query = dict(_parse.parse_qsl(parts.query))
        target = query.get("q") or query.get("url") or ""
        if not re.match(r"https?://", target):
            break
        text = target
    return text


def keep_listen(when, title, feed_titles, force, cutoff=None):
    """Return keep, before-cutoff, or on-feed.

    Mail before go-live is dropped unless forced. A title already on the feed
    is always dropped, including when forced.
    """
    cutoff = LISTEN_GO_LIVE if cutoff is None else cutoff
    if not force:
        if when is None:
            return "before-cutoff"
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        if when < cutoff:
            return "before-cutoff"
    token = norm_title(title)
    if token and token in (feed_titles or set()):
        return "on-feed"
    if not token:
        return "before-cutoff"
    return "keep"


def parse_header_fetch(data):
    """Map uid -> {date, subject} from a UID FETCH of INTERNALDATE and Subject.

    Bodies are not in this response. Subjects stay in the returned dict and
    must not be logged.
    """
    found = {}
    records = []
    for item in data or []:
        if isinstance(item, tuple):
            meta = item[0] if item else b""
            body = item[1] if len(item) > 1 else b""
            if isinstance(meta, str):
                meta = meta.encode("utf-8", "replace")
            if isinstance(body, str):
                body = body.encode("utf-8", "replace")
            records.append((meta or b"", body or b""))
        elif isinstance(item, (bytes, bytearray)) and b"UID" in item:
            records.append((bytes(item), b""))
    for meta, body in records:
        uid_match = re.search(br"UID (\d+)", meta)
        if not uid_match:
            continue
        uid = uid_match.group(1).decode()
        when = None
        date_match = re.search(br'INTERNALDATE "([^"]+)"', meta)
        if date_match:
            try:
                when = parsedate_to_datetime(date_match.group(1).decode())
            except (TypeError, ValueError, OverflowError):
                when = None
        subject = ""
        text = body.decode("utf-8", "replace")
        subject_match = re.search(r"(?im)^Subject:\s*(.*)$", text)
        if subject_match:
            subject = decode_subject(subject_match.group(1).strip())
        found[uid] = {"date": when, "subject": subject}
    return found


def uid_search_command(query, tag="A001"):
    """The UID SEARCH line for an X-GM-RAW query, without CRLF.

    The Gmail query is a single IMAP quoted-string, so spaces and inner
    quotes cannot be read as extra command words.
    """
    return f"{tag} UID SEARCH X-GM-RAW {imap_quote(query)}"


class GmailError(Exception):
    def __init__(self, public_message):
        super().__init__(public_message)
        self.public_message = public_message


def decode_subject(value):
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return str(value)


def _part_text(part):
    payload = part.get_payload(decode=True) or b""
    charset = part.get_content_charset() or "utf-8"
    return payload.decode(charset, "replace")


def body_text(raw_bytes):
    """Prefer text/plain. Fall back to the HTML part, which is how some forwards arrive."""
    msg = email.message_from_bytes(raw_bytes)
    plain = []
    html_parts = []
    parts = msg.walk() if msg.is_multipart() else [msg]
    for part in parts:
        if part.get_content_maintype() == "multipart":
            continue
        if (part.get_content_disposition() or "").lower() == "attachment":
            continue
        kind = part.get_content_type()
        if kind == "text/plain":
            plain.append(_part_text(part))
        elif kind == "text/html":
            html_parts.append(_part_text(part))
    if any(chunk.strip() for chunk in plain):
        return "\n".join(plain).strip()
    if html_parts:
        from readaloud import html_to_text
        return html_to_text("\n".join(html_parts))
    return ""


def classify(subject, labels):
    """Return 'request', 'script', 'readaloud', or None.

    A finished item (published or held) is not queued again.
    A Listen request is research-and-write, even if it also carries Listen.
    """
    folded = set()
    for label in labels or []:
        name = label.strip().lstrip("\\")
        folded.add(name.casefold())
    subject_text = (subject or "").strip()
    # This job's own mail. A report or a saved script is not a new episode.
    if is_summary_subject(subject_text) or is_transcript_subject(subject_text):
        return None
    done_listen = "listen-published" in folded or "listen-held" in folded
    if subject_text.lower().startswith("listen request:"):
        return None if done_listen else "request"
    if "listen" in folded and not done_listen:
        return "script"
    if "read aloud" in folded and "read-aloud-published" not in folded:
        return "readaloud"
    return None


def parse_request(subject, body):
    """Pull a title, a minute target, a deep flag, and the brief."""
    title = re.sub(r"(?i)^listen request:\s*", "", subject or "").strip()
    title = title.rstrip(".").strip() or "Untitled"
    minutes = 30
    deep = False
    kept = []
    for line in (body or "").splitlines():
        stripped = line.strip()
        minute_match = re.match(r"(?i)^minutes:\s*(\d+)\s*$", stripped)
        if minute_match:
            minutes = int(minute_match.group(1))
            continue
        if re.match(r"(?i)^deep:\s*(yes|true|on)\s*$", stripped):
            deep = True
            continue
        if re.match(r"(?i)^deep:\s*(no|false|off)\s*$", stripped):
            deep = False
            continue
        kept.append(line)
    if re.search(r"(?i)\bdeep\b", title):
        deep = True
    minutes = max(30, min(60, minutes))
    brief = "\n".join(kept).strip()
    return {"title": title, "minutes": minutes, "deep": deep, "brief": brief}


def script_title(subject, body):
    """Title for an already written episode email. First line, as before."""
    first = ""
    for line in (body or "").splitlines():
        if line.strip():
            first = line.strip()
            break
    if first.lower().startswith("for your run"):
        # The spoken open is not a title. Use the subject.
        title = re.sub(r"(?i)^listen:\s*", "", subject or "").strip()
        return title or "Untitled"
    title = re.sub(r"(?i)^listen\.\s*", "", first).strip().rstrip(".")
    return title or "Untitled"


# Links that change an account or a mailing list when fetched. Never open them.
UNSAFE_URL = re.compile(
    r"unsubscribe|emailremove|opt-?out|list-manage|manage[-_]?(preferences|subscription)"
    r"|remove[-_]?me|/unsub",
    re.I,
)


def unsafe_url(url):
    return bool(UNSAFE_URL.search(url or ""))


def urls_in(text):
    found = re.findall(r"https?://[^\s<>\"]+", text or "")
    cleaned = []
    for url in found:
        url = url.rstrip(").,;]")
        if unsafe_url(url):
            continue
        if url not in cleaned:
            cleaned.append(url)
    return cleaned


def is_readaloud_request(subject):
    return (subject or "").strip().lower().startswith(READALOUD_REQUEST_PREFIX)


def readaloud_request_title(subject):
    text = (subject or "").strip()
    return text[len(READALOUD_REQUEST_PREFIX):].strip() or "Read aloud"


def readaloud_request_url(body):
    """The article link: the first line that is only a public http(s) URL.

    Body text is read only when no usable link is found (see
    readaloud_request_text). Unsafe links, local hosts and bare IP addresses
    are ignored.
    """
    for line in (body or "").splitlines():
        stripped = line.strip().strip("<>").strip()
        if not re.fullmatch(r"https?://\S+", stripped):
            continue
        stripped = unwrap_redirect(stripped)
        if unsafe_url(stripped):
            continue
        host = stripped.split("/")[2].split("@")[-1].split(":")[0].lower()
        if host == "localhost" or re.fullmatch(r"[0-9.]+|\[.*\]", host) or "." not in host:
            continue
        return stripped
    return ""


# A request with no link can carry the article itself, pasted into the body.
# Below this many characters it is a note, not an article, and is closed unread.
READALOUD_PASTED_MIN_CHARS = 400


def readaloud_request_text(body):
    """The pasted article in a request with no usable link, or "".

    Drops a forward header, a "-- " signature and a phone sign-off, then needs
    at least READALOUD_PASTED_MIN_CHARS of text so a short note is never read.
    """
    text = (body or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    text = re.sub(r"(?is)^-+ ?forwarded message ?-+.*?\n\n", "", text, count=1)
    text = re.split(r"(?m)^-- ?$", text, maxsplit=1)[0]
    text = re.sub(r"(?im)^sent from my (iphone|ipad|phone|mac|android).*$", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) < READALOUD_PASTED_MIN_CHARS:
        return ""
    return text


def _label_atom(name):
    if re.search(r"[\s()]", name):
        return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return name


class GmailClient:
    def __init__(self, address, password, connection=None):
        self.address = (address or "").strip()
        self.password = (password or "").replace(" ", "")
        self.connection = connection  # test double, or an imaplib connection

    def connect(self):
        if self.connection is not None:
            return self.connection
        if not self.address or not self.password:
            raise GmailError("gmail not configured")
        for attempt in range(4):
            try:
                mail = imaplib.IMAP4_SSL(IMAP_HOST, timeout=60)
                mail.debug = 0
                mail.login(self.address, self.password)
                self.connection = mail
                # Selecting the mailbox can drop the socket too. Retry the login.
                self._select_all(mail)
                return mail
            except imaplib.IMAP4.abort:
                self._drop()  # dropped connection; try again
            except imaplib.IMAP4.error:
                self._drop()
                raise GmailError("gmail login failed") from None
            except OSError:
                self._drop()
            if attempt == 3:
                raise GmailError("gmail network error") from None
            self._pause(attempt)
        raise GmailError("gmail network error")

    def _drop(self):
        """Forget a socket Gmail has already closed."""
        self.connection = None

    def _pause(self, attempt):
        time.sleep(10 * (attempt + 1))

    def _imap(self, fn):
        """Run one mailbox command. A dropped socket is logged in again.

        Login already retries abort. Search, fetch and label updates did not,
        so a disconnect during the prune scan (8 Dec 2026: "prune failed: abort")
        escaped as a raw IMAP abort and failed the whole nightly job after the
        episodes were already made. abort is a subclass of IMAP4.error, so it
        has to be caught first.
        """
        for attempt in range(4):
            try:
                return fn(self.connect())
            except imaplib.IMAP4.abort:
                self._drop()
            except OSError:
                self._drop()
            except imaplib.IMAP4.error:
                self._drop()
                raise GmailError("gmail command failed") from None
            if attempt == 3:
                raise GmailError("gmail network error") from None
            self._pause(attempt)
        raise GmailError("gmail network error")

    def _select_all(self, mail):
        mailbox = self._all_mail_name(mail)
        status, _ = mail.select(f'"{mailbox}"', readonly=False)
        if status != "OK":
            status, _ = mail.select("INBOX", readonly=False)
        if status != "OK":
            raise GmailError("gmail mailbox unavailable")

    def _all_mail_name(self, mail):
        status, boxes = mail.list()
        if status != "OK":
            return "[Gmail]/All Mail"
        for row in boxes or []:
            if not row:
                continue
            text = row.decode("utf-8", "replace") if isinstance(row, bytes) else str(row)
            if "\\All" in text:
                match = re.search(r'"([^"]+)"\s*$', text)
                if match:
                    return match.group(1)
        return "[Gmail]/All Mail"

    def ensure_pipeline_labels(self):
        """LIST labels, create pipeline labels that are missing, return the name set.

        Does not create Listen or Read aloud. Does not log mailbox contents.
        """
        def run(mail):
            status, rows = mail.list()
            if status != "OK":
                raise GmailError("gmail label list failed")
            names = mailbox_names(rows)
            for label in PIPELINE_LABELS:
                if has_label(names, label):
                    continue
                created, _ = mail.create(_mailbox_arg(label))
                if created != "OK":
                    raise GmailError("gmail label create failed")
                names.add(label)
            return names
        return self._imap(run)

    def fetch_headers(self, uids):
        """INTERNALDATE and Subject only. No message bodies."""
        if not uids:
            return {}
        pending = [str(uid) for uid in uids]

        def run(mail):
            found = {}
            for start in range(0, len(pending), 40):
                chunk = pending[start:start + 40]
                status, data = mail.uid(
                    "FETCH",
                    ",".join(chunk),
                    "(INTERNALDATE BODY.PEEK[HEADER.FIELDS (SUBJECT)])",
                )
                if status != "OK":
                    raise GmailError("gmail header fetch failed")
                found.update(parse_header_fetch(data))
            return found
        return self._imap(run)

    def search(self, raw_query):
        def run(mail):
            # imaplib sends each argument unchanged. A query with spaces or
            # quotes must already be one quoted IMAP string, or Gmail answers
            # BAD "Could not parse command".
            status, data = mail.uid("SEARCH", "X-GM-RAW", imap_quote(raw_query))
            if status != "OK" or not data or not data[0]:
                return []
            blob = data[0].decode("utf-8", "replace") if isinstance(data[0], bytes) else str(data[0])
            return [part for part in blob.split() if part]
        return self._imap(run)

    def fetch(self, uid):
        def run(mail):
            status, data = mail.uid("FETCH", uid, "(BODY.PEEK[] INTERNALDATE)")
            if status != "OK" or not data:
                raise GmailError("gmail fetch failed")
            raw = b""
            for item in data:
                if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
                    raw = bytes(item[1])
                    break
            if not raw:
                raise GmailError("gmail fetch failed")
            msg = email.message_from_bytes(raw)
            subject = decode_subject(msg.get("Subject"))
            labels = self._labels_from_fetch(data) or _labels_header(msg)
            when = 0
            try:
                when = int(parsedate_to_datetime(msg.get("Date")).timestamp())
            except (TypeError, ValueError, OverflowError):
                when = 0
            message_id = (msg.get("Message-ID") or uid).strip()
            return {
                "uid": uid,
                "message_id": message_id,
                "subject": subject,
                "from": str(msg.get("From") or ""),
                "labels": labels,
                "date": when,
                "body": body_text(raw),
            }
        return self._imap(run)

    def _labels_from_fetch(self, data):
        labels = []
        for item in data:
            blob = item[0] if isinstance(item, tuple) else item
            if not isinstance(blob, (bytes, bytearray)):
                continue
            text = blob.decode("utf-8", "replace")
            match = re.search(r"X-GM-LABELS \((.*)\)", text)
            if not match:
                continue
            labels.extend(re.findall(r'"((?:\\.|[^"\\])*)"|([^\s()]+)', match.group(1)))
        names = []
        for quoted, bare in labels:
            name = quoted or bare
            name = name.replace('\\"', '"').replace("\\\\", "\\")
            if name:
                names.append(name)
        return names

    def store_labels(self, uid, add=(), remove=()):
        def run(mail):
            if add:
                atoms = " ".join(_label_atom(name) for name in add)
                status, _ = mail.uid("STORE", uid, "+X-GM-LABELS", f"({atoms})")
                if status != "OK":
                    raise GmailError("gmail label update failed")
            if remove:
                atoms = " ".join(_label_atom(name) for name in remove)
                status, _ = mail.uid("STORE", uid, "-X-GM-LABELS", f"({atoms})")
                if status != "OK":
                    raise GmailError("gmail label update failed")
        self._imap(run)

    def mark_listen_published(self, uid):
        self.store_labels(uid, add=("Listen-published",), remove=("Listen",))

    def mark_listen_held(self, uid):
        self.store_labels(uid, add=("Listen-held",), remove=("Listen",))

    def mark_readaloud_published(self, uid):
        self.store_labels(uid, add=("Read-aloud-published",), remove=("Read aloud",))

    def mark_readaloud_held(self, uid):
        self.store_labels(uid, add=("Read-aloud-held",), remove=("Read aloud",))

    def _deliver(self, message, failure):
        """Send one message to this mailbox only. `failure` is safe to log."""
        if not self.address or "@" not in self.address:
            raise GmailError(failure)
        for attempt in range(3):
            try:
                with smtplib.SMTP(SMTP_HOST, 587, timeout=30) as smtp:
                    smtp.ehlo()
                    smtp.starttls()
                    smtp.ehlo()
                    smtp.login(self.address, self.password)
                    # The recipient list is the mailbox itself. No other address is accepted.
                    smtp.sendmail(self.address, [self.address], message.as_string())
                return
            except smtplib.SMTPAuthenticationError:
                break
            except (smtplib.SMTPException, OSError):
                if attempt < 2:
                    time.sleep(10 * (attempt + 1))
        raise GmailError(failure)

    def _file_quietly(self, message, mailbox=None):
        """Put a message into this mailbox without sending it.

        IMAP APPEND, marked read and kept out of the inbox, so the phone gets no
        notification. Returns True when Gmail took it. On any failure it returns
        False and the caller sends the message the old way, so nothing is lost.
        """
        if not self.address or "@" not in self.address:
            return False
        if "Date" not in message:
            message["Date"] = formatdate(localtime=False)
        if "Message-ID" not in message:
            message["Message-ID"] = make_msgid(domain="listen-feed.local")
        raw = message.as_bytes()

        def run(mail):
            if mailbox:
                mail.create(_mailbox_arg(mailbox))  # "already exists" is fine
                target = _mailbox_arg(mailbox)
            else:
                target = _mailbox_arg(self._all_mail_name(mail))
            status, _ = mail.append(target, "(\\Seen)", imaplib.Time2Internaldate(time.time()), raw)
            return status == "OK"

        try:
            return bool(self._imap(run))
        except GmailError:
            return False

    def send_summary(self, body, attention=False):
        """Send only to the same account. Never anywhere else.

        A plain report is filed quietly under QUIET_REPORT_LABEL. A report that
        needs a look is sent as mail, so it still reaches his phone.
        """
        if not self.address or "@" not in self.address:
            raise GmailError("summary skipped: address missing")
        message = EmailMessage()
        message["Subject"] = SUMMARY_SUBJECT_ATTENTION if attention else SUMMARY_SUBJECT
        message["From"] = self.address
        message["To"] = self.address
        message.set_content(body)
        if not attention and self._file_quietly(message, QUIET_REPORT_LABEL):
            return
        self._deliver(message, "summary email failed")

    def send_transcript(self, title, body):
        """The full spoken script. To the owner only, before the episode is published."""
        if (self.address or "").strip().lower() != TRANSCRIPT_RECIPIENT:
            raise GmailError("transcript skipped: wrong mailbox")
        if not (body or "").strip():
            raise GmailError("transcript skipped: empty script")
        message = EmailMessage()
        message["Subject"] = transcript_subject(title)
        message["From"] = self.address
        message["To"] = TRANSCRIPT_RECIPIENT
        message.set_content(body)
        # Filed in All Mail, already read: kept for the record and for pruning
        # (found by subject), with no phone notification.
        if self._file_quietly(message):
            return
        self._deliver(message, "transcript email failed")

    def queue(self):
        """Oldest-first Listen items, and Read aloud items, without logging text."""
        listen = []
        readaloud = []
        seen = set()
        queries = SEARCH_QUERIES
        for query in queries:
            for uid in self.search(query):
                if uid in seen:
                    continue
                seen.add(uid)
                item = self.fetch(uid)
                kind = classify(item["subject"], item["labels"])
                if kind in ("request", "script"):
                    item["kind"] = kind
                    listen.append(item)
                elif kind == "readaloud":
                    item["kind"] = kind
                    readaloud.append(item)
        listen.sort(key=lambda item: item.get("date") or 0)
        readaloud.sort(key=lambda item: item.get("date") or 0)
        return listen, readaloud


def _labels_header(msg):
    """Fallback when the FETCH metadata line was not parsed."""
    labels = []
    for header in ("X-Gmail-Labels", "X-GM-LABELS"):
        for value in msg.get_all(header) or []:
            labels.extend(part.strip() for part in str(value).split(","))
    return [label for label in labels if label]


def public_summary(stats):
    return (
        f"listen published {stats.get('listen_published', 0)} "
        f"held {stats.get('listen_held', 0)} "
        f"left {stats.get('listen_left', 0)} "
        f"stopped {stats.get('listen_stopped', 0)}; "
        f"readaloud published {stats.get('readaloud_published', 0)} "
        f"skipped {stats.get('readaloud_skipped', 0)} "
        f"held {stats.get('readaloud_held', 0)} "
        f"aborted {stats.get('readaloud_aborted', 0)}; "
        f"pruned {stats.get('audio_pruned', 0)} "
        f"kept {stats.get('audio_kept', 0)} "
        f"deferred {stats.get('audio_deferred', 0)}"
    )


def private_summary(stats, notes):
    """Email body. Notes may name subjects. Never print this."""
    lines = ["Podcast nightly report.", public_summary(stats), ""]
    for note in notes or []:
        lines.append(note)
    lines.append("")
    lines.append("Held mail is labeled Listen-held or left unpublished. Nothing in this message is written to the public log.")
    return "\n".join(lines).strip() + "\n"
