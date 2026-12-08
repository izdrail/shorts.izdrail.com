"""Hermetic tests for the Hyper-SD15 A/B harness: no torch, diffusers or network needed."""
import json
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from app.services.media import hypersd  # noqa: E402
import ab_image_models as ab  # noqa: E402


class FakePipe:
    def __init__(self, log, **kw):
        self.log, self.kw, self.scheduler = log, kw, types.SimpleNamespace(config={"a": 1})
        self.vae = types.SimpleNamespace(enable_slicing=lambda: log.append("slicing"))

    @classmethod
    def from_pretrained(cls, model, **kw):
        log = []
        p = cls(log, model=model, **kw)
        log.append(("load", model, kw.get("variant")))
        return p

    def load_lora_weights(self, f): self.log.append(("lora", f))
    def fuse_lora(self, lora_scale=1.0): self.log.append(("fuse", lora_scale))
    def enable_model_cpu_offload(self): self.log.append("offload")
    def to(self, d): self.log.append(("to", d))
    def set_progress_bar_config(self, **k): pass

    def __call__(self, **kw):
        self.log.append(("call", kw))
        from PIL import Image
        return types.SimpleNamespace(images=[Image.new("RGB", (kw["width"], kw["height"]), "red")])


class FakeDDIM:
    @staticmethod
    def from_config(cfg, **kw):
        return ("ddim", kw)


class FakeGen:
    def __init__(self, dev): self.dev = dev
    def manual_seed(self, s): self.seed = s; return self


def libs():
    torch = types.SimpleNamespace(float16="fp16", float32="fp32", Generator=FakeGen,
                                  cuda=types.SimpleNamespace(synchronize=lambda: None))
    dfs = types.SimpleNamespace(StableDiffusionPipeline=FakePipe, AutoPipelineForText2Image=FakePipe, DDIMScheduler=FakeDDIM)
    return {"torch": torch, "diffusers": dfs, "hf_hub_download": lambda repo, f, **k: f"{repo}/{f}"}


def test_lora_filenames_and_settings():
    a, b = hypersd.CONFIGS["hyper-sd15-2step"], hypersd.CONFIGS["hyper-sd15-8step-cfg"]
    assert a.lora_file == "Hyper-SD15-2steps-lora.safetensors" and (a.steps, a.guidance) == (2, 0.0)
    assert b.lora_file == "Hyper-SD15-8steps-CFG-lora.safetensors" and b.steps == 8 and 5 <= b.guidance <= 7
    assert (a.width, a.height) == (512, 768)
    assert (hypersd.CONFIGS["sd-turbo"].width, hypersd.CONFIGS["sd-turbo"].height) == (512, 512)


def test_hyper_pipeline_uses_lora_trailing_ddim_offload_slicing():
    pipe = hypersd.build_pipeline(hypersd.CONFIGS["hyper-sd15-2step"], "sd15", libs=libs())
    assert ("lora", "ByteDance/Hyper-SD/Hyper-SD15-2steps-lora.safetensors") in pipe.log
    assert ("fuse", 1.0) in pipe.log and "offload" in pipe.log and "slicing" in pipe.log
    assert pipe.scheduler == ("ddim", {"timestep_spacing": "trailing"})
    assert pipe.kw["model"] == hypersd.BASES["sd15"] and pipe.kw["torch_dtype"] == "fp16"


def test_dreamshaper_base_and_control_has_no_lora():
    assert hypersd.model_for(hypersd.CONFIGS["hyper-sd15-8step-cfg"], "dreamshaper8") == "Lykon/dreamshaper-8"
    pipe = hypersd.build_pipeline(hypersd.CONFIGS["sd-turbo"], libs=libs())
    assert not any(isinstance(x, tuple) and x[0] in ("lora", "fuse") for x in pipe.log)
    with pytest.raises(ValueError):
        hypersd.model_for(hypersd.CONFIGS["hyper-sd15-2step"], "nope")


def test_generate_one_params_and_negative_only_with_cfg():
    l = libs()
    p = hypersd.build_pipeline(hypersd.CONFIGS["hyper-sd15-8step-cfg"], libs=l)
    img, t = hypersd.generate_one(p, hypersd.CONFIGS["hyper-sd15-8step-cfg"], "x", 7, negative="bad", libs=l)
    kw = [e for e in p.log if isinstance(e, tuple) and e[0] == "call"][-1][1]
    assert kw["num_inference_steps"] == 8 and kw["negative_prompt"] == "bad" and kw["generator"].seed == 7
    assert img.size == (512, 768) and t.seconds >= 0
    p2 = hypersd.build_pipeline(hypersd.CONFIGS["hyper-sd15-2step"], libs=l)
    hypersd.generate_one(p2, hypersd.CONFIGS["hyper-sd15-2step"], "x", 1, negative="bad", libs=l)
    kw2 = [e for e in p2.log if isinstance(e, tuple) and e[0] == "call"][-1][1]
    assert "negative_prompt" not in kw2 and kw2["guidance_scale"] == 0.0


