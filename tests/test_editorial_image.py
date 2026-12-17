import io

from PIL import Image, ImageDraw, ImageFont

from app.database.db import Database
from app.services.media.editorial import lettering_hint, scene_subjects
from app.services.media.imagegen import ImageGenerator, RemoteBackend
from app.services.media.library import MediaLibrary


def test_literal_scene_target_survives_final_provider_json(settings, tmp_path, monkeypatch):
    source = 'The Northern Observatory published an image of the “Copper Ridge” in the Cedar Valley.'
    topics = scene_subjects(source, 'Northern Observatory images: Copper Ridge', 'The new images show spectra.', 'A distant valley in space')
    assert topics == ('Copper Ridge',)
    assert scene_subjects(source, 'Northern Observatory', 'A view of Alder Moon', 'Alder Moon') == ('Northern Observatory',)
    raw = io.BytesIO()
    Image.new('RGB', (128, 128), 'blue').save(raw, 'PNG')
    calls = []
    backend = RemoteBackend('https://images.fixture.invalid', 'fixture', model='hyper-sd15-8step-cfg')
    def http(payload, **kwargs):
        calls.append(payload.copy())
        return type('Response', (), {'status_code': 200, 'content': raw.getvalue()})()
    monkeypatch.setattr(backend, '_post', http)
    monkeypatch.setattr('app.services.media.safety.validate_url', lambda *_: None)
    settings.image_prompt_template = 'camera styling ' + 'word ' * 65 + '{style} {prompt}'
    gen = ImageGenerator(settings, MediaLibrary(Database(tmp_path / 'images.db'), tmp_path / 'library'), backends=[backend])
    gen.generate('A distant landscape', seed=12, required_subjects=topics)
    gen.generate('An explicit user prompt', seed=12)
    assert calls[0]['prompt'].startswith('Primary illustration subject: Copper Ridge.')
    assert 'Primary illustration subject:' not in calls[1]['prompt'] and calls[1]['prompt'].endswith('An explicit user prompt')
    assert {k: v for k, v in calls[0].items() if k != 'prompt'} == {k: v for k, v in calls[1].items() if k != 'prompt'}


def test_optional_local_lettering_screen_is_a_hint_only(tmp_path, monkeypatch):
    import shutil
    img = Image.new('RGB', (640, 640), 'white')
    lettering = tmp_path / 'synthetic.png'
    clean = tmp_path / 'plain.png'
    img.save(clean)
    font = ImageFont.truetype('DejaVuSans.ttf', 68)
    ImageDraw.Draw(img).text((90, 260), 'SAMPLE TEXT', font=font, fill='black')
    img.save(lettering)
    if shutil.which('tesseract'):
        assert lettering_hint(lettering) == 'possible_lettering'
        assert lettering_hint(clean) == 'not_detected'
    monkeypatch.setattr(shutil, 'which', lambda _: None)
    assert lettering_hint(lettering) == 'unavailable'
