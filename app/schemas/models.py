"""Validated data models: requests, scripts, scenes, assets, render settings, style profile."""
from __future__ import annotations
from enum import Enum
from typing import Any, Literal
from pydantic import BaseModel, Field, field_validator, model_serializer, model_validator


class LayoutType(str, Enum):
    title = "title"
    photo_headline = "photo_headline"
    stat = "stat"
    outro = "outro"


class VisualSource(str, Enum):
    auto = "auto"
    local = "local"
    stock = "stock"
    ai = "ai"
    offline = "offline"


class GenerationRequest(BaseModel):
    topic: str = ""
    script_text: str = ""
    auto_hook: bool = True  # prepend an English catalog intro to an approved script
    source_url: str = ""
    source_text: str = ""  # supplied article text takes precedence over an article fetch
    source_name: str = ""  # publisher name for source attribution
    published_at: str = ""  # publication date for source timing checks
    duration_s: float = Field(30.0, ge=10, le=90)
    language: str = "en"
    voice: str = "en_GB-alba-medium"
    tts_engine: str = "auto"  # auto | xtts | coqui | piper | gtts | videos_repo
    visual_source: VisualSource = VisualSource.auto
    scene_visual_mode: Literal["images", "ltx_video"] = "images"
    music: bool = True
    sfx: bool = True
    captions: bool = False
    style_profile: str = "reference-style"
    series_title: str = "Weekly Brief"
    offline: bool = False
    music_track: str = ""  # id of a track in the music library; empty = generated ambient bed
    music_volume: float = Field(0.6, ge=0.0, le=1.0)  # music bed loudness in the render
    voice_speed: float = Field(1.0, ge=0.5, le=2.0)  # narration pace: 1.0 = normal, 0.8 = slower, 1.2 = faster
    theme_preset: str = ""  # royal | midnight | forest | mono | "" (style profile colours)
    palette: dict[str, str] = {}  # per-key hex overrides of the video palette
    image_style: str = ""  # per-project image style (photorealistic, cinematic, illustration, cartoon, photo, custom); "" = Settings default
    image_model: str = ""  # per-project offline image model (sdxs-512-0.9, sd-turbo); "" = Settings default (image_offline_model)
    brief: dict = {}  # structured spec from an instruction ("Make a 45-second ... Tone: ..."), see app/services/chat/instruction.py
    script_tone: str = ""  # optional tone for generated copy; never rewrites supplied narration
    script_language: str = ""  # explicit language for generated copy (empty = same as the input)
    style_note: str = ""  # chat direction appended to every image prompt ("cinematic, dramatic lighting")

    @field_validator("palette")
    @classmethod
    def palette_ok(cls, v: dict[str, str]) -> dict[str, str]:
        from app.services.theme import VIDEO_KEYS, clean_palette
        return clean_palette(v, VIDEO_KEYS)

    @field_validator("theme_preset")
    @classmethod
    def preset_ok(cls, v: str) -> str:
        from app.services.theme import PRESETS
        if v and v not in PRESETS:
            raise ValueError("unknown theme preset")
        return v

    @model_validator(mode="after")
    def need_input(self) -> "GenerationRequest":
        if not (self.topic.strip() or self.script_text.strip() or self.source_url.strip()):
            raise ValueError("Provide a topic, a script, or a source URL")
        return self


class Beat(BaseModel):
    text: str
    visual: str = ""


