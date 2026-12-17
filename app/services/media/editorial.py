"""Small source-grounding and lettering hints for managed news illustrations.

Neither literal matching nor OCR verifies what an image depicts. Review decisions are manual.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from PIL import Image, ImageOps

_NAMED = re.compile(r"\b[A-Z][A-Za-z'-]{2,}(?:\s+[A-Z][A-Za-z'-]{2,}){1,4}\b")
_QUOTED = re.compile(r'["“]([^"”\n]{5,64})["”]')
_IMAGE_LAYOUTS = {"photo_headline", "stat"}


def _norm(text: str) -> str:
    return " ".join(re.findall(r"[\w'-]+", text.lower().replace("’", "'")))


def _has(phrase: str, text: str) -> bool:
    return bool(phrase and f" {phrase} " in f" {text} ")


def scene_subjects(source: str, title: str, narration: str, visual: str) -> tuple[str, ...]:
    """Choose literal, source-backed names, preferring a scene's visual hint and named title focus."""
    source, title, narration, visual = (" ".join(s.split()) for s in (source[:4000], title, narration, visual))
    if not source:
        return ()
    source_n, title_n, narration_n, visual_n = map(_norm, (source, title, narration, visual))
    quoted = {_norm(q) for q in _QUOTED.findall(source)}
    ranked = {}
    for text in (visual, narration, title, source):
        for hit in _NAMED.finditer(text):
            words = hit.group().split()
            for count in range(2, min(5, len(words)) + 1):
                for start in range(len(words) - count + 1):
                    candidate = ' '.join(words[start:start + count]).strip(" .,:;'\"")
                    name = _norm(candidate)
                    if not (len(candidate) <= 58 and _has(name, source_n)):
                        continue
                    v, n, t = (_has(name, record) for record in (visual_n, narration_n, title_n))
                    if not (v or n or t):
                        continue
                    score = 10 * (name in quoted) + 6 * v + 3 * n + 4 * t + count / 10
                    if name not in ranked or score > ranked[name][0]:
                        ranked[name] = (score, candidate)
    out = []
    for name, (_, candidate) in sorted(ranked.items(), key=lambda item: (-item[1][0], item[0])):
        if any(_has(name, _norm(p)) or _has(_norm(p), name) for p in out):
            continue
        out.append(candidate)
        if len(out) == 1:  # one scene focus, not a second competing subject
            break
    return tuple(out)



def review_context(req, scene, script_title: str, digest: str) -> str:
    """Hash the editorial claim, not the whole draft/review state or scene timings."""
    targets = scene.required_visual_subjects or scene_subjects(req.source_text, script_title or req.topic,
                                                               scene.narration, scene.visual_description)
    context = {
        "image": digest, "scene": scene.id, "layout": str(scene.layout.value), "title": script_title,
        "series": req.series_title, "overlay": scene.headline, "kicker": scene.kicker,
        "spoken": scene.narration, "visual": scene.visual_description, "required_subjects": targets,
        "stat_value": scene.stat_value, "stat_label": scene.stat_label,
        "source": [req.topic, req.source_url, req.source_name, req.published_at, req.source_text],
    }
    return hashlib.sha256(json.dumps(context, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()

def fingerprint(path: Path, limit: int = 16 * 1024 * 1024) -> str:
    h = hashlib.sha256()
    count = 0
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(65536), b''):
            count += len(block)
            if count > limit:
                raise ValueError('Image is too large for editorial review')
            h.update(block)
    return h.hexdigest() if count else ''


def needs_image(layout: str) -> bool:
    return layout in _IMAGE_LAYOUTS


def lettering_hint(path: Path, timeout: float = 3.0) -> str:
    """Optional local OCR hint. No text leaves this function; an unflagged image still needs review."""
    binary = shutil.which('tesseract')
    if not binary:
        return 'unavailable'
    try:
        if path.stat().st_size > 16 * 1024 * 1024:
            return 'unavailable'
        with Image.open(path) as src:
            w, h = src.size
            if w * h > 16_000_000:
                return 'unavailable'
            # Scan the middle of the raw illustration, not the title, credits or subtitles added by the renderer.
            center = src.crop((w // 10, h // 8, w * 9 // 10, h * 7 // 8))
            center.thumbnail((1000, 1000))
            png = io.BytesIO()
            ImageOps.autocontrast(ImageOps.grayscale(center)).save(png, format='PNG')
        proc = subprocess.run([binary, 'stdin', 'stdout', '-l', 'eng', '--psm', '11', 'tsv'], input=png.getvalue(),
                              capture_output=True, timeout=timeout, env={**os.environ, 'OMP_THREAD_LIMIT': '1'})
        if proc.returncode:
            return 'unavailable'
        rows = csv.DictReader(io.StringIO(proc.stdout.decode('utf-8', errors='replace')), delimiter='\t')
        for row in rows:
            confidence = float(row.get('conf') or -1)
            if confidence >= 48 and re.search(r'[A-Za-z]{4,}', row.get('text') or ''):
                return 'possible_lettering'
        return 'not_detected'
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return 'unavailable'
