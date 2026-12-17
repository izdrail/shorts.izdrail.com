"""Local media library: searchable metadata and lightweight semantic matching (TF-IDF cosine over
title, tags, creator and source query). Optional embedding backends can replace `similarity`."""
from __future__ import annotations
import hashlib
import json
import math
import re
import shutil
import time
import uuid
from collections import Counter
from pathlib import Path

from PIL import Image

from app.database.db import Database
from app.services.planning.keywords import STOP


def tokens(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]{3,}", text.lower()) if w not in STOP]


def dhash(img: Image.Image, size: int = 8) -> str:
    g = img.convert("L").resize((size + 1, size), Image.LANCZOS)
    px = list(g.getdata())
    bits = 0
    for r in range(size):
        for c in range(size):
            bits = (bits << 1) | (px[r * (size + 1) + c] > px[r * (size + 1) + c + 1])
    return f"{bits:016x}"


def hamming(a: str, b: str) -> int:
    return bin(int(a, 16) ^ int(b, 16)).count("1")


def similarity(query: str, doc: str, idf: dict[str, float] | None = None) -> float:
    q, d = Counter(tokens(query)), Counter(tokens(doc))
    if not q or not d:
        return 0.0
    idf = idf or {}
    w = lambda t: idf.get(t, 1.0)
    dot = sum(q[t] * d[t] * w(t) ** 2 for t in q if t in d)
    nq = math.sqrt(sum((c * w(t)) ** 2 for t, c in q.items()))
    nd = math.sqrt(sum((c * w(t)) ** 2 for t, c in d.items()))
    return dot / (nq * nd) if nq and nd else 0.0


class MediaLibrary:
    def __init__(self, db: Database, root: Path):
        self.db, self.root = db, root
        root.mkdir(parents=True, exist_ok=True)

    def add(self, src: Path, *, source: str, source_url: str = "", title: str = "", creator: str = "",
            license: str = "", attribution: str = "", tags: list[str] | None = None) -> dict:
        """Validate the image, copy it into the library, record metadata. Returns the asset row."""
        with Image.open(src) as im:
            im.verify()
        with Image.open(src) as im:
            w, h = im.size
            if w < 400 or h < 300:
                raise ValueError(f"image too small ({w}x{h})")
            dh = dhash(im)
        sha = hashlib.sha256(src.read_bytes()).hexdigest()
        with self.db.conn() as c:
            row = c.execute("SELECT * FROM assets WHERE sha256=? OR (source_url<>'' AND source_url=?)",
                            (sha, source_url)).fetchone()
            if row:
                return dict(row)
        aid = uuid.uuid4().hex[:12]
        ext = src.suffix.lower() or ".jpg"
        dest = self.root / f"{aid}{ext}"
        shutil.copy2(src, dest)
        with self.db.conn() as c:
            c.execute("INSERT INTO assets(id,path,kind,source,source_url,title,creator,license,attribution,tags,width,"
                      "height,dhash,sha256,created_at,uses) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)",
                      (aid, str(dest), "image", source, source_url, title, creator, license, attribution,
                       json.dumps(tags or []), w, h, dh, sha, time.time()))
            return dict(c.execute("SELECT * FROM assets WHERE id=?", (aid,)).fetchone())

    def set_display_keywords(self, aid: str, scene_id: str, keywords: list[str]) -> None:
        """Persist typed, bounded, display-safe scene keywords actually used for one generation.
        Keyed by (asset, scene) so a byte-identical asset shared by scenes keeps each scene's own
        provenance. INSERT OR IGNORE: provenance is immutable once written."""
        clean = []
        for word in keywords:
            w = "".join(ch for ch in str(word).strip() if ch.isprintable())[:80]
            if w and w not in clean:
                clean.append(w)
            if len(clean) == 8:
                break
        if not clean:
            return
        with self.db.conn() as c:
            c.execute("INSERT OR IGNORE INTO asset_scene_keywords(asset_id,scene_id,keywords,created_at) "
                      "VALUES(?,?,?,?)", (aid, scene_id, json.dumps(clean), time.time()))

    def display_keywords(self, row: dict | None, scene_id: str) -> list[str] | None:
        """Only keywords explicitly saved for this scene's generation; older assets have none."""
        if not row:
            return None
        with self.db.conn() as c:
            r = c.execute("SELECT keywords FROM asset_scene_keywords WHERE asset_id=? AND scene_id=?",
                          (row["id"], scene_id)).fetchone()
        if not r:
            return None
        try:
            value = json.loads(r["keywords"])
        except (TypeError, ValueError, KeyError):
            return None
        return [w for w in value if isinstance(w, str)][:8] if isinstance(value, list) else None

    def all(self) -> list[dict]:
        with self.db.conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM assets ORDER BY created_at DESC")]

    def get(self, aid: str) -> dict | None:
        with self.db.conn() as c:
            r = c.execute("SELECT * FROM assets WHERE id=?", (aid,)).fetchone()
        return dict(r) if r else None

    def search(self, query: str, limit: int = 5, exclude: set[str] | None = None) -> list[tuple[float, dict]]:
        exclude = exclude or set()
        rows = [r for r in self.all() if r["id"] not in exclude and Path(r["path"]).exists()]
        if not rows:
            return []
        df = Counter()
        docs = {}
        for r in rows:
            doc = " ".join([r["title"] or "", r["creator"] or "", " ".join(json.loads(r["tags"] or "[]"))])
            docs[r["id"]] = doc
            df.update(set(tokens(doc)))
        n = len(rows)
        idf = {t: math.log((n + 1) / (c + 0.5)) + 1 for t, c in df.items()}
        scored = sorted(((similarity(query, docs[r["id"]], idf), r) for r in rows), key=lambda x: -x[0])
        return [s for s in scored[:limit] if s[0] > 0]

    def delete(self, asset_ids: list[str], keep_root: Path | None = None) -> int:
        """Remove assets (file + row). Only files inside the library directory are ever unlinked."""
        root = (keep_root or self.root).resolve()
        n = 0
        for aid in asset_ids:
            row = self.get(aid)
            if not row:
                continue
            f = Path(row["path"]).resolve()
            if root in f.parents:
                f.unlink(missing_ok=True)
            with self.db.conn() as c:
                c.execute("DELETE FROM assets WHERE id=?", (aid,))
            n += 1
        return n

    def mark_used(self, aid: str) -> None:
        with self.db.conn() as c:
            c.execute("UPDATE assets SET uses=uses+1 WHERE id=?", (aid,))
