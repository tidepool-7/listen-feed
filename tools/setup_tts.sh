#!/bin/bash
# Install the free Kokoro voice if it's missing (fresh containers lose it).
set -e
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [ -f "$ROOT/requirements.txt" ]; then
  python3 -c "import kokoro_onnx, soundfile" 2>/dev/null || pip install -q -r "$ROOT/requirements.txt"
else
  python3 -c "import kokoro_onnx, soundfile" 2>/dev/null || pip install -q kokoro-onnx soundfile
fi
if ! command -v ffmpeg >/dev/null; then
  if [ "$(id -u)" -eq 0 ]; then
    apt-get update -q && apt-get install -y -q ffmpeg
  else
    sudo apt-get update -q && sudo apt-get install -y -q ffmpeg
  fi
fi
KOKORO_DIR="${KOKORO_DIR:-$HOME/kokoro}"
mkdir -p "$KOKORO_DIR" && cd "$KOKORO_DIR"
B=https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0
[ -s kokoro-v1.0.int8.onnx ] || curl -sSLO $B/kokoro-v1.0.int8.onnx
[ -s voices-v1.0.bin ] || curl -sSLO $B/voices-v1.0.bin
echo "tts ready"
