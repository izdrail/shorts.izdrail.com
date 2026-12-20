"""Shorts integration tests, using an MP4 fixture created locally by FFmpeg."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.config import get_settings, reset_settings
from app.main import create_app
from app.services.media.generated_video import prepare_scene_video, probe
from app.services.media.ltx_client import LocalVideoClient, VideoBackendError
from tests.conftest import login


@pytest.fixture
def clip(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg is required")
    path = tmp_path / "ltx-fixture.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=288x512:rate=24",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "2.04", "-c:v", "libx264", "-c:a", "aac", str(path)], check=True, timeout=25)
    return path


def configured(monkeypatch, tmp_path, enabled=True):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "studio"))
    if enabled:
        monkeypatch.setenv("VIDEO_GENERATION_URL", "http://ltx:8094")
        monkeypatch.setenv("VIDEO_GENERATION_TOKEN", "test-token-not-a-real-secret-for-ltx")
    else:
        monkeypatch.delenv("VIDEO_GENERATION_URL", raising=False)
    reset_settings()
    return get_settings()


def test_disabled_is_additive(monkeypatch, tmp_path):
    configured(monkeypatch, tmp_path, False)
    c = login(TestClient(create_app()))
    assert c.get("/video-generation").status_code == 404
    assert "AI Video" not in c.get("/library").text


def test_video_paths_are_private_imported_once_and_not_deleted_with_images(monkeypatch, tmp_path, clip):
    configured(monkeypatch, tmp_path)
    from app.api import video_generation
    calls = []
    job = "a" * 32
    class Stub(LocalVideoClient):
        def health(self): return {"ready": True}
        def capabilities(self): return {"modes": ["text-to-video"]}
        def start(self, p, key):
            calls.append((p, key))
            return {"id": job, "status": "queued", "stage": "queued"}
        def fetch(self, jid, target):
            calls.append(jid)
            shutil.copyfile(clip, target)
    monkeypatch.setattr(video_generation, "LocalVideoClient", Stub)
    app = create_app()
    c = TestClient(app)
    base = "/api/video-generation"
    assert c.get(base + "/health").status_code == 401
    c = login(c)
    html = c.get("/video-generation")
    assert html.status_code == 200 and "288×512" in html.text and "10 seconds" in html.text
    req = {"prompt": "yellow duck", "request_id": job, "audio": True}
    assert c.post(base + "/jobs", json=req, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert c.post(base + "/jobs", json={**req, "image": "x"}).status_code == 422
    assert c.post(base + "/jobs", json=req).status_code == 202
    assert calls[0][1] == job and calls[0][0]["prompt"] == "yellow duck"
    assert c.post(base + "/jobs", json={**req, "profile": "vertical-10s"}).status_code == 202
    assert calls[-1][0]["profile"] == "vertical-10s"
    target = base + f"/jobs/{job}/import"
    a = c.post(target, json={"title": "Duck preview"}).json()
    b = c.post(target, json={"title": "Duplicate"}).json()
    assert a["id"] == b["id"] and a["kind"] == "video"
    assert 'Duck preview' in c.get('/library?src=video').text
    assert c.get('/media/' + a['id']).headers['Content-Type'] == 'video/mp4'
    assert c.get('/media/' + a['id'] + '/poster').headers['Content-Type'] == 'image/jpeg'
    assert not app.state.ctx.pipeline.lib.search("duck")
    assert app.state.ctx.pipeline.lib.search("duck", include_video=True)[0][1]["kind"] == "video"
    pic=tmp_path/"duck_image.jpg";Image.new("RGB",(480,480),"orange").save(pic)
    im=app.state.ctx.pipeline.lib.add(pic,source="upload",title="plain image")
    assert c.post('/library/clear',data={'confirm':'yes','scope':'all','include_used':'true'},follow_redirects=False).status_code==303
    assert c.get('/media/'+im['id']).status_code==404
    assert c.get('/media/'+a['id']).status_code==200

    # Integrated projects belong to their own Studio, not this legacy write route.
    db = app.state.ctx.db
    monkeypatch.setattr(db, 'get_project', lambda pid: {'id': pid, 'owner': 'trending-studio'})
    calls_before = len(calls)
    assert c.get(base + '/project-scenes/managed').status_code == 409
    assert c.post(target, json={'project_id': 'managed', 'scene_id': 's01'}).status_code == 409
    assert len(calls) == calls_before


def test_client_never_follows_redirect_or_uses_wrong_job_id():
    hits=[]
    def mock(req):
        hits.append(req.url)
        return httpx.Response(302, headers={"Location": "https://example.invalid/"})
    c=LocalVideoClient("http://ltx:8094/", "private-token-only-for-inference-engine-tests", httpx.MockTransport(mock))
    with pytest.raises(VideoBackendError) as e:
        c.health()
    assert e.value.code == 502 and [str(u) for u in hits] == ['http://ltx:8094/health']
    with pytest.raises(VideoBackendError) as e:
        c.status('../health')
    assert e.value.code == 404 and len(hits) == 1


def test_scene_video_keeps_broll_but_does_not_mix_native_audio(clip, tmp_path):
    assert probe(clip)["has_audio"]
    out = tmp_path / "scene.mp4"
    prepare_scene_video(clip, out, 3.5)
    assert probe(out)["duration_seconds"] == pytest.approx(3.5, abs=.08)
    assert not probe(out)["has_audio"]
