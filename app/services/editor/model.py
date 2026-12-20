"""Versioned, frame-based edit documents. Inputs are data, never filter syntax or paths."""
from __future__ import annotations

import re
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

Id = Annotated[str, Field(min_length=4, max_length=40, pattern=r"^[a-zA-Z0-9_]+$")]
Title = Annotated[str, Field(min_length=1, max_length=120)]
Frame = Annotated[int, Field(ge=0, le=864_000, strict=True)]
Color = Annotated[str, Field(pattern=r"^#[\dA-Fa-f]{6}$")]
TrackType = Literal["video", "audio", "title", "caption"]
EffectType = Literal["brightness", "contrast", "saturation", "exposure", "gamma", "blur", "sharpen", "crop", "chroma", "stabilise", "highpass", "lowpass", "equaliser", "compressor", "denoise"]
TransitionType = Literal["dissolve", "fade-in", "fade-out", "wipe", "slide", "push", "zoom"]
Channel = Literal["x", "y", "scale", "rotation", "opacity", "gain", "brightness", "contrast", "saturation", "exposure", "gamma"]

# Frontend reads these from /capabilities; project validation and rendering use the same ranges.
EFFECTS = {"brightness": (-1., 1., 0.), "contrast": (0., 2., 1.), "saturation": (0., 3., 1.),
           "exposure": (-3., 3., 0.), "gamma": (.1, 3., 1.), "blur": (1., 16., 3.),
           "sharpen": (0., 3., .7), "crop": (0., 45., 10.), "chroma": (.02, .6, .18),
           "stabilise": (1., 1., 1.), "highpass": (20., 1000., 80.), "lowpass": (100., 20000., 8000.),
           "equaliser": (-20., 20., 0.), "compressor": (1., 12., 3.), "denoise": (-60., -10., -35.)}
CHANNELS = {"x": (-2., 2., 0.), "y": (-2., 2., 0.), "scale": (.05, 4., 1.),
            "rotation": (-360., 360., 0.), "opacity": (0., 1., 1.), "gain": (-60., 18., 0.),
            **{k: EFFECTS[k] for k in ('brightness', 'contrast', 'saturation', 'exposure', 'gamma')}}
AUDIO_EFFECTS = {"highpass", "lowpass", "equaliser", "compressor", "denoise"}


def uid() -> str:
    return uuid4().hex


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, str_strip_whitespace=True)


class Key(Model):
    frame: Frame
    value: float
    ease: Literal["hold", "linear", "smooth"] = "linear"


class Effect(Model):
    kind: EffectType
    value: float
    enabled: bool = True
    colour: Color = "#00FF00"

    @model_validator(mode="after")
    def within_range(self):
        lo, hi, _ = EFFECTS[self.kind]
        if not lo <= self.value <= hi:
            raise ValueError(f"{self.kind} must be within {lo} and {hi}")
        return self


class TextStyle(Model):
    text: str = Field(min_length=1, max_length=1800)
    font: Literal["Inter", "Poppins", "DM Serif", "Space Mono", "Bebas Neue"] = "Inter"
    size: float = Field(default=.065, ge=.01, le=.4)
    weight: Literal["normal", "bold"] = "bold"
    align: Literal["left", "center", "right"] = "center"
    spacing: float = Field(default=0, ge=-.10, le=.30)
    colour: Color = "#FFFFFF"
    background: Color | None = None
    stroke: float = Field(default=.015, ge=0, le=.20)
    shadow: bool = True

    @model_validator(mode="after")
    def controls(self):
        if any(ord(x) < 32 and x not in "\n\t" for x in self.text):
            raise ValueError("Unsupported title control character")
        return self


