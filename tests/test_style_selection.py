"""Video style selection: chat intents, routes and pages (batch 85)."""
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.services.chat.intents import parse_rules

from tests.conftest import login

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def two_styles(monkeypatch):
    """A registry with extra styles so name matching is exercised beyond the lone default."""
    from app.services import styles
    base = styles.load_registry(None)
    extra = [styles.StyleEntry(id="cinematic-documentary", name="Cinematic Documentary", category="cinematic", description="Dark."),
             styles.StyleEntry(id="minimal-cinematic", name="Minimal Cinematic", category="cinematic", description="Clean."),
             styles.StyleEntry(id="terminal", name="Terminal", category="tech", description="Code.")]
    monkeypatch.setattr(styles, "load_registry", lambda root=None: base + extra)


def test_list_and_current_style_questions(two_styles):
    for q in ("list styles", "what video styles are there", "show me the video styles", "which templates do you have"):
        i = parse_rules(q)
        assert i and i.kind == "project_info" and i.args["field"] == "video_styles", q
    i = parse_rules("which video style is this")
    assert i.kind == "project_info" and i.args["field"] == "video_style"


def test_switch_and_preview_by_name(two_styles):
    assert parse_rules("use the cinematic documentary style").args == {"id": "cinematic-documentary"}
    assert parse_rules("use the cinematic documentary style").kind == "video_style"
    # longest name wins: "minimal cinematic" is not mistaken for another style
    assert parse_rules("switch to the minimal cinematic style").args == {"id": "minimal-cinematic"}
    assert parse_rules("make it terminal").kind == "video_style"
    i = parse_rules("preview the terminal style")
    assert i.kind == "video_style_preview" and i.args["id"] == "terminal"
    assert parse_rules("what does the cinematic documentary style look like").kind == "video_style_preview"


def test_unknown_named_style_is_an_error_not_a_guess(two_styles):
    i = parse_rules("use the vaporwave video style")
    assert i.kind == "video_style" and i.args["id"] == "" and i.args["name"] == "vaporwave"


def test_image_style_rules_are_not_stolen(two_styles):
    assert parse_rules("make the images cinematic").kind == "image_style"
    assert parse_rules("more cinematic").kind != "video_style"
    assert parse_rules("make the images cartoon").kind == "image_style"


def test_long_script_text_never_matches_a_style_name(two_styles):
    text = "The terminal at the airport was crowded and the cinematic documentary crew waited by the gate for hours today"
    assert parse_rules(text) is None or parse_rules(text).kind not in ("video_style", "video_style_preview")


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    from app.config import reset_settings
    reset_settings()
    from app.main import create_app
    return login(TestClient(create_app()))


def test_styles_page_and_preview_route(client):
    r = client.get("/styles")
    assert r.status_code == 200 and "Royal News Cards" in r.text
    assert client.get("/style-previews/reference-style.exe").status_code == 404
    assert client.get("/style-previews/not-a-style.jpg").status_code == 404


def test_classic_home_offers_video_styles(client):
    r = client.get("/classic")
    assert r.status_code == 200
    assert 'name="video_style"' in r.text and "Royal News Cards" in r.text


def test_unknown_video_style_is_rejected(client):
    r = client.post("/projects", data={"topic": "x", "video_style": "no-such"}, follow_redirects=False)
    assert r.status_code == 422
    r = client.post("/projects/nope/video-style", data={"video_style": "reference-style"}, follow_redirects=False)
    assert r.status_code == 404


def test_switching_video_style_drops_a_colour_preset_so_the_new_style_looks_new(client):
    """Stefan 9 Dec: after switching style the first frame stayed royal. The classic form preselected the 'royal' colour preset,
    and a preset overrides the style's own palette, so every style rendered royal."""
    r = client.post("/projects", data={"topic": "x", "theme_preset": "royal"}, follow_redirects=False)
    assert r.status_code == 303
    pid = r.headers["location"].rsplit("/", 1)[-1]
    pipe = client.app.state.ctx.pipeline
    assert pipe.request(pid).theme_preset == "royal"
    r = client.post(f"/projects/{pid}/video-style", data={"video_style": "retro-vhs"}, follow_redirects=False)
    assert r.status_code == 303
    req = pipe.request(pid)
    assert req.style_profile == "retro-vhs" and req.theme_preset == ""
    from app.services.pipeline import load_style
    from app.services.theme import resolve_video_palette
    pal = resolve_video_palette(load_style(client.app.state.ctx.settings, "retro-vhs").palette, req.theme_preset, req.palette)
    assert pal["bg_top"] != "#480d1a"  # not the royal colours any more


def test_classic_form_defaults_to_the_style_colours_not_royal(client):
    r = client.get("/classic")
    assert 'value="royal" selected' not in r.text and 'selected>royal' not in r.text.replace(" ", "")
