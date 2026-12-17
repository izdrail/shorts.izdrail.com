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


_FF_FAMILY = re.compile(r"font-family:\s*([^;}\"]+)")
_GENERIC = {"serif", "sans-serif", "monospace", "cursive", "fantasy", "system-ui", "inherit", "initial"}


def ensure_font_faces(doc: str) -> str:
    """The renderer cannot supply fonts outside its auto-resolved list, so every family a composition
    names needs an @font-face. Add a local() one for each family that lacks it (idempotent; any
    existing declaration, e.g. the host's baked block, wins). Works for every template family."""
    declared = {m.lower() for m in re.findall(r"@font-face\s*\{[^}]*?font-family:\s*['\"]?([^;'\"}]+)", doc)}
    need = []
    for grp in _FF_FAMILY.findall(doc):
        for fam in grp.split(","):
            fam = fam.strip().strip("'\"")
            if fam and fam.lower() not in _GENERIC and fam.lower() not in declared and fam not in need:
                need.append(fam)
    if not need:
        return doc
    block = "\n".join(
        "@font-face { font-family:'%s'; src:local('%s'); font-weight:100 900; font-style:normal; font-display:swap; }"
        % (f, f) for f in need)
    return doc.replace("<style>", "<style>\n" + block, 1) if "<style>" in doc else doc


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



