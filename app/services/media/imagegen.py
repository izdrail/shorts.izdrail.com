"""Image generation (stage D, AI source). Backends, tried in order of the configured IMAGE_BACKEND:
  remote : POST {image_api_url} with X-API-Key (the /api/image endpoint of videos.izdrail.com, sd-turbo)
  local  : diffusers AutoPipelineForText2Image (sd-turbo by default), needs `pip install diffusers torch transformers`
Generated images are cropped to the photo slot, stored in the library as source 'ai-generated' with the model and
its licence recorded. Prompts are kept in the library tags so a result is reproducible."""
from __future__ import annotations
import hashlib
import io
import logging
import os
import time
from pathlib import Path
from typing import Protocol

from PIL import Image, ImageOps

from app.config import Settings
from app.jobs.manager import JobCancelled, cancel_requested
from app.services.media.offline_xpu import OfflineXpuWorker, XpuCancelled, XpuUnavailable

log = logging.getLogger(__name__)
MODEL_LICENSE = {
    "stabilityai/sd-turbo": "Stability AI Community License (free for research and for organisations/individuals under USD 1M annual revenue; "
                            "https://huggingface.co/stabilityai/sd-turbo/blob/main/LICENSE.md)",
}
MODEL_LICENSE["sdxs-512-0.9"] = "OpenRAIL++ (SDXS-512-0.9, https://huggingface.co/zweifisch/sdxs-512-0.9-fp16)"
MODEL_LICENSE["sd-turbo"] = MODEL_LICENSE["stabilityai/sd-turbo"]
MODEL_LICENSE["stable-diffusion-v1-5/stable-diffusion-v1-5"] = "CreativeML OpenRAIL-M (SD 1.5) + Hyper-SD LoRA (ByteDance, see https://huggingface.co/ByteDance/Hyper-SD)"
MODEL_LICENSE["hyper-sd15-8step-cfg"] = MODEL_LICENSE["hyper-sd15-2step"] = MODEL_LICENSE["stable-diffusion-v1-5/stable-diffusion-v1-5"]
MODEL_LICENSE["Lykon/dreamshaper-8"] = "CreativeML OpenRAIL-M (DreamShaper 8) + Hyper-SD LoRA (ByteDance, see https://huggingface.co/ByteDance/Hyper-SD)"
MODEL_LICENSE["songkey/disney-pixar-cartoon-b"] = "Apache-2.0 (https://huggingface.co/songkey/disney-pixar-cartoon-b)"
MODEL_LICENSE["latent-consistency/lcm-lora-sdv1-5"] = "OpenRAIL++ (LCM-LoRA, https://huggingface.co/latent-consistency/lcm-lora-sdv1-5)"
NEGATIVE = "photo, photograph, realistic, text, watermark, logo, caption, deformed, blurry, low quality, collage, grid, multiple panels, split screen, tiled, mosaic"


class ImageGenError(RuntimeError):
    pass


class Backend(Protocol):
    name: str
    def available(self) -> bool: ...
    def generate(self, prompt: str, width: int, height: int, seed: int) -> bytes: ...


CARTOON_FILES = ["model_index.json", "*/config.json", "scheduler/*", "tokenizer/*", "feature_extractor/*",
                 "text_encoder/model.safetensors", "unet/diffusion_pytorch_model.safetensors", "vae/diffusion_pytorch_model.safetensors"]


def cartoon_cached(model: str, lora: str) -> bool:
    """True when the cartoon checkpoint and its LoRA are already in the local Hugging Face cache (never downloads)."""
    try:
        from huggingface_hub import try_to_load_from_cache
    except ImportError:
        return False
    def has(repo: str, fn: str) -> bool:
        return isinstance(try_to_load_from_cache(repo, fn), str)
    return has(model, "model_index.json") and has(model, "unet/diffusion_pytorch_model.safetensors") and \
        (not lora or has(lora, "pytorch_lora_weights.safetensors"))


