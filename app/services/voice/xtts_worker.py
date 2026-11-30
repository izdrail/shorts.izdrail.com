#!/usr/bin/env python3
"""Isolated XTTS worker. Runs under a SEPARATE interpreter (settings.xtts_env_python) whose
site-packages hold coqui-tts + transformers 4.57.6 + huggingface-hub<1 - versions the main image
cannot carry because diffusers (sd-turbo) needs huggingface-hub>=1.32. Keep this file free of app
imports: only stdlib + the isolated env's packages."""
from __future__ import annotations

import argparse
import sys


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="tts_models/multilingual/multi-dataset/xtts_v2")
    ap.add_argument("--text", required=True)
    ap.add_argument("--speaker-wav", default="")
    ap.add_argument("--speaker", default="")
    ap.add_argument("--language", default="en")
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    from TTS.api import TTS  # noqa:  this import must come from the isolated env
    tts = TTS(a.model)
    try:
        import torch
        if torch.cuda.is_available():
            tts = tts.to("cuda")
    except Exception:
        pass  # CPU is fine

    kw = {}
    if a.speaker_wav:
        kw["speaker_wav"] = a.speaker_wav
    if a.speaker:
        kw["speaker"] = a.speaker
    tts.tts_to_file(text=a.text, language=a.language, file_path=a.out, speed=a.speed, **kw)
    return 0


if __name__ == "__main__":
    sys.exit(main())
