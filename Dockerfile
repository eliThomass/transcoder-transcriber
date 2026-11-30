# Worker image: polls SQS, runs FFmpeg + faster-whisper, writes results to S3. The API is not in this image.
# Build from the repo root:  docker build -t transcoding-titans-worker .
# Smaller model for testing: docker build --build-arg WHISPER_MODEL=base.en -t transcoding-titans-worker .

# --- Build stage: install the locked dependencies and download the Whisper model.
FROM python:3.12-slim-trixie AS build
COPY --from=ghcr.io/astral-sh/uv:0.10.5 /uv /bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
ARG WHISPER_MODEL=medium.en
ENV HF_HOME=/opt/hf
# World-readable so the non-root worker can read the cache files the download wrote.
RUN .venv/bin/python -c "from faster_whisper.utils import download_model; download_model('${WHISPER_MODEL}')" \
    && chmod -R a+rX /opt/hf

# --- Runtime stage: FFmpeg, the venv, the model and only the worker's code.
FROM python:3.12-slim-trixie
# upgrade picks up Debian security fixes newer than the base image; rebuild regularly to keep getting them.
RUN apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
RUN useradd --system --uid 10001 --no-create-home worker
WORKDIR /app
COPY --from=build /app/.venv .venv
COPY --from=build /opt/hf /opt/hf
COPY api/schemas.py api/
COPY worker/__init__.py worker/main.py worker/Ffmpeg_script.py worker/faster_whisper_script.py worker/
ARG WHISPER_MODEL=medium.en
# HF_HUB_OFFLINE: the model is baked in, so the worker never downloads anything at runtime.
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 HF_HOME=/opt/hf HF_HUB_OFFLINE=1 WHISPER_MODEL=${WHISPER_MODEL}
# Non-root, and the code and model are root-owned, so the worker can't change them.
USER worker
ENTRYPOINT ["python", "-m", "worker.main"]
