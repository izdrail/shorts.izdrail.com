"""Cloned voices, image generation, music library, colours."""
import io
import json
import subprocess
import wave
import pytest
from pathlib import Path
from fastapi.testclient import TestClient
from PIL import Image

from app.services.audio.library import MusicError, MusicLibrary, YouTubeAudioIndex
from app.services.media.imagegen import ImageGenError, ImageGenerator
from app.services.media.library import MediaLibrary
from app.services.theme import clean_palette, contrast, resolve_video_palette, theme_css, ui_theme, video_warnings
from app.services.voice.clone import VoiceLibrary
from app.database.db import Database


def tone_wav(path, secs=8.0):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=f=220:d={secs}", str(path)], check=True)
    return path.read_bytes()


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    from app.config import reset_settings
    reset_settings()
    from app.main import create_app
    from tests.conftest import login
    return login(TestClient(create_app()))


# ----- voices -----
def test_clone_requires_consent_and_min_length(tmp_path):
    lib = VoiceLibrary(tmp_path / "v")
    data = tone_wav(tmp_path / "a.wav", 8)
    with pytest.raises(ValueError, match="right to clone"):
        lib.add("me", data, ".wav", consent=False)
    short = tone_wav(tmp_path / "s.wav", 2)
    with pytest.raises(ValueError, match="at least"):
        lib.add("short", short, ".wav", consent=True)
    assert not (tmp_path / "v" / "short").exists()  # failed upload leaves nothing behind
    meta = lib.add("Me Voice", data, ".wav", consent=True)
    assert meta["name"] == "me-voice" and meta["consent_confirmed"] and lib.names() == ["me-voice"]
    with pytest.raises(ValueError, match="exists"):
        lib.add("me-voice", data, ".wav", consent=True)
    with pytest.raises(ValueError):
        lib._dir("../evil")
    lib.delete("me-voice")
    assert lib.names() == []


def test_voice_routes(client, tmp_path):
    data = tone_wav(tmp_path / "a.wav", 7)
    r = client.post("/voices", data={"name": "stefan", "consent": "true"}, files={"file": ("a.wav", data, "audio/wav")}, follow_redirects=False)
    assert r.status_code == 303
    r = client.post("/voices", data={"name": "nope"}, files={"file": ("a.wav", data, "audio/wav")})
    assert r.status_code == 422
    assert "stefan" in client.get("/voices").text
    assert client.get("/voices/stefan/sample.wav").status_code == 200
    assert client.get("/voices/..%2Fx/sample.wav").status_code in (404, 422)
    assert client.post("/voices/stefan/delete", follow_redirects=False).status_code == 303


def test_xtts_voices_listed_and_cache_key_tracks_sample(settings, tmp_path):
    from app.services.voice.tts import TTSService
    t = TTSService(settings)
    t.clones.add("anna", tone_wav(tmp_path / "a.wav", 7), ".wav", consent=True)
    assert t.voices("xtts") == ["anna"]
    k1 = t.key("hi", "xtts", "anna", "en", 1.0)
    (t.clones.root / "anna" / "sample.wav").write_bytes(tone_wav(tmp_path / "b.wav", 9))
    assert t.key("hi", "xtts", "anna", "en", 1.0) != k1


# ----- images -----
class FakeBackend:
    name = "fake"
    def __init__(self, ok=True): self.ok, self.calls = ok, []
    def available(self): return True
    def generate(self, prompt, w, h, seed):
        self.calls.append((prompt, seed))
        if not self.ok:
            raise RuntimeError("boom")
        b = io.BytesIO(); Image.new("RGB", (w, h), (30, 90, 160)).save(b, "PNG"); return b.getvalue()


def test_image_generation_stores_licence_and_is_reproducible(settings, tmp_path):
    db = Database(settings.db_path); lib = MediaLibrary(db, settings.library_dir)
    be = FakeBackend()
    g = ImageGenerator(settings, lib, backends=[be])
    row = g.generate("the moon over a desert")
    assert row["source"] == "ai-generated" and "Community License" in row["license"] and "seed" in row["attribution"]
    g.generate("the moon over a desert")
    assert be.calls[0] == be.calls[1]  # same prompt and variation, same seed
    g.generate("the moon over a desert", variation=1)
    assert be.calls[2][1] != be.calls[0][1]


def test_image_generation_failure_is_reported(settings, monkeypatch):
    db = Database(settings.db_path); lib = MediaLibrary(db, settings.library_dir)
    with pytest.raises(ImageGenError, match="boom"):
        ImageGenerator(settings, lib, backends=[FakeBackend(ok=False)]).generate("x")
    from app.services.media.imagegen import LocalBackend
    monkeypatch.setattr(LocalBackend, "available", lambda self: False)
    with pytest.raises(ImageGenError, match="not configured"):
        ImageGenerator(settings, lib).generate("x")  # no key, no diffusers


