"""Display-safe per-scene image keywords: persistence, dedup, migration, retry recovery."""
import json
import sqlite3
import threading

import pytest
from PIL import Image

from app.database.db import Database
from app.schemas.models import GenerationRequest, Scene, ScenePlan, Script
from app.services.media.discovery import MediaDiscovery
from app.services.media.imagegen import JobImageCapacityHold, RemoteBackend
from app.services.media.library import MediaLibrary


def _img(path, color):
    Image.new('RGB', (512, 512), color).save(path)
    return path


def test_keywords_are_scene_keyed_so_byte_dedup_never_overwrites(tmp_path):
    db = Database(tmp_path / "scene-assets.db")
    lib = MediaLibrary(db, tmp_path / "lib")
    a = lib.add(_img(tmp_path / "a.jpg", 'red'), source="ai-generated")
    b = lib.add(_img(tmp_path / "b.jpg", 'red'), source="ai-generated")
    assert a["id"] == b["id"]  # byte dedup returns the same asset
    lib.set_display_keywords(a["id"], "s02", ["Tesla Stock"])
    lib.set_display_keywords(a["id"], "s03", ["EU Vote"])
    assert lib.display_keywords(a, "s02") == ["Tesla Stock"]
    assert lib.display_keywords(a, "s03") == ["EU Vote"]
    # immutable: a later write for the same scene cannot rewrite provenance
    lib.set_display_keywords(a["id"], "s02", ["Other"])
    assert lib.display_keywords(a, "s02") == ["Tesla Stock"]
    assert lib.display_keywords(a, "s04") is None


def test_old_global_and_per_project_dbs_migrate_and_downgrade_stays_writable(tmp_path):
    # an old-schema DB with an assets row but no keyword table
    for name in ("scene-assets.db", "global.db"):
        old = tmp_path / name
        conn = sqlite3.connect(old)
        conn.execute("CREATE TABLE assets(id TEXT PRIMARY KEY, path TEXT, kind TEXT, source TEXT, source_url TEXT,"
                     " title TEXT, creator TEXT, license TEXT, attribution TEXT, tags TEXT, width INTEGER,"
                     " height INTEGER, dhash TEXT, sha256 TEXT, created_at REAL, uses INTEGER DEFAULT 0)")
        conn.execute("INSERT INTO assets(id,path,kind,source,tags,created_at) VALUES('a1','/x','image','ai-generated','[]',1)")
        conn.commit(); conn.close()
        lib = MediaLibrary(Database(old), tmp_path / f"lib-{name}")
        row = lib.get("a1")
        assert lib.display_keywords(row, "s02") is None  # truthful unavailable, no inference
        # downgrade: old code inserting with the original explicit column list still works
        with lib.db.conn() as c:
            c.execute("INSERT INTO assets(id,path,kind,source,source_url,title,creator,license,attribution,tags,"
                      "width,height,dhash,sha256,created_at,uses) VALUES('a2','/y','image','ai-generated','','','','','','[]',512,512,'','x',1,0)")
        assert lib.get("a2")["id"] == "a2"


def test_concurrent_first_open_migrates_once(tmp_path):
    target = tmp_path / "race.db"
    errors = []
    def open_db():
        try:
            with Database(target).conn():
                pass
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
    threads = [threading.Thread(target=open_db) for _ in range(8)]
    for t in threads: t.start()
    for t in threads: t.join()
    assert not errors
    with Database(target).conn() as c:
        assert c.execute("SELECT name FROM sqlite_master WHERE name='asset_scene_keywords'").fetchone()


