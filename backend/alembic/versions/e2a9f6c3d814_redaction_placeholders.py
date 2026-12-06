"""redaction_placeholders

SCRUM-532: the placeholder mapping of each conversation or case ("[شخص_1]" ->
the client's name), so the same value gets the same placeholder in every turn
and the model's reply can be restored (SCRUM-533).

Revision ID: e2a9f6c3d814
Revises: c41b7e9d2a56
Create Date: 2026-12-07 12:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e2a9f6c3d814"
down_revision: Union[str, Sequence[str], None] = "c41b7e9d2a56"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "redaction_placeholders",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("scope_type", sa.String(length=16), nullable=False),
        sa.Column("scope_id", sa.Uuid(), nullable=False),
        sa.Column("entity_type", sa.String(length=32), nullable=False),
        sa.Column("placeholder", sa.String(length=64), nullable=False),
        sa.Column("original_value", sa.Text(), nullable=False),
        sa.Column("lookup_key", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "scope_type IN ('conversation', 'case')",
            name="ck_redaction_placeholders_scope_type",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "scope_type",
            "scope_id",
            "placeholder",
            name="uq_redaction_placeholders_placeholder",
        ),
        sa.UniqueConstraint(
            "scope_type",
            "scope_id",
            "entity_type",
            "lookup_key",
            name="uq_redaction_placeholders_value",
        ),
    )


def downgrade() -> None:
    op.drop_table("redaction_placeholders")
