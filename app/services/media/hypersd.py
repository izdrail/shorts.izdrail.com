"""Hyper-SD15 image generation (A/B candidate against the current sd-turbo path).

Hyper-SD (ByteDance) distils an SD1.5-class model into a few-step LoRA. This module only builds and runs the
diffusers pipelines; the A/B harness is scripts/ab_image_models.py. Heavy libraries (torch, diffusers,
huggingface_hub) are imported lazily so importing this module is free and tests can inject fakes.

Configs (LoRA file names confirmed against https://huggingface.co/ByteDance/Hyper-SD/tree/main):
  A  hyper-sd15-2step      Hyper-SD15-2steps-lora.safetensors      DDIM trailing, 2 steps, guidance 0
  B  hyper-sd15-8step-cfg  Hyper-SD15-8steps-CFG-lora.safetensors  DDIM trailing, 8 steps, guidance ~6
Control: sd-turbo (stabilityai/sd-turbo), 512x512, 1 step, guidance 0 (the offline-images default).
"""
from __future__ import annotations
import time
from dataclasses import dataclass, field

HYPER_REPO = "ByteDance/Hyper-SD"
# runwayml/stable-diffusion-v1-5 redirects to this canonical id (the runwayml copy was withdrawn).
BASES = {
    "sd15": "stable-diffusion-v1-5/stable-diffusion-v1-5",
    "dreamshaper8": "Lykon/dreamshaper-8",
}
CONTROL_MODEL = "stabilityai/sd-turbo"


@dataclass(frozen=True)
class HyperConfig:
    id: str
    label: str
    lora_file: str          # file inside HYPER_REPO; "" for the control
    steps: int
    guidance: float
    width: int
    height: int
    use_negative: bool      # only meaningful when guidance > 1
    lora_scale: float = 1.0


CONFIGS: dict[str, HyperConfig] = {
    "hyper-sd15-2step": HyperConfig("hyper-sd15-2step", "Hyper-SD15 2-step", "Hyper-SD15-2steps-lora.safetensors",
                                    steps=2, guidance=0.0, width=512, height=768, use_negative=False),
    "hyper-sd15-8step-cfg": HyperConfig("hyper-sd15-8step-cfg", "Hyper-SD15 8-step CFG", "Hyper-SD15-8steps-CFG-lora.safetensors",
                                        steps=8, guidance=6.0, width=512, height=768, use_negative=True),
    "sd-turbo": HyperConfig("sd-turbo", "sd-turbo (control)", "", steps=1, guidance=0.0, width=512, height=512, use_negative=False),
}


def model_for(config: HyperConfig, base: str = "sd15") -> str:
    """Hugging Face model id the pipeline loads for a config."""
    if config.id == "sd-turbo":
        return CONTROL_MODEL
    if base not in BASES:
        raise ValueError(f"unknown base '{base}'; choose one of: {', '.join(BASES)}")
    return BASES[base]


def build_pipeline(config: HyperConfig, base: str = "sd15", *, device: str = "cuda", offload: bool = True,
                   vae_slicing: bool = True, cache_dir: str | None = None, libs: dict | None = None):
    """Return a ready diffusers pipeline for the config. `libs` injects torch/diffusers/hf_hub_download for tests."""
    if libs is None:
        import torch
        import diffusers
        from huggingface_hub import hf_hub_download
        libs = {"torch": torch, "diffusers": diffusers, "hf_hub_download": hf_hub_download}
    torch, dfs = libs["torch"], libs["diffusers"]
    dtype = torch.float16 if device == "cuda" else torch.float32
    model = model_for(config, base)
    if config.id == "sd-turbo":
        pipe = dfs.AutoPipelineForText2Image.from_pretrained(model, torch_dtype=dtype, variant="fp16" if device == "cuda" else None,
                                                             cache_dir=cache_dir)
    else:
        pipe = dfs.StableDiffusionPipeline.from_pretrained(model, torch_dtype=dtype, safety_checker=None, cache_dir=cache_dir)
        lora = libs["hf_hub_download"](HYPER_REPO, config.lora_file, cache_dir=cache_dir)
        pipe.load_lora_weights(lora)
        pipe.fuse_lora(lora_scale=config.lora_scale)
        # Hyper-SD is trained for "trailing" timestep spacing; the default scheduler gives washed-out images.
        pipe.scheduler = dfs.DDIMScheduler.from_config(pipe.scheduler.config, timestep_spacing="trailing")
    if device == "cuda":
        if offload:
            pipe.enable_model_cpu_offload()
        else:
            pipe.to("cuda")
    else:
        pipe.to(device)
    if vae_slicing:
        pipe.vae.enable_slicing()  # pipe.enable_vae_slicing() was removed in current diffusers
    pipe.set_progress_bar_config(disable=True)
    return pipe


@dataclass
class Timing:
    seconds: float
    seed: int
    size: tuple[int, int]
    extras: dict = field(default_factory=dict)


def generate_one(pipe, config: HyperConfig, prompt: str, seed: int, *, negative: str = "", device: str = "cuda",
                 libs: dict | None = None):
    """One image plus the seconds spent generating it (model load excluded; CUDA synchronised around the call)."""
    if libs is None:
        import torch
        libs = {"torch": torch}
    torch = libs["torch"]
    gen = torch.Generator("cpu").manual_seed(int(seed))  # CPU generator: same noise whatever the device or offload mode
    kw = dict(prompt=prompt, width=config.width, height=config.height, num_inference_steps=config.steps,
              guidance_scale=config.guidance, generator=gen)
    if config.use_negative and negative:
        kw["negative_prompt"] = negative
    if device == "cuda":
        torch.cuda.synchronize()
    t0 = time.perf_counter()
    image = pipe(**kw).images[0]
    if device == "cuda":
        torch.cuda.synchronize()
    return image, Timing(round(time.perf_counter() - t0, 3), int(seed), (config.width, config.height))
