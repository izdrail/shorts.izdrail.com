"""FastAPI studio: create project, script editor, storyboard, preview, library, settings."""
from __future__ import annotations
import json
import logging
import re
import tempfile
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.context import App, build_app
from app.schemas.models import GenerationRequest, Script, VisualSource
from app.services import render_exports
from app.services.media.safety import UnsafeInput, safe_join
from app.services.audio.library import MusicError
from app.services.hyperframes.builder import TRANSITIONS as TRANSITIONS_MAP
from app.services.media.imagegen import ImageGenError, MODEL_STYLE_NOTE, OFFLINE_MODELS, STYLE_CHOICES, clamp_offline_steps, offline_models_status
from app.services.script.generator import script_from_text
from app.services.theme import PRESETS, UI_KEYS, VIDEO_KEYS, theme_css, ui_theme, valid_hex
from app.services.voice.tts import TTSError

log = logging.getLogger(__name__)

BASE = Path(__file__).resolve().parent
ALLOWED_PREVIEW = {".mp4", ".jpg", ".jpeg", ".png", ".json", ".srt", ".md", ".wav", ".html"}
# text-ish previews get an explicit type so they do not depend on the host's mime database (#19)
PREVIEW_TYPES = {".md": "text/markdown; charset=utf-8", ".srt": "text/plain; charset=utf-8", ".json": "application/json"}

STAGES = ["script", "plan", "voice", "captions", "media", "compose", "check", "qa", "render", "finalize"]


