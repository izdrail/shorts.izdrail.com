"""Orchestration of stages A-H. Python plans and prepares; HyperFrames composes and renders."""
from __future__ import annotations
import hashlib
import json
import re
import shutil
from copy import copy
from datetime import datetime
from pathlib import Path
from typing import Callable

import requests

from app.config import Settings
from app.services.integration_outputs import publish as publish_integration_output
from app.services.jsonio import read_json_tolerant, write_text_atomic
from app.services import render_exports
from app.database.db import Database
from app.jobs.manager import JobContext, JobNeedsReview
from app.schemas.models import (GenerationRequest, LayoutType, MediaChoice, Scene, ScenePlan, Script, StyleProfile,
                                VisualSource)
from app.services.captions.align import Transcriber, align_to_text, to_srt
from app.services.hyperframes.builder import HyperframesBuilder
from app.services.hyperframes.runner import HyperframesRunner
from app.services.media.discovery import MediaDiscovery, ProviderSet
from app.services.media.editorial import fingerprint, lettering_hint, needs_image, review_context, scene_subjects
from app.services.audio.library import MusicError, MusicLibrary
from app.services.media.imagegen import ImageGenError, ImageGenerator, RemoteBackend
from app.services.media.library import MediaLibrary
from app.services.media.isolation import owns_asset, public_narration, scoped_discovery, source_grounded_prompt
from app.services.media.safety import UnsafeInput
from app.services.theme import resolve_video_palette, video_warnings
from app.services.media.safety import safe_join
from app.services.planning.planner import plan_scenes, retime
from app.services.qa import checks
from app.services.script.generator import ScriptService
from app.services.script.hooks import local_hook_model, select_hook
from app.services.script.llm import build_llm
from app.services.script.news_timing import NewsTiming
from app.services.voice.tts import TTSService
from app.services.voice.scene_voice import record_take, require_voice, saved_take, speech_args, voice_id

GAP_S = 0.65
LEAD_IN_S = 0.6  # silence before the first word: the voice starts after a short lead-in, so the opening is never clipped


def load_style(settings: Settings, name: str = "reference-style") -> StyleProfile:
    from app.services.styles import style_ids
    p = settings.root / "styles" / f"{name}.json"
    if not p.exists():
        p = Path(__file__).resolve().parents[2] / "styles" / f"{name}.json"
    if not p.exists():
        valid = ", ".join(style_ids(settings.root)) or "(none registered)"
        raise ValueError(f"unknown style '{name}'; registered styles: {valid}")
    return StyleProfile.model_validate(json.loads(p.read_text()))


