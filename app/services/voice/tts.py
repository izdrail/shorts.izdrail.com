"""Stage E: narration. Engines: piper (offline), gtts, and a bridge to the existing videos.izdrail.com TTSManager
(Kokoro, XTTS, gTTS, MMS) when VIDEOS_REPO_PATH points at a checkout with its dependencies installed.
Audio is cached by (engine, voice, language, speed, text)."""
from __future__ import annotations
import hashlib
import re
import logging
import subprocess
import sys
import wave
from abc import ABC, abstractmethod
from pathlib import Path

from app.config import Settings

log = logging.getLogger(__name__)
SUPPORTED_ENGINES = ["auto", "xtts", "coqui", "kokoro", "piper", "gtts", "videos_repo"]
REPO_ENGINES = ["kokoro", "xtts", "gtts", "mms"]  # reachable through the bridge


class TTSError(RuntimeError):
    pass


def run(cmd: list[str], timeout: int = 120, env: dict | None = None) -> subprocess.CompletedProcess:
    """Argument-list subprocess with timeout; never a shell."""
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False, env=env)


def audio_duration(path: Path) -> float:
    r = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)], 30)
    try:
        return float(r.stdout.strip())
    except ValueError as exc:
        raise TTSError(f"cannot read duration of {path}") from exc


class Engine(ABC):
    name = "base"

    @abstractmethod
    def synth(self, text: str, voice: str, language: str, speed: float, out_wav: Path) -> None: ...

    def available(self) -> bool:
        return True


class PiperEngine(Engine):
    name = "piper"

    def __init__(self, voices_dir: Path):
        self.voices_dir = voices_dir
        self._voices: dict = {}

    def _model(self, voice: str) -> Path:
        p = self.voices_dir / f"{voice}.onnx"
        if not p.exists():
            r = run([sys.executable, "-m", "piper.download_voices", "--download-dir", str(self.voices_dir), voice], 300)
            if r.returncode != 0 or not p.exists():
                raise TTSError(f"piper voice {voice} not available: {r.stderr[-200:]}")
        return p

    def available(self) -> bool:
        try:
            import piper  # noqa: F401
            return True
        except ImportError:
            return False

    def synth(self, text, voice, language, speed, out_wav):
        from piper import PiperVoice, SynthesisConfig
        if voice not in self._voices:
            self._voices[voice] = PiperVoice.load(str(self._model(voice)))
        cfg = SynthesisConfig(length_scale=1.0 / max(0.5, speed))
        with wave.open(str(out_wav), "wb") as w:
            self._voices[voice].synthesize_wav(text, w, syn_config=cfg)


class GTTSEngine(Engine):
    name = "gtts"

    def available(self) -> bool:
        try:
            import gtts  # noqa: F401
            return True
        except ImportError:
            return False

    def synth(self, text, voice, language, speed, out_wav):
        from gtts import gTTS
        mp3 = out_wav.with_suffix(".mp3")
        gTTS(text=text, lang=language).save(str(mp3))
        r = run(["ffmpeg", "-v", "error", "-y", "-i", str(mp3), "-ar", "24000", "-ac", "1", str(out_wav)], 60)
        mp3.unlink(missing_ok=True)
        if r.returncode != 0:
            raise TTSError(r.stderr[-200:])


KOKORO_LANGS = {"en": "a", "en-us": "a", "en-gb": "b", "zh": "z", "es": "e", "fr": "f", "hi": "h", "it": "i",
               "pt": "p", "ja": "j"}
# Friendly name -> Kokoro v1.0 voice id (the same mapping videos.izdrail.com uses, so voices carry over 1:1).
KOKORO_VOICES = {
    "american-woman": "af_heart", "american-woman-2": "af_bella", "american-woman-3": "af_nicole",
    "american-woman-4": "af_sarah", "american-woman-5": "af_sky",
    "american-man": "am_michael", "american-man-2": "am_adam", "american-man-3": "am_liam", "american-man-4": "am_puck",
    "british-woman": "bf_isabella", "british-man": "bm_george", "british-man-2": "bm_lewis",
    "spanish-woman": "es_karen", "french-woman": "ff_siwis", "italian-woman": "if_sara",
    "italian-man": "im_nicola", "portuguese-woman": "pf_dora", "portuguese-man": "pm_alex",
    "japanese-voice": "jf_choing", "japanese-man": "jm_kumo", "chinese-voice": "zf_xiaobei",
    "chinese-man": "zm_yunjian", "hindi-voice": "hf_alpha", "hindi-man": "hm_omega",
}


