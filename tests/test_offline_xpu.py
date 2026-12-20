"""Hardware-free safety and integration tests for the opt-in worker."""
import io
import json
import os
import socket
import stat
import struct
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from app.jobs.manager import JobCancelled
from app.services.media import imagegen, offline_xpu as x
from app.services.media.offline_xpu_worker import Reject, memory_guard, validated_request


def _png():
    buf = io.BytesIO()
    Image.new("RGB", (512, 512), (50, 60, 70)).save(buf, format="PNG")
    return buf.getvalue()


def _backend(settings, tmp_path, **changes):
    cpu = []
    file = tmp_path / "cpu.png"
    file.write_bytes(b"CPU")

    def runner(cmd, env):
        cpu.append((cmd, env))
        return json.dumps({"path": str(file)})

    s = settings.model_copy(update=changes)
    return imagegen.OfflineImagesBackend(s, "sd-turbo", steps=3, runner=runner), cpu


def test_default_never_creates_a_worker(settings, tmp_path, monkeypatch):
    monkeypatch.setattr(imagegen, "OfflineXpuWorker", lambda *a, **k: pytest.fail("unexpected XPU allocation"))
    backend, cpu = _backend(settings, tmp_path)
    assert backend.generate("coast", 512, 512, 7) == b"CPU"
    cmd, env = cpu[0]
    assert cmd[cmd.index("--mode") + 1] == "cpu" and env["OFFIMG_OFFLINE"] == "1"


def test_xpu_reuses_same_inputs_and_does_not_start_cpu(settings, tmp_path, monkeypatch):
    backend, cpu = _backend(settings, tmp_path, image_offline_device="xpu", image_negative="  noisy ")
    sent = []
    monkeypatch.setattr(backend._xpu, "generate", lambda *a, **k: sent.append(a) or _png())
    assert backend.generate("coast", 1024, 650, 123) == _png()
    assert sent == [("sd-turbo", "coast", "noisy", 512, 512, 123, 3)]
    assert not cpu


def test_xpu_failure_falls_back_once_and_does_not_change_seed_or_model(settings, tmp_path, monkeypatch, caplog):
    backend, cpu = _backend(settings, tmp_path, image_offline_device="xpu", image_negative="noisy")

    def unavailable(*a, **k):
        raise x.XpuUnavailable("XPU worker refused image (headroom)")

    monkeypatch.setattr(backend._xpu, "generate", unavailable)
    with caplog.at_level("INFO"):
        assert backend.generate("coast", 512, 512, 123) == b"CPU"
    assert len(cpu) == 1
    cmd, _ = cpu[0]
    assert cmd[4:] == ["coast", "-m", "sd-turbo", "--seed", "123", "--size", "512x512", "--mode", "cpu", "--steps", "3", "-n", "noisy"]
    assert "device=cpu" in caplog.text and "headroom" in caplog.text


def test_sdxs_requires_separate_opt_in_and_keeps_fixed_steps(settings, tmp_path, monkeypatch):
    backend, cpu = _backend(settings, tmp_path, image_offline_device="xpu")
    backend.model = "sdxs-512-0.9"
    monkeypatch.setattr(backend._xpu, "generate", lambda *a, **k: pytest.fail("unexpected SDXS XPU"))
    assert backend.generate("coast", 512, 512, 2) == b"CPU"
    assert cpu[0][0][-4:-2] == ["--steps", "1"]
    backend.s.image_offline_xpu_allow_sdxs = True
    sent = []
    monkeypatch.setattr(backend._xpu, "generate", lambda *a, **k: sent.append(a) or _png())
    assert backend.generate("coast", 512, 512, 2) == _png()
    assert sent[0][0] == "sdxs-512-0.9" and sent[0][-1] == 1


def test_corrupt_child_image_falls_back_and_cools_down(settings, tmp_path, monkeypatch):
    backend, cpu = _backend(settings, tmp_path, image_offline_device="xpu")
    monkeypatch.setattr(backend._xpu, "generate", lambda *a, **k: b"not an image")
    invalidations = []
    monkeypatch.setattr(backend._xpu, "invalidate", lambda: invalidations.append(True))
    assert backend.generate("coast", 512, 512, 2) == b"CPU"
    assert len(cpu) == 1 and invalidations == [True]


def test_job_cancel_does_not_fall_back_to_cpu(settings, tmp_path, monkeypatch):
    backend, cpu = _backend(settings, tmp_path, image_offline_device="xpu")

    def cancelled(*a, **k):
        raise x.XpuCancelled

    monkeypatch.setattr(backend._xpu, "generate", cancelled)
    with pytest.raises(JobCancelled):
        backend.generate("coast", 512, 512, 123)
    assert not cpu


class _Xpu:
    def __init__(self, free, reserved=0, total=32656):
        self.free, self.reserved, self.total = free, reserved, total

    def mem_get_info(self, index):
        return self.free * x.MIB, self.total * x.MIB

    def memory_reserved(self, index):
        return self.reserved * x.MIB


def test_hard_admission_limits_and_warm_residency():
    assert memory_guard(_Xpu(9216), "sd-turbo", 0) == 32656 * x.MIB
    assert memory_guard(_Xpu(7168), "sdxs-512-0.9", 0) == 32656 * x.MIB
    assert memory_guard(_Xpu(7216, 2000), "sd-turbo", 0) == 32656 * x.MIB
    for sample, minimum, code in [(_Xpu(9215), 0, "headroom"), (_Xpu(9216), 10240, "headroom"),
                                  (_Xpu(5000, 6200), 0, "memory"), (_Xpu(5000, 0, 16000), 0, "memory")]:
        with pytest.raises(Reject, match=code):
            memory_guard(sample, "sd-turbo", minimum)


