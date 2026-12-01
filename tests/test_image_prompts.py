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
    # whole sentences up to 22 words are kept; nothing cuts mid-phrase (Stefan: truncated card copy)
    assert len(h.split()) <= 22


def test_photo_queries_are_topic_based_and_off_topic_hits_rejected():
    from app.services.planning.keywords import topic_terms
    assert topic_terms("Witnessing the Moon Demo: A Journey Beyond Earth") == ["moon", "earth"]
    mk = lambda **kw: Scene(id="s02", index=2, start=0, end=5, layout="photo_headline", narration="x", headline="h", **kw)
    sc = mk(topic_terms=["moon", "earth"])
    assert not MediaDiscovery.on_topic(sc, "UEI Boards", "Openverse")
    assert MediaDiscovery.on_topic(sc, "Full Moon over the sea", "someone")
    assert MediaDiscovery.on_topic(mk(), "anything")


def test_scene_prompts_drop_title_keywords_and_platform_words():
    # Stefan's live-render example: the title leaked in as keywords and junk verbs filled the rest.
    p = image_prompt("Want Reach Instagram", "Want to keep your reach growing? Post three reels a week.",
                     ["Instagram"], 2).lower()
    assert "instagram" in p and "single image" in p
    for bad in ("want", "reach", "keep", "under", "reels", "short", "week", "growing"):
        assert bad not in p.split(", "), (bad, p)
    q = image_prompt("Want Reach Instagram", "Short reels keep viewers watching to the end.", [], 4).lower()
    assert "viewers" not in q and "watching" not in q and q.startswith("instagram")


def test_scene_prompts_are_platform_agnostic():
    # Not an Instagram-only fix: format/engagement words of every platform are blocked.
    p = image_prompt("Grow on YouTube", "Shorts and stories keep your subscribers watching to the end.",
                     ["YouTube"], 0).lower()
    assert "youtube" in p and "single image" in p
    for bad in ("shorts", "stories", "subscribers", "watching", "keep"):
        assert bad not in p.split(", "), (bad, p)
    q = image_prompt("TikTok Hooks That Work", "Three hooks that stop the scroll and boost watch time.",
                     ["TikTok"], 1).lower()
    for bad in ("hooks", "scroll", "boost", "time", "work"):
        assert bad not in q.split(", "), (bad, q)
    assert q.startswith("tiktok")


def test_scene_prompts_lead_with_the_beat_content():
    p = image_prompt("Witnessing the Moon Demo: A Journey Beyond Earth",
                     "Dynamic footage of rocket launch shows the Apollo 11 landing on the Moon.", ["Apollo 11"], 1)
    assert p.startswith("Apollo 11")  # the beat's own subject leads, the topic only anchors


def test_prompts_drop_abstract_words_and_vary_shot_per_scene():
    t = "Witnessing the Moon Demo: Scale Unlocked"
    a = image_prompt(t, "The next step is already underway.", [], index=7)
    assert "underway" not in a.lower() and "already" not in a.lower() and "it's" not in a.lower()
    assert a.lower().startswith("moon")
    prompts = {image_prompt(t, "The mission involves precise navigation.", [], index=i) for i in range(4)}
    assert len(prompts) == 4


def test_short_beats_get_minimum_hold_without_moving_other_boundaries():
    from app.services.planning.planner import retime, _hold
    from app.schemas.models import ScenePlan
    mk = lambda i, lay, h: Scene(id=f"s{i:02d}", index=i, start=0, end=1, layout=lay, narration="x", headline=h)
    plan = ScenePlan.model_construct(duration=10, style="x", scenes=[
        mk(0, "title", "Weekly Brief"),
        mk(1, "photo_headline", "A long first beat with many words in it"),
        mk(2, "photo_headline", "The next step is already underway"),
        mk(3, "outro", "Weekly Brief")])
    spans = [(0.0, 0.5), (1.0, 8.0), (9.0, 10.0), (10.4, 11.5)]
    p = retime(plan, spans)
    s2 = p.scenes[2]
    assert p.scenes[3].start - s2.start >= _hold(s2) - 0.01
    assert p.scenes[3].start == round(10.4 - 0.3, 3)


def test_media_choice_is_logged_per_scene(settings):
    settings.image_style = "photo"
    db = Database(settings.db_path); lib = MediaLibrary(db, settings.library_dir)
    d = MediaDiscovery(settings, lib, providers=None)
    d.generator = ImageGenerator(settings, lib, backends=[Backend()])
    notes = []
    d.on_note = notes.append
    sc = Scene(id="s02", index=2, start=0, end=5, layout="photo_headline", narration="x", headline="h",
               search_query="moon", ai_prompt="Moon, wide landscape view")
    d.assign([sc], VisualSource.auto)
    assert any("no photo providers" in n for n in notes) and any("AI image" in n and "Moon" in n for n in notes)


