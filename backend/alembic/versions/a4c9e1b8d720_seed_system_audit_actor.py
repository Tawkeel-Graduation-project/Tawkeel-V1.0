"""seed system actor user for system-initiated audit events (SCRUM-483)

Revision ID: a4c9e1b8d720
Revises: 8c4e2f6a9d17
Create Date: 2026-12-10 02:15:00.000000

"""

from typing import Sequence, Union

from alembic import op

revision: str = "a4c9e1b8d720"
down_revision: Union[str, Sequence[str], None] = "8c4e2f6a9d17"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        INSERT INTO users (id, full_name, role, email, password_hash)
        VALUES (
            '00000000-0000-0000-0000-000000000000',
            NULL,
            'system',
            'system@tawkeel.internal',
            '!'
        )
        ON CONFLICT (id) DO NOTHING
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DELETE FROM users
        WHERE id = '00000000-0000-0000-0000-000000000000'
          AND role = 'system'
          AND NOT EXISTS (
              SELECT 1 FROM audit_events
              WHERE actor_id = '00000000-0000-0000-0000-000000000000'
          )
        """
    )
