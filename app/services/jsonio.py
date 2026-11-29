"""Small shared helpers so a reader never sees half a JSON file.

Every JSON document a project keeps on disk is written atomically: the
text goes to a temp file in the same directory, then os.replace swaps it
in. A reader either opens the old file or the new one, never a truncated
write. Readers additionally retry once on a decode error, which covers
filesystems where replace is not atomic.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path


def write_text_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading_native()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def threading_native() -> int:
    import threading
    return threading.get_native_id()


def read_json_tolerant(path: Path):
    """json.loads(path) with one short retry so a mid-swap read can recover."""
    last = None
    for attempt in range(3):
        try:
            return json.loads(path.read_text())
        except (json.JSONDecodeError, OSError) as exc:
            last = exc
            time.sleep(0.02 * (attempt + 1))
    raise last
