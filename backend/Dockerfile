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

# Only the guest cleanup (SCRUM-541), the verification image purge (SCRUM-556), the
# legacy crypto re-seal (SCRUM-616), the request expiry (SCRUM-575) and the backups
# (SCRUM-518), not the dev and eval scripts.
COPY backend/scripts/__init__.py backend/scripts/backup_database.py backend/scripts/restore_database.py backend/scripts/deletion_list.py backend/scripts/cleanup_guests.py backend/scripts/expire_requests.py backend/scripts/purge_verification_documents.py backend/scripts/reseal_legacy_crypto.py ./scripts/
COPY backend/app ./app
COPY backend/alembic.ini ./
COPY backend/alembic ./alembic
COPY services ./services
COPY backend/data/eval/results ./data/eval/results
RUN python - <<'PY'
import json, pathlib

def _strip(obj):
    if isinstance(obj, dict):
        return {
            k: _strip(v)
            for k, v in obj.items()
            if k not in ("system_prompt", "results")
        }
    if isinstance(obj, list):
        return [_strip(item) for item in obj]
    return obj

for path in pathlib.Path("data/eval/results").glob("*.json"):
    data = json.loads(path.read_text(encoding="utf-8"))
    data = _strip(data)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
PY

FROM python:3.12-slim AS runtime

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONPATH=/app \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# For the backup scripts (SCRUM-518). The client's major version must match the
# database server's (pg17 in docker-compose.yml); the scripts check it.
RUN apt-get update \
    && apt-get install -y --no-install-recommends age postgresql-client-17 \
    && rm -rf /var/lib/apt/lists/*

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
COPY --chown=app:app backend/docker-entrypoint.sh /app/docker-entrypoint.sh
# Saved evaluation runs for the admin screens (EVAL_RESULTS_DIR), metrics only:
# the system prompts and per-case texts (attack payloads) stay out of the image.
COPY --from=builder --chown=app:app /app/data/eval/results /app/data/eval/results

USER app

EXPOSE 8000

# Migrates, then starts the server. A command, not an ENTRYPOINT: the scheduled
# jobs replace it ("python -m scripts.cleanup_guests") and must not migrate.
CMD ["sh", "/app/docker-entrypoint.sh"]
