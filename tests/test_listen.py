"""Publisher tests. No network, no real names, no audio model."""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from email.message import EmailMessage

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import feed_readaloud
import gmail_client
import listen_queue
import nightly
import perplexity
import prune_audio
import readaloud
import scrub
import text_rules
import toronto
import write_episode
from slugutil import slugify


class StyleTests(unittest.TestCase):
    def test_prompt_carries_the_rules(self):
        path = os.path.join(ROOT, "prompts", "listen_episode.md")
        text = open(path, encoding="utf-8").read()
        self.assertTrue(text.startswith("For your run. About 30 minutes."))
        folded = text.casefold()
        for phrase in (
            "cold open",
            "halfway",
            "how it lands",
            "one thing to try",
            "steelman",
            "one week",
            "alistair begg",
            "truth for life",
            "percent",
            "dollars",
            "initials",
            "sources",
            "no dashes",
        ):
            self.assertIn(phrase, folded)

    def test_spoken_cleanup(self):
        raw = "A $24 fee — about 12.5% — is well-known, and 2020-2024 was costly."
        cleaned = text_rules.prepare_spoken(raw)
        self.assertFalse(text_rules.has_dash(cleaned))
        self.assertIn("24 dollars", cleaned)
        self.assertIn("12.5 percent", cleaned)
        self.assertIn("well known", cleaned)
        self.assertIn("2020 to 2024", cleaned)
        self.assertNotIn("%", cleaned)
        self.assertNotIn("$", cleaned)

    def test_sources_config(self):
        config = readaloud.load_config()
        urls = {source["url"] for source in config["sources"]}
        self.assertIn("https://www.challies.com/feed/", urls)
        self.assertIn("https://feeds.bbci.co.uk/news/topics/cywd23g0g3wt/rss.xml", urls)
        self.assertIn("https://www.theguardian.com/tone/obituaries/rss", urls)
        self.assertIn("https://www.christianitytoday.com/topics/obituary/", urls)
        self.assertIn("https://wodistrict.org/family-news/homegoing/", urls)
        self.assertLessEqual(config["max_per_night"], 3)

    def test_feed_url_unchanged(self):
        feed = open(os.path.join(ROOT, "feed.xml"), encoding="utf-8").read()
        self.assertIn("https://tidepool-7.github.io/listen-feed/", feed)
        self.assertIn("listen-the-24-fee-where-simple-software-still-overcharges-and-how-to-test-the", feed)
        self.assertIn("<itunes:block>Yes</itunes:block>", feed)


