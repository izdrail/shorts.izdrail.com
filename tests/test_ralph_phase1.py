from __future__ import annotations

import shutil
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.database.db import Database
from app.main import create_app
from app.services.ralph.repository import Conflict, Repository
from app.services.ralph.tools import ClipMeasurement, MEASURE_CLIP, Registry, TransientToolError, fixture_registry
from app.services.ralph.worker import Worker
from conftest import login

START = {"fixture": "portrait", "max_steps": 2, "max_seconds": 30, "planner": "fixture-planner@1"}
INTENT = {"X-Shorts-Ralph": "1"}
BASE = "/api/ralph/runs"


class Clock:
    value = 100.0

    def __call__(self):
        return self.value


def record(inputs, deadline):
    portrait = inputs.clip == "portrait"
    return ClipMeasurement(sha256=("a" if portrait else "b") * 64, ok=portrait,
                           width=180 if portrait else 320, height=320 if portrait else 180,
                           fps="24/1", duration=2.0, video_codec="h264", audio_codec="aac",
                           lufs=-21.0, size_bytes=10, failures=[] if portrait else ["wrong_dimensions"])


def fake(handler=record):
    return Registry(replace(fixture_registry().get(MEASURE_CLIP), handler=handler))


def test_real_offline_fixture_correction(tmp_path, monkeypatch):
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        pytest.skip("FFmpeg/ffprobe required for the real offline fixture")

    def no_network(*args, **kwargs):
        raise AssertionError("offline RALPH must not open network connections")

    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(socket.socket, "connect", no_network)
    repo = Repository(Database(tmp_path / "studio.db"))
    worker = Worker(repo)
    rid = repo.start("admin", "request", {**START, "fixture": "repair"})
    assert worker.tick()
    assert repo.view(rid, "admin")["state"] == "queued"
    assert worker.tick()
    view = repo.view(rid, "admin")
    assert view["state"] == "completed"
    assert len(view["attempts"]) == 2
    first, final = [step["result"] for step in view["steps"]]
    assert first["ok"] is False and first["failures"] == ["wrong_dimensions"]
    assert (first["width"], first["height"]) == (320, 180)
    assert final["ok"] is True and (final["width"], final["height"], final["fps"]) == (180, 320, "24/1")
    assert final["duration"] == pytest.approx(2, abs=0.1)
    assert final["video_codec"] == "h264" and final["audio_codec"] == "aac"
    assert final["lufs"] is not None and -55 < final["lufs"] < 0
    assert first["sha256"] != final["sha256"]
    print("RALPH real fixture QA:", first, final)
    assert not worker.tick()


def test_control_receipts_restart_and_same_owner_guard(tmp_path):
    repo = Repository(Database(tmp_path / "studio.db"))
    rid = repo.start("admin", "request", START)
    assert repo.start("admin", "request", START) == rid
    with pytest.raises(Conflict):
        repo.start("admin", "request", {**START, "fixture": "repair"})
    with pytest.raises(Conflict):
        repo.start("admin", "other", START)
    with pytest.raises(KeyError):
        repo.events(rid, "another_admin", 0)
    assert repo.control(rid, "admin", "pause") == "paused"
    assert not Worker(repo, fake()).tick()
    assert repo.control(rid, "admin", "resume") == "queued"
    assert repo.control(rid, "admin", "stop") == "stopped"
    restarted = repo.start("admin", "new", parent_id=rid)
    assert restarted != rid and repo.start("admin", "new", parent_id=rid) == restarted
    assert repo.view(restarted, "admin")["parent_id"] == rid
    assert Worker(repo, fake()).tick()
    assert repo.view(restarted, "admin")["state"] == "completed"
    events = repo.events(restarted, "admin", 0)
    assert repo.events(restarted, "admin", events[2]["id"]) == events[3:]
    assert {e["type"] for e in events} == {"run.state_changed", "iteration.planned", "tool.started", "tool.finished", "qa.recorded"}


def test_retry_and_iteration_deadline_budgets(tmp_path):
    clock = Clock()
    repo = Repository(Database(tmp_path / "studio.db"), clock)
    rid = repo.start("admin", "request", {**START, "fixture": "repair", "max_steps": 1})
    calls = []

    def flaky(inputs, deadline):
        calls.append(inputs.clip)
        if len(calls) == 1:
            raise TransientToolError("secret diagnostic must not be recorded")
        return record(inputs, deadline)

    worker = Worker(repo, fake(flaky))
    assert worker.tick() and not worker.tick()
    clock.value += 1
    assert worker.tick() and worker.tick()
    view = repo.view(rid, "admin")
    assert [x["state"] for x in view["attempts"]] == ["failed", "completed"]
    assert view["state"] == "budget_exhausted" and calls == ["landscape", "landscape"]
    assert all("secret" not in str(e) for e in repo.events(rid, "admin", 0))
    expired = repo.start("admin", "will-expire", {**START, "max_seconds": 1})
    assert repo.control(expired, "admin", "pause") == "paused"
    clock.value += 2
    assert not worker.tick()
    assert repo.view(expired, "admin")["state"] == "budget_exhausted"


