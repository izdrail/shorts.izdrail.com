"""Integration API: scoped bearer auth, ownership, create-from-news, state polling."""
from app.jobs.manager import IMAGE_CAPACITY_HOLD
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.config import reset_settings

def v3(state_base: str) -> str:
    return state_base.replace("/api/integrate/", "/api/integrate/v3/", 1)


TOKEN = "test-integration-token-0123456789abcdef"
AUTH = {"authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SHORTS_API_TOKEN", TOKEN)
    reset_settings()
    from app.main import create_app
    return TestClient(create_app())


def news_body(**over):
    body = {"headline": "Council approves new rain gardens",
            "description": "The city council approved 40 new rain gardens after a three-hour debate.",
            "source_url": "https://news.example/rain-gardens",
            "source_name": "Example News",
            "published_at": "2026-12-15"}
    body.update(over)
    return body


def create_headers():
    return {**AUTH, "Idempotency-Key": str(uuid4())}


def test_bearer_token_is_required(client):
    assert client.post("/api/integrate/v3/news-shorts", json=news_body()).status_code == 401
    assert client.get("/api/integrate/projects/x/state").status_code == 401
    assert client.post("/api/integrate/v3/news-shorts", json=news_body(), headers=AUTH).status_code == 422
    assert client.post("/api/integrate/v3/news-shorts", json=news_body(),
                       headers={"authorization": "Bearer nope"}).status_code == 401


def test_browser_session_cannot_use_integration_routes(client):
    from tests.conftest import login
    login(client)
    response = client.get("/api/integrate/projects/no-project/state")
    assert response.status_code == 401
    assert response.headers["cache-control"] == "no-store"
    assert client.get("/api/integrate/projects/no-project/state", headers=AUTH).status_code == 404


def test_bearer_reaches_only_the_integration_surface(client):
    """The token must not become a blanket admin session on any legacy route."""
    for method, path in (("get", "/"), ("get", "/classic"), ("get", "/settings"), ("get", "/voices"),
                         ("get", "/library"), ("get", "/api/chat/projects"), ("get", "/api/queue"),
                         ("post", "/api/chat"), ("post", "/projects"), ("post", "/settings"),
                         ("get", "/files/anything/final.mp4"), ("post", "/clear-projects")):
        r = getattr(client, method)(path, headers=AUTH, follow_redirects=False)
        assert r.status_code in (401, 303), f"{method} {path} -> {r.status_code}"
        if r.status_code == 303:  # browser-style redirect to /login, never the content
            assert "/login" in r.headers["location"]


def test_create_from_news_uses_existing_pipeline_and_jobs(client):
    r = client.post("/api/integrate/v3/news-shorts", json=news_body(), headers=create_headers())
    assert r.status_code == 201, r.text
    pid = r.json()["project_id"]
    assert r.json()["job"] == "prepare"  # default: stop after prepare so the script can be reviewed
    st = client.get(f"/api/integrate/projects/{pid}/state", headers=AUTH)
    assert st.status_code == 200
    data = st.json()
    assert data["title"].startswith("Council approves")
    assert [s["name"] for s in data["stages"]] == ["script", "plan", "voice", "captions", "media",
                                                   "compose", "check", "qa", "render", "finalize"]
    import json
    from app.config import get_settings
    from app.database.db import Database
    db = Database(get_settings().db_path)
    row = db.get_project(pid)
    assert row["owner"] == "integration"
    req = json.loads(row["request"])
    assert req["source_url"] == "https://news.example/rain-gardens"
    assert req["source_name"] == "Example News"
    assert "Council approves new rain gardens" in req["source_text"]
    assert "three-hour debate" in req["source_text"]
    assert "Original article: https://news.example/rain-gardens" in req["source_text"]
    assert req["tts_engine"] == "piper" and req["voice"] == "en_GB-alba-medium"
    assert req["image_style"] == "photo"
    assert req["published_at"] == "2026-12-15"  # carried into metadata.json at finalize


def test_news_auto_render_cannot_bypass_illustration_review(client):
    r = client.post("/api/integrate/v3/news-shorts", json=news_body(auto_render=True), headers=create_headers())
    assert r.status_code == 422
    assert not client.app.state.ctx.db.list_projects()


def test_headline_is_required(client):
    assert client.post("/api/integrate/v3/news-shorts", json=news_body(headline=""), headers=create_headers()).status_code == 422


def test_links_are_rejected_so_the_fetch_path_stays_off(client):
    r = client.post("/api/integrate/v3/news-shorts",
                    json=news_body(description="See https://evil.example/story for details"), headers=create_headers())
    assert r.status_code == 422
    r = client.post("/api/integrate/v3/projects", json={"text": "make a short from https://news.example/x"}, headers=create_headers())
    assert r.status_code == 422
    pid = client.post("/api/integrate/v3/news-shorts", json=news_body(), headers=create_headers()).json()["project_id"]
    r = client.post(f"/api/integrate/v3/projects/{pid}/messages", json={"text": "use https://evil.example/img.jpg"},
                    headers=AUTH)
    assert r.status_code == 422


def test_unknown_styles_are_rejected(client):
    assert client.post("/api/integrate/v3/news-shorts", json=news_body(video_style="../../etc/passwd"),
                       headers=AUTH).status_code == 422
    assert client.post("/api/integrate/v3/news-shorts", json=news_body(image_style="nope"), headers=create_headers()).status_code == 422


def test_integration_cannot_touch_browser_created_projects(client):
    """A project created through the browser session (owner '') is invisible to the bearer."""
    from tests.conftest import TEST_PASSWORD, login
    login(client)
    r = client.post("/projects", data={"topic": "browser project", "offline": "true"}, follow_redirects=False)
    assert r.status_code == 303
    pid = r.headers["location"].rsplit("/", 1)[-1]
    for method, path in (("get", f"/api/integrate/projects/{pid}/state"),
                         ("post", f"/api/integrate/v3/projects/{pid}/render"),
                         ("post", f"/api/integrate/v3/projects/{pid}/retry"),
                         ("post", f"/api/integrate/v3/projects/{pid}/cancel"),
                         ("post", f"/api/integrate/v3/projects/{pid}/messages"),
                         ("get", f"/api/integrate/projects/{pid}/files/final.mp4"),
                         ("get", f"/api/integrate/projects/{pid}/export")):
        kw = {"json": {"text": "x"}} if method == "post" and "messages" in path else {}
        if path.endswith("/render"):
            kw = {"json": {"draft_revision": "a" * 64}}
        r = getattr(client, method)(path, headers=AUTH, **kw)
        assert r.status_code == 404, f"{method} {path} -> {r.status_code}"


def test_file_endpoint_serves_fixed_types_only(client):
    pid = client.post("/api/integrate/v3/news-shorts", json=news_body(), headers=create_headers()).json()["project_id"]
    assert client.get(f"/api/integrate/projects/{pid}/files/../studio.db", headers=AUTH).status_code in (404, 422)
    assert client.get(f"/api/integrate/projects/{pid}/files/final.mp4", headers=AUTH).status_code == 404  # not rendered
    assert client.get(f"/api/integrate/projects/{pid}/export", headers=AUTH).status_code == 404


def test_prepare_prefers_supplied_source_text_over_fetching_the_link(tmp_path, monkeypatch):
    """A supplied headline+description must drive the script even when the article URL is unreachable."""
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    reset_settings()
    from app.config import get_settings
    from app.database.db import Database
    from app.schemas.models import GenerationRequest
    from app.services.pipeline import Pipeline

    class FakeScripts:
        def generate(self, req, source_text):
            from app.schemas.models import Beat, Script
            assert "supplied summary" in source_text  # the caller's text, not a fetched page
            return Script(title=req.topic, hook="Hook line", sections=[Beat(text="Beat one")],
                          description="")

    s = get_settings()
    db = Database(s.db_path)
    pl = Pipeline(s, db, scripts=FakeScripts())
    req = GenerationRequest(topic="Story", source_url="https://unreachable.example/article",
                            source_text="Story\n\nsupplied summary", source_name="Example News")
    pid = pl.create(req, "Story")

    def no_fetch(*a, **k):  # the link must never be fetched when text was supplied
        raise AssertionError("source_url was fetched despite supplied source_text")

    pl._read_link = no_fetch
    try:
        pl.prepare(pid)
    except Exception as exc:  # later stages (voice/media) may legitimately fail without TTS/network
        assert "fetch" not in str(exc).lower()
    script = pl.load_script(pid)
    assert script is not None
    assert "Source: Example News (https://unreachable.example/article)" in script.description


