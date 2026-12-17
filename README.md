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

## Integration API (server-to-server)

The integration bearer is **only** for `/api/integrate/` and belongs to one trusted
admin workspace. Set `SHORTS_API_TOKEN` to an independent random token (32+ characters)
in both servers. Do not put the token in a browser, job payload or URL. A normal
browser session does not grant access to these routes.

```bash
# Generate an operation UUID once and retain it until the receipt is confirmed.
# $OP is that UUID; never change it merely because a request timed out.
curl "$SHORTS/api/integrate/capabilities" -H "Authorization: Bearer $TOKEN"
curl -X POST "$SHORTS/api/integrate/v3/news-shorts" -H "Authorization: Bearer $TOKEN" \
  -H "Idempotency-Key: $OP" -H 'content-type: application/json' -d '{
    "headline": "Council approves new rain gardens",
    "description": "The city council approved 40 new rain gardens.",
    "source_url": "https://news.example/story", "source_name": "Example News",
    "published_at": "2026-12-15", "auto_render": false, "captions": true}'
curl "$SHORTS/api/integrate/creation-receipts/$OP" -H "Authorization: Bearer $TOKEN"
# Manual creation has the same key requirement, with a different UUID for a different request.
curl -X POST "$SHORTS/api/integrate/v3/projects" -H "Authorization: Bearer $TOKEN" \
  -H "Idempotency-Key: $MANUAL_OP" -H 'content-type: application/json' -d '{"text":"The supplied narration would go here.","mode":"script"}'
curl "$SHORTS/api/integrate/projects/$PID/state" -H "Authorization: Bearer $TOKEN"
curl -X POST "$SHORTS/api/integrate/v3/projects/$PID/messages" -H "Authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"text":"make it shorter"}'
curl -X POST "$SHORTS/api/integrate/v3/projects/$PID/render" -H "Authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d "{\"quality\":\"standard\",\"draft_revision\":\"$DRAFT_REVISION\"}"
curl -X POST "$SHORTS/api/integrate/v3/projects/$PID/retry" -H "Authorization: Bearer $TOKEN"
curl -X POST "$SHORTS/api/integrate/v3/projects/$PID/cancel" -H "Authorization: Bearer $TOKEN"
curl "$SHORTS/api/integrate/projects/$PID/files/final.mp4?version=$VERSION" -H "Authorization: Bearer $TOKEN" -H 'Range: bytes=0-1023'
curl "$SHORTS/api/integrate/projects/$PID/export?version=$VERSION" -H "Authorization: Bearer $TOKEN" -o video.zip
```

News creation uses supplied source text and preserves article attribution; it does not
fetch publisher photos. Integration projects use separately stored generated scene
images, public narration voices, and no shared tracks or uploaded assets. News defaults
to photographic illustration. Review the script and finish edits before starting render;
`auto_render=true` is an explicit API override, not the normal UI flow. A completed render
has an immutable output snapshot; its browser preview and ZIP are limited to 256 MiB.
Send the `draft_revision` returned by state when submitting render. Omitted or stale revisions
are rejected; if a queued job finds a newer draft, reload and review instead of retrying. A job
keeps that revision, and `output_version` in state pins media and ZIP requests to a single render.
Use version-pinned URLs for playback and exports, not the current-output compatibility alias. The
legacy admin is read-only for linked projects. Generation uses startup image configuration and
project-private narration clips. Retry resumes a durable job if worker dispatch fails.
There is no publishing endpoint. Use one Shorts process. Stop the old process before starting its replacement; startup recovery assumes only one job manager owns the store.

Generated news illustrations require explicit human review before a new video render. Reviewers
can flag a subject mismatch or suspect lettering while retaining the editable draft and raw scene
preview. Review binds the accepted draft and exact project image bytes; a replaced image needs
fresh review. This flow does not replace, clean up or retry a flagged image automatically.
The optional local English Tesseract check is a heuristic for possible lettering, not source,
watermark or rights verification. Absence of detection and absence of Tesseract never clear a
scene. The standard release image does not require Tesseract. No replacement stock or publisher
asset is fetched. Scoped news routes no longer allow auto-render before illustration review.

The v3 pair only accepts managed writes on `/api/integrate/v3/`. The old managed POST routes are
not aliases. A compatibility probe is required from Trending, and the versioned write paths also
prevent a downgraded peer from accepting provider-capable work if routing changes after the probe.
