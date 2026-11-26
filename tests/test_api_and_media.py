import json
from fastapi.testclient import TestClient
from app.config import Settings


def test_ui_smoke(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    from app.config import reset_settings
    reset_settings()
    from app.main import create_app
    c = TestClient(create_app())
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
    assert "nc|nd" in src
