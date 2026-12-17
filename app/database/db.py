"""SQLite (WAL) persistence: projects, jobs, assets, settings, TTS/LLM cache index."""
from __future__ import annotations
import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects(
  id TEXT PRIMARY KEY, title TEXT, status TEXT, request TEXT, script TEXT, plan TEXT,
  dir TEXT, output TEXT, created_at REAL, updated_at REAL);
CREATE TABLE IF NOT EXISTS jobs(
  id TEXT PRIMARY KEY, project_id TEXT, kind TEXT, status TEXT, stage TEXT, progress REAL DEFAULT 0,
  attempts INTEGER DEFAULT 0, max_attempts INTEGER DEFAULT 2, params TEXT, error TEXT, log TEXT DEFAULT '',
  cancel INTEGER DEFAULT 0, created_at REAL, updated_at REAL);
CREATE TABLE IF NOT EXISTS integration_creates(
  operation_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, project_id TEXT NOT NULL, job_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS integration_draft_approvals(
  project_id TEXT PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
  draft_revision TEXT NOT NULL, approved_by TEXT NOT NULL, approved_at REAL NOT NULL,
  review_snapshot TEXT NOT NULL, invalidated_at REAL);
CREATE TABLE IF NOT EXISTS assets(
  id TEXT PRIMARY KEY, path TEXT, kind TEXT, source TEXT, source_url TEXT, title TEXT, creator TEXT,
  license TEXT, attribution TEXT, tags TEXT, width INTEGER, height INTEGER, dhash TEXT, sha256 TEXT,
  created_at REAL, uses INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS assets_url ON assets(source_url);
CREATE TABLE IF NOT EXISTS asset_scene_keywords(
  asset_id TEXT NOT NULL, scene_id TEXT NOT NULL, keywords TEXT NOT NULL, created_at REAL,
  PRIMARY KEY(asset_id, scene_id));
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS history(
  id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT, event TEXT, detail TEXT, ts REAL);
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT, role TEXT, kind TEXT DEFAULT 'text', text TEXT DEFAULT '',
  data TEXT, ts REAL);
CREATE INDEX IF NOT EXISTS messages_project ON messages(project_id, id);
CREATE TABLE IF NOT EXISTS chat_actions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT, kind TEXT, args TEXT, state TEXT DEFAULT 'queued',
  job_id TEXT, summary TEXT DEFAULT '', created_at REAL, updated_at REAL);
