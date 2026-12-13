# Listen (private podcast feed)

Half-hour teaching episodes for morning runs, plus a second personal read-aloud feed. Both are served by GitHub Pages. Both carry `itunes:block`, so Apple will not list them in the public directory.

Listen feed (paste into Apple Podcasts > Library > Follow a Show by URL):

https://tidepool-7.github.io/listen-feed/feed.xml

That URL does not change. An episode stays on it until it is more than 14 days old and a copy of the script is in Gmail.

A GitHub Actions workflow publishes new audio. It reads Gmail, writes a Listen episode with the Perplexity Sonar API when you ask for one, speaks finished episodes and read-aloud pieces with Kokoro, scrubs private names, and pushes audio and the feed. Transcripts are never committed. Before a Listen episode counts as published, the full script is emailed only to `GMAIL_ADDRESS`, with the subject `Listen transcript: <title>`. It is filed straight into All Mail, already read, so the phone gets no notification. The nightly report is filed the same way under the `Podcast reports` label. A report that needs a look is sent as a normal email so it still reaches the phone. If filing fails, the old way (sending the email) is used, so nothing is lost.

## What a night does

The workflow is meant to run at about 7:45 PM America/Toronto. Actions cron is UTC and does not follow daylight saving, so it is scheduled at 23:45 UTC and 00:45 UTC, with backups at 02:15, 06:15, 11:15 and 16:15 UTC. GitHub often starts scheduled runs many hours late, and sometimes drops them. In December 2026 they started anywhere from 11:18 PM to 11:50 AM. An earlier clock check threw away every run outside 7:30 PM to 6 AM, so on Dec 10 all three runs did nothing. Now every run does the work whenever it starts. All runs from noon to the next noon belong to one night and share that night's caps, so extra runs never publish more. A run that only finds nothing to do sends no report. If a whole night went by with no run, the next report says so. You can also start it by hand with "Run workflow".

One night publishes at most 3 Listen episodes, oldest mail first. A second run the same night does not take another batch, including the extra crons and a manual run. Use the `force` input when you really want more the same day. Each episode is made on its own: if one fails, the others still go out, and the failed mail stays in the queue for the next run. A Perplexity outage or a voice error never parks mail. An episode that comes back unusable (too short, for example) is retried, and is parked for you (label `Listen-held`) only after it fails on two nights. Held mail is not replaced with a later episode in order to fill the cap.

What keeps a night from failing silently:

- Perplexity calls retry with backoff on 429, 5xx, timeouts and network errors. A 401, 402 or 403 (key or prepaid balance) stops requests for the night and says so.
- The voice is checked with one sentence before any mail is touched. A voice call that fails is tried once more and has a time limit.
- Audio is built in a temporary folder and moved into `episodes/` only when finished.
- Both feeds are checked against their audio files (XML, unique GUIDs, valid dates, durations, enclosure sizes) before anything is committed. A bad feed is not pushed.
- Gmail labels that close a request ("published") are applied only after the push succeeds. If the push fails, the request is still queued tomorrow.
- `state/listen-pending.json` tracks every queued Listen mail by hash only. A request that failed tonight, or has waited two nights, is listed under "NEEDS A LOOK" in the nightly report, and the run is marked failed in Actions (GitHub also emails you about a failed run).

The nightly report goes only to `GMAIL_ADDRESS`, with the subject "Podcast nightly report" (or "Podcast nightly report: needs a look"). It no longer starts with "Listen", because a Gmail filter that labels self-sent "Listen:" mail was turning the old "Listen nightly" report into a fake episode. Reports are never queued as episodes, old or new. A saved script (`Listen transcript:`) is not queued either. Mail whose subject mentions a portfolio, holdings, investments or net worth is never queued, even with the `Listen` label, because the on-demand Portfolio check routine labels its report that way for Speak Screen.