# ----- music -----
INDEX = {"all": [{"id": "A" * 12, "name": "Calm_Ambient_Drift.mp3", "mimeType": "audio/mpeg"},
                 {"id": "B" * 12, "name": "Fast_Rock_Anthem.mp3", "mimeType": "audio/mpeg"},
                 {"id": "C" * 12, "name": "notes.txt", "mimeType": "text/plain"}]}


def make_music(settings, tmp_path):
    src = tmp_path / "src.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=330:d=4", str(src)], check=True)
    idx = YouTubeAudioIndex(settings, fetcher=lambda: INDEX)
    return MusicLibrary(settings, idx, downloader=lambda tid, dest: dest.write_bytes(src.read_bytes()))


def test_music_search_marks_every_track_unverified(settings, tmp_path):
    lib = make_music(settings, tmp_path)
    res = lib.index.search("calm ambient")
    assert [r["title"] for r in res] == ["Calm Ambient Drift"]
    assert res[0]["licence_status"] == "unverified" and res[0]["attribution_required"] == "unknown"
    assert lib.index.search("notes") == []  # non-audio entries are dropped


def test_music_add_verify_and_unknown_ids(settings, tmp_path):
    lib = make_music(settings, tmp_path)
    m = lib.add_from_youtube("A" * 12)
    assert m["licence_status"] == "unverified" and m["duration_s"] > 3
    with pytest.raises(MusicError):
        lib.add_from_youtube("Z" * 12)
    with pytest.raises(MusicError):
        lib.add_from_youtube("../../etc/passwd")
    with pytest.raises(MusicError):
        lib.verify("A" * 12, "maybe")
    v = lib.verify("A" * 12, "yes")
    assert v["licence_status"] == "user-verified" and v["attribution_required"] == "yes"
    with pytest.raises(MusicError, match="licence"):
        lib.add_upload(b"x", ".mp3", "t", "")
    lib.delete("A" * 12)
    assert lib.list() == []


def test_music_verify_route_needs_checkbox(client):
    lib = client.app.state.ctx.pipeline.music
    src = lib.dir.parent / "s.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=330:d=4", str(src)], check=True)
    m = lib.add_upload(src.read_bytes(), ".mp3", "mine", "I own it")
    assert m["licence_status"] == "user-declared"
    assert client.get("/music").status_code == 200
    assert client.post(f"/music/{m['id']}/verify", data={"attribution_required": "no"}).status_code == 422


def test_music_add_from_youtube_video(settings, tmp_path, monkeypatch):
    import app.services.audio.library as audiolib
    lib = make_music(settings, tmp_path)
    src = tmp_path / "yt.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:d=3", str(src)], check=True)
    calls = []
    def fake_run(cmd, timeout=120):
        calls.append(cmd)
        if "--get-title" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="My Own Track\n", stderr="")
        out = Path(cmd[cmd.index("-o") + 1].replace("%(ext)s", "mp3"))
        out.write_bytes(src.read_bytes())
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
    monkeypatch.setattr(audiolib, "run", fake_run)
    m = lib.add_from_youtube_video("dQw4w9WgXcQ")
    assert m["id"] == "ytdQw4w9WgXcQ" and m["title"] == "My Own Track" and m["source"] == "youtube-video"
    assert m["licence_status"] == "unverified" and m["duration_s"] > 2
    assert lib.add_from_youtube_video("dQw4w9WgXcQ")["id"] == m["id"]   # cached, no second download
    assert sum("--get-title" in c for c in calls) == 1
    with pytest.raises(MusicError):
        lib.add_from_youtube_video("not a real id!!")
    def dead(cmd, timeout=120):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="ERROR")
    monkeypatch.setattr(audiolib, "run", dead)
    with pytest.raises(MusicError, match="could not reach"):
        lib.add_from_youtube_video("ABCDEFGH123")


# ----- colours -----
def test_palette_validation():
    assert clean_palette({"gold": "#ABC"}) == {"gold": "#abc"}
    for bad in ("red", "#12", "url(x)", "#gggggg", '#fff"onload=1'):
        with pytest.raises(ValueError):
            clean_palette({"gold": bad})
    with pytest.raises(ValueError):
        clean_palette({"nope": "#fff"}, ["gold"])
    base = {"gold": "#111111", "cream": "#222222"}
    assert resolve_video_palette(base, "midnight", {"cream": "#ffffff"})["cream"] == "#ffffff"
    with pytest.raises(ValueError):
        resolve_video_palette(base, "bogus")


