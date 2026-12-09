"""llm_usage.purpose may be 'eval' (offline evaluation runs, SCRUM-429)

Revision ID: 8c4e2f6a9d17
Revises: 5b7d3e9a1c20
Create Date: 2026-12-10 15:00:00.000000

"""

from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "8c4e2f6a9d17"
down_revision: Union[str, Sequence[str], None] = "5b7d3e9a1c20"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NAME = "ck_llm_usage_purpose"
WITH_EVAL = "purpose IN ('chat', 'intake', 'case_summary', 'trial', 'eval', 'other')"
WITHOUT_EVAL = "purpose IN ('chat', 'intake', 'case_summary', 'trial', 'other')"


def upgrade() -> None:
    op.drop_constraint(NAME, "llm_usage", type_="check")
    op.create_check_constraint(NAME, "llm_usage", WITH_EVAL)


def downgrade() -> None:
    # Spend stays counted: eval rows become 'other'.
    op.execute("UPDATE llm_usage SET purpose = 'other' WHERE purpose = 'eval'")
    op.drop_constraint(NAME, "llm_usage", type_="check")
    op.create_check_constraint(NAME, "llm_usage", WITHOUT_EVAL)
