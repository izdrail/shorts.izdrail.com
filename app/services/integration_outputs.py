"""Publish a verified integration render as a stable per-job bundle."""
from pathlib import Path
import os
import shutil
import tempfile
import zipfile

FILES = {"final.mp4": "video/mp4", "thumbnail.jpg": "image/jpeg", "captions.srt": "text/plain",
         "metadata.json": "application/json", "report.md": "text/markdown"}
MAX_MEDIA_BYTES = 256 * 1024 * 1024


def publish(project_dir: Path, job_id: str) -> None:
    parent = project_dir / "rendered"
    parent.mkdir(exist_ok=True)
    target = parent / job_id
    if target.exists():
        # The process may have stopped after publishing but before marking the job done.
        # The same completed, verified snapshot remains authoritative; don't replace it on recovery.
        return
    names = [name for name in FILES if (project_dir / name).is_file()]
    if "final.mp4" not in names:
        raise ValueError("No verified video to publish")
    if sum((project_dir / name).stat().st_size for name in names) >= MAX_MEDIA_BYTES - 65536:
        raise ValueError("The complete video export exceeds the 256 MiB limit")
    temporary = Path(tempfile.mkdtemp(prefix=".render-", dir=parent))
    try:
        for name in names:
            source = project_dir / name
            if name == "final.mp4":
                os.link(source, temporary / name)  # subsequent renders replace the source inode, never edit this snapshot
            else:
                shutil.copyfile(source, temporary / name)
        with zipfile.ZipFile(temporary / "export.zip", "w", zipfile.ZIP_STORED) as archive:
            for name in names:
                archive.write(temporary / name, name)
        temporary.replace(target)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