class CartoonBackend:
    """SD1.5-class cartoon checkpoint + LCM-LoRA (few-step sampler). Runs fully local; used only once the files are cached so a
    render never starts a multi-GB download. No safety checker is loaded (saves 600 MB; prompts are our own scene text)."""
    name = "local"

    def __init__(self, model: str, lora: str = "", steps: int = 4):
        self.model, self.lora, self.steps, self._pipe = model, lora, max(1, min(8, int(steps))), None

    def available(self) -> bool:
        try:
            import diffusers, torch  # noqa: F401
        except ImportError:
            return False
        return cartoon_cached(self.model, self.lora)

    def generate(self, prompt, width, height, seed):
        import torch
        from diffusers import AutoPipelineForText2Image, LCMScheduler
        if self._pipe is None:
            from app.services.gpu import device
            dev = device()
            pipe = AutoPipelineForText2Image.from_pretrained(
                self.model, torch_dtype=torch.float16 if dev == "cuda" else torch.float32,
                safety_checker=None, requires_safety_checker=False, local_files_only=True).to(dev)
            if self.lora:
                pipe.scheduler = LCMScheduler.from_config(pipe.scheduler.config)
                pipe.load_lora_weights(self.lora, weight_name="pytorch_lora_weights.safetensors", local_files_only=True)
                pipe.fuse_lora()
            self._pipe = pipe
        g = torch.Generator().manual_seed(seed)
        # guidance 1.0 = no classifier-free guidance (LCM needs 1-2); half the compute of the usual 7.5
        img = self._pipe(prompt=prompt, num_inference_steps=self.steps, guidance_scale=1.0, width=width, height=height,
                         generator=g).images[0]
        buf = io.BytesIO()
        img.save(buf, "PNG")
        return buf.getvalue()


def fetch_cartoon_model(settings: Settings, min_free_gb: float = 6.0) -> dict:
    """One-off download of the cartoon checkpoint (about 2.2 GB) and LoRA (135 MB), after a free-disk check."""
    import shutil
    from huggingface_hub import snapshot_download, constants
    cache = Path(constants.HF_HUB_CACHE)
    cache.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(cache).free / 1e9
    if free < min_free_gb:
        raise ImageGenError(f"only {free:.1f} GB free at {cache}; need at least {min_free_gb} GB")
    m = snapshot_download(settings.image_cartoon_model, allow_patterns=CARTOON_FILES)
    lo = snapshot_download(settings.image_cartoon_lora, allow_patterns=["pytorch_lora_weights.safetensors"]) if settings.image_cartoon_lora else ""
    return {"cache": str(cache), "free_gb_before": round(free, 1), "model": m, "lora": lo}


OFFLINE_MODELS = ("sdxs-512-0.9", "sd-turbo")
# Valid inference-step range per offline model (min, max). SDXS is a one-step model: any other value is rejected by the backend.
_STEP_FALLBACK = {"sdxs-512-0.9": (1, 1), "sd-turbo": (1, 4)}


def offline_step_range(model: str) -> tuple[int, int]:
    try:
        from offline_images.registry import ModelRegistry
        for spec in ModelRegistry().all():
            if spec.id == model:
                return int(spec.steps_min), int(spec.steps_max)
    except Exception:
        pass
    return _STEP_FALLBACK.get(model, (1, 1))


def clamp_offline_steps(model: str, steps: int) -> int:
    """0 means the model default and is kept. Any other value is forced into the model's valid range (saved bad values included)."""
    steps = int(steps or 0)
    if steps <= 0:
        return 0
    lo, hi = offline_step_range(model)
    return max(lo, min(hi, steps))


def offline_home(settings: Settings) -> Path:
    return Path(settings.offimg_home) if getattr(settings, "offimg_home", "") else settings.root / "offline-images"


def offline_models_status(settings: Settings) -> list[dict]:
    """Which offline-images models are installed (quick size check, never downloads). Empty list when the package is missing."""
    try:
        from offline_images.config import Settings as OS
        from offline_images.registry import ModelRegistry
    except ImportError:
        return []
    home = offline_home(settings)
    reg = ModelRegistry()
    os_ = OS(home=home)
    out = []
    for spec in reg.all():
        root = os_.models_dir / spec.id
        ok = root.exists() and all((root / f.dest).exists() and (root / f.dest).stat().st_size == f.size for f in spec.files)
        out.append({"id": spec.id, "name": spec.name, "installed": ok, "size_gb": round(spec.size_bytes / 1e9, 2),
                    "steps": list(range(spec.steps_min, spec.steps_max + 1))})
    return out


