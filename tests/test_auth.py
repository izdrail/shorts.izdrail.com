import re
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from app.config import Settings, reset_settings
from tests.conftest import TEST_PASSWORD, login


@pytest.fixture
def raw(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    reset_settings()
    from app.main import create_app
    return TestClient(create_app())


def test_everything_but_login_health_static_needs_a_session(raw):
    assert raw.get("/health").status_code == 200
    assert raw.get("/login").status_code == 200
    h = {"accept": "text/html"}
    r = raw.get("/library", headers=h, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login?next=%2Flibrary")
    for path in ("/", "/settings", "/voices", "/api/projects/x", "/files/anything/final.mp4", "/projects/x"):
        assert raw.get(path, follow_redirects=False).status_code in (303, 401), path
    assert raw.post("/settings", data={"ollama_model": "x"}).status_code == 401
    assert raw.get("/library").status_code == 401  # non-browser clients get 401, not a redirect


def test_login_logout_and_cookie_flags(raw):
    bad = raw.post("/login", data={"username": "admin", "password": "nope"})
    assert bad.status_code == 401 and "shorts_session" not in raw.cookies
    wrong_user = raw.post("/login", data={"username": "root", "password": TEST_PASSWORD})
    assert wrong_user.status_code == 401
    ok = raw.post("/login", data={"username": "admin", "password": TEST_PASSWORD, "next": "/library"}, follow_redirects=False)
    assert ok.status_code == 303 and ok.headers["location"] == "/library"
    sc = ok.headers["set-cookie"].lower()
    assert "httponly" in sc and "samesite=lax" in sc
    assert raw.get("/library").status_code == 200
    raw.post("/logout")
    assert raw.get("/library").status_code == 401


def test_next_cannot_redirect_off_site(raw):
    r = raw.post("/login", data={"username": "admin", "password": TEST_PASSWORD, "next": "//evil.example"}, follow_redirects=False)
    assert r.headers["location"] == "/"


def test_forged_expired_and_stale_tokens_are_rejected(raw):
    from app.auth import make_token, valid_token
    s = Settings()
    good = make_token(s)
    assert valid_token(s, good)
    raw_part, sig = good.rsplit(".", 1)
    assert not valid_token(s, raw_part + "." + "0" * len(sig))
    assert not valid_token(s, make_token(s, now=1.0))  # expired long ago
    other = Settings(secret_key="y" * 40, admin_user="admin", admin_password_hash=s.admin_password_hash)
    assert not valid_token(other, good)  # signed with another key
    changed = Settings(secret_key=s.secret_key, admin_user="admin", admin_password_hash="pbkdf2_sha256:1:00:00")
    assert not valid_token(changed, good)  # a new password logs everyone out
    assert not valid_token(s, "garbage") and not valid_token(s, None)


def test_lockout_after_repeated_failures(raw):
    for _ in range(5):
        assert raw.post("/login", data={"username": "admin", "password": "x"}).status_code == 401
    assert raw.post("/login", data={"username": "admin", "password": TEST_PASSWORD}).status_code == 429


@pytest.mark.parametrize("missing", ["ADMIN_USER", "ADMIN_PASSWORD_HASH", "SECRET_KEY"])
def test_app_refuses_to_start_without_login_config(tmp_path, monkeypatch, missing):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv(missing, "")
    reset_settings()
    from app.main import create_app
    with pytest.raises(RuntimeError, match=missing):
        create_app()


def test_short_secret_and_plaintext_hash_are_refused(tmp_path, monkeypatch):
    from app.auth import require_config
    with pytest.raises(RuntimeError):
        require_config(Settings(admin_user="a", admin_password_hash="pbkdf2_sha256:1:00:00", secret_key="short"))
    with pytest.raises(RuntimeError):
        require_config(Settings(admin_user="a", admin_password_hash="hunter2", secret_key="x" * 40))


def test_password_hash_roundtrip():
    from app.auth import hash_password, verify_password
    h = hash_password("pw-123456789012", iterations=1000)
    assert verify_password("pw-123456789012", h) and not verify_password("other", h)
    assert not verify_password("x", "plaintext") and h != hash_password("pw-123456789012", iterations=1000)


def test_env_example_lists_every_setting():
    text = (Path(__file__).resolve().parents[1] / ".env.example").read_text()
    names = set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]+)=", text, re.M))
    missing = [f.upper() for f in Settings.model_fields if f.upper() not in names]
    assert not missing, missing


def test_security_headers_include_a_csp(raw):
    r = raw.get("/login")
    csp = r.headers["content-security-policy"]
    assert "default-src 'self'" in csp and "script-src 'self'" in csp
    assert r.headers["x-frame-options"] == "DENY" and r.headers["x-content-type-options"] == "nosniff"


def test_pages_carry_no_inline_javascript(raw):
    from tests.conftest import TEST_PASSWORD
    raw.post("/login", data={"username": "admin", "password": TEST_PASSWORD})
    for path in ("/", "/queue", "/settings", "/voices", "/music", "/library", "/appearance", "/classic"):
        body = raw.get(path).text
        assert "<script>" not in body and "onerror=" not in body and "onclick=" not in body and "onsubmit=" not in body, path


def test_destructive_forms_confirm_via_data_attribute_not_inline_handlers(raw):
    """script-src 'self' blocks inline onsubmit confirm()s, which would let deletes through with no question."""
    from tests.conftest import TEST_PASSWORD
    raw.post("/login", data={"username": "admin", "password": TEST_PASSWORD})
    import re
    for path in ("/voices", "/music", "/library"):
        body = raw.get(path).text
        assert not re.search(r"<form[^>]*\son[a-z]+\s*=", body), path  # no inline handlers on any form


def test_static_assets_revalidate_so_deploys_are_not_stale(raw):
    for path in ("/static/studio.css", "/static/studio.js", "/static/chat.js", "/theme.css"):
        assert raw.get(path).headers["cache-control"] == "no-cache", path
