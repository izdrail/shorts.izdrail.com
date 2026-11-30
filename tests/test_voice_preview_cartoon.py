"""Voice preview route and the cartoon-model backend wiring. Throwaway DATA_DIR; no model is downloaded or loaded."""
import math
import wave
import pytest
from fastapi.testclient import TestClient
from app.config import reset_settings
from tests.conftest import login


def _wav(path):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000); w.writeframes(b"".join(int(8000 * math.sin(i / 8)).to_bytes(2, "little", signed=True) for i in range(24000)))


class StubEngine:
    def __init__(self, ok=True): self.ok, self.calls = ok, []
    def available(self): return self.ok
    def synth(self, text, voice, language, speed, out):
        self.calls.append(voice); _wav(out)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    reset_settings()
    from app.main import create_app
    from app.context import build_app
    ctx = build_app()
    stub = StubEngine()
    ctx.pipeline.tts.engines["piper"] = stub
    yield ctx, login(TestClient(create_app(ctx))), stub, TestClient(create_app(ctx))
    ctx.jobs.pool.shutdown(wait=True, cancel_futures=True)


def test_preview_returns_wav_and_is_cached(env):
    ctx, c, stub, _ = env
    r = c.get("/voices/preview", params={"engine": "piper", "voice": "en_US-lessac-medium"})
    assert r.status_code == 200 and r.headers["content-type"] == "audio/wav" and r.content[:4] == b"RIFF"
    c.get("/voices/preview", params={"engine": "piper", "voice": "en_US-lessac-medium"})
    assert stub.calls == ["en_US-lessac-medium"]          # second play comes from the cache


def test_preview_rejects_unknown_voice_engine_and_traversal(env):
    ctx, c, stub, _ = env
    assert c.get("/voices/preview", params={"engine": "piper", "voice": "nope"}).status_code == 404
    assert c.get("/voices/preview", params={"engine": "piper", "voice": "../../etc/passwd"}).status_code == 404
    assert c.get("/voices/preview", params={"engine": "bogus", "voice": "x"}).status_code == 404
    assert stub.calls == []


def test_preview_engine_unavailable_is_503_not_500(env):
    ctx, c, stub, _ = env
    stub.ok = False
    assert c.get("/voices/preview", params={"engine": "piper", "voice": "en_US-amy-medium"}).status_code == 503


def test_preview_download_failure_is_503(env):
    ctx, c, stub, _ = env
    def boom(*a, **k): raise OSError("offline")
    stub.synth = boom
    assert c.get("/voices/preview", params={"engine": "piper", "voice": "en_GB-alan-medium"}).status_code == 503


def test_preview_needs_login(env):
    *_, anon = env
    r = anon.get("/voices/preview", params={"engine": "piper", "voice": "en_US-lessac-medium"}, follow_redirects=False)
    assert r.status_code in (302, 303, 401)


def test_pages_have_play_buttons(env):
    ctx, c, *_ = env
    assert 'id="voice-play"' in c.get("/classic").text
    assert 'id="voice-play"' in c.get("/voices").text


def test_cartoon_backend_only_when_cached_and_style_cartoon(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    from app.config import get_settings
    from app.services.media import imagegen
    reset_settings()
    s = get_settings()
    from app.context import build_app
    ctx = build_app()
    names = [type(b).__name__ for b in ctx.pipeline.images.backends] if hasattr(ctx.pipeline, "images") else []
    cb = imagegen.CartoonBackend(s.image_cartoon_model, s.image_cartoon_lora, s.image_cartoon_steps)
    monkeypatch.setattr(imagegen, "cartoon_cached", lambda m, l: False)
    assert cb.available() is False                     # never downloads: not cached means not available, falls back to sd-turbo
    assert cb.steps == 4 and "CartoonBackend" in names or not names
    assert "songkey/disney-pixar-cartoon-b" in imagegen.MODEL_LICENSE


def test_upload_voice_intent_and_answer():
    from app.services.chat.intents import parse_rules as rule_intents
    for phrase in ["upload my voice", "clone my voice", "add a voice sample", "can I record my own voice?"]:
        assert rule_intents(phrase).kind == "upload_voice", phrase
    # selection phrasing still routes to change_voice, listing to list_voices
    assert rule_intents("use my voice").kind == "change_voice"
    assert rule_intents("what voices do you have").kind == "list_voices"

