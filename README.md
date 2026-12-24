# shorts-studio

Independent Python 3.11+ app that makes 9:16, 1080x1920, 30 fps news-card style shorts, rendered with HyperFrames.
It reuses provider and LLM logic from izdrail/videos.izdrail.com through adapters (see `docs/architecture-assessment.md`). No publishing, billing or accounts.

**Editor:** Open `/editor` to assemble a multi-track edit with media, transitions, keyframes, titles, audio mixing and exports. Chat and Classic keep their existing workflows. See the [Editor guide and API](docs/editor.md).

## Install
```
uv venv --python 3.11 .venv && uv pip install -r requirements.txt   # or pip install -e .
node >= 22 required; HyperFrames is pinned (HYPERFRAMES_CMD in .env.example)
.venv/bin/python -m app.cli doctor
```
## Use
- `python -m app.cli demo` (add `--offline` for placeholder art, no network)
- `python -m app.cli generate --topic "..." [--script-file f.txt] [--captions] [--no-auto-hook] [--no-render]`
- `python -m app.cli serve` then open http://127.0.0.1:8000 (create, script editor, storyboard, preview, library, settings)

### AI Video workbench

Open `/video-generation` when the private LTX worker is configured. See [AI Video workbench](docs/ai-video-workbench.md) for generation modes, Ralph Loop, telemetry, API examples and release checks.

### Sliding videos from a script

On **New Short** (or `/classic`), paste your script and pick **Scene visuals → Sliding videos (local LTX)**. Sliding images remain the default. The selection applies to the Short's media scenes; title and outro cards keep their usual layouts. The local worker generates one clip at a time from each beat, then Shorts trims or loops it to fit. Generated video is muted; the script, narration, music and captions still use the regular Shorts pipeline. Generation can take longer than images, especially with many scenes. Stop cancels the active scene job, and retry keeps finished scenes and reuses any accepted job still available. The feature does not silently substitute images when video fails.

The choice is available only when the [private LTX worker](docs/offline-ltx23-video.md) is configured. For a mounted Unix socket, set `VIDEO_GENERATION_URL=http://ltx.internal`, `VIDEO_GENERATION_SOCKET` to the absolute path inside the Studio container and `VIDEO_GENERATION_TOKEN` to the matching shared token. The existing private HTTP transport still works without a socket. The regular Studio login protects project creation and clip access.

The existing chat endpoint accepts `scene_visual_mode` (`images` or `ltx_video`). From an authenticated Studio session, with its session cookie stored in a protected local cookie jar:

```sh
curl --fail-with-body --cookie shorts.cookies --json \
  '{"text":"The tide rises. Waves wash over the pebbles. The shoreline changes.","mode":"script","scene_visual_mode":"ltx_video"}' \
  "$SHORTS_URL/api/chat"
```

It returns a `project_id`. Open `/chat/{project_id}` for progress. The existing `/projects` form also accepts `scene_visual_mode`.

### Create Studio

`/` opens the Create workspace; `/classic` still has the original form. Paste an idea or an exact script, or select **Blog to Short** or **URL to Video** for a readable public HTTPS page. **Storyboard to Video** stops after preparing narration and scene media: review the scene strip, edit a separate copy in Timeline Editor, or render the prepared scenes with the selected HyperFrames style. Timeline edits stay in that copy; export from the Editor to use them. **Upload Media** and **Generate images** use the Media Library.

The chat render remains vertical (9:16). Target duration and tone guide generated scripts; they don't rewrite pasted narration. The storyboard copy can be adjusted in Timeline Editor. The example in the empty Preview panel is a style sample, separate from project videos. Project links still require sign-in.

The optional `options` object on `POST /api/chat` is additive. For example, with an existing local signed-in session stored in `shorts.cookies`:

```sh
curl -b shorts.cookies -H 'Content-Type: application/json'   --data '{"text":"Ideas start with one small question. This is what happens when we follow it.","mode":"script","auto_hook":false,"options":{"finish":"storyboard","video_style":"auto","image_style":"cinematic","captions":true}}'   http://127.0.0.1:8000/api/chat
```

## Configuration (env, see .env.example)
`OLLAMA_API_URL`, `OLLAMA_MODEL`, `OPENAI_BASE_URL`/`OPENAI_API_KEY`, `PEXELS_API_KEY`, `PIXABAY_API_KEY`, `PIPER_VOICE`, `HYPERFRAMES_CMD`, `DATA_DIR`, `VIDEOS_REPO_PATH`, `TEMP_RETENTION_DAYS`. Keys come from the environment only.

