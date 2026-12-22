# Crate in a container. Node is here for yt-dlp (it solves YouTube's JavaScript checks with it);
# uv brings Python and the dependencies listed in app.py. The model is reached over an
# OpenAI-compatible API (OpenRouter, OpenAI, Ollama, ...): set CRATE_MODEL, CRATE_BASE_URL and
# CRATE_API_KEY, or CRATE_BACKEND=none for no model.
# rsgain measures each preview song's loudness, and ffmpeg (below) rewrites it at an even level.
# rsgain's release build is x86-64 only; elsewhere the image builds without it and songs keep
# their original loudness.
FROM debian:bookworm-slim AS rsgain
ARG TARGETARCH
ARG RSGAIN_VERSION=3.8
ARG RSGAIN_SHA256=4939de3b2022a50edc0751343b10a791ea8c1c9ca6505012f21413bf8de365a0
RUN mkdir -p /out && if [ "${TARGETARCH:-amd64}" = "amd64" ]; then \
      apt-get update && apt-get install -y --no-install-recommends ca-certificates curl xz-utils \
      && curl -fsSL -o /tmp/rsgain.tar.xz "https://github.com/complexlogic/rsgain/releases/download/v${RSGAIN_VERSION}/rsgain-${RSGAIN_VERSION}-Linux.tar.xz" \
      && echo "${RSGAIN_SHA256}  /tmp/rsgain.tar.xz" | sha256sum -c - \
      && tar -xJf /tmp/rsgain.tar.xz -C /tmp \
      && cp "/tmp/rsgain-${RSGAIN_VERSION}-Linux/rsgain" /out/; \
    fi

FROM node:22-bookworm-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
COPY --from=rsgain /out/ /usr/local/bin/
# ffmpeg applies rsgain's measurement to each preview song, so every player hears it evened out.
COPY --from=mwader/static-ffmpeg:7.1@sha256:a8090df5f5608daef387e1b2e93b98aaacb4d92153ad904e7d715c725724fca4 /ffmpeg /usr/local/bin/

# Optional: build with --build-arg INSTALL_CLAUDE=true and set CRATE_BACKEND=claude to use
# Claude Code instead (it then needs CLAUDE_CODE_OAUTH_TOKEN from `claude setup-token`).
ARG INSTALL_CLAUDE=false
RUN if [ "$INSTALL_CLAUDE" = "true" ]; then npm install -g @anthropic-ai/claude-code && npm cache clean --force; fi

# The node user (uid 1000) runs Crate, so files in /data belong to uid 1000 on the host.
ENV UV_CACHE_DIR=/home/node/.cache/uv \
    UV_PYTHON_INSTALL_DIR=/home/node/.local/share/uv/python \
    CRATE_DATA=/data \
    PYTHONUNBUFFERED=1
WORKDIR /app
RUN mkdir -p /data && chown node:node /data /app
USER node

COPY --chown=node:node app.py discover.py previews.py slskd_client.py index.html settings.html prompt.example.md ./
COPY --chown=node:node icons ./icons
RUN uv sync --script app.py

VOLUME /data
EXPOSE 8095
# --upgrade-package keeps yt-dlp current (YouTube changes often); it's checked on each start.
CMD ["uv", "run", "--script", "--upgrade-package", "yt-dlp", "app.py"]
