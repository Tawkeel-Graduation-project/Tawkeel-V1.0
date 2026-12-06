"""llm_usage ledger and llm_budget_alerts

SCRUM-484: one row per provider call (tokens, cost in USD micros, purpose,
user or guest session), indexed for monthly and per-day totals; and one row
per budget alert (month, threshold) so each alert fires once.

Revision ID: c41b7e9d2a56
Revises: a7d2e4c91b38
Create Date: 2026-12-06 21:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c41b7e9d2a56"
down_revision: Union[str, Sequence[str], None] = "a7d2e4c91b38"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "llm_usage",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=True),
        sa.Column("guest_session_id", sa.String(length=64), nullable=True),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("model", sa.String(length=100), nullable=False),
        sa.Column("purpose", sa.String(length=20), nullable=False),
        sa.Column("prompt_tokens", sa.Integer(), nullable=False),
        sa.Column("completion_tokens", sa.Integer(), nullable=False),
        sa.Column("total_tokens", sa.Integer(), nullable=False),
        sa.Column("cost_usd_micros", sa.BigInteger(), nullable=False),
        sa.Column("estimated", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("outcome", sa.String(length=8), server_default="ok", nullable=False),
        sa.Column(
            "created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "purpose IN ('chat', 'intake', 'case_summary', 'trial', 'other')",
            name="ck_llm_usage_purpose",
        ),
        sa.CheckConstraint(
            "outcome IN ('ok', 'error', 'cut')", name="ck_llm_usage_outcome"
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_llm_usage_created_at", "llm_usage", ["created_at"])
    op.create_index(
        "ix_llm_usage_user_id_created_at", "llm_usage", ["user_id", "created_at"]
    )
    op.create_index(
        "ix_llm_usage_guest_session_id_created_at",
        "llm_usage",
        ["guest_session_id", "created_at"],
        postgresql_where=sa.text("guest_session_id IS NOT NULL"),
    )
    op.create_table(
        "llm_budget_alerts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("month", sa.String(length=7), nullable=False),
        sa.Column("threshold", sa.Integer(), nullable=False),
        sa.Column("spend_usd_micros", sa.BigInteger(), nullable=False),
        sa.Column("budget_usd_micros", sa.BigInteger(), nullable=False),
        sa.Column(
            "fired_at", sa.DateTime(), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("month", "threshold", name="uq_llm_budget_alerts_month"),
    )


def downgrade() -> None:
    op.drop_table("llm_budget_alerts")
    op.drop_index("ix_llm_usage_guest_session_id_created_at", table_name="llm_usage")
    op.drop_index("ix_llm_usage_user_id_created_at", table_name="llm_usage")
    op.drop_index("ix_llm_usage_created_at", table_name="llm_usage")
    op.drop_table("llm_usage")
