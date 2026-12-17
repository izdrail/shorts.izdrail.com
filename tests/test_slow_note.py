"""The slow-image note: only measured times, only past the threshold, never a fixed '4 min'."""
import time
from types import SimpleNamespace

from app.schemas.models import Scene
from app.services.media.discovery import MediaDiscovery


class _FakeGen:
    def __init__(self, delay: float):
        self.delay = delay

    def generate(self, prompt: str, *, scene_text: str = "", variation: int = 0, style: str = "") -> dict:
        time.sleep(self.delay)
        return {"id": "img1", "path": "/tmp/x.png"}


def _bare(notes: list, delay: float) -> MediaDiscovery:
    d = MediaDiscovery.__new__(MediaDiscovery)
    d.s = SimpleNamespace(image_backend="remote")
    d.on_note = notes.append
    d.SLOW_IMAGE_S = 0.05
    d.style_override = ""
    d.generator = _FakeGen(delay)
    return d


def test_slow_image_notes_measured_time_and_still_working():
    notes: list = []
    d = _bare(notes, 0.2)
    row = d._generate_timed(Scene(id="s02", index=1, start=0, end=1, narration="n"), "prompt", 0)
    assert row["id"] == "img1"
    rendering = [n for n in notes if "still rendering after" in n]
    took = [n for n in notes if "AI image took" in n]
    assert rendering, notes
    assert "still working, not stuck" in rendering[0]
    assert took and took[0].startswith("s02"), notes
    assert "0m 00s" in took[0]
    assert all("4 min" not in n for n in notes)


def test_fast_image_stays_quiet():
    notes: list = []
    d = _bare(notes, 0.01)
    d._generate_timed(Scene(id="s02", index=1, start=0, end=1, narration="n"), "prompt", 0)
    assert not [n for n in notes if "rendering" in n or "AI image took" in n], notes


def test_no_fixed_duration_anywhere():
    import inspect
    from app.services.media import discovery
    assert "4 min" not in inspect.getsource(discovery)
