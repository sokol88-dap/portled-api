# syntax=docker/dockerfile:1

ARG DATABASE_DRIVER=asyncpg

FROM python:3.14.10-slim-trixie@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604 AS builder

COPY --from=ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f /uv /bin/uv

ENV UV_PYTHON_DOWNLOADS=0 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1

WORKDIR /app

ARG DATABASE_DRIVER

RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    uv sync --locked --no-dev --no-install-project --extra "$DATABASE_DRIVER"

COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --extra "$DATABASE_DRIVER"


FROM python:3.14.10-slim-trixie@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604 AS runtime

RUN groupadd --gid 10001 portled \
    && useradd --uid 10001 --gid portled --no-create-home --shell /usr/sbin/nologin portled

WORKDIR /app
# botocore ships the API definition of every AWS service. The app calls only S3.
COPY --from=builder --exclude=**/botocore/data/*/* /app/.venv ./.venv
COPY --from=builder /app/.venv/lib/python3.14/site-packages/botocore/data/s3 \
    ./.venv/lib/python3.14/site-packages/botocore/data/s3
# Readable by the runtime user, whatever the umask of the checkout.
COPY --chmod=0444 alembic.ini ./
ARG DATABASE_DRIVER
ENV PATH="/app/.venv/bin:$PATH" \
    PORTLED_DATABASE__DRIVER=$DATABASE_DRIVER

USER 10001:10001
EXPOSE 8000
CMD ["uvicorn", "src.api.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"]
