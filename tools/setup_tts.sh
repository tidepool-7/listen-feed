#!/bin/bash
# Install the free Kokoro voice if it's missing (fresh containers lose it).
# Model files are checked by SHA-256, so a half-downloaded or corrupted cache
# is replaced instead of failing every episode later.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
pip_install() {
  for wait in 5 15 30; do
    "$@" && return 0
    sleep "$wait"
  done
  "$@"
}
if [ -f "$ROOT/requirements.txt" ]; then
  python3 -c "import kokoro_onnx, soundfile" 2>/dev/null || pip_install pip install -q -r "$ROOT/requirements.txt"
else
  python3 -c "import kokoro_onnx, soundfile" 2>/dev/null || pip_install pip install -q kokoro-onnx soundfile
fi
if ! command -v ffmpeg >/dev/null || ! command -v ffprobe >/dev/null; then
  if [ "$(id -u)" -eq 0 ]; then SUDO=""; else SUDO="sudo"; fi
  pip_install $SUDO apt-get update -q
  pip_install $SUDO apt-get install -y -q ffmpeg
fi
KOKORO_DIR="${KOKORO_DIR:-$HOME/kokoro}"
mkdir -p "$KOKORO_DIR" && cd "$KOKORO_DIR"
B=https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0
fetch() {
  local name="$1" sum="$2"
  if [ -s "$name" ] && echo "$sum  $name" | sha256sum -c --status; then
    return 0
  fi
  rm -f "$name"
  curl -fsSL --retry 5 --retry-delay 5 --retry-all-errors -o "$name.part" "$B/$name"
  echo "$sum  $name.part" | sha256sum -c --status || { echo "voice download corrupt: $name"; rm -f "$name.part"; exit 1; }
  mv "$name.part" "$name"
}
fetch kokoro-v1.0.int8.onnx 6e742170d309016e5891a994e1ce1559c702a2ccd0075e67ef7157974f6406cb
fetch voices-v1.0.bin bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d
echo "tts ready"
