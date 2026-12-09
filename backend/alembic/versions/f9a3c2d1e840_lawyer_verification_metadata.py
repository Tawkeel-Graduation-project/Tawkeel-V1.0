"""add lawyer verification metadata columns (SCRUM-497)

Revision ID: f9a3c2d1e840
Revises: e2a9f6c3d814
Create Date: 2026-12-07 17:33:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "f9a3c2d1e840"
down_revision: Union[str, Sequence[str], None] = "e2a9f6c3d814"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "lawyer_profiles", sa.Column("verified_at", sa.DateTime(), nullable=True)
    )
    op.add_column("lawyer_profiles", sa.Column("verified_by", sa.Uuid(), nullable=True))
    op.add_column(
        "lawyer_profiles",
        sa.Column("bar_card_number", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("lawyer_profiles", "bar_card_number")
    op.drop_column("lawyer_profiles", "verified_by")
    op.drop_column("lawyer_profiles", "verified_at")
