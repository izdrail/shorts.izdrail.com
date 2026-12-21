from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient

from app.context import build_app
from app.jobs.manager import JobCancelled
from app.main import create_app
from app.schemas.models import GenerationRequest, LayoutType, Scene, ScenePlan, Script, WordTiming
from app.services import render_exports
from tests.conftest import login


def finalize_files(directory: Path, video: bytes) -> None:
    (directory / 'final.mp4').write_bytes(video)
    for name in render_exports.SIDECARS:
        (directory / name).write_text('Fixture ' + name)


def test_two_renders_keep_separate_downloads_and_fail_closed(settings):
    app = build_app(settings)
    pipe = app.pipeline
    pid = pipe.create(GenerationRequest(topic='Gardens'))
    other = pipe.create(GenerationRequest(topic='Library'))
    project = pipe.pdir(pid)
    finalize_files(project, b'first-render')
    first = render_exports.publish(project, 'First cue', lambda: None)
    finalize_files(project, b'second-render')
    second = render_exports.publish(project, 'Second cue', lambda: None)
    assert first != second
    assert render_exports.recent(project) == [second, first]
    path = f'/projects/{pid}/renders/{first}'
    with TestClient(create_app(app)) as c:
        assert c.get(path + '/final.mp4').status_code == 401
        assert c.get(path + '/export.zip').status_code == 401
        login(c)
        mp4, archive = c.get(path + '/final.mp4'), c.get(path + '/export.zip')
        assert mp4.content == b'first-render'
        assert mp4.headers['content-type'] == 'video/mp4'
        assert archive.headers['content-type'] == 'application/zip'
        assert mp4.headers['cache-control'] == 'private, no-store'
        assert mp4.headers['content-disposition'] == f'attachment; filename="short-{first}.mp4"'
        with ZipFile(BytesIO(archive.content)) as bundle:
            assert bundle.read('final.mp4') == mp4.content
            assert bundle.read('captions.srt') == b'First cue'
        assert c.get(f'/projects/{pid}/renders/{second}/final.mp4').content == b'second-render'
        assert c.get(f'/files/{pid}/final.mp4').content == b'second-render'
        assert c.get(f'/projects/{pid}/export.zip').status_code == 200
        head = c.head(path + '/final.mp4')
        assert head.status_code == 200 and head.content == b'' and head.headers['content-length'] == '12'
        partial = c.get(path + '/final.mp4', headers={'Range': 'bytes=1-4'})
        assert partial.status_code == 206 and partial.content == b'irst'
        assert partial.headers['content-range'] == 'bytes 1-4/12'
        for value in ('bytes=90-100', 'bytes=1-2,4-5'):
            response = c.get(path + '/final.mp4', headers={'Range': value})
            assert response.status_code == 416 and response.headers['content-range'] == 'bytes */12'
        for unavailable in (f'/projects/{other}/renders/{first}/final.mp4', path + '/metadata.json',
                            f'/projects/{pid}/renders/{"0"*32}/final.mp4', f'/projects/{pid}/renders/latest/final.mp4',
                            f'/files/{pid}/.render-exports/{first}/final.mp4'):
            assert c.get(unavailable).status_code == 404
        assert path + '/export.zip' in c.get(f'/projects/{pid}').text
        (project / render_exports.DIRECTORY / first / 'export.zip').unlink()
        assert c.get(path + '/final.mp4').status_code == 404
    app.jobs.pool.shutdown()


def test_interrupted_or_oversize_export_keeps_prior_version(tmp_path, monkeypatch):
    finalize_files(tmp_path, b'prior completed export')
    first = render_exports.publish(tmp_path, '', lambda: None)
    finalize_files(tmp_path, b'next')

    checks = []
    def cancel():
        checks.append(1)
        assert render_exports.recent(tmp_path) == [first]
        if len(checks) == 2:
            raise JobCancelled()

    with pytest.raises(JobCancelled):
        render_exports.publish(tmp_path, '', cancel)
    assert not list((tmp_path / render_exports.DIRECTORY).glob('.pending-*'))
    monkeypatch.setattr(render_exports, 'VERSION_BYTES', 1)
    with pytest.raises(OSError, match='storage limit'):
        render_exports.publish(tmp_path, '', lambda: None)
    assert render_exports.recent(tmp_path) == [first]