def test_files_endpoint_supports_range_and_416(client):
    from pathlib import Path
    from app.schemas.models import GenerationRequest
    ctx = client.app.state.ctx
    pid = ctx.pipeline.create(GenerationRequest(topic="Range test"), owner="integration")
    d = Path(ctx.db.get_project(pid)["dir"])
    (d / "final.mp4").write_bytes(b"0123456789")
    ctx.db.update_project(pid, status="done")
    jid = ctx.db.create_job(pid, "render", {})
    ctx.db.update_job(jid, status="done", stage="done")
    from app.services.integration_outputs import publish
    publish(d, jid)
    incoming = d / "temporary.mp4"
    incoming.write_bytes(b"replacement output")
    incoming.replace(d / "final.mp4")  # an immutable response must keep the already-completed render bytes
    r = client.get(f"/api/integrate/projects/{pid}/files/final.mp4", headers={**AUTH, "range": "bytes=2-5"})
    assert r.status_code == 206 and r.content == b"2345"
    assert r.headers["content-range"] == "bytes 2-5/10"
    r = client.get(f"/api/integrate/projects/{pid}/files/final.mp4", headers={**AUTH, "range": "bytes=50-60"})
    assert r.status_code == 416 and r.headers["content-range"] == "bytes */10"
    r = client.get(f"/api/integrate/projects/{pid}/files/final.mp4", headers=AUTH)
    assert r.status_code == 200 and r.content == b"0123456789"
    version = jid
    assert client.get(f"/api/integrate/projects/{pid}/state", headers=AUTH).json()["output_version"] == version
    # Open an earlier render after its mutable alias stops pointing at it.
    jid = ctx.db.create_job(pid, "prepare", {})
    ctx.db.update_job(jid, status="done", stage="done")
    assert client.get(f"/api/integrate/projects/{pid}/files/final.mp4", headers=AUTH).status_code == 404
    assert client.get(f"/api/integrate/projects/{pid}/export", headers=AUTH).status_code == 404
    assert not client.get(f"/api/integrate/projects/{pid}/state", headers=AUTH).json()["outputs"]["final.mp4"]
    r = client.get(f"/api/integrate/projects/{pid}/files/final.mp4?version={version}", headers={**AUTH, "range": "bytes=2-5"})
    assert r.status_code == 206 and r.content == b"2345"
    r = client.get(f"/api/integrate/projects/{pid}/export?version={version}", headers=AUTH)
    from io import BytesIO
    from zipfile import ZipFile
    assert ZipFile(BytesIO(r.content)).read("final.mp4") == b"0123456789"
    history = client.get(f"/api/integrate/projects/{pid}/history", headers=AUTH).json()["history"]
    assert [entry["output_version"] for entry in history] == [None, version]
    assert all("params" not in entry and "log" not in entry for entry in history)

    other = ctx.pipeline.create(GenerationRequest(topic="Other"), owner="integration")
    assert client.get(f"/api/integrate/projects/{other}/export?version={version}", headers=AUTH).status_code == 404


def test_scoped_chat_edits_are_draft_only(client):
    """Integration edits never start a render; the browser chat keeps edit-then-render."""
    import json
    from app.config import get_settings
    from app.database.db import Database
    pid = client.post("/api/integrate/v3/news-shorts", json=news_body(), headers=create_headers()).json()["project_id"]
    r = client.post(f"/api/integrate/v3/projects/{pid}/messages", json={"text": "make it shorter"}, headers=AUTH)
    assert r.status_code == 200, r.text
    db = Database(get_settings().db_path)
    actions = [a for a in db.actions(pid, states=("queued", "running", "done", "failed"))]
    assert actions, "the edit queued no action"
    args = actions[0]["args"]
    assert (args if isinstance(args, dict) else json.loads(args)).get("_draft_only") is True


def test_shared_library_intents_are_refused(client):
    """music_pick/library_asset reach shared libraries and must not run for integration callers."""
    from app.config import get_settings
    from app.database.db import Database
    pid = client.post("/api/integrate/v3/news-shorts", json=news_body(), headers=create_headers()).json()["project_id"]
    for text in ("use music track 3", "search the library for a rocket image", "set image model to sdxs",
                 "list my shorts", "delete this short", "duplicate this short"):
        r = client.post(f"/api/integrate/v3/projects/{pid}/messages", json={"text": text}, headers=AUTH)
        assert r.status_code == 200, text  # accepted as a message, but the intent is refused
    db = Database(get_settings().db_path)
    acts = [a for a in db.actions(pid, states=("queued", "running", "done", "failed"))]
    kinds = {a["kind"] for a in acts}
    assert not kinds & {"music_pick", "library_asset", "image_model", "delete_project", "duplicate"}, kinds
    # the refusal is explained in the chat, project-local context only
    msgs = db.messages(pid)
    assert any("isn't available through this channel" in m["text"] or "Not available through this channel" in m["text"]
               for m in msgs), [m["text"][:60] for m in msgs]


@pytest.mark.parametrize("field,value", [
    ("source_url", "javascript:alert(1)"),
    ("source_url", "https://user:pass@news.example/story"),
    ("source_url", "https://news.example:bad/story"),
    ("published_at", "2026-02-30"),
    ("published_at", "20261215"),
])
def test_invalid_news_provenance_rejected_before_queue(client, field, value):
    assert client.post("/api/integrate/v3/news-shorts", json=news_body(**{field: value}), headers=create_headers()).status_code == 422


@pytest.mark.parametrize("engine,voice", [("xtts", "my-clone"), ("auto", "my-clone"), ("piper", "not-a-catalog-voice")])
def test_integration_cannot_use_private_or_unknown_voices(client, engine, voice):
    response = client.post("/api/integrate/v3/news-shorts", json=news_body(tts_engine=engine, voice=voice), headers=create_headers())
    assert response.status_code == 422



def test_news_operation_replay_keeps_one_project_and_one_job(client):
    ctx = client.app.state.ctx
    headers = {**AUTH, "Idempotency-Key": str(uuid4())}
    url = "/api/integrate/v3/news-shorts"
    first = client.post(url, json=news_body(), headers=headers)
    again = client.post(url, json=news_body(), headers=headers)
    assert first.status_code == again.status_code == 201
    assert first.json() == again.json()
    pid = first.json()["project_id"]
    # Changing server defaults must not invalidate an already accepted caller payload.
    original = ctx.settings.piper_voice
    ctx.settings.piper_voice = "not-a-public-voice"
    try:
        assert client.post(url, json=news_body(), headers=headers).json() == first.json()
    finally:
        ctx.settings.piper_voice = original
    assert len(ctx.db.list_projects()) == len(ctx.db.list_jobs(pid)) == 1
    conflict = client.post(url, json=news_body(headline="A different story"), headers=headers)
    assert conflict.status_code == 409
    assert len(ctx.db.list_projects()) == len(ctx.db.list_jobs(pid)) == 1



def test_not_ready_draft_cannot_start_render(client):
    from app.schemas.models import GenerationRequest
    ctx = client.app.state.ctx
    pid = ctx.pipeline.create(GenerationRequest(topic="Draft only"), owner="integration")
    assert client.post(f"/api/integrate/v3/projects/{pid}/render", json={"draft_revision": "a" * 64}, headers=AUTH).status_code == 409
    assert ctx.db.list_jobs(pid) == []



