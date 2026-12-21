"""Install the locked XPU environment, bounding transient storage to one wheel at a time."""
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

from slim_runtime import deduplicate_aliases, prune_archives, strip_triton


def locked_rows(lock: Path) -> dict[str, str]:
    rows = lock.read_text().replace("\\\n", " ").splitlines()
    locked = {}
    for row in rows:
        if not row or row.lstrip().startswith("#"):
            continue
        name, sep, rest = row.partition("==")
        if not name or not sep or not rest or not name.replace("-", "").isalnum() or "--hash=sha256:" not in rest or name in locked:
            raise ValueError("invalid or duplicate locked requirement")
        locked[name] = row
    return locked


def install(lock: Path) -> None:
    locked = locked_rows(lock)
    torch, triton = locked.pop("torch"), locked.pop("triton-xpu")
    opts = [sys.executable, "-I", "-m", "pip", "--isolated", "install", "--no-cache-dir", "--no-compile", "--no-input",
            "--disable-pip-version-check", "--only-binary=:all:", "--no-deps", "--require-hashes",
            "--index-url", "https://pypi.org/simple", "--extra-index-url", "https://download.pytorch.org/whl/xpu"]
    venv = Path(sys.prefix)
    if sys.prefix == sys.base_prefix:
        raise RuntimeError("XPU wheel installation needs an isolated virtual environment")
    with tempfile.TemporaryDirectory(prefix="shorts-xpu-lock-") as tmp:
        req = Path(tmp) / "one.txt"

        def wheel(row: str) -> None:
            req.write_text(row + "\n")
            subprocess.run([*opts, "-r", str(req)], check=True)

        for row in locked.values():
            wheel(row)
        # Torch and Triton install their native libraries in site-packages. Shrink the
        # separate Intel wheel libraries in venv/lib before unpacking either large wheel.
        prune_archives(venv)
        deduplicate_aliases(venv)
        wheel(triton)
        strip_triton(venv)
        prune_archives(venv)
        # Unpack Torch only after the debug copy and Triton wheel archive are gone.
        wheel(torch)


if __name__ == "__main__":
    install(Path(sys.argv[1]))
