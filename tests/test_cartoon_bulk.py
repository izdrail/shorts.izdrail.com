"""Cartoon style, steps setting, Piper catalogue, bulk delete of images and projects (throwaway DATA_DIR only)."""
import json
from pathlib import Path
import pytest
from PIL import Image
from fastapi.testclient import TestClient
from app.config import Settings, reset_settings
from app.database.db import Database
from app.schemas.models import Scene, VisualSource
from app.services.media.discovery import MediaDiscovery
from app.services.media.imagegen import ImageGenerator, build_prompt, LocalBackend, NEGATIVE
from app.services.media.library import MediaLibrary
from tests.conftest import login
from tests.test_image_prompts import Backend


def test_defaults_are_cartoon_and_three_steps(settings):
    assert settings.image_style == "cartoon" and settings.image_steps == 3
    assert LocalBackend("m", settings.image_steps).steps == 3
    assert LocalBackend("m", 99).steps == 8 and LocalBackend("m", 0).steps == 1   # clamped


def test_prompt_is_cartoon_and_not_photographic():
    p = build_prompt("Moon, dust", "cartoon")
    assert "cartoon illustration" in p and "bold clean outlines" in p
    assert "photo" not in p.lower() and "natural light" not in p
    assert "photo" in build_prompt("Moon", "photo")
    assert "photograph" in NEGATIVE and "realistic" in NEGATIVE


def test_cartoon_style_skips_stock_photos(settings):
    settings.image_style = "cartoon"  # the test must not depend on an IMAGE_STYLE set in the environment
    from app.services.media.discovery import Candidate
    db = Database(settings.db_path); lib = MediaLibrary(db, settings.library_dir)

    class P:
        def search(self, q, limit=8):
            raise AssertionError("cartoon style must not search stock photos")
    d = MediaDiscovery(settings, lib, providers=None); d.providers = P()
    d.generator = ImageGenerator(settings, lib, backends=[Backend()])
    sc = Scene(id="s02", index=2, start=0, end=5, layout="photo_headline", narration="x", headline="h",
               search_query="moon", topic_terms=["moon"], keywords=["dust"], ai_prompt="Moon, dust")
    ch = d.choose(sc, set(), [], VisualSource.auto, False)
    assert ch.source == "ai-generated" and "cartoon" in ch.attribution.lower()


def test_photo_style_keeps_old_behaviour(settings):
    settings.image_style = "photo"
    db = Database(settings.db_path); lib = MediaLibrary(db, settings.library_dir)
    seen = []

    class P:
        def search(self, q, limit=8):
            seen.append(q); return []
    d = MediaDiscovery(settings, lib, providers=None); d.providers = P()
    d.generator = ImageGenerator(settings, lib, backends=[Backend()])
    sc = Scene(id="s02", index=2, start=0, end=5, layout="photo_headline", narration="x", headline="h",
               search_query="moon", topic_terms=["moon"], keywords=["dust"], ai_prompt="Moon, dust")
    d.choose(sc, set(), [], VisualSource.auto, False)
    assert seen


def test_piper_catalogue_is_complete_and_listed(settings):
    from app.services.voice.piper_catalog import PIPER_VOICES
    from app.services.voice.tts import TTSService
    assert len(PIPER_VOICES) == len(set(PIPER_VOICES)) >= 180
    assert "en_GB-alan-medium" in PIPER_VOICES and "en_US-lessac-high" in PIPER_VOICES and "de_DE-thorsten-high" in PIPER_VOICES
    assert all(v.count("-") == 2 for v in PIPER_VOICES)
    tts = TTSService(settings)
    assert tts.voices("piper") == PIPER_VOICES                      # nothing downloaded yet: the whole catalogue
    (settings.cache_dir / "voices").mkdir(parents=True, exist_ok=True)
    (settings.cache_dir / "voices" / "en_US-ryan-high.onnx").write_bytes(b"x")
    v = tts.voices("piper")
    assert v[0] == "en_US-ryan-high" and len(v) == len(PIPER_VOICES)  # downloaded first, no duplicates


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    reset_settings()
    from app.main import create_app
    from app.context import build_app
    ctx = build_app()
    yield ctx, login(TestClient(create_app(ctx)))
    ctx.jobs.pool.shutdown(wait=True, cancel_futures=True)


def add_img(ctx, name, source):
    f = ctx.settings.cache_dir / "tmp" / f"{name}.jpg"
    Image.new("RGB", (800, 600), (len(name) * 9 % 255, 40, 90)).save(f)
    return ctx.pipeline.lib.add(f, source=source, title=name, license="cc0")


def mk_project(ctx, title, n):
    d = ctx.settings.projects_dir / f"p{n}"; d.mkdir(parents=True, exist_ok=True)
    (d / "final.mp4").write_bytes(b"x")
    return ctx.db.create_project(title, {"topic": "moon"}, str(d)), d


