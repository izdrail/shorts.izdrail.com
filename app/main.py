"""FastAPI studio: create project, script editor, storyboard, preview, library, settings."""
from __future__ import annotations
import json
import tempfile
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.context import App, build_app
from app.schemas.models import GenerationRequest, Script, VisualSource
from app.services.media.safety import UnsafeInput, safe_join
from app.services.script.generator import script_from_text

BASE = Path(__file__).resolve().parent
ALLOWED_PREVIEW = {".mp4", ".jpg", ".jpeg", ".png", ".json", ".srt", ".md", ".wav", ".html"}

STAGES = ["script", "plan", "voice", "captions", "media", "compose", "check", "qa", "render", "finalize"]


def create_app(app_ctx: App | None = None) -> FastAPI:
    ctx = app_ctx or build_app()
    api = FastAPI(title="Shorts Studio")
    api.state.ctx = ctx
    api.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
    tpl = Jinja2Templates(directory=str(BASE / "templates"))
    import time as _t
    tpl.env.filters["timestamp"] = lambda v: _t.strftime("%Y-%m-%d %H:%M", _t.localtime(v))
    ctx.jobs.recover()

    def project_or_404(pid: str) -> dict:
        p = ctx.db.get_project(pid)
        if not p:
            raise HTTPException(404, "unknown project")
        return p

    def stage_state(job: dict | None) -> list[dict]:
        cur = (job or {}).get("stage", "")
        status = (job or {}).get("status", "")
        idx = STAGES.index(cur) if cur in STAGES else (len(STAGES) if cur == "done" else -1)
        out = []
        for i, s in enumerate(STAGES):
            st = "pending"
            if status == "done" or i < idx:
                st = "done"
            elif i == idx:
                st = "failed" if status == "failed" else ("running" if status == "running" else st)
            out.append({"name": s, "state": st})
        return out

    @api.get("/", response_class=HTMLResponse)
    def home(request: Request):
        projects = ctx.db.list_projects()
        for p in projects:
            p["has_thumb"] = (Path(p["dir"]) / "thumbnail.jpg").exists()
        return tpl.TemplateResponse(request, "index.html", {"projects": projects, "voices": ctx.pipeline.tts.voices("piper"),
                                                            "engines": ["piper", "gtts", "videos_repo"]})

    @api.post("/projects")
    def create_project(topic: str = Form(""), script_text: str = Form(""), source_url: str = Form(""),
                       duration_s: float = Form(30), language: str = Form("en"), voice: str = Form("en_GB-alan-medium"),
                       tts_engine: str = Form("piper"), visual_source: str = Form("auto"), music: bool = Form(False),
                       sfx: bool = Form(False), captions: bool = Form(False), series_title: str = Form("Weekly Brief"),
                       offline: bool = Form(False), auto_render: bool = Form(False)):
        try:
            req = GenerationRequest(topic=topic, script_text=script_text, source_url=source_url, duration_s=duration_s,
                                    language=language, voice=voice, tts_engine=tts_engine,
                                    visual_source=VisualSource(visual_source), music=music, sfx=sfx, captions=captions,
                                    series_title=series_title, offline=offline)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        pid = ctx.pipeline.create(req, topic)
        ctx.jobs.submit(pid, "full" if auto_render else "prepare", {"project_id": pid})
        return RedirectResponse(f"/projects/{pid}", 303)

    @api.get("/projects/{pid}", response_class=HTMLResponse)
    def project_page(request: Request, pid: str):
        p = project_or_404(pid)
        jobs = ctx.db.list_jobs(pid, 10)
        job = jobs[0] if jobs else None
        d = Path(p["dir"])
        return tpl.TemplateResponse(request, "project.html", {
            "p": p, "job": job, "jobs": jobs, "stages": stage_state(job),
            "script": ctx.pipeline.load_script(pid), "plan": ctx.pipeline.load_plan(pid),
            "final": (d / "final.mp4").exists(), "report": (d / "report.md").exists(),
            "history": ctx.db.history(pid)[:15], "assets": ctx.pipeline.lib.all()[:60],
            "req": ctx.pipeline.request(pid)})

    @api.get("/api/projects/{pid}")
    def project_api(pid: str):
        p = project_or_404(pid)
        jobs = ctx.db.list_jobs(pid, 1)
        return {"status": p["status"], "job": jobs[0] if jobs else None, "stages": stage_state(jobs[0] if jobs else None)}

    @api.post("/projects/{pid}/script")
    def edit_script(pid: str, text: str = Form(...), title: str = Form("")):
        project_or_404(pid)
        try:
            sc = script_from_text(text, title)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        ctx.pipeline.save_script(pid, sc)
        (ctx.pipeline.pdir(pid) / "scene_plan.json").unlink(missing_ok=True)
        ctx.db.log_event(pid, "script_edited")
        ctx.jobs.submit(pid, "prepare", {"project_id": pid})
        return RedirectResponse(f"/projects/{pid}", 303)

    @api.post("/projects/{pid}/scenes/{sid}")
    def edit_scene(pid: str, sid: str, narration: str = Form(None), headline: str = Form(None),
                   search_query: str = Form(None), kicker: str = Form(None)):
        project_or_404(pid)
        try:
            ctx.pipeline.edit_scene(pid, sid, narration=narration, headline=headline, search_query=search_query, kicker=kicker)
        except StopIteration:
            raise HTTPException(404, "unknown scene")
        return RedirectResponse(f"/projects/{pid}#{sid}", 303)

    @api.post("/projects/{pid}/scenes/{sid}/asset")
    def set_asset(pid: str, sid: str, asset_id: str = Form(...)):
        project_or_404(pid)
        try:
            ctx.pipeline.replace_asset(pid, sid, asset_id)
        except (KeyError, StopIteration):
            raise HTTPException(404, "unknown scene or asset")
        return RedirectResponse(f"/projects/{pid}#{sid}", 303)

    @api.post("/projects/{pid}/scenes/{sid}/regenerate")
    def regen(pid: str, sid: str):
        project_or_404(pid)
        ctx.pipeline.regenerate_visual(pid, sid)
        return RedirectResponse(f"/projects/{pid}#{sid}", 303)

    @api.post("/projects/{pid}/render")
    def render(pid: str, quality: str = Form("standard")):
        project_or_404(pid)
        if quality not in ("draft", "standard", "high"):
            raise HTTPException(422, "bad quality")
        ctx.jobs.submit(pid, "render", {"project_id": pid, "quality": quality})
        return RedirectResponse(f"/projects/{pid}", 303)

    @api.post("/jobs/{jid}/cancel")
    def cancel(jid: str):
        ok = ctx.jobs.cancel(jid)
        j = ctx.db.get_job(jid)
        return RedirectResponse(f"/projects/{j['project_id']}" if j else "/", 303) if ok or j else JSONResponse({"ok": ok}, 404)

    @api.post("/jobs/{jid}/retry")
    def retry(jid: str):
        ok = ctx.jobs.retry(jid)
        j = ctx.db.get_job(jid)
        if not j:
            raise HTTPException(404)
        return RedirectResponse(f"/projects/{j['project_id']}", 303)

    @api.get("/files/{pid}/{path:path}")
    def project_file(pid: str, path: str):
        p = project_or_404(pid)
        try:
            f = safe_join(Path(p["dir"]), path)
        except UnsafeInput:
            raise HTTPException(400, "bad path")
        if not f.is_file() or f.suffix.lower() not in ALLOWED_PREVIEW:
            raise HTTPException(404)
        return FileResponse(f)

    @api.get("/media/{asset_id}")
    def media(asset_id: str):
        row = ctx.pipeline.lib.get(asset_id)
        if not row or not Path(row["path"]).exists():
            raise HTTPException(404)
        return FileResponse(row["path"])

    @api.get("/library", response_class=HTMLResponse)
    def library(request: Request, q: str = ""):
        rows = ctx.pipeline.lib.all()
        if q:
            rows = [r for _s, r in ctx.pipeline.lib.search(q, 50)]
        return tpl.TemplateResponse(request, "library.html", {"assets": rows, "q": q})

    @api.post("/library/upload")
    async def upload(file: UploadFile = File(...), title: str = Form(""), tags: str = Form("")):
        limit = ctx.settings.max_upload_mb * 1024 * 1024
        data = await file.read(limit + 1)
        if len(data) > limit:
            raise HTTPException(413, "file too large")
        suffix = Path(file.filename or "").suffix.lower()
        if suffix not in (".jpg", ".jpeg", ".png", ".webp"):
            raise HTTPException(415, "only jpg, png or webp images")
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False, dir=ctx.settings.cache_dir / "tmp") as t:
            t.write(data)
            tmp = Path(t.name)
        try:
            ctx.pipeline.lib.add(tmp, source="upload", title=title or Path(file.filename or "upload").stem,
                                 license="user-supplied", attribution="user upload", tags=tags.split())
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(422, f"invalid image: {exc}") from exc
        finally:
            tmp.unlink(missing_ok=True)
        return RedirectResponse("/library", 303)

    @api.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request):
        s = ctx.settings
        view = {"ollama_api_url": s.ollama_api_url, "ollama_model": s.ollama_model, "tts_engine": s.tts_engine,
                "piper_voice": s.piper_voice, "hyperframes_cmd": s.hyperframes_cmd, "hyperframes_version": s.hyperframes_version,
                "pexels_key": "set" if s.pexels_api_key else "unset", "pixabay_key": "set" if s.pixabay_api_key else "unset",
                "library_dir": str(s.library_dir), "projects_dir": str(s.projects_dir), "journal_mode": ctx.db.journal_mode(),
                "max_concurrent_jobs": s.max_concurrent_jobs, "temp_retention_days": s.temp_retention_days,
                "videos_repo_path": s.videos_repo_path or "(unset)"}
        return tpl.TemplateResponse(request, "settings.html", {"s": view, "saved": ctx.db.get_settings()})

    @api.post("/settings")
    def save_settings(ollama_api_url: str = Form(""), ollama_model: str = Form(""), hyperframes_cmd: str = Form(""),
                      piper_voice: str = Form("")):
        for k, v in {"ollama_api_url": ollama_api_url, "ollama_model": ollama_model, "hyperframes_cmd": hyperframes_cmd,
                     "piper_voice": piper_voice}.items():
            if v.strip():
                ctx.db.set_setting(k, v.strip())
                if hasattr(ctx.settings, k):
                    object.__setattr__(ctx.settings, k, v.strip())
        return RedirectResponse("/settings", 303)

    @api.get("/health")
    def health():
        return {"ok": True, "db": ctx.db.journal_mode()}

    return api


app = None


def __getattr__(name: str):  # lazy `uvicorn app.main:app`
    global app
    if name == "app":
        app = create_app()
        return app
    raise AttributeError(name)
