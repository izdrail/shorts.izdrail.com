"""CPU-only native-LTX contract tests. These do not imply model or GPU compatibility."""
from __future__ import annotations

import hashlib
import importlib
import json
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1] / 'inference/ltx23/lab'


@pytest.fixture(autouse=True)
def search_worker(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT))


def test_latent_grid_and_exact_delivery_geometry():
    from native_profiles import CANDIDATES, Candidate, frame_counts
    assert [frame_counts(i) for i in range(5, 11)] == [(120,121),(144,145),(168,169),(192,193),(216,217),(240,241)]
    assert (CANDIDATES['quality'].engine_width, CANDIDATES['quality'].width, CANDIDATES['quality'].height) == (736,720,1280)
    with pytest.raises(ValueError): Candidate('bad',720,1280,720,8,True)
    with pytest.raises(ValueError): frame_counts(True)
    assert CANDIDATES['native-576'].engine_width == 576
    assert CANDIDATES['native-576'].height == 1024


def test_native_t2v_and_i2v_graph_uses_only_built_in_nodes_and_assets():
    from native_profiles import build_native_graph
    p = build_native_graph('shore', 13, 'quality', 5, True)
    assert p['1']['class_type'] == 'CheckpointLoaderSimple'
    assert p['2']['class_type'] == 'LTXAVTextEncoderLoader'
    assert p['1']['inputs']['ckpt_name'].endswith('.safetensors')
    assert p['6']['inputs'] == {'width':736,'height':1280,'length':121,'batch_size':1}
    assert p['8']['inputs']['frames_number'] == 121
    assert len(p['13']['inputs']['sigmas'].split(',')) == 9
    s = 'ltx-still-' + '1'*32 + '.png'
    i = build_native_graph('shore', 13, 'fast', 10, False, still=s, compile_transformer=True)
    assert i['6']['class_type'] == 'LTXVImgToVideo' and i['21']['inputs']['image'] == s
    assert i['9']['inputs']['video_latent'] == ['6', 2]
    assert i['11']['inputs']['positive'] == ['6', 0] and i['11']['inputs']['model'] == ['22', 0]
    assert i['22']['inputs']['backend'] == 'inductor'
    assert '18' not in i and 'audio' not in i['19']['inputs']
    assert len(i['13']['inputs']['sigmas'].split(',')) == 5
    assert not any('GGUF' in x['class_type'] or 'API' in x['class_type'] for x in i.values())
    for still in ('../input.png', '/tmp/file.png', 'https://example.invalid/a.png', 'ltx-still-xyz.png'):
        with pytest.raises(ValueError): build_native_graph('shore', 13, 'fast', 5, True, still=still)


def test_pack_exact_720_portrait_and_duration(tmp_path):
    if not Path('/usr/bin/ffmpeg').is_file() or not shutil.which('ffprobe'):
        pytest.skip('FFmpeg needed')
    from native_pack import pack_native
    src, target = tmp_path/'engine.mp4', tmp_path/'delivery.mp4'
    subprocess.run(['/usr/bin/ffmpeg','-nostdin','-v','error','-f','lavfi','-i','color=red:size=736x1280:rate=24',
                    '-frames:v','121','-c:v','libx264','-threads','2','-preset','ultrafast',str(src)],check=True,timeout=20)
    pack_native(src,target,'quality',5,False)
    info = json.loads(subprocess.check_output(['ffprobe','-v','error','-count_frames','-show_entries',
           'stream=width,height,nb_read_frames,avg_frame_rate:format=duration','-of','json',str(target)],timeout=12))
    assert info['streams'] == [{'width':720,'height':1280,'avg_frame_rate':'24/1','nb_read_frames':'120'}]
    assert info['format']['duration'] == '5.000000'


def test_compile_autogate_requires_matched_verified_warm_trials():
    pytest.importorskip('aiohttp')
    from native_benchmark import case_matrix, choose_compile
    assert {t.steps for t in case_matrix().values()} == {4,6,8}
    eager = [dict(ok=True, temperature='warm', seconds=10, seed=i, artifact_verified=True, net='none',
                  candidate='quality', seconds_requested=5, steps=8, audio=True, still=None, compiled=False) for i in range(3)]
    def compiled(seconds): return [x | {'seconds':seconds, 'compiled':True} for x in eager]
    assert choose_compile(eager, compiled(8))
    assert not choose_compile(eager, compiled(9.6))
    bad = compiled(8); bad[0]['seed'] = 900
    assert not choose_compile(eager, bad)
    bad = compiled(8); bad[0]['artifact_verified'] = False
    assert not choose_compile(eager, bad)
    assert not choose_compile(eager[:1], compiled(8)[:1])
    bad = compiled(8); del bad[0]['seconds_requested']
    assert not choose_compile(eager, bad)
    bad = compiled(8); bad[0]['compiled'] = False
    assert not choose_compile(eager, bad)
    assert not choose_compile(eager, compiled(float('nan')))


def test_verified_assets_no_writes_or_network_and_disk_aggregate(tmp_path, monkeypatch):
    mod = importlib.import_module('native_install')
    manifests = json.loads(mod.MANIFEST.read_text())['assets']
    assert {r['folder'] for r in manifests if r['profile']=='native-bf16'} == {'checkpoints','text_encoders'}
    a=tmp_path/'a';a.write_bytes(b'fixture')
    row={'bytes':7,'expected_sha256':hashlib.sha256(b'fixture').hexdigest()}
    mod.verify(a,row)
    with pytest.raises(RuntimeError,match='SHA-256'): mod.verify(a,row | {'expected_sha256':'0'*64})
    monkeypatch.setattr(shutil,'disk_usage',lambda _:shutil._ntuple_diskusage(999,0,mod.RESERVE+10))
    with pytest.raises(RuntimeError,match='less than 20 GiB'):
        mod.check_disk([(tmp_path/'b',row),(tmp_path/'c',row)])
    assert not (tmp_path/'b').exists() and not (tmp_path/'c').exists()