class KokoroEngine(Engine):
    """Kokoro-82M neural TTS - the natural-sounding engine videos.izdrail.com uses by default. Runs on CPU.
    Needs `pip install kokoro misaki[en]` and the espeak-ng system package (phonemizer)."""
    name = "kokoro"

    def __init__(self, default_voice: str = "af_heart"):
        self.default_voice = default_voice
        self._pipelines: dict = {}

    def available(self) -> bool:
        try:
            import kokoro  # noqa: F401
            return True
        except ImportError:
            return False

    def _pipeline(self, lang_code: str):
        if lang_code not in self._pipelines:
            from kokoro import KPipeline
            self._pipelines[lang_code] = KPipeline(lang_code=lang_code)
        return self._pipelines[lang_code]

    def synth(self, text, voice, language, speed, out_wav):
        import re
        import numpy as np
        code = KOKORO_LANGS.get(language, KOKORO_LANGS.get(language[:2], "a"))
        kk = KOKORO_VOICES.get(voice, voice if re.fullmatch(r"[a-z]{2}_[a-z]+", voice or "") else self.default_voice)
        chunks = [a for _, _, a in self._pipeline(code)(text, voice=kk, speed=speed) if a is not None and len(a) > 0]
        if not chunks:
            raise TTSError(f"kokoro produced no audio for: {text[:50]!r}")
        full = (np.concatenate(chunks) * 32767).astype(np.int16)
        with wave.open(str(out_wav), "wb") as w:  # stdlib writer: scipy is not a declared dependency
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(24000)
            w.writeframes(full.tobytes())


class VideosRepoEngine(Engine):
    """Bridge to the existing TTSManager (Kokoro/XTTS/gTTS/MMS, its language logic and audio cache)."""
    name = "videos_repo"

    def __init__(self, repo_path: str, sub_engine: str = "auto"):
        self.repo_path, self.sub_engine, self._mgr = repo_path, sub_engine, None

    def available(self) -> bool:
        return bool(self.repo_path) and Path(self.repo_path, "core", "tts", "manager.py").exists()

    def synth(self, text, voice, language, speed, out_wav):
        if not self.available():
            raise TTSError("VIDEOS_REPO_PATH not set or invalid")
        if self.repo_path not in sys.path:
            sys.path.insert(0, self.repo_path)
        try:
            from core.config import Config  # type: ignore
            from core.tts.manager import TTSManager  # type: ignore
        except Exception as exc:  # heavy deps (torch, pydub) may be missing
            raise TTSError(f"cannot import videos.izdrail.com TTSManager: {exc}") from exc
        if self._mgr is None:
            self._mgr = TTSManager(Config(), engine=self.sub_engine)
        src = self._mgr.generate_speech(text, voice, language=language, speed=speed)
        r = run(["ffmpeg", "-v", "error", "-y", "-i", str(src), "-ar", "24000", "-ac", "1", str(out_wav)], 60)
        if r.returncode != 0:
            raise TTSError(r.stderr[-200:])


