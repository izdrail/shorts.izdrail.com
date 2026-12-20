"""Persistent, single-worker LTX inference HTTP service for the private Shorts network."""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import sys
import time
from contextlib import suppress
from pathlib import Path

from aiohttp import ClientError, ClientSession, ClientTimeout, WSMsgType, web
from gpu_telemetry import read_status
from workflow import DEFAULT_PROFILE, PROFILES, build

LOG = logging.getLogger("ltx23")
BASE = Path(__file__).resolve().parent
MODEL = "ltx-2.3-distilled-1.1-q4"
MAX_OUTSTANDING = 4
STATES = {"queued", "running", "succeeded", "cancelled", "failed"}
UID = re.compile(r"[0-9a-f]{32}").fullmatch


def capabilities() -> dict:
    return {"backend": "intel-xpu", "offline": True, "modes": ["text-to-video"],
            "native_audio": True, "audio_disabled_means": "omit audio decoding and output; AV denoising still runs",
            "negative_prompt": False, "profiles": list(PROFILES.values()), "concurrency": 1}


def request_data(obj: object) -> dict:
    if not isinstance(obj, dict) or set(obj) - {"prompt", "profile", "seed", "audio"}:
        raise ValueError("allowed fields: prompt, profile, seed, audio")
    p = obj.get("prompt")
    if not isinstance(p, str) or not 1 <= len(p.strip()) <= 2000 or "\0" in p:
        raise ValueError("provide a nonempty prompt of at most 2000 characters")
    profile = obj.get("profile", DEFAULT_PROFILE)
    if not isinstance(profile, str) or profile not in PROFILES:
        raise ValueError("unsupported profile")
    seed = obj.get("seed")
    if seed is not None and (type(seed) is not int or not 0 <= seed <= 2**32 - 1):
        raise ValueError("seed must be an integer from 0 through 4294967295")
    audio = obj.get("audio", True)
    if type(audio) is not bool:
        raise ValueError("audio must be true or false")
    return {"prompt": p.strip(), "profile": profile, "seed": seed if seed is not None else secrets.randbits(32), "audio": audio}


def check_models(root: Path) -> list[str]:
    manifest = json.loads((BASE / "assets.json").read_text())
    bad = []
    for row in manifest["assets"]:
        if row["profile"] != "first-smoke-candidate":
            continue
        path = row["path"]
        sub = "diffusion_models" if path.startswith("distilled-1.1/") else "vae" if path.startswith("vae/") else "text_encoders"
        f = root / sub / Path(path).name
        if not f.is_file() or f.stat().st_size != row["bytes"]:
            bad.append(f.name)
    return bad


