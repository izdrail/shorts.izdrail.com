"""Project deletion: stop its jobs, remove its folder, then its database rows."""
from __future__ import annotations

import shutil
from pathlib import Path

from app.database.db import Database
from app.jobs.manager import JobBusy, JobManager


class DeleteRefused(Exception):
    pass


def delete_project(db: Database, jobs: JobManager, projects_dir: Path, pid: str, stop_wait: float = 30) -> dict:
    """Returns {"files": bool, "jobs": n}. Raises KeyError (unknown), JobBusy (a job would not stop in time) or
    DeleteRefused (folder outside the projects directory). Shared library assets (images, voices, music) are kept."""
    p = db.get_project(pid)
    if not p:
        raise KeyError(pid)
    jobs.stop_project(pid, wait=stop_wait)
    if any(j["status"] == "running" for j in jobs.active_jobs(pid)):
        raise JobBusy(pid)
    d = Path(p["dir"]).resolve() if p.get("dir") else None
    root = projects_dir.resolve()
    removed = False
    if d is not None:
        if d == root or root not in d.parents:
            raise DeleteRefused(f"{d} is not inside the projects directory")
        if d.exists():
            shutil.rmtree(d)  # errors propagate: the project row stays so the delete can be retried
            removed = True
    n = len(db.list_jobs(pid, 10000))
    for j in db.list_jobs(pid, 10000):
        jobs.delete(j["id"]) if j["status"] != "running" else None
    db.delete_project_rows(pid)
    return {"files": removed, "jobs": n}
