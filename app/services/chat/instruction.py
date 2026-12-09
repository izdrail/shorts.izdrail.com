"""Instruction input: a free-text brief becomes a structured spec, and the chat can tell what kind of message it got.

Three kinds of message reach the chat:
  script       pasted narration, used as-is (never rewritten). Includes an instruction block followed by a "Script:" marker.
  instruction  a brief ("Make a 45-second YouTube Short about ... Tone: punchy ...") that the writing model turns into a script.
  command      a change to an existing short (restyle, voice, music, retry...).
The detected kind is shown as a chip the user can flip before sending, so a long pasted brief is no longer narrated as a script.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field

KINDS = ("script", "instruction", "command")

_LEAD = re.compile(r"^\W*(?:please\s+)?(?:create|make|generate|produce|build|write|turn|i want|i need|can you make|could you make|give me)\b"
                   r"[^\n]{0,160}?\b(?:short|video|reel|clip|tiktok|script)\b", re.I)
_FIELD = re.compile(r"(?:^|\n|(?<=[.!?]\s))\s*(tone|style|audience|platform|hook|length|duration|scenes?|voice|music|captions?|"
                    r"must[- ]include|include|must[- ]avoid|avoid|ending|end|cta|topic|about)\s*[:=]\s*", re.I)
_MARKER = re.compile(r"^[ \t>*_#-]*(?:script|narration|voice-?over|voice over)[ \t*_]*[:\-]", re.I | re.M)
_MAX_INSTRUCTION_WORDS = 160

HOOKS = {
    "stat": "Open with a surprising statistic.",
    "question": "Open with a question the viewer wants answered.",
    "bold": "Open with a bold claim.",
    "story": "Open mid-story, in the middle of the action.",
    "contrast": "Open with a contrast: what people think versus what is true.",
}
PLATFORMS = {  # max seconds the platform shows a Short for, used for the length warning
    "youtube": 60, "shorts": 60, "tiktok": 60, "reels": 90, "instagram": 90, "x": 140, "linkedin": 90,
}


@dataclass
class Spec:
    topic: str = ""
    tone: str = ""
    seconds: int | None = None
    hook_style: str = ""        # stat | question | bold | story | contrast | the user's own words
    audience: str = ""
    platform: str = ""
    scenes: int | None = None
    must_include: list[str] = field(default_factory=list)
    must_avoid: list[str] = field(default_factory=list)
    ending: str = ""
    voice: str = ""
    music: bool | None = None
    captions: bool | None = None
    style: str = ""
    gaps: list[str] = field(default_factory=list)   # what the model has to fill in

    def as_dict(self) -> dict:
        return asdict(self)

    def lines(self) -> list[str]:
        """What was understood, for the confirmation message."""
        out = []
        if self.topic:
            out.append(f"Topic: {self.topic}")
        if self.seconds:
            out.append(f"Length: {self.seconds} s")
        if self.tone:
            out.append(f"Tone: {self.tone}")
        if self.hook_style:
            out.append(f"Hook: {HOOKS.get(self.hook_style, self.hook_style)}")
        if self.audience:
            out.append(f"Audience: {self.audience}")
        if self.platform:
            out.append(f"Platform: {self.platform}")
        if self.scenes:
            out.append(f"Scenes: {self.scenes}")
        if self.must_include:
            out.append("Must include: " + "; ".join(self.must_include))
        if self.must_avoid:
            out.append("Must avoid: " + "; ".join(self.must_avoid))
        if self.ending:
            out.append(f"Ending: {self.ending}")
        return out


def _value(text: str, names: str, lst: bool = False) -> str:
    end = r"(?:\.\s|\n|$)" if lst else r"(?:[.;]\s|\n|$)"   # list fields keep their ";" separators
    m = re.search(rf"\b(?:{names})\s*[:=]\s*(.+?)(?={end})", text, re.I)
    return m.group(1).strip(" .;\"'") if m else ""


def _split_list(v: str) -> list[str]:
    return [p.strip(" .\"'") for p in re.split(r"\s*(?:;|,\s*and\s|,|\band\b)\s*", v) if p.strip(" .\"'")]


def _seconds(text: str) -> int | None:
    m = re.search(r"(\d{1,3})\s*[- ]?\s*(?:s|sec|secs|seconds?)\b", text, re.I)
    if m:
        return int(m.group(1))
    m = re.search(r"(\d{1,2})\s*[- ]?\s*(?:m|min|mins|minutes?)\b", text, re.I)
    return int(m.group(1)) * 60 if m else None


def _hook(text: str) -> str:
    low = text.lower()
    v = _value(text, "hook")
    if v and (v[:1] in "\"'\u201c" or len(v.split()) > 4):
        return v.strip("\"'\u201c\u201d ")          # a full opening line the user chose: used word for word
    if v:
        return next((k for k, w in (("stat", "stat"), ("question", "question"), ("bold", "bold"), ("story", "story"), ("contrast", "contrast"))
                     if w in v.lower()), v)
    if re.search(r"\b(open|start|begin)(?:s|ing)?\b[^.\n]{0,25}\b(statistic|stat|number|figure)\b", low):
        return "stat"
    if re.search(r"\b(open|start|begin)(?:s|ing)?\b[^.\n]{0,25}\bquestion\b", low):
        return "question"
    if re.search(r"\b(open|start|begin)(?:s|ing)?\b[^.\n]{0,25}\b(bold|claim|shock)", low):
        return "bold"
    if re.search(r"\b(open|start|begin)(?:s|ing)?\b[^.\n]{0,25}\b(story|anecdote|mid-?action)", low):
        return "story"
    return ""


def _topic(text: str) -> str:
    v = _value(text, "topic")
    if v:
        return v
    m = re.search(r"\babout\s+(.+?)(?=(?:\.\s|\n|;|,?\s+(?:tone|style|open|start|with|using|use|in a|no |end|7 |\d+ scenes?)\b|$))", text, re.I)
    return m.group(1).strip(" .,;\"'") if m else ""


def parse_spec(text: str) -> Spec:
    t = " ".join(text.replace("\r", "").split()) if "\n" not in text else text.replace("\r", "")
    s = Spec()
    s.topic = _topic(t)
    s.tone = _value(t, "tone") or (m.group(1).strip(" .") if (m := re.search(r"\b(?:in an?|with an?)\s+([a-z, -]{3,40}?)\s+tone\b", t, re.I)) else "")
    s.seconds = _seconds(_value(t, "length|duration")) or _seconds(t)
    s.hook_style = _hook(t)
    s.audience = _value(t, "audience") or (m.group(1).strip(" .") if (m := re.search(r"\bfor\s+((?:busy |young |new |first-time )?[a-z]+(?:s|ers)\b(?: [a-z]+)?)(?=[.,;\n]|$)", t, re.I)) and False else "")
    plat = _value(t, "platform").lower()
    if not plat:
        m = re.search(r"\b(youtube(?: shorts?)?|tiktok|instagram(?: reels?)?|reels|linkedin|x/twitter|twitter)\b", t, re.I)
        plat = m.group(1).lower() if m else ""
    s.platform = re.sub(r"\s*shorts?$", "", plat).strip() or plat
    m = re.search(r"\b(\d{1,2})\s*(?:scenes?|beats?|shots?)\b", t, re.I)
    s.scenes = int(m.group(1)) if m else None
    inc = _value(t, "must[- ]include|include", True)
    s.must_include = _split_list(inc) if inc else []
    avo = _value(t, "must[- ]avoid|avoid", True)
    s.must_avoid = _split_list(avo) if avo else []
    for m in re.finditer(r"\b(?:no|without|don'?t (?:mention|use|say))\s+(?!music\b|captions?\b|subtitles?\b)([a-z][a-z -]{2,30}?)(?=[.,;\n]|$)", t, re.I):
        w = m.group(1).strip()
        if w not in s.must_avoid and len(w.split()) <= 4:
            s.must_avoid.append(w)
    s.ending = _value(t, "ending|end|cta")
    if not s.ending:
        m = re.search(r"\bend(?:s|ing)?\s+with\s+(.+?)(?=[.\n]|$)", t, re.I)
        s.ending = m.group(1).strip(" .") if m else ""
    s.voice = _value(t, "voice")
    if not s.voice:
        m = re.search(r"\bvoice\s+((?:kokoro|piper|xtts|coqui)?\s*(?:male|female|man|woman|deep|calm|[a-z_]{3,25}))", t, re.I)
        s.voice = m.group(1).strip() if m else ""
    low = t.lower()
    mv = _value(t, "music").lower()
    if mv:
        s.music = not re.match(r"(off|no|none|false|without)\b", mv)
    elif re.search(r"\bno music\b|\bwithout music\b", low):
        s.music = False
    elif re.search(r"\b(with|add) (?:\w+ )?music\b", low):
        s.music = True
    cv = _value(t, "captions?").lower()
    if cv:
        s.captions = not re.match(r"(off|no|none|false|without)\b", cv)
    elif re.search(r"\b(no|without) (captions?|subtitles?)\b", low):
        s.captions = False
    elif re.search(r"\b(captions?|subtitles?)\b", low):
        s.captions = True
    s.style = _value(t, "style")
    for k in ("topic", "tone", "hook_style", "audience"):
        if not getattr(s, k):
            s.gaps.append(k)
    if not s.seconds:
        s.gaps.append("seconds")
    return s


def is_instruction(text: str) -> bool:
    """A brief to turn into a script: it asks for a video, may carry Tone:/Length: fields, and has no Script: marker."""
    t = text.strip()
    if not t or _MARKER.search(t) or len(t.split()) > _MAX_INSTRUCTION_WORDS:
        return False
    if _LEAD.match(t):
        return True
    return len(_FIELD.findall(t)) >= 2 and bool(re.search(r"\b(short|video|reel|clip)\b", t, re.I))


def platform_warning(spec: Spec) -> str:
    """A note when the requested length is beyond what the named platform shows as a Short."""
    for key, cap in PLATFORMS.items():
        if key in spec.platform and spec.seconds and spec.seconds > cap:
            return f"{spec.platform.title()} works best at {cap} s or less; you asked for {spec.seconds} s."
    return ""


def classify(text: str, *, in_project: bool = False) -> str:
    """script | instruction | command. `in_project` is true inside an existing short, where changes are commands."""
    from app.services.chat.briefing import split_brief
    from app.services.chat.intents import looks_like_script, parse_rules
    t = text.strip()
    if split_brief(t) is not None or _MARKER.search(t):
        return "script"
    if in_project:
        it = parse_rules(t)
        if it is not None and len(t.split()) < 25 and it.kind != "new_project":
            return "command"
    if is_instruction(t):
        return "instruction"
    if looks_like_script(t):
        return "script"
    if len(re.findall(r"[.!?](?:\s|$)", t)) >= 2 and len(t.split()) >= 10 and not in_project:
        return "script"   # two plain sentences of narration with no request for a video: it is the voiceover
    if not in_project:
        it = parse_rules(t)
        if it is not None and len(t.split()) < 25 and it.kind != "new_project":
            return "command"
    return "instruction"  # a short idea ("the army goat") is a brief the model writes a script from
