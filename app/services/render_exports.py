"""Standalone project downloads bound to one finalized render."""
from __future__ import annotations

import re
import shutil
import stat
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable
from uuid import uuid4
from zipfile import ZIP_STORED, ZipFile

DIRECTORY = '.render-exports'
ORDER_FILE = '.order'
VERSION = re.compile(r'[0-9a-f]{32}')
VERSION_BYTES = 256 * 1024 * 1024
PROJECT_BYTES = 512 * 1024 * 1024
STORE_BYTES = 2 * 1024 * 1024 * 1024
# ZIP records, filenames and filesystem allocation for this fixed, small file set.
ALLOCATION_MARGIN = 64 * 1024
HISTORY_EVENT = 'render_download_save'
SKIP_MESSAGES = {
    'storage_limit': 'The latest render was not saved as a version because the saved-download storage limit would be exceeded.',
    'write_failed': 'The latest render was not saved as a version because the archive could not be written.',
    'unsupported': 'This server does not support saving versioned downloads.',
}
FILES = {'final.mp4': 'video/mp4', 'export.zip': 'application/zip'}
SIDECARS = ('thumbnail.jpg', 'metadata.json', 'report.md')


class ExportLimit(OSError):
    """Saving this version would exceed an archive limit."""


@contextmanager
def writer_lock(path: Path, check_cancel: Callable[[], None]):
    from fcntl import LOCK_EX, LOCK_NB, flock

    with path.open('ab') as lock:
        while True:
            check_cancel()
            try:
                flock(lock, LOCK_EX | LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(0.1)
        yield


def _charged_bytes(path: Path) -> int:
    """Count allocated or apparent bytes, including abandoned staging; never follow links."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return 0
    charge = max(info.st_size, getattr(info, 'st_blocks', 0) * 512)
    return charge + sum(_charged_bytes(child) for child in path.iterdir()) if stat.S_ISDIR(info.st_mode) else charge


def _store_bytes(projects: Path) -> int:
    return sum(_charged_bytes(entry / DIRECTORY) for entry in projects.iterdir()
               if stat.S_ISDIR(entry.lstat().st_mode))


def _ordered_versions(root: Path) -> list[tuple[int, str]]:
    """Return commit order stored with each release, not its clock or filesystem timestamps."""
    if root.is_symlink() or not root.is_dir():
        return []
    entries = []
    for release in root.iterdir():
        if not VERSION.fullmatch(release.name) or release.is_symlink() or not release.is_dir():
            continue
        marker = release / ORDER_FILE
        if marker.is_symlink() or not marker.is_file():
            continue
        with marker.open('rb') as stream:
            value = stream.read(21)
        if re.fullmatch(rb'[1-9][0-9]{0,19}', value):
            entries.append((int(value), release.name))
    return entries


def publish(project: Path, captions: str, check_cancel: Callable[[], None]) -> str:
    """Reserve store space, then commit both files in a single directory rename."""
    root = project / DIRECTORY
    sources = [project / name for name in ('final.mp4', *SIDECARS)]
    if any(path.is_symlink() for path in [root, *sources]):
        raise OSError('Unexpected symbolic link in render export')
    if any(not path.is_file() for path in sources) or sources[0].stat().st_size == 0:
        raise OSError('Render export is incomplete')
    subtitles = captions.encode('utf-8')
    estimate = sources[0].stat().st_size + sum(path.stat().st_size for path in sources) + len(subtitles) + ALLOCATION_MARGIN
    if estimate > VERSION_BYTES:
        raise ExportLimit('Saved render exceeds the per-version storage limit')
    # Serialize admissions across all projects; simultaneous renders cannot reserve the same bytes.
    with writer_lock(project.parent / '.render-export-store.lock', check_cancel):
        project_used = _charged_bytes(root)
        used = _store_bytes(project.parent)
        if project_used + estimate > PROJECT_BYTES or used + estimate > STORE_BYTES:
            raise ExportLimit('Saved render would exceed the project or studio storage limit')
        root.mkdir(mode=0o700, exist_ok=True)
        # The writer lock serializes this allocation and its atomic directory commit.
        order = max((value for value, _ in _ordered_versions(root)), default=0) + 1
        version = uuid4().hex
        with tempfile.TemporaryDirectory(prefix='.pending-', dir=root) as pending:
            staged = Path(pending) / version
            staged.mkdir(mode=0o700)
            (staged / ORDER_FILE).write_text(str(order), encoding='ascii')
            shutil.copyfile(sources[0], staged / 'final.mp4')
            with ZipFile(staged / 'export.zip', 'w', ZIP_STORED) as bundle:
                bundle.write(staged / 'final.mp4', 'final.mp4')
                for path in sources[1:]:
                    bundle.write(path, path.name)
                if subtitles:
                    bundle.writestr('captions.srt', subtitles)
            # Defensive second check for unusual filesystem allocation, before exposing either file.
            allocated = _charged_bytes(Path(pending))
            if allocated > VERSION_BYTES or _charged_bytes(root) > PROJECT_BYTES or _store_bytes(project.parent) > STORE_BYTES:
                raise ExportLimit('Saved render allocation exceeds the storage limit')
            check_cancel()
            staged.rename(root / version)
    return version


def artifact(project: Path, version: str, name: str) -> Path | None:
    if not VERSION.fullmatch(version) or name not in FILES:
        return None
    root = project / DIRECTORY
    release = root / version
    files = [release / item for item in FILES]
    if root.is_symlink() or release.is_symlink() or not all(p.is_file() and not p.is_symlink() for p in files):
        return None
    return release / name


def recent(project: Path, limit: int = 5) -> list[str]:
    try:
        entries = _ordered_versions(project / DIRECTORY)
        return [name for _, name in sorted(entries, reverse=True)
                if artifact(project, name, 'final.mp4')][:limit]
    except OSError:
        return []
