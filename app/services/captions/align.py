"""Stage F: word-level timestamps. faster-whisper (local) aligned to the known narration text.
When transcription is unavailable the words are spread proportionally by character count."""
from __future__ import annotations
import difflib
import json
import re
from pathlib import Path

from app.schemas.models import WordTiming


def _norm(w: str) -> str:
    return re.sub(r"[^\w]", "", w.lower())


def proportional(text: str, start: float, end: float) -> list[WordTiming]:
    words = text.split()
    if not words:
        return []
    weights = [max(1, len(_norm(w))) + 1 for w in words]
    total, t, out = sum(weights), start, []
    for w, wt in zip(words, weights):
        d = (end - start) * wt / total
        out.append(WordTiming(word=w, start=round(t, 3), end=round(t + d, 3)))
        t += d
    return out


def align_to_text(text: str, heard: list[tuple[str, float, float]], start: float, end: float) -> list[WordTiming]:
    """Map recognised words onto the exact script words (script text always wins)."""
    words = text.split()
    if not words:
        return []
    if not heard:
        return proportional(text, start, end)
    a = [_norm(w) for w in words]
    b = [_norm(h[0]) for h in heard]
    sm = difflib.SequenceMatcher(a=a, b=b, autojunk=False)
    t_start: list[float | None] = [None] * len(words)
    t_end: list[float | None] = [None] * len(words)
    for blk in sm.get_matching_blocks():
        for k in range(blk.size):
            t_start[blk.a + k] = heard[blk.b + k][1]
            t_end[blk.a + k] = heard[blk.b + k][2]
    if sum(x is not None for x in t_start) < max(1, len(words) // 2):
        return proportional(text, start, end)
    # interpolate unmatched words between known neighbours
    i = 0
    while i < len(words):
        if t_start[i] is None:
            j = i
            while j < len(words) and t_start[j] is None:
                j += 1
            left = t_end[i - 1] if i > 0 else 0.0
            right = t_start[j] if j < len(words) else (end - start)
            span = max(0.02 * (j - i), right - left)
            for k in range(i, j):
                f0, f1 = (k - i) / (j - i), (k - i + 1) / (j - i)
                t_start[k], t_end[k] = left + span * f0, left + span * f1
            i = j
        else:
            i += 1
    out, prev = [], 0.0
    for w, s, e in zip(words, t_start, t_end):
        s = max(prev, float(s))
        e = max(s + 0.02, float(e))
        out.append(WordTiming(word=w, start=round(start + s, 3), end=round(start + e, 3)))
        prev = e
    return out


class Transcriber:
    def __init__(self, cache_dir: Path, model: str = "small.en"):
        self.cache, self.model_name, self._model = cache_dir, model, None
        self.cache.mkdir(parents=True, exist_ok=True)

    def transcribe(self, wav: Path) -> list[tuple[str, float, float]]:
        key = self.cache / f"{wav.stem}.words.json"
        if key.exists():
            return [tuple(x) for x in json.loads(key.read_text())]
        try:
            from faster_whisper import WhisperModel
            if self._model is None:
                self._model = WhisperModel(self.model_name, device="cpu", compute_type="int8")
            segs, _ = self._model.transcribe(str(wav), word_timestamps=True, language="en")
            words = [(x.word.strip(), float(x.start), float(x.end)) for s in segs for x in (s.words or [])]
        except Exception:  # noqa: BLE001 - models may be unavailable offline; fall back to proportional
            return []
        key.write_text(json.dumps(words))
        return words


def to_srt(words: list[WordTiming], max_words: int = 4, max_chars: int = 26) -> str:
    def ts(t: float) -> str:
        ms = int(round(t * 1000))
        return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"
    groups, cur = [], []
    for w in words:
        cur.append(w)
        if len(cur) >= max_words or len(" ".join(x.word for x in cur)) >= max_chars or re.search(r"[.!?]$", w.word):
            groups.append(cur)
            cur = []
    if cur:
        groups.append(cur)
    out = []
    for i, g in enumerate(groups, 1):
        out.append(f"{i}\n{ts(g[0].start)} --> {ts(g[-1].end)}\n{' '.join(x.word for x in g)}\n")
    return "\n".join(out)


def caption_groups(words: list[WordTiming], max_words: int = 4, max_chars: int = 26) -> list[list[WordTiming]]:
    groups, cur = [], []
    for w in words:
        cur.append(w)
        if len(cur) >= max_words or len(" ".join(x.word for x in cur)) >= max_chars or re.search(r"[.!?]$", w.word):
            groups.append(cur)
            cur = []
    if cur:
        groups.append(cur)
    return groups
