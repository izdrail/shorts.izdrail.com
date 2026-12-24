from __future__ import annotations

import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from app.config import reset_settings
from app.jobs.manager import JobCancelled
from app.main import create_app
from app.schemas.models import LayoutType, Scene, ScenePlan
from app.services.media.ltx_client import VideoBackendError
from app.services.media.ltx_scenes import LtxSceneGenerator, scene_prompt
from tests.conftest import login


def test_script_flow_chooses_project_visuals_only_when_configured(monkeypatch, tmp_path):
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    monkeypatch.setenv('VIDEO_GENERATION_URL', 'http://ltx:8094')
    monkeypatch.setenv('VIDEO_GENERATION_TOKEN', 'unit-test-token-longer-than-32-characters')
    reset_settings()
    app = create_app()
    calls = []
    monkeypatch.setattr(app.state.chat, '_queue', lambda *a, **k: calls.append(a))
    monkeypatch.setattr(app.state.ctx.jobs, 'submit', lambda *a, **k: calls.append(a))
    c = login(TestClient(app))
    assert 'Sliding images' in c.get('/').text and 'Sliding videos (local LTX)' in c.get('/').text
    user_words = 'Pebbles cover the shore. Gentle waves make them shine. The tide carries sand away.'
    res = c.post('/api/chat', json={'text': user_words, 'mode': 'script', 'scene_visual_mode': 'ltx_video'})
    assert res.status_code == 200, res.text
    pid = res.json()['project_id']
    req = app.state.ctx.pipeline.request(pid)
    assert req.scene_visual_mode == 'ltx_video' and req.script_text == user_words
    assert calls == [(pid, 'generate', {}, 'Generate the Short')]
    assert 'id="scene-visual-mode"' not in c.get(f'/chat/{pid}').text
    assert c.post('/api/chat', json={'text': user_words, 'scene_visual_mode': 'anything'}).status_code == 422
    assert c.post('/api/chat', json={'text': user_words, 'scene_visual_mode': 'ltx_video'},
                  headers={'Sec-Fetch-Site': 'cross-site'}).status_code == 403
    default = c.post('/api/chat', json={'text': 'A different script about blue moons.', 'mode': 'script'})
    assert app.state.ctx.pipeline.request(default.json()['project_id']).scene_visual_mode == 'images'
    assert 'Sliding videos (local LTX)' in c.get('/classic').text
    classic = c.post('/projects', data={'topic': 'Sea life', 'script_text': user_words, 'scene_visual_mode': 'ltx_video'},
                     follow_redirects=False)
    assert classic.status_code == 303
    classic_pid = classic.headers['location'].rsplit('/', 1)[1]
    assert app.state.ctx.pipeline.request(classic_pid).scene_visual_mode == 'ltx_video'
    assert calls[-1] == (classic_pid, 'prepare', {'project_id': classic_pid})


def test_disabled_script_choice_rejected_without_creating_project(monkeypatch, tmp_path):
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    monkeypatch.delenv('VIDEO_GENERATION_URL', raising=False)
    reset_settings()
    app = create_app()
    c = login(TestClient(app))
    assert 'id="scene-visual-mode"' not in c.get('/').text
    assert c.post('/api/chat', json={'text': 'Here is the script to use.', 'scene_visual_mode': 'ltx_video'}).status_code == 422
    assert c.post('/projects', data={'topic': 'Ocean', 'scene_visual_mode': 'ltx_video'}).status_code == 422
    assert not app.state.ctx.db.list_projects()


def scene(sid='s1', start=0, end=4, layout=LayoutType.photo_headline, index=0):
    return Scene(id=sid, index=index, start=start, end=end, narration='Words are kept.', headline='Pebbles',
                 visual_description='Gentle waves lap over dark pebbles.', layout=layout)