def test_pipeline_finalization_publishes_and_uses_current_plan_subtitles(settings, monkeypatch):
    from app.services.hyperframes import runner
    from app.services.qa import checks

    app = build_app(settings)
    pipe = app.pipeline
    pid = pipe.create(GenerationRequest(topic='A test render', music=False))
    directory = pipe.pdir(pid)
    pipe.save_script(pid, Script(title='A test render', hook='Current caption.', sections=[]))
    pipe.save_plan(pid, ScenePlan(duration=3, scenes=[Scene(id='s01', index=0, start=0, end=3,
        layout=LayoutType.title, narration='Current caption.', words=[WordTiming(word='Current', start=.1, end=.6),
        WordTiming(word='caption.', start=.7, end=1.1)])]))
    (directory / 'captions.srt').write_text('Stale root captions')
    monkeypatch.setattr(pipe, '_build_draft', lambda *args: directory)
    monkeypatch.setattr(pipe.runner, 'check', lambda path: SimpleNamespace(ok=True, errors=[], warnings=[], summary='OK'))
    monkeypatch.setattr(pipe.runner, 'snapshot', lambda *args: [])
    monkeypatch.setattr(pipe.runner, 'render', lambda hf, target, **kw: target.write_bytes(b'verified-fixture-mp4'))
    monkeypatch.setattr(runner, 'normalize_loudness', lambda *a, **k: None)
    monkeypatch.setattr(checks, 'verify_mp4', lambda *a: {'ok': True, 'info': {
        'width': 1080, 'height': 1920, 'fps': '30/1', 'duration': 3.0, 'video_codec': 'h264', 'audio_codec': 'aac', 'lufs': -18.7}})
    monkeypatch.setattr(checks, 'frame_to_jpg', lambda mp4, at, target, width: target.write_bytes(b'jpeg fixture'))
    pipe.render(pid)
    version, = render_exports.recent(directory)
    with ZipFile(render_exports.artifact(directory, version, 'export.zip')) as bundle:
        assert bundle.read('final.mp4') == b'verified-fixture-mp4'
        assert b'Current caption.' in bundle.read('captions.srt')
        assert 'report.md' in bundle.namelist()
    monkeypatch.setattr(render_exports, 'VERSION_BYTES', 1)
    pipe.render(pid)
    assert render_exports.recent(directory) == [version]
    assert app.db.get_project(pid)['status'] == 'done'
    with TestClient(create_app(app)) as c:
        login(c)
        page = c.get(f'/projects/{pid}').text
        assert 'storage limit would be exceeded' in page
        assert 'Earlier saved links are unchanged' in page
        assert 'Use the regular downloads above' in page
        assert c.get(f'/files/{pid}/final.mp4').content == b'verified-fixture-mp4'
        monkeypatch.setattr(render_exports, 'VERSION_BYTES', 256 * 1024 * 1024)
        pipe.render(pid)
        assert 'storage limit would be exceeded' not in c.get(f'/projects/{pid}').text
    app.jobs.pool.shutdown()


def test_waiting_for_existing_render_lock_honors_cancellation(settings, monkeypatch):
    locking = pytest.importorskip('fcntl')
    app = build_app(settings)
    pipe = app.pipeline
    pid = pipe.create(GenerationRequest(topic='Locked fixture'))
    calls = []

    def check_cancel():
        calls.append('check')
        if len(calls) == 2:
            raise JobCancelled()

    def unexpected_render(*args, **kwargs):
        pytest.fail('A cancelled render must not start')

    monkeypatch.setattr(pipe, '_render', unexpected_render)
    with (pipe.pdir(pid) / '.render.lock').open('ab') as lock:
        locking.flock(lock, locking.LOCK_EX)
        with pytest.raises(JobCancelled):
            pipe.render(pid, SimpleNamespace(check_cancel=check_cancel))
    assert calls == ['check', 'check']
    app.jobs.pool.shutdown()


def test_project_and_studio_limits_refuse_new_archive_without_pruning(tmp_path, monkeypatch):
    first, second = tmp_path / 'first', tmp_path / 'second'
    first.mkdir()
    second.mkdir()
    finalize_files(first, b'original render')
    finalize_files(second, b'different project output')
    original = render_exports.publish(first, '', lambda: None)
    used = render_exports._charged_bytes(first / render_exports.DIRECTORY)
    monkeypatch.setattr(render_exports, 'PROJECT_BYTES', used + render_exports.ALLOCATION_MARGIN)
    with pytest.raises(render_exports.ExportLimit, match='project or studio'):
        render_exports.publish(first, '', lambda: None)
    monkeypatch.setattr(render_exports, 'STORE_BYTES', used + render_exports.ALLOCATION_MARGIN)
    with pytest.raises(render_exports.ExportLimit, match='project or studio'):
        render_exports.publish(second, '', lambda: None)
    assert render_exports.artifact(first, original, 'final.mp4').read_bytes() == b'original render'
    assert render_exports.recent(second) == []
    assert not (second / render_exports.DIRECTORY).exists()


def test_five_visible_versions_use_commit_order_when_mtimes_tie(tmp_path, monkeypatch):
    import os

    # With these UUIDs, the old timestamp+UUID order would hide the true newest.
    ids = iter(format(number, '032x') for number in (60, 50, 40, 30, 20, 1))
    monkeypatch.setattr(render_exports, 'uuid4', lambda: SimpleNamespace(hex=next(ids)))
    versions = []
    for index in range(6):
        finalize_files(tmp_path, f'render {index}'.encode())
        version = render_exports.publish(tmp_path, '', lambda: None)
        versions.append(version)
        os.utime(tmp_path / render_exports.DIRECTORY / version, (1000, 1000))
    assert render_exports.recent(tmp_path) == versions[:0:-1]
    assert render_exports.artifact(tmp_path, versions[0], 'final.mp4').read_bytes() == b'render 0'


def test_versioned_routes_do_not_expose_managed_projects(settings):
    app = build_app(settings)
    root = settings.projects_dir / 'managed-fixture'
    root.mkdir()
    pid = app.db.create_project('Managed fixture', {}, str(root), owner='managed-fixture-owner')
    finalize_files(root, b'managed-fixture')
    version = render_exports.publish(root, 'Managed fixture subtitle', lambda: None)
    with TestClient(create_app(app)) as client:
        login(client)
        url = f'/projects/{pid}/renders/{version}/final.mp4'
        assert client.get(url).status_code == 404
        assert client.head(url).status_code == 404
    app.jobs.pool.shutdown()
