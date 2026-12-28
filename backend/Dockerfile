# syntax=docker/dockerfile:1
FROM ghcr.io/astral-sh/uv:0.13.0 AS uv

FROM python:3.12-slim AS builder

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app

COPY --from=uv /uv /uvx /bin/
# Build context is the repository root (see docker-compose.yml and CI).
COPY backend/pyproject.toml backend/uv.lock backend/.python-version ./

RUN uv sync --locked --no-dev --no-install-project

# Only the guest cleanup (SCRUM-541), the verification image purge (SCRUM-556)
# and the legacy crypto re-seal (SCRUM-616), not the dev and eval scripts.
COPY backend/scripts/__init__.py backend/scripts/cleanup_guests.py backend/scripts/purge_verification_documents.py backend/scripts/reseal_legacy_crypto.py ./scripts/
COPY backend/app ./app
COPY backend/alembic.ini ./
COPY backend/alembic ./alembic
COPY services ./services
COPY backend/data/eval/results ./data/eval/results
RUN python - <<'PY'
import json, pathlib
for path in pathlib.Path("data/eval/results").glob("*.json"):
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        for key in ("system_prompt", "results"):
            data.pop(key, None)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
PY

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
COPY --from=builder --chown=app:app /app/alembic.ini /app/alembic.ini
COPY --from=builder --chown=app:app /app/alembic /app/alembic
COPY --from=builder --chown=app:app /app/scripts /app/scripts
# Saved evaluation runs for the admin screens (EVAL_RESULTS_DIR), metrics only:
# the system prompts and per-case texts (attack payloads) stay out of the image.
COPY --from=builder --chown=app:app /app/data/eval/results /app/data/eval/results

USER app

EXPOSE 8000

# Migrate first (SCRUM-599). If that fails the app does not start. A host that
# waits for the new container to be healthy keeps the old one until then; Compose
# has already replaced it, so the app stays down until a migration succeeds.
# A rollback to an older image needs ALLOW_UNKNOWN_DB_REVISION=true.
# MIGRATE_ON_START=false skips the step; an unknown value stops the start.
# MIGRATION_DATABASE_URL is taken out of the app process, but docker inspect and
# docker exec still show it: see "Database user for migrations" in docs/setup.md.
# uvicorn's own X-Forwarded-For handling stays off: TRUSTED_PROXY_HOPS decides
# which entry is believed (app.core.client_ip, docs/configuration.md).
CMD ["sh", "-c", "case \"${MIGRATE_ON_START:-true}\" in true|True|TRUE|1|yes|on) alembic upgrade head || exit 1;; false|False|FALSE|0|no|off) ;; *) echo \"MIGRATE_ON_START must be true or false, not: $MIGRATE_ON_START\" >&2; exit 1;; esac; unset MIGRATION_DATABASE_URL; exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --no-proxy-headers"]
