"""CLI: diagnostics and direct generation."""
from __future__ import annotations
import argparse
from pathlib import Path
import json
import shutil
import subprocess
import sys

from app.config import get_settings
from app.context import build_app
from app.schemas.models import GenerationRequest, VisualSource


def doctor(strict: bool = False) -> int:
    s = get_settings()
    rows = []

    def ver(cmd):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            return (r.stdout or r.stderr).strip().splitlines()[0]
        except Exception as exc:  # noqa: BLE001
            return f"ERROR {exc}"
    rows.append(("python", sys.version.split()[0], sys.version_info >= (3, 11)))
    node = ver(["node", "-v"])
    rows.append(("node", node, node.startswith("v") and int(node[1:].split(".")[0]) >= 22))
    rows.append(("ffmpeg", ver(["ffmpeg", "-version"])[:40], bool(shutil.which("ffmpeg"))))
    rows.append(("ffprobe", bool(shutil.which("ffprobe")), bool(shutil.which("ffprobe"))))
    hf = ver(s.hyperframes_cmd.split() + ["--version"])
    rows.append(("hyperframes", hf, s.hyperframes_version in hf))
    chrome = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chrome-headless-shell")
    rows.append(("chrome", chrome or "not found (HyperFrames downloads one on first use)", True))
    try:
        import piper  # noqa: F401
        rows.append(("tts:piper", "installed", True))
    except ImportError:
        rows.append(("tts:piper", "missing", False))
    from app.services.gpu import gpu_report
    for g in gpu_report():  # local-GPU defaults: images (diffusers) and voices (Coqui XTTS)
        rows.append((g["name"], g["detail"] + ("" if g["ok"] else f"  -> {g['fix']}"), True if g["ok"] else ("FAIL" if strict else "warn")))
    rows.append(("image backend", f"{s.image_backend} (local GPU first; IMAGE_API_URL {'set' if s.image_api_url else 'unset, optional'})", True))
    from app.services.media.imagegen import offline_models_status
    om = offline_models_status(s)
    rows.append(("offline images", ", ".join(f"{m['id']}:{'ok' if m['installed'] else 'not installed'}" for m in om)
                 or "offline-images package missing", True if any(m["installed"] for m in om) else "warn"))
    rows.append(("tts engine", f"{s.tts_engine} (cloned voice, else Coqui XTTS speaker, else piper)", True))
    rows.append(("ollama url", s.ollama_api_url, bool(s.ollama_api_url)))
    rows.append(("pexels key", "set" if s.pexels_api_key else "unset (optional)", True))
    rows.append(("pixabay key", "set" if s.pixabay_api_key else "unset (optional)", True))
    ok = True
    for name, val, good in rows:
        tag = "warn" if good == "warn" else ("ok" if good is True else "FAIL")
        print(f"[{tag}] {name}: {val}")
        ok &= good in (True, "warn")
    return 0 if ok else 1


def generate(req: GenerationRequest, title: str = "", render: bool = True) -> int:
    app = build_app()
    pid = app.pipeline.create(req, title)
    kind = "full" if render else "prepare"
    jid = app.jobs.submit(pid, kind, {"project_id": pid})
    print(f"project {pid} job {jid}")
    job = app.jobs.wait(jid, timeout=3600)
    print(job["log"])
    if job["status"] != "done":
        print("FAILED:", job["error"])
        return 1
    print("output:", app.db.get_project(pid)["output"])
    return 0


