"""The fixed notification types and target types (SCRUM-570).

The database CHECKs on ``notifications.type`` and ``notifications.target_type``
are built from these, so a new type needs a migration as well.
"""

from enum import StrEnum


class NotificationType(StrEnum):
    REQUEST_RECEIVED = "request_received"  # to the lawyer: a new request
    REQUEST_ACCEPTED = "request_accepted"  # to the client
    REQUEST_DECLINED = "request_declined"  # to the client
    REQUEST_EXPIRED = "request_expired"  # to the client and the lawyer
    REQUEST_CANCELLED = "request_cancelled"  # to the lawyer: the client cancelled
    # To the client: the platform declined it, the lawyer is no longer
    # available (unverified, or deleted their data) (SCRUM-571).
    REQUEST_LAWYER_UNAVAILABLE = "request_lawyer_unavailable"
    VERIFICATION_APPROVED = "verification_approved"  # to the lawyer
    VERIFICATION_REJECTED = "verification_rejected"  # to the lawyer
    # Booking (SCRUM-381, not built): add the meeting types here, with their
    # templates, a migration for the CHECK, and a notify() call in the same
    # transaction as the booking change. See docs/notifications.md.


class TargetType(StrEnum):
    REQUEST = "request"
    CASE = "case"
    INTAKE = "intake"
    VERIFICATION = "verification"
    PROFILE = "profile"


def _in(column: str, values: type[StrEnum]) -> str:
    return "{} IN ({})".format(column, ", ".join(f"'{v.value}'" for v in values))


NOTIFICATION_TYPE_CHECK = _in("type", NotificationType)
NOTIFICATION_TARGET_TYPE_CHECK = _in("target_type", TargetType)
