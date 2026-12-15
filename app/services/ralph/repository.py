"""Additive SQLite ledger. All claims/transitions are fenced and atomic."""
from __future__ import annotations

import json
import time
import uuid
from contextlib import contextmanager
from typing import Callable

from app.database.db import Database

SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS ralph_runs (
 id TEXT PRIMARY KEY, owner TEXT NOT NULL, request_id TEXT NOT NULL, config TEXT NOT NULL,
 state TEXT NOT NULL, parent_id TEXT REFERENCES ralph_runs(id), deadline REAL NOT NULL,
 created_at REAL NOT NULL, updated_at REAL NOT NULL, lease TEXT, lease_until REAL,
 next_after REAL NOT NULL DEFAULT 0, UNIQUE(owner,request_id));
CREATE UNIQUE INDEX IF NOT EXISTS ralph_active_owner ON ralph_runs(owner)
 WHERE state IN ('queued','running','paused');
CREATE INDEX IF NOT EXISTS ralph_next_run ON ralph_runs(state,next_after,lease_until);
CREATE TABLE IF NOT EXISTS ralph_steps (
 run_id TEXT NOT NULL REFERENCES ralph_runs(id), n INTEGER NOT NULL, tool TEXT NOT NULL,
 params TEXT NOT NULL, rationale TEXT NOT NULL, state TEXT NOT NULL, result TEXT,
 PRIMARY KEY(run_id,n));
CREATE TABLE IF NOT EXISTS ralph_attempts (
 id TEXT PRIMARY KEY, run_id TEXT NOT NULL, step INTEGER NOT NULL, ordinal INTEGER NOT NULL,
 state TEXT NOT NULL, started_at REAL NOT NULL, finished_at REAL, error_code TEXT,
 UNIQUE(run_id,step,ordinal), FOREIGN KEY(run_id,step) REFERENCES ralph_steps(run_id,n));