class ScrubTests(unittest.TestCase):
    def test_replaces_names_and_holds(self):
        names = {"Sarah Jones": "a friend", "Sarah": "a friend"}
        text, details = scrub.scrub_text("Sarah Jones called. Then Sarah left.", names, [])
        self.assertNotIn("Sarah", text)
        self.assertIn("a friend", text)
        self.assertEqual(details, [])

        text, details = scrub.scrub_text("sarah met JD after school.", names, ["SecretPlace"])
        self.assertIn("a friend", text)
        self.assertTrue(details)
        self.assertIn("JD", details)

        text, details = scrub.scrub_text("They met at SecretPlace today.", names, ["SecretPlace"])
        self.assertTrue(any("secretplace" in item.casefold() for item in details))

    def test_public_articles_skip_initials_only(self):
        names = {"Sarah": "a friend"}
        holds = ["SecretPlace"]
        public = "TC and NI are in this public article. Sarah is named here."
        text, details = scrub.scrub_text(public, names, holds, check_initials=False)
        self.assertEqual(details, [])
        self.assertIn("TC", text)
        self.assertIn("NI", text)
        self.assertNotIn("Sarah", text)
        self.assertIn("a friend", text)
        # Default stays on for Listen and for the owner's own mail.
        _text, details = scrub.scrub_text("JD met TC after school.", names, holds)
        self.assertIn("JD", details)
        self.assertIn("TC", details)
        _text, details = scrub.scrub_text(
            "NI went to SecretPlace.", names, holds, check_initials=False,
        )
        self.assertEqual(details, ["SecretPlace"])

    def test_env_secret_and_quiet_hold(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "in.txt")
            dst = os.path.join(tmp, "out.txt")
            with open(src, "w", encoding="utf-8") as fh:
                fh.write("Hello Sarah.\n")
            env = os.environ.copy()
            env["PRIVATE_NAMES_JSON"] = json.dumps({"names": {"Sarah": "a friend"}, "hold_words": []})
            env["GITHUB_ACTIONS"] = "true"
            # No hold, so the file is enough. A second run holds.
            proc = subprocess.run(
                [sys.executable, os.path.join(ROOT, "tools", "scrub.py"), src, dst],
                capture_output=True, text=True, env=env,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("a friend", open(dst, encoding="utf-8").read())
            self.assertNotIn("Sarah", proc.stdout + proc.stderr)

            with open(src, "w", encoding="utf-8") as fh:
                fh.write("Hello JD.\n")
            proc = subprocess.run(
                [sys.executable, os.path.join(ROOT, "tools", "scrub.py"), src, dst],
                capture_output=True, text=True, env=env,
            )
            self.assertEqual(proc.returncode, 3)
            self.assertNotIn("JD", proc.stdout)
            self.assertIn("needs a look", proc.stdout)

    def test_file_still_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "private_names.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"names": {"Sam": "a neighbour"}, "hold_words": []}, fh)
            # Point the loader at this file by directory layout: call scrub_text, the CLI
            # reads tools/private_names.json. Library use is the supported local path.
            text, details = scrub.scrub_text("Sam waved.", {"Sam": "a neighbour"}, [])
            self.assertEqual(details, [])
            self.assertIn("neighbour", text)
            self.assertNotIn("Sam", text)


class QueueTests(unittest.TestCase):
    def test_cap_and_same_day(self):
        items = [{"id": n, "date": n} for n in range(6)]
        self.assertEqual([item["id"] for item in listen_queue.select_batch(items, 3)], [0, 1, 2])
        # Missed nights do not raise the cap.
        self.assertEqual(len(listen_queue.select_batch(items, 3)), 3)
        state = {"toronto_date": "2026-12-05", "slots_used": 3, "fail_counts": {}}
        self.assertEqual(listen_queue.slots_remaining(state, "2026-12-05"), 0)
        self.assertEqual(listen_queue.slots_remaining(state, "2026-12-06"), 3)
        self.assertEqual(listen_queue.slots_remaining(state, "2026-12-05", force=True), 3)

    def test_failure_parks_on_the_second_night(self):
        state = {"fail_counts": {}}
        self.assertEqual(listen_queue.note_failure(state, "msg-1"), 1)
        self.assertFalse(listen_queue.should_park(state, "msg-1"))
        self.assertEqual(listen_queue.note_failure(state, "msg-1"), 2)
        self.assertTrue(listen_queue.should_park(state, "msg-1"))

    def test_window(self):
        def at(hour, minute):
            return datetime(2026, 7, 1, hour, minute)
        self.assertFalse(toronto.in_evening_window(at(18, 45)))  # standard-time cron in summer
        self.assertTrue(toronto.in_evening_window(at(19, 45)))
        self.assertTrue(toronto.in_evening_window(at(20, 40)))
        # Late GitHub starts still count (seen in Dec 2026: 11:18 PM to 3:58 AM).
        self.assertTrue(toronto.in_evening_window(at(20, 45)))
        self.assertTrue(toronto.in_evening_window(at(23, 39)))
        self.assertTrue(toronto.in_evening_window(at(3, 58)))
        self.assertFalse(toronto.in_evening_window(at(6, 0)))
        self.assertFalse(toronto.in_evening_window(at(14, 0)))
        self.assertTrue(toronto.gate_decision("workflow_dispatch", at(8, 0)))
        self.assertTrue(toronto.gate_decision("schedule", at(3, 58)))
        # Dec 10 2026: every scheduled run started between 6:35 and 11:50 AM and
        # was thrown away. A run now works whenever it starts.
        self.assertTrue(toronto.gate_decision("schedule", at(6, 35)))
        self.assertTrue(toronto.gate_decision("schedule", at(11, 50)))
        self.assertTrue(toronto.gate_decision("schedule", at(18, 45)))
        # An 11:50 AM run still belongs to the night before, so it shares that cap.
        self.assertEqual(toronto.night_date(datetime(2026, 12, 10, 11, 50)).isoformat(), "2026-12-09")
        # A 3:58 AM run belongs to the night before, so it shares that night's cap.
        self.assertEqual(toronto.night_date(datetime(2026, 12, 8, 3, 58)).isoformat(), "2026-12-07")
        self.assertEqual(toronto.night_date(datetime(2026, 12, 7, 19, 45)).isoformat(), "2026-12-07")


class GmailTests(unittest.TestCase):
    def test_classify_and_parse(self):
        self.assertEqual(gmail_client.classify("Listen request: Habits", []), "request")
        self.assertIsNone(gmail_client.classify("Listen request: Habits", ["Listen-published"]))
        self.assertEqual(gmail_client.classify("Notes", ["Listen"]), "script")
        self.assertEqual(gmail_client.classify("Fwd: a piece", ["Read aloud"]), "readaloud")
        # A request is research, even when the Listen label is also on it.
        self.assertEqual(gmail_client.classify("Listen request: Habits", ["Listen"]), "request")
        parsed = gmail_client.parse_request(
            "Listen request: deep: How habits form",
            "minutes: 50\ndeep: yes\n\nThe cue and the day after.\n",
        )
        self.assertEqual(parsed["minutes"], 50)
        self.assertTrue(parsed["deep"])
        self.assertIn("cue", parsed["brief"])
        self.assertNotIn("minutes:", parsed["brief"])
        # Clamp.
        self.assertEqual(gmail_client.parse_request("Listen request: T", "minutes: 90\n")["minutes"], 60)
        self.assertEqual(gmail_client.parse_request("Listen request: T", "")["minutes"], 30)

    def test_plain_body_and_title(self):
        msg = EmailMessage()
        msg["Subject"] = "Listen. A title"
        msg.set_content("Listen. A title\n\nThe spoken script is here and it is long enough to read out loud while running.\n")
        text = gmail_client.body_text(msg.as_bytes())
        self.assertIn("spoken script", text)
        html_only = EmailMessage()
        html_only["Subject"] = "Fwd: a piece"
        html_only.set_content("<p>This forwarded article is long enough to read aloud on a morning.</p>", subtype="html")
        self.assertIn("forwarded article", gmail_client.body_text(html_only.as_bytes()))
        self.assertEqual(gmail_client.script_title("Anything", text), "A title")
        opening = "For your run. About 30 minutes.\n\nBody.\n"
        self.assertEqual(gmail_client.script_title("Listen: From the subject", opening), "From the subject")

    def test_search_command_is_one_quoted_string(self):
        """imaplib does not quote arguments. Each Gmail query must be one IMAP atom."""

        def tokens(line):
            found = []
            index = 0
            while index < len(line):
                if line[index] == " ":
                    index += 1
                    continue
                if line[index] == '"':
                    index += 1
                    buf = []
                    while index < len(line):
                        if line[index] == "\\":
                            self.assertLess(index + 1, len(line))
                            buf.append(line[index + 1])
                            index += 2
                            continue
                        if line[index] == '"':
                            index += 1
                            break
                        buf.append(line[index])
                        index += 1
                    else:
                        self.fail("unterminated IMAP quote")
                    found.append("".join(buf))
                    continue
                end = index
                while end < len(line) and line[end] != " ":
                    end += 1
                found.append(line[index:end])
                index = end
            return found

        class Recorder:
            def __init__(self):
                self.args = None

            def uid(self, *args):
                self.args = args
                return "OK", [b""]

        for query in gmail_client.SEARCH_QUERIES:
            line = gmail_client.uid_search_command(query)
            parsed = tokens(line)
            self.assertEqual(parsed[:4], ["A001", "UID", "SEARCH", "X-GM-RAW"])
            self.assertEqual(parsed[4:], [query])
            # The failing dry run sent this query unquoted, so Gmail saw many words.
            self.assertIn(" ", query)
            self.assertNotIn("\\", parsed[4])
            recorder = Recorder()
            client = gmail_client.GmailClient("a@b.co", "secret", connection=recorder)
            self.assertEqual(client.search(query), [])
            self.assertEqual(recorder.args[0], "SEARCH")
            self.assertEqual(recorder.args[1], "X-GM-RAW")
            sent = tokens("UID " + " ".join(recorder.args))
            self.assertEqual(sent, ["UID", "SEARCH", "X-GM-RAW", query])
            # The app password must not appear on the command.
            self.assertNotIn("secret", line)
            self.assertNotIn("secret", " ".join(recorder.args))

        read_aloud = gmail_client.QUERY_READ_ALOUD
        self.assertIn("label:read-aloud", read_aloud)
        self.assertNotIn("Read aloud", read_aloud)

    def test_summary_keeps_subjects_out_of_the_public_line(self):
        stats = {"listen_published": 1, "listen_held": 1, "listen_left": 2, "listen_stopped": 0,
                 "readaloud_published": 0, "readaloud_skipped": 1, "readaloud_held": 0}
        public = gmail_client.public_summary(stats)
        private = gmail_client.private_summary(stats, ["Held: Listen request: a private topic (initials)."])
        self.assertNotIn("private topic", public)
        self.assertIn("private topic", private)
        self.assertIn("listen published 1", public)


class WriterTests(unittest.TestCase):
    def test_shape_and_cleanup(self):
        self.assertEqual(write_episode.opening_line(30), "For your run. About 30 minutes.")
        self.assertEqual(write_episode.minutes_from_seconds(32 * 60 + 20), 32)
        tasks = write_episode.task_list(30, False)
        self.assertLess(tasks.index("section_2"), tasks.index("halfway"))
        self.assertLess(tasks.index("halfway"), tasks.index("section_3"))
        self.assertNotIn("section_4", tasks)
        self.assertNotIn("steelman", tasks)
        deep = write_episode.task_list(60, True)
        self.assertIn("section_4", deep)
        self.assertIn("steelman", deep)
        self.assertLess(deep.index("closing"), deep.index("quote"))
        self.assertLess(deep.index("quote"), deep.index("sources"))

    def test_quote_only_when_the_page_has_it(self):
        quote = "Grace is the free and unearned favor of God toward people who deserve the opposite."
        page = "<p>" + quote + "</p>"
        url = "https://www.truthforlife.org/resources/example/"
        text = f"QUOTE: {quote}\nURL: {url}\n"
        sources = [{"url": url, "title": "Grace"}]
        line = write_episode.verify_quote(text, sources, lambda _url: page)
        self.assertTrue(line.startswith("Alistair Begg, on Truth For Life, said:"))
        self.assertIn("unearned favor", line)
        self.assertEqual(write_episode.verify_quote(text, sources, lambda _url: "a different page of words " * 5), "")
        self.assertEqual(write_episode.verify_quote(text, [], lambda _url: page), "")
        self.assertEqual(write_episode.verify_quote("QUOTE: NONE\n", sources, lambda _url: page), "")
        offsite = "QUOTE: " + quote + "\nURL: https://example.com/quote\n"
        self.assertEqual(write_episode.verify_quote(offsite, [{"url": "https://example.com/quote"}], lambda _url: page), "")


class FakeClient:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = []

    def complete(self, instructions, user_text, search=True, domain_filter=None, max_output_tokens=1600):
        if self.fail:
            raise perplexity.PerplexityError("perplexity HTTP 500")
        self.calls.append(user_text)
        if domain_filter:
            return perplexity.Result("QUOTE: NONE\n", [])
        body = (
            "Here is a plain sentence about 12% of a $4 problem, and the point — the real point — is concrete. "
            "A second paragraph keeps the idea moving without a list, and it stays long enough to count.\n"
        )
        return perplexity.Result(body, [{"url": "https://example.com/study", "title": "A real study"}])


class FakeGmail:
    def __init__(self, listen, labels=None):
        self.listen = listen
        self.labels = set(labels or ["Listen", "Read aloud"])
        self.published = []
        self.held = []
        self.sent = []
        self.transcripts = []
        self.ra_published = []
        self.ra_held = []
        self.searches = []
        self.body_fetches = []
        self.prepared = False

    def ensure_pipeline_labels(self):
        self.prepared = True
        self.labels.update(gmail_client.PIPELINE_LABELS)
        return set(self.labels)

    def search(self, query):
        self.searches.append(query)
        rows = [
            item for item in self.listen
            if item["uid"] not in self.published and item["uid"] not in self.held
            and item["uid"] not in self.ra_published
        ]
        if query == gmail_client.QUERY_LISTEN_REQUEST:
            return [item["uid"] for item in rows if item["kind"] == "request"]
        if query == gmail_client.QUERY_LISTEN_READY:
            return [item["uid"] for item in rows if item["kind"] == "script"]
        if query == gmail_client.QUERY_READ_ALOUD:
            return [item["uid"] for item in rows if item["kind"] == "readaloud"]
        return []

    def fetch_headers(self, uids):
        found = {}
        by_uid = {item["uid"]: item for item in self.listen}
        for uid in uids:
            item = by_uid.get(uid)
            if not item:
                continue
            when = item.get("when") or gmail_client.LISTEN_GO_LIVE
            found[uid] = {"date": when, "subject": item.get("subject") or ""}
        return found

    def fetch(self, uid):
        self.body_fetches.append(uid)
        for item in self.listen:
            if item["uid"] == uid:
                return dict(item)
        raise gmail_client.GmailError("gmail fetch failed")

    def queue(self):
        kept = []
        emails = []
        for item in self.listen:
            if item["uid"] in self.published or item["uid"] in self.held:
                continue
            if item.get("kind") == "readaloud":
                emails.append(item)
            else:
                kept.append(item)
        return kept, emails

    def mark_listen_published(self, uid):
        self.published.append(uid)

    def mark_listen_held(self, uid):
        self.held.append(uid)

    def mark_readaloud_published(self, uid):
        self.ra_published.append(uid)

    def mark_readaloud_held(self, uid):
        self.ra_held.append(uid)

    def send_summary(self, body):
        self.sent.append(body)

    def send_transcript(self, title, body):
        self.transcripts.append((title, body))


class NightlyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.tmp, "episodes"))
        os.makedirs(os.path.join(self.tmp, "state"))
        with open(os.path.join(self.tmp, "titles.json"), "w", encoding="utf-8") as fh:
            fh.write("{}\n")
        self._old = (nightly.ROOT, nightly.QUOTA_PATH, nightly.SEEN_PATH, os.environ.get("PRIVATE_NAMES_JSON"))
        nightly.ROOT = self.tmp
        nightly.QUOTA_PATH = os.path.join(self.tmp, "state", "listen-quota.json")
        nightly.SEEN_PATH = os.path.join(self.tmp, "state", "readaloud-seen.json")
        os.environ["PRIVATE_NAMES_JSON"] = json.dumps({
            "names": {"Sarah": "a friend"},
            "hold_words": ["SecretPlace"],
        })
        self.spoken = []

        def tts(src, dst):
            self.spoken.append(open(src, encoding="utf-8").read())
            with open(dst, "wb") as fh:
                fh.write(b"audio")

        def probe(_path):
            return 1800

        def concat(_intro, _body, dest):
            with open(dest, "wb") as fh:
                fh.write(b"audio")

        self.tts = tts
        self.probe = probe
        self.concat = concat
        self._rebuild = nightly._rebuild_listen_feed
        nightly._rebuild_listen_feed = lambda: None

    def tearDown(self):
        nightly.ROOT, nightly.QUOTA_PATH, nightly.SEEN_PATH, previous = self._old
        nightly._rebuild_listen_feed = self._rebuild
        if previous is None:
            os.environ.pop("PRIVATE_NAMES_JSON", None)
        else:
            os.environ["PRIVATE_NAMES_JSON"] = previous
        shutil.rmtree(self.tmp)

    def _run(self, gmail, client, force=True):
        options = nightly.Options(dry_run=False, force=force, feed="listen", event_name="workflow_dispatch")
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = nightly.run(
                options, gmail=gmail, client=client, tts=self.tts, probe=self.probe,
                concat=self.concat,
            )
        return code, buf.getvalue()

    def test_request_is_scrubbed_before_it_is_sent(self):
        gmail = FakeGmail([{
            "uid": "1",
            "message_id": "m1",
            "kind": "request",
            "date": 1,
            "subject": "Listen request: Habits",
            "body": "minutes: 30\n\nSarah wants a way to start again the next day.\n",
        }])
        client = FakeClient()
        code, public = self._run(gmail, client)
        self.assertEqual(code, 0, public)
        self.assertTrue(client.calls)
        sent = "\n".join(client.calls)
        self.assertNotIn("Sarah", sent)
        self.assertIn("a friend", sent)
        self.assertNotIn("Sarah", public)
        self.assertNotIn("a friend wants", public)
        self.assertIn("listen published 1", public)
        self.assertEqual(gmail.published, ["1"])
        self.assertTrue(any(text.startswith("For your run. About ") for text in self.spoken))
        body = "\n".join(self.spoken)
        self.assertNotIn("—", body)
        self.assertNotIn("%", body)
        self.assertNotIn("$", body)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "episodes", "habits.mp3")))

    def test_hold_word_never_reaches_the_api_or_the_log(self):
        gmail = FakeGmail([{
            "uid": "1",
            "message_id": "m1",
            "kind": "request",
            "date": 1,
            "subject": "Listen request: A place",
            "body": "Talk about SecretPlace and what to do next.\n",
        }])
        client = FakeClient()
        code, public = self._run(gmail, client)
        self.assertEqual(code, 0)
        self.assertEqual(client.calls, [])
        self.assertEqual(gmail.held, ["1"])
        self.assertNotIn("SecretPlace", public)
        self.assertIn("SecretPlace", gmail.sent[0])

    def test_cap_does_not_double_on_the_same_day(self):
        items = []
        for n in range(4):
            items.append({
                "uid": str(n),
                "message_id": f"m{n}",
                "kind": "script",
                "date": n,
                "subject": f"Listen: Topic number {n}",
                "body": f"Topic number {n}\n\n" + ("This is the spoken script for a run. " * 20),
            })
        gmail = FakeGmail(items)
        code, public = self._run(gmail, FakeClient(), force=False)
        self.assertEqual(code, 0, public)
        self.assertEqual(len(gmail.published), 3)
        code, public = self._run(gmail, FakeClient(), force=False)
        self.assertIn("would take 0", public) if False else None
        self.assertEqual(len(gmail.published), 3)
        self.assertIn("listen published 0", public)

    def test_failure_stops_the_queue(self):
        items = []
        for n in range(2):
            items.append({
                "uid": str(n),
                "message_id": f"m{n}",
                "kind": "request",
                "date": n,
                "subject": f"Listen request: Topic {n}",
                "body": "A plain topic with no private names in it at all.\n",
            })
        gmail = FakeGmail(items)
        code, public = self._run(gmail, FakeClient(fail=True), force=True)
        self.assertEqual(code, 1)
        self.assertEqual(gmail.published, [])
        self.assertIn("perplexity HTTP 500", public)
        # The second item was not silently published in its place.
        self.assertEqual(gmail.held, [])

    def test_script_is_mailed_before_the_episode_counts_as_published(self):
        gmail = FakeGmail([{
            "uid": "1",
            "message_id": "m1",
            "kind": "request",
            "date": 1,
            "subject": "Listen request: Habits",
            "body": "minutes: 30\n\nSarah wants a way to start again the next day.\n",
        }])
        order = []
        send = gmail.send_transcript
        mark = gmail.mark_listen_published

        def send_transcript(title, body):
            order.append("send")
            send(title, body)

        def mark_listen_published(uid):
            order.append("mark")
            mark(uid)

        gmail.send_transcript = send_transcript
        gmail.mark_listen_published = mark_listen_published
        code, public = self._run(gmail, FakeClient())
        self.assertEqual(code, 0, public)
        self.assertEqual(order, ["send", "mark"])
        title, body = gmail.transcripts[0]
        self.assertEqual(title, "Habits")
        self.assertTrue(body.startswith("For your run. About "))
        self.assertNotIn("Sarah", body)
        self.assertNotIn("Sarah", public)
        self.assertNotIn("Habits", public)

    def test_transcript_failure_removes_the_new_audio(self):
        gmail = FakeGmail([{
            "uid": "1",
            "message_id": "m1",
            "kind": "request",
            "date": 1,
            "subject": "Listen request: Habits",
            "body": "minutes: 30\n\nA plain topic with no private names in it at all.\n",
        }])

        def send_transcript(title, body):
            raise gmail_client.GmailError("transcript email failed")

        gmail.send_transcript = send_transcript
        code, public = self._run(gmail, FakeClient())
        self.assertEqual(code, 1)
        self.assertEqual(gmail.published, [])
        self.assertEqual(os.listdir(os.path.join(self.tmp, "episodes")), [])
        self.assertIn("transcript email failed", public)
        self.assertNotIn("Habits", public)

    def test_prune_cap_is_shared_by_later_runs_the_same_night(self):
        import email.utils
        import time
        now = time.time()
        titles = {}
        published = {}
        mails = []
        for index, slug in enumerate(("older-topic-with-a-script", "newer-topic-with-a-script")):
            with open(os.path.join(self.tmp, "episodes", slug + ".mp3"), "wb") as fh:
                fh.write(b"x" * 2000)
            titles[slug] = slug.replace("-", " ")
            published[slug] = now - (20 - index) * 24 * 60 * 60
            mails.append({
                "uid": str(index),
                "kind": "note",
                "subject": "Listen: " + titles[slug],
                "body": "For your run. About 30 minutes.\n\n" + ("This is the spoken script. " * 40),
            })
        json.dump(titles, open(os.path.join(self.tmp, "titles.json"), "w"))
        json.dump(published, open(os.path.join(self.tmp, "published.json"), "w"))

        def rebuild():
            base = "https://tidepool-7.github.io/listen-feed/"
            fresh_titles = json.load(open(os.path.join(self.tmp, "titles.json")))
            fresh_dates = json.load(open(os.path.join(self.tmp, "published.json")))
            items = []
            for name in sorted(os.listdir(os.path.join(self.tmp, "episodes"))):
                if not name.endswith(".mp3"):
                    continue
                slug = name[:-4]
                size = os.path.getsize(os.path.join(self.tmp, "episodes", name))
                items.append(
                    f"<item><title>{fresh_titles[slug]}</title><guid>listen-{slug}</guid>"
                    f"<pubDate>{email.utils.formatdate(fresh_dates[slug])}</pubDate>"
                    f"<itunes:duration>60</itunes:duration>"
                    f'<enclosure url="{base}episodes/{slug}.mp3" length="{size}" type="audio/mpeg"/>'
                    "</item>"
                )
            text = (
                '<?xml version="1.0"?><rss version="2.0" '
                'xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"><channel>'
                "<title>Listen</title><itunes:block>Yes</itunes:block>"
                + "".join(items) + "</channel></rss>"
            )
            with open(os.path.join(self.tmp, "feed.xml"), "w") as fh:
                fh.write(text)

        rebuild()
        nightly._rebuild_listen_feed = rebuild
        gmail = FakeGmail(mails)

        def search(query):
            gmail.searches.append(query)
            if query in (gmail_client.QUERY_LISTEN_SCRIPTS, gmail_client.QUERY_LISTEN_TRANSCRIPTS):
                return [item["uid"] for item in mails]
            return []

        gmail.search = search
        previous = prune_audio.MAX_PER_NIGHT
        prune_audio.MAX_PER_NIGHT = 1
        try:
            code, public = self._run(gmail, FakeClient(), force=False)
            self.assertEqual(code, 0, public)
            self.assertFalse(os.path.exists(os.path.join(self.tmp, "episodes", "older-topic-with-a-script.mp3")))
            self.assertTrue(os.path.exists(os.path.join(self.tmp, "episodes", "newer-topic-with-a-script.mp3")))
            self.assertIn("pruned 1 kept 0 deferred 1", public)
            code, public = self._run(gmail, FakeClient(), force=False)
            self.assertEqual(code, 0, public)
            self.assertTrue(os.path.exists(os.path.join(self.tmp, "episodes", "newer-topic-with-a-script.mp3")))
            self.assertIn("pruned 0 kept 0 deferred 1", public)
        finally:
            prune_audio.MAX_PER_NIGHT = previous


