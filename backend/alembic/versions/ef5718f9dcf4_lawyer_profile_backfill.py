"""lawyer profile backfill: an empty profile for every lawyer without one

SCRUM-350: registering as a lawyer now creates an empty, unverified profile in
the same transaction. This gives existing lawyer accounts the same. No schema
change: every profile column already exists.

Downgrade removes only profiles that are still empty (no niches, city, fees,
experience or bio), unverified and not referenced by a request, case or
availability row; a profile with any data is kept.

Revision ID: ef5718f9dcf4
Revises: d5a1c9e7b203
Create Date: 2026-12-06 12:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "ef5718f9dcf4"
down_revision: Union[str, Sequence[str], None] = "d5a1c9e7b203"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create an empty, unverified profile for each lawyer user without one."""
    op.execute(
        sa.text(
            """
            INSERT INTO lawyer_profiles (id, user_id, verified)
            SELECT gen_random_uuid(), u.id, false
            FROM users u
            WHERE u.role = 'lawyer'
              AND NOT EXISTS (
                  SELECT 1 FROM lawyer_profiles p WHERE p.user_id = u.id
              )
            """
        )
    )


def downgrade() -> None:
    """Delete the profiles that are still empty and unused; keep the rest."""
    op.execute(
        sa.text(
            """
            DELETE FROM lawyer_profiles p
            WHERE NOT p.verified
              AND (p.niches IS NULL OR cardinality(p.niches) = 0)
              AND p.city IS NULL
              AND p.fee_min IS NULL
              AND p.fee_max IS NULL
              AND p.years_experience IS NULL
              AND p.bio IS NULL
              AND NOT EXISTS (SELECT 1 FROM requests r WHERE r.lawyer_id = p.id)
              AND NOT EXISTS (SELECT 1 FROM cases c WHERE c.lawyer_id = p.id)
              AND NOT EXISTS (
                  SELECT 1 FROM availability_slots s WHERE s.lawyer_id = p.id
              )
              AND NOT EXISTS (
                  SELECT 1 FROM availability_blocks b WHERE b.lawyer_id = p.id
              )
            """
        )
    )
