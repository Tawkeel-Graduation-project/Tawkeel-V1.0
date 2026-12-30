"""Notification texts for SCRUM-571 without a database."""

import importlib.util
from pathlib import Path

import pytest
from services.lawyers.verification_states import RejectionReason
from services.notifications.templates import (
    REJECTION_LINES,
    TARGETS,
    TEMPLATES,
    render,
)
from services.notifications.types import NotificationType as N

MIGRATION = next(
    (Path(__file__).parents[1] / "alembic" / "versions").glob("b8e2c5f9a417_*.py")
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
    assert {*module.OLD_TYPES, module.NEW_TYPE} == {t.value for t in N}
