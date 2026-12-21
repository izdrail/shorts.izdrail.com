from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import shutil
from threading import Event
from types import SimpleNamespace
import wave

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jinja2 import Environment

from app.api import transcription
from app.auth import install as install_auth, make_token, COOKIE
from app.config import Settings
from app.services.chat.create_options import transcript_voice
from app.services.audio.transcription import AudioTranscriber, AudioTranscriptionError, MAX_AUDIO_SECONDS


BINARY = {"content-type": "application/octet-stream"}


def make_wav(path, frames):
    with wave.open(str(path), "wb") as out:
        out.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        out.writeframes(b"\x00\x00" * frames)


@pytest.fixture
def client(tmp_path, monkeypatch):
    app = FastAPI()
    settings = Settings(data_dir=str(tmp_path))
    install_auth(app, settings, SimpleNamespace(env=Environment()))
    transcription.install(app, tmp_path)
    return TestClient(app), {COOKIE: make_token(settings)}


def test_audio_api_requires_login_and_rejects_cross_site(client, monkeypatch):
    http, signed_in = client
    assert http.post("/api/chat/transcribe", content=b"a", headers=BINARY).status_code == 401
    http.cookies.update(signed_in)
    assert http.post("/api/chat/transcribe", content=b"a", headers={**BINARY, "Sec-Fetch-Site": "same-site"}).status_code == 403
    assert http.post("/api/chat/transcribe", content=b"a", headers={"content-type": "text/plain"}).status_code == 415
    assert http.post("/api/chat/transcribe", content=b"", headers=BINARY).status_code == 422
    monkeypatch.setattr(transcription, "MAX_AUDIO_BYTES", 3)
    assert http.post("/api/chat/transcribe", content=b"too large", headers=BINARY).status_code == 413
    assert http.post("/api/chat/transcribe", content=iter([b"ab", b"cd"]), headers=BINARY).status_code == 413


def test_signed_in_transcript_returns_text_only_and_cleans_source(client, monkeypatch):
    http, signed_in = client
    http.cookies.update(signed_in)
    seen = []

    def fake(self, source):
        assert source.read_bytes() == b"audio bytes"
        seen.append(source)
        return {"text": "Stop at the river.", "language": "en"}

    monkeypatch.setattr(AudioTranscriber, "transcribe", fake)
    out = http.post("/api/chat/transcribe", content=b"audio bytes", headers=BINARY)
    assert out.status_code == 200
    assert out.headers["cache-control"] == "private, no-store"
    assert out.json() == {"text": "Stop at the river.", "language": "en"}
    assert seen and not seen[0].parent.exists()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is installed in the serving image")
def test_actual_decoder_and_model_contract(tmp_path):
    source = tmp_path / "upload"
    make_wav(source, 16000)
    recognition = AudioTranscriber(tmp_path / "models")

    def fake_model(path, **kwargs):
        with wave.open(path, "rb") as pcm:
            assert (pcm.getframerate(), pcm.getnchannels()) == (16000, 1)
        assert kwargs["task"] == "transcribe" and kwargs["vad_filter"]
        return iter([SimpleNamespace(text=" Bonjour."), SimpleNamespace(text=" Bienvenue!")]), SimpleNamespace(language="fr")

    recognition._model = SimpleNamespace(transcribe=fake_model)
    assert recognition.transcribe(source) == {"text": "Bonjour. Bienvenue!", "language": "fr"}


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is installed in the serving image")
def test_actual_decoder_rejects_invalid_and_too_long(tmp_path):
    source = tmp_path / "upload"
    recognition = AudioTranscriber(tmp_path / "models")
    source.write_bytes(b"Not audio")
    with pytest.raises(AudioTranscriptionError, match="Could not read"):
        recognition.transcribe(source)
    make_wav(source, (MAX_AUDIO_SECONDS + 1) * 16000)
    with pytest.raises(AudioTranscriptionError, match="3 minutes") as error:
        recognition.transcribe(source)
    assert error.value.status == 413


def test_audio_busy_slot_survives_failure_then_releases(client, monkeypatch):
    http, signed_in = client
    http.cookies.update(signed_in)
    reached, release = Event(), Event()

    def controlled(self, source):
        reached.set()
        assert release.wait(5)
        raise AudioTranscriptionError("No speech was detected.")

    monkeypatch.setattr(AudioTranscriber, "transcribe", controlled)
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(http.post, "/api/chat/transcribe", content=b"first", headers=BINARY)
        try:
            assert reached.wait(5)
            assert http.post("/api/chat/transcribe", content=b"second", headers=BINARY).status_code == 429
        finally:
            release.set()
        assert pending.result().status_code == 422
    monkeypatch.setattr(AudioTranscriber, "transcribe", lambda self, src: {"text": "Ready", "language": "en"})
    assert http.post("/api/chat/transcribe", content=b"third", headers=BINARY).status_code == 200


def test_transcript_voice_uses_matching_woman_and_preserves_default():
    engine = SimpleNamespace(available=lambda: True)
    voices = {"piper": ["en_GB-alan-medium", "en_GB-alba-medium", "fr_FR-eva_k-x_low"], "kokoro": ["am_michael", "af_heart"]}
    tts = SimpleNamespace(engines={"piper": engine, "kokoro": engine}, voices=voices.get,
                          s=SimpleNamespace(piper_voice="en_GB-alba-medium"))
    assert transcript_voice(tts, "Short audio.", "en", "").voice == "en_GB-alba-medium"
    assert transcript_voice(tts, "Bonjour!", "fr", "").voice == "fr_FR-eva_k-x_low"
    assert transcript_voice(tts, "Bonjour!", "fr", "piper:en_GB-alba-medium").voice == "en_GB-alba-medium"
    with pytest.raises(ValueError, match="No matching"):
        transcript_voice(tts, "Bună!", "ro", "")
    with pytest.raises(ValueError, match="no longer available"):
        transcript_voice(tts, "Short audio.", "en", "piper:en_GB-alan-medium")
