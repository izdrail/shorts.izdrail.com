"""Keep narration anchored to an article's publication date, never to render time."""
from __future__ import annotations

from datetime import date, datetime, timezone
import re

from app.services.script.llm import LLMError

# A current source can still report a historical event. It does not itself establish the event date.
CURRENT_SOURCE_DAYS = 2
_RECENCY_ADVERB = re.compile(r"\b(?:(?:has|have)\s+)?(?:just|newly|recently)\s+(?=(?:released|announced|unveiled|published|reported|revealed|launched|shared|introduced|confirmed|opened|closed|approved|signed|discovered|dropped)\b)", re.I)
_RELATIVE = re.compile(r"\b(?:today|yesterday|tomorrow|tonight|just now|recently|newly|breaking news|this (?:week|month|morning|afternoon|evening|year)|last (?:week|month|night|year)|(?:[0-9]+|a|an|one|two|three|several|few)\s+(?:hours?|days?|weeks?|months?|years?)\s+ago)\b", re.I)
_TEMPORAL_PREFIX = re.compile(r"^\s*(?:breaking(?: news)?|just in)\s*[:!,.]\s*", re.I)


class NewsTiming:
    def __init__(self, published_at: str, source: str, *, as_of: date | None = None):
        self.source = source[:4000]
        try:
            self.published = date.fromisoformat(published_at)
        except (ValueError, TypeError):
            self.published = None
        today = as_of if as_of is not None else datetime.now(timezone.utc).date()
        self.current = bool(self.published and 0 <= (today - self.published).days <= CURRENT_SOURCE_DAYS)

    def instruction(self, *, include_source: bool = False) -> str:
        if self.current:
            timing = (f"The source publication date is {self.published.isoformat()}. Use timely phrasing only when the article "
                      "explicitly establishes the event occurred at that time. A new article can describe an old event.")
        elif self.published:
            timing = (f"The source publication date is {self.published.isoformat()}. Treat this as an archive story, not a new event. "
                      "Use past or date-anchored wording. You may name the publication date, but never infer the event date from it.")
        else:
            timing = "The source publication date is unknown. Use neutral or past-tense attributed wording. Do not infer any date."
        if not self.current:
            timing += " Avoid relative or breaking-news wording like 'just released', 'today', 'recently', or 'this week'."
        return ("\nNews timing: " + timing + " Use only claims in the original source, including any dates. "
                "Do not invent quotations. Label any commentary as commentary."
                + (f"\nOriginal source text:\n{self.source}\n" if include_source else "\n"))

    def line(self, text: str) -> str:
        if self.current or not text:
            return text
        neutral = _TEMPORAL_PREFIX.sub('', text)
        neutral = _RECENCY_ADVERB.sub('', neutral)
        if _RELATIVE.search(neutral) or not neutral.strip():
            raise LLMError("Historical or undated news needs date-anchored narration before it can be saved")
        return neutral.strip()

    def script(self, script):
        if self.current or script.approved:
            return script
        return script.model_copy(update={"title": self.line(script.title), "hook": self.line(script.hook),
            "sections": [beat.model_copy(update={"text": self.line(beat.text)}) for beat in script.sections],
            "cta": self.line(script.cta), "description": self.line(script.description)})
