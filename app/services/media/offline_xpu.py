"""Opt-in, local-only Intel B70 image worker transport. No torch in the studio process."""
from __future__ import annotations

import json
import os
import re
import socket
import stat
import struct
import subprocess
import tempfile
import threading
import time
from contextlib import suppress
from collections.abc import Callable
from pathlib import Path

PCI_ADDRESS = re.compile(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]")
PEAK_MIB = {"sd-turbo": 6144, "sdxs-512-0.9": 4096}
HEADROOM_MIB = 3072
MIB = 2**20
_MAX_REQUEST = 64 * 1024
_MAX_REPLY = 2 * MIB


class XpuUnavailable(RuntimeError):
    pass


class XpuCancelled(Exception):
    pass


def render_node(pci: str, *, sysfs: Path = Path("/sys/bus/pci/devices"), dri: Path = Path("/dev/dri")) -> Path:
    """Match the actual device and rdev; renderD129 itself is not a stable identity."""
    if not PCI_ADDRESS.fullmatch(pci):
        raise XpuUnavailable("invalid B70 PCI address")
    device = sysfs / pci
    try:
        if ((device / "vendor").read_text().strip() != "0x8086"
                or (device / "device").read_text().strip() != "0xe223"
                or (device / "driver").resolve(strict=True).name != "xe"):
            raise XpuUnavailable("configured PCI device is not an Intel Arc Pro B70 using xe")
        candidates = []
        exposed = list(dri.glob("renderD*"))
        for entry in (device / "drm").glob("renderD*"):
            if not re.fullmatch(r"renderD[0-9]+", entry.name):
                continue
            path = dri / entry.name
            info = path.stat()
            major, minor = map(int, (entry / "dev").read_text().split(":"))
            if stat.S_ISCHR(info.st_mode) and info.st_rdev == os.makedev(major, minor) and os.access(path, os.R_OK | os.W_OK):
                candidates.append(path)
    except (OSError, ValueError):
        raise XpuUnavailable("B70 render node unavailable or unreadable") from None
    if len(candidates) != 1 or exposed != candidates:
        raise XpuUnavailable("map only the exact B70 render node")
    return candidates[0]


def send_frame(sock: socket.socket, payload: bytes, limit: int) -> None:
    if len(payload) > limit:
        raise XpuUnavailable("worker message exceeds size limit")
    sock.sendall(struct.pack("!I", len(payload)) + payload)


def recv_frame(sock: socket.socket, limit: int, before_recv: Callable[[], None] | None = None) -> bytes:
    def read_exact(size: int) -> bytes:
        data = bytearray()
        while len(data) < size:
            if before_recv is not None:
                before_recv()
            try:
                chunk = sock.recv(size - len(data))
            except TimeoutError:
                if before_recv is not None:
                    continue
                raise
            if not chunk:
                raise EOFError("XPU worker closed its channel")
            data.extend(chunk)
        return bytes(data)

    size, = struct.unpack("!I", read_exact(4))
    if size > limit:
        raise XpuUnavailable("worker message exceeds size limit")
    return read_exact(size)


