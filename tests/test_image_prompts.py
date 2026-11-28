import io
from PIL import Image
from app.database.db import Database
from app.schemas.models import Scene, VisualSource
from app.services.media.discovery import MediaDiscovery
from app.services.media.imagegen import ImageGenerator
from app.services.media.library import MediaLibrary
from app.services.planning.keywords import image_prompt


def test_image_prompt_uses_topic_not_stage_directions():
    p = image_prompt("Witnessing the Moon Demo: A Journey Beyond Earth",
                     "Dynamic footage of rocket launch shows the Apollo 11 landing on the Moon.", ["Apollo 11"])
    low = p.lower()
    assert "moon" in low and "apollo 11" in low
    for bad in ("footage", "dynamic", "shows", "demo", "witnessing", "journey"):
        assert bad not in low, (bad, p)


class Backend:
    name = "fake"
    def __init__(self): self.calls = []
    def available(self): return True
    def generate(self, prompt, w, h, seed):
        self.calls.append((prompt, seed))
        b = io.BytesIO(); Image.new("RGB", (w, h), (seed % 255, 80, 120)).save(b, "PNG"); return b.getvalue()


def test_neighbouring_scenes_get_different_images_even_with_same_prompt(settings):
    db = Database(settings.db_path); lib = MediaLibrary(db, settings.library_dir)
    be = Backend()
    d = MediaDiscovery(settings, lib, providers=None)
    d.generator = ImageGenerator(settings, lib, backends=[be])
    mk = lambda i: Scene(id=f"s{i:02d}", index=i, start=0, end=5, layout="photo_headline", narration="x", headline="h",
                         search_query="rocket launch", ai_prompt="Moon, rocket")
    scenes = [mk(2), mk(3), mk(4)]
    d.assign(scenes, VisualSource.ai)
    seeds = [c[1] for c in be.calls]
    assert len(set(seeds)) == 3 and {c[0].split(",")[0] for c in be.calls} == {"Moon"}
    assert len({s.media.asset_id for s in scenes}) == 3


def test_headline_never_ends_on_a_dangling_word():
    from app.services.planning.keywords import headline_from
    h = headline_from("The demonstration proves that complex physics can be understood through hands-on learning.")
    assert h.split()[-1].lower() not in {"through", "to", "of", "the", "a"}
    assert len(h.split()) <= 10


def test_photo_queries_are_topic_based_and_off_topic_hits_rejected():
    from app.services.planning.keywords import topic_terms
    assert topic_terms("Witnessing the Moon Demo: A Journey Beyond Earth") == ["moon", "earth"]
    mk = lambda **kw: Scene(id="s02", index=2, start=0, end=5, layout="photo_headline", narration="x", headline="h", **kw)
    sc = mk(topic_terms=["moon", "earth"])
    assert not MediaDiscovery.on_topic(sc, "UEI Boards", "Openverse")
    assert MediaDiscovery.on_topic(sc, "Full Moon over the sea", "someone")
    assert MediaDiscovery.on_topic(mk(), "anything")


def test_prompts_drop_abstract_words_and_vary_shot_per_scene():
    t = "Witnessing the Moon Demo: Scale Unlocked"
    a = image_prompt(t, "The next step is already underway.", [], index=7)
    assert "underway" not in a.lower() and "already" not in a.lower() and "it's" not in a.lower()
    assert a.lower().startswith("moon")
    prompts = {image_prompt(t, "The mission involves precise navigation.", [], index=i) for i in range(4)}
    assert len(prompts) == 4
