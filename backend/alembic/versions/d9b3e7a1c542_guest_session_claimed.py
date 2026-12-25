"""guest_sessions.claimed_at and claimed_by_user_id (SCRUM-544)

Set when a guest's chats are moved into an account: the guest token stops
working and only the same user can repeat the claim.

Revision ID: d9b3e7a1c542
Revises: b8e5d1f3a6c9
Create Date: 2026-12-25 12:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d9b3e7a1c542"
down_revision: Union[str, Sequence[str], None] = "b8e5d1f3a6c9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

CLAIMED_BY_FK = "fk_guest_sessions_claimed_by_user_id"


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


def downgrade() -> None:
    # Without the columns a claimed session's token would work again: end it.
    op.execute(
        "UPDATE guest_sessions SET expires_at = now() WHERE claimed_at IS NOT NULL"
    )
    op.drop_constraint(CLAIMED_BY_FK, "guest_sessions", type_="foreignkey")
    op.drop_column("guest_sessions", "claimed_by_user_id")
    op.drop_column("guest_sessions", "claimed_at")
