"""Kokoro TTS plus a measured opening line. Paths are not logged."""
import os
import subprocess
import sys
import tempfile

from write_episode import minutes_from_seconds, opening_line


class AudioError(Exception):
    def __init__(self, public_message):
        super().__init__(public_message)
        self.public_message = public_message


def default_tts(src, dst):
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tts.py")
    try:
        subprocess.run(
            [sys.executable, "-I", script, src, dst],
            check=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError:
        raise AudioError("tts failed") from None


def default_probe(path):
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
            capture_output=True,
            text=True,
            check=True,
        )
        return float(result.stdout.strip())
    except (subprocess.CalledProcessError, ValueError, OSError):
        raise AudioError("could not measure audio") from None


def _concat(intro, body, dest):
    try:
        subprocess.run(
            [
                "ffmpeg", "-y", "-loglevel", "error",
                "-i", intro, "-i", body,
                "-filter_complex", "[0:a][1:a]concat=n=2:v=0:a=1[a]",
                "-map", "[a]", "-ac", "1", "-b:a", "64k", dest,
            ],
            check=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError:
        raise AudioError("audio build failed") from None


def synthesize_script(text, dest, tts=None):
    """TTS a finished script (already-written Listen emails, and read-aloud)."""
    tts = tts or default_tts
    os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "script.txt")
        with open(src, "w", encoding="utf-8") as fh:
            fh.write(text)
        tts(src, dest)


def synthesize_listen(body, dest, tts=None, probe=None, concat=None):
    """TTS the body, measure it, then speak the real length in the opening line.

    Returns the minute count that was spoken.
    """
    tts = tts or default_tts
    probe = probe or default_probe
    concat = concat or _concat
    os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        body_txt = os.path.join(tmp, "body.txt")
        body_mp3 = os.path.join(tmp, "body.mp3")
        open_txt = os.path.join(tmp, "open.txt")
        open_mp3 = os.path.join(tmp, "open.mp3")
        with open(body_txt, "w", encoding="utf-8") as fh:
            fh.write(body)
        tts(body_txt, body_mp3)
        seconds = probe(body_mp3) + 3  # the opening line is a short sentence
        minutes = minutes_from_seconds(seconds)
        with open(open_txt, "w", encoding="utf-8") as fh:
            fh.write(opening_line(minutes) + "\n")
        tts(open_txt, open_mp3)
        concat(open_mp3, body_mp3, dest)
    return minutes
