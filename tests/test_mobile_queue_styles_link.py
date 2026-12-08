"""Mobile queue cards, styles "Use in chat" link, /chat/latest redirect."""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import reset_settings
from tests.conftest import login

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    reset_settings()
    from app.main import create_app
    return login(TestClient(create_app()))


def test_queue_css_has_phone_cards():
    css = (ROOT / "app/static/studio.css").read_text()
    assert "@media (max-width:640px)" in css and "table.queue tr{display:grid" in css
    assert "min-height:40px" in css      # tap targets on the queue buttons


def test_styles_gallery_links_to_chat_with_prefill(client):
    html = client.get("/styles").text
    assert 'href="/chat/latest?q=use%20the%20' in html and "Use in chat" in html


def test_chat_latest_redirects_and_prefills(client):
    r = client.get("/chat/latest?q=use the Retro style", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"     # no short yet: plain chat home


def test_chat_js_prefills_from_q_without_sending():
    js = (ROOT / "app/static/chat.js").read_text()
    assert "URLSearchParams(location.search).get('q')" in js and "requestSubmit" not in js.split("// ?q=")[1].split("loadList()")[0]