def test_scene_video_resume_reuses_same_job_and_only_changes_missing_media(tmp_path):
    scenes = [scene('intro', end=1, layout=LayoutType.title), scene('s2', 1, 4, index=1), scene('s3', 4, 5.9, index=2)]
    beat = 'The river rose after the storm.'
    scenes[1].narration = beat
    scenes[1].visual_description = 'Unrelated illustration: a model train.'
    plan = ScenePlan(duration=5.9, scenes=scenes)
    prompt = scene_prompt(scenes[1])
    assert 'Water moves past reeds' in prompt
    assert beat not in prompt and 'model train' not in prompt
    events = []
    class Backend:
        def start(self, payload, jid):
            events.append(('start', jid, payload))
            if [e[0] for e in events].count('start') == 1:
                raise VideoBackendError(502, 'Response lost after acceptance')
            return {'id': jid, 'status': 'running', 'stage': 'denoising'}
        def status(self, jid):
            if len(events) == 1:
                raise VideoBackendError(404, 'Job not present yet')
            return {'id': jid, 'status': 'succeeded'}
        def fetch(self, jid, path): path.write_bytes(b'upstream fixture')
    class Library:
        def add_video(self, clip, jid, title):
            assert clip.read_bytes() == b'upstream fixture'
            (tmp_path / jid).write_bytes(b'persisted fixture')
            return {'id': jid, 'kind': 'video'}
    from app.schemas.models import MediaChoice
    choose = lambda row, score: MediaChoice(asset_id=row['id'], kind=row['kind'], path=str(tmp_path / row['id']))
    checkpoints = []
    g = LtxSceneGenerator(Backend(), sleep=lambda _: None)
    with pytest.raises(ValueError, match='saved scenes are kept'):
        g.populate(tmp_path, plan, Library(), choose, lambda *x: checkpoints.append(x), None)
    result = g.populate(tmp_path, plan, Library(), choose, lambda *x: checkpoints.append(x), None)
    assert events[0][1] == events[1][1] and events[1][2]['profile'] == 'vertical-10s'
    assert events[2][2]['profile'] == 'vertical-preview' and all(not e[2]['audio'] for e in events)
    assert [s.media.kind if s.media else None for s in result.scenes] == [None, 'video', 'video']
    assert [s.narration for s in result.scenes] == ['Words are kept.', beat, 'Words are kept.']
    assert checkpoints == [(1, 2), (2, 2)]
    assert g.populate(tmp_path, plan, Library(), choose, lambda *x: None, None) is plan
    assert len(events) == 3


def test_cancellation_reaches_only_the_active_scene_job(tmp_path):
    plan = ScenePlan(duration=4, scenes=[scene()])
    ids = []
    class Backend:
        def start(self, _, jid):
            ids.append(('start', jid)); return {'id':jid, 'status':'running'}
        def cancel(self, jid): ids.append(('cancel', jid)); return {'id': jid, 'status': 'cancelled'}
    class Ctx:
        checks = 0
        def progress(self, *args): pass
        def check_cancel(self):
            self.checks += 1
            if self.checks == 3:
                raise JobCancelled()
    with pytest.raises(JobCancelled):
        LtxSceneGenerator(Backend()).populate(tmp_path, plan, None, None, None, Ctx())
    assert ids == [('start', ids[0][1]), ('cancel', ids[0][1])]


def test_studio_recovers_after_chat_actions_are_registered(monkeypatch, settings):
    from app.context import build_app

    ctx = build_app(settings)
    monkeypatch.setattr(ctx.jobs, 'recover', lambda: ctx.jobs.handlers['chat_action'])
    create_app(ctx)
    ctx.jobs.pool.shutdown(wait=True)


def test_unix_socket_client_repeated_requests(settings, tmp_path):
    import socketserver
    import threading
    from http.server import BaseHTTPRequestHandler
    from app.services.media.ltx_client import LocalVideoClient

    class Handler(BaseHTTPRequestHandler):
        def address_string(self):
            return "local-socket"

        def do_GET(self):
            assert self.path == '/health'
            assert self.headers['Host'] == 'ltx.internal'
            assert self.headers['Authorization'] == 'Bearer ' + 'x' * 32
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(b'{"ready":true}')

    settings.video_generation_url = 'http://ltx.internal'
    settings.video_generation_token = 'x' * 32
    settings.video_generation_socket = str(tmp_path / 'ltx.sock')
    with socketserver.UnixStreamServer(settings.video_generation_socket, Handler) as worker:
        listener = threading.Thread(target=worker.serve_forever)
        listener.start()
        try:
            client = LocalVideoClient.from_settings(settings)
            assert client.health() == client.health() == {'ready': True}
        finally:
            worker.shutdown()
            listener.join()
    settings.video_generation_socket = 'relative.sock'
    with pytest.raises(ValueError, match='absolute path'):
        LocalVideoClient.from_settings(settings)


