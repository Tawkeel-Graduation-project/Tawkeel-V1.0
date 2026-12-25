"""Versioned legal texts and consent enforcement (SCRUM-558), without a database.

The DB-backed half (rows, atomic registration, append-only trigger, migration,
seed, approve/send) is in test_legal_consent_integration.py.
"""

import hashlib
import importlib
import re
import uuid
from datetime import datetime
from unittest.mock import Mock

import pytest
from api_routes import MOUNTS, api_operations
from fastapi.testclient import TestClient
from services.legal import registry
from services.legal.consent import record_consent
from services.legal.registry import (
    CURRENT,
    LegalText,
    StaleVersionError,
    check_current,
    get_text,
)
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.auth.schemas import UserRegister
from app.auth.service import register_user
from app.db.models import Consent, User
from app.db.session import get_db
from app.legal.dependencies import require_consent
from app.main import app

CONSENT = {
    "accept_terms": True,
    "accept_privacy": True,
    "terms_version": CURRENT["terms"],
    "privacy_version": CURRENT["privacy"],
}
REGISTER = {
    "email": "new@example.com",
    "password": "ValidPassword123!",
    "full_name": "مستخدم",
    "role": "client",
}
MISSING = ["terms", "privacy"]
# app.client re-exports its APIRouter as ``router``, hiding the module.
CLIENT_ROUTER = importlib.import_module("app.client.router")
EXEMPT_PREFIXES = (
    "/auth/",
    "/guest/",
    "/legal/",
    "/me/consents",
    "/me/delete-data",
    "/health",
)
# Exempt operations on a path whose other methods need consent (SCRUM-565).
EXEMPT_OPERATIONS = {("GET", "/me/account"), ("POST", "/me/password")}


def _user(role: str = "client") -> User:
    return User(
        id=uuid.uuid4(),
        email=f"{role}@example.com",
        full_name="مستخدم",
        role=role,
        password_hash="x",
        created_at=datetime(2026, 12, 1, 9, 0),
    )


@pytest.fixture
def client():
    db = Mock(spec=Session)
    db.scalars.return_value.all.return_value = []
    db.scalar.return_value = None
    acting = {"user": _user()}
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: acting["user"]
    try:
        with TestClient(app, raise_server_exceptions=False) as c:
            yield c, db, acting
    finally:
        app.dependency_overrides.clear()


def _missing(monkeypatch, missing: list[str]) -> None:
    monkeypatch.setattr(
        "app.legal.dependencies.missing_account_consents", lambda _db, _uid: missing
    )


# --- registry and GET /legal ---------------------------------------------------


@pytest.mark.parametrize("doc", ["terms", "privacy", "share_summary"])
def test_current_text_has_version_sha_and_draft_marker(doc) -> None:
    found = get_text(doc)
    path = registry.TEXTS_DIR / doc / f"{found.version}.ar.md"
    assert found.version == CURRENT[doc]
    assert found.sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    assert "DRAFT" in found.text.splitlines()[0]


def test_versions_follow_the_naming_scheme() -> None:
    for doc, version in CURRENT.items():
        prefix = doc.replace("_", "-")
        assert re.fullmatch(rf"{prefix}-\d{{4}}-\d{{2}}-v\d+", version), version


def test_check_current_accepts_none_or_current_and_rejects_stale() -> None:
    assert check_current("terms", None).version == CURRENT["terms"]
    assert check_current("terms", CURRENT["terms"]).version == CURRENT["terms"]
    with pytest.raises(StaleVersionError) as exc:
        check_current("terms", "terms-2020-01-v1")
    assert exc.value.versions == {"terms": CURRENT["terms"]}


@pytest.mark.parametrize("doc", ["terms", "privacy", "share_summary"])
def test_get_legal_current_and_by_version(client, doc) -> None:
    c, _, _ = client
    current = c.get(f"/legal/{doc}")
    assert current.status_code == 200
    body = current.json()
    assert set(body) == {"doc", "version", "text", "sha256"}
    assert body["doc"] == doc and body["version"] == CURRENT[doc]
    assert body["sha256"] == get_text(doc).sha256

    pinned = c.get(f"/legal/{doc}/{CURRENT[doc]}")
    assert pinned.status_code == 200 and pinned.json() == body


@pytest.mark.parametrize(
    "path", ["/legal/cookies", "/legal/terms/terms-1999-01-v1", "/legal/x/y"]
)
def test_unknown_legal_text_is_404(client, path) -> None:
    c, _, _ = client
    assert c.get(path).status_code == 404


def test_legal_texts_need_no_login() -> None:
    app.dependency_overrides.clear()
    with TestClient(app) as c:
        assert c.get("/legal/terms").status_code == 200


