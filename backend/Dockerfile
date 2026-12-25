FROM ghcr.io/astral-sh/uv:0.13.0 AS uv

FROM python:3.12-slim AS builder

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app

COPY --from=uv /uv /uvx /bin/
# Build context is the repository root (see docker-compose.yml and CI).
COPY backend/pyproject.toml backend/uv.lock backend/.python-version ./

RUN uv sync --locked --no-dev --no-install-project

# Only the verification image purge (SCRUM-556), not the dev and eval scripts.
COPY backend/scripts/__init__.py backend/scripts/purge_verification_documents.py ./scripts/
COPY backend/app ./app
COPY services ./services

FROM python:3.12-slim AS runtime

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONPATH=/app \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --create-home app \
    && install -d -o app -g app -m 0700 /app/.verification_docs \
    && rm -f /usr/local/bin/pip /usr/local/bin/pip3 /usr/local/bin/pip3.12

COPY --from=builder --chown=app:app /app/.venv /app/.venv
COPY --from=builder --chown=app:app /app/app /app/app
COPY --from=builder --chown=app:app /app/services /app/services
COPY --from=builder --chown=app:app /app/scripts /app/scripts

USER app

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
