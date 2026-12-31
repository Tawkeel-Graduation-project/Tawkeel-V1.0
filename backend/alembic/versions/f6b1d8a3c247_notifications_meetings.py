"""notifications: the meeting_booked and meeting_cancelled types (SCRUM-381)

Revision ID: f6b1d8a3c247
Revises: e4a7c1d95b38
Create Date: 2026-12-31 12:00:00.000000

"""

from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f6b1d8a3c247"
down_revision: Union[str, Sequence[str], None] = "e4a7c1d95b38"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Frozen copies of services.notifications.types at this revision.
OLD_TYPES = (
    "request_received",
    "request_accepted",
    "request_declined",
    "request_expired",
    "request_cancelled",
    "request_lawyer_unavailable",
    "verification_approved",
    "verification_rejected",
)
NEW_TYPES = ("meeting_booked", "meeting_cancelled")


def _in(types: tuple[str, ...]) -> str:
    return "type IN ({})".format(", ".join(f"'{t}'" for t in types))


def _replace_check(types: tuple[str, ...]) -> None:
    op.drop_constraint("ck_notifications_type", "notifications", type_="check")
    op.create_check_constraint("ck_notifications_type", "notifications", _in(types))


def upgrade() -> None:
    _replace_check((*OLD_TYPES, *NEW_TYPES))


def downgrade() -> None:
    # The older schema can't hold these types: those rows go.
    op.execute(f"DELETE FROM notifications WHERE {_in(NEW_TYPES)}")
    _replace_check(OLD_TYPES)
