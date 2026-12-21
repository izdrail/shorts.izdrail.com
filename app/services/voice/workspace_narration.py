"""Edit one saved Studio scene and assemble a new voice track without touching its visuals."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import time

from app.jobs.manager import JobCancelled, JobContext
from app.schemas.models import Beat, LayoutType, ScenePlan
from app.services.captions.align import align_to_text, proportional, to_srt
from app.services.pipeline import GAP_S, LEAD_IN_S, Pipeline
from app.services.planning.planner import retime
from app.services.voice.tts import audio_duration
from app.services.voice.scene_voice import record_take, require_voice, saved_take, speech_args, voice_id

NARRATION_JOB = "workspace_narration"
MAX_SCENE_NARRATION = 1000
KEEP_VOICE = object()


def narration_revision(scene, req) -> str:
    voice = (req.tts_engine, req.voice, req.language, req.voice_speed)
    parts = (scene.id, scene.narration, voice)
    if scene.narration_voice:
        parts += (scene.narration_voice.model_dump(),)
    payload = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def _shift(words, source_start, target_start):
    delta = target_start - source_start
    return [word.model_copy(update={"start": round(max(0.0, word.start + delta), 3),
                                    "end": round(max(0.0, word.end + delta), 3)}) for word in words]


def _script_for_scenes(script, plan):
    """The storyboard may split/merge script beats. Keep the exact saved scene sequence as its narration."""
    shots = list(plan.scenes)
    hook = shots.pop(0).narration if shots and shots[0].layout == LayoutType.title else ""
    cta = shots.pop().narration if shots and shots[-1].layout == LayoutType.outro else ""
    hints = {beat.text: beat.visual for beat in script.sections}
    sections = [Beat(text=s.narration, visual=hints.get(s.narration, s.visual_description)) for s in shots]
    return script.model_copy(update={"hook": hook, "sections": sections, "cta": cta})


def _publish(pl, pid, snapshot, req, script, plan, folder, tmp, scene_id, job_id, changes_text):
    # Every new file has already been written by the time we get here. Replace each file
    # atomically and restore the before-images if a write or SQLite commit fails.
    targets = {folder / "tmp" / "voice.wav": tmp / "voice.wav", folder / "captions.srt": tmp / "captions.srt",
               folder / "scene_plan.json": tmp / "scene_plan.json"}
    if changes_text:
        targets[folder / "script.json"] = tmp / "script.json"
    replacements = {}
    try:
        with pl.db.conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            record = conn.execute("SELECT status,cancel FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not record or record["cancel"] or record["status"] != "running":
                raise JobCancelled()
            if conn.execute("SELECT 1 FROM jobs WHERE project_id=? AND id!=? AND status='running' LIMIT 1", (pid, job_id)).fetchone():
                raise ValueError("Another project job started during this edit. The previous audio was kept.")
            row = conn.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
            if not row or any(row[k] != snapshot[k] for k in ("owner", "plan", "script", "request")):
                raise ValueError("The project changed while recording. Reload the scene and try again.")
            for i, (target, new) in enumerate(targets.items()):
                backup = tmp / f"before-{i}"
                if target.is_file():
                    shutil.copy2(target, backup)
                new.replace(target)
                replacements[target] = backup
            now = time.time()
            conn.execute("UPDATE projects SET request=?,script=?,plan=?,status='ready',updated_at=? WHERE id=?",
                         (req.model_dump_json() if changes_text else snapshot["request"],
                          script.model_dump_json() if changes_text else snapshot["script"], plan.model_dump_json(), now, pid))
            conn.execute("INSERT INTO history(project_id,event,detail,ts) VALUES(?,?,?,?)",
                         (pid, "narration_edited", scene_id, now))
    except BaseException:
        for target, backup in reversed(list(replacements.items())):
            if backup.is_file():
                backup.replace(target)
            else:
                target.unlink(missing_ok=True)
        raise


def update_narration(pl: Pipeline, pid: str, sid: str, text: str, expected: str, job: JobContext, *, selection=KEEP_VOICE) -> None:
    snapshot = pl.db.get_project(pid)
    if not snapshot or snapshot.get("owner"):
        raise ValueError("This project is not editable in Shorts Studio.")
    original, script, req = pl.load_plan(pid), pl.load_script(pid), pl.request(pid)
    if not original or not script:
        raise ValueError("Prepare the storyboard before editing scene narration.")
    slot = next((i for i, s in enumerate(original.scenes) if s.id == sid), None)
    if slot is None or expected != narration_revision(original.scenes[slot], req):
        raise ValueError("This scene's narration changed. Reload and review it before trying again.")
    text = text.strip()
    if not text or len(text) > MAX_SCENE_NARRATION:
        raise ValueError(f"Narration must be 1 to {MAX_SCENE_NARRATION} characters.")
    current = original.scenes[slot]
    if selection is KEEP_VOICE:
        selection = voice_id(current)
    changes_text = text != current.narration
    if not changes_text and selection == voice_id(current):
        return

    tts = pl.narration_service(pid)
    if selection:
        require_voice(tts, *selection, req.language)
    hook = original.opening_hook
    edited = slot + bool(hook)
    clips = ([tts.cached(hook.text, **speech_args(req))] if hook else []) + [
        saved_take(tts, scene, req) or tts.cached(scene.narration, **speech_args(req, voice_id(scene)))
        for scene in original.scenes
    ]
    if any(clip is None for i, clip in enumerate(clips) if i != edited):
        raise ValueError("Some unchanged narration clips are missing from the cache. The saved project is unchanged.")
    # Keep the previous timing anchors when we have the prior clips. A missing old copy of
    # the edited line doesn't stop a job; in that case use the saved composite's length.
    folder = pl.pdir(pid)
    work = folder / "tmp"
    work.mkdir(parents=True, exist_ok=True)
    lengths = [audio_duration(path) if path else 0.0 for path in clips]
    prior_track = work / "voice.wav"
    have_anchors = bool(clips[edited])
    if not have_anchors and prior_track.is_file() and Path(original.voice_path).resolve() == prior_track.resolve():
        inferred = audio_duration(prior_track) - LEAD_IN_S - max(0, len(clips) - 1) * GAP_S - sum(lengths)
        if inferred > 0:
            lengths[edited], have_anchors = inferred, True
    old_starts = [LEAD_IN_S]
    for length in lengths[:-1]:
        old_starts.append(old_starts[-1] + length + GAP_S)

    job.progress("voice", 0.25, f"Synthesizing only {sid}")
    job.check_cancel()
    clips[edited] = tts.speak(text, **speech_args(req, selection))
    plan = original.model_copy(deep=True)
    plan.scenes[slot].narration = text
    record_take(plan.scenes[slot], req, selection, clips[edited])
    with TemporaryDirectory(prefix="narration-edit-", dir=work) as staging:
        tmp = Path(staging)
        spans = tts.assemble(clips, GAP_S, tmp / "voice.wav", lead_s=LEAD_IN_S)
        job.progress("captions", 0.7, "Retiming captions from saved narration clips")
        hook_words = []
        if hook:
            a, b = spans[0]
            old = [w for w in original.scenes[0].words if w.start < old_starts[1] - 0.02]
            hook_words = _shift(old, old_starts[0], a) if have_anchors and old else proportional(hook.text, a, b)
        for i, scene in enumerate(plan.scenes):
            index = i + bool(hook)
            a, b = spans[index]
            old = original.scenes[i].words
            if i == 0 and hook:
                old = [w for w in old if w.start >= old_starts[index] - 0.02]
            if i == slot:
                scene.words = align_to_text(scene.narration, pl.transcriber.transcribe(clips[index]), a, b)
            elif have_anchors and old:
                scene.words = _shift(old, old_starts[index], a)
            else:
                scene.words = proportional(scene.narration, a, b)
        plan.scenes[0].words[:0] = hook_words
        plan = retime(plan, spans[bool(hook):])
        plan.voice_path = str(prior_track)
        revised_script = script
        if changes_text:
            revised_script = _script_for_scenes(script, plan)
            req = req.model_copy(update={"script_text": "\n".join(revised_script.narration)})
            (tmp / "script.json").write_text(revised_script.model_dump_json(indent=2), encoding="utf-8")
        (tmp / "captions.srt").write_text(to_srt([word for scene in plan.scenes for word in scene.words]), encoding="utf-8")
        (tmp / "scene_plan.json").write_text(ScenePlan.model_validate(plan.model_dump()).model_dump_json(indent=2), encoding="utf-8")
        job.check_cancel()
        _publish(pl, pid, snapshot, req, revised_script, plan, folder, tmp, sid, job.job_id, changes_text)
