"""Voice library for cloned voices (the XTTS reference-sample model used by videos.izdrail.com).

Layout is compatible with videos.izdrail.com: DATA_DIR/voice_samples/<name>/sample.wav (+ extra *.wav). A clone is only
created from audio the user states they have the right to use (consent flag is mandatory and recorded in meta.json).
Nothing here trains or uploads anything: the sample stays local and is used as the XTTS speaker reference."""
from __future__ import annotations
import json
import re
import time
from pathlib import Path

from app.services.voice.tts import Engine, TTSError, audio_duration, run

MIN_S, MAX_S = 5.0, 90.0
EXTS = {".wav", ".mp3", ".m4a", ".ogg", ".flac", ".webm"}
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,39}$")


class VoiceLibrary:
    def __init__(self, root: Path):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)

    def _dir(self, name: str) -> Path:
        if not NAME_RE.match(name):
            raise ValueError("voice name must be 2-40 chars: a-z, 0-9, _ or -")
        return self.root / name

    @staticmethod
    def slug(name: str) -> str:
        return re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-_")[:40]

    def add(self, name: str, data: bytes, suffix: str, *, consent: bool, note: str = "", language: str = "en") -> dict:
        if not consent:
            raise ValueError("confirm you have the right to clone this voice (your own, or with the speaker's permission)")
        name = self.slug(name)
        d = self._dir(name)
        if d.exists():
            raise ValueError(f"voice '{name}' already exists")
        if suffix.lower() not in EXTS:
            raise ValueError("unsupported audio type")
        tmp = self.root / f".{name}.upload{suffix.lower()}"
        tmp.write_bytes(data)
        try:
            d.mkdir(parents=True)
            out = d / "sample.wav"
            r = run(["ffmpeg", "-v", "error", "-y", "-i", str(tmp), "-vn", "-ar", "22050", "-ac", "1",
                     "-af", "highpass=f=60,loudnorm=I=-20:TP=-2", str(out)], 120)
            if r.returncode != 0 or not out.exists():
                raise ValueError("could not decode that audio file")
            dur = audio_duration(out)
            if dur < MIN_S:
                raise ValueError(f"sample is {dur:.1f}s; use at least {MIN_S:.0f}s of clean speech (10-30s is ideal)")
            if dur > MAX_S:
                run(["ffmpeg", "-v", "error", "-y", "-i", str(out), "-t", str(MAX_S), str(d / "t.wav")], 60)
                (d / "t.wav").replace(out)
                dur = MAX_S
            meta = {"name": name, "duration_s": round(dur, 2), "consent_confirmed": True, "note": note[:300],
                    "language": language, "created": time.time(), "engine": "xtts"}
            (d / "meta.json").write_text(json.dumps(meta, indent=2))
            return meta
        except Exception:
            for f in d.glob("*"):
                f.unlink(missing_ok=True)
            d.rmdir() if d.exists() else None
            raise
        finally:
            tmp.unlink(missing_ok=True)

    def list(self) -> list[dict]:
        out = []
        for d in sorted(p for p in self.root.iterdir() if p.is_dir() and (p / "sample.wav").exists()):
            try:
                m = json.loads((d / "meta.json").read_text())
            except (OSError, ValueError):
                m = {"name": d.name, "consent_confirmed": False, "note": "imported without consent record"}
            out.append(m)
        return out

    def names(self) -> list[str]:
        return [m["name"] for m in self.list()]

    def sample(self, name: str) -> Path:
        p = self._dir(name) / "sample.wav"
        if not p.exists():
            raise TTSError(f"cloned voice '{name}' not found")
        return p

    def delete(self, name: str) -> None:
        d = self._dir(name)
        if not d.exists():
            raise KeyError(name)
        for f in d.glob("*"):
            f.unlink()
        d.rmdir()


class XTTSEngine(Engine):
    """Coqui XTTS v2 voice cloning. Needs `pip install TTS torch` (heavy, optional) and accepts the
    Coqui CPML terms on first model download. The voice argument is a cloned-voice name."""
    name = "xtts"
    LANGS = {"en", "es", "fr", "de", "it", "pt", "pl", "tr", "ru", "nl", "cs", "ar", "zh-cn", "ja", "hu", "ko", "hi"}

    def __init__(self, voices: VoiceLibrary, model: str = "tts_models/multilingual/multi-dataset/xtts_v2"):
        self.voices, self.model, self._tts = voices, model, None

    def available(self) -> bool:
        try:
            import TTS  # noqa: F401
            return True
        except ImportError:
            return False

    def synth(self, text, voice, language, speed, out_wav):
        if language not in self.LANGS:
            raise TTSError(f"XTTS does not support language '{language}' (supported: {sorted(self.LANGS)})")
        sample = self.voices.sample(voice)
        if self._tts is None:
            from TTS.api import TTS  # type: ignore
            self._tts = TTS(self.model)
        self._tts.tts_to_file(text=text, speaker_wav=str(sample), language=language, file_path=str(out_wav), speed=speed)
