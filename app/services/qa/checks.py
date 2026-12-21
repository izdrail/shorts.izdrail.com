"""Stage H/QA: media verification, measured metrics vs the reference profile, contact sheets, determinism."""
from __future__ import annotations
import hashlib
import json
import statistics
import subprocess
import time
from pathlib import Path

from PIL import Image

from app.schemas.models import ScenePlan, StyleProfile
from app.services.voice.tts import run


def ffprobe(path: Path, *, timeout: float = 60) -> dict:
    r = run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)], timeout)
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {r.stderr[-200:]}")
    return json.loads(r.stdout)


def verify_mp4(path: Path, width: int = 1080, height: int = 1920, fps: int = 30, expect_duration: float | None = None,
               tol: float = 0.6, *, deadline: float | None = None) -> dict:
    """Returns {'ok': bool, 'problems': [...], 'info': {...}}. Also decodes the whole file to prove integrity."""
    problems: list[str] = []
    def remaining(limit: int) -> float:
        if deadline is None:
            return limit
        left = deadline - time.monotonic()
        if left <= 0:
            raise subprocess.TimeoutExpired("media QA", 0)
        return min(limit, left)

    info = ffprobe(path) if deadline is None else ffprobe(path, timeout=remaining(60))
    v = next((s for s in info["streams"] if s["codec_type"] == "video"), None)
    a = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
    if not v:
        problems.append("no video stream")
    else:
        if (v["width"], v["height"]) != (width, height):
            problems.append(f"size {v['width']}x{v['height']} != {width}x{height}")
        num, den = (int(x) for x in v["avg_frame_rate"].split("/"))
        if den == 0 or abs(num / den - fps) > 0.05:
            problems.append(f"fps {v['avg_frame_rate']} != {fps}")
        if v.get("codec_name") != "h264":
            problems.append(f"video codec {v.get('codec_name')} (expected h264)")
    if not a:
        problems.append("no audio stream")
    dur = float(info["format"]["duration"])
    if expect_duration and abs(dur - expect_duration) > tol:
        problems.append(f"duration {dur:.2f}s differs from plan {expect_duration:.2f}s")
    dec = run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "null", "-"], remaining(600))
    if dec.returncode != 0 or dec.stderr.strip():
        problems.append(f"decode errors: {dec.stderr[-200:]}")
    loud = run(["ffmpeg", "-nostats", "-i", str(path), "-af", "ebur128", "-f", "null", "-"], remaining(120))
    lufs = None
    for line in loud.stderr.splitlines()[::-1]:
        if line.strip().startswith("I:") and "LUFS" in line:
            lufs = float(line.split()[1])
            break
    return {"ok": not problems, "problems": problems,
            "info": {"width": v and v["width"], "height": v and v["height"], "fps": v and v["avg_frame_rate"],
                     "duration": dur, "video_codec": v and v.get("codec_name"), "audio_codec": a and a.get("codec_name"),
                     "lufs": lufs, "size_bytes": int(info["format"].get("size", 0))}}


def plan_metrics(plan: ScenePlan, style: StyleProfile) -> dict:
    """Pacing metrics of the generated plan in the same terms as the reference analysis."""
    content = [s.duration for s in plan.scenes]
    wpm_words = sum(len(s.narration.split()) for s in plan.scenes)
    if plan.opening_hook:
        wpm_words += len(plan.opening_hook.text.split())
    first_w = next((w.start for s in plan.scenes for w in s.words), 0.0)
    last_w = max((w.end for s in plan.scenes for w in s.words), default=plan.duration)
    speech_span = max(0.1, last_w - first_w)
    cuts = max(0, len(plan.scenes) - 1)
    return {
        "scenes": len(plan.scenes),
        "shot_median_s": round(statistics.median(content), 2), "shot_mean_s": round(statistics.mean(content), 2),
        "shot_min_s": round(min(content), 2), "shot_max_s": round(max(content), 2),
        "cuts_per_min": round(cuts / (plan.duration / 60), 1),
        "wpm": round(wpm_words / speech_span * 60, 1), "duration_s": plan.duration,
        "transitions": cuts,
    }


def compare_to_reference(plan_m: dict, style: StyleProfile) -> list[dict]:
    ref = style.measured
    tol = float(style.pacing.get("tolerance", 0.25))
    rows = []
    pairs = [("shot_median_s", ref.get("shot_median_s")), ("shot_mean_s", ref.get("shot_mean_s")),
             ("cuts_per_min", ref.get("cuts_per_min")), ("wpm", ref.get("narration", {}).get("wpm"))]
    for key, rv in pairs:
        gv = plan_m.get(key)
        if rv in (None, 0) or gv is None:
            continue
        dev = (gv - rv) / rv
        rows.append({"metric": key, "reference": rv, "generated": gv, "deviation_pct": round(dev * 100, 1),
                     "within_tolerance": abs(dev) <= tol})
    return rows


def contact_sheet(video: Path, out: Path, fps: float = 1.0, cols: int = 10, thumb_w: int = 216, start: float = 0,
                  dur: float | None = None) -> Path:
    cmd = ["ffmpeg", "-v", "error", "-y"]
    if start:
        cmd += ["-ss", f"{start}"]
    if dur:
        cmd += ["-t", f"{dur}"]
    cmd += ["-i", str(video), "-vf", f"fps={fps},scale={thumb_w}:-1,tile={cols}x{{rows}}"]
    n = int((dur or ffprobe(video) and float(ffprobe(video)["format"]["duration"])) * fps) + 1
    rows = max(1, -(-n // cols))
    cmd[-1] = cmd[-1].replace("{rows}", str(rows))
    cmd += ["-frames:v", "1", str(out)]
    r = run(cmd, 120)
    if r.returncode != 0:
        raise RuntimeError(r.stderr[-200:])
    return out


def frame_to_jpg(video: Path, t: float, out: Path, width: int | None = None) -> Path:
    vf = ["-vf", f"scale={width}:-1"] if width else []
    r = run(["ffmpeg", "-v", "error", "-y", "-ss", f"{t:.3f}", "-i", str(video), "-frames:v", "1", *vf, "-q:v", "2", str(out)], 60)
    if r.returncode != 0:
        raise RuntimeError(r.stderr[-200:])
    return out


def frame_hashes(video: Path, times: list[float]) -> list[str]:
    out = []
    for t in times:
        r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.3f}", "-i", str(video), "-frames:v", "1",
                            "-f", "image2pipe", "-vcodec", "bmp", "-"], capture_output=True, timeout=60, check=False)
        out.append(hashlib.sha256(r.stdout).hexdigest()[:16])
    return out


def safe_zone_report(hf_check: dict) -> list[str]:
    msgs = []
    def walk(o):
        if isinstance(o, dict):
            code = str(o.get("code") or o.get("rule") or "")
            if "safe" in code:
                msgs.append(str(o.get("message", code))[:160])
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(hf_check)
    return msgs
