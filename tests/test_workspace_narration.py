from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.main import create_app
from app.services.voice.workspace_narration import NARRATION_JOB, narration_revision
from tests.conftest import login
from tests.test_chat import ToneEngine, idle
from tests.test_shorts_video_workspace import prepared
from tests.test_video_generation_integration import configured


HEADERS = {"X-Shorts-Workspace": "1"}


@pytest.fixture
def studio(tmp_path, monkeypatch):
    configured(monkeypatch, tmp_path, False)
    app = create_app()
    ctx = app.state.ctx
    pl = ctx.pipeline
    engine = ToneEngine()
    monkeypatch.setitem(pl.tts.engines, "piper", engine)
    monkeypatch.setitem(pl.tts.engines, "kokoro", SimpleNamespace(available=lambda: False))
    monkeypatch.setitem(pl.tts.engines, "coqui", SimpleNamespace(available=lambda: False))
    monkeypatch.setattr(pl.transcriber, "transcribe", lambda _: [])
    pid, sid = prepared(ctx)
    # Leave a scene's artwork and a previous export on disk. They must survive voice writes byte for byte.
    art = tmp_path / "wessex.png"
    Image.new("RGB", (420, 480), "red").save(art)
    pic = pl.lib.add(art, source="upload", title="Existing artwork")
    pl.replace_asset(pid, sid, pic["id"])
    plan = pl.voice(pid, pl.load_plan(pid), pl.request(pid))
    pl.save_plan(pid, plan)
    pl.db.update_project(pid, status="done")
    (pl.pdir(pid) / "final.mp4").write_bytes(b"previous export")
    # Any accidental image generation or render should fail the test, immediately.
    monkeypatch.setattr(pl, "media", lambda *a, **k: pytest.fail("narration edit must not generate media"))
    monkeypatch.setattr(pl, "render", lambda *a, **k: pytest.fail("narration edit must not render a video"))
    engine.calls.clear()
    client = login(TestClient(app))
    yield client, ctx, pid, sid, engine
    ctx.jobs.pool.shutdown(wait=True, cancel_futures=True)


def state_args(client, pid, sid):
    state = client.get(f"/api/chat/{pid}").json()["workspace"]
    scene = next(s for s in state["scenes"] if s["id"] == sid)
    return state, scene


def post(client, pid, sid, revision, text, headers=HEADERS):
    return client.post(f"/api/chat/{pid}/workspace/scenes/{sid}/narration", json={"revision": revision,"text": text}, headers=headers)


def test_changed_line_only_updates_voice_script_and_captions(studio):
    client, ctx, pid, sid, engine = studio
    pl = ctx.pipeline
    before, scene = state_args(client,pid,sid)
    plan_before = pl.load_plan(pid)
    folder = pl.pdir(pid)
    old_audio = (folder / "tmp/voice.wav").read_bytes()
    text = "At dawn, the soldiers walked steadily across the river and climbed the bank."
    out = post(client,pid,sid,scene["narration_revision"],text)
    assert out.status_code == 202, out.text
    idle(ctx,pid)
    assert ctx.db.get_job(out.json()["id"])["status"] == "done"
    assert engine.calls == [(text, pl.request(pid).voice)]
    assert ctx.db.list_jobs(pid)[0]["kind"] == NARRATION_JOB
    after, updated = state_args(client,pid,sid)
    assert updated["narration"] == text and updated["narration_revision"] != scene["narration_revision"]
    assert after["narration_job"]["status"] == "done" and after["narration_job"]["scene_id"] == sid
    assert after["voice_url"] != before["voice_url"]
    assert after["previous_export_url"] and (folder / "final.mp4").read_bytes() == b"previous export"
    assert (folder / "tmp/voice.wav").read_bytes() != old_audio
    assert "soldiers" in (folder / "captions.srt").read_text()
    assert text in pl.load_script(pid).narration and text in pl.request(pid).script_text
    assert ctx.db.get_project(pid)["status"] == "ready"
    plan_after = pl.load_plan(pid)
    assert plan_after.opening_hook == plan_before.opening_hook
    for old,new in zip(plan_before.scenes,plan_after.scenes):
        assert old.id == new.id and old.media == new.media and old.ai_prompt == new.ai_prompt
        if old.id != sid:
            assert old.narration == new.narration
    assert post(client,pid,sid,scene["narration_revision"],"Stale edit").status_code == 409
    assert post(client,pid,sid,updated["narration_revision"],text).json() == {"status":"unchanged"}
    assert len(ctx.db.list_jobs(pid)) == 1


