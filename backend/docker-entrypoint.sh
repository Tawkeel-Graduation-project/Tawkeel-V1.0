#!/bin/sh
# The image's start command: check the settings, migrate (SCRUM-599), then become
# the server.
#
# The settings come first: with a wrong one the app can't start, so the database
# must not be migrated either.
# If a migration fails the app does not start. A host that waits for the new
# container to be healthy keeps the old one until then; Compose has already
# replaced it, so the app stays down until a migration succeeds.
# An older image on a newer database (a rollback, or after a failed deploy) needs
# ALLOW_UNKNOWN_DB_REVISION=true (docs/setup.md).

case "${MIGRATE_ON_START:-true}" in
true | True | TRUE | 1 | yes | on) migrate=1 ;;
false | False | FALSE | 0 | no | off) migrate= ;;
*)
    echo "MIGRATE_ON_START must be true or false, not: $MIGRATE_ON_START" >&2
    exit 1
    ;;
esac

if [ -n "$migrate" ]; then
    # This shell is PID 1, and a shell does not pass signals on. Without the trap,
    # "docker stop" would wait 10 seconds and then kill everything, and PostgreSQL
    # could keep the migration's locks for a while. alembic/env.py cancels cleanly.
    child= stopping=
    trap 'stopping=1; [ -z "$child" ] || kill -TERM "$child" 2>/dev/null' TERM INT
    run() {
        "$@" &
        child=$!
        [ -z "$stopping" ] || kill -TERM "$child" 2>/dev/null # came before child was set
        wait "$child"
        code=$?
        if [ -n "$stopping" ]; then
            # The signal ended "wait", not alembic: let it roll back first.
            while kill -0 "$child" 2>/dev/null; do wait "$child"; done
            echo "Stopped before the migrations were done; the app was not started." >&2
            exit 143
        fi
        [ "$code" -eq 0 ] || exit 1
    }
    run python -m app.core.preflight
    run alembic upgrade head
    trap - TERM INT
fi

# Out of the app process, but docker inspect and docker exec still show it: see
# "Database user for migrations" in docs/setup.md.
unset MIGRATION_DATABASE_URL
# uvicorn's own X-Forwarded-For handling stays off: TRUSTED_PROXY_HOPS decides
# which entry is believed (app.core.client_ip, docs/configuration.md).
exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --no-proxy-headers
