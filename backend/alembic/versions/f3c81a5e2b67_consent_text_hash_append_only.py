"""consents: text hash, lookup index, append-only

SCRUM-558: a consent row now stores the SHA-256 of the exact legal text the
user accepted (``document_sha256``; NULL for rows written before this), is
looked up by user and type on every protected request, and can never be
updated: a trigger rejects UPDATE. DELETE stays possible ("delete my data",
SCRUM-560).

Revision ID: f3c81a5e2b67
Revises: ef5718f9dcf4
Create Date: 2026-12-06 15:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f3c81a5e2b67"
down_revision: Union[str, Sequence[str], None] = "ef5718f9dcf4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "consents", sa.Column("document_sha256", sa.String(64), nullable=True)
    )
    op.create_index("ix_consents_user_id_type", "consents", ["user_id", "type"])
    op.execute(
        """
        CREATE FUNCTION consents_append_only() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'consents are append-only';
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        """
        CREATE TRIGGER consents_no_update BEFORE UPDATE ON consents
        FOR EACH ROW EXECUTE FUNCTION consents_append_only()
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER consents_no_update ON consents")
    op.execute("DROP FUNCTION consents_append_only()")
    op.drop_index("ix_consents_user_id_type", table_name="consents")
    op.drop_column("consents", "document_sha256")
