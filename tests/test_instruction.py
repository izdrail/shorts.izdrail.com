"""Instruction input: spec parsing, message kind detection, the classify endpoint and generation from a brief."""
import json

from tests.test_chat import env, idle  # noqa: F401  (the chat fixture)
from app.services.chat.instruction import classify, is_instruction, parse_spec, platform_warning

EXAMPLE = ("Make a 45-second YouTube Short about why UK councils are banning e-scooter rentals. Tone: punchy, neutral news. "
           "Open with a surprising statistic. 7 scenes, photo style, voice Kokoro male, no music. End with a question to drive comments.")
SCRIPT = ("Cats sleep most of the day. They doze in short bursts. Researchers say it saves energy for hunting, "
          "even for indoor cats who never hunt.")


def test_spec_from_the_example_instruction():
    s = parse_spec(EXAMPLE)
    assert s.topic == "why UK councils are banning e-scooter rentals"
    assert s.tone == "punchy, neutral news" and s.seconds == 45 and s.scenes == 7
    assert s.hook_style == "stat" and s.platform == "youtube" and s.music is False
    assert s.voice == "Kokoro male" and s.ending == "a question to drive comments"
    assert "audience" in s.gaps and "seconds" not in s.gaps
    assert any(l.startswith("Length: 45") for l in s.lines())


def test_spec_must_include_and_avoid():
    s = parse_spec("Write a short video about heat pumps. Must include: running costs; noise. Must avoid: politics. Audience: homeowners. Length: 30s")
    assert s.must_include == ["running costs", "noise"] and s.must_avoid == ["politics"]
    assert s.audience == "homeowners" and s.seconds == 30


def test_message_kinds():
    assert classify(EXAMPLE) == "instruction" and is_instruction(EXAMPLE)
    assert classify(SCRIPT) == "script" and not is_instruction(SCRIPT)
    assert classify("make the voice a woman", in_project=True) == "command"
    assert classify("the army goat") == "instruction"           # a short idea is a brief
    marked = "Make a 30-second short. Tone: calm.\n\nScript:\n" + SCRIPT
    assert classify(marked) == "script"                        # a Script: marker always wins: narrated as written


def test_platform_warning():
    assert "60 s" in platform_warning(parse_spec("Make a 90-second TikTok about cats."))
    assert platform_warning(parse_spec("Make a 45-second TikTok about cats.")) == ""


def test_classify_endpoint(env):
    ctx, c, *_ = env
    r = c.post("/api/chat/classify", json={"text": EXAMPLE}).json()
    assert r["kind"] == "instruction" and r["spec"]["seconds"] == 45 and r["understood"]
    assert c.post("/api/chat/classify", json={"text": SCRIPT}).json()["kind"] == "script"
    assert c.post("/api/chat/classify?pid=x", json={"text": "make the voice a woman"}).json()["kind"] == "command"


def test_instruction_generates_a_script_it_is_not_narrated_verbatim(env):
    ctx, c, tts, be, chat = env
    seen = []

    class LLM:
        def complete(self, p, json_mode=False):
            seen.append(p)
            return json.dumps({"title": "Scooter Ban", "hook": "Forty councils just banned e-scooter rentals.",
                               "sections": [{"text": f"Beat number {i} about scooters.", "visual": "scooter on a wet street"} for i in range(7)],
                               "cta": "Would you ban them?", "description": "d", "hashtags": ["#news"]})
    chat.llm = LLM()
    ctx.pipeline.scripts.llm = chat.llm
    pid = chat.start(EXAMPLE)
    idle(ctx, pid)
    req = ctx.pipeline.request(pid)
    assert req.script_text == "" and req.brief["seconds"] == 45 and req.duration_s == 45 and req.music is False
    assert seen and "hook_style" in seen[0] and "must_include" in seen[0]
    narr = " ".join(s.narration for s in ctx.pipeline.load_plan(pid).scenes)
    assert "Tone:" not in narr and "Forty councils" in narr
    msgs = [m["text"] for m in chat.state(pid)["messages"] if m["role"] == "assistant"]
    assert any("instructions" in m and "Length: 45" in m for m in msgs)


def test_mode_script_narrates_the_paste_as_is(env):
    ctx, c, tts, be, chat = env
    pid = chat.start(EXAMPLE, mode="script")
    assert ctx.pipeline.request(pid).script_text == EXAMPLE and ctx.pipeline.request(pid).brief == {}


