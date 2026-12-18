"""lawyer_profiles: verification review status, dates and rejection reason (SCRUM-548)

Revision ID: e4a8c2f6b913
Revises: d7e3b9f1c2a4
Create Date: 2026-12-18 14:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e4a8c2f6b913"
down_revision: Union[str, Sequence[str], None] = "d7e3b9f1c2a4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Frozen copies of services.lawyers.verification_states at this revision.
STATUSES = ("not_submitted", "pending", "approved", "rejected")
REASONS = (
    "unreadable_document",
    "mismatch_name",
    "invalid_bar_card",
    "selfie_mismatch",
    "other",
)
TABLE = "lawyer_profiles"
CHECKS = {
    "ck_lawyer_profiles_verification_status": "verification_status IN ({})".format(
        ", ".join(f"'{s}'" for s in STATUSES)
    ),
    "ck_lawyer_profiles_rejection_reason_code": (
        "rejection_reason_code IS NULL OR rejection_reason_code IN ({})".format(
            ", ".join(f"'{r}'" for r in REASONS)
        )
    ),
    "ck_lawyer_profiles_verified_status": (
        "verified = (verification_status = 'approved')"
    ),
    "ck_lawyer_profiles_rejected_reason": (
        "verification_status <> 'rejected' OR rejection_reason_code IS NOT NULL"
    ),
    "ck_lawyer_profiles_rejection_note": "char_length(rejection_note) <= 500",
}
INDEX = "ix_lawyer_profiles_pending_submitted_at"


def upgrade() -> None:
    op.add_column(
        TABLE,
        sa.Column(
            "verification_status",
            sa.String(16),
            server_default="not_submitted",
            nullable=False,
        ),
    )
    op.add_column(TABLE, sa.Column("submitted_at", sa.DateTime(timezone=True)))
    op.add_column(TABLE, sa.Column("decided_at", sa.DateTime(timezone=True)))
    op.add_column(TABLE, sa.Column("rejection_reason_code", sa.String(32)))
    op.add_column(TABLE, sa.Column("rejection_note", sa.Text()))
    # Lawyers verified before the review queue were approved by an admin then.
    op.execute(
        f"UPDATE {TABLE} SET verification_status = 'approved', "
        "decided_at = verified_at AT TIME ZONE 'UTC' WHERE verified"
    )
    for name, condition in CHECKS.items():
        op.create_check_constraint(name, TABLE, condition)
    op.create_index(
        INDEX,
        TABLE,
        ["submitted_at"],
        postgresql_where=sa.text("verification_status = 'pending'"),
    )


def downgrade() -> None:
    # Pending and rejected reviews are lost; ``verified`` is unchanged.
    op.drop_index(INDEX, table_name=TABLE)
    for name in CHECKS:
        op.drop_constraint(name, TABLE, type_="check")
    for column in (
        "rejection_note",
        "rejection_reason_code",
        "decided_at",
        "submitted_at",
        "verification_status",
    ):
        op.drop_column(TABLE, column)