def test_missing_untouched_clip_fails_before_synthesis_and_keeps_files(studio):
    client, ctx, pid, sid, engine = studio
    pl = ctx.pipeline
    _, scene = state_args(client,pid,sid)
    req, old = pl.request(pid), pl.load_plan(pid)
    untouched = next(s for s in old.scenes if s.id != sid)
    path = pl.tts.cached(untouched.narration, engine=req.tts_engine, voice=req.voice, language=req.language, speed=req.voice_speed)
    path.unlink()
    prior = (pl.pdir(pid) / "tmp/voice.wav").read_bytes()
    out = post(client,pid,sid,scene["narration_revision"],"We crossed at dawn.")
    assert out.status_code == 202
    idle(ctx,pid)
    after, same = state_args(client,pid,sid)
    assert after["narration_job"]["status"] == "failed" and "unchanged narration clips" in after["narration_job"]["error"]
    assert same["narration"] == scene["narration"] and engine.calls == []
    assert (pl.pdir(pid) / "tmp/voice.wav").read_bytes() == prior


def test_denies_cross_site_managed_stale_or_active_edits(studio):
    client, ctx, pid, sid, _ = studio
    plan, req=ctx.pipeline.load_plan(pid),ctx.pipeline.request(pid)
    text="This is a new line."
    rev=narration_revision(next(s for s in plan.scenes if s.id==sid),req)
    url=f"/api/chat/{pid}/workspace/scenes/{sid}/narration"
    client.cookies.clear()
    assert client.post(url,json={"revision":rev,"text":text},headers=HEADERS).status_code==401
    login(client)
    assert post(client,pid,sid,rev,text,{}).status_code==403
    assert post(client,pid,sid,rev,text,{**HEADERS,"Sec-Fetch-Site":"same-site"}).status_code==403
    assert post(client,pid,sid,rev," ").status_code==422
    assert post(client,pid,sid,"0"*64,text).status_code==409
    ctx.db.update_project(pid,owner="integration-test")
    assert post(client,pid,sid,rev,text).status_code==409
    assert ctx.db.list_jobs(pid)==[]
    ctx.db.update_project(pid,owner="")
    other=ctx.db.create_job(pid,"render",{})
    assert post(client,pid,sid,rev,text).status_code==409
    assert [j["id"] for j in ctx.db.list_jobs(pid)]==[other]


def test_publish_failure_restores_voice_project_and_subtitles(studio, monkeypatch):
    client, ctx, pid, sid, _ = studio
    folder=ctx.pipeline.pdir(pid)
    paths=[folder/p for p in ("tmp/voice.wav", "captions.srt", "script.json", "scene_plan.json", "final.mp4")]
    before={p:p.read_bytes() for p in paths}
    row=ctx.db.get_project(pid)
    _, scene=state_args(client,pid,sid)
    replace=Path.replace

    def simulated_error(source, target):
        if source.name=="script.json" and source.parent.name.startswith("narration-edit-"):
            raise OSError("fixture write failure")
        return replace(source,target)

    monkeypatch.setattr(Path,"replace",simulated_error)
    result=post(client,pid,sid,scene["narration_revision"],"The soldiers crossed at sunrise.")
    assert result.status_code==202
    idle(ctx,pid)
    assert ctx.db.get_job(result.json()["id"])["status"]=="failed"
    assert {p:p.read_bytes() for p in paths}==before
    assert ctx.db.get_project(pid)==row
