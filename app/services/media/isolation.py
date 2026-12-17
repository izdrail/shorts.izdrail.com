"""Project-scoped scene asset storage for trusted integrations."""
from __future__ import annotations

from copy import copy
from pathlib import Path

from app.database.db import Database
from app.schemas.models import MediaChoice
from app.services.voice.piper_catalog import PIPER_VOICES
from app.services.media.discovery import MediaDiscovery
from app.services.media.library import MediaLibrary


def scoped_discovery(pdir: Path, imagegen) -> MediaDiscovery:
    lib = MediaLibrary(Database(pdir / "scene-assets.db"), pdir / "scene-assets")
    discovery = MediaDiscovery(imagegen.s, lib, providers=None)  # only the configured AI backend, not stock/source URL downloads
    discovery.dl_dir = pdir / "tmp" / "scene-fetch"
    discovery.dl_dir.mkdir(parents=True, exist_ok=True)
    # Keep heavy inference resources, but isolate the offline model selection and remote attribution.
    discovery.generator = copy(imagegen)
    discovery.generator.backends = [copy(b) if b.name in ("offline", "remote") else b for b in imagegen.backends]
    discovery.generator.lib = lib
    discovery.generator.output_cache_dir = discovery.dl_dir
    return discovery


def owns_asset(discovery: MediaDiscovery, choice: MediaChoice) -> bool:
    row = discovery.lib.get(choice.asset_id)
    if not row or not row['path'] or not choice.path:
        return False
    path = Path(choice.path).resolve()
    return bool(row.get("source") == "ai-generated" and path.is_relative_to(discovery.lib.root.resolve())
                and Path(row['path']).resolve() == path and path.is_file())


def public_narration(tts, engine: str, voice: str) -> bool:
    if engine == "piper":
        return voice in PIPER_VOICES
    if engine == "kokoro":
        return voice in tts.voices("kokoro")
    return False


def source_grounded_prompt(headline: str, narration: str, planned: str) -> str:
    """Anchor the illustration in the stored source headline, ahead of the scene phrasing."""
    subject = " ".join(headline.split())[:105]
    beat = " ".join(narration.split())[:68]
    framing = " ".join(planned.split())[:38]
    return f"Realistic editorial illustration of {subject}. {beat} {framing}".strip()
