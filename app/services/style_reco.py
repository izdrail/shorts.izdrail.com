"""Tone-aware look recommendations and reproducible randomness for video styles.

A "look" is a video style plus a palette (theme preset) plus a transition set. Today the registry has few styles, so most of the
variety comes from palette and transitions; as styles are added, their `tones` tags in styles/registry.json steer the pick.

classify_tone() asks the language model for the tone of the script as strict JSON from a fixed list and falls back to a keyword
and punctuation heuristic, so a missing or slow model never blocks the chat. recommend() returns up to three looks (the script's
tone first, then its neighbours). surprise() picks one of them at random with a seed, so a render can be reproduced.
"""
from __future__ import annotations
import json
import random
import re
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass

from app.services.script.llm import ask
from app.services.styles import DEFAULT_STYLE, StyleEntry

# tone -> look ingredients. Palettes are theme presets (royal | midnight | forest | mono); transitions are builder.TRANSITIONS keys.
TONES: dict[str, dict] = {
    "news": {"label": "serious / news", "palette": "royal", "transitions": ["gold_edge_slide", "fade"],
             "words": "breaking report official government market economy police court election policy announced investigation"},
    "hype": {"label": "energetic / hype", "palette": "midnight", "transitions": ["zoom_in", "wipe_up", "slide_left"],
             "words": "insane crazy epic massive huge wow unbelievable fastest best ever now go win amazing incredible"},
    "calm": {"label": "calm / educational", "palette": "forest", "transitions": ["fade", "circle"],
             "words": "learn explain nature gently simple understand because science history how why habit health sleep"},
    "story": {"label": "emotional / storytelling", "palette": "royal", "transitions": ["fade", "slide_right"],
              "words": "she he once remember family love lost grew mother father years later story heart dream"},
    "playful": {"label": "playful / funny", "palette": "forest", "transitions": ["slide_left", "circle", "wipe_down"],
                "words": "funny lol joke silly imagine goat cat dog prank fun weird hilarious kids"},
    "techy": {"label": "techy / futuristic", "palette": "midnight", "transitions": ["wipe_up", "wipe_down", "slide_right"],
              "words": "ai software code data app robot internet cyber future quantum chip algorithm startup"},
    "dramatic": {"label": "dramatic / mystery", "palette": "mono", "transitions": ["fade", "zoom_in", "wipe_down"],
                 "words": "secret dark mystery shadow war disappeared unknown truth danger silence night killer"},
}
# after the script's own tone, the two nearest moods fill the other slots
NEIGHBOURS = {"news": ("story", "techy"), "hype": ("playful", "techy"), "calm": ("story", "news"), "story": ("calm", "dramatic"),
              "playful": ("hype", "calm"), "techy": ("news", "hype"), "dramatic": ("story", "news")}
WEIGHTS = (0.5, 0.3, 0.2)   # surprise(): chance of each recommendation, best fit first


@dataclass(frozen=True)
class ToneResult:
    tone: str
    confidence: float
    reason: str
    source: str   # "ai" or "rules"


@dataclass(frozen=True)
class Look:
    style: str
    palette: str
    transitions: tuple[str, ...]
    tone: str
    label: str
    reason: str

    def args(self) -> dict:
        return {"style": self.style, "preset": self.palette, "transitions": list(self.transitions), "tone": self.tone}

    def describe(self) -> str:
        tr = " + ".join(t.replace("_", " ") for t in self.transitions)
        name = self.style.replace("-", " ").removesuffix(" style")
        cols = f"{self.palette} colours" if self.palette else "its own colours"
        return f"{self.label}: {name} style, {cols}, {tr} transitions"


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z']+", text.lower())


def heuristic_tone(text: str) -> ToneResult:
    """Keyword and punctuation scoring. Deterministic, no model needed."""
    ws = _words(text)
    bag = set(ws)
    scores = {k: float(sum(1 for w in v["words"].split() if w in bag)) for k, v in TONES.items()}
    scores["hype"] += min(3, text.count("!")) * 0.7
    scores["calm"] += 0.5 if text.count("?") else 0.0
    if len(ws) and sum(1 for w in ws if w in ("i", "my", "me", "we")) / len(ws) > 0.06:
        scores["story"] += 1.0
    best = max(scores, key=lambda k: (scores[k], k == "news"))   # ties go to the neutral news look
    top = scores[best]
    conf = round(min(0.9, 0.3 + 0.15 * top), 2) if top else 0.2
    reason = f"keywords in the script point to a {TONES[best]['label']} tone" if top else "no strong tone cues, so a neutral news look"
    return ToneResult(best if top else "news", conf, reason, "rules")


