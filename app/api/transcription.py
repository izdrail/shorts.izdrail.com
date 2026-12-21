"""Studio-only API. Store uploads only for the duration of one local inference."""
from __future__ import annotations

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
import threading

from fastapi import FastAPI, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool

from app.services.audio.transcription import AudioTranscriber, AudioTranscriptionError, MAX_AUDIO_BYTES


UPLOAD_TIMEOUT_S = 30


async def save_audio(request: Request, source: Path) -> int:
    count = 0
    with source.open("wb") as handle:
        async for chunk in request.stream():
            count += len(chunk)
            if count > MAX_AUDIO_BYTES:
                raise HTTPException(413, "Choose an audio file no larger than 25 MB.")
            handle.write(chunk)
    return count


def install(api: FastAPI, cache_dir: Path) -> None:
    transcriber = AudioTranscriber(cache_dir / "speech-models")
    slot = threading.BoundedSemaphore(1)

    @api.post("/api/chat/transcribe")
    async def transcribe(request: Request, response: Response):
        if request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}:
            raise HTTPException(403, "Use the signed-in Shorts page to transcribe audio.")
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/octet-stream":
            raise HTTPException(415, "Send an audio file as application/octet-stream.")
        declared = request.headers.get("content-length", "")
        if declared.isascii() and declared.isdecimal() and (len(declared) > 12 or int(declared) > MAX_AUDIO_BYTES):
            raise HTTPException(413, "Choose an audio file no larger than 25 MB.")
        if not slot.acquire(blocking=False):
            raise HTTPException(429, "Another recording is being transcribed. Try again in a moment.")
        try:
            with TemporaryDirectory(prefix="shorts-speech-") as directory:
                source = Path(directory) / "source"
                try:
                    count = await asyncio.wait_for(save_audio(request, source), timeout=UPLOAD_TIMEOUT_S)
                except asyncio.TimeoutError as exc:
                    raise HTTPException(408, "The audio upload took too long. Try a smaller file.") from exc
                if not count:
                    raise HTTPException(422, "Choose an audio file first.")
                try:
                    result = await run_in_threadpool(transcriber.transcribe, source)
                    response.headers["Cache-Control"] = "private, no-store"
                    return result
                except AudioTranscriptionError as exc:
                    raise HTTPException(exc.status, str(exc)) from exc
        finally:
            slot.release()