CREATE UNIQUE INDEX IF NOT EXISTS ralph_attempt_inflight ON ralph_attempts(run_id) WHERE state='running';
CREATE TABLE IF NOT EXISTS ralph_events (
 id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL REFERENCES ralph_runs(id),
 type TEXT NOT NULL, ts REAL NOT NULL, detail TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ralph_run_events ON ralph_events(run_id,id);
"""


class Conflict(Exception):
    pass


def pack(value) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, allow_nan=False)


def decode(row, *fields) -> dict:
    out = dict(row)
    for field in fields:
        if out.get(field) is not None:
            out[field] = json.loads(out[field])
    return out


class Repository:
    def __init__(self, db: Database, clock: Callable[[], float] = time.time):
        self.db, self.clock = db, clock
        with db.conn() as c:
            c.executescript("BEGIN IMMEDIATE;\n" + SCHEMA_V1 + "\nCOMMIT;")

    @contextmanager
    def write(self):
        with self.db.conn() as c:
            c.execute("BEGIN IMMEDIATE")
            yield c

    def emit(self, c, run_id, kind, **detail):
        c.execute("INSERT INTO ralph_events(run_id,type,ts,detail) VALUES(?,?,?,?)",
                  (run_id, kind, self.clock(), pack(detail)))

    def start(self, owner: str, request_id: str, config: dict | None = None, parent_id: str | None = None) -> str:
        with self.write() as c:
            if parent_id:
                parent = c.execute("SELECT config,state FROM ralph_runs WHERE id=? AND owner=?",
                                   (parent_id, owner)).fetchone()
                if not parent:
                    raise KeyError(parent_id)
                if parent["state"] not in {"completed", "failed", "stopped", "budget_exhausted"}:
                    raise Conflict("only a terminal run can restart")
                config = json.loads(parent["config"])
            assert config is not None
            prior = c.execute("SELECT id,config,parent_id FROM ralph_runs WHERE owner=? AND request_id=?",
                              (owner, request_id)).fetchone()
            if prior:
                if (prior["config"], prior["parent_id"]) != (pack(config), parent_id):
                    raise Conflict("request ID already used with different inputs")
                return prior["id"]
            if c.execute("SELECT 1 FROM ralph_runs WHERE owner=? AND state IN ('queued','running','paused')",
                         (owner,)).fetchone():
                raise Conflict("a fixture run is already active")
            rid, now = uuid.uuid4().hex, self.clock()
            c.execute("INSERT INTO ralph_runs(id,owner,request_id,config,state,parent_id,deadline,created_at,updated_at) "
                      "VALUES(?,?,?,?,'queued',?,?,?,?)",
                      (rid, owner, request_id, pack(config), parent_id, now + config["max_seconds"], now, now))
            self.emit(c, rid, "run.state_changed", state="queued", parent_id=parent_id)
            return rid

    def _state(self, c, rid, state, *, reason=None, next_after=0):
        c.execute("UPDATE ralph_runs SET state=?,updated_at=?,lease=NULL,lease_until=NULL,next_after=? WHERE id=?",
                  (state, self.clock(), next_after, rid))
        self.emit(c, rid, "run.state_changed", state=state, reason=reason)

    def _interrupt(self, c, rid, reason):
        row = c.execute("SELECT id,step FROM ralph_attempts WHERE run_id=? AND state='running'", (rid,)).fetchone()
        if row:
            c.execute("UPDATE ralph_attempts SET state='interrupted',finished_at=?,error_code=? WHERE id=?",
                      (self.clock(), reason, row["id"]))
            self.emit(c, rid, "tool.interrupted", attempt_id=row["id"], step=row["step"], reason=reason)

    def claim(self) -> dict | None:
        with self.write() as c:
            now = self.clock()
            row = c.execute("SELECT * FROM ralph_runs WHERE (state='queued' AND next_after<=?) "
                            "OR (state='running' AND lease_until<=?) OR (state='paused' AND deadline<=?) "
                            "ORDER BY created_at LIMIT 1", (now, now, now)).fetchone()
            if not row:
                return None
            rid = row["id"]
            if row["state"] == "running":
                self._interrupt(c, rid, "expired_lease")
            if row["deadline"] <= now:
                self._state(c, rid, "budget_exhausted", reason="deadline")
                return None
            token = uuid.uuid4().hex
            c.execute("UPDATE ralph_runs SET state='running',lease=?,lease_until=?,updated_at=? WHERE id=?",
                      (token, now + 16, now, rid))
            self.emit(c, rid, "run.state_changed", state="running")
            out = decode(row, "config")
            out["lease"] = token
            return out

    def _owned(self, c, run):
        return c.execute("SELECT 1 FROM ralph_runs WHERE id=? AND lease=? AND state='running' AND lease_until>?",
                         (run["id"], run["lease"], self.clock())).fetchone() is not None

    def record_plan(self, run, previous, tool, params, rationale):
        with self.write() as c:
            if not self._owned(c, run):
                return None
            rid = run["id"]
            if previous and previous["state"] == "planned":
                return previous["n"]
            n = previous["n"] + 1 if previous else 1
            if n > run["config"]["max_steps"]:
                self._state(c, rid, "budget_exhausted", reason="steps")
                return None
            c.execute("INSERT INTO ralph_steps VALUES(?,?,?,?,?,'planned',NULL)",
                      (rid, n, tool, pack(params), rationale))
            self.emit(c, rid, "iteration.planned", step=n, tool=tool, rationale=rationale)
            return n

    def latest_step(self, rid):
        with self.db.conn() as c:
            row = c.execute("SELECT * FROM ralph_steps WHERE run_id=? ORDER BY n DESC LIMIT 1", (rid,)).fetchone()
            return decode(row, "params", "result") if row else None

    def begin_attempt(self, run, step, max_attempts):
        with self.write() as c:
            if not self._owned(c, run):
                return None
            rid, now = run["id"], self.clock()
            if run["deadline"] <= now:
                self._state(c, rid, "budget_exhausted", reason="deadline")
                return None
            if c.execute("SELECT 1 FROM ralph_attempts WHERE run_id=? AND state='running'", (rid,)).fetchone():
                return None
            n = c.execute("SELECT COUNT(*) FROM ralph_attempts WHERE run_id=? AND step=?", (rid, step)).fetchone()[0] + 1
            if n > max_attempts:
                c.execute("UPDATE ralph_steps SET state='failed' WHERE run_id=? AND n=?", (rid, step))
                self._state(c, rid, "failed", reason="attempt_limit")
                return None
            aid = uuid.uuid4().hex
            c.execute("INSERT INTO ralph_attempts(id,run_id,step,ordinal,state,started_at) VALUES(?,?,?,?,'running',?)",
                      (aid, rid, step, n, now))
            self.emit(c, rid, "tool.started", step=step, attempt_id=aid, ordinal=n)
            return aid, n

    def finish(self, run, step, attempt, *, result=None, error=None, retry=False):
        with self.write() as c:
            if not self._owned(c, run):
                return False
            rid, now = run["id"], self.clock()
            expired = run["deadline"] <= now
            if expired:
                error, retry, result = "deadline", False, None
            changed = c.execute("UPDATE ralph_attempts SET state=?,finished_at=?,error_code=? "
                                "WHERE id=? AND run_id=? AND step=? AND state='running'",
                                ("failed" if error else "completed", now, error, attempt, rid, step)).rowcount
            if changed != 1:
                return False
            self.emit(c, rid, "tool.finished", step=step, attempt_id=attempt, error_code=error)
            if retry:
                self.emit(c, rid, "tool.retry_scheduled", step=step, attempt_id=attempt)
                self._state(c, rid, "queued", reason=error, next_after=now + 0.25)
            elif error:
                c.execute("UPDATE ralph_steps SET state='failed' WHERE run_id=? AND n=?", (rid, step))
                self._state(c, rid, "budget_exhausted" if expired else "failed", reason=error)
            else:
                c.execute("UPDATE ralph_steps SET state='completed',result=? WHERE run_id=? AND n=?",
                          (pack(result), rid, step))
                self.emit(c, rid, "qa.recorded", step=step, sha256=result["sha256"], ok=result["ok"])
                self._state(c, rid, "completed" if result["ok"] else "queued", reason="fixture_qa")
            return True

    def terminal(self, run, state, reason):
        with self.write() as c:
            if self._owned(c, run):
                self._state(c, run["id"], state, reason=reason)

    def control(self, rid, owner, action):
        transitions = {"pause": ({"queued", "running"}, "paused"), "resume": ({"paused"}, "queued"),
                       "stop": ({"queued", "running", "paused"}, "stopped")}
        with self.write() as c:
            row = c.execute("SELECT state,deadline FROM ralph_runs WHERE id=? AND owner=?", (rid, owner)).fetchone()
            if not row:
                raise KeyError(rid)
            allowed, target = transitions[action]
            if row["state"] == target:
                return target
            if row["state"] not in allowed:
                raise Conflict("action does not apply to current run state")
            if row["deadline"] <= self.clock():
                target = "budget_exhausted"
            self._interrupt(c, rid, action)
            self._state(c, rid, target, reason=action)
            return target

    def view(self, rid, owner):
        with self.db.conn() as c:
            c.execute("BEGIN")
            row = c.execute("SELECT id,config,state,parent_id,deadline,created_at,updated_at FROM ralph_runs "
                            "WHERE id=? AND owner=?", (rid, owner)).fetchone()
            if not row:
                raise KeyError(rid)
            return {**decode(row, "config"),
                    "steps": [decode(r, "params", "result") for r in c.execute(
                        "SELECT n,tool,params,rationale,state,result FROM ralph_steps WHERE run_id=? ORDER BY n", (rid,))],
                    "attempts": [dict(r) for r in c.execute(
                        "SELECT id,step,ordinal,state,started_at,finished_at,error_code FROM ralph_attempts "
                        "WHERE run_id=? ORDER BY step,ordinal", (rid,))]}

    def events(self, rid, owner, after):
        with self.db.conn() as c:
            if not c.execute("SELECT 1 FROM ralph_runs WHERE id=? AND owner=?", (rid, owner)).fetchone():
                raise KeyError(rid)
            return [decode(r, "detail") for r in c.execute(
                "SELECT id,run_id,type,ts,detail FROM ralph_events WHERE run_id=? AND id>? ORDER BY id LIMIT 100",
                (rid, after))]