class Clip(Model):
    id: Id
    name: Title
    asset: Id | None = None
    text: TextStyle | None = None
    start: Frame = 0
    length: Frame
    source_in: Frame = 0
    narration: Annotated[str, Field(min_length=1, max_length=20000)] | None = None
    narration_lead: Frame = 0
    speed: float = Field(default=1., ge=.25, le=4.)
    reverse: bool = False
    silent: bool = False
    x: float = Field(default=0., ge=-2, le=2)
    y: float = Field(default=0., ge=-2, le=2)
    scale: float = Field(default=1., ge=.05, le=4.)
    rotation: float = Field(default=0., ge=-360, le=360)
    opacity: float = Field(default=1., ge=0, le=1)
    gain: float = Field(default=0., ge=-60, le=18)
    fade_in: Frame = 0
    fade_out: Frame = 0
    keys: dict[Channel, list[Key]] = Field(default_factory=dict)
    effects: list[Effect] = Field(default_factory=list, max_length=12)

    @model_validator(mode="after")
    def validate_clip(self):
        if self.length < 1 or self.start + self.length > 864_000:
            raise ValueError("Clip must have positive duration and end within the supported timeline")
        if (self.asset is None) == (self.text is None):
            raise ValueError("Clip needs exactly one media asset or title")
        if self.narration is not None and self.asset is None:
            raise ValueError("Narration text needs a source audio clip")
        if max(self.fade_in, self.fade_out) > self.length:
            raise ValueError("Fade extends outside clip")
        for kind, keys in self.keys.items():
            lo, hi, _ = CHANNELS[kind]
            if len(keys) > 40 or len({k.frame for k in keys}) != len(keys):
                raise ValueError("Use at most 40 distinct keyframes per channel")
            if any(not 0 <= k.frame < self.length or not lo <= k.value <= hi for k in keys):
                raise ValueError("Keyframe time or value is outside its allowed range")
        return self


class Track(Model):
    id: Id
    name: Title
    kind: TrackType
    locked: bool = False
    hidden: bool = False
    muted: bool = False
    solo: bool = False
    group: str = Field(default="", max_length=40)
    gain: float = Field(default=0., ge=-60, le=18)
    duck: bool = False
    effects: list[Effect] = Field(default_factory=list, max_length=8)
    clips: list[Clip] = Field(default_factory=list, max_length=640)

    @model_validator(mode="after")
    def types(self):
        if any((c.text is not None) != (self.kind in ("title", "caption")) for c in self.clips):
            raise ValueError("Use text on title/caption tracks and media on audio/video tracks")
        return self


class Transition(Model):
    clip_id: Id
    kind: TransitionType
    length: Annotated[int, Field(ge=1, le=600, strict=True)]


class Marker(Model):
    id: Id
    frame: Frame
    name: Title


class Export(Model):
    container: Literal["mp4", "webm"] = "mp4"
    video_codec: Literal["h264", "hevc", "av1", "vp9"] = "h264"
    audio_codec: Literal["aac", "opus"] = "aac"
    video_kbps: int = Field(default=12000, ge=100, le=100000)
    audio_kbps: int = Field(default=192, ge=32, le=512)
    width: int | None = Field(default=None, ge=128, le=4096, multiple_of=2)
    height: int | None = Field(default=None, ge=128, le=4096, multiple_of=2)
    fps: Literal[24, 25, 30, 50, 60] | None = None
    encoder: Literal["auto", "software"] = "software"
    selection_only: bool = False
    name: str = Field(default="shorts-edit", min_length=1, max_length=90, pattern=r"^[A-Za-z0-9][A-Za-z0-9 _.-]*$")

    @model_validator(mode="after")
    def compatible(self):
        if (self.width is None) != (self.height is None):
            raise ValueError("Set both output dimensions or use sequence dimensions")
        if self.container == "webm" and (self.video_codec not in ("vp9", "av1") or self.audio_codec != "opus"):
            raise ValueError("WebM needs VP9/AV1 and Opus")
        if self.container == "mp4" and (self.video_codec == "vp9" or self.audio_codec != "aac"):
            raise ValueError("Choose H.264/HEVC/AV1 and AAC for MP4")
        return self


