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
