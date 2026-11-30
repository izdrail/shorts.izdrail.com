#!/usr/bin/env bash
# Build the isolated XTTS environment. coqui-tts 0.28 needs transformers 4.57.6 + huggingface-hub<1,
# which conflicts with the main image's diffusers (needs huggingface-hub>=1.32), so XTTS gets its own
# venv and runs as a subprocess (app/services/voice/xtts_worker.py).
# Usage: scripts/make_xtts_env.sh [target dir, default: $DATA_DIR/xtts-env or ./xtts-env]
set -euo pipefail
TARGET="${1:-${DATA_DIR:-.}/xtts-env}"
python3 -m venv "$TARGET"
"$TARGET/bin/pip" install --upgrade pip
# torch CPU wheel keeps the image small; swap the index-url for a CUDA build when a GPU is present
"$TARGET/bin/pip" install torch --index-url https://download.pytorch.org/whl/cpu || "$TARGET/bin/pip" install torch
"$TARGET/bin/pip" install "transformers==4.57.6" "huggingface-hub<1" "coqui-tts>=0.28,<0.29"
echo "XTTS env ready at $TARGET - set XTTS_ENV_PYTHON=$TARGET/bin/python (default: autodetected when under DATA_DIR)"