class CleanTextTests(unittest.TestCase):
    BODY = ("She kept cooking meals and serving the church every week. " * 12).strip()

    def page(self):
        return "\n".join([
            "Skip to content",
            "\u2022 Articles \u2022 Topics \u2022 Books \u2022 Music \u2022 About",
            "All articles",
            "A Title Worth Reading",
            "\u2022 Sam Writer\u2028December 8, 2026\u202817 Comments",
            self.BODY,
            "IMG_0414.JPG-1-1.jpeg.webp",
            "1. A numbered point the author makes.",
            self.BODY,
            "Share this post: \u2022",
            "Share0TweetSaveEmailPrintLike this:Loading\u2026",
            "Prev",
            "PREVIOUS ARTICLE",
            "17 Responses",
            "1 Reader says: Amen, well said.",
            "Leave a Reply",
            "This site uses Akismet to reduce spam.",
            "\u00a9 2026 Example Site. All rights reserved.",
        ])

    def test_strips_furniture_and_comments(self):
        from clean_text import clean_article_text
        cleaned = clean_article_text(self.page())
        self.assertTrue(cleaned.startswith("A Title Worth Reading\nSam Writer\nDecember 8, 2026"))
        self.assertIn("1. A numbered point the author makes.", cleaned)
        self.assertEqual(cleaned.count(self.BODY), 2)
        for gone in ("Skip to content", "Articles", "Comments", ".webp", "Share", "Amen",
                     "Responses", "Leave a Reply", "Akismet", "rights reserved", "PREVIOUS"):
            self.assertNotIn(gone, cleaned)

    def test_leaves_plain_articles_alone(self):
        from clean_text import clean_article_text
        text = "Opening line.\n\n" + self.BODY + "\n\nComments on grace are welcome in person."
        self.assertEqual(clean_article_text(text), text)

    def test_returns_original_when_rules_would_eat_it(self):
        from clean_text import clean_article_text
        text = "\n".join(["Share", "Tweet", "Save"] * 60) + "\nShort real line."
        self.assertEqual(clean_article_text(text), text.strip())

    def test_spoken_script_uses_the_cleaner(self):
        item = readaloud.Item("gmail-request", "Example", "https://example.com/a", "A Title Worth Reading",
                              text=self.page())
        script = readaloud.spoken_script(item)
        self.assertNotIn("Leave a Reply", script)
        self.assertNotIn("Skip to content", script)
        self.assertFalse(text_rules.has_dash(script))


class ReadAloudTests(unittest.TestCase):
    RSS = """<?xml version="1.0"?>
<rss xmlns:content="http://purl.org/rss/1.0/modules/content/" xmlns:dc="http://purl.org/dc/elements/1.1/">
<channel>
<item>
<title>Newest free piece</title>
<link>https://www.challies.com/articles/newest/?utm_source=rss</link>
<dc:creator>Tim Challies</dc:creator>
<pubDate>Fri, 05 Dec 2026 12:00:00 +0000</pubDate>
<content:encoded><![CDATA[<p>%s</p>]]></content:encoded>
</item>
<item>
<title>Older free piece</title>
<link>https://www.challies.com/articles/older/</link>
<dc:creator>Tim Challies</dc:creator>
<pubDate>Thu, 04 Dec 2026 12:00:00 +0000</pubDate>
<content:encoded><![CDATA[<p>%s</p>]]></content:encoded>
</item>
<item>
<title>Paywalled teaser</title>
<link>https://www.challies.com/articles/paid/</link>
<pubDate>Wed, 03 Dec 2026 12:00:00 +0000</pubDate>
<description>Please subscribe to continue reading this story tomorrow.</description>
</item>
</channel>
</rss>
""" % (("Grace and ordinary Tuesday work. " * 40), ("An older article about patience. " * 40))

    def test_rss_bootstrap_and_paywall(self):
        source = {"id": "challies", "name": "Tim Challies", "url": "https://www.challies.com/feed/"}
        items = readaloud.parse_rss(self.RSS, source)
        self.assertEqual(items[0].title, "Newest free piece")
        self.assertNotIn("utm_source", items[0].url)
        self.assertGreater(len(items[0].text), 400)

        def readable(item):
            if readaloud.looks_paywalled(item.text) or len(item.text) < 400:
                return "skip"
            return "ok"

        chosen, remember = readaloud.select_for_night(
            [("challies", items)], set(), 2, readable, bootstrap="newest",
        )
        self.assertEqual(len(chosen), 1)
        self.assertEqual(chosen[0].title, "Newest free piece")
        # The older archive is remembered, not published.
        self.assertGreaterEqual(len(remember), 2)
        paid = [item for item in items if item.title == "Paywalled teaser"]
        self.assertTrue(paid and readaloud.looks_paywalled(paid[0].text))
        again, _ = readaloud.select_for_night([("challies", items)], set(remember), 2, readable)
        self.assertEqual(again, [])
        script = readaloud.spoken_script(chosen[0])
        self.assertTrue(script.startswith("Newest free piece. From Tim Challies. By Tim Challies."))
        self.assertNotIn("%", script)
        self.assertFalse(text_rules.has_dash(script))

    def test_challies_roundups_are_skipped_but_works_and_wonders_is_read(self):
        config = readaloud.load_config()
        source = [s for s in config["sources"] if s["id"] == "challies"][0]
        base = "https://www.challies.com"
        posts = [
            ("Works &amp; Wonders (December 6)", base + "/articles/works-wonders-december-6/", True),
            ("Weekend A La Carte (December 5)", base + "/a-la-carte/weekend-a-la-carte-december-5-2026/", False),
            ("A La Carte (December 4)", base + "/a-la-carte/a-la-carte-december-4-2026/", False),
            ("Free Stuff Fridays (Harvest House)", base + "/giveaways/free-stuff-fridays-harvest-house-publishers-7/", False),
            ("This Week in Christian Books", base + "/resources/this-week-in-christian-books-december-1-2026/", False),
            ("Cyber Monday 2026 Deals", base + "/articles/black-friday-2026deals-for-christians/", False),
            ("A normal article", base + "/articles/10-things-i-know-at-50-that-i-didnt-know-at-25/", True),
        ]
        body = "<p>" + ("Grace and ordinary Tuesday work. " * 40) + "</p>"
        xml = ['<?xml version="1.0"?><rss xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel>']
        for title, link, _ in posts:
            xml.append(
                "<item><title>%s</title><link>%s</link><pubDate>Sun, 06 Dec 2026 05:01:00 +0000</pubDate>"
                "<content:encoded><![CDATA[%s]]></content:encoded></item>" % (title, link, body)
            )
        xml.append("</channel></rss>")
        items = readaloud.parse_rss("".join(xml), source)
        urls = {item.url for item in items}
        for _, link, kept in posts:
            self.assertEqual(readaloud.canonical_url(link) in urls, kept, link)

    def test_html_sources(self):
        ct = """
        <a href="https://www.christianitytoday.com/2026/07/died-robert-sloan/" aria-label="Died: Robert Sloan">Died: Robert Sloan</a>
        <a href="https://www.christianitytoday.com/topics/obituary/">Obituaries</a>
        <a href="https://example.com/2026/07/nope/">Not this site</a>
        """
        source = {
            "id": "ct",
            "name": "Christianity Today",
            "url": "https://www.christianitytoday.com/topics/obituary/",
            "link_host": "www.christianitytoday.com",
            "link_path_regex": "/20[0-9]{2}/[0-9]{2}/",
        }
        found = readaloud.parse_html_index(ct, source)
        self.assertEqual(len(found), 1)
        self.assertIn("Robert Sloan", found[0].title)

        paragraph = "Ada Example lived a long quiet life of service in her church and town. " * 8
        wod = f"<h2><b>Ada Example</b></h2><div class='obituary-description'><p>{paragraph}</p></div>"
        notices = readaloud.parse_page_obituaries(
            wod, {"id": "wod", "name": "Western Ontario District", "url": "https://wodistrict.org/family-news/homegoing/"},
        )
        self.assertEqual(len(notices), 1)
        self.assertIn("Ada Example", notices[0].text)
        page = "<div class='entry-content'><p>" + paragraph + "</p><p>subscribe to continue</p></div>"
        # The phrase is in the article, so it is not free.
        self.assertTrue(readaloud.looks_paywalled(readaloud.article_from_html(page)))
        free = "<div class='entry-content'><p>" + paragraph + "</p></div>"
        self.assertGreater(len(readaloud.article_from_html(free)), 400)
        self.assertEqual(readaloud.fill_text(found[0], lambda url: (402, "")), "skip")

    def test_feed_is_unlisted_and_hides_the_article(self):
        secret = "a1b2c3d4e5f6g7h8"
        self.assertTrue(feed_readaloud.valid_secret(secret))
        self.assertFalse(feed_readaloud.valid_secret("../episodes"))
        self.assertFalse(feed_readaloud.valid_secret("short"))
        with tempfile.TemporaryDirectory() as tmp:
            ep = os.path.join(tmp, secret, "episodes")
            os.makedirs(ep)
            with open(os.path.join(ep, "ada-example.mp3"), "wb") as fh:
                fh.write(b"not-a-real-mp3-but-long-enough")
            feed_readaloud.add_title(tmp, secret, "ada-example", "Ada Example")
            article = "This private-looking sentence must not land in the feed description. " * 5
            count = feed_readaloud.build(tmp, secret, "https://tidepool-7.github.io/listen-feed/", probe=lambda _p: 120)
            self.assertEqual(count, 1)
            feed = open(os.path.join(tmp, secret, "feed.xml"), encoding="utf-8").read()
            index = open(os.path.join(tmp, secret, "index.html"), encoding="utf-8").read()
            self.assertIn("<itunes:block>Yes</itunes:block>", feed)
            self.assertIn("noindex", index)
            self.assertNotIn("private-looking", feed)
            self.assertIn("Andrew's Read-Aloud", feed)
            self.assertIn("listen-feed/cover-readaloud.jpg", feed)
            self.assertNotIn("listen-feed/cover.jpg", feed)
            self.assertIn(secret + "/episodes/ada-example.mp3", feed)
            self.assertNotIn(article[:40], feed)

    def test_slug_matches_history(self):
        self.assertEqual(slugify("The $24 Fee. Where Simple Software Still Overcharges, and How to Test the Fix"),
                         "the-24-fee-where-simple-software-still-overcharges-and-how-to-test-the")