class OfflineImagesBackend:
    """Offline Diffusers images, with an optional B70 child and the unchanged low-priority CPU fallback."""
    name = "offline"

    def __init__(self, settings: Settings, model: str = "sdxs-512-0.9", steps: int = 0, threads: int = 0, nice: int = 15,
                 timeout: int = 600, runner=None):
        self.s, self.model, self.steps, self.threads, self.nice, self.timeout = settings, model, steps, threads, nice, timeout
        self._runner = runner   # test hook: callable(cmd, env) -> stdout text
        self._xpu = None
        if settings.image_offline_device == "xpu":
            models = Path(os.environ.get("OFFIMG_MODELS_DIR") or offline_home(settings) / "models").expanduser()
            self._xpu = OfflineXpuWorker(settings.image_offline_xpu_python, settings.image_offline_xpu_pci, models,
                                         settings.root / "cache" / "offline-xpu-locks",
                                         min_free_mib=settings.image_offline_xpu_min_free_mib,
                                         timeout_s=settings.image_offline_xpu_timeout_s)

    def available(self) -> bool:
        if self._runner:
            return True
        return any(m["id"] == self.model and m["installed"] for m in offline_models_status(self.s))

    def _env(self) -> dict:
        import os
        env = dict(os.environ)
        env.update({"OFFIMG_HOME": str(offline_home(self.s)), "OFFIMG_OFFLINE": "1", "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"})
        if self.threads > 0:
            env["OFFIMG_THREADS"] = str(self.threads)
            env["OMP_NUM_THREADS"] = str(self.threads)
        return env

    def command(self, prompt: str, width: int, height: int, seed: int, *, selected_model: str | None = None,
                selected_steps: int | None = None, negative: str | None = None) -> list[str]:
        import sys
        model = self.model if selected_model is None else selected_model
        neg = (self.s.image_negative or "").strip() if negative is None else negative
        cmd = [self.s.image_offline_python or sys.executable, "-m", "offline_images.cli", "generate", prompt, "-m", model, "--seed", str(seed),
               "--size", f"{width}x{height}", "--mode", "cpu"]
        steps = clamp_offline_steps(model, self.steps) if selected_steps is None else selected_steps
        if steps:
            cmd += ["--steps", str(steps)]
        if neg:
            cmd += ["-n", neg]   # models run at guidance 0 ignore it; it matters if a model with guidance is added
        return cmd

    def generate(self, prompt, width, height, seed):
        import json
        import subprocess
        width, height = min(width, 512), min(height, 512)
        model, raw_steps = self.model, self.steps
        steps = clamp_offline_steps(model, raw_steps)
        negative = (self.s.image_negative or "").strip()
        cmd, env = self.command(prompt, width, height, seed, selected_model=model, selected_steps=steps, negative=negative), self._env()
        if self._xpu and (model != "sdxs-512-0.9" or self.s.image_offline_xpu_allow_sdxs):
            try:
                raw = self._xpu.generate(model, prompt, negative, width, height, seed, steps, cancel=cancel_requested)
                try:
                    with Image.open(io.BytesIO(raw)) as im:
                        if im.format != "PNG" or im.size != (width, height):
                            raise ValueError("unexpected image dimensions or type")
                        im.load()
                except (OSError, ValueError, Image.DecompressionBombError) as exc:
                    self._xpu.invalidate()
                    raise XpuUnavailable("XPU worker returned an invalid image") from exc
                log.info("offline image device=xpu model=%s", model)
                return raw
            except XpuCancelled:
                raise JobCancelled from None
            except XpuUnavailable as exc:
                if cancel_requested():
                    raise JobCancelled from None
                log.info("offline image device=cpu model=%s reason=%s", model, exc)
        if self._runner:
            out = self._runner(cmd, env)
        else:
            try:
                r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=self.timeout,
                                   preexec_fn=(lambda: __import__("os").nice(self.nice)) if self.nice else None)
            except subprocess.TimeoutExpired as exc:
                raise ImageGenError(f"offline image generation timed out after {self.timeout}s") from exc
            if r.returncode != 0:
                raise ImageGenError("offline-images failed: " + (r.stderr.strip().splitlines() or ["no output"])[-1][:300])
            out = r.stdout
        line = next((l for l in reversed(out.strip().splitlines()) if l.startswith("{")), "")
        if not line:
            raise ImageGenError("offline-images returned no image")
        return Path(json.loads(line)["path"]).read_bytes()


