"""credit_accounts.open_charges: questions charged and not settled (SCRUM-542)

Revision ID: e5a1c8d4b736
Revises: a3f6d8e1c742
Create Date: 2026-12-29 02:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e5a1c8d4b736"
down_revision: Union[str, Sequence[str], None] = "a3f6d8e1c742"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "credit_accounts",
        sa.Column(
            "open_charges",
            postgresql.JSONB(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("credit_accounts", "open_charges")
