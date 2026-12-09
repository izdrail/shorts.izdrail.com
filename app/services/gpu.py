"""Local AI stack detection: torch, CUDA GPU, Coqui TTS (XTTS v2), diffusers. Imports are lazy and never raise."""
from __future__ import annotations
import importlib.metadata as md
import shutil
import subprocess


def _ver(pkg: str) -> str | None:
    try:
        return md.version(pkg)
    except md.PackageNotFoundError:
        return None


def device() -> str:
    """cuda, mps or cpu (what torch would use). cpu when torch is missing."""
    try:
        import torch
        if torch.cuda.is_available():
            return "cuda"
        if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
            return "mps"
    except Exception:  # noqa: BLE001
        pass
    return "cpu"


def gpu_report() -> list[dict]:
    """Rows of {name, detail, ok, required, fix}. `required` means the local-GPU default needs it."""
    rows = []
    remote = False
    try:
        from app.config import get_settings
        st = get_settings()
        remote = st.image_backend == "remote" and bool(st.image_api_url)
    except Exception:  # noqa: BLE001
        pass
    torch_v = _ver("torch")
    rows.append({"name": "torch", "detail": torch_v or "not installed", "ok": bool(torch_v), "required": not remote,
                 "fix": "pip install torch --index-url https://download.pytorch.org/whl/cu121  (pick the CUDA build for your driver)"})
    dev, gpu_name, vram = "cpu", "", ""
    if torch_v:
        try:
            import torch
            dev = device()
            if dev == "cuda":
                p = torch.cuda.get_device_properties(0)
                gpu_name, vram = p.name, f"{p.total_memory / 2**30:.1f} GiB"
        except Exception as exc:  # noqa: BLE001
            dev = f"error: {exc}"
    rows.append({"name": "gpu", "detail": f"{dev} {gpu_name} {vram}".strip(), "ok": dev in ("cuda", "mps"), "required": not remote,
                 "fix": "GPU work runs on the remote image backend (IMAGE_BACKEND=remote); no GPU is needed in this container." if remote else
                        "Install the NVIDIA driver and a CUDA build of torch; check `nvidia-smi` and "
                        "`python -c 'import torch; print(torch.cuda.is_available())'`"})
    smi = shutil.which("nvidia-smi")
    if smi:
        try:
            out = subprocess.run([smi, "--query-gpu=name,driver_version,memory.total", "--format=csv,noheader"],
                                 capture_output=True, text=True, timeout=15).stdout.strip().splitlines()
            rows.append({"name": "nvidia-smi", "detail": out[0] if out else "no output", "ok": bool(out), "required": False, "fix": ""})
        except Exception:  # noqa: BLE001
            pass
    tts_v = _ver("TTS") or _ver("coqui-tts")
    rows.append({"name": "coqui-tts (XTTS v2)", "detail": tts_v or "not installed", "ok": bool(tts_v), "required": True,
                 "fix": "pip install coqui-tts   (or: pip install TTS). First use downloads the XTTS v2 model (~1.9 GB) "
                        "and asks you to accept the Coqui CPML licence: set COQUI_TOS_AGREED=1 after reading it."})
    dif = _ver("diffusers")
    rows.append({"name": "diffusers (images)", "detail": dif or "not installed", "ok": bool(dif), "required": not remote,
                 "fix": "pip install diffusers transformers accelerate   (model: stabilityai/sd-turbo, downloaded on first use)"})
    return rows
