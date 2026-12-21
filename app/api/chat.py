"""JSON API and pages for the chat workflow. All orchestration lives in ChatService."""
from __future__ import annotations
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from urllib.parse import quote

from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field

from app.services.chat.create_options import CreateOptions, studio_voices
from app.services.media.imagegen import STYLE_CHOICES
from app.services.styles import load_registry
from app.services.chat.service import ChatError, ChatService


class Say(BaseModel):
    text: str = Field("", max_length=20000)
    mode: str = Field("", max_length=12)  # the kind chip: script | instruction | command ("" = auto)
    scene_visual_mode: Literal["images", "ltx_video"] = "images"
    auto_hook: bool = True
    options: CreateOptions | None = None


def install(api: FastAPI, ctx, tpl) -> ChatService:
    chat = ChatService(ctx)
    api.state.chat = chat
    # The production Workspace has its own template and JS. Keep that project surface intact
    # when deploying Create beside it, and use the standalone chat in plain repo installs.
    template_dir = Path(__file__).resolve().parents[1] / "templates"
    project_template = "chat.html" if (template_dir / "studio_workspace.html").is_file() else "project_chat.html"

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
        known(pid)
        return tpl.TemplateResponse(request, project_template, {"pid": pid})

    @api.get("/api/chat/projects")
    def chat_projects():
        active = {j["project_id"] for j in ctx.jobs.active_jobs()}
        out = []
        for p in ctx.db.list_projects(60):
            out.append({"id": p["id"], "title": p["title"] or "Untitled", "status": "running" if p["id"] in active else p["status"],
                        "updated_at": p["updated_at"], "thumb": (Path(p["dir"]) / "thumbnail.jpg").exists()})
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
            pid = chat.start(body.text, body.mode if body.mode in ("script", "instruction") else "",
                             scene_visual_mode=body.scene_visual_mode, auto_hook=body.auto_hook, options=body.options)
        except ChatError as exc:
            raise HTTPException(422, str(exc)) from exc
        staged = bool(body.options and body.options.finish == "storyboard")
        return {"project_id": pid, "open_editor": not staged and bool(ctx.pipeline.request(pid).script_text.strip())}

    @api.post("/api/chat/{pid}/messages")
    def chat_say(pid: str, body: Say):
        known(pid)
        try:
            nav = None if chat.render_prepared_if_requested(pid, body.text) else chat.post(pid, body.text)
        except ChatError as exc:
            raise HTTPException(422, str(exc)) from exc
        st = chat.state(pid)
        if nav:  # an "open <name>" command: one-off redirect hint for this response only, never stored (#18)
            st["navigate"] = nav
        return st

    @api.get("/api/chat/{pid}")
    def chat_state(pid: str, after: int = 0):
        known(pid)
        chat.drain(pid)  # also resumes queued edits after a restart
        return chat.state(pid, after)

    return chat
