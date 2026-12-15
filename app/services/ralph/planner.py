"""Planner contract and the deterministic, provider-free Stage 1 implementation."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from app.services.ralph.tools import MEASURE_CLIP


@dataclass(frozen=True)
class Decision:
    tool_id: str
    params: dict
    rationale: str


class Planner(Protocol):
    def decide(self, config: dict, previous: dict | None) -> Decision | None: ...


class FixturePlanner:
    id = "fixture-planner@1"

    def decide(self, config: dict, previous: dict | None) -> Decision | None:
        if previous:
            if previous["result"]["failures"] == ["wrong_dimensions"] and previous["params"]["clip"] == "landscape":
                return Decision(MEASURE_CLIP, {"clip": "portrait"}, "Recheck using the required portrait dimensions.")
            return None
        clip = "landscape" if config["fixture"] == "repair" else "portrait"
        return Decision(MEASURE_CLIP, {"clip": clip}, "Measure the selected synthetic clip.")
