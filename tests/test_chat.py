"""Chat workflow. The pipeline is real (script, plan, TTS cache, image library, HyperFrames project build, MP4 checks);
only the engines at the edge are replaced: a tone-generating TTS engine, a flat-colour image backend, and a runner that
encodes a placeholder MP4 with ffmpeg instead of the HyperFrames CLI. Nothing here claims a real HyperFrames render."""
import io
import json
import math
import subprocess
import threading
import time
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.config import reset_settings
from app.schemas.models import ScenePlan
from app.services.chat import scripting
from app.services.chat.intents import looks_like_script, parse_llm, parse_rules
from app.services.chat.voices import VoiceSelector, detect_language, gender_of
from app.services.hyperframes.runner import CheckResult
from tests.conftest import login

SCRIPT = ("Every year millions of people travel to see the northern lights. The lights are caused by solar particles hitting the air. "
          "They appear most often near the poles. Winter nights give the clearest view. Clouds can hide them completely. "
          "Cameras often see more colour than your eyes do. Tour guides track the forecast every evening. "
          "Pack warm clothes and plan for a long wait. Follow for more science in sixty seconds.")


class ToneEngine:
    def __init__(self): self.calls = []
    def available(self): return True
    def synth(self, text, voice, language, speed, out):
        self.calls.append((text, voice))
        n = 24000 * max(1, len(text.split())) // 3
        with wave.open(str(out), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000)
            w.writeframes(b"".join(int(6000 * math.sin(i / 9)).to_bytes(2, "little", signed=True) for i in range(n)))


class ColourBackend:
    name = "fake"
    def __init__(self): self.calls, self.fail_on, self.gate, self.broken_from = [], set(), None, None
    def available(self): return True
    def generate(self, prompt, w, h, seed):
        if self.gate is not None:
            self.gate.wait(10)
        self.calls.append(prompt)
        if len(self.calls) in self.fail_on or (self.broken_from and len(self.calls) >= self.broken_from):
            raise RuntimeError("backend exploded")
        b = io.BytesIO(); Image.new("RGB", (w, h), (len(self.calls) * 20 % 255, 90, 160)).save(b, "PNG"); return b.getvalue()


class FfmpegRunner:
    """Stands in for the HyperFrames CLI. Encodes a real 1080x1920 MP4 of the planned duration so the output checks run."""
    def check(self, hf, timeout=0): return CheckResult(True, [], [], {})
    def snapshot(self, hf, times, out_dir, timeout=0): return []
    def render(self, hf, out, quality="standard", fps=30, timeout=0):
        plan = ScenePlan.model_validate_json((Path(hf).parent / "scene_plan.json").read_text())
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c=black:s=1080x1920:r={fps}:d={plan.duration}",
                        "-f", "lavfi", "-i", f"sine=frequency=300:duration={plan.duration}",
                        "-c:v", "libx264", "-preset", "ultrafast", "-threads", "2", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-shortest", "-f", "mp4", str(out)], check=True)
        return out


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    reset_settings()
    from app.main import create_app
    from app.context import build_app
    ctx = build_app()
    tts, be = ToneEngine(), ColourBackend()
    ctx.pipeline.tts.engines["piper"] = tts
    ctx.pipeline.tts.engines["kokoro"] = type("NoKokoro", (), {"available": lambda s: False})()   # hermetic: piper-path tests must not depend on kokoro being installed
    ctx.pipeline.imagegen.backends = [be]
    ctx.pipeline.runner = FfmpegRunner()
    ctx.pipeline.transcriber = type("NoWhisper", (), {"transcribe": lambda self, wav: []})()   # proportional word timing, no model load
    api = create_app(ctx)
    client = login(TestClient(api))
    yield ctx, client, tts, be, api.state.chat
    if be.gate is not None:
        be.gate.set()
    ctx.jobs.pool.shutdown(wait=True, cancel_futures=True)


def idle(ctx, pid, timeout=90):
    end = time.time() + timeout
    while time.time() < end:
        if not ctx.jobs.active_jobs(pid) and not ctx.db.actions(pid):
            return
        time.sleep(0.05)
    raise AssertionError("jobs did not settle: " + json.dumps(ctx.db.list_jobs(pid, 3), default=str)[:800])


def start(env, text=SCRIPT):
    ctx, c, *_ = env
    r = c.post("/api/chat", json={"text": text})
    assert r.status_code == 200, r.text
    pid = r.json()["project_id"]
    idle(ctx, pid)
    return pid


def say(env, pid, text):
    ctx, c, *_ = env
    r = c.post(f"/api/chat/{pid}/messages", json={"text": text})
    assert r.status_code == 200, r.text
    idle(ctx, pid)
    return c.get(f"/api/chat/{pid}").json()


# ------------------------------------------------------------------ intents
@pytest.mark.parametrize("text,kind,args", [
    ("make it shorter", "shorter", {}),
    ("Make it 45 seconds", "set_duration", {"seconds": 45}),
    ("make it 1 minute", "set_duration", {"seconds": 60}),
    ("change the voice", "change_voice", {}),
    ("use a female voice", "change_voice", {}),
    ("replace the third image", "replace_image", {"scene": 3}),
    ("replace image 2 with a sunset over the sea", "replace_image", {"scene": 2, "prompt": "a sunset over the sea"}),
    ("change the last scene picture", "replace_image", {"scene": -1}),
    ("more cinematic", "style", {"word": "cinematic"}),
    ("make it darker", "style", {"word": "darker"}),
    ("add subtitles", "captions", {"on": True}),
    ("remove the subtitles", "captions", {"on": False}),
    ("no music please", "music", {"on": False}),
    ("regenerate everything", "regenerate_all", {}),
    ("change the introduction", "change_intro", {}),
    ("stop", "stop", {}),
    ("retry", "retry", {}),
    ("how is it going?", "status", {}),
    ("are you finished?", "status", {}),
    ("is it done yet?", "status", {}),
    ("done yet?", "status", {}),
    ("is it finished", "status", {}),
    ("are we done?", "status", {}),
    ("hello", "smalltalk", {"tone": "greeting"}),
    ("hi!", "smalltalk", {"tone": "greeting"}),
    ("good morning", "smalltalk", {"tone": "greeting"}),
    ("thanks", "smalltalk", {"tone": "thanks"}),
    ("thank you so much", "smalltalk", {"tone": "thanks"}),
    ("cheers!", "smalltalk", {"tone": "thanks"}),
    ("great", "smalltalk", {"tone": "ack"}),
    ("sounds good", "smalltalk", {"tone": "ack"}),
    ("got it", "smalltalk", {"tone": "ack"}),
    ("make it better", "clarify_edit", {}),
    ("improve it", "clarify_edit", {}),
    ("can you make this better?", "clarify_edit", {}),
    ("polish the video", "clarify_edit", {}),
    ("make it nicer", "clarify_edit", {}),
    ("is the video ready", "status", {}),
    ("any update?", "status", {}),
    ("still working on it?", "status", {}),
    ("how far are we", "status", {}),
    ("eta?", "status", {}),
    ("how long will it take", "status", {}),
    ("make the captions bigger", "project_info", {"field": "captions_size"}),
    ("are captions on?", "project_info", {"field": "captions"}),
    ("turn the music down", "music_volume", {}),
    ("louder music", "music_volume", {}),
    ("use a different song", "music_list", {}),
    ("pick another track", "music_list", {}),
    ("change the music", "music_list", {}),
    ("change the music to midnight run", "music_pick", {"title": "midnight run"}),
    ("use the library photo of the goat for scene 2", "library_asset", {}),
    ("open the library", "library_info", {}),
    ("show me the library images", "library_info", {}),
    ("show me the script", "project_info", {"field": "script"}),
    ("what's the script", "project_info", {"field": "script"}),
    ("new short about tides", "new_project", {"topic": "tides"}),
    ("make another one about the army goat", "new_project", {"topic": "the army goat"}),
    ("start a new project", "new_project", {"topic": ""}),
    ("make a new short about the royals", "new_project", {"topic": "the royals"}),
    ("the music is annoying", "music_list", {}),
    ("less dramatic", "style", {"clear": True}),
    ("tone it down", "style", {"clear": True}),
    ("different pictures", "regenerate_images", {}),
    ("I don't like the images", "regenerate_images", {}),
    ("60 seconds", "set_duration", {"seconds": 60}),
    ("show me the goat video", "open_project", {"title": "goat"}),
    ("how's the goat video doing", "project_info", {"field": "project_status", "name": "goat"}),
    ("is the goat one done", "project_info", {"field": "project_status", "name": "goat"}),
    ("anything running", "queue", {}),
    ("what are you working on", "queue", {}),
    ("cancel the queue", "stop", {}),
    ("when will it be done", "status", {}),
    ("are we there yet", "status", {}),
    ("start from scratch", "regenerate_all", {}),
    ("make the whole thing again", "regenerate_all", {}),
    ("the subtitles are too small", "project_info", {"field": "captions_size"}),
    ("put words on screen", "captions", {"on": True}),
    ("get rid of scene one", "scene_remove", {"scene": 1}),
    ("insert a scene about taxes after scene 2", "scene_add", {"text": "taxes", "after": 2}),
    ("how long is the video", "project_info", {"field": "duration"}),
    ("what's this video called", "project_info", {"field": "title"}),
    ("what style is it using", "project_info", {"field": "engine"}),
    ("is music on", "project_info", {"field": "music"}),
    ("make the images more colorful", "style", {"word": "colorful"}),
    ("warmer colours", "style", {"word": "warmer"}),
    ("black and white", "colours", {"preset": "mono"}),
    ("make another copy", "duplicate", {}),
    ("all my projects", "list_projects", {}),
    ("count my videos", "list_projects", {}),
    ("delete everything", "project_info", {"field": "delete_all"}),
    ("pause it", "project_info", {"field": "pause"}),
    ("make it for instagram", "project_info", {"field": "platform"}),
    ("the ending is weak", "project_info", {"field": "outro"}),
    ("the intro is boring", "change_intro", {}),
    ("write a script about dinosaurs", "new_project", {"topic": "dinosaurs"}),
    ("commands", "help", {}),
    ("thanks a lot", "smalltalk", {"tone": "thanks"}),
    ("love it", "smalltalk", {"tone": "ack"}),
    ("give me the zip", "download", {}),
    ("preview it", "download", {}),
    ("clear the queue", "stop", {}),
    ("new voiceover please", "revoice", {}),
    ("crowd sounds", "sfx", {"on": True}),
    ("slower", "voice_speed", {"direction": "down"}),
    ("faster", "voice_speed", {"direction": "up"}),
    ("swap scene 2 and scene 3", "scene_move", {"scene": 2, "to": 3, "swap": True}),
    ("move the intro to the end", "scene_move", {"scene": 1, "to": -1}),
    ("change what it says in scene 2 to hello", "scene_say", {"scene": 2, "text": "hello"}),
    ("yes", "smalltalk", {"tone": "ack"}),
    ("never mind", "smalltalk", {"tone": "ack"}),
    ("show me my images", "library_info", {}),
    ("use the goat photo for scene 1", "library_asset", {"scene": 1}),
    ("what model are the images using", "project_info", {"field": "image_model"}),
    ("are the images done", "project_info", {"field": "media"}),
    ("what did I just change", "project_info", {"field": "undo_info"}),
    ("the voice sounds robotic", "list_voices", {}),
    ("I hate this voice", "list_voices", {}),
    ("use a british accent", "change_voice", {}),
    ("turn it up", "project_info", {"field": "voice_volume"}),
    ("quieter please", "project_info", {"field": "voice_volume"}),
    ("who are you", "project_info", {"field": "persona"}),
    ("what's the weather", "project_info", {"field": "out_of_scope"}),
    ("make the video slower", "project_info", {"field": "effects"}),
    ("where's my video", "download", {}),
    ("do it again", "regenerate_all", {}),
    ("add an end card", "project_info", {"field": "outro"}),
    ("play ocean waves", "music_pick", {"title": "ocean waves"}),
    ("about a minute long", "set_duration", {"seconds": 60}),
    ("90 seconds please", "set_duration", {"seconds": 90}),
    ("tell me a joke", "project_info", {"field": "out_of_scope"}),
    ("clear the library", "project_info", {"field": "library_delete"}),
    ("make the music stop", "music", {"on": False}),
    ("how loud is the music", "music_volume", {}),
    ("music at 30 percent", "music_volume", {"value": 0.3}),
    ("make the title shorter", "project_info", {"field": "title_edit"}),
    ("what's the default voice", "settings_show", {}),
    ("surprise me", "new_project", {"topic": ""}),
    ("take me to the library", "library_info", {}),
    ("what's playing", "project_info", {"field": "music"}),
    ("next track", "music_list", {}),
    ("queue status", "queue", {}),
    ("what videos do I have", "list_projects", {}),
    ("make one about coffee", "new_project", {"topic": "coffee"}),
    ("another about the army goat", "new_project", {"topic": "the army goat"}),
    ("what does scene 2 say", "project_info", {"field": "scene_text", "name": "2"}),
    ("cheers mate", "smalltalk", {"tone": "thanks"}),
    ("bye", "smalltalk", {"tone": "ack"}),
    ("that didn't work", "project_info", {"field": "undo_info"}),
    ("it's broken", "project_info", {"field": "undo_info"}),
    ("revert everything", "project_info", {"field": "undo_info"}),
    ("no sound", "project_info", {"field": "voice_volume"}),
    ("can you add a sound effect from my own file", "project_info", {"field": "sfx_upload"}),
    ("can you add music from youtube?", "project_info", {"field": "music_youtube_info"}),
    ("use music from youtube", "project_info", {"field": "music_youtube_info"}),
    ("is there a way to use a youtube song?", "project_info", {"field": "music_youtube_info"}),
    ("make a short about youtube music trends", "new_project", {"topic": "youtube music trends"}),
    ("add music from youtube https://youtu.be/abcdefghijk", "music_youtube",
     {"video_id": "abcdefghijk", "url": "https://youtu.be/abcdefghijk"}),
    ("add a custom sound effect", "project_info", {"field": "sfx_upload"}),
])
def test_rule_intents(text, kind, args):
    it = parse_rules(text)
    assert it is not None and it.kind == kind, (text, it)
    for k, v in args.items():
        assert it.args.get(k) == v


