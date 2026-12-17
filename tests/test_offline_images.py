"""offline-images as a Shorts image source: command shape, low-priority env, library record, UI settings. No model is loaded here."""
import io
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from tests.conftest import login

from app.config import Settings, reset_settings
from app.services.media import imagegen
from app.services.media.imagegen import ImageGenerator, OfflineImagesBackend


def _png(path: Path):
    Image.new("RGB", (512, 512), (200, 40, 40)).save(path)
    return path


def _runner(tmp_path, calls):
    def run(cmd, env):
        calls.append((cmd, env))
        p = _png(tmp_path / "out.png")
        return "progress...\n" + json.dumps({"id": "x", "path": str(p), "seed": 1})
    return run


def test_backend_runs_offline_cpu_with_capped_threads(tmp_path, settings):
    calls = []
    b = OfflineImagesBackend(settings, "sdxs-512-0.9", steps=0, threads=3, nice=15, runner=_runner(tmp_path, calls))
    raw = b.generate("a lighthouse", 1080, 1114, 7)
    assert Image.open(io.BytesIO(raw)).size == (512, 512)
    cmd, env = calls[0]
    assert cmd[1:4] == ["-m", "offline_images.cli", "generate"] and "--mode" in cmd and cmd[cmd.index("--mode") + 1] == "cpu"
    assert cmd[cmd.index("--size") + 1] == "512x512" and "--steps" not in cmd      # clamped, model default steps
    assert env["OFFIMG_OFFLINE"] == "1" and env["HF_HUB_OFFLINE"] == "1" and env["OFFIMG_THREADS"] == "3"


def test_generator_stores_ai_image_with_model_and_licence(tmp_path, settings):
    from app.services.media.library import MediaLibrary
    from app.database.db import Database
    lib = MediaLibrary(Database(settings.db_path), settings.library_dir)
    be = OfflineImagesBackend(settings, "sdxs-512-0.9", runner=_runner(tmp_path, []))
    row = ImageGenerator(settings, lib, backends=[be]).generate("a calm harbour at dawn", model="sd-turbo")
    assert row["source"] == "ai-generated" and row["creator"] == "sd-turbo"
    assert "ai-generated" in (row["tags"] if isinstance(row["tags"], list) else str(row["tags"]))


def test_uninstalled_model_is_not_available_and_never_downloads(settings, tmp_path):
    s = settings.model_copy(update={"offimg_home": str(tmp_path / "empty")})
    b = OfflineImagesBackend(s, "sdxs-512-0.9")
    assert b.available() is False
    assert [m["installed"] for m in imagegen.offline_models_status(s)] == [False, False]


def test_default_order_puts_offline_first_and_backend_filter_works(settings):
    from app.services.media.library import MediaLibrary
    from app.database.db import Database
    Library = lambda st: MediaLibrary(Database(st.db_path), st.library_dir)
    names = [b.name for b in ImageGenerator(settings.model_copy(update={"image_backend": "auto"}), Library(settings)).backends]
    assert names[0] == "offline"
    only = ImageGenerator(settings.model_copy(update={"image_backend": "offline"}), Library(settings)).backends
    assert [b.name for b in only] == ["offline"]


def test_settings_page_and_save(client):
    r = client.get("/settings")
    assert r.status_code == 200 and "Images (offline, CPU)" in r.text
    r = client.post("/settings/images", data={"image_offline_enabled": "on", "image_offline_model": "sd-turbo", "image_offline_steps": "2",
                                              "image_offline_threads": "3", "image_offline_nice": "10"}, follow_redirects=False)
    assert r.status_code == 303
    assert 'value="2"' in client.get("/settings").text
    assert client.post("/settings/images", data={"image_offline_model": "nope"}).status_code == 400


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    reset_settings()
    from app.main import create_app
    return login(TestClient(create_app()))


def test_hyperframes_check_failure_keeps_error_detail(tmp_path, monkeypatch):
    import subprocess
    from app.services.hyperframes.runner import HyperframesRunner
    r = HyperframesRunner("hyperframes")
    monkeypatch.setattr(r, "_run", lambda args, cwd, timeout: subprocess.CompletedProcess(
        args, 1, json.dumps({"ok": False, "error": "node_version_unsupported"}), "Node 20 is too old"))
    res = r.check(tmp_path)
    assert not res.ok and res.errors and "node_version_unsupported" in res.errors[0] and "Node 20" in res.errors[0]
    assert json.loads((tmp_path / "check-report.json").read_text())["exit_code"] == 1


