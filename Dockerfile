# An optional already-cached CPU image may be used only after verifying its exact source revision and digest.
ARG SHORTS_XPU_CPU_BASE=shorts-cpu-base
FROM python:3.11-slim AS shorts-cpu-base
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg chromium curl fontconfig && rm -rf /var/lib/apt/lists/*
# Google Fonts (OFL) named by the style packs; fontconfig makes them resolve by family in Chromium
COPY fonts /usr/share/fonts/truetype/googlefonts
RUN fc-cache -f >/dev/null
# yt-dlp 2026.11.23 static binary for YouTube-link music from chat (checksum-verified)
RUN curl -fsSL https://github.com/yt-dlp/yt-dlp/releases/download/2026.11.23/yt-dlp -o /usr/local/bin/yt-dlp \
    && echo "e8665ed64d6b9172773e812f891fb707a0cb1ee8d9ef4fc1acb00cabee4c5256  /usr/local/bin/yt-dlp" | sha256sum -c - \
    && chmod 755 /usr/local/bin/yt-dlp
# HyperFrames needs Node >= 22 (Debian's nodejs is 20): copy the official Node 22 runtime
COPY --from=node:22-bookworm-slim /usr/local/bin/node /usr/local/bin/node
COPY --from=node:22-bookworm-slim /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm && ln -sf /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && node --version
WORKDIR /app
# CPU torch + offline-images (SDXS / sd-turbo) for offline scene images. Models are NOT baked in: they live on the /data volume
# (OFFIMG_HOME=/data/offline-images) and are installed once with `shorts-studio fetch-offline-images`.
RUN pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu
COPY pyproject.toml ./
COPY app ./app
COPY vendor ./vendor
RUN pip install --no-cache-dir . vendor/offline_images-*.whl "diffusers>=0.30" transformers accelerate peft safetensors sentencepiece protobuf
COPY . .
ENV DATA_DIR=/data PYTHONPATH=/app OFFIMG_HOME=/data/offline-images
VOLUME /data
EXPOSE 8000
CMD ["python", "-m", "app.cli", "serve", "--host", "0.0.0.0"]

# Explicit opt-in only: docker build --target shorts-xpu .
# Keep CPU torch and TTS deps in the original interpreter, and install XPU in an isolated one.
FROM ${SHORTS_XPU_CPU_BASE} AS shorts-xpu
USER 0:0
WORKDIR /app
COPY app /app/app
COPY vendor/offline_images-0.1.0-py3-none-any.whl /app/vendor/offline_images-0.1.0-py3-none-any.whl
COPY inference/offline-xpu /app/inference/offline-xpu
# Keep install, pruning and verification in one layer; never cache the expanded dev payload.
RUN sh inference/offline-xpu/install-driver.sh \
    && python -I -m venv /opt/shorts-xpu \
    && env -u PYTHONPATH /opt/shorts-xpu/bin/python inference/offline-xpu/install-locked.py inference/offline-xpu/requirements.lock \
    && (cd vendor && sha256sum -c ../inference/offline-xpu/offline-images.sha256) \
    && /opt/shorts-xpu/bin/python -I -m pip install --no-cache-dir --no-compile --no-deps vendor/offline_images-0.1.0-py3-none-any.whl \
    && /opt/shorts-xpu/bin/python -I -m pip check \
    && /opt/shorts-xpu/bin/python -I -c 'import ctypes, torch, triton; from diffusers import StableDiffusionPipeline; assert torch.__version__ == "2.13.0+xpu" and torch.version.cuda is None; assert all(callable(getattr(torch.xpu, f, None)) for f in ("mem_get_info", "set_per_process_memory_fraction", "max_memory_reserved")); ctypes.CDLL("libze_loader.so.1"); ctypes.CDLL("libze_intel_gpu.so.1")' \
    && install -d -o 1000 -g 1000 /home/shorts /data
ENV IMAGE_OFFLINE_XPU_PYTHON=/opt/shorts-xpu/bin/python HOME=/home/shorts PYTHONPATH=/app
USER 1000:1000

# Keep the original CPU stage the unqualified/default build; no XPU downloads unless targeted.
FROM shorts-cpu-base AS shorts-cpu
