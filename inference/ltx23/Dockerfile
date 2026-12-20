FROM intel/llm-scaler-omni@sha256:084744e5f69218e4fb2c8106429a951ca63e44f2f8d8677b28a1ba181c8e7b6d
RUN install -d -m 0755 /opt/shorts-ltx
COPY --chown=0:0 --chmod=0444 assets.json workflow.py comfy_entry.py server.py video_verify.py gpu_telemetry.py native_profiles.py native_benchmark.py native_pack.py provision.py /opt/shorts-ltx/
ENV HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1 DO_NOT_TRACK=1 \
    OMNI_ATTN_BACKEND=torch OMNIXPU_H3_TE_INT8_CR=0 ONEAPI_DEVICE_SELECTOR=level_zero:gpu \
    CUDA_VISIBLE_DEVICES="" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 XDG_CACHE_HOME=/state/cache \
    HOME=/state LTX_STATE_DIR=/state LTX_MODELS_DIR=/models/proto
SHELL ["/bin/bash", "-e", "-o", "pipefail", "-c"]
RUN /opt/venv/bin/python -c 'import aiohttp, av, torch; assert torch.version.cuda is None and torch.version.hip is None' \
    && /usr/bin/ffmpeg -hide_banner -h encoder=libx264 | grep -F 'Encoder libx264'
EXPOSE 8094
CMD ["python", "-u", "/opt/shorts-ltx/server.py"]
