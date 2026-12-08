"""Stage C: scene planning. Beats, not sentences. Uses the style profile for pacing and layout."""
from __future__ import annotations
import re

from app.schemas.models import Animation, LayoutType, Scene, ScenePlan, Script, StyleProfile
from app.services.planning import keywords as kw
from app.services.script.generator import split_sentences

WPM = 124.0
PREROLL = 0.30      # a scene starts this long before its first spoken word (reference: cut lands in the pause)


def est_seconds(text: str, wpm: float = WPM) -> float:
    return len(text.split()) / wpm * 60 + 0.35


def _split_long(sent: str, hi: float) -> list[str]:
    """Split a sentence that would run past the maximum shot length at its clause break (', and' / ';' / ', but')."""
    if est_seconds(sent) <= hi * 1.1:
        return [sent]
    best = None
    for m in re.finditer(r",\s+(?=(?:and|but|while|so)\b)|;\s+", sent):
        a, b = sent[:m.end()].strip(), sent[m.end():].strip()
        if len(a.split()) >= 5 and len(b.split()) >= 4:
            bal = abs(est_seconds(a) - est_seconds(b))
            if best is None or bal < best[0]:
                best = (bal, a, b)
    return [best[1], best[2]] if best else [sent]


def _beats(script: Script, lo: float, hi: float) -> list[str]:
    """Group the middle narration into beats within [lo, hi] seconds (estimated)."""
    units: list[str] = []
    for sec in script.sections:
        for sent in (split_sentences(sec.text) or [sec.text]):
            units.extend(_split_long(sent, hi))
    beats: list[str] = []
    cur = ""
    for u in units:
        if cur and est_seconds(cur + " " + u) > hi:
            beats.append(cur)
            cur = u
        elif cur and est_seconds(cur) < lo:
            cur = cur + " " + u
        else:
            if cur:
                beats.append(cur)
            cur = u
    if cur:
        beats.append(cur)
    # absorb a trailing too-short beat into the previous one when it still fits
    if len(beats) > 1 and est_seconds(beats[-1]) < lo * 0.7 and est_seconds(beats[-2] + " " + beats[-1]) <= hi * 1.15:
        beats[-2] = beats[-2] + " " + beats[-1]
        beats.pop()
    return _cap_beats(beats)


SHORT_SCRIPT_WORDS = 30   # the cap only applies to very short scripts
WORDS_PER_BEAT = 10   # a short script is not cut into more scenes than it has words for (about one beat per 8-10 words)


