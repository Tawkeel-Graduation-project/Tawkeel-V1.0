"""Notifications without a database (SCRUM-570): templates, params, links,
notify's checks, and the API's auth, consent and rate limits."""

import re
import uuid
from datetime import datetime
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from services.notifications import service
from services.notifications.service import link_for, notify
from services.notifications.templates import (
    PARAMS,
    TARGETS,
    TEMPLATES,
    NotificationError,
    clean_name,
    render,
    validate_params,
)
from services.notifications.types import (
    NOTIFICATION_TYPE_CHECK,
    NotificationType,
    TargetType,
)
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.db.models import LawyerProfile, Notification, Request, User
from app.db.session import get_db
from app.main import app
from app.notifications.router import COUNT_LIMIT_PER_MINUTE, OTHER_LIMIT_PER_MINUTE

ARABIC = re.compile(r"[؀-ۿ]")
# Anything that would show a raw param or a template slot.
RAW = re.compile(r"[A-Za-z0-9_{}]")
NAME = "سارة علي"


def _user(role: str = "client", **kw) -> User:
    return User(
        id=uuid.uuid4(),
        role=role,
        email=f"{uuid.uuid4().hex[:8]}@example.com",
        password_hash="x",
        full_name=kw.pop("full_name", NAME),
        **kw,
    )


# --- types and templates ---------------------------------------------------------


def test_every_type_has_a_target_and_at_least_one_receiver() -> None:
    assert set(TARGETS) == set(NotificationType)
    assert {t for t, _ in TEMPLATES} == set(NotificationType)
    assert set(PARAMS) == set(TargetType)


def test_the_type_check_lists_every_type() -> None:
    for kind in NotificationType:
        assert f"'{kind.value}'" in NOTIFICATION_TYPE_CHECK


@pytest.mark.parametrize(("kind", "role"), sorted(TEMPLATES))
def test_every_template_renders_arabic_with_nothing_raw(kind, role) -> None:
    for name in (None, NAME):
        text = render(kind, role, name)
        assert ARABIC.search(text)
        assert not RAW.search(text), text
    with_name, plain = TEMPLATES[(kind, role)]
    if with_name:
        assert NAME in render(kind, role, NAME)
        assert NAME not in plain
    else:
        assert render(kind, role, NAME) == plain  # never shows a name


def test_a_type_is_not_rendered_for_a_role_it_is_not_sent_to() -> None:
    with pytest.raises(NotificationError):
        render(NotificationType.REQUEST_ACCEPTED, "lawyer")
    with pytest.raises(NotificationError):
        render(NotificationType.REQUEST_RECEIVED, "admin")


def test_names_are_trimmed_capped_and_cannot_reorder_the_text() -> None:
    assert clean_name("  سارة \n  علي ") == "سارة علي"
    assert clean_name("‮سارة⁦") == "سارة"
    assert clean_name("‮  ") is None
    assert clean_name(None) is None
    assert len(clean_name("ا" * 200)) == 60


def test_braces_in_a_name_are_kept_as_text() -> None:
    text = render(NotificationType.REQUEST_ACCEPTED, "client", "{name}")
    assert text == "تم قبول طلبك من {name}."


# --- params ----------------------------------------------------------------------


def test_params_take_ids_codes_and_numbers_only() -> None:
    intake = str(uuid.uuid4())
    assert validate_params(TargetType.REQUEST, {"intake_id": intake}) == {
        "intake_id": intake
    }
    for bad in ("نص حر من المستخدم", "Hello world", "a" * 40, {"x": 1}, [1], 1.5):
        with pytest.raises(NotificationError):
            validate_params(TargetType.REQUEST, {"intake_id": bad})


def test_unknown_params_are_refused() -> None:
    with pytest.raises(NotificationError, match="not allowed"):
        validate_params(TargetType.VERIFICATION, {"intake_id": str(uuid.uuid4())})
    with pytest.raises(NotificationError):
        validate_params(TargetType.REQUEST, ["intake_id"])


