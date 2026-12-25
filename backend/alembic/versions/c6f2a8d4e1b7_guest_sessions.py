"""guest sessions; conversations owned by a user or a guest session (SCRUM-538)

guest_sessions stores only token hashes and no IP. conversations.user_id becomes
nullable, with guest_session_id (ON DELETE CASCADE) and a check that exactly one
owner is set. messages.conversation_id gets ON DELETE CASCADE so deleting a
guest session removes its conversations and their messages.

Revision ID: c6f2a8d4e1b7
Revises: b7d2f5a9c318
Create Date: 2026-12-17 12:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c6f2a8d4e1b7"
# SCRUM-562 (b8e5d1f3a6c9, not merged yet) still revises 3f9a1c7e5b42: whichever
# merges second moves its down_revision onto the other so there is one head.
down_revision: Union[str, Sequence[str], None] = "b7d2f5a9c318"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

MESSAGES_FK = "messages_conversation_id_fkey"
GUEST_FK = "fk_conversations_guest_session_id"
ONE_OWNER = "ck_conversations_one_owner"


def upgrade() -> None:
    op.create_table(
        "guest_sessions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("device_hash", sa.String(64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "last_active_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("notice_version", sa.String(64), nullable=True),
        sa.Column("notice_sha256", sa.String(64), nullable=True),
        sa.Column("notice_accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("token_hash", name="uq_guest_sessions_token_hash"),
    )
    # SCRUM-541 finds idle and expired sessions with these.
    op.create_index(
        "ix_guest_sessions_last_active_at", "guest_sessions", ["last_active_at"]
    )
    op.create_index("ix_guest_sessions_expires_at", "guest_sessions", ["expires_at"])

    op.alter_column("conversations", "user_id", existing_type=sa.Uuid(), nullable=True)
    op.add_column(
        "conversations", sa.Column("guest_session_id", sa.Uuid(), nullable=True)
    )
    op.create_foreign_key(
        GUEST_FK,
        "conversations",
        "guest_sessions",
        ["guest_session_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index(
        "ix_conversations_guest_session_id", "conversations", ["guest_session_id"]
    )
    op.create_check_constraint(
        ONE_OWNER, "conversations", "(user_id IS NULL) <> (guest_session_id IS NULL)"
    )

    op.drop_constraint(MESSAGES_FK, "messages", type_="foreignkey")
    op.create_foreign_key(
        MESSAGES_FK,
        "messages",
        "conversations",
        ["conversation_id"],
        ["id"],
        ondelete="CASCADE",
    )


def downgrade() -> None:
    op.drop_constraint(MESSAGES_FK, "messages", type_="foreignkey")
    op.create_foreign_key(
        MESSAGES_FK, "messages", "conversations", ["conversation_id"], ["id"]
    )
    # Guest conversations have no user to fall back to: remove them first.
    op.execute(
        "DELETE FROM messages WHERE conversation_id IN "
        "(SELECT id FROM conversations WHERE guest_session_id IS NOT NULL)"
    )
    op.execute(
        "DELETE FROM redaction_placeholders WHERE scope_type = 'conversation' "
        "AND scope_id IN "
        "(SELECT id FROM conversations WHERE guest_session_id IS NOT NULL)"
    )
    op.execute("DELETE FROM conversations WHERE guest_session_id IS NOT NULL")
    op.drop_constraint(ONE_OWNER, "conversations", type_="check")
    op.drop_index("ix_conversations_guest_session_id", table_name="conversations")
    op.drop_constraint(GUEST_FK, "conversations", type_="foreignkey")
    op.drop_column("conversations", "guest_session_id")
    op.alter_column("conversations", "user_id", existing_type=sa.Uuid(), nullable=False)
    op.drop_index("ix_guest_sessions_expires_at", table_name="guest_sessions")
    op.drop_index("ix_guest_sessions_last_active_at", table_name="guest_sessions")
    op.drop_table("guest_sessions")
