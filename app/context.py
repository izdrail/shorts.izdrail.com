"""Application wiring."""
from __future__ import annotations
from dataclasses import dataclass

from app.config import Settings, get_settings
from app.database.db import Database
from app.jobs.manager import JobContext, JobManager
from app.services.pipeline import Pipeline


@dataclass
class App:
    settings: Settings
    db: Database
    jobs: JobManager
    pipeline: Pipeline


def build_app(settings: Settings | None = None, pipeline: Pipeline | None = None) -> App:
    s = settings or get_settings()
    db = Database(s.db_path)
    for k, v in db.get_settings().items():   # offline-images choices made in the UI survive a restart
        if (k.startswith("image_offline_") or k in ("image_prompt_template", "image_style_photo", "image_style_cartoon", "image_style", "image_style_custom", "image_negative", "default_transition")) and hasattr(s, k):
            object.__setattr__(s, k, v)
    pl = pipeline or Pipeline(s, db)
    jobs = JobManager(db, s.max_concurrent_jobs)

    def prepare(params: dict, ctx: JobContext) -> None:
        pl.prepare(params["project_id"], ctx, fresh_script=params.get("fresh", False))

    def render(params: dict, ctx: JobContext) -> None:
        pl.render(params["project_id"], ctx, quality=params.get("quality", "standard"))

    def full(params: dict, ctx: JobContext) -> None:
        pl.prepare(params["project_id"], ctx, fresh_script=params.get("fresh", False))
        pl.render(params["project_id"], ctx, quality=params.get("quality", "standard"))

    jobs.register("prepare", prepare)
    jobs.register("render", render)
    jobs.register("full", full)
    return App(s, db, jobs, pl)
