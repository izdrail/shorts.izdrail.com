"""Offline: real v3 create, stored plan, and same-job retry; no GPU or providers."""
import io

import pytest
import requests
from PIL import Image

from app.config import reset_settings
from app.jobs.manager import IMAGE_CAPACITY_HOLD
from app.schemas.models import Scene, ScenePlan, Script
from tests.test_integrate import AUTH, TOKEN, create_headers, news_body

MODEL = "hyper-sd15-8step-cfg"


@pytest.mark.parametrize("unavailable", [503, 429, 400, 302, 204, requests.Timeout, b"gpu capacity unavailable", b"gpu busy (insufficient free VRAM)"])
def test_news_image_capacity_hold_reuses_job_and_first_image(tmp_path, monkeypatch, unavailable):
    from fastapi.testclient import TestClient
    from app.main import create_app
    from app.services.media import safety
    from app.services import pipeline

    for name, value in {"DATA_DIR": str(tmp_path), "SHORTS_API_TOKEN": TOKEN, "IMAGE_BACKEND": "remote",
                        "IMAGE_API_URL": "https://image.invalid/api/image", "IMAGE_API_KEY": "fixture",
                        "IMAGE_API_MODEL": MODEL}.items():
        monkeypatch.setenv(name, value)
    reset_settings()
    app = create_app()
    ctx = app.state.ctx
    script_calls, image_calls = [], []
    def script(req, source, **kwargs):
        script_calls.append(source)
        return Script(title=req.topic, hook="Rain gardens reduce runoff.", sections=[])

    def plan(*_a, **_kw):
        return ScenePlan(duration=12, scenes=[
            Scene(id=f"s{i}", index=i, start=4 * i, end=4 * (i+1), narration="Council approves new rain gardens",
                  search_query="rain gardens", ai_prompt=f"scene {i} garden") for i in range(3)])

    buf = io.BytesIO()
    Image.new("RGB", (12, 12), "green").save(buf, "PNG")
    def response(status):
        r = requests.Response()
        r.status_code = status
        r._content = buf.getvalue() if status == 200 else b"{}"
        return r

    def remote(url, *, json, **_kwargs):
        assert url == "https://image.invalid/api/image"
        assert _kwargs["allow_redirects"] is False
        image_calls.append(json)
        assert json["model"] == MODEL  # never permit default or CPU fallback
        if len(image_calls) == 2:
            if isinstance(unavailable, type):
                raise unavailable()
            if isinstance(unavailable, bytes):
                held = response(503)
                held._content = unavailable
                return held
            return response(unavailable)
        return response(200)

    monkeypatch.setattr(ctx.pipeline.scripts, "generate", script)
    monkeypatch.setattr(ctx.pipeline, "voice", lambda _, plan, *__: plan)
    monkeypatch.setattr(pipeline, "plan_scenes", plan)
    monkeypatch.setattr(safety, "validate_url", lambda u: u)
    monkeypatch.setattr(requests, "get", lambda *_a, **_kw: response(200))
    monkeypatch.setattr(requests, "post", remote)
    client = TestClient(app)
    headers = create_headers()
    try:
        created = client.post("/api/integrate/v3/news-shorts", json=news_body(), headers=headers)
        assert created.status_code == 201, created.text
        pid = created.json()["project_id"]
        state_url = created.json()["state_url"]
        ctx.jobs.join(timeout=10)
        blocked = client.get(state_url, headers=AUTH).json()
        jid = blocked["job"]["id"]
        assert blocked["job"]["status"] == "failed"
        assert blocked["job"]["stage"] == "media"
        assert blocked["job"]["error"] == IMAGE_CAPACITY_HOLD
        assert blocked["job"]["attempts"] == 1
        if isinstance(unavailable, bytes):
            log = ctx.db.get_job(jid)["log"]
            expected = "capacity could not be verified" if b"unavailable" in unavailable else "reported insufficient free memory"
            assert expected in log
        assert len(image_calls) == 2 and len(script_calls) == 1
        original = ctx.pipeline.load_plan(pid).scenes[0].media.asset_id
        assert len(ctx.db.list_projects()) == 1
        replayed = client.post("/api/integrate/v3/news-shorts", json=news_body(), headers=headers)
        assert replayed.json()["project_id"] == pid and len(image_calls) == 2
        retry = client.post(f"/api/integrate/v3/projects/{pid}/retry", headers=AUTH)
        assert retry.status_code == 200, retry.text
        ctx.jobs.join(timeout=10)
        ready = client.get(state_url, headers=AUTH).json()
        assert ready["job"]["id"] == jid
        assert ready["job"]["status"] == "done" and ready["status"] == "ready"
        assert ctx.pipeline.load_plan(pid).scenes[0].media.asset_id == original
        assert len(image_calls) == 4 and len(script_calls) == 1
        assert not ctx.pipeline.integration_imagegen.backends[0].hold_on_unavailable
        assert not ctx.pipeline.imagegen.backends[0].hold_on_unavailable
    finally:
        ctx.jobs.pool.shutdown(wait=True)
        reset_settings()


def test_legacy_backend_keeps_previous_503_fallback(monkeypatch):
    from app.services.media import safety
    from app.services.media.imagegen import RemoteBackend

    submitted = []
    def remote(_url, *, json, **_kwargs):
        submitted.append(json)
        result = requests.Response()
        result.status_code = 503 if len(submitted) == 1 else 200
        result._content = b"synthetic image"
        return result

    monkeypatch.setattr(safety, "validate_url", lambda u: u)
    monkeypatch.setattr(requests, "post", remote)
    backend = RemoteBackend("https://image.invalid/api/image", "fixture", model=MODEL)
    assert backend.generate("scene", 512, 512, 1) == b"synthetic image"
    assert submitted[0]["model"] == MODEL and "model" not in submitted[1]
    assert backend.model == "stabilityai/sd-turbo"
