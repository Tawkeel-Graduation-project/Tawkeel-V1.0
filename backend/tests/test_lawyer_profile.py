"""Lawyer profile API without a database (SCRUM-350).

The database tests (registration, backfill migration, /client/lawyers) are in
test_lawyer_profile_integration.py.
"""

import json
import uuid
from datetime import datetime
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from services.audit.actions import AuditAction
from services.intake.niches import SELECTABLE_NICHES, Niche
from services.lawyers.profile import (
    NICHE_KEYS,
    ProfileValidationError,
    update_profile,
)
from services.legal.registry import CURRENT
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.auth.schemas import UserRegister
from app.auth.service import register_user
from app.db.models import AuditEvent, LawyerProfile, User
from app.db.session import get_db
from app.lawyer.schemas import UpdateLawyerProfileRequest
from app.main import app

# SCRUM-558: registration needs the current terms and privacy.
CONSENT = {
    "accept_terms": True,
    "accept_privacy": True,
    "terms_version": CURRENT["terms"],
    "privacy_version": CURRENT["privacy"],
}

PROFILE_KEYS = {
    "id",
    "full_name",
    "niches",
    "city",
    "fee_min",
    "fee_max",
    "years_experience",
    "bio",
    "verified",
    "bar_card_number",
}


def _lawyer() -> tuple[User, LawyerProfile]:
    user = User(
        id=uuid.uuid4(), email="l@example.com", role="lawyer", password_hash="h"
    )
    user.full_name = "أ. سارة"
    profile = LawyerProfile(
        id=uuid.uuid4(),
        user_id=user.id,
        niches=["labor"],
        city="طنطا",
        fee_min=500,
        fee_max=1500,
        years_experience=7,
        bio="محامية عمالية",
        verified=False,
        verification_status="not_submitted",  # the insert default, set by hand here
    )
    return user, profile


@pytest.fixture
def api():
    user, profile = _lawyer()
    db = Mock(spec=Session)
    db.scalar.return_value = profile
    acting = {"user": user}
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: acting["user"]
    try:
        with TestClient(app) as client:
            yield client, acting, profile, db
    finally:
        app.dependency_overrides.clear()


def _audit_events(db: Mock) -> list[AuditEvent]:
    return [
        c.args[0] for c in db.add.call_args_list if isinstance(c.args[0], AuditEvent)
    ]


# --- registration -----------------------------------------------------------


@pytest.mark.parametrize("role", ["lawyer", "client"])
def test_register_creates_a_profile_only_for_lawyers(monkeypatch, role) -> None:
    monkeypatch.setattr("app.auth.service.hash_password", lambda _p: "hash")
    db = Mock(spec=Session)
    db.scalar.return_value = None
    new_id = uuid.uuid4()
    # The user gets its id at flush, as with a real session.
    db.flush.side_effect = lambda: setattr(
        db.add.call_args_list[0].args[0], "id", new_id
    )
    payload = UserRegister(
        email="new@example.com",
        password="ValidPassword123!",
        full_name="س",
        role=role,
        **CONSENT,
    )

    register_user(db, payload)

    added = [c.args[0] for c in db.add.call_args_list]
    profiles = [a for a in added if isinstance(a, LawyerProfile)]
    if role == "lawyer":
        (profile,) = profiles
        assert profile.user_id == new_id and profile.verified is False
        assert profile.niches is None and profile.bio is None
    else:
        assert profiles == []
    db.commit.assert_called_once_with()  # one transaction for both rows


# --- validation -------------------------------------------------------------


def _body(**fields) -> UpdateLawyerProfileRequest:
    return UpdateLawyerProfileRequest(**fields)


def test_niches_use_the_intake_list_without_unsure() -> None:
    assert NICHE_KEYS == tuple(n.value for n in SELECTABLE_NICHES)
    assert Niche.UNSURE.value not in NICHE_KEYS
    assert _body(niches=list(NICHE_KEYS)).niches == list(NICHE_KEYS)