def _cap_beats(beats: list[str]) -> list[str]:
    """A very short script made too many scenes (about 15 words gave 4 photo beats). Merge the neighbouring pair with the fewest
    words until there is at most one beat per WORDS_PER_BEAT words (and never fewer than one)."""
    words = sum(len(b.split()) for b in beats)
    if words > SHORT_SCRIPT_WORDS:
        return beats   # normal scripts keep their natural beats (an "add a scene" edit must grow the count)
    cap = max(1, -(-words // WORDS_PER_BEAT))
    out = list(beats)
    while len(out) > cap and len(out) > 1:
        i = min(range(len(out) - 1), key=lambda k: len(out[k].split()) + len(out[k + 1].split()))
        out[i:i + 2] = [out[i] + " " + out[i + 1]]
    return out


_DANGLING_TITLE_ENDS = {"a", "an", "the", "of", "in", "on", "at", "for", "with", "and", "or", "but", "to",
                        "about", "over", "across", "your", "our", "their", "its", "my", "this", "these", "those"}


def card_title(title: str, max_words: int = 9, max_chars: int = 48) -> str:
    """The project's own title for the big title card. Whole titles up to `max_words` are kept - the title
    layout wraps and scales them - so normal titles never cut mid-phrase ("3 Facts About British Rainy
    Weather" stays whole). Only a genuinely long title shortens, and then at a word boundary, never a
    dangling function word."""
    words = re.sub(r"[\s]+", " ", title.strip()).split()
    if len(words) <= max_words:
        return " ".join(words).rstrip(".")
    out: list[str] = []
    for w in words:
        if out and (len(out) >= max_words or len(" ".join([*out, w])) > max_chars):
            break
        out.append(w)
    while len(out) > 2 and out[-1].lower().strip(",.;:") in _DANGLING_TITLE_ENDS:
        out.pop()
    return " ".join(out).strip(" .,;:!?-\u2013\u2014\"'") or title.strip()


def plan_scenes(script: Script, style: StyleProfile, series_title: str = "Weekly Brief",
                visual_hints: dict[str, str] | None = None) -> ScenePlan:
    lo, hi = style.pacing.get("target_shot_s", [3.1, 7.2])
    beats = _beats(script, lo, hi)
    hints = {}
    for sec in script.sections:
        hints[sec.text] = sec.visual
    scenes: list[Scene] = []
    t = 0.0
    n_photo = len(beats)

    def add(layout: LayoutType, text: str, **kwargs):
        nonlocal t
        d = est_seconds(text)
        s = Scene(id=f"s{len(scenes) + 1:02d}", index=len(scenes), start=round(t, 3), end=round(t + d, 3),
                  layout=layout, narration=text, **kwargs)
        scenes.append(s)
        t = s.end

    # A series title (the brand) wins when one is set. With none, the cards carry the project's own title and no invented kicker.
    head = series_title.strip() or card_title(script.title)
    add(LayoutType.title, script.hook, headline=head, kicker=script.title if series_title.strip() else "",
        keywords=kw.extract_keywords(script.hook), animation=Animation(photo_drift=False),
        transition="none", visual_description="title card, no media")
    last_stat = -2
    for i, b in enumerate(beats):
        ents = kw.extract_entities(b)
        keys = kw.extract_keywords(b)
        hint = next((v for k, v in hints.items() if k and (k in b or b in k) and v), "")
        if not hint:
            for k, v in hints.items():
                if v and set(kw.extract_keywords(k, 8)) & set(keys):
                    hint = v
                    break
        topic = kw.topic_terms(script.title)
        query = hint or " ".join(dict.fromkeys([*topic[:2], *(w.lower() for w in ents[:1]), *keys[:2]]))
        stat = kw.extract_stat(b) if i - last_stat > 1 else None
        layout = LayoutType.stat if stat else LayoutType.photo_headline
        if stat:
            last_stat = i
        add(layout, b, headline=kw.headline_from(b),
            kicker=(f"{series_title.upper()} \u00b7 " if series_title.strip() else "") + f"{i + 1} OF {n_photo}",
            keywords=keys, entities=ents, search_query=query,
            visual_description=hint or f"photo that shows: {query}",
            ai_prompt=kw.image_prompt(script.title, b, ents, index=i), topic_terms=topic,
            emphasis_words=[w for w in (ents[:1] or keys[:1])],
            stat_value=stat[0] if stat else "", stat_label=stat[1] if stat else "",
            sfx="whoosh")
    # An approved (pasted) script is spoken verbatim: never invent a closing line for it.
    cta = script.cta or ("" if script.approved else "That's all for now.")
    if cta:
        add(LayoutType.outro, cta, headline=head, kicker=cta, transition="auto", sfx="whoosh",
            animation=Animation(photo_drift=False))
    return ScenePlan(duration=round(t, 3), style=style.name, scenes=scenes)


def _hold(s) -> float:
    """Shortest time a headline can stay up and still be read (0.5 s + 0.3 s a word, plus a little margin)."""
    return 0.5 + 0.3 * len(s.headline.split())


def _min_hold(plan: ScenePlan, max_pull: float = 1.0) -> None:
    """A beat that is spoken quickly leaves its card on screen too briefly. Start it earlier, taking time only from the
    previous scene's spare time (never below that scene's own minimum), so no scene boundary after it moves."""
    sc = plan.scenes
    for i in range(len(sc) - 2, 0, -1):
        s, prev = sc[i], sc[i - 1]
        if s.layout.value not in ("photo_headline", "stat"):
            continue
        need = _hold(s) - (sc[i + 1].start - s.start)
        if need <= 0:
            continue
        spare = (s.start - prev.start) - (_hold(prev) if prev.layout.value in ("photo_headline", "stat") else 1.0)
        pull = min(need, max_pull, max(0.0, spare))
        if pull > 0:
            s.start = round(s.start - pull, 3)
            prev.end = s.start
            s.end = sc[i + 1].start


def retime(plan: ScenePlan, beat_audio: list[tuple[float, float]], tail: float = 1.7) -> ScenePlan:
    """Re-time scenes from real narration. beat_audio[i] = (speech_start, speech_end) of scene i.
    Scene i begins PREROLL before its speech (title begins at 0); it ends where the next begins;
    the last scene holds `tail` seconds after speech."""
    if len(beat_audio) != len(plan.scenes):
        raise ValueError("beat_audio length must equal scene count")
    n = len(plan.scenes)
    for i, s in enumerate(plan.scenes):
        s.start = 0.0 if i == 0 else round(max(0.0, beat_audio[i][0] - PREROLL), 3)
    for i, s in enumerate(plan.scenes):
        s.end = round(plan.scenes[i + 1].start, 3) if i + 1 < n else round(beat_audio[i][1] + tail, 3)
        if s.end <= s.start:
            s.end = round(s.start + 0.5, 3)
    _min_hold(plan)
    plan.duration = plan.scenes[-1].end
    return ScenePlan.model_validate(plan.model_dump())
