"""Pick a narration voice from the script (language, tone) and understand voice requests in plain language."""
from __future__ import annotations
import hashlib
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
    if re.fullmatch(r"[a-z]{2}_[a-z]+", voice or ""):  # kokoro id: af_/bf_ female, am_/bm_ male (second letter)
        return {"f": "female", "m": "male"}.get(voice[1])
    name = voice.split("-")[1] if "-" in voice else voice
    return "female" if name in FEMALE else "male" if name in MALE else None


KOKORO_LOC = {"a": "en_US", "b": "en_GB", "e": "es_ES", "f": "fr_FR", "i": "it_IT",
              "p": "pt_PT", "j": "ja_JP", "z": "zh_CN", "h": "hi_IN"}


def _loc(voice: str) -> str:
    if re.fullmatch(r"[a-z]{2}_[a-z]+", voice or ""):  # kokoro id
        return KOKORO_LOC.get(voice[0], "")
    return voice.split("-")[0] if "-" in voice else ""


def _quality(voice: str) -> int:
    return {"high": 3, "medium": 2, "low": 1, "x_low": 0}.get(voice.rsplit("-", 1)[-1], 1)


class VoiceSelector:
    """`tts` is the TTSService: its voices() lists what exists and PiperEngine.available() says what can run."""

    def __init__(self, tts):
        self.tts = tts

    def _engine(self) -> str:
        # Kokoro (neural, natural) first: the metallic Piper sound is the fallback, not the default.
        if self.tts.engines.get("kokoro") and self.tts.engines["kokoro"].available():
            return "kokoro"
        if self.tts.engines["piper"].available():
            return "piper"
        if self.tts.engines["gtts"].available():
            return "gtts"
        return "auto"

    KOKORO_LANG = {"en": ("af_", "am_", "bf_", "bm_"), "es": ("es_",), "fr": ("ff_",), "it": ("if_", "im_"),
                   "pt": ("pf_", "pm_"), "ja": ("jf_", "jm_"), "zh": ("zf_", "zm_"), "hi": ("hf_", "hm_")}

    def candidates(self, language: str) -> list[str]:
        eng = self._engine()
        if eng == "kokoro":
            prefixes = self.KOKORO_LANG.get(language)
            if not prefixes:  # kokoro has no voices for this language: fall back to piper's list
                return [v for v in self.tts.voices("piper") if v.startswith(f"{language}_")] or                     [v for v in self.tts.voices("kokoro") if v.startswith(self.KOKORO_LANG["en"])]
            return [v for v in self.tts.voices("kokoro") if v.startswith(prefixes)]
        if eng != "piper":
            return ["default"]
        vs = [v for v in self.tts.voices("piper") if v.startswith(f"{language}_")]
        return vs

    def pick(self, text: str, current_language: str = "en", exclude: str = "") -> VoicePick:
        lang = detect_language(text, current_language)
        tone = detect_tone(text)
        _w, gender, why = TONES[tone]
        eng = self._engine()
        dv = getattr(getattr(self.tts, "s", None), "piper_voice", "") or ""
        piper = self.tts.engines.get("piper")
        if lang == "en" and dv and dv != exclude and piper is not None and piper.available() and dv in self.tts.voices("piper"):
            # Stefan 9 Dec: new shorts default to the configured Piper voice (en_GB-alba-medium, female); asking for another voice still works.
            return VoicePick("piper", dv, "en", f"{dv} (default voice)")
        if eng == "kokoro" and self.KOKORO_LANG.get(lang):
            cands = [v for v in self.candidates(lang) if v != exclude]
            pref = "b" if lang == "en" else ""  # British kokoro ids start with b, American with a
            ranked = sorted(cands, key=lambda v: (gender_of(v) == gender, v.startswith(pref or "a")), reverse=True)
            # Every voice tied for the best fit is a fair choice. Taking ranked[0] always returned the same one, so pick among
            # the ties by a hash of the script: different scripts get different voices, the same script keeps its voice.
            top = [v for v in ranked if (gender_of(v) == gender, v.startswith(pref or "a")) ==
                   (gender_of(ranked[0]) == gender, ranked[0].startswith(pref or "a"))]
            v = top[int(hashlib.sha256(text.strip().encode()).hexdigest(), 16) % len(top)]
            g = gender_of(v)
            desc = f"{_loc(v)} {g or ''}".strip()
            return VoicePick("kokoro", v, lang, f"{v} ({desc}, neural): the script {why}")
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
        eng = self._engine()
        cands = self.candidates(language)
        if eng not in ("piper", "kokoro") or not cands:
            return None, "Only one voice is available on this server right now, so there is nothing to switch to."
        for v in cands:  # an explicit voice name
            name = v.split("-")[1] if "-" in v else (v.split("_", 1)[1] if "_" in v else v)
            if re.search(rf"\b{re.escape(name.replace('_', ' '))}\b", t) or re.search(rf"\b{re.escape(name)}\b", t):
                if v != current or True:
                    best = [c for c in cands if (c.split("-")[1] if "-" in c else c.split("_", 1)[-1]) == name]
                    best.sort(key=_quality, reverse=True)
                    return VoicePick(eng, best[0], language, f"switched to {best[0]} as you asked"), ""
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
        return VoicePick(eng, v, language, f"switched to {v}" + (f" ({bits})" if bits else "")), ""