def test_library_filter_generate_and_export_zip(client, tmp_path, monkeypatch):
    from app.main import ImageGenError  # noqa: F401
    import app.services.media.imagegen as ig
    calls = []

    def fake_run(self, cmd, env):
        calls.append(cmd)
        p = _png(tmp_path / f"o{len(calls)}.png")
        return json.dumps({"path": str(p)})
    monkeypatch.setattr(ig.OfflineImagesBackend, "available", lambda self: True)
    monkeypatch.setattr(ig.OfflineImagesBackend, "generate",
                        lambda self, prompt, w, h, seed: _png(tmp_path / "g.png").read_bytes())
    r = client.post("/library/generate", data={"prompt": "a red boat", "model": "sd-turbo"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/library?src=ai"
    page = client.get("/library?src=ai").text
    assert "AI-generated (1)" in page and "a red boat" in page
    assert "a red boat" not in client.get("/library?src=other").text
    assert client.post("/library/generate", data={"prompt": "  "}).status_code == 400
    assert client.get("/projects/nope/export.zip").status_code == 404


def test_export_zip_contains_the_short_and_its_files(client, tmp_path):
    import zipfile
    from app.config import get_settings
    from app.database.db import Database
    st = get_settings()
    d = st.projects_dir / "pz"
    d.mkdir(parents=True)
    pid = Database(st.db_path).create_project("zip me", {"topic": "x"}, str(d))
    assert client.get(f"/projects/{pid}/export.zip").status_code == 404        # not rendered yet
    (d / "final.mp4").write_bytes(b"mp4"); (d / "captions.srt").write_text("1\n"); (d / "secret.txt").write_text("no")
    r = client.get(f"/projects/{pid}/export.zip")
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    names = zipfile.ZipFile(io.BytesIO(r.content)).namelist()
    assert names == ["final.mp4", "captions.srt"]


def test_duplicate_keeps_settings_and_script_text(client):
    from app.config import get_settings
    from app.database.db import Database
    from app.schemas.models import GenerationRequest
    st = get_settings()
    d = st.projects_dir / "orig"
    (d / "tmp").mkdir(parents=True)
    req = GenerationRequest(topic="moon", series_title="Weekly Brief", duration_s=40)
    pid = Database(st.db_path).create_project("Moon", req.model_dump(mode="json"), str(d), "orig")
    r = client.post(f"/projects/{pid}/duplicate", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/projects/") and r.headers["location"] != f"/projects/{pid}"
    titles = [p["title"] for p in Database(st.db_path).list_projects()]
    assert "Moon (copy)" in titles
    assert client.post("/projects/nope/duplicate").status_code == 404
    home = client.get("/classic").text
    assert 'id="vfilter"' in home and 'data-status="' in home


def test_queue_shows_time_left_for_running_jobs(client):
    import time
    from app.config import get_settings
    from app.database.db import Database
    st = get_settings()
    db = Database(st.db_path)
    d = st.projects_dir / "eta"
    (d / "tmp").mkdir(parents=True)
    pid = db.create_project("ETA", {"topic": "x"}, str(d), "eta")
    jid = db.create_job(pid, "prepare", {})
    db.update_job(jid, status="running", progress=0.5, created_at=time.time() - 7200, started_at=time.time() - 120)
    page = client.get("/queue").text
    assert "<th>Left</th>" in page and "about 2 min" in page
    db.update_job(jid, progress=0.02)
    assert "about" not in client.get("/queue").text.split("<tbody>")[1]          # too early to guess


def test_music_rebases_old_path_and_missing_raises(settings):
    from app.services.audio.library import MusicLibrary, MusicError
    import pytest
    lib = MusicLibrary(settings)
    tid = "abcdefghijk"
    (lib.dir / (tid + ".mp3")).write_bytes(b"audio")
    lib._meta(tid).write_text(json.dumps({"path": "/old/data/library/music/" + tid + ".mp3"}))
    assert lib.get(tid)["path"] == str(lib.dir / (tid + ".mp3"))
    (lib.dir / (tid + ".mp3")).unlink()
    with pytest.raises(MusicError, match="missing"):
        lib.get(tid)



def test_prompt_template_and_style_come_from_settings(settings):
    from app.services.media.imagegen import build_prompt, check_template
    s = settings.model_copy(update={"image_prompt_template": "{style} of {prompt} ({narration})", "image_style_photo": "film still"})
    assert build_prompt("a red boat", "photo", s, "boats at dawn") == "film still of a red boat (boats at dawn)"
    assert build_prompt("a red boat", "photo") .startswith("a red boat, editorial photo")        # built-in default without Settings
    assert "must contain" in check_template("no field here") and "unknown field" in check_template("{prompt} {nope}")
    bad = settings.model_copy(update={"image_prompt_template": "{nope}"})
    assert build_prompt("x", "photo", bad).startswith("x, ")                                      # bad template falls back, never breaks a render


def test_settings_save_prompts_and_transition(client):
    r = client.post("/settings/prompts", data={"image_prompt_template": "{prompt}, moody, {style}", "image_style_photo": "35mm",
                    "image_style_cartoon": "toon", "image_negative": "blur", "default_transition": "circle"}, follow_redirects=False)
    assert r.status_code == 303
    page = client.get("/settings").text
    assert "{prompt}, moody, {style}" in page and 'value="circle" selected' in page
    assert client.post("/settings/prompts", data={"image_prompt_template": "nothing", "default_transition": "circle"}).status_code == 422
    assert client.post("/settings/prompts", data={"image_prompt_template": "{prompt}", "default_transition": "bogus"}).status_code == 422
    client.post("/settings/prompts/reset")
    assert 'value="circle" selected' in client.get("/settings").text


def test_every_transition_renders_in_the_composition(tmp_path):
    import jinja2
    from app.services.hyperframes.builder import TRANSITIONS
    env = jinja2.Environment(loader=jinja2.FileSystemLoader("hyperframes/components"))
    t = env.get_template("transition.js.j2")
    ctxv = {"sid": "s02", "T": 0.45, "c": type("C", (), {"width": 1080, "height": 1920})(),
            "m": type("M", (), {"scene_transition": {"ease": "power3.inOut", "edge_px": 5}})()}
    outs = {k: t.render(has_transition=k != "none", tr=k, **ctxv) for k in TRANSITIONS}
    assert "edge" in outs["gold_edge_slide"] and "opacity: 0 }, 0)" in outs["fade"]
    assert len({v for k, v in outs.items() if k != "none"}) == len(TRANSITIONS) - 1          # all effects differ
    assert "circle(" in outs["circle"] and "scale: 1.18" in outs["zoom_in"] and "inset(1920px" in outs["wipe_up"]


def test_sdxs_steps_are_clamped_to_one(tmp_path, settings):
    calls = []
    b = OfflineImagesBackend(settings, "sdxs-512-0.9", steps=4, runner=_runner(tmp_path, calls))
    b.generate("a lighthouse", 512, 512, 1)
    cmd = calls[0][0]
    assert cmd[cmd.index("--steps") + 1] == "1"


def test_sdturbo_steps_kept_and_zero_is_default():
    assert imagegen.clamp_offline_steps("sd-turbo", 3) == 3
    assert imagegen.clamp_offline_steps("sd-turbo", 9) == 4
    assert imagegen.clamp_offline_steps("sdxs-512-0.9", 0) == 0


def test_media_stage_fails_clearly_and_keeps_progress(monkeypatch):
    from app.services import pipeline as pl
    class Dummy:
        pass
    p = pl.Pipeline.__new__(pl.Pipeline)
    saved = []
    p.save_plan = lambda pid, plan: saved.append(pid)
    p.discovery = Dummy(); p.discovery.on_note = None
    p.discovery.gen_errors = {"s02": "image service busy or not ready (503) after 4 tries"}; p.discovery.gen_down = ""
    p.discovery.assign = lambda *a, **k: ["s02", "s03"]
    p.db = Dummy(); p.db.log_event = lambda *a: None
    p.db.get_project = lambda pid: {"id": pid, "owner": ""}
    req = pl.GenerationRequest(topic="Synthetic garden", visual_source=pl.VisualSource.auto)
    plan = Dummy(); plan.scenes = []
    with pytest.raises(ValueError, match=r"images failed for 2 scene.*cause: image service busy"):
        p.media("p1", plan, req)
    assert saved == ["p1"]
    p.discovery.generator = Dummy(); p.discovery.generator.health = lambda: "the image server answered 500"
    with pytest.raises(ValueError, match="image server is down.*Nothing was lost"):
        p.media("p1", plan, req)
    p.discovery.generator.health = lambda: ""
    assert p.media("p1", plan, req, strict=False) is plan


def test_style_presets_build_prompts(settings):
    for st in ("photorealistic", "cinematic", "illustration", "cartoon"):
        assert imagegen.STYLES[st].split(",")[0] in imagegen.build_prompt("a bridge", st, settings)
    assert "a bridge" in imagegen.build_prompt("a bridge", "nonsense", settings)
    object.__setattr__(settings, "image_style_custom", "neon noir")
    assert imagegen.build_prompt("a bridge", "custom", settings).endswith("neon noir")


def test_chat_intent_image_style():
    from app.services.chat.intents import parse_rules
    i = parse_rules("make the images photorealistic")
    assert i and i.kind == "image_style" and i.args["style"] == "photorealistic"
    i = parse_rules("use a cinematic look for the pictures")
    assert i and i.kind == "image_style" and i.args["style"] == "cinematic"


def test_generator_style_param(tmp_path, settings):
    seen = []
    class B:
        name = "x"; model = "m"
        def available(self): return True
        def generate(self, prompt, w, h, seed):
            seen.append(prompt); return _png_bytes()
    def _png_bytes():
        b = io.BytesIO(); Image.new("RGB", (64, 64)).save(b, "PNG"); return b.getvalue()
    class Lib:
        def add(self, *a, **k): return {"id": "i"}
    g = ImageGenerator(settings, Lib(), backends=[B()])
    try:
        g.generate("a bridge", style="cinematic")
    except Exception:
        pass
    assert seen and "cinematic" in seen[0]
