"""Stage D: visual asset discovery. Local library first, then open providers (Openverse, Wikimedia Commons,
Internet Archive, Pexels, Pixabay). Every scene is scored for relevance; duplicates are prevented."""
from __future__ import annotations
import logging
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

import requests
from PIL import Image, ImageDraw, ImageFont

from app.jobs.manager import JobImageCapacityHold
from app.adapters.vendor.media.base import Media, MediaType
from app.config import Settings
from app.schemas.models import MediaChoice, Scene, VisualSource
from app.services.media import faces
from app.services.media.library import MediaLibrary, dhash, hamming, similarity, tokens
from app.services.media.safety import UnsafeInput, safe_name, validate_url

log = logging.getLogger(__name__)
MAX_BYTES = 25 * 1024 * 1024
RELEVANCE_MIN = 0.2
CLEAR_MATCH = 0.6  # library score at which a bare topic-word title is trusted
TOPIC_MIN = 0.4  # stricter floor when the scene has topic terms: weak matches fall back to an AI image
OPEN_LICENSES = ("cc0", "pdm", "public domain", "cc by", "cc-by", "by-sa", "by", "pd", "attribution")


def _blocklist() -> list[str]:
    """User-curated list (one lower-case title/creator fragment per line) of images never to use again."""
    import os
    f = Path(os.environ.get("DATA_DIR", ".")) / "blocklist.txt"
    return [l.strip().lower() for l in f.read_text().splitlines() if l.strip() and not l.startswith("#")] if f.exists() else []


@dataclass
class Candidate:
    url: str
    download_url: str
    title: str
    creator: str
    license: str
    attribution: str
    source: str
    width: int
    height: int
    score: float = 0.0


def wikimedia_scaled(url: str, width: int = 1600) -> str:
    """Original upload URL -> scaled thumbnail URL (avoids pulling 30 MB originals)."""
    m = re.match(r"https://upload\.wikimedia\.org/wikipedia/commons/([0-9a-f]/[0-9a-f]{2})/(.+)$", url)
    if not m or url.lower().endswith((".svg", ".gif")):
        return url
    return f"https://upload.wikimedia.org/wikipedia/commons/thumb/{m.group(1)}/{m.group(2)}/{width}px-{m.group(2)}"


def media_to_candidate(m: Media) -> Candidate | None:
    if m.media_type not in (MediaType.IMAGE, MediaType.ANY) or not m.url:
        return None
    ext = (m.ext or Path(urlparse(m.url).path).suffix).lower()
    if ext and ext not in (".jpg", ".jpeg", ".png", ".webp"):
        return None
    dl = wikimedia_scaled(m.url) if "wikimedia.org" in m.url else m.url
    return Candidate(url=m.url, download_url=dl, title=m.title or "", creator=m.creator or "",
                     license=" ".join(x for x in (m.license, m.license_version) if x),
                     attribution=m.attribution or "", source=m.provider or m.source or "provider",
                     width=m.width or 0, height=m.height or 0)


class ProviderSet:
    """Image providers, keyless-first then keyed (mirrors the videos repo's preferred_order)."""

    def __init__(self, settings: Settings):
        from app.adapters.vendor.media.internet_archive import InternetArchiveProvider
        from app.adapters.vendor.media.openverse import OpenverseProvider
        from app.adapters.vendor.media.pexels import PexelsAPI
        from app.adapters.vendor.media.pixabay import PixabayAPI
        from app.adapters.vendor.media.searxng import SearXNGAPI
        from app.adapters.vendor.media.unsplash import UnsplashAPI
        from app.adapters.vendor.media.wikimedia import WikimediaProvider
        self.providers: dict[str, object] = {
            # keyless / open first, as in the videos repo's preferred_order
            "wikimedia": WikimediaProvider(),
            "openverse": OpenverseProvider(),
            "searxng": SearXNGAPI(base_url=settings.searxng_base_url),
            "internet_archive": InternetArchiveProvider(),
        }
        self.keyed = {"pexels": settings.pexels_api_key, "pixabay": settings.pixabay_api_key,
                      "unsplash": settings.unsplash_access_key}
        # keyed photo search activates only when a key is configured
        if settings.pexels_api_key:
            self.providers["pexels"] = PexelsAPI(settings.pexels_api_key)
        if settings.pixabay_api_key:
            self.providers["pixabay"] = PixabayAPI(settings.pixabay_api_key)
        if settings.unsplash_access_key:
            self.providers["unsplash"] = UnsplashAPI(settings.unsplash_access_key)

    def search(self, query: str, limit: int = 8) -> list[Candidate]:
        out: list[Candidate] = []
        for name, p in self.providers.items():
            try:
                res = p.search(query, media_type=MediaType.IMAGE, limit=limit)  # type: ignore[attr-defined]
            except Exception as exc:  # noqa: BLE001 - one provider failing must not stop the others
                log.warning("provider %s failed for %r: %s", name, query, exc)
                continue
            for m in res:
                c = media_to_candidate(m)
                if c:
                    out.append(c)
        return out