def test_expired_claim_recovers_once_and_fences_old_attempt(tmp_path):
    path = tmp_path / "studio.db"
    clock = Clock()
    repo = Repository(Database(path), clock)
    rid = repo.start("admin", "request", START)
    stale = repo.claim()
    num = repo.record_plan(stale, None, MEASURE_CLIP, {"clip": "portrait"}, "Check clip.")
    aid, _ordinal = repo.begin_attempt(stale, num, 2)
    clock.value += 17
    reopened = Repository(Database(path), clock)
    assert Worker(reopened, fake()).tick() and not Worker(reopened, fake()).tick()
    assert not repo.finish(stale, num, aid, error="stale")
    view = reopened.view(rid, "admin")
    assert len(view["steps"]) == 1 and view["state"] == "completed"
    assert [(r["ordinal"], r["state"], r["error_code"]) for r in view["attempts"]] == [
        (1, "interrupted", "expired_lease"), (2, "completed", None)]


def test_control_fences_in_flight_and_claims_serialize(tmp_path):
    repo = Repository(Database(tmp_path / "studio.db"))
    alternate = Repository(Database(repo.db.path))
    rid = repo.start("admin", "request", START)
    entered, release = threading.Event(), threading.Event()

    def handler(inputs, deadline):
        entered.set()
        assert release.wait(5)
        return record(inputs, deadline)

    with ThreadPoolExecutor() as pool:
        f = pool.submit(Worker(repo, fake(handler)).tick)
        try:
            assert entered.wait(5)
            assert not Worker(alternate, fake()).tick()
            assert alternate.control(rid, "admin", "stop") == "stopped"
        finally:
            release.set()
        assert f.result(5)
    view = repo.view(rid, "admin")
    assert view["state"] == "stopped" and view["steps"][0]["result"] is None
    assert view["attempts"][0]["state"] == "interrupted"


def test_flag_off_does_not_add_state_or_routes_and_prod_is_denied(tmp_path, monkeypatch):
    from app.context import build_app
    for env, flag in (("local", False), ("production", True), ("disabled", True)):
        s = Settings(data_dir=str(tmp_path), ralph_fixture_enabled=flag, ralph_environment=env)
        ctx = build_app(s)
        with TestClient(create_app(ctx)) as client:
            login(client)
            assert client.get("/api/ralph/tools").status_code == 404
        with ctx.db.conn() as c:
            assert not c.execute("SELECT 1 FROM sqlite_master WHERE name='ralph_runs'").fetchone()


def test_session_api_with_fake_provider_and_no_legacy_jobs(tmp_path, monkeypatch):
    from app.context import build_app
    monkeypatch.setattr("app.services.ralph.worker.fixture_registry", fake)
    ctx = build_app(Settings(data_dir=str(tmp_path), ralph_fixture_enabled=True, ralph_environment="staging"))
    with TestClient(create_app(ctx)) as client:
        assert client.get("/api/ralph/tools").status_code == 401
        assert client.get("/api/ralph/tools", headers={"Authorization": "Bearer bogus"}).status_code == 401
        login(client)
        tools = client.get("/api/ralph/tools")
        assert tools.status_code == 200 and [t["id"] for t in tools.json()["tools"]] == [MEASURE_CLIP]
        body = {"request_id": str(uuid4()), "fixture": "repair"}
        assert client.post(BASE, json=body).status_code == 403
        assert client.post(BASE, json={**body, "approval": True}, headers=INTENT).status_code == 422
        res = client.post(BASE, json=body, headers=INTENT)
        assert res.status_code == 202
        rid = res.json()["run_id"]
        assert client.post(BASE, json=body, headers=INTENT).json()["run_id"] == rid
        limit = time.monotonic() + 5
        while time.monotonic() < limit:
            run = client.get(f"{BASE}/{rid}").json()
            if run["state"] == "completed":
                break
            time.sleep(0.05)
        assert run["state"] == "completed" and len(run["steps"]) == 2
        events = client.get(f"{BASE}/{rid}/events").json()
        assert client.get(f"{BASE}/{rid}/events", params={"after": events["next_after"]}).json()["events"] == []
        assert client.get(f"{BASE}/{rid}/events", params={"after": 2**63}).status_code == 422
        assert client.post(f"{BASE}/{rid}/publish", headers=INTENT).status_code == 422
        assert ctx.db.list_jobs() == []


@pytest.mark.parametrize("tool,params", [("publish_youtube_short", {}),
                                         (MEASURE_CLIP, {"clip": "portrait", "path": "/tmp/no"})])
def test_invalid_planner_decisions_never_dispatch(tmp_path, tool, params):
    from app.services.ralph.planner import Decision

    class RejectPlanner:
        def decide(self, config, previous):
            return Decision(tool, params, "Should not run.")

    def handler(*args):
        pytest.fail("unapproved tool/input reached handler")

    repo = Repository(Database(tmp_path / "studio.db"))
    rid = repo.start("admin", "request", START)
    assert Worker(repo, fake(handler), RejectPlanner()).tick()
    view = repo.view(rid, "admin")
    assert view["state"] == "failed" and view["attempts"] == []
    assert repo.events(rid, "admin", 0)[-1]["detail"]["reason"] == "tool_policy_rejected"


def test_schema_init_is_additive(tmp_path):
    db = Database(tmp_path / "studio.db")
    pid = db.create_project("Old draft", {"topic": "fixture"}, str(tmp_path / "old"))
    before = db.get_project(pid)
    for _ in range(2):
        Repository(Database(db.path))
        assert db.get_project(pid) == before
        assert db.list_jobs() == []
