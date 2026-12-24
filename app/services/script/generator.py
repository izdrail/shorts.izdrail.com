"""Stage B: script generation and review. Supplied scripts are never rewritten."""
from __future__ import annotations
import re
from collections import Counter

from app.schemas.models import Beat, GenerationRequest, Script
from app.services.script.llm import LLMProvider, LLMError, parse_json_block
from app.services.script.news_timing import NewsTiming

DEMO_TOPIC_SCRIPT = {
    "title": "The Moon in 40 Seconds",
    "hook": "Hello, and welcome to the {series}. Today: the Moon.",
    "sections": [
        {"text": "The Moon sits about 384,000 kilometres from Earth, and light takes just over a second to cross that gap.",
         "visual": "the full Moon in a dark sky"},
        {"text": "Apollo 11 landed there on the twentieth of July, 1969, and twelve people have walked on its surface in total.",
         "visual": "Apollo astronaut on the lunar surface"},
        {"text": "Gravity there is only a sixth of what we feel on Earth, so every step turns into a slow, floating bounce.",
         "visual": "astronaut walking on the Moon"},
        {"text": "And NASA's Artemis programme aims to take astronauts back.",
         "visual": "Artemis rocket launch"},
    ],
    "cta": "That's your {series}. Subscribe for more.",
    "description": "A quick tour of the Moon: distance, the Apollo landings, low gravity and Artemis.",
    "hashtags": ["#moon", "#space", "#apollo", "#artemis", "#shorts"],
}

PROMPT = """You write scripts for vertical short videos ({dur:.0f} seconds, about {words} spoken words).
Topic: {topic}
{source}
Return ONLY JSON: {{"title": str, "hook": str, "sections": [{{"text": str, "visual": str}}], "cta": str,
"description": str, "hashtags": [str]}}.
Rules: a strong one-sentence hook, 3 to 5 sections of 1 or 2 short sentences each, a visual idea per section,
one-sentence closing payoff, only claims you are certain of, no filler, no repeated sentences."""

SPEC_PROMPT = """You write scripts for vertical short videos from a brief.
Brief (JSON, empty fields are yours to decide):
{spec}
Length: about {dur:.0f} seconds, about {words} spoken words in total.
{source}
Return ONLY JSON: {{"title": str, "hook": str, "sections": [{{"text": str, "visual": str}}], "cta": str,
"description": str, "hashtags": [str]}}.
Rules: "hook" is ONE strong opening line that follows hook_style (stat = a surprising figure, question = a question the viewer wants answered,
bold = a bold claim, story = mid-action, contrast = what people think versus what is true). "sections" has {beats} beats, each ONE short sentence
(under 22 words), in a clear order. "visual" is a concrete image prompt for that beat (subject, setting, camera, light; no text or logos in the image).
When hook_style is a full sentence instead of a style word, that exact sentence is the "hook", word for word. "cta" is ONE closing line that follows "ending" when given. Cover every item in must_include, never mention anything in must_avoid, match tone and audience,
only claims you are certain of, no filler, no repeated sentences."""

REVIEW = """Review this short video script for factual consistency, pacing, repetition, weak openings and wording.
Return ONLY JSON: {{"notes": [str], "fixed": {{"title": str, "hook": str, "sections": [{{"text": str, "visual": str}}], "cta": str}} }}.
Keep facts you cannot verify out. {news}
Script: {script}"""


def split_sentences(text: str) -> list[str]:
    text = re.sub(r"\s+", " ", text.strip())
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'])", text)
    return [p.strip() for p in parts if p.strip()]


def script_from_text(text: str, title: str = "") -> Script:
    """Wrap an explicit user script. Sentence text is preserved verbatim; approved=True."""
    sents = split_sentences(text)
    if not sents:
        raise ValueError("script is empty")
    hook, rest = sents[0], sents[1:]
    cta = ""
    if len(rest) >= 3 and re.search(r"subscribe|follow|more", rest[-1], re.I):
        cta = rest.pop()
    sections = [Beat(text=s) for s in rest] or [Beat(text=hook)]
    if not rest:
        hook = sents[0]
        sections = []
    return Script(title=title or (hook[:60].rstrip(".") or "Untitled"), hook=hook, sections=sections, cta=cta,
                  hashtags=["#shorts"], approved=True)


def review_script(script: Script) -> list[str]:
    """Deterministic review pass: weak openings, repetition, pacing, filler. Never edits an approved script."""
    notes: list[str] = []
    weak = re.compile(r"^(so|well|um|today we|in this video|hey guys|hi guys)\b", re.I)
    if weak.search(script.hook):
        notes.append("Weak opening: starts with filler.")
    if len(script.hook.split()) > 22:
        notes.append("Hook is long (>22 words); aim for one short sentence.")
    sents = script.narration
    norm = [re.sub(r"\W+", " ", s.lower()).strip() for s in sents]
    for s, n in Counter(norm).items():
        if n and norm.count(s) > 1:
            notes.append(f"Repeated sentence: '{s[:40]}'.")
            break
    words = sum(len(s.split()) for s in sents)
    if words > 160:
        notes.append(f"Long script ({words} words); it will run beyond 75 s at reference pace.")
    if words < 25:
        notes.append(f"Very short script ({words} words).")
    for s in sents:
        if len(s.split()) > 32:
            notes.append(f"Very long sentence ({len(s.split())} words): '{s[:40]}...'.")
    fillers = re.findall(r"\b(basically|literally|very very|really really|you know)\b", " ".join(sents), re.I)
    if fillers:
        notes.append(f"Filler words: {', '.join(sorted(set(f.lower() for f in fillers)))}.")
    if not script.cta:
        notes.append("No closing call to action (optional).")
    return notes


