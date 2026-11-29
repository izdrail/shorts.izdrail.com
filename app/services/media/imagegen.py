"""Image generation (stage D, AI source). Backends, tried in order of the configured IMAGE_BACKEND:
  remote : POST {image_api_url} with X-API-Key (the /api/image endpoint of videos.izdrail.com, sd-turbo)
  local  : diffusers AutoPipelineForText2Image (sd-turbo by default), needs `pip install diffusers torch transformers`
Generated images are cropped to the photo slot, stored in the library as source 'ai-generated' with the model and
its licence recorded. Prompts are kept in the library tags so a result is reproducible."""
from __future__ import annotations
import hashlib
import io
import logging
from pathlib import Path
from typing import Protocol

from PIL import Image, ImageOps

from app.config import Settings

log = logging.getLogger(__name__)
MODEL_LICENSE = {
    "stabilityai/sd-turbo": "Stability AI Community License (free for research and for organisations/individuals under USD 1M annual revenue; "
                            "https://huggingface.co/stabilityai/sd-turbo/blob/main/LICENSE.md)",
}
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


class RemoteBackend:
    name = "remote"

    def __init__(self, url: str, key: str, timeout: int = 180):
        self.url, self.key, self.timeout = url, key, timeout

    def available(self) -> bool:
        return bool(self.url and self.key)

    def generate(self, prompt, width, height, seed):
        import requests
        from app.services.media.safety import validate_url
        validate_url(self.url)
        r = requests.post(self.url, json={"prompt": prompt, "width": width, "height": height, "format": "png"},
                          headers={"X-API-Key": self.key}, timeout=self.timeout)
        if r.status_code == 429:
            raise ImageGenError("image service busy, retry in a moment")
        if r.status_code in (401, 503):
            raise ImageGenError(f"image service refused the request ({r.status_code}): check IMAGE_API_URL / IMAGE_API_KEY")
        r.raise_for_status()
        return r.content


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
}


def build_prompt(text: str, style: str = "photo") -> str:
    t = " ".join(text.split())[:240]
    return f"{t}, {STYLES.get(style, STYLES['photo'])}"


class ImageGenerator:
    def __init__(self, settings: Settings, library, backends: list[Backend] | None = None):
        self.s, self.lib = settings, library
        self.backends = backends if backends is not None else [
            LocalBackend(settings.image_model, getattr(settings, "image_steps", 1)),  # local GPU first
            RemoteBackend(settings.image_api_url, settings.image_api_key),  # optional fallback
        ]
        if backends is None and getattr(settings, "image_style", "") == "cartoon" and getattr(settings, "image_cartoon_model", ""):
            self.backends.insert(0, CartoonBackend(settings.image_cartoon_model, settings.image_cartoon_lora, settings.image_cartoon_steps))
        if settings.image_backend in ("remote", "local"):
            self.backends = [b for b in self.backends if b.name == settings.image_backend]

    def status(self) -> list[dict]:
        return [{"backend": b.name, "available": b.available()} for b in self.backends]

    def generate(self, prompt: str, *, scene_text: str = "", size: tuple[int, int] = (1080, 1114), seed: int | None = None,
                 variation: int = 0) -> dict:
        prompt = build_prompt(prompt, getattr(self.s, "image_style", "photo"))
        if not prompt.strip():
            raise ImageGenError("empty prompt")
        seed = seed if seed is not None else int(hashlib.sha256(f"{prompt}|{variation}".encode()).hexdigest()[:8], 16)
        errs = []
        for b in self.backends:
            if not b.available():
                errs.append(f"{b.name}: not configured")
                continue
            model_used = getattr(b, "model", self.s.image_model)
            try:
                raw = b.generate(prompt, 512, 512, seed)
                img = ImageOps.fit(Image.open(io.BytesIO(raw)).convert("RGB"), size, Image.LANCZOS)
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
