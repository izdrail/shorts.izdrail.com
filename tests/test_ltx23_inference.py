"""CPU-only route/queue checks. Fake engine does not claim XPU generation."""
from __future__ import annotations

import asyncio
import asyncio as aio
import importlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

pytest.importorskip("aiohttp")
from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parents[1] / "inference" / "ltx23"
TOKEN = "test-not-a-real-token-for-ltx-route-checks"


@pytest.fixture
def mod(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT))
    return importlib.import_module("server")


def test_validate_profile_and_seed(mod):
    req = mod.request_data({"prompt": "  ripples  ", "audio": False, "seed": 0})
    assert req == {"prompt": "ripples", "seed": 0, "audio": False, "profile": "vertical-preview"}
    assert mod.request_data({"prompt": "ok", "profile": "vertical-10s"})["profile"] == "vertical-10s"
    for x in ({"prompt": "  "}, {"prompt": "a\0b"}, {"prompt": "ok", "width": 2048}, {"prompt": "ok", "seed": True},
              {"prompt": "ok", "audio": "yes"}, {"prompt": "ok", "profile": "image-to-video"}, {"prompt": "ok", "profile": []}):
        with pytest.raises(ValueError):
            mod.request_data(x)


def test_graph_contract(mod):
    a = mod.build("sea", 1, True)
    b = mod.build("sky", 2, False)
    assert a["6"]["inputs"] == {"width": 288, "height": 512, "length": 49, "batch_size": 1}
    long = mod.build("water", 42, True, "vertical-10s")
    assert long["6"]["inputs"]["length"] == long["8"]["inputs"]["frames_number"] == 241
    assert mod.PROFILES["vertical-10s"]["frames"] == 240
    assert a["19"]["inputs"]["audio"] == ["18", 0]
    assert "audio" not in b["19"]["inputs"] and "18" not in b
    assert b["3"]["inputs"]["text"] == "sky" and b["10"]["inputs"]["noise_seed"] == 2
    assert not any("API" in item["class_type"] or "http" in json.dumps(item) for item in a.values())


def test_routes_and_restart(mod, monkeypatch, tmp_path):
    async def body():
        called = []
        started = aio.Event()
        release = aio.Event()

        class Stub:
            async def render(self, work, params, progress):
                called.append(params["prompt"])
                work.mkdir()
                progress("denoising", 34)
                if not started.is_set():
                    started.set()
                    await release.wait()
                (work / "result.mp4").write_bytes(b"stub-decode-is-not-tested-here")

        monkeypatch.setattr(mod, "check_models", lambda _: [])
        headers = {"Authorization": "Bearer " + TOKEN}
        state = tmp_path / "state"
        async with TestClient(TestServer(mod.make_app(state, tmp_path, TOKEN, Stub()))) as c:
            assert (await c.get("/health")).status == 401
            assert (await c.get("/health", headers=headers)).status == 200
            caps = await (await c.get("/capabilities", headers=headers)).json()
            assert caps["modes"] == ["text-to-video"] and caps["native_audio"]
            assert [p["id"] for p in caps["profiles"]] == ["vertical-preview", "vertical-10s"]
            assert (await c.post("/jobs", json={"prompt": "bad", "source": "url"}, headers=headers)).status == 422

            async def add(prompt):
                r = await c.post("/jobs", json={"prompt": prompt}, headers=headers)
                assert r.status == 202
                return (await r.json())["id"]

            a = await add("cancel me")
            await asyncio.wait_for(started.wait(), 1)
            b = await add("render me")
            d = await add("cancel queued")
            e = await add("third queued")
            assert (await c.post("/jobs", json={"prompt": "over limit"}, headers=headers)).status == 429
            assert (await c.get(f"/jobs/{b}/result", headers=headers)).status == 409
            assert (await c.get("/jobs/not-a-job", headers=headers)).status == 404
            await c.post(f"/jobs/{d}/cancel", headers=headers)
            await c.post(f"/jobs/{a}/cancel", headers=headers)

            async def state_of(j):
                return await (await c.get(f"/jobs/{j}", headers=headers)).json()
            for _ in range(40):
                if (await state_of(e))["status"] == "succeeded":
                    break
                await asyncio.sleep(.01)
            assert (await state_of(a))["status"] == "cancelled"
            assert (await state_of(d))["status"] == "cancelled"
            assert (await state_of(b))["status"] == "succeeded"
            result = await c.get(f"/jobs/{b}/result", headers=headers)
            assert result.status == 200 and result.headers["Content-Type"] == "video/mp4"
            assert await result.read() == b"stub-decode-is-not-tested-here"
            assert called == ["cancel me", "render me", "third queued"]
        async with TestClient(TestServer(mod.make_app(state, tmp_path, TOKEN, Stub()))) as c:
            assert (await (await c.get(f"/jobs/{b}", headers=headers)).json())["status"] == "succeeded"
    asyncio.run(body())


def test_interrupted_running_job_is_not_requeued(mod, tmp_path):
    db = tmp_path / "store.sqlite"
    s = mod.Store(db)
    a = s.submit(mod.request_data({"prompt": "hold"}))
    s.start(a)
    s.db.close()
    second = mod.Store(db)
    assert second.get(a)["status"] == "failed"
    assert second.next() is None
    second.db.close()