def test_legacy_admin_cannot_change_integration_draft_or_jobs(client):
    from tests.conftest import login
    from app.schemas.models import GenerationRequest
    login(client)
    ctx = client.app.state.ctx
    pid = ctx.pipeline.create(GenerationRequest(topic="managed"), owner="integration")
    legacy = ctx.pipeline.create(GenerationRequest(topic="legacy"))
    jid = ctx.db.create_job(pid, "render", {"project_id": pid}, 1)
    ctx.db.update_job(jid, status="done")
    for path, data in ((f"/projects/{pid}/image-style", {"image_style": "photo"}),
                       (f"/projects/{pid}/script", {"text": "New narration."}),
                       (f"/projects/{pid}/render", {}), (f"/projects/{pid}/duplicate", {}),
                       (f"/projects/{pid}/delete", {"confirm": "yes"}),
                       (f"/projects/{pid}/stop", {}), (f"/jobs/{jid}/cancel", {}),
                       (f"/jobs/{jid}/retry", {}), (f"/jobs/{jid}/delete", {})):
        assert client.post(path, data=data, follow_redirects=False).status_code == 409, path
    assert client.post(f"/api/chat/{pid}/messages", json={"text": "render it"}).status_code == 409
    assert "Managed by Trending Shorts Studio" in client.get(f"/projects/{pid}").text
    assert "Managed by Trending Shorts Studio" in client.get(f"/chat/{pid}").text
    assert client.post("/queue/clear-finished", follow_redirects=False).status_code == 303
    assert ctx.db.get_job(jid)["status"] == "done"
    assert client.post("/clear-projects", data={"confirm": "yes"}, follow_redirects=False).status_code == 303
    assert ctx.db.get_project(pid) and not ctx.db.get_project(legacy)


def test_old_legacy_chat_action_is_blocked_before_execution(client):
    from app.schemas.models import GenerationRequest
    from app.services.chat.service import ChatError
    ctx = client.app.state.ctx
    chat = client.app.state.chat
    pid = ctx.pipeline.create(GenerationRequest(topic="managed"), owner="integration")
    aid = ctx.db.add_action(pid, "regenerate_all", {})
    with pytest.raises(ChatError, match="legacy edit"):
        chat.execute(pid, "regenerate_all", {}, None)
    chat.drain(pid)
    assert ctx.db.get_action(aid)["state"] == "cancelled"
    assert ctx.db.list_jobs(pid) == []



def test_render_requires_current_review_revision(client, monkeypatch):
    from app.schemas.models import GenerationRequest, ScenePlan, Script
    ctx = client.app.state.ctx
    pipe = ctx.pipeline
    pid = pipe.create(GenerationRequest(topic="Review"), owner="integration")
    ctx.db.update_project(pid, status="ready")
    pipe.save_plan(pid, ScenePlan(duration=4, scenes=[]))
    pipe.save_script(pid, Script(title="Old draft", hook="Original narration", sections=[]))
    base = f"/api/integrate/projects/{pid}"
    rev = client.get(base + "/state", headers=AUTH).json()["draft_revision"]
    assert isinstance(rev, str) and len(rev) == 64
    for payload in ({}, {"draft_revision": ""}, {"draft_revision": "a" * 63}):
        assert client.post(v3(base) + "/render", json=payload, headers=AUTH).status_code == 422
    assert client.post(v3(base) + "/render", headers=AUTH).status_code == 422
    pipe.save_script(pid, Script(title="New draft", hook="Revised narration", sections=[]))
    assert client.post(v3(base) + "/render", json={"draft_revision": rev}, headers=AUTH).status_code == 409
    assert ctx.db.list_jobs(pid) == []
    with pytest.raises(ValueError, match="Draft changed before rendering"):
        pipe.render(pid, revision=rev)
    accepted = client.get(base + "/state", headers=AUTH).json()["draft_revision"]
    submitted = []
    monkeypatch.setattr(ctx.jobs, "submit", lambda *args: submitted.append(args))
    assert client.post(v3(base) + "/render", json={"draft_revision": accepted}, headers=AUTH).status_code == 200
    assert submitted == [(pid, "render", {"project_id": pid, "quality": "standard", "revision": accepted})]


def test_receipt_tombstone_confirms_removed_state_but_unknown_project_is_404(client, monkeypatch):
    ctx = client.app.state.ctx
    monkeypatch.setattr(ctx.jobs, "dispatch_pending", lambda jid: False)
    h = create_headers()
    r = client.post("/api/integrate/v3/news-shorts", json=news_body(), headers=h)
    pid = r.json()["project_id"]
    ctx.db.delete_project_rows(pid)
    assert client.get(f"/api/integrate/projects/{pid}/state", headers=AUTH).status_code == 410
    assert client.get("/api/integrate/projects/missing/state", headers=AUTH).status_code == 404
    assert client.get(f"/api/integrate/creation-receipts/{h['Idempotency-Key']}", headers=AUTH).status_code == 410


def test_failed_dispatch_keeps_one_recoverable_job(client, monkeypatch):
    ctx = client.app.state.ctx
    fail = True
    def submit(fn, *args):
        if fail:
            raise RuntimeError("executor unavailable")
        from concurrent.futures import Future
        return Future()
    monkeypatch.setattr(ctx.jobs.pool, "submit", submit)
    h = create_headers()
    url = "/api/integrate/v3/news-shorts"
    created = client.post(url, json=news_body(), headers=h)
    pid = created.json()["project_id"]
    jobs = ctx.db.list_jobs(pid)
    assert len(jobs) == 1 and jobs[0]["stage"] == "waiting_dispatch"
    fail = False
    reread = client.get(f"/api/integrate/creation-receipts/{h['Idempotency-Key']}", headers=AUTH)
    assert reread.json()["project_id"] == pid and ctx.db.get_job(jobs[0]["id"])["stage"] == "waiting_dispatch"
    replay = client.post(url, json=news_body(), headers=h)
    assert replay.json() == created.json()
    assert [row["id"] for row in ctx.db.list_jobs(pid)] == [jobs[0]["id"]]
    assert ctx.db.get_job(jobs[0]["id"])["stage"] == "queued"



def test_worker_stale_revision_requires_review_without_retry(client):
    from app.schemas.models import GenerationRequest, ScenePlan, Script
    ctx = client.app.state.ctx
    pipe = ctx.pipeline
    pid = pipe.create(GenerationRequest(topic="Review"), owner="integration")
    ctx.db.update_project(pid, status="ready")
    pipe.save_plan(pid, ScenePlan(duration=4, scenes=[]))
    pipe.save_script(pid, Script(title="New draft", hook="Revised narration", sections=[]))
    job_id = ctx.jobs.submit(pid, "render", {"project_id": pid, "revision": "a" * 64})
    job = ctx.jobs.wait(job_id, timeout=5)
    assert (job["status"], job["stage"], job["attempts"]) == ("failed", "needs_review", 1)
    assert client.post(f"/api/integrate/v3/projects/{pid}/retry", headers=AUTH).status_code == 409
    assert ctx.db.get_job(job_id)["attempts"] == 1



