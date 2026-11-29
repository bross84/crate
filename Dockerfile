# Crate in a container. Node is here for yt-dlp (it solves YouTube's JavaScript checks with it);
# uv brings Python and the dependencies listed in app.py. The model is reached over an
# OpenAI-compatible API (OpenRouter, OpenAI, Ollama, ...): set CRATE_MODEL, CRATE_BASE_URL and
# CRATE_API_KEY, or CRATE_BACKEND=none for no model.
FROM node:22-bookworm-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# Optional: build with --build-arg INSTALL_CLAUDE=true and set CRATE_BACKEND=claude to use
# Claude Code instead (it then needs CLAUDE_CODE_OAUTH_TOKEN from `claude setup-token`).
ARG INSTALL_CLAUDE=false
RUN if [ "$INSTALL_CLAUDE" = "true" ]; then npm install -g @anthropic-ai/claude-code && npm cache clean --force; fi

# The node user (uid 1000) runs Crate, so files in /data belong to uid 1000 on the host.
ENV UV_CACHE_DIR=/home/node/.cache/uv \
    UV_PYTHON_INSTALL_DIR=/home/node/.local/share/uv/python \
    CRATE_DATA=/data \
    CRATE_BACKEND=openai \
    PYTHONUNBUFFERED=1
WORKDIR /app
RUN mkdir -p /data && chown node:node /data /app
USER node

COPY --chown=node:node app.py discover.py previews.py index.html settings.html prompt.example.md ./
COPY --chown=node:node icons ./icons
RUN uv sync --script app.py

VOLUME /data
EXPOSE 8095
# --upgrade-package keeps yt-dlp current (YouTube changes often); it's checked on each start.
CMD ["uv", "run", "--script", "--upgrade-package", "yt-dlp", "app.py"]
