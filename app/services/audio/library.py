"""Music library: royalty-free tracks searched in the YouTube Audio Library index and downloaded on demand.

IMPORTANT licence facts (https://support.google.com/youtube/answer/3376882 and community summaries): tracks come under
either the standard YouTube Audio Library licence (meant for YouTube videos) or CC BY 4.0 (credit required, any platform).
The public index used here (names + Drive ids only) does NOT say which licence a track has, so every track is stored as
`licence_status = "unverified"` and `attribution_required = "unknown"`. The Studio shows that on each item, adds the
track name to the credits file, and the user must tick "I checked this track in YouTube Studio" before it counts as
verified. Nothing from here is ever selected automatically."""
from __future__ import annotations
import hashlib
import json
import re
import time
from pathlib import Path

import requests

from app.config import Settings
from app.services.media.safety import validate_url
from app.services.voice.tts import audio_duration, run

LICENSE_NOTE = ("YouTube Audio Library: standard licence (YouTube videos) or CC BY 4.0 (credit required). "
                "Which one applies to this track is not in the index; check it in YouTube Studio > Audio Library.")
MAX_BYTES = 40 * 1024 * 1024
ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,80}$")
YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
YT_VIDEO_NOTE = ("Audio from a pasted YouTube link, not the YouTube Audio Library. Rights belong to the uploader: "
                 "use it only if the video is your own or its licence allows reuse. Check before publishing.")


class MusicError(RuntimeError):
    pass


class YouTubeAudioIndex:
    def __init__(self, settings: Settings, fetcher=None):
        self.s = settings
        self.cache = settings.cache_dir / "yt_audio_index.json"
        self._fetch = fetcher or self._http
        self._tracks: list[dict] | None = None

    def _http(self) -> dict:
        if not self.s.yt_audio_api_url:
            raise MusicError("YT_AUDIO_API_URL is not set")
        validate_url(self.s.yt_audio_api_url)
        r = requests.get(self.s.yt_audio_api_url, timeout=30)
        r.raise_for_status()
        return r.json()

    def tracks(self, refresh: bool = False) -> list[dict]:
        if self._tracks is not None and not refresh:
            return self._tracks
        fresh = self.cache.exists() and time.time() - self.cache.stat().st_mtime < 7 * 86400
        data = None
        if fresh and not refresh:
            data = json.loads(self.cache.read_text())
        else:
            try:
                data = self._fetch()
                self.cache.write_text(json.dumps(data))
            except (requests.RequestException, ValueError) as exc:
                if self.cache.exists():
                    data = json.loads(self.cache.read_text())
                else:
                    raise MusicError(f"cannot reach the YouTube Audio Library index: {exc}") from exc
        self._tracks = [t for t in data.get("all", []) if t.get("id") and str(t.get("mimeType", "")).startswith("audio")]
        return self._tracks

    def search(self, query: str, limit: int = 30) -> list[dict]:
        words = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) > 1]
        if not words:
            return []
        scored = []
        for t in self.tracks():
            name = re.sub(r"[_\-.]+", " ", t.get("name", "").rsplit(".", 1)[0]).lower()
            hit = sum(1 for w in words if w in name)
            if hit:
                scored.append((-hit, name, t))
        scored.sort(key=lambda x: (x[0], x[1]))
        return [{"id": t["id"], "title": name.title(), "mime": t.get("mimeType", ""),
                 "licence_status": "unverified", "attribution_required": "unknown", "licence_note": LICENSE_NOTE}
                for _h, name, t in scored[:limit]]


