import json
from datetime import date

import pytest

from app.schemas.models import GenerationRequest
from app.services.script.generator import ScriptService, script_from_text
from app.services.script.llm import LLMError
from app.services.script.news_timing import NewsTiming


SOURCE = "NASA published the Webb telescope's first full-color images."
AS_OF = date(2026, 12, 15)


class ScriptTranscript:
    def __init__(self, hook="NASA just released Webb's first images.", rewrite="NASA has just released Webb's first images."):
        self.prompts = []
        self.hook, self.rewrite = hook, rewrite

    def complete(self, prompt, **kwargs):
        self.prompts.append(prompt)
        data = {"title": "Webb's first images", "hook": self.hook,
                "sections": [{"text": "Here is a closer look.", "visual": "telescope"}], "cta": ""}
        if len(self.prompts) > 1:
            return json.dumps({"notes": [], "fixed": {**data, "hook": self.rewrite}})
        return json.dumps(data)


@pytest.mark.parametrize("pub,expected", [("2022-07-12", "2022-07-12"), ("", "publication date is unknown")])
def test_generation_and_review_keep_archival_or_undated_source_neutral(pub, expected):
    llm = ScriptTranscript()
    timing = NewsTiming(pub, SOURCE, as_of=AS_OF)
    sc = ScriptService(llm).generate(GenerationRequest(topic="Webb"), SOURCE, news=timing)
    assert sc.hook == "NASA released Webb's first images."
    assert len(llm.prompts) == 2 and all(expected in prompt for prompt in llm.prompts)
    assert SOURCE in llm.prompts[1]


def test_fresh_story_can_still_use_source_supported_current_language():
    timing = NewsTiming("2026-12-15", SOURCE, as_of=AS_OF)
    sc = ScriptService(ScriptTranscript()).generate(GenerationRequest(topic="Webb"), SOURCE, news=timing)
    assert "just released" in sc.hook
    assert "explicitly establishes" in timing.instruction()


def test_dont_guess_the_absolute_date_of_a_relative_claim():
    timing = NewsTiming("2022-07-12", SOURCE, as_of=AS_OF)
    llm = ScriptTranscript(hook="NASA released images yesterday.", rewrite="NASA released them last week.")
    with pytest.raises(LLMError, match="date-anchored"):
        ScriptService(llm).generate(GenerationRequest(topic="Webb"), SOURCE, news=timing)


def test_user_supplied_script_stays_verbatim():
    timing = NewsTiming("2022-07-12", SOURCE, as_of=AS_OF)
    text = "NASA just released the images."
    assert timing.script(script_from_text(text)).hook == text


def test_generated_chat_hook_and_extension_keep_original_source(monkeypatch):
    from app.services.chat import service
    timing = NewsTiming("2022-07-12", SOURCE, as_of=AS_OF)
    script = script_from_text("Webb's first images.")
    chat = service.ChatService.__new__(service.ChatService)
    chat.llm = object()
    prompts = []
    def ask(_llm, prompt, **kw):
        prompts.append(prompt)
        return "NASA just released the images."
    monkeypatch.setattr(service, "ask", ask)
    assert chat._llm_intro(script, "Use a stronger opener", timing) == "NASA released the images."
    assert chat._llm_more(script, 8, timing) == ["NASA released the images."]
    assert all(SOURCE in p and "2022-07-12" in p for p in prompts)
