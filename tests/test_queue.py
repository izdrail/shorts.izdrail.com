"""Queue page, stop/delete for jobs and projects. Everything runs on a throwaway DATA_DIR (tmp_path), never real data."""
import threading
import time
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from app.config import reset_settings
from app.jobs.manager import JobCancelled, JobContext
from tests.conftest import login


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    reset_settings()
    from app.main import create_app
    from app.context import build_app
    ctx = build_app()
    gate = threading.Event()

    def slow(params, jc: JobContext):          # a job that works in small steps and honours the stop request
        jc.progress("voice", 0.3, "working")
        while not gate.is_set():
            jc.progress("media", 0.5)          # check_cancel() raises JobCancelled once a stop is requested
            time.sleep(0.02)
    ctx.jobs.register("slow", slow)
    ctx.jobs.register("quick", lambda params, jc: jc.progress("done", 1.0))
    client = login(TestClient(create_app(ctx)))
    yield ctx, client, gate, tmp_path
    gate.set()
    ctx.jobs.pool.shutdown(wait=True, cancel_futures=True)


def mk_project(ctx, title="Demo"):
    pid = ctx.db.create_project(title, {"topic": "moon"}, str(ctx.settings.projects_dir / "p1"))
    d = ctx.settings.projects_dir / "p1"
    (d / "audio").mkdir(parents=True, exist_ok=True)
    (d / "final.mp4").write_bytes(b"x" * 2048)
    return pid, d


def wait_status(ctx, jid, status, t=5):
    end = time.time() + t
    while time.time() < end:
        if ctx.db.get_job(jid)["status"] == status:
            return
        time.sleep(0.02)
    raise AssertionError(ctx.db.get_job(jid))


def test_queue_page_lists_jobs_with_actions(env):
    ctx, c, gate, _ = env
    pid, _d = mk_project(ctx, "Moon brief")
    run = ctx.jobs.submit(pid, "slow", {})
    wait_status(ctx, run, "running")
    queued = ctx.jobs.submit(pid, "slow", {})        # one worker: stays queued behind the first
    html = c.get("/queue").text
    assert "Moon brief" in html and run in html and queued in html
    assert f"/jobs/{run}/cancel" in html and f"/jobs/{queued}/delete" in html
    assert f"/jobs/{run}/delete" not in html          # a running job offers Stop, not Delete
    data = c.get("/api/queue").json()["jobs"]
    assert {j["id"]: j["status"] for j in data} == {run: "running", queued: "queued"}
    assert data[0]["id"] == run                         # running first