# --- links -----------------------------------------------------------------------


def _n(target_type: str, target_id=None, params=None) -> Notification:
    return Notification(target_type=target_type, target_id=target_id, params=params)


def test_links_follow_the_frontend_routes() -> None:
    rid, iid, cid, pid = (uuid.uuid4() for _ in range(4))
    request = _n("request", rid, {"intake_id": str(iid)})
    assert link_for(request, "client") == f"/client/requests/{iid}"
    assert link_for(request, "lawyer") == f"/lawyer/requests/{rid}"
    assert link_for(_n("request", rid, {}), "client") == "/client/requests"
    assert link_for(_n("intake", iid), "client") == f"/client/requests/{iid}"
    assert link_for(_n("case", cid), "lawyer") == f"/lawyer/cases/{cid}"
    assert link_for(_n("case", cid), "client") == "/client"
    assert link_for(_n("verification", pid), "lawyer") == "/lawyer/verification"
    assert link_for(_n("profile"), "lawyer") == "/lawyer/profile"
    assert link_for(_n("profile"), "client") == "/client/profile"
    assert link_for(request, "admin") == "/"


# --- notify's checks (no database: db.get from a dict) ----------------------------


def _db(*rows) -> Mock:
    by_key = {(type(r), r.id): r for r in rows}
    db = Mock(spec=Session)
    db.get.side_effect = lambda model, key: by_key.get((model, key))
    return db


def _request_rows(status: str = "sent"):
    client = _user("client", full_name="عميل خاص")
    lawyer = _user("lawyer", full_name="أ. محمود")
    profile = LawyerProfile(id=uuid.uuid4(), user_id=lawyer.id)
    req = Request(
        id=uuid.uuid4(),
        client_id=client.id,
        lawyer_id=profile.id,
        intake_id=uuid.uuid4(),
        status=status,
    )
    return client, lawyer, profile, req


def test_notify_adds_without_committing_and_fills_the_request_link() -> None:
    client, lawyer, profile, req = _request_rows("accepted")
    db = _db(client, lawyer, profile, req)

    n = notify(db, client.id, "request_accepted", "request", req.id)

    db.add.assert_called_once_with(n)
    db.commit.assert_not_called()
    db.flush.assert_not_called()
    assert (n.user_id, n.request_id, n.target_id) == (client.id, req.id, req.id)
    assert n.params == {"intake_id": str(req.intake_id)}
    assert not hasattr(n, "message")  # rendered when read, never stored


def test_a_deleted_receiver_gets_nothing() -> None:
    client, lawyer, profile, req = _request_rows()
    client.deleted_at = datetime(2026, 12, 1)
    db = _db(client, lawyer, profile, req)
    assert notify(db, client.id, "request_declined", "request", req.id) is None
    db.add.assert_not_called()


@pytest.mark.parametrize(
    ("receiver", "kind", "target_type", "target", "params"),
    [
        ("client", "no_such_type", "request", "req", None),
        ("client", "request_accepted", "nowhere", "req", None),
        ("client", "request_accepted", "verification", "req", None),  # wrong target
        ("lawyer", "request_accepted", "request", "req", None),  # not to lawyers
        ("client", "request_accepted", "request", None, None),  # no target
        ("client", "request_accepted", "request", "missing", None),
        ("other", "request_accepted", "request", "req", None),  # not their request
        ("other_lawyer", "request_received", "request", "req", None),
        ("client", "request_accepted", "request", "req", {"note": "نص"}),
        ("lawyer", "verification_approved", "verification", "req", None),
        ("other_lawyer", "verification_approved", "verification", "profile", None),
        ("nobody", "request_accepted", "request", "req", None),
    ],
)
def test_notify_refuses_what_must_not_be_written(
    receiver, kind, target_type, target, params
) -> None:
    client, lawyer, profile, req = _request_rows()
    other = _user("client")
    other_lawyer = _user("lawyer")
    users = {
        "client": client.id,
        "lawyer": lawyer.id,
        "other": other.id,
        "other_lawyer": other_lawyer.id,
        "nobody": uuid.uuid4(),
    }
    targets = {
        "req": req.id,
        "profile": profile.id,
        "missing": uuid.uuid4(),
        None: None,
    }
    db = _db(client, lawyer, profile, req, other, other_lawyer)

    with pytest.raises(NotificationError):
        notify(db, users[receiver], kind, target_type, targets[target], params)
    db.add.assert_not_called()