@pytest.mark.parametrize("text", [
    "a 10 second short about how bees make honey",       # 'make' belongs to the topic, not a command
    "a 30 second video about set theory",                # 'set' belongs to the topic
    "a 10 second short about why the sky is blue at dusk",
    "a 20 second short about why the sea is blue",
])
def test_create_phrases_with_durations_are_not_commands(text):
    assert parse_rules(text) is None, text  # the home page turns these into a new Short


def test_smalltalk_and_vague_edits_do_not_get_the_help_wall(env):
    pid = start(env)
    st = say(env, pid, "thanks")
    last = [m for m in st["messages"] if m["role"] == "assistant"][-1]["text"]
    assert "welcome" in last.lower() and "Create: paste a script" not in last
    st = say(env, pid, "hello")
    last = [m for m in st["messages"] if m["role"] == "assistant"][-1]["text"]
    assert last.lower().startswith("hi") and "Create: paste a script" not in last
    st = say(env, pid, "make it better")
    last = [m for m in st["messages"] if m["role"] == "assistant"][-1]["text"]
    assert "what should I change" in last and "Create: paste a script" not in last


def test_real_commands_still_win_over_smalltalk_and_clarify():
    assert parse_rules("make it shorter").kind == "shorter"
    assert parse_rules("make it about 45 seconds").kind == "set_duration"
    assert parse_rules("thanks, but make it shorter").kind == "shorter"
    assert parse_rules("could you give it a bit of a punchier feel") is None  # still the LLM's call


def test_unknown_message_falls_to_llm_which_is_validated():
    class LLM:
        def __init__(self, out): self.out = out
        def complete(self, p, json_mode=False): return self.out
    assert parse_rules("could you give it a bit of a punchier feel") is None
    assert parse_llm("x", LLM('{"kind": "style", "note": "punchy"}')).kind == "style"
    assert parse_llm("x", LLM('{"kind": "delete_everything"}')) is None      # outside the whitelist
    assert parse_llm("x", LLM("not json")) is None
    assert parse_llm("x", None) is None


def test_script_vs_idea():
    assert looks_like_script(SCRIPT) and not looks_like_script("a video about the moon")


# ------------------------------------------------------------------ voices
class T:
    def __init__(self, piper=True, kokoro=False):
        from app.services.voice.piper_catalog import PIPER_VOICES
        self.v = PIPER_VOICES
        self.engines = {"piper": type("E", (), {"available": lambda s: piper})(),
                        "kokoro": type("E", (), {"available": lambda s: kokoro})(),
                        "gtts": type("E", (), {"available": lambda s: False})()}
    def voices(self, e):
        if e == "kokoro":
            return ["af_heart", "af_bella", "am_michael", "am_adam", "bf_isabella", "bm_george", "es_karen"]
        return self.v


def test_kokoro_is_the_default_chat_voice_when_available():
    s = VoiceSelector(T(kokoro=True))
    p = s.pick("The government announced a new report on market prices today, officials said.")
    assert p.engine == "kokoro" and p.voice.startswith(("a", "b")) and "neural" in p.reason
    assert gender_of(p.voice) == "male"  # news tone prefers male
    p2 = s.pick("Once a mother told her child a story about love and family they always remember.")
    assert p2.engine == "kokoro" and gender_of(p2.voice) == "female"
    pick, _ = s.from_request("try George", "af_heart", "en")
    assert pick.engine == "kokoro" and pick.voice == "bm_george"
    pick, _ = s.from_request("use a female voice", "am_michael", "en")
    assert pick.engine == "kokoro" and gender_of(pick.voice) == "female"
    pick, _ = s.from_request("more british", "af_heart", "en")
    assert pick.voice.startswith("b")
    # list_voices surface shows the kokoro set for English
    assert "af_heart" in s.candidates("en")
    # a language kokoro does not cover falls back to piper candidates
    assert all(v.startswith("pt_") or v[:2] in ("af", "am", "bf", "bm") for v in s.candidates("pt"))


def test_new_shorts_default_to_the_configured_piper_voice():
    """Stefan 9 Dec: default voice is the female Piper en_GB-alba-medium, whatever the script tone; asking for another voice still works."""
    t = T(kokoro=True)
    t.s = type("S", (), {"piper_voice": "en_GB-alba-medium"})()
    s = VoiceSelector(t)
    for text in ("The government announced a new report on market prices today, officials said.",
                 "Once a mother told her child a story about love and family they always remember."):
        p = s.pick(text)
        assert (p.engine, p.voice) == ("piper", "en_GB-alba-medium"), p
    pick, _ = s.from_request("try George", "en_GB-alba-medium", "en")
    assert pick is not None and pick.voice != "en_GB-alba-medium"
    t.engines["piper"] = type("E", (), {"available": lambda self: False})()
    assert s.pick("The government announced a new report today, officials said.").engine == "kokoro"  # no Piper: old behaviour


def test_voice_choice_explains_and_respects_request():
    s = VoiceSelector(T())
    p = s.pick("The government announced a new report on market prices today, officials said.")
    assert p.engine == "piper" and p.voice.startswith("en_") and p.reason
    pick, _ = s.from_request("use a female voice", "en_GB-alan-medium", "en")
    assert gender_of(pick.voice) == "female"
    pick, _ = s.from_request("try Ryan", "en_GB-alan-medium", "en")
    assert "ryan" in pick.voice
    pick, _ = s.from_request("more american", "en_GB-alan-medium", "en")
    assert pick.voice.startswith("en_US")
    assert s.from_request("hmm", "en_GB-alan-medium", "en")[0] is None
    none, why = VoiceSelector(T(piper=False)).from_request("a woman", "x", "en")
    assert none is None and why


def test_voice_selection_request_never_routes_to_upload():
    # Stefan: asking for a British female Kokoro voice must select an installed voice, never the clone flow
    from app.services.chat.intents import parse_rules as rule_intents
    for phrase in ["use a british female kokoro voice", "add a british female voice",
                   "change the voice to a british woman"]:
        assert rule_intents(phrase).kind == "change_voice", phrase
    for phrase in ["upload my voice", "clone my voice", "add a voice sample", "record my own voice"]:
        assert rule_intents(phrase).kind == "upload_voice", phrase
    s = VoiceSelector(T(kokoro=True))
    pick, _ = s.from_request("use a british female kokoro voice", "bm_george", "en")
    assert pick.engine == "kokoro" and pick.voice == "bf_isabella"


def test_language_detection():
    assert detect_language("Aceasta este o poveste despre un om care a plecat din sat și nu s-a mai întors niciodată acasă") == "ro"
    assert detect_language(SCRIPT) == "en"


# ------------------------------------------------------------------ script edits
def test_shorten_drops_tail_beats_verbatim_and_keeps_hook_and_cta():
    from app.services.script.generator import script_from_text
    s = script_from_text(SCRIPT)
    out, dropped = scripting.shorten(s, 0.6)
    assert out.hook == s.hook and out.cta == s.cta
    assert [b.text for b in out.sections] == [b.text for b in s.sections][:len(out.sections)]   # nothing reworded
    assert dropped and scripting.words(out) < scripting.words(s)


