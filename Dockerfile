FROM python:3.11-slim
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
