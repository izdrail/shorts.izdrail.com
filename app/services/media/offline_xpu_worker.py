"""Private child process for native XPU. Reuses the exact vendored Diffusers engine and model registry."""
from __future__ import annotations

import io
import json
import os
import resource
import socket
import stat
import sys
import threading
import time
from pathlib import Path

# Executed as an absolute script by the isolated Python, not by the web server.
if __package__:
    from .offline_xpu import HEADROOM_MIB, MIB, PEAK_MIB, _MAX_REPLY, _MAX_REQUEST, recv_frame, render_node, send_frame
else:
    from offline_xpu import HEADROOM_MIB, MIB, PEAK_MIB, _MAX_REPLY, _MAX_REQUEST, recv_frame, render_node, send_frame


class Reject(RuntimeError):
    pass


def memory_guard(xpu, model: str, minimum_mib: int) -> int:
    """Require measured free VRAM, preserve a reserve, and cap the model's torch allocator."""
    cap = PEAK_MIB[model] * MIB
    try:
        free, total = xpu.mem_get_info(0)
        reserved = xpu.memory_reserved(0)
    except (AttributeError, RuntimeError, ValueError):
        raise Reject("memory") from None
    if not 0 <= reserved <= cap < total or not 0 <= free <= total or total < 30 * 1024 * MIB:
        raise Reject("memory")
    need = max(minimum_mib * MIB - reserved, HEADROOM_MIB * MIB + cap - reserved)
    if free < need:
        raise Reject("headroom")
    return total


def owns_render_fd(node: Path) -> bool:
    rdev = node.stat().st_rdev
    for fd in Path("/proc/self/fd").iterdir():
        try:
            info = fd.stat()
        except FileNotFoundError:
            continue
        if stat.S_ISCHR(info.st_mode) and info.st_rdev == rdev:
            return True
    return False


def validated_request(raw: bytes, spec) -> dict:
    try:
        request = json.loads(raw)
        names = {"prompt", "negative", "seed", "steps", "width", "height"}
        if not isinstance(request, dict) or set(request) != names:
            raise ValueError
        if not all(isinstance(request[k], str) for k in ("prompt", "negative")) or not request["prompt"].strip():
            raise ValueError
        if not all(type(request[k]) is int for k in ("seed", "steps", "width", "height")):
            raise ValueError
        if not 0 <= request["seed"] < 2**32:
            raise ValueError
        request["steps"] = request["steps"] or spec.steps_default
        if request["steps"] not in spec.supported_steps:
            raise ValueError
        if any(not 64 <= request[k] <= 512 or request[k] % 8 for k in ("width", "height")):
            raise ValueError
        return request
    except (ValueError, TypeError, UnicodeError):
        raise Reject("request") from None


def main(fd: int, lockfd: int, pci: str, models: Path, model: str, minimum_mib: int) -> None:
    # Keep only the parent channel and the advisory lock. Nested helpers must not inherit either.
    os.set_inheritable(lockfd, False)
    os.set_inheritable(fd, False)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    with socket.socket(fileno=fd) as channel:
        try:
            if os.geteuid() == 0:
                raise Reject("device")
            from offline_images.offline import OfflineModeManager
            OfflineModeManager(env_default=True).apply()  # prior to importing torch/diffusers, no online model lookup
            from offline_images.backends.base import EngineRequest
            from offline_images.backends.diffusers_backend import DiffusersEngine
            from offline_images.registry import ModelRegistry
            from PIL import PngImagePlugin
            import torch

            node = render_node(pci)
            if not torch.xpu.is_available() or torch.xpu.device_count() != 1:
                raise Reject("device")
            # The mapped node alone is not evidence that torch chose it. Verify a kernel and a live DRM FD.
            total = memory_guard(torch.xpu, model, minimum_mib)
            torch.xpu.set_per_process_memory_fraction(PEAK_MIB[model] * MIB / total, 0)
            probe = torch.ones(1, device="xpu:0", dtype=torch.float16) + 1
            torch.xpu.synchronize(0)
            if float(probe.cpu().item()) != 2 or not owns_render_fd(node):
                raise Reject("device")
            del probe
            spec = ModelRegistry().get(model)
            model_dir = (models / model).resolve()
            if not model_dir.is_relative_to(models) or any(
                not (asset := model_dir / item.dest).resolve().is_relative_to(model_dir)
                or not asset.is_file() or asset.stat().st_size != item.size for item in spec.files
            ):
                raise Reject("model")
            engine = DiffusersEngine()
            while True:
                raw = recv_frame(channel, _MAX_REQUEST)
                req = validated_request(raw, spec)
                memory_guard(torch.xpu, model, minimum_mib)
                torch.xpu.reset_peak_memory_stats(0)
                started = time.perf_counter()
                result = engine.generate(spec, model_dir, EngineRequest(
                    req["prompt"], req["negative"], req["width"], req["height"], req["steps"], req["seed"], spec.guidance,
                    2, "xpu:0", 30), threading.Event(), lambda *_: None)
                torch.xpu.synchronize(0)
                render_s = time.perf_counter() - started
                peak_mib = torch.xpu.max_memory_reserved(0) / MIB
                if (peak_mib > PEAK_MIB[model]
                        or torch.xpu.mem_get_info(0)[0] < HEADROOM_MIB * MIB):
                    raise Reject("memory")
                img = result.image.convert("RGB")
                if img.size != (req["width"], req["height"]) or all(high - low <= 1 for low, high in img.getextrema()):
                    raise Reject("pixels")
                info = PngImagePlugin.PngInfo()
                metadata = {"app": "offline-images", "model": model, "backend": "diffusers", "device": "xpu:0",
                            "guidance": spec.guidance, **req, "negative_prompt": req["negative"]}
                metadata.pop("negative")
                info.add_text("offline-images", json.dumps(metadata))
                info.add_text("parameters", f"{req['prompt']}\nSteps: {req['steps']}, Seed: {req['seed']}, Model: {model}")
                info.add_text("shorts-xpu", json.dumps({"pipeline_s": round(render_s, 4), "load_s": result.load_s,
                                                       "torch_peak_reserved_mib": round(peak_mib, 1)}))
                out = io.BytesIO()
                img.save(out, "PNG", pnginfo=info)
                send_frame(channel, out.getvalue(), _MAX_REPLY)
        except (EOFError, BrokenPipeError):
            pass
        except Exception as exc:
            # Never serialize exception text, prompts, environment, or model paths to the app log.
            code = exc.args[0] if isinstance(exc, Reject) else "generation"
            try:
                send_frame(channel, code.encode("ascii"), _MAX_REPLY)
            except (OSError, EOFError):
                pass


if __name__ == "__main__":
    fd, lockfd, pci, models, model, minimum_mib = sys.argv[1:]
    main(int(fd), int(lockfd), pci, Path(models), model, int(minimum_mib))
