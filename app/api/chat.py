"""JSON API and pages for the chat workflow. All orchestration lives in ChatService."""
from __future__ import annotations
from hashlib import sha256
from pathlib import Path
import json
import math
import time
import wave
from typing import Literal

from fastapi import FastAPI, HTTPException, Request, Response
from urllib.parse import quote

from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from app.schemas.models import LayoutType

from app.services.chat.create_options import CreateOptions, studio_voices
from app.services.media.imagegen import STYLE_CHOICES
from app.services.styles import load_registry
from app.services.chat.service import ChatError, ChatService, workspace_script_revision
from app.services.chat.workspace_script import LANGUAGES, ScriptSuggestionError, WorkspaceWriter
from app.services.media.ltx_scenes import scene_prompt
from app.api import workspace_narration
from app.services.voice.workspace_narration import narration_revision


class Say(BaseModel):
    text: str = Field("", max_length=20000)
    mode: str = Field("", max_length=12)  # script | transcript | instruction ("" = auto)
    transcript_language: str | None = Field(None, pattern=r"^[a-z]{2,3}$")
    scene_visual_mode: Literal["images", "ltx_video"] = "images"
    auto_hook: bool = True
    options: CreateOptions | None = None


class ScriptSuggestion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["improve", "expand", "shorten", "translate"]
    text: str = Field(min_length=1, max_length=20_000)
    language: str | None = Field(default=None, pattern=r"^[a-z]{2}$")


class WorkspaceGeneration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    text: str = Field(min_length=1, max_length=20_000)
    style: str = Field(default="", max_length=80)


class SceneChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["save_draft", "approve", "revoke"]
    scene_version: str = Field(pattern=r"^[0-9a-f]{64}$")
    revision: int = Field(ge=0, strict=True)
    prompt: str | None = Field(default=None, max_length=1500)


def _fingerprint(value) -> str:
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _visual_scene(scene) -> bool:
    return scene.layout in (LayoutType.photo_headline, LayoutType.stat)


def _media_stamp(scene, asset_path):
    if not scene.media or not asset_path:
        return None
    try:
        path = Path(scene.media.path)
        if path.is_file() and path.samefile(asset_path):
            meta = path.stat()
            return (meta.st_size, meta.st_mtime_ns)
    except OSError:
        pass
    return None


def _review_version(plan, scene, stamp) -> str:
    return _fingerprint([plan.style, plan.width, plan.height, plan.fps, scene.model_dump(mode="json"), stamp])


def _draft_scope(scene) -> str:
    # Replacing a clip or retiming a scene should not erase its prompt draft.
    # If a replan reuses the ID for a different beat, do not show the old draft.
    return _fingerprint([scene.id, scene.layout.value, scene.narration])


def _scene_note(row, scene, version, can_review):
    return {"revision": row["revision"] if row else 0, "scene_version": version,
            "draft": row["draft"] if row and row["draft_scope"] == _draft_scope(scene) else None,
            "approved_at": row["approved_at"] if row and can_review and row["approved_version"] == version else None,
            "can_approve": can_review}


def _asset_view(row):
    path = Path(row["path"])
    if not path.is_file() or row["kind"] not in ("image", "video"):
        return None
    url = f"/media/{quote(row['id'], safe='')}"
    kind = row["kind"]
    poster = (url + "/poster" if path.with_suffix(".poster.jpg").is_file() else "") if kind == "video" else url
    return {"id": row["id"], "title": row["title"] or ("Untitled clip" if kind == "video" else "Untitled image"),
            "kind": kind, "media_url": url, "poster": poster}


