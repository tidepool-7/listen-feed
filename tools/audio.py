"""Kokoro TTS plus a measured opening line. Paths are not logged."""
import os
import subprocess
import sys
import tempfile
import time

from write_episode import minutes_from_seconds, opening_line


# A 60 minute episode takes Kokoro well under an hour on an Actions runner.
# A hung voice process is killed here instead of eating the whole job.
TTS_TIMEOUT_SECONDS = int(os.environ.get("TTS_TIMEOUT_SECONDS") or 75 * 60)
TTS_ATTEMPTS = 2


class AudioError(Exception):
    def __init__(self, public_message):
        super().__init__(public_message)
        self.public_message = public_message


def _error_class(stderr):
    """Only an exception class name from tts.py. Never text or paths."""
    for line in reversed((stderr or "").splitlines()):
        if line.startswith("tts-error: "):
            name = line.split(": ", 1)[1].strip()
            if name.replace("_", "").isalnum() and len(name) <= 60:
                return name
    return "unknown"


def default_tts(src, dst, readaloud=False):
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tts.py")
    command = [sys.executable, "-I", script, src, dst]
    if readaloud:
        command.append("--readaloud")
    reason = "unknown"
    for attempt in range(TTS_ATTEMPTS):
        try:
            subprocess.run(
                command,
                check=True,
                capture_output=True,
                text=True,
                timeout=TTS_TIMEOUT_SECONDS,
            )
            return
        except subprocess.TimeoutExpired:
            reason = "timeout"
            break  # a second try would not fit in the night either
        except subprocess.CalledProcessError as exc:
            reason = _error_class(exc.stderr)
            if reason in ("NoSuchFile", "FileNotFoundError", "ModuleNotFoundError", "ImportError"):
                break  # the voice is not installed; retrying cannot help
            time.sleep(5 * (attempt + 1))
    raise AudioError(f"tts failed: {reason}")


def readaloud_tts(src, dst):
    """The read-aloud voice: longer pauses, even loudness, light clarity EQ."""
    default_tts(src, dst, readaloud=True)


def preflight(tts=None):
    """Speak one short sentence before any mail is touched. Raises AudioError."""
    tts = tts or default_tts
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "check.txt")
        dst = os.path.join(tmp, "check.mp3")
        with open(src, "w", encoding="utf-8") as fh:
            fh.write("Voice check.\n")
        tts(src, dst)
        if not os.path.exists(dst) or os.path.getsize(dst) < 1000:
            raise AudioError("tts failed: empty audio")


def _publish(tmp_path, dest):
    """Move a finished file into place in one step. A crash never leaves half an mp3."""
    if not os.path.exists(tmp_path) or os.path.getsize(tmp_path) == 0:
        raise AudioError("audio build failed: empty file")
    os.replace(tmp_path, dest)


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
            timeout=15 * 60,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise AudioError("audio build failed") from None


def synthesize_script(text, dest, tts=None):
    """TTS a finished script (already-written Listen emails, and read-aloud)."""
    tts = tts or default_tts
    os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "script.txt")
        out = os.path.join(tmp, "script.mp3")
        with open(src, "w", encoding="utf-8") as fh:
            fh.write(text)
        tts(src, out)
        _publish(out, dest)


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
        final = os.path.join(tmp, "episode.mp3")
        concat(open_mp3, body_mp3, final)
        _publish(final, dest)
    return minutes