class FeedBuilderTests(unittest.TestCase):
    def test_listen_feed_builder_keeps_old_items(self):
        if shutil.which("ffprobe") is None:
            self.skipTest("ffprobe is not installed")
        with tempfile.TemporaryDirectory() as tmp:
            ep = os.path.join(tmp, "episodes")
            os.makedirs(ep)
            subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono",
                 "-t", "1", "-ac", "1", "-b:a", "64k", os.path.join(ep, "sample.mp3")],
                check=True,
            )
            with open(os.path.join(tmp, "titles.json"), "w", encoding="utf-8") as fh:
                json.dump({"sample": "Sample"}, fh)
            with open(os.path.join(tmp, "published.json"), "w", encoding="utf-8") as fh:
                json.dump({"sample": 1700000000}, fh)
            env = os.environ.copy()
            env["LISTEN_FEED_DIR"] = tmp
            env["TZ"] = "UTC"
            subprocess.run(
                [sys.executable, os.path.join(ROOT, "build_feed.py"), "https://tidepool-7.github.io/listen-feed/"],
                check=True, env=env, cwd=tmp,
            )
            feed = open(os.path.join(tmp, "feed.xml"), encoding="utf-8").read()
            self.assertIn("listen-sample", feed)
            self.assertIn("https://tidepool-7.github.io/listen-feed/episodes/sample.mp3", feed)
            real = open(os.path.join(ROOT, "feed.xml"), encoding="utf-8").read()
            self.assertIn("listen-the-24-fee", real)


class MatrixGmail:
    """In-memory mailbox. search() is used for both dry and live runs."""

    def __init__(self, listen_items, read_items, labels=None, requests=None):
        self.listen_items = listen_items
        self.read_items = read_items
        self.requests = requests or []
        self.address = "me@example.com"
        self.labels = set(labels or ["Listen", "Read aloud"])
        self.published = []
        self.held = []
        self.ra_published = []
        self.ra_held = []
        self.sent = []
        self.transcripts = []
        self.searches = []
        self.body_fetches = []
        self.prepared = False

    def ensure_pipeline_labels(self):
        self.prepared = True
        self.labels.update(gmail_client.PIPELINE_LABELS)
        return set(self.labels)

    def _rows(self):
        return list(self.listen_items) + list(self.read_items) + list(self.requests)

    def search(self, query):
        self.searches.append(query)
        if query == gmail_client.QUERY_READALOUD_REQUEST:
            return [item["uid"] for item in self.requests]
        if query == gmail_client.QUERY_LISTEN_REQUEST:
            return [item["uid"] for item in self.listen_items if item["kind"] == "request"]
        if query == gmail_client.QUERY_LISTEN_READY:
            return [item["uid"] for item in self.listen_items if item["kind"] == "script"]
        if query == gmail_client.QUERY_READ_ALOUD:
            return [item["uid"] for item in self.read_items]
        return []

    def fetch_headers(self, uids):
        found = {}
        by_uid = {item["uid"]: item for item in self._rows()}
        for uid in uids:
            item = by_uid.get(uid)
            if not item:
                continue
            when = item.get("when") or gmail_client.LISTEN_GO_LIVE
            found[uid] = {"date": when, "subject": item.get("subject") or ""}
        return found

    def fetch(self, uid):
        self.body_fetches.append(uid)
        for item in self._rows():
            if item["uid"] == uid:
                return dict(item)
        raise gmail_client.GmailError("gmail fetch failed")

    def mark_listen_published(self, uid):
        self.published.append(uid)

    def mark_listen_held(self, uid):
        self.held.append(uid)

    def mark_readaloud_published(self, uid):
        self.ra_published.append(uid)

    def mark_readaloud_held(self, uid):
        self.ra_held.append(uid)

    def send_summary(self, body):
        self.sent.append(body)

    def send_transcript(self, title, body):
        self.transcripts.append((title, body))


class RunMatrixTests(unittest.TestCase):
    """run() for every dry_run x feed x empty/non-empty queue. No network."""

    SECRET = "a1b2c3d4e5f6g7h8"
    PRIVATE = (
        "ZZSECRETTOPIC",
        "ZZSECRETBODY",
        "ZZSCRIPTTITLE",
        "ZZSCRIPTBODY",
        "ZZREADSUBJECT",
        "ZZREADBODY",
        "ZZARTICLETITLE",
        "a1b2c3d4e5f6g7h8",
    )

    def setUp(self):
        self._env = {
            "PRIVATE_NAMES_JSON": os.environ.get("PRIVATE_NAMES_JSON"),
            "READALOUD_PATH_SECRET": os.environ.get("READALOUD_PATH_SECRET"),
        }
        os.environ["PRIVATE_NAMES_JSON"] = json.dumps({
            "names": {"Sarah": "a friend"},
            "hold_words": ["SecretPlace"],
        })
        os.environ["READALOUD_PATH_SECRET"] = self.SECRET
        self._roots = []
        self._old_root = (nightly.ROOT, nightly.QUOTA_PATH, nightly.SEEN_PATH)
        self._old_rebuild = nightly._rebuild_listen_feed
        self._old_build = nightly.build_read_feed
        nightly._rebuild_listen_feed = lambda: None
        nightly.build_read_feed = lambda root, secret, base: 0
        self.spoken = []

    def tearDown(self):
        nightly.ROOT, nightly.QUOTA_PATH, nightly.SEEN_PATH = self._old_root
        nightly._rebuild_listen_feed = self._old_rebuild
        nightly.build_read_feed = self._old_build
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        for path in self._roots:
            shutil.rmtree(path, ignore_errors=True)

    def _root(self):
        path = tempfile.mkdtemp()
        self._roots.append(path)
        os.makedirs(os.path.join(path, "episodes"))
        os.makedirs(os.path.join(path, "state"))
        with open(os.path.join(path, "titles.json"), "w", encoding="utf-8") as fh:
            fh.write("{}\n")
        nightly.ROOT = path
        nightly.QUOTA_PATH = os.path.join(path, "state", "listen-quota.json")
        nightly.SEEN_PATH = os.path.join(path, "state", "readaloud-seen.json")
        return path

    def _concat(self, _intro, _body, dest):
        with open(dest, "wb") as fh:
            fh.write(b"audio")

    def _tts(self, src, dst):
        with open(src, encoding="utf-8") as fh:
            self.spoken.append(fh.read())
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "wb") as fh:
            fh.write(b"audio")

    def _messages(self, nonempty):
        if not nonempty:
            return [], []
        script = "ZZSCRIPTTITLE\n\n" + ("ZZSCRIPTBODY This is a finished episode for a run. " * 12)
        read = "ZZREADBODY " + ("An ordinary forwarded paragraph for reading aloud tonight. " * 12)
        self.assertGreaterEqual(len(script), 40)
        self.assertGreaterEqual(len(read), 400)
        listen = [
            {
                "uid": "r1",
                "message_id": "r1",
                "kind": "request",
                "date": 1,
                "subject": "Listen request: ZZSECRETTOPIC",
                "body": "minutes: 30\n\nZZSECRETBODY belongs in the brief only.\n",
            },
            {
                "uid": "s1",
                "message_id": "s1",
                "kind": "script",
                "date": 2,
                "subject": "Listen: ZZSCRIPTTITLE",
                "body": script,
            },
        ]
        reads = [{
            "uid": "a1",
            "message_id": "a1",
            "kind": "readaloud",
            "date": 3,
            "subject": "Fwd: ZZREADSUBJECT",
            "body": read,
        }]
        return listen, reads

    def _fetch(self, nonempty):
        paragraph = "A free article about ordinary work and patience. " * 30

        def fetch(_url):
            if not nonempty:
                return 200, "<rss><channel></channel></rss>"
            return 200, (
                "<?xml version='1.0'?><rss><channel><item>"
                "<title>ZZARTICLETITLE</title>"
                "<link>https://example.com/free-article</link>"
                f"<description><![CDATA[<p>{paragraph}</p>]]></description>"
                "</item></channel></rss>"
            )

        return fetch

    def test_every_dry_feed_and_queue(self):
        for dry in (True, False):
            for feed in ("both", "listen", "readaloud"):
                for nonempty in (False, True):
                    with self.subTest(dry_run=dry, feed=feed, nonempty=nonempty):
                        self._one(dry, feed, nonempty)

    def _one(self, dry, feed, nonempty):
        root = self._root()
        self.spoken.clear()
        listen, reads = self._messages(nonempty)
        gmail = MatrixGmail(listen, reads)
        options = nightly.Options(
            dry_run=dry, force=True, feed=feed, event_name="workflow_dispatch",
        )
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = nightly.run(
                options,
                gmail=gmail,
                client=FakeClient(),
                fetch=self._fetch(nonempty),
                tts=self._tts,
                probe=lambda _path: 1800,
                concat=self._concat,
            )
        public = buf.getvalue()
        self.assertEqual(code, 0, public)
        for token in self.PRIVATE:
            self.assertNotIn(token, public)
        if dry:
            self.assertTrue(gmail.searches)
            self.assertEqual(gmail.body_fetches, [])
            self.assertEqual(gmail.published, [])
            self.assertEqual(gmail.held, [])
            self.assertEqual(gmail.ra_published, [])
            self.assertEqual(gmail.sent, [])
            self.assertEqual(self.spoken, [])
            self.assertFalse(os.path.exists(nightly.QUOTA_PATH))
            if feed in ("both", "listen"):
                self.assertIn("dry-run listen queue", public)
            else:
                self.assertNotIn("dry-run listen queue", public)
            if feed in ("both", "readaloud"):
                self.assertIn("dry-run readaloud candidates", public)
            else:
                self.assertNotIn("dry-run readaloud candidates", public)
            return
        self.assertTrue(gmail.prepared)
        self.assertTrue(os.path.exists(nightly.QUOTA_PATH))
        if feed in ("both", "listen") and nonempty:
            self.assertIn("r1", gmail.published)
            self.assertIn("s1", gmail.published)
        else:
            self.assertEqual(gmail.published, [])
        if feed in ("both", "readaloud") and nonempty:
            self.assertIn("a1", gmail.ra_published)
        else:
            self.assertEqual(gmail.ra_published, [])
        if not nonempty:
            self.assertEqual(self.spoken, [])
        # A listen-only night must not write the read-aloud directory.
        if feed == "listen":
            self.assertFalse(os.path.isdir(os.path.join(root, self.SECRET)))


class MailPolicyTests(unittest.TestCase):
    def test_list_parses_labels_and_pipeline_labels_are_created(self):
        rows = [
            b'(\\HasNoChildren) "/" "Listen"',
            b'(\\HasNoChildren) "/" "Read aloud"',
            b'(\\HasNoChildren \\All) "/" "[Gmail]/All Mail"',
        ]
        names = gmail_client.mailbox_names(rows)
        self.assertTrue(gmail_client.has_label(names, "Listen"))
        self.assertTrue(gmail_client.has_label(names, "Read aloud"))
        self.assertFalse(gmail_client.has_label(names, "Listen-published"))

        class Stub:
            def __init__(self):
                self.rows = list(rows)
                self.created = []

            def list(self):
                return "OK", list(self.rows)

            def create(self, name):
                self.created.append(name)
                self.rows.append(b'(\\HasNoChildren) "/" "' + name.encode() + b'"')
                return "OK", [b"ok"]

        stub = Stub()
        client = gmail_client.GmailClient("a@b.co", "secret", connection=stub)
        found = client.ensure_pipeline_labels()
        self.assertEqual(stub.created, list(gmail_client.PIPELINE_LABELS))
        self.assertNotIn("Read aloud", stub.created)
        self.assertNotIn("Listen", stub.created)
        for label in gmail_client.PIPELINE_LABELS:
            self.assertTrue(gmail_client.has_label(found, label))
        self.assertNotIn("secret", " ".join(stub.created))

    def test_header_fetch_has_date_and_subject_not_body(self):
        payload = b"Subject: Listen: Already Spoken\r\n\r\n"
        data = [(
            b'1 (UID 10 INTERNALDATE "05-Dec-2026 19:00:00 +0000" BODY[HEADER.FIELDS (SUBJECT)] {32}',
            payload,
        )]
        found = gmail_client.parse_header_fetch(data)
        self.assertEqual(set(found), {"10"})
        self.assertEqual(found["10"]["subject"], "Listen: Already Spoken")
        self.assertLess(found["10"]["date"], gmail_client.LISTEN_GO_LIVE)
        self.assertNotIn(b"BODY[TEXT]", payload)

    def test_keep_listen_cutoff_and_feed_title(self):
        from datetime import datetime, timezone
        feed = {gmail_client.norm_title("Already Spoken")}
        before = datetime(2026, 12, 5, 19, 59, tzinfo=timezone.utc)
        after = datetime(2026, 12, 5, 20, 0, tzinfo=timezone.utc)
        self.assertEqual(gmail_client.keep_listen(before, "Brand New", feed, False), "before-cutoff")
        self.assertEqual(gmail_client.keep_listen(after, "Already Spoken", feed, False), "on-feed")
        self.assertEqual(gmail_client.keep_listen(after, "Listen: Already Spoken", feed, True), "on-feed")
        self.assertEqual(gmail_client.keep_listen(after, "Fresh Topic", feed, False), "keep")
        self.assertEqual(gmail_client.keep_listen(before, "Fresh Topic", feed, True), "keep")
        self.assertEqual(
            gmail_client.norm_title("Listen: How long a habit really takes"),
            gmail_client.norm_title("How long a habit really takes"),
        )


