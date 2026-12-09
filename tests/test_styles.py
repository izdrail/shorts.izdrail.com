"""Style registry, per-style template overrides and the canonical preview sample (batch 84)."""
import json
import shutil
import struct
import wave
from pathlib import Path

import pytest
from PIL import Image

from app.schemas.models import LayoutType, StyleProfile
from app.services.hyperframes.builder import HyperframesBuilder
from app.services.pipeline import load_style
from app.services.styles import (CATEGORIES, DEFAULT_STYLE, canonical_sample, load_registry,
                                 style_ids, validate_registry)

ROOT = Path(__file__).resolve().parents[1]


def test_registry_is_sound():
    assert validate_registry(ROOT) == []
    ids = style_ids(ROOT)
    assert DEFAULT_STYLE in ids
    assert len(ids) == len(set(ids))
    for e in load_registry(ROOT):
        assert e.category in CATEGORIES
        assert e.name and e.description
        StyleProfile.model_validate(json.loads((ROOT / f"styles/{e.id}.json").read_text()))


def test_default_style_loads(settings):
    s = load_style(settings, DEFAULT_STYLE)
    assert s.palette["gold"]


def test_unknown_style_error_lists_registered_ids(settings):
    with pytest.raises(ValueError) as exc:
        load_style(settings, "no-such-style")
    assert "no-such-style" in str(exc.value)
    assert DEFAULT_STYLE in str(exc.value)


def test_style_override_wins_over_shared_templates(tmp_path, style):
    root = tmp_path / "hf"
    shutil.copytree(ROOT / "hyperframes" / "templates", root / "templates")
    shutil.copytree(ROOT / "hyperframes" / "components", root / "components")
    ovr = root / "styles" / "test-look" / "templates"
    ovr.mkdir(parents=True)
    (ovr / "scene_title.html.j2").write_text("OVERRIDDEN TITLE {{ series }}")
    b = HyperframesBuilder(style, hf_templates=root, style_id="test-look")
    assert b.env.get_template("scene_title.html.j2").render(series="X") == "OVERRIDDEN TITLE X"
    # templates the style does not override still resolve from the shared dir
    _, filename, _ = b.env.loader.get_source(b.env, "scene_photo.html.j2")
    assert filename == str(root / "templates" / "scene_photo.html.j2")


def test_reference_style_resolves_shared_templates_unchanged(style):
    # the fallback path with an explicit style_id must resolve the very same shared files
    b = HyperframesBuilder(style, style_id=DEFAULT_STYLE)
    for name in ("scene_title.html.j2", "scene_photo.html.j2", "scene_outro.html.j2", "captions.html.j2"):
        _, filename, _ = b.env.loader.get_source(b.env, name)
        assert filename == str(ROOT / "hyperframes" / "templates" / name)
    _, base_css, _ = b.env.loader.get_source(b.env, "base.css.j2")
    assert base_css == str(ROOT / "hyperframes" / "components" / "base.css.j2")


def test_canonical_sample_covers_every_layout():
    script, plan = canonical_sample(DEFAULT_STYLE)
    assert {sc.layout for sc in plan.scenes} == set(LayoutType)
    assert abs(plan.duration - plan.scenes[-1].end) < 0.05
    assert script.title and script.narration
    for sc in plan.scenes:
        if sc.layout in (LayoutType.photo_headline, LayoutType.stat):
            assert sc.media is not None


