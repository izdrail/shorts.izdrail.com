"""Session-only API and worker for the opt-in RALPH fixture, not a managed peer API."""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Literal
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from app.services.ralph.planner import FixturePlanner
from app.services.ralph.repository import Conflict, Repository
from app.services.ralph.worker import Worker

log = logging.getLogger(__name__)


class StartFixture(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    fixture: Literal["portrait", "repair"] = "portrait"
    max_steps: int = Field(default=2, ge=1, le=2, strict=True)
    max_seconds: int = Field(default=30, ge=1, le=60, strict=True)


class RestartFixture(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID


def require_intent(x_shorts_ralph: str = Header(default="")) -> None:
    # Cross-site form requests cannot supply this header. This router exposes no CORS.
    if x_shorts_ralph != "1":
        raise HTTPException(403, "missing RALPH intent header")


async def work_loop(worker: Worker, stopped: asyncio.Event) -> None:
    while not stopped.is_set():
        try:
            if await asyncio.to_thread(worker.tick):
                continue
        except Exception:
            log.exception("RALPH fixture worker tick failed")
        try:
            await asyncio.wait_for(stopped.wait(), timeout=0.2)
        except asyncio.TimeoutError:
            pass


def install(api: FastAPI, db, owner: str):
    repo = Repository(db)
    worker = Worker(repo)

    @asynccontextmanager
    async def lifespan(_app):
        stopped = asyncio.Event()
        job = asyncio.create_task(work_loop(worker, stopped))
        try:
            yield
        finally:
            stopped.set()
            await job

    def use(response, operation, *params):
        response.headers["Cache-Control"] = "no-store"
        try:
            return operation(*params)
        except KeyError as exc:
            raise HTTPException(404, "unknown run") from exc
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from exc

    @api.get("/api/ralph/tools")
    def tools(response: Response):
        response.headers["Cache-Control"] = "no-store"
        return {"mode": "offline_fixture", "planner": FixturePlanner.id, "tools": worker.tools.catalog()}

    @api.post("/api/ralph/runs", status_code=202, dependencies=[Depends(require_intent)])
    def start(body: StartFixture, response: Response):
        config = body.model_dump(exclude={"request_id"})
        config["planner"] = FixturePlanner.id
        return {"run_id": use(response, repo.start, owner, str(body.request_id), config)}

    @api.get("/api/ralph/runs/{run_id}")
    def view(run_id: str, response: Response):
        return use(response, repo.view, run_id, owner)

    @api.get("/api/ralph/runs/{run_id}/events")
    def events(run_id: str, response: Response, after: int = 0):
        if not 0 <= after < 2**63:
            raise HTTPException(422, "invalid event cursor")
        rows = use(response, repo.events, run_id, owner, after)
        return {"events": rows, "next_after": rows[-1]["id"] if rows else after}

    @api.post("/api/ralph/runs/{run_id}/restart", status_code=202, dependencies=[Depends(require_intent)])
    def restart(run_id: str, body: RestartFixture, response: Response):
        return {"run_id": use(response, repo.start, owner, str(body.request_id), None, run_id)}

    @api.post("/api/ralph/runs/{run_id}/{action}", dependencies=[Depends(require_intent)])
    def control(run_id: str, action: Literal["pause", "resume", "stop"], response: Response):
        return {"state": use(response, repo.control, run_id, owner, action)}

    return lifespan
