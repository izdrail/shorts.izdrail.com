"""Instruction block + script in one paste.

A paste such as

    Create a 60-second vertical short from this script. Style: Entertainment News. Tone: excited.
    Bold animated captions.

    Script:
    <the narration>

is split at the "Script:" marker. Only the text after the marker is the narration script. The text before it is
read as settings (style, tone, captions, duration) and is never narrated. Without a marker, or when the text
before it does not look like instructions, split_brief returns None and the paste is handled as it always was.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# "Script:" on its own line, or "Script: <text>" at the start of a line. Only the first such marker counts.
_MARKER = re.compile(r"^[ \t>*_#-]*(?:script|narration|voice-?over|voice over)[ \t*_]*[:\-][ \t*_]*", re.I | re.M)
_KEY_LINE = re.compile(r"(?:^|\n|(?<=[.!?]\s))\s*(style|tone|captions?|subtitles?|duration|length)\s*[:=]\s*", re.I)
_LEAD = re.compile(r"^\W*(create|make|generate|produce|build|write|turn|convert|i want|i need|please)\b.*\b(short|video|reel|clip|tiktok)\b", re.I | re.S)
_MAX_PREAMBLE_WORDS = 150
_MIN_SCRIPT_WORDS = 8


@dataclass
class Brief:
    script: str
    preamble: str
    style: str = ""            # the raw text after "Style:" (may not name a registered style)
    tone: str = ""             # raw text after "Tone:"
    captions: bool | None = None
    seconds: int | None = None
    notes: list[str] = field(default_factory=list)


def _field(pre: str, names: str) -> str:
    """The value after "Name:" up to the end of the line or the next sentence."""
    m = re.search(rf"\b(?:{names})\s*[:=]\s*(.+?)(?=(?:[.;\n]\s|[.;]$|\n|$))", pre, re.I)
    return m.group(1).strip(" .;\"'") if m else ""


def _seconds(pre: str) -> int | None:
    v = _field(pre, "duration|length")
    for src in (v, pre):
        m = re.search(r"(\d{1,3})\s*[- ]?\s*(?:s|sec|secs|seconds?)\b", src, re.I)
        if m:
            return int(m.group(1))
        m = re.search(r"(\d{1,2})\s*[- ]?\s*(?:m|min|mins|minutes?)\b", src, re.I)
        if m:
            return int(m.group(1)) * 60
    return None


def _captions(pre: str) -> bool | None:
    v = _field(pre, "captions?|subtitles?").lower()
    if v:
        if re.match(r"(off|no|none|false|without|disabled?|skip)\b", v):
            return False
        return True
    low = pre.lower()
    if re.search(r"\b(no|without|skip|don'?t (?:add|use|want)|disable)\b[^.\n]{0,20}\b(captions?|subtitles?)\b", low):
        return False
    if re.search(r"\b(captions?|subtitles?)\b", low):
        return True
    return None


def split_brief(text: str) -> Brief | None:
    """The brief in a paste, or None when it has no instruction block followed by a Script marker."""
    m = _MARKER.search(text)
    if not m:
        return None
    pre, script = text[:m.start()].strip(), text[m.end():].strip()
    if not pre or len(pre.split()) > _MAX_PREAMBLE_WORDS or len(script.split()) < _MIN_SCRIPT_WORDS:
        return None
    # the text before the marker must read as instructions, otherwise "Script:" is just a word in a script
    if not (_KEY_LINE.search(pre) or _LEAD.match(pre)):
        return None
    return Brief(script=script, preamble=pre, style=_field(pre, "style"), tone=_field(pre, "tone"),
                 captions=_captions(pre), seconds=_seconds(pre))


def resolve_style(name: str, entries: list) -> tuple[str, str]:
    """(style id, "") for a registered style named exactly (by name or id, ignoring case and punctuation),
    or ("", reason) when it is unknown or ambiguous. Never guesses a near match."""
    norm = lambda x: re.sub(r"[^a-z0-9]+", " ", x.lower()).strip()
    n = norm(name)
    if not n:
        return "", ""
    for e in entries:
        if n in (norm(e.name), norm(e.id)):
            return e.id, ""
    return "", f'there is no style called "{name}"'