def fit_script_to_duration(sc: Script, duration_s: float, wpm: float = 124.0) -> Script:
    """Trim trailing beats (never the hook) until the spoken script fits the requested length.
    Approved (pasted) scripts are verbatim and never touched. The LLM gets a word budget but does not
    always respect it; this pass makes duration_s binding."""
    if sc.approved:
        return sc

    def est(lines: list[str]) -> float:
        return sum(len(ln.split()) for ln in lines) / wpm * 60 + 0.35 * len(lines)

    sections = list(sc.sections)
    while len(sections) > 1:
        lines = [sc.hook, *[b.text for b in sections]] + ([sc.cta] if sc.cta else [])
        if est(lines) <= duration_s * 1.1:
            break
        sections.pop()
    if len(sections) == len(sc.sections):
        return sc
    return sc.model_copy(update={"sections": sections})


class ScriptService:
    def __init__(self, llm: LLMProvider | None):
        self.llm = llm

    def generate(self, req: GenerationRequest, source_text: str = "", *, news: NewsTiming | None = None) -> Script:
        if req.script_text.strip():
            sc = script_from_text(req.script_text, title=req.topic.strip())
            sc.review_notes = review_script(sc)
            return sc
        if req.offline or self.llm is None or "(demo)" in req.topic.lower():
            return fit_script_to_duration(self._offline(req), req.duration_s)
        words = int(req.duration_s * 124 / 60)
        if req.brief and not source_text:
            beats = int(req.brief.get("scenes") or 0) or max(6, min(10, round(req.duration_s / 6)))
            beats = max(6, min(10, beats))
            import json as _json
            spec = {k: v for k, v in req.brief.items() if v not in ("", None, [], 0) and k not in ("gaps", "voice", "music", "captions", "style")}
            prompt = SPEC_PROMPT.format(spec=_json.dumps(spec, ensure_ascii=False), dur=req.duration_s, words=words, beats=beats, source="")
        else:
            prompt = PROMPT.format(dur=req.duration_s, words=words, topic=req.topic or "the article below",
                               source=("Source page (write the short from it: use only facts stated in this text, no outside claims; for a product, "
                                       f"say what it is, what stands out and who it suits):\n{source_text[:4000]}") if source_text else "")
        if news:
            prompt = news.instruction() + prompt
        try:
            data = parse_json_block(self.llm.complete(prompt + self._studio_directives(req), json_mode=True))
            sc = Script(title=data["title"], hook=data["hook"],
                        sections=[Beat(**b) for b in data["sections"]], cta=data.get("cta", ""),
                        description=data.get("description", ""), hashtags=data.get("hashtags", []))
        except (LLMError, KeyError, ValueError, TypeError) as exc:
            raise LLMError(f"script generation failed: {exc}") from exc
        sc.review_notes = review_script(sc)
        if news:
            try:
                news.script(sc)
            except LLMError:
                sc.review_notes.append("Replace relative time language with wording anchored to the source.")
        if sc.review_notes and not sc.approved:
            sc = self._llm_fix(sc, news)
        if news:
            sc = news.script(sc)
        return fit_script_to_duration(sc, req.duration_s)

    def _llm_fix(self, sc: Script, news: NewsTiming | None = None) -> Script:
        try:
            proof = news.instruction(include_source=True) if news else ""
            data = parse_json_block(self.llm.complete(REVIEW.format(script=sc.model_dump_json(), news=proof), json_mode=True))
            f = data["fixed"]
            fixed = Script(title=f["title"], hook=f["hook"], sections=[Beat(**b) for b in f["sections"]],
                           cta=f.get("cta", ""), description=sc.description, hashtags=sc.hashtags,
                           review_notes=[*review_script(sc), *data.get("notes", [])])
            return news.script(fixed) if news else fixed
        except Exception:  # noqa: BLE001 - review is best effort; keep original
            return sc

    @staticmethod
    def _studio_directives(req: GenerationRequest) -> str:
        suffix = ""
        if req.script_tone:
            suffix += f"\nWrite in a {req.script_tone} tone."
        if req.script_language:
            suffix += f"\nUse language code {req.script_language} for the narration and title."
        return suffix

    def _offline(self, req: GenerationRequest) -> Script:
        t = req.topic.strip().lower()
        if t and "moon" not in t and "demo" not in t:
            raise LLMError("Offline mode can only write the built-in demo topic (the Moon). "
                           "Supply a script or enable an LLM.")
        d = dict(DEMO_TOPIC_SCRIPT)
        d["hook"] = d["hook"].format(series=req.series_title)
        d["cta"] = d["cta"].format(series=req.series_title)
        return Script(**d, review_notes=review_script(Script(**d)))
