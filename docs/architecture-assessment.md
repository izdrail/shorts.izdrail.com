# Architecture assessment: reuse of izdrail/videos.izdrail.com

Pinned upstream commit: see `docs/vendor-commit.txt`. `main.py` of the upstream app is never imported and the production app is not touched.

| Upstream piece | Decision | Where / why |
|---|---|---|
| Media providers (openverse, wikimedia, internet_archive, pexels, pixabay) | Reuse directly (vendored unmodified) | `app/adapters/vendor/media/` behind `services/media/discovery.py`, which adds relevance scoring, safety checks and licence capture |
| Ollama client | Reuse directly (vendored) | `app/adapters/vendor/ollama_client.py`, wrapped by `services/script/llm.py` (Ollama first, OpenAI-compatible second) |
| TTS manager | Adapter | `services/voice/tts.py`: Piper offline by default, optional bridge to the upstream engine via `VIDEOS_REPO_PATH` (heavy torch/DB deps stay out of this app) |
| Keyword extraction | Redesign | `services/planning/keywords.py`: lightweight, no spaCy/embeddings |
| Job handling | Redesign | `jobs/manager.py`: SQLite-backed, progress, cancel, retry, crash recovery |
| Database | Redesign | `database/db.py`: SQLite WAL, own schema |
| ffmpeg_generator | Not used | Rendering is HyperFrames only |
| selection.py | Not used | Gradio-specific |
| main.py | Not used | Never imported |

Rendering: HyperFrames pinned to 0.9.100 (`hyperframes/` templates, `app/services/hyperframes/`). Each project gets an editable HF project in `<project>/hf`.

Known notes: HyperFrames `check` reports `outside_safe_zone` warnings because the reference layout puts the headline panel below the platform UI safe zone. This is a documented, deliberate trade-off to match the reference.
