import pytest
from pydantic import ValidationError
from app.schemas.models import GenerationRequest, ScenePlan
from app.services.script.generator import script_from_text, review_script, split_sentences
from app.services.planning.planner import plan_scenes, est_seconds
from app.services.captions.align import proportional, to_srt, caption_groups
from app.services.media.safety import validate_url, safe_join, safe_name, UnsafeInput
from app.database.db import Database
from app.jobs.manager import JobManager

TEXT = ("The Moon is moving away from Earth. It drifts about 3.8 centimetres every year. "
        "Scientists measure this with mirrors left by Apollo astronauts, and lasers fired from Earth. "
        "Tides are slowly changing because of it. Days on Earth are getting longer. "
        "In billions of years a day may last far longer than today.")


def test_request_needs_input():
    with pytest.raises(ValidationError):
        GenerationRequest()
    assert GenerationRequest(topic="x").captions is False  # captions off by default


def test_supplied_script_is_approved_and_verbatim():
    s = script_from_text(TEXT, "Moon")
    assert s.approved
    assert " ".join(s.narration).replace("  ", " ").startswith("The Moon is moving away")
    assert isinstance(review_script(s), list)
    assert len(split_sentences(TEXT)) >= 5


def test_plan_timing_and_no_overlap(style):
    plan = plan_scenes(script_from_text(TEXT, "Moon"), style)
    assert isinstance(plan, ScenePlan)  # validators enforce ordering and overlaps
    prev = 0
    for sc in plan.scenes:
        assert sc.start >= prev - 1e-6 and sc.end > sc.start
        prev = sc.end
    assert plan.scenes[0].layout.value == "title"
    assert est_seconds("one two three") > 0


def test_no_default_cta_injected_for_approved_script(style):
    # regression: an approved pasted script must be rendered verbatim - no injected spoken CTA line
    s = script_from_text(TEXT, "Moon")
    assert s.approved and not s.cta
    plan = plan_scenes(s, style)
    spoken = " ".join(sc.narration for sc in plan.scenes)
    assert "That's all for now" not in spoken
    assert all(sc.layout.value != "outro" for sc in plan.scenes)
    assert set(split_sentences(TEXT)) <= {sc.narration for sc in plan.scenes} | {plan.scenes[0].narration}
    # a pasted script whose own last line is a CTA keeps its outro
    s2 = script_from_text(TEXT + " Subscribe for more.", "Moon")
    assert s2.cta and plan_scenes(s2, style).scenes[-1].layout.value == "outro"
    # generated (unapproved) scripts still get the default closing line
    s3 = s.model_copy(update={"approved": False})
    assert plan_scenes(s3, style).scenes[-1].layout.value == "outro"


def test_generated_script_fits_requested_duration(style):
    # regression: 'a 20 second short about X' stored duration_s=20 but the LLM wrote a 38s plan (#5)
    import json as _json
    from app.services.script.generator import ScriptService
    long_beat = " ".join(["water"] * 18) + "."  # ~8.7s per beat at 124wpm
    payload = _json.dumps({"title": "Sea light", "hook": "Why is the sea blue?",
                           "sections": [{"text": long_beat} for _ in range(8)],
                           "cta": "Subscribe for more.", "description": "", "hashtags": []})
    class LLM:
        def complete(self, p, json_mode=False): return payload
    req = GenerationRequest(topic="why the sea is blue", duration_s=20)
    sc = ScriptService(LLM()).generate(req)
    plan = plan_scenes(sc, style)
    assert 0 < plan.duration <= 20 * 1.25, plan.duration  # fit pass + planner pacing overhead
    assert sc.hook == "Why is the sea blue?"  # the hook is never trimmed
    # a script that already fits keeps every beat
    short = _json.dumps({"title": "Sea light", "hook": "Why is the sea blue?",
                         "sections": [{"text": "Water absorbs red light."}], "cta": "",
                         "description": "", "hashtags": []})
    class LLM2:
        def complete(self, p, json_mode=False): return short
    sc2 = ScriptService(LLM2()).generate(req)
    assert len(sc2.sections) == 1


def test_captions(style):
    w = proportional("alpha beta gamma delta epsilon", 0, 2.5)
    assert len(w) == 5 and w[0].start == 0 and abs(w[-1].end - 2.5) < 1e-6
    assert "-->" in to_srt(w)
    assert sum(len(g) for g in caption_groups(w)) == 5


def test_safety(tmp_path):
    with pytest.raises(UnsafeInput):
        validate_url("http://127.0.0.1/x")
    with pytest.raises(UnsafeInput):
        validate_url("file:///etc/passwd")
    with pytest.raises(UnsafeInput):
        safe_join(tmp_path, "..", "etc")
    assert safe_join(tmp_path, "a", "b").is_relative_to(tmp_path.resolve())
    assert "/" not in safe_name("../../evil name.png")


def test_db_wal_and_job_lifecycle(tmp_path):
    db = Database(tmp_path / "t.db")
    assert db.journal_mode().lower() == "wal"
    pid = db.create_project("t", {}, str(tmp_path))
    jm = JobManager(db, 1)
    calls = {"n": 0}

    def ok(params, ctx):
        ctx.progress("x", 0.5, "half")
        calls["n"] += 1

    def boom(params, ctx):
        raise RuntimeError("nope")

    jm.register("ok", ok)
    jm.register("boom", boom)
    j = jm.wait(jm.submit(pid, "ok", {}), 20)
    assert j["status"] == "done" and calls["n"] == 1
    b = jm.wait(jm.submit(pid, "boom", {}, max_attempts=1), 20)
    assert b["status"] == "failed" and "nope" in b["error"]
    assert jm.retry(b["id"])
    # persistence: a new manager over the same DB sees the history
    assert len(Database(tmp_path / "t.db").list_jobs(pid)) >= 2


def test_title_layout_short_title_keeps_two_full_size_lines(style):
    from app.services.hyperframes.builder import title_layout
    lay = title_layout("Moon dust", style.canvas, style)
    assert lay["lines"] == ["Moon dust"] or len(lay["lines"]) <= 2
    assert lay["font_px"] == int(style.typography["display"]["title_px"])


def test_title_layout_long_title_never_overlaps_subtitle_or_date(style):
    from app.services.hyperframes.builder import title_layout
    headline = "The army goat who became a general and led an entire nation to glory"
    lay = title_layout(headline, style.canvas, style)
    tl = style.layouts["title"]
    top = style.canvas["height"] * tl["title_y"]
    bottom = top + len(lay["lines"]) * lay["line_h"]
    sub_y = style.canvas["height"] * tl["subtitle_y"]
    assert bottom <= sub_y, f"title block bottom {bottom} overlaps subtitle row {sub_y}"
    assert len(lay["lines"]) >= 2  # the long title really did wrap
    # no line can be wider than the safe frame at the chosen font size
    usable = style.canvas["width"] - 2 * style.canvas["safe_margin_px"]
    assert all(len(ln) * 0.56 * lay["font_px"] <= usable + 8 for ln in lay["lines"])
