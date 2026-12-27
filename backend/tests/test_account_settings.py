"""Account settings without a database (SCRUM-565): phone formats, the name
rules, unknown fields, the token claim, who sees ``phone`` and 401s."""

from datetime import UTC, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from services.accounts.phone import normalize_phone

from app.account.schemas import ChangePasswordRequest, UpdateAccountRequest
from app.auth.security import create_access_token, decode_access_token, password_stamp
from app.main import app

client = TestClient(app)


@pytest.mark.parametrize(
    ("raw", "stored"),
    [
        ("01012345678", "+201012345678"),
        ("01112345678", "+201112345678"),
        ("01212345678", "+201212345678"),
        ("01512345678", "+201512345678"),
        ("+201012345678", "+201012345678"),
        ("00201012345678", "+201012345678"),
        (" 010 1234 5678 ", "+201012345678"),
        ("010-1234-5678", "+201012345678"),
        ("٠١٠١٢٣٤٥٦٧٨", "+201012345678"),  # Arabic-Indic digits
        ("۰۱۰۱۲۳۴۵۶۷۸", "+201012345678"),  # Eastern Arabic-Indic digits
    ],
)
def test_egyptian_mobiles_are_normalized(raw, stored) -> None:
    assert normalize_phone(raw) == stored
    assert UpdateAccountRequest(phone=raw).phone == stored


@pytest.mark.parametrize(
    "raw",
    [
        "01312345678",  # no such prefix
        "0101234567",  # one digit short
        "010123456789",  # one digit long
        "+2001012345678",
        "+201312345678",
        "0201012345678",
        "1012345678",
        "0225551234",  # a Cairo landline
        "+441012345678",
        "phone",
        "01012345678\x00",
        "(010) 1234 5678",
    ],
)
def test_other_numbers_are_rejected(raw) -> None:
    with pytest.raises(ValueError):
        normalize_phone(raw)
    with pytest.raises(ValidationError):
        UpdateAccountRequest(phone=raw)


def test_phone_can_be_cleared_and_must_be_text() -> None:
    assert UpdateAccountRequest(phone=None).phone is None
    assert UpdateAccountRequest(phone="  ").phone is None
    assert UpdateAccountRequest(phone="").model_dump(exclude_unset=True) == {
        "phone": None
    }
    with pytest.raises(ValidationError):
        UpdateAccountRequest(phone=1012345678)


@pytest.mark.parametrize(
    ("raw", "ok"),
    [
        ("  سارة  ", "سارة"),
        ("Sa", "Sa"),
        ("س" * 200, "س" * 200),
    ],
)
def test_name_rules(raw, ok) -> None:
    assert UpdateAccountRequest(full_name=raw).full_name == ok


@pytest.mark.parametrize("raw", [None, "", " ", "س", "س" * 201, "سارة\nأحمد", "a\x00b"])
def test_bad_names_are_rejected(raw) -> None:
    with pytest.raises(ValidationError):
        UpdateAccountRequest(full_name=raw)


def test_unknown_fields_are_rejected() -> None:
    for extra in ({"email": "x@example.com"}, {"role": "admin"}, {"id": "x"}):
        with pytest.raises(ValidationError):
            UpdateAccountRequest(**extra)
    with pytest.raises(ValidationError):
        ChangePasswordRequest(
            current_password="a", new_password="long-enough", extra="x"
        )
    with pytest.raises(ValidationError):
        ChangePasswordRequest(current_password="a", new_password="short")
    with pytest.raises(ValidationError):
        ChangePasswordRequest(current_password="a", new_password="x" * 129)


def test_password_stamp_is_exact_and_ignores_the_time_zone_form() -> None:
    changed = datetime(2026, 12, 18, 10, 0, 0, 123456, tzinfo=UTC)
    assert password_stamp(None) is None
    assert password_stamp(changed) == password_stamp(changed.replace(tzinfo=None))
    cairo = changed.astimezone(timezone(timedelta(hours=2)))
    assert password_stamp(cairo) == password_stamp(changed)
    # Same second, one microsecond apart: different stamps.
    assert password_stamp(changed) != password_stamp(
        changed + timedelta(microseconds=1)
    )


def test_tokens_carry_the_stamp_only_after_a_change() -> None:
    assert "pwc" not in decode_access_token(create_access_token("u"))
    changed = datetime(2026, 12, 18, tzinfo=UTC)
    claims = decode_access_token(create_access_token("u", password_changed_at=changed))
    assert claims["pwc"] == password_stamp(changed)


def test_only_the_account_response_exposes_a_phone() -> None:
    schemas = app.openapi()["components"]["schemas"]
    with_phone = sorted(
        name for name, s in schemas.items() if "phone" in s.get("properties", {})
    )
    assert with_phone == ["AccountResponse", "UpdateAccountRequest"]


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/me/account", None),
        ("PATCH", "/me/account", {"phone": "01012345678"}),
        (
            "POST",
            "/me/password",
            {"current_password": "a", "new_password": "long-enough"},
        ),
    ],
)
def test_anonymous_is_401(method, path, body) -> None:
    resp = client.request(method, path, json=body)
    assert resp.status_code == 401
