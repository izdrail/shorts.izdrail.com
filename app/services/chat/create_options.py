"""Typed options from the Studio form. Existing chat clients can omit them."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from app.services.chat.voices import VoicePick, detect_language, gender_of


class CreateOptions(BaseModel):
    source: Literal["chat", "article", "url"] = "chat"
    finish: Literal["video", "storyboard"] = "video"
    tone: Literal["", "friendly", "punchy", "funny", "informative", "dramatic"] = ""
    duration_s: int | None = Field(None, ge=10, le=90)
    voice: str = Field("", max_length=80)
    captions: bool | None = None
    video_style: str = Field("", max_length=80)
    image_style: str = Field("", max_length=32)


def studio_voices(tts) -> dict[str, tuple[str, str, str]]:
    """Expose available built-in women's voices, with language from the installed engine's catalog."""
    from app.services.chat.voices import KOKORO_LOC

    rows = {}
    for engine in ("piper", "kokoro"):
        if engine not in tts.engines or not tts.engines[engine].available():
            continue
        for voice in tts.voices(engine):
            if gender_of(voice) != "female":
                continue
            locale = voice.split("-")[0] if engine == "piper" else KOKORO_LOC.get(voice[0], "en_US")
            rows[f"{engine}:{voice}"] = (engine, voice, locale)
    return rows


def transcript_voice(tts, text: str, language: str | None, selected: str) -> VoicePick:
    """Use speech recognition's language rather than guessing from a short transcript.

    Explicit selection is still respected, but auto never changes to a different
    language or an unverified voice just because a matching one is missing.
    """
    voices = studio_voices(tts)
    if selected:
        voice = voices.get(selected)
        if voice is None:
            raise ValueError("That voice is no longer available. Refresh to see the available voices.")
        engine, name, locale = voice
        return VoicePick(engine, name, locale.split("_")[0], f"{name} (selected voice)")
    lang = language or detect_language(text)
    configured = f"piper:{getattr(getattr(tts, 's', None), 'piper_voice', '')}"
    fits = [(key, voice) for key, voice in voices.items() if voice[2].split("_")[0] == lang]
    if not fits:
        raise ValueError(f"No matching woman's narration voice is available for '{lang}'. Choose a voice from the Voice & Language menu.")
    _, (engine, name, _) = min(fits, key=lambda row: (row[0] != configured, row[1][0] != "kokoro", row[0]))
    return VoicePick(engine, name, lang, f"{name} (matches the transcript language)")