class HyperSDBackend:
    """Hyper-SD15 (SD1.5 base + fused Hyper-SD LoRA, DDIM trailing) on a CUDA GPU, in process. 512x768 portrait; the generator crops it to the
    slot. Off unless IMAGE_HYPERSD_ENABLED. The pipeline loads once and stays in memory; a failure falls through to the next backend."""
    name = "hypersd"

    def __init__(self, settings: Settings, pipe=None, generate_fn=None):
        from app.services.media import hypersd
        self.s, self._h = settings, hypersd
        self.cfg = hypersd.CONFIGS.get(getattr(settings, "image_hypersd_config", "hyper-sd15-8step-cfg"))
        if self.cfg is None or self.cfg.id == "sd-turbo":
            self.cfg = hypersd.CONFIGS["hyper-sd15-8step-cfg"]
        self.base = getattr(settings, "image_hypersd_base", "sd15")
        self.model = hypersd.model_for(self.cfg, self.base)
        self._pipe, self._gen = pipe, generate_fn   # test hooks

    def available(self) -> bool:
        if self._pipe is not None:
            return True
        try:
            import diffusers, peft, torch  # noqa: F401
            return bool(torch.cuda.is_available())
        except ImportError:
            return False

    def generate(self, prompt, width, height, seed):
        if self._pipe is None:
            self._pipe = self._h.build_pipeline(self.cfg, self.base, device="cuda")
        neg = (getattr(self.s, "image_negative", "") or "").strip()
        fn = self._gen or self._h.generate_one
        img, _ = fn(self._pipe, self.cfg, prompt, seed, negative=neg)
        buf = io.BytesIO()
        img.save(buf, "PNG")
        return buf.getvalue()


class RemoteBackend:
    name = "remote"
    HYPER_IDS = ("hyper-sd15-8step-cfg", "hyper-sd15-2step")

    RETRY_STATUS = (502, 503, 504)   # not ready / gateway: try again a few times
    ATTEMPTS = 4
    BUSY_WAIT_S = 420.0   # the shim serializes work and answers 429 while another image is running: wait for it, up to this long

    def __init__(self, url: str, key: str, timeout: int = 420, model: str = "", negative: str = "",
                 backoff: float = 15.0, busy_poll: float = 10.0):
        self.url, self.key, self.timeout = url, key, timeout
        self.backoff, self.busy_poll = backoff, busy_poll
        self.remote_model, self.negative = (model or "").strip(), negative
        self.model = self.remote_model or "stabilityai/sd-turbo"   # recorded as the image's creator

    def available(self) -> bool:
        return bool(self.url and self.key)

    def _post(self, payload: dict, retry_503: bool = True):
        """POST with the shim's rules: 429 = busy with another image, so wait and ask again (not a failure, up to BUSY_WAIT_S);
        timeouts, connection errors and 502/503/504 retry a few times; anything else is returned for the caller to judge."""
        import time
        import requests
        retry = tuple(c for c in self.RETRY_STATUS if retry_503 or c != 503)
        last, tries, busy_waited = "", 0, 0.0
        while True:
            try:
                r = requests.post(self.url, json=payload, headers={"X-API-Key": self.key}, timeout=(10, self.timeout))
            except (requests.ConnectionError, requests.Timeout) as exc:
                last = f"image service unreachable or too slow ({type(exc).__name__})"
                tries += 1
            else:
                if r.status_code == 429:
                    if busy_waited >= self.BUSY_WAIT_S:
                        raise ImageGenError(f"remote image server still busy (HTTP 429) after waiting {int(busy_waited)}s")
                    time.sleep(self.busy_poll)
                    busy_waited += self.busy_poll
                    continue
                if r.status_code not in retry:
                    return r
                last = f"remote image server busy or not ready (HTTP {r.status_code})"
                tries += 1
            if tries >= self.ATTEMPTS:
                raise ImageGenError(f"{last} after {tries} tries")
            time.sleep(self.backoff * tries)

    def _check(self, r):
        from urllib.parse import urlparse
        if r.status_code in (401, 403):
            raise ImageGenError(f"image service refused the request ({r.status_code}): check IMAGE_API_URL / IMAGE_API_KEY")
        if r.status_code >= 400:
            raise ImageGenError(f"remote image server {urlparse(self.url).netloc} answered HTTP {r.status_code}")
        return r.content

    def generate(self, prompt, width, height, seed):
        from app.services.media.safety import validate_url
        validate_url(self.url)
        base = {"prompt": prompt, "width": width, "height": height, "format": "png"}
        if self.remote_model:
            # Hyper-SD on the Dell shim: portrait 512x768 PNG, width/height ignored. 400 = unknown model and 503 = GPU not available
            # fall back to the plain request (sd-turbo, exactly as before the model field existed). 429 waits, it never falls back.
            payload = dict(base, model=self.remote_model, seed=int(seed))
            if self.negative:
                payload["negative"] = self.negative
            r = self._post(payload, retry_503=False)
            if r.status_code in (400, 503):
                log.info("image shim refused model %s (%s); falling back to the default model", self.remote_model, r.status_code)
                self.model = "stabilityai/sd-turbo"
            else:
                content = self._check(r)
                self.model = self.remote_model
                return content
        return self._check(self._post(base))