def test_contrast_warning():
    assert contrast("#ffffff", "#000000") == 21.0
    assert video_warnings({"cream": "#777777", "bg_top": "#808080"})
    assert not video_warnings({"cream": "#ffffff", "bg_top": "#000000"})


def test_default_ui_palette_keeps_aa_contrast():
    t = ui_theme(None)
    for fg, bg in (("ink", "bg"), ("ink", "panel"), ("mut", "bg"), ("mut", "panel"), ("gold", "bg"), ("gold", "panel")):
        assert contrast(t[fg], t[bg]) >= 4.5, f"{fg} on {bg} drops below WCAG AA: {contrast(t[fg], t[bg])}:1"
    # primary buttons carry --ongold text (color-mix of --bg with black) on the --gold accent
    h = t["bg"].lstrip("#")
    ongold = "#" + "".join(f"{int(int(h[i:i + 2], 16) * 0.85):02x}" for i in (0, 2, 4))
    assert contrast(ongold, t["gold"]) >= 4.5, f"ongold on gold: {contrast(ongold, t['gold'])}:1"


def test_ui_theme_ignores_junk_and_serves_css(client):
    assert ui_theme({"gold": "javascript:1", "bg": "#000000", "zzz": "#fff"})["bg"] == "#000000"
    assert "--gold:#a78bfa" in theme_css(ui_theme({"gold": "nope"}))
    r = client.post("/appearance/ui", data={"bg": "#101010", "gold": "#ff8800"}, follow_redirects=False)
    assert r.status_code == 303
    css = client.get("/theme.css").text
    assert "--bg:#101010" in css and "--gold:#ff8800" in css
    assert client.post("/appearance/ui", data={"bg": "red"}).status_code == 422
    client.post("/appearance/ui", data={"reset": "1"})
    assert "--bg:#0f172a" in client.get("/theme.css").text
    assert client.get("/appearance").status_code == 200


def test_request_palette_reaches_composition(settings, style, tmp_path):
    from app.schemas.models import GenerationRequest
    r = GenerationRequest(topic="x", theme_preset="forest", palette={"gold": "#ff0000"})
    pal = resolve_video_palette(style.palette, r.theme_preset, r.palette)
    assert pal["gold"] == "#ff0000" and pal["bg_top"] == "#0f3a2a"
    with pytest.raises(ValueError):
        GenerationRequest(topic="x", palette={"gold": "javascript:1"})
    with pytest.raises(ValueError):
        GenerationRequest(topic="x", theme_preset="nope")


def test_new_pages_render(client):
    for u in ("/", "/voices", "/music", "/appearance", "/library", "/settings"):
        assert client.get(u).status_code == 200, u


# ----- local GPU defaults -----
def test_defaults_prefer_local_gpu(settings):
    from app.config import Settings
    from app.schemas.models import GenerationRequest
    assert Settings().tts_engine == "auto" and Settings().image_backend == "auto"
    assert GenerationRequest(topic="x").tts_engine == "auto"
    db = Database(settings.db_path)
    g = ImageGenerator(settings, MediaLibrary(db, settings.library_dir))
    assert [b.name for b in g.backends] == ["offline", "local", "local", "remote"]  # offline-images first, cartoon model (if cached), sd-turbo, remote


def test_auto_engine_resolution(settings, tmp_path):
    from app.services.voice.tts import TTSService
    t = TTSService(settings)

    class Yes:
        def available(self): return True
    class No:
        def available(self): return False
    t.clones.add("anna", tone_wav(tmp_path / "a.wav", 7), ".wav", consent=True)
    t.engines.update({"xtts": Yes(), "coqui": Yes(), "kokoro": Yes(), "piper": Yes()})
    assert t.resolve("auto", "anna") == ("xtts", "anna")
    assert t.resolve("auto", "en_GB-alan-medium") == ("kokoro", settings.kokoro_voice)  # neural voice wins over piper
    t.engines["kokoro"] = No()
    assert t.resolve("auto", "en_GB-alan-medium") == ("coqui", settings.coqui_speaker)
    t.engines["coqui"] = No()
    assert t.resolve("auto", "en_GB-alan-medium") == ("piper", "en_GB-alan-medium")
    t.engines["piper"] = No()
    assert t.resolve("auto", "x")[0] == "gtts"
    assert t.resolve("piper", "v") == ("piper", "v")  # explicit engine is never rewritten