def test_metadata_audit_matches_split_gemma_without_reading_payload(tmp_path):
    import struct
    from gemma_metadata import audit

    def save(path, items):
        info = {}
        data = b''
        for key, kind, chunk in items:
            info[key] = {'dtype': kind, 'shape': [len(chunk) // (2 if kind == 'BF16' else 1)],
                         'data_offsets': [len(data), len(data) + len(chunk)]}
            data += chunk
        header = json.dumps(info).encode()
        path.write_bytes(struct.pack('<Q', len(header)) + header + data)

    snap = tmp_path / 'repo' / 'snapshots' / 'pinned'
    snap.mkdir(parents=True)
    a, b = 'model-00001-of-00002.safetensors', 'model-00002-of-00002.safetensors'
    key1, key2 = 'language_model.model.layers.0.weight', 'vision_tower.vision_model.foo'
    save(snap / a, [(key1, 'BF16', b'\1\0')]); save(snap / b, [(key2, 'BF16', b'\2\0')])
    index = snap / 'model.safetensors.index.json'
    index.write_text(json.dumps({'weight_map': {key1: a, key2: b}}))
    (snap / 'tokenizer.model').write_bytes(b'tokenizer-metadata')
    ref = tmp_path / 'reference.header'
    # Matching shapes and lengths, deliberately different payload to prove that
    # this audit does not claim model equivalence or equal tokenizer contents.
    save(ref, [(key1.removeprefix('language_model.'), 'BF16', b'\x09\0'),
               (key2.removeprefix('vision_tower.'), 'BF16', b'\x07\0'), ('spiece_model', 'U8', b'subword')])
    assert audit(snap, ref) == {'status': 'metadata-match-only', 'weights': 2, 'shards': 2,
                                'local_tokenizer_bytes': 18, 'reference_tokenizer_bytes': 7}
    index.write_text(json.dumps({'weight_map': {key1: '../outside.safetensors', key2: b}}))
    with pytest.raises(ValueError, match='invalid shard name'):
        audit(snap, ref)
    index.write_text(json.dumps({'weight_map': {key1: a, key2: b}}))
    (snap / b).unlink(); (snap / b).symlink_to(ref)
    with pytest.raises(ValueError, match='same model repository'):
        audit(snap, ref)


def test_schema_audit_rejects_wrong_links_scalars_and_unstaged_enum(monkeypatch):
    import asyncio
    pytest.importorskip('aiohttp')
    import native_benchmark
    schemas = {'Source': {'input': {'required': {'file': [['exact.safetensors']]}}, 'output': ['MODEL', 'VAE']},
               'Use': {'input': {'required': {'model': ['MODEL'], 'frames': ['INT']}}, 'output': ['LATENT']}}

    async def fake_fetch(_client, path):
        kind = path.rsplit('/', 1)[-1]
        return {kind: schemas[kind]}

    monkeypatch.setattr(native_benchmark, 'fetch', fake_fetch)
    graph = {'1': {'class_type': 'Source', 'inputs': {'file': 'exact.safetensors'}},
             '2': {'class_type': 'Use', 'inputs': {'model': ['1', 0], 'frames': 121}}}
    asyncio.run(native_benchmark.check_graph(None, graph))
    graph['2']['inputs']['model'] = ['1', 1]
    with pytest.raises(ValueError, match='incompatible linked socket'):
        asyncio.run(native_benchmark.check_graph(None, graph))
    graph['2']['inputs'].update(model=['1', 0], frames=True)
    with pytest.raises(ValueError, match='invalid literal'):
        asyncio.run(native_benchmark.check_graph(None, graph))
    graph['1']['inputs']['file'] = 'another.safetensors'
    with pytest.raises(ValueError, match='not staged or incompatible'):
        asyncio.run(native_benchmark.check_graph(None, graph))


def test_native_checkpoint_only_verify_does_not_download_or_write(tmp_path, monkeypatch):
    import sys
    import native_install
    checkpoint = tmp_path/'checkpoints'/'test.safetensors'
    checkpoint.parent.mkdir()
    checkpoint.write_bytes(b'bfloat16 fixture')
    manifest = tmp_path/'manifest.json'
    manifest.write_text(json.dumps({'assets': [
        {'profile': 'native-bf16', 'folder': 'checkpoints', 'path': checkpoint.name,
         'bytes': checkpoint.stat().st_size, 'expected_sha256': hashlib.sha256(checkpoint.read_bytes()).hexdigest()},
        {'profile': 'native-bf16', 'folder': 'text_encoders', 'path': 'must-not-be-read.safetensors', 'bytes': 5},
    ]}))
    monkeypatch.setattr(native_install, 'MANIFEST', manifest)
    monkeypatch.setattr(sys, 'argv', ['native_install', str(tmp_path), '--checkpoint-only', '--verify-only'])
    def unexpected(*_args, **_kwargs):
        pytest.fail('verification attempted to stage or create a directory')
    monkeypatch.setattr(native_install, 'stage', unexpected)
    monkeypatch.setattr(native_install, 'check_disk', unexpected)
    before = checkpoint.stat().st_mtime_ns
    native_install.main()
    assert checkpoint.stat().st_mtime_ns == before
    assert not (tmp_path/'text_encoders').exists()