class LocalBackend:
    name = "local"

    def __init__(self, model: str = "stabilityai/sd-turbo", steps: int = 1):
        self.model, self._pipe, self.steps = model, None, max(1, min(8, int(steps)))

    def available(self) -> bool:
        try:
            import diffusers, torch  # noqa: F401
            return True
        except ImportError:
            return False

    def on_gpu(self) -> bool:
        from app.services.gpu import device
        return device() in ("cuda", "mps")

    def generate(self, prompt, width, height, seed):
        import torch
        from diffusers import AutoPipelineForText2Image
        if self._pipe is None:
            from app.services.gpu import device
            dev = device() if device() != "mps" else "mps"
            self._pipe = AutoPipelineForText2Image.from_pretrained(
                self.model, torch_dtype=torch.float16 if dev == "cuda" else torch.float32).to(dev)
        g = torch.Generator().manual_seed(seed)
        img = self._pipe(prompt=prompt, num_inference_steps=self.steps, guidance_scale=0.0, width=width, height=height,
                         generator=g).images[0]
        buf = io.BytesIO()
        img.save(buf, "PNG")
        return buf.getvalue()


STYLES = {
    "cartoon": "cartoon illustration, flat vibrant colors, bold clean outlines, simple shapes, children's book style, no text, no logos",
    "photo": "editorial photo, natural light, high detail, no text, no logos",
    "photorealistic": "photorealistic photograph, realistic lighting, natural skin and textures, sharp focus, high detail, no text, no logos",
    "cinematic": "cinematic film still, dramatic lighting, shallow depth of field, rich colour grade, 35mm, no text, no logos",
    "illustration": "digital illustration, painterly, detailed, soft shading, editorial illustration style, no text, no logos",
}
STYLE_CHOICES = {"photo": "Stock photos first (generated only if none fit)", "photorealistic": "Photorealistic (generated)",
                 "cinematic": "Cinematic (generated)", "illustration": "Illustration (generated)", "cartoon": "Cartoon (generated)",
                 "custom": "Custom prompt suffix (generated)"}
# What each offline model can realistically do. Shown in Settings and the chat.
MODEL_STYLE_NOTE = {
    "sdxs-512-0.9": "SDXS is a tiny one-step 512px model. It follows simple subjects and styles loosely: cartoon, illustration and "
                    "painterly looks work best; photorealism and cinematic lighting come out soft and approximate, and faces and hands are weak. "
                    "Choose sd-turbo (up to 4 steps) for a more realistic look.",
    "sd-turbo": "sd-turbo makes more realistic 512px images in 1 to 4 steps (about 4x slower than SDXS). Good for photorealistic and cinematic looks, still weak on text, hands and crowds.",
}


def normalize_style(style: str) -> str:
    style = (style or "").strip().lower()
    return style if style in STYLE_CHOICES else ""