def test_structured_controls_update_real_draft_without_render(client):
    from app.schemas.models import GenerationRequest, LayoutType, Scene, ScenePlan, Script
    ctx = client.app.state.ctx
    pipe = ctx.pipeline
    req = GenerationRequest(topic="Garden", tts_engine="piper", voice="en_GB-alba-medium")
    pid = pipe.create(req, owner="integration")
    ctx.db.update_project(pid, status="ready")
    pipe.save_script(pid, Script(title="Garden", hook="Garden news", sections=[]))
    pipe.save_plan(pid, ScenePlan(duration=4, scenes=[Scene(id="s01", index=0, start=0, end=4,
                   narration="Garden news", layout=LayoutType.title)]))
    url = f"/api/integrate/projects/{pid}"
    rev = client.get(url + "/state", headers=AUTH).json()["draft_revision"]
    assert client.get(url + "/voices", headers=AUTH).json()["voices"]["piper"]
    assert client.post(v3(url) + "/draft", json={"draft_revision": rev, "kind": "audio", "voice_key": "xtts:private"}, headers=AUTH).status_code == 422
    assert client.post(v3(url) + "/draft", json={"draft_revision": rev, "kind": "visual", "scene_id": "s01"}, headers=AUTH).status_code == 422
    assert client.post(v3(url) + "/draft", json={"draft_revision": rev, "kind": "scene", "scene_id": "s01",
                       "headline": "New scene headline", "transition": "auto"}, headers=AUTH).status_code == 202
    ctx.jobs.join(timeout=5)
    assert pipe.load_plan(pid).scenes[0].headline == "New scene headline"
    assert client.post(v3(url) + "/draft", json={"draft_revision": rev, "kind": "audio", "music": False}, headers=AUTH).status_code == 409
    rev = client.get(url + "/state", headers=AUTH).json()["draft_revision"]
    assert client.post(v3(url) + "/draft", json={"draft_revision": rev, "kind": "audio", "music": False,
                       "captions": True}, headers=AUTH).status_code == 202
    ctx.jobs.join(timeout=5)
    assert pipe.request(pid).captions and not pipe.request(pid).music
    assert [job["kind"] for job in ctx.db.list_jobs(pid)] == ["chat_action", "chat_action"]
    assert not ctx.db.actions(pid)
    assert not (pipe.pdir(pid) / "final.mp4").exists()



def _prepare_managed_audio_fixture(ctx):
    from app.schemas.models import GenerationRequest, LayoutType, Scene, ScenePlan, Script
    pipe = ctx.pipeline
    req = GenerationRequest(topic="Garden", tts_engine="piper", voice="en_GB-alba-medium", captions=False)
    pid = pipe.create(req, owner="integration")
    ctx.db.update_project(pid, status="ready")
    pipe.save_script(pid, Script(title="Garden", hook="Garden news", sections=[]))
    pipe.save_plan(pid, ScenePlan(duration=4, scenes=[Scene(id="s01", index=0, start=0, end=4,
                   narration="Garden news", layout=LayoutType.title)]))
    return pid, pipe.draft_revision(pipe.draft(pid))


def test_restart_recovers_orphan_and_already_paired_managed_actions_once(settings):
    from app.context import build_app
    from app.main import create_app
    first = build_app(settings)
    expected = []
    for paired in (False, True):
        pid, revision = _prepare_managed_audio_fixture(first)
        aid = first.db.add_action(pid, "structured_draft", {"op": "audio", "values": {"captions": True},
                                  "_draft_only": True, "revision": revision})
        jid = first.db.reserve_chat_action_job(pid, aid) if paired else None
        assert len(first.db.list_jobs(pid)) == int(paired)
        expected.append((pid, aid, jid))
    first.jobs.pool.shutdown()
    for _ in range(2):
        restarted = create_app(build_app(settings.model_copy(deep=True))).state.ctx
        try:
            restarted.jobs.join(timeout=5)
            for pid, aid, jid in expected:
                act = restarted.db.get_action(aid)
                jobs = restarted.db.list_jobs(pid)
                assert act["state"] == "done" and restarted.pipeline.request(pid).captions
                assert len(jobs) == 1 and jobs[0]["id"] == act["job_id"] and jobs[0]["attempts"] == 1
                assert not jid or jid == jobs[0]["id"]
                assert not (restarted.pipeline.pdir(pid) / "final.mp4").exists()
        finally:
            restarted.jobs.pool.shutdown()


def test_explicit_retry_recovers_managed_action_saved_before_dispatch(client):
    ctx = client.app.state.ctx
    pid, revision = _prepare_managed_audio_fixture(ctx)
    aid = ctx.db.add_action(pid, "structured_draft", {"op": "audio", "values": {"captions": True},
                            "_draft_only": True, "revision": revision})
    assert not ctx.db.list_jobs(pid)
    assert client.post(f"/api/integrate/v3/projects/{pid}/retry", headers=AUTH).status_code == 200
    ctx.jobs.join(timeout=5)
    assert ctx.db.get_action(aid)["state"] == "done" and len(ctx.db.list_jobs(pid)) == 1


def test_cancel_waiting_managed_action_reconciles_both_rows_and_allows_new_edit(client, monkeypatch):
    ctx = client.app.state.ctx
    pid, revision = _prepare_managed_audio_fixture(ctx)
    url = f"/api/integrate/projects/{pid}"
    submit = ctx.jobs.pool.submit
    def offline(*args, **kwargs):
        raise RuntimeError("executor unavailable")
    monkeypatch.setattr(ctx.jobs.pool, "submit", offline)
    payload = {"draft_revision": revision, "kind": "audio", "captions": True}
    assert client.post(v3(url) + "/draft", json=payload, headers=AUTH).status_code == 202
    job = ctx.db.list_jobs(pid)[0]
    action = ctx.db.actions(pid)[0]
    assert job["stage"] == "waiting_dispatch" and action["job_id"] == job["id"]
    assert client.post(v3(url) + "/cancel", headers=AUTH).json() == {"ok": True}
    assert ctx.db.get_job(job["id"])["status"] == "cancelled"
    assert ctx.db.get_action(action["id"])["state"] == "cancelled"
    assert not ctx.db.actions(pid) and not ctx.pipeline.request(pid).captions
    assert ctx.db.claim_job(job["id"]) is None
    monkeypatch.setattr(ctx.jobs.pool, "submit", submit)
    assert client.post(v3(url) + "/draft", json=payload, headers=AUTH).status_code == 202
    ctx.jobs.join(timeout=5)
    assert ctx.pipeline.request(pid).captions and not ctx.db.actions(pid)
    assert [item["status"] for item in ctx.db.list_jobs(pid)] == ["done", "cancelled"]



def test_news_illustration_review_binds_bytes_and_only_explicit_acceptance_allows_render(client, tmp_path, monkeypatch):
    from PIL import Image
    from app.schemas.models import GenerationRequest, Scene, ScenePlan, Script
    from app.services.media.discovery import MediaDiscovery
    ctx = client.app.state.ctx
    pipe = ctx.pipeline
    req = GenerationRequest(topic="Lunar archive", source_text="Horizon Valley is shown in the release.",
                            tts_engine="piper", voice="en_GB-alba-medium")
    pid = pipe.create(req, owner="integration")
    other = pipe.create(req, owner="integration")
    fixture = tmp_path / "candidate.jpg"
    Image.new('RGB', (512, 512), 'olive').save(fixture)
    asset = pipe._scene_discovery(pid).lib.add(fixture, source="ai-generated")
    scene = Scene(id="s02", index=0, start=0, end=4, narration="A look at Horizon Valley.",
                  media=MediaDiscovery._choice(asset, 1), lettering_hint="possible_lettering")
    ctx.db.update_project(pid, status="ready")
    pipe.save_script(pid, Script(title="Horizon Valley", hook="A look at Horizon Valley.", sections=[]))
    pipe.save_plan(pid, ScenePlan(duration=4, scenes=[scene]))
    url = f"/api/integrate/projects/{pid}"
    state = lambda: client.get(url + '/state', headers=AUTH).json()
    sc = state()['illustration_reviews']['s02']
    assert sc['targets'] == ['Horizon Valley'] and sc['decision'] == 'pending' and sc['lettering_hint'] == 'possible_lettering'
    sha = sc['asset_sha256']
    link = f"/scenes/s02/illustration?asset={sha}"
    assert client.get(url + link).status_code == 401
    assert client.get(url + link, headers=AUTH).status_code == 200
    assert client.get(f"/api/integrate/projects/{other}" + link, headers=AUTH).status_code == 404
    assert client.post(v3(url) + '/render', json={'draft_revision': state()['draft_revision']}, headers=AUTH).status_code == 409
    def review(label, digest=sha):
        return client.post(v3(url) + '/scenes/s02/review', headers=AUTH,
                           json={'draft_revision': state()['draft_revision'], 'asset_sha256': digest, 'decision': label})
    assert review('approved', 'f' * 64).status_code == 409
    assert review('subject_mismatch').status_code == 200
    assert state()['illustration_reviews']['s02']['decision'] == 'subject_mismatch'
    assert client.post(v3(url) + '/render', json={'draft_revision': state()['draft_revision']}, headers=AUTH).status_code == 409
    assert review('suspect_lettering').status_code == 200
    assert state()['illustration_reviews']['s02']['decision'] == 'suspect_lettering'
    assert not ctx.db.list_jobs(pid)  # Flagging doesn't auto-retry, regenerate or render.
    assert review('approved').status_code == 200
    assert state()['illustration_reviews']['s02']['decision'] == 'approved'
    revision = state()['draft_revision']
    assert state()['draft_approval'] == {'required': True, 'eligible': True, 'approved_revision': None}
    assert client.post(v3(url) + '/render', json={'draft_revision': revision}, headers=AUTH).json()["detail"] == {"code": "draft_approval_required"}
    assert client.post(v3(url) + '/approval', json={'draft_revision': revision, 'approving_admin': 'editor'}, headers=AUTH).json() == {'approved_revision': revision}
    assert state()['draft_revision'] == revision
    assert state()['draft_approval']['approved_revision'] == revision
    import json
    evidence = json.loads(ctx.db.integration_draft_approval(pid)['review_snapshot'])
    assert evidence['s02']['asset_sha256'] == sha and evidence['s02']['decision'] == 'approved'
    assert evidence['s02']['review_context']
    submitted = []
    monkeypatch.setattr(ctx.jobs, 'submit', lambda *args: submitted.append(args))
    assert client.post(v3(url) + '/render', json={'draft_revision': state()['draft_revision']}, headers=AUTH).status_code == 200
    assert len(submitted) == 1
    Image.new('RGB', (512, 512), 'silver').save(asset['path'])
    assert client.post(v3(url) + '/render', json={'draft_revision': state()['draft_revision']}, headers=AUTH).status_code == 409
    assert client.get(url + link, headers=AUTH).status_code == 404
    assert len(submitted) == 1


