"""Chat orchestrator. Maps a message to an action, queues it, and runs it as a normal background job on the existing
pipeline. The browser never orchestrates: it posts messages and polls state."""
from __future__ import annotations
import contextvars
import json
import re
import threading
import time
from pathlib import Path
from hashlib import sha256

from app.context import App
from app.jobs.manager import JobContext, VIDEO_ADMISSION_PAUSED, VIDEO_SCENE_TIMEOUT
from app.schemas.models import Beat, GenerationRequest, LayoutType, ScenePlan, VisualSource
from app.services.audio.library import MusicError
from app.services.media.imagegen import offline_models_status
from app.services.chat import scripting
from app.services.chat.create_options import CreateOptions, studio_voices, transcript_voice
from app.services.chat.briefing import resolve_style, split_brief
from app.services.chat.intents import Intent, MUSIC_MOODS, STYLES, looks_like_script, parse_llm, split_compound, parse_rules, spoken_seconds
from app.services.chat.instruction import classify as classify_kind
from app.services.chat.voices import VoicePick, VoiceSelector
from app.services.media.article import find_link
from app.services.script.generator import script_from_text
from app.services.script.llm import LLMError, ask

STAGES = ["script", "plan", "voice", "captions", "media", "compose", "check", "qa", "render", "finalize"]
INVALIDATING = {"edit_script", "shorter", "longer", "set_duration", "change_intro", "regenerate_all"}
WPM = 124

# request-local: a scoped (integration) post queues draft-only edits; never shared instance state
_scoped_draft: "contextvars.ContextVar[bool]" = contextvars.ContextVar("scoped_draft", default=False)
HELP = ("Create: paste a script, tell me what video to make, or paste a news or product page link and I will build a short from it.\n"
        "Edit: \"make it shorter\", \"make it 45 seconds\", \"scene 3 should say …\", \"change the introduction\", "
        "or paste a new script.\n"
        "Look: \"more cinematic\", \"make the images cartoon\", \"replace the third image\", \"use sd-turbo for the images\", "
        "\"move scene 3 to position 1\", \"swap scenes 1 and 2\", \"add a call to action\".\n"
        "Sound: \"change the voice to a woman\", \"list voices\", \"preview voice ryan\", \"add subtitles\", "
        "\"list music\", \"use music Funkorama\", \"find music jazz\", \"remove the music\", \"turn the music down\", "
        "\"turn off sound effects\", or paste a YouTube link to use its audio.\n"
        "Colours: \"make the colours midnight\" (royal, midnight, forest, mono, or default).\n"
        "Video style: \"list styles\", \"preview <name>\", \"use the <name> style\".\n"
        "Manage: \"what's in the queue\", \"list my shorts\", \"open <name>\", \"rename this short to …\", "
        "\"duplicate this short\", \"new short about …\", \"download\", \"give me the thumbnail\", \"send me the srt\", \"delete this short\", \"undo\".\n"
        "Settings: \"show settings\", \"set default voice to en_GB-cori-medium\", \"set image model to sd-turbo\".\n"
        "Say \"stop\" to cancel the running job and \"retry\" after a failure.\n"
        "Ask: \"what voice is this?\", \"what music is this?\", \"what colours?\", \"how many scenes?\", \"what's left?\", "
        "\"show me the script\", \"what is the hook?\", \"how many words is it?\", \"give me the title and hashtags\".")

SHORT_HELP = ("Try one of these: \"make it shorter\", \"change the voice to a woman\", \"more cinematic\", "
              "\"replace the third image\", \"turn the music down\", \"scene 2 should say ...\", \"download\". "
              "Say \"help\" for everything I can do.")


class ChatError(Exception):
    """A user-facing refusal (nothing was changed)."""


def workspace_script_revision(text: str, style_id: str) -> str:
    return sha256(json.dumps([text, style_id]).encode()).hexdigest()


