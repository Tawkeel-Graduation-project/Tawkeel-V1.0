"""lawyer_profiles.rating: 1.0-5.0, used to rank lawyer matches (SCRUM-352)

Revision ID: 3f9a1c7e5b42
Revises: a4c9e1b8d720
Create Date: 2026-12-10 18:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3f9a1c7e5b42"
down_revision: Union[str, Sequence[str], None] = "a4c9e1b8d720"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

CHECK = "ck_lawyer_profiles_rating"


def upgrade() -> None:
    # Nullable, and NULL until reviews exist (SCRUM-579 computes it); only the
    # seed sets demo values. Unrated lawyers are listed after rated ones.
    op.add_column(
        "lawyer_profiles", sa.Column("rating", sa.Numeric(2, 1), nullable=True)
    )
    op.create_check_constraint(
        CHECK, "lawyer_profiles", "rating IS NULL OR rating BETWEEN 1 AND 5"
    )


def downgrade() -> None:
    op.drop_constraint(CHECK, "lawyer_profiles", type_="check")
    op.drop_column("lawyer_profiles", "rating")