def test_shipped_prompts_load_and_short_lists_fail(tmp_path):
    assert len(ab.load_prompts(Path("scripts/ab_prompts.json"))) == 10
    f = tmp_path / "p.txt"
    f.write_text("a\nb\n")
    with pytest.raises(ValueError):
        ab.load_prompts(f)
    g = tmp_path / "p.json"
    g.write_text(json.dumps([{"prompt": f"p{i}"} for i in range(10)]))
    assert ab.load_prompts(g)[3] == "p3"


def test_grid_dimensions_and_summary():
    from PIL import Image
    cols = {"a": [Image.new("RGB", (512, 768))] * 3, "b": [Image.new("RGB", (512, 512))] * 3}
    tm = {"a": [1.0, 2.0, 3.0], "b": [0.5] * 3}
    g = ab.build_grid(cols, tm, {"a": "A", "b": "B"})
    assert g.size == (512, 40 + 384 * 3)
    s = ab.summarise({"configs": {"a": {"label": "A", "size": "1x1", "steps": 2, "guidance": 0, "load_s": 1, "seconds": [1, 2, 3], "peak_vram_gb": 3}}})
    assert "| A |" in s and "2.00" in s


def test_hypersd_backend_in_generator_and_off_by_default(tmp_path):
    from PIL import Image
    from app.config import Settings
    from app.services.media.imagegen import HyperSDBackend, ImageGenerator
    s = Settings()
    assert s.image_hypersd_enabled is False
    assert not any(b.name == "hypersd" for b in ImageGenerator(s, None).backends)
    s2 = Settings(image_hypersd_enabled=True, image_backend="hypersd")
    g = ImageGenerator(s2, None)
    assert [b.name for b in g.backends] == ["hypersd"]
    calls = []
    def fake(pipe, cfg, prompt, seed, negative="", **k):
        calls.append((cfg.id, negative)); return Image.new("RGB", (512, 768), "blue"), None
    b = HyperSDBackend(s2, pipe=object(), generate_fn=fake)
    assert b.available() and b.model == "stable-diffusion-v1-5/stable-diffusion-v1-5"
    raw = b.generate("a cat", 512, 512, 3)
    assert Image.open(__import__("io").BytesIO(raw)).size == (512, 768) and calls[0][0] == "hyper-sd15-8step-cfg" and calls[0][1]


class _R:
    def __init__(self, code, content=b"png"): self.status_code, self.content = code, content
    def raise_for_status(self):
        if self.status_code >= 400: raise RuntimeError(self.status_code)


def _remote(monkeypatch, codes, **kw):
    from app.services.media import imagegen, safety
    monkeypatch.setattr(safety, "validate_url", lambda u: None)
    sent = []
    it = iter(codes)
    b = imagegen.RemoteBackend("http://shim/x", "k", **kw)
    b._post = lambda payload, **kw: (sent.append(payload), _R(next(it)))[1]
    return b, sent


def test_remote_without_model_is_unchanged(monkeypatch):
    b, sent = _remote(monkeypatch, [200])
    assert b.generate("p", 512, 512, 5) == b"png"
    assert sent == [{"prompt": "p", "width": 512, "height": 512, "format": "png"}]


def test_remote_with_model_sends_fields(monkeypatch):
    b, sent = _remote(monkeypatch, [200], model="hyper-sd15-8step-cfg", negative="bad")
    b.generate("p", 512, 512, 5)
    assert sent[0]["model"] == "hyper-sd15-8step-cfg" and sent[0]["seed"] == 5 and sent[0]["negative"] == "bad"
    assert b.model == "hyper-sd15-8step-cfg"


@pytest.mark.parametrize("code", [400, 503])   # 429 (shim busy) is no longer a refusal: _post waits it out, see tests/test_image_retry.py
def test_remote_model_refusal_falls_back_to_sd_turbo(monkeypatch, code):
    b, sent = _remote(monkeypatch, [code, 200], model="hyper-sd15-8step-cfg")
    assert b.generate("p", 512, 512, 5) == b"png"
    assert "model" not in sent[1] and b.model == "stabilityai/sd-turbo"


def test_remote_401_and_plain_503_still_error(monkeypatch):
    from app.services.media.imagegen import ImageGenError
    b, _ = _remote(monkeypatch, [401], model="hyper-sd15-2step")
    with pytest.raises(ImageGenError):
        b.generate("p", 512, 512, 1)
    b2, _ = _remote(monkeypatch, [503])
    with pytest.raises(ImageGenError):
        b2.generate("p", 512, 512, 1)