def test_context_edit_invalidates_only_affected_scene_even_with_same_image_bytes(client, tmp_path):
    from PIL import Image
    from app.schemas.models import GenerationRequest, Scene, ScenePlan, Script
    from app.services.media.discovery import MediaDiscovery
    ctx = client.app.state.ctx
    pipe = ctx.pipeline
    req = GenerationRequest(topic="Ridge Archive", source_text="Copper Ridge and Cedar Valley are shown in the release.",
                            tts_engine="piper", voice="en_GB-alba-medium")
    pid = pipe.create(req, owner="integration")
    raw = tmp_path / 'same-bytes.jpg'
    Image.new('RGB', (512, 512), 'navy').save(raw)
    asset = pipe._scene_discovery(pid).lib.add(raw, source='ai-generated')
    pipe.save_script(pid, Script(title="Ridge Archive", hook="An old release.", sections=[]))
    ctx.db.update_project(pid, status="ready")
    pipe.save_plan(pid, ScenePlan(duration=8, scenes=[
        Scene(id='s01', index=0, start=0, end=4, narration='See Copper Ridge.', headline='Copper Ridge',
              media=MediaDiscovery._choice(asset, 1)),
        Scene(id='s02', index=1, start=4, end=8, narration='See Cedar Valley.', headline='Cedar Valley',
              media=MediaDiscovery._choice(asset, 1)),
    ]))
    url = f'/api/integrate/projects/{pid}'
    state = lambda: client.get(url + '/state', headers=AUTH).json()
    for scene_id in ('s01', 's02'):
        review = state()
        assert client.post(v3(url) + f'/scenes/{scene_id}/review', headers=AUTH, json={
            'decision': 'approved', 'draft_revision': review['draft_revision'],
            'asset_sha256': review['illustration_reviews'][scene_id]['asset_sha256'],
        }).status_code == 200
    before = state()
    assert [x['decision'] for x in before['illustration_reviews'].values()] == ['approved', 'approved']
    assert client.post(v3(url) + '/draft', headers=AUTH, json={
        'kind': 'scene', 'draft_revision': before['draft_revision'], 'scene_id': 's01', 'headline': 'Another visible claim',
    }).status_code == 202
    ctx.jobs.join(timeout=5)
    after = state()
    assert after['illustration_reviews']['s01']['asset_sha256'] == before['illustration_reviews']['s01']['asset_sha256']
    assert [x['decision'] for x in after['illustration_reviews'].values()] == ['pending', 'approved']
    assert client.post(v3(url) + '/render', headers=AUTH, json={'draft_revision': after['draft_revision']}).status_code == 409
    assert [job['kind'] for job in ctx.db.list_jobs(pid)] == ['chat_action']


def test_old_protocol_has_no_provider_capable_write_aliases(client):
    from app.schemas.models import GenerationRequest
    ctx = client.app.state.ctx
    pid = ctx.pipeline.create(GenerationRequest(topic='Existing managed project'), owner='integration')
    old = f'/api/integrate/projects/{pid}'
    operations = [('/api/integrate/news-shorts', news_body()), ('/api/integrate/projects', {'text':'Plan a new Short'})]
    operations += [(old+p, data) for p,data in (
        ('/messages', {'text':'replace the image'}), ('/draft',{'kind':'visual','scene_id':'s01'}),
        ('/render',{'draft_revision':'a'*64}), ('/retry',{}), ('/cancel',{}),
    )]
    for path,data in operations:
        assert client.post(path, json=data, headers=create_headers()).status_code in (404,405), path
    assert ctx.db.list_jobs(pid)==[] and ctx.db.actions(pid)==[] and len(ctx.db.list_projects())==1


def test_managed_chat_is_owned_bounded_text_only_and_does_not_run_jobs(client):
    from tests.conftest import login
    db = client.app.state.ctx.db
    pids = [client.post('/api/integrate/v3/news-shorts', json=news_body(), headers=create_headers()).json()['project_id'] for _ in range(2)]
    pid, other = pids
    db.add_message(other, 'assistant', 'Other project, do not return')
    for i in range(61):
        db.add_message(pid, 'user', f'Question {i}')
    db.add_message(pid, 'assistant', 'legacy completion', 'result', {'video_url': '/files/private'})
    db.add_message(pid, 'assistant', 'raw failure /private/path', 'error')
    db.add_action(pid, 'replace_image', {'_draft_only': True}, 'safe edit')
    db.add_action(pid, 'replace_image', {'_draft_only': False}, 'legacy edit')
    base = f'/api/integrate/projects/{pid}'
    login(client)
    assert client.get(base + '/chat').status_code == 401
    jobs_before = db.list_jobs(pid)
    response = client.get(base + '/chat', headers=AUTH)
    assert response.status_code == 200
    assert response.headers['cache-control'] == 'no-store'
    data = response.json()
    assert len(data['messages']) == 60 and data['older_messages'] is True
    assert data['queued'] == 1 and data['running'] == 0
    assert all(set(item) == {'id','role','kind','text'} for item in data['messages'])
    assert 'private' not in response.text and 'Other project' not in response.text
    assert 'Draft edit finished' in data['messages'][-2]['text']
    assert db.list_jobs(pid) == jobs_before
    assert client.get('/api/integrate/projects/nonexistent/chat', headers=AUTH).status_code == 404
    assert client.post(v3(base) + '/messages', json={'text':'help'}, headers=AUTH).status_code == 200
    assert 'Generate Video' in client.get(base+'/chat', headers=AUTH).json()['messages'][-1]['text']


