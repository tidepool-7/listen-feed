"""Speak a text file with Kokoro and write a 64k mono mp3.

  python3 tools/tts.py SRC.txt OUT.mp3 [VOICE]

KOKORO_DIR may be given with or without a trailing slash. (Without one, the
old string join looked for /home/runner/kokorokokoro-v1.0.int8.onnx, and every
Actions run failed with "tts failed".)

Nothing from the text is printed. On failure the last stderr line is
"tts-error: <ExceptionClass>" so the caller can log a class name only.
"""
import os
import re
import subprocess
import sys
import time

MODEL = "kokoro-v1.0.int8.onnx"
VOICES = "voices-v1.0.bin"
MAX_CHARS = 400


def kokoro_dir():
    return os.environ.get("KOKORO_DIR") or os.path.expanduser("~/kokoro")


def model_paths(base=None):
    base = base or kokoro_dir()
    return os.path.join(base, MODEL), os.path.join(base, VOICES)


def speakable(text):
    """A chunk Kokoro can say. Lines of only symbols make it raise."""
    return bool(re.search(r"[A-Za-z0-9]", text or ""))


def chunks_of(text):
    paras = [p.strip() for p in re.split(r"\n\s*\n|\n", text or "") if p.strip()]
    out = []
    for para in paras:
        sents = re.split(r"(?<=[.!?])\s+", para)
        cur = ""
        for sent in sents:
            # A very long sentence with no stop is cut at a space.
            while len(sent) > MAX_CHARS * 2:
                cut = sent.rfind(" ", 0, MAX_CHARS * 2)
                cut = cut if cut > 0 else MAX_CHARS * 2
                if cur:
                    out.append(cur)
                    cur = ""
                out.append(sent[:cut].strip())
                sent = sent[cut:].strip()
            if len(cur) + len(sent) > MAX_CHARS and cur:
                out.append(cur)
                cur = sent
            else:
                cur = (cur + " " + sent).strip()
        if cur:
            out.append(cur)
        out.append(None)  # paragraph pause
    return [c for c in out if c is None or speakable(c)]


def main(argv):
    import numpy as np
    import soundfile as sf
    from kokoro_onnx import Kokoro

    src, out = argv[1], argv[2]
    voice = argv[3] if len(argv) > 3 else "am_michael"
    model, voices = model_paths()
    kokoro = Kokoro(model, voices)
    with open(src, encoding="utf-8") as fh:
        text = fh.read()
    audio = []
    sr = 24000
    started = time.time()
    spoken = 0
    for chunk in chunks_of(text):
        if chunk is None:
            audio.append(np.zeros(int(sr * 0.6), dtype=np.float32))
            continue
        try:
            samples, sr = kokoro.create(chunk, voice=voice, speed=1.0, lang="en-us")
        except Exception:
            # One retry, then give up on the whole file. A silent gap would be worse.
            samples, sr = kokoro.create(chunk, voice=voice, speed=1.0, lang="en-us")
        audio.append(samples.astype(np.float32))
        spoken += 1
    if not spoken:
        raise ValueError("nothing speakable")
    wav = os.path.splitext(out)[0] + ".wav"
    try:
        sf.write(wav, np.concatenate(audio), sr)
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", wav, "-ac", "1", "-b:a", "64k", out],
            check=True,
            capture_output=True,
        )
    finally:
        if os.path.exists(wav):
            os.remove(wav)
    print("tts", round(time.time() - started), "s")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"tts-error: {type(exc).__name__}\n")
        sys.exit(3)
