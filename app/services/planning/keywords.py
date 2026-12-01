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


DIRECTION_WORDS = {"footage", "shots", "shot", "closeup", "close-up", "time-lapse", "timelapse", "overlay", "graphics", "visualization",
                   "visualisation", "montage", "animation", "b-roll", "broll", "cutaway", "screens", "simulation", "dynamic", "clip",
                   "scene", "video", "showing", "shows", "of", "or"}


# Hook and business-jargon words: never search for them, and reject photos whose title carries them (slides, ads, stock-business art).
JUNK_TERMS = {"unlocking", "unlock", "unlocked", "boundless", "possibilities", "potential", "success", "successful", "business",
              "analytics", "consulting", "solutions", "strategy", "growth", "innovation", "digital", "marketing", "synergy",
              "transformation", "empowering", "leveraging", "insights", "roadmap", "webinar", "presentation", "infographic",
              "powerpoint", "template", "slide", "slides", "driven", "great", "leap", "next", "tech", "technology", "future",
              "secrets", "secret", "ultimate", "incredible", "amazing", "powerful", "revolutionary"}
GENERIC_TITLE = {"demo", "journey", "beyond", "witnessing", "exploring", "discovering", "guide", "weekly", "brief", "how", "why"}


def photo_queries(topic: list[str], ents: list[str], keys: list[str]) -> list[str]:
    """Photo search queries from what the picture should show (topic nouns), most specific first."""
    nouns = [k for k in keys if concrete(k)]
    out = []
    for q in (" ".join(dict.fromkeys([*topic[:1], *[e.lower() for e in ents[:1]], *nouns[:1]])),
              " ".join(dict.fromkeys([*topic[:2], *nouns[:1]])), " ".join(topic[:2])):
        if q.strip() and q not in out:
            out.append(q)
    return out


def topic_terms(title: str) -> list[str]:
    """Distinctive words of the video title, used to anchor photo search and to reject off-topic hits."""
    out: list[str] = []
    for w in re.findall(r"[A-Za-z0-9'-]+", title):
        lw = w.lower()
        if len(lw) >= 3 and lw not in STOP | DIRECTION_WORDS | GENERIC_TITLE | JUNK_TERMS and concrete(lw) and lw not in out:
            out.append(lw)
    return out[:4]


# Words that carry no picture (or pull the model to an unrelated one: "underway" gives a sailing ship, "navigation" a map).
ABSTRACT = {"seeing", "real-time", "realtime", "deployment", "advanced", "feat", "proves", "capacity", "involves", "precise",
            "component", "engineered", "extreme", "conditions", "scale", "operation", "breathtaking", "shifts", "perspective",
            "humanity", "next", "already", "underway", "isn't", "it's", "isnt", "demo", "science", "navigation", "mission",
            "step", "future", "achieve", "reveals", "incredible", "key", "means", "shows", "proof", "complex", "simple",
            "important", "amazing", "powerful", "beyond", "unlocked", "making", "watch", "illustrates", "visual", "resulting",
            "crucial", "critical", "process", "demonstration", "data", "goals", "goal", "witness", "unlocking", "secrets", "pattern", "power", "exactly", "experiment", "understanding", "principles", "start", "experimenting", "simulate"}
# Neutral framing words only: "aerial view" turned a moon beat into farmland, "landscape" and "sky" pull earthly scenery.
ABSTRACT_SUFFIX = ("tion", "ous", "ful", "ive", "able", "ible", "ing", "ed", "ly", "ness", "ity")


def concrete(word: str) -> bool:
    """Heuristic: adjectives, verbs and adverbs draw no picture ("meticulous", "testing", "rigorous", "ensures")."""
    w = word.lower()
    return (w not in ABSTRACT and w not in JUNK_TERMS and w not in NONVISUAL and "'" not in w and len(w) >= 4
            and not w.endswith(ABSTRACT_SUFFIX)
            and not (w.endswith("s") and w[:-1] in ABSTRACT))


SHOTS = ["wide shot", "close-up detail", "low angle", "macro texture", "dramatic side lighting", "symmetrical composition"]

