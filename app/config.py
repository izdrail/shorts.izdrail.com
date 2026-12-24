"""Settings from environment variables. No secrets are stored in code."""
from __future__ import annotations
from functools import lru_cache
from pathlib import Path
from typing import Literal
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    ollama_api_url: str = ""  # set OLLAMA_API_URL, e.g. https://ai.izdrail.com/api/generate
    ollama_model: str = "gemma4:e2b"
    openai_base_url: str = ""
    openai_api_key: str = ""
    openai_model: str = ""
    pexels_api_key: str = ""
    pixabay_api_key: str = ""
    unsplash_access_key: str = ""  # https://unsplash.com/developers (free); powers Unsplash photo search
    ollama_api_url: str = ""  # SNN neuron extractor endpoint; empty = OLLAMA_API_URL env or https://ai.izdrail.com/api/generate
    ollama_model: str = "gemma4:e2b"  # SNN neuron extractor model (videos repo default)
    neural_rerank: bool = True  # CLIP/SNN media rerank (degrades to heuristic order when torch/open_clip are absent)
    searxng_base_url: str = "https://search.izdrail.com"  # SearXNG instance for open-web image search (keyless)
    tts_engine: str = "auto"  # auto = XTTS clone, else Kokoro (neural), else Coqui XTTS stock, else piper, else gtts
    kokoro_voice: str = "af_heart"  # Kokoro-82M default voice id (needs `pip install kokoro misaki[en]` + espeak-ng)
    coqui_speaker: str = "Claribel Dervla"
    xtts_env_python: str = ""  # isolated XTTS interpreter (scripts/make_xtts_env.sh); empty = <data>/xtts-env/bin/python when present
    image_backend: str = "auto"  # auto = local GPU (diffusers) first, then IMAGE_API_URL if set | local | remote
    image_api_url: str = ""  # e.g. https://videos.izdrail.com/api/image
    image_api_key: str = ""
    video_generation_url: str = ""  # opt-in private Shorts LTX service
    video_generation_token: str = ""
    video_workbench_ollama_url: str = ""  # optional private IP literal Ollama origin, no fallback to cloud
    video_workbench_ollama_model: str = ""  # an already-staged local model
    video_loop_enabled: bool = False  # opt in independently from the fixture-only Ralph service
    video_generation_socket: str = ""  # optional Unix socket transport for a network-disabled worker
    image_api_timeout: int = 420  # seconds to wait for one remote image (the Dell shim needs about 4 min per image on CPU)
    image_api_model: str = ""  # optional remote model id sent to the shim: hyper-sd15-8step-cfg | hyper-sd15-2step. Empty = the shim default (sd-turbo)
    image_model: str = "stabilityai/sd-turbo"
    image_prompt_template: str = "{prompt}, {style}"  # how the final image prompt is built; {prompt}=scene subject, {style}=style text, {narration}=scene text
    image_style_photo: str = "editorial photo, natural light, high detail, no text, no logos"
    image_style_cartoon: str = "cartoon illustration, flat vibrant colors, bold clean outlines, simple shapes, children's book style, no text, no logos"
    image_negative: str = "text, watermark, logo, caption, deformed, blurry, low quality, collage, grid, multiple panels, split screen, tiled, mosaic"
    default_transition: str = "circle"  # between scenes: see TRANSITIONS in app/services/hyperframes/builder.py
    image_offline_enabled: bool = True  # offline-images (SDXS / sd-turbo, CPU, offline) is the first image source once a model is installed
    image_offline_model: str = "sd-turbo"  # sd-turbo (about 23 s per image, better quality) | sdxs-512-0.9 (about 5 s per image)
    image_offline_steps: int = 0  # 0 = the model's default (SDXS is fixed at 1)
    image_offline_threads: int = 4  # CPU threads for generation; keep below the host's core count so other services keep running
    image_offline_nice: int = 15  # process priority for generation (higher = politer)
    image_hypersd_enabled: bool = False  # Hyper-SD15 8-step CFG (GPU, in-process diffusers) as the first image source. Off by default; needs CUDA + diffusers + peft
    image_hypersd_base: str = "sd15"  # sd15 | dreamshaper8
    image_hypersd_config: str = "hyper-sd15-8step-cfg"  # or hyper-sd15-2step (faster, more artifacts)
    image_offline_python: str = ""  # CPU interpreter; empty = the same Python as the studio
    image_offline_device: Literal["cpu", "xpu"] = "cpu"  # deployment-only switch; XPU always has CPU fallback
    image_offline_xpu_python: str = ""
    image_offline_xpu_pci: str = ""  # full PCI address of the sole render node mapped to the container
    image_offline_xpu_allow_sdxs: bool = False  # separate until its FP16 decoder passes visual qualification
    image_offline_xpu_min_free_mib: int = Field(0, ge=0, le=32768)  # may raise but never lower the per-model guard
    image_offline_xpu_timeout_s: int = Field(35, ge=1, le=90)
    offimg_home: str = ""  # offline-images home (models, DB). Empty = DATA_DIR/offline-images; mount a volume here
    image_style_custom: str = ""  # used when the image style is "custom": appended to every image prompt
    image_style: str = "cartoon"  # photo | photorealistic | cinematic | illustration | cartoon | custom. "photo" = stock first; the rest generate every scene.  (old note: cartoon | photo. cartoon = AI cartoon images for every scene (no stock photos)
    image_cartoon_model: str = "songkey/disney-pixar-cartoon-b"  # SD1.5-class cartoon checkpoint; "" = use IMAGE_MODEL for cartoons too
    image_cartoon_lora: str = "latent-consistency/lcm-lora-sdv1-5"  # LCM-LoRA: good images in 4 steps instead of 20+
    image_cartoon_steps: int = 4
    image_steps: int = 3  # sd-turbo is made for 1-4 steps; render time per image is roughly proportional
    yt_audio_api_url: str = ""  # set YT_AUDIO_API_URL to enable the YouTube Audio Library search
    piper_voice: str = "en_GB-alba-medium"
    videos_repo_path: str = ""
    hyperframes_version: str = "0.9.100"
    hyperframes_cmd: str = "npx --yes hyperframes@0.9.100"
    data_dir: str = "."
    max_upload_mb: int = 50
    max_concurrent_jobs: int = 1
    ralph_fixture_enabled: bool = False  # permits the offline-only RALPH worker, never real project rendering
    ralph_environment: str = "disabled"  # both settings must explicitly opt in; local / staging only
    temp_retention_days: int = 3
    style_profile: str = "styles/reference-style.json"
    # Login gate (all required in production; there is no default password)
    admin_user: str = ""
    admin_password_hash: str = ""  # pbkdf2_sha256:... from `python -m app.cli hash-password`
    secret_key: str = ""  # signs the session cookie, at least 32 random characters
    cookie_secure: bool = True  # set COOKIE_SECURE=false only for plain-http local use
    session_hours: int = 12

    @property
    def root(self) -> Path:
        return Path(self.data_dir).resolve()

    @property
    def projects_dir(self) -> Path:
        return self.root / "projects"

    @property
    def cache_dir(self) -> Path:
        return self.root / "cache"

    @property
    def library_dir(self) -> Path:
        return self.root / "library"

    @property
    def output_dir(self) -> Path:
        return self.root / "output"

    @property
    def db_path(self) -> Path:
        return self.root / "studio.db"

    def ensure_dirs(self) -> None:
        for p in (self.projects_dir, self.cache_dir / "tts", self.cache_dir / "voices",
                  self.cache_dir / "llm", self.cache_dir / "media", self.library_dir, self.output_dir,
                  self.cache_dir / "tmp"):
            p.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    s = Settings()
    s.ensure_dirs()
    return s


def reset_settings() -> None:
    get_settings.cache_clear()