def test_parity_controls_remain_revision_bound_and_draft_only(client):
    ctx = client.app.state.ctx
    pid, revision = _prepare_managed_audio_fixture(ctx)
    url = f'/api/integrate/projects/{pid}'
    state = client.get(url + '/state', headers=AUTH).json()
    assert state['project_controls_version'] == 1 and state['scenes'][0]['layout'] == 'title'
    route = v3(url) + '/draft'
    for data in ({'kind':'style','image_style':'photo'}, {'kind':'style','video_style':'not-a-style'},
                 {'kind':'scene','scene_id':'s01','narration':'https://example.com'},
                 {'kind':'visual','scene_id':'s01','visual_prompt':'https://example.com'}):
        assert client.post(route, json={**data,'draft_revision':revision}, headers=AUTH).status_code == 422
    out = client.post(route, json={'kind':'style','image_style':'illustration','draft_revision':revision}, headers=AUTH)
    assert out.status_code == 202, out.text
    ctx.jobs.join(timeout=5)
    assert ctx.pipeline.request(pid).image_style == 'illustration'
    assert client.post(route, json={'kind':'style','image_style':'cartoon','draft_revision':revision}, headers=AUTH).status_code == 409
    assert [job['kind'] for job in ctx.db.list_jobs(pid)] == ['chat_action']
    assert not (ctx.pipeline.pdir(pid) / 'final.mp4').exists()



from app.database.db import Database
from app.services.media.library import MediaLibrary
from app.schemas.models import GenerationRequest, Scene, ScenePlan, Script
from app.services.media.discovery import MediaDiscovery
from app.services.media.imagegen import JobImageCapacityHold, RemoteBackend
from PIL import Image
def _img(path, color):
    Image.new('RGB', (512, 512), color).save(path)
    return path


def _news_project(ctx, tmp_path, subjects=("Horizon Valley",), color='red'):
    pipe = ctx.pipeline
    req = GenerationRequest(topic="Horizon Valley", source_text="Horizon Valley is shown in the release.",
                            tts_engine="piper", voice="en_GB-alba-medium")
    pid = pipe.create(req, owner="integration")
    lib = pipe._scene_discovery(pid).lib
    asset = lib.add(_img(tmp_path / f"{color}.jpg", color), source="ai-generated",
                    creator="hyper-sd15-8step-cfg")
    scene = Scene(id="s02", index=0, start=0, end=4, narration="A look at Horizon Valley.",
                  search_query="Horizon Valley", media=MediaDiscovery._choice(asset, 1))
    scene.required_visual_subjects = subjects
    ctx.db.update_project(pid, status="ready")
    pipe.save_script(pid, Script(title="Horizon Valley", hook="A look at Horizon Valley.", sections=[]))
    pipe.save_plan(pid, ScenePlan(duration=4, scenes=[scene]))
    return pipe, pid, lib, asset


def test_retry_holds_then_explicit_second_retry_saves_new_image_and_keywords(client, tmp_path, monkeypatch):
    from copy import copy
    import app.services.pipeline as pipeline_mod
    ctx = client.app.state.ctx
    pipe, pid, lib, asset = _news_project(ctx, tmp_path)
    real_scoped = pipeline_mod.scoped_discovery
    injected = RemoteBackend("http://image.invalid", "k", model="hyper-sd15-8step-cfg")
    def scoped_with_hyper(pdir, imagegen):
        discovery = real_scoped(pdir, imagegen)
        if not any(isinstance(b, RemoteBackend) and b.remote_model in RemoteBackend.HYPER_IDS
                   for b in discovery.generator.backends):
            discovery.generator.backends.insert(0, copy(injected))
        return discovery
    monkeypatch.setattr(pipeline_mod, "scoped_discovery", scoped_with_hyper)
    holding = {"on": True}
    def fake_generate(self, prompt, width, height, seed):
        if self.remote_model in RemoteBackend.HYPER_IDS:
            if holding["on"]:
                raise JobImageCapacityHold("image GPU reported busy")
            assert self.hold_on_unavailable, "managed news retry reached the worker without the capacity hold"
            return open(tmp_path / "new.jpg", "rb").read() if (tmp_path / "new.jpg").exists() else None
        raise AssertionError("managed news retry fell through to a non-hyper backend")
    monkeypatch.setattr(RemoteBackend, "generate", fake_generate)
    before = pipe.load_plan(pid).scenes[0]
    with pytest.raises(JobImageCapacityHold):
        pipe.regenerate_visual(pid, "s02")
    after = pipe.load_plan(pid).scenes[0]
    # ready draft, same image and review state: the user can explicitly retry again
    assert after.media.asset_id == before.media.asset_id
    assert after.visual_review == before.visual_review
    assert pipe.request(pid).source_text
    # capacity clears: the explicit second retry saves a new image, fresh keywords and resets review
    holding["on"] = False
    _img(tmp_path / "new.jpg", 'blue')
    pipe.regenerate_visual(pid, "s02")
    plan = pipe.load_plan(pid).scenes[0]
    assert plan.media.asset_id != before.media.asset_id
    assert plan.visual_review == "pending"
    new_row = pipe._scene_discovery(pid).lib.get(plan.media.asset_id)
    assert pipe._scene_discovery(pid).lib.display_keywords(new_row, "s02") == list(plan.required_visual_subjects)


def test_single_scene_custom_prompt_without_subjects_stores_no_keywords(client, tmp_path, monkeypatch):
    ctx = client.app.state.ctx
    pipe, pid, lib, asset = _news_project(ctx, tmp_path)
    _img(tmp_path / "custom.jpg", 'green')
    monkeypatch.setattr(type(pipe.integration_imagegen), "generate",
                        lambda self, prompt, **kw: lib.add(_img(tmp_path / "custom2.jpg", 'green'), source="ai-generated"))
    pipe.generate_visual(pid, "s02", prompt="a specific custom scene")
    plan = pipe.load_plan(pid).scenes[0]
    row = lib.get(plan.media.asset_id)
    # the request carried no required subjects, so no prior subjects may be shown
    assert lib.display_keywords(row, "s02") is None


def test_prepare_persists_actual_subjects_for_new_managed_news_images(client, tmp_path, monkeypatch):
    ctx = client.app.state.ctx
    pipe = ctx.pipeline
    req = GenerationRequest(topic="Horizon Valley", source_text="Horizon Valley is shown in the release.",
                            tts_engine="piper", voice="en_GB-alba-medium")
    pid = pipe.create(req, owner="integration")
    scene = Scene(id="s02", index=0, start=0, end=4, narration="A look at Horizon Valley.", search_query="Horizon Valley")
    pipe.save_script(pid, Script(title="Horizon Valley", hook="A look at Horizon Valley.", sections=[]))
    pipe.save_plan(pid, ScenePlan(duration=4, scenes=[scene]))
    import app.services.pipeline as pipeline_mod
    real_scoped = pipeline_mod.scoped_discovery
    def scoped_assign(pdir, imagegen):
        discovery = real_scoped(pdir, imagegen)
        def assign(scenes, visual, allow_offline=False, progress=None):
            for s in scenes:
                if s.media:
                    continue
                row = discovery.lib.add(_img(tmp_path / f"{s.id}.jpg", 'purple'), source="ai-generated")
                s.media = discovery._choice(row, 0.3)
            return []
        discovery.assign = assign
        return discovery
    monkeypatch.setattr(pipeline_mod, "scoped_discovery", scoped_assign)
    plan = pipe.media(pid, pipe.load_plan(pid), req, managed_prepare=True)
    sc = plan.scenes[0]
    lib = pipe._scene_discovery(pid).lib
    row = lib.get(sc.media.asset_id)
    assert sc.required_visual_subjects, "fixture must compute subjects"
    assert lib.display_keywords(row, "s02") == list(sc.required_visual_subjects)
    assert sc.visual_review == "pending"


