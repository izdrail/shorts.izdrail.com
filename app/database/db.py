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
CREATE TABLE IF NOT EXISTS assets(
  id TEXT PRIMARY KEY, path TEXT, kind TEXT, source TEXT, source_url TEXT, title TEXT, creator TEXT,
  license TEXT, attribution TEXT, tags TEXT, width INTEGER, height INTEGER, dhash TEXT, sha256 TEXT,
  created_at REAL, uses INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS assets_url ON assets(source_url);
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
    def create_project(self, title: str, request: dict, project_dir: str, pid: str | None = None) -> str:
        pid = pid or uuid.uuid4().hex[:12]
        now = time.time()
        with self.conn() as c:
            c.execute("INSERT INTO projects(id, title, status, request, script, plan, dir, output, created_at, updated_at)"
                      " VALUES(?,?,?,?,?,?,?,?,?,?)",
                      (pid, title, "created", json.dumps(request), None, None, project_dir, None, now, now))
        return pid

    def update_project(self, pid: str, **fields: Any) -> None:
        if not fields:
            return
        for k, v in list(fields.items()):
            if isinstance(v, (dict, list)):
                fields[k] = json.dumps(v)
        fields["updated_at"] = time.time()
        sets = ",".join(f"{k}=?" for k in fields)
        with self.conn() as c:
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

    def update_job(self, jid: str, **f: Any) -> None:
        f["updated_at"] = time.time()
        sets = ",".join(f"{k}=?" for k in f)
        with self.conn() as c:
            c.execute(f"UPDATE jobs SET {sets} WHERE id=?", (*f.values(), jid))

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

    def add_action(self, project_id: str, kind: str, args: dict, summary: str = "") -> int:
        now = time.time()
        with self.conn() as c:
            cur = c.execute("INSERT INTO chat_actions(project_id,kind,args,state,summary,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                            (project_id, kind, json.dumps(args, sort_keys=True), "queued", summary, now, now))
            return int(cur.lastrowid)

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
