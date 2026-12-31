"""Credit ledger reasons and their database CHECKs (SCRUM-542)."""

from enum import StrEnum


class CreditReason(StrEnum):
    MONTHLY_GRANT = "monthly_grant"  # an account's month: up to the allowance
    GUEST_GRANT = "guest_grant"  # once per guest session
    QUESTION = "question"  # one legal-chat question (-1)
    REFUND = "refund"  # the question got no answer (+1)
    ADMIN_GRANT = "admin_grant"


NOTE_MAX = 500
GUEST_ID_MAX = 64  # as llm_usage.guest_session_id: the guest token's ``sub``

REASON_CHECK = "reason IN ({})".format(", ".join(f"'{r.value}'" for r in CreditReason))
# Both null: the user deleted their data (the rows stay for accounting).
SUBJECT_CHECK = "num_nonnulls(user_id, guest_session_id) <= 1"
