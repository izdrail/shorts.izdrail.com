"""Local workbench integration. GPU inference is represented by an explicit stub boundary."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.api import video_generation as api
from app.context import build_app
from app.main import create_app
from app.services.media.generated_video import probe
from app.services.media.ltx_client import LocalVideoClient, VideoBackendError
from app.services.media.video_loop import LoopService, LoopSpec, package
from app.services.media.video_workbench import normalize_image
from tests.conftest import login
from tests.test_video_generation_integration import clip, configured

BASE = "/api/video-generation"
ALPHA = "a" * 32


class WorkerStub:
    def __init__(self, clip):
        self.clip, self.jobs, self.started, self.cancelled = clip, {}, [], []
        self.once = False

    def capabilities(self):
        return {"modes": ["text-to-video", "image-to-video"], "profiles": [{"id": "vertical-10s"}, {"id": "wide-10s"}]}

    def start(self, data, key):
        self.started.append((key, data))
        self.jobs.setdefault(key, dict(id=key, status="queued", stage="queued"))
        if self.once:
            self.once = False
            raise VideoBackendError(502, "connection dropped after admission")
        return self.jobs[key]

    def status(self, jid):
        if jid not in self.jobs:
            raise VideoBackendError(404, "not found")
        return self.jobs[jid]

    def cancel(self, jid):
        self.cancelled.append(jid)
        self.jobs[jid].update(status="cancelled", stage="cancelled")
        return self.jobs[jid]

    def fetch(self, jid, dest):
        assert self.jobs[jid]['status'] == 'succeeded'
        shutil.copyfile(self.clip, dest)


def png(size=(64, 64)):
    stream = io.BytesIO()
    Image.new("RGB", size, "red").save(stream, format="PNG")
    return stream.getvalue()


def test_authenticated_workbench_prompt_image_proxy_retry_and_old_worker(monkeypatch, tmp_path):
    configured(monkeypatch, tmp_path)
    calls = []

    class Worker(LocalVideoClient):
        def capabilities(self): return {"modes": ["text-to-video", "image-to-video"], "profiles": [{"id": "wide-10s"}]}
        def start(self, data, key):
            calls.append((data, key)); return {"id": key}
        def queue(self, limit): return {"jobs": [], "counts": {}}
        def retry(self, jid, key): return {"id": key, "retry_of": jid}

    monkeypatch.setattr(api, "LocalVideoClient", Worker)
    c = TestClient(create_app())
    assert c.get(BASE + "/workbench").status_code == 401
    assert c.get(BASE + "/jobs").status_code == 401
    assert c.post(BASE + "/jobs/image").status_code == 401
    c = login(c)
    work = c.get(BASE + "/workbench").json()
    assert not work['loops_enabled'] and len(work['templates']) == 4
    assert c.get(BASE + "/jobs?limit=100").status_code == 422
    req = {"style": "cinematic", "prompt": "A wet street", "image": True}
    improved = c.post(BASE + "/improve", json=req).json()["prompt"]
    assert improved.startswith(req['prompt']) and "reference frame" in improved and "Cinematic" in improved
    assert c.post(BASE + "/improve", json=req | {"prompt": improved}).json()['prompt'] == improved
    assert c.post(BASE + "/improve", json=req, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    form = {"settings": json.dumps({"prompt": "A walk", "profile": "wide-10s", "request_id": ALPHA, "style": "natural"})}
    files = {"image": ("../../caller-supplied-name.png", png((800, 600)), "image/png")}
    assert c.post(BASE + "/jobs/image", files=files, data=form, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    r = c.post(BASE + "/jobs/image", files=files, data=form)
    assert r.status_code == 202, r.text
    with Image.open(io.BytesIO(base64.b64decode(calls[-1][0]['image_jpeg']))) as im:
        assert im.format == 'JPEG' and im.size == (512, 384)
    assert "Natural colours" in calls[-1][0]["prompt"] and calls[-1][1] == ALPHA
    assert c.post(BASE + "/jobs/image", files={"image": ("abc.png", b"this is not an image")}, data=form).status_code == 422
    assert c.post(BASE + "/jobs/image", files=files, data={"settings": "{}"}).status_code == 422
    assert c.post(BASE + f"/jobs/{ALPHA}/retry", json={"request_id": "b" * 32}).status_code == 202
    monkeypatch.setattr(Worker, 'capabilities', lambda self: {"modes": ["text-to-video"]})
    assert c.post(BASE + "/jobs/image", files=files, data=form).status_code == 503
    assert len(calls) == 1


def test_loop_uses_same_intent_for_lost_reply_previews_once_and_stops(monkeypatch, tmp_path, clip):
    ctx = build_app(configured(monkeypatch, tmp_path))
    worker = WorkerStub(clip)
    moment = [1000.0]
    loop = LoopService(ctx, worker, clock=lambda: moment[0]); loop.ready = True
    spec = LoopSpec(request_id=ALPHA, theme="adventure", subtitles=True)
    assert loop.start(spec, preview=True)['limit'] == 1
    assert loop.start(spec, preview=True)['id'] == ALPHA
    with pytest.raises(VideoBackendError, match='different settings'):
        loop.start(spec, preview=False)
    worker.once = True
    loop.tick(); loop.tick()
    jid = worker.started[0][0]
    assert worker.started[0] == worker.started[1] and len(worker.jobs) == 1
    worker.jobs[jid].update(status='succeeded', stage='succeeded')
    assert loop.annotate([worker.jobs[jid]])[0]['stage'] == 'packaging'
    assert loop.result(jid) is None
    loop.tick()
    published = loop.result(jid)
    assert published and probe(published)['has_audio']
    assert 'The trail leads somewhere new.' in loop.result(jid, 'vtt').read_text()
    assert loop.current()['status'] == 'completed' and loop.current()['made'] == 1
    rendered = loop.annotate([worker.jobs[jid]])[0]
    assert rendered['captions'] and rendered['title'] == 'Adventure Series · Preview'
    assert LoopService(ctx, worker, prepare=False).result(jid) == published
    moment[0] += 32
    run = LoopSpec(request_id='b'*32, theme='urban', max_clips=0)
    loop.start(run, preview=False); loop.tick()
    active = worker.started[-1][0]
    loop.stop(run.request_id); loop.tick(); loop.tick()
    assert worker.cancelled == [active] and loop.current()['status'] == 'stopped'
    moment[0] += 1000; loop.tick()
    assert len(worker.jobs) == 2 and published.is_file()


def test_loop_spacing_restart_fence_and_stop_without_admission(monkeypatch, tmp_path, clip):
    ctx = build_app(configured(monkeypatch, tmp_path)); worker = WorkerStub(clip)
    instant = [1000.0]
    first = LoopService(ctx, worker, clock=lambda: instant[0]); first.ready = True
    first.start(LoopSpec(request_id=ALPHA, theme='urban', variation='camera', interval=60), preview=False)
    first.tick()
    old = worker.started[-1][0]
    worker.jobs[old].update(status='succeeded', stage='succeeded')
    first.tick()
    instant[0] += 59; first.tick(); assert len(worker.jobs) == 1
    instant[0] += 2; first.tick(); assert len(worker.jobs) == 2
    assert worker.started[0][1]['prompt'] != worker.started[1][1]['prompt']
    with pytest.raises(VideoBackendError, match='current loop'):
        first.start(LoopSpec(request_id='9'*32, theme='urban'), preview=True)
    second = LoopService(ctx, worker, clock=lambda: instant[0]); active = worker.started[-1][0]

    async def restart():
        async with second.lifespan():
            assert second.current()['status'] == 'stopping'
            second.tick(); second.tick()
            assert second.current()['status'] == 'interrupted'
    asyncio.run(restart())
    assert worker.cancelled == [active] and len(worker.jobs) == 2 and first.result(old).is_file()
    first.start(LoopSpec(request_id='b'*32, theme='urban'), preview=True)
    first.stop('b'*32); first.tick()
    assert len(worker.jobs) == 2 and first.current()['status'] == 'stopped'


def test_ffmpeg_real_encode_720_upscale_with_narration_music_and_subtitles(clip, tmp_path):
    narration, music, out = (tmp_path / n for n in ('voice.wav', 'bed.mp3', 'clip.mp4'))
    for target, freq in ((narration, 700), (music, 230)):
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', f'sine=f={freq}:sample_rate=24000', '-t', '0.7', str(target)], check=True, timeout=12)
    spec = LoopSpec(request_id=ALPHA, theme='nature', volume=70, resolution='720', subtitles=True).model_dump()
    details = package(clip, out, spec, 'A local caption', narration, music)
    assert (details['width'], details['height']) == (720, 1280) and details['has_audio']
    streams = json.loads(subprocess.check_output(['ffprobe', '-v', 'error', '-of', 'json', '-show_entries', 'stream=codec_type,codec_name', str(out)], timeout=12))['streams']
    assert {s['codec_type']: s['codec_name'] for s in streams} == {'video': 'h264', 'audio': 'aac', 'subtitle': 'mov_text'}
    assert 'A local caption' in out.with_suffix('.vtt').read_text()


def test_reference_normalization_rejects_non_image_and_animation():
    with pytest.raises(ValueError, match='readable'):
        normalize_image(b'not a still')
    stream = io.BytesIO(); a = Image.new('RGB', (12, 12), 'red'); b = Image.new('RGB', (12, 12), 'green')
    a.save(stream, format='PNG', append_images=[b], save_all=True)
    with pytest.raises(ValueError, match='still image'):
        normalize_image(stream.getvalue())


def test_local_prompt_model_uses_only_configured_private_origin_and_persists_loop_shot(monkeypatch, tmp_path, clip):
    import httpx
    from app.services.media.video_workbench import LocalPromptWriter
    calls = []

    def model(req):
        calls.append(req)
        assert req.url.host == '127.0.0.1' and req.url.path == '/api/generate'
        assert json.loads(req.content)['model'] == 'staged-model'
        return httpx.Response(200, json={'response': json.dumps({'shot': 'A steady tracking shot follows the explorer through the lantern-lit forest.'})})

    for origin in ('https://example.com', 'http://169.254.169.254', 'http://192.0.2.5', 'http://127.0.0.1@8.8.8.8', 'http://127.0.0.1/path'):
        assert not LocalPromptWriter(origin, 'staged-model', transport=httpx.MockTransport(model)).enabled
    writer = LocalPromptWriter('http://127.0.0.1:11434', 'staged-model', transport=httpx.MockTransport(model))
    ctx = build_app(configured(monkeypatch, tmp_path)); worker = WorkerStub(clip)
    loop = LoopService(ctx, worker, prompt_writer=writer); loop.ready = True
    spec = LoopSpec(request_id=ALPHA, theme='adventure', variation='ai')
    loop.start(spec, preview=True); loop.start(spec, preview=True); loop.tick()
    assert len(calls) == 1 and len(worker.started) == 1
    assert worker.started[0][1]['prompt'].startswith('A steady tracking shot')
