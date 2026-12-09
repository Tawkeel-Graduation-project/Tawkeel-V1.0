"""availability_slots.weekday: 0 = Monday (was 0 = Sunday)

SCRUM-378: the availability API uses Python's ``date.weekday()`` numbering,
0 = Monday ... 6 = Sunday. Rows written before (only the demo seed used this
table) counted from Sunday, so each one moves to the same day in the new
numbering. No schema change.

Revision ID: a7d2e4c91b38
Revises: f3c81a5e2b67
Create Date: 2026-12-06 18:00:00.000000

"""

from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a7d2e4c91b38"
down_revision: Union[str, Sequence[str], None] = "f3c81a5e2b67"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Sunday 0 -> 6, Monday 1 -> 0, ..., Saturday 6 -> 5.
    op.execute("UPDATE availability_slots SET weekday = (weekday + 6) % 7")


def downgrade() -> None:
    op.execute("UPDATE availability_slots SET weekday = (weekday + 1) % 7")