def test_kokoro_engine_mapping_and_postprocess(settings, tmp_path, monkeypatch):
    import sys, types
    from app.services.voice.tts import KokoroEngine, KOKORO_VOICES, TTSService
    calls = {}

    class FakePipeline:
        def __call__(self, text, voice, speed):
            calls["voice"] = voice
            import numpy as np
            yield None, None, np.zeros(2400, dtype=float)

    fake = types.ModuleType("kokoro")
    fake.KPipeline = lambda lang_code="a": FakePipeline()
    monkeypatch.setitem(sys.modules, "kokoro", fake)
    eng = KokoroEngine()
    assert eng.available()
    eng.synth("hello there", "british-man", "en", 1.0, tmp_path / "o.wav")
    assert calls["voice"] == KOKORO_VOICES["british-man"] == "bm_george"
    eng.synth("hello there", "no-such-voice", "en", 1.0, tmp_path / "o.wav")
    assert calls["voice"] == "af_heart"  # unknown names fall back to the default voice

    seen = {}
    t = TTSService(settings)
    t.engines["kokoro"] = eng
    def fake_run(cmd, timeout=120):
        seen["cmd"] = cmd
        Path(cmd[-1]).write_bytes(b"RIFF" + b"\x00" * 2000)  # the ffmpeg step writes the output wav
        return type("R", (), {"returncode": 0, "stderr": ""})()
    monkeypatch.setattr("app.services.voice.tts.run", fake_run)
    monkeypatch.setattr(type(t.engines["kokoro"]), "available", lambda self: True)
    t.speak("a natural sounding voice", engine="kokoro", voice="american-woman")
    af = seen["cmd"][seen["cmd"].index("-af") + 1]
    assert "highpass=f=80" in af and "acompressor" in af and "loudnorm" in af  # the naturalness chain


def test_gpu_report_never_raises_and_doctor_strict(settings, capsys, monkeypatch):
    from app.services import gpu
    rows = gpu.gpu_report()
    assert {"torch", "gpu"} <= {r["name"] for r in rows} and all("fix" in r for r in rows)
    monkeypatch.setattr(gpu, "gpu_report", lambda: [{"name": "gpu", "detail": "cpu", "ok": False, "required": True, "fix": "install cuda"}])
    from app import cli
    monkeypatch.setenv("DATA_DIR", str(settings.root))
    cli.doctor(strict=False)
    out = capsys.readouterr().out
    assert "[warn] gpu: cpu" in out
    assert cli.doctor(strict=True) == 1
    assert "[FAIL] gpu" in capsys.readouterr().out


def test_settings_page_shows_gpu_section(client):
    assert "Local AI (GPU)" in client.get("/settings").text


def test_demo_script_follows_series_title_default_weekly_brief():
    from app.services.script.generator import ScriptService
    from app.schemas.models import GenerationRequest
    svc = ScriptService.__new__(ScriptService)
    sc = svc._offline(GenerationRequest(topic="moon demo"))
    assert "Weekly Brief" in sc.hook and "Weekly Brief" in sc.cta
    assert "Space Brief" in svc._offline(GenerationRequest(topic="moon", series_title="Space Brief")).hook


def test_kokoro_listed_on_voices_pages(client):
    # batch 55 papercut: kokoro engine registered but missing from the dropdown lists
    r = client.get("/voices")
    assert r.status_code == 200 and ">kokoro</option>" in r.text
    r = client.get("/classic")
    assert r.status_code == 200 and ">kokoro</option>" in r.text


def test_synth_failure_surfaces_as_tts_error(settings, monkeypatch):
    from app.services.voice.tts import TTSError, TTSService
    tts = TTSService(settings)
    class _Boom:
        name = "xtts"
        def available(self): return True
        def synth(self, *a, **k): raise RuntimeError("model blew up")
    monkeypatch.setitem(tts.engines, "xtts", _Boom())
    try:
        tts.speak("hello there", engine="xtts", voice="someclone")
        raise SystemExit("should have raised")
    except TTSError as e:
        assert "model blew up" in str(e)