def test_library_reuse_skips_ai_generated_assets(settings):
    db = Database(settings.db_path); lib = MediaLibrary(db, settings.library_dir)
    be = Backend()
    d = MediaDiscovery(settings, lib, providers=None)
    d.generator = ImageGenerator(settings, lib, backends=[be])
    mk = lambda i: Scene(id=f"s{i:02d}", index=i, start=0, end=5, layout="photo_headline", narration="x", headline="h",
                         search_query="moon rocket", ai_prompt="Moon, rocket", topic_terms=["moon"])
    d.assign([mk(2)], VisualSource.auto)
    n = len(be.calls)
    d.assign([mk(3)], VisualSource.auto)
    assert len(be.calls) == n + 1  # a fresh image, not the previous project's picture


def test_photo_queries_use_topic_nouns_and_headline_never_ends_on_ing():
    from app.services.planning.keywords import photo_queries, headline_from, image_prompt, concrete
    qs = photo_queries(["moon", "earth"], [], ["meticulous", "dust", "collecting"])
    assert qs[0] == "moon dust" and all("meticulous" not in q for q in qs)
    h = headline_from("Understanding these samples is the critical first step in achieving our ultimate goal: reaching the stars.")
    assert not h.lower().endswith(("achieving", " in")) and len(h.split()) <= 16, h
    p = image_prompt("Witness the Moon Demo!", "The process involves rigorous testing to determine the mineral makeup", [], 4)
    assert "rigorous" not in p and "testing" not in p
    assert concrete("dust") and not concrete("crucial") and not concrete("testing")


def test_photo_search_tries_topic_query_first_and_scores_against_it(settings):
    from app.services.media.discovery import Candidate
    db = Database(settings.db_path); lib = MediaLibrary(db, settings.library_dir)
    seen = []

    class P:
        def search(self, q, limit=8):
            seen.append(q)
            return [Candidate(url="u", download_url="u", title="Moon dust sample NASA", creator="NASA", license="cc0",
                              attribution="", source="Wikimedia Commons", width=1600, height=1200)] if "moon" in q else []
    d = MediaDiscovery(settings, lib, providers=None)
    d.providers = P()
    d._fetch = lambda c, q: {"id": "x1", "dhash": "", "path": "p", "source": c.source, "source_url": c.url, "title": c.title,
                              "creator": c.creator, "license": c.license, "attribution": ""}
    sc = Scene(id="s02", index=2, start=0, end=5, layout="photo_headline", narration="x", headline="h",
               search_query="Close-up shot of hands handling samples", keywords=["meticulous", "dust"],
               topic_terms=["moon", "earth"])
    ch = d.choose(sc, set(), [], VisualSource.auto, False)
    assert seen[0] == "moon dust" and ch is not None and ch.source == "Wikimedia Commons"


def test_hook_and_jargon_words_never_become_topic_or_match_photos():
    from app.services.planning.keywords import topic_terms, photo_queries
    tt = topic_terms("Unlocking the Moon: The Next Great Leap in Space Tech")
    assert tt[0] == "moon" and not {"unlocking", "great", "leap", "next", "tech"} & set(tt)
    assert all("unlock" not in q for q in photo_queries(tt, [], ["unlocking", "project"]))
    sc = Scene(id="s02", index=2, start=0, end=5, layout="photo_headline", narration="x", headline="h", topic_terms=tt)
    assert not MediaDiscovery.on_topic(sc, "Unlocking Boundless Possibilities Moon", "Dev Information Technology")
    assert not MediaDiscovery.on_topic(sc, "Data Driven Success: Unlocking Business Potential With Analytics Consulting", "x")
    assert MediaDiscovery.on_topic(sc, "Moon surface, Apollo 15", "NASA")


def test_weak_score_photo_falls_back_to_ai(settings):
    from app.services.media.discovery import Candidate
    db = Database(settings.db_path); lib = MediaLibrary(db, settings.library_dir)

    class P:
        def search(self, q, limit=8):
            return [Candidate(url="u", download_url="u", title="Mooncake festival moon lantern parade crowd at night", creator="x", license="cc0",
                              attribution="", source="Openverse", width=700, height=500)]
    d = MediaDiscovery(settings, lib, providers=None)
    d.providers = P()
    d._fetch = lambda c, q: (_ for _ in ()).throw(AssertionError("weak hit must not be fetched"))
    d.generator = ImageGenerator(settings, lib, backends=[Backend()])
    sc = Scene(id="s02", index=2, start=0, end=5, layout="photo_headline", narration="x", headline="h",
               search_query="an unrelated long query about something else entirely", topic_terms=["moon"], keywords=["dust"],
               ai_prompt="Moon, dust")
    ch = d.choose(sc, set(), [], VisualSource.auto, False)
    assert ch is not None and ch.source == "ai-generated"