class TTSService:
    def __init__(self, settings: Settings, engines: dict[str, Engine] | None = None):
        self.s = settings
        self.cache = settings.cache_dir / "tts"
        self.cache.mkdir(parents=True, exist_ok=True)
        from app.services.voice.clone import CoquiEngine, VoiceLibrary, XTTSEngine
        self.clones = VoiceLibrary(settings.root / "voice_samples")
        self.engines = engines or {
            "piper": PiperEngine(settings.cache_dir / "voices"),
            "gtts": GTTSEngine(),
            "kokoro": KokoroEngine(settings.kokoro_voice),
            "videos_repo": VideosRepoEngine(settings.videos_repo_path),
            "xtts": XTTSEngine(self.clones, env_python=getattr(settings, "xtts_env_python", "")),
            "coqui": CoquiEngine(self.clones, env_python=getattr(settings, "xtts_env_python", "")),
        }
        self.stats = {"hits": 0, "misses": 0}
        self.last_engine: tuple[str, str] = ("", "")

    def key(self, text: str, engine: str, voice: str, language: str, speed: float) -> str:
        extra = ""
        if engine == "xtts":  # a replaced sample must not hit the old cache
            try:
                extra = hashlib.sha256(self.clones.sample(voice).read_bytes()).hexdigest()[:12]
            except Exception:  # noqa: BLE001
                extra = ""
        return hashlib.sha256(f"{engine}|{voice}|{extra}|{language}|{speed:.3f}|{text}".encode()).hexdigest()[:32]

    def resolve(self, engine: str, voice: str) -> tuple[str, str]:
        """engine 'auto': cloned voice -> xtts; else Kokoro (neural, natural); else Coqui XTTS stock; else piper."""
        if engine != "auto":
            return engine, voice
        if voice in self.clones.names() and self.engines["xtts"].available():
            return "xtts", voice
        if self.engines["kokoro"].available():
            # a chosen Kokoro voice (af_, bm_, ...) is honoured; only a non-Kokoro id (Piper name, blank) gets the default
            return "kokoro", voice if re.fullmatch(r"[a-z]{2}_[a-z]+", voice or "") else self.s.kokoro_voice
        if self.engines["coqui"].available():
            return "coqui", self.s.coqui_speaker
        if self.engines["piper"].available():
            return "piper", voice if not " " in voice and voice.count("-") >= 2 else self.s.piper_voice
        return "gtts", "default"

    def forget(self, texts: list[str], *, engine: str, voice: str, language: str = "en", speed: float = 1.0) -> int:
        """Drop cached clips (a re-record must not be served the same file). Returns how many were removed."""
        engine, voice = self.resolve(engine, voice)
        gone = 0
        for text in texts:
            text = " ".join(text.split())
            if not text:
                continue
            p = self.cache / f"{self.key(text, engine, voice, language, speed)}.wav"
            if p.exists():
                p.unlink()
                gone += 1
        return gone

    def cached(self, text: str, *, engine: str, voice: str, language: str = "en", speed: float = 1.0) -> Path | None:
        """Find an already synthesized line without ever contacting the voice engine."""
        engine, voice = self.resolve(engine, voice)
        normalized = " ".join(text.split())
        out = self.cache / f"{self.key(normalized, engine, voice, language, speed)}.wav"
        return out if normalized and out.is_file() and out.stat().st_size > 1000 else None

    def speak(self, text: str, *, engine: str, voice: str, language: str = "en", speed: float = 1.0) -> Path:
        engine, voice = self.resolve(engine, voice)
        self.last_engine = (engine, voice)
        text = " ".join(text.split())
        if not text:
            raise TTSError("empty narration text")
        out = self.cache / f"{self.key(text, engine, voice, language, speed)}.wav"
        if out.exists() and out.stat().st_size > 1000:
            self.stats["hits"] += 1
            return out
        eng = self.engines.get(engine)
        if eng is None or not eng.available():
            raise TTSError(f"TTS engine '{engine}' is not available")
        tmp = out.with_suffix(".tmp.wav")
        try:
            eng.synth(text, voice, language, speed, tmp)
        except TTSError:
            raise
        except Exception as exc:  # honest 503 (engine error), never a bare 500
            raise TTSError(f"TTS engine '{engine}' failed: {exc}") from exc
        # trim leading/trailing silence so beat timings reflect speech, then the videos.izdrail.com
        # cleanup chain (high-pass rumble, gentle compression, 20 ms fade-in, peak-normalized 24 kHz mono)
        # so neural voices sound natural instead of metallic.
        r = run(["ffmpeg", "-v", "error", "-y", "-i", str(tmp), "-af",
                 "silenceremove=start_periods=1:start_threshold=-48dB,areverse,"
                 "silenceremove=start_periods=1:start_threshold=-48dB,areverse,"
                 "highpass=f=80,acompressor=threshold=-20dB:ratio=3:attack=5:release=50,"
                 "afade=t=in:st=0:d=0.02,loudnorm=I=-16:TP=-0.5,aresample=24000",
                 "-ac", "1", str(out)], 60)
        tmp.unlink(missing_ok=True)
        if r.returncode != 0 or not out.exists():
            raise TTSError(f"audio post-process failed: {r.stderr[-200:]}")
        self.stats["misses"] += 1
        return out

    def voices(self, engine: str) -> list[str]:
        if engine == "piper":
            from app.services.voice.piper_catalog import PIPER_VOICES
            local = sorted(p.stem for p in (self.s.cache_dir / "voices").glob("*.onnx"))
            return [*local, *[v for v in PIPER_VOICES if v not in local]]  # downloaded first, then the whole catalogue
        if engine == "kokoro":
            return [*KOKORO_VOICES, "af_heart", "af_bella", "af_nicole", "af_sarah", "af_sky",
                    "am_michael", "am_adam", "am_liam", "am_puck", "bf_isabella", "bm_george", "bm_lewis"]
        if engine == "xtts":
            return self.clones.names()
        if engine == "coqui":
            return [self.s.coqui_speaker, "Ana Florence", "Daisy Studios", "Andrew Chipper", "Craig Gutsy"]
        if engine == "auto":
            # "auto" renders with Kokoro when it is installed, so its voices must be pickable here; listing only the clones
            # and one Coqui speaker left the default engine with a single stock voice, i.e. always the same sound.
            neural = self.voices("kokoro") if self.engines["kokoro"].available() else [self.s.coqui_speaker]
            return [*self.clones.names(), *dict.fromkeys(neural)]
        if engine == "videos_repo":
            return REPO_ENGINES
        return ["default"]

    def _silence(self, seconds: float) -> Path:
        sil = self.cache / f"sil_{int(round(seconds * 1000))}.wav"
        if not sil.exists():
            r = run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono", "-t", f"{seconds}", str(sil)], 30)
            if r.returncode != 0:
                raise TTSError(r.stderr[-200:])
        return sil

    def assemble(self, clips: list[Path], gap_s: float, out_wav: Path, lead_s: float = 0.0) -> list[tuple[float, float]]:
        """Concatenate clips with silence gaps. Returns (start, end) of speech for each clip.
        lead_s of silence goes first so the voice never starts on the very first sample of the video (the opening was clipped)."""
        spans, t = [], max(0.0, lead_s)
        lists = []
        for i, c in enumerate(clips):
            d = audio_duration(c)
            spans.append((round(t, 3), round(t + d, 3)))
            t += d + (gap_s if i < len(clips) - 1 else 0.0)
        # build via ffmpeg concat filter with adelay-free approach: silence clips between
        sil = self.cache / f"sil_{int(gap_s * 1000)}.wav"
        if not sil.exists():
            r = run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"anullsrc=r=24000:cl=mono",
                     "-t", f"{gap_s}", str(sil)], 30)
            if r.returncode != 0:
                raise TTSError(r.stderr[-200:])
        listing = out_wav.with_suffix(".txt")
        lines = []
        if lead_s > 0:
            lines.append(f"file '{self._silence(lead_s).resolve()}'")
        for i, c in enumerate(clips):
            lines.append(f"file '{c.resolve()}'")
            if i < len(clips) - 1:
                lines.append(f"file '{sil.resolve()}'")
        listing.write_text("\n".join(lines) + "\n")
        r = run(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(listing), "-ar", "24000",
                 "-ac", "1", str(out_wav)], 120)
        listing.unlink(missing_ok=True)
        if r.returncode != 0:
            raise TTSError(f"concat failed: {r.stderr[-200:]}")
        return spans
