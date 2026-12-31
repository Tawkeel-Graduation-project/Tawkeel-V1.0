"""Fixed Arabic texts and params rules for every notification type (SCRUM-570).

Text is rendered on the server from a template; nothing a user typed goes in,
except the other party's display name, and only when the receiver may already
see it (decided in ``services.notifications.service``). Params hold ids,
statuses and a meeting's time only, never text.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

from services.availability.slots import TIMEZONE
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
    # Followed by MEETING_TIME.
    (T.MEETING_BOOKED, "lawyer"): (
        "تم حجز موعد معك من {name}.",
        "تم حجز موعد جديد معك.",
    ),
    (T.MEETING_CANCELLED, "lawyer"): (
        "تم إلغاء موعدك مع {name}.",
        "تم إلغاء أحد مواعيدك.",
    ),
    (T.MEETING_CANCELLED, "client"): (
        "تم إلغاء موعدك مع {name}.",
        "تم إلغاء موعدك مع المحامي.",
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
    T.MEETING_BOOKED: TargetType.REQUEST,
    T.MEETING_CANCELLED: TargetType.REQUEST,
}

# Params a type may carry. Request types get ``intake_id`` from the request row
# (the client's request page is /client/requests/{intake_id}).
# Meeting types also carry ``starts_at`` (``meeting_time_param``).
PARAMS: dict[TargetType, frozenset[str]] = {
    TargetType.REQUEST: frozenset({"intake_id", "starts_at"}),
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


_UTC_MINUTE = "%Y-%m-%dT%H:%MZ"


class NotificationError(ValueError):
    """A notification that must not be written (wrong type, receiver or params)."""


def meeting_time_param(starts_at: datetime) -> str:
    """A meeting's start (naive UTC, as stored) as the ``starts_at`` param."""
    return starts_at.strftime(_UTC_MINUTE)


def _parse_time(value: object) -> datetime | None:
    """The aware UTC time of a ``starts_at`` param; None if it isn't one."""
    try:
        parsed = datetime.strptime(value, _UTC_MINUTE)
    except (TypeError, ValueError):
        return None
    return parsed.replace(tzinfo=ZoneInfo("UTC"))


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
    target; values are ids (UUID strings), short codes, numbers or booleans,
    and ``starts_at`` is a time."""
    if not isinstance(params, dict):
        raise NotificationError("params must be an object")
    unknown = set(params) - PARAMS[target_type]
    if unknown:
        raise NotificationError(f"params not allowed: {sorted(unknown)}")
    for key, value in params.items():
        if key == "starts_at":
            if _parse_time(value) is None:
                raise NotificationError("param 'starts_at' must be a UTC minute")
        elif not _valid_value(value):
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


# meeting_*: the time in Egypt, with the digits the app's dates use.
MEETING_TIME = " الموعد: {weekday} {day} {month} {year}، {hour}:{minute} {half}."
_WEEKDAYS = "الاثنين الثلاثاء الأربعاء الخميس الجمعة السبت الأحد".split()
_MONTHS = (
    "يناير فبراير مارس أبريل مايو يونيو يوليو أغسطس سبتمبر أكتوبر نوفمبر ديسمبر"
).split()
_DIGITS = str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")


def _meeting_time(params: dict | None) -> str:
    starts_at = _parse_time((params or {}).get("starts_at"))
    if starts_at is None:
        return ""
    local = starts_at.astimezone(ZoneInfo(TIMEZONE))
    return MEETING_TIME.format(
        weekday=_WEEKDAYS[local.weekday()],
        day=local.day,
        month=_MONTHS[local.month - 1],
        year=local.year,
        hour=local.hour % 12 or 12,
        minute=f"{local.minute:02}",
        half="ص" if local.hour < 12 else "م",
    ).translate(_DIGITS)


def render(
    type_: NotificationType,
    role: str,
    name: str | None = None,
    params: dict | None = None,
) -> str:
    """The Arabic text for this type and receiver. ``name`` is used only if the
    template has a place for it; ``params`` only for a rejection's code and a
    meeting's time."""
    try:
        with_name, plain = TEMPLATES[(type_, role)]
    except KeyError:
        raise NotificationError(f"{type_} is not sent to a {role}") from None
    if type_ is T.VERIFICATION_REJECTED:
        line = REJECTION_LINES.get((params or {}).get("reason_code"))
        return REJECTED_WITH_REASON.format(line=line) if line else plain
    name = clean_name(name)
    text = with_name.format(name=name) if with_name and name else plain
    return text + _meeting_time(params)