@pytest.mark.parametrize(
    "fields",
    [
        {"niches": []},
        {"niches": ["labor", "labor"]},
        {"niches": ["family"]},
        {"niches": ["unsure"]},
        {"niches": ["عمل وعمال"]},  # the label, not the key
        {"niches": [*NICHE_KEYS, "x"]},
        {"niches": None},
        {"fee_min": -1},
        {"fee_max": -5},
        {"fee_min": 10.5},
        {"fee_min": "500"},
        {"fee_min": True},
        {"fee_max": 2_147_483_648},
        {"fee_min": 2000, "fee_max": 1000},
        {"years_experience": -1},
        {"years_experience": 71},
        {"years_experience": 3.5},
        {"city": "x" * 201},
        {"city": "طنطا\x00"},
        {"city": "طنطا\nالقاهرة"},
        {"bio": "x" * 2001},
        {"bio": "سيرة\x00"},
        {"full_name": "س"},
        {"full_name": "   س   "},
        {"full_name": "x" * 201},
        {"full_name": "أ. سارة\x00"},
        {"full_name": None},
        {"verified": True},
        {"user_id": str(uuid.uuid4())},
        {"email": "x@example.com"},
    ],
)
def test_invalid_patch_is_422(api, fields) -> None:
    client, _, profile, db = api
    before = (profile.niches, profile.fee_min, profile.verified)

    resp = client.patch("/lawyer/profile", json=fields)

    assert resp.status_code == 422, fields
    assert (profile.niches, profile.fee_min, profile.verified) == before
    db.commit.assert_not_called()
    assert _audit_events(db) == []


def test_fee_min_is_checked_against_the_stored_fee_max(api) -> None:
    client, _, profile, db = api  # stored: 500..1500
    resp = client.patch("/lawyer/profile", json={"fee_min": 2000})
    assert resp.status_code == 422
    assert "fee_min" in resp.json()["detail"]
    assert profile.fee_min == 500
    db.commit.assert_not_called()


def test_limits_are_inclusive_and_text_is_trimmed() -> None:
    body = _body(
        full_name="  أب  ",
        city=" " + "c" * 200 + " ",
        bio="b" * 2000,
        fee_min=0,
        fee_max=0,
        years_experience=70,
        niches=list(NICHE_KEYS),
    )
    assert body.full_name == "أب" and body.city == "c" * 200
    assert _body(bio="سطر\nسطر").bio == "سطر\nسطر"  # a bio may have lines
    assert _body(city="   ").city is None  # blank clears
    assert _body(years_experience=0).years_experience == 0


def test_unknown_field_is_rejected_by_the_schema() -> None:
    with pytest.raises(ValidationError, match="verified"):
        UpdateLawyerProfileRequest.model_validate({"verified": True})


# --- endpoints --------------------------------------------------------------


def test_get_profile(api) -> None:
    client, _, profile, _ = api
    resp = client.get("/lawyer/profile")
    assert resp.status_code == 200
    assert resp.json() == {
        "id": str(profile.id),
        "full_name": "أ. سارة",
        "niches": ["labor"],
        "city": "طنطا",
        "fee_min": 500,
        "fee_max": 1500,
        "years_experience": 7,
        "bio": "محامية عمالية",
        "verified": False,
        "bar_card_number": None,
    }


