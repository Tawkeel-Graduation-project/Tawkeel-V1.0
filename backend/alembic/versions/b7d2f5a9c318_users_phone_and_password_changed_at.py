"""users: phone and password_changed_at (SCRUM-565)

Revision ID: b7d2f5a9c318
Revises: e4a8c2f6b913
Create Date: 2026-12-18 18:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b7d2f5a9c318"
down_revision: Union[str, Sequence[str], None] = "e4a8c2f6b913"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Frozen copy of services.accounts.phone.PHONE_CHECK at this revision.
PHONE_CHECK = r"phone IS NULL OR phone ~ '^\+201[0125][0-9]{8}$'"


def upgrade() -> None:
    # An Egyptian mobile, always stored as +201XXXXXXXXX; never shown to the
    # other party (lawyers, notifications).
    op.add_column("users", sa.Column("phone", sa.String(16), nullable=True))
    # Tokens issued before this time stop working (get_current_user).
    op.add_column(
        "users",
        sa.Column("password_changed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_check_constraint("ck_users_phone", "users", PHONE_CHECK)


def downgrade() -> None:
    op.drop_constraint("ck_users_phone", "users", type_="check")
    op.drop_column("users", "password_changed_at")
    op.drop_column("users", "phone")
