import json
from pathlib import Path
import pytest
from app.config import Settings
from app.schemas.models import StyleProfile

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def settings(tmp_path):
    s = Settings(data_dir=str(tmp_path))
    s.ensure_dirs()
    return s


@pytest.fixture
def style():
    return StyleProfile.model_validate(json.loads((ROOT / "styles/reference-style.json").read_text()))


TEST_PASSWORD = "correct horse battery staple"


@pytest.fixture(autouse=True)
def auth_env(monkeypatch):
    """The login gate needs these three values to start; tests use a throwaway admin."""
    from app.auth import hash_password
    monkeypatch.setenv("ADMIN_USER", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD_HASH", hash_password(TEST_PASSWORD, iterations=1000))
    monkeypatch.setenv("SECRET_KEY", "x" * 40)
    monkeypatch.setenv("COOKIE_SECURE", "false")


def login(client):
    r = client.post("/login", data={"username": "admin", "password": TEST_PASSWORD}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return client