def test_missing_assets_prevents_enqueue(mod, tmp_path):
    async def body():
        async with TestClient(TestServer(mod.make_app(tmp_path / "state", tmp_path / "missing", TOKEN))) as c:
            headers = {"Authorization": "Bearer " + TOKEN}
            r = await c.get("/health", headers=headers)
            assert r.status == 503 and len((await r.json())["missing_assets"]) == 6
            assert (await c.post("/jobs", json={"prompt": "hi"}, headers=headers)).status == 503
    asyncio.run(body())


@pytest.mark.parametrize("audio", [True, False])
def test_long_profile_packs_exactly_ten_seconds_without_gpu(mod, tmp_path, audio):
    if not Path("/usr/bin/ffmpeg").is_file() or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and ffprobe are required")
    source, result = tmp_path / "native.mp4", tmp_path / "deliver.mp4"
    subprocess.run(["/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=288x512:rate=24",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "10.042",
                    "-c:v", "libx264", "-preset", "ultrafast", "-threads", "2", "-c:a", "aac", str(source)],
                   check=True, timeout=15)
    asyncio.run(mod.Engine._trim(source, result, mod.PROFILES["vertical-10s"], audio))
    info = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-count_frames", "-of", "json", "-show_entries",
                                              "stream=codec_type,nb_read_frames,duration:format=duration", str(result)], timeout=10))
    video = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert video["nb_read_frames"] == "240" and video["duration"] == info["format"]["duration"] == "10.000000"
    assert any(s["codec_type"] == "audio" for s in info["streams"]) is audio


def test_extended_image_queue_retry_and_private_stats(mod, monkeypatch, tmp_path):
    import base64
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new('RGB', (100, 100), 'red').save(buf, format='JPEG')
    still = base64.b64encode(buf.getvalue()).decode()
    with pytest.raises(ValueError):
        mod.request_data({'prompt':'x','image_jpeg':still})
    with pytest.raises(ValueError):
        mod.request_data({'prompt':'x','image_jpeg':'TWFsZm9ybWVk'}, extended=True)
    graph = mod.build('sea', 10, False, 'wide-10s', image=True)
    assert graph['6']['class_type'] == 'LTXVImgToVideo' and graph['21']['inputs']['image'] == 'reference.jpg'
    assert graph['9']['inputs']['video_latent'] == ['6', 2] and graph['11']['inputs']['negative'] == ['6', 1]
    assert graph['6']['inputs']['width'] == 512 and graph['6']['inputs']['height'] == 288
    assert mod.ALL_PROFILES['square-preview']['width'] == mod.ALL_PROFILES['square-preview']['height'] == 384
    monkeypatch.setattr(mod, 'check_models', lambda _: [])

    async def body():
        class CapturingEngine:
            async def render(self, work, params, progress):
                rendered.append(params)
                progress('denoising', 45)
                if len(rendered) == 1:
                    raise RuntimeError('fixture failure')
                work.mkdir()
                (work/'result.mp4').write_bytes(b'synthetic fake MP4')

        rendered = []
        drm = tmp_path/'drm'; h = drm/'hwmon'/'hwmon0'; h.mkdir(parents=True)
        (h/'power1_average').write_text('22000000'); (h/'temp1_input').write_text('46000')
        (drm/'mem_info_vram_total').write_text(str(32 * 2**30))
        headers = {'Authorization':'Bearer '+TOKEN}
        a, b = 'a'*32, 'b'*32
        async with TestClient(TestServer(mod.make_app(tmp_path/'st', tmp_path, TOKEN, CapturingEngine(), extended=True, drm_device=drm))) as c:
            assert (await c.get('/jobs')).status == 401
            assert (await c.get('/telemetry')).status == 401
            caps = await (await c.get('/capabilities', headers=headers)).json()
            assert 'image-to-video' in caps['modes']
            response = await c.post('/jobs', json={'prompt':'x', 'image_jpeg':still, 'profile':'wide-10s'}, headers=headers|{'Idempotency-Key':a})
            assert response.status == 202 and (await response.json())['mode'] == 'image-to-video'
            for _ in range(30):
                queue = await (await c.get('/jobs', headers=headers)).json()
                if queue['jobs'][0]['status'] == 'failed': break
                await asyncio.sleep(.01)
            assert queue['jobs'][0]['status'] == 'failed' and 'image_jpeg' not in queue['jobs'][0]
            for _ in range(2):
                response = await c.post(f'/jobs/{a}/retry', headers=headers|{'Idempotency-Key':b})
                assert response.status == 202 and (await response.json())['id'] == b
            for _ in range(30):
                queue = await (await c.get('/jobs', headers=headers)).json()
                if queue['jobs'][0]['status'] == 'succeeded': break
                await asyncio.sleep(.01)
            assert queue['jobs'][0]['status'] == 'succeeded' and len(queue['jobs']) == 2 and len(rendered) == 2
            assert rendered[0] == rendered[1] and rendered[0]['image_jpeg'] == still
            stats = await (await c.get('/telemetry', headers=headers)).json()
            assert stats['watts'] == 22 and stats['temperature_c'] == 46 and stats['memory_total_bytes'] == 32*2**30
            assert stats['memory_used_bytes'] is None and stats['recent_render_fps'] > 0
    asyncio.run(body())