def test_surname_and_sport_titles_are_off_topic():
    sc = Scene(id="s04", index=4, start=0, end=5, layout="photo_headline", narration="x", headline="h",
               search_query="moon", topic_terms=["moon"], keywords=[])
    on = MediaDiscovery.on_topic
    assert not on(sc, "Trevor Moon makes the leaping catch", "Paul L Dineen")
    assert not on(sc, "Moon hits a home run, baseball game", "x")
    assert on(sc, "Full Moon over the lake", "x")
    assert on(sc, "The Moon's North Pole", "NASA Goddard")
    assert on(sc, "Moon crater Tycho from orbit", "x")


def test_headline_ends_on_a_clause():
    from app.services.planning.keywords import headline_from
    for t in ("This demonstration uses advanced optics to project a stunning view of the lunar surface to everyone.",
              "Understanding the Moon is key to unlocking our understanding of the early solar system."):
        h = headline_from(t)
        assert h.split()[-1].lower() not in {"stunning", "our", "a", "unlocking", "to"}, h
        assert len(h.split()) >= 3


def test_headline_never_stubs():
    from app.services.planning.keywords import headline_from
    h = headline_from("This demo proves that the whole approach to lunar mapping is ready for everyone to use today.")
    assert len(h.split()) >= 4 and h.split()[-1].lower() not in {"proves", "that"}, h
    assert len(headline_from("This demo proves that the approach works well.").split()) >= 4


def test_topic_and_authority_boost_lifts_real_nasa_hits_but_not_junk():
    from app.services.media.discovery import Candidate
    sc = Scene(id="s02", index=2, start=0, end=5, layout="photo_headline", narration="x", headline="h",
               search_query="moon", topic_terms=["moon"], keywords=[])
    def cand(t, cr="x"):
        return Candidate(url="u", download_url="u", title=t, creator=cr, license="cc0", attribution="", source="Openverse", width=2000, height=1500)
    good = cand("A Man on the Moon AS11-40-5903", "NASA")
    assert MediaDiscovery.topic_boost(sc, good) >= 0.24
    assert MediaDiscovery.topic_boost(sc, cand("Trevor Moon makes the leaping catch")) == 0.0
    assert MediaDiscovery.topic_boost(sc, cand("Moon", "NASA")) > 0


def test_headline_never_ends_on_adjective_or_participle():
    from app.services.planning.keywords import headline_from
    for t in ("This demonstration showcases cutting-edge propulsion systems designed for deep space missions beyond Earth orbit.",
              "The technology includes advanced navigation software crucial for landing safely on the lunar surface."):
        h = headline_from(t)
        assert h.split()[-1].lower() not in {"designed", "crucial"}, h
        assert len(h.split()) >= 4
    assert headline_from("The technology includes advanced navigation software crucial for landing.") == \
        "The technology includes advanced navigation software crucial for landing"


def test_boost_blocked_for_non_astronomy_context_and_needs_second_signal():
    from app.services.media.discovery import Candidate
    sc = Scene(id="s05", index=5, start=0, end=5, layout="photo_headline", narration="x", headline="h",
               search_query="moon", topic_terms=["moon"], keywords=[])
    def cand(t, cr="x", src="Internet Archive"):
        return Candidate(url="u", download_url="u", title=t, creator=cr, license="cc0", attribution="", source=src, width=2000, height=1500)
    boost = MediaDiscovery.topic_boost
    assert boost(sc, cand("Moon Monk's robes", "DigitalDefection")) == 0.0
    assert boost(sc, cand("Moon And Lake")) == 0.0
    assert boost(sc, cand("Moon")) == 0.0                      # bare topic word alone earns nothing
    assert boost(sc, cand("Moon crater Tycho from lunar orbit")) == 0.12
    assert boost(sc, cand("Apollo 11 Moon landing", "NASA")) == 0.24
    assert boost(sc, cand("Moon painting by NASA artist")) == 0.0


