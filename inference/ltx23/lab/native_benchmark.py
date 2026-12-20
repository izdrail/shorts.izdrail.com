"""Offline B70 native-LTX lab driver. Never starts a GPU process or selects a production default.

Run inside a dedicated `--network none` candidate container created under a live
headroom gate. The only endpoint is the disposable Comfy child on its loopback.
One benchmark invocation owns that child; use a new child per case for cold runs.
"""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict, dataclass
import json
import math
from pathlib import Path
import statistics
import time
import uuid

from aiohttp import ClientSession, ClientTimeout, WSMsgType

from native_profiles import CANDIDATES, FPS, build_native_graph, frame_counts


DEFAULT_PROMPT = ('A vertical continuous shot of a yellow toy duck rocking on clear water while a few drops create ripples. '
                  'Soft natural light and a quiet splash. No letters, speech or cuts.')


@dataclass(frozen=True, slots=True)
class Trial:
    candidate: str
    seconds: int
    steps: int
    audio: bool
    compiled: bool
    still: str | None = None


def case_matrix() -> dict[str, Trial]:
    """One-variable comparisons against the reference 8-step eager/sound portrait case."""
    base = ('quality', 5, 8, True, False)
    return {'admission-288': Trial('native-288', 5, 8, True, False),
            'native-exact-576': Trial('native-576', 5, 8, True, False),
            'portrait-8': Trial(*base),
            'portrait-4': Trial('quality', 5, 4, True, False),
            'portrait-6': Trial('quality', 5, 6, True, False),
            'portrait-muted': Trial('quality', 5, 8, False, False),
            'portrait-10s': Trial('quality', 10, 8, True, False),
            'portrait-compile': Trial('quality', 5, 8, True, True)}


def seconds_to_fps(frame_count, elapsed):
    return frame_count / elapsed if elapsed > 0 else None


def choose_compile(eager, compiled, *, required_speedup=0.1) -> bool:
    """Fail closed if any samples are missing, failed, or compiled fails to improve warm median."""
    if not 0 < required_speedup < 1 or not (len(eager) >= 3 and len(eager) == len(compiled)):
        return False
    identity_keys = ('candidate', 'seconds_requested', 'steps', 'audio', 'still', 'seed', 'net')
    for e, c in zip(eager, compiled):
        for rec, enabled in ((e, False), (c, True)):
            elapsed = rec.get('seconds')
            if (rec.get('ok') is not True or rec.get('temperature') != 'warm' or rec.get('compiled') is not enabled
                    or rec.get('artifact_verified') is not True or rec.get('net') != 'none'
                    or type(elapsed) not in (int, float) or not math.isfinite(elapsed) or elapsed <= 0
                    or any(k not in rec for k in identity_keys)):
                return False
        if any(e[k] != c[k] for k in identity_keys):
            return False
    if not all(type(e['seed']) is int for e in eager) or len({e['seed'] for e in eager}) != len(eager):
        return False
    return statistics.median(x['seconds'] for x in compiled) <= (1 - required_speedup) * statistics.median(x['seconds'] for x in eager)


async def fetch(client, path):
    async with client.get(path, allow_redirects=False) as response:
        response.raise_for_status()
        return await response.json()


async def check_graph(client, graph):
    node_types = {entry['class_type'] for entry in graph.values()}
    schemas = {kind: (await fetch(client, '/object_info/' + kind)).get(kind) for kind in sorted(node_types)}
    for entry in graph.values():
        kind = entry['class_type']
        meta = schemas[kind]
        if not meta:
            raise ValueError(f'unavailable local node: {kind}')
        required, optional = meta['input'].get('required', {}), meta['input'].get('optional', {})
        settings = entry['inputs']
        if set(required) - set(settings) or set(settings) - (set(required) | set(optional)):
            raise ValueError(f'node schema mismatch: {kind}')
        for key, value in settings.items():
            field = (required | optional)[key]
            expected = field[0] if isinstance(field, list) and field else None
            if isinstance(value, list):
                if len(value) != 2 or value[0] not in graph or type(value[1]) is not int or value[1] < 0:
                    raise ValueError(f'invalid linked input: {kind}.{key}')
                source = schemas.get(graph[value[0]]['class_type']) or {}
                outputs = source.get('output', [])
                if value[1] >= len(outputs) or outputs[value[1]] != expected:
                    raise ValueError(f'incompatible linked socket: {kind}.{key}')
            elif isinstance(expected, list):
                if value not in expected:
                    raise ValueError(f'not staged or incompatible: {kind}.{key}')
            elif (expected == 'INT' and type(value) is not int or
                  expected == 'FLOAT' and type(value) not in (int, float) or
                  expected == 'STRING' and not isinstance(value, str) or
                  expected == 'BOOLEAN' and type(value) is not bool):
                raise ValueError(f'invalid literal: {kind}.{key}')


