#!/bin/bash
# Turn inbox/*.txt into published episodes: scrub, voice, add to feed, push.
# Privacy: only audio + titles go public. Transcripts never get committed.
set -e
cd "$(dirname "$0")/.."
BASE=https://tidepool-7.github.io/listen-feed/
for f in inbox/*.txt; do
  [ -e "$f" ] || { echo "inbox empty"; exit 0; }
  title=$(head -1 "$f" | sed 's/^Listen\. *//; s/[.?!]*$//')
  slug=$(echo "$title" | tr 'A-Z' 'a-z' | sed 's/[^a-z0-9]\+/-/g; s/^-//; s/-$//' | cut -c1-70 | sed 's/-$//')
  if [ -e "episodes/$slug.mp3" ]; then echo "skip (exists): $slug"; rm "$f"; continue; fi
  # scrub exits 3 when it sees possible initials or a hold word: park it for a human look
  # work in inbox/work (gitignored) so nothing sits untracked in the repo while it records
  W=inbox/work; mkdir -p "$W"
  rc=0; python3 tools/scrub.py "$f" "$W/$slug.txt" || rc=$?
  if [ $rc -ne 0 ]; then
    rm -f "$W/$slug.txt"; mkdir -p inbox/held; mv "$f" inbox/held/
    if [ -n "$GITHUB_ACTIONS" ]; then echo "held: 1"; else echo "held: $title"; fi
    continue
  fi
  python3 -I tools/tts.py "$W/$slug.txt" "$W/$slug.mp3" </dev/null
  # only the audio is published; the transcript stays private (kept in transcripts/, gitignored)
  mkdir -p transcripts; mv "$W/$slug.txt" transcripts/; mv "$W/$slug.mp3" episodes/
  python3 -c 'import json,sys; p="titles.json"; d=json.load(open(p)); import re; d[sys.argv[1]]=re.sub(r"^Listen\.\s*","",open(sys.argv[2]).readline()).strip().rstrip("."); json.dump(d,open(p,"w"),indent=1,ensure_ascii=False)' "$slug" "transcripts/$slug.txt"
  python3 build_feed.py "$BASE"
  git add "episodes/$slug.mp3" titles.json feed.xml published.json
  git commit -q -m "Add episode: $title"
  for i in 1 2 3 4; do git -c push.negotiate=true push -q origin main 2>/dev/null && break || sleep $((2**i)); done
  rm "$f"
  if [ -n "$GITHUB_ACTIONS" ]; then echo "published: 1"; else echo "published: $title"; fi
done
