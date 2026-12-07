"""Tone recommendations and the seeded surprise pick. The language model is always a stub; the chat flow uses the real pipeline test env."""
import json

import pytest

from app.services import style_reco as sr
from app.services.chat.intents import parse_rules
from app.services.hyperframes.builder import TRANSITIONS
from app.services.styles import DEFAULT_STYLE, load_registry
from tests.test_chat import env, say, start  # noqa: F401  (env is a fixture)


class FakeLLM:
    def __init__(self, out=None, exc=None): self.out, self.exc, self.calls = out, exc, 0
    def complete(self, prompt, *, json_mode=False):
        self.calls += 1
        if self.exc: raise self.exc
        return self.out


def test_every_tone_uses_real_palettes_and_transitions():
    for k, t in sr.TONES.items():
        assert t["palette"] in ("royal", "midnight", "forest", "mono"), k
        assert t["transitions"] and all(x in TRANSITIONS for x in t["transitions"]), k
        assert all(n in sr.TONES for n in sr.NEIGHBOURS[k]), k


def test_heuristic_tones_and_neutral_default():
    assert sr.heuristic_tone("This is insane! The best ever, absolutely incredible, go go go!").tone == "hype"
    assert sr.heuristic_tone("Police announced the government investigation into the market.").tone == "news"
    assert sr.heuristic_tone("A dark secret, a mystery nobody could explain, the truth in the shadow.").tone == "dramatic"
    r = sr.heuristic_tone("The table is wooden.")
    assert r.tone == "news" and r.confidence < 0.5 and r.source == "rules"


def test_llm_tone_is_used_and_validated():
    r = sr.classify_tone("some script", FakeLLM(json.dumps({"tone": "Calm", "confidence": 0.8, "reason": "gentle explainer."})))
    assert (r.tone, r.source, r.confidence) == ("calm", "ai", 0.8) and r.reason == "gentle explainer"


@pytest.mark.parametrize("out,exc", [('{"tone": "angry"}', None), ("not json at all", None), (None, RuntimeError("down")), ("", None)])
def test_bad_or_failing_llm_falls_back_to_rules(out, exc):
    r = sr.classify_tone("Police announced the government investigation.", FakeLLM(out, exc))
    assert r.source == "rules" and r.tone == "news"


def test_slow_llm_times_out_to_rules():
    import time
    class Slow:
        def complete(self, p, *, json_mode=False): time.sleep(2); return "{}"
    t0 = time.time()
    assert sr.classify_tone("breaking news report", Slow(), timeout=0.2).source == "rules" and time.time() - t0 < 1.5


def test_recommend_is_tone_first_unique_and_uses_registry_tags():
    entries = load_registry(None)
    tr, looks = sr.recommend("x", entries, tone=sr.ToneResult("calm", 0.9, "r", "ai"))
    assert looks[0].tone == "calm" and len(looks) == 3
    ids = {e.id for e in entries}
    assert all(l.style in ids for l in looks)
    assert len({l.style for l in looks}) == len(looks)                # each recommendation is a different design
    assert "calm" in next(e for e in entries if e.id == looks[0].style).tones
    for l in looks:                                                     # tone palettes recolour only the reference style
        assert (l.palette != "") == (l.style == DEFAULT_STYLE)
    assert len({(l.style, l.palette, l.transitions) for l in looks}) == len(looks)


def test_surprise_is_reproducible_and_covers_all_looks():
    tr, looks = sr.recommend("x", load_registry(None), tone=sr.ToneResult("hype", 0.9, "r", "ai"))
    assert sr.surprise(looks, 7) == sr.surprise(looks, 7)
    seen = {sr.surprise(looks, s).tone for s in range(200)}
    assert seen == {l.tone for l in looks}
    assert set(sr.surprise(looks, 3).transitions) == set(looks[0].transitions) | set(sr.surprise(looks, 3).transitions)


def test_apply_transitions_cycles():
    assert sr.apply_transitions(5, ["a", "b"]) == ["a", "b", "a", "b", "a"] and sr.apply_transitions(3, []) == []


@pytest.mark.parametrize("text,args", [
    ("recommend a style for my script", {"mode": "recommend"}), ("which style fits this best", {"mode": "recommend"}),
    ("suggest a look based on the tone", {"mode": "recommend"}), ("match the style to the tone of my script", {"mode": "recommend"}),
    ("surprise me with a new look", {"mode": "surprise"}), ("shuffle the look", {"mode": "surprise"}), ("pick a random style", {"mode": "surprise"}),
    ("use the recommended look", {"mode": "apply", "n": 1}), ("use look 2", {"mode": "apply", "n": 2}),
])
def test_look_intents(text, args):
    i = parse_rules(text)
    assert i and i.kind == "look" and i.args == args, text


@pytest.mark.parametrize("text,kind", [("list styles", "project_info"), ("use the royal news cards style", "video_style"),
                                       ("what video style is this", "project_info")])
def test_existing_style_rules_are_not_shadowed(text, kind):
    assert parse_rules(text).kind == kind


def test_recommend_then_apply_changes_look_and_undo_restores(env):  # noqa: F811
    ctx, c, tts, be, chat = env
    chat.llm = FakeLLM(json.dumps({"tone": "dramatic", "confidence": 0.7, "reason": "dark mood"}))
    pid = start(env)
    before = ctx.pipeline.request(pid)
    d = say(env, pid, "recommend a style for my script")
    text = d["messages"][-1]["text"]
    assert "dramatic / mystery" in text and ("mono colours" in text or "its own colours" in text) and "dark mood" in text and "1." in text and "3." in text
    assert ctx.pipeline.request(pid).theme_preset == before.theme_preset          # a recommendation changes nothing
    say(env, pid, "use the recommended look")
    req = ctx.pipeline.request(pid)
    assert req.style_profile != before.style_profile or req.theme_preset == "mono"
    assert req.theme_preset == ("mono" if req.style_profile == "reference-style" else "")
    trs = [s.transition for s in ctx.pipeline.load_plan(pid).scenes]
    assert set(trs) <= {"fade", "zoom_in", "wipe_down"} and len(set(trs)) > 1
    say(env, pid, "undo")
    assert ctx.pipeline.request(pid).theme_preset == before.theme_preset


def test_surprise_queues_a_seeded_look_and_works_without_llm(env):  # noqa: F811
    ctx, c, tts, be, chat = env
    chat.llm = None
    pid = start(env)
    d = say(env, pid, "surprise me with a new look")
    assert "Surprise pick (seed " in " ".join(m["text"] for m in d["messages"] if m["role"] == "assistant")
    assert ctx.pipeline.request(pid).theme_preset in ("", "royal", "midnight", "forest", "mono")


def test_surprise_with_registry_can_land_on_any_tagged_style_and_is_seeded():
    entries = load_registry(None)
    tr, looks = sr.recommend("x", entries, tone=sr.ToneResult("hype", 0.9, "r", "ai"))
    assert sr.surprise(looks, 11, entries) == sr.surprise(looks, 11, entries)
    styles = {sr.surprise(looks, s, entries).style for s in range(300)}
    assert len(styles) >= 4
    assert all(sr.TONES and any(t in e.tones for t in sr.TONES) for e in entries if e.id in styles)


def test_every_tone_has_at_least_two_styles_and_every_style_a_known_tone():
    entries = load_registry(None)
    for tone in sr.TONES:
        assert len(sr.candidates(tone, entries)) >= 2, tone
    for e in entries:
        assert set(e.tones) <= set(sr.TONES), e.id