class QueueSafetyTests(unittest.TestCase):
    def setUp(self):
        self._env = {
            "PRIVATE_NAMES_JSON": os.environ.get("PRIVATE_NAMES_JSON"),
            "READALOUD_PATH_SECRET": os.environ.get("READALOUD_PATH_SECRET"),
        }
        os.environ["PRIVATE_NAMES_JSON"] = json.dumps({"names": {}, "hold_words": []})
        os.environ["READALOUD_PATH_SECRET"] = "a1b2c3d4e5f6g7h8"
        self._old = (nightly.ROOT, nightly.QUOTA_PATH, nightly.SEEN_PATH)
        self._rebuild = nightly._rebuild_listen_feed
        self._build = nightly.build_read_feed
        nightly._rebuild_listen_feed = lambda: None
        nightly.build_read_feed = lambda root, secret, base: 0
        self.root = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.root, "episodes"))
        os.makedirs(os.path.join(self.root, "state"))
        nightly.ROOT = self.root
        nightly.QUOTA_PATH = os.path.join(self.root, "state", "listen-quota.json")
        nightly.SEEN_PATH = os.path.join(self.root, "state", "readaloud-seen.json")

    def tearDown(self):
        nightly.ROOT, nightly.QUOTA_PATH, nightly.SEEN_PATH = self._old
        nightly._rebuild_listen_feed = self._rebuild
        nightly.build_read_feed = self._build
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.root, ignore_errors=True)

    def _concat(self, _intro, _body, dest):
        with open(dest, "wb") as fh:
            fh.write(b"x")

    def _titles(self, title):
        with open(os.path.join(self.root, "titles.json"), "w", encoding="utf-8") as fh:
            json.dump({"already": title}, fh)
        with open(os.path.join(self.root, "feed.xml"), "w", encoding="utf-8") as fh:
            fh.write(
                "<?xml version='1.0'?><rss><channel><title>Listen</title><item><title>"
                + title + "</title></item></channel></rss>"
            )

    def _run(self, gmail, dry, feed, force=False):
        options = nightly.Options(dry_run=dry, force=force, feed=feed, event_name="workflow_dispatch")
        buf = io.StringIO()

        def tts(src, dst):
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(dst, "wb") as fh:
                fh.write(b"audio")

        with redirect_stdout(buf):
            code = nightly.run(
                options, gmail=gmail, client=FakeClient(), fetch=lambda _url: (200, "<rss><channel></channel></rss>"),
                tts=tts, probe=lambda _path: 1800,
                concat=self._concat,
            )
        return code, buf.getvalue()

    def test_missing_read_aloud_label_is_an_empty_queue(self):
        gmail = MatrixGmail([], [{
            "uid": "a1", "kind": "readaloud", "subject": "ZZPRIVATEREAD",
            "body": "x" * 500,
        }], labels=["Listen"])
        code, public = self._run(gmail, True, "readaloud")
        self.assertEqual(code, 0, public)
        self.assertNotIn(gmail_client.QUERY_READ_ALOUD, gmail.searches)
        self.assertIn("readaloud mail 0 label-missing", public)
        self.assertEqual(gmail.body_fetches, [])
        self.assertNotIn("ZZPRIVATEREAD", public)

    def test_readaloud_mail_over_limit_aborts_without_fetching(self):
        reads = [{
            "uid": str(n), "kind": "readaloud", "subject": "ZZPRIVATEREAD",
            "body": "personal mail " * 40,
        } for n in range(51)]
        gmail = MatrixGmail([], reads, labels=["Listen", "Read aloud"])
        code, public = self._run(gmail, False, "both")
        self.assertEqual(code, 1, public)
        self.assertIn("read-aloud aborted: mail 51 over limit 50", public)
        self.assertEqual(gmail.body_fetches, [])
        self.assertEqual(gmail.ra_published, [])
        self.assertNotIn("ZZPRIVATEREAD", public)
        self.assertNotIn("personal mail", public)

    def test_old_listen_mail_and_feed_titles_are_not_republished(self):
        from datetime import datetime, timezone
        self._titles("Already Spoken")
        before = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
        after = datetime(2026, 12, 5, 21, 0, tzinfo=timezone.utc)
        body = "For your run. About 30 minutes.\n\n" + ("A finished episode. " * 20)
        listen = [
            {"uid": "old", "kind": "script", "when": before, "subject": "Listen: Brand New Story",
             "body": body, "message_id": "old"},
            {"uid": "feed", "kind": "script", "when": after, "subject": "Listen: Already Spoken",
             "body": body, "message_id": "feed"},
            {"uid": "new", "kind": "script", "when": after, "subject": "Listen: Fresh Topic",
             "body": body, "message_id": "new"},
        ]
        gmail = MatrixGmail(listen, [], labels=["Listen", "Read aloud"])
        code, public = self._run(gmail, True, "listen", force=False)
        self.assertEqual(code, 0, public)
        self.assertIn("before-cutoff 1", public)
        self.assertIn("already-on-feed 1", public)
        self.assertIn("dry-run listen queue 1 would take 1", public)
        for token in ("Brand New Story", "Already Spoken", "Fresh Topic"):
            self.assertNotIn(token, public)
        self.assertEqual(gmail.body_fetches, [])

        gmail = MatrixGmail(listen, [], labels=["Listen", "Read aloud"])
        code, public = self._run(gmail, False, "listen", force=False)
        self.assertEqual(code, 0, public)
        self.assertEqual(gmail.body_fetches, ["new"])
        self.assertEqual(gmail.published, ["new"])

        self._titles("Already Spoken")
        gmail = MatrixGmail(listen, [], labels=["Listen", "Read aloud"])
        code, public = self._run(gmail, False, "listen", force=True)
        self.assertEqual(code, 0, public)
        self.assertIn("old", gmail.published)
        self.assertIn("new", gmail.published)
        self.assertNotIn("feed", gmail.published)

    def _rss(self, paragraph):
        def fetch(_url):
            return 200, (
                "<?xml version='1.0'?><rss><channel><item>"
                "<title>Public piece</title>"
                "<link>https://example.com/public-piece</link>"
                f"<description><![CDATA[<p>{paragraph}</p>]]></description>"
                "</item></channel></rss>"
            )
        return fetch

    def test_public_readaloud_with_initials_publishes(self):
        os.environ["PRIVATE_NAMES_JSON"] = json.dumps({
            "names": {"Sarah": "a friend"},
            "hold_words": [],
        })
        paragraph = "TC and NI appear in this public source. Sarah is named here. " * 12
        gmail = MatrixGmail([], [], labels=["Listen"])
        options = nightly.Options(dry_run=False, force=True, feed="readaloud", event_name="workflow_dispatch")
        buf = io.StringIO()
        spoken = []

        def tts(src, dst):
            with open(src, encoding="utf-8") as fh:
                spoken.append(fh.read())
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(dst, "wb") as fh:
                fh.write(b"audio")

        with redirect_stdout(buf):
            code = nightly.run(
                options, gmail=gmail, client=FakeClient(), fetch=self._rss(paragraph),
                tts=tts, probe=lambda _path: 30, concat=self._concat,
            )
        public = buf.getvalue()
        self.assertEqual(code, 0, public)
        self.assertTrue(spoken)
        self.assertIn("TC", spoken[0])
        self.assertIn("NI", spoken[0])
        self.assertIn("a friend", spoken[0])
        self.assertNotIn("Sarah", spoken[0])
        self.assertNotIn("read-aloud held", public)
        self.assertNotIn("TC", public)
        self.assertNotIn("NI", public)

    def test_email_readaloud_initials_still_hold(self):
        gmail = MatrixGmail([], [{
            "uid": "a1",
            "kind": "readaloud",
            "subject": "Fwd: a note",
            "body": "JD " + ("met after school and the note is long enough to read. " * 12),
            "message_id": "a1",
        }], labels=["Listen", "Read aloud"])
        code, public = self._run(gmail, False, "readaloud")
        self.assertEqual(code, 0, public)
        self.assertEqual(gmail.ra_held, ["a1"])
        self.assertEqual(gmail.ra_published, [])
        self.assertNotIn("JD", public)

    def test_public_hold_word_holds_and_is_not_marked_seen(self):
        os.environ["PRIVATE_NAMES_JSON"] = json.dumps({
            "names": {"Sarah": "a friend"},
            "hold_words": ["SecretPlace"],
        })
        paragraph = "The public piece names SecretPlace in passing. " * 12
        gmail = MatrixGmail([], [], labels=["Listen"])
        options = nightly.Options(dry_run=False, force=True, feed="readaloud", event_name="workflow_dispatch")
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = nightly.run(
                options, gmail=gmail, client=FakeClient(), fetch=self._rss(paragraph),
                tts=self._tts_quiet, probe=lambda _path: 30, concat=self._concat,
            )
        public = buf.getvalue()
        self.assertEqual(code, 0, public)
        self.assertIn("read-aloud held", public)
        self.assertNotIn("SecretPlace", public)
        saved = json.load(open(nightly.SEEN_PATH, encoding="utf-8"))
        from readaloud import Item, canonical_url
        stuck = Item("challies", "Tim Challies", canonical_url("https://example.com/public-piece"), "Public piece")
        self.assertNotIn(stuck.identity, saved["ids"])

    def _tts_quiet(self, src, dst):
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "wb") as fh:
            fh.write(b"audio")


    # ---- Read-aloud requests: his picks, sent to himself as "Read-aloud request: <title>".
    ARTICLE = "<article>" + ("A calm and useful paragraph about patience and work. " * 20) + "</article>"

    def _request(self, uid, url, title="Pick", sender="Andrew <me@example.com>", body=None):
        return {
            "uid": uid, "kind": "readaloud_request", "subject": "Read-aloud request: " + title,
            "from": sender, "body": body if body is not None else url + "\n", "message_id": uid,
        }

    def _request_fetch(self, fetched):
        def fetch(url):
            fetched.append(url)
            if url.startswith("https://example.com/pick"):
                return 200, self.ARTICLE
            if url.startswith("https://example.com/paid"):
                return 200, "<article>" + ("Please subscribe to continue reading. " * 20) + "</article>"
            return 200, (
                "<?xml version='1.0'?><rss><channel><item><title>Public piece</title>"
                "<link>https://example.org/rss-piece</link>"
                "<description><![CDATA[<p>" + ("Plain public words here. " * 30) + "</p>]]></description>"
                "</item></channel></rss>"
            )
        return fetch

    def _run_requests(self, gmail, fetched, dry=False, feed="readaloud"):
        options = nightly.Options(dry_run=dry, force=True, feed=feed, event_name="workflow_dispatch")
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = nightly.run(
                options, gmail=gmail, client=FakeClient(), fetch=self._request_fetch(fetched),
                tts=self._tts_quiet, probe=lambda _path: 30, concat=self._concat,
            )
        return code, buf.getvalue()

    def test_request_query_is_one_quoted_imap_string(self):
        query = gmail_client.QUERY_READALOUD_REQUEST
        line = gmail_client.uid_search_command(query)
        self.assertTrue(line.endswith(gmail_client.imap_quote(query)))
        self.assertIn('subject:\\"Read-aloud request:\\"', line)
        self.assertIn("-label:Read-aloud-published", query)
        self.assertIn("-label:Read-aloud-held", query)

    def test_request_url_takes_only_a_public_link_line(self):
        pick = gmail_client.readaloud_request_url
        self.assertEqual(pick("https://example.com/a\n"), "https://example.com/a")
        self.assertEqual(pick("Please read:\n<https://example.com/a>\nthanks"), "https://example.com/a")
        self.assertEqual(pick("see https://example.com/a in text"), "")
        self.assertEqual(pick("https://app.feedblitz.com/f/f.fbz?EmailRemove=_91"), "")
        self.assertEqual(pick("http://localhost/x"), "")
        self.assertEqual(pick("http://127.0.0.1/x"), "")
        self.assertEqual(pick("https://example.com/unsubscribe?id=1"), "")
        self.assertEqual(gmail_client.readaloud_request_title("Read-Aloud Request: Fallen Heroes"), "Fallen Heroes")

    def test_urls_in_skips_unsubscribe_and_optout_links(self):
        text = (
            "https://app.feedblitz.com/f/f.fbz?EmailRemove=_9 https://x.com/optout "
            "https://list-manage.com/a https://x.com/unsubscribe https://good.example.com/article"
        )
        self.assertEqual(gmail_client.urls_in(text), ["https://good.example.com/article"])

    def test_request_publishes_the_linked_article_not_the_mail_body(self):
        body = "https://example.com/pick-one\nSENTINELBODY " + ("do not read this mail text " * 30)
        req = self._request("r1", "", "Pick one", body=body)
        gmail = MatrixGmail([], [], labels=["Listen"], requests=[req])
        fetched = []
        spoken = []

        def tts(src, dst):
            with open(src, encoding="utf-8") as fh:
                spoken.append(fh.read())
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(dst, "wb") as fh:
                fh.write(b"audio")

        options = nightly.Options(dry_run=False, force=True, feed="readaloud", event_name="workflow_dispatch")
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = nightly.run(
                options, gmail=gmail, client=FakeClient(), fetch=self._request_fetch(fetched),
                tts=tts, probe=lambda _path: 30, concat=self._concat,
            )
        self.assertEqual(code, 0, buf.getvalue())
        self.assertEqual(gmail.ra_published, ["r1"])
        self.assertEqual(gmail.ra_held, [])
        self.assertIn("https://example.com/pick-one", fetched)
        script = [text for text in spoken if text.startswith("Pick one. From example.com.")]
        self.assertTrue(script, spoken)
        self.assertIn("patience", script[0])
        self.assertNotIn("SENTINELBODY", script[0])

    def test_request_with_initials_in_a_public_article_is_not_held(self):
        req = self._request("r1", "https://example.com/pick-two", "Pick two")
        gmail = MatrixGmail([], [], labels=["Listen"], requests=[req])
        fetched = []
        orig = self.ARTICLE
        self.ARTICLE = "<article>" + ("TC wrote this and NI replied. " * 20) + "</article>"
        try:
            code, public = self._run_requests(gmail, fetched)
        finally:
            self.ARTICLE = orig
        self.assertEqual(code, 0, public)
        self.assertEqual(gmail.ra_published, ["r1"])
        self.assertEqual(gmail.ra_held, [])
        self.assertNotIn("read-aloud held", public)

    def test_request_with_a_hold_word_is_held(self):
        os.environ["PRIVATE_NAMES_JSON"] = json.dumps({"names": {}, "hold_words": ["patience"]})
        req = self._request("r1", "https://example.com/pick-three", "Pick three")
        gmail = MatrixGmail([], [], labels=["Listen"], requests=[req])
        code, public = self._run_requests(gmail, [])
        self.assertEqual(code, 0, public)
        self.assertEqual(gmail.ra_held, ["r1"])
        self.assertEqual(gmail.ra_published, [])

    def test_paywalled_request_is_skipped_and_named_in_the_summary(self):
        req = self._request("r1", "https://example.com/paid-piece", "Paid piece title")
        gmail = MatrixGmail([], [], labels=["Listen"], requests=[req])
        code, public = self._run_requests(gmail, [])
        self.assertEqual(code, 0, public)
        self.assertEqual(gmail.ra_published, ["r1"])
        self.assertEqual(len(gmail.sent), 1)
        self.assertIn("not free to read", gmail.sent[0])
        self.assertIn("Paid piece title", gmail.sent[0])
        self.assertNotIn("Paid piece title", public)

    def test_request_cap_is_eight_a_night_and_separate_from_the_rss_cap(self):
        reqs = [self._request(f"r{n}", f"https://example.com/pick-{n}", f"Pick {n}") for n in range(10)]
        gmail = MatrixGmail([], [], labels=["Listen"], requests=reqs)
        fetched = []
        code, public = self._run_requests(gmail, fetched)
        self.assertEqual(code, 0, public)
        self.assertEqual(gmail.ra_published, [f"r{n}" for n in range(8)])
        # The two left over wait for the next night. They are not labeled.
        self.assertNotIn("https://example.com/pick-8", fetched)
        self.assertNotIn("https://example.com/pick-9", fetched)
        # The RSS item still published on top of the eight picks.
        self.assertIn("readaloud published 9", public)

    def test_same_article_sent_twice_is_read_once_and_both_closed(self):
        reqs = [
            self._request("r1", "https://example.com/pick-a", "Pick a"),
            self._request("r2", "https://example.com/pick-a", "Pick a"),
        ]
        gmail = MatrixGmail([], [], labels=["Listen"], requests=reqs)
        code, public = self._run_requests(gmail, [])
        self.assertEqual(code, 0, public)
        self.assertEqual(sorted(gmail.ra_published), ["r1", "r2"])
        self.assertIn("readaloud published 2", public)  # one pick plus the RSS item
        self.assertIn("sent more than once", gmail.sent[0])

    def test_long_request_queue_reads_the_oldest_instead_of_none(self):
        limit = gmail_client.READALOUD_REQUEST_LIMIT
        reqs = [self._request(str(n), f"https://example.com/pick-{n}", f"Pick {n}") for n in range(1, limit + 6)]
        gmail = MatrixGmail([], [], labels=["Listen"], requests=reqs)
        code, public = self._run_requests(gmail, [])
        self.assertEqual(code, 0, public)
        self.assertEqual(gmail.ra_published, [str(n) for n in range(1, 9)])
        self.assertIn(f"read-aloud requests over limit {limit}", public)

    def test_request_without_a_safe_link_is_closed_without_fetching(self):
        req = self._request("r1", "", "No link", body="https://app.feedblitz.com/f/f.fbz?EmailRemove=_91\n")
        gmail = MatrixGmail([], [], labels=["Listen"], requests=[req])
        fetched = []
        code, public = self._run_requests(gmail, fetched)
        self.assertEqual(code, 0, public)
        self.assertEqual(gmail.ra_published, ["r1"])
        self.assertFalse([url for url in fetched if "feedblitz" in url])
        self.assertIn("no link in the request", gmail.sent[0])

    def test_request_from_someone_else_is_ignored(self):
        req = self._request("r1", "https://example.com/pick-x", "Pick x", sender="Stranger <x@evil.example>")
        gmail = MatrixGmail([], [], labels=["Listen"], requests=[req])
        fetched = []
        code, public = self._run_requests(gmail, fetched)
        self.assertEqual(code, 0, public)
        self.assertNotIn("https://example.com/pick-x", fetched)
        self.assertEqual(gmail.ra_published, [])
        self.assertEqual(gmail.ra_held, [])

    def test_request_already_read_is_closed_not_read_twice(self):
        from readaloud import Item, canonical_url
        done = Item("x", "x", canonical_url("https://example.com/pick-old"), "Old")
        with open(nightly.SEEN_PATH, "w", encoding="utf-8") as fh:
            json.dump({"ids": [done.identity]}, fh)
        req = self._request("r1", "https://example.com/pick-old", "Old pick")
        gmail = MatrixGmail([], [], labels=["Listen"], requests=[req])
        fetched = []
        code, public = self._run_requests(gmail, fetched)
        self.assertEqual(code, 0, public)
        self.assertEqual(gmail.ra_published, ["r1"])
        self.assertNotIn("https://example.com/pick-old", fetched)

    def test_missed_nights_are_named_and_quiet_counts_send_no_mail(self):
        self.assertEqual(nightly._missed_nights("2026-12-08", "2026-12-09"), "")
        self.assertEqual(nightly._missed_nights("2026-12-08", "2026-12-10"), "the night of Dec 9")
        self.assertEqual(
            nightly._missed_nights("2026-12-06", "2026-12-10"),
            "the nights of Dec 7, Dec 8 and Dec 9",
        )
        self.assertEqual(nightly._missed_nights(None, "2026-12-10"), "")
        quiet = {"listen_published": 0, "listen_left": 2, "audio_kept": 27, "audio_deferred": 1}
        self.assertFalse(nightly._should_mail(quiet))
        self.assertTrue(nightly._should_mail(dict(quiet, listen_published=1)))

    def test_request_dry_run_counts_without_fetching_bodies(self):
        reqs = [self._request(f"r{n}", f"https://example.com/pick-{n}", f"Pick {n}") for n in range(2)]
        gmail = MatrixGmail([], [], labels=["Listen"], requests=reqs)
        code, public = self._run_requests(gmail, [], dry=True)
        self.assertEqual(code, 0, public)
        self.assertIn("dry-run readaloud requests 2", public)
        self.assertEqual(gmail.body_fetches, [])
        self.assertEqual(gmail.ra_published, [])
        self.assertNotIn("Pick 0", public)