# ------------------------------------------------------------------ end to end (real pipeline, edge engines faked)
def test_script_to_video_in_one_message(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    st = c.get(f"/api/chat/{pid}").json()
    assert st["result"]["status"] == "done" and st["result"]["resolution"] == "1080x1920"
    assert Path(ctx.db.get_project(pid)["output"]).exists()
    assert st["result"]["scenes"] == len(st["scenes"]) and all(s["image_url"] for s in st["scenes"] if s["needs_image"])
    assert any(m["kind"] == "plan" and "Voice:" in m["text"] for m in st["messages"])     # voice is chosen and explained
    assert any(m["kind"] == "result" for m in st["messages"])
    assert c.get(st["result"]["video_url"]).status_code == 200
    assert ctx.pipeline.load_script(pid).approved                       # a pasted script is never rewritten
    assert " ".join(ctx.pipeline.load_script(pid).narration) == " ".join(SCRIPT.split())


def test_voice_change_reuses_images_and_only_resynthesises(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    imgs, spoke = len(be.calls), len(tts.calls)
    before = {s.id: s.media.asset_id for s in ctx.pipeline.load_plan(pid).scenes if s.media}
    st = say(env, pid, "use a male voice that is more american")
    assert len(be.calls) == imgs                                             # no image was regenerated
    assert len(tts.calls) > spoke and all(v.startswith("en_US") for _, v in tts.calls[spoke:])
    assert {s.id: s.media.asset_id for s in ctx.pipeline.load_plan(pid).scenes if s.media} == before
    assert ctx.pipeline.request(pid).voice.startswith("en_US")


def test_replace_third_image_touches_only_that_scene(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    n, spoke = len(be.calls), len(tts.calls)
    before = [s.media.asset_id if s.media else None for s in ctx.pipeline.load_plan(pid).scenes]
    say(env, pid, "replace the third image")
    after = [s.media.asset_id if s.media else None for s in ctx.pipeline.load_plan(pid).scenes]
    assert len(be.calls) == n + 1 and len(tts.calls) == spoke
    assert [i for i, (a, b) in enumerate(zip(before, after)) if a != b] == [2]


def test_subtitles_toggle_only_rerenders(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    n, spoke = len(be.calls), len(tts.calls)
    st = say(env, pid, "add subtitles")
    assert ctx.pipeline.request(pid).captions is True and st["result"]["captions"] is True
    assert (len(be.calls), len(tts.calls)) == (n, spoke)


def test_style_direction_regenerates_every_image_with_the_style(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    n, scenes = len(be.calls), sum(1 for s in ctx.pipeline.load_plan(pid).scenes if s.media)
    say(env, pid, "more cinematic")
    assert len(be.calls) == n + scenes and all("cinematic" in p for p in be.calls[n:])


def test_shorter_reuses_everything_that_stays(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    old = ctx.pipeline.load_plan(pid)
    n, spoke = len(be.calls), len(tts.calls)
    say(env, pid, "make it shorter")
    new = ctx.pipeline.load_plan(pid)
    assert len(new.scenes) < len(old.scenes) and new.duration < old.duration
    assert len(be.calls) <= n + 1 and len(tts.calls) <= spoke + 2       # at most the one scene whose beats were regrouped is redone
    keep = {x.narration: x.media.asset_id if x.media else None for x in old.scenes}
    assert all(keep.get(x.narration) == (x.media.asset_id if x.media else None) for x in new.scenes if x.narration in keep)


def test_longer_without_llm_is_refused_not_faked(env):
    ctx, c, tts, be, chat = env
    chat.llm = None
    pid = start(env)
    st = say(env, pid, "make it 80 seconds")
    assert any("language model" in m["text"] for m in st["messages"] if m["role"] == "assistant")
    assert ctx.pipeline.load_plan(pid).duration < 60 and not ctx.db.actions(pid)


def test_longer_with_llm_adds_beats(env):
    ctx, c, tts, be, chat = env
    class LLM:
        def complete(self, p, json_mode=False): return "Auroras also happen on other planets. Jupiter has them too."
    chat.llm = LLM()
    pid = start(env)
    n = len(ctx.pipeline.load_plan(pid).scenes)
    say(env, pid, "make it longer")
    assert len(ctx.pipeline.load_plan(pid).scenes) > n


def test_change_intro_uses_given_text_verbatim(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    n = len(be.calls)
    say(env, pid, 'change the introduction to "Nobody warns you how cold it gets."')
    assert ctx.pipeline.load_script(pid).hook == "Nobody warns you how cold it gets."
    assert len(be.calls) <= n + 1                                          # only the new first scene may need an image


def test_toggle_in_desired_state_does_not_rerender(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    say(env, pid, "add subtitles")
    assert ctx.pipeline.request(pid).captions is True
    acts = len(ctx.db.actions(pid))
    st = say(env, pid, "add subtitles")
    last = [m for m in st["messages"] if m["role"] == "assistant"][-1]["text"]
    assert "already on" in last and len(ctx.db.actions(pid)) == acts      # no job, no re-render


def test_caption_questions_do_not_toggle(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    st = say(env, pid, "make the captions bigger")
    last = [m for m in st["messages"] if m["role"] == "assistant"][-1]["text"]
    # resizing subtitles is not supported: the honest answer explains that, without toggling
    assert "one fixed size" in last.lower()
    assert ctx.pipeline.request(pid).captions is False and not ctx.db.actions(pid)


def test_music_volume_steps_down_and_only_rerenders(env):
    from pathlib import Path as P
    ctx, c, tts, be, chat = env
    pid = start(env)
    n, spoke = len(be.calls), len(tts.calls)
    assert ctx.pipeline.request(pid).music_volume == 0.6
    say(env, pid, "turn the music down")
    assert ctx.pipeline.request(pid).music_volume == 0.4
    assert (len(be.calls), len(tts.calls)) == (n, spoke)                    # re-render only: images and narration reused
    assert 'data-volume="0.4"' in (P(ctx.db.get_project(pid)["dir"]) / "hf/index.html").read_text()


def test_music_volume_explicit_percent(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    say(env, pid, "set music volume to 25%")
    assert ctx.pipeline.request(pid).music_volume == 0.25


def test_music_volume_question_answers_without_a_job(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    st = say(env, pid, "what's the music volume")
    last = [m for m in st["messages"] if m["role"] == "assistant"][-1]["text"]
    assert "60%" in last and not ctx.db.actions(pid)


def test_music_volume_with_the_music_off_is_refused(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    say(env, pid, "no music")
    acts = len(ctx.db.actions(pid))
    st = say(env, pid, "turn the music down")
    last = [m for m in st["messages"] if m["role"] == "assistant"][-1]["text"]
    assert "music is off" in last.lower() and len(ctx.db.actions(pid)) == acts


def test_script_is_readable_from_chat(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    st = say(env, pid, "show me the script")
    last = [m for m in st["messages"] if m["role"] == "assistant"][-1]["text"]
    assert "1." in last and SCRIPT.split()[0] in last


def test_home_new_short_phrase_creates_with_the_subject(env):
    ctx, c, _, _, chat = env

    class LLM:
        def complete(self, p, json_mode=False):
            return "Three Hearts, One Octopus"

    chat.llm = LLM()
    r = c.post("/api/chat", json={"text": "make a new short about why octopuses have three hearts"})
    assert r.status_code == 200, r.text
    pid = r.json()["project_id"]
    idle(ctx, pid)
    assert ctx.pipeline.request(pid).topic == "why octopuses have three hearts"


def test_home_new_short_without_a_subject_asks(env):
    ctx, c, _, _, chat = env
    r = c.post("/api/chat", json={"text": "start a new project"})
    assert r.status_code == 422 and "subject" in r.json()["detail"]
    assert ctx.db.list_projects() == []


def test_new_short_from_chat_creates_a_separate_project(env):
    ctx, c, tts, be, chat = env

    class LLM:
        def complete(self, p, json_mode=False):
            return "The tide comes in at dusk. It pulls back before dark. The sand keeps the shape of both."

    chat.llm = LLM()
    pid = start(env)
    before = {p["id"] for p in ctx.db.list_projects(60)}
    r = c.post(f"/api/chat/{pid}/messages", json={"text": "new short about the tides at dusk"})
    assert r.status_code == 200, r.text
    nav = r.json().get("navigate", "")                                        # one-off redirect to the new chat
    assert nav.startswith("/chat/") and not nav.endswith(pid)
    new_pid = nav.rsplit("/", 1)[-1]
    idle(ctx, new_pid)
    assert new_pid not in before and ctx.db.get_project(new_pid)               # a real separate project
    assert ctx.pipeline.request(new_pid).topic == "the tides at dusk"
    assert ctx.pipeline.request(pid).topic != "the tides at dusk"             # the original is untouched
    body = c.get(f"/api/chat/{pid}").json()                                   # nothing navigable stored in history (#18)
    assert "navigate" not in body


def test_new_short_without_a_topic_asks_for_one(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    before = len(ctx.db.list_projects(60))
    st = say(env, pid, "start a new project")
    last = [m for m in st["messages"] if m["role"] == "assistant"][-1]["text"]
    assert "new short about" in last and "navigate" not in st
    assert len(ctx.db.list_projects(60)) == before                             # nothing created


def test_library_asset_by_id_swaps_the_scene_image(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    plan = ctx.pipeline.load_plan(pid)
    photo = [i for i, s in enumerate(plan.scenes) if s.media]
    src, dst = photo[1], photo[0]
    aid = plan.scenes[src].media.asset_id
    n = len(be.calls)
    say(env, pid, f"use library image {aid} for scene {dst + 1}")
    assert ctx.pipeline.load_plan(pid).scenes[dst].media.asset_id == aid
    assert len(be.calls) == n                                               # re-render only, nothing generated


def test_library_asset_search_single_match_swaps_directly(env):
    ctx, c, tts, be, chat = env
    pid = start(env)                                                        # generation fills the library with SCRIPT images
    n = len(be.calls)
    st = say(env, pid, "use the library photo of the northern lights for scene 2")   # one library hit
    msgs = [m for m in st["messages"] if m["role"] == "assistant"]
    ack = next(m for m in msgs if "from your library" in (m.get("content") or m.get("text") or ""))
    assert not (ack.get("data") or {}).get("links")                        # no tap chips on a single match
    assert msgs[-1]["content" if "content" in msgs[-1] else "text"].startswith("Your Short is ready")  # re-rendered
    assert len(be.calls) == n                                               # nothing generated


def test_library_asset_search_offers_tap_chips_when_ambiguous(env):
    ctx, c, tts, be, chat = env
    pid = start(env)                                                        # generation fills the library with SCRIPT images
    n = len(be.calls)
    st = say(env, pid, "use the library photo of Year Millions People for scene 2")   # matches every SCRIPT image
    msgs = [m for m in st["messages"] if m["role"] == "assistant"]
    last = msgs[-1]
    fills = [(l or {}).get("fill", "") for l in (last.get("data") or {}).get("links", [])]
    assert fills and all(f.startswith("use library image ") and f.endswith(" for scene 2") for f in fills)
    assert not ctx.db.actions(pid)                                          # no job until a chip is tapped
    assert len(be.calls) == n                                               # nothing generated


def test_library_asset_without_a_match_says_so(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    st = say(env, pid, "use the library photo of a purple elephant for scene 2")
    last = [m for m in st["messages"] if m["role"] == "assistant"][-1]["text"]
    assert "no library image matches" in last.lower() and not ctx.db.actions(pid)


def test_music_youtube_link_sets_the_track(env, monkeypatch, tmp_path):
    import subprocess as sp
    ctx, c, tts, be, chat = env
    pid = start(env)
    src = tmp_path / "yt.mp3"
    sp.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:d=4", str(src)], check=True)
    def fake_add(vid, title=""):
        meta = {"id": "yt" + vid, "title": "Never Gonna Give You Up", "path": str(src), "duration_s": 4.0,
                "source": "youtube-video", "licence_status": "unverified", "attribution_required": "unknown",
                "licence_note": "x", "added": time.time()}
        (ctx.pipeline.music.dir / ("yt" + vid + ".json")).write_text(json.dumps(meta))
        return meta
    monkeypatch.setattr(ctx.pipeline.music, "add_from_youtube_video", fake_add)
    n = len(be.calls)
    st = say(env, pid, "use this as the music https://youtu.be/dQw4w9WgXcQ")
    assert len(be.calls) == n  # re-render reuses every image; nothing new generated
    req = ctx.pipeline.request(pid)
    assert req.music and req.music_track == "ytdQw4w9WgXcQ"
    msgs = "\n".join((m.get("content") or m.get("text") or "") for m in st["messages"] if m["role"] == "assistant")
    assert "youtube link" in msgs.lower() and "licence" in msgs.lower()


def test_music_youtube_link_failure_is_honest(env, monkeypatch):
    from app.services.audio.library import MusicError
    ctx, c, tts, be, chat = env
    pid = start(env)
    def boom(vid, title=""):
        raise MusicError("could not reach that YouTube video (private, removed, or region-locked?)")
    monkeypatch.setattr(ctx.pipeline.music, "add_from_youtube_video", boom)
    st = say(env, pid, "https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    last = [m for m in st["messages"] if m["role"] == "assistant"][-1]
    body = (last.get("content") or last.get("text") or "").lower()
    assert "could not use that youtube link" in body and not ctx.db.actions(pid)
    assert not ctx.pipeline.request(pid).music_track


def test_make_a_short_about_a_youtube_link_is_not_music(env):
    from app.services.chat.intents import parse_rules
    i = parse_rules("make a short about https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert i is None or i.kind != "music_youtube"


def _fake_models(monkeypatch, installed=("sdxs-512-0.9", "sd-turbo")):
    import app.services.chat.service as chatsvc
    monkeypatch.setattr(chatsvc, "offline_models_status",
                        lambda s: [{"id": m, "installed": m in installed} for m in ("sdxs-512-0.9", "sd-turbo")])


def test_image_model_switch_regenerates_with_the_new_model(env, monkeypatch):
    ctx, c, tts, be, chat = env
    pid = start(env)
    _fake_models(monkeypatch)
    ctx.pipeline.s.image_offline_model = "sdxs-512-0.9"      # pin the starting default so the switch is real
    seen = []
    orig = ctx.pipeline.imagegen.generate
    monkeypatch.setattr(ctx.pipeline.imagegen, "generate",
                        lambda prompt, **kw: (seen.append(kw.get("model")), orig(prompt, **kw))[1])
    n = len(be.calls)
    st = say(env, pid, "use sd-turbo for the images")
    assert ctx.pipeline.request(pid).image_model == "sd-turbo"
    assert len(be.calls) > n and seen and all(m == "sd-turbo" for m in seen)   # every image regenerated with the model
    msgs = "\n".join((m.get("content") or m.get("text") or "") for m in st["messages"] if m["role"] == "assistant")
    assert "sd-turbo" in msgs
    st = say(env, pid, "what image model is this")
    last = [m for m in st["messages"] if m["role"] == "assistant"][-1]
    assert "sd-turbo" in (last.get("content") or last.get("text") or "")


def test_image_model_already_in_use_and_not_installed_are_honest(env, monkeypatch):
    ctx, c, tts, be, chat = env
    pid = start(env)
    _fake_models(monkeypatch, installed=("sdxs-512-0.9",))   # sd-turbo NOT on the server
    ctx.pipeline.s.image_offline_model = "sdxs-512-0.9"      # this test pins the old default explicitly
    n = len(be.calls)
    st = say(env, pid, "use sd-turbo for the images")
    last = [m for m in st["messages"] if m["role"] == "assistant"][-1]
    body = (last.get("content") or last.get("text") or "").lower()
    assert "not installed" in body and ctx.pipeline.request(pid).image_model == "" and len(be.calls) == n
    st = say(env, pid, "what image model is this")
    last = [m for m in st["messages"] if m["role"] == "assistant"][-1]
    assert "default" in (last.get("content") or last.get("text") or "").lower()
    st = say(env, pid, "use sdxs-512-0.9 for the images")    # same as the running default
    last = [m for m in st["messages"] if m["role"] == "assistant"][-1]
    assert "already uses" in (last.get("content") or last.get("text") or "").lower() and len(be.calls) == n


def _order(ctx, pid):
    return [s.narration[:40] for s in ctx.pipeline.load_plan(pid).scenes]


def test_scene_move_reorders_and_rerenders_reusing_everything(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    before = _order(ctx, pid)
    n_img, n_vo = len(be.calls), len(tts.calls)
    say(env, pid, "move scene 3 to position 1")
    after = _order(ctx, pid)
    assert after[0] == before[2] and after[1] == before[0] and after[2] == before[1] and after[3:] == before[3:]
    plan = ctx.pipeline.load_plan(pid)
    for i, s in enumerate(plan.scenes):                     # timeline re-laid, words inside their scene
        assert s.index == i and (i == 0 or s.start >= plan.scenes[i - 1].end - 1e-3)
        assert all(s.start - 1e-3 <= w.start <= w.end <= s.end + 1e-3 for w in s.words)
    assert len(be.calls) == n_img and len(tts.calls) == n_vo   # images and narration reused
    say(env, pid, "swap scenes 1 and 2")
    assert _order(ctx, pid)[:2] == [after[1], after[0]]


def test_scene_move_out_of_range_and_no_op_are_honest(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    total = len(ctx.pipeline.load_plan(pid).scenes)
    st = say(env, pid, f"move scene {total + 5} to position 1")
    last = [m for m in st["messages"] if m["role"] == "assistant"][-1]
    assert f"has {total} scenes" in (last.get("content") or last.get("text") or "") and not ctx.db.actions(pid)
    st = say(env, pid, "move scene 2 to position 2")
    last = [m for m in st["messages"] if m["role"] == "assistant"][-1]
    assert "already in position" in (last.get("content") or last.get("text") or "") and not ctx.db.actions(pid)


def test_undo_reverts_and_redoes_the_last_change(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    say(env, pid, "turn the music down")                    # 0.6 -> 0.4, snapshot saved
    assert abs(ctx.pipeline.request(pid).music_volume - 0.4) < 1e-6
    say(env, pid, "undo")
    assert abs(ctx.pipeline.request(pid).music_volume - 0.6) < 1e-6
    say(env, pid, "undo")                                    # toggles back
    assert abs(ctx.pipeline.request(pid).music_volume - 0.4) < 1e-6
    say(env, pid, "add subtitles")                           # another undoable change replaces the snapshot
    say(env, pid, "undo")
    assert not ctx.pipeline.request(pid).captions and abs(ctx.pipeline.request(pid).music_volume - 0.4) < 1e-6


def test_undo_with_nothing_undoable_is_honest(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    st = say(env, pid, "undo")
    last = [m for m in st["messages"] if m["role"] == "assistant"][-1]
    assert "nothing i can undo" in (last.get("content") or last.get("text") or "").lower() and not ctx.db.actions(pid)
    say(env, pid, "turn the music down")                    # undoable, then a script edit clears the snapshot
    say(env, pid, "scene 2 should say the aurora dances over the ice")
    st = say(env, pid, "undo")
    last = [m for m in st["messages"] if m["role"] == "assistant"][-1]
    assert "nothing i can undo" in (last.get("content") or last.get("text") or "").lower()
    assert abs(ctx.pipeline.request(pid).music_volume - 0.4) < 1e-6   # the volume change stays; only undo was refused


def test_voice_speed_steps_reverb_and_bounds(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    n_vo, n_img = len(tts.calls), len(be.calls)
    say(env, pid, "slower narration")
    assert abs(ctx.pipeline.request(pid).voice_speed - 0.85) < 1e-6
    assert len(tts.calls) > n_vo and len(be.calls) == n_img          # re-recorded, images reused
    say(env, pid, "what's the voice speed")
    last = [m for m in st_msgs(env, pid)][-1]
    assert "85%" in last
    for _ in range(3):
        say(env, pid, "slower narration")
    assert abs(ctx.pipeline.request(pid).voice_speed - 0.5) < 1e-6   # clamped at 50%
    st = say(env, pid, "slower narration")
    last = [m for m in st["messages"] if m["role"] == "assistant"][-1]
    assert "as slow as i go" in (last.get("content") or last.get("text") or "").lower()


def st_msgs(env, pid):
    ctx, c, *_ = env
    return [(m.get("content") or m.get("text") or "") for m in c.get(f"/api/chat/{pid}").json()["messages"] if m["role"] == "assistant"]


def test_caption_size_is_an_honest_not_supported(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    st = say(env, pid, "make the captions bigger")
    last = [m for m in st["messages"] if m["role"] == "assistant"][-1]
    body = (last.get("content") or last.get("text") or "").lower()
    assert "fixed size" in body and "not resize" in body and not ctx.db.actions(pid)


def test_scene_say_without_text_asks(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    st = say(env, pid, "change what scene 2 says")
    last = [m for m in st["messages"] if m["role"] == "assistant"][-1]
    assert "what should scene 2 say" in (last.get("content") or last.get("text") or "").lower() and not ctx.db.actions(pid)


def test_scene_remove_asks_then_removes_reusing_everything(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    before = _order(ctx, pid)
    n_img, n_vo = len(be.calls), len(tts.calls)
    st = say(env, pid, "remove scene 3")
    last = [m for m in st["messages"] if m["role"] == "assistant"][-1]
    assert "remove scene 3" in (last.get("content") or last.get("text") or "").lower() and "yes" in (last.get("content") or last.get("text") or "").lower()
    assert len(ctx.pipeline.load_plan(pid).scenes) == len(before)      # nothing until confirmed
    say(env, pid, "yes")
    after = _order(ctx, pid)
    assert after == before[:2] + before[3:] and len(after) == len(before) - 1
    assert len(be.calls) == n_img and len(tts.calls) == n_vo           # images and narration reused


def test_scene_add_makes_only_the_new_scene(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    before = _order(ctx, pid)
    n_img, n_vo = len(be.calls), len(tts.calls)
    say(env, pid, "add a scene saying the aurora dances over the ice")
    after = _order(ctx, pid)
    assert len(after) == len(before) + 1 and "aurora dances" in after[-2]  # new content goes before the CTA
    assert after[-1] == before[-1]                                          # the CTA stays last
    assert len(be.calls) == n_img + 1 and len(tts.calls) == n_vo + 1   # only the new scene is made
    st = say(env, pid, "add a scene")
    last = [m for m in st["messages"] if m["role"] == "assistant"][-1]
    assert "what should the new scene say" in (last.get("content") or last.get("text") or "").lower()


def test_revoice_rerecords_with_the_same_voice(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    n_img, n_vo = len(be.calls), len(tts.calls)
    say(env, pid, "re-record the narration")
    plan = ctx.pipeline.load_plan(pid)
    assert plan.opening_hook is not None
    assert len(tts.calls) == n_vo + len(plan.scenes) + 1  # every scene and the auto hook re-synth
    assert len(be.calls) == n_img and ctx.pipeline.request(pid).voice == "en_GB-alba-medium"


def test_honest_not_supported_answers(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    for text, frag in [("turn the voice down", "no voice volume to turn"),
                       ("translate it to french", "can't translate"),
                       ("post it to youtube", "can't post or publish"),
                       ("add my logo", "can't add a logo"),
                       ("make it a gif", "can't make loops or gifs"),
                       ("crop the video", "fixed vertical")]:
        st = say(env, pid, text)
        last = [m for m in st["messages"] if m["role"] == "assistant"][-1]
        assert frag in (last.get("content") or last.get("text") or "").lower(), text
        assert not ctx.db.actions(pid), text   # honest answers never queue jobs


def test_regenerate_everything_keeps_script_and_makes_new_images(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    n, before = len(be.calls), [s.media.asset_id if s.media else None for s in ctx.pipeline.load_plan(pid).scenes]
    say(env, pid, "regenerate everything")
    say(env, pid, "yes")  # destructive: the chat asks for confirmation first
    after = [s.media.asset_id if s.media else None for s in ctx.pipeline.load_plan(pid).scenes]
    assert len(be.calls) > n and all(a != b for a, b in zip(before, after) if a)
    assert " ".join(ctx.pipeline.load_script(pid).narration) == " ".join(SCRIPT.split())


def test_new_script_in_existing_project_keeps_unchanged_scenes(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    n = len(be.calls)
    new = SCRIPT.replace("Cameras often see more colour than your eyes do.", "Phones now capture the aurora in seconds.")
    say(env, pid, new)
    assert len(be.calls) == n + 1                                          # one changed sentence, one new image
    assert "Phones now capture" in " ".join(ctx.pipeline.load_script(pid).narration)


def test_failed_step_keeps_finished_images_and_retry_resumes(env):
    ctx, c, tts, be, chat = env
    be.broken_from = 3                                                     # from the third image on, the backend is down
    r = c.post("/api/chat", json={"text": SCRIPT}); pid = r.json()["project_id"]
    idle(ctx, pid)
    st = c.get(f"/api/chat/{pid}").json()
    assert st["job"]["status"] == "failed" and any(m["kind"] == "error" for m in st["messages"])
    done = [s for s in st["scenes"] if s["image_url"]]
    assert len(done) == 2                                                   # images 1 and 2 survived
    made = len(be.calls)
    be.broken_from = None
    st = say(env, pid, "retry")
    assert st["result"]["status"] == "done"
    assert len(be.calls) - made == len([s for s in st["scenes"] if s["needs_image"]]) - 2      # only the missing ones


def test_edit_while_generating_cancels_then_applies_once(env):
    ctx, c, tts, be, chat = env
    be.gate = threading.Event()
    pid = c.post("/api/chat", json={"text": SCRIPT}).json()["project_id"]
    time.sleep(0.3)
    assert ctx.jobs.active_jobs(pid)
    c.post(f"/api/chat/{pid}/messages", json={"text": "make it shorter"})
    c.post(f"/api/chat/{pid}/messages", json={"text": "make it shorter"})  # the duplicate is not queued twice
    assert len([a for a in ctx.db.actions(pid) if a["kind"] == "duration"]) == 1
    be.gate.set()
    idle(ctx, pid)
    st = c.get(f"/api/chat/{pid}").json()
    assert st["result"]["status"] == "done" and len(st["scenes"]) < 9
    assert len([j for j in ctx.db.list_jobs(pid) if j["status"] == "running"]) == 0


def test_non_invalidating_edit_waits_for_the_running_job(env):
    ctx, c, tts, be, chat = env
    be.gate = threading.Event()
    pid = c.post("/api/chat", json={"text": SCRIPT}).json()["project_id"]
    time.sleep(0.3)
    c.post(f"/api/chat/{pid}/messages", json={"text": "add subtitles"})
    assert len(ctx.jobs.active_jobs(pid)) == 1                              # never two jobs on one project
    be.gate.set()
    idle(ctx, pid)
    assert ctx.pipeline.request(pid).captions is True


def test_stop_cancels_and_keeps_assets(env):
    ctx, c, tts, be, chat = env
    be.gate = threading.Event()
    pid = c.post("/api/chat", json={"text": SCRIPT}).json()["project_id"]
    time.sleep(0.3)
    c.post(f"/api/chat/{pid}/messages", json={"text": "stop"})
    be.gate.set()
    idle(ctx, pid)
    st = c.get(f"/api/chat/{pid}").json()
    assert st["job"]["status"] == "cancelled"


def test_progress_is_real_job_state(env):
    ctx, c, tts, be, chat = env
    be.gate = threading.Event()
    pid = c.post("/api/chat", json={"text": SCRIPT}).json()["project_id"]
    time.sleep(0.4)
    st = c.get(f"/api/chat/{pid}").json()
    j = ctx.db.list_jobs(pid, 1)[0]
    assert st["job"]["id"] == j["id"] and st["job"]["stage"] == j["stage"] and 0 < st["job"]["progress"] < 1
    assert any(s["state"] == "running" for s in st["job"]["stages"])
    be.gate.set(); idle(ctx, pid)


def test_generation_survives_leaving_the_page(env):
    """No client is polling at all: the job still runs to the end on the server."""
    ctx, c, tts, be, chat = env
    pid = c.post("/api/chat", json={"text": SCRIPT}).json()["project_id"]
    idle(ctx, pid)
    assert ctx.db.get_project(pid)["status"] == "done"


def test_idea_without_llm_is_refused_honestly(env):
    ctx, c, tts, be, chat = env
    chat.llm = None
    r = c.post("/api/chat", json={"text": "a video about the moon"})
    assert r.status_code == 422 and "language model" in r.json()["detail"] or "writing model" in r.json()["detail"]
    assert ctx.db.list_projects() == []


def test_unknown_message_says_so_and_lists_commands(env):
    ctx, c, tts, be, chat = env
    chat.llm = None
    pid = start(env)
    st = say(env, pid, "could you give it a bit of a punchier feel")
    last = [m for m in st["messages"] if m["role"] == "assistant"][-1]["text"]
    assert "catch what to change" in last and "make it shorter" in last and "help" in last
    assert len(last) < 500  # a short nudge, not the whole help wall


def test_pages_and_projects_list(env):
    ctx, c, *_ = env
    home = c.get("/").text
    assert "Create Your Short" in home and "Paste a script or describe the short" in home
    assert 'id="composer"' in home and 'id="ideas"' in home
    pid = start(env)
    assert c.get(f"/chat/{pid}").status_code == 200 and c.get("/classic").status_code == 200
    p = c.get("/api/chat/projects").json()["projects"]
    assert p[0]["id"] == pid and p[0]["status"] == "done"
    assert c.get("/api/chat/nope").status_code == 404
    assert c.post("/api/chat/nope/messages", json={"text": "hi"}).status_code == 404


def test_login_required(env):
    ctx, c, *_ = env
    from app.main import create_app
    anon = TestClient(create_app(ctx), follow_redirects=False)
    assert anon.get("/").status_code in (302, 303, 401) and anon.post("/api/chat", json={"text": "x"}).status_code in (302, 303, 401)


# ------------------------------------------------------------------ title card
def test_card_title_shortens_the_real_title():
    from app.services.planning.planner import card_title
    assert card_title("Robots Gardens Cities") == "Robots Gardens Cities"
    # whole short titles are kept - the card wraps/scales them; nothing cuts mid-phrase
    assert card_title("3 Facts About British Rainy Weather") == "3 Facts About British Rainy Weather"
    assert card_title("Robots are now tending gardens in cities across Europe.") == \
        "Robots are now tending gardens in cities across Europe"
    # a genuinely long title still shortens, at a word boundary, never a dangling function word
    long_t = card_title("This is a very long title about robots and gardens and cities and farms across the whole of Europe today")
    assert len(long_t.split()) <= 9 and not long_t.lower().endswith((" the", " of", " and", " a"))


def test_title_card_uses_project_title_not_weekly_brief(env):
    ctx, c, tts, be, chat = env
    robot = ("Robots are now tending gardens in cities across Europe. Small machines water plants and pull weeds all day. "
             "Farmers say yields rise by a fifth. Sensors check the soil every few minutes. Cities save water because of it. "
             "Subscribe for more.")
    pid = start(env, robot)
    plan = ctx.pipeline.load_plan(pid)
    title = ctx.pipeline.load_script(pid).title
    t, o = plan.scenes[0], plan.scenes[-1]
    assert t.layout.value == "title" and "weekly" not in t.headline.lower() and t.headline.lower().split()[0] in title.lower()
    assert t.kicker == "" and "weekly" not in o.headline.lower()
    assert all("WEEKLY" not in s.kicker.upper() for s in plan.scenes)
    html = (Path(ctx.db.get_project(pid)["dir"]) / "hyperframes" if (Path(ctx.db.get_project(pid)["dir"]) / "hyperframes").exists()
            else Path(ctx.db.get_project(pid)["dir"])).rglob("s01.html")
    page = next(html).read_text().upper()
    assert "WEEKLY" not in page and t.headline.upper().split()[0] in page and ">THE<" not in page.replace(" ", "")


def test_series_brand_still_wins_when_set(settings):
    import json as _j
    from app.schemas.models import StyleProfile
    from app.services.planning.planner import plan_scenes
    from app.services.script.generator import script_from_text
    st = StyleProfile.model_validate(_j.loads((Path(__file__).resolve().parents[1] / "styles/reference-style.json").read_text()))
    plan = plan_scenes(script_from_text(SCRIPT, title="Northern Lights"), st, series_title="Weekly Brief")
    assert plan.scenes[0].headline == "Weekly Brief" and plan.scenes[0].kicker == "Northern Lights"
    assert "WEEKLY BRIEF" in plan.scenes[1].kicker.upper()


# ------------------------------------------------------------------ manage intents (queue, projects, voices, music, settings)
@pytest.mark.parametrize("text,kind,args", [
    ("what's in the queue", "queue", {}),
    ("show the queue", "queue", {}),
    ("open the queue", "queue", {}),
    ("list my shorts", "list_projects", {}),
    ("show my videos", "list_projects", {}),
    ("open The Army Goat", "open_project", {"title": "Army Goat"}),
    ("open the settings", "settings_show", {}),
    ("download", "download", {}),
    ("export the video", "download", {}),
    ("duplicate this short", "duplicate", {}),
    ("make a copy of this video", "duplicate", {}),
    ("list voices", "list_voices", {}),
    ("what voices can I use", "list_voices", {}),
    ("preview voice ryan", "preview_voice", {}),
    ("list music", "music_list", {}),
    ("find music jazz", "music_search", {"query": "jazz"}),
    ("use music Funkorama", "music_pick", {"title": "Funkorama"}),
    ("use sd-turbo for the images", "image_model", {"model": "sd-turbo"}),
    ("regenerate the images with sd turbo", "image_model", {"model": "sd-turbo"}),
    ("switch the image model to sdxs", "image_model", {"model": "sdxs-512-0.9"}),
    ("what image model is this", "project_info", {"field": "image_model"}),
    ("move scene 3 to position 1", "scene_move", {"scene": 3, "to": 1}),
    ("move the last scene to position 2", "scene_move", {"scene": -1, "to": 2}),
    ("swap scenes 2 and 4", "scene_move", {"scene": 2, "to": 4, "swap": True}),
    ("undo", "undo", {}),
    ("take that back", "undo", {}),
    ("slower narration", "voice_speed", {"direction": "down"}),
    ("make the voice faster", "voice_speed", {"direction": "up"}),
    ("speak slower", "voice_speed", {"direction": "down"}),
    ("set narration speed to 1.2", "voice_speed", {"value": 1.2}),
    ("bigger subtitles", "project_info", {"field": "captions_size"}),
    ("half as long", "set_duration", {"factor": 0.5}),
    ("change what scene 2 says", "scene_say", {"scene": 2, "text": ""}),
    ("remove scene 3", "scene_remove", {"scene": 3}),
    ("cut the last scene", "scene_remove", {"scene": -1}),
    ("add a scene saying the aurora dances", "scene_add", {"text": "the aurora dances", "after": 0}),
    ("watch it", "download", {}),
    ("save it", "download", {}),
    ("how many shorts do I have", "list_projects", {}),
    ("re-record the narration", "revoice", {}),
    ("too dark", "style", {"word": "brighter"}),
    ("turn the voice down", "project_info", {"field": "voice_volume"}),
    ("translate it to french", "project_info", {"field": "translate"}),
    ("french subtitles", "project_info", {"field": "translate"}),
    ("post it to youtube", "project_info", {"field": "publish"}),
    ("email it to me", "project_info", {"field": "send"}),
    ("add my logo", "project_info", {"field": "logo"}),
    ("make it a gif", "project_info", {"field": "loop"}),
    ("change the font", "project_info", {"field": "font"}),
    ("crop the video", "project_info", {"field": "crop"}),
    ("slow motion", "project_info", {"field": "effects"}),
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "music_youtube", {"video_id": "dQw4w9WgXcQ"}),
    ("use this as the music https://youtu.be/dQw4w9WgXcQ", "music_youtube", {"video_id": "dQw4w9WgXcQ"}),
    ("set the track to https://www.youtube.com/shorts/abcDEF123_- please", "music_youtube", {"video_id": "abcDEF123_-"}),
    ("show settings", "settings_show", {}),
    ("set default transition to circle", "settings_set", {"key": "default transition", "value": "circle"}),
    ("set default voice to en_GB-cori-medium", "settings_set", {"key": "default voice", "value": "en_GB-cori-medium"}),
])
def test_rule_intents_manage(text, kind, args):
    it = parse_rules(text)
    assert it is not None and it.kind == kind, (text, it)
    for k, v in args.items():
        assert it.args.get(k) == v


def test_music_search_results_offer_tap_to_use_chips(env):
    ctx, c, *_ = env
    class FakeIndex:
        def search(self, q, n):
            return [{"title": "Ocean Floor"}, {"title": "Ocean View"}]
    ctx.pipeline.music.index = FakeIndex()
    pid = start(env)
    st = say(env, pid, "find music ocean")
    m = st["messages"][-1]
    assert "Tap a track" in m["text"]
    assert [l["fill"] for l in m["data"]["links"]] == ["use music Ocean Floor", "use music Ocean View"]


def test_list_voices_offers_tap_to_preview_chips(env):
    ctx, c, *_ = env
    pid = start(env)
    st = say(env, pid, "list voices")
    m = st["messages"][-1]
    fills = [l["fill"] for l in m["data"]["links"] if "fill" in l]
    assert fills and all(f.startswith("preview voice ") for f in fills)
    assert any(l.get("url") == "/voices" for l in m["data"]["links"])
    assert "Tap a voice" in m["text"]


def test_list_music_offers_tap_to_use_chips(env):
    ctx, c, *_ = env
    pid = start(env)
    ctx.pipeline.music.list = lambda: [
        {"id": "t1", "title": "Ocean Floor", "duration_s": 95.0, "licence_status": "user-verified"},
        {"id": "t2", "title": "Night Drive", "duration_s": 61.0, "licence_status": ""},
    ]
    st = say(env, pid, "list music")
    m = st["messages"][-1]
    fills = [l["fill"] for l in m["data"]["links"] if "fill" in l]
    assert fills == ["use music Ocean Floor", "use music Night Drive"], m["data"]["links"]
    assert any(l.get("url") == "/music" for l in m["data"]["links"])


def test_music_toggle_still_wins_over_list_words():
    assert parse_rules("no music please").kind == "music" and parse_rules("no music please").args["on"] is False
    assert parse_rules("remove the music").args["on"] is False
    assert parse_rules("add music").args["on"] is True


def test_chat_manage_flow(env):
    ctx, c, *_ = env
    pid = start(env)
    st = say(env, pid, "what's in the queue")
    assert "Nothing is running" in st["messages"][-1]["text"]
    st = say(env, pid, "list my shorts")
    assert "open <name>" in st["messages"][-1]["text"] and st["messages"][-1]["data"]["links"]
    st = say(env, pid, "show settings")
    assert "Default voice" in st["messages"][-1]["text"]
    st = say(env, pid, "set default transition to circle")
    assert ctx.settings.default_transition == "circle"
    st = say(env, pid, "set default voice to en_GB-cori-medium")
    assert ctx.settings.piper_voice == "en_GB-cori-medium"
    st = say(env, pid, "list voices")
    assert "Piper voices" in st["messages"][-1]["text"]
    st = say(env, pid, "preview voice ryan")
    assert "ryan" in st["messages"][-1]["data"]["audio"]
    st = say(env, pid, "download")
    urls = [l["url"] for l in st["messages"][-1]["data"]["links"]]
    assert any("final.mp4" in u for u in urls) and any("export.zip" in u for u in urls)
    st = say(env, pid, "open no such video")
    assert "no Short matching" in st["messages"][-1]["text"]
    st = say(env, pid, "list music")
    assert "No tracks yet" in st["messages"][-1]["text"]
    st = say(env, pid, "use music Funkorama")
    assert "No track matching" in st["messages"][-1]["text"]
    word = (st["project"]["title"] or "northern").split()[0].lower()
    st = say(env, pid, f"open {word}")
    assert st["messages"][-1]["text"].startswith("Opening")


def test_open_navigate_is_a_one_off_response_and_never_stored(env):
    ctx, c, *_ = env
    pid = start(env)
    st = say(env, pid, "list my shorts")
    word = (st["project"]["title"] or "northern").split()[0].lower()
    r = c.post(f"/api/chat/{pid}/messages", json={"text": f"open {word}"})
    assert r.status_code == 200, r.text
    # the redirect hint comes back once, top-level, in the command's own response
    assert r.json().get("navigate", "").startswith("/chat/")
    # nothing navigable is stored in the history the poll endpoint serves (#18)
    body = c.get(f"/api/chat/{pid}").json()
    assert "navigate" not in body
    assert all(not (m.get("data") or {}).get("navigate") for m in body["messages"])
    # a later, unrelated message does not re-fire the old redirect either
    st = say(env, pid, "hello")
    assert "navigate" not in st
    assert all(not (m.get("data") or {}).get("navigate") for m in st["messages"])


@pytest.mark.parametrize("text,kind,args", [
    ("set default image style to photo", "settings_set", {"key": "default image style", "value": "photo"}),
    ("set default image model to sd-turbo", "settings_set", {"key": "default image model", "value": "sd-turbo"}),
    ("make the images photorealistic", "image_style", {"style": "photorealistic"}),
    ("delete this short", "delete_project", {}),
    ("remove this video", "delete_project", {}),
])
def test_rule_intents_defaults_and_delete(text, kind, args):
    it = parse_rules(text)
    assert it is not None and it.kind == kind, (text, it)
    for k, v in args.items():
        assert it.args.get(k) == v


def test_default_settings_do_not_touch_the_project_and_vice_versa(env):
    ctx, c, *_ = env
    pid = start(env)
    say(env, pid, "set default image style to photo")
    assert ctx.settings.image_style == "photo"
    assert ctx.pipeline.request(pid).image_style == ""  # the existing project keeps its own style
    say(env, pid, "set default image model to sd-turbo")
    assert ctx.settings.image_offline_model == "sd-turbo"
    st = say(env, pid, "make the images photorealistic")
    assert ctx.settings.image_style == "photo"  # project-level change leaves the default alone
    assert ctx.pipeline.request(pid).image_style == "photorealistic"


def test_delete_needs_a_yes_and_then_removes_the_project(env):
    ctx, c, *_ = env
    pid = start(env)
    st = say(env, pid, "delete this short")
    assert 'Say "yes" to confirm' in st["messages"][-1]["text"]
    assert ctx.db.get_project(pid)
    st = say(env, pid, "never mind")
    assert any(m["text"].startswith("Cancelled") for m in st["messages"][-2:])
    assert ctx.db.get_project(pid)
    st = say(env, pid, "delete this short")
    r = c.post(f"/api/chat/{pid}/messages", json={"text": "yes"})
    assert r.status_code == 200, r.text
    assert ctx.db.get_project(pid) is None
    assert c.get(f"/api/chat/{pid}").status_code == 404


def test_cancel_word_answers_the_confirmation_and_is_not_a_new_message(env):
    pid = start(env)
    st = say(env, pid, "delete this short")
    assert 'Say "yes" to confirm' in st["messages"][-1]["text"]
    st = say(env, pid, "no")
    last = st["messages"][-1]["text"]
    assert last.startswith("Cancelled") and "Create: paste a script" not in last


def test_duplicate_keeps_its_announced_copy_title_and_opens_by_name(env):
    ctx, c, *_ = env
    pid = start(env)
    say(env, pid, "rename this short to QA Copy Src")
    st = say(env, pid, "duplicate this short")
    assert 'Made a copy, "QA Copy Src (copy)"' in st["messages"][-1]["text"]
    copies = [p for p in ctx.db.list_projects(60) if p["id"] != pid]
    assert len(copies) == 1
    idle(ctx, copies[0]["id"])  # generation must not rewrite the announced title
    assert ctx.db.get_project(copies[0]["id"])["title"] == "QA Copy Src (copy)"
    st = say(env, pid, "open QA Copy Src (copy)")
    assert "Opening QA Copy Src (copy)" in st["messages"][-1]["text"]


def test_regenerate_all_asks_confirmation_before_replacing_images(env):
    ctx, c, _, be, _ = env
    pid = start(env)
    made = len(be.calls)
    st = say(env, pid, "regenerate everything")
    assert 'Say "yes" to confirm' in st["messages"][-1]["text"]
    assert not ctx.db.actions(pid) and len(be.calls) == made  # nothing queued before the yes
    say(env, pid, "yes")
    assert len(be.calls) > made


@pytest.mark.parametrize("text,kind,args", [
    ("rename this short to Space Facts", "rename", {"title": "Space Facts"}),
    ("change the title to Hello World", "rename", {"title": "Hello World"}),
    ("call it My New Short", "rename", {"title": "My New Short"}),
    ("scene 3 should say hello world", "scene_say", {"scene": 3, "text": "hello world"}),
    ("change the second scene to say goodnight", "scene_say", {"scene": 2, "text": "goodnight"}),
    ("replace the image in scene 2", "replace_image", {"scene": 2}),
])
def test_rule_intents_rename_and_scene_say(text, kind, args):
    it = parse_rules(text)
    assert it is not None and it.kind == kind, (text, it)
    for k, v in args.items():
        assert it.args.get(k) == v


def test_rename_from_chat(env):
    ctx, c, *_ = env
    pid = start(env)
    st = say(env, pid, "rename this short to Space Facts")
    assert ctx.db.get_project(pid)["title"] == "Space Facts"
    assert 'Renamed to "Space Facts"' in st["messages"][-1]["text"]


def test_scene_say_rewrites_one_scene_and_reuses_the_rest(env):
    ctx, c, tts, be, _ = env
    pid = start(env)
    plan = ctx.pipeline.load_plan(pid)
    keep = {s.id: (s.media.asset_id if s.media else None) for s in plan.scenes}
    say(env, pid, "scene 2 should say something entirely different now")
    script = ctx.pipeline.load_script(pid)
    assert script.sections[0].text == "something entirely different now"
    assert script.hook == plan.scenes[0].narration  # untouched
    assert script.sections[1].text == plan.scenes[2].narration  # the next scene's words are untouched
    plan2 = ctx.pipeline.load_plan(pid)
    old_assets = {a for a in keep.values() if a}
    fresh = [s for s in plan2.scenes if s.media and s.media.asset_id and s.media.asset_id not in old_assets]
    assert 1 <= len(fresh) <= 2  # only the rewritten scene (and its merge partner) needed a new image



def test_chat_rename_survives_scene_rewrite(env):
    ctx, *_ = env
    pid = start(env)
    say(env, pid, "rename this short to Lasting Title")
    say(env, pid, "scene 3 should say This is the updated third line.")
    assert ctx.db.get_project(pid)["title"] == "Lasting Title"
    assert ctx.pipeline.load_script(pid).title == "Lasting Title"


def test_script_and_plan_json_survive_concurrent_reads_during_rewrites(env):
    """Regression: a chat POST used to 500 when its state read raced a job rewriting script.json."""
    import threading, time
    ctx, c, *_ = env
    pid = start(env)
    script = ctx.pipeline.load_script(pid)
    plan = ctx.pipeline.load_plan(pid)
    errors, stop = [], time.time() + 2.0

    def writer():
        while time.time() < stop:
            ctx.pipeline.save_script(pid, script)
            ctx.pipeline.save_plan(pid, plan)

    def reader():
        while time.time() < stop:
            try:
                assert ctx.pipeline.load_script(pid).title == script.title
                assert ctx.pipeline.load_plan(pid).scenes
                assert c.get(f"/api/chat/{pid}").status_code == 200
            except Exception as exc:  # noqa: BLE001 - collected and reported below
                errors.append(exc)

    threads = [threading.Thread(target=writer)] + [threading.Thread(target=reader) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors[:3]
    assert not [p.name for p in ctx.pipeline.pdir(pid).glob("*.tmp")]


def test_topic_create_gets_a_keyword_title_and_builds(env):
    """A short idea (not a pasted script) becomes a keyword-titled project and a finished video."""
    ctx, c, _, _, chat = env

    class LLM:
        def complete(self, p, json_mode=False):
            return "Three Hearts, One Octopus"

    chat.llm = LLM()
    r = c.post("/api/chat", json={"text": "make a short about why octopuses have three hearts"})
    assert r.status_code == 200, r.text
    pid = r.json()["project_id"]
    title = ctx.db.get_project(pid)["title"]
    assert title and "make a short about" not in title.lower()
    kinds = [a["kind"] for a in ctx.db.actions(pid)]
    assert kinds == ["generate"]  # the build job is queued without blocking the answer


def test_stray_yes_gets_a_note_not_an_edit(env):
    pid = start(env)
    st = say(env, pid, "yes")
    assert st["messages"][-1]["text"] == "Nothing needs confirming right now."
    assert not ctx_actions(env, pid)


def test_stray_no_gets_a_note_not_an_edit(env):
    pid = start(env)
    st = say(env, pid, "no")
    assert st["messages"][-1]["text"] == "Nothing needs cancelling right now."
    assert not ctx_actions(env, pid)


def test_ok_confirms_a_pending_delete(env):
    ctx, c, *_ = env
    pid = start(env)
    st = say(env, pid, "delete this short")
    assert 'Say "yes" to confirm' in st["messages"][-1]["text"]
    st = say(env, pid, "ok")
    assert ctx.db.get_project(pid) is None
    assert c.get(f"/api/chat/{pid}").status_code == 404


def test_stop_reports_cancelled_queued_edits(env):
    ctx, c, *_ = env
    pid = start(env)
    say(env, pid, "make it shorter")          # runs to completion
    say(env, pid, "regenerate everything")    # asks for confirmation now
    st = say(env, pid, "make it longer")      # cancels the pending confirm, then queues
    queued = [a for a in ctx.db.actions(pid) if a["state"] == "queued"]
    st = say(env, pid, "stop")
    assert any("Cancelled" in m["text"] or m["text"] == "Nothing is running." for m in st["messages"][-2:])
    assert not [a for a in ctx.db.actions(pid) if a["state"] == "queued"]


def ctx_actions(env, pid):
    return env[0].db.actions(pid)


def test_stop_with_a_queued_edit_says_cancelled(env):
    ctx, c, *_ = env
    r = c.post("/api/chat", json={"text": SCRIPT})
    pid = r.json()["project_id"]           # generate job is now running
    c.post(f"/api/chat/{pid}/messages", json={"text": "make it shorter"})   # queues behind it
    c.post(f"/api/chat/{pid}/messages", json={"text": "make it longer"})    # queues behind it
    r = c.post(f"/api/chat/{pid}/messages", json={"text": "stop"})
    msgs = ctx.db.messages(pid, 0)
    assert any(m["text"].startswith(("Stopped.", "Stopping.", "Cancelled ")) for m in msgs if m["role"] == "assistant")
    assert not [a for a in ctx.db.actions(pid) if a["state"] == "queued"]
    idle(ctx, pid)


def test_command_on_the_new_short_home_is_refused_with_directions(env):
    ctx, c, *_ = env
    before = len(ctx.db.list_projects())
    r = c.post("/api/chat", json={"text": "list my shorts"})
    assert r.status_code == 422
    assert "pick one of yours" in r.json()["detail"].lower() or "inside a Short" in r.json()["detail"]
    assert len(ctx.db.list_projects()) == before  # no junk project created


def test_short_pasted_script_stays_verbatim(env):
    """Issue #3: a 3-sentence 24-word paste is a script, not a topic to rewrite."""
    assert looks_like_script("The Moon slowly drifts away from Earth. Each year it moves about four "
                             "centimetres further. One day its pull on our tides will weaken.")
    assert not looks_like_script("make a short about the moon")          # a topic idea stays a topic
    assert not looks_like_script("two sentences only. twelve words here?")  # under 3 sentences stays a topic
    ctx, c, *_ = env
    text = ("The Moon slowly drifts away from Earth. Each year it moves about four centimetres further. "
            "One day its pull on our tides will weaken.")
    r = c.post("/api/chat", json={"text": text})
    assert r.status_code == 200, r.text
    pid = r.json()["project_id"]
    import json as _json
    req = _json.loads(ctx.db.get_project(pid)["request"])
    assert req["script_text"] == text  # verbatim, never LLM-rewritten
    idle(ctx, pid)


def test_multi_sentence_command_still_refused_on_home(env):
    ctx, c, *_ = env
    before = len(ctx.db.list_projects())
    r = c.post("/api/chat", json={"text": "make it shorter. also make the images cartoon."})
    assert r.status_code == 422
    assert len(ctx.db.list_projects()) == before


@pytest.mark.parametrize("text,kind,args", [
    ("turn off sound effects", "sfx", {"on": False}),
    ("add transition sounds", "sfx", {"on": True}),
    ("make the colours midnight", "colours", {"preset": "midnight"}),
    ("use the forest palette", "colours", {"preset": "forest"}),
    ("back to the default colours", "colours", {"preset": ""}),
])
def test_rule_intents_sfx_and_colours(text, kind, args):
    it = parse_rules(text)
    assert it is not None and it.kind == kind, (text, it)
    for k, v in args.items():
        assert it.args.get(k) == v


@pytest.mark.parametrize("text,field", [
    ("what voice is this?", "voice"),
    ("which voice am I using", "voice"),
    ("how many scenes are there?", "scenes"),
    ("how many images so far?", "media"),
    ("what engine makes the images?", "engine"),
    ("what's left?", "progress"),
    ("how much longer?", "progress"),
])
def test_rule_intents_project_info(text, field):
    it = parse_rules(text)
    assert it is not None and it.kind == "project_info", (text, it)
    assert it.args.get("field") == field


def test_project_info_answers_from_state(env):
    ctx, c, *_ = env
    pid = start(env)
    st = say(env, pid, "what voice is this?")
    assert ctx.pipeline.request(pid).voice in st["messages"][-1]["text"]
    st = say(env, pid, "how many scenes?")
    assert "scene" in st["messages"][-1]["text"]
    st = say(env, pid, "what's left?")
    assert st["messages"][-1]["text"]  # some honest progress answer
    # questions must not change anything
    assert ctx.db.actions(pid, ("queued",)) == []


def test_topic_with_spoken_duration_is_created_not_refused(env):
    # regression: 'a 20 second short about X' is a create request, not a set-duration command
    assert parse_rules("a 20 second short about why the sea is blue") is None
    assert parse_rules("a 30 second short about octopuses") is None
    ctx, c, *_ , chat = env[0], env[1], env[2], env[4]
    class LLM:  # topic mode needs the writing model present; the offline generator still writes the script
        def complete(self, p, json_mode=False): return ""
    chat.llm = LLM()
    r = c.post("/api/chat", json={"text": "a 20 second short about why the sea is blue"})
    assert r.status_code == 200, r.text
    pid = r.json()["project_id"]
    idle(ctx, pid)
    assert ctx.pipeline.request(pid).duration_s == 20.0
    # without a spoken duration the default stays 30s
    r = c.post("/api/chat", json={"text": "a short about why the sky is blue"})
    assert r.status_code == 200, r.text
    pid2 = r.json()["project_id"]
    idle(ctx, pid2)
    assert ctx.pipeline.request(pid2).duration_s == 30.0
    # real duration commands still parse
    it = parse_rules("make it about 45 seconds")
    assert it and it.kind == "set_duration" and it.args["seconds"] == 45


@pytest.mark.parametrize("text,field", [
    ("what music is this?", "music"),
    ("which track is playing", "music"),
    ("what colours is this short using?", "colours"),
    ("which palette is this?", "colours"),
])
def test_rule_intents_project_info_music_colours(text, field):
    it = parse_rules(text)
    assert it is not None and it.kind == "project_info", (text, it)
    assert it.args.get("field") == field


def test_project_info_music_and_colours_answers(env):
    ctx, c, *_ = env
    pid = start(env)
    st = say(env, pid, "what colours is this short using?")
    assert "default" in st["messages"][-1]["text"].lower()
    say(env, pid, "make the colours midnight")
    st = say(env, pid, "which palette is this?")
    assert "midnight" in st["messages"][-1]["text"]
    st = say(env, pid, "what music is this?")
    assert "ambient bed" in st["messages"][-1]["text"]  # default: generated bed, no track picked
    # a picked track is named, on the card too
    ctx.pipeline.music.list = lambda: [{"id": "t1", "title": "Ocean Floor", "duration_s": 95.0, "licence_status": ""}]
    req = ctx.pipeline.request(pid).model_copy(update={"music": True, "music_track": "t1"})
    ctx.db.update_project(pid, request=req.model_dump(mode="json"))
    st = say(env, pid, "what music is this?")
    assert "Ocean Floor" in st["messages"][-1]["text"]
    # the card names the track AND, once rendered, what actually landed in the mix (not just the flag)
    assert env[4].result(pid)["music"].startswith("Ocean Floor")
    if "level matched" in env[4].result(pid)["music"]:
        assert "s," in env[4].result(pid)["music"]
    # toggling music off wins over the retained track pick, on the card and in the answer
    say(env, pid, "remove the music")
    assert env[4].result(pid)["music"] == "off"
    st = say(env, pid, "what music is this?")
    assert "off" in st["messages"][-1]["text"].lower()


def test_project_info_music_mentions_a_pending_change(env):
    ctx, c, *_ = env
    chat = env[4]
    pid = start(env)
    ctx.jobs.join()  # settle the generation job's on_finish hook: its trailing drain must run before the stub goes on,
    chat.drain = lambda _pid: None  # or it can fire after the staged action lands and execute it. Then keep the
                                    # hand-staged actions queued: a real drain would execute (and fail) the fake track
    ctx.db.add_action(pid, "music_pick", {"track": "t1", "title": "Ocean Floor"}, "Music: Ocean Floor")
    chat.post(pid, "what music is this?")  # post() answers questions synchronously, so the queued pick stays queued
    txt = c.get(f"/api/chat/{pid}").json()["messages"][-1]["text"]
    assert "ambient bed" in txt and 'Setting "Ocean Floor" is queued.' in txt  # still the bed, but the pick is not lost
    ctx.db.add_action(pid, "music", {"on": False}, "Remove music")
    req = ctx.pipeline.request(pid).model_copy(update={"music": True, "music_track": "t1"})
    ctx.db.update_project(pid, request=req.model_dump(mode="json"))
    ctx.pipeline.music.list = lambda: [{"id": "t1", "title": "Ocean Floor", "duration_s": 95.0, "licence_status": ""}]
    chat.post(pid, "what music is this?")
    txt = c.get(f"/api/chat/{pid}").json()["messages"][-1]["text"]
    assert "Ocean Floor" in txt and "Turning music off is queued." in txt


def test_project_info_engine_reports_actual_provenance(env):
    from app.schemas.models import LayoutType
    ctx, c, *_ = env
    pid = start(env)
    plan = ctx.pipeline.load_plan(pid)
    made = [s for s in plan.scenes if s.layout in (LayoutType.photo_headline, LayoutType.stat)
            and s.media and s.media.creator]
    assert made, "test env should have generated images with a recorded creator"
    recorded = made[0].media.creator
    # the global default changing after generation must not rewrite history
    ctx.pipeline.s.image_model = "some-new-default"
    ctx.pipeline.s.image_offline_model = "some-new-default"
    st = say(env, pid, "what engine makes the images?")
    ans = st["messages"][-1]["text"]
    assert recorded in ans and "some-new-default" not in ans and "AI-generated" in ans
    # with nothing generated yet, the answer is labelled as the configured default
    for s in made:
        Path(s.media.path).unlink()
    st = say(env, pid, "what engine makes the images?")
    assert "Configured default" in st["messages"][-1]["text"]


def test_project_info_media_counts_only_image_scenes(env):
    from app.schemas.models import LayoutType
    ctx, c, *_ = env
    pid = start(env)
    plan = ctx.pipeline.load_plan(pid)
    photo = [s for s in plan.scenes if s.layout in (LayoutType.photo_headline, LayoutType.stat)]
    assert len(plan.scenes) > len(photo)  # title/outro cards must not enter the count
    st = say(env, pid, "how many images so far?")
    assert st["messages"][-1]["text"] == f"{len(photo)} of {len(photo)} images are done."


def test_sfx_and_colours_change_the_request_and_rerender(env):
    ctx, c, *_ = env
    pid = start(env)
    say(env, pid, "turn off sound effects")
    assert ctx.pipeline.request(pid).sfx is False
    say(env, pid, "make the colours midnight")
    assert ctx.pipeline.request(pid).theme_preset == "midnight"
    say(env, pid, "back to the default colours")
    assert ctx.pipeline.request(pid).theme_preset == ""


def test_rename_survives_title_refine(env):
    ctx, c, *_ = env
    chat = env[4]
    pid = start(env)
    chat.llm = type("L", (), {"complete": lambda self, prompt, **kwargs: "A Nicer Title"})()
    say(env, pid, "rename this short to My Own Title")
    assert ctx.db.get_project(pid)["title"] == "My Own Title"  # the row drives the sidebar, script or not
    chat._refine_title(pid)  # the generation job's title polish must not undo a user rename
    assert ctx.db.get_project(pid)["title"] == "My Own Title"


def test_title_refine_applies_until_a_rename(env):
    ctx, c, *_ = env
    chat = env[4]
    pid = start(env)
    chat.llm = type("L", (), {"complete": lambda self, prompt, **kwargs: "A Nicer Title"})()
    chat._refine_title(pid)
    assert ctx.db.get_project(pid)["title"] == "A Nicer Title"


def test_shorter_refuses_when_nothing_can_drop(env, monkeypatch):
    from app.services.chat import service as chat_mod
    ctx, c, *_ = env
    pid = start(env)
    monkeypatch.setattr(chat_mod.scripting, "shorten", lambda s, f: (s, []))  # a script of only core beats
    st = say(env, pid, "make it shorter")
    assert "nothing to drop" in st["messages"][-1]["text"]
    assert ctx.db.actions(pid) == []  # refused before queueing: no silent identical re-render


def test_shorter_ack_names_the_dropped_beats(env):
    ctx, c, *_ = env
    pid = start(env)
    st = say(env, pid, "make it shorter")
    import re
    texts = [m["text"] for m in st["messages"]]  # the ack, not the later 'ready' result card
    assert any(re.search(r"Dropping \d+ closing beat", t) for t in texts), texts


def test_files_route_serves_report_md_as_markdown(env):
    ctx, c, *_ = env
    pid = start(env)
    p = ctx.db.get_project(pid)
    from pathlib import Path
    Path(p["dir"], "report.md").write_text("# QA report\n", encoding="utf-8")
    r = c.get(f"/files/{pid}/report.md")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/markdown")


def test_files_route_revalidates_so_a_rerender_shows_the_new_poster(env):
    """Style switch re-renders thumbnail.jpg under the same URL; browsers must revalidate, not reuse the old first frame."""
    ctx, c, *_ = env
    pid = start(env)
    from pathlib import Path
    Path(ctx.db.get_project(pid)["dir"], "thumbnail.jpg").write_bytes(b"\xff\xd8\xff\xd9")
    r = c.get(f"/files/{pid}/thumbnail.jpg")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-cache"
    assert r.headers.get("etag") or r.headers.get("last-modified")


def test_default_voice_is_the_female_piper_alba(env, monkeypatch):
    """Stefan 9 Dec: new shorts default to the female Piper voice en_GB-alba-medium."""
    from app.config import Settings
    from app.schemas.models import GenerationRequest
    ctx, c, *_ = env
    assert GenerationRequest(topic="x").voice == "en_GB-alba-medium"
    assert Settings.model_fields["piper_voice"].default == "en_GB-alba-medium"
    r = c.get("/classic")
    assert r.status_code == 200 and 'data-default="en_GB-alba-medium"' in r.text
    monkeypatch.setattr(type(ctx.pipeline.tts.engines["piper"]), "available", lambda self: True)
    r = c.get("/classic")
    assert '<option selected>piper</option>' in r.text and '<option selected>en_GB-alba-medium</option>' in r.text


def test_first_word_starts_after_the_lead_in(env):
    """The narration starts after LEAD_IN_S of silence; the title scene still begins at 0 and the .srt follows the voice."""
    from app.services.pipeline import LEAD_IN_S
    ctx, c, *_ = env
    pid = start(env)
    plan = ctx.pipeline.load_plan(pid)
    assert plan.scenes[0].start == 0.0
    assert plan.scenes[0].words[0].start >= LEAD_IN_S - 0.01
    assert not (ctx.pipeline.pdir(pid) / "captions.srt").read_text().startswith("1\n00:00:00,0")


def test_chat_style_switch_adopts_the_new_styles_colours(env):
    """A royal colour preset must not survive a style switch (Stefan 9 Dec: the first frame stayed royal)."""
    ctx, c, *_ = env
    pid = start(env)
    ctx.pipeline.db.update_project(pid, request=ctx.pipeline.request(pid).model_copy(update={"theme_preset": "royal"}).model_dump(mode="json"))
    say(env, pid, "use the retro vhs style")
    idle(ctx, pid)
    req = ctx.pipeline.request(pid)
    assert req.style_profile == "retro-vhs" and req.theme_preset == ""


def test_clearing_the_style_note_is_honest_when_none_is_set(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    n = len(be.calls)
    st = say(env, pid, "less dramatic")
    assert len(be.calls) == n
    assert "already follow the normal look" in st["messages"][-1]["text"]


def test_named_project_status_answers_without_a_job(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    title = ctx.db.get_project(pid)["title"] or "Untitled"
    n = len(be.calls)
    st = say(env, pid, f"how's the {title.split()[0].lower()} video doing")
    assert len(be.calls) == n
    assert "ready" in st["messages"][-1]["text"]  # same project: falls back to the normal status answer


def test_pick_varies_voice_across_scripts_and_is_stable_per_script():
    class Many(T):
        def voices(self, e):
            if e == "kokoro":
                return ["af_heart", "af_bella", "bf_emma", "bf_isabella", "bf_alice", "bf_lily", "bm_george", "bm_fable", "bm_daniel", "bm_lewis"]
            return self.v
    s = VoiceSelector(Many(kokoro=True))
    texts = [f"The government announced a report number {i} about market prices and the economy, officials said." for i in range(12)]
    voices = {s.pick(t).voice for t in texts}
    assert len(voices) > 1 and all(v.startswith("bm_") for v in voices)  # varies, still male British for a news script
    assert s.pick(texts[0]).voice == s.pick(texts[0]).voice  # same script, same voice (retries stay stable)


def _link_env(env, monkeypatch, images):
    """A pasted article link: the page is faked at the edge, the script writer is faked, everything else is real."""
    ctx, c, *_, chat = env[0], env[1], env[2], env[4]
    from app.services.media import article as art
    page = art.Article(url="https://news.example.com/a/council-bridge", title="Council approves new bridge", site="Daily Example",
                       text="The council voted 7 to 2 on Tuesday to approve a river bridge.", images=images)
    monkeypatch.setattr(art, "read_article", lambda url, session=None: page)
    seen = {}

    class LLM:
        def complete(self, p, json_mode=False):
            seen.setdefault("prompt", p)  # the first call is the script writer; later ones are title refinement
            return json.dumps({"title": "Bridge Approved", "hook": "A new bridge is coming.", "cta": "",
                               "sections": [{"text": "The council voted seven to two on Tuesday.", "visual": "river bridge"},
                                            {"text": "The bridge crosses the river at the old ferry site.", "visual": "river crossing"},
                                            {"text": "Work could start next spring.", "visual": "construction site"}],
                               "description": "d", "hashtags": ["#news"]})
    chat.llm = LLM()
    ctx.pipeline.scripts.llm = chat.llm

    def dl(url, dest):
        from PIL import ImageDraw  # distinct layouts: flat colours would all hash the same and read as duplicates
        im = Image.new("RGB", (800, 600), (30, 40, 90)); d = ImageDraw.Draw(im)
        n = 1 if url.endswith("1.jpg") else 2
        d.rectangle([0, 0, 800 // (n + 1), 600], fill=(240, 240, 240)) if n == 1 else d.ellipse([300, 100, 700, 500], fill=(250, 200, 0))
        b = io.BytesIO(); im.save(b, "PNG"); Path(dest).write_bytes(b.getvalue())
    ctx.pipeline.discovery._download = dl
    return ctx, c, seen


def test_link_becomes_a_short_from_the_page_with_its_pictures(env, monkeypatch):
    ctx, c, seen = _link_env(env, monkeypatch, ["https://news.example.com/i/1.jpg", "https://news.example.com/i/2.jpg"])
    r = c.post("/api/chat", json={"text": "make a short from https://news.example.com/a/council-bridge"})
    assert r.status_code == 200, r.text
    pid = r.json()["project_id"]
    idle(ctx, pid)
    assert ctx.pipeline.request(pid).source_url == "https://news.example.com/a/council-bridge"
    assert "voted 7 to 2" in seen["prompt"] and "only facts stated" in seen["prompt"]
    plan = ctx.pipeline.load_plan(pid)
    srcs = [s.media.source for s in plan.scenes if s.media]
    assert srcs.count("source-page") == 2, srcs     # both page pictures were used, in order, then the normal route took over
    assert [s.media.source_url for s in plan.scenes if s.media and s.media.source == "source-page"] == \
        ["https://news.example.com/i/1.jpg", "https://news.example.com/i/2.jpg"]
    assert (ctx.pipeline.pdir(pid) / "article.json").exists()
    assert ctx.pipeline.load_script(pid).description.endswith("Source: https://news.example.com/a/council-bridge")


def test_youtube_link_and_long_scripts_with_a_link_are_not_link_shorts(env):
    from app.services.media.article import find_link
    assert find_link("https://youtu.be/dQw4w9WgXcQ") is None
    ctx, c, *_ = env
    r = c.post("/api/chat", json={"text": SCRIPT + " Read more at https://news.example.com/a/1"})
    assert r.status_code == 200
    pid = r.json()["project_id"]
    idle(ctx, pid)
    assert ctx.pipeline.request(pid).source_url == ""


def test_unreadable_link_fails_with_a_plain_reason(env, monkeypatch):
    ctx, c, seen = _link_env(env, monkeypatch, [])
    from app.services.media import article as art
    from app.services.media.safety import UnsafeInput

    def boom(url, session=None):
        raise UnsafeInput("news.example.com resolves to a non-public address")
    monkeypatch.setattr(art, "read_article", boom)
    r = c.post("/api/chat", json={"text": "https://news.example.com/a/x"})
    pid = r.json()["project_id"]
    idle(ctx, pid)
    msgs = " ".join(m["text"] for m in c.get(f"/api/chat/{pid}").json()["messages"] if m["role"] == "assistant")
    assert "can't use that link" in msgs, msgs


@pytest.mark.parametrize("text,kind", [
    ("https://news.example.com/a/council-bridge", "new_project"),
    ("make a short from https://shop.example.com/p/blue-mug", "new_project"),
    ("turn this into a video https://news.example.com/a/1", "new_project"),
    ("https://youtu.be/dQw4w9WgXcQ", "music_youtube"),
    ("the voice sounds odd, see https://news.example.com/a/1 for how it should read, thanks a lot for everything you did today", None),
])
def test_links_in_a_project_chat(text, kind):
    it = parse_rules(text)
    assert (it.kind if it else None) == kind, (text, it)


def test_link_pasted_in_a_project_chat_starts_a_new_short_from_the_page(env, monkeypatch):
    ctx, c, seen = _link_env(env, monkeypatch, ["https://news.example.com/i/1.jpg"])
    pid = start(env)
    r = c.post(f"/api/chat/{pid}/messages", json={"text": "make a short from https://news.example.com/a/council-bridge"})
    assert r.status_code == 200, r.text
    new = [p for p in ctx.db.list_projects() if p["id"] != pid and ctx.pipeline.request(p["id"]).source_url]
    assert len(new) == 1
    idle(ctx, new[0]["id"])
    assert any("voted seven to two" in t for t in ctx.pipeline.load_script(new[0]["id"]).narration)  # written from the page


@pytest.mark.parametrize("text", ["give me the title and hashtags", "write the description and hashtags",
                                  "what title and hashtags should I use to post it"])
def test_post_copy_phrases_reach_publish_info(text):
    from app.services.chat.intents import parse_rules
    it = parse_rules(text)
    assert it is not None and it.kind == "project_info" and it.args == {"field": "publish"}


def test_help_mentions_page_links_and_post_copy():
    from app.services.chat.service import HELP
    assert "news or product page link" in HELP
    assert "title and hashtags" in HELP


@pytest.mark.parametrize("text,which", [("give me the thumbnail", "thumbnail"), ("show me the cover image", "thumbnail"),
                                        ("send me the srt", "srt"), ("get the subtitles file", "srt"),
                                        ("download the report", "report"), ("where's my thumbnail", "thumbnail")])
def test_file_requests_parse_to_files_intent(text, which):
    from app.services.chat.intents import parse_rules
    it = parse_rules(text)
    assert it is not None and it.kind == "files" and it.args == {"which": which}


def test_file_requests_do_not_steal_download_or_script():
    from app.services.chat.intents import parse_rules
    assert parse_rules("download").kind == "download"
    assert parse_rules("give me the zip").kind == "download"
    assert parse_rules("show me the script").kind == "project_info"


def test_files_handler_links_existing_file_and_refuses_missing(tmp_path):
    from types import SimpleNamespace
    from app.services.chat.service import ChatError, ChatService
    sent = []
    fake = SimpleNamespace(db=SimpleNamespace(get_project=lambda pid: {"dir": str(tmp_path)},
                                              add_message=lambda pid, role, text, kind="text", data=None: sent.append(data)))
    with pytest.raises(ChatError):
        ChatService._files(fake, "p1", "thumbnail")
    (tmp_path / "thumbnail.jpg").write_bytes(b"x")
    ChatService._files(fake, "p1", "thumbnail")
    assert sent == [{"links": [{"label": "Thumbnail", "url": "/files/p1/thumbnail.jpg"}]}]
    with pytest.raises(ChatError):
        ChatService._files(fake, "p1", "nonsense")


@pytest.mark.parametrize("text,field", [("how many words is it", "words"), ("how many words are in the script", "words"),
                                        ("word count", "words"), ("what is the hook", "hook"),
                                        ("what's the opening line", "hook"), ("what is the introduction", "hook")])
def test_word_count_and_hook_questions_parse(text, field):
    from app.services.chat.intents import parse_rules
    it = parse_rules(text)
    assert it is not None and it.kind == "project_info" and it.args == {"field": field}


def test_word_count_and_hook_do_not_shadow_script_or_intro_edit():
    from app.services.chat.intents import parse_rules
    assert parse_rules("show me the script").args == {"field": "script"}
    assert parse_rules("change the introduction").kind == "change_intro"


def test_word_count_and_hook_answers():
    from types import SimpleNamespace
    from app.services.chat.service import ChatService
    script = SimpleNamespace(narration=["One two three four five.", "Six seven eight nine ten eleven."])
    fake = SimpleNamespace(pl=SimpleNamespace(load_script=lambda pid: script, load_plan=lambda pid: None))
    hook = ChatService._project_info(fake, "p1", "hook")
    assert "One two three four five." in hook and "change the introduction" in hook
    fake.pl.load_plan = lambda pid: SimpleNamespace(opening_hook=SimpleNamespace(rank=7, text="An extra opening line."))
    hook = ChatService._project_info(fake, "p1", "hook")
    assert 'Auto hook #7: "An extra opening line."' in hook and "One two three four five." in hook
    words = ChatService._project_info(fake, "p1", "words")
    assert "11 words across 2 scenes" in words and "5 seconds" in words
    fake.pl = SimpleNamespace(load_script=lambda pid: None)
    assert "no script yet" in ChatService._project_info(fake, "p1", "words")


@pytest.mark.parametrize("text,line", [("add a call to action", "Follow for more."), ("add a cta", "Follow for more."),
                                       ("end with a call to action", "Follow for more."),
                                       ("ask viewers to subscribe at the end", "Subscribe for more."),
                                       ("tell them to like and subscribe", "Like and follow for more."),
                                       ("tell them to share", "Share this with a friend."),
                                       ("add a call to action saying follow my page", "follow my page")])
def test_call_to_action_adds_a_closing_scene(text, line):
    from app.services.chat.intents import parse_rules
    it = parse_rules(text)
    assert it is not None and it.kind == "scene_add" and it.args == {"text": line, "after": 0}


def test_call_to_action_rule_leaves_other_scene_edits_alone():
    from app.services.chat.intents import parse_rules
    assert parse_rules("add a scene about prices").args == {"text": "prices", "after": 0}
    assert parse_rules("scene 2 should say add a call to action").kind == "scene_say"


@pytest.mark.parametrize("text,field", [("is the voice a man or woman", "voice"), ("who is the narrator", "voice"),
                                        ("what voice is this", "voice"), ("what language is it", "language"),
                                        ("what language", "language"), ("what's the total duration", "duration"),
                                        ("what is the length", "duration")])
def test_questions_about_voice_language_duration_never_change_anything(text, field):
    from app.services.chat.intents import parse_rules
    it = parse_rules(text)
    assert it is not None and it.kind == "project_info" and it.args == {"field": field}


def test_voice_change_commands_still_change_the_voice():
    from app.services.chat.intents import parse_rules
    for t in ("change the voice to a woman", "use a calmer voice", "make the voice deeper"):
        assert parse_rules(t).kind == "change_voice"


def test_language_answer_names_the_language():
    from types import SimpleNamespace
    from app.services.chat.service import ChatService
    fake = SimpleNamespace(pl=SimpleNamespace(request=lambda pid: SimpleNamespace(language="ro"), load_plan=lambda pid: None))
    assert "Romanian" in ChatService._project_info(fake, "p1", "language")
    fake.pl = SimpleNamespace(request=lambda pid: SimpleNamespace(language="xx"), load_plan=lambda pid: None)
    assert "xx" in ChatService._project_info(fake, "p1", "language")


# ------------------------------------------------------------------ instruction block + "Script:" marker
BRIEF_PRE = ("Create a 60-second vertical short from this script. Style: Cyberpunk. Tone: excited. Bold animated captions.")


def test_brief_paste_narrates_only_the_script_and_applies_settings(env):
    ctx, c, tts, be, chat = env
    pid = start(env, BRIEF_PRE + "\n\nScript:\n" + SCRIPT)
    script = ctx.pipeline.load_script(pid)
    narr = " ".join(script.narration)
    assert narr == " ".join(SCRIPT.split())                      # exactly the script
    assert "Create a 60-second" not in narr and "Cyberpunk" not in narr and "Script:" not in narr
    req = ctx.pipeline.request(pid)
    assert req.style_profile == "cyberpunk" and req.captions is True and req.duration_s == 60
    st = c.get(f"/api/chat/{pid}").json()
    title = (ctx.db.get_project(pid).get("title") or ctx.db.get_project(pid).get("name") or "").lower()
    assert title and not title.startswith(("reate", "create", "a 60"))
    assert any("not read aloud" in m["text"] for m in st["messages"])
    assert st["messages"][0]["text"].startswith("Create a 60-second")   # the user's own message is kept as typed


def test_long_paste_without_marker_is_unchanged(env):
    ctx, c, *_ = env
    pid = start(env, SCRIPT)
    req = ctx.pipeline.request(pid)
    assert req.style_profile == "reference-style" and req.captions is False
    assert " ".join(ctx.pipeline.load_script(pid).narration) == " ".join(SCRIPT.split())


def test_brief_inside_a_short_replaces_script_only(env):
    ctx, c, *_ = env
    pid = start(env)
    new = ("Tides rise and fall twice a day because of the moon. The sun adds a smaller pull. "
           "Spring tides come at new and full moon. Neap tides come in between. Fishermen plan around them.")
    say(env, pid, "Captions: on\nStyle: Cyberpunk\nScript:\n" + new)
    assert " ".join(ctx.pipeline.load_script(pid).narration) == new
    req = ctx.pipeline.request(pid)
    assert req.captions is True and req.style_profile == "cyberpunk"


def test_compound_message_runs_every_change(env):
    ctx, c, tts, be, chat = env
    pid = start(env)
    say(env, pid, "add subtitles, set music volume to 25%")
    req = ctx.pipeline.request(pid)
    assert req.captions is True and req.music_volume == 0.25
    texts = [m["text"] for m in ctx.db.messages(pid)] if hasattr(ctx.db, "messages") else []
    assert not texts or any("2 changes" in t for t in texts)


def _bare_chat(running, cancel_flag):
    """A ChatService with only the parts the stop/delete paths touch."""
    from app.services.chat.service import ChatService
    svc = ChatService.__new__(ChatService)
    notes, stopped = [], []

    class Jobs:
        def active_jobs(self, pid=None):
            return [{"id": "j1", "status": "running", "cancel": cancel_flag}] if running else []
        def stop_project(self, pid, wait=0):
            stopped.append(pid); return 1

    class DB:
        def add_message(self, pid, role, text, kind="text", *a):
            notes.append(text)
    svc.jobs, svc.db, svc._pending = Jobs(), DB(), {}
    svc.ctx = type("C", (), {"settings": type("S", (), {"projects_dir": "/nonexistent"})()})()
    return svc, notes, stopped


def test_delete_while_job_running_answers_at_once_and_stays_pending():
    svc, notes, stopped = _bare_chat(running=True, cancel_flag=0)
    svc._delete_confirmed("p1")
    assert stopped == ["p1"]                                   # makes sure the job is stopping
    assert "Wait for the stop to finish" in notes[-1] and 'say "yes" again' in notes[-1]
    assert svc._pending["p1"] == {"kind": "delete_project"}     # the next yes works


def test_delete_while_already_stopping_does_not_signal_again():
    svc, notes, stopped = _bare_chat(running=True, cancel_flag=1)
    svc._delete_confirmed("p1")
    assert stopped == [] and "Wait for the stop" in notes[-1]


def test_short_script_is_not_cut_into_many_scenes(style):
    from app.services.script.generator import script_from_text
    from app.services.planning.planner import plan_scenes
    text = "Bees make honey. They fly far. Each bee works hard. Hives stay warm."   # 13 words
    photo = [s for s in plan_scenes(script_from_text(text, "Bees"), style).scenes if s.layout.value in ("photo_headline", "stat")]
    assert 1 <= len(photo) <= 2
    twenty = "Bees make honey. They fly far. Each bee works hard. Hives stay warm. Honey is sweet. Wax is useful too."   # 20 words, 6 sentences
    n20 = len([s for s in plan_scenes(script_from_text(twenty, "Bees"), style).scenes if s.layout.value in ("photo_headline", "stat")])
    assert n20 <= 2
    # a normal script keeps its natural beats, so "add a scene" always grows the plan
    base = ("Every year millions of people travel to see the northern lights. The lights are caused by solar particles hitting the air. "
            "They appear most often near the poles. Winter nights give the clearest view. Clouds can hide them completely. "
            "Cameras often see more colour than your eyes do. Tour guides track the forecast every evening. Pack warm clothes and plan for a long wait.")
    more = base + " The aurora dances over the ice."
    count = lambda t: len([s for s in plan_scenes(script_from_text(t, "Lights"), style).scenes if s.layout.value in ("photo_headline", "stat")])
    assert count(more) == count(base) + 1
    long_text = " ".join(["The quick brown fox jumps over the lazy dog today."] * 8)    # 72 words
    n_long = len([s for s in plan_scenes(script_from_text(long_text, "Fox"), style).scenes if s.layout.value in ("photo_headline", "stat")])
    assert 6 <= n_long <= 9


def test_sidebar_links_have_tap_height():
    from pathlib import Path
    css = (Path(__file__).resolve().parents[1] / "app/static/chat.css").read_text()
    assert ".plist a{min-height:44px" in css
