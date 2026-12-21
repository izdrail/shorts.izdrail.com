"""Available scene voices and the exact cached clip used by a saved override."""
from __future__ import annotations

from hashlib import sha256

from app.schemas.models import SceneNarrationVoice
from app.services.chat.create_options import studio_voices
from app.services.voice.clone import XTTS_LANGS
from app.services.voice.tts import TTSError

LABELS = {"piper": "Piper", "kokoro": "Kokoro", "coqui": "Coqui XTTS v2 (built-in)", "xtts": "Coqui XTTS v2 (cloned voices)"}
COQUI_WOMEN = {"Ana Florence", "Daisy Studios", "Claribel Dervla"}


def voice_catalog(tts, language: str) -> list[dict]:
    """Administrative Shorts only. Do not expose sample paths or notes."""
    rows: dict[str, list] = {name: [] for name in LABELS}
    for engine, voice, locale in studio_voices(tts).values():
        if locale.split("_")[0] == language.split("-")[0]:
            rows[engine].append({"id": voice, "locale": locale.replace("_", "-")})
    if language in XTTS_LANGS:
        if tts.engines.get("coqui") and tts.engines["coqui"].available():
            rows["coqui"] += [{"id": voice, "locale": ""} for voice in dict.fromkeys(tts.voices("coqui")) if voice in COQUI_WOMEN]
        if tts.engines.get("xtts") and tts.engines["xtts"].available():
            rows["xtts"] += [{"id": voice["name"], "locale": ""} for voice in tts.clones.list() if voice.get("consent_confirmed") is True]
    return [{"id": engine, "label": LABELS[engine], "voices": sorted(voices, key=lambda row: row["id"].lower())}
            for engine, voices in rows.items() if voices]


def require_voice(tts, engine: str, voice: str, language: str) -> None:
    catalog = voice_catalog(tts, language)
    if not any(row["id"] == engine and any(v["id"] == voice for v in row["voices"]) for row in catalog):
        raise TTSError("This voice is not available for the project's language. Pick another model/voice or use the project voice.")
    if engine == "xtts":
        tts.clones.sample(voice)  # recheck the actual sample, never accept a path from the browser


def voice_id(scene):
    profile = scene.narration_voice
    return (profile.engine, profile.voice) if profile else None


def speech_args(req, selection=None) -> dict:
    engine, voice = selection or (req.tts_engine, req.voice)
    return {"engine": engine, "voice": voice, "language": req.language, "speed": req.voice_speed}


def _text_digest(text: str) -> str:
    return sha256(" ".join(text.split()).encode()).hexdigest()


def saved_take(tts, scene, req):
    take = scene.narration_voice
    if (not take or take.language != req.language or take.speed != req.voice_speed
            or take.text_digest != _text_digest(scene.narration)):
        return None
    path = tts.cache / f"{take.clip_id}.wav"
    return path if path.is_file() and path.stat().st_size > 1000 else None


def record_take(scene, req, selection, path) -> None:
    scene.narration_voice = (SceneNarrationVoice(**speech_args(req, selection), clip_id=path.stem,
                                                  text_digest=_text_digest(scene.narration)) if selection else None)
