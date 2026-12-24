"""Additive, authenticated Shorts routes for the offline video engine."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
import tempfile
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.context import App
from app.services.media.ltx_client import JOB_ID, LocalVideoClient, VideoBackendError
from app.services.media.ltx_scenes import scene_prompt
from app.services.media.video_loop import LoopService, LoopSpec
from app.services.media.video_workbench import MAX_UPLOAD, TEMPLATES, LocalPromptWriter, improve, normalize_image, styled

LOG = logging.getLogger(__name__)
PREFIX = "/api/video-generation"


class StartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    prompt: str = Field(min_length=1, max_length=2000)
    profile: Literal["vertical-preview", "vertical-10s", "wide-preview", "wide-10s", "square-preview", "square-10s"] = "vertical-preview"
    style: Literal["none", "cinematic", "natural", "animation", "documentary"] = "none"
    seed: int | None = Field(default=None, ge=0, le=4294967295, strict=True)
    audio: bool = Field(default=True, strict=True)
    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class PromptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    prompt: str = Field(min_length=1, max_length=2000)
    style: Literal["none", "cinematic", "natural", "animation", "documentary"] = "none"
    image: bool = Field(default=False, strict=True)


class RequestKey(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class ImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(default="", max_length=120)
    project_id: str | None = Field(default=None, max_length=80)
    scene_id: str | None = Field(default=None, max_length=80)


def install(api: FastAPI, ctx: App, tpl, client: LocalVideoClient | None = None) -> None:
    if client is None:
        if not ctx.settings.video_generation_url:
            tpl.env.globals["ltx_enabled"] = False
            return
        client = LocalVideoClient.from_settings(ctx.settings)
    tpl.env.globals["ltx_enabled"] = True
    with ctx.db.conn() as conn:
        had_loops = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='video_loop_runs'").fetchone()
    writer = LocalPromptWriter(ctx.settings.video_workbench_ollama_url, ctx.settings.video_workbench_ollama_model)
    loops = LoopService(ctx, client, prompt_writer=writer, prepare=ctx.settings.video_loop_enabled) if ctx.settings.video_loop_enabled or had_loops else None
    if loops and ctx.settings.video_loop_enabled:
        preceding = api.router.lifespan_context

        @asynccontextmanager
        async def lifespan(app):
            async with preceding(app) as state, loops.lifespan():
                yield state

        api.router.lifespan_context = lifespan

    @api.exception_handler(VideoBackendError)
    async def unavailable(request, exc):
        from fastapi.responses import JSONResponse
        return JSONResponse({"detail": str(exc)}, status_code=exc.code)

    def state_change(req: Request):
        content = req.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if req.headers.get("Sec-Fetch-Site") == "cross-site" or content != "application/json":
            raise HTTPException(403, "Use the signed-in Shorts page to change video jobs")

    def scene_list(pid):
        project = ctx.db.get_project(pid)
        if project is None:
            raise HTTPException(404, "Unknown project")
        if project.get("owner"):
            raise HTTPException(409, "This project is read-only in Shorts")
        plan = ctx.pipeline.load_plan(pid)
        return [s for s in plan.scenes if s.layout.value in {"photo_headline", "stat"}] if plan else []

    @api.get("/video-generation", response_class=HTMLResponse)
    def page(request: Request,
             project_id: str = Query(default="", max_length=160),
             scene_id: str = Query(default="", max_length=120)):
        projects = [p for p in ctx.db.list_projects(30) if not p.get("owner")]
        context = {"projects": projects, "source": None, "prefill": ""}
        if scene_id and not project_id:
            raise HTTPException(422, "Choose the scene's project too")
        if project_id:
            project = ctx.db.get_project(project_id)
            if project is None:
                raise HTTPException(404, "Unknown project")
            if project.get("owner"):
                raise HTTPException(409, "This project is read-only in Shorts")
            if not any(p["id"] == project_id for p in projects):
                projects = [project, *projects]
                context["projects"] = projects
            plan = ctx.pipeline.load_plan(project_id)
            scenes = [s for s in plan.scenes if s.layout.value in {"photo_headline", "stat"}] if plan else []
            if scene_id:
                selected = next((s for s in scenes if s.id == scene_id), None)
                if selected is None:
                    raise HTTPException(404, "Choose a prepared visual scene from this project")
            else:
                selected = next((s for s in scenes if s.narration.strip()), scenes[0] if scenes else None)
            draft = None
            scope = ""
            if selected is not None:
                from app.api.chat import _draft_scope
                scope = _draft_scope(selected)
                with ctx.db.conn() as c:
                    # Some standalone app harnesses don't install the Workspace notes table.
                    available = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='studio_scene_notes'").fetchone()
                    row = c.execute("SELECT draft,draft_scope FROM studio_scene_notes WHERE project_id=? AND scene_id=?",
                                    (project_id, selected.id)).fetchone() if available else None
                draft = row["draft"] if row and row["draft_scope"] == scope else None
                context["prefill"] = draft if draft is not None else scene_prompt(selected)
            context["source"] = {"project_id": project_id, "title": project.get("title") or "Untitled",
                                 "scenes": scenes, "selected_id": selected.id if selected else "",
                                 "has_draft": draft is not None, "prompt_scope": scope}
        return tpl.TemplateResponse(request, "video_generation.html", context,
                                    headers={"Cache-Control": "private, no-store"})

    @api.get(PREFIX + "/health")
    def health(): return client.health()

    @api.get(PREFIX + "/capabilities")
    def caps(): return client.capabilities()

    @api.get(PREFIX + "/workbench")
    def workbench():
        return {"templates": TEMPLATES, "prompt_ai_enabled": writer.enabled, "loops_enabled": bool(loops and loops.ready),
                "loop": loops.current() if loops else None,
                **(loops.options() if loops and loops.ready else {"voices": [], "tracks": []})}

    @api.post(PREFIX + "/improve")
    def improve_prompt(request: Request, data: PromptRequest):
        state_change(request)
        if writer.enabled:
            try:
                task = ("Improve framing, camera motion and light for a single shot. Keep continuity with the supplied starting frame."
                        if data.image else "Improve framing, camera motion and light for a single continuous shot.")
                draft = writer(data.prompt, task)
                return {"prompt": styled(draft, data.style), "method": "local-ai"}
            except ValueError:
                pass  # deterministic local fallback; the UI identifies the method
        try:
            return {"prompt": improve(data.prompt, data.style, data.image), "method": "shot-guidance"}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @api.get(PREFIX + "/telemetry")
    def telemetry(): return client.telemetry()

    @api.get(PREFIX + "/jobs")
    def queue(limit: int = Query(default=20, ge=1, le=50)):
        data = client.queue(limit)
        if loops:
            data["jobs"] = loops.annotate(data.get("jobs", []))
        return data

    @api.get(PREFIX + "/loops/current")
    def current_loop():
        return {"enabled": bool(loops and loops.ready), "loop": loops.current() if loops else None}

    @api.post(PREFIX + "/loops", status_code=202)
    def start_loop(request: Request, data: LoopSpec, preview: bool = False):
        state_change(request)
        if not loops:
            raise HTTPException(503, "Ralph Loop is not enabled in this Studio.")
        return loops.start(data, preview)

    @api.post(PREFIX + "/loops/{rid}/stop")
    def stop_loop(rid: str, request: Request):
        state_change(request)
        if not loops or not JOB_ID(rid):
            raise HTTPException(404, "Unknown loop.")
        return loops.stop(rid)

    @api.get(PREFIX + "/models")
    def models(): return client.models()

    def payload(data: StartRequest):
        result = data.model_dump(exclude={"request_id", "style"})
        try:
            result['prompt'] = styled(data.prompt, data.style)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if "\0" in result['prompt']:
            raise HTTPException(422, "The prompt contains an invalid character.")
        return result

    @api.post(PREFIX + "/jobs/image", status_code=202)
    async def start_image(request: Request):
        from starlette.concurrency import run_in_threadpool
        from starlette.datastructures import UploadFile

        content_type = request.headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
        if request.headers.get('Sec-Fetch-Site') == 'cross-site' or content_type != 'multipart/form-data':
            raise HTTPException(403, "Use the signed-in Shorts page to send a still image.")
        try:
            length = int(request.headers.get('Content-Length', ''))
        except ValueError:
            raise HTTPException(411, "The reference upload needs a content length.")
        if not 0 < length <= MAX_UPLOAD + 16_384:
            raise HTTPException(413, "Choose a reference image up to 8 MB.")
        caps = await run_in_threadpool(client.capabilities)
        if 'image-to-video' not in caps.get('modes', []):
            raise HTTPException(503, "This worker does not support image conditioning.")
        async with request.form(max_files=1, max_fields=1, max_part_size=16_384) as form:
            upload = form.get('image')
            if not isinstance(upload, UploadFile) or not isinstance(form.get('settings'), str):
                raise HTTPException(422, "Choose a still image and enter a prompt.")
            try:
                data = StartRequest.model_validate_json(form['settings'])
                body = payload(data)
                if data.profile not in {p['id'] for p in caps.get('profiles', [])}:
                    raise ValueError("This aspect is not enabled on the worker.")
                body['image_jpeg'] = await run_in_threadpool(normalize_image, await upload.read(MAX_UPLOAD + 1))
            except (ValueError, ValidationError) as exc:
                raise HTTPException(422, str(exc) if not isinstance(exc, ValidationError) else "Invalid image clip settings.") from exc
            return await run_in_threadpool(client.start, body, data.request_id)

    @api.post(PREFIX + "/jobs", status_code=202)
    def start(request: Request, data: StartRequest):
        state_change(request)
        return client.start(payload(data), data.request_id)

    @api.get(PREFIX + "/jobs/{jid}")
    def status(jid: str):
        data = client.status(jid)
        return loops.annotate([data])[0] if loops else data

    @api.post(PREFIX + "/jobs/{jid}/retry", status_code=202)
    def retry(jid: str, request: Request, data: RequestKey):
        state_change(request)
        if loops and loops.entry(jid):
            raise HTTPException(409, "Start a new loop to retry a loop clip with its output settings.")
        return client.retry(jid, data.request_id)

    @api.post(PREFIX + "/jobs/{jid}/cancel")
    def cancel(jid: str, request: Request):
        state_change(request)
        return client.cancel(jid)

    @api.get(PREFIX + "/jobs/{jid}/subtitles")
    def subtitles(jid: str):
        file = loops.result(jid, "vtt") if loops else None
        if not file:
            raise HTTPException(404, "This clip has no subtitle track.")
        return FileResponse(file, media_type="text/vtt", headers={"Cache-Control": "private, no-store"})

    def result_path(jid):
        if not loops or not loops.entry(jid):
            return None
        path = loops.result(jid)
        if not path:
            raise HTTPException(409, "This loop clip is not available to play yet.")
        return path

    @api.get(PREFIX + "/jobs/{jid}/poster")
    def poster(jid: str):
        if loops and loops.entry(jid) and not loops.result(jid):
            raise HTTPException(404, "This loop poster is not available yet.")
        return streamed_media(client.poster(jid), "image/jpeg")

    @api.get(PREFIX + "/jobs/{jid}/result")
    def preview(jid: str, request: Request, download: bool = False):
        if path := result_path(jid):
            return FileResponse(path, media_type="video/mp4", filename="shorts-ltx.mp4" if download else None,
                                headers={"Cache-Control": "private, no-store"})
        return streamed_media(client.stream(jid, request.headers.get("range", "")), "video/mp4", download)

    def streamed_media(cm, media_type, download=False):
        upstream = cm.__enter__()
        headers = {key: upstream.headers[key] for key in ("Content-Length", "Content-Range", "Accept-Ranges") if key in upstream.headers}
        headers["Cache-Control"] = "private, no-store"
        if download:
            headers["Content-Disposition"] = 'attachment; filename="shorts-ltx.mp4"'

        def stream():
            try:
                yield from upstream.iter_raw()
            finally:
                cm.__exit__(None, None, None)

        return StreamingResponse(stream(), status_code=upstream.status_code, media_type=media_type, headers=headers)

    @api.get(PREFIX + "/project-scenes/{pid}")
    def scenes(pid: str):
        return {"scenes": [{"id": s.id, "label": f"{s.index + 1}. {s.headline}"} for s in scene_list(pid)]}

    @api.post(PREFIX + "/jobs/{jid}/import")
    def save(jid: str, request: Request, data: ImportRequest):
        state_change(request)
        if not JOB_ID(jid):
            raise HTTPException(404, "Unknown generation job")
        if bool(data.project_id) != bool(data.scene_id):
            raise HTTPException(422, "Choose both a project and a scene")
        if data.project_id:
            if not any(s.id == data.scene_id for s in scene_list(data.project_id)):
                raise HTTPException(404, "Choose a prepared media scene")
            if ctx.jobs.active_jobs(data.project_id):
                raise HTTPException(409, "Wait for this Shorts project's active job to finish")
        cache = ctx.settings.cache_dir / "tmp"
        cache.mkdir(parents=True, exist_ok=True)
        try:
            if path := result_path(jid):
                asset = ctx.pipeline.lib.add_video(path, jid, data.title)
            else:
                with tempfile.TemporaryDirectory(dir=cache) as d:
                    src = Path(d) / "generated.mp4"
                    client.fetch(jid, src)
                    asset = ctx.pipeline.lib.add_video(src, jid, data.title)
        except ValueError as e:
            LOG.warning("LTX import rejected job=%s class=%s", jid, type(e).__name__)
            raise HTTPException(422, "The engine's generated clip could not be imported") from e
        if data.project_id:
            if ctx.jobs.active_jobs(data.project_id):
                raise HTTPException(409, "Clip saved to the library; wait until the project is idle before applying it")
            if not any(s.id == data.scene_id for s in scene_list(data.project_id)):
                raise HTTPException(409, "Clip saved to the library; selected scene is no longer available")
            try:
                ctx.pipeline.replace_asset(data.project_id, data.scene_id, asset["id"])
            except (KeyError, StopIteration) as e:
                raise HTTPException(409, "Clip saved to the library; selected scene is no longer available") from e
        return {"id": asset["id"], "title": asset["title"], "project_id": data.project_id, "scene_id": data.scene_id, "kind": "video"}
