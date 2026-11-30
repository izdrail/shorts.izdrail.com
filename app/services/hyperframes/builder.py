"""Stage G: translate the validated scene plan into an editable HyperFrames project:
index.html (scene hosts, audio), compositions/<scene>.html, assets/{media,audio,vendor}."""
from __future__ import annotations
import html
import json
import re
import shutil
from datetime import datetime
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape
from markupsafe import Markup, escape
from PIL import Image

from app.schemas.models import LayoutType, Scene, ScenePlan, Script, StyleProfile
from app.services.jsonio import write_text_atomic
from app.services.captions.align import caption_groups
from app.services.hyperframes.audio import duck_music, make_music, make_whoosh
from app.services.voice.tts import audio_duration

HF_DIR = Path(__file__).resolve().parents[3] / "hyperframes"


def _norm(w: str) -> str:
    return re.sub(r"[^\w]", "", w.lower())


def clean_credit(creator: str, source: str) -> str:
    c = html.unescape(re.sub(r"<[^>]+>", "", creator or "")).strip()
    c = re.sub(r"\s+", " ", c)
    parts = [x for x in (c[:28], source if source and not source.startswith("offline") else "") if x]
    return " \u00b7 ".join(parts)[:52]


def prepare_image(src: Path, dest: Path, width: int, height: int, drift: float, focus_y: float = 0.4) -> None:
    """Cover-crop to (width*drift) x (height*drift) so the slow push never reveals edges."""
    tw, th = int(width * drift) + 4, int(height * drift) + 4
    with Image.open(src) as im:
        im = im.convert("RGB")
        scale = max(tw / im.width, th / im.height)
        nw, nh = int(im.width * scale + 0.5), int(im.height * scale + 0.5)
        im = im.resize((nw, nh), Image.LANCZOS)
        left = (nw - tw) // 2
        top = int((nh - th) * focus_y)
        im.crop((left, top, left + tw, top + th)).save(dest, "JPEG", quality=90, optimize=True)


def emphasize(headline: str, words: list[str]) -> Markup:
    esc = str(escape(headline))
    for w in words:
        if not w:
            continue
        pat = re.compile(rf"\b({re.escape(str(escape(w)))})\b", re.I)
        if pat.search(esc):
            esc = pat.sub(r"<em>\1</em>", esc, count=1)
            break
    return Markup(esc)


TRANSITIONS = {"gold_edge_slide": "Gold edge slide (reference look)", "fade": "Cross-fade", "slide_left": "Slide in from the right",
               "slide_right": "Slide in from the left", "wipe_up": "Wipe up", "wipe_down": "Wipe down",
               "circle": "Circle reveal", "zoom_in": "Zoom in", "none": "None (quick fade)"}


