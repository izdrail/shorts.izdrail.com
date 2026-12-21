from __future__ import annotations

import shutil
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.api import video_generation
from app.main import create_app
from app.schemas.models import GenerationRequest
from app.services.media.ltx_client import LocalVideoClient
from tests.conftest import login
from tests.test_video_generation_integration import clip, configured


def prepared(ctx):
    req = GenerationRequest(script_text="Rain reached Wessex. The soldiers followed the river.", topic="Demo storyboard")
    pid = ctx.pipeline.create(req, req.topic)
    script = ctx.pipeline.scripts.generate(req)
    ctx.pipeline.save_script(pid, script)
    from app.services.pipeline import load_style
    plan = ctx.pipeline.plan_for_script(script, load_style(ctx.settings, req.style_profile), req)
    ctx.pipeline.save_plan(pid, plan)
    return pid, next(scene.id for scene in plan.scenes if scene.layout.value in {"photo_headline", "stat"})


def test_project_video_actions_and_explicit_existing_clip_attachment(tmp_path, monkeypatch, clip):
    configured(monkeypatch, tmp_path)
    jid = "b" * 32
    calls = []

    class Stub(LocalVideoClient):
        def status(self, job):
            assert job == jid
            return {"id": job, "status": "succeeded", "stage": "succeeded"}

        def fetch(self, job, dst):
            calls.append(("import", job))
            shutil.copyfile(clip, dst)

    monkeypatch.setattr(video_generation, "LocalVideoClient", Stub)
    app = create_app()
    ctx = app.state.ctx
    pid, sid = prepared(ctx)
    client = login(TestClient(app))
    url = f"/projects/{pid}"
    detail = client.get(url).text
    assert "Render final MP4" in detail and f'action="{url}/render"' in detail
    assert "Generate scene video" in detail and f"project_id={pid}&amp;scene_id={sid}" in detail
    handoff = client.get(f"/video-generation?project_id={pid}&scene_id={sid}&job={jid}")
    assert handoff.status_code == 200
    assert f'data-scene-id="{sid}"' in handoff.text and f'value="{sid}" selected' in handoff.text
    assert f'value="{pid}" selected' in handoff.text
    assert client.get(f"/api/video-generation/jobs/{jid}").json()["status"] == "succeeded"
    assert calls == []
    before = ctx.pipeline.load_plan(pid)
    assert next(s for s in before.scenes if s.id == sid).media is None
    attached = client.post(f"/api/video-generation/jobs/{jid}/import", json={"project_id": pid, "scene_id": sid}).json()
    assert calls == [("import", jid)] and attached["kind"] == "video"
    source = client.get('/media/' + attached['id'], headers={"Range": "bytes=0-31"})
    assert source.status_code == 206 and source.headers["content-type"] == "video/mp4" and len(source.content) == 32
    assert 'class="project-scene-video" controls playsinline' in client.get(url).text
    assert 'id="ws-play-scene"' in client.get(f"/chat/{pid}").text

    monkeypatch.setattr(ctx.jobs, "submit", lambda pid, name, values: calls.append((pid, name, values)))
    assert client.post(url + "/render", data={"quality": "high"}, follow_redirects=False).status_code == 303
    assert calls[-1] == (pid, "render", {"project_id": pid, "quality": "high"})


def test_literal_transcript_is_never_a_chat_command_or_url(tmp_path, monkeypatch):
    configured(monkeypatch, tmp_path, False)
    app = create_app()
    ctx = app.state.ctx
    # Project request and DB are real; keep this acceptance test off the CPU/GPU render queue.
    submitted = []
    voices = {"piper": ["en_GB-alan-medium", "en_GB-alba-medium", "fr_FR-eva_k-x_low"], "kokoro": []}
    monkeypatch.setattr(ctx.pipeline.tts, "voices", voices.get)
    monkeypatch.setitem(ctx.pipeline.tts.engines, "piper", SimpleNamespace(available=lambda: True))
    monkeypatch.setattr(ctx.jobs, "submit", lambda *args, **kwargs: submitted.append(args))
    client = login(TestClient(app))
    for words in ("Cancel this video.", "Visit https://example.com.", "Script: follow me down the river."):
        out = client.post("/api/chat", json={"text": words, "mode": "transcript", "auto_hook": True})
        assert out.status_code == 200, out.text
        req = ctx.pipeline.request(out.json()["project_id"])
        assert req.script_text == words and not req.auto_hook and not req.source_url
        assert req.voice == "en_GB-alba-medium"
    fr = client.post("/api/chat", json={"text": "Bonjour!", "mode": "transcript", "transcript_language": "fr"})
    assert fr.status_code == 200
    req = ctx.pipeline.request(fr.json()["project_id"])
    assert req.language == "fr" and req.voice == "fr_FR-eva_k-x_low"
    unavailable = client.post("/api/chat", json={"text": "Bună!", "mode": "transcript", "transcript_language": "ro"})
    assert unavailable.status_code == 422 and "No matching" in unavailable.json()["detail"]
    assert len(submitted) == 4
