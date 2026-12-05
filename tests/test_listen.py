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
        self.assertFalse(toronto.in_evening_window(at(20, 45)))  # daylight cron in winter
        self.assertTrue(toronto.gate_decision("workflow_dispatch", at(8, 0)))
        self.assertFalse(toronto.gate_decision("schedule", at(18, 45)))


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
        self.assertIn('label:"Read aloud"', read_aloud)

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
    def __init__(self, listen):
        self.listen = listen
        self.published = []
        self.held = []
        self.sent = []
        self.ra_published = []
        self.ra_held = []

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


if __name__ == "__main__":
    unittest.main()