class Document(Model):
    version: Literal[1] = 1
    title: Title
    width: int = Field(default=1080, ge=128, le=4096, multiple_of=2)
    height: int = Field(default=1920, ge=128, le=4096, multiple_of=2)
    fps: Literal[24, 25, 30, 50, 60] = 30
    sample_rate: Literal[44100, 48000] = 48000
    tracks: list[Track] = Field(default_factory=list, max_length=64)
    transitions: list[Transition] = Field(default_factory=list, max_length=640)
    markers: list[Marker] = Field(default_factory=list, max_length=320)
    assets: dict[Id, Annotated[str, Field(max_length=100)]] = Field(default_factory=dict, max_length=4000)
    master_gain: float = Field(default=0., ge=-60, le=18)
    range_in: Frame = 0
    range_out: Frame = 0
    export: Export = Field(default_factory=Export)

    @property
    def end(self) -> int:
        return max((c.start+c.length for t in self.tracks for c in t.clips), default=0)

    @model_validator(mode="after")
    def references(self):
        clips = {c.id: c for t in self.tracks for c in t.clips}
        ids = [x.id for x in self.tracks + self.markers] + [c.id for t in self.tracks for c in t.clips]
        if len(ids) != len(set(ids)) or len(clips) > 640:
            raise ValueError("IDs must be unique and the project may not exceed 640 clips")
        if self.range_out and self.range_out <= self.range_in:
            raise ValueError("Range out must be after range in")
        pairs = set()
        track_by_clip = {c.id: t for t in self.tracks for c in t.clips}
        for tr in self.transitions:
            edge = (tr.clip_id, tr.kind == "fade-out")
            c = clips.get(tr.clip_id)
            if edge in pairs or c is None or tr.length > c.length or track_by_clip[c.id].kind == 'audio':
                raise ValueError("A visual transition needs an existing visual clip and one transition per edge")
            pairs.add(edge)
        return self


def migrate(raw: dict) -> Document:
    """Dispatch by version before validating. Missing version is not an implicit migration."""
    if raw.get("version") != 1:
        raise ValueError("Unsupported project format version")
    return Document.model_validate(raw)


def base_project(title: str, width=1080, height=1920, fps=30) -> Document:
    tracks = [Track(id=uid(), name=name, kind=kind) for kind, name in (
        ("caption", "Captions"), ("title", "Titles"), ("video", "B-roll"), ("video", "Main video"),
        ("audio", "Narration"), ("audio", "Music"))]
    return Document(title=title, width=width, height=height, fps=fps, tracks=tracks)


SRT_TIME = re.compile(r"^(\d\d):(\d\d):(\d\d),(\d{3})$")


def parse_srt(text: str, fps: int) -> list[Clip]:
    def frame(s):
        m = SRT_TIME.fullmatch(s)
        if not m:
            raise ValueError("Use SRT timestamps in HH:MM:SS,mmm format")
        h, mm, ss, ms = map(int, m.groups())
        if mm >= 60 or ss >= 60:
            raise ValueError("Invalid subtitle timestamp")
        return ((h*3600000+mm*60000+ss*1000+ms)*fps+500)//1000

    cues = []
    for entry in re.split(r"\n[ \t]*\n", text.replace("\r\n", "\n").lstrip("\ufeff").strip()):
        rows = entry.splitlines()
        if rows and re.fullmatch(r"\d+", rows[0].strip()):
            rows.pop(0)
        if not rows:
            continue
        if len(rows) < 2 or rows[0].count(" --> ") != 1:
            raise ValueError("Each SRT entry needs a time range and text")
        lo, hi = map(frame, rows[0].strip().split(" --> "))
        if hi <= lo:
            raise ValueError("A cue rounds to zero or negative frames")
        title = "\n".join(rows[1:]).strip()
        cues.append(Clip(id=uid(), name=title[:120], text=TextStyle(text=title, size=.045, background="#101018"),
                         start=lo, length=hi-lo, y=.39))
        if len(cues) > 640:
            raise ValueError("Too many subtitle cues (limit 640)")
    return cues


def to_srt(doc: Document) -> str:
    def stamp(frame):
        s, ms = divmod((frame*1000+doc.fps//2)//doc.fps, 1000)
        h, s = divmod(s, 3600)
        m, s = divmod(s, 60)
        return f"{h:02}:{m:02}:{s:02},{ms:03}"
    clips = sorted((c for t in doc.tracks if t.kind == 'caption' and not t.hidden for c in t.clips), key=lambda c: c.start)
    return ''.join(f"{n}\n{stamp(c.start)} --> {stamp(c.start+c.length)}\n{c.text.text}\n\n" for n, c in enumerate(clips, 1))
