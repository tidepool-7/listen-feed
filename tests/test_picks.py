"""Challies picks tests. Offline fixtures only."""
import os
import sys
import unittest
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import picks

POST = """
<p>Today's Kindle deals include a few good ones.</p>
<h2>Sales &amp; Deals</h2>
<p><a href="https://example-store.com/deal">A deal</a> is on sale today.</p>
<hr />
<h2>Recommended Reading</h2>
<p><strong><a href="https://www.example.org/on-patience/">On Patience in Hard Seasons</a></strong> A pastor writes about waiting well when nothing seems to move and the days run long together.</p>
<hr />
<p><strong><a href="https://www.nytimes.com/2026/12/12/opinion/screens.html">What Screens Did to Us</a></strong> This is worth reading.</p>
<hr />
<p><strong><a href="https://www.challies.com/articles/something/">My Own Post</a></strong> Skip me.</p>
<hr />
<p>This week the blog is sponsored by <strong><a href="https://sponsor.example.com/">Sponsor Co</a></strong>.</p>
<hr />
<p><a href="https://blog.example.net/fathers"><strong>Fathers at the Table</strong></a>: short and helpful.</p>
<hr />
<p>Writing for <a href="https://news.example.com/review"><strong>News Site</strong></a>, a critic reviews the film. Another view is <a href="https://plain.example.com/x">here</a>.</p>
<p><strong><a href="https://www.example.org/on-patience/">On Patience in Hard Seasons</a></strong> Duplicate.</p>
<h2>What I&#8217;m Enjoying</h2>
<p><strong><a href="https://music.example.com/album">An Album</a></strong> Lovely.</p>
<h2>Top Content</h2>
<p><strong><a href="https://store.example.com/book">A Book</a></strong> Not a pick.</p>
"""

FEED = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">
<channel>
<item>
  <title>A La Carte (December 14)</title>
  <pubDate>Mon, 14 Dec 2026 05:00:00 +0000</pubDate>
  <content:encoded><![CDATA[%s]]></content:encoded>
</item>
<item>
  <title>Some Article</title>
  <pubDate>Mon, 14 Dec 2026 12:00:00 +0000</pubDate>
  <content:encoded><![CDATA[<p>No.</p>]]></content:encoded>