## Output per project
`final.mp4, thumbnail.jpg, script.json, scene_plan.json, captions.srt, metadata.json, report.md` and an editable HyperFrames project in `hf/`.
Captions are off by default; enable with the toggle or `--captions`.

### Saved render downloads

New renders on POSIX filesystems with advisory locks can save a versioned MP4 and ZIP. Open a project's
**Saved render downloads** section to find its five newest versions. Both links in a row come from the
same finalized render. Older links continue to work even after a rerender, until the project is deleted.
The authenticated routes are `GET /projects/{project}/renders/{version}/final.mp4` and
`GET /projects/{project}/renders/{version}/export.zip`. They also support `HEAD` and single byte ranges.
A missing version returns 404 rather than switching to the latest render.

Old projects are not backfilled, and the existing preview and download links still work as before.
Saved versions use approximately twice the MP4 size plus sidecars. Downloads are limited to 256 MiB per
version, 512 MiB per project and 2 GiB across the studio's project directory. The app never prunes an older
version to make room. If a limit would be exceeded or the archive cannot be written, the project page
says the latest render wasn't saved as a version and points to the regular downloads. A stopped process
may leave hidden staging files, which count against the limits but aren't served. Service operators can
remove abandoned staging after confirming no archive writer is running. No database migration is required.


## Rules
An approved or supplied script is never rewritten. Downloaded media keeps source and licence (CC BY attribution is written to metadata and the report). Reference footage, music, logos and branding are not copied. Audio is normalised to -18.7 LUFS.

## Tests
`pytest -q`

## Voices, images, music, colours (phase 6)

- **Cloned voices** (`/voices`): upload 10-30 s of speech (consent box is mandatory and recorded). Stored as
  `voice_samples/<name>/sample.wav`, the same layout as videos.izdrail.com. Select engine `xtts` and the voice name when
  creating a project. Needs `pip install TTS torch` (Coqui XTTS v2, CPML terms) or `VIDEOS_REPO_PATH` for the bridge.
- **Image generation**: per-scene "Generate AI image" button, and automatic fallback (video/photo, then AI image, never a
  gradient) when `visual_source` is `auto` or `ai`. Backends: `IMAGE_API_URL` + `IMAGE_API_KEY` (the `/api/image` endpoint
  of videos.izdrail.com) or local diffusers (`IMAGE_MODEL`, default `stabilityai/sd-turbo`, Stability AI Community
  License: free under USD 1M annual revenue). Prompt, seed, model and licence are stored with each image and in the report.
- **Music** (`/music`): search the YouTube Audio Library index, add tracks, or upload your own. The index has no licence field,
  so tracks stay `unverified` (standard YouTube licence or CC BY 4.0) until you confirm in YouTube Studio. They are never
  auto-picked and always appear in the report and `metadata.json`.
- **Colours** (`/appearance`): studio UI colours and default video palette (presets royal, midnight, forest, mono, plus
  per-key hex). Per-project overrides are on the create form. Contrast under 4.5:1 is flagged in the report.
- Run the app with `uvicorn app.main:app` (lazy app) or `--factory app.main:create_app`.

## Deploying behind a login

The app is not public: every route needs a session except `/login`, `/health`, `/theme.css` and `/static/*`
(generated videos under `/files/...` included). Configuration is read from environment values only; `.env.example`
lists every variable. Required: `ADMIN_USER`, `ADMIN_PASSWORD_HASH` (create with `python -m app.cli hash-password`),
`SECRET_KEY` (32+ random characters). The app refuses to start without them. Set `COOKIE_SECURE=false` only for plain
http on a local machine. Changing the password hash or the secret key signs everyone out.

