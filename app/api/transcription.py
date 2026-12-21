"""Studio-only API. Store uploads only for the duration of one local inference."""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import threading

from fastapi import FastAPI, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from app.services.audio.transcription import AudioTranscriber, AudioTranscriptionError, MAX_AUDIO_BYTES


def install(api: FastAPI, cache_dir: Path) -> None:
    transcriber = AudioTranscriber(cache_dir / "speech-models")
    slot = threading.BoundedSemaphore(1)

    @api.post("/api/chat/transcribe")
    async def transcribe(request: Request):
        if request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}:
            raise HTTPException(403, "Use the signed-in Shorts page to transcribe audio.")
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/octet-stream":
            raise HTTPException(415, "Send an audio file as application/octet-stream.")
        if not slot.acquire(blocking=False):
            raise HTTPException(429, "Another recording is being transcribed. Try again in a moment.")
        try:
            with TemporaryDirectory(prefix="shorts-speech-") as directory:
                source = Path(directory) / "source"
                count = 0
                with source.open("wb") as handle:
                    async for chunk in request.stream():
                        count += len(chunk)
                        if count > MAX_AUDIO_BYTES:
                            raise HTTPException(413, "Choose an audio file no larger than 25 MB.")
                        handle.write(chunk)
                if not count:
                    raise HTTPException(422, "Choose an audio file first.")
                try:
                    return await run_in_threadpool(transcriber.transcribe, source)
                except AudioTranscriptionError as exc:
                    raise HTTPException(exc.status, str(exc)) from exc
        finally:
            slot.release()
