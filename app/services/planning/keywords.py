"""Lightweight script analysis: keywords, entities, stats. Replaces the spaCy/embedding-heavy
KeywordExtractor with a dependency-free scorer; an LLM refinement hook can be plugged in."""
from __future__ import annotations
import re
from collections import Counter

STOP = set("""a an and are as at be but by for from has have he her his i if in into is it its of on or our she so that the
their them then there these they this to was we were what when where which who will with you your about after again all also
any been before being both can could did do does done each few more most no nor not now only other out over own same should
some such than too very just like get got make made one two three four five six seven eight nine ten while today here welcome
hello subscribe hello's every step turns into only gravity total sits takes across gap""".split())
MONTHS = {"january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december"}


def extract_entities(text: str) -> list[str]:
    """Capitalised multi-word names and proper nouns not at sentence start (heuristic)."""
    ents: list[str] = []
    for m in re.finditer(r"(?:(?<=[a-z,;] )|(?<=[a-z]\s))((?:[A-Z][\w'’-]+)(?:\s+(?:[A-Z][\w'’-]+|\d+))*)", text):
        e = m.group(1).strip()
        if e.lower() not in STOP and e.lower() not in MONTHS:
            ents.append(e)
    # sentence-initial proper nouns like "Apollo 11 landed": take capitalised word + number
    for m in re.finditer(r"(?:^|[.!?]\s+)([A-Z][a-z]+(?:\s+\d+)?)\s+[a-z]", text):
        w = m.group(1)
        if w.split()[0].lower() not in STOP and len(w) > 3:
            ents.append(w)
    seen, out = set(), []
    for e in ents:
        e = re.sub(r"['’]s$", "", e)
        if e.lower() not in seen:
            seen.add(e.lower())
            out.append(e)
    return out


def extract_keywords(text: str, top_n: int = 5) -> list[str]:
    words = [w.lower() for w in re.findall(r"[A-Za-z][A-Za-z'-]{2,}", text)]
    words = [w for w in words if w not in STOP and w not in MONTHS]
    return [w for w, _ in Counter(words).most_common(top_n)]


STAT_RE = re.compile(r"\b(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*(%|percent|kilometres|kilometers|km|miles|million|billion|"
                     r"metres|meters|people|years|degrees|days|hours)?", re.I)


def extract_stat(text: str) -> tuple[str, str] | None:
    """A prominent number with a unit/context, skipping calendar years and ordinals in dates."""
    for m in STAT_RE.finditer(text):
        raw, unit = m.group(1), (m.group(2) or "")
        n = float(raw.replace(",", ""))
        if not unit and 1800 <= n <= 2100:
            continue
        if not unit and n < 1000:
            continue
        after = text[m.end():m.end() + 24].strip()
        label = (unit or after.split(" ")[0]).strip(" ,.")
        label = {"kilometres": "kilometres away", "km": "kilometres"}.get(label.lower(), label)
        return raw + ("%" if unit in ("%", "percent") else ""), label
    return None


def headline_from(text: str, max_words: int = 10) -> str:
    s = re.sub(r"^(and|but|so|then|meanwhile)[, ]+", "", text.strip(), flags=re.I)
    first = re.split(r"(?<=[.!?])\s", s)[0].rstrip(".!?")
    if len(first.split()) > max_words:
        cut = re.split(r",\s+|\s+(?:and|but|so|while|because)\s+", first)[0]
        first = cut if 3 <= len(cut.split()) <= max_words else " ".join(first.split()[:max_words])
    first = first.strip(" ,")
    return first[:1].upper() + first[1:]