def test_plain_script_is_the_voiceover_word_for_word(env):
    ctx, c, tts, be, chat = env
    two = "Cats sleep most of the day. They doze in short bursts to save energy."
    assert classify(two) == "script"
    for text in (two, SCRIPT):
        pid = chat.start(text)
        idle(ctx, pid)
        req = ctx.pipeline.request(pid)
        assert req.script_text == text and req.brief == {}
        plan = ctx.pipeline.load_plan(pid)
        assert " ".join(s.narration for s in plan.scenes).split() == text.split()   # not a word changed, added or dropped
        assert plan.scenes and ctx.pipeline.request(pid) is not None and plan.duration > 0   # scenes and timing were still planned


def test_chosen_hook_line_is_kept_word_for_word():
    s = parse_spec('Make a 30-second short about cats.\nHook: "Cats sleep 16 hours a day, and science finally knows why."')
    assert s.hook_style == "Cats sleep 16 hours a day, and science finally knows why"
    assert parse_spec("Make a short about cats. Hook: question").hook_style == "question"


def test_tighten_phrases_are_commands():
    from app.services.chat.intents import parse_rules
    assert parse_rules("tighten to 30 seconds").kind == "set_duration"
    assert parse_rules("tighten it up").kind == "shorter"


def test_hook_options_endpoint(env):
    ctx, c, tts, be, chat = env

    class LLM:
        def complete(self, p, json_mode=False):
            return json.dumps({"hooks": ["40 councils banned them.", "Why are scooters vanishing?", "Scooter rentals are finished."]})
    chat.llm = LLM()
    r = c.post("/api/chat/hooks", json={"text": EXAMPLE})
    assert r.status_code == 200 and len(r.json()["hooks"]) == 3
    chat.llm = None
    assert c.post("/api/chat/hooks", json={"text": EXAMPLE}).status_code == 409


def test_ollama_call_has_a_hard_timeout():
    import time
    from app.services.script.llm import LLMError, OllamaProvider

    class Hung:
        def post(self, prompt, fmt=None):
            time.sleep(5)
            return {"response": "late"}

    class Ok:
        def post(self, prompt, fmt=None):
            return {"response": "fine"}
    t0 = time.time()
    try:
        OllamaProvider("u", "m", client=Hung(), hard_timeout_s=0.3).complete("x")
        raise AssertionError("expected a timeout")
    except LLMError as exc:
        assert "did not answer" in str(exc)
    assert time.time() - t0 < 2
    assert OllamaProvider("u", "m", client=Ok(), hard_timeout_s=1).complete("x") == "fine"


def test_warmup_pings_once_and_never_blocks(env):
    import time
    ctx, c, tts, be, chat = env
    calls = []

    class LLM:
        def complete(self, p, json_mode=False):
            calls.append(p)
            time.sleep(3)
            return "ready"
    chat.llm = LLM()
    chat._warm_at = 0.0
    t0 = time.time()
    assert c.post("/api/chat/warmup").json()["status"] == "started"
    assert time.time() - t0 < 1.5                      # returned before the slow call ended
    assert c.post("/api/chat/warmup").json()["status"] == "recent"
    chat.llm = None
    chat._warm_at = 0.0
    assert c.post("/api/chat/warmup").json()["status"] == "no-llm"


def test_ollama_http_timeout_follows_the_hard_cap():
    from app.services.script.llm import OllamaProvider
    assert OllamaProvider("http://x/api/generate", "m", hard_timeout_s=300).client.timeout >= 300   # was a fixed 120 s
    assert OllamaProvider("http://x/api/generate", "m", hard_timeout_s=60).client.timeout == 120


def test_num_predict_caps_the_ollama_call_and_old_providers_still_work():
    from app.services.script.llm import OllamaProvider, FallbackChain, ask
    seen = {}

    class Client:
        timeout = 120
        def post(self, prompt, fmt=None, options=None):
            seen["options"], seen["fmt"] = options, fmt
            return {"response": "ok"}
    p = OllamaProvider("u", "m", client=Client(), hard_timeout_s=5)
    assert p.complete("x", json_mode=True, num_predict=400) == "ok"
    assert seen == {"options": {"num_predict": 400}, "fmt": "json"}     # the cap reaches Ollama, json mode stays
    seen.clear()
    p.complete("x")
    assert "options" not in seen or seen["options"] is None              # no cap asked: nothing sent
    FallbackChain([p]).complete("x", num_predict=50)
    assert seen["options"] == {"num_predict": 50}

    class Old:                                                           # a provider/test double without num_predict
        def complete(self, prompt, json_mode=False): return "legacy"
    assert ask(Old(), "x", num_predict=10) == "legacy"