After publishing, the same run prunes audio to stay inside the GitHub Pages limit. An episode published more than 14 days ago is removed (the mp3 and the feed item) only when the script is still in Gmail, for Listen, or the article URL was recorded, for read-aloud. Read-aloud pieces are public articles, so the URL is the transcript and no script is emailed. If the copy cannot be confirmed, the audio stays and the report names it. At most 30 files go in one night, oldest first, and every removal is in the report. The feeds are checked again after that, and a bad feed is not pushed.

Read-aloud is separate, and capped at 2 items a night (see `sources/readaloud.json`). The first time a source is seen, only its newest readable item is published. The older archive is marked seen and is not read later. After that, only new items are eligible.

Nothing from an email or an episode script is written to the Actions log. The log is public. Counts only.

## Setup

Repository secrets (Settings > Secrets and variables > Actions):

| Secret | What it is |
| --- | --- |
| `GMAIL_ADDRESS` | The Gmail account that receives Listen mail. The workflow logs in as this account and sends the nightly summary only to this address. |
| `GMAIL_APP_PASSWORD` | A Google app password for that account. Not the normal password. |
| `PERPLEXITY_API_KEY` | API key from [Perplexity](https://www.perplexity.ai/settings/api). Used only for Listen requests. |
| `PRIVATE_NAMES_JSON` | Private name list. One line of JSON. See below. |
| `READALOUD_PATH_SECRET` | A random path segment, 16 to 80 letters, digits, `_` or `-`. This is the unguessable directory of the second feed. Do not put it in the README or in a commit message. Store the full feed URL in a password manager. |

`PRIVATE_NAMES_JSON` replaces the gitignored file `tools/private_names.json`. Local runs still read that file when the environment variable is unset. The variable wins when it is set. Never commit the file. Shape:

```json
{"names": {"Example Name": "a friend"}, "hold_words": ["ExampleHold"]}
```

Each name is replaced with the generic word before any text is sent to Perplexity or spoken. A hold word, or a pair of capital letters that looks like a student's initials (other than a short allow-list such as `AI` and `US`), parks the episode for a human look. The hold words themselves are not printed in the Actions log. They are in the summary email.

### Gmail app password

1. Turn on 2-Step Verification for the account: https://myaccount.google.com/signinoptions/two-step-verification
2. Open https://myaccount.google.com/apppasswords (the page appears only after 2-Step Verification is on).
3. Create an app password. The name can be `listen-feed`.
4. Copy the 16 character password into the `GMAIL_APP_PASSWORD` secret. Spaces are fine. The workflow strips them.
5. If this is a work account and the app-password page is missing, an admin has to allow app passwords. A normal password will not work.

IMAP is used to read mail. The workflow does not delete mail. It may add or remove these labels, and it may send mail only to `GMAIL_ADDRESS`: the nightly summary, and one `Listen transcript:` message per new Listen episode.

- `Listen` — a finished episode, ready to speak. You already use this.
- `Listen-published` — spoken and on the feed. The `Listen` label is removed.
- `Listen-held` — scrub asked for a human look, or the item failed twice.
- `Read aloud` — a piece to read on the second feed (a forwarded article, for example).
- `Read-aloud-published` — handled (spoken, or skipped because it was not free to read).
- `Read-aloud-held` — the text hit the name scrub.

The workflow creates `Listen-published`, `Listen-held`, `Read-aloud-published`, and `Read-aloud-held` if they are missing. It does not create `Listen` or `Read aloud`. If one of those two is missing, that queue is treated as empty. Gmail's search treats a missing label as "every message", so the workflow checks the label list before it searches.

Listen mail is taken only when it arrived at 2026-12-05 20:00 UTC or later, unless you run with force. Anything whose title is already in the Listen feed is skipped either way, so episodes already published are not made again. Read-aloud mail is also refused, and nothing from that side is published, if more than 50 messages match.

`Read-aloud request:` mail has its own cap of 8 a night, apart from the 2 a night from the sources below. One run looks at the oldest 40 requests at most; any beyond that simply wait for the next run, so a long queue never freezes. A request with no usable link, or one that repeats an article already read or already in the same batch, is closed and named in the report.

### Listen mail

Two kinds of mail share the cap of 3.

**A finished episode.** Label it `Listen`. The first line is the title (an optional `Listen.` prefix is ignored). If the body already starts with `For your run.`, the title is taken from a `Listen:` subject instead. The script is scrubbed and spoken as written. It is not sent to Perplexity.

**A request.** Subject starts with `Listen request:`. The workflow researches the topic and writes the episode, section by section. Example:

```text
Subject: Listen request: How a habit survives a missed day

minutes: 45
deep: yes

What the research actually says about missing one day.
What is worth doing on a school night.
```

`minutes` is optional and defaults to 30. Values outside 30 to 60 are clamped. `deep: yes` adds an evidence ladder in each teaching section (what is solid, what is likely, what is a guess), a steelman of the opposing case, and a one-week test. One email is one episode. The lines under the header are the brief.

The spoken episode starts with `For your run. About N minutes.`, and N is the measured length of the audio. Then a cold open, a promise, three teaching sections (four when the episode is 45 to 60 minutes), a halfway recap, how it lands in the week, one thing to try, and a closing recap. A Truth For Life line credited to Alistair Begg is added only when a Truth For Life page returned by the search actually contains the quote. Otherwise it is left out. Sources are spoken last, as publication names, not as web addresses. The script is plain text: no dashes of any kind, `percent` and `dollars` instead of signs, and students by initials only (which will usually hold the episode for a look; prefer "a student" when you can).

The writing rules live in `prompts/listen_episode.md`.

Names in the brief are replaced before the brief is sent to Perplexity. The names list itself is not sent. The topic still leaves your mailbox and is processed by Perplexity. Do not put a secret you would not want a model vendor to see in a Listen request, even with the name swap.

### Read-aloud

Sources are listed in `sources/readaloud.json`. Add another free source there later. The ones configured now:

- Tim Challies, `https://www.challies.com/feed/`
- BBC Obituaries, `https://feeds.bbci.co.uk/news/topics/cywd23g0g3wt/rss.xml`
- Guardian obituaries, `https://www.theguardian.com/tone/obituaries/rss`
- Christianity Today "Died:" list, `https://www.christianitytoday.com/topics/obituary/` (optional; only pages that are fully readable with no account)
- Western Ontario District homegoings, `https://wodistrict.org/family-news/homegoing/` (optional; the notices published on that page)

Paid and paywalled pages are skipped. The workflow does not sign in, does not use a subscriber cookie, and does not try to get around a wall. A page that says the rest is for subscribers, or that returns HTTP 401, 402, or 403, is skipped. Mail you label `Read aloud` is included first. If the message links to a free article, that article is read. If the link is paywalled but the message itself contains the piece (a forwarded Challies email, for example), the message text is read.

Each item is the article text, spoken directly, with one intro line: title, source, and author. A light cleanup turns dashes, percent signs, and dollar signs into words so the voice does not say "dash". The words stay the author's. The same name scrub runs before audio is built.

### Challies picks (off until you turn it on)

`tools/picks.py` and `.github/workflows/picks.yml` turn Challies "A La Carte" into a short list you answer by reply. No AI runs, so it costs nothing.

1. Each morning, Monday to Saturday, it reads the Recommended Reading, Reader Recommendations and What I'm Enjoying links from that day's A La Carte post in the Challies feed. It skips Challies' own posts and sponsor lines, and marks big news sites as "maybe paywalled".
2. It files one mail, "Read-aloud picks: Dec 14", under the label `Challies picks`. The mail is filed read and kept out of the inbox, so your phone does not ping.
3. Reply to that mail with the numbers you want, like `1 3`.
4. Within two hours, each number becomes an ordinary "Read-aloud request:" mail with just the link. The nightly run reads those like any other request. Your reply is labelled `Read-aloud-published`, so it is used once. At most 6 numbers count per reply.

To turn it on, add a repository variable named `PICKS_ENABLED` with the value `true` (Settings, Secrets and variables, Actions, Variables). To turn it off, delete the variable or set it to anything else. While it is off, every scheduled run is skipped. Only replies from your own address count.

### Add the second feed in Apple Podcasts

1. Choose the path secret and save it as `READALOUD_PATH_SECRET`.
2. After the first read-aloud episode has been published, the feed is:

   `https://tidepool-7.github.io/listen-feed/<that secret>/feed.xml`

3. On the iPhone: Podcasts > Library > the photo or the "..." menu at the top > Follow a Show by URL. Paste the URL.
4. The show is "Andrew's Read-Aloud". It is marked not to be listed (`itunes:block`, and the directory page asks crawlers not to index it). Follow by URL is how it gets into the app.

The path is unguessable only until someone looks at this public repository. See the risk section.

## Copyright and the public repository

This repository is public. GitHub Actions logs are public. GitHub Pages serves every file on `main`.

Listen audio and titles are already public by design. Transcripts, the inbox, and the name list are not committed. The scrub is what keeps a private name out of the audio. It is not a guarantee. Listen to a held episode before you clear it, and listen to a new episode once in a while.

Read-aloud audio is a recording of someone else's article. Free to read on the web is not the same as free to copy into a podcast and a public git history. The pieces stay copyrighted by their authors and publishers. `itunes:block` and an obscure path keep the feed out of Apple's directory. They are not a license. Anyone who can see this repository can find the files, including after a path secret is rotated, because git history keeps the old tree. Host this only if you accept that risk, including a takedown. Do not label private mail as `Read aloud`. A forwarded message is spoken and pushed as a public mp3.

The nightly summary email is the place for subjects and hold reasons. It goes only to `GMAIL_ADDRESS`.

## Perplexity cost

Listen requests use the Sonar model through Perplexity's Agent API (`perplexity/sonar` at `POST /v1/agent`), with web search on the research steps. Sonar chat completions stopped being the supported surface on 27 September 2026. Synchronous calls still run and are reformulated as Agent API calls. This project calls the Agent API directly.

Rates checked against Perplexity's docs on 5 December 2026:

- `perplexity/sonar`: $0.25 per million input tokens, $2.50 per million output tokens
- web search: $0.0025 per search

A 30 minute episode is about 11 calls (an outline, each section, and a separate quote check). A 60 minute episode is about 13. At those rates a 30 minute episode is usually about 15 to 40 cents, and a 60 minute episode about 25 to 60 cents. A call cap refuses a runaway loop. Read-aloud does not call Perplexity. The figure moves if Perplexity changes prices. The API console is the bill that matters.

## Dry run and tests

Count the queues and change nothing (no audio, no labels, no email, no commit):

```bash
python3 tools/nightly.py --dry-run
```

In Actions, run the workflow by hand and set `dry_run` to true.

Tests, with no secrets and no network:

```bash
python3 -m unittest discover -s tests -v
```

The same tests run on every push.

## Local tools

`tools/publish.sh` still turns `inbox/*.txt` into a Listen episode on a machine that already has Kokoro. `tools/setup_tts.sh` installs the voice. The Actions runner caches the Kokoro model. `tools/scrub.py` reads `PRIVATE_NAMES_JSON` or `tools/private_names.json`.

```bash
python3 build_feed.py https://tidepool-7.github.io/listen-feed/
```

That rebuilds `feed.xml` from `episodes/*.mp3`, `titles.json`, and `published.json`. `published.json` is only timestamps, so episode order stays stable. It has to be committed with the audio. Transcripts do not.

The workflow commits as `listen-feed bot` and pushes audio, `titles.json`, `feed.xml`, `published.json`, the small state files under `state/` (counts and URL hashes, no mail), and the read-aloud directory. It does not push transcripts or the name list.
