"""Server-to-server integration API (e.g. trending.izdrail.com's Shorts Studio).

Scope rules (see the independent security review):
- A bearer token reaches ONLY these /api/integrate/ routes (enforced in app/auth.py), never the
  browser/admin routes or legacy chat API.
- Every operation is pinned to projects this API created (projects.owner == 'integration');
  browser/chat-created projects are invisible to it, and it cannot list, open, delete or
  rename other projects, change global settings, or fetch arbitrary URLs (links in input are
  rejected, so the article-fetch path stays off for integration callers).
- Existing routes, capabilities and defaults are unchanged for the browser session.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import date
from urllib.parse import urlsplit
from uuid import UUID
from pathlib import Path
from threading import RLock

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.database.db import IntegrationQueueFull
from app.jobs.manager import IMAGE_CAPACITY_HOLD, NEWS_TIMING_REVIEW, VISUAL_REVIEW
from app.schemas.models import GenerationRequest, LayoutType, VisualSource
from app.services.chat.service import ChatError
from app.services import draft_approval
from app.services.integration_outputs import FILES as OUTPUT_FILES, MAX_MEDIA_BYTES
from app.services.hyperframes.builder import TRANSITIONS
from app.services.media.article import find_link
from app.services.media.editorial import fingerprint as image_fingerprint, needs_image, review_context, scene_subjects
from app.services.media.isolation import owns_asset
from app.services.media.imagegen import STYLE_CHOICES
from app.services.media.safety import safe_join
from app.services.styles import style_ids
from app.services.voice.piper_catalog import PIPER_VOICES

OWNER = "integration"

STAGES = ["script", "plan", "voice", "captions", "media", "compose", "check", "qa", "render", "finalize"]
PREPARE_STAGES = {"script", "plan", "voice", "captions", "media"}  # a prepare job never renders

# Project-local chat edits the integration may invoke. Anything global or cross-project
# (settings, lists, open/new/duplicate/delete project, downloads, queue) is not on the list.
# music_pick and library_asset are deliberately absent: they search or download into the shared
# music/media libraries (cross-project, shared-mutation surface). Project-local music volume stays.
ALLOWED_CHAT = {"help", "smalltalk", "status", "shorter", "longer", "set_duration", "edit_script",
                "change_voice", "voice_speed", "revoice", "change_intro", "colours", "look", "style",
                "video_style", "image_style", "music_volume",
                "replace_image", "regenerate_all", "scene_add", "scene_remove",
                "scene_move", "scene_say", "undo"}


WPM = 124  # narration pace used for script-duration estimates (same value as the chat flow)


class NewsShort(BaseModel):
    headline: str = Field(min_length=1, max_length=500)
    description: str = Field("", max_length=20000)
    source_url: str = Field("", max_length=1000)
    source_name: str = Field("", max_length=200)
    published_at: str = Field("", max_length=40)
    auto_render: bool = False  # default stops after prepare so the script can be reviewed before rendering
    duration_s: float = Field(30.0, ge=10, le=90)
    language: str = Field("en", min_length=2, max_length=10)
    voice: str = Field("", max_length=120)  # empty = the studio default voice
    tts_engine: str = Field("auto", max_length=20)
    captions: bool = True
    music: bool = True
    visual_source: str = Field("auto", pattern="^(auto|ai)$")
    image_style: str = Field("", max_length=60)
    video_style: str = Field("", max_length=60)

    @field_validator("source_url")
    @classmethod
    def valid_source_url(cls, value: str) -> str:
        value = value.strip()
        if not value:
            return value
        if any(c.isspace() or ord(c) < 32 or c == "\\" for c in value):
            raise ValueError("Source URL must be an absolute HTTPS URL")
        parts = urlsplit(value)
        if parts.scheme != "https" or not parts.hostname or parts.username is not None or parts.password is not None:
            raise ValueError("Source URL must be an absolute HTTPS URL without credentials")
        _ = parts.port  # reject malformed ports before retaining the URL
        return value

    @field_validator("published_at")
    @classmethod
    def valid_source_date(cls, value: str) -> str:
        value = value.strip()
        if value and date.fromisoformat(value).isoformat() != value:
            raise ValueError("Publication date must be YYYY-MM-DD")
        return value

    @property
    def brief_text(self) -> str:
        """Headline + description + attribution: the factual basis the script is written from, nothing invented."""
        parts = [" ".join(self.headline.split())]
        if self.description.strip():
            parts.append(self.description.strip())
        credit = self.source_name.strip() or self.source_url.strip()
        if self.published_at.strip():
            credit = f"{credit}, {self.published_at.strip()}" if credit else self.published_at.strip()
        if credit:
            parts.append(f"Source: {credit}")
        if self.source_url.strip():
            parts.append(f"Original article: {self.source_url.strip()}")
        return "\n\n".join(parts)


class ManualShort(BaseModel):
    text: str = Field(min_length=1, max_length=20000)
    mode: str = Field("", pattern="^(|script|instruction)$")


class Message(BaseModel):
    text: str = Field(min_length=1, max_length=20000)


class DraftEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    draft_revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    kind: str = Field(pattern="^(script|scene|visual|audio|style)$")
    narration: str | None = Field(None, max_length=20000)
    title: str | None = Field(None, min_length=1, max_length=140)
    video_style: str | None = Field(None, min_length=1, max_length=64)
    image_style: str | None = Field(None, min_length=1, max_length=64)
    visual_prompt: str | None = Field(None, max_length=500)
    scene_id: str | None = Field(None, pattern=r"^[a-zA-Z0-9_-]{1,32}$")
    headline: str | None = Field(None, max_length=140)
    transition: str | None = Field(None, max_length=40)
    voice_key: str | None = Field(None, max_length=130)
    voice_speed: float | None = Field(None, ge=0.5, le=2.0)
    music: bool | None = None
    music_volume: float | None = Field(None, ge=0, le=1)
    captions: bool | None = None
    revoice: bool | None = None


class VisualReview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    draft_revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    asset_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    decision: str = Field(pattern="^(approved|subject_mismatch|suspect_lettering)$")


class DraftApproval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    draft_revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    # Attribution only from the bearer-authenticated single-workspace caller, never the browser.
    approving_admin: str = Field(min_length=1, max_length=128, pattern=r"^[^\x00-\x20\x7f].*[^\x00-\x20\x7f]$|^[^\x00-\x20\x7f]$")

    @field_validator("approving_admin")
    @classmethod
    def validate_admin(cls, value: str) -> str:
        if not value.isprintable():
            raise ValueError("Use an authenticated administrator identifier")
        return value


class RenderRequest(BaseModel):
    draft_revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    quality: str = Field("standard", pattern="^(draft|standard|high)$")


def _no_links(text: str) -> None:
    """Integration input never triggers the article/visual fetch path; paste the text instead."""
    if find_link(text):
        raise HTTPException(422, "Links are disabled for integration callers. Paste the article text "
                                 "or use the news-shorts endpoint with headline and description.")


def _stage_states(job: dict | None) -> list[dict]:
    """Honest per-stage states: a finished prepare job does not mark render stages done."""
    cur = (job or {}).get("stage", "")
    status = (job or {}).get("status", "")
    kind = (job or {}).get("kind", "")
    idx = STAGES.index(cur) if cur in STAGES else -1
    out = []
    for i, name in enumerate(STAGES):
        st = "pending"
        if status == "done":
            covers = kind in ("render", "full") or name in PREPARE_STAGES
            st = "done" if covers else "pending"
        elif i < idx:
            st = "done"
        elif i == idx:
            st = "failed" if status == "failed" else ("running" if status == "running" else st)
        out.append({"name": name, "state": st})
    return out


def _file_response(f: Path, media_type: str, range_header: str, *, filename: str = "") -> Response:
    """Open once and stream bounded single ranges from that immutable file descriptor."""
    try:
        stream = f.open("rb")
    except FileNotFoundError as exc:
        raise HTTPException(404, "not generated yet") from exc
    size = os.fstat(stream.fileno()).st_size
    base = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Accept-Ranges": "bytes"}
    if filename:
        base["Content-Disposition"] = f'attachment; filename="{filename}"'
    if size > MAX_MEDIA_BYTES:
        stream.close()
        raise HTTPException(413, "This export is too large")
    start, end, status = 0, size - 1, 200
    if range_header:
        match = re.fullmatch(r"bytes=([0-9]{0,18})-([0-9]{0,18})", range_header.strip())
        if match and any(match.groups()):
            start_s, end_s = match.groups()
            if not start_s:
                start = max(0, size - int(end_s))
            else:
                start = int(start_s)
                if end_s:
                    end = min(end, int(end_s))
        if not match or not any(match.groups()) or start >= size or start > end:
            stream.close()
            return Response(b"", 416, headers={**base, "Content-Range": f"bytes */{size}"})
        status = 206
        base["Content-Range"] = f"bytes {start}-{end}/{size}"
    length = end - start + 1
    base["Content-Length"] = str(length)

    def blocks():
        remaining = length
        try:
            stream.seek(start)
            while remaining:
                data = stream.read(min(remaining, 65536))
                if not data:
                    raise IOError("Snapshot ended before its verified size")
                remaining -= len(data)
                yield data
        finally:
            stream.close()

    return StreamingResponse(blocks(), status_code=status, media_type=media_type, headers=base,
                             background=BackgroundTask(stream.close))


def install(api: FastAPI, ctx) -> None:
    action_lock = RLock()  # the Shorts app uses a single process for its in-process job manager

    def owned(pid: str) -> dict:
        p = ctx.db.get_project(pid)
        if not p and ctx.db.has_integration_receipt_for_project(pid):
            raise HTTPException(410, "The linked Shorts project has been removed")
        if not p or (p.get("owner") or "") != OWNER:
            raise HTTPException(404, "unknown project")
        return p

    def latest_job(pid: str) -> dict | None:
        jobs = ctx.db.list_jobs(pid, limit=1)
        return jobs[0] if jobs else None

    def current_render(project: dict, job: dict | None) -> bool:
        return bool(project["status"] == "done" and job and job["status"] == "done"
                    and job["kind"] in ("render", "full"))

    def render_snapshot(project: dict, job: dict | None) -> Path | None:
        if not current_render(project, job):
            return None
        return safe_join(Path(project["dir"]), f"rendered/{job['id']}")

    def version_snapshot(project: dict, version: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{12}", version):
            raise HTTPException(404, "unknown render version")
        job = ctx.db.get_job(version)
        if (not job or job["project_id"] != project["id"] or job["status"] != "done"
                or job["kind"] not in ("render", "full")):
            raise HTTPException(404, "unknown render version")
        return safe_join(Path(project["dir"]), f"rendered/{version}")

    def narration(engine: str = "", voice: str = "") -> tuple[str, str]:
        # Never route integration requests through engine "auto" in TTSService:
        # it can pick private samples in the browser/admin voice library.
        eng = engine.strip() or "auto"
        if eng in ("auto", "piper"):
            selected = voice.strip() or ctx.settings.piper_voice
            allowed = PIPER_VOICES
            eng = "piper"
        elif eng == "kokoro":
            selected = voice.strip() or ctx.settings.kokoro_voice
            allowed = ctx.pipeline.tts.voices("kokoro")
        else:
            raise HTTPException(422, "Choose a public Piper or Kokoro voice")
        if selected not in allowed:
            raise HTTPException(422, "Choose a public voice in the selected engine's catalogue")
        return eng, selected

    def caller_fingerprint(body: BaseModel, operation: str) -> str:
        stable = json.dumps(body.model_dump(mode="json", exclude_unset=True), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(f"{operation}\n{stable}".encode()).hexdigest()

    def receipt_project(receipt: dict) -> str:
        pid = receipt["project_id"]
        if not ctx.db.get_project(pid):
            raise HTTPException(410, "The project for this creation key has been deleted")
        owned(pid)
        return pid

    def replay(creation_id: UUID, fingerprint: str, kind: str, *, redispatch: bool = True) -> dict | None:
        receipt = ctx.db.integration_create_receipt(creation_id.hex)
        if not receipt:
            return None
        if receipt["fingerprint"] != fingerprint:
            raise HTTPException(409, "Creation ID already used for a different request")
        pid = receipt_project(receipt)
        job = ctx.db.get_job(receipt["job_id"])
        if redispatch and job and job["stage"] == "waiting_dispatch":
            ctx.jobs.dispatch_pending(job["id"])  # explicitly replayed POST only, never on receipt GET
        return {"project_id": pid, "job": kind, "state_url": f"/api/integrate/projects/{pid}/state"}

    def _create(req: GenerationRequest, title: str, kind: str, creation_id: UUID, fingerprint: str) -> dict:
        operation_id = creation_id.hex
        pid = f"integrated-{operation_id}"
        d = ctx.pipeline.pdir(pid)
        (d / "tmp").mkdir(parents=True, exist_ok=True)
        try:
            ctx.jobs.submit_integration_create(operation_id=operation_id, fingerprint=fingerprint, title=title,
                request=req.model_dump(mode="json"), project_dir=str(d), project_id=pid, kind=kind, owner=OWNER)
        except IntegrationQueueFull as exc:
            raise HTTPException(429, "The Shorts preparation queue is full. Retry the same creation when it frees up.") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return replay(creation_id, fingerprint, kind, redispatch=False)

    @api.get("/api/integrate/capabilities")
    def capabilities():
        return {"protocol_version": 3, "atomic_creation_receipts": 1, "versioned_outputs": 1, "draft_revisions": 1,
                "editorial_review": 1, "workspace_contract_version": 1, "managed_projects": 1,
                "draft_approval": 1, "managed_chat_history": 1, "expanded_controls": 1,
                "managed_visual_retry": 1, "versioned_mp4": 1, "zip_export": 1,
                "visual_source": "ai", "workspace": "single-admin"}

    @api.get("/api/integrate/creation-receipts/{operation_id}")
    def creation_receipt(operation_id: UUID):
        receipt = ctx.db.integration_create_receipt(operation_id.hex)
        if not receipt:
            raise HTTPException(404, "no creation receipt")
        return {"project_id": receipt_project(receipt)}

    @api.post("/api/integrate/v3/news-shorts", status_code=201)
    def create_news_short(body: NewsShort, idempotency_key: UUID = Header(...)):
        if body.auto_render:
            raise HTTPException(422, "Review news illustrations in the draft before rendering video")
        kind = "prepare"
        fingerprint = caller_fingerprint(body, "news")
        if prior := replay(idempotency_key, fingerprint, kind):
            return prior
        headline = " ".join(body.headline.split())
        if not headline:
            raise HTTPException(422, "A nonblank news headline is required")
        if body.video_style.strip() and body.video_style.strip() not in style_ids(ctx.settings.root):
            raise HTTPException(422, "unknown video style")
        if body.image_style.strip() and body.image_style.strip() not in STYLE_CHOICES:
            raise HTTPException(422, "unknown image style")
        _no_links(body.description)
        engine, voice = narration(body.tts_engine, body.voice)
        try:
            req = GenerationRequest(
                topic=headline,
                source_url=body.source_url.strip(),
                source_text=body.brief_text,
                source_name=body.source_name.strip(),
                published_at=body.published_at.strip(),
                duration_s=body.duration_s,
                language=body.language,
                voice=voice,
                tts_engine=engine,
                visual_source=VisualSource(body.visual_source),
                music=body.music,
                captions=body.captions,
                series_title="",
                image_style=body.image_style.strip() or "photo",
                **({"style_profile": body.video_style.strip()} if body.video_style.strip() else {}),
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return _create(req, headline, kind, idempotency_key, fingerprint)

    @api.post("/api/integrate/v3/projects", status_code=201)
    def create_manual(body: ManualShort, idempotency_key: UUID = Header(...)):
        """Manual short from a pasted script (narrated as written) or an instruction (script generated)."""
        fingerprint = caller_fingerprint(body, "manual")
        if prior := replay(idempotency_key, fingerprint, "prepare"):
            return prior
        text = body.text.strip()
        _no_links(text)
        engine, voice = narration()
        from app.services.chat.intents import looks_like_script
        script_mode = body.mode == "script" or (not body.mode and looks_like_script(text))
        dur = min(90.0, max(10.0, round(len(text.split()) * 60 / WPM))) if script_mode else 30.0
        try:
            req = GenerationRequest(
                script_text=text if script_mode else "",
                topic="" if script_mode else text,
                duration_s=dur, series_title="",
                voice=voice, tts_engine=engine,
                visual_source=VisualSource.ai, music=True, captions=False,
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        title = " ".join(text.split()[:7])[:50]
        return _create(req, title, "prepare", idempotency_key, fingerprint)

    def image_for_scene(pid: str, sid: str, plan):
        sc = next((entry for entry in (plan.scenes if plan else []) if entry.id == sid), None)
        if not sc or not sc.media or not needs_image(sc.layout) or not owns_asset(ctx.pipeline._scene_discovery(pid), sc.media):
            raise HTTPException(404, "No project illustration")
        path = Path(sc.media.path)
        try:
            digest = image_fingerprint(path)
        except (OSError, ValueError) as exc:
            raise HTTPException(404, "No project illustration") from exc
        if not digest:
            raise HTTPException(404, "No project illustration")
        return sc, path, digest

    @api.get("/api/integrate/projects/{pid}/scenes/{sid}/illustration")
    def editorial_image(pid: str, sid: str, asset: str):
        owned(pid)
        _, plan, _ = ctx.pipeline.draft(pid)
        _, path, digest = image_for_scene(pid, sid, plan)
        if not re.fullmatch(r"[0-9a-f]{64}", asset) or digest != asset:
            raise HTTPException(404, "No project illustration")
        return _file_response(path, "image/jpeg", "")

    @api.post("/api/integrate/v3/projects/{pid}/scenes/{sid}/review")
    def review_illustration(pid: str, sid: str, body: VisualReview):
        with action_lock:
            owned(pid)
            if ctx.jobs.active_jobs(pid) or ctx.db.actions(pid):
                raise HTTPException(409, "Wait for the current draft job to finish")
            draft = ctx.pipeline.draft(pid)
            req, plan, script = draft
            if not req.source_text:
                raise HTTPException(404, "No news illustration")
            if not plan or not script or ctx.pipeline.draft_revision(draft) != body.draft_revision:
                raise HTTPException(409, {"code": "draft_revision_changed"})
            sc, _, digest = image_for_scene(pid, sid, plan)
            if digest != body.asset_sha256:
                raise HTTPException(409, {"code": "draft_revision_changed"})
            sc.visual_review, sc.reviewed_asset_sha256 = body.decision, digest
            sc.reviewed_visual_context = review_context(req, sc, script.title, digest)
            ctx.pipeline.save_plan(pid, plan)
        return {"ok": True}

    @api.post("/api/integrate/v3/projects/{pid}/approval")
    def approve_draft(pid: str, body: DraftApproval):
        with action_lock:
            project = owned(pid)
            draft = ctx.pipeline.draft(pid)
            req, plan, script = draft
            if not req.source_text:
                raise HTTPException(409, {"code": "draft_approval_not_required"})
            if ctx.jobs.active_jobs(pid) or ctx.db.actions(pid) or project["status"] not in ("ready", "done"):
                raise HTTPException(409, {"code": "draft_approval_busy"})
            if not plan or not script or ctx.pipeline.draft_revision(draft) != body.draft_revision:
                raise HTTPException(409, {"code": "draft_revision_changed"})
            if not ctx.pipeline.visual_review_ready(pid, req, plan, script.title):
                raise HTTPException(409, {"code": "visual_review_required"})
            draft_approval.approve(ctx.db, pid, body.draft_revision, body.approving_admin, plan)
        return {"approved_revision": body.draft_revision}

    def held_visual_retry(job: dict | None, scene_ids: set[str]) -> str | None:
        """Narrow serialized signal: exactly a managed same-scene illustration retry (a chat_action
        running a structured_draft visual op) that ended in the image-capacity hold. Everything
        else - prepare, render, other draft ops, other errors - carries no hold marker."""
        if not job or job.get("kind") != "chat_action" or job.get("status") != "failed":
            return None
        if job.get("stage") != "media" or job.get("error") != IMAGE_CAPACITY_HOLD:
            return None
        try:
            action_id = json.loads(job["params"] or "{}").get("action_id")
        except (ValueError, AttributeError):
            return None
        if type(action_id) is not int:
            return None
        action = ctx.db.get_action(action_id)
        if not action or action["job_id"] != job["id"] or action["project_id"] != job["project_id"]:
            return None
        args = action["args"]
        sid = (args.get("values") or {}).get("scene_id")
        if (action["kind"] == "structured_draft" and args.get("op") == "visual"
                and args.get("_draft_only") is True and isinstance(sid, str) and sid in scene_ids):
            return sid
        return None

    @api.get("/api/integrate/projects/{pid}/state")
    def project_state(pid: str):
        p = owned(pid)
        job = latest_job(pid)
        d = Path(p["dir"])
        draft = ctx.pipeline.draft(pid)
        req, plan, script = draft
        revision = ctx.pipeline.draft_revision(draft) if plan and script else None
        approved = bool(req.source_text and revision and draft_approval.matches(ctx.db, pid, revision, plan))
        rendered = render_snapshot(p, job)
        outputs = {name: bool(rendered and (rendered / name).is_file()) for name in OUTPUT_FILES}
        outputs["export.zip"] = bool(rendered and (rendered / "export.zip").is_file())
        if rendered is None:
            outputs["captions.srt"] = (d / "captions.srt").is_file()
        DISPLAY_SAFE_CREATORS = {"hyper-sd15-8step-cfg"}

        def prompt_provenance(row: dict | None, scene_id: str) -> dict | None:
            """Digest- and scene-bound display-safe keywords persisted at generation time. Raw tags,
            attribution and composed prompts are never exposed; older assets stay unavailable."""
            keywords = discovery.lib.display_keywords(row, scene_id) if row else None
            if keywords is None:
                return None
            creator = (row or {}).get("creator") or ""
            return {"keywords": keywords, "provenance": "saved_at_generation",
                    "creator": creator if creator in DISPLAY_SAFE_CREATORS else None}
        reviews, images = {}, {}
        if plan:
            discovery = ctx.pipeline._scene_discovery(pid)
            for sc in plan.scenes:
                if not needs_image(sc.layout):
                    continue
                row = discovery.lib.get(sc.media.asset_id) if sc.media and owns_asset(discovery, sc.media) else None
                # State polling doesn't rehash files; byte identity is checked on image fetch, review and render.
                digest = row.get("sha256") if row else None
                if digest:
                    images[sc.id] = digest
                if not req.source_text:
                    continue
                targets = sc.required_visual_subjects or scene_subjects(req.source_text, script.title if script else req.topic,
                                                                       sc.narration, sc.visual_description)
                current = bool(digest and digest == sc.reviewed_asset_sha256 and sc.reviewed_visual_context
                               == review_context(req, sc, script.title if script else req.topic, digest))
                reviews[sc.id] = {"asset_sha256": digest, "targets": targets,
                                  "lettering_hint": sc.lettering_hint,
                                  "image_prompt": prompt_provenance(row, sc.id),
                                  "decision": sc.visual_review if current else "pending"}
        job_state = None
        if job:
            job_state = {"id": job["id"], "kind": job["kind"], "status": job["status"], "stage": job["stage"],
                         "progress": job["progress"], "attempts": job["attempts"],
                         "error": ((job["error"] if job["error"] in (NEWS_TIMING_REVIEW, VISUAL_REVIEW) else "Draft changed. Reload and review it before rendering.")
                                   if job["stage"] == "needs_review" else IMAGE_CAPACITY_HOLD if job["stage"] == "media" and job["error"] == IMAGE_CAPACITY_HOLD
                                   else "Generation failed; review the draft and retry.") if job["status"] == "failed" else None}
            if req.source_text and script and plan and p["status"] in ("ready", "done"):
                sid = held_visual_retry(job, set(reviews))
                if sid:
                    job_state["hold"] = {"code": "image_capacity_visual", "scene_id": sid}
        from app.services.media.imagegen import STYLE_CHOICES
        from app.services.styles import load_registry
        return {
            "id": pid,
            "title": p["title"],
            "status": p["status"],
            "created_at": p["created_at"],
            "updated_at": p["updated_at"],
            "stages": _stage_states(job),
            "draft_revision": revision,
            "draft_approval": {"required": bool(req.source_text),
                "eligible": bool(req.source_text and revision and p["status"] in ("ready", "done")
                                 and not ctx.jobs.active_jobs(pid) and not ctx.db.actions(pid)
                                 and all(r["decision"] == "approved" for r in reviews.values())),
                "approved_revision": revision if approved else None},
            "output_version": job["id"] if outputs["final.mp4"] else None,
            "output_completed_at": job["updated_at"] if outputs["final.mp4"] else None,
            "protocol_version": 3,
            "project_controls_version": 1,
            "editorial_review_required": bool(req.source_text),
            "illustration_reviews": reviews,
            "job": job_state,
            "script": ({"title": script.title, "narration": script.narration,
                        "description": script.description} if script else None),
            "controls": {"voice_key": f"{req.tts_engine}:{req.voice}", "voice_speed": req.voice_speed,
                         "music": req.music, "music_volume": req.music_volume, "captions": req.captions,
                         "transitions": ["auto", *sorted(TRANSITIONS)],
                         "video_style": req.style_profile, "image_style": req.image_style,
                         "video_styles": {item.id: item.name for item in load_registry(ctx.settings.root)},
                         "image_styles": {k: v for k, v in STYLE_CHOICES.items() if k not in ("photo", "custom")}},
            "scenes": ([{"id": s.id, "index": s.index, "narration": s.narration, "headline": s.headline,
                         "layout": s.layout.value, "start": s.start, "end": s.end, "image_sha256": images.get(s.id),
                         "transition": s.transition or "auto", "can_regenerate": s.layout in (LayoutType.photo_headline, LayoutType.stat)}
                        for s in plan.scenes] if plan else []),
            "outputs": outputs,
        }

    @api.get("/api/integrate/projects/{pid}/chat")
    def managed_chat(pid: str):
        owned(pid)
        messages = ctx.db.recent_chat_text(pid, 61)
        items = []
        for row in messages[-60:]:
            if row["role"] not in ("user", "assistant"):
                continue
            kind = row["kind"]
            text = ("Draft edit finished. Review the draft before generating video." if kind == "result"
                    else "The draft edit failed. Check the project progress for its next step." if kind == "error"
                    else row["text"][:20000])
            items.append({"id": row["id"], "role": row["role"], "kind": kind, "text": text})
        actions = ctx.db.actions(pid)
        return {"messages": items, "older_messages": len(messages) > 60,
                "queued": sum(a["state"] == "queued" and a["args"].get("_draft_only") is True for a in actions),
                "running": sum(a["state"] == "running" and a["args"].get("_draft_only") is True for a in actions)}

    @api.get("/api/integrate/projects/{pid}/history")
    def generation_history(pid: str):
        project = owned(pid)
        items = []
        for job in ctx.db.list_jobs(pid, 25):
            version = None
            if job["status"] == "done" and job["kind"] in ("render", "full"):
                snapshot = version_snapshot(project, job["id"])
                if all((snapshot / name).is_file() for name in ("final.mp4", "export.zip")):
                    version = job["id"]
            items.append({"id": job["id"], "kind": job["kind"], "status": job["status"],
                          "stage": job["stage"], "attempts": job["attempts"], "created_at": job["created_at"],
                          "output_version": version})
        return {"history": items}

    @api.get("/api/integrate/projects/{pid}/voices")
    def voices(pid: str):
        owned(pid)
        return {"voices": {"piper": sorted(PIPER_VOICES), "kokoro": sorted(ctx.pipeline.tts.voices("kokoro"))}}

    @api.post("/api/integrate/v3/projects/{pid}/draft", status_code=202)
    def edit_draft(pid: str, body: DraftEdit):
        with action_lock:
            project = owned(pid)
            if ctx.jobs.active_jobs(pid) or ctx.db.actions(pid) or project["status"] not in ("ready", "done"):
                raise HTTPException(409, "Wait for the current draft job to finish")
            draft = ctx.pipeline.draft(pid)
            _, plan, script = draft
            if not plan or not script or ctx.pipeline.draft_revision(draft) != body.draft_revision:
                raise HTTPException(409, {"code": "draft_revision_changed"})
            args = body.model_dump(exclude_none=True, exclude={"draft_revision", "kind"})
            valid = {"script": {"narration", "title"}, "scene": {"scene_id", "headline", "transition", "narration"},
                     "style": {"video_style", "image_style"},
                     "visual": {"scene_id", "visual_prompt"}, "audio": {"voice_key", "voice_speed", "music", "music_volume", "captions", "revoice"}}
            if not args or not args.keys() <= valid[body.kind]:
                raise HTTPException(422, "Provide only the controls for this draft edit")
            if body.kind == "script":
                if not body.narration or not body.narration.strip():
                    raise HTTPException(422, "Narration cannot be empty")
                _no_links(body.narration)
                if body.title is not None:
                    if not body.title.strip():
                        raise HTTPException(422, "Title cannot be empty")
                    _no_links(body.title)
            elif body.kind in ("scene", "visual"):
                scene = next((sc for sc in plan.scenes if sc.id == body.scene_id), None)
                if scene is None:
                    raise HTTPException(404, "Unknown scene")
                if body.visual_prompt:
                    _no_links(body.visual_prompt)
                if body.kind == "visual" and scene.layout not in (LayoutType.photo_headline, LayoutType.stat):
                    raise HTTPException(422, "This layout does not use a generated image")
                if body.kind == "scene" and body.headline is None and body.transition is None and body.narration is None:
                    raise HTTPException(422, "Provide narration, a headline or a transition")
                if body.narration is not None:
                    if not body.narration.strip() or len(body.narration) > 4000:
                        raise HTTPException(422, "Enter up to 4000 characters of scene narration")
                    _no_links(body.narration)
                if body.headline:
                    _no_links(body.headline)
                if body.transition is not None and body.transition not in ("auto", *TRANSITIONS):
                    raise HTTPException(422, "Unknown transition")
            elif body.kind == "style":
                from app.services.media.imagegen import STYLE_CHOICES
                from app.services.styles import style_ids
                if body.video_style is not None and body.video_style not in style_ids(ctx.settings.root):
                    raise HTTPException(422, "Unknown video style")
                if body.image_style is not None and (body.image_style in ("photo", "custom") or body.image_style not in STYLE_CHOICES):
                    raise HTTPException(422, "Choose a generated illustration style")
            elif body.voice_key is not None:
                engine, _, voice = body.voice_key.partition(":")
                if engine not in ("piper", "kokoro") or not voice:
                    raise HTTPException(422, "Choose a public voice")
                args.pop("voice_key")
                args["tts_engine"], args["voice"] = narration(engine, voice)
            api.state.chat.queue_structured_draft(pid, body.kind, args, body.draft_revision)
        return {"accepted": True}

    @api.post("/api/integrate/v3/projects/{pid}/capacity-visual", status_code=202)
    def capacity_visual(pid: str, body: DraftEdit):
        # This alias is absent on older v3 peers. A peer change after a probe cannot fall back.
        owned(pid)
        if body.kind != "visual" or not ctx.pipeline.request(pid).source_text:
            raise HTTPException(422, "Capacity-held retry is only available for a managed news scene")
        return edit_draft(pid, body)

    @api.post("/api/integrate/v3/projects/{pid}/messages")
    def message(pid: str, body: Message):
        owned(pid)
        _no_links(body.text)
        try:
            with action_lock:
                api.state.chat.post(pid, body.text.strip(), allowed=ALLOWED_CHAT)
        except ChatError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"ok": True}

    @api.post("/api/integrate/v3/projects/{pid}/approved-render")
    @api.post("/api/integrate/v3/projects/{pid}/render")
    def render(pid: str, body: RenderRequest):
        with action_lock:
            project = owned(pid)
            if ctx.jobs.active_jobs(pid) or ctx.db.actions(pid) or project["status"] not in ("ready", "done"):
                raise HTTPException(409, "Finish preparing or editing the draft before rendering")
            draft = ctx.pipeline.draft(pid)
            if not draft[1] or not draft[2]:
                raise HTTPException(409, "Finish preparing or editing the draft before rendering")
            revision = ctx.pipeline.draft_revision(draft)
            if body.draft_revision != revision:
                raise HTTPException(409, {"code": "draft_revision_changed"})
            if not ctx.pipeline.visual_review_ready(pid, draft[0], draft[1], draft[2].title):
                raise HTTPException(409, {"code": "visual_review_required"})
            if draft[0].source_text and not draft_approval.matches(ctx.db, pid, revision, draft[1]):
                raise HTTPException(409, {"code": "draft_approval_required"})
            ctx.jobs.submit(pid, "render", {"project_id": pid, "quality": body.quality, "revision": revision})
        return {"ok": True, "job": "render"}

    @api.post("/api/integrate/v3/projects/{pid}/approved-retry")
    @api.post("/api/integrate/v3/projects/{pid}/retry")
    def retry(pid: str):
        with action_lock:
            owned(pid)
            resumed = api.state.chat.recover_managed_actions(pid)
            if resumed:
                return {"ok": True}
            job = latest_job(pid)
            if not job:
                raise HTTPException(409, "nothing to retry yet")
            if job["stage"] == "needs_review":
                raise HTTPException(409, {"code": "draft_revision_changed"})
            if job["kind"] in ("render", "full"):
                draft = ctx.pipeline.draft(pid)
                req, plan, script = draft
                if req.source_text:
                    if job["kind"] == "full" or not plan or not script:
                        raise HTTPException(409, {"code": "draft_approval_required"})
                    revision = ctx.pipeline.draft_revision(draft)
                    try:
                        queued = json.loads(job["params"] or "{}")
                    except (TypeError, ValueError):
                        queued = None
                    if not isinstance(queued, dict) or queued.get("revision") != revision:
                        raise HTTPException(409, {"code": "draft_revision_changed"})
                    if not ctx.pipeline.visual_review_ready(pid, req, plan, script.title):
                        raise HTTPException(409, {"code": "visual_review_required"})
                    if not draft_approval.matches(ctx.db, pid, revision, plan):
                        raise HTTPException(409, {"code": "draft_approval_required"})
            if job["status"] == "queued" and job["stage"] == "waiting_dispatch":
                if not ctx.jobs.dispatch_pending(job["id"]):
                    raise HTTPException(503, "The worker is still unavailable. Retry this same job later.")
            elif ctx.jobs.active_jobs(pid) or not ctx.jobs.retry(job["id"]):
                raise HTTPException(409, "the job is not in a retryable state")
        return {"ok": True}

    @api.post("/api/integrate/v3/projects/{pid}/cancel")
    def cancel(pid: str):
        with action_lock:
            owned(pid)
            jobs = ctx.db.list_jobs(pid, limit=1)
            if not jobs:
                raise HTTPException(409, "no job to cancel")
            stopped = ctx.jobs.cancel(jobs[0]["id"])
            if stopped:
                api.state.chat.recover_managed_actions(pid)
        return {"ok": stopped}

    @api.get("/api/integrate/projects/{pid}/files/{name}")
    def output_file(pid: str, name: str, request: Request, version: str = ""):
        p = owned(pid)
        if name not in OUTPUT_FILES:
            raise HTTPException(404, "unknown file")
        rendered = version_snapshot(p, version) if version else render_snapshot(p, latest_job(pid))
        source = rendered if rendered else Path(p["dir"]) if name == "captions.srt" and not version else None
        if source is None:
            raise HTTPException(404, "no current rendered output")
        return _file_response(safe_join(source, name), OUTPUT_FILES[name], request.headers.get("range", ""))

    @api.get("/api/integrate/projects/{pid}/export")
    def export(pid: str, version: str = ""):
        project = owned(pid)
        rendered = version_snapshot(project, version) if version else render_snapshot(project, latest_job(pid))
        if rendered is None:
            raise HTTPException(404, "no current rendered output")
        return _file_response(safe_join(rendered, "export.zip"), "application/zip", "", filename=f"short-{pid}.zip")
