"""Video-aware ingest and scene preparation use the existing library and offline FFmpeg."""
from __future__ import annotations

import hashlib
import json
import math
import shutil
import subprocess
import time
import uuid
from pathlib import Path

from app.services.media.ltx_client import MAX_CLIP_BYTES


def probe(path: Path) -> dict:
    if not path.is_file() or not 0 < path.stat().st_size <= MAX_CLIP_BYTES:
        raise ValueError("MP4 must be nonempty and at most 50 MiB")
    cmd = ["ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe", "-f", "mov", "-show_entries",
           "format=duration,format_name:stream=codec_type,codec_name,width,height,avg_frame_rate", "-of", "json", str(path)]
    try:
        p = subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=15)
        data = json.loads(p.stdout)
        videos = [s for s in data["streams"] if s.get("codec_type") == "video"]
        if len(videos) != 1:
            raise ValueError
        stream = videos[0]
        w, h = stream["width"], stream["height"]
        seconds = float(data["format"]["duration"])
        if ("mp4" not in data["format"]["format_name"].split(",") or stream["codec_name"] != "h264"
                or not (64 <= w <= 1920 and 64 <= h <= 1920 and math.isfinite(seconds) and 0 < seconds <= 30)):
            raise ValueError
        return {"width": w, "height": h, "duration_seconds": seconds, "fps": stream["avg_frame_rate"],
                "has_audio": any(s.get("codec_type") == "audio" for s in data["streams"])}
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
        raise ValueError("Invalid or unsupported generated H.264 MP4") from exc


def ffmpeg(args, error, timeout):
    try:
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe", *args],
                       check=True, capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(error) from exc


def add_video(library, source: Path, job_id: str, title: str = "") -> dict:
    details = probe(source)
    digest = hashlib.sha256()
    with source.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024**2), b""):
            digest.update(chunk)
    sha = digest.hexdigest()
    aid = uuid.uuid4().hex[:12]
    dest = library.root / f"{aid}.mp4"
    poster = dest.with_suffix(".poster.jpg")
    metadata = dest.with_suffix(".video.json")
    with library.db.conn() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT * FROM assets WHERE kind='video' AND sha256=?", (sha,)).fetchone()
        if row:
            return dict(row)
        try:
            ffmpeg(["-f", "mov", "-i", str(source), "-map", "0:v:0", "-frames:v", "1", "-q:v", "3", str(poster)], "Could not decode a poster frame", 20)
            shutil.copyfile(source, dest)
            metadata.write_text(json.dumps(details))
            c.execute("""INSERT INTO assets(id,path,kind,source,source_url,title,creator,license,attribution,tags,width,
                         height,dhash,sha256,created_at,uses) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)""",
                      (aid, str(dest), "video", "ai-video", "", title.strip()[:120] or "LTX-2.3 generated clip", "LTX-2.3",
                       "", "", json.dumps(["ai-video", "ltx-2.3", job_id]), details["width"], details["height"], "", sha, time.time()))
            return dict(c.execute("SELECT * FROM assets WHERE id=?", (aid,)).fetchone())
        except BaseException:
            for path in (dest, poster, metadata):
                path.unlink(missing_ok=True)
            raise


def prepare_scene_video(source: Path, dest: Path, duration: float, size: tuple[int, int] | None = None) -> None:
    if not math.isfinite(duration) or not 0 < duration <= 180:
        raise ValueError("Unsupported video scene duration")
    dest.unlink(missing_ok=True)
    resize = []
    if size:
        w, h = size
        if not (64 <= w <= 4096 and 64 <= h <= 4096 and w % 2 == 0 and h % 2 == 0):
            raise ValueError("Unsupported video scene canvas")
        resize = ["-vf", f"scale={w}:{h}:force_original_aspect_ratio=increase:force_divisible_by=2,crop={w}:{h},setsar=1"]
    # Compose at the panel's real size so renderers need no CSS object-fit approximation.
    # Native audio remains on the standalone clip. Existing project narration/music is unchanged.
    ffmpeg(["-stream_loop", "-1", "-f", "mov", "-i", str(source), "-t", f"{duration:.4f}", "-map", "0:v:0", "-an", *resize,
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(dest)],
           "Could not prepare generated video for the scene", 45)
