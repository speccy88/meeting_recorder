FROM ghcr.io/astral-sh/uv:0.11.6 AS uv
FROM python:3.13-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3
COPY --from=uv /uv /usr/local/bin/uv
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system recorder && useradd --system --gid recorder --home-dir /var/lib/recorder recorder \
    && install -d -o recorder -g recorder /var/lib/recorder
WORKDIR /opt/recorder
COPY pyproject.toml uv.lock ./
RUN uv export --locked --no-dev --no-emit-project --extra server \
    --no-emit-package pyside6 --no-emit-package pyside6-essentials \
    --no-emit-package pyside6-addons --no-emit-package shiboken6 \
    --no-emit-package apsw --no-emit-package sqlite-vec --no-emit-package numpy \
    --no-emit-package openai --no-emit-package cryptography --no-emit-package keyring \
    --no-emit-package platformdirs --no-emit-package pyzipper --no-emit-package pycryptodomex \
    -o /tmp/requirements.txt \
    && uv pip install --system --require-hashes --no-cache -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt
COPY meeting_recorder/ ./meeting_recorder/
USER recorder
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
EXPOSE 8765
ENTRYPOINT ["python", "-m", "meeting_recorder.server"]
CMD ["--host", "0.0.0.0"]
