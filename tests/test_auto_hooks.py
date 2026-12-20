import json
from collections import Counter
from pathlib import Path

import pytest

from app.schemas.models import GenerationRequest, Script
from app.services.script.generator import script_from_text
from app.services.script.hooks import load_hooks, select_hook
from app.services.script.llm import LLMError
from tests.test_chat import env, idle  # noqa: F401 (reuse a temporary Studio with a recording TTS engine)


ANALOGY = "Treat a Laravel queue like a waiting line. A worker takes the next job when it is ready."
SHORT_SCRIPT = "Laravel queues retry failed jobs.\n\nA backoff delay keeps the work manageable."


class Model:
    def __init__(self, answer):
        self.answer, self.prompts = answer, []

    def complete(self, prompt, *, json_mode, num_predict):
        assert json_mode and num_predict == 450
        self.prompts.append(json.loads(prompt.split("Source JSON:\n", 1)[1]))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer if isinstance(self.answer, str) else json.dumps(self.answer)


def test_all_ranks_categories_and_exact_punctuation():
    hooks = load_hooks()
    assert [h.rank for h in hooks] == list(range(1, 201))
    assert Counter(h.category for h in hooks) == {"The Bookmark Goldmine": 58, "Viral Receipts & Proof": 59,
                                                  "Easy Saves & Replies": 37, "Fast Scroll-Stoppers": 46}
    assert hooks[0].template == "I did one for the [country]. [Things IN] free [resources] to [learn the skill]."
    assert hooks[41].template == "[Tools] for [topic]: The Only [Playbook] You Need."
    assert hooks[65].template == "[Place] is on fire \u2014 [X+] [offers] \u2014 [N] worth [big amount]."
    assert "\u2192" in hooks[131].template and "Day 1\u201330" in hooks[135].template
    assert hooks[-1].template == "Be [name] > [result] > [result] > get into [elite place]."


def test_substitute_only_slots_and_replace_repeated_labels():
    h = load_hooks()[176]
    assert h.fill({"niche": "Laravel queues"}) == "Tell me you're new to Laravel queues without telling me you're new to Laravel queues."
    with pytest.raises(ValueError):
        h.fill({"niche": "[another slot]"})
    with pytest.raises(ValueError):
        h.fill({"niche": "queues", "extra": "not a slot"})
    with pytest.raises(ValueError):
        h.fill({})


def test_model_picks_by_rank_and_cannot_reword_the_hook():
    evidence = "Treat a Laravel queue like a waiting line."
    model = Model({"rank": 119, "values": {"resource": "a Laravel queue", "vivid analogy": "a waiting line"},
                   "evidence": [evidence], "rewritten_hook": "not permitted"})
    hook = select_hook(ANALOGY, "Laravel queues", model)
    assert (hook.rank, hook.text) == (119, "Simple mental model: treat a Laravel queue like a waiting line.")
    assert model.prompts[0]["script"] == ANALOGY and len(model.prompts[0]["hooks"]) <= 32


def test_proof_template_can_use_a_grounded_number_and_experiment():
    body = "We A/B tested 12 subject lines. Here is what happened."
    model = Model({"rank": 16, "values": {"12": "12", "subject lines/hooks": "subject lines"},
                   "evidence": ["We A/B tested 12 subject lines."]})
    assert select_hook(body, "A/B tested subject lines", model).rank == 16


@pytest.mark.parametrize("answer", [
    LLMError("local model down"), "not json", {"rank": True}, {"rank": 999},
    {"rank": 119, "values": {"resource": "a Laravel queue", "vivid analogy": "a waiting line"},
     "evidence": ["This quotation was invented"]},
    {"rank": 119, "values": {"resource": "a Laravel queue", "vivid analogy": "a [waiting line]"},
     "evidence": ["Treat a Laravel queue like a waiting line."]},
    {"rank": 119, "values": {"resource": "a Laravel queue", "vivid analogy": "a queue that made $100K"},
     "evidence": ["Treat a Laravel queue like a waiting line."]},
])
def test_bad_model_output_falls_back_deterministically(answer):
    actual = select_hook(ANALOGY, "Laravel queues", Model(answer))
    assert actual == select_hook(ANALOGY, "Laravel queues", None)
    assert actual.rank == 119


def test_offline_fallback_uses_script_subject_and_does_not_invent_proof():
    hook = select_hook(SHORT_SCRIPT, "Laravel queues")
    assert hook.rank == 149 and hook.text == "Save this for the next time you want a refresher on Laravel queues."
    assert select_hook('Replace "please hold" with "I will be back shortly".', "Support messages").rank == 152
    assert select_hook(hook.text + " " + SHORT_SCRIPT, "Laravel queues") is None