def test_render_node_requires_exact_b70_xe_and_no_other_render_devices(tmp_path, monkeypatch):
    pci = "0000:0b:00.0"
    root, dri = tmp_path / "pci", tmp_path / "dri"
    device, node = root / pci, dri / "renderD129"
    dev_info = device / "drm/renderD129"
    dev_info.mkdir(parents=True)
    (dev_info / "dev").write_text("226:129")
    (device / "vendor").write_text("0x8086")
    (device / "device").write_text("0xe223")
    xe = tmp_path / "xe"
    xe.mkdir()
    (device / "driver").symlink_to(xe, target_is_directory=True)
    dri.mkdir()
    node.touch()
    original_stat = Path.stat

    def stat_node(self, *args, **kwargs):
        if self == node:
            return SimpleNamespace(st_mode=stat.S_IFCHR | 0o660, st_rdev=os.makedev(226, 129))
        return original_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat_node)
    assert x.render_node(pci, sysfs=root, dri=dri) == node
    (dri / "renderD128").touch()
    with pytest.raises(x.XpuUnavailable, match="only the exact"):
        x.render_node(pci, sysfs=root, dri=dri)
    (device / "device").write_text("0xe222")
    with pytest.raises(x.XpuUnavailable, match="not an Intel Arc Pro B70"):
        x.render_node(pci, sysfs=root, dri=dri)


def test_request_only_accepts_the_fixed_model_geometry_and_steps():
    spec = SimpleNamespace(steps_default=1, supported_steps=[1])
    req = dict(prompt="coast", negative="", width=512, height=512, seed=99, steps=0)
    assert validated_request(json.dumps(req).encode(), spec)["steps"] == 1
    for change in ({"width": 2048}, {"steps": 4}, {"seed": True}, {"model": "different"}):
        with pytest.raises(Reject, match="request"):
            validated_request(json.dumps(req | change).encode(), spec)


def test_frame_rejects_unbounded_length():
    a, b = socket.socketpair()
    with a, b:
        a.sendall(struct.pack("!I", 99999999))
        with pytest.raises(x.XpuUnavailable, match="size limit"):
            x.recv_frame(b, 1024)


@pytest.fixture
def fixture_worker(tmp_path, monkeypatch):
    # Start a real child and real inherited socket/flock, but never touch torch or a device.
    script = tmp_path / "offline_xpu_worker.py"
    script.write_text('''import json, os, socket, struct, sys, time
with socket.socket(fileno=int(sys.argv[1])) as s:
    while buf := s.recv(4):
        (n,) = struct.unpack('!I', buf)
        req = json.loads(s.recv(n, socket.MSG_WAITALL))
        if req['prompt'] == 'hang':
            time.sleep(60)
        if req['prompt'] == 'die':
            os._exit(17)
        png = b'\\x89PNG\\r\\n\\x1a\\n' + str(os.getpid()).encode()
        assert 'ADMIN_PASSWORD_HASH' not in os.environ
        s.sendall(struct.pack('!I', len(png)) + png)
''')
    monkeypatch.setattr(x, "__file__", str(tmp_path / "offline_xpu.py"))
    monkeypatch.setattr(x, "render_node", lambda *_: Path("/dev/null"))
    workers = []

    def make(**opts):
        worker = x.OfflineXpuWorker(sys.executable, "0000:0b:00.0", tmp_path, tmp_path / "locks", **opts)
        workers.append(worker)
        return worker

    yield make
    for worker in workers:
        worker.close()


def _run(worker, prompt="test", model="sd-turbo", **kwargs):
    return worker.generate(model, prompt, "", 512, 512, 1, 1, **kwargs)


def test_real_child_reuses_pipe_releases_and_blocks_second_worker(fixture_worker):
    a, b = fixture_worker(), fixture_worker()
    pid = _run(a)
    assert _run(a) == pid
    with pytest.raises(x.XpuUnavailable, match="owns the card slot"):
        _run(b)
    assert _run(a, model="sdxs-512-0.9") != pid
    a.close()
    assert a._child is None
    assert _run(fixture_worker()) != pid


def test_real_child_idle_expiration(fixture_worker):
    worker = fixture_worker(idle_s=0.05)
    _run(worker)
    child = worker._child
    child.wait(timeout=3)
    assert child.poll() is not None


@pytest.mark.parametrize(("prompt", "message"), [("hang", "deadline"), ("die", "EOFError")])
def test_real_child_deadline_or_crash_releases_slot_and_cools_down(fixture_worker, prompt, message):
    worker = fixture_worker(timeout_s=0.35)
    with pytest.raises(x.XpuUnavailable, match=message):
        _run(worker, prompt)
    assert worker._child is None
    with pytest.raises(x.XpuUnavailable, match="cooling down"):
        _run(worker)
    assert _run(fixture_worker())


def test_real_child_cancellation_kills_child_without_waiting_for_deadline(fixture_worker):
    worker = fixture_worker(timeout_s=5)
    cancelled = threading.Event()
    timer = threading.Timer(0.2, cancelled.set)
    timer.start()
    try:
        with pytest.raises(x.XpuCancelled):
            _run(worker, "hang", cancel=cancelled.is_set)
    finally:
        timer.join()
    assert worker._child is None and _run(fixture_worker())