class Script(BaseModel):
    title: str
    hook: str
    sections: list[Beat]
    cta: str = ""
    description: str = ""
    hashtags: list[str] = []
    approved: bool = False  # explicit user script, never rewritten
    review_notes: list[str] = []

    @property
    def narration(self) -> list[str]:
        out = [self.hook] + [b.text for b in self.sections]
        if self.cta:
            out.append(self.cta)
        return [t.strip() for t in out if t.strip()]

    @field_validator("title")
    @classmethod
    def title_len(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("title is empty")
        return v.strip()[:100]


class WordTiming(BaseModel):
    word: str
    start: float
    end: float


class MediaChoice(BaseModel):
    asset_id: str = ""
    path: str = ""
    source: str = ""
    source_url: str = ""
    title: str = ""
    creator: str = ""
    license: str = ""
    attribution: str = ""
    kind: Literal["image", "video", "generated"] = "image"
    score: float = 0.0


class Animation(BaseModel):
    entrance: str = "fade_up"
    photo_drift: bool = True
    stagger_s: float = 0.18


class SceneNarrationVoice(BaseModel):
    engine: Literal["piper", "kokoro", "coqui", "xtts"]
    voice: str = Field(min_length=1, max_length=100)
    language: str
    speed: float = Field(ge=0.5, le=2.0)
    clip_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    text_digest: str = Field(pattern=r"^[a-f0-9]{64}$")


class Scene(BaseModel):
    id: str
    index: int
    start: float = Field(ge=0)
    end: float = Field(gt=0)
    layout: LayoutType = LayoutType.photo_headline
    narration: str
    narration_voice: SceneNarrationVoice | None = None
    headline: str = ""
    kicker: str = ""
    keywords: list[str] = []
    entities: list[str] = []
    visual_description: str = ""
    search_query: str = ""
    ai_prompt: str = ""
    topic_terms: list[str] = []
    media: MediaChoice | None = None
    required_visual_subjects: tuple[str, ...] = ()
    lettering_hint: str = "unavailable"
    visual_review: str = "pending"
    reviewed_asset_sha256: str = ""
    reviewed_visual_context: str = ""
    emphasis_words: list[str] = []
    animation: Animation = Animation()
    transition: str = "auto"  # "auto" = the default transition chosen in Settings; or one of app.services.hyperframes.builder.TRANSITIONS
    sfx: str = ""
    words: list[WordTiming] = []
    stat_value: str = ""
    stat_label: str = ""

    @model_serializer(mode="wrap")
    def _serialize_voice_override(self, handler):
        data = handler(self)
        # Legacy and managed plans without a scene override keep their stable serialized shape and review hashes.
        if self.narration_voice is None:
            data.pop("narration_voice", None)
        # Keep legacy scene JSON intact until editorial review has actual state.
        if not self.required_visual_subjects and self.lettering_hint == "unavailable" and self.visual_review == "pending" and not self.reviewed_asset_sha256 and not self.reviewed_visual_context:
            for name in ("required_visual_subjects", "lettering_hint", "visual_review", "reviewed_asset_sha256", "reviewed_visual_context"):
                data.pop(name, None)
        return data

    @model_validator(mode="after")
    def order(self) -> "Scene":
        if self.end <= self.start:
            raise ValueError(f"scene {self.id}: end must be after start")
        return self

    @property
    def duration(self) -> float:
        return round(self.end - self.start, 3)


class OpeningHook(BaseModel):
    rank: int = Field(ge=1, le=200)
    category: str
    text: str = Field(min_length=1)


class ScenePlan(BaseModel):
    width: int = 1080
    height: int = 1920
    fps: int = 30
    duration: float
    style: str = "reference-style"
    scenes: list[Scene]
    opening_hook: OpeningHook | None = None  # separate from editable script and scene narration
    voice_path: str = ""
    music_path: str = ""

    @model_validator(mode="after")
    def validate_timeline(self) -> "ScenePlan":
        prev_end = 0.0
        for i, s in enumerate(self.scenes):
            if s.index != i:
                raise ValueError(f"scene index mismatch at {i}")
            if s.start < prev_end - 1e-3:
                raise ValueError(f"scene {s.id} overlaps the previous scene")
            if s.start - prev_end > 0.75:
                raise ValueError(f"scene {s.id} leaves a gap of {s.start - prev_end:.2f}s")
            prev_end = max(prev_end, s.end)
        if self.scenes and abs(prev_end - self.duration) > 0.05:
            raise ValueError("plan duration does not match last scene end")
        ids = [s.id for s in self.scenes]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate scene ids")
        return self


class RenderSettings(BaseModel):
    width: int = 1080
    height: int = 1920
    fps: int = 30
    quality: Literal["draft", "standard", "high"] = "standard"
    captions: bool = False


class StyleProfile(BaseModel):
    """Typed view of styles/*.json. Unknown keys are kept for components."""
    model_config = {"extra": "allow"}
    name: str
    canvas: dict[str, Any]
    palette: dict[str, str]
    typography: dict[str, Any]
    layouts: dict[str, Any]
    motion: dict[str, Any]
    pacing: dict[str, Any]
    audio: dict[str, Any] = {}
    captions: dict[str, Any] = {}
    measured: dict[str, Any] = {}