def test_english_paste_hook_goes_into_real_wav_and_caption_pipeline_once(env):
    ctx, client, tts, *_ = env
    response = client.post("/api/chat", json={"mode": "script", "text": SHORT_SCRIPT})
    assert response.is_success
    pid = response.json()["project_id"]
    idle(ctx, pid)
    plan = ctx.pipeline.load_plan(pid)
    assert plan.opening_hook is not None
    texts = [text for text, _ in tts.calls]
    assert texts[0] == plan.opening_hook.text
    assert " ".join(texts[1:]).split() == SHORT_SCRIPT.split()
    assert ctx.pipeline.request(pid).script_text == SHORT_SCRIPT
    assert ctx.pipeline.load_script(pid).narration == ["Laravel queues retry failed jobs.", "A backoff delay keeps the work manageable."]
    assert Path(plan.voice_path).stat().st_size > 1000  # assembled real WAV from the test synth engine
    hook_words = plan.opening_hook.text.split()
    assert [w.word for w in plan.scenes[0].words][:len(hook_words)] == hook_words
    assert plan.scenes[0].words[0].start == .6
    assert plan.scenes[0].words[len(hook_words)].start > plan.scenes[0].words[len(hook_words) - 1].end
    assert client.get(f"/api/chat/{pid}").json()["opening_hook"]["text"] == texts[0]
    ctx.pipeline.prepare(pid)   # retry reuses the persisted choice and cached clips
    assert ctx.pipeline.load_plan(pid).opening_hook == plan.opening_hook
    assert len(tts.calls) == len(texts)


def test_chat_opt_out_speaks_only_the_paste(env):
    ctx, client, tts, *_ = env
    pid = client.post("/api/chat", json={"mode": "script", "text": SHORT_SCRIPT, "auto_hook": False}).json()["project_id"]
    idle(ctx, pid)
    assert ctx.pipeline.load_plan(pid).opening_hook is None
    assert " ".join(text for text, _ in tts.calls).split() == SHORT_SCRIPT.split()


def test_classic_defaults_on_and_accepts_off(env):
    ctx, client, *_ = env
    for label, flags, enabled in [("Default", {}, True), ("Opted out", {"auto_hook": "false"}, False)]:
        r = client.post("/projects", data={"topic": label, "script_text": SHORT_SCRIPT, "tts_engine": "piper", "offline": "true", **flags},
                        follow_redirects=False)
        assert r.status_code == 303
        pid = r.headers["location"].split("/")[-1]
        idle(ctx, pid)
        assert ctx.pipeline.request(pid).auto_hook is enabled
        assert bool(ctx.pipeline.load_plan(pid).opening_hook) is enabled


def test_skip_model_for_topic_foreign_language_and_offline(env, style, monkeypatch):
    ctx, *_ = env
    pl = ctx.pipeline
    monkeypatch.setattr("app.services.pipeline.local_hook_model", lambda *a: pytest.fail("unexpected model access"))
    sc = script_from_text(SHORT_SCRIPT)
    assert pl.plan_for_script(sc, style, GenerationRequest(script_text=SHORT_SCRIPT, language="ro")).opening_hook is None
    req = GenerationRequest(topic="Laravel queues")
    script = Script(title=req.topic, hook="The model's own intro.", sections=[])
    assert pl.plan_for_script(script, style, req).opening_hook is None
    assert pl.plan_for_script(sc, style, GenerationRequest(script_text=SHORT_SCRIPT, offline=True)).opening_hook


def test_historical_request_is_not_changed_by_retry(env):
    ctx, *_ = env
    req = GenerationRequest(script_text=SHORT_SCRIPT, offline=True, tts_engine="piper")
    pid = ctx.pipeline.create(req)
    ctx.db.update_project(pid, request=req.model_dump(mode="json", exclude={"auto_hook"}))
    assert not ctx.pipeline.request(pid).auto_hook
    assert ctx.pipeline.prepare(pid).opening_hook is None


def test_manual_intro_supersedes_catalog_intro(env, monkeypatch):
    ctx, _, _, _, chat = env
    pl = ctx.pipeline
    req = GenerationRequest(script_text=SHORT_SCRIPT, offline=True, tts_engine="piper")
    pid = pl.create(req)
    assert pl.prepare(pid).opening_hook
    monkeypatch.setattr(pl, "render", lambda *args: None)
    from app.jobs.manager import JobContext
    chat.execute(pid, "change_intro", {"text": "Here is my opening."}, JobContext(ctx.db, "test-no-queue"))
    assert not pl.request(pid).auto_hook
    after = pl.load_plan(pid)
    assert after.opening_hook is None
    assert after.scenes[0].narration == "Here is my opening."
    assert after.scenes[0].words[0].word == "Here"


def test_hook_stays_first_when_scenes_move_and_undo(env):
    ctx, _, tts, *_ = env
    pl = ctx.pipeline
    req = GenerationRequest(script_text=SHORT_SCRIPT, offline=True, tts_engine="piper")
    pid = pl.create(req)
    initial = pl.prepare(pid)
    hook = initial.opening_hook
    assert hook and len(initial.scenes) == 2
    pl.save_undo(pid, "scene order")
    before_calls = len(tts.calls)
    moved = pl.move_scene(pid, 2, 1)
    assert moved.scenes[0].id == initial.scenes[1].id
    assert moved.opening_hook == hook
    assert [w.word for w in moved.scenes[0].words] == hook.text.split() + moved.scenes[0].narration.split()
    pl.restore_undo(pid)
    restored = pl.load_plan(pid)
    assert restored.scenes[0].id == initial.scenes[0].id
    assert [w.word for w in restored.scenes[0].words] == hook.text.split() + restored.scenes[0].narration.split()
    assert len(tts.calls) == before_calls  # reorder uses the saved clips, including the hook
