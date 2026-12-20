"""Reduce the eager/XPU-only runtime without replacing any of its shared driver libraries."""
from __future__ import annotations

import hashlib
import os
import stat
import subprocess
from collections import defaultdict
from pathlib import Path


def strip_triton(venv: Path) -> None:
    # Keep executable/program symbols and all backends; omit only DWARF debug sections.
    lib = venv / "lib/python3.11/site-packages/triton/_C/libtriton.so"
    if not lib.is_file() or lib.is_symlink():
        raise RuntimeError("locked Triton runtime did not install the expected shared library")
    out = lib.with_suffix(".trim.so")
    subprocess.run(["strip", "--strip-debug", "-o", str(out), str(lib)], check=True)
    out.chmod(stat.S_IMODE(lib.stat().st_mode))
    out.replace(lib)


def prune_archives(venv: Path) -> None:
    # Compiler link-time archives are not libraries loaded by the eager inference worker.
    for archive in venv.rglob("*.a"):
        if archive.is_file() and not archive.is_symlink():
            archive.unlink()


def deduplicate_aliases(venv: Path) -> None:
    # Package aliases are often separate but byte-identical. Preserve both filenames and permissions.
    groups = defaultdict(list)
    for lib in (venv / "lib").glob("*.so*"):
        if lib.is_file() and not lib.is_symlink():
            info = lib.stat()
            if info.st_size >= 2**20:
                groups[(info.st_size, info.st_mode, info.st_uid, info.st_gid)].append(lib)
    for paths in groups.values():
        if len(paths) < 2:
            continue
        canonical = {}
        for p in sorted(paths):
            with p.open("rb") as f:
                digest = hashlib.file_digest(f, "sha256").digest()
            first = canonical.setdefault(digest, p)
            if first != p and not first.samefile(p):
                alias = p.with_name(p.name + ".dedup")
                os.link(first, alias)
                alias.replace(p)
