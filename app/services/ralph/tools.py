"""Versioned, offline-only tools for the Phase 1 fixture runner."""
from __future__ import annotations

import hashlib
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.services.qa.checks import verify_mp4


class ClipInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    clip: Literal["portrait", "landscape"]


class ClipMeasurement(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    ok: bool
    width: int
    height: int
    fps: str
    duration: float
    video_codec: str
    audio_codec: str
    lufs: float | None
    size_bytes: int
    failures: list[Literal["wrong_dimensions", "structural_qa_failed"]]


class TransientToolError(RuntimeError):
    """Confined to work that is safe to repeat; no external side effects."""


@dataclass(frozen=True)
class Tool:
    id: str
    description: str
    input: type[BaseModel]
    output: type[BaseModel]
    timeout_s: int
    max_attempts: int
    handler: Callable[[BaseModel, float], BaseModel]

    def describe(self) -> dict:
        return {"id": self.id, "description": self.description,
                "input_schema": self.input.model_json_schema(), "output_schema": self.output.model_json_schema(),
                "timeout_s": self.timeout_s, "max_attempts": self.max_attempts, "effect": "offline_fixture_only"}


class Registry:
    def __init__(self, *tools: Tool):
        self._tools = {t.id: t for t in tools}
        if len(self._tools) != len(tools):
            raise ValueError("duplicate tool ID")

    def get(self, tool_id: str) -> Tool:
        return self._tools[tool_id]

    def catalog(self) -> list[dict]:
        return [t.describe() for t in self._tools.values()]


# Stable identifiers. The planner never supplies a path, renderer, filter, argument or URL.
MEASURE_CLIP = "fixture.measure_clip@1"


def measure_clip(params: ClipInput, deadline: float) -> ClipMeasurement:
    w, h = (180, 320) if params.clip == "portrait" else (320, 180)
    try:
        with tempfile.TemporaryDirectory(prefix="ralph-fixture-") as tmp:
            path = Path(tmp) / "clip.mp4"
            result = subprocess.run([
                "ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", f"testsrc2=size={w}x{h}:rate=24",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "2",
                "-c:v", "libx264", "-threads:v", "1", "-c:a", "aac", "-pix_fmt", "yuv420p",
                "-fflags", "+bitexact", "-flags:v", "+bitexact", "-flags:a", "+bitexact", str(path),
            ], capture_output=True, timeout=max(0.01, deadline - time.monotonic()), check=False)
            if result.returncode:
                raise RuntimeError("fixture encoding failed")
            report = verify_mp4(path, width=180, height=320, fps=24, expect_duration=2.0, tol=0.1,
                                deadline=deadline)
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except subprocess.TimeoutExpired as exc:
        raise TransientToolError("fixture media deadline reached") from exc
    metrics = report["info"]
    failures = []
    if (metrics["width"], metrics["height"]) != (180, 320):
        failures.append("wrong_dimensions")
    if report["problems"] and any(not p.startswith("size ") for p in report["problems"]):
        failures.append("structural_qa_failed")
    return ClipMeasurement(sha256=digest, ok=report["ok"], failures=failures, **metrics)


def fixture_registry() -> Registry:
    return Registry(Tool(MEASURE_CLIP, "Measure a synthetic clip with the existing Shorts media QA", ClipInput,
                         ClipMeasurement, timeout_s=12, max_attempts=2, handler=measure_clip))