class ChatService:
    def __init__(self, ctx: App, llm=None):
        self.ctx = ctx
        self.db, self.pl, self.jobs = ctx.db, ctx.pipeline, ctx.jobs
        self.llm = llm if llm is not None else getattr(self.pl.scripts, "llm", None)
        self.voices = VoiceSelector(self.pl.tts)
        self._lock = threading.RLock()
        self._pending: dict[str, dict] = {}  # pid -> action waiting for the user's "yes"
        self.jobs.register("chat_action", self._job)
        prev = self.jobs.on_finish
        self.jobs.on_finish = lambda j: (prev(j) if prev else None, self._finished(j))

    # ------------------------------------------------------------------ entry points
    def start(self, text: str, mode: str = "", *, scene_visual_mode: str = "images", auto_hook: bool = True,
              options: CreateOptions | None = None, transcript_language: str | None = None) -> str:
        """First message of a new conversation: create the project and queue the generation.
        `mode` is the kind chip the user set (script | instruction | command); empty means auto-detect."""
        text = text.strip()
        if not text:
            raise ChatError("Paste your script or tell me what video to make.")
        if scene_visual_mode == "ltx_video" and not self.ctx.settings.video_generation_url:
            raise ChatError("Local LTX is not enabled; choose sliding images instead.")
        options = options or CreateOptions()
        if mode == "transcript":
            # Spoken words that sound like commands, briefs or links are still narration.
            if options.source != "chat":
                raise ChatError("Use the script or storyboard mode to narrate a transcript.")
            auto_hook = False
        else:
            link = find_link(text)
            if options.source != "chat" and (not link or not link.startswith("https://")):
                raise ChatError("Paste a public HTTPS link to a readable article or page.")
            if link and (options.source != "chat" or len(text.replace(link, " ").split()) <= 15):
                return self._start_from_link(text, link, scene_visual_mode, options=options)
            brief = split_brief(text)  # instruction block + "Script:" marker: only what follows the marker is narrated
            if brief is not None and mode != "instruction":
                return self._start_from_brief(text, brief, scene_visual_mode, auto_hook=auto_hook, options=options)
            from app.services.chat.instruction import is_instruction
            if mode == "instruction" or (not mode and is_instruction(text) and len(text.split()) >= 12):
                return self._start_from_instruction(text, scene_visual_mode, options=options)
            # short command-like texts never become projects; long pastes are scripts even if a line matches a rule
            it = parse_rules(text)
            if it is not None and len(text.split()) < 25:
                if it.kind != "new_project":
                    raise ChatError("That's something I do inside a Short — pick one of yours on the left and ask me there. "
                                    "Or paste a script (or an idea) here to make a new one.")
                # "make a new short about X" on the home chat is simply a create: use the subject as the topic
                text = (it.args.get("topic") or "").strip()
                if not text:
                    raise ChatError('Tell me the subject: "new short about the army goat".')
        script_mode = looks_like_script(text) or mode in ("script", "transcript") or (not mode and classify_kind(text) == "script")
        if not script_mode and self.llm is None:
            raise ChatError("To write a script from a short idea I need the writing model, and it is not configured here. "
                            "Paste the script itself and I will do the rest.")
        if mode == "transcript":
            try:
                pick = transcript_voice(self.pl.tts, text, transcript_language, options.voice)
            except ValueError as exc:
                raise ChatError(str(exc)) from exc
        else:
            pick = self.voices.pick(text)
        spoken = spoken_seconds(text)
        if script_mode:
            dur = min(90.0, max(10.0, round(len(text.split()) * 60 / WPM)))
        else:
            dur = float(min(90, max(10, spoken))) if spoken else 30.0
        title = self._fast_title(text)  # never the LLM here: creation must answer at once
        req = GenerationRequest(script_text=text if script_mode else "", topic=title if script_mode else text, auto_hook=auto_hook,
                                duration_s=dur, series_title="", language=pick.language, voice=pick.voice, tts_engine=pick.engine,
                                visual_source=VisualSource.ai, scene_visual_mode=scene_visual_mode, music=True, captions=False)
        req, pick = self._create_settings(req, pick, options)
        pid = self.pl.create(req, title or " ".join(text.split()[:7])[:50])
        self.db.add_message(pid, "user", text)
        self.db.add_message(pid, "assistant",
                            f"Got it. I'll split this into scenes and generate the {self._visual_label(scene_visual_mode)} and narration. "
                            f"{self._finish_note(options)}\n"
                            f"Voice: {pick.reason}. Tell me if you want a different one.",
                            "plan", {"voice": pick.voice, "engine": pick.engine, "language": pick.language})
        self._queue_creation(pid, options)
        return pid

    @staticmethod
    def _finish_note(options: CreateOptions) -> str:
        return ("You can review the storyboard before rendering." if options.finish == "storyboard"
                else "I'll render the video when the scenes are ready.")

    def _queue_creation(self, pid: str, options: CreateOptions) -> None:
        storyboard = options.finish == "storyboard"
        self._queue(pid, "generate", {"storyboard_only": True} if storyboard else {},
                    "Prepare the storyboard" if storyboard else "Generate the Short")

    def _create_settings(self, req: GenerationRequest, pick: VoicePick, options: CreateOptions):
        from app.services.media.imagegen import STYLE_CHOICES
        from app.services.styles import style_ids

        upd = {}
        if options.video_style == "auto" and req.style_profile == "reference-style" and not req.theme_preset:
            from app.services import style_reco
            entries = self._style_entries()
            if entries:
                source = " ".join((options.tone, req.topic, req.script_text[:1200], req.source_url))
                _tone, looks = style_reco.recommend(source, entries, None, n=1)
                if looks:
                    upd.update(style_profile=looks[0].style, theme_preset=looks[0].palette)
        elif options.video_style and options.video_style != "auto":
            if options.video_style not in style_ids(self.pl.s.root):
                raise ChatError("That video style is no longer available.")
            upd.update(style_profile=options.video_style, theme_preset="")
        if options.image_style:
            if options.image_style not in STYLE_CHOICES:
                raise ChatError("That image style is not supported.")
            upd["image_style"] = options.image_style
        if options.captions is not None:
            upd["captions"] = options.captions
        if options.voice:
            voice = studio_voices(self.pl.tts).get(options.voice)
            if voice is None:
                raise ChatError("That voice is no longer available. Refresh to see the available voices.")
            engine, name, locale = voice
            lang = locale.split("_")[0]
            pick = VoicePick(engine, name, lang, f"{name} (selected voice)")
            upd.update(voice=name, tts_engine=engine, language=lang, script_language=lang)
        if not req.script_text:
            if options.duration_s is not None:
                upd["duration_s"] = options.duration_s
            if options.tone:
                upd["script_tone"] = options.tone
        return req.model_copy(update=upd), pick

    @staticmethod
    def _visual_label(scene_visual_mode: str) -> str:
        return "LTX video clips in sequence" if scene_visual_mode == "ltx_video" else "images"

    def _brief_settings(self, brief) -> tuple[dict, list[str]]:
        """GenerationRequest updates and the lines that tell the user what was applied, for an instruction block."""
        from app.services import style_reco
        upd: dict = {}
        said: list[str] = []
        entries = self._style_entries()
        sid, why = resolve_style(brief.style, entries) if brief.style else ("", "")
        if sid:
            upd["style_profile"] = sid
            said.append(f"Style: {next(e.name for e in entries if e.id == sid)}")
        elif brief.style or brief.tone:
            # unknown style name or only a tone given: the tone-based recommendation, no model call on the request path
            try:
                _tr, looks = style_reco.recommend(" ".join([brief.tone, brief.style, brief.script[:600]]), entries, None, n=1)
                lk = looks[0]
                upd["style_profile"], upd["theme_preset"] = lk.style, lk.palette
                said.append(("Style: " + (f'{why}, so I picked ' if why else "picked ")) + f"{lk.describe()} from the tone")
            except Exception:  # noqa: BLE001 - a recommender problem must never block creating the short
                if why:
                    said.append(f"Style: {why}; kept the default look")
        if brief.captions is not None:
            upd["captions"] = brief.captions
            said.append("Captions: " + ("on" if brief.captions else "off"))
        return upd, said

    def _start_from_brief(self, text: str, brief, scene_visual_mode: str = "images", *, auto_hook: bool = True,
                          options: CreateOptions) -> str:
        script = brief.script
        pick = self.voices.pick(script)
        if brief.seconds:
            dur = float(min(90, max(10, brief.seconds)))
        else:
            dur = min(90.0, max(10.0, round(len(script.split()) * 60 / WPM)))
        upd, said = self._brief_settings(brief)
        title = self._fast_title(script)  # from the script, never from the instructions
        req = GenerationRequest(script_text=script, topic=title, duration_s=dur, series_title="", language=pick.language, auto_hook=auto_hook,
                                voice=pick.voice, tts_engine=pick.engine, visual_source=VisualSource.ai, scene_visual_mode=scene_visual_mode, music=True, captions=False)
        req, pick = self._create_settings(req.model_copy(update=upd), pick, options)
        pid = self.pl.create(req, title or " ".join(script.split()[:7])[:50])
        self.db.add_message(pid, "user", text)
        applied = ("\nFrom your instructions: " + "; ".join(said) + ".") if said else ""
        self.db.add_message(pid, "assistant",
                            "Got it. Only the text after \"Script:\" is used as your script; your instructions are not read aloud."
                            f"{applied}\nI'll split this into scenes and generate the {self._visual_label(scene_visual_mode)} and narration. "
                            f"{self._finish_note(options)}\n"
                            f"Voice: {pick.reason}. Tell me if you want a different one.",
                            "plan", {"voice": pick.voice, "engine": pick.engine, "language": pick.language})
        self._queue_creation(pid, options)
        return pid

    def warm_llm(self) -> str:
        """Ping the writing model in the background so the first real call is not a cold load (a few minutes on a CPU host).
        At most one ping per 4 minutes; never blocks the caller."""
        if self.llm is None:
            return "no-llm"
        now = time.time()
        if now - getattr(self, "_warm_at", 0.0) < 240:
            return "recent"
        self._warm_at = now

        def ping() -> None:
            try:
                ask(self.llm, "Reply with the single word: ready", num_predict=8)
            except Exception:  # noqa: BLE001 - a warm-up failing is harmless; the real call reports its own error
                pass
        threading.Thread(target=ping, daemon=True, name="llm-warmup").start()
        return "started"

    def hook_options(self, text: str) -> list[str]:
        """Three opening lines for a brief (stat, question, bold claim) to pick from. Read-only: nothing is created."""
        from app.services.chat.instruction import parse_spec
        from app.services.script.generator import parse_json_block
        if self.llm is None:
            raise ChatError("I need the writing model to suggest hooks, and it is not configured here.")
        spec = parse_spec(text)
        # Plain lines, not JSON: a verbose model spends hundreds of tokens on JSON scaffolding and "thinking" around three
        # short sentences. Only the filled brief fields go in, so the prompt stays short too.
        brief = "; ".join(l for l in spec.lines() if l)[:600] or text.strip()[:300]
        prompt = (f"Brief: {brief}\n"
                  "Write exactly 3 opening lines for this short video, one per line, nothing else: no numbering, no labels, "
                  "no quotes, no blank lines. Line 1 is a surprising fact (a number only if the brief gives it or it is a famous, "
                  "well-established figure; never invent a statistic). Line 2 is a question the viewer wants answered. "
                  "Line 3 is a bold claim. Each is ONE spoken sentence under 16 words, no hashtags, no emoji, only claims you are certain of.")
        err = "I could not get hook ideas from the writing model just now. Try again in a moment."
        try:
            raw = ask(self.llm, prompt, num_predict=600)
        except (LLMError, ValueError, TypeError):
            raise ChatError(err)
        out = self._parse_hook_lines(raw)
        if not out:
            raise ChatError(err)
        return out

    @staticmethod
    def _parse_hook_lines(raw: str) -> list[str]:
        """Three hooks from plain lines. Tolerates numbering, bullets, quotes and a JSON answer from a model that ignores the format."""
        raw = (raw or "").strip()
        if raw.startswith("{") or raw.startswith("["):
            from app.services.script.generator import parse_json_block
            try:
                data = parse_json_block(raw)
                items = data.get("hooks", []) if isinstance(data, dict) else data
                return [str(h).strip() for h in items if str(h).strip()][:3]
            except (ValueError, TypeError, KeyError):
                pass
        out = []
        for line in raw.splitlines():
            line = re.sub(r"^\s*(?:[-*\u2022]+|\(?\d{1,2}[.):])\s*", "", line)
            line = re.sub(r"^(?:hook|line)\s*\d\s*[:.-]\s*", "", line, flags=re.I).strip().strip('"\u201c\u201d\'').strip()
            if len(line.split()) >= 3:
                out.append(line)
        return out[:3]

    def _start_from_instruction(self, text: str, scene_visual_mode: str = "images", *, options: CreateOptions) -> str:
        """A brief ("Make a 45-second ... Tone: punchy ...") becomes a structured spec; the writing model fills the gaps and writes the script."""
        from app.services.chat.instruction import parse_spec, platform_warning
        if self.llm is None:
            raise ChatError("To write a script from your instructions I need the writing model, and it is not configured here. "
                            "Paste the script itself (or put it after a \"Script:\" line) and I will do the rest.")
        spec = parse_spec(text)
        pick = self.voices.pick(f"{spec.topic} {spec.tone}")
        dur = float(min(90, max(10, spec.seconds))) if spec.seconds else 30.0
        title = self._fast_title(spec.topic or text)
        req = GenerationRequest(topic=spec.topic or text[:200], brief=spec.as_dict(), duration_s=dur, series_title="", language=pick.language,
                                voice=pick.voice, tts_engine=pick.engine, visual_source=VisualSource.ai, scene_visual_mode=scene_visual_mode,
                                music=True if spec.music is None else spec.music,
                                captions=False if spec.captions is None else spec.captions)
        req, pick = self._create_settings(req, pick, options)
        pid = self.pl.create(req, title or " ".join((spec.topic or text).split()[:7])[:50])
        self.db.add_message(pid, "user", text)
        if options.tone:
            spec.tone = options.tone
        if options.duration_s is not None:
            spec.seconds = options.duration_s
            spec.gaps = [gap for gap in spec.gaps if gap != "seconds"]
        got = spec.lines()
        warn = platform_warning(spec)
        fill = (" I will decide " + ", ".join(g.replace("_", " ") for g in spec.gaps if g != "seconds") + " myself.") if [g for g in spec.gaps if g != "seconds"] else ""
        self.db.add_message(pid, "assistant",
                            "Got it, I read this as instructions, not a finished script, so I will write the script from them."
                            + (("\nI understood: " + "; ".join(got) + ".") if got else "") + fill
                            + (f"\n{warn}" if warn else "")
                            + f"\n{self._finish_note(options)}\nVoice: {pick.reason}. Tell me if you want a different one.",
                            "plan", {"voice": pick.voice, "engine": pick.engine, "language": pick.language, "kind": "instruction"})
        self._queue_creation(pid, options)
        return pid

    def _start_from_link(self, text: str, link: str, scene_visual_mode: str = "images", *, options: CreateOptions) -> str:
        """A news article or product link (plus at most a few words of instruction) becomes a short built from that page:
        the script is written from the page text and the scenes use the page's own pictures first."""
        if self.llm is None:
            raise ChatError("To write a short from a link I need the writing model, and it is not configured here. "
                            "Paste the text of the article and I will do the rest.")
        from urllib.parse import urlparse
        host = (urlparse(link).hostname or "link").removeprefix("www.")
        slug = (urlparse(link).path.rstrip("/").rsplit("/", 1)[-1] or host).rsplit(".", 1)[0]
        title = " ".join(w for w in re.split(r"[-_]+", slug) if not w.isdigit())[:40].strip().title() or host
        note = text.replace(link, " ").strip()
        pick = self.voices.pick(f"{title} {note}")
        req = GenerationRequest(topic=note if len(note.split()) >= 3 else "", source_url=link, duration_s=30.0, series_title="",
                                language=pick.language, voice=pick.voice, tts_engine=pick.engine,
                                visual_source=VisualSource.ai, scene_visual_mode=scene_visual_mode, music=True, captions=False)
        req, pick = self._create_settings(req, pick, options)
        pid = self.pl.create(req, title)
        self.db.add_message(pid, "user", text)
        visuals = "muted LTX video clips" if scene_visual_mode == "ltx_video" else "the page's own pictures where they fit"
        self.db.add_message(pid, "assistant",
                            f"Got it. I'll read the page on {host}, write the script from it, and build the short with "
                            f"{visuals}. {self._finish_note(options)}\nVoice: {pick.reason}. Tell me if you want a different one.",
                            "plan", {"voice": pick.voice, "engine": pick.engine, "language": pick.language})
        self._queue_creation(pid, options)
        return pid

    def _fast_title(self, text: str) -> str:
        """Deterministic title from the script's main nouns: used at creation so the answer is instant."""
        from app.services.planning import keywords as kw
        from app.services.script.generator import split_sentences
        first = " ".join(split_sentences(text)[:2])
        terms = kw.topic_terms(first)[:3]
        return " ".join(t.capitalize() for t in terms) or " ".join(text.split()[:4])

    def _refine_title(self, pid: str) -> None:
        """A better title from the writing model, once the script exists. Runs inside the job, never on the request path."""
        if self.llm is None:
            return
        script = self.pl.load_script(pid)
        if not script or not script.narration:
            return
        try:
            p = self.db.get_project(pid)
            if p and p["title_locked"]:
                return  # the user renamed it themselves: keep their title
            t = self._title(" ".join(script.narration))
            if t:
                self.db.update_project(pid, title=t)
        except Exception:  # noqa: BLE001 - a nicer title is not worth failing the job
            pass

    def _title(self, text: str) -> str:
        """A short title taken from the user's own script: the LLM names it when reachable, otherwise its main nouns."""
        if self.llm is not None:
            try:
                t = ask(self.llm, "Give a 2 to 4 word title for this video script, same language, no quotes, no punctuation. "
                                      f"Script: {text[:1200]}\nTitle:", num_predict=40).strip().splitlines()[0].strip(" \"'.")
                if 1 <= len(t.split()) <= 6:
                    return t
            except Exception:  # noqa: BLE001 - fall back to the deterministic title
                pass
        from app.services.planning import keywords as kw
        from app.services.script.generator import split_sentences
        first = " ".join(split_sentences(text)[:2])
        terms = kw.topic_terms(first)[:3]
        return " ".join(t.capitalize() for t in terms) or " ".join(text.split()[:4])

    def post(self, pid: str, text: str, allowed: set | None = None) -> str | None:
        """Scoped callers (allowed set, e.g. the server-to-server integration) get project-local edits
        only, and their edits are draft-only: nothing renders until an explicit render request.
        The browser chat keeps its original edit-then-render behaviour. The flag is request-local
        (contextvar), so a browser post and an integration post can never interfere."""
        token = _scoped_draft.set(allowed is not None)
        try:
            return self._post_impl(pid, text, allowed)
        finally:
            _scoped_draft.reset(token)

    def _post_impl(self, pid: str, text: str, allowed: set | None = None) -> str | None:
        text = text.strip()
        if not text:
            raise ChatError("Say what you'd like to change.")
        project = self.db.get_project(pid)
        if not project:
            raise ChatError("Unknown project")
        if project.get("owner") and allowed is None:
            raise ChatError("This project is read-only here. Make changes in Trending Shorts Studio.")
        self.db.add_message(pid, "user", text)
        pend = self._pending.pop(pid, None)
        if pend is not None and allowed is not None and pend.get("kind") not in allowed:
            self.db.add_message(pid, "assistant", "That action isn't available through this channel.", "note")
            pend = None
        if pend is None and re.fullmatch(r"(yes|y|yeah|yep|sure|confirm|ok|okay|do it|yes please|yep do it|go ahead)[.!]?", " ".join(text.lower().split())):
            self.db.add_message(pid, "assistant", "Nothing needs confirming right now.", "note")
            return
        if pend is None and re.fullmatch(r"(no|nope|nah|cancel|never ?mind|don'?t|forget it|leave it|no thanks?)[.!]?", " ".join(text.lower().split())):
            self.db.add_message(pid, "assistant", "Nothing needs cancelling right now.", "note")
            return
        if pend is not None:
            if re.fullmatch(r"(yes|y|yeah|yep|sure|confirm|ok|okay|do it|yes please|yep do it|delete it|yes delete it|go ahead)[.!]?", " ".join(text.lower().split())):
                if pend["kind"] == "delete_project":
                    self._delete_confirmed(pid)
                else:
                    self._queue(pid, pend["kind"], pend["args"], pend["summary"], pend["ack"])
                return
            self.db.add_message(pid, "assistant", "Cancelled — nothing changed.", "note")
            # a bare cancel word answers the confirmation; it is not a new message to classify
            if re.fullmatch(r"(no|nope|nah|cancel|never ?mind|don'?t|forget it|leave it|no thanks?)[.!]?",
                            " ".join(text.lower().split())):
                return
        # a pasted script is never read as a command, whatever words it contains
        brief = split_brief(text)
        if brief is not None:  # instructions + "Script:" inside a Short: narrate only the script, apply the settings
            upd, said = self._brief_settings(brief)
            if upd:
                self._save_req(pid, self.pl.request(pid).model_copy(update=upd))
            if said:
                self.db.add_message(pid, "assistant", "From your instructions: " + "; ".join(said) + ". Only the text after \"Script:\" is narrated.", "note")
            intent = Intent("edit_script", {"text": brief.script})
        else:
            multi = None if looks_like_script(text) else split_compound(text)
            if multi:  # several changes in one message: do every one, in the order given, and say so
                if allowed is not None:
                    blocked = [c for c, it in multi if it.kind not in allowed]
                    multi = [(c, it) for c, it in multi if it.kind in allowed]
                    if blocked:
                        self.db.add_message(pid, "assistant",
                                            "Not available through this channel: " + "; ".join(blocked) + ".", "note")
                    if not multi:
                        return None
                self.db.add_message(pid, "assistant", f"That is {len(multi)} changes; I'll do them in order: "
                                    + "; ".join(c for c, _i in multi) + ".", "note")
                skipped = []
                for clause, it in multi:
                    try:
                        self._dispatch(pid, it)
                    except ChatError as exc:
                        skipped.append(clause)
                        self.db.add_message(pid, "assistant", f'"{clause}": {exc}', "note")
                if skipped:
                    self.db.add_message(pid, "assistant", "Not done: " + "; ".join(skipped) + ". Say each one again on its own.", "note")
                return None
            intent = Intent("edit_script", {"text": text}) if looks_like_script(text) else parse_rules(text)
        if intent is None:
            intent = parse_llm(text, self.llm)
        if intent is None:
            note = "" if self.llm else " (The language model is not reachable here, so I only understand the commands below.)"
            self.db.add_message(pid, "assistant", f"I didn't catch what to change.{note}\n{SHORT_HELP}")
            return
        try:
            if allowed is not None and intent.kind not in allowed:
                self.db.add_message(pid, "assistant",
                                    "That action isn't available through this channel. I can edit this short's script, "
                                    "scenes, voice, images, music and style.", "note")
                return None
            return self._dispatch(pid, intent)
        except ChatError as exc:
            self.db.add_message(pid, "assistant", str(exc), "note")
        return None

    # ------------------------------------------------------------------ intent -> action
    def _dispatch(self, pid: str, it: Intent) -> str | None:
        k, a = it.kind, it.args
        if k == "help":
            self.db.add_message(pid, "assistant", HELP)
        elif k == "smalltalk":
            tone = a.get("tone")
            if tone == "greeting":
                msg = "Hi! Tell me what short to make, or ask me to change this one."
            elif tone == "thanks":
                msg = "You're welcome! Anything else you'd like changed?"
            else:
                msg = "Got it — what next?"
            self.db.add_message(pid, "assistant", msg)
        elif k == "clarify_edit":
            self.db.add_message(pid, "assistant",
                                "Happy to — what should I change? For example: \"make it shorter\", \"change the voice\", "
                                "\"replace the second image\", or \"make the colours midnight\".")
        elif k == "status":
            self.db.add_message(pid, "assistant", self._status_text(pid))
        elif k == "stop":
            n = self.jobs.stop_project(pid)
            queued = self.db.actions(pid, ("queued",))
            for q in queued:
                self.db.update_action(q["id"], state="cancelled")
            running = [j for j in self.jobs.active_jobs(pid) if j["status"] == "running"]
            if running:
                msg = ("Stopping. Waiting for the current step to finish (an image can take up to 4 minutes on the slow server). "
                       "Finished images and audio are kept; say \"retry\" to continue once it has stopped.")
            elif n:
                msg = "Stopped. Finished images and audio are kept; say \"retry\" to continue."
            elif queued:
                msg = f"Cancelled {len(queued)} queued change{'s' if len(queued) != 1 else ''}. Nothing is running."
            else:
                msg = "Nothing is running."
            self.db.add_message(pid, "assistant", msg)
        elif k == "retry":
            last = self._last_failed(pid)
            if not last:
                raise ChatError("There is no failed step to retry.")
            self._queue(pid, last["kind"], last["args"], last["summary"] or "Retry")
        elif k == "regenerate_all":
            self._pending[pid] = {"kind": "regenerate_all", "args": {}, "summary": "Regenerate everything",
                                  "ack": "New images for every scene, then narration and render. Your script stays as it is."}
            self.db.add_message(pid, "assistant",
                                "Regenerate every image and re-render? The current images are replaced (the script stays). Say \"yes\" to confirm.")
        elif k == "delete_project":
            self._pending[pid] = {"kind": "delete_project"}
            self.db.add_message(pid, "assistant",
                                f'Delete "{self.db.get_project(pid)["title"] or "Untitled"}" for good — project, images and video are removed? '
                                'Say "yes" to confirm.')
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
        elif k == "undo":
            snap = self.pl.undo_info(pid)
            if not snap:
                raise ChatError(
                    "Nothing I can undo. I remember the most recent change to the images, music, colours, volume "
                    "or scene order; voice and script edits can't be undone, and anything older is already replaced.")
            self._queue(pid, "undo", {}, "Undo the last change",
                        f"Undoing the last change ({snap['label']}) and re-rendering. Say \"undo\" again to re-do it.")
        elif k == "scene_move":
            plan = self.pl.load_plan(pid)
            total = len(plan.scenes) if plan else 0
            src, dst = int(a.get("scene") or 0), int(a.get("to") or 0)
            if src == -1:
                src = total
            if dst == -1:
                dst = total
            if not 1 <= src <= total or not 1 <= dst <= total:
                raise ChatError(f'This video has {total} scenes - which ones? For example: "move scene 2 to position 1" or "swap scenes 1 and 3".')
            if src == dst:
                self.db.add_message(pid, "assistant", f"Scene {src} is already in position {dst}.")
                return None
            if a.get("swap"):
                self._queue(pid, "scene_move", {"scene": src, "to": dst, "swap": True}, f"Swap scenes {src} and {dst}",
                            f"Swapping scenes {src} and {dst} and re-rendering. Images and narration move with the scenes.")
            else:
                self._queue(pid, "scene_move", {"scene": src, "to": dst}, f"Move scene {src} to position {dst}",
                            f"Moving scene {src} to position {dst} and re-rendering. Images and narration move with the scene.")
        elif k == "rename":
            title = re.sub(r"\s+", " ", str(a.get("title") or "").strip().strip("\"'")).strip()
            if not title:
                raise ChatError("Rename it to what?")
            script = self.pl.load_script(pid)
            if script:
                script.title = title[:100]
                self.pl.save_script(pid, script)
            self.db.update_project(pid, title=title[:100], title_locked=1)  # the row drives every list; the lock keeps title-refine away
            self.db.add_message(pid, "assistant", f'Renamed to "{title[:100]}".')
        elif k == "scene_say":
            n = int(a.get("scene") or 0)
            text = str(a.get("text") or "").strip()
            script = self.pl.load_script(pid)
            total = len(script.narration) if script else 0
            if total and n == -1:
                n = total
            if not script or not 1 <= n <= total:
                raise ChatError(f"This video has {total} scenes, so there is no scene {n}.")
            if not text:
                raise ChatError(f"What should scene {n} say?")
            self._queue(pid, "scene_say", {"scene": n, "text": text}, f"Rewrite scene {n}",
                        f"Rewriting scene {n} only. Its line, image and narration are redone; every other scene is reused.")
        elif k == "scene_remove":
            plan = self.pl.load_plan(pid)
            total = len(plan.scenes) if plan else 0
            n = int(a.get("scene") or 0)
            if n == -1:
                n = total
            if not 1 <= n <= total:
                raise ChatError(f"This video has {total} scenes, so there is no scene {n}.")
            if total <= 1:
                raise ChatError("That is the only scene - a short needs at least one. Delete the short instead?")
            line = (plan.scenes[n - 1].narration or "").strip()
            snippet = (line[:60] + "…") if len(line) > 60 else line
            self._pending[pid] = {"kind": "scene_remove", "args": {"scene": n}, "summary": f"Remove scene {n}",
                                  "ack": f"Removing scene {n} and re-rendering. The other scenes, their images and the music stay."}
            self.db.add_message(pid, "assistant",
                                f'Remove scene {n} ("{snippet}") for good? The video is re-rendered without it. Say "yes" to confirm.')
        elif k == "scene_add":
            text = str(a.get("text") or "").strip()
            if not text:
                raise ChatError('What should the new scene say? For example: "add a scene saying the aurora dances over the ice".')
            plan = self.pl.load_plan(pid)
            total = len(plan.scenes) if plan else 0
            after = int(a.get("after") or 0)
            if after == -1:
                after = total
            if after > total:
                raise ChatError(f"This video has {total} scenes - say \"after scene {total}\" or leave it at the end.")
            where = f"after scene {after}" if after else "at the end"
            self._queue(pid, "scene_add", {"text": text, "after": after}, "Add a scene",
                        f'Adding a scene {where}: "{text[:60]}". Its line, narration and image are made; every other scene is reused.')
        elif k == "revoice":
            req = self.pl.request(pid)
            self._queue(pid, "revoice", {}, "Re-record the narration",
                        f"Re-recording the narration with the same voice ({req.voice}) and re-rendering. Images are reused.")
        elif k == "queue":
            self.db.add_message(pid, "assistant", self._queue_text())
        elif k == "list_projects":
            self._reply_projects(pid)
        elif k == "open_project":
            return self._open(pid, a.get("title", ""))
        elif k == "download":
            self._download(pid)
        elif k == "files":
            self._files(pid, str(a.get("which") or ""))
        elif k == "duplicate":
            self._duplicate(pid)
        elif k == "new_project":
            topic = str(a.get("topic") or "").strip()
            if not topic:
                self.db.add_message(pid, "assistant",
                                    'Tell me the subject: "new short about the army goat". I will make it a separate short with its own chat.')
                return None
            try:
                new_pid = self.start(topic)
            except ChatError:
                raise ChatError("I need the writing model to turn an idea into a script, and it is not reachable right now. "
                                "Open the home chat and paste a finished script there to start a new short.") from None
            p = self.db.get_project(new_pid)
            title = (p["title"] or "Untitled") if p else "Untitled"
            self.db.add_message(pid, "assistant",
                                f'Started "{title}" as a new short - it is generating in the background. Opening its chat; this one stays as it is.',
                                "text", {"links": [{"label": f'Open "{title}"', "url": f"/chat/{new_pid}"}]})
            return f"/chat/{new_pid}"  # one-off redirect, like "open <name>"
        elif k == "list_voices":
            self._reply_voices(pid)
        elif k == "upload_voice":
            self._upload_voice(pid)
        elif k == "preview_voice":
            self._preview_voice(pid, a.get("request", ""))
        elif k == "music_list":
            self._reply_tracks(pid)
        elif k == "music_search":
            self._music_search(pid, a.get("query", ""))
        elif k == "music_youtube":
            try:
                track = self.pl.music.add_from_youtube_video(str(a.get("video_id") or ""))
            except MusicError as exc:
                raise ChatError(f"I could not use that YouTube link: {exc}") from exc
            note = (" It came from a pasted YouTube link, not the Audio Library: use it only if the video is yours "
                    "or its licence allows reuse.")
            self._queue(pid, "music_pick", {"track": track["id"], "title": track["title"], "download": False},
                        f"Music: {track['title'][:40]}",
                        f"Setting the music to \"{track['title']}\" from your YouTube link and re-rendering. "
                        f"Images and narration are reused.{note}")
        elif k == "music_mood":
            self._music_mood(pid, str(a.get("mood") or ""))
        elif k == "music_pick":
            track = self._resolve_track(a.get("title", ""))
            dl = not any(m["id"] == track["id"] for m in self.pl.music.list())
            note = "" if track.get("licence_status") == "user-verified" else " It is unverified: check its licence in YouTube Studio before publishing."
            self._queue(pid, "music_pick", {"track": track["id"], "title": track["title"], "download": dl},
                        f"Music: {track['title'][:40]}",
                        f"Setting the music to \"{track['title']}\" and re-rendering. Images and narration are reused.{note}")
        elif k == "image_model":
            model = str(a.get("model") or "")
            req = self.pl.request(pid)
            cur = req.image_model or self.pl.s.image_offline_model
            if model == cur:
                self.db.add_message(pid, "assistant",
                                    f"This short already uses {model} for its images. Say \"regenerate the images\" to remake them.")
                return None
            installed = {}
            try:
                installed = {m["id"]: bool(m.get("installed")) for m in offline_models_status(self.pl.s)}
            except Exception:  # noqa: BLE001 - a status hiccup should not break chat
                pass
            if installed and not installed.get(model):
                have = ", ".join(sorted(mid for mid, ok in installed.items() if ok)) or "none"
                raise ChatError(
                    f"{model} is not installed on the server (installed: {have}). "
                    f'I kept {cur}. Ask Stefan to run `shorts-studio fetch-offline-images`, or say "use {cur} for the images".')
            self._queue(pid, "image_model", {"model": model}, f"Image model: {model}",
                        f"Switching this short's images to {model} and regenerating them. The script, voice and music stay as they are. "
                        "This short remembers the choice; \"set image model to <name>\" changes the global default for new shorts.")
        elif k == "settings_show":
            self.db.add_message(pid, "assistant", self._settings_text(), "text",
                                {"links": [{"label": "Open Settings", "url": "/settings"}]})
        elif k == "settings_set":
            self._settings_set(pid, a.get("key", ""), a.get("value", ""))
        elif k == "voice_speed":
            req = self.pl.request(pid)
            cur = round(float(req.voice_speed), 2)
            value, direction = a.get("value"), str(a.get("direction") or "")
            if value is None and not direction:
                self.db.add_message(pid, "assistant",
                                    f"The narration speed is {int(round(cur * 100))}%. Say \"slower narration\", "
                                    f"\"make the voice faster\" or \"set narration speed to 1.2\".")
                return None
            if value is not None:
                new = max(0.5, min(2.0, round(float(value), 2)))
            elif direction == "down":
                new = max(0.5, round(cur - 0.15, 2))
            else:
                new = min(2.0, round(cur + 0.15, 2))
            if new == cur:
                edge = " - that is as slow as I go (50%)." if direction == "down" else \
                       " - that is as fast as I go (200%)." if direction == "up" else "."
                raise ChatError(f"The narration is already at {int(round(cur * 100))}% speed{edge}")
            self._queue(pid, "voice_speed", {"speed": new}, f"Narration speed: {int(round(new * 100))}%",
                        f"Narration speed {int(round(cur * 100))}% to {int(round(new * 100))}%. "
                        "Re-recording the narration and re-rendering; the images are reused.")
        elif k == "change_voice":
            req = self.pl.request(pid)
            pick, why = self.voices.from_request(a.get("request", ""), req.voice, req.language)
            if pick is None:
                raise ChatError(why)
            if _scoped_draft.get():
                from app.services.voice.piper_catalog import PIPER_VOICES
                if (pick.engine != "kokoro" or pick.voice not in self.pl.tts.voices("kokoro")) and (
                    pick.engine != "piper" or pick.voice not in PIPER_VOICES
                ):
                    raise ChatError("Choose a public Piper or Kokoro voice for this Short.")
            self._queue(pid, "change_voice", {"engine": pick.engine, "voice": pick.voice}, "Change voice",
                        f"{pick.reason.capitalize()}. Re-recording the narration and re-rendering; images are reused.")
        elif k in ("set_duration", "shorter", "longer"):
            self._duration(pid, k, a)
        elif k == "video_style_preview":
            self.db.add_message(pid, "assistant", self._style_preview_text(str(a.get("id") or "")))
        elif k == "video_style":
            sid = str(a.get("id") or "")
            from app.services.styles import get_entry, style_ids
            try:
                entry = get_entry(self.pl.s.root, sid) if sid else None
            except ValueError:
                entry = None
            if entry is None:
                raise ChatError(f'I don\'t have a video style called "{a.get("name") or sid}". Say "list styles" to see them.')
            if self.pl.request(pid).style_profile == entry.id:
                self.db.add_message(pid, "assistant", f"This short already uses the {entry.name} style.")
                return
            self._queue(pid, "video_style", {"id": entry.id}, f"Video style: {entry.name}",
                        f"Switching to the {entry.name} style, with that style's own colours. Re-rendering with the same script, narration and images.")
        elif k == "look":
            self._look(pid, a)
        elif k == "colours":
            preset = a.get("preset", "")
            if preset not in ("", "royal", "midnight", "forest", "mono"):
                raise ChatError('Pick a palette: royal, midnight, forest, mono, or "default colours".')
            name = preset or "the style default"
            self._queue(pid, "colours", {"preset": preset}, "Change video colours",
                        f"Video colours: {name}. Re-rendering with the same images and narration.")
        elif k in ("captions", "music", "sfx"):
            on = bool(a.get("on", True))
            label = {"captions": "subtitles", "music": "music", "sfx": "sound effects"}[k]
            req = self.pl.request(pid)
            if {"captions": req.captions, "music": req.music, "sfx": req.sfx}[k] == on:
                # already in the desired state: say so instead of burning a no-op re-render
                verb = "is" if k == "music" else "are"
                back = {"captions": 'Say "remove the subtitles" to turn them off.' if on else 'Say "add subtitles" to turn them on.',
                        "music": 'Say "no music" to turn it off.' if on else 'Say "add music" to turn it on.',
                        "sfx": 'Say "turn off the sound effects" to turn them off.' if on else 'Say "turn on the sound effects" to turn them on.'}[k]
                self.db.add_message(pid, "assistant", f"{label.capitalize()} {verb} already {'on' if on else 'off'}. {back}")
            else:
                self._queue(pid, k, {"on": on}, f"{'Add' if on else 'Remove'} {label}",
                            "Only the video is re-rendered. Images and narration are reused.")
        elif k == "music_volume":
            req = self.pl.request(pid)
            if not req.music:
                raise ChatError('The music is off. Say "add music" to turn it on first.')
            cur = round(float(req.music_volume), 2)
            value, direction = a.get("value"), str(a.get("direction") or "")
            if value is None and not direction:
                self.db.add_message(pid, "assistant",
                                    f"The music volume is {int(round(cur * 100))}%. Say \"turn the music down\", \"louder music\" "
                                    f"or \"set music volume to 40%\".")
                return None
            if value is not None:
                new = max(0.0, min(1.0, round(float(value), 2)))
            elif direction == "up":
                new = min(1.0, round(cur + 0.2, 2))
            else:
                new = max(0.05, round(cur - 0.2, 2))
            if new == cur:
                raise ChatError(f"The music volume is already {int(round(cur * 100))}%.")
            self._queue(pid, "music_volume", {"volume": new}, f"Music volume: {int(round(new * 100))}%",
                        f"Music volume {int(round(cur * 100))}% to {int(round(new * 100))}%. "
                        "Only the video is re-rendered; images and narration are reused.")
        elif k == "library_asset":
            plan = self.pl.load_plan(pid)
            total = len(plan.scenes) if plan else 0
            n = int(a.get("scene") or 0)
            if total and n == -1:
                n = total
            if not 1 <= n <= total:
                raise ChatError(f'Which scene? This video has {total} scenes: "use the library photo of <what> for scene <n>".')
            aid = str(a.get("asset_id") or "").strip()
            query = str(a.get("query") or "").strip()
            if not aid and not query:
                raise ChatError("Describe the library image, for example: \"use the library photo of the goat for scene 2\".")
            if aid:
                asset = self.pl.lib.get(aid)
                if not asset:
                    raise ChatError("That library image is gone - pick another, or describe what to generate.")
                title = asset["title"] or aid
            else:
                try:
                    hits = self.pl.lib.search(query, limit=4)
                except Exception:  # noqa: BLE001 - a library hiccup should not break chat
                    hits = []
                if not hits:
                    raise ChatError(f'No library image matches "{query}". Say "replace image {n} with {query}" and I will generate one.')
                if len(hits) > 1 and hits[0][0] < 2 * hits[1][0]:
                    self.db.add_message(pid, "assistant",
                                        f"A few library images match \"{query}\" - tap one for scene {n}, or say "
                                        f"\"replace image {n} with {query}\" to generate a new one.",
                                        "text", {"links": [{"label": (h[1]["title"] or h[1]["id"])[:36],
                                                            "fill": f"use library image {h[1]['id']} for scene {n}"} for h in hits]})
                    return None
                aid, title = hits[0][1]["id"], (hits[0][1]["title"] or hits[0][1]["id"])
            self._queue(pid, "library_asset", {"scene": n, "asset_id": aid}, f"Scene {n}: library image",
                        f"Scene {n} will use \"{title}\" from your library. The video is re-rendered; every other scene is reused.")
        elif k == "library_info":
            try:
                n = len(self.pl.lib.all())
            except Exception:  # noqa: BLE001 - a library hiccup should not break chat
                n = None
            msg = f"Your library has {n} image{'s' if n != 1 else ''}." if n is not None else "I couldn't read the library just now."
            self.db.add_message(pid, "assistant", msg, "text", {"links": [{"label": "Open the library", "url": "/library"}]})
        elif k == "image_style":
            from app.services.media.imagegen import MODEL_STYLE_NOTE, STYLE_CHOICES
            st = a.get("style", "")
            if st not in STYLE_CHOICES:
                raise ChatError("Pick one of: " + ", ".join(STYLE_CHOICES) + ".")
            model = getattr(self.pl.s, "image_offline_model", "")
            self._queue(pid, "image_style", {"style": st}, f"Image style: {st}",
                        f"Switching images to {st} and regenerating them one by one. Narration is reused.\n" + MODEL_STYLE_NOTE.get(model, ""))
        elif k == "style":
            if a.get("clear"):
                if not (self.pl.request(pid).style_note or ""):
                    raise ChatError("There's no extra style note set - the images already follow the normal look.")
                self._queue(pid, "style", {"note": ""}, "Back to the normal look",
                            "Clearing the extra style note and regenerating the images. Narration is reused.")
            else:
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
        elif k == "project_info":
            self.db.add_message(pid, "assistant",
                                self._project_info(pid, str(a.get("field") or ""), str(a.get("name") or "")))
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
        elif a.get("factor"):
            target = max(10, min(90, round(cur * float(a["factor"]))))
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
        if target < cur:
            # dry-run first: a script that is down to its core beats drops nothing, and an ack that
            # promises dropped beats followed by an identical video reads as if the command was ignored
            script = self.pl.load_script(pid)
            if plan and script and script.sections:
                _trial, dropped = scripting.shorten(script, target / cur)
                if not dropped:
                    raise ChatError("It is already down to its core beats - the hook and the closing line stay, "
                                    "so there is nothing to drop. Paste a shorter script if you want it tighter.")
                note = f"Dropping {len(dropped)} closing beat{'s' if len(dropped) != 1 else ''} (no sentence is rewritten)"
            else:
                note = "Dropping the closing beats (no sentence is rewritten)"
        else:
            note = "Writing extra beats"
        self._queue(pid, "duration", {"seconds": target}, f"Make it about {target}s",
                    note + f" to land near {target}s. Scenes that stay keep their images and narration.")

    def _delete_confirmed(self, pid: str) -> None:
        """The user typed delete and then yes: stop its jobs, remove the folder and rows (same helper as the classic page)."""
        from app.jobs.manager import JobBusy
        from app.services.projects import DeleteRefused, delete_project
        running = [j for j in self.jobs.active_jobs(pid) if j["status"] == "running"]
        if running:
            # a running job cannot be removed. Answer at once (never a silent or slow reply), make sure it is stopping, and keep
            # the delete pending so the next "yes" works as soon as the stop has finished.
            if not any(j.get("cancel") for j in running):
                self.jobs.stop_project(pid)
            self._pending[pid] = {"kind": "delete_project"}
            self.db.add_message(pid, "assistant", "Wait for the stop to finish (the current step has to end first, an image can take up to 4 minutes), "
                                'then say "yes" again to delete it.', "note")
            return
        try:
            delete_project(self.db, self.jobs, self.ctx.settings.projects_dir, pid)
        except JobBusy:
            self.db.add_message(pid, "assistant", "Its job is still stopping. Say \"delete this short\" again in a moment.", "note")
        except (DeleteRefused, KeyError) as exc:
            self.db.add_message(pid, "assistant", f"Could not delete it: {exc}", "note")

    # ------------------------------------------------------------------ manage: queue, projects, voices, music, settings
    def _queue_text(self) -> str:
        lines = []
        for j in self.jobs.active_jobs():
            p = self.db.get_project(j["project_id"]) or {}
            lines.append(f"• {p.get('title') or j['project_id']}: {j['stage']} ({round((j['progress'] or 0) * 100)}%)")
        for pr in self.db.list_projects(20):
            qn = len(self.db.actions(pr["id"], ("queued",)))
            if qn:
                lines.append(f"• {pr['title'] or 'Untitled'}: {qn} queued change(s)")
        return ("Working on:\n" + "\n".join(lines)) if lines else "Nothing is running or queued."

    def _reply_projects(self, pid: str) -> None:
        ps = self.db.list_projects(12)
        if not ps:
            self.db.add_message(pid, "assistant", "No Shorts yet. Paste a script and I'll make the first one.")
            return
        active = {j["project_id"] for j in self.jobs.active_jobs()}
        lines = [f"• {p['title'] or 'Untitled'} ({'running' if p['id'] in active else p['status']})" for p in ps]
        self.db.add_message(pid, "assistant",
                            "Your Shorts, newest first:\n" + "\n".join(lines) + "\nSay \"open <name>\" to switch to one.",
                            "text", {"links": [{"label": (p["title"] or "Untitled")[:30], "url": f"/chat/{p['id']}"} for p in ps[:6]]})

    def _open(self, pid: str, title: str) -> str:
        t = (title or "").strip().lower()
        matches = [p for p in self.db.list_projects(60) if t and t in (p["title"] or "").lower()]
        if not matches:
            raise ChatError(f'I have no Short matching "{title}". Say "list my shorts" to see them.')
        exact = [p for p in matches if (p["title"] or "").lower() == t]
        p = (exact or matches)[0]  # an exact title wins over a longer one that merely contains it
        # the navigate target is returned to the caller and sent top-level in the POST response only;
        # storing it in the message would re-fire the redirect on every later render of this chat (#18)
        self.db.add_message(pid, "assistant", f"Opening {p['title'] or 'Untitled'}…")
        return f"/chat/{p['id']}"

    def _named_project_status(self, pid: str, name: str) -> str:
        """Answer "how's the <other> video doing" for a Short that is not the one this chat belongs to."""
        t = (name or "").strip().lower()
        matches = [p for p in self.db.list_projects(60) if t and t in (p["title"] or "").lower()]
        if not matches:
            raise ChatError(f'I have no Short matching "{name}". Say "list my shorts" to see them.')
        exact = [p for p in matches if (p["title"] or "").lower() == t]
        p = (exact or matches)[0]
        title = p["title"] or "Untitled"
        if p["id"] == pid:
            return self._status_text(pid)
        active = {j["project_id"] for j in self.jobs.active_jobs()}
        if p["status"] == "done":
            return f'"{title}" is done. Say "open {name}" to switch to it.'
        if p["id"] in active or p["status"] == "running":
            try:
                plan = self.pl.load_plan(p["id"])
                photo = [sc for sc in (plan.scenes if plan else [])
                         if sc.layout in (LayoutType.photo_headline, LayoutType.stat)]
                made = [sc for sc in photo if sc.media and sc.media.asset_id and Path(sc.media.path).exists()]
                return f'"{title}" is rendering - {len(made)} of {len(photo)} images done.'
            except Exception:  # noqa: BLE001 - a broken plan file must not break the answer
                return f'"{title}" is rendering.'
        return f'"{title}" is {p["status"]}. Say "open {name}" to switch to it.'

    def _download(self, pid: str) -> None:
        p = self.db.get_project(pid)
        if not (Path(p["dir"]) / "final.mp4").exists():
            raise ChatError("The video is not rendered yet. I'll tell you here when it is ready.")
        self.db.add_message(pid, "assistant", "Here it is:", "text",
                            {"links": [{"label": "Download MP4", "url": f"/files/{pid}/final.mp4"},
                                       {"label": "Download everything (zip)", "url": f"/projects/{pid}/export.zip"}]})

    def _files(self, pid: str, which: str) -> None:
        """Link one generated file (thumbnail, subtitle file, report) instead of making the user dig through the zip."""
        names = {"thumbnail": ("thumbnail.jpg", "Thumbnail"), "srt": ("captions.srt", "Subtitle file (.srt)"),
                 "report": ("report.md", "Generation report")}
        if which not in names:
            raise ChatError('Say "download" for the video, or ask for the "thumbnail", the "srt" subtitle file or the "report".')
        p = self.db.get_project(pid)
        fn, label = names[which]
        if not (Path(p["dir"]) / fn).exists():
            raise ChatError(f"The {label.lower()} is not ready yet. It appears once the video has rendered.")
        self.db.add_message(pid, "assistant", "Here it is:", "text", {"links": [{"label": label, "url": f"/files/{pid}/{fn}"}]})

    def _duplicate(self, pid: str) -> None:
        """Same copy as the classic Duplicate button: settings kept, current script verbatim, generated in the background."""
        p = self.db.get_project(pid)
        req = self.pl.request(pid)
        script = self.pl.load_script(pid)
        if script is not None and script.narration:
            req = req.model_copy(update={"script_text": " ".join(script.narration)})
        new = self.pl.create(req, f"{p['title']} (copy)")
        self.db.update_project(new, title_locked=1)  # keep the announced name; title-refine and script saves leave it alone
        self.jobs.submit(new, "prepare", {"project_id": new})
        self.db.add_message(pid, "assistant",
                            f"Made a copy, \"{p['title']} (copy)\". It is generating in the background with the same script, voice and settings.",
                            "text", {"links": [{"label": "Open the copy", "url": f"/chat/{new}"}]})

    def _upload_voice(self, pid: str) -> None:
        """Cloned voices are uploaded on the Voices page (consent required); the clone then appears in the voice list."""
        self.db.add_message(pid, "assistant",
            "You can add a cloned voice on the Voices page: upload 10-30 seconds of clean speech (wav, mp3, m4a, ogg, "
            "flac or webm), confirm you have the right to use it, and it appears in the voice list. Then say "
            '"change the voice to <name>" to use it here.',
            "text", {"links": [{"label": "Open the Voices page", "url": "/voices"}]})

    def _reply_voices(self, pid: str) -> None:
        vs = self.voices.candidates(self.pl.request(pid).language)
        show, parts = vs[:12], []
        if show:
            parts.append(f"Piper voices for this language ({len(vs)}): " + ", ".join(show) + ("…" if len(vs) > len(show) else ""))
        try:
            clones = [c["name"] for c in self.pl.tts.clones.list()]
        except Exception:  # noqa: BLE001 - clones are optional
            clones = []
        if clones:
            parts.append("Cloned voices: " + ", ".join(clones[:8]))
        parts.append("Tap a voice to hear it, or say \"change the voice to <name>\".")
        links = [{"label": v, "fill": f"preview voice {v}"} for v in show]
        links.append({"label": "All voices and previews", "url": "/voices"})
        self.db.add_message(pid, "assistant", "\n".join(parts), "text", {"links": links})

    def _preview_voice(self, pid: str, request: str) -> None:
        t = (request or "").lower()
        vs = self.pl.tts.voices("piper")
        hit = next((v for v in vs if v.split("-")[1].replace("_", " ") in t or v.split("-")[1] in t), None)
        if hit is None:
            hit = next((v for v in vs if v.lower() in t), None)
        if hit is None:
            raise ChatError("Which voice? Say \"list voices\" first, then \"preview voice ryan\".")
        self.db.add_message(pid, "assistant", f"Here is {hit}:", "text",
                            {"audio": f"/voices/preview?engine=piper&voice={hit}"})

    def _reply_tracks(self, pid: str) -> None:
        tracks = self.pl.music.list()
        if not tracks:
            self.db.add_message(pid, "assistant",
                                "No tracks yet. Say \"find music <words>\" to search the YouTube Audio Library, or upload one on the Music page.",
                                "text", {"links": [{"label": "Music page", "url": "/music"}]})
            return
        cur = self.pl.request(pid).music_track
        lines = []
        for m in tracks[:10]:
            dur = m.get("duration_s") or 0
            flag = "" if m.get("licence_status") == "user-verified" else " (unverified)"
            star = " — current" if m["id"] == cur else ""
            lines.append(f"• {m['title']} ({int(dur // 60)}:{int(dur % 60):02d}){flag}{star}")
        links = [{"label": m["title"][:40], "fill": f"use music {m['title']}"} for m in tracks[:10]]
        links.append({"label": "Music page", "url": "/music"})
        self.db.add_message(pid, "assistant",
                            "Your tracks:\n" + "\n".join(lines) + "\nTap one to use it, or say \"use music <name>\".",
                            "text", {"links": links})

    def _music_search(self, pid: str, query: str) -> None:
        query = (query or "").strip()
        if not query:
            raise ChatError('Search for what? Try "find music jazz".')
        try:
            hits = self.pl.music.index.search(query, 5)
        except Exception as exc:  # noqa: BLE001 - index unreachable: say so honestly
            raise ChatError(f"The YouTube Audio Library index is not reachable: {exc}") from exc
        if not hits:
            self.db.add_message(pid, "assistant", f'Nothing in the YouTube Audio Library index matches "{query}".')
            return
        lines = [f"• {h['title']}" for h in hits]
        links = [{"label": f"Use {h['title']}", "fill": f"use music {h['title']}"} for h in hits]
        self.db.add_message(pid, "assistant",
                            "Found in the YouTube Audio Library:\n" + "\n".join(lines) +
                            "\nTap a track to try it, or say \"use music <name>\". "
                            "New downloads start unverified: check the licence in YouTube Studio before publishing.",
                            "text", {"links": links})

    def _music_mood(self, pid: str, mood: str) -> None:
        """"add dramatic music": the Audio Library has file names, no mood tags, so look for mood words in the names,
        prefer a track already in the user's library, and say plainly how the pick was made."""
        words = MUSIC_MOODS.get(mood.lower(), [mood.lower()])
        pick = None
        for m in self.pl.music.list():
            if any(w in m["title"].lower() for w in words):
                pick = m
                break
        if pick is None:
            try:
                for w in words:
                    hits = self.pl.music.index.search(w, 1)
                    if hits:
                        pick = hits[0]
                        break
            except Exception as exc:  # noqa: BLE001
                raise ChatError(f"I could not look for {mood} music: the YouTube Audio Library index is not reachable ({exc}).") from exc
        if pick is None:
            raise ChatError(f'No track with a {mood} feel in the library. Say "find music <words>" to search by name.')
        dl = not any(m["id"] == pick["id"] for m in self.pl.music.list())
        note = "" if pick.get("licence_status") == "user-verified" else " It is unverified: check its licence in YouTube Studio before publishing."
        self._queue(pid, "music_pick", {"track": pick["id"], "title": pick["title"], "download": dl},
                    f"Music: {pick['title'][:40]}",
                    f"The library has no mood tags, so I matched the name: \"{pick['title']}\" for a {mood} feel. "
                    f"Setting it and re-rendering; images and narration are reused. Say \"list music\" to pick another.{note}")

    def _resolve_track(self, title: str) -> dict:
        t = (title or "").strip().lower()
        if not t:
            raise ChatError("Which track? Say \"list music\" to see yours or \"find music <words>\".")
        for m in self.pl.music.list():
            if t in m["title"].lower():
                return m
        try:
            hits = self.pl.music.index.search(t, 1)
        except Exception as exc:  # noqa: BLE001
            raise ChatError(f'No track matching "{title}" in your library, and the YouTube Audio Library index is not reachable: {exc}') from exc
        if not hits:
            raise ChatError(f'No track matching "{title}". Say "list music" for yours or "find music {title}" to search again.')
        return hits[0]

    def _settings_text(self) -> str:
        s = self.ctx.settings
        lines = [f"• Default voice: {s.piper_voice}",
                 f"• Image style: {s.image_style}",
                 f"• Offline image model: {s.image_offline_model} ({'on' if s.image_offline_enabled else 'off'})",
                 f"• Default transition: {s.default_transition}",
                 f"• Script model: {s.ollama_model or '(not set)'} at {s.ollama_api_url or '(no endpoint)'}"]
        return ("Current settings:\n" + "\n".join(lines) +
                "\nChange one with \"set <name> to <value>\": default voice, image style, image model, transition, script model.")

    def _settings_set(self, pid: str, key: str, value: str) -> None:
        s = self.ctx.settings
        k, v = re.sub(r"\s+", " ", (key or "").strip().lower()), (value or "").strip()
        k = re.sub(r"^default ", "", k)  # "set default image model to …" = "set image model to …"
        from app.services.hyperframes.builder import TRANSITIONS
        from app.services.media.imagegen import OFFLINE_MODELS, STYLE_CHOICES
        if k in ("default voice", "voice", "piper voice", "narrator"):
            vs = self.pl.tts.voices("piper")
            hit = next((x for x in vs if x == v or x.split("-")[1] == v or x.split("-")[1].replace("_", " ") == v.lower()), None)
            if not hit:
                raise ChatError("Unknown Piper voice. Say \"list voices\" to see them.")
            attr, val = "piper_voice", hit
        elif k in ("image model", "offline image model", "model", "offline model"):
            val = {"sdxs": "sdxs-512-0.9", "turbo": "sd-turbo", "sd turbo": "sd-turbo"}.get(v.lower(), v)
            if val not in OFFLINE_MODELS:
                raise ChatError("Pick one of: " + ", ".join(OFFLINE_MODELS) + ".")
            attr = "image_offline_model"
        elif k in ("transition", "default transition"):
            if v not in TRANSITIONS:
                raise ChatError("Unknown transition. The full list is on the Settings page.")
            attr, val = "default_transition", v
        elif k in ("image style", "style"):
            if v not in STYLE_CHOICES:
                raise ChatError("Pick one of: " + ", ".join(STYLE_CHOICES) + ".")
            attr, val = "image_style", v
        elif k in ("llm model", "script model", "ollama model"):
            attr, val = "ollama_model", v[:80]
        else:
            raise ChatError(f'I can change: default voice, image model, image style, transition, script model. Not "{key}".')
        self.db.set_setting(attr, val)
        object.__setattr__(s, attr, val)
        if attr == "image_offline_model":
            self.pl.imagegen.apply_settings()
        self.db.add_message(pid, "assistant", f"Done. {attr.replace('_', ' ')} is now {val}. New Shorts use it from now on.",
                            "text", {"links": [{"label": "Settings", "url": "/settings"}]})

    # ------------------------------------------------------------------ queue
    def _current_workspace_script(self, pid: str):
        row = self.db.get_project(pid)
        if not row or row.get("owner"):
            raise ChatError("Open a standalone project to edit its script here.")
        script = self.pl.load_script(pid)
        req = self.pl.request(pid)
        text = " ".join(script.narration) if script else ""
        return script, req, text, workspace_script_revision(text, req.style_profile)

    def generate_workspace_short(self, pid: str, text: str, style_id: str, revision: str) -> None:
        """Queue the existing generation paths without classifying narration as a Chat command."""
        from app.services.styles import get_entry
        with self._lock:
            script, req, original, current_revision = self._current_workspace_script(pid)
            if revision != current_revision:
                raise ChatError("The saved script or style changed. Reload the draft before generating.")
            if self.jobs.active_jobs(pid) or self.db.actions(pid):
                raise ChatError("Wait for the current project job to finish before generating.")
            if style_id:
                try:
                    get_entry(self.pl.s.root, style_id)
                except ValueError as exc:
                    raise ChatError("That video style is no longer available.") from exc
            text = text.strip()
            if not text:
                raise ChatError("Write or paste the narration first.")
            if text != original:
                try:
                    script_from_text(text, title=script.title if script else "")
                except ValueError as exc:
                    raise ChatError(str(exc)) from exc
                kind, args = "edit_script", {"text": text, "workspace_style": style_id}
            elif style_id and style_id != req.style_profile:
                kind, args = "video_style", {"id": style_id}
            else:
                kind, args = "render_storyboard", {}
            self._queue(pid, kind, {**args, "workspace_revision": revision}, "Generate from Workspace",
                        "Rendering the Short with the reviewed script and style.")

    def queue_structured_draft(self, pid: str, kind: str, args: dict, revision: str) -> None:
        if not (self.db.get_project(pid) or {}).get("owner") or kind not in ("script", "scene", "visual", "audio"):
            raise ChatError("Structured controls are for managed Shorts drafts")
        self._queue(pid, "structured_draft", {"op": kind, "values": args, "revision": revision, "_draft_only": True},
                    f"Draft {kind} edit")

    def _queue(self, pid: str, kind: str, args: dict, summary: str, ack: str = "") -> None:
        if _scoped_draft.get():
            args = {**args, "_draft_only": True}  # scoped edits never render on their own
        with self._lock:
            for q in self.db.actions(pid):  # an identical request is not queued twice
                if q["kind"] == kind and q["args"] == args:
                    self.db.add_message(pid, "assistant", "That is already " + ("running." if q["state"] == "running" else "queued."), "note")
                    return
            busy = self.jobs.active_jobs(pid)
            if busy and args.get("workspace_revision"):
                raise ChatError("Wait for the current project job to finish before generating.")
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

    def recover_managed_actions(self, pid: str | None = None) -> list[str]:
        return [jid for project in self.db.recoverable_managed_actions(pid) if (jid := self.drain(project))]

    def drain(self, pid: str) -> str | None:
        with self._lock:
            if self.jobs.active_jobs(pid):
                return
            queued = self.db.actions(pid, ("queued",))
            managed = bool((self.db.get_project(pid) or {}).get("owner"))
            if managed:
                for blocked in (a for a in queued if a["args"].get("_draft_only") is not True):
                    self.db.update_action(blocked["id"], state="cancelled")
                queued = [a for a in queued if a["args"].get("_draft_only") is True]
            if not queued:
                return
            act = queued[0]
            if managed:
                jid = self.db.reserve_chat_action_job(pid, act["id"])
                if jid:
                    self.jobs.dispatch_pending(jid)
            else:
                jid = self.jobs.submit(pid, "chat_action", {"project_id": pid, "action_id": act["id"]}, max_attempts=2)
                self.db.update_action(act["id"], state="running", job_id=jid)
            return jid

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
            if (self.db.get_project(job["project_id"]) or {}).get("owner"):
                self.drain(job["project_id"])  # resume draft edits after the prep/render job becomes terminal
            return
        params = json.loads(job["params"] or "{}")
        pid, aid = job["project_id"], params.get("action_id")
        if not self.db.get_project(pid):
            return
        if job["status"] == "done":
            self.db.update_action(aid, state="done")
            act = self.db.get_action(aid)
            if act and act["kind"] == "generate" and act["args"].get("storyboard_only"):
                self.db.add_message(pid, "assistant", "Your storyboard is ready. Edit a copy in the timeline, or render these scenes with your selected visual style.",
                                    "text", {"links": [{"label": "Render the video", "fill": "render the video"}]})
            else:
                self.db.add_message(pid, "assistant", "Your Short is ready.", "result", self.result(pid))
        elif job["status"] == "failed":
            self.db.update_action(aid, state="failed")
            if job["stage"] == "media":
                ltx = self.pl.request(pid).scene_visual_mode == "ltx_video"
                reason = job["error"] or "Unknown error"
                if ltx and reason.startswith(VIDEO_ADMISSION_PAUSED):
                    text = f"{reason} Finished scenes are kept. Wait until video generation is reopened, then retry only the missing scenes."
                elif ltx and reason.startswith(VIDEO_SCENE_TIMEOUT):
                    text = f"{reason} Finished scenes are kept. Nothing was retried automatically. Say \"retry\" to try only the missing scenes."
                else:
                    label = "Scene visual generation" if ltx else "Image generation"
                    text = (f"{label} failed: {reason}\nFinished scenes are kept. "
                            "Say \"retry\" to make only the missing ones.")
            else:
                text = f"That step failed: {job['error']}\nWhat was already made is kept. Say \"retry\" to continue from there."
            self.db.add_message(pid, "assistant", text, "error")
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
            self.pl.generate_visual(pid, sc.id, f"{prompt}, {note}" if note else prompt, automatic=True)
            ctx.progress("media", lo + (hi - lo) * (i + 1) / max(1, len(todo)), f"image {i + 1}/{len(todo)} ready")

    def _rebuild_script(self, pid: str, ctx: JobContext, script) -> None:
        """Save a changed script, replan, keep every asset whose scene text is unchanged, voice and fill what is new."""
        req = self.pl.request(pid)
        from app.services.pipeline import load_style
        old = self.pl.load_plan(pid)
        self.pl.save_script(pid, script)
        ctx.progress("plan", 0.2, "re-planning scenes")
        plan = self.pl.plan_for_script(script, load_style(self.pl.s, req.style_profile), req)
        reused, total = scripting.carry_assets(old, plan)
        ctx.log(f"reusing {reused} of {total} scene images")
        self.pl.save_plan(pid, plan)
        plan = self.pl.voice(pid, plan, req, ctx)
        plan = self.pl.media(pid, plan, req, ctx)
        self.pl.save_plan(pid, plan)

    # kinds whose effect is fully captured by a request+plan snapshot and can be rolled back with "undo"
    UNDOABLE = {"music_pick", "music_volume", "captions", "music", "sfx", "image_model", "image_style", "style",
                "colours", "scene_move", "library_asset", "replace_image", "regenerate_all", "video_style", "look"}

    def execute(self, pid: str, kind: str, args: dict, ctx: JobContext) -> None:
        if args.get("workspace_revision") and self._current_workspace_script(pid)[3] != args["workspace_revision"]:
            from app.jobs.manager import JobNeedsReview
            raise JobNeedsReview("The saved script or style changed before generation started. Reopen the draft.")
        if (self.db.get_project(pid) or {}).get("owner"):
            if args.get("_draft_only") is not True:
                raise ChatError("A legacy edit cannot change an integration-owned project.")
            if kind == "image_model":
                raise ChatError("Trending Shorts uses the configured image model.")
        pl = self.pl
        if kind == "structured_draft":
            self._structured_draft(pid, args, ctx)
            self.db.update_project(pid, status="ready")
            return
        if kind in self.UNDOABLE and kind != "undo":
            pl.save_undo(pid, {"music_pick": "music track", "music_volume": "music volume", "captions": "subtitles",
                               "music": "music on/off", "sfx": "sound effects", "image_model": "image model",
                               "image_style": "image style", "style": "image direction", "colours": "colours", "video_style": "video style", "look": "look",
                               "scene_move": "scene order", "library_asset": "scene image", "replace_image": "scene image",
                               "regenerate_all": "new images"}.get(kind, kind))
        elif kind != "undo":
            pl.clear_undo(pid)  # a change undo cannot roll back replaces the snapshot
        if kind == "generate":
            pl.prepare(pid, ctx)
            self._refine_title(pid)
            if args.get("storyboard_only"):
                return
        elif kind == "render_storyboard":
            self._ensure_prepared(pid, ctx)
        elif kind == "regenerate_all":
            self._ensure_prepared(pid, ctx)
            self._images(pid, ctx)
        elif kind == "replace_image":
            plan = self._ensure_prepared(pid, ctx)
            sc = plan.scenes[int(args["scene"]) - 1]
            req = pl.request(pid)
            prompt = args.get("prompt") or self._base_prompt(sc)
            ctx.progress("media", 0.4, f"new image for {sc.id}")
            pl.generate_visual(pid, sc.id, f"{prompt}, {req.style_note}" if req.style_note and not args.get("prompt") else prompt,
                               automatic=not bool(args.get("prompt")))
        elif kind == "music_pick":
            self._ensure_prepared(pid, ctx)
            tid = args["track"]
            if args.get("download"):
                ctx.progress("compose", 0.7, f"downloading music: {args.get('title', tid)}")
                pl.music.add_from_youtube(tid, args.get("title", ""))
            track = pl.music.get(tid)
            req = pl.request(pid).model_copy(update={"music": True, "music_track": track["id"]})
            self._save_req(pid, req)
            ctx.log(f"music: {track['title']}")
        elif kind == "change_voice":
            self._ensure_prepared(pid, ctx)
            req = pl.request(pid).model_copy(update={"voice": args["voice"], "tts_engine": args["engine"]})
            self._save_req(pid, req)
            plan = pl.voice(pid, pl.load_plan(pid), req, ctx)
            pl.save_plan(pid, plan)
        elif kind == "voice_speed":
            self._ensure_prepared(pid, ctx)
            req = pl.request(pid).model_copy(update={"voice_speed": float(args["speed"])})
            self._save_req(pid, req)
            plan = pl.voice(pid, pl.load_plan(pid), req, ctx)
            pl.save_plan(pid, plan)
        elif kind == "revoice":
            self._ensure_prepared(pid, ctx)
            req = pl.request(pid)
            plan = pl.load_plan(pid)
            texts = ([plan.opening_hook.text] if plan.opening_hook else []) + [s.narration for s in plan.scenes]
            pl.narration_service(pid).forget(texts, engine=req.tts_engine, voice=req.voice,
                          language=req.language, speed=req.voice_speed)
            plan = pl.voice(pid, plan, req, ctx)
            pl.save_plan(pid, plan)
        elif kind == "scene_remove":
            self._ensure_prepared(pid, ctx)
            script = pl.load_script(pid)
            n = int(args["scene"])
            if n == 1 and script.hook and script.sections:
                script.hook = ""        # drop the intro; sections carry the story
            elif n == 1:
                script.sections.pop(0)
            elif n <= 1 + len(script.sections):
                script.sections.pop(n - 2)
            else:
                script.cta = ""
            self._rebuild_script(pid, ctx, script)
        elif kind == "scene_add":
            self._ensure_prepared(pid, ctx)
            script = pl.load_script(pid)
            after = int(args.get("after") or 0)
            pos = max(0, min(after - 1, len(script.sections))) if after else len(script.sections)
            script.sections.insert(pos, Beat(text=args["text"]))
            self._rebuild_script(pid, ctx, script)
        elif kind == "video_style":
            self._ensure_prepared(pid, ctx)
            # A colour preset (the classic form preselected "royal") overrides the style's own palette, so a switched style
            # kept the royal look. Switching style adopts the new style's colours; "make the colours royal" brings it back.
            self._save_req(pid, pl.request(pid).model_copy(update={"style_profile": args["id"], "theme_preset": ""}))
        elif kind == "look":
            from app.services import style_reco
            from app.services.styles import get_entry
            plan = self._ensure_prepared(pid, ctx)
            get_entry(pl.s.root, args["style"])   # a style removed since the suggestion fails loudly instead of rendering wrongly
            self._save_req(pid, pl.request(pid).model_copy(update={"style_profile": args["style"], "theme_preset": args["preset"]}))
            plan = pl.load_plan(pid)
            for sc, tr in zip(plan.scenes, style_reco.apply_transitions(len(plan.scenes), args.get("transitions") or [])):
                sc.transition = tr
            pl.save_plan(pid, plan)
        elif kind == "colours":
            self._ensure_prepared(pid, ctx)
            self._save_req(pid, pl.request(pid).model_copy(update={"theme_preset": args["preset"]}))
        elif kind in ("captions", "music", "sfx"):
            self._ensure_prepared(pid, ctx)
            req = pl.request(pid)
            self._save_req(pid, req.model_copy(update={kind: bool(args["on"])}))
        elif kind == "music_volume":
            self._ensure_prepared(pid, ctx)
            self._save_req(pid, pl.request(pid).model_copy(update={"music_volume": float(args["volume"])}))
        elif kind == "library_asset":
            plan = self._ensure_prepared(pid, ctx)
            pl.replace_asset(pid, plan.scenes[int(args["scene"]) - 1].id, args["asset_id"])
        elif kind == "image_style":
            self._ensure_prepared(pid, ctx)
            self._save_req(pid, pl.request(pid).model_copy(update={"image_style": args["style"]}))
            self._images(pid, ctx)
        elif kind == "image_model":
            self._ensure_prepared(pid, ctx)
            self._save_req(pid, pl.request(pid).model_copy(update={"image_model": args["model"]}))
            self._images(pid, ctx)
        elif kind == "scene_move":
            self._ensure_prepared(pid, ctx)
            if args.get("swap"):
                pl.swap_scenes(pid, int(args["scene"]), int(args["to"]))
            else:
                pl.move_scene(pid, int(args["scene"]), int(args["to"]))
        elif kind == "undo":
            self._ensure_prepared(pid, ctx)
            snap = pl.restore_undo(pid)
            ctx.log(f"undo: {snap['label']}")
        elif kind == "style":
            self._ensure_prepared(pid, ctx)
            self._save_req(pid, pl.request(pid).model_copy(update={"style_note": args["note"]}))
            self._images(pid, ctx, note=args["note"])
        elif kind == "change_intro":
            self._ensure_prepared(pid, ctx)
            script = pl.load_script(pid)
            text = args.get("text") or self._llm_intro(script, args.get("instruction", ""), pl.news_timing(pid, pl.request(pid)))
            req = pl.request(pid)
            if req.auto_hook:
                self._save_req(pid, req.model_copy(update={"auto_hook": False}))
            self._rebuild_script(pid, ctx, scripting.replace_hook(script, text))
        elif kind == "scene_say":
            script = pl.load_script(pid)
            n = int(args["scene"])
            if n == 1:
                script.hook = args["text"]
            elif n <= 1 + len(script.sections):
                script.sections[n - 2].text = args["text"]
            else:
                script.cta = args["text"]
            self._rebuild_script(pid, ctx, script)
        elif kind == "edit_script":
            old = pl.load_script(pid)
            new = script_from_text(args["text"], title=old.title if old else "")
            if (style_id := args.get("workspace_style")) and style_id != pl.request(pid).style_profile:
                self._save_req(pid, pl.request(pid).model_copy(update={"style_profile": style_id, "theme_preset": ""}))
            self._rebuild_script(pid, ctx, new)
        elif kind == "duration":
            plan = self._ensure_prepared(pid, ctx)
            script = pl.load_script(pid)
            target, cur = float(args["seconds"]), plan.duration
            if target < cur:
                script, dropped = scripting.shorten(script, target / cur)
                ctx.log(f"dropped {len(dropped)} closing beats")
            else:
                script = scripting.append_beats(script, self._llm_more(script, int((target - cur) * WPM / 60), pl.news_timing(pid, pl.request(pid))))
            self._rebuild_script(pid, ctx, script)
        else:
            raise RuntimeError(f"unknown action {kind}")
        if args.get("_draft_only"):
            self.db.add_message(pid, "assistant",
                                "Draft updated. Nothing rendered yet - send the explicit render when you're happy with it.", "note")
            self.db.update_project(pid, status="ready")
            return
        pl.render(pid, ctx)

    def _structured_draft(self, pid: str, args: dict, ctx: JobContext) -> None:
        from app.jobs.manager import JobNeedsReview
        pl = self.pl
        draft = pl.draft(pid)
        req, plan, script = draft
        if not plan or not script or pl.draft_revision(draft) != args["revision"]:
            raise JobNeedsReview("The draft changed before this edit could start")
        values, op = args["values"], args["op"]
        if op == "script":
            new = script_from_text(values["narration"], title=script.title)
            new = new.model_copy(update={"description": script.description, "hashtags": script.hashtags})
            self._rebuild_script(pid, ctx, new)
        elif op == "scene":
            pl.edit_scene(pid, values["scene_id"], headline=values.get("headline"), transition=values.get("transition"))
        elif op == "visual":
            ctx.progress("media", 0.4, "regenerating one illustration")
            pl.generate_visual(pid, values["scene_id"])
        elif op == "audio":
            revise = dict(values)
            revoice = revise.pop("revoice", False)
            updated = req.model_copy(update=revise)
            pl._check_audio_policy(pid, updated)
            if revoice:
                pl.narration_service(pid).forget([s.narration for s in plan.scenes], engine=updated.tts_engine,
                                                voice=updated.voice, language=updated.language, speed=updated.voice_speed)
            if revoice or any(getattr(req, k) != getattr(updated, k) for k in ("tts_engine", "voice", "voice_speed")):
                pl.save_plan(pid, pl.voice(pid, plan, updated, ctx))
            self._save_req(pid, updated)

    # ------------------------------------------------------------------ tone-matched looks
    def _style_entries(self):
        from app.services.styles import load_registry
        return load_registry(None)

    def _look_recs(self, pid: str):
        """(tone, looks) for this short's script. The tone is cached per script text, so "use look 2" matches what was shown."""
        import hashlib
        from app.services import style_reco
        from app.services.styles import load_registry
        script = self.pl.load_script(pid)
        text = " ".join(script.narration) if script else ""
        if not text.strip():
            raise ChatError("I need the script first. Paste it (or tell me the topic) and then ask me for a look.")
        key = hashlib.sha256(text.encode()).hexdigest()
        cache = self.__dict__.setdefault("_tone_cache", {})
        if key not in cache:
            cache[key] = style_reco.classify_tone(text, self.llm)
            if len(cache) > 64:
                cache.pop(next(iter(cache)))
        return style_reco.recommend(text, load_registry(None), None, tone=cache[key])

    def _look(self, pid: str, a: dict) -> None:
        import random
        from app.services import style_reco
        mode = str(a.get("mode") or "recommend")
        tone, looks = self._look_recs(pid)
        how = "read by the language model" if tone.source == "ai" else "from keywords (the language model was not used)"
        if mode == "recommend":
            lines = [f"{i}. {lk.describe()}" for i, lk in enumerate(looks, 1)]
            self.db.add_message(pid, "assistant",
                                f"Tone of your script: {style_reco.TONES[tone.tone]['label']} ({how}): {tone.reason}.\nLooks that fit:\n"
                                + "\n".join(lines) + '\nSay "use the recommended look" or "use look 2", or "shuffle the look" for a random pick among these.')
            return
        if mode == "surprise":
            seed = random.randrange(2 ** 31)
            lk = style_reco.surprise(looks, seed, self._style_entries())
            ack = f"Surprise pick (seed {seed}): {lk.describe()}. Re-rendering with the same script, narration and images. Say \"shuffle the look\" for another."
        else:
            n = max(1, min(len(looks), int(a.get("n") or 1)))
            lk = looks[n - 1]
            ack = f"Using look {n}: {lk.describe()}. Re-rendering with the same script, narration and images."
        req = self.pl.request(pid)
        if req.style_profile == lk.style and req.theme_preset == lk.palette and mode != "surprise":
            self.db.add_message(pid, "assistant", "This short already has that look.")
            return
        self._queue(pid, "look", lk.args(), f"Look: {lk.label}", ack)

    # ------------------------------------------------------------------ LLM-only writing (never faked)
    def _llm_intro(self, script, instruction: str, news=None) -> str:
        if self.llm is None:
            raise LLMError("language model not configured")
        context = news.instruction(include_source=True) if news else ""
        out = ask(self.llm, context + "Rewrite ONLY the opening line of this short video script as one punchy sentence in the same "
                                f"language. Instruction: {instruction}\nScript: {' '.join(script.narration)[:1500]}\nOpening line:", num_predict=200)
        line = out.strip().strip('"').splitlines()[0].strip()
        if not line:
            raise LLMError("empty answer")
        return news.line(line) if news else line

    def _llm_more(self, script, words: int, news=None) -> list[str]:
        if self.llm is None:
            raise LLMError("language model not configured")
        context = news.instruction(include_source=True) if news else ""
        out = ask(self.llm, context + f"Continue this short video script with about {words} more words as 2-4 short sentences, same language, "
                                f"before its closing line. Script: {' '.join(script.narration)[:1500]}\nNew sentences:", num_predict=max(300, int(words * 6)))
        from app.services.script.generator import split_sentences
        sents = split_sentences(out)
        if not sents:
            raise LLMError("empty answer")
        return [news.line(line) for line in sents] if news else sents

    # ------------------------------------------------------------------ state for the UI
    def result(self, pid: str) -> dict:
        p = self.db.get_project(pid)
        plan, req = self.pl.load_plan(pid), self.pl.request(pid)
        final = Path(p["dir"]) / "final.mp4"
        track_title = ""
        if req.music_track:
            try:
                track_title = next((m["title"] for m in self.pl.music.list() if m["id"] == req.music_track), "")
            except Exception:  # noqa: BLE001 - cosmetic field only
                track_title = ""
        music_state = "off"
        if req.music:
            music_state = track_title or "on"
            mix = {}
            try:  # what actually landed in the render, not just the request flag
                mix = json.loads((Path(p["dir"]) / "metadata.json").read_text()).get("music_mix") or {}
            except Exception:  # noqa: BLE001 - cosmetic field only
                mix = {}
            if final.exists() and mix:
                if mix.get("mixed"):
                    music_state = (track_title or "mixed") + f" ({mix.get('duration', '?')}s, level matched under narration)"
                else:
                    music_state = f"off - {mix.get('reason', 'not in the render')}"
        return {"video_url": f"/files/{pid}/final.mp4?v={int(final.stat().st_mtime)}" if final.exists() else "",
                "thumb_url": f"/files/{pid}/thumbnail.jpg" if (Path(p["dir"]) / "thumbnail.jpg").exists() else "",
                "download_url": f"/files/{pid}/final.mp4", "duration": round(plan.duration, 1) if plan else None,
                "resolution": f"{plan.width}x{plan.height}" if plan else "", "voice": f"{req.voice} ({req.tts_engine})",
                "scenes": len(plan.scenes) if plan else 0, "captions": req.captions,
                "music": music_state,
                "status": p["status"]}

    def _style_list_text(self, current: str = "") -> str:
        from app.services.styles import CATEGORIES, load_registry
        reg = load_registry(self.pl.s.root)
        lines = []
        for cat in CATEGORIES:
            names = [(e.name + (" (current)" if e.id == current else "")) for e in reg if e.category == cat]
            if names:
                lines.append(f"{cat.capitalize()}: " + ", ".join(names))
        return ("Video styles:\n" + "\n".join(lines) +
                '\nSay "use the <name> style" to switch (the script, narration and images are kept), or "preview <name>" to see one. '
                "The full gallery with thumbnails is at /styles.")

    def _style_preview_text(self, sid: str) -> str:
        from app.services.styles import get_entry
        try:
            e = get_entry(self.pl.s.root, sid)
        except ValueError as exc:
            raise ChatError(str(exc)) from exc
        root = Path(__file__).resolve().parents[3]
        has_mp4 = bool(e.sample_video) and ((root / e.sample_video).exists() or (self.pl.s.root / e.sample_video).exists())
        link = f" Sample video: /style-previews/{e.id}.mp4." if has_mp4 else ""
        return f'{e.name} ({e.category}): {e.description}{link} Say "use the {e.name} style" to switch. Gallery: /styles.'

    def _post_copy(self, pid: str) -> str:
        """Ready-to-paste title, description and hashtags for this short (empty when the script is not made yet)."""
        try:
            sc = self.pl.load_script(pid)
        except Exception:  # a missing or unreadable script just means there is no copy to offer
            sc = None
        if sc is None:
            return ""
        tags = " ".join(("#" + str(h).lstrip("#")) for h in (getattr(sc, "hashtags", None) or []) if str(h).strip())
        parts = [f"Title: {sc.title}" if getattr(sc, "title", "") else "", f"Description: {sc.description}" if getattr(sc, "description", "") else "",
                 f"Hashtags: {tags}" if tags else ""]
        parts = [x for x in parts if x]
        return ("\n\nCopy to paste when you post:\n" + "\n".join(parts)) if parts else ""

    def _project_info(self, pid: str, field: str, name: str = "") -> str:
        if field == "project_status":
            return self._named_project_status(pid, name)
        if field in ("words", "hook"):
            script = self.pl.load_script(pid)
            if not script or not script.narration:
                return "There is no script yet - it is written while the short generates."
            if field == "hook":
                plan = self.pl.load_plan(pid)
                if plan and plan.opening_hook:
                    hook = plan.opening_hook
                    return f'Auto hook #{hook.rank}: "{hook.text}" Then your script opens: "{script.narration[0]}"'
                return f'The opening line is: "{script.narration[0]}" Say "change the introduction" to rewrite it.'
            n = sum(len(line.split()) for line in script.narration)
            return (f"The script is {n} words across {len(script.narration)} scene{'s' if len(script.narration) != 1 else ''}, "
                    f"about {int(round(n * 60 / WPM))} seconds spoken at the normal pace.")
        req = self.pl.request(pid)
        plan = self.pl.load_plan(pid)
        scenes = plan.scenes if plan else []
        # only these layouts ever carry an image; title and outro cards are not media
        photo = [s for s in scenes if s.layout in (LayoutType.photo_headline, LayoutType.stat)]
        total = len(photo)
        made = [s for s in photo if s.media and s.media.asset_id and Path(s.media.path).exists()]
        if field == "voice":
            ans = (f'This short is narrated by {req.voice}. Say "list voices" for the options, '
                   'or "preview voice <name>" to hear one.')
            if abs(req.voice_speed - 1.0) > 0.01:
                ans += f' Narration speed: {int(round(req.voice_speed * 100))}% - "set narration speed to 1" restores normal.'
            return ans
        if field == "scenes":
            return f"This short has {len(scenes)} scene{'s' if len(scenes) != 1 else ''}."
        if field == "style_both":
            from app.services.styles import get_entry
            try:
                vname = get_entry(self.pl.s.root, req.style_profile).name
            except Exception:  # noqa: BLE001 - cosmetic
                vname = req.style_profile
            istyle = req.image_style or getattr(self.pl.s, "image_style", "") or "default"
            imodel = req.image_model or getattr(self.pl.s, "image_offline_model", "")
            return (f"Video style: {vname}" + (f" ({req.style_note})" if req.style_note else "")
                    + f". Images: {istyle}" + (f" ({imodel})" if imodel else "") + '. Say "list styles" to see the video styles.')
        if field == "engine":
            style = req.image_style or getattr(self.pl.s, "image_style", "")
            if not made:
                model = getattr(self.pl.s, "image_offline_model", "") or "the default model"
                sty = style or "the default style"
                return f"No images yet. Configured default: {sty} style, {model} model."
            parts: list[str] = []
            gen = [s for s in made if s.media.source == "ai-generated"]
            if gen:
                models = sorted({s.media.creator or "the local model" for s in gen})
                parts.append(f"{len(gen)} AI-generated ({', '.join(models)})")
            stock = [s for s in made if s.media.source not in ("", "ai-generated", "offline-placeholder")]
            if stock:
                srcs = sorted({s.media.source for s in stock})
                parts.append(f"{len(stock)} stock from {', '.join(srcs)}")
            ph = [s for s in made if s.media.source == "offline-placeholder"]
            if ph:
                parts.append(f"{len(ph)} placeholder{'s' if len(ph) != 1 else ''}")
            ans = "Images: " + "; ".join(parts) + "."
            if style and gen:
                ans += f" Style: {style}."
            return ans
        if field == "music_youtube_info":
            return ("Yes - paste the YouTube link here and I'll use its audio as the music track. "
                    'Or say "find music <words>" to search the built-in library.')
        if field == "sfx_upload":
            return ("I can't use custom sound files yet - the only sound effects I have are the built-in "
                    'transition whooshes: "turn on the sound effects". For music you CAN upload a track on the music page.')
        if field == "title_edit":
            pr = self.db.get_project(pid)
            return (f'The title is "{pr["title"] or "Untitled"}". I can only rename it - '
                    'say "rename it to <new name>".')
        if field == "scene_text":
            try:
                idx = int(name)
                plan2 = self.pl.load_plan(pid)
                scenes2 = plan2.scenes if plan2 else []
                if 1 <= idx <= len(scenes2):
                    sc = scenes2[idx - 1]
                    spoken = sc.narration.strip()
                    return (f'Scene {idx} says: "{spoken}"' if spoken else f"Scene {idx} has no spoken line.")
                return f"There is no scene {idx} - this short has {len(scenes2)} scene{'s' if len(scenes2) != 1 else ''}."
            except (ValueError, IndexError):
                return "I couldn't read that scene just now."
        if field == "undo_info":
            snap = self.pl.undo_info(pid)
            if snap:
                return (f'The last change was: {snap.get("label", "a change")}. Say "undo" to reverse it - '
                        'there is only one level, so "undo" again redoes it.')
            return "There's nothing to undo yet - once I change something, say 'undo' and I'll revert it."
        if field == "persona":
            return ("I'm your Shorts assistant - I make vertical videos from a script or an idea. "
                    'Say "help" for the things I can do.')
        if field == "out_of_scope":
            return ('I just make Shorts here - I can\'t do that one. Say "help" for what I can do.')
        if field == "library_delete":
            return ("I can't delete library images from chat - open the library and remove the image there.")
        if field == "language":
            names = {"en": "English", "ro": "Romanian", "es": "Spanish", "fr": "French", "de": "German", "it": "Italian",
                     "pt": "Portuguese", "nl": "Dutch", "pl": "Polish", "ru": "Russian", "tr": "Turkish", "uk": "Ukrainian"}
            code = (req.language or "en").strip().lower()
            return (f"This short is in {names.get(code[:2], code)}. The script, voice and subtitles all follow the language "
                    "it was written in.")
        if field == "duration":
            secs = int(round(plan.duration if plan else req.duration_s))
            return f'About {secs} seconds. Say "60 seconds" (or any length) to change it.'
        if field == "title":
            pr = self.db.get_project(pid)
            return f'This short is called "{pr["title"] or "Untitled"}". Say "rename it to <name>" to change it.'
        if field == "delete_all":
            return ('I delete Shorts one at a time, on purpose - say "delete the <name> video" and '
                    "I'll ask you to confirm.")
        if field == "pause":
            return ('Jobs can\'t be paused - say "stop" to cancel the current job, and "retry" to start it again.')
        if field == "platform":
            return ("Every Short is already a vertical 9:16 MP4, sized for Shorts, Reels and TikTok. "
                    'Say "download" and post it where you like.')
        if field == "outro":
            return ('I can\'t rewrite just the outro yet - say "change the introduction" for the hook, or '
                    '"regenerate everything" for a fresh take on the whole short.')
        if field == "media":
            return f"{len(made)} of {total} images are done."
        if field == "image_model":
            model = req.image_model
            if model:
                return (f'This short uses {model} for its images. Say "use sdxs-512-0.9 for the images" or '
                        '"use sd-turbo for the images" to switch, or "regenerate the images" to remake them with this model.')
            default = getattr(self.pl.s, "image_offline_model", "") or "the server default"
            return (f'This short uses the server default, {default}. Say "use sd-turbo for the images" or '
                    '"use sdxs-512-0.9 for the images" to pick a model for this short only.')
        if field == "music":
            pending = self._pending_music(pid)
            if not req.music:
                return 'Music is off for this short. Say "add music" to turn it on.' + pending
            if req.music_track:
                try:
                    track = next((m for m in self.pl.music.list() if m["id"] == req.music_track), None)
                except Exception:  # noqa: BLE001 - library read should not break a question
                    track = None
                if track:
                    return f'The music is "{track["title"]}". Say "list music" for your tracks or "find music <words>" for more.' + pending
                return "The music is a track that is no longer in your library." + pending
            return 'The music is the generated ambient bed. Say "find music <words>" to pick a real track.' + pending
        if field == "video_styles":
            return self._style_list_text(req.style_profile)
        if field == "video_style":
            from app.services.styles import get_entry
            try:
                e = get_entry(self.pl.s.root, req.style_profile)
                return f'This short uses the {e.name} style ({e.category}): {e.description} Say "list styles" to see the others.'
            except ValueError:
                return f'This short uses the style "{req.style_profile}". Say "list styles" to see what is available.'
        if field == "colours":
            preset = req.theme_preset or "the style default"
            return f'Video colours: {preset}. Options: royal, midnight, forest, mono, or "default colours".'
        if field == "progress":
            p = self.db.get_project(pid)
            if p and p["status"] == "done":
                return "It's done. The video is ready to watch or download."
            return (self._status_text(pid) + f" Images: {len(made)} of {total}.").strip()
        if field == "captions":
            return ('Subtitles are on. Say "remove the subtitles" to turn them off.' if req.captions
                    else 'Subtitles are off. Say "add subtitles" to turn them on.')
        if field == "captions_size":
            return ('Subtitles come in one fixed size and style for now - I can turn them on or off, but not '
                    'resize or restyle them yet. They are ' + ('on.' if req.captions else 'off.'))
        if field == "voice_volume":
            return ('The narration level is fixed - the mix normalises the voice for you, so there is no voice '
                    'volume to turn. I can change the MUSIC volume: "louder music" or "turn the music down".')
        if field == "translate":
            return ("I can't translate or dub a short yet - the script, voice and subtitles stay in the language "
                    "it was written in.")
        if field == "publish":
            return ("I can't post or publish anywhere. Say \"download\" and post the MP4 yourself - it is sized "
                    "for Shorts, Reels and TikTok." + self._post_copy(pid))
        if field == "send":
            return "I can't send it to anyone. Say \"download\" and share the MP4 yourself."
        if field == "logo":
            return "I can't add a logo or watermark yet."
        if field == "loop":
            return "I can't make loops or GIFs - the output is a vertical MP4."
        if field == "font":
            return "The fonts and text styling come from the video style and can't be changed per short yet."
        if field == "crop":
            return "The format is fixed vertical 1080x1920 - I can't crop, rotate or reformat a short yet."
        if field == "effects":
            return ("I can't zoom, slow things down or speed the video up. The pace I CAN change is the narration: "
                    "\"slower narration\" or \"make the voice faster\".")
        if field == "script":
            script = self.pl.load_script(pid)
            if not script or not script.narration:
                return "There is no script yet - it is written while the short generates."
            return "The script:\n" + "\n".join(f"{i + 1}. {line}" for i, line in enumerate(script.narration))
        return HELP

    def _pending_music(self, pid: str) -> str:
        """Note a music change that is still queued or running, so the answer does not read as if the command was ignored."""
        for a in reversed(self.db.actions(pid)):  # newest first: the latest command is the one on its way
            if a["kind"] == "music_pick":
                return f' Setting "{a["args"].get("title", "a track")}" is {a["state"]}.'
            if a["kind"] == "music":
                return f' Turning music {"on" if a["args"].get("on") else "off"} is {a["state"]}.'
        return ""

    def _status_text(self, pid: str) -> str:
        jobs = self.jobs.active_jobs(pid)
        if not jobs:
            return "Nothing is running. " + ("The video is ready." if self.db.get_project(pid)["status"] == "done" else "")
        j = jobs[0]
        return f"Working: {j['stage']} ({round((j['progress'] or 0) * 100)}%)."

    def render_prepared_if_requested(self, pid: str, text: str) -> bool:
        """Accept the explicit render button/command only through signed-in standalone chat."""
        if not re.fullmatch(r"render (?:the )?(?:video|short)[.!]?", text.strip(), re.I):
            return False
        with self._lock:
            project = self.db.get_project(pid)
            if not project or project.get("owner"):
                raise ChatError("Use the owning project workspace to render this Short.")
            if not self.storyboard_ready(pid):
                raise ChatError("A storyboard must be ready and idle before it can render.")
            self.db.add_message(pid, "user", text.strip())
            self._queue(pid, "render_storyboard", {}, "Render the storyboard", "Rendering with the original style and scene settings.")
        return True

    def storyboard_ready(self, pid: str, job: dict | None = None) -> bool:
        """A finished, idle preparation requested from the staged creation flow."""
        if job is None:
            jobs = self.db.list_jobs(pid, 1)
            job = jobs[0] if jobs else None
        if not job or job["kind"] != "chat_action" or job["status"] != "done" or self.db.actions(pid):
            return False
        aid = json.loads(job["params"] or "{}").get("action_id")
        act = self.db.get_action(aid) if aid else None
        return bool(act and act["kind"] == "generate" and act["args"].get("storyboard_only")
                    and (self.pl.pdir(pid) / "scene_plan.json").is_file())

    def state(self, pid: str, after: int = 0) -> dict:
        p = self.db.get_project(pid)
        jobs = self.db.list_jobs(pid, 5)
        active = next((j for j in jobs if j["status"] in ("queued", "running")), None)
        job = active or (jobs[0] if jobs and jobs[0]["kind"] == "chat_action" else None)
        plan = self.pl.load_plan(pid)
        scenes = []
        for s in (plan.scenes if plan else []):
            asset = s.media if s.media and s.media.asset_id and Path(s.media.path).is_file() else None
            poster = f"/media/{asset.asset_id}" if asset else ""
            if asset and asset.kind == "video":
                poster += "/poster"
            scenes.append({"id": s.id, "index": s.index + 1, "narration": s.narration,
                           "image_url": poster, "media_kind": asset.kind if asset else "",
                           "needs_image": s.layout in (LayoutType.photo_headline, LayoutType.stat)})
        if p is None:  # it was just deleted via chat
            return {"deleted": True, "messages": []}
        cur = (job or {}).get("stage", "")
        idx = STAGES.index(cur) if cur in STAGES else -1
        stages = [{"name": n, "state": "done" if (job and job["status"] == "done") or i < idx else
                   ("failed" if job and job["status"] == "failed" else "running") if i == idx else "pending"}
                  for i, n in enumerate(STAGES)]
        script = self.pl.load_script(pid)
        result = self.result(pid) if p["status"] == "done" else None
        editor_ready = bool(result and result["video_url"] and job and job["status"] == "done"
                            and job["kind"] == "chat_action" and not self.db.actions(pid))
        return {"project": {"id": pid, "title": p["title"], "status": p["status"], "updated_at": p["updated_at"]},
                "messages": self.db.messages(pid, after),
                "job": ({"id": job["id"], "status": job["status"], "stage": job["stage"], "progress": job["progress"] or 0,
                         "attempt": job["attempts"], "error": job["error"],
                         "log": [ln for ln in (job["log"] or "").splitlines()[-6:]], "stages": stages} if job else None),
                "scenes": scenes, "queued": [{"id": q["id"], "summary": q["summary"], "state": q["state"]} for q in self.db.actions(pid)],
                "opening_hook": plan.opening_hook.model_dump() if plan and plan.opening_hook else None,
                "script": " ".join(script.narration) if script else "", "result": result, "editor_ready": editor_ready,
                "storyboard_ready": self.storyboard_ready(pid, job)}