</item>
</channel>
</rss>
""" % POST


class FakeGmail:
    def __init__(self, messages=None):
        self.address = "owner@example.com"
        self.messages = dict(messages or {})
        self.filed = []
        self.labels = {}

    def search(self, query):
        found = []
        for uid, row in self.messages.items():
            subject = row["subject"]
            if query.startswith('subject:"Re: Read-aloud picks:"'):
                if subject.startswith("Re: Read-aloud picks:") and "Read-aloud-published" not in self.labels.get(uid, ()):
                    found.append(uid)
            elif query.startswith('subject:"Read-aloud picks:'):
                wanted = query.split('"')[1]
                if wanted in subject and ("-subject" not in query or not subject.startswith("Re:")):
                    found.append(uid)
        for message in self.filed:
            if query.startswith('subject:"Read-aloud picks:') and query.split('"')[1] in message["Subject"]:
                found.append("filed")
        return found

    def fetch(self, uid):
        return dict(self.messages[uid], uid=uid)

    def _file_quietly(self, message, mailbox=None):
        self.filed.append(message)
        message.mailbox = mailbox
        return True

    def store_labels(self, uid, add=(), remove=()):
        self.labels.setdefault(uid, set()).update(add)


class ParseTests(unittest.TestCase):
    def test_only_recommended_reading_and_no_challies_or_sponsor(self):
        got = picks.parse_picks(POST)
        self.assertEqual([p["title"] for p in got], [
            "On Patience in Hard Seasons", "What Screens Did to Us", "Fathers at the Table", "News Site", "An Album"])
        self.assertTrue(got[3]["blurb"].startswith("Writing for News Site, a critic"))
        self.assertEqual(got[0]["site"], "example.org")
        self.assertFalse(got[0]["paywall"])
        self.assertTrue(got[1]["paywall"])
        self.assertTrue(got[0]["blurb"].endswith("..."))
        self.assertLessEqual(len(got[0]["blurb"].split()), picks.BLURB_WORDS)
        self.assertEqual(got[2]["blurb"], "short and helpful")

    def test_feed_picks_todays_post_only(self):
        self.assertIn("Recommended Reading", picks.alacarte_from_feed(FEED, date(2026, 12, 14)))
        self.assertEqual(picks.alacarte_from_feed(FEED, date(2026, 12, 13)), "")
        self.assertEqual(picks.alacarte_from_feed("not xml", date(2026, 12, 14)), "")

    def test_body_round_trips_to_numbers(self):
        body = picks.picks_body(picks.parse_picks(POST))
        self.assertIn("2. What Screens Did to Us (nytimes.com) (maybe paywalled)", body)
        listed = picks.listed_picks(body)
        self.assertEqual(listed[1], ("On Patience in Hard Seasons", "https://www.example.org/on-patience/"))
        self.assertEqual(listed[3][1], "https://blog.example.net/fathers")

    def test_reply_numbers_ignore_quoted_text(self):
        reply = "1, 3 please\n\nOn Mon, Dec 14, 2026 at 6:40 AM Me <owner@example.com> wrote:\n> 2. Other\n"
        self.assertEqual(picks.reply_numbers(reply), [1, 3])
        self.assertEqual(picks.reply_numbers("> 1. quoted only"), [])
        self.assertEqual(picks.reply_numbers("99 and 0 and 2"), [2])
        wrapped = "2\n\nSent from my iPhone\n\nOn Mon, Dec 14, 2026 at 6:40 AM Me <\nowner@example.com> wrote:\n"
        self.assertEqual(picks.reply_numbers(wrapped), [2])
        self.assertEqual(picks.reply_numbers("4\nOn Dec 14, 2026, at 6:40 AM, Me wrote:\n> 1."), [4])


class ShortenTests(unittest.TestCase):
    def test_no_double_dots(self):
        text = " ".join(["word"] * 13) + " find. More words follow here."
        self.assertTrue(picks.shorten(text).endswith("find..."))
        self.assertFalse(picks.shorten(text).endswith("...."))


class JobTests(unittest.TestCase):
    def test_post_files_once_quietly(self):
        gmail = FakeGmail()
        fetch = lambda url: (200, FEED)
        line = picks.run_post(gmail, fetch, date(2026, 12, 14))
        self.assertEqual(line, "picks: filed 5 picks")
        self.assertEqual(gmail.filed[0]["Subject"], "Read-aloud picks: Dec 14")
        self.assertEqual(gmail.filed[0].mailbox, "Challies picks")
        self.assertEqual(gmail.filed[0]["To"], "owner@example.com")
        self.assertEqual(picks.run_post(gmail, fetch, date(2026, 12, 14)), "picks: already filed today")
        self.assertEqual(len(gmail.filed), 1)

    def test_post_quiet_on_sunday_and_missing_post(self):
        gmail = FakeGmail()
        self.assertIn("Sunday", picks.run_post(gmail, lambda url: (200, FEED), date(2026, 12, 13)))
        self.assertIn("no A La Carte", picks.run_post(gmail, lambda url: (200, FEED), date(2026, 12, 15)))
        self.assertIn("unavailable", picks.run_post(gmail, lambda url: (0, ""), date(2026, 12, 15)))
        self.assertEqual(gmail.filed, [])

    def test_reply_files_requests_and_is_used_once(self):
        body = picks.picks_body(picks.parse_picks(POST))
        gmail = FakeGmail({
            "1": {"subject": "Read-aloud picks: Dec 14", "from": "owner@example.com", "body": body},
            "2": {"subject": "Re: Read-aloud picks: Dec 14", "from": "Me <owner@example.com>",
                  "body": "1 3\n\nOn Mon wrote:\n> 2. x"},
        })
        self.assertEqual(picks.run_replies(gmail), "picks: 1 replies, 2 requests filed")
        subjects = [m["Subject"] for m in gmail.filed]
        self.assertEqual(subjects, ["Read-aloud request: On Patience in Hard Seasons",
                                    "Read-aloud request: Fathers at the Table"])
        self.assertNotIn("plain.example.com", body)
        self.assertEqual(gmail.filed[0].get_content().strip(), "https://www.example.org/on-patience/")
        self.assertIsNone(gmail.filed[0].mailbox)
        self.assertEqual(picks.run_replies(gmail), "picks: 0 replies, 0 requests filed")

    def test_reply_from_someone_else_is_ignored(self):
        body = picks.picks_body(picks.parse_picks(POST))
        gmail = FakeGmail({
            "1": {"subject": "Read-aloud picks: Dec 14", "from": "owner@example.com", "body": body},
            "2": {"subject": "Re: Read-aloud picks: Dec 14", "from": "other@example.com", "body": "1"},
        })
        picks.run_replies(gmail)
        self.assertEqual(gmail.filed, [])

    def test_off_unless_enabled(self):
        os.environ.pop("PICKS_ENABLED", None)
        self.assertEqual(picks.main(["post"]), 0)


if __name__ == "__main__":
    unittest.main()