class OfflineXpuWorker:
    """One bounded worker and model at a time. The child retains the flock even if the parent dies."""

    def __init__(self, python: str, pci: str, models: Path, locks: Path, *,
                 min_free_mib: int = 0, timeout_s: int = 35, idle_s: int = 20):
        self.python, self.pci, self.models, self.locks = python, pci, models, locks
        self.min_free_mib, self.timeout_s, self.idle_s = min_free_mib, timeout_s, idle_s
        self._lock = threading.Lock()
        self._child: subprocess.Popen | None = None
        self._sock: socket.socket | None = None
        self._tmp: tempfile.TemporaryDirectory | None = None
        self._model = ""
        self._timer: threading.Timer | None = None
        self._generation = 0
        self._cooldown_until = 0.0

    def _cancel_timer(self) -> None:
        self._generation += 1
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _dispose(self) -> None:
        self._cancel_timer()
        child, sock, tmp = self._child, self._sock, self._tmp
        self._child = self._sock = self._tmp = None
        self._model = ""
        if sock is not None:
            sock.close()
        if child is not None and child.poll() is None:
            with suppress(ProcessLookupError):
                child.terminate()
            try:
                child.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    child.kill()
                try:
                    child.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    # A driver D-state can survive SIGKILL. The child still holds the lock;
                    # never start another copy or reset the card. Reap it when the kernel returns.
                    def reap() -> None:
                        child.wait()
                        if tmp is not None:
                            tmp.cleanup()
                    threading.Thread(target=reap, daemon=True).start()
                    return
        if tmp is not None:
            tmp.cleanup()

    def close(self) -> None:
        with self._lock:
            self._dispose()

    def invalidate(self) -> None:
        with self._lock:
            self._dispose()
            self._cooldown_until = time.monotonic() + 60

    def _expire(self, generation: int) -> None:
        with self._lock:
            if self._generation == generation:
                self._dispose()

    def _start(self, model: str) -> None:
        try:
            import fcntl
        except ImportError:
            raise XpuUnavailable("XPU worker requires Linux") from None
        python = Path(self.python)
        if not python.is_absolute() or not python.is_file() or not os.access(python, os.X_OK):
            raise XpuUnavailable("XPU interpreter is not installed")
        render_node(self.pci)
        self.locks.mkdir(parents=True, exist_ok=True)
        lockpath = self.locks / f"b70-{self.pci}.lock"
        lockfd = os.open(lockpath, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(lockfd).st_mode):
                raise XpuUnavailable("XPU lock path is not a regular file")
            try:
                fcntl.flock(lockfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise XpuUnavailable("another Shorts XPU image worker owns the card slot") from None
            self._tmp = tempfile.TemporaryDirectory(prefix="shorts-offline-xpu-")
            env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
                   "HOME": self._tmp.name, "TMPDIR": self._tmp.name,
                   "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1",
                   "ONEAPI_DEVICE_SELECTOR": "level_zero:gpu", "ZES_ENABLE_SYSMAN": "1",
                   "SYCL_CACHE_PERSISTENT": "0", "TOKENIZERS_PARALLELISM": "false",
                   "PYTHONUNBUFFERED": "1", "OMP_NUM_THREADS": "2"}
            parent, child = socket.socketpair()
            self._sock = parent
            try:
                entry = Path(__file__).with_name("offline_xpu_worker.py")
                self._child = subprocess.Popen([str(python), str(entry), str(child.fileno()), str(lockfd), self.pci,
                                                str(self.models.resolve()), model, str(self.min_free_mib)],
                                               cwd=self._tmp.name, env=env, pass_fds=(child.fileno(), lockfd),
                                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            finally:
                child.close()
            self._model = model
        finally:
            os.close(lockfd)

    def generate(self, model: str, prompt: str, negative: str, width: int, height: int, seed: int, steps: int,
                 cancel: Callable[[], bool] = lambda: False) -> bytes:
        if cancel():
            raise XpuCancelled
        if model not in PEAK_MIB:
            raise XpuUnavailable("model is not qualified for XPU")
        if not self._lock.acquire(blocking=False):
            raise XpuUnavailable("Shorts XPU image worker is busy")
        try:
            if time.monotonic() < self._cooldown_until:
                raise XpuUnavailable("XPU worker cooling down after a failed attempt")
            self._cancel_timer()
            try:
                if self._child is None or self._model != model or self._child.poll() is not None:
                    self._dispose()
                    self._start(model)
                assert self._sock is not None
                deadline = time.monotonic() + self.timeout_s
                self._sock.settimeout(min(self.timeout_s, 0.25))

                def check() -> None:
                    if cancel():
                        raise XpuCancelled
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise XpuUnavailable("XPU worker exceeded image deadline")
                    self._sock.settimeout(min(remaining, 0.25))

                send_frame(self._sock, json.dumps({"prompt": prompt, "negative": negative, "width": width, "height": height,
                                                    "seed": seed, "steps": steps}).encode(), _MAX_REQUEST)
                reply = recv_frame(self._sock, _MAX_REPLY, check)
                if not reply.startswith(b"\x89PNG\r\n\x1a\n"):
                    if reply in (b"headroom", b"memory", b"device", b"model", b"generation", b"pixels", b"request"):
                        raise XpuUnavailable(f"XPU worker refused image ({reply.decode()})")
                    raise XpuUnavailable("invalid response from XPU worker")
            except XpuCancelled:
                self._dispose()
                raise
            except (OSError, ValueError, EOFError, XpuUnavailable) as exc:
                self._dispose()
                self._cooldown_until = time.monotonic() + 60
                if isinstance(exc, XpuUnavailable):
                    raise
                raise XpuUnavailable(f"XPU worker failed ({type(exc).__name__})") from None
            self._timer = threading.Timer(self.idle_s, self._expire, (self._generation,))
            self._timer.daemon = True
            self._timer.start()
            return reply
        finally:
            self._lock.release()
