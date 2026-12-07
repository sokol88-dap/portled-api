# syntax=docker/dockerfile:1

# One image runs migrate, api, worker and the CLI. Only the command differs
# (docs/operations.md#docker-image). The build context is the repository root. The versions and digests are recorded in
# docs/operations.md#pinned-tool-versions.

# The one database driver the image holds and uses: asyncpg or psycopg
# (docs/operations.md#database-driver). Each stage that reads it declares it again.
ARG DATABASE_DRIVER=asyncpg

FROM python:3.14.10-slim-trixie@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604 AS builder

COPY --from=ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f /uv /bin/uv

# uv uses the base image's Python, and copies packages out of its cache because
# the cache is a mount that the image doesn't keep.
ENV UV_PYTHON_DOWNLOADS=0 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1

WORKDIR /app

# Each driver is an extra, and uv refuses one the project doesn't define. Both
# syncs name it, because a sync removes every package it isn't asked for.
ARG DATABASE_DRIVER

# The dependencies get a layer of their own, so a source change doesn't
# reinstall them.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    uv sync --locked --no-dev --no-install-project --extra "$DATABASE_DRIVER"

COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
# Not editable, so .venv holds the package itself and the runtime stage needs
# no source.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --extra "$DATABASE_DRIVER"


FROM python:3.14.10-slim-trixie@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604 AS runtime

# A new originals volume copies this directory's owner, so portled can write to it.
RUN groupadd --gid 10001 portled \
    && useradd --uid 10001 --gid portled --no-create-home --shell /usr/sbin/nologin portled \
    && install --directory --owner=portled --group=portled --mode=0750 /var/lib/portled/files

WORKDIR /app
COPY --from=builder /app/.venv ./.venv
COPY alembic.ini ./
# Every process uses the driver the image holds.
ARG DATABASE_DRIVER
ENV PATH="/app/.venv/bin:$PATH" \
    PORTLED_DATABASE__DRIVER=$DATABASE_DRIVER

USER 10001:10001
EXPOSE 8000
# Uvicorn would trust X-Forwarded-* from loopback peers. The API reads neither
# the client's address nor the scheme from a proxy, so it trusts none.
CMD ["uvicorn", "src.api.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"]
