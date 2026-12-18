"""notifications: fixed types, a target, params, read_at, no stored text (SCRUM-570)

Revision ID: d7e3b9f1c2a4
Revises: 3f9a1c7e5b42
Create Date: 2026-12-18 09:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d7e3b9f1c2a4"
down_revision: Union[str, Sequence[str], None] = "3f9a1c7e5b42"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Frozen copies of services.notifications.types at this revision.
TYPES = (
    "request_received",
    "request_accepted",
    "request_declined",
    "request_expired",
    "request_cancelled",
    "verification_approved",
    "verification_rejected",
)
TARGET_TYPES = ("request", "case", "intake", "verification", "profile")


def _in(column: str, values: tuple[str, ...]) -> str:
    return "{} IN ({})".format(column, ", ".join(f"'{v}'" for v in values))


def upgrade() -> None:
    # Nothing on main wrote notifications before this revision, so a row with a
    # free-form type can't satisfy the new CHECK and is dropped. Rows with a
    # known type (only after a downgrade) get their target back from the type.
    op.execute(f"DELETE FROM notifications WHERE NOT ({_in('type', TYPES)})")
    op.add_column("notifications", sa.Column("target_type", sa.String(16)))
    op.add_column("notifications", sa.Column("target_id", sa.Uuid()))
    op.add_column(
        "notifications",
        sa.Column(
            "params",
            postgresql.JSONB(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )
    op.add_column("notifications", sa.Column("read_at", sa.DateTime(timezone=True)))
    op.execute("UPDATE notifications SET read_at = now() WHERE is_read")
    op.drop_column("notifications", "is_read")
    # The text is rendered when read, so a deleted user's name never lingers.
    op.drop_column("notifications", "message")
    op.execute(
        "UPDATE notifications SET "
        "target_type = CASE WHEN type LIKE 'verification%' THEN 'verification' "
        "ELSE 'request' END, "
        "target_id = CASE WHEN type LIKE 'request%' THEN request_id END"
    )
    op.alter_column("notifications", "type", type_=sa.String(32))
    op.alter_column("notifications", "target_type", nullable=False)
    op.create_check_constraint(
        "ck_notifications_type", "notifications", _in("type", TYPES)
    )
    op.create_check_constraint(
        "ck_notifications_target_type",
        "notifications",
        _in("target_type", TARGET_TYPES),
    )
    op.create_check_constraint(
        "ck_notifications_params", "notifications", "jsonb_typeof(params) = 'object'"
    )
    op.create_index(
        "ix_notifications_user_id_created_at",
        "notifications",
        ["user_id", sa.text("created_at DESC"), sa.text("id DESC")],
    )
    op.create_index(
        "ix_notifications_user_id_unread",
        "notifications",
        ["user_id"],
        postgresql_where=sa.text("read_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_notifications_user_id_unread", table_name="notifications")
    op.drop_index("ix_notifications_user_id_created_at", table_name="notifications")
    for name in (
        "ck_notifications_params",
        "ck_notifications_target_type",
        "ck_notifications_type",
    ):
        op.drop_constraint(name, "notifications", type_="check")
    op.alter_column("notifications", "type", type_=sa.String())
    op.add_column(
        "notifications",
        sa.Column("is_read", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.execute("UPDATE notifications SET is_read = read_at IS NOT NULL")
    # The text was never stored after this revision: rows come back empty.
    op.add_column(
        "notifications",
        sa.Column("message", sa.Text(), server_default="", nullable=False),
    )
    # The original columns had no server default.
    op.alter_column("notifications", "is_read", server_default=None)
    op.alter_column("notifications", "message", server_default=None)
    for column in ("read_at", "params", "target_id", "target_type"):
        op.drop_column("notifications", column)
