"""Fixed Arabic texts and params rules for every notification type (SCRUM-570).

Text is rendered on the server from a template; nothing a user typed goes in,
except the other party's display name, and only when the receiver may already
see it (decided in ``services.notifications.service``). Params hold ids and
statuses only, never text.
"""

from __future__ import annotations

import re
import uuid

from services.notifications.types import NotificationType, TargetType

T = NotificationType

# (type, receiver role) -> (text with the other party's name, text without).
# None as the first item: this text never shows a name.
TEMPLATES: dict[tuple[NotificationType, str], tuple[str | None, str]] = {
    (T.REQUEST_RECEIVED, "lawyer"): (
        "وصلك طلب استشارة جديد من {name}. راجع ملخص القضية ورُدّ عليه.",
        "وصلك طلب استشارة جديد. راجع ملخص القضية ورُدّ عليه.",
    ),
    (T.REQUEST_ACCEPTED, "client"): (
        "تم قبول طلبك من {name}.",
        "تم قبول طلبك من المحامي.",
    ),
    (T.REQUEST_DECLINED, "client"): (
        "لم يُقبل طلبك لدى {name}. يمكنك اختيار محامٍ آخر.",
        "لم يُقبل طلبك. يمكنك اختيار محامٍ آخر.",
    ),
    (T.REQUEST_EXPIRED, "client"): (
        "انتهت مهلة الرد على طلبك لدى {name}. يمكنك اختيار محامٍ آخر.",
        "انتهت مهلة الرد على طلبك. يمكنك اختيار محامٍ آخر.",
    ),
    (T.REQUEST_EXPIRED, "lawyer"): (
        "انتهت مهلة الرد على طلب الاستشارة من {name}.",
        "انتهت مهلة الرد على طلب استشارة.",
    ),
    (T.REQUEST_CANCELLED, "lawyer"): (
        "تم إلغاء طلب الاستشارة من {name}.",
        "تم إلغاء طلب استشارة من قِبل العميل.",
    ),
    (T.REQUEST_LAWYER_UNAVAILABLE, "client"): (
        None,
        "المحامي الذي أرسلت له طلبك لم يعد متاحاً. اختر محامياً آخر لطلبك.",
    ),
    (T.VERIFICATION_APPROVED, "lawyer"): (
        None,
        "تم التحقق من حسابك، وأصبح ملفك ظاهراً للعملاء.",
    ),
    (T.VERIFICATION_REJECTED, "lawyer"): (
        None,
        "لم يكتمل التحقق من حسابك. راجع ملفك وبيانات التحقق.",
    ),
}

# What each type points at.
TARGETS: dict[NotificationType, TargetType] = {
    T.REQUEST_RECEIVED: TargetType.REQUEST,
    T.REQUEST_ACCEPTED: TargetType.REQUEST,
    T.REQUEST_DECLINED: TargetType.REQUEST,
    T.REQUEST_EXPIRED: TargetType.REQUEST,
    T.REQUEST_CANCELLED: TargetType.REQUEST,
    T.REQUEST_LAWYER_UNAVAILABLE: TargetType.REQUEST,
    T.VERIFICATION_APPROVED: TargetType.VERIFICATION,
    T.VERIFICATION_REJECTED: TargetType.VERIFICATION,
}

# Params a type may carry. Request types get ``intake_id`` from the request row
# (the client's request page is /client/requests/{intake_id}).
PARAMS: dict[TargetType, frozenset[str]] = {
    TargetType.REQUEST: frozenset({"intake_id"}),
    TargetType.CASE: frozenset(),
    TargetType.INTAKE: frozenset(),
    # verification_rejected: the reason code only, never the admin's note.
    TargetType.VERIFICATION: frozenset({"reason_code"}),
    TargetType.PROFILE: frozenset(),
}

MAX_NAME = 60
# Bidi overrides and isolates: a name must not reorder the text around it.
_BIDI_CONTROLS = re.compile("[‪-‮⁦-⁩]")
_TOKEN = re.compile(r"^[a-z][a-z_]{0,31}$")  # a status or a code, never text


class NotificationError(ValueError):
    """A notification that must not be written (wrong type, receiver or params)."""


def _valid_value(value: object) -> bool:
    if isinstance(value, bool):
        return True
    if isinstance(value, int):
        return abs(value) < 10**9
    if not isinstance(value, str):
        return False
    try:
        uuid.UUID(value)
        return True
    except ValueError:
        return bool(_TOKEN.match(value))


def validate_params(target_type: TargetType, params: dict) -> dict:
    """The params as stored, or NotificationError. Keys must be allowed for the
    target; values are ids (UUID strings), short codes, numbers or booleans."""
    if not isinstance(params, dict):
        raise NotificationError("params must be an object")
    unknown = set(params) - PARAMS[target_type]
    if unknown:
        raise NotificationError(f"params not allowed: {sorted(unknown)}")
    for key, value in params.items():
        if not _valid_value(value):
            raise NotificationError(f"param {key!r} must be an id or a code")
    return dict(params)


def clean_name(name: str | None) -> str | None:
    """A display name fit for the text, or None."""
    if not name:
        return None
    cleaned = " ".join(_BIDI_CONTROLS.sub("", name).split())[:MAX_NAME].strip()
    return cleaned or None


# verification_rejected: one short line per reason code (the admin's note is
# shown on the verification page only, never in a notification).
REJECTION_LINES: dict[str, str] = {
    "unreadable_document": "صورة أحد المستندات غير واضحة.",
    "mismatch_name": "الاسم في المستندات لا يطابق الاسم في ملفك.",
    "invalid_bar_card": "تعذّر التحقق من كارنيه النقابة.",
    "selfie_mismatch": "الصورة الشخصية لا تطابق صورة البطاقة.",
    "other": "راجع ملاحظة المراجعة في صفحة التحقق.",
}
REJECTED_WITH_REASON = (
    "لم يكتمل التحقق من حسابك. {line} عدّل ما يلزم وأعد إرسال طلب التحقق."
)


def render(
    type_: NotificationType,
    role: str,
    name: str | None = None,
    params: dict | None = None,
) -> str:
    """The Arabic text for this type and receiver. ``name`` is used only if the
    template has a place for it; ``params`` only for a rejection's code."""
    try:
        with_name, plain = TEMPLATES[(type_, role)]
    except KeyError:
        raise NotificationError(f"{type_} is not sent to a {role}") from None
    if type_ is T.VERIFICATION_REJECTED:
        line = REJECTION_LINES.get((params or {}).get("reason_code"))
        return REJECTED_WITH_REASON.format(line=line) if line else plain
    name = clean_name(name)
    if with_name and name:
        return with_name.format(name=name)
    return plain