def offline_card(path: Path, text: str, size=(1080, 1114)) -> Path:
    """Offline demo placeholder (only used when no real asset is found and visual source allows it)."""
    img = Image.new("RGB", size, "#3a0a16")
    d = ImageDraw.Draw(img)
    for i in range(0, size[1], 6):
        d.line([(0, i), (size[0], i)], fill=(58 + i // 30, 10 + i // 90, 22 + i // 60))
    d.text((60, size[1] // 2), f"OFFLINE PLACEHOLDER\n{text[:60]}", fill="#c9a24b")
    img.save(path, quality=90)
    return path


NON_ASTRO = {"baseball", "softball", "basketball", "football", "soccer", "hockey", "tennis", "golf", "cricket", "rugby", "volleyball",
             "pitcher", "catcher", "outfielder", "batter", "inning", "innings", "catch", "leaping", "touchdown", "referee", "athlete",
             "player", "players", "team", "league", "stadium", "wedding", "bride", "groom", "concert", "band", "singer", "actor",
             "actress", "movie", "film", "album", "boxing", "wrestling", "marathon", "jersey", "dugout", "ballpark"}
_NAME_PREFIX = {"full", "new", "blue", "harvest", "half", "super", "crescent", "waxing", "waning", "gibbous", "the", "of", "to", "on", "in"}


def _without_names(title: str) -> str:
    """Drop capitalised words that follow another capitalised word mid-title: a surname such as 'Trevor Moon' is a person,
    not the satellite. 'Full Moon', 'New Moon' and the like are kept."""
    ws = re.findall(r"[A-Za-z0-9']+", title)
    out = []
    for i, w in enumerate(ws):
        prev = ws[i - 1] if i else ""
        if i and w[:1].isupper() and prev[:1].isupper() and prev.lower() not in _NAME_PREFIX and not w.isupper():
            continue
        out.append(w)
    return " ".join(out)


_AUTHORITY = r"\b(nasa|esa|jpl|apollo|lro|hubble|smithsonian|goddard|lunar reconnaissance)\b"
OTHER_BODIES = {"jupiter", "saturn", "mars", "venus", "mercury", "neptune", "uranus", "pluto", "sun", "comet", "asteroid", "galaxy", "nebula"}
DIAGRAM_WORDS = {"diagram", "chart", "graph", "infographic", "schematic", "map", "slide", "rings"}
NON_ASTRO_CONTEXT = {"monk", "robe", "robes", "armor", "armour", "costume", "cosplay", "character", "characters", "game", "games",
                     "gaming", "art", "artwork", "painting", "paintings", "illustration", "cartoon", "anime", "fantasy", "lake",
                     "mountain", "river", "forest", "beach", "wallpaper", "drawing", "sketch", "poster", "logo", "figure", "statue",
                     "knight", "wizard", "warrior", "sword", "dragon", "tattoo", "fashion", "model", "toy", "lego",
                     "mural", "forest", "conference", "settlement", "museum", "exhibit", "exhibition", "gallery", "portrait", "selfie",
                     "family", "kid", "kids", "child", "children", "girl", "boy", "tourist", "tourists", "visit", "trip", "wedding", "party"}
ASTRO_TERMS = {"lunar", "crater", "craters", "orbit", "orbiter", "orbital", "eclipse", "phase", "phases", "full", "crescent", "gibbous",
               "surface", "regolith", "lander", "landing", "astronaut", "astronauts", "telescope", "space", "spacecraft", "satellite",
               "mare", "earthrise", "moonrise", "supermoon", "probe", "rover"}

class MediaDiscovery:
    def __init__(self, settings: Settings, library: MediaLibrary, providers: ProviderSet | None = None,
                 downloader: Callable[[str, Path], None] | None = None):
        self.s, self.lib = settings, library
        self.providers = providers
        self.generator = None  # ImageGenerator, set by Pipeline
        self.style_override = ""  # per-project image style, set by Pipeline before choosing media
        self.gen_errors: dict[str, str] = {}   # scene id -> last image-generation error, so a failed job can say why
        self.GEN_ATTEMPTS = 1   # the remote backend already retries busy answers itself
        self.SLOW_IMAGE_S = 60   # one image running longer than this gets a progress note with its measured time
        self.gen_down = ""   # set when the image server is down: remaining scenes skip generation instead of waiting for each timeout
        self.on_note: Callable[[str], None] | None = None  # render-log sink (Pipeline sets it to the job log)
        self._download = downloader or self._http_download
        self.dl_dir = settings.cache_dir / "media"
        self.dl_dir.mkdir(parents=True, exist_ok=True)
        self._neuron = None  # lazy NeuronExtractor (SNN keyword evaluation), None until first use
        self.page_images: list[dict] = []  # images from the link the short is made from; used first, in order (Pipeline sets it)
        self._page_i = 0

    def _neuron_extractor(self):
        """Vendored SNN NeuronExtractor (videos repo 1:1). Only used when the Ollama endpoint answers a fast probe."""
        if self._neuron is None:
            from app.adapters.vendor.nlp.neuron_extractor import NeuronExtractor
            self._neuron = NeuronExtractor(model=self.s.ollama_model, url=self.s.ollama_api_url or None)
        return self._neuron if self._neuron.available() else None

    def _neural_rerank(self, scene: Scene, query: str, cands: list[Candidate], previous: list[dict]) -> list[Candidate]:
        """CLIP two-gate relevance + quality + MMR diversity rerank (videos repo media_scoring, 1:1).
        Falls back to the heuristic order untouched when CLIP/torch are unavailable or scoring fails."""
        if not cands or not getattr(self.s, "neural_rerank", True):
            return cands
        from app.services.media import scoring
        if scoring._get_clip_model()[0] is None:
            return cands  # no CLIP: heuristic order stands, no network probing
        try:
            pool: dict[str, list[dict]] = {}
            for c in cands:
                pool.setdefault(c.source, []).append({
                    "url": c.url, "thumbnail_url": None, "width": c.width, "height": c.height, "title": c.title,
                })
            narration = (getattr(scene, "text", "") or query)
            ranked = scoring.rerank_pooled_candidates(
                narration_text=narration, candidates_by_source=pool, keyword_text=query,
                previous_media=previous, top_k=len(cands))
            neural = {item["url"]: item["_score"] for item in ranked}
            for c in cands:
                if c.url in neural:
                    c.score = 0.5 * c.score + 0.5 * neural[c.url]
            return sorted(cands, key=lambda c: -c.score)
        except Exception as e:
            self._note(f"{scene.id} neural rerank skipped: {e}")
            return cands

    def _http_download(self, url: str, dest: Path) -> None:
        validate_url(url)
        with requests.get(url, stream=True, timeout=30, headers={"User-Agent": "shorts-studio/0.1 (research tool)"}) as r:
            r.raise_for_status()
            if "image" not in r.headers.get("content-type", "image"):
                raise ValueError("not an image")
            size = 0
            with open(dest, "wb") as f:
                for chunk in r.iter_content(65536):
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise ValueError("download too large")
                    f.write(chunk)

    TOY_TERMS = ("toy", "lego", "playmobil", "figurine", "miniature", "diorama", "cosplay", "costume", "cartoon",
                 "clipart", "icon", "logo", "mural", "statue", "sculpture", "plush", "doll", "drawing")

    @staticmethod
    def key_terms(scene: Scene) -> set[str]:
        """Distinctive proper-noun terms the visual must show (from the visual idea, else the scene entities)."""
        src = scene.visual_description if scene.visual_description and not scene.visual_description.startswith("photo that shows") else ""
        caps = {w.lower() for w in re.findall(r"\b[A-Z][a-z]{2,}\b", src or "")}
        if not caps:
            caps = {t for e in scene.entities for t in tokens(e)}
        return caps

    @staticmethod
    def on_topic(scene: Scene, title: str, creator: str = "") -> bool:
        """A photo must name the video's topic (title words) or this beat's entities; otherwise it is off-topic and we
        fall through to an AI image. Plans without topic terms (older projects) skip the check."""
        from app.services.planning.keywords import JUNK_TERMS
        if set(tokens(f"{title} {creator}")) & (JUNK_TERMS - set(scene.topic_terms or [])):
            return False  # business slides, ads and hook-word art, even if a topic word also appears
        want = {t for t in (scene.topic_terms or [])} | {t for e in scene.entities for t in tokens(e)}
        if not scene.topic_terms:
            return True
        if set(tokens(title)) & NON_ASTRO:
            return False  # sports, people and events that merely share a word with the topic ("Moon makes the leaping catch")
        have = set(tokens(_without_names(title))) | set(tokens(creator))
        return any(w == h or (len(w) >= 5 and len(h) >= 5 and w[:5] == h[:5]) for w in want for h in have)

    @staticmethod
    def quarantine_reason(scene: Scene, title: str, creator: str = "", score: float = 0.0) -> str:
        """Extra guards for reusing a stored asset (it passed an older, weaker check when it was saved): non-astronomy
        context words, and a second on-topic signal (authority or astronomy term) besides the bare topic word."""
        if not scene.topic_terms:
            return ""
        text = f"{title} {creator}".lower()
        words = set(re.findall(r"[a-z0-9]+", text))
        if words & NON_ASTRO_CONTEXT:
            return "non-astronomy context"
        if words & (OTHER_BODIES | DIAGRAM_WORDS) - set(scene.topic_terms):
            return "other planet or diagram"  # e.g. a Jupiter ring diagram stored for another video
        if re.search(_AUTHORITY, text) or words & ASTRO_TERMS or score >= CLEAR_MATCH:
            return ""  # a clearly lunar title+creator (high base score) needs no second signal; the rules above stay absolute
        return "no second on-topic signal"

    @staticmethod
    def topic_boost(scene: Scene, c: Candidate) -> float:
        """Long descriptive titles dilute the text similarity, so on-topic hits get credit for naming the topic and for coming
        from an authoritative space source. Only applied after on_topic passed, so every junk/name/sport guard still holds."""
        text = f"{c.title} {c.creator}".lower()
        words = set(re.findall(r"[a-z0-9]+", text))
        if words & NON_ASTRO_CONTEXT:
            return 0.0  # "Moon Monk's robes", "Moon And Lake": the topic word sits in game, art or landscape context
        authority = bool(re.search(_AUTHORITY, text))
        second = authority or bool(words & ASTRO_TERMS)  # a second on-topic signal besides the bare topic word
        have = set(tokens(_without_names(c.title)))
        b = 0.12 if second and any(t in have for t in (scene.topic_terms or [])) else 0.0
        if authority:
            b += 0.12
        return b

    @staticmethod
    def _score(query: str, c: Candidate, key_terms: set[str] | None = None) -> float:
        text = f"{c.title} {c.creator}".lower()
        if any(b in text for b in _blocklist()):
            return 0.0
        s = similarity(query, f"{c.title} {c.creator}")
        if key_terms and not any(k in text for k in key_terms):
            s *= 0.35
        if any(t in text.split() or t in re.findall(r"[a-z]+", text) for t in MediaDiscovery.TOY_TERMS) \
                and not any(t in query.lower() for t in MediaDiscovery.TOY_TERMS):
            s *= 0.2
        if c.license.lower().startswith(("cc0", "pdm", "public domain", "pd")):
            s += 0.05
        # curated institutional sources are far less likely to be toys, memes or mislabelled snapshots
        if c.source.lower().startswith(("wikimedia", "internet")) or re.search(r"\b(nasa|esa|smithsonian|library of congress)\b", text):
            s += 0.12
        # portrait/landscape suitability: we crop to a wide photo window, so wide-ish is better
        if c.width and c.height:
            if min(c.width, c.height) < 600:
                s *= 0.4
            elif c.width >= 1000:
                s += 0.03
        lic = c.license.lower()
        if lic and not any(k in lic for k in OPEN_LICENSES):
            s *= 0.3
        if re.search(r"(?<![a-z])(nc|nd)(?![a-z])", lic):  # NonCommercial / NoDerivatives: crop + edit needed, so avoid
            s = 0.0  # hard reject: only CC0 / PD / CC BY / CC BY-SA are used
        return s

    def choose(self, scene: Scene, used_ids: set[str], used_hashes: list[str], visual: VisualSource,
               allow_offline: bool) -> MediaChoice | None:
        query = scene.search_query or " ".join(scene.keywords)
        got = self._page_image(scene, used_ids, used_hashes)
        if got is not None:
            return got
        if not query.strip():
            return None
        style = self.effective_style()
        if style != "photo" and visual == VisualSource.auto and self.generator is not None and self._gen_ok():
            visual = VisualSource.ai  # cartoon style: every scene gets a generated cartoon image, no stock photos or library reuse
            # say WHY no photo search ran - a silent skip reads as photo search being broken in the job log
            self._note(f"{scene.id} style {style!r}: generated image per scene, photo search skipped")
        # 1. existing library
        if visual in (VisualSource.auto, VisualSource.local, VisualSource.stock):
            for sc, row in self.lib.search(query, 5, exclude=used_ids):
                if any(b in f"{row['title']} {row['creator']}".lower() for b in _blocklist()):
                    continue
                if "generated" in (row["source"] or "").lower() or (row["license"] or "").lower().startswith("ai"):
                    continue  # AI images are made per scene; reusing another project's picture matched on prompt words only
                if not self.on_topic(scene, row["title"] or "", row["creator"] or ""):
                    self._note(f"{scene.id} library skip off-topic: {(row['title'] or '')[:50]!r}")
                    continue
                why = self.quarantine_reason(scene, row["title"] or "", row["creator"] or "", sc)
                if why:  # stored assets are never deleted, only skipped for scenes they do not fit
                    self._note(f"{scene.id} library quarantine ({why}): {(row['title'] or '')[:50]!r}")
                    continue
                if re.search(r"(?<![a-z])(nc|nd)(?![a-z])", (row["license"] or "").lower()):
                    continue  # cached NC/ND assets are never reused for new videos
                if faces.has_prominent_face(row["path"]):
                    self._note(f"{scene.id} library skip (prominent face): {(row['title'] or '')[:50]!r}")
                    continue
                if sc >= 0.25 and not any(hamming(row["dhash"], h) < 6 for h in used_hashes if row["dhash"]):
                    return self._choice(row, sc)
        if visual in (VisualSource.auto, VisualSource.stock) and self.providers is None:
            self._note(f"{scene.id} no photo providers configured")
        if visual == VisualSource.local:
            return self._offline(scene) if allow_offline else None
        # 2. open providers
        if visual in (VisualSource.auto, VisualSource.stock) and self.providers is not None:
            tried = set()
            from app.services.planning.keywords import DIRECTION_WORDS, photo_queries
            topic_qs = photo_queries(scene.topic_terms, scene.entities, scene.keywords) if scene.topic_terms else []
            fallback = " ".join([t for t in tokens(query) if t not in DIRECTION_WORDS][:2])
            # With topic terms the script's stage direction and its first two words ("high definition", "close shot") are not
            # searched at all: they only bring junk. Plans without topic terms keep the old behaviour.
            for q in ((*topic_qs[:2],) if topic_qs else (query, fallback)):
                if not q or q in tried:
                    continue
                tried.add(q)
                kt = self.key_terms(scene)
                cands = sorted(self.providers.search(q), key=lambda c: -self._score(q, c, kt))
                cands = self._neural_rerank(scene, q, cands, previous=[])
                by_src: dict[str, int] = {}
                for c in cands:
                    by_src[c.source] = by_src.get(c.source, 0) + 1
                self._note(f"{scene.id} photo search {q!r}: {len(cands)} hits {by_src or ''}")
                shown = 0
                for c in cands:
                    c.score = self._score(q, c, kt)
                    if scene.topic_terms and self.on_topic(scene, c.title, c.creator):
                        c.score += self.topic_boost(scene, c)  # 0 for non-astronomy context; needs a second signal for the title part
                    floor = TOPIC_MIN if scene.topic_terms else RELEVANCE_MIN
                    why = "low score" if c.score < floor else "" if self.on_topic(scene, c.title, c.creator) else "off-topic"
                    if why:
                        if shown < 5:
                            shown += 1
                            self._note(f"{scene.id}   reject ({why}, {c.score:.2f}) {c.title[:50]!r} [{c.source}]")
                        continue
                    row = self._fetch(c, query)
                    if row is None:
                        continue
                    if faces.has_prominent_face(row["path"]):
                        self._note(f"{scene.id}   reject (prominent face) {c.title[:50]!r} [{c.source}]")
                        continue
                    if row["id"] in used_ids or any(hamming(row["dhash"], h) < 6 for h in used_hashes if row["dhash"]):
                        continue
                    self._note(f"{scene.id}   ACCEPT photo {c.title[:50]!r} [{c.source}] score {c.score:.2f}")
                    return self._choice(row, c.score)
        # 3. AI image (his rule: video, then a generated image, never a gradient)
        if self.generator is not None and visual in (VisualSource.auto, VisualSource.ai) and self.gen_down:
            self.gen_errors[scene.id] = self.gen_down
        elif self.generator is not None and visual in (VisualSource.auto, VisualSource.ai) and self._gen_ok():
            seed_var = int(re.sub(r"\D", "", scene.id) or 0)  # each scene gets its own seed, so neighbours never share a picture
            prompt = scene.ai_prompt or scene.search_query or scene.headline
            for attempt in range(1, self.GEN_ATTEMPTS + 1):
                try:
                    self._note(f"{scene.id}   -> AI image, prompt {prompt!r}, variation {seed_var}" + (f" (try {attempt})" if attempt > 1 else ""))
                    row = self._generate_timed(scene, prompt, seed_var)
                    self.gen_errors.pop(scene.id, None)
                    self._gen_fails = 0
                    return self._choice(row, 0.3)
                except JobImageCapacityHold:
                    raise  # Stop the storyboard at the first denied image.
                except Exception as exc:  # noqa: BLE001
                    log.info("image generation failed for %s: %s", scene.id, exc)
                    self.gen_errors[scene.id] = str(exc)[:240]
                    self._gen_fails = getattr(self, "_gen_fails", 0) + 1
                    if self._gen_fails >= 2 and attempt >= self.GEN_ATTEMPTS:
                        self.gen_down = str(exc)[:160]   # two scenes in a row failed: stop waiting on a dead server
                    self._note(f"{scene.id}   AI image failed: {str(exc)[:240]}")   # shown in the job log, not only the server log
        return self._offline(scene) if allow_offline else None

    def _page_image(self, scene: Scene, used_ids: set[str], used_hashes: list[str]) -> MediaChoice | None:
        """A short made from a link uses that page's own pictures first (they are related by construction), in page order.
        Pictures that fail to download, are too small or repeat an earlier scene are skipped; when they run out the normal
        library / stock / AI route takes over."""
        while self._page_i < len(self.page_images):
            img = self.page_images[self._page_i]
            self._page_i += 1
            dest = self.dl_dir / safe_name(Path(urlparse(img["url"]).path).name or "page.jpg")
            try:
                self._download(img["url"], dest)
                row = self.lib.add(dest, source="source-page", source_url=img["url"], title=img.get("title", ""),
                                   creator=img.get("site", ""), license="source page (credit the publisher)",
                                   attribution=f"Image from {img.get('site') or 'the linked page'}: {img.get('page', '')}",
                                   tags=tokens(img.get("title", "")))
            except (UnsafeInput, ValueError, requests.RequestException, OSError) as exc:
                self._note(f"{scene.id} page image skipped ({str(exc)[:60]}): {img['url'][:70]}")
                continue
            if row["id"] in used_ids or any(hamming(row["dhash"], h) < 6 for h in used_hashes if row["dhash"]):
                continue
            self._note(f"{scene.id}   ACCEPT page image {img['url'][:70]}")
            return self._choice(row, 0.9)
        return None

    def _generate_timed(self, scene: Scene, prompt: str, seed_var: int) -> dict:
        """One AI image with honest progress: a note while it runs past SLOW_IMAGE_S and its measured time after.
        Never promises a fixed duration; the measured elapsed is the truth."""
        timer = None
        if self.slow_remote():
            timer = threading.Timer(self.SLOW_IMAGE_S, lambda: self._note(
                f"{scene.id}   AI image still rendering after {self.SLOW_IMAGE_S:.0f}s on the remote server; still working, not stuck"))
            timer.daemon = True
            timer.start()
        t0 = time.monotonic()
        try:
            chosen = {"required_subjects": scene.required_visual_subjects} if scene.required_visual_subjects else {}
            return self.generator.generate(prompt, scene_text=scene.narration, variation=seed_var, style=self.style_override, **chosen)
        finally:
            if timer is not None:
                timer.cancel()
            elapsed = time.monotonic() - t0
            if self.slow_remote() and elapsed >= self.SLOW_IMAGE_S:
                self._note(f"{scene.id}   AI image took {int(elapsed // 60)}m {int(elapsed % 60):02d}s on the remote server")

    def slow_remote(self) -> bool:
        """True when the only image source is the remote server (CPU fallback on the Dell shim: minutes per image)."""
        return str(getattr(self.s, "image_backend", "")) == "remote"

    def _note(self, msg: str) -> None:
        log.info(msg)
        if self.on_note:
            try:
                self.on_note(msg)
            except Exception:  # noqa: BLE001 - logging must never break a render
                pass

    def effective_style(self) -> str:
        from app.services.media.imagegen import normalize_style
        return normalize_style(self.style_override) or normalize_style(getattr(self.s, "image_style", "")) or "photo"

    def _gen_ok(self) -> bool:
        return any(s["available"] for s in self.generator.status())

    def _fetch(self, c: Candidate, query: str) -> dict | None:
        existing = [r for r in self.lib.all() if r["source_url"] == c.url]
        if existing:
            return existing[0]
        dest = self.dl_dir / safe_name(Path(urlparse(c.download_url).path).name or "img.jpg")
        try:
            self._download(c.download_url, dest)
            attribution = c.attribution or f"{c.title} by {c.creator or 'unknown'} ({c.license or 'licence unknown'}), via {c.source}"
            return self.lib.add(dest, source=c.source, source_url=c.url, title=c.title, creator=c.creator,
                                license=c.license, attribution=attribution, tags=tokens(query))
        except (UnsafeInput, ValueError, requests.RequestException, OSError) as exc:
            log.info("skip candidate %s: %s", c.url[:80], exc)
            return None

    def _offline(self, scene: Scene) -> MediaChoice:
        p = offline_card(self.dl_dir / f"offline_{scene.id}.jpg", scene.headline)
        return MediaChoice(asset_id=f"offline_{scene.id}", path=str(p), source="offline-placeholder",
                           title="offline placeholder", kind="generated", score=0.0)

    @staticmethod
    def _choice(row: dict, score: float) -> MediaChoice:
        return MediaChoice(asset_id=row["id"], path=row["path"], source=row["source"], source_url=row["source_url"],
                           title=row["title"] or "", creator=row["creator"] or "", license=row["license"] or "",
                           attribution=row["attribution"] or "", kind="image", score=round(score, 3))

    def assign(self, scenes: list[Scene], visual: VisualSource, allow_offline: bool = False,
               progress: Callable[[int, int], None] | None = None) -> list[str]:
        """Pick media for every photo scene. Returns scene ids that need user attention."""
        used_ids: set[str] = set()
        used_hashes: list[str] = []
        attention: list[str] = []
        todo = [s for s in scenes if s.layout.value in ("photo_headline", "stat")]
        for i, s in enumerate(todo):
            if s.media and s.media.path and Path(s.media.path).exists():  # user-picked asset is kept
                used_ids.add(s.media.asset_id)
                continue
            ch = self.choose(s, used_ids, used_hashes, visual, allow_offline)
            if ch is None:
                attention.append(s.id)
                continue
            s.media = ch
            used_ids.add(ch.asset_id)
            row = self.lib.get(ch.asset_id)
            if row and row["dhash"]:
                used_hashes.append(row["dhash"])
                self.lib.mark_used(ch.asset_id)
            if progress:
                progress(i + 1, len(todo))
        return attention