# --- registration --------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {"accept_terms": None},
        {"accept_privacy": None},
        {"accept_terms": False},
        {"accept_privacy": False},
        {"terms_version": None},
        {"privacy_version": None},
        {"terms_version": ""},
    ],
)
def test_register_without_consent_is_422(client, change) -> None:
    c, db, _ = client
    body = {**REGISTER, **CONSENT}
    for key, value in change.items():
        if value is None:
            body.pop(key)
        else:
            body[key] = value
    assert c.post("/auth/register", json=body).status_code == 422
    db.add.assert_not_called()


@pytest.mark.parametrize("field", ["terms_version", "privacy_version"])
def test_register_with_stale_version_is_409_with_current_versions(
    client, field
) -> None:
    c, db, _ = client
    body = {**REGISTER, **CONSENT, field: "old-2020-01-v1"}
    resp = c.post("/auth/register", json=body)
    assert resp.status_code == 409
    assert resp.json()["detail"] == {
        "code": "stale_version",
        "versions": {"terms": CURRENT["terms"], "privacy": CURRENT["privacy"]},
    }
    db.add.assert_not_called()


@pytest.mark.parametrize("role", ["client", "lawyer"])
def test_register_records_both_consents_before_the_one_commit(
    monkeypatch, role
) -> None:
    monkeypatch.setattr("app.auth.service.hash_password", lambda _p: "hash")
    db = Mock(spec=Session)
    db.scalar.return_value = None
    new_id = uuid.uuid4()
    db.flush.side_effect = lambda: setattr(
        db.add.call_args_list[0].args[0], "id", new_id
    )
    events = []
    db.add.side_effect = lambda obj: events.append(("add", obj))
    db.commit.side_effect = lambda: events.append(("commit", None))

    register_user(db, UserRegister(**{**REGISTER, "role": role}, **CONSENT))

    consents = [o for kind, o in events if isinstance(o, Consent)]
    assert [(c.type, c.document_version) for c in consents] == [
        ("terms", CURRENT["terms"]),
        ("privacy", CURRENT["privacy"]),
    ]
    assert all(c.user_id == new_id and c.request_id is None for c in consents)
    assert consents[0].document_sha256 == get_text("terms").sha256
    assert consents[1].document_sha256 == get_text("privacy").sha256
    # One commit, after the user, the profile and both consents.
    assert [kind for kind, _ in events].count("commit") == 1
    assert events[-1][0] == "commit"


# --- enforcement ---------------------------------------------------------------


def _protected_operations() -> list[tuple[str, str]]:
    """Every route in the app (from OpenAPI) that isn't exempt."""
    ops = []
    for method, path in api_operations():
        if path.startswith(EXEMPT_PREFIXES):
            continue
        if (method, path) not in EXEMPT_OPERATIONS:
            ops.append((method, path))
    return ops


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", str(uuid.uuid4()), path)


PROTECTED = _protected_operations()


def test_the_route_walk_sees_every_protected_area() -> None:
    prefixes = {path.split("/")[1] for _, path in PROTECTED}
    assert {"client", "lawyer", "admin", "audit", "retrieval", "tools", "llm"} <= (
        prefixes
    )
    paths = {path for _, path in PROTECTED}
    # chat, intake and request routes live under /client and /lawyer
    assert any("/chat" in p for p in paths)
    assert any("/intakes" in p for p in paths)
    assert any("/requests" in p for p in paths)


@pytest.mark.parametrize(("method", "path"), PROTECTED)
@pytest.mark.parametrize("role", ["client", "lawyer"])
@pytest.mark.parametrize("mount", MOUNTS)
def test_every_protected_route_requires_consent(
    client, monkeypatch, method, path, role, mount
) -> None:
    c, _, acting = client
    acting["user"] = _user(role)
    _missing(monkeypatch, MISSING)

    resp = c.request(method, mount + _concrete(path), json={})

    assert resp.status_code == 403, (method, path, resp.text)
    assert resp.json()["detail"] == {
        "code": "consent_required",
        "missing": MISSING,
        "versions": {"terms": CURRENT["terms"], "privacy": CURRENT["privacy"]},
    }


def test_consent_check_runs_after_authentication(client, monkeypatch) -> None:
    c, _, _ = client
    del app.dependency_overrides[get_current_user]
    _missing(monkeypatch, MISSING)
    assert c.get("/client/requests").status_code == 401


def test_missing_only_privacy_lists_only_privacy(client, monkeypatch) -> None:
    c, _, _ = client
    _missing(monkeypatch, ["privacy"])
    detail = c.get("/client/requests").json()["detail"]
    assert detail == {
        "code": "consent_required",
        "missing": ["privacy"],
        "versions": {"privacy": CURRENT["privacy"]},
    }


