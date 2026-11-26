"""Retention: remove stale temporary render work dirs and tmp/ folders older than temp_retention_days."""
from __future__ import annotations
import shutil
import time
from pathlib import Path


def cleanup_temp(projects_dir: Path, retention_days: int, now: float | None = None) -> list[str]:
    cutoff = (now or time.time()) - retention_days * 86400
    removed: list[str] = []
    for proj in projects_dir.glob("*"):
        if not proj.is_dir():
            continue
        for pat in ("work-*", "tmp"):
            for d in proj.glob(pat):
                if d.is_dir() and d.stat().st_mtime < cutoff:
                    shutil.rmtree(d, ignore_errors=True)
                    removed.append(str(d))
    return removed
