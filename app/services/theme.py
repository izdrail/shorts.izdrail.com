"""User-changeable colours: one palette for the Studio UI, one for the rendered video.

Colours are validated as #rgb or #rrggbb and never reach HTML/CSS unvalidated. Video palettes override keys of the
style profile palette (bg_top, bg_bottom, panel, cream, gold, gold_dim, frame_line); the rest stay as in the profile."""
from __future__ import annotations
import re

HEX = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")

VIDEO_KEYS = ["bg_top", "bg_bottom", "panel", "cream", "gold", "gold_dim", "frame_line"]
# Default Studio look: the navy/violet palette shared with funding.izdrail.com. Accent is violet-400 (#a78bfa):
# it keeps >= 4.5:1 contrast on --bg/--panel for text roles and >= 4.5:1 under dark --ongold text on buttons.
UI_KEYS = {"bg": "#0f172a", "panel": "#151d38", "ink": "#e2e8f0", "gold": "#a78bfa", "mut": "#94a3b8", "line": "#27314f"}

PRESETS: dict[str, dict[str, str]] = {
    "royal": {"bg_top": "#480d1a", "bg_bottom": "#28040e", "panel": "#480d1a", "cream": "#f5efe6", "gold": "#c9a24b",
              "gold_dim": "#8e6f2f", "frame_line": "#b8923f"},
    "midnight": {"bg_top": "#10224a", "bg_bottom": "#060d22", "panel": "#10224a", "cream": "#eef3ff", "gold": "#6cb4ff",
                 "gold_dim": "#3a78b8", "frame_line": "#5aa0e6"},
    "forest": {"bg_top": "#0f3a2a", "bg_bottom": "#06190f", "panel": "#0f3a2a", "cream": "#f1f5ea", "gold": "#d3b85a",
               "gold_dim": "#8a7a35", "frame_line": "#c0a64a"},
    "mono": {"bg_top": "#2a2a2a", "bg_bottom": "#0d0d0d", "panel": "#2a2a2a", "cream": "#f4f4f4", "gold": "#e8e8e8",
             "gold_dim": "#9a9a9a", "frame_line": "#cfcfcf"},
}


def valid_hex(v: str) -> str:
    v = (v or "").strip()
    if not HEX.match(v):
        raise ValueError(f"not a hex colour: {v[:20]!r}")
    return v.lower()


def clean_palette(raw: dict[str, str] | None, allowed: list[str] | None = None) -> dict[str, str]:
    out = {}
    for k, v in (raw or {}).items():
        if allowed is not None and k not in allowed:
            raise ValueError(f"unknown palette key: {k[:30]!r}")
        out[k] = valid_hex(v)
    return out


def resolve_video_palette(base: dict[str, str], preset: str = "", overrides: dict[str, str] | None = None) -> dict[str, str]:
    p = dict(base)
    if preset:
        if preset not in PRESETS:
            raise ValueError(f"unknown preset: {preset[:30]!r}")
        p.update(PRESETS[preset])
    p.update(clean_palette(overrides, VIDEO_KEYS))
    return p


def contrast(a: str, b: str) -> float:
    """WCAG contrast ratio between two hex colours."""
    def lum(h: str) -> float:
        h = h.lstrip("#")
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        ch = []
        for i in (0, 2, 4):
            c = int(h[i:i + 2], 16) / 255
            ch.append(c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4)
        return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2]
    la, lb = sorted((lum(a), lum(b)), reverse=True)
    return round((la + 0.05) / (lb + 0.05), 2)


def video_warnings(p: dict[str, str]) -> list[str]:
    w = []
    for fg, bg in (("cream", "bg_top"), ("gold", "bg_bottom")):
        if fg in p and bg in p and contrast(p[fg], p[bg]) < 4.5:
            w.append(f"{fg} on {bg} contrast is {contrast(p[fg], p[bg])}:1 (below 4.5:1), text may be hard to read")
    return w


def ui_theme(saved: dict | None) -> dict[str, str]:
    t = dict(UI_KEYS)
    for k, v in (saved or {}).items():
        if k in UI_KEYS and isinstance(v, str) and HEX.match(v):
            t[k] = v.lower()
    return t


def theme_css(t: dict[str, str]) -> str:
    return ":root{" + ";".join(f"--{k}:{v}" for k, v in t.items()) + "}\n"