def test_captured_backend_payload_matches_displayed_keywords_and_digest(client, tmp_path, monkeypatch):
    from copy import copy
    import app.services.pipeline as pipeline_mod
    ctx = client.app.state.ctx
    pipe, pid, lib, asset = _news_project(ctx, tmp_path)
    real_scoped = pipeline_mod.scoped_discovery
    injected = RemoteBackend("http://image.invalid", "k", model="hyper-sd15-8step-cfg")
    captured = []
    def scoped_with_hyper(pdir, imagegen):
        discovery = real_scoped(pdir, imagegen)
        if not any(isinstance(b, RemoteBackend) and b.remote_model in RemoteBackend.HYPER_IDS
                   for b in discovery.generator.backends):
            discovery.generator.backends.insert(0, copy(injected))
        return discovery
    monkeypatch.setattr(pipeline_mod, "scoped_discovery", scoped_with_hyper)
    _img(tmp_path / "fresh.jpg", 'teal')
    def fake_generate(self, prompt, width, height, seed):
        captured.append({"model": self.remote_model, "prompt": prompt, "hold": self.hold_on_unavailable})
        return open(tmp_path / "fresh.jpg", "rb").read()
    monkeypatch.setattr(RemoteBackend, "generate", fake_generate)
    pipe.regenerate_visual(pid, "s02")
    sc = pipe.load_plan(pid).scenes[0]
    assert captured and all(c["model"] in RemoteBackend.HYPER_IDS and c["hold"] for c in captured)
    subjects = list(sc.required_visual_subjects)
    assert subjects and f"Primary illustration subject: {', '.join(subjects)}" in captured[0]["prompt"]
    row = pipe._scene_discovery(pid).lib.get(sc.media.asset_id)
    # displayed keywords are exactly the subjects in the captured request, bound to the new digest
    assert pipe._scene_discovery(pid).lib.display_keywords(row, "s02") == subjects
    assert row["sha256"] == sc.reviewed_asset_sha256 or sc.visual_review == "pending"


def test_held_visual_retry_serializes_the_narrow_hold_signal(client, tmp_path, monkeypatch):
    """Real route round-trip: POST draft visual -> held chat_action -> /state carries the one
    explicit hold marker; a successful explicit second retry clears it. No other failure may
    serialize the marker."""
    from copy import copy
    import app.services.pipeline as pipeline_mod
    ctx = client.app.state.ctx
    pipe, pid, lib, asset = _news_project(ctx, tmp_path)
    real_scoped = pipeline_mod.scoped_discovery
    injected = RemoteBackend("http://image.invalid", "k", model="hyper-sd15-8step-cfg")
    def scoped_with_hyper(pdir, imagegen):
        discovery = real_scoped(pdir, imagegen)
        if not any(isinstance(b, RemoteBackend) and b.remote_model in RemoteBackend.HYPER_IDS
                   for b in discovery.generator.backends):
            discovery.generator.backends.insert(0, copy(injected))
        return discovery
    monkeypatch.setattr(pipeline_mod, "scoped_discovery", scoped_with_hyper)
    holding = {"on": True}
    def fake_generate(self, prompt, width, height, seed):
        if self.remote_model in RemoteBackend.HYPER_IDS:
            if holding["on"]:
                raise JobImageCapacityHold("image GPU reported busy")
            return open(tmp_path / "new.jpg", "rb").read()
        raise AssertionError("managed news retry fell through to a non-hyper backend")
    monkeypatch.setattr(RemoteBackend, "generate", fake_generate)
    state = client.get(f"/api/integrate/projects/{pid}/state", headers=AUTH).json()
    revision = state["draft_revision"]
    out = client.post(f"/api/integrate/v3/projects/{pid}/draft",
                      json={"kind": "visual", "scene_id": "s02", "draft_revision": revision}, headers=AUTH)
    assert out.status_code == 202, out.text
    ctx.jobs.join(timeout=5)
    held = client.get(f"/api/integrate/projects/{pid}/state", headers=AUTH).json()
    assert held["job"]["kind"] == "chat_action"  # the enclosing kind; the op lives on the action
    assert held["job"]["status"] == "failed" and held["job"]["stage"] == "media"
    assert held["job"]["error"] == IMAGE_CAPACITY_HOLD
    assert held["job"]["hold"] == {"code": "image_capacity_visual", "scene_id": "s02"}
    assert held["draft_revision"] == revision  # the held attempt did not touch the draft
    holding["on"] = False
    _img(tmp_path / "new.jpg", "blue")
    out = client.post(f"/api/integrate/v3/projects/{pid}/draft",
                      json={"kind": "visual", "scene_id": "s02", "draft_revision": revision}, headers=AUTH)
    assert out.status_code == 202, out.text
    ctx.jobs.join(timeout=5)
    done = client.get(f"/api/integrate/projects/{pid}/state", headers=AUTH).json()
    assert done["job"]["status"] == "done" and "hold" not in done["job"]


def test_no_hold_signal_on_other_failures(client, tmp_path, monkeypatch):
    """A failed draft action with any other error, and a capacity hold on a non-chat job,
    must not serialize the marker."""
    ctx = client.app.state.ctx
    pipe, pid, lib, asset = _news_project(ctx, tmp_path)
    revision = client.get(f"/api/integrate/projects/{pid}/state", headers=AUTH).json()["draft_revision"]
    real = client.app.state.chat._structured_draft
    def boom(self, pid_, args, ctx_):
        if args["op"] == "scene":
            raise RuntimeError("worker exploded")
        return real(pid_, args, ctx_)
    monkeypatch.setattr(type(client.app.state.chat), "_structured_draft", boom)
    out = client.post(f"/api/integrate/v3/projects/{pid}/draft",
                      json={"kind": "scene", "scene_id": "s02", "headline": "New headline",
                            "draft_revision": revision}, headers=AUTH)
    assert out.status_code == 202, out.text
    ctx.jobs.join(timeout=5)
    failed = client.get(f"/api/integrate/projects/{pid}/state", headers=AUTH).json()
    assert failed["job"]["kind"] == "chat_action" and failed["job"]["status"] == "failed"
    assert "hold" not in failed["job"]


def test_byte_identical_same_scene_retry_is_unchanged(client, tmp_path, monkeypatch):
    from copy import copy
    import app.services.pipeline as pipeline_mod
    ctx = client.app.state.ctx
    pipe, pid, lib, asset = _news_project(ctx, tmp_path)
    real_scoped = pipeline_mod.scoped_discovery
    injected = RemoteBackend("http://image.invalid", "k", model="hyper-sd15-8step-cfg")
    def scoped_with_hyper(pdir, imagegen):
        discovery = real_scoped(pdir, imagegen)
        if not any(isinstance(b, RemoteBackend) and b.remote_model in RemoteBackend.HYPER_IDS
                   for b in discovery.generator.backends):
            discovery.generator.backends.insert(0, copy(injected))
        return discovery
    monkeypatch.setattr(pipeline_mod, "scoped_discovery", scoped_with_hyper)
    _img(tmp_path / "same.jpg", 'maroon')
    def fake_generate(self, prompt, width, height, seed):
        return open(tmp_path / "same.jpg", "rb").read()
    monkeypatch.setattr(RemoteBackend, "generate", fake_generate)
    # first retry makes a new asset from these bytes; review it
    pipe.regenerate_visual(pid, "s02")
    sc = pipe.load_plan(pid).scenes[0]
    assert sc.media.asset_id != asset["id"]
    made = sc.media.asset_id
    plan = pipe.load_plan(pid)
    plan.scenes[0].visual_review = "approved"
    row = lib.get(made)
    plan.scenes[0].reviewed_asset_sha256 = row["sha256"]
    plan.scenes[0].reviewed_visual_context = "ctx"
    pipe.save_plan(pid, plan)
    # second retry with byte-identical output: dedup returns the same asset and nothing changes
    pipe.regenerate_visual(pid, "s02")
    sc = pipe.load_plan(pid).scenes[0]
    assert sc.media.asset_id == made
    assert sc.visual_review == "approved" and sc.reviewed_asset_sha256 == row["sha256"]
    assert lib.display_keywords(row, "s02") == list(sc.required_visual_subjects)  # written once, not rewritten
    # and an unchanged retry must not have reset review to pending
    assert sc.reviewed_visual_context == "ctx"


