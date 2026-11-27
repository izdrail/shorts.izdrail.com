# Local GPU setup (images + voices)

Defaults: images are generated on the local GPU with diffusers (`stabilityai/sd-turbo`); voices use Coqui XTTS v2
(`--engine auto`: your cloned voice if you picked one, otherwise a built-in Coqui XTTS speaker, otherwise Piper, then gTTS).
`IMAGE_API_URL` + `IMAGE_API_KEY` (videos.izdrail.com `/api/image`) is only an optional fallback after the local GPU.

## 1. Install
```bash
python -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt
pip install torch --index-url https://download.pytorch.org/whl/cu121   # CUDA build for your driver
pip install -r requirements-gpu.txt
export COQUI_TOS_AGREED=1   # only after you read the Coqui CPML licence: https://coqui.ai/cpml
```
Model downloads happen on first use: XTTS v2 about 1.9 GB, sd-turbo about 2 GB. Image model licence: Stability AI
Community License (free under USD 1M annual revenue).

## 2. Check
```bash
python -m app.cli doctor           # shows the GPU section as ok/missing with the fix
python -m app.cli doctor --strict  # exit code 1 if torch, CUDA, Coqui TTS or diffusers is missing
```
The same table is on the Settings page. It shows torch, the GPU name and VRAM, nvidia-smi, coqui-tts, diffusers.

## 3. Use
- Voices page: upload a 10-30 s clean sample (consent required), then pick that voice in the project form (engine `auto` or `xtts`).
- Per-scene "Generate AI image", or visual source `auto`/`ai` for automatic fallback after photo search.
- Every render report records the engine, speaker and device actually used (`engine_used`, `device` in metadata.json).

## Notes
- Without a GPU the same code runs on CPU, slowly. `doctor` reports `cpu` so you know.
- XTTS languages: en es fr de it pt pl tr ru nl cs ar zh-cn ja hu ko hi. Romanian is not supported by XTTS; use `--engine videos_repo` (MMS) or Piper.
- GPU memory: XTTS and sd-turbo together need roughly 8 GB VRAM; the models load lazily and stay resident.
