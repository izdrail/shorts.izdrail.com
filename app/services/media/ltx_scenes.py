"""Project-scoped adapter for LTX visuals using the existing private worker and asset store."""
from __future__ import annotations

import hashlib
import json
import secrets
import tempfile
import time
from pathlib import Path
from typing import Callable

from app.jobs.manager import JobCancelled
from app.schemas.models import LayoutType, Scene, ScenePlan
from app.services.jsonio import read_json_tolerant, write_text_atomic
from app.services.media.ltx_client import JOB_ID, LocalVideoClient, VideoBackendError


MEDIA_LAYOUTS = {LayoutType.photo_headline, LayoutType.stat}
ACTIVE = {'queued', 'running'}
TERMINAL = {'failed', 'cancelled'}
STAGES = {'queued', 'starting', 'conditioning', 'denoising', 'decoding', 'cancelling'}
# The worker accepts four outstanding jobs, each with a 13-minute execution limit.
WAIT_SECONDS = 55 * 60
QUEUE_WAIT_SECONDS = 14 * 60


def needs_video(scene: Scene) -> bool:
    return scene.layout in MEDIA_LAYOUTS and not (scene.media and scene.media.path and Path(scene.media.path).is_file())


def scene_prompt(scene: Scene) -> str:
    # Start with explicit beat visual direction. Narration is a last-resort subject, never modified.
    visual = next((' '.join(s.split()) for s in (scene.visual_description, scene.ai_prompt, scene.search_query,
                                                 scene.headline, scene.narration) if s and s.strip()), '')
    visual = visual.removeprefix('photo that shows: ').removesuffix(', single image').replace('\0', '')
    return ('Vertical single-shot silent B-roll. No letters, captions, logos or narration. '
            'Coherent movement with a slow camera glide. Show: ' + visual)[:2000]


class LtxSceneGenerator:
    def __init__(self, client: LocalVideoClient, *, now=time.monotonic, sleep=time.sleep):
        self.client, self.now, self.sleep = client, now, sleep

    def populate(self, project_dir: Path, plan: ScenePlan, library, to_choice: Callable, checkpoint: Callable, ctx) -> ScenePlan:
        media = [sc for sc in plan.scenes if sc.layout in MEDIA_LAYOUTS]
        targets = [(i, sc) for i, sc in enumerate(media, 1) if needs_video(sc)]
        if not targets:
            return plan
        temporary = project_dir / 'tmp'
        temporary.mkdir(exist_ok=True)
        path = project_dir / 'ltx-scene-jobs.state'
        records = read_json_tolerant(path) if path.exists() else {}
        for index, scene in targets:
            profile = 'vertical-preview' if scene.duration <= 49 / 24 else 'vertical-10s'
            payload = {'prompt': scene_prompt(scene), 'profile': profile, 'audio': False}
            signature = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
            prior = records.get(scene.id, {})
            job = prior.get('id')
            current = isinstance(job, str) and JOB_ID(job) and not prior.get('terminal_failure')
            if current and prior.get('request') != signature:
                # A changed beat must not leave an old, still-running request behind.
                self._cancel(job)
            resume = current and prior.get('request') == signature
            if not resume:
                job = secrets.token_hex(16)
                records[scene.id] = {'id': job, 'request': signature}
                write_text_atomic(path, json.dumps(records))
            last_stage = None
            try:
                if ctx:
                    ctx.check_cancel()
                    ctx.progress('media', .55 + .25 * (index - 1) / len(media), f'video {index}/{len(media)} ({scene.id}): waiting for LTX')
                # Use the saved id on any retry, including after an ambiguous submit or a Studio restart.
                state = self._start(payload, job, resume, ctx)
                deadline = self.now() + WAIT_SECONDS
                while state.get('status') in ACTIVE and self.now() < deadline:
                    self._check_job(state, job)
                    stage = state.get('stage')
                    if not isinstance(stage, str) or stage not in STAGES:
                        stage = state['status']
                    if ctx:
                        ctx.check_cancel()
                        if stage != last_stage:
                            ctx.progress('media', .55 + .25 * (index - 1) / len(media),
                                         f'video {index}/{len(media)} ({scene.id}): {stage}')
                    last_stage = stage
                    self.sleep(2.5)
                    state = self.client.status(job)
                self._check_job(state, job)
                if ctx:
                    ctx.check_cancel()
                status = state.get('status')
                if status in ACTIVE:
                    raise ValueError('The scene is still queued or running. Retry to check this same job again.')
                if status in TERMINAL:
                    self._retire(path, records, scene.id)
                    raise ValueError(f'The local LTX job {status}.')
                if status != 'succeeded':
                    raise ValueError('Local renderer returned an unexpected scene job status')
                try:
                    with tempfile.TemporaryDirectory(dir=temporary) as d:
                        clip = Path(d) / 'scene.mp4'
                        self.client.fetch(job, clip)
                        if ctx:
                            ctx.check_cancel()
                        title = ('B-roll: ' + (scene.headline or scene.id))[:120]
                        asset = library.add_video(clip, job, title)
                except VideoBackendError as exc:
                    if exc.code in (404, 410):
                        self._retire(path, records, scene.id)
                    raise
                except ValueError:
                    self._retire(path, records, scene.id)
                    raise
                scene.media = to_choice(asset, 1.0)
                checkpoint(index, len(media))
            except JobCancelled:
                if self._cancel(job):
                    self._retire(path, records, scene.id)
                raise
            except (ValueError, VideoBackendError) as exc:
                if ctx:
                    ctx.log(f'LTX video for {scene.id} did not finish; saved scenes are kept.')
                raise ValueError(f'LTX video for {scene.id} did not finish; saved scenes are kept. {exc}') from exc
        return plan

    @staticmethod
    def _check_job(state, job: str) -> None:
        if state.get('id') != job:
            raise ValueError('Local renderer returned an unexpected scene job ID')

    @staticmethod
    def _retire(path, records, scene_id):
        records[scene_id]['terminal_failure'] = True
        write_text_atomic(path, json.dumps(records))

    def _start(self, payload, job, resume, ctx):
        if resume:
            try:
                return self.client.status(job)
            except VideoBackendError as exc:
                if exc.code != 404:
                    raise
        deadline = self.now() + QUEUE_WAIT_SECONDS
        while True:
            if ctx:
                ctx.check_cancel()
            try:
                return self.client.start(payload, job)
            except VideoBackendError as exc:
                if exc.code != 429 or self.now() >= deadline:
                    raise
            self.sleep(5)

    def _cancel(self, job: str) -> bool:
        try:
            state = self.client.cancel(job)
            return state.get('id') == job and state.get('status') == 'cancelled'
        except VideoBackendError as exc:
            return exc.code == 404