def test_hook_options_plain_lines_short_prompt_small_cap(env):
    ctx, c, tts, be, chat = env
    seen = {}

    class LLM:
        def complete(self, p, json_mode=False, num_predict=None):
            seen.update(prompt=p, json_mode=json_mode, cap=num_predict)
            return '1. "Bees see ultraviolet colours humans never notice."\n\n2) Why do bees ignore some flowers?\n- Hook 3: Bees run the planet\'s best delivery network.'
    chat.llm = LLM()
    out = chat.hook_options(EXAMPLE)
    assert out == ["Bees see ultraviolet colours humans never notice.", "Why do bees ignore some flowers?",
                   "Bees run the planet's best delivery network."]
    assert seen["json_mode"] is False and seen["cap"] == 600
    assert "JSON" not in seen["prompt"] and len(seen["prompt"]) < 900   # no scaffolding, only the filled brief fields
    assert "never invent a statistic" in seen["prompt"]


def test_parse_hook_lines_edge_cases():
    from app.services.chat.service import ChatService
    f = ChatService._parse_hook_lines
    assert f("") == [] and f("ok") == []
    assert f('{"hooks": ["One two three four.", "Five six seven eight?", "Nine ten eleven twelve."]}')[1] == "Five six seven eight?"
    assert len(f("a b c d\ne f g h\ni j k l\nm n o p")) == 3


def test_hook_options_empty_answer_is_a_friendly_error(env):
    import pytest
    from app.services.chat.service import ChatError
    ctx, c, tts, be, chat = env

    class LLM:
        def complete(self, p, json_mode=False, num_predict=None): return "  "
    chat.llm = LLM()
    with pytest.raises(ChatError):
        chat.hook_options(EXAMPLE)


def test_json_calls_have_generous_caps():
    import inspect
    from app.services.chat import intents, service
    from app.services import style_reco
    import re
    for mod in (intents, service, style_reco):
        for n in re.findall(r"json_mode=True, num_predict=(\d+)", inspect.getsource(mod)):
            assert int(n) >= 600, (mod.__name__, n)


def test_empty_answer_from_a_thinking_model_is_retried_with_a_bigger_budget(env):
    """gemma4 with a small num_predict and no JSON format answered 200 with an empty response (budget spent on hidden thinking).
    The fake below behaves like that: empty until the cap is large enough."""
    ctx, c, tts, be, chat = env
    calls = []

    class Thinker:
        def complete(self, p, json_mode=False, num_predict=None):
            calls.append(num_predict)
            return "" if (num_predict or 10**9) < 1500 else "Bees see ultraviolet.\nWhy do bees dance?\nBees are tiny navigators."
    chat.llm = Thinker()
    out = chat.hook_options(EXAMPLE)
    assert len(out) == 3
    assert calls[0] == 600 and calls[1] == 2000        # first try, then 4x capped at 2000


def test_ask_gives_up_after_an_uncapped_retry():
    from app.services.script.llm import ask
    calls = []

    class Mute:
        def complete(self, p, json_mode=False, num_predict=None):
            calls.append(num_predict)
            return " "
    assert ask(Mute(), "x", num_predict=100).strip() == ""
    assert calls == [100, 400, None]


def test_think_false_is_sent_only_when_the_host_asks_for_it(monkeypatch):
    from app.services.script.llm import OllamaProvider
    seen = {}

    class Client:
        timeout = 120
        def post(self, prompt, fmt=None, options=None, extra=None):
            seen["extra"] = extra
            return {"response": "ok"}
    p = OllamaProvider("u", "m", client=Client(), hard_timeout_s=5)
    monkeypatch.delenv("OLLAMA_THINK", raising=False)
    p.complete("x", num_predict=50)
    assert seen["extra"] is None
    monkeypatch.setenv("OLLAMA_THINK", "false")
    p.complete("x", num_predict=50)
    assert seen["extra"] == {"think": False}
