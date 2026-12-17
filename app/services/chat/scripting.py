"""Script edits that keep what they can: beats are dropped, never reworded, and unchanged scenes keep their assets."""
from __future__ import annotations
import re

from app.schemas.models import Beat, ScenePlan, Script


def norm(s: str) -> str:
    return re.sub(r"\W+", " ", s.lower()).strip()


def words(script: Script) -> int:
    return sum(len(t.split()) for t in script.narration)


def shorten(script: Script, factor: float) -> tuple[Script, list[str]]:
    """Drop whole beats from the tail (just before the call to action) until about `factor` of the words remain.
    The hook and the closing line stay and no sentence is rewritten. Returns the new script and the dropped beats."""
    total = words(script)
    budget = max(1, int(total * factor))
    keep = list(script.sections)
    dropped: list[str] = []
    cur = total
    while len(keep) > 1 and cur > budget:
        b = keep.pop()
        dropped.append(b.text)
        cur -= len(b.text.split())
    out = script.model_copy(update={"sections": keep})
    return out, dropped[::-1]


def replace_hook(script: Script, text: str) -> Script:
    return script.model_copy(update={"hook": text.strip()})


def append_beats(script: Script, beats: list[str]) -> Script:
    return script.model_copy(update={"sections": [*script.sections, *[Beat(text=b) for b in beats]]})


def carry_assets(old: ScenePlan | None, new: ScenePlan) -> tuple[int, int]:
    """Copy images (and per-scene edits) from the old plan onto new scenes with the same narration.
    Returns (reused, total_photo_scenes)."""
    if old is None:
        return 0, len(new.scenes)
    pool = {}
    for s in old.scenes:
        pool.setdefault(norm(s.narration), []).append(s)
    reused = 0
    for s in new.scenes:
        hit = pool.get(norm(s.narration))
        if not hit:
            continue
        o = hit.pop(0)
        if o.media is not None:
            s.media = o.media
            s.lettering_hint = o.lettering_hint
            # Keep a decision with the carried image, but verify its scene context against the new plan before use.
            s.visual_review = o.visual_review
            s.reviewed_asset_sha256 = o.reviewed_asset_sha256
            s.reviewed_visual_context = o.reviewed_visual_context
            reused += 1
        s.transition = o.transition
        if o.headline:
            s.headline, s.kicker = o.headline, o.kicker
        if o.ai_prompt:
            s.ai_prompt = o.ai_prompt
    return reused, len(new.scenes)
