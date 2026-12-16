# shorts-studio

Independent Python 3.11+ app that makes 9:16, 1080x1920, 30 fps news-card style shorts, rendered with HyperFrames.
It reuses provider and LLM logic from izdrail/videos.izdrail.com through adapters (see `docs/architecture-assessment.md`). No publishing, billing or accounts.

## Install
```
uv venv --python 3.11 .venv && uv pip install -r requirements.txt   # or pip install -e .
node >= 22 required; HyperFrames is pinned (HYPERFRAMES_CMD in .env.example)
.venv/bin/python -m app.cli doctor
```
## Use
- `python -m app.cli demo` (add `--offline` for placeholder art, no network)
- `python -m app.cli generate --topic "..." [--script-file f.txt] [--captions] [--no-render]`
- `python -m app.cli serve` then open http://127.0.0.1:8000 (create, script editor, storyboard, preview, library, settings)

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
Scene images are generated on this machine with SDXS (about 5 s per image) or sd-turbo (about 23 s), CPU only, offline, via the vendored
`offline-images` wheel (vendor/, from github.com/izdrail/offline-images 4d04d6b). Generation runs as a low-priority subprocess
(`IMAGE_OFFLINE_NICE`, `IMAGE_OFFLINE_THREADS`) so other services on the host keep their CPU. Models live under `OFFIMG_HOME`
(default `DATA_DIR/offline-images`; mount a volume there). Install once with `shorts-studio fetch-offline-images` (the only networked step);
renders never download. Choose model, steps, threads and priority in Settings > Images. A scene can also pick a model per image.
Times are measured on an i7-8850H with 6 threads; a 2 GB machine cannot run either model.
