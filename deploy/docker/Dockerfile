# Experimental: the hub in a container on an NVIDIA GPU (EGL for rendering, NVENC for encoding).
# Needs the NVIDIA Container Toolkit on the host. Not yet tested on hardware; see docs/setup.md.
#
#   docker build -f deploy/docker/Dockerfile -t tv-lyric-visualizer .
#   docker compose -f deploy/docker/compose.yaml up -d
FROM nvidia/cuda:12.6.3-runtime-ubuntu24.04

ENV DEBIAN_FRONTEND=noninteractive \
    NVIDIA_DRIVER_CAPABILITIES=graphics,video,compute,utility \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
        python3.12 python3.12-venv python3-pip git cmake g++ make curl ca-certificates \
        ffmpeg librsvg2-bin adb libegl1 libgl1 libopengl0 libglvnd-dev libgles-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY . /app
RUN python3.12 -m venv .venv \
    && .venv/bin/pip install --no-cache-dir -e . \
    && SKIP_SEMANTICS=1 scripts/setup.sh

EXPOSE 8787
VOLUME ["/app/config", "/app/cache"]
CMD ["scripts/run.sh"]