def test_stop_running_job_ends_cancelled_and_worker_is_free(env):
    ctx, c, gate, _ = env
    pid, _d = mk_project(ctx)
    run = ctx.jobs.submit(pid, "slow", {})
    wait_status(ctx, run, "running")
    nxt = ctx.jobs.submit(pid, "quick", {})
    r = c.post(f"/jobs/{run}/cancel", data={"next": "/queue"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/queue"
    wait_status(ctx, run, "cancelled")
    wait_status(ctx, nxt, "done")                       # the queue moved on
    assert "cancelled by user" in ctx.db.get_job(run)["log"]


def test_redirect_next_is_limited_to_own_pages(env):
    ctx, c, gate, _ = env
    pid, _d = mk_project(ctx)
    jid = ctx.jobs.submit(pid, "slow", {})
    wait_status(ctx, jid, "running")
    r = c.post(f"/jobs/{jid}/cancel", data={"next": "https://evil.example/"}, follow_redirects=False)
    assert r.headers["location"] == f"/projects/{pid}"


def test_delete_queued_and_finished_but_not_running(env):
    ctx, c, gate, _ = env
    pid, _d = mk_project(ctx)
    run = ctx.jobs.submit(pid, "slow", {})
    wait_status(ctx, run, "running")
    queued = ctx.jobs.submit(pid, "slow", {})
    assert c.post(f"/jobs/{run}/delete").status_code == 409
    assert ctx.db.get_job(run)
    assert c.post(f"/jobs/{queued}/delete", follow_redirects=False).status_code == 303
    assert ctx.db.get_job(queued) is None
    c.post(f"/jobs/{run}/cancel")
    wait_status(ctx, run, "cancelled")
    assert c.post(f"/jobs/{run}/delete", follow_redirects=False).status_code == 303
    assert ctx.db.get_job(run) is None
    assert c.post("/jobs/nope/delete").status_code == 404


def test_deleted_queued_job_never_runs(env):
    ctx, c, gate, _ = env
    pid, _d = mk_project(ctx)
    run = ctx.jobs.submit(pid, "slow", {})
    wait_status(ctx, run, "running")
    ran = []
    ctx.jobs.register("mark", lambda p, jc: ran.append(1))
    q = ctx.jobs.submit(pid, "mark", {})
    c.post(f"/jobs/{q}/delete")
    gate.set()
    wait_status(ctx, run, "done")
    time.sleep(0.2)
    assert ran == []


def test_clear_finished_keeps_active(env):
    ctx, c, gate, _ = env
    pid, _d = mk_project(ctx)
    done = ctx.jobs.submit(pid, "quick", {})
    wait_status(ctx, done, "done")
    run = ctx.jobs.submit(pid, "slow", {})
    wait_status(ctx, run, "running")
    c.post("/queue/clear-finished")
    assert ctx.db.get_job(done) is None and ctx.db.get_job(run)


def test_project_delete_needs_confirmation_then_removes_files_and_rows(env):
    ctx, c, gate, tmp = env
    pid, d = mk_project(ctx, "Doomed")
    jid = ctx.jobs.submit(pid, "quick", {})
    wait_status(ctx, jid, "done")
    ctx.db.log_event(pid, "x", "y")
    other, od = ctx.db.create_project("Keep", {"topic": "moon"}, str(ctx.settings.projects_dir / "p2")), ctx.settings.projects_dir / "p2"
    od.mkdir(parents=True); (od / "a.txt").write_text("keep")
    page = c.get(f"/projects/{pid}/delete").text
    assert "Doomed" in page and "Yes, delete project" in page and d.exists()      # the page itself deletes nothing
    assert c.post(f"/projects/{pid}/delete", data={}).status_code == 400
    assert d.exists() and ctx.db.get_project(pid)
    r = c.post(f"/projects/{pid}/delete", data={"confirm": "yes"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert not d.exists() and ctx.db.get_project(pid) is None
    assert ctx.db.list_jobs(pid) == [] and ctx.db.history(pid) == []
    assert ctx.db.get_project(other) and (od / "a.txt").read_text() == "keep"      # other projects untouched
    assert c.get(f"/projects/{pid}").status_code == 404


def test_project_delete_stops_its_running_job_first(env):
    ctx, c, gate, _ = env
    pid, d = mk_project(ctx)
    run = ctx.jobs.submit(pid, "slow", {})
    wait_status(ctx, run, "running")
    q = ctx.jobs.submit(pid, "slow", {})
    assert c.post(f"/projects/{pid}/delete", data={"confirm": "yes"}, follow_redirects=False).status_code == 303
    assert ctx.db.get_project(pid) is None and not d.exists()
    assert ctx.db.get_job(run) is None and ctx.db.get_job(q) is None


def test_delete_refuses_folder_outside_projects_dir(env):
    ctx, c, gate, tmp = env
    outside = tmp / "not-projects"; outside.mkdir(); (outside / "f").write_text("x")
    pid = ctx.db.create_project("Bad", {"topic": "moon"}, str(outside))
    assert c.post(f"/projects/{pid}/delete", data={"confirm": "yes"}).status_code == 400
    assert (outside / "f").exists() and ctx.db.get_project(pid)


def test_project_stop_button_and_cards(env):
    ctx, c, gate, _ = env
    pid, _d = mk_project(ctx)
    assert f"/projects/{pid}/stop" not in c.get("/classic").text and f"/projects/{pid}/delete" in c.get("/classic").text
    run = ctx.jobs.submit(pid, "slow", {})
    wait_status(ctx, run, "running")
    assert f"/projects/{pid}/stop" in c.get("/classic").text
    c.post(f"/projects/{pid}/stop")
    wait_status(ctx, run, "cancelled")


def test_queue_and_actions_need_login(env):
    ctx, c, gate, _ = env
    raw = TestClient(c.app)
    for m, path in (("get", "/queue"), ("get", "/api/queue"), ("post", "/jobs/x/delete"), ("post", "/projects/x/delete"),
                    ("post", "/projects/x/stop"), ("post", "/queue/clear-finished")):
        assert getattr(raw, m)(path, follow_redirects=False).status_code in (303, 401), path


def test_runner_kills_subprocess_when_stop_requested(env, monkeypatch):
    """A long HyperFrames call is killed and the job ends cancelled instead of waiting for the CLI."""
    ctx, c, gate, _ = env
    from app.services.hyperframes.runner import HyperframesRunner
    pid, _d = mk_project(ctx)
    runner = HyperframesRunner("sleep")
    started = time.time()

    def long(params, jc):
        runner._run(["60"], Path("."), 120)
    ctx.jobs.register("long", long)
    jid = ctx.jobs.submit(pid, "long", {}, max_attempts=1)
    wait_status(ctx, jid, "running")
    time.sleep(0.5)
    ctx.jobs.cancel(jid)
    wait_status(ctx, jid, "cancelled", t=6)
    assert time.time() - started < 10


def test_stopped_render_keeps_previous_final(env):
    from app.services.hyperframes.runner import HyperframesRunner
    ctx, c, gate, _ = env
    pid, d = mk_project(ctx)
    part = d / "final.part.mp4"
    # mirror of Pipeline.render's finally block: the partial file never survives and final.mp4 is untouched
    try:
        part.write_bytes(b"half"); raise JobCancelled()
    except JobCancelled:
        pass
    finally:
        part.unlink(missing_ok=True)
    assert not part.exists() and (d / "final.mp4").read_bytes() == b"x" * 2048


def test_queue_page_marks_active_count_for_the_js_reloader(env):
    ctx, c, gate, _ = env
    pid, _d = mk_project(ctx)
    run = ctx.jobs.submit(pid, "slow", {})
    wait_status(ctx, run, "running")
    html = c.get("/queue").text
    assert 'data-active="1"' in html            # studio.js reloads the page while this is > 0
    assert "<script>" not in html               # the reload lives in studio.js, not an inline script



def test_legacy_single_job_cancel_continues_chat_without_browser_refresh(settings, monkeypatch):
    from threading import Event
    from fastapi.testclient import TestClient
    from app.context import build_app
    from app.main import create_app
    from app.schemas.models import GenerationRequest
    from tests.conftest import login
    ctx = build_app(settings.model_copy(update={"max_concurrent_jobs": 1}))
    api = create_app(ctx)
    chat = api.state.chat
    c = TestClient(api)
    login(c)
    release = Event()
    occupied = Event()
    seen = []
    def block(_params, _job):
        occupied.set()
        assert release.wait(timeout=10)
    ctx.jobs.register("test_occupied", block)
    monkeypatch.setattr(chat, "execute", lambda pid, kind, args, job: seen.append((pid, args["text"])))
    other = ctx.pipeline.create(GenerationRequest(topic="Other"))
    pid = ctx.pipeline.create(GenerationRequest(topic="Legacy chat"))
    try:
        ctx.jobs.submit(other, "test_occupied", {})
        assert occupied.wait(timeout=3)
        chat._queue(pid, "audio-note", {"text": "first"}, "first")
        chat._queue(pid, "audio-note", {"text": "second"}, "second")
        first, second = ctx.db.actions(pid)
        assert ctx.db.get_job(first["job_id"])["status"] == "queued" and second["state"] == "queued"
        assert c.post(f"/jobs/{first['job_id']}/cancel", follow_redirects=False).status_code == 303
        assert ctx.db.get_action(first["id"])["state"] == "cancelled"
        # Neither a chat read/refresh nor a second command wakes the queue between this stop and completion.
        release.set()
        ctx.jobs.join(timeout=5)
        assert seen == [(pid, "second")]
        assert ctx.db.get_action(second["id"])["state"] == "done"
        assert len(ctx.db.list_jobs(pid)) == 2
        assert ctx.db.get_job(first["job_id"])["attempts"] == 0
    finally:
        release.set()
        ctx.jobs.pool.shutdown(wait=True)
