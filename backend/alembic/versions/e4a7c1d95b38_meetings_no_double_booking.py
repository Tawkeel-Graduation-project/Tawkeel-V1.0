"""meetings: whose they are, and no double booking (SCRUM-381)

Revision ID: e4a7c1d95b38
Revises: b8e2c5f9a417
Create Date: 2026-12-31 12:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e4a7c1d95b38"
down_revision: Union[str, Sequence[str], None] = "b8e2c5f9a417"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# One row per problem. A cancelled meeting takes no time, so its times are free.
BAD_ROWS = """
WITH booked AS (
    SELECT m.id, m.request_id, m.starts_at, m.ends_at, r.client_id, r.lawyer_id
    FROM meetings AS m JOIN requests AS r ON r.id = m.request_id
    WHERE m.status = 'booked'
)
SELECT id, 'unknown status' AS problem FROM meetings
WHERE status NOT IN ('booked', 'cancelled')
UNION ALL
SELECT id, 'does not end after it starts' FROM booked WHERE ends_at <= starts_at
UNION ALL
SELECT DISTINCT a.id, 'overlaps another meeting of the same lawyer or client'
FROM booked AS a JOIN booked AS b
    ON a.id <> b.id
    AND (a.lawyer_id = b.lawyer_id OR a.client_id = b.client_id)
    AND a.starts_at < b.ends_at AND b.starts_at < a.ends_at
UNION ALL
SELECT DISTINCT a.id, 'its request has another booked meeting'
FROM booked AS a JOIN booked AS b ON a.id <> b.id AND a.request_id = b.request_id
ORDER BY problem, id
"""


def _stop(reason: str) -> RuntimeError:
    # The whole upgrade is one transaction (alembic/env.py), so this undoes it.
    return RuntimeError(f"Nothing was changed: {reason} See docs/meetings.md.")


def upgrade() -> None:
    # For the exclusion constraints: equality on a uuid next to a range.
    try:
        op.execute("CREATE EXTENSION IF NOT EXISTS btree_gist")
    except DBAPIError as exc:
        if exc.orig.sqlstate in ("55P03", "40P01"):  # busy: env.py tries again
            raise
        raise _stop(
            "the PostgreSQL extension btree_gist is needed, and this database "
            f"refused it ({type(exc.orig).__name__})."
        ) from exc

    op.execute("LOCK TABLE meetings IN ACCESS EXCLUSIVE MODE")
    bad = op.get_bind().execute(sa.text(BAD_ROWS)).all()
    if bad:
        rows = "".join(f"\n  {row.id}: {row.problem}" for row in bad)
        raise _stop(
            "these meetings break the new rules, and a person has to decide "
            f"which to keep.{rows}\n"
        )

    op.add_column("meetings", sa.Column("client_id", sa.Uuid()))
    op.add_column("meetings", sa.Column("lawyer_id", sa.Uuid()))
    op.add_column(
        "meetings", sa.Column("created_at", sa.DateTime(), server_default=sa.func.now())
    )
    # When an old one was booked is not known: the date of its request.
    op.execute(
        "UPDATE meetings SET client_id = r.client_id, lawyer_id = r.lawyer_id,"
        " created_at = r.created_at"
        " FROM requests AS r WHERE r.id = meetings.request_id"
    )
    for column in ("client_id", "lawyer_id", "created_at"):
        op.alter_column("meetings", column, nullable=False)
    op.create_foreign_key(
        "meetings_client_id_fkey", "meetings", "users", ["client_id"], ["id"]
    )
    op.create_foreign_key(
        "meetings_lawyer_id_fkey", "meetings", "lawyer_profiles", ["lawyer_id"], ["id"]
    )
    op.create_check_constraint(
        "ck_meetings_status", "meetings", "status IN ('booked', 'cancelled')"
    )
    op.create_check_constraint(
        "ck_meetings_times", "meetings", "status = 'cancelled' OR ends_at > starts_at"
    )
    for party in ("lawyer", "client"):
        op.create_exclude_constraint(
            f"ex_meetings_{party}",
            "meetings",
            (sa.column(f"{party}_id"), "="),
            (sa.func.tsrange(sa.column("starts_at"), sa.column("ends_at")), "&&"),
            using="gist",
            where=sa.text("status = 'booked'"),
        )
    op.create_index(
        "uq_meetings_booked_request",
        "meetings",
        ["request_id"],
        unique=True,
        postgresql_where=sa.text("status = 'booked'"),
    )
    op.create_index("ix_meetings_request_id", "meetings", ["request_id"])


def downgrade() -> None:
    """Every meeting stays; only who it is with (known from its request) and when
    it was booked go. The extension stays: something else may use it."""
    op.drop_index("ix_meetings_request_id", "meetings")
    op.drop_index("uq_meetings_booked_request", "meetings")
    for name in ("ex_meetings_client", "ex_meetings_lawyer"):
        op.drop_constraint(name, "meetings")
    for name in ("ck_meetings_times", "ck_meetings_status"):
        op.drop_constraint(name, "meetings", type_="check")
    for column in ("created_at", "lawyer_id", "client_id"):
        op.drop_column("meetings", column)
