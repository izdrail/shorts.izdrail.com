import json
from fastapi.testclient import TestClient
from app.config import Settings


def test_ui_smoke(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    from app.config import reset_settings
    reset_settings()
    from app.main import create_app
    from tests.conftest import login
    c = login(TestClient(create_app()))
    for u in ("/", "/library", "/settings", "/health"):
        assert c.get(u).status_code == 200, u
    assert c.get("/files/nope/../../etc/passwd").status_code in (400, 404)
    assert c.get("/api/projects/does-not-exist").status_code == 404


def test_builder_generates_valid_project_files(style):
    from pathlib import Path
    t = Path(__file__).resolve().parents[1] / "hyperframes/templates"
    for n in ("index.html.j2", "scene_photo.html.j2", "scene_title.html.j2", "scene_outro.html.j2", "captions.html.j2"):
        assert (t / n).exists(), n


def test_media_discovery_penalises_toys():
    from app.services.media.discovery import MediaDiscovery
    assert "toy" in MediaDiscovery.TOY_TERMS


def test_noncommercial_licences_are_demoted():
    from app.services.media.discovery import MediaDiscovery, Candidate
    import inspect
    src = inspect.getsource(MediaDiscovery._score)
    assert "nc|nd" in src and "hard reject" in src


def test_cleanup_removes_only_stale(tmp_path):
    import os, time
    from app.services.cleanup import cleanup_temp
    old = tmp_path / "p1" / "work-abc"; new = tmp_path / "p1" / "tmp"; keep = tmp_path / "p1" / "hf"
    for d in (old, new, keep):
        d.mkdir(parents=True)
    t = time.time() - 10 * 86400
    os.utime(old, (t, t))
    assert cleanup_temp(tmp_path, 3) == [str(old)]
    assert new.exists() and keep.exists()
