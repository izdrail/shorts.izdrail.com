"""Chat orchestrator. Maps a message to an action, queues it, and runs it as a normal background job on the existing
pipeline. The browser never orchestrates: it posts messages and polls state."""
from __future__ import annotations
import json
import re
import threading
from pathlib import Path

from app.context import App
from app.jobs.manager import JobContext
from app.schemas.models import GenerationRequest, LayoutType, ScenePlan, VisualSource
from app.services.chat import scripting
from app.services.chat.intents import Intent, STYLES, looks_like_script, parse_llm, parse_rules
from app.services.chat.voices import VoicePick, VoiceSelector
from app.services.planning.planner import plan_scenes
from app.services.script.generator import script_from_text
from app.services.script.llm import LLMError

STAGES = ["script", "plan", "voice", "captions", "media", "compose", "check", "qa", "render", "finalize"]
INVALIDATING = {"edit_script", "shorter", "longer", "set_duration", "change_intro", "regenerate_all"}
WPM = 124
HELP = ("You can say things like: \"make it shorter\", \"make it 45 seconds\", \"change the voice to a woman\", "
        "\"replace the third image\", \"more cinematic\", \"add subtitles\", \"remove the music\", \"change the introduction\", "
        "\"regenerate everything\". Paste a new script to replace the current one. Say \"stop\" to cancel the running job.")


class ChatError(Exception):
    """A user-facing refusal (nothing was changed)."""