# ----- batch 61: isolated XTTS env -----
def test_xtts_uses_isolated_env_when_present(tmp_path, monkeypatch):
    from app.services.voice.clone import VoiceLibrary, XTTSEngine
    fake_py = tmp_path / "xtts-env" / "bin" / "python"
    fake_py.parent.mkdir(parents=True)
    fake_py.write_text("#!fake")
    lib = VoiceLibrary(tmp_path / "voice_samples")
    sample_dir = lib.root / "bob"
    sample_dir.mkdir(parents=True)
    (sample_dir / "sample.wav").write_bytes(b"wav")
    eng = XTTSEngine(lib, env_python=str(fake_py))
    assert eng.available()  # isolated env counts even without local coqui-tts
    calls = []
    import app.services.voice.clone as cl
    class _R:
        returncode = 0
        stderr = ""
        stdout = ""
    def fake_run(cmd, timeout, env=None):
        calls.append((cmd, timeout, env))
        Path(cmd[cmd.index("--out") + 1]).write_bytes(b"wav")
        return _R()
    monkeypatch.setattr(cl, "run", fake_run)
    out = tmp_path / "out.wav"
    eng.synth("hello there", "bob", "en", 1.0, out)
    cmd, timeout, env = calls[0]
    assert cmd[0] == str(fake_py) and cmd[1].endswith("xtts_worker.py")
    assert "--speaker-wav" in cmd and "bob" in cmd[cmd.index("--speaker-wav") + 1]
    assert env["COQUI_TOS_AGREED"] == "1" and timeout == 900
    assert out.read_bytes() == b"wav"


def test_xtts_isolated_failure_is_honest_tts_error(tmp_path, monkeypatch):
    from app.services.voice.clone import VoiceLibrary, XTTSEngine
    fake_py = tmp_path / "xtts-env" / "bin" / "python"
    fake_py.parent.mkdir(parents=True)
    fake_py.write_text("#!fake")
    lib = VoiceLibrary(tmp_path / "voice_samples")
    (lib.root / "bob").mkdir(parents=True)
    (lib.root / "bob" / "sample.wav").write_bytes(b"wav")
    eng = XTTSEngine(lib, env_python=str(fake_py))
    import app.services.voice.clone as cl
    class _R:
        returncode = 2
        stderr = "ModuleNotFoundError: No module named 'TTS'"
        stdout = ""
    monkeypatch.setattr(cl, "run", lambda *a, **k: _R())
    from app.services.voice.tts import TTSError
    try:
        eng.synth("hello", "bob", "en", 1.0, tmp_path / "out.wav")
        raise SystemExit("should have raised")
    except TTSError as e:
        assert "isolated XTTS failed" in str(e) and "TTS" in str(e)


def test_xtts_without_env_falls_back_to_inprocess(tmp_path, monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules, "TTS", None)  # hermetic: pretend coqui TTS is not installed (it is on the production image)
    from app.services.voice.clone import VoiceLibrary, XTTSEngine
    lib = VoiceLibrary(tmp_path / "voice_samples")
    eng = XTTSEngine(lib, env_python=str(tmp_path / "nope" / "python"))
    # no isolated env: availability depends on a local TTS import (absent in sandbox)
    assert eng.available() is False


def test_auto_engine_keeps_the_chosen_kokoro_voice(settings, tmp_path, monkeypatch):
    from app.services.voice.tts import TTSService
    t = TTSService(settings)
    monkeypatch.setattr(t.engines["kokoro"], "available", lambda: True)
    assert t.resolve("auto", "bf_emma") == ("kokoro", "bf_emma")  # was always the default voice
    assert t.resolve("auto", "en_GB-alan-medium") == ("kokoro", settings.kokoro_voice)


def test_auto_engine_lists_kokoro_voices_when_available(settings, monkeypatch):
    from app.services.voice.tts import TTSService
    t = TTSService(settings)
    monkeypatch.setattr(t.engines["kokoro"], "available", lambda: True)
    vs = t.voices("auto")
    assert "bf_emma" in vs or "bm_george" in vs and len(vs) > 3  # the default engine offers a real choice of voices
    monkeypatch.setattr(t.engines["kokoro"], "available", lambda: False)
    assert settings.coqui_speaker in t.voices("auto")


def test_kokoro_synth_writes_wav_without_scipy(tmp_path, monkeypatch):
    import sys
    import wave
    np = pytest.importorskip("numpy")
    from app.services.voice.tts import KokoroEngine
    monkeypatch.setitem(sys.modules, "scipy", None)  # prove scipy is not needed
    monkeypatch.setitem(sys.modules, "scipy.io", None)
    monkeypatch.setitem(sys.modules, "scipy.io.wavfile", None)
    eng = KokoroEngine.__new__(KokoroEngine)
    eng.default_voice = "af_heart"
    audio = (np.sin(np.linspace(0, 200, 2400)) * 0.5).astype("float32")
    eng._pipeline = lambda code: (lambda text, voice, speed: iter([(None, None, audio)]))
    out = tmp_path / "k.wav"
    eng.synth("hello there", "af_heart", "en", 1.0, out)
    with wave.open(str(out), "rb") as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()) == (1, 2, 24000, 2400)