class Pipeline:
    def __init__(self, settings: Settings, db: Database, *, tts: TTSService | None = None,
                 discovery: MediaDiscovery | None = None, scripts: ScriptService | None = None,
                 runner: HyperframesRunner | None = None, transcriber: Transcriber | None = None,
                 integration_settings: Settings | None = None):
        self.s, self.db = settings, db
        self.lib = MediaLibrary(db, settings.library_dir)
        self.tts = tts or TTSService(settings)
        self.discovery = discovery or MediaDiscovery(settings, self.lib, ProviderSet(settings))
        self.imagegen = ImageGenerator(settings, self.lib)
        # Scope visual runtime to the startup configuration, not later legacy settings edits.
        self.integration_settings = (integration_settings or settings).model_copy(deep=True)
        self.integration_imagegen = ImageGenerator(self.integration_settings, self.lib)
        self.discovery.generator = self.imagegen
        self.music = MusicLibrary(settings)
        self.scripts = scripts or ScriptService(build_llm(settings))
        self.runner = runner or HyperframesRunner(settings.hyperframes_cmd)
        self.transcriber = transcriber or Transcriber(settings.cache_dir / "tts")

    # ---------- project files ----------
    def pdir(self, pid: str) -> Path:
        return safe_join(self.s.projects_dir, pid)

    def create(self, req: GenerationRequest, title: str = "", owner: str = "") -> str:
        pid = re.sub(r"[^a-z0-9]+", "-", (title or req.topic or "video").lower()).strip("-")[:24] or "video"
        pid = f"{pid}-{datetime.now().strftime('%m%d%H%M%S')}"
        if owner:
            from uuid import uuid4
            pid = f"{pid}-{uuid4().hex[:16]}"  # concurrently submitted same-title integration projects
        d = self.pdir(pid)
        d.mkdir(parents=True, exist_ok=True)
        (d / "tmp").mkdir(exist_ok=True)
        self.db.create_project(title or req.topic or "Untitled", req.model_dump(mode="json"), str(d), pid, owner=owner)
        return pid

    def request(self, pid: str) -> GenerationRequest:
        project = self.db.get_project(pid)
        saved = json.loads(project["request"])
        saved.setdefault("auto_hook", False)  # legacy projects retain their original narration on rebuild
        if project.get("owner"):
            saved["auto_hook"] = False  # managed Trending scripts keep their reviewed narration
        return GenerationRequest.model_validate(saved)

    def load_script(self, pid: str) -> Script | None:
        p = self.pdir(pid) / "script.json"
        return Script.model_validate(read_json_tolerant(p)) if p.exists() else None

    def save_script(self, pid: str, script: Script) -> None:
        write_text_atomic(self.pdir(pid) / "script.json", script.model_dump_json(indent=2))
        row = self.db.get_project(pid)
        if row and row["title_locked"]:
            # a deliberate title (user rename, "... (copy)") survives script saves
            self.db.update_project(pid, script=script.model_dump(mode="json"))
        else:
            self.db.update_project(pid, script=script.model_dump(mode="json"), title=script.title)

    def load_plan(self, pid: str) -> ScenePlan | None:
        p = self.pdir(pid) / "scene_plan.json"
        return ScenePlan.model_validate(read_json_tolerant(p)) if p.exists() else None

    def save_plan(self, pid: str, plan: ScenePlan) -> None:
        write_text_atomic(self.pdir(pid) / "scene_plan.json", plan.model_dump_json(indent=2))
        self.db.update_project(pid, plan=plan.model_dump(mode="json"))

    # ---------- stage B/C/D/E: prepare ----------
    def prepare(self, pid: str, ctx: JobContext | None = None, *, fresh_script: bool = False) -> ScenePlan:
        step: Callable[[str, float, str], None] = (ctx.progress if ctx else (lambda *a: None))
        req = self.request(pid)
        style = load_style(self.s, req.style_profile)
        script = None if fresh_script else self.load_script(pid)
        if script is None:
            step("script", 0.05, "generating script")
            source_text = req.source_text.strip()  # caller-supplied text wins; the link is only fetched when nothing was supplied
            if not source_text and req.source_url.strip() and not req.script_text.strip():
                if self._integration_project(pid):
                    raise RuntimeError("Integration news requires stored source text; external article fetch is disabled")
                art = self._read_link(pid, req.source_url, step)
                source_text = art.brief() if art else ""
                if art and not req.topic.strip():
                    req = req.model_copy(update={"topic": art.title or art.site})
            news = self.news_timing(pid, req, source_text)
            script = self.scripts.generate(req, source_text, **({"news": news} if news else {}))
            if source_text and req.source_url.strip() and "Source:" not in script.description:
                credit = req.source_url.strip()
                if req.source_name.strip():
                    credit = f"{req.source_name.strip()} ({credit})"
                script = script.model_copy(update={"description": f"{script.description}\n\nSource: {credit}".strip()})  # credit the page the short was made from
            self.save_script(pid, script)
        step("script", 0.15, f"script ready: {script.title} (review notes: {len(script.review_notes)})")
        plan = self.load_plan(pid) if not fresh_script else None
        if plan is None:
            plan = self.plan_for_script(script, style, req)
            self.save_plan(pid, plan)
            step("plan", 0.25, f"{len(plan.scenes)} scenes planned")
        plan = self.voice(pid, plan, req, ctx)
        plan = self.media(pid, plan, req, ctx, managed_prepare=True)
        self.save_plan(pid, plan)
        self.db.update_project(pid, status="ready")
        return plan

    def _read_link(self, pid: str, url: str, step) -> "Article | None":
        """Fetch the page behind a link (guarded: https, public hosts, size caps) and keep what it gave for retries."""
        from app.services.media.article import Article, read_article
        f = self.pdir(pid) / "article.json"
        if f.exists():
            try:
                return Article(**json.loads(f.read_text()))
            except (ValueError, TypeError):
                pass
        step("script", 0.07, "reading the link")
        try:
            art = read_article(url)
        except UnsafeInput as exc:
            raise ValueError(f"I can't use that link: {exc}") from exc
        except requests.RequestException as exc:
            raise ValueError(f"I couldn't open that link ({type(exc).__name__}). Check it loads in a browser, or paste the text instead.") from exc
        if not (art.title or art.text):
            raise ValueError("That page has no readable text (it may need a login or load its content with scripts). Paste the text instead.")
        f.write_text(json.dumps(art.__dict__))
        step("script", 0.1, f"read {art.site}: {art.title[:60]!r}, {len(art.images)} pictures")
        return art

    def _page_images(self, pid: str) -> list[dict]:
        from app.services.media.article import Article
        f = self.pdir(pid) / "article.json"
        if not f.exists():
            return []
        try:
            a = Article(**json.loads(f.read_text()))
        except (ValueError, TypeError):
            return []
        return [{"url": u, "title": a.title, "site": a.site, "page": a.url} for u in a.images]

    def plan_for_script(self, script: Script, style: StyleProfile, req: GenerationRequest) -> ScenePlan:
        plan = plan_scenes(script, style, series_title=req.series_title)
        language = req.language.casefold().replace("_", "-").split("-")[0]
        if req.auto_hook and script.approved and language == "en":
            llm = None if req.offline else local_hook_model(self.s.ollama_api_url, self.s.ollama_model)
            plan.opening_hook = select_hook(" ".join(script.narration), script.title, llm)
        return plan

    def _expected_narration(self, script: Script, style: StyleProfile, req: GenerationRequest) -> list[str]:
        return [s.narration for s in plan_scenes(script, style, series_title=req.series_title).scenes]

    def voice(self, pid: str, plan: ScenePlan, req: GenerationRequest, ctx: JobContext | None = None) -> ScenePlan:
        self._check_audio_policy(pid, req)
        if ctx:
            ctx.progress("voice", 0.3, f"engine={req.tts_engine} voice={req.voice}")
        d = self.pdir(pid)
        hook = plan.opening_hook if plan.scenes else None
        clips = []
        tts = self.narration_service(pid)
        if hook:
            if ctx:
                ctx.check_cancel()
            clips.append(tts.speak(hook.text, engine=req.tts_engine, voice=req.voice,
                                        language=req.language, speed=req.voice_speed))
        for i, sc in enumerate(plan.scenes):
            if sc.narration_voice:
                if self._integration_project(pid):
                    raise ValueError("Managed Shorts cannot use standalone scene voice overrides.")
                selection = voice_id(sc)
                clip = saved_take(tts, sc, req)
                if clip is None:
                    require_voice(tts, *selection, req.language)
                    clip = tts.speak(sc.narration, **speech_args(req, selection))
                    record_take(sc, req, selection, clip)
                clips.append(clip)
            else:
                clips.append(tts.speak(sc.narration, **speech_args(req)))
            if ctx:
                ctx.progress("voice", 0.3 + 0.15 * (i + 1) / len(plan.scenes))
        voice_wav = d / "tmp" / "voice.wav"
        spans = tts.assemble(clips, GAP_S, voice_wav, lead_s=LEAD_IN_S)
        if ctx:
            ctx.progress("captions", 0.47, "word timestamps")
        hook_words = []
        if hook:
            a, b = spans.pop(0)
            hook_words = align_to_text(hook.text, self.transcriber.transcribe(clips.pop(0)), a, b)
        for sc, clip, (a, b) in zip(plan.scenes, clips, spans):
            heard = self.transcriber.transcribe(clip)
            sc.words = align_to_text(sc.narration, heard, a, b)
        if hook_words:
            plan.scenes[0].words[:0] = hook_words
        plan = retime(plan, spans)  # the first scene starts at zero and covers the hook and first script clip
        plan.voice_path = str(voice_wav)
        (d / "captions.srt").write_text(to_srt([w for s in plan.scenes for w in s.words]))
        return plan

    def _media_checkpoint(self, pid: str, plan: ScenePlan, i: int, n: int, ctx: JobContext | None) -> None:
        """Each finished image is saved at once: a retry or a chat that is polling sees it, and nothing is made twice."""
        self.save_plan(pid, plan)
        if ctx:
            ctx.progress("media", 0.55 + 0.25 * i / max(1, n), f"image {i}/{n} ready")

    def _integration_project(self, pid: str) -> bool:
        return bool((self.db.get_project(pid) or {}).get("owner"))

    def narration_service(self, pid: str):
        if not self._integration_project(pid):
            return self.tts
        # Public speech engines may share installed model resources; their prepared clips and counters do not.
        scoped = copy(self.tts)
        scoped.cache = self.pdir(pid) / "tmp" / "tts"
        scoped.cache.mkdir(parents=True, exist_ok=True)
        scoped.stats = {"hits": 0, "misses": 0}
        return scoped

    def news_timing(self, pid: str, req: GenerationRequest, source_text: str = "") -> NewsTiming | None:
        if not self._integration_project(pid):
            return None
        source = source_text or req.source_text
        return NewsTiming(req.published_at, source) if source else None

    def _check_visual_policy(self, pid: str, req: GenerationRequest) -> None:
        if self._integration_project(pid) and (req.offline or req.image_model or req.visual_source not in (VisualSource.auto, VisualSource.ai)):
            raise ValueError("Trending Shorts uses generated illustrations from the configured model only")

    def _check_audio_policy(self, pid: str, req: GenerationRequest) -> None:
        if self._integration_project(pid) and (req.music_track or not public_narration(self.tts, req.tts_engine, req.voice)):
            raise ValueError("Integration projects must use a public narration voice and cannot use private music tracks")

    def _scene_discovery(self, pid: str) -> MediaDiscovery:
        if not self._integration_project(pid):
            return self.discovery
        return scoped_discovery(self.pdir(pid), self.integration_imagegen)

    def media(self, pid: str, plan: ScenePlan, req: GenerationRequest, ctx: JobContext | None = None, strict: bool = True,
              *, managed_prepare: bool = False) -> ScenePlan:
        if req.scene_visual_mode == "ltx_video":
            if self._integration_project(pid):
                raise ValueError("Trending Shorts uses generated illustrations from the configured model only")
            # The synchronous storyboard edit saves changes; the caller queues preparation.
            if not strict and ctx is None:
                return plan
            from app.services.media.ltx_client import LocalVideoClient
            from app.services.media.ltx_scenes import LtxSceneGenerator
            client = LocalVideoClient.from_settings(self.s)
            if client is None:
                raise ValueError("Local LTX is not enabled. Choose sliding images or enable the private video worker.")
            def save_clip(index, count):
                self.save_plan(pid, plan)
                if ctx:
                    ctx.progress("media", .55 + .25 * index / count, f"video {index}/{count} ready")
            return LtxSceneGenerator(client).populate(self.pdir(pid), plan, self.lib, self.discovery._choice,
                                                      save_clip, ctx)
        if ctx:
            ctx.progress("media", 0.55, "finding visuals")
        scoped = self._integration_project(pid)
        self._check_visual_policy(pid, req)
        discovery = self._scene_discovery(pid)
        allow_offline = not scoped and (req.offline or req.visual_source == VisualSource.offline)
        if scoped:
            for scene in plan.scenes:
                if scene.media and not owns_asset(discovery, scene.media):
                    scene.media = None
        discovery.on_note = (lambda m: ctx.log(m)) if ctx else None
        discovery.style_override = req.image_style
        discovery.page_images = self._page_images(pid) if not scoped and req.source_url.strip() else []
        discovery._page_i = 0
        discovery.gen_down = ""
        gen = getattr(discovery, "generator", None)
        if (managed_prepare and scoped and req.source_text and gen is not None
                and self.integration_settings.image_backend == "remote"
                and self.integration_settings.image_api_model in RemoteBackend.HYPER_IDS):
            for backend in getattr(gen, "backends", ()):
                if isinstance(backend, RemoteBackend) and backend.remote_model in RemoteBackend.HYPER_IDS:
                    backend.hold_on_unavailable = True  # this backend is a project-local copy
        if gen is not None and hasattr(gen, "health"):
            try:
                discovery.gen_down = gen.health()
            except Exception:  # noqa: BLE001 - a failing pre-check must not block the render
                discovery.gen_down = ""
            if discovery.gen_down and ctx:
                ctx.log(f"image pre-check: {discovery.gen_down}; stock photos only for this run")
        original_prompts = [scene.ai_prompt for scene in plan.scenes]
        prior_assets = {scene.id: scene.media.asset_id if scene.media else "" for scene in plan.scenes}
        if scoped and req.source_text:
            script = self.load_script(pid)
            title = script.title if script else req.topic
            for scene, prompt in zip(plan.scenes, original_prompts):
                if needs_image(scene.layout):
                    scene.required_visual_subjects = scene_subjects(req.source_text, title, scene.narration, scene.visual_description)
                    target = scene.required_visual_subjects[0] if scene.required_visual_subjects else req.topic
                    scene.ai_prompt = source_grounded_prompt(target, scene.narration, prompt)

        def persist(i, n):
            if scoped and req.source_text:
                stored = plan.model_copy(deep=True)
                for scene, prompt in zip(stored.scenes, original_prompts):
                    scene.ai_prompt = prompt
                self._media_checkpoint(pid, stored, i, n, ctx)
            else:
                self._media_checkpoint(pid, plan, i, n, ctx)

        attention = discovery.assign(
            plan.scenes, VisualSource.ai if scoped else VisualSource.local if req.offline else req.visual_source, allow_offline,
            progress=persist)
        for scene, prompt in zip(plan.scenes, original_prompts):
            scene.ai_prompt = prompt
            if scoped and req.source_text and scene.media and scene.media.asset_id != prior_assets[scene.id]:
                self._new_visual_review(scene)
        if attention:
            if ctx:
                ctx.log(f"needs attention (no suitable visual found): {', '.join(attention)}")
            self.db.log_event(pid, "media_attention", ",".join(attention))
            if strict:
                self.save_plan(pid, plan)   # scenes already done stay saved; retry only makes the missing ones
                why = next(iter(dict.fromkeys(discovery.gen_errors.get(a, "") for a in attention if discovery.gen_errors.get(a))), "")
                if discovery.gen_down:
                    raise ValueError(f"The image server is down ({discovery.gen_down}), so {len(attention)} scene(s) have no picture "
                                     f"({', '.join(attention)}). Nothing was lost: finished scenes are kept. Say retry later and it continues from here.")
                raise ValueError(f"images failed for {len(attention)} scene(s): {', '.join(attention)}"
                                 + (f" (cause: {why})" if why else "") + ". Finished scenes are kept; retry continues from here."
                                 + ("" if why else " Check Settings > images (model and steps) if every photo fails."))
        return plan

    # ---------- storyboard edits (only the affected parts are rebuilt) ----------
    def edit_scene(self, pid: str, scene_id: str, *, narration: str | None = None, headline: str | None = None,
                   search_query: str | None = None, kicker: str | None = None, transition: str | None = None) -> ScenePlan:
        plan = self.load_plan(pid)
        sc = next(s for s in plan.scenes if s.id == scene_id)
        req = self.request(pid)
        changed_text = False
        if narration is not None and narration.strip() != sc.narration:
            sc.narration, changed_text = narration.strip(), True
        if headline is not None:
            sc.headline = headline.strip()
        if kicker is not None:
            sc.kicker = kicker.strip()
        if transition:
            from app.services.hyperframes.builder import TRANSITIONS
            if transition != "auto" and transition not in TRANSITIONS:
                raise ValueError("unknown transition")
            sc.transition = transition
        if search_query is not None and search_query.strip() != sc.search_query:
            sc.search_query = search_query.strip()
            if req.scene_visual_mode == "ltx_video":
                sc.visual_description = sc.search_query
            sc.media = None
        if changed_text:
            plan = self.voice(pid, plan, req)  # per-beat TTS is cached; only the edited beat is synthesised
        if any(s.media is None and s.layout in (LayoutType.photo_headline, LayoutType.stat) for s in plan.scenes):
            plan = self.media(pid, plan, req, strict=False)
        plan = ScenePlan.model_validate(plan.model_dump())
        self.save_plan(pid, plan)
        self.db.log_event(pid, "scene_edit", scene_id)
        return plan

    def replace_asset(self, pid: str, scene_id: str, asset_id: str) -> ScenePlan:
        discovery = self._scene_discovery(pid)
        row = discovery.lib.get(asset_id)
        if not row:
            raise KeyError("unknown asset")
        plan = self.load_plan(pid)
        sc = next(s for s in plan.scenes if s.id == scene_id)
        sc.media = discovery._choice(row, 1.0)
        if self._integration_project(pid) and not owns_asset(discovery, sc.media):
            raise KeyError("unknown asset")
        self.save_plan(pid, plan)
        self.db.log_event(pid, "asset_replaced", f"{scene_id}={asset_id}")
        return plan

    # ---------- undo: single-level snapshot of request + plan ----------
    def save_undo(self, pid: str, label: str) -> None:
        plan = self.load_plan(pid)
        write_text_atomic(self.pdir(pid) / "undo.json", json.dumps({
            "req": self.request(pid).model_dump(mode="json"),
            "plan": plan.model_dump(mode="json") if plan else None, "label": label}, indent=2))

    def undo_info(self, pid: str) -> dict | None:
        p = self.pdir(pid) / "undo.json"
        return read_json_tolerant(p) if p.exists() else None

    def clear_undo(self, pid: str) -> None:
        (self.pdir(pid) / "undo.json").unlink(missing_ok=True)

    def restore_undo(self, pid: str) -> dict:
        snap = self.undo_info(pid)
        if snap is None:
            raise ValueError("nothing to undo")
        plan = self.load_plan(pid)
        current = {"req": self.request(pid).model_dump(mode="json"),
                   "plan": plan.model_dump(mode="json") if plan else None, "label": snap["label"]}
        self.db.update_project(pid, request=snap["req"])
        if snap.get("plan"):
            restored = ScenePlan.model_validate(snap["plan"])
            if restored.opening_hook and plan and [s.id for s in restored.scenes] != [s.id for s in plan.scenes]:
                restored = self.voice(pid, restored, self.request(pid))
            self.save_plan(pid, restored)
        write_text_atomic(self.pdir(pid) / "undo.json", json.dumps(current, indent=2))  # undo again re-does it
        self.db.log_event(pid, "undo", snap["label"])
        return snap

    def move_scene(self, pid: str, src: int, dst: int) -> ScenePlan:
        """Move the scene at 1-based position src to position dst. Narration, images and word timings travel
        with the scene; a catalog hook stays at the very beginning."""
        plan = self.load_plan(pid)
        n = len(plan.scenes)
        if not 1 <= src <= n or not 1 <= dst <= n:
            raise ValueError(f"scene positions must be 1..{n}")
        if src != dst:
            scenes = list(plan.scenes)
            scenes.insert(dst - 1, scenes.pop(src - 1))
            plan = plan.model_copy(update={"scenes": self._retime(scenes)})
            if plan.opening_hook:
                plan = self.voice(pid, plan, self.request(pid))
            self.save_plan(pid, plan)
            self.db.log_event(pid, "scene_moved", f"{src}->{dst}")
        return plan

    def swap_scenes(self, pid: str, a: int, b: int) -> ScenePlan:
        """Exchange the scenes at 1-based positions a and b, re-laying the timeline like move_scene."""
        plan = self.load_plan(pid)
        n = len(plan.scenes)
        if not 1 <= a <= n or not 1 <= b <= n:
            raise ValueError(f"scene positions must be 1..{n}")
        if a != b:
            scenes = list(plan.scenes)
            scenes[a - 1], scenes[b - 1] = scenes[b - 1], scenes[a - 1]
            plan = plan.model_copy(update={"scenes": self._retime(scenes)})
            if plan.opening_hook:
                plan = self.voice(pid, plan, self.request(pid))
            self.save_plan(pid, plan)
            self.db.log_event(pid, "scenes_swapped", f"{a}<->{b}")
        return plan

    @staticmethod
    def _retime(scenes: list) -> list:
        """Re-index and re-place scenes back to back, shifting each scene's word timings by the same delta."""
        out, t = [], 0.0
        for i, s in enumerate(scenes):
            delta = t - s.start
            words = [w.model_copy(update={"start": round(w.start + delta, 3), "end": round(w.end + delta, 3)}) for w in s.words]
            out.append(s.model_copy(update={"index": i, "start": round(t, 3), "end": round(t + s.duration, 3), "words": words}))
            t += s.duration
        return out

    @staticmethod
    def _new_visual_review(scene: Scene) -> None:
        scene.visual_review = "pending"
        scene.reviewed_asset_sha256 = ""
        scene.reviewed_visual_context = ""
        scene.lettering_hint = lettering_hint(Path(scene.media.path)) if scene.media else "unavailable"

    def generate_visual(self, pid: str, scene_id: str, prompt: str = "", model: str = "", *, automatic: bool = False) -> ScenePlan:
        """Generate a new AI image for one scene (each call with the same prompt gives a new variation)."""
        plan = self.load_plan(pid)
        sc = next(s for s in plan.scenes if s.id == scene_id)
        n = sum(1 for e in self.db.history(pid) if e.get("event") == "image_generated" and e.get("detail", "").startswith(scene_id))
        discovery = self._scene_discovery(pid)
        generator = self.imagegen if discovery is self.discovery else discovery.generator
        req = self.request(pid)
        self._check_visual_policy(pid, req)
        if discovery is not self.discovery and model:
            raise ImageGenError("Trending Shorts uses the configured image model")
        planned = prompt.strip() or sc.ai_prompt or sc.search_query or sc.headline
        news = discovery is not self.discovery and bool(req.source_text)
        protected = {}
        if news and (automatic or not prompt.strip()):
            script = self.load_script(pid)
            sc.required_visual_subjects = scene_subjects(req.source_text, script.title if script else req.topic,
                                                        sc.narration, sc.visual_description)
            target = sc.required_visual_subjects[0] if sc.required_visual_subjects else req.topic
            planned = source_grounded_prompt(target, sc.narration, planned)
            if sc.required_visual_subjects:
                protected["required_subjects"] = sc.required_visual_subjects
        row = generator.generate(planned, scene_text=sc.narration,
                                     variation=n + int("".join(c for c in sc.id if c.isdigit()) or 0) * 100,
                                     model=model or self.request(pid).image_model,
                                     style=self.request(pid).image_style, **protected)
        sc.media = discovery._choice(row, 1.0)
        if news:
            self._new_visual_review(sc)
        self.save_plan(pid, plan)
        self.db.log_event(pid, "image_generated", f"{scene_id}={row['id']} {row.get('creator', '')}")
        return plan

    def regenerate_visual(self, pid: str, scene_id: str) -> ScenePlan:
        plan = self.load_plan(pid)
        req = self.request(pid)
        self._check_visual_policy(pid, req)
        sc = next(s for s in plan.scenes if s.id == scene_id)
        exclude = {s.media.asset_id for s in plan.scenes if s.media}
        sc.media = None
        discovery = self._scene_discovery(pid)
        discovery.style_override = req.image_style
        scoped = discovery is not self.discovery
        candidate = sc
        if scoped and req.source_text:
            script = self.load_script(pid)
            sc.required_visual_subjects = scene_subjects(req.source_text, script.title if script else req.topic,
                                                        sc.narration, sc.visual_description)
            target = sc.required_visual_subjects[0] if sc.required_visual_subjects else req.topic
            candidate = sc.model_copy(update={"ai_prompt": source_grounded_prompt(target, sc.narration, sc.ai_prompt)})
        ch = discovery.choose(candidate, exclude, [], VisualSource.ai if scoped else req.visual_source, req.offline and not scoped)
        if ch:
            sc.media = ch
            if scoped and req.source_text:
                self._new_visual_review(sc)
        self.save_plan(pid, plan)
        return plan

    def visual_review_ready(self, pid: str, req: GenerationRequest, plan: ScenePlan, script_title: str) -> bool:
        if not self._integration_project(pid) or not req.source_text:
            return True
        discovery = self._scene_discovery(pid)
        for scene in plan.scenes:
            if not needs_image(scene.layout):
                continue
            if not scene.media or scene.visual_review != "approved" or not owns_asset(discovery, scene.media):
                return False
            try:
                digest = fingerprint(Path(scene.media.path))
                if digest != scene.reviewed_asset_sha256 or review_context(req, scene, script_title, digest) != scene.reviewed_visual_context:
                    return False
            except (OSError, ValueError):
                return False
        return True

    # ---------- stage G/H: build, check, render ----------
    def draft(self, pid: str) -> tuple[GenerationRequest, ScenePlan | None, Script | None]:
        return self.request(pid), self.load_plan(pid), self.load_script(pid)

    def draft_revision(self, draft: tuple, style: StyleProfile | None = None) -> str:
        style = style if style is not None else load_style(self.integration_settings, draft[0].style_profile)
        inputs = [entry.model_dump(mode="json") if entry is not None else None for entry in draft]
        payload = {"draft": inputs, "style": style.model_dump(mode="json"),
                   "default_transition": self.integration_settings.default_transition,
                   "hyperframes": self.integration_settings.hyperframes_version}
        return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def build(self, pid: str, ctx: JobContext | None = None) -> Path:
        draft = self.draft(pid)
        return self._build_draft(pid, draft, load_style(self.s, draft[0].style_profile), ctx)

    def _build_draft(self, pid: str, draft: tuple, style: StyleProfile, ctx: JobContext | None) -> Path:
        req, plan, script = draft
        if plan is None or script is None:
            raise ValueError("Prepare the script and scenes before building")
        news = self.news_timing(pid, req)
        if news and not script.approved:
            from app.services.script.llm import LLMError
            try:
                neutral = news.script(script)
            except LLMError as exc:
                raise JobNeedsReview("Use date-anchored narration before rendering", news_timing=True) from exc
            if (neutral.title, neutral.narration) != (script.title, script.narration):
                raise JobNeedsReview("Use date-anchored narration before rendering", news_timing=True)
        self._check_audio_policy(pid, req)
        self._check_visual_policy(pid, req)
        if self._integration_project(pid):
            discovery = self._scene_discovery(pid)
            if Path(plan.voice_path).resolve() != (self.pdir(pid) / "tmp" / "voice.wav").resolve():
                raise ValueError("Prepare narration for this project before rendering")
            if any(scene.media and not owns_asset(discovery, scene.media) for scene in plan.scenes):
                raise ValueError("One or more scene assets are not in this project's media store. Regenerate those scenes first.")
        if not self.visual_review_ready(pid, req, plan, script.title):
            raise JobNeedsReview("Inspect the current news illustrations before rendering", visual_review=True)
        missing = [s.id for s in plan.scenes if s.layout in (LayoutType.photo_headline, LayoutType.stat) and not s.media]
        if missing:
            raise ValueError(f"scenes without media: {', '.join(missing)}")
        build_settings = self.integration_settings if self._integration_project(pid) else self.s
        b = HyperframesBuilder(style, hf_version=build_settings.hyperframes_version, default_transition=build_settings.default_transition,
                               style_id=req.style_profile)
        palette = resolve_video_palette(style.palette, req.theme_preset, req.palette)
        music_file = None
        if req.music and req.music_track and not self._integration_project(pid):
            try:
                music_file = Path(self.music.get(req.music_track)["path"])
            except (MusicError, OSError, ValueError, KeyError) as exc:
                warning = f"selected music unavailable ({exc}); using generated ambient bed"
                self.db.log_event(pid, "warning", warning)
                if ctx:
                    ctx.progress("compose", 0.80, warning)
        source_date_label = None
        if self._integration_project(pid) and req.source_text:
            source_date_label = f"SOURCE · {req.published_at}" if req.published_at else "SOURCE DATE UNAVAILABLE"
        hf = b.build(self.pdir(pid), plan, script, voice_wav=Path(plan.voice_path), cache_dir=self.s.cache_dir,
                     date_text=source_date_label, news_illustration=bool(source_date_label), music=req.music, sfx=req.sfx, captions=req.captions, series=req.series_title, lang=req.language,
                     palette=palette, music_file=music_file, music_volume=req.music_volume)
        if ctx:
            ctx.progress("compose", 0.82, "HyperFrames project written")
        return hf

    def render(self, pid: str, ctx: JobContext | None = None, quality: str = "standard", revision: str = "") -> dict:
        # Managed exports have their own scoped publication path and cookie-free access checks.
        standalone = not self._integration_project(pid)
        try:
            import fcntl  # noqa: F401
        except ImportError:
            return self._render(pid, ctx, quality, revision=revision, save_version=False)
        with render_exports.writer_lock(self.pdir(pid) / ".render.lock", ctx.check_cancel if ctx else lambda: None):
            return self._render(pid, ctx, quality, revision=revision, save_version=standalone)

    def _render(self, pid: str, ctx: JobContext | None, quality: str, *, revision: str, save_version: bool) -> dict:
        d = self.pdir(pid)
        step = ctx.progress if ctx else (lambda *a: None)
        step("compose", 0.80, "building HyperFrames project")
        draft = self.draft(pid)
        req, plan, script = draft
        style = load_style(self.integration_settings if self._integration_project(pid) else self.s, req.style_profile)
        draft_revision = self.draft_revision(draft, style=style) if self._integration_project(pid) else ""
        if revision and draft_revision != revision:
            raise JobNeedsReview("Draft changed before rendering. Review and start a new render.")
        hf = self._build_draft(pid, draft, style, ctx)
        step("check", 0.84, "hyperframes check")
        res = self.runner.check(hf)
        write_text_atomic(d / "check-summary.json", json.dumps({"ok": res.ok, "errors": res.errors, "warnings": res.warnings}, indent=2)[:100000])
        if not res.ok:
            raise RuntimeError(f"hyperframes check failed: {json.dumps(res.errors[:3])[:600]}")
        step("qa", 0.88, f"check passed ({res.summary}); snapshots")
        times = sorted({0.2, *[min(plan.duration - 0.1, s.start + 0.9) for s in plan.scenes], plan.duration - 0.2})
        shots = self.runner.snapshot(hf, times, d / "qa" / "snapshots")
        step("render", 0.92, "rendering MP4")
        part = d / "final.part.mp4"  # a stopped render never leaves a half-written (or overwritten) final.mp4
        try:
            self.runner.render(hf, part, quality=quality, fps=style.canvas["fps"])
            part.replace(d / "final.mp4")
        finally:
            part.unlink(missing_ok=True)
        final = d / "final.mp4"
        from app.services.hyperframes.runner import normalize_loudness
        normalize_loudness(final, target_lufs=style.audio.get("loudness_lufs", -18.7) if isinstance(getattr(style, "audio", None), dict) else -18.7)
        v = checks.verify_mp4(final, style.canvas["width"], style.canvas["height"], style.canvas["fps"], plan.duration)
        if not v["ok"]:
            raise RuntimeError(f"final MP4 failed verification: {v['problems']}")
        step("finalize", 0.97, "thumbnail, metadata, report")
        checks.frame_to_jpg(final, min(1.5, plan.duration / 2), d / "thumbnail.jpg", 540)
        pm = checks.plan_metrics(plan, style)
        cmp_rows = checks.compare_to_reference(pm, style)
        meta = {"title": script.title, "description": script.description, "hashtags": script.hashtags,
                "duration": plan.duration, "language": req.language, "voice": req.voice, "engine": req.tts_engine,
                "engine_used": [req.tts_engine, req.voice] if draft_revision else list(self.tts.last_engine), "device": __import__("app.services.gpu", fromlist=["device"]).device(),
                "created": datetime.now().isoformat(), "hyperframes": self.s.hyperframes_version,
                "source": {"url": req.source_url, "name": getattr(req, "source_name", ""), "published_at": getattr(req, "published_at", "")},
                "verification": v["info"], "metrics": pm, "reference_comparison": cmp_rows,
                "opening_hook": plan.opening_hook.model_dump() if plan.opening_hook else None,
                "credits": [{"scene": s.id, "attribution": s.media.attribution, "source_url": s.media.source_url,
                             "license": s.media.license} for s in plan.scenes if s.media and s.media.source_url],
                "ai_images": [{"scene": s.id, "license": s.media.license, "attribution": s.media.attribution}
                              for s in plan.scenes if s.media and s.media.source == "ai-generated"],
                "music": self._music_credit(req),
                "music_mix": self._music_mix_state(req, hf, plan),
                "palette_warnings": video_warnings(resolve_video_palette(style.palette, req.theme_preset, req.palette))}
        if draft_revision:
            meta["draft_revision"] = draft_revision
            write_text_atomic(d / "captions.srt", to_srt([w for scene in plan.scenes for w in scene.words]))
        write_text_atomic(d / "metadata.json", json.dumps(meta, indent=2))
        (d / "report.md").write_text(self.report(pid, script, plan, res, v, pm, cmp_rows))
        out_copy = self.s.output_dir / f"{pid}.mp4"
        shutil.copy2(final, out_copy)
        if self._integration_project(pid):
            if ctx is not None:
                publish_integration_output(d, ctx.job_id)
        else:
            archive = 'unsupported'
            if save_version:
                try:
                    render_exports.publish(d, to_srt([word for scene in plan.scenes for word in scene.words]),
                                           ctx.check_cancel if ctx else lambda: None)
                    archive = 'saved'
                except render_exports.ExportLimit:
                    archive = 'storage_limit'
                except OSError:
                    archive = 'write_failed'
            self.db.log_event(pid, render_exports.HISTORY_EVENT, archive)
        self.db.update_project(pid, status="done", output=str(final))
        self.db.log_event(pid, "rendered", str(final))
        step("done", 1.0, "done")
        return {"final": str(final), "verification": v, "metrics": pm, "comparison": cmp_rows}

    @staticmethod
    def _music_mix_state(req: GenerationRequest, hf: Path, plan) -> dict:
        """What actually landed in the render build, not just the request flag (chat status reads this)."""
        if not req.music:
            return {"mixed": False, "reason": "music turned off"}
        wav = hf / "assets" / "audio" / "music.wav"
        if wav.exists() and wav.stat().st_size > 44100:  # >0.25s of stereo 44.1k audio
            return {"mixed": True, "duration": round(float(plan.duration), 1),
                    "level_db_below_voice": 14.0, "fades": "1.2s in, 2.5s out"}
        return {"mixed": False, "reason": "music bed was not produced"}

    def _music_credit(self, req: GenerationRequest) -> dict | None:
        if not (req.music and req.music_track):
            return None
        try:
            m = self.music.get(req.music_track)
        except (MusicError, OSError, ValueError, KeyError):
            return {"title": "Generated ambient bed", "source": "generated", "note": "Selected music unavailable; generated fallback used"}
        return {"title": m["title"], "source": m["source"], "licence_status": m["licence_status"],
                "attribution_required": m["attribution_required"], "note": m["licence_note"], "attribution": m.get("attribution", "")}

    def report(self, pid, script, plan, res, v, pm, cmp_rows) -> str:
        lines = [f"# Generation report: {script.title}", "", f"Project `{pid}`, generated {datetime.now():%Y-%m-%d %H:%M}.", "",
                 "## Output", f"- {v['info']['width']}x{v['info']['height']} @ {v['info']['fps']}, {v['info']['duration']:.2f} s, "
                 f"{v['info']['video_codec']}/{v['info']['audio_codec']}, {v['info']['lufs']} LUFS", "",
                 "## HyperFrames check", f"- {res.summary}"]
        for w in res.warnings[:20]:
            lines.append(f"  - warning: {str(w.get('code') or w.get('rule'))}: {str(w.get('message', ''))[:140]}")
        lines += ["", "## Pacing vs reference", "| metric | reference | generated | deviation | ok |", "|---|---|---|---|---|"]
        for r in cmp_rows:
            lines.append(f"| {r['metric']} | {r['reference']} | {r['generated']} | {r['deviation_pct']}% | {'yes' if r['within_tolerance'] else 'NO'} |")
        lines += ["", "## Scenes", "| id | layout | start | end | media |", "|---|---|---|---|---|"]
        for s in plan.scenes:
            lines.append(f"| {s.id} | {s.layout.value} | {s.start:.2f} | {s.end:.2f} | {(s.media.title[:50] if s.media else '-')} |")
        lines += ["", "## Credits"]
        for s in plan.scenes:
            if s.media and s.media.attribution:
                lines.append(f"- {s.id}: {s.media.attribution} ({s.media.license}) {s.media.source_url}")
        mc = self._music_credit(self.request(pid))
        if mc:
            lines.append(f"- Music: {mc['title']} ({mc['source']}), licence status: {mc['licence_status']}, "
                         f"attribution required: {mc['attribution_required']}. {mc['note']}")
        for s in plan.scenes:
            if s.media and s.media.source == "ai-generated":
                lines.append(f"- {s.id}: {s.media.attribution} [{s.media.license[:120]}]")
        for w in video_warnings(resolve_video_palette(load_style(self.s, self.request(pid).style_profile).palette,
                                                      self.request(pid).theme_preset, self.request(pid).palette)):
            lines.append(f"- Colour warning: {w}")
        if plan.opening_hook:
            lines += ["", f"## Opening hook (#{plan.opening_hook.rank}, {plan.opening_hook.category})", plan.opening_hook.text]
        if script.review_notes:
            lines += ["", "## Script review notes", *[f"- {n}" for n in script.review_notes]]
        return "\n".join(lines) + "\n"