@pytest.mark.parametrize(
    "path",
    [
        "/health",
        "/legal/terms",
        f"/legal/privacy/{CURRENT['privacy']}",
        "/auth/me",
        "/me/consents",
    ],
)
def test_exempt_routes_work_without_consent(client, monkeypatch, path) -> None:
    c, _, _ = client
    _missing(monkeypatch, MISSING)
    monkeypatch.setattr("app.auth.router.missing_account_consents", lambda *_: MISSING)
    resp = c.get(path)
    assert resp.status_code == 200, (path, resp.text)


def test_admins_are_exempt(monkeypatch) -> None:
    called = Mock(return_value=MISSING)
    monkeypatch.setattr("app.legal.dependencies.missing_account_consents", called)
    admin = _user("admin")
    assert require_consent(current_user=admin, db=Mock(spec=Session)) is admin
    called.assert_not_called()


def test_auth_me_lists_consent_required(client, monkeypatch) -> None:
    c, _, _ = client
    monkeypatch.setattr(
        "app.auth.router.missing_account_consents", lambda *_: ["privacy"]
    )
    body = c.get("/auth/me").json()
    assert body["consent_required"] == ["privacy"]
    assert body["role"] == "client"


# --- /me/consents ---------------------------------------------------------------


def test_accept_stale_version_is_409(client) -> None:
    c, db, _ = client
    resp = c.post("/me/consents", json={"type": "terms", "version": "terms-old"})
    assert resp.status_code == 409
    assert resp.json()["detail"] == {
        "code": "stale_version",
        "versions": {"terms": CURRENT["terms"]},
    }
    db.add.assert_not_called()
    db.commit.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        {"type": "share_summary", "version": CURRENT["share_summary"]},
        {"type": "terms"},
        {"type": "terms", "version": CURRENT["terms"], "extra": 1},
    ],
)
def test_accept_rejects_bad_bodies(client, body) -> None:
    c, _, _ = client
    assert c.post("/me/consents", json=body).status_code == 422


def test_accept_new_is_201_and_repeat_is_200(client) -> None:
    c, db, acting = client
    saved = []

    def add(obj):
        obj.id = uuid.uuid4()
        obj.consented_at = datetime(2026, 12, 6, 10, 0)
        saved.append(obj)

    db.add.side_effect = add
    body = {"type": "privacy", "version": CURRENT["privacy"]}

    first = c.post("/me/consents", json=body)
    assert first.status_code == 201
    data = first.json()
    assert set(data) == {"id", "type", "version", "sha256", "accepted_at", "request_id"}
    assert data["version"] == CURRENT["privacy"]
    assert data["sha256"] == get_text("privacy").sha256
    assert data["accepted_at"].endswith("Z") or data["accepted_at"].endswith("+00:00")
    assert saved[0].user_id == acting["user"].id
    db.commit.assert_called_once()

    db.scalar.return_value = saved[0]  # already accepted
    again = c.post("/me/consents", json=body)
    assert again.status_code == 200 and again.json()["id"] == data["id"]
    assert len(saved) == 1


# --- version bump -----------------------------------------------------------------


def test_record_consent_uses_the_bumped_version(monkeypatch) -> None:
    """Bumping CURRENT makes the old version stale and records the new text."""
    v2 = LegalText("terms", "terms-2027-01-v2", "نص جديد", "f" * 64)
    texts = {**registry._all(), ("terms", v2.version): v2}
    monkeypatch.setattr(registry, "_all", lambda: texts)
    monkeypatch.setitem(CURRENT, "terms", v2.version)

    db = Mock(spec=Session)
    with pytest.raises(StaleVersionError):
        record_consent(db, uuid.uuid4(), "terms", "terms-2026-12-v1")
    consent = record_consent(db, uuid.uuid4(), "terms", v2.version)
    assert (consent.document_version, consent.document_sha256) == (v2.version, "f" * 64)


# --- share_summary on approve and send (router) --------------------------------


@pytest.mark.parametrize(
    ("url", "target", "body"),
    [
        (
            "/client/intakes/{id}/approve",
            "approve_summary",
            {"confirmed": True, "fields": {}},
        ),
        (
            "/client/intakes/{id}/send",
            "send_request",
            {"lawyer_id": str(uuid.uuid4())},
        ),
    ],
)
def test_stale_share_summary_version_is_409(client, monkeypatch, url, target, body):
    c, _, acting = client
    seen = {}

    def service(*_args, share_summary_version=None, **_kw):
        seen["version"] = share_summary_version
        raise StaleVersionError(["share_summary"])

    monkeypatch.setattr(CLIENT_ROUTER, target, service)
    monkeypatch.setattr(CLIENT_ROUTER, "_owned_intake", lambda *_a: None)
    resp = c.post(
        url.format(id=uuid.uuid4()),
        json={**body, "share_summary_version": "share-summary-old"},
    )
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == {
        "code": "stale_version",
        "versions": {"share_summary": CURRENT["share_summary"]},
    }
    assert seen["version"] == "share-summary-old"
