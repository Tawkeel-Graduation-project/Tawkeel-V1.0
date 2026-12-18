"""Lawyer verification statuses and rejection reasons (SCRUM-548).

The database CHECKs on ``lawyer_profiles`` are built from these, so a new
value needs a migration too. ``verified`` stays what matching reads:
``verified`` is true exactly when the status is ``approved`` (a CHECK).
"""

from enum import StrEnum


class VerificationStatus(StrEnum):
    NOT_SUBMITTED = "not_submitted"
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class RejectionReason(StrEnum):
    UNREADABLE_DOCUMENT = "unreadable_document"
    MISMATCH_NAME = "mismatch_name"
    INVALID_BAR_CARD = "invalid_bar_card"
    SELFIE_MISMATCH = "selfie_mismatch"
    OTHER = "other"


REJECTION_NOTE_MAX = 500


def _in(column: str, values: type[StrEnum]) -> str:
    return "{} IN ({})".format(column, ", ".join(f"'{v.value}'" for v in values))


VERIFICATION_STATUS_CHECK = _in("verification_status", VerificationStatus)
REJECTION_REASON_CHECK = (
    f"rejection_reason_code IS NULL OR {_in('rejection_reason_code', RejectionReason)}"
)
# approved <=> verified; a rejection always has its reason.
VERIFIED_MATCHES_STATUS_CHECK = "verified = (verification_status = 'approved')"
REJECTED_HAS_REASON_CHECK = (
    "verification_status <> 'rejected' OR rejection_reason_code IS NOT NULL"
)
REJECTION_NOTE_CHECK = f"char_length(rejection_note) <= {REJECTION_NOTE_MAX}"
