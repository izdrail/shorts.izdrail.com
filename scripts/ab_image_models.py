#!/usr/bin/env python3
"""A/B of image models on the Dell GPU: Hyper-SD15 2-step and 8-step CFG against the sd-turbo control.

  python scripts/ab_image_models.py --prompts scripts/ab_prompts.json --out /data/ab-hyper --base sd15
  python scripts/ab_image_models.py --prompts scripts/ab_prompts.json --out /data/ab-hyper-ds8 --base dreamshaper8

Output in --out: <config>/NN.png (individual files, 512x768 for Hyper, 512x512 for sd-turbo), grid.png (one row per
prompt, one column per config), results.json (per-image seconds, model-load seconds, peak VRAM) and summary.md.
Seeds are fixed per prompt (seed + index) and identical across configs. Seconds per image exclude model load and
one warm-up image per config. The sd-turbo control stays 512x512 (its native size); the grid shows it cover-cropped to the
2:3 portrait frame, the same crop the pipeline's prepare_image applies, so the comparison is what a short would show.
"""
from __future__ import annotations
import argparse
import json
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.media.hypersd import BASES, CONFIGS, build_pipeline, generate_one  # noqa: E402

NEGATIVE = ("text, watermark, logo, caption, deformed, blurry, low quality, collage, grid, multiple panels, split screen, tiled, mosaic")


def load_prompts(path: Path, n: int = 10) -> list[str]:
    """A JSON list of strings (or of {"prompt": ...} objects), or one prompt per non-empty line."""
    text = Path(path).read_text(encoding="utf-8")
    try:
        data = json.loads(text)
        items = [x["prompt"] if isinstance(x, dict) else x for x in data]
    except (json.JSONDecodeError, TypeError, KeyError):
        items = [ln.strip() for ln in text.splitlines() if ln.strip()]
    items = [str(p).strip() for p in items if str(p).strip()]
    if len(items) < n:
        raise ValueError(f"{path}: need {n} prompts, found {len(items)}")
    return items[:n]


def cover_crop(img, w: int, h: int):
    """Scale to cover w x h, then centre-crop (the same crop prepare_image applies to a scene photo)."""
    from PIL import Image
    scale = max(w / img.width, h / img.height)
    nw, nh = max(w, round(img.width * scale)), max(h, round(img.height * scale))
    img = img.resize((nw, nh), Image.LANCZOS)
    left, top = (nw - w) // 2, (nh - h) // 2
    return img.crop((left, top, left + w, top + h))


def build_grid(columns: dict[str, list], timings: dict[str, list[float]], labels: dict[str, str],
               cell: tuple[int, int] = (256, 384)):
    """columns: config id -> list of PIL images (same length). Header shows the label and mean seconds per image."""
    from PIL import Image, ImageDraw
    ids = list(columns)
    rows = len(columns[ids[0]])
    cw, ch = cell
    head = 40
    grid = Image.new("RGB", (cw * len(ids), head + ch * rows), "#101014")
    d = ImageDraw.Draw(grid)
    for c, cid in enumerate(ids):
        mean = statistics.mean(timings[cid]) if timings.get(cid) else 0.0
        d.text((c * cw + 6, 6), labels.get(cid, cid), fill="#ffffff")
        d.text((c * cw + 6, 22), f"mean {mean:.2f}s/img", fill="#c9a24b")
        for r, img in enumerate(columns[cid]):
            grid.paste(cover_crop(img.convert("RGB"), cw, ch), (c * cw, head + r * ch))
            d.text((c * cw + 6, head + r * ch + ch - 14), f"{timings[cid][r]:.2f}s", fill="#ffffff")
    return grid


def summarise(results: dict) -> str:
    lines = ["| config | size | steps | guidance | load s | mean s/img | median | p95 | peak VRAM GB |", "|---|---|---|---|---|---|---|---|---|"]
    for cid, r in results["configs"].items():
        s = sorted(r["seconds"])
        p95 = s[min(len(s) - 1, int(round(0.95 * (len(s) - 1))))]
        lines.append(f"| {r['label']} | {r['size']} | {r['steps']} | {r['guidance']} | {r['load_s']} | {statistics.mean(s):.2f} | "
                     f"{statistics.median(s):.2f} | {p95:.2f} | {r['peak_vram_gb']} |")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--prompts", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--base", default="sd15", choices=sorted(BASES))
    ap.add_argument("--configs", default=",".join(CONFIGS), help="comma list; default all three")
    ap.add_argument("--seed", type=int, default=1234)
    ap.add_argument("-n", type=int, default=10)
    ap.add_argument("--device", default="cuda")
    ap.add_argument("--no-offload", action="store_true", help="keep the whole pipeline on the GPU (faster, more VRAM)")
    ap.add_argument("--cache-dir", default=None)
    a = ap.parse_args(argv)
    import torch

    prompts = load_prompts(a.prompts, a.n)
    ids = [c.strip() for c in a.configs.split(",") if c.strip()]
    for c in ids:
        if c not in CONFIGS:
            ap.error(f"unknown config {c}; choose from {', '.join(CONFIGS)}")
    a.out.mkdir(parents=True, exist_ok=True)
    results: dict = {"base": a.base, "seed": a.seed, "prompts": prompts, "device": a.device, "offload": not a.no_offload, "configs": {}}
    columns, timings, labels = {}, {}, {}
    for cid in ids:
        cfg = CONFIGS[cid]
        (a.out / cid).mkdir(exist_ok=True)
        if a.device == "cuda":
            torch.cuda.reset_peak_memory_stats()
        t0 = time.perf_counter()
        pipe = build_pipeline(cfg, a.base, device=a.device, offload=not a.no_offload, cache_dir=a.cache_dir)
        load_s = round(time.perf_counter() - t0, 2)
        generate_one(pipe, cfg, prompts[0], a.seed - 1, negative=NEGATIVE, device=a.device)  # warm-up, not timed in results
        imgs, secs = [], []
        for i, p in enumerate(prompts):
            img, t = generate_one(pipe, cfg, p, a.seed + i, negative=NEGATIVE, device=a.device)
            img.save(a.out / cid / f"{i + 1:02d}.png")
            imgs.append(img)
            secs.append(t.seconds)
            print(f"[{cid}] {i + 1}/{len(prompts)} {t.seconds:.2f}s", flush=True)
        peak = round(torch.cuda.max_memory_allocated() / 1e9, 2) if a.device == "cuda" else 0
        results["configs"][cid] = {"label": cfg.label, "size": f"{cfg.width}x{cfg.height}", "steps": cfg.steps, "guidance": cfg.guidance,
                                   "lora": cfg.lora_file, "load_s": load_s, "seconds": secs, "peak_vram_gb": peak}
        columns[cid], timings[cid], labels[cid] = imgs, secs, cfg.label
        del pipe
        if a.device == "cuda":
            torch.cuda.empty_cache()
    build_grid(columns, timings, labels).save(a.out / "grid.png")
    (a.out / "results.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    (a.out / "summary.md").write_text(f"# Image model A/B ({a.base})\n\n{summarise(results)}\n\n"
                                      "sd-turbo is 512x512 (native); the grid cover-crops it to the 2:3 frame. Seconds exclude model load and one warm-up image.\n",
                                      encoding="utf-8")
    print(f"wrote {a.out}/grid.png, results.json, summary.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
