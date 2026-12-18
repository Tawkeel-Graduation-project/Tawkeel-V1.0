"""credit_accounts and the append-only credit_ledger (SCRUM-542)

Revision ID: c9e4a7b2d615
Revises: b7d2f5a9c318
Create Date: 2026-12-18 21:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c9e4a7b2d615"
down_revision: Union[str, Sequence[str], None] = "b7d2f5a9c318"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Frozen copies of services.credits.types at this revision.
REASONS = ("monthly_grant", "guest_grant", "question", "refund", "admin_grant")
REASON_CHECK = "reason IN ({})".format(", ".join(f"'{r}'" for r in REASONS))
SUBJECT_CHECK = "num_nonnulls(user_id, guest_session_id) <= 1"

# Rows are never changed or deleted. The one exception: delete-my-data clears
# an admin's note (and nothing else) on the user's rows.
APPEND_ONLY = """
CREATE FUNCTION credit_ledger_append_only() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND OLD.note IS NOT NULL AND NEW.note IS NULL
       AND (NEW.id, NEW.account_id, NEW.delta, NEW.reason, NEW.balance_after,
            NEW.ref_type, NEW.ref_id, NEW.idempotency_key, NEW.created_at)
           IS NOT DISTINCT FROM
           (OLD.id, OLD.account_id, OLD.delta, OLD.reason, OLD.balance_after,
            OLD.ref_type, OLD.ref_id, OLD.idempotency_key, OLD.created_at)
    THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'credit_ledger is append-only';
END;
$$ LANGUAGE plpgsql
"""


def upgrade() -> None:
    op.create_table(
        "credit_accounts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("guest_session_id", sa.String(64), nullable=True),
        sa.Column("balance", sa.Integer(), nullable=False, server_default="0"),
        # The Cairo month (YYYY-MM) of the last monthly grant; null for guests.
        sa.Column("period", sa.String(7), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint("balance >= 0", name="ck_credit_accounts_balance"),
        sa.CheckConstraint(SUBJECT_CHECK, name="ck_credit_accounts_subject"),
        sa.UniqueConstraint("user_id", name="uq_credit_accounts_user_id"),
        sa.UniqueConstraint(
            "guest_session_id", name="uq_credit_accounts_guest_session_id"
        ),
    )
    op.create_table(
        "credit_ledger",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "account_id",
            sa.Uuid(),
            sa.ForeignKey("credit_accounts.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("delta", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(16), nullable=False),
        sa.Column("balance_after", sa.Integer(), nullable=False),
        sa.Column("ref_type", sa.String(32), nullable=True),
        sa.Column("ref_id", sa.Uuid(), nullable=True),
        sa.Column("idempotency_key", sa.String(80), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        # clock_timestamp(): rows of one transaction still sort in order.
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
        sa.CheckConstraint("delta <> 0", name="ck_credit_ledger_delta"),
        sa.CheckConstraint("balance_after >= 0", name="ck_credit_ledger_balance"),
        sa.CheckConstraint(REASON_CHECK, name="ck_credit_ledger_reason"),
        sa.CheckConstraint(
            "note IS NULL OR char_length(note) <= 500", name="ck_credit_ledger_note"
        ),
        sa.UniqueConstraint(
            "account_id", "idempotency_key", name="uq_credit_ledger_account_key"
        ),
    )
    op.create_index(
        "ix_credit_ledger_account_id_created_at",
        "credit_ledger",
        ["account_id", sa.text("created_at DESC"), sa.text("id DESC")],
    )
    op.execute(APPEND_ONLY)
    op.execute(
        "CREATE TRIGGER credit_ledger_no_change BEFORE UPDATE OR DELETE ON "
        "credit_ledger FOR EACH ROW EXECUTE FUNCTION credit_ledger_append_only()"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER credit_ledger_no_change ON credit_ledger")
    op.execute("DROP FUNCTION credit_ledger_append_only()")
    op.drop_index("ix_credit_ledger_account_id_created_at", table_name="credit_ledger")
    op.drop_table("credit_ledger")
    op.drop_table("credit_accounts")