class HyperframesBuilder:
    def __init__(self, style: StyleProfile, hf_templates: Path | None = None, hf_version: str = "0.9.100", default_transition: str = "gold_edge_slide"):
        self.default_transition = default_transition if default_transition in TRANSITIONS else "gold_edge_slide"
        self.style = style
        self.hf_version = hf_version
        root = hf_templates or HF_DIR
        self.env = Environment(loader=FileSystemLoader([str(root / "templates"), str(root / "components")]),
                               autoescape=select_autoescape(["html", "j2"], default=True),
                               undefined=StrictUndefined, trim_blocks=True, lstrip_blocks=True)
        self.root = root

    def ctx(self) -> dict:
        s = self.style
        return {"c": s.canvas, "p": s.palette, "t": s.typography, "m": s.motion, "S": s}

    def _tr(self, sc) -> str:
        t = self.default_transition if sc.transition == "auto" else sc.transition
        return t if t in TRANSITIONS else "gold_edge_slide"

    def build(self, project_dir: Path, plan: ScenePlan, script: Script, *, voice_wav: Path, cache_dir: Path,
              music: bool = True, sfx: bool = True, captions: bool = False, series: str = "Weekly Brief",
              lang: str = "en", date_text: str | None = None, palette: dict | None = None,
              music_file: Path | None = None, music_volume: float = 0.6) -> Path:
        hf = project_dir / "hf"
        if hf.exists():
            shutil.rmtree(hf)
        for d in ("compositions", "assets/media", "assets/audio", "assets/vendor", "assets/fonts"):
            (hf / d).mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.root / "assets" / "vendor" / "gsap.min.js", hf / "assets/vendor/gsap.min.js")
        voice_dst = hf / "assets/audio/voice.wav"
        shutil.copy2(voice_wav, voice_dst)
        voice_dur = audio_duration(voice_dst)
        c, m, L = self.style.canvas, self.style.motion, self.style.layouts
        T = float(m["scene_transition"]["duration_s"])
        date_text = date_text or datetime.now().strftime("%B %Y").upper()
        n = len(plan.scenes)
        hosts, sfx_clips = [], []
        from app.services.planning.planner import card_title
        brand = series.strip()
        base = {**self.ctx(), "series": (brand or card_title(script.title)).upper()}
        if palette:
            base["p"] = palette
        for i, sc in enumerate(plan.scenes):
            tr = self._tr(sc)
            has_tr = i > 0 and tr != "none"
            nxt_tr = i + 1 < n and self._tr(plan.scenes[i + 1]) != "none"
            dur = round(sc.duration + (T if nxt_tr else 0.0), 3)
            speech0 = (sc.words[0].start - sc.start) if sc.words else (0.3 if i else 0.0)
            extra = {"sid": sc.id, "dur": dur, "has_transition": has_tr, "tr": tr, "T": T, "t0": T if has_tr else 0.0,
                     "stagger": sc.animation.stagger_s}
            if sc.layout in (LayoutType.photo_headline, LayoutType.stat):
                tpl = "scene_photo.html.j2"
                drift = m["photo_drift"]["scale_to"]
                photo_h = int(c["height"] * L["photo_headline"]["photo_height_frac"])
                img_w, img_h = int(c["width"] * drift) + 4, int(photo_h * drift) + 4
                if not sc.media or not Path(sc.media.path).exists():
                    raise ValueError(f"scene {sc.id} has no media; pick or generate an asset first")
                dst = hf / f"assets/media/{sc.id}.jpg"
                prepare_image(Path(sc.media.path), dst, c["width"], photo_h, drift)
                extra.update({
                    "stat": sc.layout == LayoutType.stat, "photo_h": photo_h, "img_w": img_w, "img_h": img_h,
                    "fade_h": int(c["height"] * L["photo_headline"]["photo_fade_frac"]),
                    "L": L["photo_headline"], "img_src": f"assets/media/{sc.id}.jpg",
                    "credit": clean_credit(sc.media.creator, sc.media.source), "kicker": sc.kicker,
                    "headline_html": emphasize(sc.headline, sc.emphasis_words),
                    "stat_value": sc.stat_value, "stat_label": sc.stat_label or sc.headline,
                    "t_text": round(max((T if has_tr else 0.0) + 0.45, speech0 + 0.05), 3)})
            elif sc.layout == LayoutType.title:
                tpl = "scene_title.html.j2"
                words = sc.headline.split()
                line1, line2 = (words[0], " ".join(words[1:])) if len(words) > 1 else (sc.headline, "")
                tl = L["title"]
                heard = {_norm(w.word): w.start - sc.start for w in sc.words}
                t1 = max(0.9, heard.get(_norm(line1), 1.0) - 0.05)
                t2 = max(t1 + 0.35, heard.get(_norm(line2.split()[0]), t1 + 0.6) - 0.05) if line2 else t1 + 0.4
                extra.update({
                    "inset": int(c["safe_margin_px"]), "star_y": int(c["height"] * tl["star_y"]),
                    "over_y": int(c["height"] * tl["over_title_y"]), "title_y": int(c["height"] * tl["title_y"]),
                    "line_h": int(self.style.typography["display"]["title_px"] * self.style.typography["display"]["line_height"]),
                    "sub_y": int(c["height"] * tl["subtitle_y"]), "date_y": int(c["height"] * tl["date_y"]),
                    "over": "THE" if brand and not brand.lower().startswith("the ") else "", "line1": line1, "line2": line2,
                    "subtitle": sc.kicker, "date_text": date_text, "t1": round(t1, 3), "t2": round(t2, 3)})
            else:
                tpl = "scene_outro.html.j2"
                words = sc.headline.split()
                line1, line2 = (words[0], " ".join(words[1:])) if len(words) > 1 else (sc.headline, "")
                ol = L["outro"]
                has_sub = bool(re.search(r"subscribe", sc.narration, re.I))
                tail = re.split(r"(?i)subscribe\s*", sc.narration, maxsplit=1)
                more = tail[1].strip(" .") if has_sub and len(tail) > 1 else ""
                t_sub = next((w.start - sc.start for w in sc.words if _norm(w.word) == "subscribe"), 2.0)
                extra.update({
                    "inset": int(c["safe_margin_px"]), "lead": "That's your" if re.match(r"(?i)that'?s your", sc.narration) else "Thanks for watching",
                    "title_y": int(c["height"] * ol["title_y"]), "lead_y": int(c["height"] * ol["over_title_y"]),
                    "line_h": int(self.style.typography["display"]["title_px"] * self.style.typography["display"]["line_height"]),
                    "line1": line1, "line2": line2, "pill": "SUBSCRIBE" if has_sub else "",
                    "more": more or "for more", "pill_w": ol["pill_w"], "pill_h": ol["pill_h"],
                    "pill_y": int(c["height"] * ol["pill_y"]), "more_y": int(c["height"] * ol["sub_y"]),
                    "t_pill": round(max(1.6, t_sub - 0.2), 3)})
            (hf / "compositions" / f"{sc.id}.html").write_text(self.env.get_template(tpl).render(**{**base, **extra}), "utf-8")
            hosts.append({"id": sc.id, "start": sc.start, "dur": dur, "track": 1, "kind": "graphics", "z": 10 + i})
            if sfx and has_tr and sc.sfx:
                sfx_clips.append({"id": f"sfx-{sc.id}", "start": round(max(0.0, sc.start - 0.05), 3), "vol": 0.5})
        if captions:
            all_words = [w for s in plan.scenes for w in s.words]
            groups = []
            for gi, g in enumerate(caption_groups(all_words, 4, 26)):
                start = g[0].start
                end = g[-1].end + 0.15
                groups.append({"n": gi, "start": round(start, 3), "dur": round(end - start, 3),
                               "words": [{"word": w.word, "start": round(w.start, 3), "end": round(w.end, 3)} for w in g]})
            cap_y = int(c["height"] * 0.865)
            (hf / "compositions/captions.html").write_text(
                self.env.get_template("captions.html.j2").render(**{**base, "groups": groups, "y": cap_y}), "utf-8")
            hosts.append({"id": "captions", "start": 0, "dur": plan.duration, "track": 2, "kind": "captions", "z": 100})
        music_on = False
        if music:
            cache_dir.mkdir(parents=True, exist_ok=True)
            bed = music_file if music_file else make_music(cache_dir / f"music_bed_{int(max(plan.duration, 10)) + 1}.wav", max(plan.duration, 10))
            duck_music(bed, voice_dst, hf / "assets/audio/music.wav", plan.duration,
                       float(self.style.audio.get("duck_db", -12)) * -1)
            music_on = True
        if sfx_clips:
            make_whoosh(hf / "assets/audio/whoosh.wav")
        variables = [
            {"id": "series", "type": "string", "label": "Series title", "default": brand},
            {"id": "accent", "type": "color", "label": "Accent (gold)", "default": (palette or self.style.palette)["gold"]},
        ]
        index = self.env.get_template("index.html.j2").render(
            **{**base, "lang": lang, "variables": json.dumps(variables), "duration": plan.duration, "hosts": hosts,
               "voice_dur": round(voice_dur, 3), "music": music_on, "music_volume": music_volume,
               "music_fade": 2.0, "sfx": sfx_clips})
        (hf / "index.html").write_text(index, "utf-8")
        write_text_atomic(hf / "hyperframes.json", json.dumps({
            "$schema": "https://hyperframes.heygen.com/schema/hyperframes.json",
            "registry": "https://raw.githubusercontent.com/heygen-com/hyperframes/main/registry",
            "paths": {"blocks": "compositions", "components": "compositions/components", "assets": "assets"},
            "media": {"autoProxy": True}}, indent=2))
        write_text_atomic(hf / "meta.json", json.dumps({"id": project_dir.name, "name": script.title,
                                                   "createdAt": datetime.now().isoformat()}, indent=2))
        write_text_atomic(hf / "package.json", json.dumps({
            "name": project_dir.name, "private": True, "type": "module",
            "scripts": {"dev": f"npx --yes hyperframes@{self.hf_version} preview", "check": f"npx --yes hyperframes@{self.hf_version} check",
                        "render": f"npx --yes hyperframes@{self.hf_version} render"}}, indent=2))
        return hf
