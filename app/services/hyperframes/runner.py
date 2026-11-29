"""Runs the pinned HyperFrames CLI with argument lists and timeouts (never a shell)."""
from __future__ import annotations
import json
import shlex
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from app.services.jsonio import write_text_atomic


class HyperframesError(RuntimeError):
    pass


@dataclass
class CheckResult:
    ok: bool
    errors: list
    warnings: list
    raw: dict

    @property
    def summary(self) -> str:
        return f"{len(self.errors)} error(s), {len(self.warnings)} warning(s)"


def _kill_group(proc: subprocess.Popen) -> None:
    """Kill the CLI and everything it spawned (it runs in its own session), then reap it."""
    import os
    import signal
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        proc.kill()
    try:
        proc.communicate(timeout=10)
    except Exception:  # noqa: BLE001
        pass


class HyperframesRunner:
    def __init__(self, cmd: str):
        self.base = shlex.split(cmd)

    def _run(self, args: list[str], cwd: Path, timeout: int) -> subprocess.CompletedProcess:
        # stdin is a held-open pipe: the CLI treats a closed stdin as "parent exited" and cancels the render.
        proc = subprocess.Popen([*self.base, *args], cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True)
        from app.jobs.manager import JobCancelled, cancel_requested
        deadline = time.monotonic() + timeout
        while True:
            try:
                out, err = proc.communicate(timeout=1)
                break
            except subprocess.TimeoutExpired as exc:
                stop = cancel_requested()
                if stop or time.monotonic() > deadline:
                    _kill_group(proc)
                    if stop:
                        raise JobCancelled() from exc
                    raise HyperframesError(f"hyperframes {' '.join(args[:1])} timed out after {timeout}s") from exc
        return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)

    def check(self, hf: Path, timeout: int = 600) -> CheckResult:
        r = self._run(["check", "--json"], hf, timeout)
        raw: dict = {}
        out = r.stdout.strip()
        try:
            raw = json.loads(out[out.find("{"):]) if "{" in out else {}
        except json.JSONDecodeError:
            raw = {"unparsed": out[-2000:]}
        errs = _collect(raw, "error")
        warns = _collect(raw, "warning")
        if r.returncode != 0 and not errs:
            # the CLI failed before it produced per-file findings (e.g. unsupported Node): keep its own words, never an empty list
            top = raw.get("error") or raw.get("message") or raw.get("code") or raw.get("unparsed") or ""
            detail = (r.stderr or "").strip()[-600:]
            errs = [f"hyperframes check exited {r.returncode}: " + " | ".join(str(x) for x in (top, detail) if x) .strip() or
                    f"hyperframes check exited {r.returncode} with no output"]
            raw = {**raw, "stderr_tail": detail, "exit_code": r.returncode}
        ok = r.returncode == 0 and not errs
        write_text_atomic(hf / "check-report.json", json.dumps(raw, indent=2)[:200000])
        return CheckResult(ok, errs, warns, raw)

    def snapshot(self, hf: Path, times: list[float], out_dir: Path, timeout: int = 600) -> list[Path]:
        out_dir.mkdir(parents=True, exist_ok=True)
        at = ",".join(f"{t:.2f}" for t in times)
        r = self._run(["snapshot", "--at", at, "--no-end", "--output", str(out_dir)], hf, timeout)
        if r.returncode != 0:
            raise HyperframesError(f"snapshot failed: {(r.stderr or r.stdout)[-400:]}")
        return sorted(out_dir.glob("*.png"))

    def render(self, hf: Path, out: Path, quality: str = "standard", fps: int = 30, timeout: int = 1800) -> Path:
        out.parent.mkdir(parents=True, exist_ok=True)
        r = self._run(["render", "--output", str(out), "--fps", str(fps), "--quality", quality], hf, timeout)
        if r.returncode != 0 or not out.exists():
            raise HyperframesError(f"render failed: {(r.stderr or r.stdout)[-600:]}")
        return out


def normalize_loudness(mp4: Path, target_lufs: float = -18.7, tp: float = -1.5) -> Path:
    """Audio-only loudness pass (video stream copied bit-exact) so output matches the reference loudness."""
    tmp = mp4.with_suffix(".norm.mp4")
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(mp4), "-map", "0:v", "-map", "0:a", "-c:v", "copy",
                        "-af", f"loudnorm=I={target_lufs}:TP={tp}:LRA=11", "-ar", "44100", "-c:a", "aac", "-b:a", "192k",
                        str(tmp)], capture_output=True, text=True, timeout=300)
    if r.returncode != 0 or not tmp.exists():
        raise HyperframesError(f"loudness pass failed: {r.stderr[-300:]}")
    tmp.replace(mp4)
    return mp4


def _collect(raw: dict, level: str) -> list:
    """Collect findings of a severity from the check JSON, tolerant of shape differences."""
    found: list = []

    def walk(o):
        if isinstance(o, dict):
            sev = str(o.get("severity") or o.get("level") or "").lower()
            if sev == level and (o.get("code") or o.get("message") or o.get("rule")):
                found.append(o)
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(raw)
    return found