# Non-visual verbs, prepositions and platform/format words: they draw no picture, they leak the title into
# the prompt as keywords ("Want Reach Instagram, keep, under, ...") or pull the model to UI screenshots.
# Platform/format words stay generic on purpose (stories, shorts, views, subscribers, ...), so the blocklist
# works for every platform, not only Instagram. Platform NAMES (Instagram, TikTok, YouTube) are kept: as
# topic anchors they are the subject of the video, not junk.
NONVISUAL = {"want", "wants", "keep", "keeps", "reach", "reaches", "grow", "grows", "growing", "boost", "boosts",
             "involve", "involves", "share", "shares", "follow", "follows", "gain", "gains", "increase", "increases",
             "improve", "improves", "create", "creates", "build", "builds", "drive", "drives", "need", "needs",
             "help", "helps", "learn", "learns", "start", "starts", "stop", "stops", "work", "works", "click",
             "clicks", "watch", "watches", "try", "tries", "become", "becomes", "seem", "seems", "feel", "feels",
             "use", "uses", "post", "posts", "under", "short", "shorts", "reel", "reels", "viral", "algorithm",
             "take", "takes", "give", "gives", "bring", "brings", "carry", "carries", "come", "comes", "goes",
             "going", "know", "knows", "think", "thinks", "say", "says", "tell", "tells", "find", "finds",
             "look", "looks", "looking", "change", "changes", "happen", "happens", "matter", "matters",
             "story", "stories", "views", "likes", "comments", "followers", "follower", "subscribers", "subscriber",
             "engagement", "content", "social", "media", "platform", "platforms", "hack", "hacks", "tip", "tips",
             "trick", "tricks", "hook", "hooks", "scroll", "scrolling", "swipe", "swipes", "feed", "feeds",
             "week", "weeks", "month", "months", "year", "years", "day", "days", "hour", "hours", "minute",
             "minutes", "time", "daily", "viewers", "viewer", "people", "things", "thing", "ways", "way"}


def image_prompt(title: str, beat: str, ents: list[str] | None = None, index: int = 0) -> str:
    """Scene prompt for image generation: what THIS beat shows, with the topic as anchor only.
    Stage directions ("Dynamic footage of ..."), non-visual verbs and platform words never reach the model."""
    scene = [k for k in extract_keywords(beat, 12) if concrete(k) and k not in DIRECTION_WORDS]
    parts: list[str] = []
    for w in [*(e.strip() for e in (ents or [])), *topic_terms(title)[:1], *scene]:
        if w and w.lower() not in {p.lower() for p in parts} and w.lower() not in DIRECTION_WORDS | NONVISUAL:
            parts.append(w)
    return ", ".join([*parts[:4], SHOTS[index % len(SHOTS)], "single image"])  # guidance-0 models ignore negatives, so say it positively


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


_DANGLING = {"a", "an", "the", "to", "of", "in", "on", "at", "for", "with", "through", "by", "from", "into",
             "that", "which", "who", "is", "are", "was", "were", "be", "can", "will", "as", "than", "about", "over",
             "our", "your", "their", "its", "his", "her", "my", "this", "these", "those", "and", "or", "but"}

SAFE_HEADLINE_WORDS = 22
_DANGLING_ADJ = {"crucial", "essential", "vital", "key", "necessary", "critical", "ready", "able", "important", "needed", "required",
                 "designed", "built", "made", "used", "meant", "intended", "suited", "capable", "perfect", "ideal", "unique", "new",
                 "annual", "daily", "weekly", "monthly", "average", "major", "main", "total", "whole", "single", "full"}


def _weak_end(w: str) -> bool:
    w = w.lower().strip(",;:")
    return w in _DANGLING or w in _BARE_VERBS or w in _DANGLING_ADJ or w.endswith(("ing", "ed"))
_BARE_VERBS = {"proves", "shows", "makes", "uses", "gives", "helps", "lets", "means", "needs", "takes", "brings", "keeps",
               "has", "have", "had", "does", "do", "did", "get", "gets", "show", "prove", "make", "use", "confirm", "confirms"}
_CLAUSE_START = {"to", "that", "which", "who", "with", "by", "for", "from", "into", "through", "using", "because", "so", "while"}


def headline_from(text: str, max_words: int = 14) -> str:
    s = re.sub(r"^(and|but|so|then|meanwhile)[, ]+", "", text.strip(), flags=re.I)
    first = re.split(r"(?<=[.!?])\s", s)[0].rstrip(".!?")
    if len(first.split()) > max_words:
        cut = re.split(r",\s+|\s+(?:and|but|so|while|because)\s+", first)[0]
        ws0 = first.split()

        def good(n: int) -> bool:  # a card headline needs 4+ words and must not stop on a bare verb or function word
            return n >= 4 and not _weak_end(ws0[n - 1])

        bounds = [i for i, w in enumerate(ws0) if 4 <= i <= max_words and w.lower() in _CLAUSE_START and good(i)]
        nc = len(cut.split())
        if 4 <= nc <= max_words and good(nc):
            first = cut
        elif bounds:
            first = " ".join(ws0[:bounds[-1]])
        elif len(ws0) <= SAFE_HEADLINE_WORDS:
            first = " ".join(ws0)  # short enough to show whole: better than a stub
        else:
            ws = ws0[:max_words]
            while len(ws) > 3 and _weak_end(ws[-1]):
                ws.pop()
            first = " ".join(ws)
    first = first.strip(" ,")
    return first[:1].upper() + first[1:]
