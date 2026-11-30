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
from app.services.jsonio import write_text_atomic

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
            write_text_atomic(d / "meta.json", json.dumps(meta, indent=2))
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


_MODEL = {}


def load_xtts(model: str):
    """One shared Coqui XTTS v2 model, moved to the GPU when torch sees one."""
    if model not in _MODEL:
        from TTS.api import TTS  # type: ignore
        from app.services.gpu import device
        t = TTS(model)
        dev = device()
        if dev in ("cuda", "mps"):
            t = t.to(dev)
        _MODEL[model] = t
    return _MODEL[model]


XTTS_LANGS = {"en", "es", "fr", "de", "it", "pt", "pl", "tr", "ru", "nl", "cs", "ar", "zh-cn", "ja", "hu", "ko", "hi"}


_WORKER = Path(__file__).with_name("xtts_worker.py")


class _CoquiBase(Engine):
    """Coqui XTTS, in-process when the local stack is compatible, else as a subprocess in the isolated env
    (settings.xtts_env_python / <data>/xtts-env): coqui-tts 0.28 pins transformers 4.57.6 + hub<1, which the
    main image cannot carry because diffusers needs hub>=1.32. The isolated env wins whenever it exists."""

    def __init__(self, voices: VoiceLibrary, model: str = "tts_models/multilingual/multi-dataset/xtts_v2",
                 speaker: str = "Claribel Dervla", env_python: str = ""):
        self.voices, self.model, self.speaker = voices, model, speaker
        import os
        self.env_python = env_python or os.environ.get("XTTS_ENV_PYTHON", "") \
            or str(voices.root.parent / "xtts-env" / "bin" / "python")

    def _isolated(self) -> str:
        return self.env_python if self.env_python and Path(self.env_python).exists() else ""

    def available(self) -> bool:
        if self._isolated():
            return True
        try:
            import TTS  # noqa: F401
            return True
        except ImportError:
            return False

    def _check(self, language: str) -> None:
        if language not in XTTS_LANGS:
            raise TTSError(f"XTTS does not support language '{language}' (supported: {sorted(XTTS_LANGS)})")

    def _synth(self, text: str, language: str, speed: float, out_wav: Path,
               speaker_wav: str = "", speaker: str = "") -> None:
        env_py = self._isolated()
        if env_py:
            import os
            import subprocess
            cmd = [env_py, str(_WORKER), "--model", self.model, "--text", text, "--language", language,
                   "--speed", str(speed), "--out", str(out_wav)]
            if speaker_wav:
                cmd += ["--speaker-wav", speaker_wav]
            if speaker:
                cmd += ["--speaker", speaker]
            env = {**os.environ, "COQUI_TOS_AGREED": "1"}
            try:
                r = run(cmd, 900, env=env)  # CPU cloning is slow (tens of seconds for seconds of audio)
            except subprocess.TimeoutExpired as exc:
                raise TTSError("isolated XTTS timed out after 900s") from exc
            if r.returncode != 0 or not out_wav.exists():
                raise TTSError(f"isolated XTTS failed: {(r.stderr or r.stdout)[-300:]}")
            return
        tts = load_xtts(self.model)
        kw = {"speaker_wav": speaker_wav} if speaker_wav else {"speaker": speaker}
        tts.tts_to_file(text=text, language=language, file_path=str(out_wav), speed=speed, **kw)


class XTTSEngine(_CoquiBase):
    """Coqui XTTS v2 voice cloning from a reference sample. The voice argument is a cloned-voice name.
    Runs in the isolated env when present (see _CoquiBase); otherwise in-process (`pip install coqui-tts torch`,
    Coqui CPML licence accepted on first model download)."""
    name = "xtts"

    def synth(self, text, voice, language, speed, out_wav):
        self._check(language)
        sample = self.voices.sample(voice)
        self._synth(text, language, speed, out_wav, speaker_wav=str(sample))


class CoquiEngine(_CoquiBase):
    """Coqui XTTS v2 with one of its built-in speakers (no cloning). The voice argument is a speaker name."""
    name = "coqui"

    def synth(self, text, voice, language, speed, out_wav):
        self._check(language)
        spk = voice if voice and " " in voice else self.speaker  # built-in names look like "Claribel Dervla"
        self._synth(text, language, speed, out_wav, speaker=spk)