def test_patch_changes_only_what_was_sent(api) -> None:
    client, acting, profile, db = api
    resp = client.patch(
        "/lawyer/profile",
        json={"niches": ["civil", "labor"], "fee_max": 3000, "city": None},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert set(data) == PROFILE_KEYS
    assert data["niches"] == ["civil", "labor"]
    assert (data["fee_min"], data["fee_max"]) == (500, 3000)
    assert data["city"] is None
    assert data["bio"] == "محامية عمالية" and data["full_name"] == "أ. سارة"
    db.commit.assert_called_once_with()

    resp = client.patch("/lawyer/profile", json={"full_name": "أ. سارة أحمد"})
    assert resp.json()["full_name"] == "أ. سارة أحمد"
    assert acting["user"].full_name == "أ. سارة أحمد"  # stored on users


def test_audit_has_field_names_only(api) -> None:
    client, _, _, db = api
    client.patch(
        "/lawyer/profile",
        json={"bio": "سيرة جديدة سرية", "fee_min": 500, "full_name": "أ. منى"},
    )
    (event,) = _audit_events(db)
    assert event.action == AuditAction.PROFILE_UPDATED
    # fee_min was sent but didn't change, so it isn't listed.
    assert event.after == {"changed_fields": ["bio", "full_name"]}
    assert event.before is None
    text = json.dumps([event.before, event.after], ensure_ascii=False)
    assert "سيرة" not in text and "منى" not in text


def test_nothing_changed_writes_no_audit(api) -> None:
    client, _, _, db = api
    assert client.patch("/lawyer/profile", json={}).status_code == 200
    assert client.patch("/lawyer/profile", json={"city": "طنطا"}).status_code == 200
    assert _audit_events(db) == []


def test_verified_is_read_only(api) -> None:
    client, _, profile, _ = api
    resp = client.patch("/lawyer/profile", json={"verified": True, "bio": "x"})
    assert resp.status_code == 422
    assert profile.verified is False and profile.bio == "محامية عمالية"


@pytest.mark.parametrize("method", ["get", "patch"])
def test_clients_are_forbidden(api, method) -> None:
    client, acting, _, _ = api
    acting["user"] = User(
        id=uuid.uuid4(), email="c@example.com", role="client", password_hash="h"
    )
    resp = getattr(client, method)("/lawyer/profile", **_json(method))
    assert resp.status_code == 403


@pytest.mark.parametrize("method", ["get", "patch"])
def test_anonymous_is_401(api, method) -> None:
    client, *_ = api
    del app.dependency_overrides[get_current_user]
    resp = getattr(client, method)("/lawyer/profile", **_json(method))
    assert resp.status_code == 401


def _json(method: str) -> dict:
    return {"json": {"bio": "x"}} if method == "patch" else {}


def test_lawyer_without_a_profile_is_404(api) -> None:
    client, _, _, db = api
    db.scalar.return_value = None
    assert client.get("/lawyer/profile").status_code == 404


def test_service_rejects_fee_order_before_changing_anything() -> None:
    user, profile = _lawyer()
    db = Mock(spec=Session)
    with pytest.raises(ProfileValidationError):
        update_profile(db, profile, user, {"full_name": "أ. جديد", "fee_max": 100})
    assert user.full_name == "أ. سارة" and profile.fee_max == 1500
    db.add.assert_not_called()


# --- admin: list and verify (no database) -----------------------------------


@pytest.fixture
def admin_api():
    user, profile = _lawyer()
    user.created_at = datetime(2026, 12, 1, 9, 30)
    db = Mock(spec=Session)
    db.execute.return_value.first.return_value = (profile, user)
    db.execute.return_value.all.return_value = [(profile, user)]
    acting = {
        "user": User(
            id=uuid.uuid4(), email="a@example.com", role="admin", password_hash="h"
        )
    }
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: acting["user"]
    try:
        with TestClient(app) as client:
            yield client, acting, profile, db
    finally:
        app.dependency_overrides.clear()


ADMIN_CALLS = [
    ("get", "/admin/lawyers"),
    ("post", f"/admin/lawyers/{uuid.uuid4()}/verify"),
    ("post", f"/admin/lawyers/{uuid.uuid4()}/unverify"),
]


@pytest.mark.parametrize(("method", "path"), ADMIN_CALLS)
@pytest.mark.parametrize("role", ["client", "lawyer"])
def test_admin_endpoints_forbid_other_roles(admin_api, method, path, role) -> None:
    client, acting, profile, db = admin_api
    acting["user"] = User(
        id=uuid.uuid4(), email="u@example.com", role=role, password_hash="h"
    )
    assert getattr(client, method)(path).status_code == 403
    assert profile.verified is False
    db.commit.assert_not_called()


@pytest.mark.parametrize(("method", "path"), ADMIN_CALLS)
def test_admin_endpoints_need_a_login(admin_api, method, path) -> None:
    client, *_ = admin_api
    del app.dependency_overrides[get_current_user]
    assert getattr(client, method)(path).status_code == 401


def test_admin_list_shape(admin_api) -> None:
    client, _, profile, _ = admin_api
    resp = client.get("/admin/lawyers", params={"verified": "false"})
    assert resp.status_code == 200
    assert resp.json() == [
        {
            "id": str(profile.id),
            "full_name": "أ. سارة",
            "niches": ["labor"],
            "city": "طنطا",
            "fee_min": 500,
            "fee_max": 1500,
            "years_experience": 7,
            "bio": "محامية عمالية",
            "verified": False,
            "bar_card_number": None,
            "email": "l@example.com",
            "created_at": "2026-12-01T09:30:00Z",
            "verification_status": "not_submitted",
            "submitted_at": None,
            "decided_at": None,
            "rejection_reason_code": None,
        }
    ]


@pytest.mark.parametrize(
    "query", ["limit=0", "limit=101", "offset=-1", "verified=maybe"]
)
def test_admin_list_rejects_bad_paging(admin_api, query) -> None:
    client, *_ = admin_api
    assert client.get(f"/admin/lawyers?{query}").status_code == 422


def test_verify_then_again_is_idempotent(admin_api) -> None:
    client, acting, profile, db = admin_api
    path = f"/admin/lawyers/{profile.id}/verify"

    resp = client.post(path)
    assert resp.status_code == 200 and resp.json()["verified"] is True
    (event,) = _audit_events(db)
    assert event.action == AuditAction.LAWYER_VERIFIED
    assert event.actor_id == acting["user"].id
    assert event.before is None
    assert event.after == {"lawyer_profile_id": str(profile.id)}  # no values

    assert client.post(path).status_code == 200
    assert len(_audit_events(db)) == 1  # nothing written the second time


def test_unverify_writes_one_event(admin_api) -> None:
    client, _, profile, db = admin_api
    profile.verified = True
    path = f"/admin/lawyers/{profile.id}/unverify"
    # SCRUM-550: the lawyer's sent requests are declined (tested with a DB).
    with patch("services.lawyers.profile.decline_sent_requests") as decline:
        assert client.post(path).json()["verified"] is False
        assert client.post(path).status_code == 200
    decline.assert_called_once()
    (event,) = _audit_events(db)
    assert event.action == AuditAction.LAWYER_UNVERIFIED


@pytest.mark.parametrize(
    ("change", "missing"),
    [
        ({"niches": None}, "niches"),
        ({"niches": []}, "niches"),
        ({"city": None}, "city"),
        ({"city": "  "}, "city"),
        ({"full_name": None}, "full_name"),
        ({"niches": [], "city": None}, "niches, city"),
    ],
)
def test_incomplete_profile_cannot_be_verified(admin_api, change, missing) -> None:
    client, acting, profile, db = admin_api
    user = db.execute.return_value.first.return_value[1]
    for field, value in change.items():
        setattr(user if field == "full_name" else profile, field, value)

    resp = client.post(f"/admin/lawyers/{profile.id}/verify")

    assert resp.status_code == 409
    assert resp.json()["detail"] == f"Profile is incomplete; missing: {missing}"
    assert profile.verified is False and _audit_events(db) == []
    db.commit.assert_not_called()


def test_an_incomplete_profile_can_still_be_unverified(admin_api) -> None:
    client, _, profile, _ = admin_api
    profile.verified, profile.city = True, None
    with patch("services.lawyers.profile.decline_sent_requests"):
        assert client.post(f"/admin/lawyers/{profile.id}/unverify").status_code == 200


@pytest.mark.parametrize("action", ["verify", "unverify"])
def test_unknown_profile_is_404(admin_api, action) -> None:
    client, _, _, db = admin_api
    db.execute.return_value.first.return_value = None
    assert client.post(f"/admin/lawyers/{uuid.uuid4()}/{action}").status_code == 404
