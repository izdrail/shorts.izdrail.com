"""Signed-in scene narration edits, admitted to the existing Shorts job queue."""
from __future__ import annotations

import json
import time
from uuid import uuid4
from typing import Literal

from fastapi import FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.schemas.models import GenerationRequest
from app.services.voice.workspace_narration import (KEEP_VOICE, MAX_SCENE_NARRATION, NARRATION_JOB, narration_revision,
                                                     update_narration)
from app.services.voice.scene_voice import require_voice, voice_catalog, voice_id
from app.services.voice.tts import TTSError


class VoiceSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    engine: Literal["piper", "kokoro", "coqui", "xtts"]
    voice: str = Field(min_length=1, max_length=100)


class NarrationEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    text: str = Field(min_length=1, max_length=MAX_SCENE_NARRATION)
    voice: VoiceSelection | None = None


def latest_job(conn, pid):
    row = conn.execute("SELECT id,status,params,error FROM jobs WHERE project_id=? AND kind=? ORDER BY created_at DESC LIMIT 1",
                       (pid, NARRATION_JOB)).fetchone()
    if not row:
        return None
    return {"id": row["id"], "status": row["status"], "scene_id": json.loads(row["params"])["scene_id"],
            "error": row["error"] if row["status"] == "failed" else None}


def install(api: FastAPI, ctx) -> None:
    def run(params, job):
        selected = (tuple(params["voice"]) if params["voice"] else None) if "voice" in params else KEEP_VOICE
        update_narration(ctx.pipeline, params["project_id"], params["scene_id"], params["text"], params["revision"], job, selection=selected)

    ctx.jobs.register(NARRATION_JOB, run)

    @api.get("/api/chat/{pid}/workspace/narration/options")
    def options(pid: str, response: Response):
        response.headers["Cache-Control"] = "private, no-store"
        project = ctx.db.get_project(pid)
        if not project:
            raise HTTPException(404, "Unknown project.")
        if project["owner"]:
            raise HTTPException(409, "This project is read-only in Shorts Studio.")
        req = ctx.pipeline.request(pid)
        return {"models": voice_catalog(ctx.pipeline.tts, req.language), "language": req.language}

    @api.post("/api/chat/{pid}/workspace/scenes/{sid}/narration", status_code=202)
    def save(pid: str, sid: str, body: NarrationEdit, request: Request, response: Response):
        if (request.headers.get("X-Shorts-Workspace") != "1"
                or request.headers.get("Sec-Fetch-Site") in {"cross-site", "same-site"}
                or request.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json"):
            raise HTTPException(403, "Use the signed-in Workspace narration editor.")
        response.headers["Cache-Control"] = "private, no-store"
        text = body.text.strip()
        if not text:
            raise HTTPException(422, "Enter narration for this scene first.")
        reserved = uuid4().hex[:12]
        with ctx.db.conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            p = conn.execute("SELECT owner,request FROM projects WHERE id=?", (pid,)).fetchone()
            if not p:
                raise HTTPException(404, "Unknown project.")
            if p["owner"]:
                raise HTTPException(409, "This project is read-only in Shorts Studio.")
            if (conn.execute("SELECT 1 FROM jobs WHERE project_id=? AND status IN ('queued','running') LIMIT 1", (pid,)).fetchone()
                    or conn.execute("SELECT 1 FROM chat_actions WHERE project_id=? AND state IN ('queued','running') LIMIT 1", (pid,)).fetchone()):
                raise HTTPException(409, "Wait for this project's current job to finish.")
            plan = ctx.pipeline.load_plan(pid)
            scene = next((s for s in plan.scenes if s.id == sid), None) if plan else None
            if scene is None or not ctx.pipeline.load_script(pid):
                raise HTTPException(404, "Prepare the storyboard before editing scene narration.")
            req = GenerationRequest.model_validate_json(p["request"])
            if narration_revision(scene, req) != body.revision:
                raise HTTPException(409, "This scene's narration or voice changed. Reload the saved words before editing.")
            selected = ((body.voice.engine, body.voice.voice) if body.voice else None) if "voice" in body.model_fields_set else voice_id(scene)
            if scene.narration == text and selected == voice_id(scene):
                response.status_code = 200
                return {"status": "unchanged"}
            if selected:
                try:
                    require_voice(ctx.pipeline.tts, *selected, req.language)
                except (TTSError, ValueError) as exc:
                    raise HTTPException(422, str(exc)) from exc
            now = time.time()
            params = json.dumps({"project_id": pid, "scene_id": sid, "text": text, "revision": body.revision, "voice": selected})
            conn.execute("INSERT INTO jobs(id,project_id,kind,status,stage,max_attempts,params,created_at,updated_at) "
                         "VALUES(?,?,?,'queued','queued',1,?,?,?)", (reserved, pid, NARRATION_JOB, params, now, now))
        ctx.jobs.dispatch_pending(reserved)
        return {"id": reserved, "scene_id": sid, "status": "queued"}
