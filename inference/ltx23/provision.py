"""Explicit connected installation. Neither image build nor service startup downloads weights."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from urllib.parse import quote


def main():
    p = argparse.ArgumentParser()
    p.add_argument("destination", type=Path)
    p.add_argument("--verify-only", action="store_true")
    args = p.parse_args()
    root = args.destination.resolve()
    root.mkdir(parents=True, exist_ok=True)
    manifest = json.loads(Path(__file__).with_name("assets.json").read_text())
    for m in manifest["assets"]:
        if m["profile"] != "first-smoke-candidate":
            continue
        rel = m["path"]
        folder = "diffusion_models" if rel.startswith("distilled-1.1/") else "vae" if rel.startswith("vae/") else "text_encoders"
        dst = root / folder / Path(rel).name
        dst.parent.mkdir(exist_ok=True)
        tmp = dst.with_suffix(dst.suffix + ".download")
        if dst.exists() or args.verify_only:
            verify(dst, m)
            print(f"Verified {dst.name}", flush=True)
            continue
        if tmp.exists():
            raise RuntimeError(f"staging already in progress or interrupted: {tmp}")
        if shutil.disk_usage(root).free < m["bytes"] + 20 * 2**30:
            raise RuntimeError("download would leave less than 20 GiB free")
        url = f'https://huggingface.co/{m["repository"]}/resolve/{m["revision"]}/{quote(rel)}?download=true'
        with tmp.open("xb"):
            pass
        try:
            subprocess.run(["curl", "--fail", "--location", "--proto", "=https", "--proto-redir", "=https", "--retry", "1",
                            "--connect-timeout", "10", "--max-time", "1200", "--max-filesize", str(m["bytes"]),
                            "--output", str(tmp), url], check=True, timeout=1250)
            verify(tmp, m)
            os.replace(tmp, dst)
            print(f"Verified {dst.name}", flush=True)
        finally:
            tmp.unlink(missing_ok=True)


def verify(path, meta):
    if not path.is_file() or path.stat().st_size != meta["bytes"]:
        raise RuntimeError(f"wrong file length or missing: {path}")
    with path.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != meta["expected_sha256"]:
            raise RuntimeError(f"SHA-256 mismatch: {path}")


if __name__ == "__main__":
    main()