TEMPLATE_FIELDS = {"prompt", "style", "narration"}


def check_template(tpl: str) -> str:
    """Return an error text when the template cannot be used (must contain {prompt}; only {prompt} {style} {narration} allowed)."""
    import string
    try:
        fields = list(string.Formatter().parse(tpl))
        if len(tpl) > 2000 or any(spec or conv for _, _, spec, conv in fields):
            return "template formatting options are not supported"
        names = {f for _, f, _, _ in fields if f is not None}
    except ValueError as exc:
        return f"bad template: {exc}"
    if "prompt" not in names:
        return "the template must contain {prompt}"
    bad = names - TEMPLATE_FIELDS
    return f"unknown field {{{sorted(bad)[0]}}}; allowed: {{prompt}} {{style}} {{narration}}" if bad else ""


def build_prompt(text: str, style: str = "photo", settings=None, narration: str = "") -> str:
    """Final image prompt. With Settings, the editable template and style texts apply; without them the built-in defaults."""
    t = " ".join(text.split())[:240]
    style = normalize_style(style) or "photo"
    st = STYLES.get(style, STYLES["photo"])
    tpl = "{prompt}, {style}"
    if settings is not None:
        if style == "cartoon":
            st = getattr(settings, "image_style_cartoon", st) or st
        elif style == "photo":
            st = getattr(settings, "image_style_photo", st) or st
        elif style == "custom":
            st = (getattr(settings, "image_style_custom", "") or "").strip() or STYLES["photo"]
        tpl = getattr(settings, "image_prompt_template", tpl) or tpl
        if check_template(tpl):
            tpl = "{prompt}, {style}"
    return " ".join(tpl.format(prompt=t, style=st, narration=" ".join(narration.split())[:200]).split())