CREATE INDEX IF NOT EXISTS chat_actions_project ON chat_actions(project_id, state);
"""


class IntegrationQueueFull(Exception):
    pass


class Database:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self.conn() as c:
            c.executescript(SCHEMA)
            if "started_at" not in {r[1] for r in c.execute("PRAGMA table_info(jobs)")}:
                c.execute("ALTER TABLE jobs ADD COLUMN started_at REAL")
            if "title_locked" not in {r[1] for r in c.execute("PRAGMA table_info(projects)")}:
                c.execute("ALTER TABLE projects ADD COLUMN title_locked INTEGER DEFAULT 0")
            if "owner" not in {r[1] for r in c.execute("PRAGMA table_info(projects)")}:
                # integration-created projects carry owner='integration'; browser/chat projects keep ''
                c.execute("ALTER TABLE projects ADD COLUMN owner TEXT DEFAULT ''")

    @contextmanager
    def conn(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            c = sqlite3.connect(self.path, timeout=30)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA foreign_keys=ON")
            try:
                yield c
                c.commit()
            except Exception:
                c.rollback()
                raise
            finally:
                c.close()

    def journal_mode(self) -> str:
        with self.conn() as c:
            return c.execute("PRAGMA journal_mode").fetchone()[0]

    # projects
    def create_project(self, title: str, request: dict, project_dir: str, pid: str | None = None,
                       owner: str = "") -> str:
        pid = pid or uuid.uuid4().hex[:12]
        now = time.time()
        with self.conn() as c:
            c.execute("INSERT INTO projects(id, title, status, request, script, plan, dir, output, created_at, updated_at, owner)"
                      " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                      (pid, title, "created", json.dumps(request), None, None, project_dir, None, now, now, owner))
        return pid

    def has_integration_receipt_for_project(self, pid: str) -> bool:
        with self.conn() as c:
            return c.execute("SELECT 1 FROM integration_creates WHERE project_id=? LIMIT 1", (pid,)).fetchone() is not None

    def integration_create_receipt(self, operation_id: str) -> dict | None:
        with self.conn() as c:
            row = c.execute("SELECT * FROM integration_creates WHERE operation_id=?", (operation_id,)).fetchone()
            return dict(row) if row else None

    def integration_draft_approval(self, pid: str) -> dict | None:
        with self.conn() as c:
            row = c.execute("SELECT draft_revision, approved_by, approved_at, review_snapshot, invalidated_at "
                            "FROM integration_draft_approvals WHERE project_id=?", (pid,)).fetchone()
            return dict(row) if row else None

    def approve_integration_draft(self, pid: str, revision: str, admin: str, snapshot: str) -> None:
        with self.conn() as c:
            c.execute("INSERT INTO integration_draft_approvals "
                      "(project_id, draft_revision, approved_by, approved_at, review_snapshot) VALUES(?,?,?,?,?) "
                      "ON CONFLICT(project_id) DO UPDATE SET draft_revision=excluded.draft_revision, "
                      "approved_by=excluded.approved_by, approved_at=excluded.approved_at, "
                      "review_snapshot=excluded.review_snapshot, invalidated_at=NULL WHERE invalidated_at IS NOT NULL "
                      "OR draft_revision != excluded.draft_revision OR review_snapshot != excluded.review_snapshot", (pid, revision, admin, time.time(), snapshot))

    def reserve_integration_create(self, operation_id: str, fingerprint: str, title: str, request: dict,
                                   project_dir: str, project_id: str, kind: str, owner: str) -> tuple[str, str, bool]:
        """Commit the operation receipt, project, and initial job in a single transaction."""
        with self.conn() as c:
            c.execute("BEGIN IMMEDIATE")
            existing = c.execute("SELECT * FROM integration_creates WHERE operation_id=?", (operation_id,)).fetchone()
            if existing:
                if existing["fingerprint"] != fingerprint:
                    raise ValueError("Creation ID already used for a different request")
                return existing["project_id"], existing["job_id"], False
            count = c.execute("SELECT COUNT(*) FROM jobs JOIN projects ON jobs.project_id=projects.id "
                              "WHERE projects.owner=? AND jobs.status IN ('queued','running')", (owner,)).fetchone()[0]
            if count >= 50:
                raise IntegrationQueueFull()
            jid, now = uuid.uuid4().hex[:12], time.time()
            c.execute("INSERT INTO projects(id,title,status,request,dir,created_at,updated_at,owner) VALUES(?,?,?,?,?,?,?,?)",
                      (project_id, title, "created", json.dumps(request), project_dir, now, now, owner))
            c.execute("INSERT INTO jobs(id,project_id,kind,status,stage,params,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                      (jid, project_id, kind, "queued", "queued", json.dumps({"project_id": project_id}), now, now))
            c.execute("INSERT INTO integration_creates VALUES(?,?,?,?)", (operation_id, fingerprint, project_id, jid))
            return project_id, jid, True

    def update_project(self, pid: str, **fields: Any) -> None:
        if not fields:
            return
        for k, v in list(fields.items()):
            if isinstance(v, (dict, list)):
                fields[k] = json.dumps(v)
        fields["updated_at"] = time.time()
        sets = ",".join(f"{k}=?" for k in fields)
        with self.conn() as c:
            draft_fields = {key for key in ("request", "script", "plan") if key in fields}
            if draft_fields and c.execute("SELECT 1 FROM integration_draft_approvals WHERE project_id=? "
                                          "AND invalidated_at IS NULL", (pid,)).fetchone():
                prior = c.execute("SELECT request, script, plan FROM projects WHERE id=?", (pid,)).fetchone()
                if prior and any(prior[key] != fields[key] for key in draft_fields):
                    c.execute("UPDATE integration_draft_approvals SET invalidated_at=? WHERE project_id=?",
                              (fields["updated_at"], pid))
            c.execute(f"UPDATE projects SET {sets} WHERE id=?", (*fields.values(), pid))

    def get_project(self, pid: str) -> dict | None:
        with self.conn() as c:
            r = c.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
        return dict(r) if r else None

    def list_projects(self, limit: int = 100) -> list[dict]:
        with self.conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM projects ORDER BY created_at DESC LIMIT ?", (limit,))]

    # jobs
    def create_job(self, project_id: str, kind: str, params: dict, max_attempts: int = 2) -> str:
        jid = uuid.uuid4().hex[:12]
        now = time.time()
        with self.conn() as c:
            c.execute("INSERT INTO jobs(id,project_id,kind,status,stage,progress,attempts,max_attempts,params,created_at,updated_at)"
                      " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                      (jid, project_id, kind, "queued", "queued", 0, 0, max_attempts, json.dumps(params), now, now))
        return jid

    def claim_job(self, jid: str) -> dict | None:
        """Claim only a live queued job; a competing queued cancellation can win first."""
        now = time.time()
        with self.conn() as c:
            claimed = c.execute("UPDATE jobs SET status='running',attempts=attempts+1,error=NULL,started_at=?,updated_at=? "
                                "WHERE id=? AND status='queued' AND COALESCE(cancel,0)=0", (now, now, jid)).rowcount
            return dict(c.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()) if claimed else None

    def request_job_cancel(self, jid: str, *, stopped_process: bool = False) -> str | None:
        """Reconcile a cancelled queued job and its paired action in the same write."""
        now = time.time()
        with self.conn() as c:
            matched = c.execute("UPDATE jobs SET cancel=1,updated_at=?, "
                                "status=CASE WHEN status='queued' OR ? THEN 'cancelled' ELSE status END, "
                                "stage=CASE WHEN status='queued' OR ? THEN 'cancelled' ELSE stage END "
                                "WHERE id=? AND status IN ('queued','running')",
                                (now, stopped_process, stopped_process, jid)).rowcount
            if matched:
                c.execute("UPDATE chat_actions SET state='cancelled',updated_at=? WHERE job_id=? AND state='running' "
                          "AND EXISTS(SELECT 1 FROM jobs WHERE id=? AND status='cancelled')", (now, jid, jid))
            return c.execute("SELECT status FROM jobs WHERE id=?", (jid,)).fetchone()[0] if matched else None

    def update_job(self, jid: str, **f: Any) -> None:
        f["updated_at"] = time.time()
        sets = ",".join(f"{k}=?" for k in f)
        with self.conn() as c:
            c.execute(f"UPDATE jobs SET {sets} WHERE id=?", (*f.values(), jid))

    def hold_job_for_image_capacity(self, jid: str, message: str) -> bool:
        """End this attempt without retrying; a concurrent cancellation still wins."""
        with self.conn() as c:
            return bool(c.execute("UPDATE jobs SET status='failed',stage='media',error=?,updated_at=? "
                                  "WHERE id=? AND status='running' AND COALESCE(cancel,0)=0",
                                  (message, time.time(), jid)).rowcount)

    def retry_job_after_error(self, jid: str, error: str) -> bool:
        """Requeue a failed attempt only if a concurrent stop hasn't won."""
        with self.conn() as c:
            return bool(c.execute("UPDATE jobs SET status='queued',stage='retrying',error=?,updated_at=? "
                                  "WHERE id=? AND status='running' AND COALESCE(cancel,0)=0",
                                  (error, time.time(), jid)).rowcount)

    def append_log(self, jid: str, line: str) -> None:
        with self.conn() as c:
            c.execute("UPDATE jobs SET log = substr(log || ? || char(10), -20000), updated_at=? WHERE id=?",
                      (f"[{time.strftime('%H:%M:%S')}] {line}", time.time(), jid))

    def get_job(self, jid: str) -> dict | None:
        with self.conn() as c:
            r = c.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
        return dict(r) if r else None

    def list_jobs(self, project_id: str | None = None, limit: int = 100) -> list[dict]:
        q, a = "SELECT * FROM jobs", []
        if project_id:
            q += " WHERE project_id=?"
            a.append(project_id)
        q += " ORDER BY created_at DESC LIMIT ?"
        a.append(limit)
        with self.conn() as c:
            return [dict(r) for r in c.execute(q, a)]

    def unfinished_jobs(self) -> list[dict]:
        with self.conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM jobs WHERE status IN ('queued','running') ORDER BY created_at")]

    def delete_job(self, jid: str) -> None:
        with self.conn() as c:
            c.execute("DELETE FROM jobs WHERE id=?", (jid,))

    def delete_project_rows(self, pid: str) -> None:
        """Project row, its jobs and its history in one transaction."""
        with self.conn() as c:
            c.execute("DELETE FROM jobs WHERE project_id=?", (pid,))
            c.execute("DELETE FROM history WHERE project_id=?", (pid,))
            c.execute("DELETE FROM messages WHERE project_id=?", (pid,))
            c.execute("DELETE FROM chat_actions WHERE project_id=?", (pid,))
            c.execute("DELETE FROM projects WHERE id=?", (pid,))

    # settings
    def set_setting(self, key: str, value: Any) -> None:
        with self.conn() as c:
            c.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (key, json.dumps(value)))

    def get_settings(self) -> dict:
        with self.conn() as c:
            return {r["key"]: json.loads(r["value"]) for r in c.execute("SELECT * FROM settings")}

    def log_event(self, project_id: str, event: str, detail: str = "") -> None:
        with self.conn() as c:
            c.execute("INSERT INTO history(project_id,event,detail,ts) VALUES(?,?,?,?)", (project_id, event, detail, time.time()))

    def history(self, project_id: str) -> list[dict]:
        with self.conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM history WHERE project_id=? ORDER BY id DESC", (project_id,))]

    # chat: conversation per project, and the queue of edit actions
    def add_message(self, project_id: str, role: str, text: str, kind: str = "text", data: dict | None = None) -> int:
        with self.conn() as c:
            cur = c.execute("INSERT INTO messages(project_id,role,kind,text,data,ts) VALUES(?,?,?,?,?,?)",
                            (project_id, role, kind, text, json.dumps(data or {}), time.time()))
            return int(cur.lastrowid)

    def messages(self, project_id: str, after: int = 0) -> list[dict]:
        with self.conn() as c:
            rows = [dict(r) for r in c.execute("SELECT * FROM messages WHERE project_id=? AND id>? ORDER BY id", (project_id, after))]
        for r in rows:
            r["data"] = json.loads(r["data"] or "{}")
        return rows

    def recent_chat_text(self, project_id: str, limit: int = 60) -> list[dict]:
        # The managed view does not read legacy result payloads, audio URLs, or action arguments.
        with self.conn() as c:
            rows = c.execute("SELECT id,role,kind,text FROM messages WHERE project_id=? ORDER BY id DESC LIMIT ?",
                             (project_id, limit)).fetchall()
        return [dict(row) for row in reversed(rows)]

    def add_action(self, project_id: str, kind: str, args: dict, summary: str = "") -> int:
        now = time.time()
        with self.conn() as c:
            cur = c.execute("INSERT INTO chat_actions(project_id,kind,args,state,summary,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                            (project_id, kind, json.dumps(args, sort_keys=True), "queued", summary, now, now))
            return int(cur.lastrowid)

    def reserve_chat_action_job(self, pid: str, aid: int) -> str | None:
        """Publish a managed action/job together before any worker can finish it."""
        jid, now = uuid.uuid4().hex[:12], time.time()
        with self.conn() as c:
            claimed = c.execute("UPDATE chat_actions SET state='running',job_id=?,updated_at=? "
                                "WHERE id=? AND project_id=? AND state='queued'", (jid, now, aid, pid)).rowcount
            if not claimed:
                return None
            c.execute("INSERT INTO jobs(id,project_id,kind,status,stage,max_attempts,params,created_at,updated_at) "
                      "VALUES(?,?,'chat_action','queued','queued',2,?,?,?)",
                      (jid, pid, json.dumps({"project_id": pid, "action_id": aid}), now, now))
        return jid

    def recoverable_managed_actions(self, pid: str | None = None) -> list[str]:
        """Repair terminal action mirrors, then list managed projects with durable undispatched actions."""
        targets = "SELECT id FROM projects WHERE COALESCE(owner,'') != ''"
        params: tuple = ()
        if pid is not None:
            targets += " AND id=?"
            params = (pid,)
        with self.conn() as c:
            c.execute(f"UPDATE chat_actions SET state=COALESCE((SELECT status FROM jobs WHERE id=job_id), 'failed'), "
                      f"updated_at=? WHERE state='running' AND project_id IN ({targets}) "
                      "AND NOT EXISTS(SELECT 1 FROM jobs WHERE id=job_id AND status IN ('queued','running'))",
                      (time.time(), *params))
            return [r[0] for r in c.execute(f"SELECT DISTINCT project_id FROM chat_actions WHERE state='queued' "
                                           f"AND project_id IN ({targets}) ORDER BY project_id", params)]

    def update_action(self, aid: int, **f: Any) -> None:
        f["updated_at"] = time.time()
        sets = ",".join(f"{k}=?" for k in f)
        with self.conn() as c:
            c.execute(f"UPDATE chat_actions SET {sets} WHERE id=?", (*f.values(), aid))

    def get_action(self, aid: int) -> dict | None:
        with self.conn() as c:
            r = c.execute("SELECT * FROM chat_actions WHERE id=?", (aid,)).fetchone()
        if not r:
            return None
        d = dict(r)
        d["args"] = json.loads(d["args"] or "{}")
        return d

    def actions(self, project_id: str, states: tuple[str, ...] = ("queued", "running")) -> list[dict]:
        q = ",".join("?" for _ in states)
        with self.conn() as c:
            rows = [dict(r) for r in c.execute(f"SELECT * FROM chat_actions WHERE project_id=? AND state IN ({q}) ORDER BY id",
                                               (project_id, *states))]
        for r in rows:
            r["args"] = json.loads(r["args"] or "{}")
        return rows