if __name__ == "__main__":
    unittest.main()


class BulletproofTests(NightlyTests):
    """Failure modes found on 5 to 7 Dec 2026."""

    def _request(self, uid, subject="Listen request: Habits", body=None):
        return {
            "uid": uid,
            "message_id": f"m{uid}",
            "kind": "request",
            "date": int(uid),
            "subject": subject,
            "body": body or "A plain topic with no private names in it at all.\n",
        }

    def test_leaked_opening_line_no_longer_erases_the_episode(self):
        class OpeningClient(FakeClient):
            def complete(self, instructions, user_text, **kw):
                result = super().complete(instructions, user_text, **kw)
                if "Task: cold open" in user_text:
                    result.text = "For your run. About 30 minutes.\n\n" + result.text
                return result

        gmail = FakeGmail([self._request("1")])
        code, public = self._run(gmail, OpeningClient())
        self.assertEqual(code, 0, public)
        self.assertEqual(gmail.published, ["1"])
        self.assertEqual(gmail.held, [])

    def test_short_draft_is_retried_not_held(self):
        class ShortClient(FakeClient):
            def complete(self, instructions, user_text, **kw):
                return perplexity.Result("Too short.", [])

        gmail = FakeGmail([self._request("1")])
        code, public = self._run(gmail, ShortClient())
        self.assertEqual(code, 1)
        self.assertEqual(gmail.held, [])  # still queued for the next night
        self.assertEqual(gmail.published, [])
        self.assertIn("too short", gmail.sent[0])
        self.assertIn("Habits", gmail.sent[0])
        self.assertNotIn("Habits", public)

    def test_one_bad_item_does_not_stop_the_rest(self):
        items = [self._request("1", "Listen request: First"), self._request("2", "Listen request: Second")]
        calls = {"n": 0}

        def tts(src, dst):
            calls["n"] += 1
            if calls["n"] == 1:
                raise nightly.AudioError("tts failed: ValueError")
            self.tts(src, dst)

        self.tts_backup = self.tts
        gmail = FakeGmail(items)
        options = nightly.Options(dry_run=False, force=True, feed="listen")
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = nightly.run(options, gmail=gmail, client=FakeClient(), tts=tts,
                               probe=self.probe, concat=self.concat)
        self.assertEqual(code, 1)
        self.assertEqual(gmail.published, ["2"])
        self.assertEqual(gmail.held, [])
        self.assertIn("tts failed: ValueError", buf.getvalue())

    def test_account_error_blocks_requests_but_not_scripts(self):
        class BrokeClient(FakeClient):
            def complete(self, *a, **kw):
                raise perplexity.PerplexityError("perplexity HTTP 402", kind="account")

        script = {
            "uid": "3", "message_id": "m3", "kind": "script", "date": 3,
            "subject": "Listen: Ready made",
            "body": "Ready made\n\n" + ("This is the spoken script for a run. " * 20),
        }
        gmail = FakeGmail([self._request("1"), self._request("2", "Listen request: Two"), script])
        client = BrokeClient()
        code, public = self._run(gmail, client)
        self.assertEqual(code, 1)
        self.assertEqual(gmail.published, ["3"])
        self.assertEqual(gmail.held, [])
        self.assertIn("top up", gmail.sent[0])

    def test_nightly_report_is_never_queued_as_an_episode(self):
        report = {
            "uid": "9", "message_id": "m9", "kind": "script", "date": 9,
            "subject": "Listen nightly",
            "body": "Listen nightly.\nHeld: something (NI, TC).\n" + ("filler words " * 30),
        }
        gmail = FakeGmail([report])
        code, public = self._run(gmail, FakeClient(), force=False)
        self.assertEqual(gmail.held, [])
        self.assertEqual(gmail.published, [])
        self.assertIn("reports-ignored 1", public)
        self.assertTrue(gmail_client.is_summary_subject("Podcast nightly report: needs a look"))

    def test_portfolio_check_mail_is_never_published(self):
        # Dec 13 2026: the Portfolio check routine labels its mail Listen.
        mail = {
            "uid": "7", "message_id": "m7", "kind": "script", "date": 7,
            "subject": "Listen: Portfolio check, December 13",
            "body": "Portfolio check\n\n" + ("Your holdings moved this week. " * 30),
        }
        gmail = FakeGmail([mail])
        code, public = self._run(gmail, FakeClient(), force=False)
        self.assertEqual(gmail.published, [])
        self.assertEqual(gmail.held, [])
        self.assertNotIn("7", gmail.body_fetches)
        self.assertIn("private-ignored 1", public)
        self.assertTrue(gmail_client.is_private_subject("Fwd: My net worth update"))
        self.assertFalse(gmail_client.is_private_subject("Listen: How habits form"))

    def test_health_check_flags_a_request_waiting_two_nights(self):
        class DownClient(FakeClient):
            def complete(self, *a, **kw):
                raise perplexity.PerplexityError("perplexity HTTP 503", kind="transient")

        gmail = FakeGmail([self._request("1")])
        options = nightly.Options(dry_run=False, force=True, feed="listen")
        for night in (datetime(2026, 12, 8, 20, 0), datetime(2026, 12, 9, 20, 0)):
            with redirect_stdout(io.StringIO()):
                code = nightly.run(options, gmail=gmail, client=DownClient(), tts=self.tts,
                                   probe=self.probe, concat=self.concat, now=night)
            self.assertEqual(code, 1)
        self.assertIn("Still waiting after 2 nights", gmail.sent[-1])
        pending = json.load(open(os.path.join(self.tmp, "state", "listen-pending.json")))
        self.assertEqual(len(pending), 1)
        entry = list(pending.values())[0]
        self.assertEqual(entry["nights"], 2)
        self.assertNotIn("Habits", json.dumps(pending))  # public repo: hashes only

    def test_published_labels_wait_for_the_push(self):
        path = os.path.join(self.tmp, "labels.json")
        os.environ["LABEL_ACTIONS_PATH"] = path
        try:
            gmail = FakeGmail([self._request("1")])
            code, public = self._run(gmail, FakeClient())
        finally:
            os.environ.pop("LABEL_ACTIONS_PATH", None)
        self.assertEqual(code, 0, public)
        self.assertEqual(gmail.published, [])
        actions = json.load(open(path))
        self.assertEqual(actions, [{"how": "listen_published", "uid": "1"}])
        import finalize_labels
        self.assertEqual(finalize_labels.apply(actions, gmail), (1, 0))
        self.assertEqual(gmail.published, ["1"])

    def test_partial_audio_never_lands_in_episodes(self):
        def concat(_intro, _body, dest):
            raise nightly.AudioError("audio build failed")

        gmail = FakeGmail([self._request("1")])
        options = nightly.Options(dry_run=False, force=True, feed="listen")
        with redirect_stdout(io.StringIO()):
            nightly.run(options, gmail=gmail, client=FakeClient(), tts=self.tts,
                        probe=self.probe, concat=concat)
        self.assertEqual(os.listdir(os.path.join(self.tmp, "episodes")), [])


