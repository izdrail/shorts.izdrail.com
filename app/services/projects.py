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


def used_asset_ids(projects_dir: Path) -> set[str]:
    """Library assets referenced by any project's scene plan."""
    import json
    ids: set[str] = set()
    for f in projects_dir.glob("*/scene_plan.json"):
        try:
            plan = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        for sc in plan.get("scenes", []):
            m = sc.get("media") or {}
            if m.get("asset_id"):
                ids.add(m["asset_id"])
    return ids


def clear_images(db: Database, lib, projects_dir: Path, cache_dir: Path, scope: str = "all", include_used: bool = False) -> dict:
    """Delete library images. scope 'ai' = only AI-generated ones, 'all' = every image. Images used by an existing project's
    plan are kept unless include_used (otherwise that project could no longer be rendered)."""
    rows = lib.all()
    if scope == "ai":
        rows = [r for r in rows if (r["source"] or "") == "ai-generated"]
    used = used_asset_ids(projects_dir)
    doomed = [r["id"] for r in rows if include_used or r["id"] not in used]
    kept = len(rows) - len(doomed)
    n = lib.delete(doomed)
    cache_removed = 0
    if scope in ("ai", "all"):
        for f in (cache_dir / "media").glob("gen_*.jpg"):  # raw copies of generated images
            if include_used or not kept:
                f.unlink(missing_ok=True)
                cache_removed += 1
    return {"deleted": n, "kept_in_use": kept, "cache_files": cache_removed}


def delete_all_projects(db: Database, jobs: JobManager, projects_dir: Path) -> dict:
    done, failed = 0, []
    for p in db.list_projects(100000):
        if p.get("owner"):
            continue  # managed by the owning channel, never by legacy bulk deletion
        try:
            delete_project(db, jobs, projects_dir, p["id"], stop_wait=15)
            done += 1
        except (JobBusy, DeleteRefused, OSError) as exc:
            failed.append({"id": p["id"], "title": p["title"], "why": type(exc).__name__})
    return {"deleted": done, "failed": failed}