def previews(style_id: str = "", render: bool = False) -> int:
    """Build the canonical sample short for each registered style and snapshot (or render)
    preview assets into styles/previews/<id>.jpg (and .mp4 with --render).
    Runs HyperFrames for real, so run it where node/npx is installed (the render host)."""
    import math
    import struct
    import tempfile
    import wave
    from PIL import Image
    from app.services.hyperframes.builder import HyperframesBuilder
    from app.services.hyperframes.runner import HyperframesRunner, normalize_loudness
    from app.services.pipeline import load_style
    from app.services.styles import canonical_sample, get_entry, load_registry

    s = get_settings()
    entries = [get_entry(s.root, style_id)] if style_id else load_registry(s.root)
    if not entries:
        print("no styles registered")
        return 1
    out_dir = Path(__file__).resolve().parents[1] / "styles" / "previews"
    out_dir.mkdir(parents=True, exist_ok=True)
    runner = HyperframesRunner(s.hyperframes_cmd)
    rc = 0
    for e in entries:
        try:
            style = load_style(s, e.id)
            script, plan = canonical_sample(e.id)
            with tempfile.TemporaryDirectory(prefix=f"preview-{e.id}-") as tmp:
                tmp = Path(tmp)
                media = tmp / "sample.jpg"
                Image.new("RGB", (1080, 1350), style.palette.get("panel", "#333333")).save(media, "JPEG")
                for sc in plan.scenes:
                    if sc.media:
                        sc.media.path = str(media)
                voice = tmp / "voice.wav"
                with wave.open(str(voice), "wb") as w:
                    w.setnchannels(1)
                    w.setsampwidth(2)
                    w.setframerate(22050)
                    frames = b"".join(
                        struct.pack("<h", int(12000 * math.sin(2 * math.pi * 220 * t / 22050)))
                        for t in range(int(22050 * plan.duration)))
                    w.writeframes(frames)
                b = HyperframesBuilder(style, hf_version=s.hyperframes_version,
                                       default_transition=s.default_transition, style_id=e.id)
                hf = b.build(tmp / "project", plan, script, voice_wav=voice, cache_dir=tmp / "cache",
                             music=False, sfx=False, captions=True, series="Style Preview")
                pngs = runner.snapshot(hf, [plan.duration * 0.35], tmp / "shots")
                Image.open(pngs[0]).convert("RGB").save(out_dir / f"{e.id}.jpg", "JPEG", quality=85)
                if render:
                    mp4 = runner.render(hf, tmp / "sample.mp4", quality="standard")
                    normalize_loudness(mp4)
                    shutil.copy2(mp4, out_dir / f"{e.id}.mp4")
            print(f"[ok] {e.id}: {out_dir / (e.id + '.jpg')}")
        except Exception as exc:  # noqa: BLE001 - report every style, fail at the end
            print(f"[FAIL] {e.id}: {exc}")
            rc = 1
    return rc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser("shorts-studio")
    sub = ap.add_subparsers(dest="cmd", required=True)
    dd = sub.add_parser("doctor")
    dd.add_argument("--strict", action="store_true", help="fail when the local GPU stack (torch, CUDA, Coqui TTS, diffusers) is incomplete")
    d = sub.add_parser("demo")
    d.add_argument("--offline", action="store_true", help="no network visuals (placeholder art)")
    d.add_argument("--captions", action="store_true")
    d.add_argument("--series", default="Weekly Brief")
    g = sub.add_parser("generate")
    g.add_argument("--topic", default="")
    g.add_argument("--script-file")
    g.add_argument("--no-auto-hook", action="store_true", help="narrate the supplied script without a catalog intro")
    g.add_argument("--duration", type=float, default=30)
    g.add_argument("--voice", default="en_GB-alba-medium")
    g.add_argument("--engine", default="auto", help="auto|xtts|coqui|piper|gtts|videos_repo")
    g.add_argument("--series", default="Weekly Brief")
    g.add_argument("--captions", action="store_true")
    g.add_argument("--no-render", action="store_true")
    sub.add_parser("cleanup")
    sub.add_parser("fetch-offline-images", help="install the offline-images models (SDXS, sd-turbo) once; the only step that uses the network")
    sub.add_parser("fetch-image-model", help="download the cartoon image model + LCM-LoRA once (checks free disk first)")
    bp = sub.add_parser("bench-images", help="time local image generation (seconds per image) with the configured cartoon model")
    bp.add_argument("-n", type=int, default=3)
    sub.add_parser("hash-password", help="print an ADMIN_PASSWORD_HASH for the login gate")
    pv = sub.add_parser("previews", help="snapshot (or render) the canonical sample short per registered style into styles/previews/")
    pv.add_argument("--style", default="", help="one style id (default: every registered style)")
    pv.add_argument("--render", action="store_true", help="also render a sample MP4 per style (slower)")
    sv = sub.add_parser("serve")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8000)
    a = ap.parse_args(argv)
    if a.cmd == "doctor":
        return doctor(a.strict)
    if a.cmd == "demo":
        req = GenerationRequest(topic="the Moon (demo)", offline=True if a.offline else False, series_title=a.series,
                                captions=a.captions, visual_source=VisualSource.auto, script_text="")
        return generate(req, "moon-demo")
    if a.cmd == "generate":
        text = open(a.script_file, encoding="utf-8").read() if a.script_file else ""
        req = GenerationRequest(topic=a.topic, script_text=text, duration_s=a.duration, voice=a.voice,
                                tts_engine=a.engine, series_title=a.series, captions=a.captions, auto_hook=not a.no_auto_hook)
        return generate(req, a.topic, render=not a.no_render)
    if a.cmd == "fetch-offline-images":
        import os, subprocess
        from app.config import get_settings
        from app.services.media.imagegen import OFFLINE_MODELS, offline_home
        st = get_settings()
        env = dict(os.environ, OFFIMG_HOME=str(offline_home(st)))
        py = st.image_offline_python or sys.executable
        rc = 0
        for m in OFFLINE_MODELS:
            rc |= subprocess.call([py, "-m", "offline_images.cli", "models", "install", m], env=env)
        return 1 if rc else 0
    if a.cmd == "fetch-image-model":
        from app.config import get_settings
        from app.services.media.imagegen import fetch_cartoon_model, ImageGenError
        try:
            print(fetch_cartoon_model(get_settings()))
        except (ImageGenError, ImportError) as exc:
            print("FAILED:", exc, file=sys.stderr)
            return 1
        return 0
    if a.cmd == "bench-images":
        import time
        from app.config import get_settings
        from app.services.media.imagegen import CartoonBackend, LocalBackend, build_prompt
        st = get_settings()
        cands = [("cartoon: " + st.image_cartoon_model + "+LCM", CartoonBackend(st.image_cartoon_model, st.image_cartoon_lora, st.image_cartoon_steps)),
                 ("sd-turbo steps=%d" % st.image_steps, LocalBackend(st.image_model, st.image_steps))]
        for label, b in cands:
            if not b.available():
                print(label, ": not available (missing deps or files not downloaded)")
                continue
            p = build_prompt("a newsroom desk with a glowing city skyline behind", "cartoon")
            t0 = time.time(); b.generate(p, 512, 512, 1); load = time.time() - t0   # first call includes loading the model
            ts = []
            for i in range(a.n):
                t1 = time.time(); b.generate(p, 512, 512, 2 + i); ts.append(time.time() - t1)
            print(f"{label}: first call (incl. load) {load:.1f}s; per image {sum(ts)/len(ts):.1f}s (runs: {[round(t,1) for t in ts]})")
        return 0
    if a.cmd == "previews":
        return previews(a.style, a.render)
    if a.cmd == "hash-password":
        import getpass
        from app.auth import hash_password
        pw = getpass.getpass("New admin password: ")
        if len(pw) < 12 or pw != getpass.getpass("Repeat: "):
            print("Passwords differ or are shorter than 12 characters.", file=sys.stderr)
            return 1
        print(hash_password(pw))
        return 0
    if a.cmd == "cleanup":
        from app.config import get_settings
        from app.services.cleanup import cleanup_temp
        st = get_settings()
        gone = cleanup_temp(st.projects_dir, st.temp_retention_days)
        print(f"removed {len(gone)} stale temp dirs")
        return 0
    if a.cmd == "serve":
        import uvicorn
        uvicorn.run("app.main:create_app", factory=True, host=a.host, port=a.port)
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