def test_reference_style_builds_full_project_through_new_path(tmp_path, style):
    script, plan = canonical_sample(DEFAULT_STYLE)
    media = tmp_path / "m.jpg"
    Image.new("RGB", (1080, 1350), "#333333").save(media, "JPEG")
    for sc in plan.scenes:
        if sc.media:
            sc.media.path = str(media)
    voice = tmp_path / "v.wav"
    with wave.open(str(voice), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(22050)
        w.writeframes(b"".join(struct.pack("<h", 0) for _ in range(22050 * 2)))
    b = HyperframesBuilder(style, style_id=DEFAULT_STYLE)
    hf = b.build(tmp_path / "proj", plan, script, voice_wav=voice, cache_dir=tmp_path / "cache",
                 music=False, sfx=False, captions=True, series="Style Preview")
    comps = sorted(p.name for p in (hf / "compositions").glob("*.html"))
    assert comps == ["captions.html", "s00.html", "s01.html", "s02.html", "s03.html"]
    assert (hf / "index.html").exists()
    assert (hf / "hyperframes.json").exists()


# ---- style packs: every registered style builds through the shared pipeline ----
import re as _re

_NEW_STYLES = [e.id for e in load_registry(ROOT) if e.id != DEFAULT_STYLE]
_LOOK_KEYS = {
    "poster": {"display_font", "body_font", "display_weight", "case", "tracking", "radius", "accent2", "caption_px"},
    "cinema": {"display_font", "body_font", "display_weight", "case", "tracking", "bar_px", "grain", "caption_px"},
    "news": {"display_font", "body_font", "display_weight", "case", "tracking", "accent2", "on_accent", "on_accent2", "live_label", "caption_px", "ticker"},
    "neon": {"display_font", "body_font", "display_weight", "case", "tracking", "fx", "accent2", "scan", "grain", "tint", "prefix", "caption_px"},
    "terminal": {"display_font", "body_font", "display_weight", "radius", "accent2", "scan", "prefix", "caption_px"},
    "editorial": {"display_font", "body_font", "display_weight", "case", "tracking", "radius", "bg_angle", "folio", "mono_photo", "waveform", "caption_px"},
}


def test_style_packs_cover_the_brief():
    entries = {e.id: e for e in load_registry(ROOT)}
    assert len(entries) >= 26  # reference + 25 new
    assert {e.category for e in entries.values()} == set(CATEGORIES)
    for e in entries.values():
        if e.id != DEFAULT_STYLE:
            assert e.family in _LOOK_KEYS, e.id
            assert e.tones, f"{e.id} must carry tone tags so the recommender can pick it"
            assert (ROOT / "hyperframes" / "families" / e.family / "templates" / "scene_photo.html.j2").exists()
            look = json.loads((ROOT / f"styles/{e.id}.json").read_text())["look"]
            assert _LOOK_KEYS[e.family] <= set(look), (e.id, _LOOK_KEYS[e.family] - set(look))


@pytest.mark.parametrize("sid", _NEW_STYLES)
def test_each_new_style_builds_all_layouts(tmp_path, settings, sid):
    style = load_style(settings, sid)
    script, plan = canonical_sample(sid)
    media = tmp_path / "m.jpg"
    Image.new("RGB", (1080, 1350), "#445566").save(media, "JPEG")
    for sc in plan.scenes:
        if sc.media:
            sc.media.path = str(media)
    voice = tmp_path / "v.wav"
    with wave.open(str(voice), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(22050)
        w.writeframes(b"\0\0" * 22050 * 2)
    hf = HyperframesBuilder(style, style_id=sid).build(tmp_path / "p", plan, script, voice_wav=voice, cache_dir=tmp_path / "c",
                                                       music=False, sfx=False, captions=True, series="Style Preview")
    comps = sorted(p.name for p in (hf / "compositions").glob("*.html"))
    assert comps == ["captions.html", "s00.html", "s01.html", "s02.html", "s03.html"]
    for p in (hf / "compositions").glob("*.html"):
        html = p.read_text()
        assert "__timelines" in html and "{{" not in html and "{%" not in html


def test_family_templates_differ_between_families():
    seen = set()
    for e in load_registry(ROOT):
        if e.family:
            seen.add(e.family)
    assert len(seen) >= 6
    bodies = {f: (ROOT / "hyperframes/families" / f / "templates/scene_photo.html.j2").read_text() for f in seen}
    assert len(set(bodies.values())) == len(seen)


def test_reference_style_has_no_family():
    assert [e.family for e in load_registry(ROOT) if e.id == DEFAULT_STYLE] == [""]


def _top_level_css_problems(css: str) -> list[str]:
    import re
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)  # comments
    css = re.sub(r"\{\{.*?\}\}", "0", css)  # jinja values
    problems, depth, buf = [], 0, ""
    for ch in css:
        if ch == "{":
            if depth == 0 and (";" in buf or not buf.strip() or re.search(r"[A-Za-z]{3,} [A-Za-z]{3,} [A-Za-z]{3,}", buf)):
                problems.append(buf.strip()[:80])
            depth += 1
            buf = ""
        elif ch == "}":
            depth -= 1
            buf = ""
        elif depth == 0:
            buf += ch
    if depth != 0:
        problems.append("unbalanced braces")
    if buf.strip():
        problems.append("trailing text: " + buf.strip()[:80])
    return problems


def test_base_css_template_has_no_bare_text_outside_comments():
    """The fonts-bake note once sat outside its comment and hyperframes check failed with 'Unknown word Google'."""
    src = (ROOT / "hyperframes" / "components" / "base.css.j2").read_text()
    assert _top_level_css_problems(src) == []
    assert "fonts-bake-start" in src and "fonts-bake-end" in src
    assert _top_level_css_problems("/* a */ Google Fonts baked in; x\n#r { a:b; }") != []
