"""Explicit opt-in loop scheduler for the real, private LTX worker (not the Ralph fixture).

A persisted clip intent precedes submission. Its id is also the worker idempotency
key. Restart fences new clips; it reconciles any already-admitted job first.
"""
from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.services.media.generated_video import ffmpeg, probe
from app.services.media.ltx_client import JOB_ID, VideoBackendError
from app.services.media.video_workbench import styled

LOG = logging.getLogger(__name__)
THEMES = {
    "adventure": ("A tiny explorer follows a trail of warm lanterns through a forest.", "The trail leads somewhere new."),
    "nature": ("An animal explores a quiet woodland clearing at first light.", "The forest is waking up."),
    "urban": ("A late-night walker crosses an illuminated city street in light rain.", "The city never goes completely quiet."),
    "studio": ("A quiet tabletop scene, with changing sunlight across handmade objects.", "A small moment worth noticing."),
}
VARIATIONS = {
    "camera": ("Slow lateral tracking shot.", "Low camera, gentle push-in.", "A close-up that pulls back to reveal the setting."),
    "lighting": ("Soft early light and long shadows.", "Warm backlight and a cooler foreground.", "Gentle side lighting with soft reflections."),
}
TERMINAL = {"completed", "failed", "stopped", "interrupted"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS video_loop_runs(id TEXT PRIMARY KEY, config TEXT NOT NULL, status TEXT NOT NULL,
    made INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL, due REAL NOT NULL, deadline REAL NOT NULL, note TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS video_loop_clips(id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES video_loop_runs(id),
    number INTEGER NOT NULL, prompt TEXT NOT NULL, state TEXT NOT NULL, created REAL NOT NULL, UNIQUE(run_id, number));
CREATE INDEX IF NOT EXISTS video_loop_state ON video_loop_runs(status,created);
"""


class LoopSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    request_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    theme: Literal["adventure", "nature", "urban", "studio", "custom"]
    variation: Literal["auto", "ai", "camera", "lighting", "seed"] = "auto"
    style: Literal["none", "cinematic", "natural", "animation", "documentary"] = "cinematic"
    max_clips: Literal[0, 3, 5, 10, 20] = 3
    interval: Literal[30, 60, 180, 600] = 30
    prompt: str = Field(default="", max_length=2000)
    profile: str = Field(default="vertical-10s", pattern=r"^(vertical|wide|square)-10s$")
    voice: str = Field(default="", pattern=r"^(|[A-Za-z]{2,3}_[A-Za-z]{2}-[A-Za-z0-9_-]+-(low|medium|high|x_low))$", max_length=100)
    volume: int = Field(default=80, ge=0, le=100, strict=True)
    resolution: Literal["native", "720", "1080"] = "native"
    quality: Literal["high", "balanced", "small"] = "high"
    subtitles: bool = Field(default=False, strict=True)
    track: str = Field(default="", pattern=r"^[a-zA-Z0-9_-]{0,100}$")
    narration: str = Field(default="", max_length=95)


def variation(spec: dict, ordinal: int) -> tuple[str, str]:
    prompt, line = THEMES.get(spec["theme"], (spec["prompt"], ""))
    line = " ".join((spec["narration"] or line).split())
    choice = spec["variation"]
    if choice == "auto":
        options = tuple(v for pair in zip(VARIATIONS["camera"], VARIATIONS["lighting"]) for v in pair)
    else:
        options = VARIATIONS.get(choice, ())
    if options:
        prompt += "\n\n" + options[(ordinal - 1) % len(options)]
    if choice == "ai" and spec.get("ai_shots"):
        prompt = spec["ai_shots"][(ordinal - 1) % len(spec["ai_shots"])]
    return styled(prompt, spec["style"]), line


def voice_length(path: Path) -> float:
    try:
        result = subprocess.run(["ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe", "-f", "wav",
                                 "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                                capture_output=True, text=True, check=True, timeout=10)
        return float(result.stdout.strip())
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        raise ValueError("Could not verify narration duration.") from exc


def package(source: Path, target: Path, spec: dict, line: str, narration: Path | None, music: Path | None, credit: str = ""):
    """Framing and output audio are postprocessing, not higher native model resolution."""
    base = probe(source)
    duration = base["duration_seconds"]
    if narration and not 0 < voice_length(narration) <= duration - .12:
        raise ValueError("The narration is longer than the clip. Use a shorter line.")
    args = ["-f", "mov", "-i", str(source)]
    inputs = 1
    chains, audio = [], []
    if narration:
        args += ["-protocol_whitelist", "file,pipe", "-f", "wav", "-i", str(narration)]
        chains.append(f"[{inputs}:a]adelay=120:all=1,apad,volume={spec['volume']/100}[voice]")
        audio.append("[voice]")
        inputs += 1
    elif base["has_audio"]:
        chains.append(f"[0:a]volume={spec['volume']/100}[original]")
        audio.append("[original]")
    if music:
        args += ["-protocol_whitelist", "file,pipe", "-stream_loop", "-1", "-f", "mp3", "-i", str(music)]
        chains.append(f"[{inputs}:a]volume={.22*spec['volume']/100}[bed]")
        audio.append("[bed]")
        inputs += 1
    if spec["subtitles"]:
        end_ms = int(duration * 1000)
        end = f"00:00:{end_ms // 1000:02},{end_ms % 1000:03}"
        safe = line.replace("<", "‹").replace(">", "›").replace("&", "＆")
        target.with_suffix(".srt").write_text(f"1\n00:00:00,120 --> {end}\n{safe}\n", encoding="utf-8")
        vtt = target.with_suffix(".vtt")
        vtt.write_text(f"WEBVTT\n\n00:00:00.120 --> {end.replace(',', '.')}\n{safe}\n", encoding="utf-8")
        args += ["-protocol_whitelist", "file,pipe", "-f", "srt", "-i", str(target.with_suffix(".srt"))]
    if len(audio) == 2:
        chains.append("".join(audio) + "amix=inputs=2:normalize=0:duration=longest[mix]")
        audio = ["[mix]"]
    if chains:
        args += ["-filter_complex", ";".join(chains)]
    args += ["-map", "0:v:0"]
    if audio:
        args += ["-map", audio[0], "-c:a", "aac", "-b:a", "160k"]
    if spec["subtitles"]:
        args += ["-map", f"{inputs}:s:0", "-c:s", "mov_text", "-metadata:s:s:0", "language=eng"]
    if credit:
        args += ["-metadata", "comment=" + credit]
    if spec["resolution"] != "native":
        size = int(spec["resolution"])
        resize = f"-2:{size}" if base['width'] >= base['height'] else f"{size}:-2"
        args += ["-vf", f"scale={resize}:flags=lanczos,setsar=1"]
    ffmpeg([*args, "-threads", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "fast",
            "-crf", {"high": "17", "balanced": "22", "small": "27"}[spec["quality"]], "-movflags", "+faststart",
            "-t", f"{duration:.3f}", str(target)], "Could not package the loop clip.", 90)
    return probe(target)


class LoopService:
    def __init__(self, ctx, client, *, clock=time.time, prepare=True, prompt_writer=None):
        self.ctx, self.client, self.clock = ctx, client, clock
        self.db = ctx.db
        self.prompt_writer = prompt_writer
        self.root = ctx.settings.root / "ai-video-loops"
        self.mutex = threading.RLock()
        self.admission = threading.Lock()
        self.ready = False
        if prepare:
            with self.db.conn() as conn:
                conn.executescript(SCHEMA)

    @asynccontextmanager
    async def lifespan(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.root / ".worker.lock").open("a+b") as lease:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                LOG.warning("Ralph Loop scheduler already owns this data directory")
                yield
                return
            with self.db.conn() as conn:
                conn.execute("UPDATE video_loop_runs SET status='stopping',note='Interrupted by Studio restart' WHERE status='active'")
            quit_now = asyncio.Event()
            self.ready = True

            async def run():
                while not quit_now.is_set():
                    try:
                        await asyncio.to_thread(self.tick)
                    except Exception:
                        LOG.exception("Ralph loop scheduler tick failed")
                    try:
                        await asyncio.wait_for(quit_now.wait(), 3)
                    except asyncio.TimeoutError:
                        pass

            task = asyncio.create_task(run())
            try:
                yield
            finally:
                self.ready = False
                quit_now.set()
                await task

    def options(self):
        s = self.ctx.settings
        tts = self.ctx.pipeline.tts
        piper = tts.engines.get("piper")
        # Piper can download missing voices. Expose only pre-staged female voices with model and config.
        voices = []
        if piper and piper.available():
            catalog = {s.piper_voice} | {v for v in tts.voices("piper") if re.search(r"-(alba|jenny|lessac|amy|kathleen|cori|kristin|ljspeech)-", v)}
            voices = [v for v in sorted(catalog) if (s.cache_dir / "voices" / (v + ".onnx")).is_file()
                      and (s.cache_dir / "voices" / (v + ".onnx.json")).is_file()]
        tracks = sorted(({'id': t['id'], 'title': t.get('title') or 'Saved track'} for t in self.ctx.pipeline.music.list()
                         if t.get('id') and (self.ctx.pipeline.music.dir / Path(t.get('path', '')).name).is_file()), key=lambda t: t['title'])
        return {"voices": voices, "tracks": tracks}

    def start(self, request: LoopSpec, preview: bool):
        if not self.ready:
            raise VideoBackendError(503, "Ralph Loop is not active on this Studio instance.")
        data = request.model_dump(exclude={"request_id"}) | {"preview": preview}
        # Replays do not invoke the local writing model again.
        with self.db.conn() as conn:
            prior = conn.execute("SELECT * FROM video_loop_runs WHERE id=?", (request.request_id,)).fetchone()
            if prior:
                return self._replay(prior, data)
            if conn.execute("SELECT 1 FROM video_loop_runs WHERE status IN ('active','stopping')").fetchone():
                raise VideoBackendError(409, "Wait for the current loop or its stop to finish before starting another.")
        if request.theme == "custom" and not request.prompt:
            raise VideoBackendError(422, "Write a prompt before choosing the custom theme.")
        try:
            effective_prompt, line = variation(data, 1)
            if not effective_prompt or "\0" in effective_prompt or "\0" in line:
                raise ValueError("Invalid loop text.")
        except ValueError as exc:
            raise VideoBackendError(422, str(exc)) from exc
        if (request.subtitles or request.voice) and not line:
            raise VideoBackendError(422, "Set a narration or subtitle line for a custom theme.")
        options = self.options()
        if request.voice and request.voice not in options['voices']:
            raise VideoBackendError(422, "Choose a locally installed narration voice.")
        if request.track and not any(t['id'] == request.track for t in options['tracks']):
            raise VideoBackendError(422, "Choose a saved music track.")
        profiles = {p['id'] for p in self.client.capabilities().get('profiles', [])}
        if request.profile not in profiles:
            raise VideoBackendError(422, "The selected aspect is not enabled on the video worker.")
        if request.variation == 'ai':
            if not self.prompt_writer or not self.prompt_writer.enabled:
                raise VideoBackendError(503, "AI variations need a configured private Ollama model.")
            directions = ("open with a wider angle", "show the action closer with different lighting", "show a new angle and a natural change in motion")
            try:
                data["ai_shots"] = [self.prompt_writer(effective_prompt, f"Write a distinct shot in this series; {d}.") for d in directions[:1 if preview else 3]]
                for index in range(1, len(data["ai_shots"]) + 1):
                    variation(data, index)
            except ValueError as exc:
                raise VideoBackendError(503, str(exc)) from exc
        now = self.clock()
        with self.db.conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            prior = conn.execute("SELECT * FROM video_loop_runs WHERE id=?", (request.request_id,)).fetchone()
            if prior:
                return self._replay(prior, data)
            if conn.execute("SELECT 1 FROM video_loop_runs WHERE status IN ('active','stopping')").fetchone():
                raise VideoBackendError(409, "Wait for the current loop or its stop to finish before starting another.")
            conn.execute("INSERT INTO video_loop_runs(id,config,status,created,due,deadline) VALUES(?,?,'active',?,?,?)",
                         (request.request_id, json.dumps(data), now, now, now + 86400))
            return self._public(conn.execute("SELECT * FROM video_loop_runs WHERE id=?", (request.request_id,)).fetchone())

    def _replay(self, row, data):
        prior = json.loads(row['config'])
        if {k: v for k, v in prior.items() if k != 'ai_shots'} != {k: v for k, v in data.items() if k != 'ai_shots'}:
            raise VideoBackendError(409, "This loop request ID already belongs to different settings.")
        return self._public(row)

    def current(self):
        with self.db.conn() as conn:
            row = conn.execute("SELECT * FROM video_loop_runs ORDER BY created DESC,rowid DESC LIMIT 1").fetchone()
        return self._public(row) if row else None

    @staticmethod
    def _public(row):
        data = json.loads(row['config'])
        return {k: row[k] for k in ('id', 'status', 'made', 'due', 'note', 'deadline')} | {"preview": data['preview'], "limit": 1 if data['preview'] else data['max_clips']}

    def stop(self, rid):
        if not self.ready:
            raise VideoBackendError(503, "The loop scheduler is disabled; no new loop clips will be admitted.")
        with self.admission, self.db.conn() as conn:
            conn.execute("UPDATE video_loop_runs SET status='stopping' WHERE id=? AND status='active'", (rid,))
            row = conn.execute("SELECT * FROM video_loop_runs WHERE id=?", (rid,)).fetchone()
        if not row:
            raise VideoBackendError(404, "Unknown loop.")
        return self._public(row)

    def result(self, jid: str, ext="mp4"):
        if not JOB_ID(jid) or ext not in {"mp4", "vtt"} or not self.entry(jid, "succeeded"):
            return None
        path = self.root / jid / f"clip.{ext}"
        return path if path.is_file() else None

    def entry(self, jid, state=None):
        with self.db.conn() as conn:
            return conn.execute("SELECT * FROM video_loop_clips WHERE id=? AND (? IS NULL OR state=?)", (jid, state, state)).fetchone()

    def annotate(self, jobs):
        if not jobs:
            return jobs
        with self.db.conn() as c:
            rows = {r['id']: r for r in c.execute(f"SELECT x.*,r.config FROM video_loop_clips x JOIN video_loop_runs r ON r.id=x.run_id WHERE x.id IN ({','.join('?' for _ in jobs)})",
                                                 [j['id'] for j in jobs])}
        out = []
        for j in jobs:
            if x := rows.get(j['id']):
                data = json.loads(x['config'])
                name = {"adventure": "Adventure Series", "nature": "Nature Stories", "urban": "City After Dark", "studio": "Everyday Studio"}.get(data['theme'], "Custom Loop")
                j = j | {"title": f"{name} · {'Preview' if data['preview'] else '#' + str(x['number'])}", "loop": True, "loop_id": x["run_id"],
                         "captions": x['state'] == 'succeeded' and bool(data['subtitles'])}
                if x['state'] != 'succeeded' and j['status'] == 'succeeded':
                    stage = "failed" if x['state'] == 'failed' else "cancelled" if x['state'] == 'cancelled' else "packaging"
                    j |= {"status": "running" if stage == 'packaging' else stage, "stage": stage, "pct": None, "eta_seconds": None}
            out.append(j)
        return out

    def _finish(self, row, clip, phase, note=""):
        with self.db.conn() as c:
            if clip:
                c.execute("UPDATE video_loop_clips SET state=? WHERE id=? AND state NOT IN ('succeeded','failed','cancelled')", (phase, clip['id']))
            c.execute("UPDATE video_loop_runs SET status=?,note=? WHERE id=? AND status IN ('active','stopping')",
                      ('failed' if phase == 'failed' else 'interrupted' if row['note'] else 'stopped', note or row['note'], row['id']))

    def _package(self, clip, spec, line):
        folder = self.root / clip['id']
        ready = folder / "clip.mp4"
        if ready.is_file() and (not spec['subtitles'] or ready.with_suffix('.vtt').is_file()):
            probe(ready)
            return
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=folder) as temp:
            src = Path(temp) / 'raw.mp4'
            target = Path(temp) / 'clip.mp4'
            self.client.fetch(clip['id'], src)
            narrator = None
            if spec['voice']:
                if spec['voice'] not in self.options()['voices']:
                    raise ValueError("The selected narration voice is no longer installed.")
                # Direct use with a pre-staged model avoids collisions with live narration cache writes.
                from app.services.voice.tts import PiperEngine
                narrator = Path(temp) / 'voice.wav'
                piper = PiperEngine(self.ctx.settings.cache_dir / 'voices')
                piper.synth(line, spec['voice'], 'en', 1.0, narrator)
            music = None
            credit = ""
            if spec['track']:
                lib = self.ctx.pipeline.music
                track = next((t for t in lib.list() if t.get('id') == spec['track']), None)
                if track:
                    music = lib.dir / Path(track.get('path', '')).name
                if not music or not music.is_file():
                    raise ValueError("The selected music track is no longer available.")
                credit = str(track.get('attribution') or '')[:500].replace('\0', '')
            package(src, target, spec, line, narrator, music, credit)
            if spec['subtitles']:
                target.with_suffix('.vtt').replace(ready.with_suffix('.vtt'))
            target.replace(ready)

    def tick(self):
        with self.mutex:
            self._tick()

    def _tick(self):
        now = self.clock()
        with self.db.conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT * FROM video_loop_runs WHERE status IN ('active','stopping') ORDER BY created LIMIT 1").fetchone()
            if not row:
                return
            spec = json.loads(row['config'])
            clip = c.execute("SELECT * FROM video_loop_clips WHERE run_id=? AND state IN ('intent','submitted')", (row['id'],)).fetchone()
            if row['status'] == 'active' and now >= row['deadline']:
                c.execute("UPDATE video_loop_runs SET status='stopping',note='Reached the 24-hour safety limit' WHERE id=?", (row['id'],))
                return
            if row['status'] == 'active' and not clip and now >= row['due']:
                # Refuse new work before the retained output can exhaust Studio's disk.
                if self.root.is_dir() and shutil.disk_usage(self.root).free < 512 * 1024**2:
                    c.execute("UPDATE video_loop_runs SET status='failed',note='Not enough free storage to start another clip' WHERE id=?", (row['id'],))
                    return
                ordinal = row['made'] + 1
                try:
                    prompt, _ = variation(spec, ordinal)
                except ValueError:
                    c.execute("UPDATE video_loop_runs SET status='failed',note='Prompt too long for the next variation' WHERE id=?", (row['id'],))
                    return
                jid = secrets.token_hex(16)
                c.execute("INSERT INTO video_loop_clips VALUES(?,?,?,?,'intent',?)", (jid, row['id'], ordinal, prompt, now))
                clip = c.execute("SELECT * FROM video_loop_clips WHERE id=?", (jid,)).fetchone()
        try:
            if row['status'] == 'stopping':
                if clip:
                    try:
                        result = self.client.status(clip['id'])
                        if result['status'] in {'queued','running'}:
                            self.client.cancel(clip['id'])
                            return
                    except VideoBackendError as exc:
                        if exc.code != 404:
                            return
                self._finish(row, clip, 'cancelled')
                return
            if not clip:
                return
            if clip['state'] == 'intent':
                # Serialise short admission with Stop. Re-read state so a prior stop never submits a new clip.
                with self.admission:
                    with self.db.conn() as c:
                        state = c.execute("SELECT status FROM video_loop_runs WHERE id=?", (row['id'],)).fetchone()[0]
                    if state != 'active':
                        return
                    submitted = self.client.start({"prompt": clip['prompt'], "profile": spec['profile'], "audio": not spec['voice'], "seed": None}, clip['id'])
                    if submitted.get('id') != clip['id']:
                        raise ValueError("The worker did not bind the clip to the recorded request.")
                    with self.db.conn() as c:
                        c.execute("UPDATE video_loop_clips SET state='submitted' WHERE id=?", (clip['id'],))
                return
            result = self.client.status(clip['id'])
            if result['status'] in {'failed', 'cancelled'}:
                self._finish(row, clip, 'failed' if result['status'] == 'failed' else 'cancelled', "A clip did not finish. The loop won't queue more.")
                return
            if result['status'] != 'succeeded':
                return
            _, line = variation(spec, clip['number'])
            self._package(clip, spec, line)
            count, max_clips = clip['number'], 1 if spec['preview'] else spec['max_clips']
            with self.db.conn() as c:
                # A concurrent Stop wins; the packaged file is retained and can still be played.
                c.execute("UPDATE video_loop_clips SET state='succeeded' WHERE id=?", (clip['id'],))
                c.execute("UPDATE video_loop_runs SET made=?,due=?,status=CASE WHEN status='active' THEN ? ELSE status END WHERE id=?",
                          (count, self.clock() + spec['interval'], 'completed' if max_clips and count >= max_clips else 'active', row['id']))
        except VideoBackendError as exc:
            if exc.code in {429, 502, 503}:
                return
            self._finish(row, clip, 'failed', str(exc))
        except (ValueError, OSError, RuntimeError) as exc:
            LOG.warning("Loop clip failed class=%s", type(exc).__name__)
            self._finish(row, clip, 'failed', str(exc) if isinstance(exc, ValueError) else "Could not finish the loop clip.")