## Offline scene images (offline-images)
Scene images default to CPU with SDXS (about 5 s per image) or sd-turbo (about 23 s), offline, via the vendored
`offline-images` wheel (vendor/, from github.com/izdrail/offline-images 4d04d6b). CPU generation runs as a low-priority subprocess
(`IMAGE_OFFLINE_NICE`, `IMAGE_OFFLINE_THREADS`) so other services on the host keep their CPU. Models live under `OFFIMG_HOME`
(default `DATA_DIR/offline-images`; mount a volume there). Install once with `shorts-studio fetch-offline-images` (the only networked step);
renders never download. Choose model, steps, threads and priority in Settings > Images. A scene can also pick a model per image.
Times are measured on an i7-8850H with 6 threads; a 2 GB machine cannot run either model.
The opt-in [Intel Arc Pro B70 path](docs/offline-b70-images.md) uses a separately built runtime and falls back to CPU if it cannot safely render.

### Auto hook for pasted scripts

New Short and Classic turn Auto hook on for pasted English scripts. The local Ollama model chooses a ranked template from the supplied 200-hook library; if the model is off or returns unsupported text, a deterministic match is used. Only placeholders are filled. The same voice reads the hook first and then the original script. The hook is saved separately, so it never replaces the script or gets copied into it. The intro adds time; the script is not shortened to make room.

Turn Auto hook off before generating to read only the script, or pass `--no-auto-hook` with `--script-file`. Topic/link shorts and non-English voiceovers are unchanged. An explicit chat request to change a project’s introduction disables its automatic hook so the new introduction is heard first.

### Turn audio into narration

In the signed-in Create page, choose an audio file or record your voice under **Audio to script**. Click **Transcribe audio** (or type `transcribe this` in Create and submit), then edit the result and choose **Use as narration**. Only **Generate Short** or **Prepare Storyboard** creates a project. The chosen voice narrates the reviewed words; the original recording is not used as the soundtrack. Transcription does not translate the audio or add a hook. Auto voice uses a matching woman's voice where one is installed and keeps the configured Piper Alba default for English. If no matching voice is installed, choose an available voice explicitly.

The server accepts WAV, MP3, M4A, AAC, OGG, FLAC and WebM up to 25 MB and three minutes. Shorts uses the existing ffmpeg and faster-whisper dependencies, runs the multilingual `small` model on CPU with one transcription at a time, and deletes the uploaded audio and temporary WAV when the request ends. The first request downloads the model to the existing persistent `DATA_DIR/cache/speech-models` directory if it is not cached. No separate service or API key is needed.

The signed-in API takes the raw audio bytes and returns JSON with `text` and the detected `language`. `SHORTS_SESSION` below is an existing signed-in Studio session cookie; keep it private.

```sh
curl --fail-with-body -X POST https://shorts.izdrail.com/api/chat/transcribe \
  --cookie "shorts_session=$SHORTS_SESSION" \
  -H 'Content-Type: application/octet-stream' \
  --data-binary @recording.wav
```

### Play and generate project videos

A video attached to a scene plays in the Workspace with native controls. If the scene still shows an image, open **Attach existing video**, paste the saved result's AI Video link or 32-character job ID, play the result, and explicitly confirm the project and scene when saving. This does not launch a generation job or change the project until you attach it. The source clip plays with its own sound; exports still use the project's narration and music.

On the project detail page, **Render final MP4** queues the existing project render using the saved storyboard. On an eligible visual scene, **Generate scene video** opens the existing AI Video screen with the correct script beat. There you can review settings, start the clip, preview it and decide whether to attach it.

### Edit narration by scene

Before making a project, review the narration in the Create script box. To edit a prepared project, open **Workspace**, select a scene, then choose **Voice** or **Edit narration**. Change that scene's spoken words and choose **Save & regenerate voice**. The background job synthesizes only the edited words, reuses unchanged speech, and retimes the narration and captions. Visuals and the previous exported MP4 stay intact. Play the updated narration in Workspace, then render again when you want to update the MP4. If an unchanged clip is unavailable in the project's voice cache, the edit stops without changing project files.

The authenticated Workspace API accepts the scene's `narration_revision` from the project's workspace state. A queued result (202) returns the job ID. Monitor `workspace.narration_job` in the signed-in project state and wait for `done` before assuming the edit was applied.

```sh
curl --fail-with-body -X POST "https://shorts.izdrail.com/api/chat/$PROJECT_ID/workspace/scenes/$SCENE_ID/narration" \
  --cookie "shorts_session=$SHORTS_SESSION" \
  -H 'X-Shorts-Workspace: 1' -H 'Content-Type: application/json' \
  --data "{\"revision\":\"$NARRATION_REVISION\",\"text\":\"They crossed the river at dawn.\"}"
```
