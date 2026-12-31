"""Notification texts for SCRUM-571 without a database."""

import importlib.util
from pathlib import Path

import pytest
from services.lawyers.verification_states import RejectionReason
from services.notifications.templates import (
    REJECTION_LINES,
    TARGETS,
    TEMPLATES,
    NotificationError,
    render,
    validate_params,
)
from services.notifications.types import NotificationType as N
from services.notifications.types import TargetType

MIGRATION = next(
    (Path(__file__).parents[1] / "alembic" / "versions").glob("f6b1d8a3c247_*.py")
)


def test_every_rejection_code_has_a_line() -> None:
    assert set(REJECTION_LINES) == {r.value for r in RejectionReason}


@pytest.mark.parametrize("code", [r.value for r in RejectionReason])
def test_a_rejection_renders_its_code(code) -> None:
    text = render(N.VERIFICATION_REJECTED, "lawyer", params={"reason_code": code})
    assert REJECTION_LINES[code] in text


def test_a_rejection_without_a_known_code_is_the_plain_text() -> None:
    plain = TEMPLATES[(N.VERIFICATION_REJECTED, "lawyer")][1]
    assert render(N.VERIFICATION_REJECTED, "lawyer") == plain
    assert render(N.VERIFICATION_REJECTED, "lawyer", params={"reason_code": "x"}) == (
        plain
    )


def test_the_unavailable_text_names_nobody() -> None:
    text = render(N.REQUEST_LAWYER_UNAVAILABLE, "client", name="أ. منى")
    assert "منى" not in text
    assert TARGETS[N.REQUEST_LAWYER_UNAVAILABLE] == "request"


def test_the_migration_check_matches_the_types() -> None:
    spec = importlib.util.spec_from_file_location("m", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert {*module.OLD_TYPES, *module.NEW_TYPES} == {t.value for t in N}


# --- meetings (SCRUM-381, SCRUM-506) ----------------------------------------------


@pytest.mark.parametrize(
    ("kind", "role", "text"),
    [
        (N.MEETING_BOOKED, "lawyer", "تم حجز موعد معك من سارة علي."),
        (N.MEETING_CANCELLED, "lawyer", "تم إلغاء موعدك مع سارة علي."),
        (N.MEETING_CANCELLED, "client", "تم إلغاء موعدك مع سارة علي."),
    ],
)
def test_scrum_381_a_meeting_is_told_with_its_time_in_egypt(kind, role, text) -> None:
    winter = {"starts_at": "2027-01-11T08:00Z"}
    assert render(kind, role, "سارة علي", winter) == (
        f"{text} الموعد: الاثنين ١١ يناير ٢٠٢٧، ١٠:٠٠ ص."
    )
    # An hour later on the clock in summer; and 12:30 at night is the next day.
    summer = {"starts_at": "2027-07-11T21:30Z"}
    assert render(kind, role, None, summer).endswith(
        "الموعد: الاثنين ١٢ يوليو ٢٠٢٧، ١٢:٣٠ ص."
    )
    noon = {"starts_at": "2027-01-11T10:00Z"}
    assert render(kind, role, None, noon).endswith("١٢:٠٠ م.")


@pytest.mark.parametrize(
    "bad", ["غداً", "2027-01-11", "2027-01-11T08:00", "2027-13-11T08:00Z", 5, None]
)
def test_scrum_381_the_time_is_a_time_and_nothing_else(bad) -> None:
    with pytest.raises(NotificationError):
        validate_params(TargetType.REQUEST, {"starts_at": bad})
    # And it can't be put in an id's or a code's place.
    with pytest.raises(NotificationError):
        validate_params(TargetType.REQUEST, {"intake_id": "2027-01-11T08:00Z"})