def create_app(app_ctx: App | None = None) -> FastAPI:
    ctx = app_ctx or build_app()
    api = FastAPI(title="Shorts Studio")
    api.state.ctx = ctx
    api.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
    tpl = Jinja2Templates(directory=str(BASE / "templates"))
    import time as _t
    def _age(v):
        d = max(0, int(_t.time() - (v or 0)))
        return f"{d}s" if d < 90 else f"{d // 60}m" if d < 5400 else f"{d // 3600}h {d % 3600 // 60}m" if d < 172800 else f"{d // 86400}d"
    tpl.env.filters["age"] = _age
    tpl.env.filters["timestamp"] = lambda v: _t.strftime("%Y-%m-%d %H:%M", _t.localtime(v))
    from app.api.editor import install as install_editor
    install_editor(api, ctx, tpl)
    from app.auth import install as install_auth
    install_auth(api, ctx.settings, tpl)  # refuses to start without ADMIN_USER / ADMIN_PASSWORD_HASH / SECRET_KEY
    if ctx.settings.ralph_fixture_enabled and ctx.settings.ralph_environment in {"local", "staging"}:
        from app.api.ralph import install as install_ralph
        api.router.lifespan_context = install_ralph(api, ctx.db, ctx.settings.admin_user)

    from fastapi.exceptions import RequestValidationError
    from starlette.exceptions import HTTPException as StarletteHTTPException
    import html as _html

    @api.exception_handler(StarletteHTTPException)
    async def http_err(request: Request, exc: StarletteHTTPException):
        if "text/html" in request.headers.get("accept", "") and request.method in ("GET", "POST"):
            body = (f"<!doctype html><link rel=stylesheet href=/static/studio.css><link rel=stylesheet href=/theme.css>"
                    f"<main><div class=flash><b>{exc.status_code}</b> {_html.escape(str(exc.detail))}</div>"
                    f"<p><a href='javascript:history.back()'>Back</a></p></main>")
            return HTMLResponse(body, status_code=exc.status_code)
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)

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

    from app.api.chat import install as install_chat
    install_chat(api, ctx, tpl)  # chat workflow at / (registered before the classic home so it wins)
    from app.api.video_generation import install as install_video_generation
    install_video_generation(api, ctx, tpl)

    for _src, _dst in (("/projects", "/classic"), ("/images", "/library"), ("/colours", "/appearance"), ("/colors", "/appearance")):
        api.add_api_route(_src, (lambda d: (lambda: RedirectResponse(d, 307)))(_dst), methods=["GET"], include_in_schema=False)

    @api.get("/classic", response_class=HTMLResponse)
    def home(request: Request):
        projects = ctx.db.list_projects()
        active = {j["project_id"] for j in ctx.jobs.active_jobs()}
        for p in projects:
            p["has_thumb"] = (Path(p["dir"]) / "thumbnail.jpg").exists()
            p["active"] = p["id"] in active
        saved = ctx.db.get_settings()
        engines = ["auto", "xtts", "coqui", "kokoro", "piper", "gtts", "videos_repo"]
        # "auto" renders with Coqui/Kokoro, never the default Piper voice, so the form preselects Piper while the default voice exists there.
        default_engine = "piper" if (ctx.pipeline.tts.engines["piper"].available() and ctx.settings.piper_voice in ctx.pipeline.tts.voices("piper")) else "auto"
        return tpl.TemplateResponse(request, "index.html", {
            "projects": projects, "voices": ctx.pipeline.tts.voices(default_engine), "engines": engines, "default_voice": ctx.settings.piper_voice, "default_engine": default_engine,
            "voices_by_engine": {e: ctx.pipeline.tts.voices(e) for e in engines},
            "tracks": ctx.pipeline.music.list(), "presets": PRESETS, "video_keys": VIDEO_KEYS,
            "defaults": {**PRESETS["royal"], **saved.get("video_palette", {})},
            "style_choices": STYLE_CHOICES, "video_styles": video_styles_by_category(), "default_preset": saved.get("video_preset", ""), "xtts_ok": ctx.pipeline.tts.engines["xtts"].available()})

    @api.post("/projects")
    def create_project(request: Request, topic: str = Form(""), script_text: str = Form(""), source_url: str = Form(""),
                       duration_s: float = Form(30), language: str = Form("en"), voice: str = Form("en_GB-alba-medium"),
                       tts_engine: str = Form("auto"), visual_source: str = Form("auto"), music: bool = Form(False),
                       sfx: bool = Form(False), captions: bool = Form(False), series_title: str = Form("Weekly Brief"),
                       offline: bool = Form(False), auto_render: bool = Form(False), music_track: str = Form(""),
                       scene_visual_mode: str = Form("images"), auto_hook: bool = Form(True),
                       theme_preset: str = Form(""), custom_colors: bool = Form(False), pal_bg_top: str = Form(""),
                       pal_bg_bottom: str = Form(""), pal_panel: str = Form(""), pal_cream: str = Form(""),
                       pal_gold: str = Form(""), pal_gold_dim: str = Form(""), pal_frame_line: str = Form(""), image_style: str = Form(""), video_style: str = Form("")):
        from app.services.styles import style_ids
        if video_style and video_style not in style_ids(ctx.settings.root):
            raise HTTPException(422, "unknown video style")
        if scene_visual_mode == "ltx_video":
            if request.headers.get("Sec-Fetch-Site") in {"cross-site", "same-site"}:
                raise HTTPException(403, "Use the signed-in Shorts page to start a video Short")
            if not ctx.settings.video_generation_url:
                raise HTTPException(422, "Local LTX is not enabled")
        pal = {}
        if custom_colors:
            pal = {k: v for k, v in {"bg_top": pal_bg_top, "bg_bottom": pal_bg_bottom, "panel": pal_panel, "cream": pal_cream,
                                     "gold": pal_gold, "gold_dim": pal_gold_dim, "frame_line": pal_frame_line}.items() if v}
        try:
            req = GenerationRequest(topic=topic, script_text=script_text, source_url=source_url, duration_s=duration_s,
                                    language=language, voice=voice, tts_engine=tts_engine,
                                    visual_source=VisualSource(visual_source), scene_visual_mode=scene_visual_mode,
                                    music=music, sfx=sfx, captions=captions, auto_hook=auto_hook,
                                    series_title=series_title, offline=offline, music_track=music_track,
                                    theme_preset=theme_preset, palette=pal, image_style=image_style if image_style in STYLE_CHOICES else "",
                                    **({"style_profile": video_style} if video_style else {}))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        pid = ctx.pipeline.create(req, topic)
        ctx.jobs.submit(pid, "full" if auto_render else "prepare", {"project_id": pid})
        return RedirectResponse(f"/projects/{pid}", 303)

    @api.post("/projects/{pid}/duplicate")
    def duplicate_project(pid: str):
        """New project from an existing one: same settings, and the current script text is kept verbatim (never rewritten)."""
        p = project_or_404(pid)
        req = ctx.pipeline.request(pid)
        script = ctx.pipeline.load_script(pid)
        if script is not None and script.narration:
            req = req.model_copy(update={"script_text": " ".join(script.narration)})
        new = ctx.pipeline.create(req, f"{p['title']} (copy)")
        ctx.pipeline.db.update_project(new, title_locked=1)  # the announced "(copy)" name survives generation
        ctx.jobs.submit(new, "prepare", {"project_id": new})
        return RedirectResponse(f"/projects/{new}", 303)

    @api.get("/projects/{pid}", response_class=HTMLResponse)
    def project_page(request: Request, pid: str):
        p = project_or_404(pid)
        jobs = ctx.db.list_jobs(pid, 10)
        job = jobs[0] if jobs else None
        d = Path(p["dir"])
        history = ctx.db.history(pid)
        archive = next((event['detail'] for event in history if event['event'] == render_exports.HISTORY_EVENT), '')
        return tpl.TemplateResponse(request, "project.html", {
            "p": p, "job": job, "jobs": jobs, "stages": stage_state(job),
            "script": ctx.pipeline.load_script(pid), "plan": ctx.pipeline.load_plan(pid),
            "final": (d / "final.mp4").exists(), "render_versions": render_exports.recent(d) if not p.get("owner") else [],
            "archive_notice": render_exports.SKIP_MESSAGES.get(archive), "report": (d / "report.md").exists(),
            "scene_history": scene_image_history(pid, ctx.pipeline.load_plan(pid)),
            "history": [event for event in history if event["event"] != render_exports.HISTORY_EVENT][:15], "assets": ctx.pipeline.lib.all()[:60],
            "req": ctx.pipeline.request(pid), "transitions": TRANSITIONS_MAP,
            "style_choices": STYLE_CHOICES, "video_styles": video_styles_by_category(),
            "style_note": MODEL_STYLE_NOTE.get(ctx.settings.image_offline_model, ""),
            "default_style": ctx.settings.image_style})

    def video_styles_by_category() -> list[tuple[str, list]]:
        from app.services.styles import CATEGORIES, load_registry
        reg = load_registry(ctx.settings.root)
        return [(c, [e for e in reg if e.category == c]) for c in CATEGORIES if any(e.category == c for e in reg)]

    def _preview_file(name: str):
        from app.services.styles import style_ids
        stem, _, ext = name.rpartition(".")
        if ext not in ("jpg", "mp4") or stem not in style_ids(ctx.settings.root):
            return None
        for base in (ctx.settings.root, BASE.parent):
            f = base / "styles" / "previews" / name
            if f.is_file():
                return f
        return None

    @api.get("/style-previews/{name}")
    def style_preview(name: str):
        f = _preview_file(name)
        if f is None:
            raise HTTPException(404, "no preview for that style yet")
        return FileResponse(f)

    @api.get("/styles", response_class=HTMLResponse)
    def styles_page(request: Request, pid: str = ""):
        cur = ""
        if pid:
            project_or_404(pid)
            cur = ctx.pipeline.request(pid).style_profile
        groups = [(c, [(e, _preview_file(e.id + ".jpg") is not None, _preview_file(e.id + ".mp4") is not None) for e in es])
                  for c, es in video_styles_by_category()]
        return tpl.TemplateResponse(request, "styles.html", {"groups": groups, "pid": pid, "current": cur})

    @api.post("/projects/{pid}/video-style")
    def set_video_style(pid: str, video_style: str = Form(...)):
        from app.services.styles import style_ids
        project_or_404(pid)
        if video_style not in style_ids(ctx.settings.root):
            raise HTTPException(422, "unknown video style")
        req = ctx.pipeline.request(pid).model_copy(update={"style_profile": video_style, "theme_preset": ""})  # the style brings its own colours
        ctx.db.update_project(pid, request=req.model_dump(mode="json"))  # takes effect at the next render; script, voice and images stay
        return RedirectResponse(f"/projects/{pid}", 303)

    @api.post("/projects/{pid}/image-style")
    def set_image_style(pid: str, image_style: str = Form("")):
        project_or_404(pid)
        if image_style and image_style not in STYLE_CHOICES:
            raise HTTPException(422, "unknown image style")
        req = ctx.pipeline.request(pid).model_copy(update={"image_style": image_style})
        ctx.db.update_project(pid, request=req.model_dump(mode="json"))
        return RedirectResponse(f"/projects/{pid}", 303)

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
                   search_query: str = Form(None), kicker: str = Form(None), transition: str = Form(None)):
        project_or_404(pid)
        video_mode = ctx.pipeline.request(pid).scene_visual_mode == "ltx_video"
        if video_mode and ctx.jobs.active_jobs(pid):
            raise HTTPException(409, "Wait for this project's active job to finish before editing scenes")
        try:
            plan = ctx.pipeline.edit_scene(pid, sid, narration=narration, headline=headline,
                                           search_query=search_query, kicker=kicker, transition=transition)
        except StopIteration:
            raise HTTPException(404, "unknown scene")
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if video_mode:
            from app.services.media.ltx_scenes import needs_video
            if any(needs_video(scene) for scene in plan.scenes):
                ctx.jobs.submit(pid, "prepare", {"project_id": pid})
        return RedirectResponse(f"/projects/{pid}#{sid}", 303)

    @api.post("/projects/{pid}/scenes/{sid}/asset")
    def set_asset(pid: str, sid: str, asset_id: str = Form(...)):
        project_or_404(pid)
        try:
            ctx.pipeline.replace_asset(pid, sid, asset_id)
        except (KeyError, StopIteration):
            raise HTTPException(404, "unknown scene or asset")
        return RedirectResponse(f"/projects/{pid}#{sid}", 303)

    @api.post("/projects/{pid}/scenes/{sid}/generate")
    def gen_image(pid: str, sid: str, prompt: str = Form(""), model: str = Form("")):
        project_or_404(pid)
        try:
            ctx.pipeline.generate_visual(pid, sid, prompt, model)
        except StopIteration:
            raise HTTPException(404, "unknown scene")
        except ImageGenError as exc:
            raise HTTPException(503, str(exc)) from exc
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

    def back(next_: str, default: str) -> str:
        return next_ if next_ in ("/queue", "/") else default  # only our own pages, never an arbitrary redirect

    @api.post("/jobs/{jid}/cancel")
    def cancel(jid: str, next: str = Form("")):
        j = ctx.db.get_job(jid)
        if not j:
            return JSONResponse({"ok": False}, 404)
        if j["kind"].startswith("editor_"):
            raise HTTPException(409, "Use the editor queue to stop this job")
        ctx.jobs.cancel(jid)
        return RedirectResponse(back(next, f"/projects/{j['project_id']}"), 303)

    @api.post("/jobs/{jid}/delete")
    def delete_job(jid: str, next: str = Form("")):
        from app.jobs.manager import JobBusy
        if (job := ctx.db.get_job(jid)) and job["kind"].startswith("editor_"):
            raise HTTPException(409, "Use the editor queue to remove this job")
        try:
            if not ctx.jobs.delete(jid):
                raise HTTPException(404, "unknown job")
        except JobBusy:
            raise HTTPException(409, "job is running: stop it first")
        return RedirectResponse(back(next, "/queue"), 303)

    def queue_eta(j: dict) -> int | None:
        """Seconds left for a running job, from its own progress so far (None until it is 5% in, or when not running)."""
        if j["status"] != "running" or j["progress"] < 0.05 or j["progress"] >= 1:
            return None
        if not j.get("started_at"):
            return None
        elapsed = max(0.0, _t.time() - j["started_at"])
        return int(elapsed * (1 - j["progress"]) / j["progress"])

    def scene_image_history(pid: str, plan) -> dict:
        """Earlier media for each scene, newest first and excluding the current asset."""
        seen: dict[str, list[str]] = {}
        for h in ctx.db.history(pid):   # newest first
            if h.get("event") not in ("image_generated", "asset_replaced"):
                continue
            sid, _, rest = (h.get("detail") or "").partition("=")
            aid = rest.split(" ")[0]
            if aid and aid not in seen.setdefault(sid, []):
                seen[sid].append(aid)
        out = {}
        for sc in (plan.scenes if plan else []):
            cur = sc.media.asset_id if sc.media else ""
            earlier = [row for aid in seen.get(sc.id, []) if aid != cur and (row := ctx.pipeline.lib.get(aid))][:6]
            if earlier:
                out[sc.id] = earlier
        return out

    def queue_rows() -> list[dict]:
        titles = {p["id"]: p["title"] for p in ctx.db.list_projects(1000)}
        rows = ctx.db.list_jobs(None, 300)
        edits = {p["id"]: p["title"] for p in api.state.editor_store.list()} if any(j["kind"].startswith("editor_") for j in rows) else {}
        for j in rows:
            j["editor"] = j["kind"].startswith("editor_")
            own_titles = edits if j["editor"] else titles
            j["project_title"] = own_titles.get(j["project_id"], "(deleted project)")
            j["stopping"] = j["status"] == "running" and bool(j["cancel"])
            j["log"] = ""  # the list never needs the log
            j["eta_s"] = queue_eta(j)
        order = {"running": 0, "queued": 1}
        return sorted(rows, key=lambda j: (order.get(j["status"], 2), -j["created_at"]))

    @api.get("/queue", response_class=HTMLResponse)
    def queue_page(request: Request):
        rows = queue_rows()
        return tpl.TemplateResponse(request, "queue.html", {
            "jobs": rows, "active": sum(j["status"] in ("queued", "running") for j in rows)})

    @api.get("/api/queue")
    def queue_api():
        return {"jobs": [{k: j[k] for k in ("id", "project_id", "project_title", "kind", "status", "stage", "progress",
                                            "stopping", "attempts", "error", "created_at", "updated_at")} for j in queue_rows()]}

    @api.post("/queue/clear-finished")
    def clear_finished():
        for j in ctx.db.list_jobs(None, 1000):
            if j["status"] in ("done", "failed", "cancelled") and not j["kind"].startswith("editor_"):
                ctx.jobs.delete(j["id"])
        return RedirectResponse("/queue", 303)

    @api.post("/projects/{pid}/stop")
    def stop_project(pid: str, next: str = Form("")):
        project_or_404(pid)
        ctx.jobs.stop_project(pid)
        return RedirectResponse(back(next, f"/projects/{pid}"), 303)

    @api.get("/projects/{pid}/delete", response_class=HTMLResponse)
    def delete_project_confirm(request: Request, pid: str):
        p = project_or_404(pid)
        d = Path(p["dir"])
        size = sum(f.stat().st_size for f in d.rglob("*") if f.is_file()) if d.exists() else 0
        return tpl.TemplateResponse(request, "project_delete.html", {
            "p": p, "size_mb": round(size / 1e6, 1), "jobs": ctx.db.list_jobs(pid, 500),
            "active": len(ctx.jobs.active_jobs(pid))})

    @api.post("/projects/{pid}/delete")
    def delete_project_do(pid: str, confirm: str = Form("")):
        from app.jobs.manager import JobBusy
        from app.services.projects import DeleteRefused, delete_project
        project_or_404(pid)
        if confirm != "yes":
            raise HTTPException(400, "deletion needs confirmation")
        try:
            delete_project(ctx.db, ctx.jobs, ctx.settings.projects_dir, pid)
        except JobBusy:
            raise HTTPException(409, "its job is still stopping: try again in a moment")
        except DeleteRefused as exc:
            raise HTTPException(400, str(exc))
        return RedirectResponse("/", 303)

    @api.post("/jobs/{jid}/retry")
    def retry(jid: str):
        j = ctx.db.get_job(jid)
        if not j:
            raise HTTPException(404)
        if j["kind"].startswith("editor_"):
            raise HTTPException(409, "Queue a fresh render in the editor")
        ctx.jobs.retry(jid)
        return RedirectResponse(f"/projects/{j['project_id']}", 303)

    @api.get("/files/{pid}/{path:path}")
    def project_file(pid: str, path: str):
        p = project_or_404(pid)
        try:
            f = safe_join(Path(p["dir"]), path)
        except UnsafeInput:
            raise HTTPException(400, "bad path")
        if render_exports.DIRECTORY in f.relative_to(Path(p["dir"]).resolve()).parts:
            raise HTTPException(404, "not found")
        if not f.is_file() or f.suffix.lower() not in ALLOWED_PREVIEW:
            raise HTTPException(404)
        mt = PREVIEW_TYPES.get(f.suffix.lower())
        # A re-render rewrites thumbnail.jpg / final.mp4 under the same URL (style switch, voice change...). Without a
        # validator policy browsers reuse the old poster by heuristic freshness, so the first frame keeps the old style.
        hdr = {"Cache-Control": "no-cache"}
        return FileResponse(f, media_type=mt, headers=hdr) if mt else FileResponse(f, headers=hdr)

    @api.get("/media/{asset_id}")
    def media(asset_id: str):
        row = ctx.pipeline.lib.get(asset_id)
        if not row or not Path(row["path"]).exists():
            raise HTTPException(404)
        return FileResponse(row["path"], media_type="video/mp4" if row.get("kind") == "video" else None)

    @api.get("/media/{asset_id}/poster")
    def video_poster(asset_id: str):
        row = ctx.pipeline.lib.get(asset_id)
        if not row or row.get("kind") != "video":
            raise HTTPException(404)
        poster = Path(row["path"]).with_suffix(".poster.jpg")
        if not poster.is_file():
            raise HTTPException(404)
        return FileResponse(poster, media_type="image/jpeg")

    @api.get("/library", response_class=HTMLResponse)
    def library(request: Request, q: str = "", src: str = ""):
        rows = ctx.pipeline.lib.all()
        if q:
            rows = [r for _s, r in ctx.pipeline.lib.search(q, 50, include_video=True)]
        counts = {"all": len(rows), "ai": sum((r["source"] or "") == "ai-generated" for r in rows),
                  "video": sum(r.get("kind") == "video" for r in rows)}
        counts["other"] = counts["all"] - counts["ai"] - counts["video"]
        if src == "video":
            rows = [r for r in rows if r.get("kind") == "video"]
        elif src == "ai":
            rows = [r for r in rows if (r["source"] or "") == "ai-generated"]
        elif src == "other":
            rows = [r for r in rows if (r["source"] or "") != "ai-generated" and r.get("kind") != "video"]
        from app.services.projects import used_asset_ids
        used = used_asset_ids(ctx.settings.projects_dir)
        return tpl.TemplateResponse(request, "library.html", {"assets": rows, "q": q, "src": src, "counts": counts,
                                                              "used_ids": used})

    @api.post("/library/generate")
    def library_generate(prompt: str = Form(...), model: str = Form("")):
        """Make one AI image straight into the library (offline-images first), e.g. to reuse it on several scenes."""
        if not prompt.strip():
            raise HTTPException(400, "describe the image first")
        try:
            ctx.pipeline.imagegen.generate(prompt.strip(), model=model)
        except ImageGenError as exc:
            raise HTTPException(503, str(exc)) from exc
        return RedirectResponse("/library?src=ai", 303)

    @api.get("/projects/{pid}/renders/{version}/{name}")
    @api.head("/projects/{pid}/renders/{version}/{name}")
    def versioned_download(request: Request, pid: str, version: str, name: str):
        project = project_or_404(pid)
        if project.get("owner"):
            raise HTTPException(404, "Render version not found")
        path = render_exports.artifact(Path(project["dir"]), version, name)
        if path is None:
            raise HTTPException(404, "Render version not found")
        try:
            info = path.stat()
        except FileNotFoundError:
            raise HTTPException(404, "Render version not found") from None
        headers = {"Cache-Control": "private, no-store"}
        ranges = request.headers.getlist("range")
        if len(ranges) > 1 or (ranges and "," in ranges[0]):
            return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{info.st_size}",
                                                        "Accept-Ranges": "bytes"})
        return FileResponse(path, stat_result=info, media_type=render_exports.FILES[name],
                            headers=headers, filename=f"short-{version}{path.suffix}")

    @api.get("/projects/{pid}/export.zip")
    def project_export(pid: str):
        """One download with the finished short and everything that goes with it."""
        import io
        import zipfile
        p = project_or_404(pid)
        d = Path(p["dir"])
        names = ["final.mp4", "captions.srt", "metadata.json", "report.md", "thumbnail.jpg"]
        have = [n for n in names if (d / n).is_file()]
        if "final.mp4" not in have:
            raise HTTPException(404, "render the short first")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
            for n in have:
                z.write(d / n, n)
        return Response(buf.getvalue(), media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="short-{pid}.zip"'})

    def _image_counts() -> dict:
        from app.services.projects import used_asset_ids
        rows = [r for r in ctx.pipeline.lib.all() if r.get("kind") != "video"]
        used = used_asset_ids(ctx.settings.projects_dir)
        return {"total": len(rows), "ai": sum((r["source"] or "") == "ai-generated" for r in rows),
                "used": sum(r["id"] in used for r in rows)}

    @api.get("/library/clear", response_class=HTMLResponse)
    def library_clear_confirm(request: Request):
        return tpl.TemplateResponse(request, "library_clear.html", {"c": _image_counts()})

    @api.post("/library/clear")
    def library_clear(confirm: str = Form(""), scope: str = Form("all"), include_used: bool = Form(False)):
        from app.services.projects import clear_images
        if confirm != "yes":
            raise HTTPException(400, "deletion needs confirmation")
        if scope not in ("all", "ai"):
            raise HTTPException(422, "bad scope")
        clear_images(ctx.db, ctx.pipeline.lib, ctx.settings.projects_dir, ctx.settings.cache_dir, scope, include_used)
        return RedirectResponse("/library", 303)

    @api.post("/library/{aid}/delete")
    def library_delete(aid: str):
        """Delete one unused library asset; preserve anything used in a project."""
        from app.services.projects import used_asset_ids
        if ctx.pipeline.lib.get(aid) is None:
            raise HTTPException(404, "no such media asset")
        if aid in used_asset_ids(ctx.settings.projects_dir):
            raise HTTPException(409, "this asset is used by a project scene; remove it from the scene first")
        ctx.pipeline.lib.delete([aid])
        return RedirectResponse("/library", 303)

    @api.get("/clear-projects", response_class=HTMLResponse)
    def projects_clear_confirm(request: Request):
        ps = ctx.db.list_projects(100000)
        return tpl.TemplateResponse(request, "projects_clear.html", {"n": len(ps), "active": len(ctx.jobs.active_jobs())})

    @api.post("/clear-projects")
    def projects_clear(confirm: str = Form("")):
        from app.services.projects import delete_all_projects
        if confirm != "yes":
            raise HTTPException(400, "deletion needs confirmation")
        res = delete_all_projects(ctx.db, ctx.jobs, ctx.settings.projects_dir)
        if res["failed"]:
            raise HTTPException(409, f"{res['deleted']} deleted; {len(res['failed'])} could not be removed (a job would not stop): try again")
        return RedirectResponse("/", 303)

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
        from app.services.gpu import gpu_report
        return tpl.TemplateResponse(request, "settings.html", {"s": view, "saved": ctx.db.get_settings(), "gpu": gpu_report(),
                                                               "image_status": ctx.pipeline.imagegen.status(), "transitions": TRANSITIONS_MAP,
                                                               "prompt_cfg": {k: getattr(s, k) for k in ("image_prompt_template", "image_style_photo", "image_style_cartoon", "image_style_custom", "image_negative", "default_transition")} | {"image_style": s.image_style},
                                                               "style_choices": STYLE_CHOICES, "style_notes": MODEL_STYLE_NOTE,
                                                               "offline_models": offline_models_status(ctx.settings),
                                                               "off_cfg": {k: getattr(s, k) for k in ("image_offline_enabled", "image_offline_model",
                                                                          "image_offline_steps", "image_offline_threads", "image_offline_nice")}})

    @api.post("/settings/prompts")
    def save_prompts(image_prompt_template: str = Form("{prompt}, {style}"), image_style_photo: str = Form(""),
                     image_style_cartoon: str = Form(""), image_negative: str = Form(""), image_style: str = Form("cartoon"), image_style_custom: str = Form(""), default_transition: str = Form("gold_edge_slide")):
        from app.services.hyperframes.builder import TRANSITIONS
        from app.services.media.imagegen import check_template
        from app.services.media.imagegen import STYLE_CHOICES
        if image_style not in STYLE_CHOICES:
            raise HTTPException(422, "unknown image style")
        err = check_template(image_prompt_template.strip())
        if err:
            raise HTTPException(422, err)
        if default_transition not in TRANSITIONS:
            raise HTTPException(422, "unknown transition")
        vals = {"image_prompt_template": image_prompt_template.strip(), "image_style_photo": image_style_photo.strip()[:400],
                "image_style_cartoon": image_style_cartoon.strip()[:400], "image_negative": image_negative.strip()[:400],
                "image_style": image_style, "image_style_custom": image_style_custom.strip()[:400], "default_transition": default_transition}
        for k, v in vals.items():
            ctx.db.set_setting(k, v)
            object.__setattr__(ctx.settings, k, v)
        return RedirectResponse("/settings#prompts", 303)

    @api.post("/settings/prompts/reset")
    def reset_prompts():
        from app.config import Settings
        d = Settings()
        for k in ("image_prompt_template", "image_style_photo", "image_style_cartoon", "image_style", "image_style_custom", "image_negative", "default_transition"):
            ctx.db.set_setting(k, getattr(d, k))
            object.__setattr__(ctx.settings, k, getattr(d, k))
        return RedirectResponse("/settings#prompts", 303)

    @api.post("/settings/images")
    def save_image_settings(image_offline_enabled: str = Form(""), image_offline_model: str = Form("sd-turbo"),
                            image_offline_steps: int = Form(0), image_offline_threads: int = Form(4), image_offline_nice: int = Form(15)):
        if image_offline_model not in OFFLINE_MODELS:
            raise HTTPException(400, "unknown offline model")
        vals = {"image_offline_enabled": image_offline_enabled == "on", "image_offline_model": image_offline_model,
                "image_offline_steps": clamp_offline_steps(image_offline_model, image_offline_steps), "image_offline_threads": max(1, min(64, image_offline_threads)),
                "image_offline_nice": max(0, min(19, image_offline_nice))}
        for k, v in vals.items():
            ctx.db.set_setting(k, v)
            object.__setattr__(ctx.settings, k, v)
        ctx.pipeline.imagegen.apply_settings()
        return RedirectResponse("/settings", 303)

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

    # ---------- appearance (colours) ----------
    @api.get("/theme.css")
    def theme_css_route():
        return Response(theme_css(ui_theme(ctx.db.get_settings().get("ui_theme"))), media_type="text/css",
                        headers={"Cache-Control": "no-cache"})

    @api.get("/appearance", response_class=HTMLResponse)
    def appearance(request: Request):
        saved = ctx.db.get_settings()
        return tpl.TemplateResponse(request, "appearance.html", {
            "ui": ui_theme(saved.get("ui_theme")), "ui_keys": list(UI_KEYS), "presets": PRESETS,
            "video": {**PRESETS["royal"], **saved.get("video_palette", {})}, "video_keys": VIDEO_KEYS,
            "video_preset": saved.get("video_preset", "royal")})

    @api.post("/appearance/ui")
    async def save_ui_theme(request: Request):
        form = await request.form()
        try:
            if form.get("reset"):
                ctx.db.set_setting("ui_theme", {})
            else:
                ctx.db.set_setting("ui_theme", {k: valid_hex(str(form.get(k, ""))) for k in UI_KEYS if form.get(k)})
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return RedirectResponse("/appearance", 303)

    @api.post("/appearance/video")
    async def save_video_theme(request: Request):
        form = await request.form()
        preset = str(form.get("preset", ""))
        if preset and preset not in PRESETS:
            raise HTTPException(422, "unknown preset")
        try:
            pal = {k: valid_hex(str(form.get(k, ""))) for k in VIDEO_KEYS if form.get(k)} if form.get("custom") else {}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        ctx.db.set_setting("video_preset", preset or "royal")
        ctx.db.set_setting("video_palette", pal or (PRESETS[preset] if preset else {}))
        return RedirectResponse("/appearance", 303)

    # ---------- cloned voices ----------
    @api.get("/voices", response_class=HTMLResponse)
    def voices_page(request: Request, msg: str = ""):
        eng = ctx.pipeline.tts.engines["xtts"]
        return tpl.TemplateResponse(request, "voices.html", {"voices": ctx.pipeline.tts.clones.list(), "xtts_ok": eng.available(),
                                                             "msg": msg, "engines": ["piper", "gtts", "coqui", "xtts", "kokoro", "videos_repo"],
                                                             "voices_by_engine": {e: ctx.pipeline.tts.voices(e) for e in
                                                                                  ["piper", "gtts", "coqui", "xtts", "kokoro", "videos_repo"]}})

    @api.post("/voices")
    async def add_voice(name: str = Form(...), consent: bool = Form(False), note: str = Form(""), language: str = Form("en"),
                        file: UploadFile = File(...)):
        limit = ctx.settings.max_upload_mb * 1024 * 1024
        data = await file.read(limit + 1)
        if len(data) > limit:
            raise HTTPException(413, "file too large")
        try:
            ctx.pipeline.tts.clones.add(name, data, Path(file.filename or "").suffix, consent=consent, note=note, language=language)
        except (ValueError, TTSError) as exc:
            raise HTTPException(422, str(exc)) from exc
        return RedirectResponse("/voices", 303)

    @api.post("/voices/{name}/delete")
    def delete_voice(name: str):
        try:
            ctx.pipeline.tts.clones.delete(name)
        except (KeyError, ValueError):
            raise HTTPException(404, "unknown voice")
        return RedirectResponse("/voices", 303)

    @api.get("/voices/preview")
    def voice_preview(engine: str = "auto", voice: str = "", language: str = "en"):
        """Short spoken sample so a voice can be heard before choosing it. Piper voices download on first play (cached after)."""
        tts = ctx.pipeline.tts
        if engine not in tts.engines and engine != "auto":
            raise HTTPException(404, "unknown engine")
        if voice not in tts.voices(engine):        # only listed voices: no free-form names reach the engine or the disk
            raise HTTPException(404, "unknown voice")
        if not re.fullmatch(r"[A-Za-z]{2,3}", language):
            language = "en"
        try:
            wav = tts.speak("This is how this voice sounds. Here is the news in thirty seconds.", engine=engine, voice=voice,
                            language=language)
        except (TTSError, ValueError) as exc:
            raise HTTPException(503, f"Could not make a sample: {exc}") from exc
        except Exception as exc:  # engine/download failures (offline, missing model) must not be a 500 stack trace
            log.warning("voice preview failed: %s", exc)
            raise HTTPException(503, "Could not make a sample (voice download or engine failed, see server log)") from exc
        return FileResponse(wav, media_type="audio/wav")

    @api.get("/voices/{name}/sample.wav")
    def voice_sample(name: str):
        try:
            return FileResponse(ctx.pipeline.tts.clones.sample(name))
        except (TTSError, ValueError):
            raise HTTPException(404)

    @api.post("/voices/{name}/test")
    def test_voice(name: str, text: str = Form("This is a short test of my cloned voice."), language: str = Form("en")):
        try:
            wav = ctx.pipeline.tts.speak(text[:300], engine="xtts", voice=name, language=language)
        except (TTSError, ValueError) as exc:
            raise HTTPException(503, str(exc)) from exc
        return FileResponse(wav, media_type="audio/wav")

    # ---------- music (royalty-free) ----------
    @api.get("/music", response_class=HTMLResponse)
    def music_page(request: Request, q: str = ""):
        results, err = [], ""
        if q:
            try:
                results = ctx.pipeline.music.index.search(q)
            except MusicError as exc:
                err = str(exc)
        return tpl.TemplateResponse(request, "music.html", {"q": q, "results": results, "err": err, "tracks": ctx.pipeline.music.list()})

    @api.post("/music/add")
    def music_add(track_id: str = Form(...), title: str = Form("")):
        try:
            ctx.pipeline.music.add_from_youtube(track_id, title)
        except MusicError as exc:
            raise HTTPException(502, str(exc)) from exc
        return RedirectResponse("/music", 303)

    @api.post("/music/upload")
    async def music_upload(file: UploadFile = File(...), title: str = Form(""), licence: str = Form(""), attribution: str = Form("")):
        limit = ctx.settings.max_upload_mb * 1024 * 1024
        data = await file.read(limit + 1)
        if len(data) > limit:
            raise HTTPException(413, "file too large")
        try:
            ctx.pipeline.music.add_upload(data, Path(file.filename or "").suffix, title, licence, attribution)
        except MusicError as exc:
            raise HTTPException(422, str(exc)) from exc
        return RedirectResponse("/music", 303)

    @api.post("/music/{tid}/verify")
    def music_verify(tid: str, attribution_required: str = Form(...), checked: bool = Form(False)):
        if not checked:
            raise HTTPException(422, "tick the box to confirm you checked this track's licence in YouTube Studio")
        try:
            ctx.pipeline.music.verify(tid, attribution_required)
        except MusicError as exc:
            raise HTTPException(422, str(exc)) from exc
        return RedirectResponse("/music", 303)

    @api.post("/music/{tid}/delete")
    def music_delete(tid: str):
        try:
            ctx.pipeline.music.delete(tid)
        except MusicError as exc:
            raise HTTPException(404, str(exc)) from exc
        return RedirectResponse("/music", 303)

    @api.get("/music/{tid}/audio")
    def music_audio(tid: str):
        try:
            return FileResponse(ctx.pipeline.music.get(tid)["path"], media_type="audio/mpeg")
        except MusicError:
            raise HTTPException(404)

    @api.get("/health")
    def health():
        return {"ok": True, "db": ctx.db.journal_mode()}

    # Register all handlers, including chat actions, before resuming persisted jobs.
    ctx.jobs.recover()
    return api


_app = None


def __getattr__(name: str):  # lazy `uvicorn app.main:app`
    global _app
    if name == "app":
        _app = _app or create_app()
        return _app
    raise AttributeError(name)
