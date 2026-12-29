# Copyright (c) 2026 Zenable, Inc.
# The Person Server, the resource service and the relay: one image, so all three
# run the same AAuth release as the agent on the desktop.
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev
COPY parties.py person_server.py aauth_service.py relay.py ./
ENV PATH="/app/.venv/bin:$PATH"
