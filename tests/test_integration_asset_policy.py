import io
from pathlib import Path

import pytest
from PIL import Image

from app.database.db import Database
from app.schemas.models import GenerationRequest, Scene, ScenePlan
from app.services.media.discovery import MediaDiscovery
from app.services.pipeline import Pipeline


class LocalImageBackend:
    name = "test"
    model = "unit-test-only"

    def __init__(self):
        self.prompts = []

    def available(self):
        return True

    def generate(self, prompt, *_):
        self.prompts.append(prompt)
        buf = io.BytesIO()
        Image.new("RGB", (512, 512), "blue").save(buf, "JPEG")
        return buf.getvalue()


def test_generated_and_regenerated_assets_stay_in_the_integration_project(settings, tmp_path, monkeypatch):
    db = Database(settings.db_path)
    pipe = Pipeline(settings, db)
    backend = LocalImageBackend()
    pipe.integration_imagegen.backends = [backend]
    req = GenerationRequest(topic="Garden", visual_source="auto", voice="en_GB-alba-medium", tts_engine="piper",
                            source_url="https://news.example/story", source_text="A garden grows.", image_style="photo")
    private = tmp_path / "private.jpg"
    Image.new("RGB", (512, 512), "red").save(private)
    asset = pipe.lib.add(private, source="upload", title="Garden")
    old = MediaDiscovery._choice(asset, 1.0)
    legacy = pipe.create(req, "original browser workflow")
    pid = pipe.create(req, "integration workflow", owner="integration")
    other = pipe.create(req, "another integration workflow", owner="integration")
    scene = Scene(id="scene-1", index=0, start=0, end=10, narration="A garden grows.", search_query="Garden", media=old)
    plan = ScenePlan(duration=10, scenes=[scene])
    pipe.save_plan(legacy, plan)
    assert pipe.replace_asset(legacy, scene.id, old.asset_id).scenes[0].media.asset_id == old.asset_id
    pipe.save_plan(pid, plan)
    with pytest.raises(KeyError):
        pipe.replace_asset(pid, scene.id, old.asset_id)
    monkeypatch.setattr(pipe, "_page_images", lambda *_: pytest.fail("integration should not fetch article visuals"))
    rebuilt = pipe.media(pid, plan, req)
    for made in (rebuilt, pipe.generate_visual(pid, scene.id), pipe.regenerate_visual(pid, scene.id)):
        choice = made.scenes[0].media
        assert choice is not None and choice.source == "ai-generated"
        assert Path(choice.path).is_relative_to(pipe.pdir(pid) / "scene-assets")
        assert not pipe._scene_discovery(other).lib.get(choice.asset_id)
        assert not pipe.lib.get(choice.asset_id)
        assert pipe._scene_discovery(pid).providers is None
    assert [row['id'] for row in pipe.lib.all()] == [old.asset_id]
    assert len(backend.prompts) == 3
    assert all(prompt.startswith("Realistic editorial illustration of Garden.") for prompt in backend.prompts)


def test_voice_worker_rejects_legacy_clone_or_private_track_on_integration_project(settings):
    pipe = Pipeline(settings, Database(settings.db_path))
    req = GenerationRequest(topic="Garden", voice="en_GB-alba-medium", tts_engine="piper")
    pid = pipe.create(req, "integration workflow", owner="integration")
    for dangerous in ({"tts_engine":"xtts", "voice":"private-clone"}, {"music_track":"private-track"}):
        with pytest.raises(ValueError, match="public narration"):
            pipe.voice(pid, ScenePlan(duration=0, scenes=[]), req.model_copy(update=dangerous))


@pytest.mark.parametrize("published, expected", [("2022-07-12", "SOURCE · 2022-07-12"), ("", "SOURCE DATE UNAVAILABLE")])
def test_news_title_card_labels_source_date_not_build_date(settings, monkeypatch, published, expected):
    from app.schemas.models import LayoutType, Script
    from app.services.hyperframes.builder import HyperframesBuilder
    pipe = Pipeline(settings, Database(settings.db_path))
    req = GenerationRequest(topic="Garden", source_text="Summary", published_at=published,
                            voice="en_GB-alba-medium", tts_engine="piper")
    pid = pipe.create(req, owner="integration")
    d = pipe.pdir(pid)
    pipe.save_script(pid, Script(title="Garden", hook="Garden news", sections=[]))
    pipe.save_plan(pid, ScenePlan(duration=4, voice_path=str(d / "tmp" / "voice.wav"), scenes=[
        Scene(id="s01", index=0, start=0, end=4, narration="Garden news", layout=LayoutType.title)]))
    captured = {}
    def capture(self, *args, **kwargs):
        captured.update(kwargs)
        return d / "hf"
    monkeypatch.setattr(HyperframesBuilder, "build", capture)
    pipe.build(pid)
    assert captured["date_text"] == expected



def test_integration_voice_cache_is_separate_and_model_config_is_frozen(settings):
    pipe = Pipeline(settings, Database(settings.db_path))
    req = GenerationRequest(topic="Garden", voice="en_GB-alba-medium", tts_engine="piper")
    pid = pipe.create(req, owner="integration")
    legacy = pipe.create(req, title="Legacy")
    scoped = pipe.narration_service(pid)
    shared = pipe.narration_service(legacy)
    options = {"engine": "piper", "voice": "en_GB-alba-medium"}
    name = f"{scoped.key('Line', 'piper', 'en_GB-alba-medium', 'en', 1)}.wav"
    (scoped.cache / name).touch()
    (shared.cache / name).touch()
    assert scoped.forget(["Line"], **options) == 1
    assert (shared.cache / name).exists()
    baseline = pipe.integration_imagegen.s.image_offline_model
    settings.image_offline_model = "different-legacy-model"
    pipe.imagegen.apply_settings()
    assert pipe.integration_imagegen.s.image_offline_model == baseline



def test_restarted_runtime_keeps_persisted_legacy_settings_out_of_integration(settings):
    from app.context import build_app
    startup = settings.model_copy(update={"image_offline_model": "startup-model",
                                          "image_prompt_template": "startup prompt",
                                          "image_negative": "startup negative",
                                          "default_transition": "cut"})
    first = build_app(startup.model_copy(deep=True))
    saved = {"image_offline_model": "legacy-model", "image_prompt_template": "legacy prompt",
             "image_negative": "legacy negative", "default_transition": "fade"}
    for key, value in saved.items():
        first.db.set_setting(key, value)
    first.jobs.pool.shutdown()
    restarted = build_app(startup.model_copy(deep=True))  # fresh process wiring, same disposable DB
    try:
        for key, value in saved.items():
            assert getattr(restarted.settings, key) == value
            assert getattr(restarted.pipeline.integration_imagegen.s, key) == getattr(startup, key)
    finally:
        restarted.jobs.pool.shutdown()
