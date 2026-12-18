"""notifications: the request_lawyer_unavailable type (SCRUM-571)

Revision ID: b8e2c5f9a417
Revises: a3f6d8e1c742
Create Date: 2026-12-19 11:00:00.000000

"""

from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b8e2c5f9a417"
down_revision: Union[str, Sequence[str], None] = "a3f6d8e1c742"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Frozen copies of services.notifications.types at this revision.
OLD_TYPES = (
    "request_received",
    "request_accepted",
    "request_declined",
    "request_expired",
    "request_cancelled",
    "verification_approved",
    "verification_rejected",
)
NEW_TYPE = "request_lawyer_unavailable"


def _check(types: tuple[str, ...]) -> str:
    return "type IN ({})".format(", ".join(f"'{t}'" for t in types))


def upgrade() -> None:
    op.drop_constraint("ck_notifications_type", "notifications", type_="check")
    op.create_check_constraint(
        "ck_notifications_type", "notifications", _check((*OLD_TYPES, NEW_TYPE))
    )


def downgrade() -> None:
    # The older schema can't hold this type: those rows go.
    op.execute(f"DELETE FROM notifications WHERE type = '{NEW_TYPE}'")
    op.drop_constraint("ck_notifications_type", "notifications", type_="check")
    op.create_check_constraint(
        "ck_notifications_type", "notifications", _check(OLD_TYPES)
    )