def _prompt(text: str) -> str:
    keys = ", ".join(TONES)
    return ("Classify the overall tone of this short video script. Choose exactly one tone from: " + keys + ". "
            'Reply with JSON only: {"tone": "<one of the tones>", "confidence": <0 to 1>, "reason": "<at most 12 words>"}.\n'
            "Script:\n" + text[:1500])


def _clean_reason(s: object) -> str:
    return " ".join(str(s or "").split())[:90].strip(" .") or "matches the script's mood"


def classify_tone(text: str, llm=None, timeout: float = 15.0) -> ToneResult:
    text = (text or "").strip()
    if llm is not None and text:
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            raw = pool.submit(ask, llm, _prompt(text), json_mode=True, num_predict=600).result(timeout=timeout)
            data = json.loads(raw[raw.find("{"): raw.rfind("}") + 1])
            tone = str(data.get("tone", "")).strip().lower()
            if tone in TONES:
                conf = max(0.0, min(1.0, float(data.get("confidence", 0.6))))
                return ToneResult(tone, round(conf, 2), _clean_reason(data.get("reason")), "ai")
        except (FutureTimeout, Exception):  # noqa: BLE001 - any model problem falls back to the rules
            pass
        finally:
            pool.shutdown(wait=False)
    return heuristic_tone(text)


def candidates(tone: str, entries: list[StyleEntry]) -> list[str]:
    """Styles tagged with the tone, best fit (tone listed first in the tags) first, registry order breaking ties."""
    tagged = [(e.tones.index(tone), i, e.id) for i, e in enumerate(entries) if tone in (getattr(e, "tones", None) or [])]
    ids = [x[2] for x in sorted(tagged)]
    if not ids:
        ids = [DEFAULT_STYLE] if any(e.id == DEFAULT_STYLE for e in entries) or not entries else [entries[0].id]
    return ids


def _palette_for(style: str, tone: str) -> str:
    """The tone palette recolours only the reference style; every other style keeps the colours it was designed with."""
    return TONES[tone]["palette"] if style == DEFAULT_STYLE else ""


def look_for(tone: str, entries: list[StyleEntry], reason: str = "", avoid: set[str] | None = None) -> Look:
    t = TONES[tone]
    ids = candidates(tone, entries)
    style = next((i for i in ids if not avoid or i not in avoid), ids[0])
    return Look(style, _palette_for(style, tone), tuple(t["transitions"]), tone, t["label"], reason)


def recommend(text: str, entries: list[StyleEntry], llm=None, n: int = 3, tone: ToneResult | None = None) -> tuple[ToneResult, list[Look]]:
    tr = tone or classify_tone(text, llm)
    looks = [look_for(tr.tone, entries, tr.reason)]
    for nb in NEIGHBOURS[tr.tone]:
        looks.append(look_for(nb, entries, f"a nearby mood to {TONES[tr.tone]['label']}", avoid={lk.style for lk in looks}))
    uniq, seen = [], set()
    for lk in looks:
        key = (lk.style, lk.palette, lk.transitions)
        if key not in seen:
            seen.add(key)
            uniq.append(lk)
    return tr, uniq[:max(1, n)]


def surprise(looks: list[Look], seed: int, entries: list[StyleEntry] | None = None) -> Look:
    """A seeded random pick among the recommendations (best fit most likely) with the transition order shuffled, so it can be reproduced."""
    rng = random.Random(seed)
    w = WEIGHTS[:len(looks)]
    pick = rng.choices(looks, weights=w, k=1)[0]
    order = list(pick.transitions)
    rng.shuffle(order)
    style, palette = pick.style, pick.palette
    if entries:  # any style tagged with this tone is fair game, so each surprise can land on a different design
        style = rng.choice(candidates(pick.tone, entries))
        palette = _palette_for(style, pick.tone)
    return Look(style, palette, tuple(order), pick.tone, pick.label, pick.reason)


def apply_transitions(n_scenes: int, transitions: list[str]) -> list[str]:
    """One transition per scene, cycling the look's set (the last scene has no outgoing cut, so its value is harmless)."""
    return [transitions[i % len(transitions)] for i in range(n_scenes)] if transitions else []
