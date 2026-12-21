"""One-action fixture planner and bounded worker. No provider or render dispatch."""
from __future__ import annotations

import logging
import time

from app.services.ralph.planner import Decision, FixturePlanner, Planner
from app.services.ralph.repository import Repository
from app.services.ralph.tools import Registry, TransientToolError, fixture_registry

log = logging.getLogger(__name__)


class Worker:
    def __init__(self, repo: Repository, tools: Registry | None = None, planner: Planner | None = None):
        self.repo = repo
        self.tools = tools if tools is not None else fixture_registry()
        self.planner = planner if planner is not None else FixturePlanner()

    def tick(self) -> bool:
        run = self.repo.claim()
        if not run:
            return False
        previous = self.repo.latest_step(run["id"])
        if previous and previous["state"] == "planned":
            decision = Decision(previous["tool"], previous["params"], previous["rationale"])
        else:
            decision = self.planner.decide(run["config"], previous)
        if not decision:
            self.repo.terminal(run, "failed", "fixture_not_correctable")
            return True
        try:
            tool = self.tools.get(decision.tool_id)
            inputs = tool.input.model_validate(decision.params)
        except (KeyError, ValueError):
            self.repo.terminal(run, "failed", "tool_policy_rejected")
            return True
        step = self.repo.record_plan(run, previous, tool.id, inputs.model_dump(mode="json"), decision.rationale)
        if step is None:
            return True
        attempt = self.repo.begin_attempt(run, step, tool.max_attempts)
        if attempt is None:
            return True
        aid, ordinal = attempt
        seconds = min(tool.timeout_s, run["deadline"] - self.repo.clock())
        if seconds <= 0:
            self.repo.finish(run, step, aid, error="deadline")
            return True
        try:
            result = tool.handler(inputs, time.monotonic() + seconds)
            output = tool.output.model_validate(result.model_dump(mode="json"))
        except TransientToolError:
            self.repo.finish(run, step, aid, error="tool_timeout", retry=ordinal < tool.max_attempts)
        except (OSError, RuntimeError, ValueError, TypeError):
            self.repo.finish(run, step, aid, error="fixture_tool_failed")
        else:
            self.repo.finish(run, step, aid, result=output.model_dump(mode="json"))
        return True
