# Video styles

`styles/registry.json` is the catalogue (id, name, description, category, family, tones, defaults).
A style is `styles/<id>.json` (a StyleProfile: canvas, palette, typography, layouts, motion, plus a `look` block read by its family templates).

A **family** is a set of templates shared by several styles: `hyperframes/families/<family>/{templates,components}`.
Template lookup order: `hyperframes/styles/<id>/` (per-style override), then the family, then the shared `hyperframes/templates/`.
The reference style has no family and renders exactly as before.

Families: poster (social/bold), cinema (letterboxed), news (lower thirds + ticker), neon (HUD, glow, glitch, VHS), terminal (typed text), editorial (magazine, minimal, cards, waveform).

Add a style: copy a styles/<id>.json, change palette/typography/look, add a registry entry with `family` and `tones` (see `style_reco.TONES`), run `python -m app.cli previews <id> --render` on the render host.
Tones make the style show up in "recommend a style" and "surprise me with a new look".