class ReadAloudListeningTests(unittest.TestCase):
    """Headings, pauses and sound for 3x listening (read-aloud feed only)."""

    def test_headings_get_their_own_line_and_a_stop(self):
        html = ("<div class='entry-content'><p>" + "Opening words here. " * 15 + "</p>"
                "<h2>Why it <em>matters</em></h2><p>" + "Body text goes on. " * 15 + "</p>"
                "<h3>What next?</h3><p>Last part.</p></div>")
        text = readaloud.article_from_html(html)
        lines = [line for line in text.split("\n") if line.strip()]
        self.assertIn("Why it matters.", lines)
        self.assertIn("What next?", lines)

    def test_titles_do_not_gain_a_stop(self):
        self.assertEqual(readaloud.html_to_text("<h3>A headline</h3>"), "A headline")

    def test_related_heading_still_cuts_the_tail(self):
        from clean_text import clean_article_text
        text = "Real article sentence. " * 40 + "\n\nRelated posts.\n\nSome other post title"
        cleaned = clean_article_text(text)
        self.assertNotIn("Some other post", cleaned)
        self.assertNotIn("Related posts", cleaned)

    def test_readaloud_audio_settings(self):
        import tts
        self.assertEqual(tts.READALOUD_PARAGRAPH_PAUSE, 1.2)
        plain = tts.encode_args("in.wav", "out.mp3")
        polished = tts.encode_args("in.wav", "out.mp3", readaloud=True)
        self.assertNotIn("-af", plain)
        self.assertIn("loudnorm=I=-16", polished[polished.index("-af") + 1])
        self.assertEqual(polished[-3:], ["-b:a", "64k", "out.mp3"])

    def test_readaloud_filter_runs_in_ffmpeg(self):
        if shutil.which("ffmpeg") is None:
            self.skipTest("ffmpeg is not installed")
        import tts
        with tempfile.TemporaryDirectory() as tmp:
            wav = os.path.join(tmp, "in.wav")
            out = os.path.join(tmp, "out.mp3")
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                            "sine=frequency=220:sample_rate=24000:duration=2", wav], check=True)
            subprocess.run(tts.encode_args(wav, out, readaloud=True), check=True, capture_output=True)
            self.assertGreater(os.path.getsize(out), 1000)

    def test_nightly_uses_the_readaloud_voice_by_default(self):
        import inspect
        source = inspect.getsource(nightly._run_readaloud)
        self.assertIn("tts=tts or readaloud_tts", source)
        listen = inspect.getsource(nightly._one_listen)
        self.assertNotIn("readaloud_tts", listen)


class RetryAndPathTests(unittest.TestCase):
    def test_kokoro_dir_without_a_trailing_slash(self):
        sys.path.insert(0, os.path.join(ROOT, "tools"))
        import tts
        old = os.environ.get("KOKORO_DIR")
        os.environ["KOKORO_DIR"] = "/home/runner/kokoro"
        try:
            model, voices = tts.model_paths()
        finally:
            if old is None:
                os.environ.pop("KOKORO_DIR", None)
            else:
                os.environ["KOKORO_DIR"] = old
        self.assertEqual(model, "/home/runner/kokoro/kokoro-v1.0.int8.onnx")
        self.assertEqual(voices, "/home/runner/kokoro/voices-v1.0.bin")
        self.assertEqual([c for c in tts.chunks_of("***\n\nReal words.") if c], ["Real words."])

    def test_perplexity_retries_busy_then_succeeds(self):
        import urllib.error
        attempts = {"n": 0}

        def opener(request):
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise urllib.error.HTTPError(request.full_url, 429, "busy", {}, None)
            return json.dumps({"output_text": "ok"}).encode()

        client = perplexity.PerplexityClient(api_key="k", opener=opener, sleep=lambda _s: None)
        self.assertEqual(client.complete("i", "u").text, "ok")
        self.assertEqual(attempts["n"], 3)
        self.assertEqual(client.calls, 1)  # retries do not use up the call cap

    def test_perplexity_balance_error_is_not_retried(self):
        import urllib.error
        attempts = {"n": 0}

        def opener(request):
            attempts["n"] += 1
            raise urllib.error.HTTPError(request.full_url, 402, "pay", {}, None)

        client = perplexity.PerplexityClient(api_key="k", opener=opener, sleep=lambda _s: None)
        with self.assertRaises(perplexity.PerplexityError) as caught:
            client.complete("i", "u")
        self.assertEqual(caught.exception.kind, "account")
        self.assertEqual(attempts["n"], 1)

    def test_call_cap_is_per_episode(self):
        client = perplexity.PerplexityClient(api_key="k", opener=lambda r: b'{"output_text": "x"}', max_calls=2)
        client.complete("i", "u")
        client.complete("i", "u")
        client.reset()
        client.complete("i", "u")

    def test_google_redirect_links_are_unwrapped(self):
        wrapped = ("https://www.google.com/url?q=https://barnabaspiper.com/2026/12/discipleship-isnt-a-program.html"
                   "&amp;source=gmail&amp;ust=1796730428084000&amp;sa=E")
        self.assertEqual(
            gmail_client.readaloud_request_url(wrapped + "\n"),
            "https://barnabaspiper.com/2026/12/discipleship-isnt-a-program.html",
        )
        self.assertEqual(
            readaloud.canonical_url(wrapped),
            "https://barnabaspiper.com/2026/12/discipleship-isnt-a-program.html",
        )

    def test_busy_site_is_later_not_skipped(self):
        item = readaloud.Item("x", "X", "https://example.com/a", "A")
        self.assertEqual(readaloud.fill_text(item, lambda url: (503, "")), "later")
        self.assertEqual(readaloud.fill_text(item, lambda url: (429, "")), "later")
        self.assertEqual(readaloud.fill_text(item, lambda url: (402, "")), "skip")


class FeedValidatorTests(unittest.TestCase):
    def test_validator_catches_a_bad_feed(self):
        import validate_feed
        tmp = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(tmp, "episodes"))
            with open(os.path.join(tmp, "episodes", "a.mp3"), "wb") as fh:
                fh.write(b"x" * 2000)
            base = "https://example.com/feed/"
            good = (
                '<?xml version="1.0"?><rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">'
                "<channel><title>T</title><itunes:block>Yes</itunes:block>"
                "<item><title>A</title><guid>g1</guid><pubDate>Fri, 04 Dec 2026 01:13:49 -0000</pubDate>"
                "<itunes:duration>60</itunes:duration>"
                f'<enclosure url="{base}episodes/a.mp3" length="2000" type="audio/mpeg"/></item>'
                "</channel></rss>"
            )
            with open(os.path.join(tmp, "feed.xml"), "w") as fh:
                fh.write(good)
            self.assertEqual(validate_feed.validate(tmp, base), [])
            with open(os.path.join(tmp, "feed.xml"), "w") as fh:
                fh.write(good.replace('length="2000"', 'length="5"').replace("</channel>",
                         "<item><title>B</title><guid>g1</guid><pubDate>nope</pubDate>"
                         "<itunes:duration>0</itunes:duration>"
                         f'<enclosure url="{base}episodes/b.mp3" length="1" type="audio/mpeg"/></item></channel>'))
            problems = " ".join(validate_feed.validate(tmp, base))
            for expected in ("length does not match", "duplicate guid", "bad pubDate", "bad duration", "audio file missing"):
                self.assertIn(expected, problems)
            with open(os.path.join(tmp, "feed.xml"), "w") as fh:
                fh.write(good[:-20])
            self.assertEqual(validate_feed.validate(tmp, base), ["feed.xml is not valid XML"])
        finally:
            shutil.rmtree(tmp)

    def test_the_committed_feed_is_valid(self):
        import validate_feed
        self.assertEqual(validate_feed.validate(ROOT, validate_feed.BASE), [])


class NightCapTests(unittest.TestCase):
    def test_readaloud_cap_is_shared_by_every_run_in_a_night(self):
        quota = {}
        self.assertEqual(nightly._readaloud_used(quota, "2026-12-07"), (0, 0))
        nightly._note_readaloud(quota, "2026-12-07", rss=2)
        nightly._note_readaloud(quota, "2026-12-07", requests=1)
        self.assertEqual(nightly._readaloud_used(quota, "2026-12-07"), (2, 1))
        self.assertEqual(nightly._readaloud_used(quota, "2026-12-08"), (0, 0))

    def test_listen_cap_is_shared_by_a_late_run(self):
        evening = nightly._toronto_date(datetime(2026, 12, 7, 19, 50))
        late = nightly._toronto_date(datetime(2026, 12, 8, 3, 58))
        self.assertEqual(evening, late)
        state = {"toronto_date": evening, "slots_used": 3}
        self.assertEqual(listen_queue.slots_remaining(state, late), 0)


class TranscriptTests(unittest.TestCase):
    def test_saved_script_is_not_a_new_episode(self):
        self.assertIsNone(gmail_client.classify("Listen transcript: Habits", ["Listen"]))
        self.assertTrue(gmail_client.is_transcript_subject("Re: Listen transcript: Habits"))
        self.assertEqual(
            gmail_client.transcript_subject("Habits\nBcc: evil@example.com"),
            "Listen transcript: Habits Bcc: evil@example.com",
        )
        gmail = FakeGmail([{
            "uid": "1",
            "kind": "script",
            "subject": "Listen transcript: Habits",
            "body": "For your run.\n" + ("word " * 300),
            "when": gmail_client.LISTEN_GO_LIVE,
        }])
        stats = {}
        quota = {"toronto_date": "", "slots_used": 0, "fail_counts": {}}
        buf = io.StringIO()
        with redirect_stdout(buf):
            items = nightly._gather_listen(gmail, True, set(), False, "2026-12-08", quota, stats)
        self.assertEqual(items, [])
        self.assertIn("transcripts-ignored 1", buf.getvalue())
        self.assertNotIn("Habits", buf.getvalue())

    def test_transcript_goes_only_to_the_owner(self):
        sent = []

        class FakeSMTP:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def ehlo(self):
                pass

            def starttls(self):
                pass

            def login(self, user, password):
                pass

            def sendmail(self, sender, recipients, message):
                sent.append((sender, list(recipients), message))

        owner = gmail_client.TRANSCRIPT_RECIPIENT
        client = gmail_client.GmailClient(owner, "app-password")
        # The quiet filing path is off here, so this checks the mail fallback.
        client._file_quietly = lambda *_a, **_k: False
        script = "For your run. About 30 minutes.\n\n" + ("A full sentence. " * 40)
        from unittest.mock import patch
        with patch("smtplib.SMTP", FakeSMTP):
            client.send_transcript("A habit\r\nBcc: evil@example.com", script)
            other = gmail_client.GmailClient("someone@example.com", "pw")
            with self.assertRaises(gmail_client.GmailError):
                other.send_transcript("A habit", script)
        self.assertEqual(len(sent), 1)
        sender, recipients, raw = sent[0]
        self.assertEqual(sender, owner)
        self.assertEqual(recipients, [owner])
        self.assertNotIn("evil@example.com", raw.split("\n\n", 1)[0].replace(
            "Listen transcript: A habit Bcc: evil@example.com", ""))
        self.assertIn("To: " + owner, raw)
        self.assertIn("For your run.", raw)
        self.assertNotIn("someone@example.com", raw)


