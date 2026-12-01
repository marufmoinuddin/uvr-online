# UVR Local GPU worker
#
# The base image and the torch wheel channel are build args so one Dockerfile
# can serve both GPU generations:
#
#   default            CUDA 12.8 / torch cu128 — Turing (7.5) and newer
#   TORCH_CUDA=cu126   CUDA 12.6 / torch cu126 — also ships sm_50/sm_60,
#                      i.e. Maxwell and Pascal cards (GeForce 940MX, …).
#                      CUDA 12.6 is the LAST PyTorch release with those kernels.
#
# The cu126 variant is published as the `cu126` tag of the same image:
#
#   docker build \
#     --build-arg TORCH_CUDA=cu126 \
#     --build-arg CUDA_BASE=nvidia/cuda:12.6.3-cudnn-devel-ubuntu22.04 \
#     -t ghcr.io/OWNER/uvr-api:cu126 ./api
ARG CUDA_BASE=nvidia/cuda:12.8.0-cudnn-devel-ubuntu22.04
FROM ${CUDA_BASE}

# Re-declared after FROM: build args are only in scope inside the stage that
# declares them.
ARG TORCH_CUDA=cu128

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    python3.10 python3.10-venv python3-pip ffmpeg libsndfile1 \
    build-essential libsamplerate0-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Python 3.10 venv
RUN python3.10 -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY requirements.txt .
# requirements.txt pins the cu128 wheels. For the legacy-GPU image the CUDA
# channel is rewritten here rather than kept in a second requirements file, so
# the two images cannot drift in package versions.
RUN if [ "$TORCH_CUDA" != "cu128" ]; then \
        sed -i "s|/whl/cu128|/whl/${TORCH_CUDA}|g; s|+cu128|+${TORCH_CUDA}|g" requirements.txt; \
    fi \
 && pip install --upgrade pip && pip install -r requirements.txt

# App code
COPY . .

# Self-contained inference — no MSST-WebUI checkout is mounted or required.
# NOTE: deliberately do NOT set AUDIO_SEPARATOR_MODEL_DIR. It globally
# overrides the model_file_dir passed to Separator(), which would clobber the
# local model-store path. The registry cache location is chosen per-call in
# backend.py instead.
ENV OUTPUT_ROOT=/data/output \
    MODEL_CATALOG=/app/models.json \
    MODEL_STORE=/data/models

EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]