class ImageGenerator:
    def __init__(self, settings: Settings, library, backends: list[Backend] | None = None):
        self.s, self.lib = settings, library
        self.backends = backends if backends is not None else [
            LocalBackend(settings.image_model, getattr(settings, "image_steps", 1)),  # local GPU first
            RemoteBackend(settings.image_api_url, settings.image_api_key, model=getattr(settings, "image_api_model", ""),
                          negative=getattr(settings, "image_negative", ""),
                          timeout=getattr(settings, "image_api_timeout", 420)),  # optional fallback
        ]
        if backends is None and settings.image_backend in ("auto", "offline") and getattr(settings, "image_offline_enabled", True):
            self.backends.insert(0, OfflineImagesBackend(settings, settings.image_offline_model, settings.image_offline_steps,
                                                         settings.image_offline_threads, settings.image_offline_nice))
        if backends is None and settings.image_backend != "offline" and getattr(settings, "image_style", "") == "cartoon" and getattr(settings, "image_cartoon_model", ""):
            self.backends.insert(1 if self.offline() else 0, CartoonBackend(settings.image_cartoon_model, settings.image_cartoon_lora, settings.image_cartoon_steps))
        if backends is None and getattr(settings, "image_hypersd_enabled", False) and settings.image_backend in ("auto", "hypersd"):
            self.backends.insert(0, HyperSDBackend(settings))
        if settings.image_backend in ("remote", "local", "offline", "hypersd"):
            self.backends = [b for b in self.backends if b.name == settings.image_backend]

    def offline(self):
        return next((b for b in self.backends if b.name == "offline"), None)

    def apply_settings(self) -> None:
        """Re-read the offline-images settings (model, steps, threads, nice) after the user changed them in the UI."""
        b = self.offline()
        if b is not None:
            b.model, b.steps, b.threads, b.nice = (self.s.image_offline_model, self.s.image_offline_steps,
                                                   self.s.image_offline_threads, self.s.image_offline_nice)

    def health(self) -> str:
        """Quick pre-check before the media stage: '' when an image backend looks reachable, else a plain-language reason.
        Remote backends get a 5 s GET /health (200 = up; 404 falls back to the root). Other backends only need to be installed."""
        reasons = []
        for b in self.backends:
            if b.name != "remote":
                if b.available():
                    return ""
                continue
            if not b.available():
                continue
            try:
                import requests
                from urllib.parse import urlparse
                u = urlparse(b.url)
                r = requests.get(f"{u.scheme}://{u.netloc}/health", timeout=5)
                if r.status_code == 404:   # no /health on this server: any answer from the root below 500 means it is up
                    r = requests.get(f"{u.scheme}://{u.netloc}/", timeout=5)
                    if r.status_code < 500:
                        return ""
                elif r.status_code == 200:
                    return ""
                reasons.append(f"the image server answered {r.status_code}")
            except Exception as exc:  # noqa: BLE001
                reasons.append(f"the image server is unreachable ({type(exc).__name__})")
        return "; ".join(reasons)

    def status(self) -> list[dict]:
        return [{"backend": b.name, "available": b.available()} for b in self.backends]

    def _generate_once(self, prompt: str, *, scene_text: str = "", size: tuple[int, int] = (1080, 1114), seed: int | None = None,
                 variation: int = 0, model: str = "", style: str = "") -> dict:
        prompt = build_prompt(prompt, normalize_style(style) or getattr(self.s, "image_style", "photo"), self.s, scene_text)
        if not prompt.strip():
            raise ImageGenError("empty prompt")
        seed = seed if seed is not None else int(hashlib.sha256(f"{prompt}|{variation}".encode()).hexdigest()[:8], 16)
        errs = []
        for b in self.backends:
            if b.name == "offline" and model and model in OFFLINE_MODELS:
                b.model = model   # per-scene model choice from the UI; applies to the next images too until settings are re-applied
            model_used = getattr(b, "model", self.s.image_model)
            if b.name != "offline" and not b.available():
                errs.append(f"{b.name}: not configured")
                continue
            if b.name == "offline" and not b.available():
                errs.append(f"offline: model {b.model} is not installed (run: shorts-studio fetch-offline-images)")
                continue
            try:
                raw = b.generate(prompt, 512, 512, seed)
                model_used = getattr(b, "model", self.s.image_model)   # a remote backend may have fallen back to another model
                img = ImageOps.fit(Image.open(io.BytesIO(raw)).convert("RGB"), size, Image.LANCZOS)
            except JobCancelled:
                raise
            except Exception as exc:  # noqa: BLE001
                log.info("image backend %s failed: %s", b.name, exc)
                errs.append(f"{b.name}: {exc}")
                continue
            out = self.s.cache_dir / "media" / f"gen_{hashlib.sha256(prompt.encode()).hexdigest()[:10]}_{seed}.jpg"
            out.parent.mkdir(parents=True, exist_ok=True)
            img.save(out, quality=92)
            lic = MODEL_LICENSE.get(model_used, "model licence not recorded, check the model card")
            return self.lib.add(out, source="ai-generated", source_url="", title=prompt[:80], creator=model_used,
                                license="AI-generated: " + lic,
                                attribution=f"AI-generated image ({model_used}, seed {seed}). Prompt: {prompt[:120]}",
                                tags=[w for w in prompt.lower().replace(",", " ").split() if len(w) > 3][:12] + ["ai-generated"])
        raise ImageGenError("no image backend produced an image: " + "; ".join(errs))

    def generate(self, prompt: str, *, scene_text: str = "", size: tuple[int, int] = (1080, 1114), seed: int | None = None,
                 variation: int = 0, model: str = "", style: str = "") -> dict:
        """Retry transient backend failures (shim reload 503s, busy 429s, timeouts) for up to
        IMAGE_RETRY_WINDOW_S seconds (default 60) so a scene rides out an offimg shim reload.
        Permanent failures (backend not configured, model not installed) return immediately."""
        window = float(os.environ.get("IMAGE_RETRY_WINDOW_S", "60"))
        deadline = time.monotonic() + window
        while True:
            try:
                return self._generate_once(prompt, scene_text=scene_text, size=size, seed=seed,
                                           variation=variation, model=model, style=style)
            except ImageGenError as exc:
                msg = str(exc)
                transient = any(tok in msg for tok in ("busy", "503", "500", "timed out", "timeout", "Connection", "refused"))
                if not transient or time.monotonic() >= deadline:
                    raise
                log.info("image generation failed transiently (%s); retrying within %.0fs window", exc, window)
                time.sleep(3)