def title_layout(headline: str, canvas: dict, style: StyleProfile) -> dict:
    """Split the title into balanced lines and scale the font so the block always clears
    the subtitle and date rows. Long chat-pasted titles used to wrap tall and fail the
    hyperframes content_overlap check against #s01-date."""
    tl = style.layouts["title"]
    disp = style.typography["display"]
    base_px, lh = float(disp["title_px"]), float(disp["line_height"])
    usable = canvas["width"] - 2 * int(canvas.get("safe_margin_px", 0))
    avail = canvas["height"] * (tl["subtitle_y"] - tl["title_y"]) - 24  # subtitle sits above the date row
    words = headline.split() or [headline]

    def wrap(target: int, k: int) -> list[str]:
        lines: list[str] = []
        cur = ""
        for w in words:
            cand = (cur + " " + w).strip()
            if cur and len(cand) > target and len(lines) < k - 1:
                lines.append(cur)
                cur = w
            else:
                cur = cand
        if cur or not lines:
            lines.append(cur)
        return lines

    lines = [headline]
    px = base_px
    for k in (1, 2, 3):
        target = max(1, -(-len(" ".join(words)) // k))
        lines = wrap(target, k)
        longest = max(1, max(len(ln) for ln in lines))
        px = min(base_px, usable / (longest * 0.56), avail / (len(lines) * lh))
        if px >= base_px * 0.55 or k == 3:
            break
    px = max(48.0, px)  # never shrink to unreadable; still capped to the frame width
    return {"lines": lines, "font_px": int(px), "line_h": int(px * lh)}


def outro_title_layout(headline: str, canvas: dict, style: StyleProfile, *, pill: bool) -> dict:
    """Measure reference outro text using its bundled display font and reserve the CTA/caption rows."""
    from PIL import ImageFont
    inset = int(canvas.get("safe_margin_px", 0)) + 36
    title_y = int(canvas["height"] * style.layouts["outro"]["title_y"])
    bottom = int(canvas["height"] * (style.layouts["outro"]["pill_y"] if pill else 0.76))
    usable = canvas["width"] - 2 * inset
    height = bottom - title_y - 30
    font_path = HF_DIR.parent / "fonts" / "PlayfairDisplay[wght].ttf"
    words = headline.split() or [headline]

    def wrap(font, max_width):
        lines, text = [], ""
        for word in words:
            next_line = f"{text} {word}".strip()
            if text and font.getlength(next_line) > max_width:
                lines.append(text)
                text = word
            else:
                text = next_line
        if text:
            lines.append(text)
        return lines

    for size in range(min(130, int(style.typography["display"]["title_px"])), 39, -2):
        font = ImageFont.truetype(str(font_path), size)
        font.set_variation_by_axes([700])
        lines = wrap(font, usable * 0.94)
        line_height = round(size * 1.14)
        if len(lines) <= 4 and len(lines) * line_height <= height and all(font.getlength(line) <= usable * 0.94 for line in lines):
            return {"outro_lines": lines, "outro_size": size, "outro_line_height": line_height, "outro_inset": inset}
    # The full title stays in the project and metadata. Only an extreme display title is shortened.
    size = 40
    font = ImageFont.truetype(str(font_path), size)
    font.set_variation_by_axes([700])
    lines = wrap(font, usable * 0.94)[:4] or [""]
    for i in range(len(lines)):
        while lines[i] and font.getlength(lines[i] + "…") > usable * 0.94:
            lines[i] = lines[i][:-1]
    lines[-1] = lines[-1].rstrip() + "…"
    return {"outro_lines": lines, "outro_size": size, "outro_line_height": 46, "outro_inset": inset}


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
    def __init__(self, style: StyleProfile, hf_templates: Path | None = None, hf_version: str = "0.9.100",
                 default_transition: str = "gold_edge_slide", style_id: str = ""):
        self.default_transition = default_transition if default_transition in TRANSITIONS else "gold_edge_slide"
        self.style = style
        self.style_id = style_id
        self.hf_version = hf_version
        root = hf_templates or HF_DIR
        # A style may override any shared template or component under
        # hyperframes/styles/<style_id>/{templates,components}; whatever it does not
        # override falls back to the shared templates, so the reference look is unchanged.
        search: list[str] = []
        if style_id:
            from app.services.styles import family_dir, family_of, overrides_dir
            dirs = [overrides_dir(style_id, root)]
            fam = family_of(style_id, root)
            if fam:
                dirs.append(family_dir(fam, root))  # layout family shared by several styles
            for base in dirs:
                for sub in ("templates", "components"):
                    d = base / sub
                    if d.is_dir():
                        search.append(str(d))
        search += [str(root / "templates"), str(root / "components")]
        self.env = Environment(loader=FileSystemLoader(search),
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
              music_file: Path | None = None, music_volume: float = 0.6, news_illustration: bool = False) -> Path:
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
        source_date = bool(date_text and date_text.startswith("SOURCE"))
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
                    "credit": ("AI ILLUSTRATION · NOT SOURCE IMAGERY" if news_illustration and sc.media.source == "ai-generated"
                               else clean_credit(sc.media.creator, sc.media.source)), "kicker": sc.kicker,
                    "headline_html": emphasize(sc.headline, sc.emphasis_words),
                    "stat_value": sc.stat_value, "stat_label": sc.stat_label or sc.headline,
                    "t_text": round(max((T if has_tr else 0.0) + 0.45, speech0 + 0.05), 3)})
            elif sc.layout == LayoutType.title:
                tpl = "scene_title.html.j2"
                tl = L["title"]
                lay = title_layout(sc.headline, c, self.style)
                lines = lay["lines"]
                heard = {_norm(w.word): w.start - sc.start for w in sc.words}
                times: list[float] = []
                for li, ln in enumerate(lines):
                    first = _norm(ln.split()[0]) if ln.split() else ""
                    prev = times[-1] if times else 0.55
                    times.append(round(max(prev + 0.35, heard.get(first, prev + 0.6) - 0.05), 3))
                extra.update({
                    "inset": int(c["safe_margin_px"]), "star_y": int(c["height"] * tl["star_y"]),
                    "over_y": int(c["height"] * tl["over_title_y"]), "title_y": int(c["height"] * tl["title_y"]),
                    "line_h": lay["line_h"], "font_px": lay["font_px"], "lines": lines, "times": times,
                    "sub_y": int(c["height"] * tl["subtitle_y"]), "date_y": int(c["height"] * tl["date_y"]),
                    "over": "THE" if brand and not brand.lower().startswith("the ") else "",
                    "line1": lines[0], "line2": " ".join(lines[1:]),
                    "subtitle": sc.kicker, "date_text": date_text, "source_date": source_date,
                    "t1": times[0], "t2": (times[1] if len(times) > 1 else times[0] + 0.4)})
            else:
                tpl = "scene_outro.html.j2"
                words = sc.headline.split()
                line1, line2 = (words[0], " ".join(words[1:])) if len(words) > 1 else (sc.headline, "")
                ol = L["outro"]
                has_sub = bool(re.search(r"subscribe", sc.narration, re.I))
                tail = re.split(r"(?i)subscribe\s*", sc.narration, maxsplit=1)
                more = tail[1].strip(" .") if has_sub and len(tail) > 1 else ""
                t_sub = next((w.start - sc.start for w in sc.words if _norm(w.word) == "subscribe"), 2.0)
                extra.update(outro_title_layout(sc.headline, c, self.style, pill=has_sub))
                extra.update({
                    "inset": int(c["safe_margin_px"]), "lead": "That's your" if re.match(r"(?i)that'?s your", sc.narration) else "Thanks for watching",
                    "title_y": int(c["height"] * ol["title_y"]), "lead_y": int(c["height"] * ol["over_title_y"]),
                    "line_h": int(self.style.typography["display"]["title_px"] * self.style.typography["display"]["line_height"]),
                    "line1": line1, "line2": line2, "pill": "SUBSCRIBE" if has_sub else "",
                    "more": more or "for more", "pill_w": ol["pill_w"], "pill_h": ol["pill_h"],
                    "pill_y": int(c["height"] * ol["pill_y"]), "more_y": int(c["height"] * ol["sub_y"]),
                    "t_pill": round(max(1.6, t_sub - 0.2), 3)})
            (hf / "compositions" / f"{sc.id}.html").write_text(
                ensure_font_faces(self.env.get_template(tpl).render(**{**base, **extra})), "utf-8")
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
                ensure_font_faces(self.env.get_template("captions.html.j2").render(
                    **{**base, "groups": groups, "y": cap_y})), "utf-8")
            hosts.append({"id": "captions", "start": 0, "dur": plan.duration, "track": 2, "kind": "captions", "z": 100})
        music_on = False
        if music:
            cache_dir.mkdir(parents=True, exist_ok=True)
            bed = music_file if music_file else make_music(cache_dir / f"music_bed_{int(max(plan.duration, 10)) + 1}.wav", max(plan.duration, 10))
            duck_music(bed, voice_dst, hf / "assets/audio/music.wav", plan.duration,
                       float(self.style.audio.get("duck_db", -14)) * -1)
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
