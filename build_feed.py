"""Build feed.xml for the Listen podcast from episodes/*.mp3, with titles from titles.json.
Transcripts are deliberately NOT published (privacy); descriptions are a fixed line.
Usage: python3 build_feed.py BASE_URL   e.g. https://tidepool-7.github.io/listen-feed/"""
import sys, os, re, subprocess, email.utils, html, json
base = sys.argv[1].rstrip('/') + '/'
here = os.environ.get("LISTEN_FEED_DIR") or os.path.dirname(os.path.abspath(__file__))
ep_dir = os.path.join(here, 'episodes')
meta_path = os.path.join(here, 'published.json')   # slug -> first-published timestamp, keeps order stable
meta = json.load(open(meta_path)) if os.path.exists(meta_path) else {}
titles = json.load(open(os.path.join(here, 'titles.json')))
items = []
import time
for f in sorted(os.listdir(ep_dir)):
    if not f.endswith('.mp3'): continue
    slug = f[:-4]; p = os.path.join(ep_dir, f)
    title = titles.get(slug, slug.replace('-', ' ').capitalize())
    desc = 'A Listen episode for your run.'
    probe = subprocess.run(['ffprobe','-v','error','-show_entries','format=duration','-of','csv=p=0',p],capture_output=True,text=True).stdout.strip()
    try:
        dur = float(probe)
    except ValueError:
        sys.exit('feed build stopped: an episode file is not readable audio')
    if os.path.getsize(p) == 0 or dur <= 0:
        sys.exit('feed build stopped: an episode file is empty')
    if slug not in meta: meta[slug] = time.time() + len(meta)  # stable order for a batch
    items.append((meta[slug], slug, title, desc, os.path.getsize(p), int(dur)))
def _atomic_write(path, text):
    # Write beside the target, then swap in one step. A crash never leaves half a feed.
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        fh.write(text)
    os.replace(tmp, path)
_atomic_write(meta_path, json.dumps(meta, indent=1))
items.sort(reverse=True)
e = html.escape
out = ['<?xml version="1.0" encoding="UTF-8"?>',
 '<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" xmlns:content="http://purl.org/rss/1.0/modules/content/">',
 '<channel>', '<title>Listen</title>', f'<link>{base}</link>', '<language>en-ca</language>',
 '<description>Half-hour teaching episodes for morning runs.</description>',
 '<itunes:author>Listen</itunes:author>', '<itunes:explicit>false</itunes:explicit>',
 '<itunes:block>Yes</itunes:block>',
 f'<itunes:image href="{base}cover.jpg"/>', f'<image><url>{base}cover.jpg</url><title>Listen</title><link>{base}</link></image>',
 '<itunes:category text="Education"/>']
for ts, slug, title, desc, size, dur in items:
    url = base + 'episodes/' + slug + '.mp3'
    out += ['<item>', f'<title>{e(title)}</title>', f'<description>{e(desc)}</description>',
            f'<enclosure url="{url}" length="{size}" type="audio/mpeg"/>',
            f'<guid isPermaLink="false">listen-{slug}</guid>',
            f'<pubDate>{email.utils.formatdate(ts)}</pubDate>',
            f'<itunes:duration>{dur}</itunes:duration>', '</item>']
out += ['</channel>', '</rss>']
_atomic_write(os.path.join(here, 'feed.xml'), '\n'.join(out) + '\n')
print(len(items), 'episodes ->', base + 'feed.xml')