def test_verification_notification_for_the_lawyer() -> None:
    _, lawyer, profile, _ = _request_rows()
    n = notify(
        _db(lawyer, profile),
        lawyer.id,
        "verification_approved",
        "verification",
        profile.id,
    )
    assert n.request_id is None and n.params == {}
    assert link_for(n, "lawyer") == "/lawyer/verification"


# --- API without a database ---------------------------------------------------------


@pytest.fixture
def api(monkeypatch):
    acting = {"user": _user("client")}
    db = Mock(spec=Session)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: acting["user"]
    monkeypatch.setattr("app.notifications.router.unread_count", lambda _db, _u: 3)
    monkeypatch.setattr(
        "app.notifications.router.list_notifications",
        lambda *_a, **_k: service.Page(items=[], next_before=None),
    )
    try:
        with TestClient(app, raise_server_exceptions=False) as c:
            yield c, acting
    finally:
        app.dependency_overrides.clear()


def test_no_login_is_401() -> None:
    with TestClient(app) as c:
        for method, path in (
            ("GET", "/notifications"),
            ("GET", "/notifications/unread-count"),
            ("POST", "/notifications/read-all"),
            ("POST", f"/notifications/{uuid.uuid4()}/read"),
        ):
            assert c.request(method, path).status_code == 401


def test_without_consent_is_403(api, monkeypatch) -> None:
    c, _ = api
    monkeypatch.setattr(
        "app.legal.dependencies.missing_account_consents", lambda _db, _uid: ["terms"]
    )
    monkeypatch.setattr(
        "app.legal.dependencies.current_versions", lambda m: {k: "v1" for k in m}
    )
    resp = c.get("/notifications/unread-count")
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == "consent_required"


def test_unread_count_is_rate_limited_more_tightly_than_the_rest(api) -> None:
    c, acting = api
    assert COUNT_LIMIT_PER_MINUTE < OTHER_LIMIT_PER_MINUTE
    for _ in range(COUNT_LIMIT_PER_MINUTE):
        assert c.get("/notifications/unread-count").json() == {"unread": 3}
    resp = c.get("/notifications/unread-count")
    assert resp.status_code == 429
    assert int(resp.headers["Retry-After"]) >= 1
    detail = resp.json()["detail"]
    assert detail["code"] == "rate_limited" and detail["retryable"] is True
    assert ARABIC.search(detail["message_ar"])
    # The list has its own budget, and another user has theirs.
    assert c.get("/notifications").status_code == 200
    acting["user"] = _user("lawyer")
    assert c.get("/notifications/unread-count").status_code == 200


def test_list_read_and_read_all_share_one_budget(api, monkeypatch) -> None:
    c, _ = api
    monkeypatch.setattr("app.notifications.router.mark_all_read", lambda _db, _u: 0)
    for i in range(OTHER_LIMIT_PER_MINUTE):
        path = "/notifications" if i % 2 else "/notifications/read-all"
        assert c.request("GET" if i % 2 else "POST", path).status_code == 200
    assert c.get("/notifications").status_code == 429
    assert c.get("/notifications/unread-count").status_code == 200


@pytest.mark.parametrize("query", ["limit=0", "limit=51", "before=not-a-uuid"])
def test_bad_list_queries_are_422(api, query) -> None:
    c, _ = api
    assert c.get(f"/notifications?{query}").status_code == 422


def test_admins_can_read_their_own_list(api) -> None:
    c, acting = api
    acting["user"] = _user("admin")
    assert c.get("/notifications/unread-count").json() == {"unread": 3}