def install(api: FastAPI, ctx, tpl) -> ChatService:
    chat = ChatService(ctx)
    writer = WorkspaceWriter()
    api.state.chat = chat
    from app.api.transcription import install as install_transcription
    install_transcription(api, ctx.settings.cache_dir)
    workspace_narration.install(api, ctx)
    # The production Workspace has its own template and JS. Keep that project surface intact
    # when deploying Create beside it, and use the standalone chat in plain repo installs.
    template_dir = Path(__file__).resolve().parents[1] / "templates"
    project_template = "chat.html" if (template_dir / "studio_workspace.html").is_file() else "project_chat.html"
    with ctx.db.conn() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS studio_scene_notes (
                  project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                  scene_id TEXT NOT NULL, revision INTEGER NOT NULL,
                  draft TEXT, draft_scope TEXT, approved_version TEXT, approved_at REAL,
                  PRIMARY KEY (project_id, scene_id))""")

    def known(pid: str) -> dict:
        p = ctx.db.get_project(pid)
        if not p:
            raise HTTPException(404, "unknown project")
        return p

    @api.get("/", response_class=HTMLResponse)
    @api.get("/chat", response_class=HTMLResponse)
    def chat_home(request: Request):
        featured = ("modern-corporate", "cinematic-documentary", "ai-futuristic", "minimal-cinematic")
        entries = load_registry(ctx.settings.root)
        by_id = {entry.id: entry for entry in entries}
        preview_dir = Path(__file__).resolve().parents[2] / "styles" / "previews"
        cards = [(by_id[key], (preview_dir / f"{key}.jpg").is_file(), (preview_dir / f"{key}.mp4").is_file())
                 for key in featured if key in by_id]
        voices = studio_voices(ctx.pipeline.tts)
        default_voice = f"piper:{ctx.settings.piper_voice}"
        return tpl.TemplateResponse(request, "create_studio.html", {
            "style_cards": cards, "image_styles": STYLE_CHOICES,
            "studio_voices": sorted(voices.items(), key=lambda row: (row[0] != default_voice, row[1][2], row[1][1])),
            "studio_sample": next((e for e, jpg, mp4 in cards if e.id == "ai-futuristic" and jpg and mp4), None),
        })

    @api.get("/chat/latest")
    def chat_latest(q: str = ""):
        """Open the most recently updated short's chat (used by "Use in chat" links); ?q= is prefilled, never sent."""
        rows = ctx.db.list_projects(1)
        if not rows:
            return RedirectResponse("/", 303)
        return RedirectResponse(f"/chat/{rows[0]['id']}" + (f"?q={quote(q[:500])}" if q else ""), 303)

    @api.get("/chat/{pid}", response_class=HTMLResponse)
    def chat_page(request: Request, pid: str):
        p = known(pid)
        if p.get("owner"):
            return tpl.TemplateResponse(request, "integration_readonly.html", {"p": p})
        featured = {"modern-corporate": "Modern", "cinematic-documentary": "Cinematic", "ai-futuristic": "Futuristic", "minimal-cinematic": "Minimal"}
        entries = {item.id: item for item in load_registry(ctx.settings.root)}
        return tpl.TemplateResponse(request, project_template, {"pid": pid, "studio_writer": chat.llm is not None,
            "studio_languages": LANGUAGES.items(), "workspace_styles": [(entries[key], key, label) for key, label in featured.items() if key in entries]})

    def workspace_script_access(pid: str, request: Request):
        if known(pid).get("owner"):
            raise HTTPException(409, "This project is read-only here. Make changes in Trending Shorts Studio.")
        if request.headers.get("x-shorts-workspace") != "1" or request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}:
            raise HTTPException(403, "Use the signed-in workspace to edit this draft.")

    @api.post("/api/chat/{pid}/workspace/script/suggest")
    def suggest_workspace_script(pid: str, request: Request, body: ScriptSuggestion):
        workspace_script_access(pid, request)
        try:
            return {"text": writer.suggest(chat.llm, body.action, body.text, body.language)}
        except ScriptSuggestionError as exc:
            raise HTTPException(409, str(exc)) from exc

    @api.post("/api/chat/{pid}/workspace/script/generate", status_code=202)
    def generate_workspace_script(pid: str, request: Request, body: WorkspaceGeneration):
        workspace_script_access(pid, request)
        try:
            chat.generate_workspace_short(pid, body.text, body.style, body.revision)
        except ChatError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"status": "queued"}

    @api.get("/api/chat/projects")
    def chat_projects():
        active = {j["project_id"] for j in ctx.jobs.active_jobs()}
        out = []
        for p in ctx.db.list_projects(60):
            # Use the saved plan duration, never the requested target length.
            try:
                duration = json.loads(p.get("plan") or "null").get("duration")
            except (ValueError, AttributeError, TypeError):
                duration = None
            if type(duration) not in (int, float) or not 0 < duration < math.inf:
                duration = None
            out.append({"id": p["id"], "title": p["title"] or "Untitled", "status": "running" if p["id"] in active else p["status"],
                        "updated_at": p["updated_at"], "thumb": (Path(p["dir"]) / "thumbnail.jpg").is_file(), "duration_s": duration})
        return {"projects": out}

    @api.post("/api/chat/classify")
    def chat_classify(body: Say, pid: str = ""):
        """What kind of message is this (script | instruction | command), for the chip next to the composer. Read-only."""
        from app.services.chat.instruction import classify, parse_spec, platform_warning
        text = body.text.strip()
        kind = classify(text, in_project=bool(pid))
        out = {"kind": kind, "words": len(text.split()), "seconds": round(len(text.split()) * 60 / 124) if kind == "script" else None}
        if kind == "instruction":
            sp = parse_spec(text)
            out.update({"spec": sp.as_dict(), "understood": sp.lines(), "warning": platform_warning(sp)})
        return out

    @api.post("/api/chat/warmup")
    def chat_warmup():
        """Wake the writing model while the user types, so the first script is not a cold load. Returns at once."""
        return {"status": chat.warm_llm()}

    @api.post("/api/chat/hooks")
    def chat_hooks(body: Say):
        """Three hook options for a brief, read-only."""
        try:
            return {"hooks": chat.hook_options(body.text.strip())}
        except ChatError as exc:
            raise HTTPException(409, str(exc))

    @api.post("/api/chat")
    def chat_new(request: Request, body: Say):
        if body.scene_visual_mode == "ltx_video" and request.headers.get("Sec-Fetch-Site") in {"cross-site", "same-site"}:
            raise HTTPException(403, "Use the signed-in Shorts page to start a video Short")
        try:
            pid = chat.start(body.text, body.mode if body.mode in ("script", "instruction", "transcript") else "",
                             scene_visual_mode=body.scene_visual_mode, auto_hook=body.auto_hook, options=body.options,
                             transcript_language=body.transcript_language)
        except ChatError as exc:
            raise HTTPException(422, str(exc)) from exc
        staged = bool(body.options and body.options.finish == "storyboard")
        return {"project_id": pid, "open_editor": not staged and bool(ctx.pipeline.request(pid).script_text.strip())}

    def audio_duration(path):
        try:
            with wave.open(str(path), "rb") as source:
                return round(source.getnframes() / source.getframerate(), 3)
        except (OSError, EOFError, ValueError, wave.Error, ZeroDivisionError):
            return None

    def workspace_state(pid, after=0):
        state = chat.state(pid, after)
        p = ctx.db.get_project(pid)
        if not p or p.get("owner") or state.get("deleted"):
            return state
        plan, req = ctx.pipeline.load_plan(pid), ctx.pipeline.request(pid)
        folder = ctx.pipeline.pdir(pid)
        files = f"/files/{quote(pid, safe='')}"
        visuals = []
        asset_ids = sorted({scene.media.asset_id for scene in (plan.scenes if plan else []) if scene.media and scene.media.asset_id})
        asset_paths = {}
        with ctx.db.conn() as c:
            narration_job = workspace_narration.latest_job(c, pid)
            notes = {row["scene_id"]: row for row in c.execute(
                "SELECT * FROM studio_scene_notes WHERE project_id=?", (pid,))}
            for i in range(0, len(asset_ids), 100):
                batch = asset_ids[i:i + 100]
                placeholders = ",".join("?" for _ in batch)
                asset_paths.update((r["id"], r["path"]) for r in c.execute(
                    f"SELECT id,path FROM assets WHERE id IN ({placeholders})", batch))
        for scene in (plan.scenes if plan else []):
            stamp = _media_stamp(scene, asset_paths.get(scene.media.asset_id) if scene.media else None)
            media = scene.media if stamp else None
            media_url = f"/media/{quote(media.asset_id, safe='')}" if media else ""
            poster = media_url + "/poster" if media and media.kind == "video" else media_url
            visuals.append({"id": scene.id, "index": scene.index + 1, "title": scene.headline,
                            "start": scene.start, "end": scene.end, "duration": scene.duration,
                            "layout": scene.layout.value, "narration": scene.narration,
                            "narration_revision": narration_revision(scene, req),
                            "narration_voice": ({"engine": scene.narration_voice.engine, "voice": scene.narration_voice.voice}
                                                if scene.narration_voice else None), "prompt": scene.ai_prompt or scene.search_query,
                            "video_prompt": scene_prompt(scene) if req.scene_visual_mode == "ltx_video" and _visual_scene(scene) else "",
                            "prompt_scope": _draft_scope(scene),
                            "kind": media.kind if media else "", "poster": poster,
                            "media_url": media_url, "needs_visual": _visual_scene(scene),
                            "source": media.source if media else "", "transition": scene.transition,
                            **_scene_note(notes.get(scene.id), scene, _review_version(plan, scene, stamp),
                                          bool(media and _visual_scene(scene)))})
        voice_file = folder / "tmp" / "voice.wav"
        voice = bool(plan and plan.voice_path and Path(plan.voice_path).resolve() == voice_file.resolve() and voice_file.is_file())
        music_file = folder / "hf" / "assets" / "audio" / "music.wav"
        music = bool(req.music and music_file.is_file())
        with ctx.db.conn() as c:
            changes = c.execute("""SELECT h.event, h.detail, h.ts, a.id, a.kind, a.path, a.title
                FROM (SELECT event, detail, ts, id FROM history WHERE project_id=?
                      AND event IN ('image_generated','asset_replaced') ORDER BY id DESC LIMIT 24) h
                LEFT JOIN assets a ON a.id = substr(h.detail, instr(h.detail, '=') + 1,
                    instr(substr(h.detail, instr(h.detail, '=') + 1) || ' ', ' ') - 1)
                ORDER BY h.id DESC""", (pid,)).fetchall()
        history = [{"kind": "Generated an image" if r["event"] == "image_generated" else "Replaced scene media",
                    "scene": (r["detail"] or "").partition("=")[0], "time": r["ts"],
                    "asset": _asset_view(r) if r["id"] else None} for r in changes]
        captions = bool(plan and voice and req.captions and any(scene.words for scene in plan.scenes)
                        and (folder / "captions.srt").is_file())
        prior = folder / "final.mp4"
        previous_export = (f"{files}/final.mp4?v={prior.stat().st_mtime_ns}" if narration_job
                           and narration_job["status"] == "done" and not state.get("result") and prior.is_file() else "")
        state["workspace"] = {"script_revision": workspace_script_revision(state["script"], req.style_profile),
                              "video_style": req.style_profile, "language": req.language,
                              "narration_job": narration_job, "previous_export_url": previous_export, "duration": plan.duration if plan else None,
                              "aspect": [plan.width, plan.height] if plan else None, "scenes": visuals,
                              "visual_mode": req.scene_visual_mode, "offline_requested": req.offline,
                              "video_configured": bool(tpl.env.globals.get("ltx_enabled")),
                              "voice_name": req.voice, "voice_engine": req.tts_engine, "voice_language": req.language,
                              "voice_url": f"{files}/tmp/voice.wav?v={voice_file.stat().st_mtime_ns}" if voice else "",
                              "voice_duration": audio_duration(voice_file) if voice else None,
                              "music_url": f"{files}/hf/assets/audio/music.wav" if music else "",
                              "music_duration": audio_duration(music_file) if music else None,
                              "history": history,
                              "captions_enabled": req.captions, "captions_url": f"{files}/captions.srt" if captions else ""}
        return state

    @api.get("/api/chat/{pid}/workspace/library")
    def workspace_library(pid: str, response: Response):
        if known(pid).get("owner"):
            raise HTTPException(409, "This project is read-only here.")
        response.headers["Cache-Control"] = "private, no-store"
        with ctx.db.conn() as c:
            rows = c.execute("""SELECT id, title, kind, path FROM assets
                                WHERE kind IN ('image','video') ORDER BY created_at DESC, id DESC LIMIT 60""").fetchall()
        return {"assets": [asset for row in rows if (asset := _asset_view(row)) is not None][:24]}

    @api.post("/api/chat/{pid}/workspace/scenes/{sid}")
    def write_scene(pid: str, sid: str, body: SceneChange, request: Request, response: Response):
        if (request.headers.get("X-Shorts-Workspace") != "1"
                or request.headers.get("Sec-Fetch-Site") in {"cross-site", "same-site"}
                or request.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json"):
            raise HTTPException(403, "Use the signed-in Studio workspace to edit a scene.")
        if (body.action == "save_draft") != (body.prompt is not None):
            raise HTTPException(422, "Provide a prompt only when saving a draft.")
        response.headers["Cache-Control"] = "private, no-store"
        with ctx.db.conn() as c:
            c.execute("BEGIN IMMEDIATE")
            p = c.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
            if not p:
                raise HTTPException(404, "Unknown project.")
            if dict(p).get("owner"):
                raise HTTPException(409, "This project is read-only here.")
            if c.execute("SELECT 1 FROM jobs WHERE project_id=? AND status IN ('queued','running') LIMIT 1",
                         (pid,)).fetchone() or c.execute("SELECT 1 FROM chat_actions WHERE project_id=? AND state IN ('queued','running') LIMIT 1",
                                                       (pid,)).fetchone():
                raise HTTPException(409, "Wait for the current project job to finish.")
            plan = ctx.pipeline.load_plan(pid)
            scene = next((s for s in plan.scenes if s.id == sid), None) if plan else None
            if scene is None:
                raise HTTPException(404, "This scene is no longer in the storyboard.")
            row = c.execute("SELECT * FROM studio_scene_notes WHERE project_id=? AND scene_id=?", (pid, sid)).fetchone()
            asset = c.execute("SELECT path FROM assets WHERE id=?", (scene.media.asset_id,)).fetchone() if scene.media else None
            stamp = _media_stamp(scene, asset["path"] if asset else None)
            version = _review_version(plan, scene, stamp)
            can_review = bool(stamp and _visual_scene(scene))
            note = _scene_note(row, scene, version, can_review)
            if body.scene_version != version or body.revision != note["revision"]:
                raise HTTPException(409, "The scene or its saved draft changed. Review the current scene before trying again.")
            if body.action == "approve" and not can_review:
                raise HTTPException(409, "A saved scene visual is required for approval.")
            data = dict(row) if row else {"revision": 0, "draft": None, "draft_scope": None,
                                          "approved_version": None, "approved_at": None}
            if body.action == "save_draft":
                data.update(draft=body.prompt.strip() or None, draft_scope=_draft_scope(scene))
            elif body.action == "approve":
                data.update(approved_version=version, approved_at=data["approved_at"] if note["approved_at"] else time.time())
            else:
                data.update(approved_version=None, approved_at=None)
            data["revision"] += 1
            c.execute("""INSERT INTO studio_scene_notes(project_id,scene_id,revision,draft,draft_scope,approved_version,approved_at)
                      VALUES(?,?,?,?,?,?,?) ON CONFLICT(project_id, scene_id) DO UPDATE SET
                      revision=excluded.revision, draft=excluded.draft, draft_scope=excluded.draft_scope,
                      approved_version=excluded.approved_version, approved_at=excluded.approved_at""",
                      (pid, sid, *(data[key] for key in ("revision", "draft", "draft_scope", "approved_version", "approved_at"))))
        return _scene_note(data, scene, version, can_review)

    @api.post("/api/chat/{pid}/messages")
    def chat_say(pid: str, body: Say):
        if known(pid).get("owner"):
            raise HTTPException(409, "This project is read-only here. Make changes in Trending Shorts Studio.")
        try:
            nav = None if chat.render_prepared_if_requested(pid, body.text) else chat.post(pid, body.text)
        except ChatError as exc:
            raise HTTPException(422, str(exc)) from exc
        st = workspace_state(pid)
        if nav:  # an "open <name>" command: one-off redirect hint for this response only, never stored (#18)
            st["navigate"] = nav
        return st

    @api.get("/api/chat/{pid}")
    def chat_state(pid: str, response: Response, after: int = 0):
        response.headers["Cache-Control"] = "private, no-store"
        if not known(pid).get("owner"):
            chat.drain(pid)  # legacy reads can resume legacy queued edits
        return workspace_state(pid, after)

    return chat