class ChatService:
    def __init__(self, ctx: App, llm=None):
        self.ctx = ctx
        self.db, self.pl, self.jobs = ctx.db, ctx.pipeline, ctx.jobs
        self.llm = llm if llm is not None else getattr(self.pl.scripts, "llm", None)
        self.voices = VoiceSelector(self.pl.tts)
        self._lock = threading.RLock()
        self.jobs.register("chat_action", self._job)
        prev = self.jobs.on_finish
        self.jobs.on_finish = lambda j: (prev(j) if prev else None, self._finished(j))

    # ------------------------------------------------------------------ entry points
    def start(self, text: str) -> str:
        """First message of a new conversation: create the project and queue the generation."""
        text = text.strip()
        if not text:
            raise ChatError("Paste your script or tell me what video to make.")
        script_mode = looks_like_script(text)
        if not script_mode and self.llm is None:
            raise ChatError("To write a script from a short idea I need the writing model, and it is not configured here. "
                            "Paste the script itself and I will do the rest.")
        pick = self.voices.pick(text)
        dur = min(90.0, max(10.0, round(len(text.split()) * 60 / WPM))) if script_mode else 30.0
        title = self._title(text) if script_mode else ""
        req = GenerationRequest(script_text=text if script_mode else "", topic=title if script_mode else text,
                                duration_s=dur, series_title="", language=pick.language, voice=pick.voice, tts_engine=pick.engine,
                                visual_source=VisualSource.ai, music=True, captions=False)
        pid = self.pl.create(req, title or " ".join(text.split()[:7])[:50])
        self.db.add_message(pid, "user", text)
        self.db.add_message(pid, "assistant",
                            f"Got it. I'll split this into scenes, generate the images and narration, and render the video.\n"
                            f"Voice: {pick.reason}. Tell me if you want a different one.",
                            "plan", {"voice": pick.voice, "engine": pick.engine, "language": pick.language})
        self._queue(pid, "generate", {}, "Generate the Short")
        return pid

    def _title(self, text: str) -> str:
        """A short title taken from the user's own script: the LLM names it when reachable, otherwise its main nouns."""
        if self.llm is not None:
            try:
                t = self.llm.complete("Give a 2 to 4 word title for this video script, same language, no quotes, no punctuation. "
                                      f"Script: {text[:1200]}\nTitle:").strip().splitlines()[0].strip(" \"'.")
                if 1 <= len(t.split()) <= 6:
                    return t
            except Exception:  # noqa: BLE001 - fall back to the deterministic title
                pass
        from app.services.planning import keywords as kw
        from app.services.script.generator import split_sentences
        first = " ".join(split_sentences(text)[:2])
        terms = kw.topic_terms(first)[:3]
        return " ".join(t.capitalize() for t in terms) or " ".join(text.split()[:4])

    def post(self, pid: str, text: str) -> None:
        text = text.strip()
        if not text:
            raise ChatError("Say what you'd like to change.")
        if not self.db.get_project(pid):
            raise ChatError("Unknown project")
        self.db.add_message(pid, "user", text)
        # a pasted script is never read as a command, whatever words it contains
        intent = Intent("edit_script", {"text": text}) if looks_like_script(text) else parse_rules(text)
        if intent is None:
            intent = parse_llm(text, self.llm)
        if intent is None:
            note = "" if self.llm else " (The language model is not reachable here, so I only understand the commands below.)"
            self.db.add_message(pid, "assistant", f"I'm not sure what to change.{note}\n{HELP}")
            return
        try:
            self._dispatch(pid, intent)
        except ChatError as exc:
            self.db.add_message(pid, "assistant", str(exc), "note")

    # ------------------------------------------------------------------ intent -> action
    def _dispatch(self, pid: str, it: Intent) -> None:
        k, a = it.kind, it.args
        if k == "help":
            self.db.add_message(pid, "assistant", HELP)
        elif k == "status":
            self.db.add_message(pid, "assistant", self._status_text(pid))
        elif k == "stop":
            n = self.jobs.stop_project(pid)
            for q in self.db.actions(pid, ("queued",)):
                self.db.update_action(q["id"], state="cancelled")
            self.db.add_message(pid, "assistant", "Stopped. Finished images and audio are kept; say \"retry\" to continue."
                                if n else "Nothing is running.")
        elif k == "retry":
            last = self._last_failed(pid)
            if not last:
                raise ChatError("There is no failed step to retry.")
            self._queue(pid, last["kind"], last["args"], last["summary"] or "Retry")
        elif k == "regenerate_all":
            self._queue(pid, "regenerate_all", {}, "Regenerate everything", "New images for every scene, then narration and render. Your script stays as it is.")
        elif k == "regenerate_images":
            self._queue(pid, "regenerate_all", {}, "Regenerate all images")
        elif k == "replace_image":
            n = int(a.get("scene") or 0)
            plan = self.pl.load_plan(pid)
            total = len(plan.scenes) if plan else 0
            if total and n == -1:
                n = total
            if total and not 1 <= n <= total:
                raise ChatError(f"This video has {total} scenes, so there is no scene {n}.")
            self._queue(pid, "replace_image", {"scene": n, "prompt": a.get("prompt", "")}, f"Replace image {n}",
                        f"Making a new image for scene {n} only. The other scenes and the narration are reused.")
        elif k == "change_voice":
            req = self.pl.request(pid)
            pick, why = self.voices.from_request(a.get("request", ""), req.voice, req.language)
            if pick is None:
                raise ChatError(why)
            self._queue(pid, "change_voice", {"engine": pick.engine, "voice": pick.voice}, "Change voice",
                        f"{pick.reason.capitalize()}. Re-recording the narration and re-rendering; images are reused.")
        elif k in ("set_duration", "shorter", "longer"):
            self._duration(pid, k, a)
        elif k in ("captions", "music"):
            on = bool(a.get("on", True))
            self._queue(pid, k, {"on": on}, f"{'Add' if on else 'Remove'} {'subtitles' if k == 'captions' else 'music'}",
                        "Only the video is re-rendered. Images and narration are reused.")
        elif k == "image_style":
            from app.services.media.imagegen import MODEL_STYLE_NOTE, STYLE_CHOICES
            st = a.get("style", "")
            if st not in STYLE_CHOICES:
                raise ChatError("Pick one of: " + ", ".join(STYLE_CHOICES) + ".")
            model = getattr(self.pl.s, "image_offline_model", "")
            self._queue(pid, "image_style", {"style": st}, f"Image style: {st}",
                        f"Switching images to {st} and regenerating them one by one. Narration is reused.\n" + MODEL_STYLE_NOTE.get(model, ""))
        elif k == "style":
            note = (a.get("note") or STYLES.get(a.get("word", ""), "")).strip()
            if not note:
                raise ChatError("Describe the look you want, for example \"more cinematic\" or \"warmer colours\".")
            self._queue(pid, "style", {"note": note}, f"Restyle images: {a.get('word') or note[:30]}",
                        f"Regenerating every image with: {note}. Narration is reused.")
        elif k == "change_intro":
            text = (a.get("text") or "").strip()
            if not text and self.llm is None:
                raise ChatError("Tell me the new opening line (for example: change the introduction to \"Here is what happened.\"). "
                                "I can only write one for you when the language model is reachable, and it is not right now.")
            self._queue(pid, "change_intro", {"text": text, "instruction": a.get("instruction", "")}, "Change the introduction",
                        "Only the first scene is redone. The rest is reused.")
        elif k == "edit_script":
            text = (a.get("text") or "").strip()
            if not text:
                raise ChatError("Paste the new script.")
            self._queue(pid, "edit_script", {"text": text}, "Apply the new script",
                        "Scenes whose text did not change keep their images and narration.")
        else:
            raise ChatError(HELP)

    def _duration(self, pid: str, kind: str, a: dict) -> None:
        plan = self.pl.load_plan(pid)
        cur = plan.duration if plan else self.pl.request(pid).duration_s
        if kind == "shorter":
            target = max(10, round(cur * 0.75))
        elif kind == "longer":
            target = min(90, round(cur * 1.3))
        else:
            target = int(a.get("seconds") or 0)
        if not 10 <= target <= 90:
            raise ChatError("Shorts here run between 10 and 90 seconds.")
        if target >= cur - 2 and kind != "longer" and kind != "set_duration":
            raise ChatError("It is already about that short.")
        if target > cur + 2 and self.llm is None:
            raise ChatError(f"Making it longer needs new script text, and the language model is not reachable right now. "
                            f"I did not change anything. I can shorten it, or you can paste a longer script.")
        if abs(target - cur) <= 2:
            raise ChatError(f"It is already about {round(cur)} seconds.")
        self._queue(pid, "duration", {"seconds": target}, f"Make it about {target}s",
                    ("Dropping the closing beats (no sentence is rewritten)" if target < cur else "Writing extra beats")
                    + f" to land near {target}s. Scenes that stay keep their images and narration.")

    # ------------------------------------------------------------------ queue
    def _queue(self, pid: str, kind: str, args: dict, summary: str, ack: str = "") -> None:
        with self._lock:
            for q in self.db.actions(pid):  # an identical request is not queued twice
                if q["kind"] == kind and q["args"] == args:
                    self.db.add_message(pid, "assistant", "That is already " + ("running." if q["state"] == "running" else "queued."), "note")
                    return
            busy = self.jobs.active_jobs(pid)
            aid = self.db.add_action(pid, kind, args, summary)
            if ack:
                self.db.add_message(pid, "assistant", ack)
            if busy and kind in INVALIDATING:
                for j in busy:
                    self.jobs.cancel(j["id"])
                self.db.add_message(pid, "assistant", "I stopped the running job because this changes the script. Anything already made is kept.", "note")
            elif busy:
                self.db.add_message(pid, "assistant", "I'm still working on the current step. I'll do that next.", "note")
        self.drain(pid)

    def drain(self, pid: str) -> None:
        with self._lock:
            if self.jobs.active_jobs(pid):
                return
            queued = self.db.actions(pid, ("queued",))
            if not queued:
                return
            act = queued[0]
            jid = self.jobs.submit(pid, "chat_action", {"project_id": pid, "action_id": act["id"]}, max_attempts=2)
            self.db.update_action(act["id"], state="running", job_id=jid)

    def _last_failed(self, pid: str) -> dict | None:
        with self.db.conn() as c:
            r = c.execute("SELECT * FROM chat_actions WHERE project_id=? AND state!='queued' ORDER BY id DESC LIMIT 1", (pid,)).fetchone()
        if not r or r["state"] not in ("failed", "cancelled"):
            return None
        d = dict(r)
        d["args"] = json.loads(d["args"] or "{}")
        return d

    # ------------------------------------------------------------------ job side
    def _job(self, params: dict, ctx: JobContext) -> None:
        act = self.db.get_action(params["action_id"])
        if not act:
            raise RuntimeError("action vanished")
        self.execute(params["project_id"], act["kind"], act["args"], ctx)

    def _finished(self, job: dict) -> None:
        if job["kind"] != "chat_action":
            return
        params = json.loads(job["params"] or "{}")
        pid, aid = job["project_id"], params.get("action_id")
        if not self.db.get_project(pid):
            return
        if job["status"] == "done":
            self.db.update_action(aid, state="done")
            self.db.add_message(pid, "assistant", "Your Short is ready.", "result", self.result(pid))
        elif job["status"] == "failed":
            self.db.update_action(aid, state="failed")
            self.db.add_message(pid, "assistant",
                                f"That step failed: {job['error']}\nWhat was already made is kept. Say \"retry\" to continue from there.", "error")
        else:
            self.db.update_action(aid, state="cancelled")
        self.drain(pid)

    def _save_req(self, pid: str, req: GenerationRequest) -> None:
        self.db.update_project(pid, request=req.model_dump(mode="json"))

    def _ensure_prepared(self, pid: str, ctx: JobContext) -> ScenePlan:
        plan = self.pl.load_plan(pid)
        if plan is None or any(s.media is None and s.layout in (LayoutType.photo_headline, LayoutType.stat) for s in plan.scenes):
            plan = self.pl.prepare(pid, ctx)  # resumes: the script, plan, TTS clips and finished images are reused
        return plan

    def _base_prompt(self, sc) -> str:
        return sc.ai_prompt or sc.search_query or sc.headline

    def _images(self, pid: str, ctx: JobContext, only: list[str] | None = None, note: str = "", lo: float = 0.3, hi: float = 0.8) -> None:
        plan = self.pl.load_plan(pid)
        todo = [s for s in plan.scenes if s.layout in (LayoutType.photo_headline, LayoutType.stat) and (only is None or s.id in only)]
        for i, sc in enumerate(todo):
            ctx.progress("media", lo + (hi - lo) * i / max(1, len(todo)), f"image {i + 1}/{len(todo)} ({sc.id})")
            prompt = self._base_prompt(sc)
            self.pl.generate_visual(pid, sc.id, f"{prompt}, {note}" if note else prompt)
            ctx.progress("media", lo + (hi - lo) * (i + 1) / max(1, len(todo)), f"image {i + 1}/{len(todo)} ready")

    def _rebuild_script(self, pid: str, ctx: JobContext, script) -> None:
        """Save a changed script, replan, keep every asset whose scene text is unchanged, voice and fill what is new."""
        req = self.pl.request(pid)
        from app.services.pipeline import load_style
        old = self.pl.load_plan(pid)
        self.pl.save_script(pid, script)
        ctx.progress("plan", 0.2, "re-planning scenes")
        plan = plan_scenes(script, load_style(self.pl.s, req.style_profile), series_title=req.series_title)
        reused, total = scripting.carry_assets(old, plan)
        ctx.log(f"reusing {reused} of {total} scene images")
        self.pl.save_plan(pid, plan)
        plan = self.pl.voice(pid, plan, req, ctx)
        plan = self.pl.media(pid, plan, req, ctx)
        self.pl.save_plan(pid, plan)

    def execute(self, pid: str, kind: str, args: dict, ctx: JobContext) -> None:
        pl = self.pl
        if kind == "generate":
            pl.prepare(pid, ctx)
        elif kind == "regenerate_all":
            self._ensure_prepared(pid, ctx)
            self._images(pid, ctx)
        elif kind == "replace_image":
            plan = self._ensure_prepared(pid, ctx)
            sc = plan.scenes[int(args["scene"]) - 1]
            req = pl.request(pid)
            prompt = args.get("prompt") or self._base_prompt(sc)
            ctx.progress("media", 0.4, f"new image for {sc.id}")
            pl.generate_visual(pid, sc.id, f"{prompt}, {req.style_note}" if req.style_note and not args.get("prompt") else prompt)
        elif kind == "change_voice":
            self._ensure_prepared(pid, ctx)
            req = pl.request(pid).model_copy(update={"voice": args["voice"], "tts_engine": args["engine"]})
            self._save_req(pid, req)
            plan = pl.voice(pid, pl.load_plan(pid), req, ctx)
            pl.save_plan(pid, plan)
        elif kind in ("captions", "music"):
            self._ensure_prepared(pid, ctx)
            req = pl.request(pid)
            self._save_req(pid, req.model_copy(update={kind: bool(args["on"])}))
        elif kind == "image_style":
            self._ensure_prepared(pid, ctx)
            self._save_req(pid, pl.request(pid).model_copy(update={"image_style": args["style"]}))
            self._images(pid, ctx)
        elif kind == "style":
            self._ensure_prepared(pid, ctx)
            self._save_req(pid, pl.request(pid).model_copy(update={"style_note": args["note"]}))
            self._images(pid, ctx, note=args["note"])
        elif kind == "change_intro":
            self._ensure_prepared(pid, ctx)
            script = pl.load_script(pid)
            text = args.get("text") or self._llm_intro(script, args.get("instruction", ""))
            self._rebuild_script(pid, ctx, scripting.replace_hook(script, text))
        elif kind == "edit_script":
            old = pl.load_script(pid)
            new = script_from_text(args["text"], title=old.title if old else "")
            self._rebuild_script(pid, ctx, new)
        elif kind == "duration":
            plan = self._ensure_prepared(pid, ctx)
            script = pl.load_script(pid)
            target, cur = float(args["seconds"]), plan.duration
            if target < cur:
                script, dropped = scripting.shorten(script, target / cur)
                ctx.log(f"dropped {len(dropped)} closing beats")
            else:
                script = scripting.append_beats(script, self._llm_more(script, int((target - cur) * WPM / 60)))
            self._rebuild_script(pid, ctx, script)
        else:
            raise RuntimeError(f"unknown action {kind}")
        pl.render(pid, ctx)

    # ------------------------------------------------------------------ LLM-only writing (never faked)
    def _llm_intro(self, script, instruction: str) -> str:
        if self.llm is None:
            raise LLMError("language model not configured")
        out = self.llm.complete("Rewrite ONLY the opening line of this short video script as one punchy sentence in the same "
                                f"language. Instruction: {instruction}\nScript: {' '.join(script.narration)[:1500]}\nOpening line:")
        line = out.strip().strip('"').splitlines()[0].strip()
        if not line:
            raise LLMError("empty answer")
        return line

    def _llm_more(self, script, words: int) -> list[str]:
        if self.llm is None:
            raise LLMError("language model not configured")
        out = self.llm.complete(f"Continue this short video script with about {words} more words as 2-4 short sentences, same language, "
                                f"before its closing line. Script: {' '.join(script.narration)[:1500]}\nNew sentences:")
        from app.services.script.generator import split_sentences
        sents = split_sentences(out)
        if not sents:
            raise LLMError("empty answer")
        return sents

    # ------------------------------------------------------------------ state for the UI
    def result(self, pid: str) -> dict:
        p = self.db.get_project(pid)
        plan, req = self.pl.load_plan(pid), self.pl.request(pid)
        final = Path(p["dir"]) / "final.mp4"
        return {"video_url": f"/files/{pid}/final.mp4?v={int(final.stat().st_mtime)}" if final.exists() else "",
                "thumb_url": f"/files/{pid}/thumbnail.jpg" if (Path(p["dir"]) / "thumbnail.jpg").exists() else "",
                "download_url": f"/files/{pid}/final.mp4", "duration": round(plan.duration, 1) if plan else None,
                "resolution": f"{plan.width}x{plan.height}" if plan else "", "voice": f"{req.voice} ({req.tts_engine})",
                "scenes": len(plan.scenes) if plan else 0, "captions": req.captions, "music": req.music,
                "status": p["status"]}

    def _status_text(self, pid: str) -> str:
        jobs = self.jobs.active_jobs(pid)
        if not jobs:
            return "Nothing is running. " + ("The video is ready." if self.db.get_project(pid)["status"] == "done" else "")
        j = jobs[0]
        return f"Working: {j['stage']} ({round((j['progress'] or 0) * 100)}%)."

    def state(self, pid: str, after: int = 0) -> dict:
        p = self.db.get_project(pid)
        jobs = self.db.list_jobs(pid, 5)
        active = next((j for j in jobs if j["status"] in ("queued", "running")), None)
        job = active or (jobs[0] if jobs and jobs[0]["kind"] == "chat_action" else None)
        plan = self.pl.load_plan(pid)
        scenes = []
        for s in (plan.scenes if plan else []):
            scenes.append({"id": s.id, "index": s.index + 1, "narration": s.narration,
                           "image_url": f"/media/{s.media.asset_id}" if s.media and s.media.asset_id and Path(s.media.path).exists() else "",
                           "needs_image": s.layout in (LayoutType.photo_headline, LayoutType.stat)})
        cur = (job or {}).get("stage", "")
        idx = STAGES.index(cur) if cur in STAGES else -1
        stages = [{"name": n, "state": "done" if (job and job["status"] == "done") or i < idx else
                   ("failed" if job and job["status"] == "failed" else "running") if i == idx else "pending"}
                  for i, n in enumerate(STAGES)]
        script = self.pl.load_script(pid)
        return {"project": {"id": pid, "title": p["title"], "status": p["status"], "updated_at": p["updated_at"]},
                "messages": self.db.messages(pid, after),
                "job": ({"id": job["id"], "status": job["status"], "stage": job["stage"], "progress": job["progress"] or 0,
                         "attempt": job["attempts"], "error": job["error"],
                         "log": [ln for ln in (job["log"] or "").splitlines()[-6:]], "stages": stages} if job else None),
                "scenes": scenes, "queued": [{"id": q["id"], "summary": q["summary"], "state": q["state"]} for q in self.db.actions(pid)],
                "script": " ".join(script.narration) if script else "", "result": self.result(pid) if p["status"] == "done" else None}