class MusicLibrary:
    def __init__(self, settings: Settings, index: YouTubeAudioIndex | None = None, downloader=None):
        self.dir = settings.library_dir / "music"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.index = index or YouTubeAudioIndex(settings)
        self._dl = downloader or self._drive_download

    def _drive_download(self, track_id: str, dest: Path) -> None:
        url = f"https://drive.google.com/uc?export=download&id={track_id}"
        validate_url(url)
        with requests.Session() as sess:
            r = sess.get(url, stream=True, timeout=60)
            tok = next((v for k, v in r.cookies.items() if k.startswith("download_warning")), None)
            if tok:
                r = sess.get(url, params={"id": track_id, "confirm": tok}, stream=True, timeout=60)
            r.raise_for_status()
            if "text/html" in r.headers.get("content-type", ""):
                raise MusicError("Google Drive returned a web page instead of audio (quota or permission); try again later")
            n = 0
            with open(dest, "wb") as f:
                for chunk in r.iter_content(65536):
                    n += len(chunk)
                    if n > MAX_BYTES:
                        raise MusicError("track too large")
                    f.write(chunk)

    def _meta(self, tid: str) -> Path:
        return self.dir / f"{tid}.json"

    def add_from_youtube(self, track_id: str, title: str = "") -> dict:
        if not ID_RE.match(track_id):
            raise MusicError("bad track id")
        if self._meta(track_id).exists():
            return self.get(track_id)
        known = {t["id"]: t for t in self.index.tracks()}
        if track_id not in known:
            raise MusicError("unknown track id (not in the YouTube Audio Library index)")
        raw = self.dir / f"{track_id}.download"
        try:
            self._dl(track_id, raw)
            out = self.dir / f"{track_id}.mp3"
            r = run(["ffmpeg", "-v", "error", "-y", "-i", str(raw), "-vn", "-ar", "44100", "-ac", "2", "-b:a", "192k", str(out)], 120)
            if r.returncode != 0 or not out.exists():
                raise MusicError("downloaded file is not valid audio")
            dur = audio_duration(out)
        finally:
            raw.unlink(missing_ok=True)
        name = title or re.sub(r"[_\-.]+", " ", known[track_id]["name"].rsplit(".", 1)[0]).title()
        meta = {"id": track_id, "title": name, "path": str(out), "duration_s": round(dur, 1), "source": "youtube-audio-library",
                "licence_status": "unverified", "attribution_required": "unknown", "licence_note": LICENSE_NOTE,
                "sha256": hashlib.sha256(out.read_bytes()).hexdigest(), "added": time.time()}
        self._meta(track_id).write_text(json.dumps(meta, indent=2))
        return meta

    def add_upload(self, data: bytes, suffix: str, title: str, licence: str, attribution: str = "") -> dict:
        if not licence.strip():
            raise MusicError("state the licence of the uploaded track (e.g. CC0, CC BY 4.0, 'I own it')")
        tid = "up" + hashlib.sha256(data).hexdigest()[:14]
        raw = self.dir / f"{tid}.upload"
        raw.write_bytes(data)
        out = self.dir / f"{tid}.mp3"
        try:
            r = run(["ffmpeg", "-v", "error", "-y", "-i", str(raw), "-vn", "-ar", "44100", "-ac", "2", "-b:a", "192k", str(out)], 120)
            if r.returncode != 0 or not out.exists():
                raise MusicError("not a valid audio file")
            dur = audio_duration(out)
        finally:
            raw.unlink(missing_ok=True)
        meta = {"id": tid, "title": title or "Uploaded track", "path": str(out), "duration_s": round(dur, 1), "source": "upload",
                "licence_status": "user-declared", "attribution_required": "yes" if attribution else "no",
                "licence_note": f"User-declared licence: {licence[:200]}", "attribution": attribution[:300], "added": time.time()}
        self._meta(tid).write_text(json.dumps(meta, indent=2))
        return meta

    def add_from_youtube_video(self, video_id: str, title: str = "") -> dict:
        """Audio from an arbitrary YouTube link pasted in chat. NOT the YouTube Audio Library: rights belong to
        the uploader, so the track is stored unverified and the user must confirm rights before publishing."""
        if not YT_ID_RE.match(video_id):
            raise MusicError("that does not look like a YouTube video id")
        tid = "yt" + video_id
        if self._meta(tid).exists():
            return self.get(tid)
        url = f"https://www.youtube.com/watch?v={video_id}"
        try:
            p = run(["yt-dlp", "--no-playlist", "--get-title", url], 60)
        except FileNotFoundError as exc:
            raise MusicError("yt-dlp is not installed on the server") from exc
        if p.returncode != 0:
            raise MusicError("could not reach that YouTube video (private, removed, or region-locked?)")
        name = title or (p.stdout.strip().splitlines() or [""])[0].strip()[:120] or f"YouTube {video_id}"
        base = self.dir / tid
        try:
            p = run(["yt-dlp", "--no-playlist", "-x", "--audio-format", "mp3", "--audio-quality", "192k",
                     "-o", str(base) + ".%(ext)s", url], 600)
            out = self.dir / f"{tid}.mp3"
            if p.returncode != 0 or not out.exists():
                raise MusicError("the audio download failed - YouTube may be blocking this server")
            if out.stat().st_size > MAX_BYTES:
                raise MusicError("that video's audio is too large for a music bed")
            dur = audio_duration(out)
            if dur > 30 * 60:
                raise MusicError("that video is over 30 minutes - pick a shorter track")
        finally:
            for ext in (".download", ".webm", ".m4a", ".opus", ".part"):
                (self.dir / f"{tid}{ext}").unlink(missing_ok=True)
        meta = {"id": tid, "title": name, "path": str(out), "duration_s": round(dur, 1), "source": "youtube-video",
                "licence_status": "unverified", "attribution_required": "unknown", "licence_note": YT_VIDEO_NOTE,
                "source_url": url, "sha256": hashlib.sha256(out.read_bytes()).hexdigest(), "added": time.time()}
        self._meta(tid).write_text(json.dumps(meta, indent=2))
        return meta

    def get(self, tid: str) -> dict:
        if not ID_RE.match(tid) and not tid.startswith("up"):
            raise MusicError("bad track id")
        p = self._meta(tid)
        if not p.exists():
            raise MusicError("track not in library")
        m = json.loads(p.read_text())
        path = Path(m["path"])
        if not path.is_file():
            candidate = self.dir / path.name
            if not candidate.is_file():
                raise MusicError("music file is missing from the library")
            m["path"] = str(candidate)
            p.write_text(json.dumps(m, indent=2))
        return m

    def list(self) -> list[dict]:
        return sorted((json.loads(p.read_text()) for p in self.dir.glob("*.json")), key=lambda m: -m.get("added", 0))

    def verify(self, tid: str, attribution_required: str) -> dict:
        if attribution_required not in ("yes", "no"):
            raise MusicError("attribution_required must be yes or no")
        m = self.get(tid)
        m["licence_status"] = "user-verified"
        m["attribution_required"] = attribution_required
        self._meta(tid).write_text(json.dumps(m, indent=2))
        return m

    def delete(self, tid: str) -> None:
        m = self.get(tid)
        Path(m["path"]).unlink(missing_ok=True)
        self._meta(tid).unlink(missing_ok=True)
