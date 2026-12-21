"""Bounded, in-process speech recognition for audio brought into Studio Create."""
from __future__ import annotations

import logging
import subprocess
import wave
from pathlib import Path

MAX_AUDIO_BYTES = 25 * 1024 * 1024
MAX_AUDIO_SECONDS = 180
MAX_TRANSCRIPT_CHARS = 20_000
log = logging.getLogger(__name__)


class AudioTranscriptionError(ValueError):
    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


class AudioTranscriber:
    def __init__(self, cache_dir: Path):
        self.cache_dir = cache_dir
        self._model = None

    def _normalize(self, source: Path, wav: Path) -> None:
        # Probe bytes, not a user filename or declared MIME. Limit to ordinary audio
        # containers, not playlists or formats that can open other URLs/files.
        try:
            subprocess.run([
                "ffmpeg", "-nostdin", "-v", "error", "-xerror",
                "-protocol_whitelist", "file", "-format_whitelist", "wav,mp3,mov,ogg,flac,aac,matroska,webm",
                "-threads", "1", "-i", str(source), "-map", "0:a:0", "-map_metadata", "-1",
                "-t", str(MAX_AUDIO_SECONDS + 1), "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav),
            ], check=True, timeout=25, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            with wave.open(str(wav), "rb") as decoded:
                frames = decoded.getnframes()
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, wave.Error, EOFError) as exc:
            raise AudioTranscriptionError("Could not read that audio. Try a WAV, MP3, M4A, AAC, OGG, FLAC or WebM file.") from exc
        except OSError as exc:
            raise AudioTranscriptionError("Audio decoding is unavailable. Try again later.", 503) from exc
        if not frames:
            raise AudioTranscriptionError("This file has no audio to transcribe.")
        if frames > MAX_AUDIO_SECONDS * 16_000:
            raise AudioTranscriptionError("Audio must be 3 minutes or shorter. Trim it and try again.", 413)

    def transcribe(self, source: Path) -> dict[str, str]:
        wav = source.with_name("normalized.wav")
        self._normalize(source, wav)
        try:
            if self._model is None:
                from faster_whisper import WhisperModel

                self.cache_dir.mkdir(parents=True, exist_ok=True)
                self._model = WhisperModel("small", device="cpu", compute_type="int8", cpu_threads=2,
                                           download_root=str(self.cache_dir))
            segments, info = self._model.transcribe(str(wav), task="transcribe", vad_filter=True,
                                                    condition_on_previous_text=False, beam_size=3)
            text = "".join(segment.text for segment in segments).strip()
        except Exception as exc:
            # Avoid logging filenames, the original audio, or the recognized words.
            log.warning("Local audio transcription failed (%s)", type(exc).__name__)
            raise AudioTranscriptionError("Transcription is unavailable. Try again in a moment.", 503) from exc
        if not text:
            raise AudioTranscriptionError("No speech was detected. Try a recording with clearer speech.")
        if len(text) > MAX_TRANSCRIPT_CHARS:
            raise AudioTranscriptionError("The transcript is too long for one Short. Split the audio and try again.", 413)
        return {"text": text, "language": info.language}
