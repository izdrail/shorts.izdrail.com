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