class Store:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY, request TEXT NOT NULL, status TEXT NOT NULL, stage TEXT NOT NULL,
            pct INTEGER, error TEXT, created REAL NOT NULL, started REAL, finished REAL)""")
        self.db.execute("CREATE INDEX IF NOT EXISTS job_next ON jobs(status, created)")
        # Restart never retries a previously running GPU job silently.
        self.db.execute("UPDATE jobs SET status='failed', stage='failed', error='worker restarted', finished=? WHERE status='running'", (time.time(),))
        self.db.commit()

    def get(self, jid: str):
        if not UID(jid):
            return None
        return self.db.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()

    def submit(self, data: dict, key: str = "") -> str:
        prior = self.get(key) if key else None
        if prior is not None:
            if json.loads(prior["request"]) != data:
                raise FileExistsError("idempotency key already names a different generation")
            return key
        n = self.db.execute("SELECT count(*) FROM jobs WHERE status IN ('running','queued')").fetchone()[0]
        if n >= MAX_OUTSTANDING:
            raise OverflowError("generation queue is full")
        jid = key or secrets.token_hex(16)
        self.db.execute("INSERT INTO jobs (id, request, status, stage, created) VALUES (?,?,'queued','queued',?)",
                        (jid, json.dumps(data), time.time()))
        self.db.commit()
        return jid

    def next(self):
        return self.db.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY created LIMIT 1").fetchone()

    def start(self, jid: str):
        self.db.execute("UPDATE jobs SET status='running',stage='starting',started=? WHERE id=? AND status='queued'", (time.time(), jid))
        self.db.commit()

    def progress(self, jid: str, stage: str, pct: int | None = None):
        self.db.execute("UPDATE jobs SET stage=?,pct=? WHERE id=? AND status='running'", (stage, pct, jid))
        self.db.commit()

    def end(self, jid: str, status: str, error: str | None = None):
        assert status in STATES - {"queued", "running"}
        self.db.execute("UPDATE jobs SET status=?,stage=?,pct=?,error=?,finished=? WHERE id=? AND status IN ('queued','running')",
                        (status, status, 100 if status == "succeeded" else None, error, time.time(), jid))
        self.db.commit()


def exposed(row) -> dict:
    data = json.loads(row["request"])
    return {key: row[key] for key in ("id", "status", "stage", "pct", "error", "created", "started", "finished")} | {key: data[key] for key in ("profile", "seed", "audio")}


class Engine:
    """A cold Comfy child per job keeps cancellation and model unload deterministic."""
    def __init__(self, model_root: Path):
        self.model_root = model_root

    async def render(self, work: Path, data: dict, progress):
        work.mkdir(mode=0o700, parents=False, exist_ok=False)
        (work / "user").mkdir()
        # JSON is valid YAML and quotes any configured path safely.
        config = work / "models.yaml"
        config.write_text(json.dumps({"ltx": {"base_path": str(self.model_root), "diffusion_models": "diffusion_models", "text_encoders": "text_encoders", "vae": "vae"}}))
        argv = [sys.executable, "-u", str(BASE / "comfy_entry.py"), "gpu", "--offline", "--disable-assets",
                "--disable-auto-launch", "--listen", "127.0.0.1", "--port", "8188", "--extra-model-paths-config", str(config),
                "--output-directory", str(work), "--temp-directory", str(work / "tmp"), "--user-directory", str(work / "user"),
                "--disable-dynamic-vram", "--disable-smart-memory", "--use-pytorch-cross-attention", "--disable-all-custom-nodes",
                "--whitelist-custom-nodes", "ComfyUI-GGUF-XPU", "--bf16-unet", "--bf16-text-enc", "--bf16-vae", "--disable-metadata"]
        with (work / "engine.log").open("wb") as f:
            proc = await asyncio.create_subprocess_exec(*argv, stdout=f, stderr=f, stdin=asyncio.subprocess.DEVNULL,
                                                        env={**os.environ, 'LTX_GPU_TELEMETRY': str(work / 'gpu-sample.json')})
        try:
            await self._drive(proc, data, progress)
            matches = list(work.glob("clip_*.mp4"))
            if len(matches) != 1 or not 0 < matches[0].stat().st_size <= 50 * 1024 ** 2:
                raise RuntimeError("result file missing or invalid")
            # Probe the exact output from a trusted fixed graph, never a supplied path.
            from video_verify import inspect_clip
            profile = PROFILES[data["profile"]]
            source = matches[0]
            result = work / "result.mp4"
            if profile["native_frames"] != profile["frames"]:
                await self._trim(source, result, profile, data["audio"])
                source.unlink()
            else:
                source.replace(result)
            proof = await asyncio.to_thread(inspect_clip, result, profile["frames"])
            if bool(proof["audio"]) != data["audio"]:
                raise RuntimeError("audio stream does not match requested output")
            (work / "result.json").write_text(json.dumps(proof))
            LOG.info("validated result id=%s bytes=%d", work.name, proof["bytes"])
        finally:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 8)
                except asyncio.TimeoutError:
                    with suppress(ProcessLookupError):
                        proc.kill()
                    await proc.wait()

    @staticmethod
    async def _trim(source, result, profile, audio):
        frames = profile["frames"]
        seconds = str(frames / profile["fps"])
        argv = ["/usr/bin/ffmpeg", "-nostdin", "-v", "error", "-threads", "2", "-f", "mov",
                "-protocol_whitelist", "file,pipe", "-i", str(source), "-map", "0:v:0",
                "-vf", f"trim=end_frame={frames},setpts=PTS-STARTPTS", "-c:v", "libx264", "-preset", "fast",
                "-crf", "17", "-pix_fmt", "yuv420p", "-threads", "2", "-movflags", "+faststart", "-t", seconds]
        argv += (["-map", "0:a:0", "-af", f"atrim=duration={seconds},asetpts=PTS-STARTPTS", "-c:a", "aac", "-b:a", "160k"]
                 if audio else ["-an"])
        proc = await asyncio.create_subprocess_exec(*argv, str(result), stderr=asyncio.subprocess.DEVNULL)
        try:
            if await asyncio.wait_for(proc.wait(), 45) or not 0 < result.stat().st_size <= 50 * 1024 ** 2:
                raise RuntimeError("could not package the exact-length MP4")
        finally:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()

    async def _drive(self, proc, data, progress):
        local = "http://127.0.0.1:8188"
        async with ClientSession(timeout=ClientTimeout(total=8), trust_env=False) as http:
            for _ in range(45):
                if proc.returncode is not None:
                    raise RuntimeError("XPU admission or engine startup failed; inspect local job log")
                try:
                    async with http.get(local + "/system_stats", allow_redirects=False) as response:
                        info = await response.json()
                        if any(d.get("type") == "xpu" for d in info.get("devices", [])):
                            break
                        raise RuntimeError("engine is not using Intel XPU")
                except (ClientError, asyncio.TimeoutError):
                    await asyncio.sleep(2)
            else:
                raise RuntimeError("engine startup timed out")
            client = secrets.token_hex(16)
            async with http.ws_connect(local + "/ws", params={"clientId": client}, max_msg_size=512 * 1024) as ws:
                async with http.post(local + "/prompt", json={"client_id": client, "prompt": build(data["prompt"], data["seed"], data["audio"], data["profile"])}, allow_redirects=False) as response:
                    if response.status != 200:
                        raise RuntimeError("local workflow rejected")
                    jid = (await response.json())["prompt_id"]
                progress("conditioning")
                while True:
                    if proc.returncode is not None:
                        raise RuntimeError("engine exited before completion")
                    try:
                        event = await ws.receive(timeout=3)
                    except asyncio.TimeoutError:
                        event = None
                    if event is not None and event.type == WSMsgType.TEXT:
                        obj = event.json()
                        d = obj.get("data", {})
                        if obj.get("type") == "progress" and d.get("prompt_id") == jid and str(d.get("node")) == "14" and d.get("max"):
                            progress("denoising", min(90, 20 + int(70 * d["value"] / d["max"])))
                        if obj.get("type") == "executing" and d.get("prompt_id") == jid and str(d.get("node")) in {"17", "18", "19", "20"}:
                            progress("decoding", 95)
                    if event is not None and event.type in {WSMsgType.CLOSED, WSMsgType.ERROR}:
                        raise RuntimeError("engine status channel closed before completion")
                    # History, not WebSocket delivery, is the durable completion check.
                    async with http.get(local + "/history/" + jid, allow_redirects=False) as response:
                        status = (await response.json()).get(jid, {}).get("status")
                    if status is not None:
                        if status.get("status_str") != "success":
                            raise RuntimeError("local inference failed; inspect local job log")
                        return


class Worker:
    def __init__(self, store: Store, output: Path, engine):
        self.store, self.output, self.engine = store, output, engine
        self.signal = asyncio.Event()
        self.running = None
        self.stop_requested = set()
        self.stopping = False

    async def loop(self):
        while not self.stopping:
            row = self.store.next()
            if row is None:
                self.signal.clear()
                await self.signal.wait()
                continue
            jid = row["id"]
            self.store.start(jid)
            self.running = (jid, asyncio.create_task(self.engine.render(self.output / jid, json.loads(row["request"]), lambda a, b=None: self.store.progress(jid, a, b))))
            try:
                await asyncio.wait_for(self.running[1], timeout=780)
            except asyncio.CancelledError:
                if jid in self.stop_requested:
                    self.store.end(jid, "cancelled")
                else:
                    self.store.end(jid, "failed", "worker shut down")
            except asyncio.TimeoutError:
                self.store.end(jid, "failed", "generation timed out")
            except Exception as exc:
                LOG.warning("job failed id=%s class=%s", jid, type(exc).__name__)
                self.store.end(jid, "failed", "inference failed; ask the operator to check the local engine log")
            else:
                self.store.end(jid, "succeeded")
            finally:
                self.stop_requested.discard(jid)
                self.running = None

    def cancel(self, row):
        jid, status = row["id"], row["status"]
        if status == "queued":
            self.store.end(jid, "cancelled")
        if status == "running" and self.running and self.running[0] == jid:
            if jid not in self.stop_requested:
                self.stop_requested.add(jid)
                self.store.progress(jid, "cancelling")
                self.running[1].cancel()


def make_app(root: Path, models: Path, token: str, engine=None) -> web.Application:
    if len(token) < 32:
        raise ValueError("LTX_TOKEN must contain at least 32 characters")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    jobs = root / "jobs"
    jobs.mkdir(mode=0o700, exist_ok=True)
    store = Store(root / "jobs.sqlite3")
    worker = Worker(store, jobs, engine or Engine(models))

    @web.middleware
    async def auth(req, handler):
        supplied = req.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(supplied, ("Bearer " + token).encode()):
            raise web.HTTPUnauthorized()
        return await handler(req)

    app = web.Application(middlewares=[auth], client_max_size=8192)

    async def lifespan(_):
        task = asyncio.create_task(worker.loop())
        yield
        worker.stopping = True
        worker.signal.set()
        if worker.running and not worker.running[1].done() and worker.running[0] not in worker.stop_requested:
            worker.running[1].cancel()
        await task
        store.db.close()
    app.cleanup_ctx.append(lifespan)
    routes = web.RouteTableDef()

    @routes.get("/health")
    async def health(_):
        bad = check_models(models)
        return web.json_response({"ready": not bad, "backend": "intel-xpu", "missing_assets": bad}, status=503 if bad else 200)

    @routes.get("/gpu/status")
    async def gpu_status(_):
        return web.json_response(read_status(worker.running[0] if worker.running else None, jobs))

    @routes.get("/capabilities")
    async def caps(_):
        return web.json_response(capabilities())

    @routes.get("/models")
    async def available(_):
        return web.json_response({"models": [{"id": MODEL, "ready": not check_models(models)}]})

    @routes.post("/jobs")
    async def submit(req):
        key = req.headers.get("Idempotency-Key", "")
        if key and not UID(key):
            return web.json_response({"detail": "invalid idempotency key"}, status=422)
        try:
            payload = await req.json()
            if key and isinstance(payload, dict) and payload.get("seed") is None:
                payload = {**payload, "seed": int(key[:8], 16)}
            data = request_data(payload)
        except (TypeError, ValueError) as exc:
            return web.json_response({"detail": str(exc)[:180]}, status=422)
        if check_models(models):
            return web.json_response({"detail": "model assets are not staged"}, status=503)
        try:
            jid = store.submit(data, key)
        except OverflowError as exc:
            return web.json_response({"detail": str(exc)}, status=429)
        except FileExistsError as exc:
            return web.json_response({"detail": str(exc)}, status=409)
        worker.signal.set()
        return web.json_response(exposed(store.get(jid)), status=202)

    def row_for(req):
        row = store.get(req.match_info["id"])
        if row is None:
            raise web.HTTPNotFound()
        return row

    @routes.get("/jobs/{id}")
    async def state(req):
        return web.json_response(exposed(row_for(req)))

    @routes.post("/jobs/{id}/cancel")
    async def cancel(req):
        row = row_for(req)
        worker.cancel(row)
        return web.json_response(exposed(store.get(row["id"])))

    @routes.get("/jobs/{id}/result")
    async def result(req):
        row = row_for(req)
        if row["status"] != "succeeded":
            raise web.HTTPConflict(text="result is not available")
        path = jobs / row["id"] / "result.mp4"
        if not path.is_file() or path.is_symlink():
            raise web.HTTPGone()
        return web.FileResponse(path, headers={"Content-Type": "video/mp4", "Cache-Control": "private, no-store"})

    app.add_routes(routes)
    return app


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    web.run_app(make_app(Path(os.environ.get("LTX_STATE_DIR", "/state")), Path(os.environ.get("LTX_MODELS_DIR", "/models/proto")), os.environ.get("LTX_TOKEN", "")), host="0.0.0.0", port=8094, access_log=None)
