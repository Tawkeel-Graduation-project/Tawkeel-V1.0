"""guest_sessions.claimed_at and claimed_by_user_id (SCRUM-544)

Set when a guest's chats are moved into an account: the guest token stops
working and only the same user can repeat the claim. The partial index serves
account deletion, which looks up the sessions a user claimed.

Revision ID: d9b3e7a1c542
Revises: e7c4a9d2b516
Create Date: 2026-12-25 12:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d9b3e7a1c542"
down_revision: Union[str, Sequence[str], None] = "e7c4a9d2b516"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

CLAIMED_BY_FK = "fk_guest_sessions_claimed_by_user_id"
CLAIMED_BY_INDEX = "ix_guest_sessions_claimed_by_user_id"


def upgrade() -> None:
    op.add_column(
        "guest_sessions",
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "guest_sessions", sa.Column("claimed_by_user_id", sa.Uuid(), nullable=True)
    )
    op.create_foreign_key(
        CLAIMED_BY_FK,
        "guest_sessions",
        "users",
        ["claimed_by_user_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        CLAIMED_BY_INDEX,
        "guest_sessions",
        ["claimed_by_user_id"],
        postgresql_where=sa.text("claimed_by_user_id IS NOT NULL"),
    )


def downgrade() -> None:
    # Without the columns a claimed session's token would work again: end it.
    op.execute(
        "UPDATE guest_sessions SET expires_at = now() WHERE claimed_at IS NOT NULL"
    )
    op.drop_index(CLAIMED_BY_INDEX, table_name="guest_sessions")
    op.drop_constraint(CLAIMED_BY_FK, "guest_sessions", type_="foreignkey")
    op.drop_column("guest_sessions", "claimed_by_user_id")
    op.drop_column("guest_sessions", "claimed_at")
