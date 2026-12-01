#!/usr/bin/env bash
# Build the isolated XTTS environment. coqui-tts 0.28 needs transformers 4.57.6 + huggingface-hub<1,
# which conflicts with the main image's diffusers (needs huggingface-hub>=1.32), so XTTS gets its own
# venv and runs as a subprocess (app/services/voice/xtts_worker.py).
# Usage: scripts/make_xtts_env.sh [target dir, default: $DATA_DIR/xtts-env or ./xtts-env]
set -euo pipefail
TARGET="${1:-${DATA_DIR:-.}/xtts-env}"
python3 -m venv "$TARGET"
"$TARGET/bin/pip" install --upgrade pip
# torch CPU wheel keeps the image small; swap the index-url for a CUDA build when a GPU is present.
# Pin 2.11.0: coqui-tts 0.28 hard-requires torchaudio, and torch 2.15.0 has no torchaudio build.
# Pin torchcodec 0.13.0 from the same CPU index: coqui-tts[codec] unpinned pulls 0.17.0, which is
# built for CUDA-13 torch 2.15 and fails to load (libtorchcodec_image.so) on a CPU-only 2.11 env.
"$TARGET/bin/pip" install "torch==2.11.0" "torchaudio==2.11.0" "torchcodec==0.13.0" --index-url https://download.pytorch.org/whl/cpu || "$TARGET/bin/pip" install "torch==2.11.0" "torchaudio==2.11.0" "torchcodec==0.13.0"
# torchcodec (audio IO on torch >= 2.9) is pinned above; six is imported by TTS punctuation.py
"$TARGET/bin/pip" install "transformers==4.57.6" "huggingface-hub<1" "coqui-tts>=0.28,<0.29" six
# Smoke-check the env at build time: an import failure here (e.g. torchcodec's image
# lib failing to load against missing/older system FFmpeg libs) must fail the build,
# not the first clone request.
if ! "$TARGET/bin/python" -c "import torch, torchaudio, torchcodec, TTS"; then
  echo "xtts-env import check failed - usually missing system FFmpeg libs (apt-get install ffmpeg)" >&2
  ldd "$TARGET"/lib/python*/site-packages/torchcodec/libtorchcodec_image.so 2>/dev/null | grep "not found" >&2 || true
  exit 1
fi
echo "XTTS env ready at $TARGET - set XTTS_ENV_PYTHON=$TARGET/bin/python (default: autodetected when under DATA_DIR)"
