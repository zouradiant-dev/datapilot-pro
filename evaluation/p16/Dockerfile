ARG PYTHON_VERSION=3.13.11
FROM ghcr.io/astral-sh/uv:0.12.5 AS uv
FROM python:${PYTHON_VERSION}-slim-bookworm
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-install-project
