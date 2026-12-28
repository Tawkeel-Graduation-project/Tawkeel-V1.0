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

# Requests sent to a lawyer unverified (or deleted) before this change stayed
# ``sent``: the lawyer can't accept them and the client can't send the intake
# elsewhere. Decline them as an unverify now does, audited as the system.
BACKFILL = sa.text(
    """
    WITH stuck AS (
        UPDATE requests r
        SET status = 'declined', declined_by_system = true,
            decline_reason = NULL, responded_at = now()
        FROM lawyer_profiles lp JOIN users u ON u.id = lp.user_id
        WHERE r.lawyer_id = lp.id AND r.status = 'sent'
          AND (NOT lp.verified OR u.deleted_at IS NOT NULL)
        RETURNING r.id
    )
    INSERT INTO audit_events (id, actor_id, request_id, action, before, after)
    SELECT gen_random_uuid(), '00000000-0000-0000-0000-000000000000'::uuid, id,
           'request.declined', '{"status": "sent"}'::jsonb,
           '{"status": "declined", "reason_given": false, "system": true}'::jsonb
    FROM stuck
    """
)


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
    op.execute(BACKFILL)


def downgrade() -> None:
    # The backfilled declines stay declined: they can't be told apart once
    # the column is gone, and re-sending them would surprise the lawyer.
    op.drop_column("requests", "declined_by_system")