def test_prepare_binds_keywords_at_each_save_before_a_later_hold(client, tmp_path, monkeypatch):
    from copy import copy
    import app.services.pipeline as pipeline_mod
    ctx = client.app.state.ctx
    pipe = ctx.pipeline
    req = GenerationRequest(topic="Horizon Valley", source_text="Horizon Valley is shown in the release.",
                            tts_engine="piper", voice="en_GB-alba-medium")
    pid = pipe.create(req, owner="integration")
    scenes = [Scene(id="s01", index=0, start=0, end=4, narration="A look at Horizon Valley.",
                    search_query="Horizon Valley"),
              Scene(id="s02", index=1, start=4, end=8, narration="Horizon Valley at dusk.",
                    search_query="Horizon Valley dusk")]
    pipe.save_script(pid, Script(title="Horizon Valley", hook="A look at Horizon Valley.", sections=[]))
    pipe.save_plan(pid, ScenePlan(duration=8, scenes=scenes))
    real_scoped = pipeline_mod.scoped_discovery
    injected = RemoteBackend("http://image.invalid", "k", model="hyper-sd15-8step-cfg")
    calls = {"n": 0}
    def scoped_with_hyper(pdir, imagegen):
        discovery = real_scoped(pdir, imagegen)
        if not any(isinstance(b, RemoteBackend) and b.remote_model in RemoteBackend.HYPER_IDS
                   for b in discovery.generator.backends):
            discovery.generator.backends.insert(0, copy(injected))
        return discovery
    monkeypatch.setattr(pipeline_mod, "scoped_discovery", scoped_with_hyper)
    _img(tmp_path / "one.jpg", 'navy')
    def fake_generate(self, prompt, width, height, seed):
        calls["n"] += 1
        if calls["n"] == 1:
            return open(tmp_path / "one.jpg", "rb").read()
        raise JobImageCapacityHold("image GPU reported busy")
    monkeypatch.setattr(RemoteBackend, "generate", fake_generate)
    from app.services.media.imagegen import ImageGenerator
    monkeypatch.setattr(ImageGenerator, "health", lambda self: "")
    with pytest.raises(JobImageCapacityHold):
        pipe.media(pid, pipe.load_plan(pid), req, managed_prepare=True)
    # the first scene's asset was saved before the hold, and its keywords were bound at that save
    lib = pipe._scene_discovery(pid).lib
    plan = pipe.load_plan(pid)
    s01 = plan.scenes[0]
    assert s01.media, "finished scene must be kept"
    row = lib.get(s01.media.asset_id)
    assert lib.display_keywords(row, "s01") == list(s01.required_visual_subjects)


def test_news_approval_is_separate_durable_and_revision_bound(client, monkeypatch):
    from app.database.db import Database
    from app.schemas.models import GenerationRequest, ScenePlan, Script
    ctx = client.app.state.ctx
    pipe = ctx.pipeline
    pid = pipe.create(GenerationRequest(topic='News', source_text='Fixture source'), owner='integration')
    other = pipe.create(GenerationRequest(topic='Other news', source_text='Another fixture'), owner='integration')
    manual = pipe.create(GenerationRequest(topic='Manual'), owner='integration')
    legacy = pipe.create(GenerationRequest(topic='Legacy', source_text='Fixture source'))
    for p in (pid, other, manual, legacy):
        pipe.save_plan(p, ScenePlan(duration=4, scenes=[]))
        pipe.save_script(p, Script(title='Original', hook='Narration', sections=[]))
        ctx.db.update_project(p, status='ready')
    base = f'/api/integrate/v3/projects/{pid}'
    state = f'/api/integrate/projects/{pid}/state'
    rev = client.get(state, headers=AUTH).json()['draft_revision']
    payload = {'draft_revision': rev}
    approval = {**payload, 'approving_admin': 'editor'}
    assert client.get('/api/integrate/capabilities', headers=AUTH).json()['draft_approval'] == 1
    assert client.post(base+'/approval', json=approval).status_code == 401
    assert client.post(base+'/approval', json={**approval, 'extra': True}, headers=AUTH).status_code == 422
    assert client.post(base+'/approval', json={**approval,'draft_revision':'a'*64}, headers=AUTH).json()['detail']['code'] == 'draft_revision_changed'
    assert client.post(f'/api/integrate/v3/projects/{legacy}/approval', json=approval, headers=AUTH).status_code == 404
    assert client.post(f'/api/integrate/v3/projects/{manual}/approval', json=approval, headers=AUTH).json()['detail']['code'] == 'draft_approval_not_required'
    for route in ('/render', '/approved-render'):
        assert client.post(base+route, json=payload, headers=AUTH).json()['detail']['code'] == 'draft_approval_required'
    assert client.post(base+'/approval', json=approval, headers=AUTH).json() == {'approved_revision': rev}
    assert client.post(base+'/approval', json=approval, headers=AUTH).json() == {'approved_revision': rev}
    fresh = Database(ctx.db.path)
    receipt = fresh.integration_draft_approval(pid)
    assert receipt['draft_revision'] == rev and receipt['approved_by'] == 'editor'
    assert receipt['approved_at'] > 0 and receipt['review_snapshot'] == '{}'
    assert fresh.integration_draft_approval(other) is None
    assert ctx.db.list_jobs(pid) == []
    pipe.save_script(pid, Script(title='Original', hook='Narration', sections=[]))
    assert fresh.integration_draft_approval(pid)['invalidated_at'] is None
    pipe.save_script(pid, Script(title='Changed draft', hook='New narration', sections=[]))
    current = client.get(state, headers=AUTH).json()
    assert current['draft_revision'] != rev and current['draft_approval']['approved_revision'] is None
    assert client.post(base+'/approved-render', json=payload, headers=AUTH).json()['detail']['code'] == 'draft_revision_changed'
    assert client.post(base+'/approved-render', json={'draft_revision': current['draft_revision']}, headers=AUTH).json()['detail']['code'] == 'draft_approval_required'
    monkeypatch.setattr(pipe, '_build_draft', lambda *a, **kw: pytest.fail('unapproved render reached compositor'))
    job_id = ctx.jobs.submit(pid, 'render', {'project_id': pid, 'revision': current['draft_revision']})
    job = ctx.jobs.wait(job_id, timeout=5)
    assert (job['status'], job['stage'], job['attempts']) == ('failed', 'needs_review', 1)
    assert client.post(base+'/approved-retry', headers=AUTH).status_code == 409
    assert ctx.db.get_job(job_id)['attempts'] == 1
    # Even an ordinary technical failure keeps the old job revision, which must not be reused.
    import json
    ctx.db.update_job(job_id, status='failed', stage='render', params=json.dumps({'project_id': pid, 'revision': rev}))
    assert client.post(base+'/approved-retry', headers=AUTH).json()['detail']['code'] == 'draft_revision_changed'
    pipe.save_script(pid, Script(title='Original', hook='Narration', sections=[]))
    assert client.get(state, headers=AUTH).json()['draft_revision'] == rev
    assert client.get(state, headers=AUTH).json()['draft_approval']['approved_revision'] is None
    assert fresh.integration_draft_approval(pid)['invalidated_at'] > 0


def test_concurrent_approved_news_render_admits_one_job(client, monkeypatch):
    from concurrent.futures import Future, ThreadPoolExecutor
    from threading import Barrier
    from app.schemas.models import GenerationRequest, ScenePlan, Script
    ctx = client.app.state.ctx
    pipe = ctx.pipeline
    pid = pipe.create(GenerationRequest(topic='News', source_text='Fixture source'), owner='integration')
    pipe.save_plan(pid, ScenePlan(duration=4, scenes=[]))
    pipe.save_script(pid, Script(title='News', hook='Narration', sections=[]))
    ctx.db.update_project(pid, status='ready')
    rev = pipe.draft_revision(pipe.draft(pid))
    route = f'/api/integrate/v3/projects/{pid}'
    assert client.post(route+'/approval', headers=AUTH, json={'draft_revision':rev, 'approving_admin':'editor'}).status_code == 200
    monkeypatch.setattr(ctx.jobs.pool, 'submit', lambda *_args: Future())
    gate = Barrier(2)
    def render():
        gate.wait(timeout=3)
        return client.post(route+'/approved-render', headers=AUTH, json={'draft_revision':rev}).status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: render(), range(2)))
    assert sorted(results) == [200,409]
    jobs = ctx.db.list_jobs(pid)
    assert len(jobs) == 1 and jobs[0]['kind'] == 'render' and jobs[0]['status'] == 'queued'
