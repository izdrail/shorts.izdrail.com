"""Typed options from the Studio form. Existing chat clients can omit them."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from app.services.chat.voices import gender_of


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
