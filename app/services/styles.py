"""Style registry: the catalogue of video styles a short can be rendered in.

A style is a StyleProfile JSON in styles/<id>.json plus optional HyperFrames template
overrides in hyperframes/styles/<id>/{templates,components}. The registry
(styles/registry.json) is the catalogue the UI and chat browse: id, name, description,
category, preview assets, defaults and capabilities."""
from __future__ import annotations
import json
from pathlib import Path

from pydantic import BaseModel

CATEGORIES = ("social", "cinematic", "tech", "typography", "creative")
DEFAULT_STYLE = "reference-style"


class StyleEntry(BaseModel):
    id: str
    name: str
    description: str = ""
    category: str = "cinematic"
    thumbnail: str = ""       # path served by the gallery, e.g. styles/previews/<id>.jpg
    sample_video: str = ""    # e.g. styles/previews/<id>.mp4
    defaults: dict = {}
    options: list[str] = []        # customisation knobs the style supports
    capabilities: dict = {}        # e.g. caption modes and layouts the style implements
    family: str = ""               # layout family (hyperframes/families/<family>) the style renders with; "" = shared templates
    tones: list[str] = []          # tone tags (see style_reco.TONES) this style suits; steers the recommendations


def _roots(root: Path | None) -> list[Path]:
    out = []
    if root:
        out.append(Path(root))
    out.append(Path(__file__).resolve().parents[2])  # the repository checkout
    return out


def _find(root: Path | None, rel: str) -> Path | None:
    for base in _roots(root):
        p = base / rel
        if p.exists():
            return p
    return None


def load_registry(root: Path | None = None) -> list[StyleEntry]:
    p = _find(root, "styles/registry.json")
    if not p:
        return []
    raw = json.loads(p.read_text())
    return [StyleEntry.model_validate(e) for e in raw.get("styles", [])]


def style_ids(root: Path | None = None) -> list[str]:
    return [e.id for e in load_registry(root)]


def get_entry(root: Path | None, style_id: str) -> StyleEntry:
    for e in load_registry(root):
        if e.id == style_id:
            return e
    valid = ", ".join(style_ids(root)) or "(none)"
    raise ValueError(f"unknown style '{style_id}'; registered styles: {valid}")


def validate_registry(root: Path | None = None) -> list[str]:
    """Problems with the registry, empty when it is sound. Used by tests and doctor."""
    problems: list[str] = []
    seen: set[str] = set()
    for e in load_registry(root):
        if e.id in seen:
            problems.append(f"duplicate style id: {e.id}")
        seen.add(e.id)
        if e.category not in CATEGORIES:
            problems.append(f"{e.id}: unknown category '{e.category}'")
        if not _find(root, f"styles/{e.id}.json"):
            problems.append(f"{e.id}: styles/{e.id}.json is missing")
    if DEFAULT_STYLE not in seen:
        problems.append(f"default style '{DEFAULT_STYLE}' is not registered")
    return problems


def overrides_dir(style_id: str, hf_root: Path) -> Path:
    """Where a style's HyperFrames template overrides live (may not exist)."""
    return Path(hf_root) / "styles" / style_id


def family_dir(family: str, hf_root: Path) -> Path:
    """Templates and components shared by every style of one layout family."""
    return Path(hf_root) / "families" / family


def family_of(style_id: str, hf_root: Path | None = None) -> str:
    """The layout family a registered style renders with ('' for the shared templates or an unknown id)."""
    try:
        for e in load_registry(None):
            if e.id == style_id:
                return e.family
    except Exception:  # noqa: BLE001 - a broken registry must never stop a render
        pass
    return ""


def canonical_sample(style_name: str = ""):
    """The fixed sample short every style previews with: one scene per layout, so a
    preview shows the style's title, photo+headline, stat and outro treatment.
    Kept content-identical across styles so previews differ only by the style."""
    from app.schemas.models import Beat, LayoutType, MediaChoice, Scene, ScenePlan, Script
    script = Script(
        title="The Night Sky, Explained",
        hook="Look up: the sky is not silent.",
        sections=[Beat(text="Every star you see is a story travelling for years to reach you."),
                  Beat(text="Some of those points of light are whole galaxies, billions strong.")],
        cta="Follow for more.",
        description="A sample short used to preview video styles.",
        hashtags=["space", "shorts"])
    mk = lambda i, start, end, layout, **kw: Scene(
        id=f"s{i:02d}", index=i, start=start, end=end, layout=layout, **kw)
    scenes = [
        mk(0, 0.0, 4.0, LayoutType.title, narration=script.hook, headline="The Night Sky, Explained",
           kicker="A SHORT GUIDE", emphasis_words=["Night"]),
        mk(1, 4.0, 11.0, LayoutType.photo_headline, narration=script.sections[0].text,
           headline="Light Years In The Making", kicker="DISTANCE",
           media=MediaChoice(path="{media}", source="generated", creator="Style preview")),
        mk(2, 11.0, 18.0, LayoutType.stat, narration=script.sections[1].text,
           headline="Visible to the naked eye", kicker="SCALE", stat_value="~9,000",
           stat_label="stars visible to the naked eye",
           media=MediaChoice(path="{media}", source="generated", creator="Style preview")),
        mk(3, 18.0, 24.0, LayoutType.outro, narration="That's your sky. Follow for more.",
           headline="Follow For More"),
    ]
    plan = ScenePlan(duration=24.0, style=style_name or DEFAULT_STYLE, scenes=scenes)
    return script, plan