def test_library_reuse_reapplies_context_guards():
    from app.services.media.discovery import MediaDiscovery as M
    sc = Scene(id="s05", index=5, start=0, end=5, layout="photo_headline", narration="x", headline="h",
               search_query="moon", topic_terms=["moon"], keywords=[])
    q = M.quarantine_reason
    assert q(sc, "Moon And Lake")
    assert q(sc, "Moon Monk's robes", "DigitalDefection")
    assert q(sc, "Jupiter and its Moon diagram")
    assert q(sc, "Saturn rings diagram", "NASA") == "other planet or diagram"   # authority alone does not save it
    assert q(Scene(id="s6", index=6, start=0, end=1, layout="photo_headline", narration="x", headline="h", search_query="x", topic_terms=["mars"], keywords=[]), "Mars lander on the surface", "NASA") == ""
    assert q(sc, "Moon") == "no second on-topic signal"
    assert q(sc, "The Moon's North Pole", "NASA Goddard") == ""
    assert q(sc, "Moon crater Tycho from lunar orbit") == ""
    assert q(Scene(id="s1", index=1, start=0, end=1, layout="photo_headline", narration="x", headline="h",
                   search_query="x", topic_terms=[], keywords=[]), "Moon And Lake") == ""   # old plans unchanged


def test_clear_match_passes_second_signal_but_not_context_rules():
    sc = Scene(id="s05", index=5, start=0, end=5, layout="photo_headline", narration="x", headline="h",
               search_query="moon", topic_terms=["moon"], keywords=[])
    q = MediaDiscovery.quarantine_reason
    assert q(sc, "The Moon tonight", "x", 0.73) == ""
    assert q(sc, "moon", "x", 0.86) == ""
    assert q(sc, "moon", "x", 0.45)                       # below the clear-match bar still needs a second signal
    assert q(sc, "Moon And Lake", "x", 0.9)
    assert q(sc, "Moon Monk's robes", "DigitalDefection", 0.9)
    assert q(sc, "Saturn rings diagram", "NASA", 0.9)
    assert q(sc, "Jupiter and its Moon diagram", "x", 0.9)


def test_ai_prompt_and_negative_discourage_collages():
    from app.services.media.imagegen import NEGATIVE
    assert "collage" in NEGATIVE and "grid" in NEGATIVE
    assert "single image" in image_prompt("The Moon", "Dust on the surface", [], 2)


def test_more_context_words_block_boost_and_reuse():
    from app.services.media.discovery import Candidate
    sc = Scene(id="s02", index=2, start=0, end=5, layout="photo_headline", narration="x", headline="h",
               search_query="moon", topic_terms=["moon"], keywords=[])
    t = "Escheresque Forest on the Moon during our lunar settlement conference"
    c = Candidate(url="u", download_url="u", title=t, creator="Jurvetson", license="cc0", attribution="", source="Openverse", width=2000, height=1500)
    assert MediaDiscovery.topic_boost(sc, c) == 0.0
    assert MediaDiscovery.quarantine_reason(sc, t, "Jurvetson", 0.9)
    for w in ("mural", "museum", "selfie", "family", "child", "wedding", "tourist"):
        assert MediaDiscovery.quarantine_reason(sc, f"Moon {w} lunar crater", "", 0.9), w


def test_face_check_skipped_without_opencv_and_rejects_with_stub(monkeypatch, settings, tmp_path):
    settings.image_style = "photo"
    from app.services.media import faces, discovery
    from app.services.media.discovery import Candidate
    img = tmp_path / "a.jpg"; Image.new("RGB", (800, 600), "gray").save(img)
    if not faces.available():
        assert faces.has_prominent_face(img) is False       # no dependency: never rejects
    db = Database(settings.db_path); lib = MediaLibrary(db, settings.library_dir)

    class P:
        def search(self, q, limit=8):
            return [Candidate(url="u1", download_url="u1", title="The Moon's North Pole", creator="NASA Goddard", license="cc0",
                              attribution="", source="Openverse", width=2000, height=1500)]
    d = MediaDiscovery(settings, lib, providers=None); d.providers = P()
    d._fetch = lambda c, q: lib.add(img, source="Openverse", source_url=c.url, title=c.title, creator=c.creator, license="cc0")
    d.generator = ImageGenerator(settings, lib, backends=[Backend()])
    sc = Scene(id="s03", index=3, start=0, end=5, layout="photo_headline", narration="x", headline="h",
               search_query="moon", topic_terms=["moon"], keywords=["crater"], ai_prompt="Moon crater")
    monkeypatch.setattr(faces, "has_prominent_face", lambda p: False)
    assert d.choose(sc, set(), [], VisualSource.auto, False).source != "ai-generated"
    monkeypatch.setattr(faces, "has_prominent_face", lambda p: True)
    assert d.choose(sc, set(), [], VisualSource.auto, False).source == "ai-generated"
