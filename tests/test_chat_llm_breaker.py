"""Chat: a dead LLM never stalls a message, and the duration/style questions are answered by rules."""
import time

from app.services.chat import intents
from app.services.chat.intents import parse_rules


def test_llm_timeout_and_circuit_breaker(monkeypatch):
    monkeypatch.setattr(intents, "LLM_TIMEOUT_S", 0.2)
    monkeypatch.setattr(intents, "_llm_down_until", 0.0)
    calls = []

    class Slow:
        def complete(self, prompt, json_mode=False):
            calls.append(1)
            time.sleep(2)
            return "{}"
    t0 = time.monotonic()
    assert intents.parse_llm("do something odd", Slow()) is None
    assert time.monotonic() - t0 < 1.0
    t1 = time.monotonic()
    assert intents.parse_llm("again", Slow()) is None      # breaker open: no second call
    assert time.monotonic() - t1 < 0.1 and len(calls) == 1
    monkeypatch.setattr(intents, "_llm_down_until", 0.0)


def test_duration_and_style_rules():
    for q in ("how long is it", "duration?", "how long", "How long is this video?"):
        i = parse_rules(q)
        assert i and i.kind == "project_info" and i.args["field"] == "duration", q
    for q in ("what style is this", "what style is this?", "what style is it"):
        i = parse_rules(q)
        assert i and i.kind == "project_info" and i.args["field"] == "style_both", q
    assert parse_rules("what style is it using").args["field"] == "engine"
