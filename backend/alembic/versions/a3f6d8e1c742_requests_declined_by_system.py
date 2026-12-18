"""requests.declined_by_system (SCRUM-550)

Revision ID: a3f6d8e1c742
Revises: c9e4a7b2d615
Create Date: 2026-12-19 09:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a3f6d8e1c742"
down_revision: Union[str, Sequence[str], None] = "c9e4a7b2d615"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # True when the platform declined the request because the lawyer stopped
    # being available (unverified, or deleted their data), not the lawyer.
    op.add_column(
        "requests",
        sa.Column(
            "declined_by_system",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    op.drop_column("requests", "declined_by_system")