async def run_one(client, graph, timeout):
    ident = uuid.uuid4().hex
    timers, cached = {}, []
    active, prev = None, None
    async with client.ws_connect('/ws', params={'clientId': ident}, max_msg_size=2**20) as ws:
        start = time.perf_counter()
        async with client.post('/prompt', json={'prompt': graph, 'client_id': ident}, allow_redirects=False) as reply:
            reply.raise_for_status()
            prompt_id = (await reply.json())['prompt_id']
        while time.perf_counter() - start < timeout:
            try:
                packet = await ws.receive(timeout=2)
            except asyncio.TimeoutError:
                packet = None
            if packet is not None and packet.type == WSMsgType.TEXT:
                event = packet.json()
                data = event.get('data', {})
                if data.get('prompt_id') == prompt_id:
                    if event.get('type') == 'execution_cached':
                        cached.extend(str(n) for n in data.get('nodes', []))
                    elif event.get('type') == 'executing':
                        now = time.perf_counter()
                        if active is not None:
                            timers[active] = timers.get(active, 0.0) + now - prev
                        active, prev = data.get('node'), now
            history = (await fetch(client, '/history/' + prompt_id)).get(prompt_id)
            if history:
                duration = time.perf_counter() - start
                if active is not None and str(active) not in timers:
                    timers[str(active)] = duration + start - prev
                success = history.get('status', {}).get('status_str') == 'success'
                if not success:
                    errs = history.get('status', {}).get('messages', [])
                    error = next((str(m[1].get('exception_type')) for m in errs if m[0] == 'execution_error'), 'execution_error')
                    raise RuntimeError(f'local graph failed: {error}')
                files = [row for output in history.get('outputs', {}).values() for group in output.values()
                         if isinstance(group, list) for row in group if isinstance(row, dict) and
                         row.get('type') == 'output' and str(row.get('filename', '')).endswith('.mp4')]
                if len(files) != 1:
                    raise RuntimeError('expected exactly one output clip')
                return {'seconds': duration, 'node_wall_seconds': timers, 'cached_nodes': cached, 'file': files[0]}
    raise TimeoutError('benchmark timed out; stop the disposable worker before another trial')


def verify_output(out, file, trial):
    from native_pack import pack_native
    from native_verify import inspect_clip
    target = (out / file.get('subfolder', '') / file['filename']).resolve()
    if out not in target.parents or not target.is_file() or target.stat().st_size > 100 * 1024**2:
        raise ValueError('invalid isolated output path or size')
    p = CANDIDATES[trial.candidate]
    _, native = frame_counts(trial.seconds)
    proof = inspect_clip(target, native, (p.engine_width, p.height))
    if bool(proof['audio']) != trial.audio:
        raise ValueError('audio output does not match the benchmark variant')
    exact = target.with_name(f'{target.stem}-delivery.mp4')
    before_pack = time.perf_counter()
    pack_native(target, exact, trial.candidate, trial.seconds, trial.audio)
    elapsed = time.perf_counter() - before_pack
    frames, _ = frame_counts(trial.seconds)
    delivered = inspect_clip(exact, frames, (p.width, p.height))
    if abs(delivered['duration_seconds'] - trial.seconds) > .00001 or bool(delivered['audio']) != trial.audio:
        raise ValueError('delivery duration or audio differs from the selected profile')
    return {'native': proof, 'delivery': delivered, 'packaging_seconds': elapsed}


async def main(args):
    devs = {p.name for p in Path('/sys/class/net').iterdir()}
    if devs != {'lo'}:
        raise SystemExit('refusing benchmark: run the entire isolated container with --network none')
    trial = case_matrix()[args.case]
    if args.still:
        trial = Trial(trial.candidate, trial.seconds, trial.steps, trial.audio, trial.compiled, args.still)
    out = args.output.resolve(strict=True)
    async with ClientSession(base_url='http://127.0.0.1:8188', timeout=ClientTimeout(total=10), trust_env=False) as client:
        info = await fetch(client, '/system_stats')
        devices = info.get('devices', [])
        if args.schema_only:
            if any(d.get('type') in {'xpu', 'cuda', 'mps'} for d in devices):
                raise SystemExit('schema-only audit requires the CPU-only runtime')
        elif len(devices) != 1 or devices[0].get('type') != 'xpu' or 'B70' not in devices[0].get('name', ''):
            raise SystemExit('refusing benchmark: independently admitted B70 XPU not reported')
        first = build_native_graph(DEFAULT_PROMPT, args.seed, trial.candidate, trial.seconds, trial.audio,
                                   still=trial.still, compile_transformer=trial.compiled, steps_for_benchmark=trial.steps)
        await check_graph(client, first)
        if args.schema_only:
            print(json.dumps({'schema_only': True, 'device': 'cpu-no-inference', 'nodes': len(first), 'case': args.case}), flush=True)
            return []
        records = []
        for i in range(1 + args.warm_repeats):
            seed = args.seed + i
            graph = build_native_graph(DEFAULT_PROMPT, seed, trial.candidate, trial.seconds, trial.audio,
                                       still=trial.still, compile_transformer=trial.compiled, steps_for_benchmark=trial.steps)
            result = await run_one(client, graph, args.timeout)
            if '14' in result['cached_nodes']:
                raise RuntimeError('sampler result was cached; not a real timing sample')
            proof = verify_output(out, result['file'], trial)
            _, native = frame_counts(trial.seconds)
            facts = asdict(trial)
            facts['seconds_requested'] = facts.pop('seconds')
            facts.update(result, case=args.case, ok=True, temperature='cold' if i == 0 else 'warm', seed=seed,
                         net='none', native_fps=FPS, generated_frames_per_second=seconds_to_fps(native, result['seconds']),
                         artifact_verified=True, proof=proof)
            records.append(facts)
            print(json.dumps(facts), flush=True)
        return records


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--case', choices=case_matrix(), required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--schema-only', action='store_true', help='offline API schema audit, no graph submitted')
    p.add_argument('--seed', type=int, default=42)
    p.add_argument('--warm-repeats', type=int, choices=range(5), default=0)
    p.add_argument('--timeout', type=int, default=1200)
    p.add_argument('--still', help='lab-only filename already validated and staged inside the worker input mount')
    asyncio.run(main(p.parse_args()))
