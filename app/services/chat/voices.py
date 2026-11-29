"""Pick a narration voice from the script (language, tone) and understand voice requests in plain language."""
from __future__ import annotations
import re
from dataclasses import dataclass

FEMALE = {"alba", "amy", "cori", "jenny_dioco", "southern_english_female", "kathleen", "kristin", "hfc_female", "ljspeech",
          "lessac", "daniela", "eva_k", "kerstin", "ramona", "kasandra", "upc_ona", "clartts"}
MALE = {"alan", "northern_english_male", "bryce", "danny", "hfc_male", "joe", "john", "kusal", "mike", "norman", "ryan", "sam",
        "reza_ibrahim", "thorsten", "karlsson", "pavoque", "davefx", "carlfm", "kareem", "dimitar", "jirka"}
LANG_WORDS = {
    "en": "the and of to is in that for with this are was", "ro": "și este care pentru într-un sunt dar mai din este să",
    "es": "el la de que en los las por una con para es", "fr": "le la les des est une pour dans que qui pas",
    "de": "der die das und ist nicht ein mit für auf", "it": "il la di che è per una con sono non gli",
    "pt": "o a de que em um para com não uma os é",
}
TONES = {  # tone -> (words, preferred gender, why)
    "news": ("breaking report announced government market economy official study police court election minister company "
             "percent billion million president shares prices", "male", "reads like a news brief, so a steady authoritative voice"),
    "story": ("once story felt remember love heart dream family child journey lost found night mother father", "female",
              "reads like a story, so a warm expressive voice"),
    "energy": ("amazing incredible secret hack tips boost fast best top winning powerful never always now stop", "male",
               "is punchy and motivational, so a clear energetic voice"),
}


@dataclass
class VoicePick:
    engine: str
    voice: str
    language: str
    reason: str


def detect_language(text: str, default: str = "en") -> str:
    toks = re.findall(r"[a-zăâîșşțţéèêàùçñáíóúäöüß'-]+", text.lower())
    if len(toks) < 8:
        return default
    best, score = default, 0
    for lang, words in LANG_WORDS.items():
        s = sum(1 for t in toks if t in set(words.split()))
        if lang == "ro":
            s += 2 * sum(1 for t in toks if re.search(r"[ăâîșşțţ]", t))
        if s > score:
            best, score = lang, s
    return best if score >= max(3, len(toks) // 25) else default


def detect_tone(text: str) -> str:
    toks = set(re.findall(r"[a-z]+", text.lower()))
    scored = {k: len(toks & set(w.split())) for k, (w, _g, _r) in TONES.items()}
    k = max(scored, key=scored.get)
    return k if scored[k] >= 2 else "news"


def gender_of(voice: str) -> str | None:
    name = voice.split("-")[1] if "-" in voice else voice
    return "female" if name in FEMALE else "male" if name in MALE else None


def _loc(voice: str) -> str:
    return voice.split("-")[0] if "-" in voice else ""


def _quality(voice: str) -> int:
    return {"high": 3, "medium": 2, "low": 1, "x_low": 0}.get(voice.rsplit("-", 1)[-1], 1)


class VoiceSelector:
    """`tts` is the TTSService: its voices() lists what exists and PiperEngine.available() says what can run."""

    def __init__(self, tts):
        self.tts = tts

    def _engine(self) -> str:
        if self.tts.engines["piper"].available():
            return "piper"
        if self.tts.engines["gtts"].available():
            return "gtts"
        return "auto"

    def candidates(self, language: str) -> list[str]:
        eng = self._engine()
        if eng != "piper":
            return ["default"]
        vs = [v for v in self.tts.voices("piper") if v.startswith(f"{language}_")]
        return vs

    def pick(self, text: str, current_language: str = "en", exclude: str = "") -> VoicePick:
        lang = detect_language(text, current_language)
        tone = detect_tone(text)
        _w, gender, why = TONES[tone]
        eng = self._engine()
        if eng != "piper":
            return VoicePick(eng, "default", lang, f"no local voice models are installed, so I used the {eng} engine")
        cands = [v for v in self.candidates(lang) if v != exclude]
        if not cands:
            return VoicePick("piper", "en_GB-alan-medium" if lang == "en" else "en_GB-alan-medium", "en",
                             f"no Piper voice exists for '{lang}', so I fell back to British English")
        pref = "en_GB" if lang == "en" else ""
        ranked = sorted(cands, key=lambda v: (gender_of(v) == gender, _loc(v) == pref, _quality(v) == 2, _quality(v)), reverse=True)
        v = ranked[0]
        g = gender_of(v)
        desc = f"{_loc(v).replace('_', '-')} {g or ''}".strip()
        return VoicePick("piper", v, lang, f"{v} ({desc}): the script {why}")

    def from_request(self, request: str, current: str, language: str = "en") -> tuple[VoicePick | None, str]:
        """Understand 'use a woman', 'more British', 'try Ryan', 'deeper'. Returns (pick, explanation) or (None, why not)."""
        t = request.lower()
        cands = self.candidates(language)
        if self._engine() != "piper" or not cands:
            return None, "Only one voice is available on this server right now, so there is nothing to switch to."
        for v in cands:  # an explicit voice name
            name = v.split("-")[1] if "-" in v else v
            if re.search(rf"\b{re.escape(name.replace('_', ' '))}\b", t) or re.search(rf"\b{re.escape(name)}\b", t):
                if v != current or True:
                    best = [c for c in cands if c.split("-")[1] == name]
                    best.sort(key=_quality, reverse=True)
                    return VoicePick("piper", best[0], language, f"switched to {best[0]} as you asked"), ""
        gender = "female" if re.search(r"\b(female|woman|women|girl|lady|feminine)\b", t) else \
            "male" if re.search(r"\b(male|man|men|guy|masculine)\b", t) else None
        loc = "en_GB" if re.search(r"\b(british|uk|english accent|london)\b", t) else \
            "en_US" if re.search(r"\b(american|us accent|usa|u\.s\.)\b", t) else ""
        deeper = bool(re.search(r"\b(deep|deeper|lower|bass|authoritative)\b", t))
        different = bool(re.search(r"\b(different|another|other|change)\b", t))
        pool = [v for v in cands if (not gender or gender_of(v) == gender) and (not loc or _loc(v) == loc)]
        if gender and not pool:
            return None, f"I have no {gender} voice for that language and accent."
        pool = pool or cands
        if deeper and not gender:
            pool = [v for v in pool if gender_of(v) == "male"] or pool
        pool = [v for v in pool if v != current] or pool
        if not (gender or loc or deeper or different):
            return None, "Tell me what to change: a name (e.g. Ryan, Amy), male or female, or British or American."
        pool.sort(key=lambda v: (_quality(v) == 2, _quality(v)), reverse=True)
        v = pool[0]
        bits = " ".join(b for b in (loc.replace("_", "-"), gender, "deeper" if deeper else "") if b)
        return VoicePick("piper", v, language, f"switched to {v}" + (f" ({bits})" if bits else "")), ""
