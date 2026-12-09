"""users.deleted_at; consents may lose a deleted request's id

SCRUM-560 ("delete my data"): a deleted user stays as an anonymized tombstone
row with ``deleted_at`` set. Their requests are deleted, so the append-only
trigger on consents now allows exactly one change: ``request_id`` set to NULL
with every other column unchanged (the consent stays as proof, unlinked).

Revision ID: 5b7d3e9a1c20
Revises: f9a3c2d1e840
Create Date: 2026-12-10 12:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "5b7d3e9a1c20"
down_revision: Union[str, Sequence[str], None] = "f9a3c2d1e840"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

APPEND_ONLY = """
CREATE OR REPLACE FUNCTION consents_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'consents are append-only';
END;
$$ LANGUAGE plpgsql
"""

APPEND_ONLY_EXCEPT_UNLINK = """
CREATE OR REPLACE FUNCTION consents_append_only() RETURNS trigger AS $$
BEGIN
    -- SCRUM-560: the consent's request was deleted with the user's data.
    IF OLD.request_id IS NOT NULL AND NEW.request_id IS NULL
       AND (to_jsonb(NEW) - 'request_id') = (to_jsonb(OLD) - 'request_id') THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'consents are append-only';
END;
$$ LANGUAGE plpgsql
"""


def upgrade() -> None:
    op.add_column("users", sa.Column("deleted_at", sa.DateTime(), nullable=True))
    op.execute(APPEND_ONLY_EXCEPT_UNLINK)


def downgrade() -> None:
    op.execute(APPEND_ONLY)
    op.drop_column("users", "deleted_at")