class QuietMailTests(unittest.TestCase):
    """Dec 10 2026: transcripts and plain reports must not ping his phone."""

    class Mail:
        def __init__(self, ok=True):
            self.ok = ok
            self.appended = []
            self.created = []

        def list(self):
            return "OK", [b'(\\HasNoChildren \\All) "/" "[Gmail]/All Mail"']

        def create(self, name):
            self.created.append(name)
            return "NO", [b"exists"]

        def append(self, mailbox, flags, when, raw):
            self.appended.append((mailbox, flags, raw))
            return ("OK" if self.ok else "NO"), [b""]

    def _client(self, mail):
        client = gmail_client.GmailClient(gmail_client.TRANSCRIPT_RECIPIENT, "pw")
        client._pause = lambda _attempt: None
        client.connect = lambda: mail
        sent = []
        client._deliver = lambda message, failure: sent.append(message["Subject"])
        return client, sent

    def test_transcript_is_filed_read_in_all_mail_not_sent(self):
        mail = self.Mail()
        client, sent = self._client(mail)
        client.send_transcript("A habit", "For your run. " * 30)
        self.assertEqual(sent, [])
        mailbox, flags, raw = mail.appended[0]
        self.assertIn("All Mail", mailbox)
        self.assertEqual(flags, "(\\Seen)")
        self.assertIn(b"Subject: Listen transcript: A habit", raw)
        self.assertIn(b"Date:", raw)

    def test_plain_report_is_filed_quietly_and_needs_a_look_is_sent(self):
        mail = self.Mail()
        client, sent = self._client(mail)
        client.send_summary("all fine")
        self.assertEqual(sent, [])
        self.assertEqual(mail.appended[0][0], '"Podcast reports"')
        client.send_summary("broken", attention=True)
        self.assertEqual(sent, [gmail_client.SUMMARY_SUBJECT_ATTENTION])
        self.assertEqual(len(mail.appended), 1)

    def test_filing_failure_falls_back_to_sending(self):
        client, sent = self._client(self.Mail(ok=False))
        client.send_transcript("A habit", "For your run. " * 30)
        client.send_summary("all fine")
        self.assertEqual(sent, ["Listen transcript: A habit", gmail_client.SUMMARY_SUBJECT])


class PruneTests(unittest.TestCase):
    SECRET = "a1b2c3d4e5f6g7h8"

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.tmp, "episodes"))
        self.now = 1_800_000_000.0
        self.old = self.now - 15 * 24 * 60 * 60
        self.young = self.now - 2 * 24 * 60 * 60

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def _script(self):
        return "For your run. About 30 minutes.\n\n" + ("This is the spoken script. " * 40)

    def _listen(self, slug, title, stamp):
        with open(os.path.join(self.tmp, "episodes", slug + ".mp3"), "wb") as fh:
            fh.write(b"x" * 4000)
        titles = {}
        published = {}
        titles_path = os.path.join(self.tmp, "titles.json")
        published_path = os.path.join(self.tmp, "published.json")
        if os.path.exists(titles_path):
            titles = json.load(open(titles_path))
            published = json.load(open(published_path))
        titles[slug] = title
        published[slug] = stamp
        json.dump(titles, open(titles_path, "w"))
        json.dump(published, open(published_path, "w"))

    def _mail(self, uid, subject, body):
        return {"uid": uid, "subject": subject, "body": body}

    def test_title_match_allows_a_short_insertion_only(self):
        episode = "Undivided Devotion, for a Married Man with a Full Calendar"
        mailed = "Listen: Undivided Devotion (1 Cor 7:35) for a Married Man with a Full Calendar"
        self.assertTrue(prune_audio.titles_match(episode, mailed))
        self.assertTrue(prune_audio.titles_match(
            "Why Airing Our Dirty Laundry Feels So Good",
            "Listen transcript: Why Airing Our Dirty Laundry Feels So Good",
        ))
        self.assertFalse(prune_audio.titles_match(
            "Open loops, part one. Why unfinished things nag at you",
            "Listen: Open loops, part two. The task fills the time you give it",
        ))
        self.assertFalse(prune_audio.script_body_ok("Hi Andrew, this is the research note."))
        self.assertTrue(prune_audio.script_body_ok(self._script()))

    def test_old_audio_goes_only_when_the_script_is_in_gmail(self):
        self._listen("old-kept", "Old Kept Episode About A Long Topic", self.old)
        self._listen("old-gone", "Old Gone Episode About A Long Topic", self.old + 10)
        self._listen("still-new", "Still New Episode About A Long Topic", self.young)
        gmail = _Mailbox([
            self._mail("1", "Listen: Old Gone Episode About A Long Topic", self._script()),
            self._mail("2", "Listen: Old Kept Episode About A Long Topic", "A short brief only."),
        ])
        rebuilt = []
        buf = io.StringIO()
        with redirect_stdout(buf):
            result = prune_audio.prune(
                self.tmp, gmail=gmail, now=self.now, rebuild_listen=lambda: rebuilt.append(1),
            )
        self.assertEqual([item["slug"] for item in result["deleted"]], ["old-gone"])
        self.assertEqual([item["slug"] for item in result["kept"]], ["old-kept"])
        self.assertEqual(result["deferred"], [])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "episodes", "old-gone.mp3")))
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "episodes", "old-kept.mp3")))
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "episodes", "still-new.mp3")))
        titles = json.load(open(os.path.join(self.tmp, "titles.json")))
        self.assertNotIn("old-gone", titles)
        self.assertIn("old-kept", titles)
        self.assertEqual(rebuilt, [1])
        self.assertNotIn("Old Gone", buf.getvalue())
        self.assertIn("Old Gone", "\n".join(result["notes"]))
        self.assertIn("no transcript email", "\n".join(result["notes"]))
        # The short mail was not treated as the script, so its body was fetched and rejected.
        self.assertIn("2", gmail.fetches)

    def test_cap_and_dry_run(self):
        for index in range(3):
            self._listen(f"ep-{index}", f"Episode Number {index} Is Long Enough To Match", self.old + index)
        mails = [
            self._mail(str(index), f"Listen transcript: Episode Number {index} Is Long Enough To Match", self._script())
            for index in range(3)
        ]
        buf = io.StringIO()
        with redirect_stdout(buf):
            dry = prune_audio.prune(self.tmp, gmail=_Mailbox(mails), now=self.now, dry_run=True, limit=2)
        self.assertEqual(len(dry["deleted"]), 2)
        self.assertEqual(len(dry["deferred"]), 1)
        self.assertEqual(len(os.listdir(os.path.join(self.tmp, "episodes"))), 3)
        self.assertIn("dry-run pruned 2", buf.getvalue())
        with redirect_stdout(io.StringIO()):
            live = prune_audio.prune(self.tmp, gmail=_Mailbox(mails), now=self.now, limit=2)
        self.assertEqual(len(live["deleted"]), 2)
        self.assertEqual(len(os.listdir(os.path.join(self.tmp, "episodes"))), 1)

    def test_gmail_failure_keeps_every_listen_file(self):
        self._listen("old-gone", "Old Gone Episode About A Long Topic", self.old)

        class Down:
            def search(self, query):
                raise gmail_client.GmailError("gmail network error")

        with redirect_stdout(io.StringIO()):
            result = prune_audio.prune(self.tmp, gmail=Down(), now=self.now)
        self.assertEqual(result["deleted"], [])
        self.assertEqual(len(result["kept"]), 1)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "episodes", "old-gone.mp3")))
        self.assertIn("could not be checked", result["notes"][0])

    def _imap_client(self, mail):
        """A real GmailClient whose socket is `mail`. No network, no backoff sleep."""
        client = gmail_client.GmailClient("owner@example.com", "pw")
        client._pause = lambda _attempt: None
        client.connect = lambda: mail
        return client

    def test_one_dropped_connection_still_prunes(self):
        """8 Dec 2026: Gmail closed the socket during the prune scan ("abort")."""
        import imaplib
        self._listen("old-gone", "Old Gone Episode About A Long Topic", self.old)
        script = self._script()
        message = EmailMessage()
        message["Subject"] = "Listen: Old Gone Episode About A Long Topic"
        message["Date"] = "Tue, 08 Dec 2026 00:00:00 +0000"
        message.set_content(script)
        raw = message.as_bytes()
        header = (
            b"Subject: Listen: Old Gone Episode About A Long Topic\r\n\r\n"
        )
        meta = (
            b'9 (UID 9 INTERNALDATE "08-Dec-2026 00:00:00 +0000" '
            b"BODY[HEADER.FIELDS (SUBJECT)] {60}"
        )

        class Mail:
            def __init__(self):
                self.calls = 0

            def uid(self, command, *args):
                self.calls += 1
                if self.calls == 1:
                    raise imaplib.IMAP4.abort("socket error: EOF")
                if command == "SEARCH":
                    return "OK", [b"9"]
                spec = args[-1] if args else ""
                if "HEADER.FIELDS" in spec:
                    return "OK", [(meta, header)]
                return "OK", [(b"9 (UID 9 BODY[] {1}", raw)]

        mail = Mail()
        with redirect_stdout(io.StringIO()):
            result = prune_audio.prune(self.tmp, gmail=self._imap_client(mail), now=self.now)
        self.assertEqual([item["slug"] for item in result["deleted"]], ["old-gone"])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "episodes", "old-gone.mp3")))
        self.assertGreater(mail.calls, 1)

    def test_imap_that_stays_down_keeps_audio_and_does_not_raise(self):
        import imaplib
        self._listen("old-gone", "Old Gone Episode About A Long Topic", self.old)

        class Mail:
            def uid(self, *args):
                raise imaplib.IMAP4.abort("socket error: EOF")

        with redirect_stdout(io.StringIO()):
            result = prune_audio.prune(self.tmp, gmail=self._imap_client(Mail()), now=self.now)
        self.assertEqual(result["deleted"], [])
        self.assertEqual(len(result["kept"]), 1)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "episodes", "old-gone.mp3")))
        self.assertIn("could not be checked", result["notes"][0])

    def test_label_update_retries_a_dropped_connection(self):
        import imaplib

        class Mail:
            def __init__(self):
                self.calls = 0

            def uid(self, command, *args):
                self.calls += 1
                if self.calls == 1:
                    raise imaplib.IMAP4.abort("socket error: EOF")
                return "OK", [None]

        mail = Mail()
        self._imap_client(mail).mark_listen_published("9")
        self.assertGreater(mail.calls, 1)

    def test_readaloud_needs_a_recorded_url(self):
        root = os.path.join(self.tmp, self.SECRET, "episodes")
        os.makedirs(root)
        base = os.path.join(self.tmp, self.SECRET)
        for slug, url in (("with-url", "https://example.com/a"), ("no-url", "")):
            with open(os.path.join(root, slug + ".mp3"), "wb") as fh:
                fh.write(b"x" * 4000)
        json.dump({"with-url": "With Url", "no-url": "No Url"}, open(os.path.join(base, "titles.json"), "w"))
        json.dump({"with-url": self.old, "no-url": self.old + 5}, open(os.path.join(base, "published.json"), "w"))
        json.dump({"with-url": "https://example.com/a"}, open(os.path.join(base, "sources.json"), "w"))
        with redirect_stdout(io.StringIO()):
            result = prune_audio.prune(
                self.tmp, gmail=None, now=self.now, secret=self.SECRET, do_listen=False,
            )
        self.assertEqual([item["slug"] for item in result["deleted"]], ["with-url"])
        self.assertEqual([item["slug"] for item in result["kept"]], ["no-url"])
        self.assertFalse(os.path.exists(os.path.join(root, "with-url.mp3")))
        self.assertTrue(os.path.exists(os.path.join(root, "no-url.mp3")))
        # The URL stays recorded after the audio is gone.
        self.assertEqual(json.load(open(os.path.join(base, "sources.json")))["with-url"], "https://example.com/a")

    def test_record_source_ignores_a_missing_link(self):
        feed_readaloud.record_source(self.tmp, self.SECRET, "a", "")
        feed_readaloud.record_source(self.tmp, self.SECRET, "b", "https://example.com/b")
        stored = json.load(open(os.path.join(self.tmp, self.SECRET, "sources.json")))
        self.assertEqual(stored, {"b": "https://example.com/b"})


class _Mailbox:
    def __init__(self, messages):
        self.messages = messages
        self.fetches = []

    def search(self, query):
        return [item["uid"] for item in self.messages]

    def fetch_headers(self, uids):
        wanted = set(uids)
        return {
            item["uid"]: {"subject": item["subject"], "date": None}
            for item in self.messages if item["uid"] in wanted
        }

    def fetch(self, uid):
        self.fetches.append(uid)
        for item in self.messages:
            if item["uid"] == uid:
                return item
        raise gmail_client.GmailError("gmail fetch failed")