def test_delete_all_images_keeps_used_ones_unless_asked(env):
    ctx, c = env
    ai, stock, used = add_img(ctx, "cartoonmoon", "ai-generated"), add_img(ctx, "nasa", "Openverse"), add_img(ctx, "inuse", "ai-generated")
    pid, d = mk_project(ctx, "A", 1)
    (d / "scene_plan.json").write_text(json.dumps({"scenes": [{"id": "s02", "media": {"asset_id": used["id"]}}]}))
    page = c.get("/library/clear").text
    assert "3</b> image(s)" in page and "Yes, delete images" in page and ctx.pipeline.lib.get(ai["id"])   # page deletes nothing
    assert c.post("/library/clear", data={"scope": "all"}).status_code == 400
    assert c.post("/library/clear", data={"confirm": "yes", "scope": "ai"}, follow_redirects=False).status_code == 303
    assert ctx.pipeline.lib.get(ai["id"]) is None and not Path(ai["path"]).exists()
    assert ctx.pipeline.lib.get(stock["id"]) and ctx.pipeline.lib.get(used["id"])    # stock kept (scope), in-use kept
    c.post("/library/clear", data={"confirm": "yes", "scope": "all"})
    assert ctx.pipeline.lib.get(stock["id"]) is None and ctx.pipeline.lib.get(used["id"])   # in-use still kept
    c.post("/library/clear", data={"confirm": "yes", "scope": "all", "include_used": "true"})
    assert ctx.pipeline.lib.all() == []
    assert (d / "final.mp4").exists()                                                  # videos untouched
    assert c.post("/library/clear", data={"confirm": "yes", "scope": "bogus"}).status_code == 422


def test_delete_one_image_refuses_used_and_removes_free(env):
    ctx, c = env
    free, used = add_img(ctx, "loosemoon", "upload"), add_img(ctx, "pinned", "ai-generated")
    pid, d = mk_project(ctx, "A", 1)
    (d / "scene_plan.json").write_text(json.dumps({"scenes": [{"id": "s01", "media": {"asset_id": used["id"]}}]}))
    assert c.post(f"/library/{used['id']}/delete").status_code == 409          # in-use refuses
    assert ctx.pipeline.lib.get(used["id"]) and Path(used["path"]).exists()
    assert c.post("/library/nope/delete").status_code == 404
    page = c.get("/library").text
    assert f"/library/{free['id']}/delete" in page                                # free image offers Delete
    assert f"/library/{used['id']}/delete" not in page                            # used image hides it (plan scan, not the uses counter)
    assert page.count("used 0x") == 1 and page.count("unused") == 1               # label follows the scan: only the pinned image is "used"
    assert c.post(f"/library/{free['id']}/delete", follow_redirects=False).status_code == 303
    assert ctx.pipeline.lib.get(free["id"]) is None and not Path(free["path"]).exists()


def test_library_delete_never_unlinks_outside_library(env, tmp_path):
    ctx, c = env
    outside = tmp_path / "precious.jpg"; Image.new("RGB", (800, 600), "red").save(outside)
    row = ctx.pipeline.lib.add(outside, source="upload", title="x", license="x")
    with ctx.db.conn() as cx:
        cx.execute("UPDATE assets SET path=? WHERE id=?", (str(outside), row["id"]))
    ctx.pipeline.lib.delete([row["id"]])
    assert outside.exists() and ctx.pipeline.lib.get(row["id"]) is None


def test_delete_all_projects_needs_confirmation(env):
    ctx, c = env
    (pa, da), (pb, db_) = mk_project(ctx, "A", 1), mk_project(ctx, "B", 2)
    ctx.db.log_event(pa, "x", "y")
    assert "Delete all 2 project(s)?" in c.get("/clear-projects").text
    assert c.post("/clear-projects", data={}).status_code == 400
    assert da.exists() and db_.exists()
    r = c.post("/clear-projects", data={"confirm": "yes"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert ctx.db.list_projects() == [] and not da.exists() and not db_.exists() and ctx.db.history(pa) == []


def test_bulk_delete_keeps_managed_projects_even_when_confirmed(env):
    ctx, c = env
    legacy, legacy_dir = mk_project(ctx, "Standalone", 1)
    managed_dir = ctx.settings.projects_dir / "managed-test"
    managed_dir.mkdir()
    managed = ctx.db.create_project("Managed draft", {"topic": "Fixture"}, str(managed_dir),
                                    "managed-test", owner="integration")
    page = c.get("/clear-projects")
    assert "Delete all 1 standalone project(s)?" in page.text
    assert "Projects managed by Trending Shorts Studio are kept" in page.text
    assert 'href="/">Keep them</a>' in page.text
    assert c.get("/").status_code == 200  # follow the cancel link, which must never mutate
    assert c.post("/clear-projects", data={"confirm": "no"}).status_code == 400
    assert ctx.db.get_project(legacy) and ctx.db.get_project(managed)
    assert legacy_dir.is_dir() and managed_dir.is_dir()
    assert c.post("/clear-projects", data={"confirm": "yes"}, follow_redirects=False).status_code == 303
    assert ctx.db.get_project(legacy) is None and not legacy_dir.exists()
    assert ctx.db.get_project(managed) and managed_dir.is_dir()


def test_buttons_present_and_login_required(env):
    ctx, c = env
    mk_project(ctx, "A", 1)
    assert "/clear-projects" in c.get("/classic").text and "/library/clear" in c.get("/library").text
    raw = TestClient(c.app)
    for m, p in (("get", "/clear-projects"), ("post", "/clear-projects"), ("get", "/library/clear"), ("post", "/library/clear")):
        assert getattr(raw, m)(p, follow_redirects=False).status_code in (303, 401), p
