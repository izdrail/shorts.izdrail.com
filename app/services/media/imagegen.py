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
NEGATIVE = "photo, photograph, realistic, text, watermark, logo, caption, deformed, blurry, low quality, collage, grid, multiple panels, split screen, tiled, mosaic"


class ImageGenError(RuntimeError):
    pass


class Backend(Protocol):
    name: str
    def available(self) -> bool: ...
    def generate(self, prompt: str, width: int, height: int, seed: int) -> bytes: ...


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
            lic = MODEL_LICENSE.get(self.s.image_model, "model licence not recorded, check the model card")
            return self.lib.add(out, source="ai-generated", source_url="", title=prompt[:80], creator=self.s.image_model,
                                license="AI-generated: " + lic,
                                attribution=f"AI-generated image ({self.s.image_model}, seed {seed}). Prompt: {prompt[:120]}",
                                tags=[w for w in prompt.lower().replace(",", " ").split() if len(w) > 3][:12] + ["ai-generated"])
        raise ImageGenError("no image backend produced an image: " + "; ".join(errs))