def test_queue_full_waits_with_same_key_then_attaches_clip(tmp_path):
    clock = [0]
    attempts = []

    class Backend:
        def start(self, payload, jid):
            attempts.append((payload, jid))
            if len(attempts) == 1:
                raise VideoBackendError(429, 'busy')
            return {'id': jid, 'status': 'succeeded'}

        def fetch(self, jid, target):
            target.write_bytes(b'fake-clip')

    class Library:
        def add_video(self, path, jid, title):
            assert path.read_bytes() == b'fake-clip'
            return jid

    from app.schemas.models import MediaChoice
    plan = ScenePlan(duration=4, scenes=[scene()])
    generator = LtxSceneGenerator(Backend(), now=lambda: clock[0], sleep=lambda step: clock.__setitem__(0, clock[0] + step))
    generator.populate(tmp_path, plan, Library(), lambda jid, score: MediaChoice(asset_id=jid, kind='video'),
                       lambda *args: None, None)
    assert attempts[0] == attempts[1]
    assert clock[0] == 5
    assert plan.scenes[0].media.kind == 'video'


def test_script_worker_composes_silent_video_and_keeps_audio_tracks(tmp_path, monkeypatch, settings):
    from app.context import build_app
    from app.services.media.generated_video import probe
    from app.services.media.ltx_client import LocalVideoClient
    from tests.test_chat import ToneEngine

    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        pytest.skip('FFmpeg is required')
    sample = tmp_path / 'sample.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=288x512:rate=24',
                    '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000', '-t', '2.04',
                    '-c:v', 'libx264', '-c:a', 'aac', str(sample)], check=True, timeout=20)
    assert probe(sample)['has_audio']

    class Backend:
        def start(self, payload, jid):
            assert payload['audio'] is False
            return {'id': jid, 'status': 'succeeded'}

        def fetch(self, jid, target):
            shutil.copyfile(sample, target)

    settings.video_generation_url = 'http://ltx.internal'
    monkeypatch.setattr(LocalVideoClient, 'from_settings', lambda settings: Backend())
    ctx = build_app(settings)
    ctx.pipeline.tts.engines['piper'] = ToneEngine()
    ctx.pipeline.tts.engines['kokoro'] = type('NoKokoro', (), {'available': lambda self: False})()
    ctx.pipeline.transcriber = type('NoWhisper', (), {'transcribe': lambda self, wav: []})()
    monkeypatch.setattr(ctx.pipeline, 'render', lambda pid, job: ctx.pipeline.build(pid, job))
    app = create_app(ctx)
    try:
        c = login(TestClient(app))
        words = 'The tide rises. Waves wash over the pebbles on the shore. The moon pulls the tide toward the open ocean.'
        response = c.post('/api/chat', json={'text': words, 'mode': 'script', 'scene_visual_mode': 'ltx_video'})
        assert response.status_code == 200, response.text
        pid = response.json()['project_id']
        ctx.jobs.join(timeout=60)
        assert ctx.db.list_jobs(pid, 1)[0]['status'] == 'done', ctx.db.list_jobs(pid, 1)
        plan = ctx.pipeline.load_plan(pid)
        assert ' '.join(scene.narration for scene in plan.scenes) == words
        assert plan.scenes[0].layout == LayoutType.title and plan.scenes[0].media is None
        hf = ctx.pipeline.pdir(pid) / 'hf'
        assert (hf / 'assets/audio/voice.wav').stat().st_size > 100
        assert (hf / 'assets/audio/music.wav').stat().st_size > 100
        state = c.get('/api/chat/' + pid).json()
        for scene, visible in zip(plan.scenes[1:], state['scenes'][1:]):
            assert scene.media.kind == visible['media_kind'] == 'video'
            assert c.get(visible['image_url']).headers['content-type'] == 'image/jpeg'
            prepared = hf / 'assets/media' / f'{scene.id}.mp4'
            assert probe(prepared)['has_audio'] is False
            assert scene.duration - .1 <= probe(prepared)['duration_seconds'] <= scene.duration + .8
            assert 'muted' in (hf / 'compositions' / f'{scene.id}.html').read_text()
    finally:
        ctx.jobs.pool.shutdown(wait=True, cancel_futures=True)
