"""Notifications against PostgreSQL (SCRUM-570): every endpoint, ownership,
cursor pagination, the unread count, the CHECKs, the migration and deletion.

Runs in a rolled-back transaction; authentication is overridden to pick the
acting user. Inside one transaction now() never moves, so rows written here
share created_at unless a test sets it: the id tie-break is what's tested.
"""

import os
import re
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from services.notifications.service import notify
from services.security.deletion import delete_user_personal_data
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.db.models import Notification, Request, User
from app.db.session import get_db
from app.main import app

test_db_url = os.environ.get("TEST_DATABASE_URL")
if not test_db_url:
    if os.environ.get("CI"):
        pytest.fail(
            "TEST_DATABASE_URL is required in CI but was not set.", pytrace=False
        )
    pytest.skip(
        "TEST_DATABASE_URL is not set; skipping database integration tests.",
        allow_module_level=True,
    )

from test_request_send_integration import _intake, _lawyer, _user  # noqa: E402

ISO_Z = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z$")
ITEM_KEYS = {
    "id",
    "type",
    "message",
    "link",
    "target_type",
    "target_id",
    "is_read",
    "created_at",
}
MIGRATION = next(
    (Path(__file__).parents[1] / "alembic" / "versions").glob("d7e3b9f1c2a4_*.py")
)


@pytest.fixture(scope="module")
def test_engine():
    url = os.environ["TEST_DATABASE_URL"].replace(
        "postgresql://", "postgresql+psycopg://", 1
    )
    engine = create_engine(url, pool_pre_ping=True)
    columns = {c["name"] for c in inspect(engine).get_columns("notifications")}
    if "read_at" not in columns:
        pytest.fail("notifications.read_at missing; run alembic upgrade head")
    yield engine
    engine.dispose()


@pytest.fixture
def db(test_engine):
    connection = test_engine.connect()
    transaction = connection.begin()
    session = Session(
        bind=connection,
        join_transaction_mode="create_savepoint",
        expire_on_commit=False,
    )
    yield session
    session.close()
    transaction.rollback()
    connection.close()


@pytest.fixture
def api(db):
    acting: dict[str, User] = {}
    app.dependency_overrides[get_current_user] = lambda: acting["user"]

    def session():
        try:
            yield db
        except Exception:
            db.rollback()
            raise

    app.dependency_overrides[get_db] = session

    def act_as(user: User) -> None:
        acting["user"] = user

    try:
        with TestClient(app) as client:
            yield client, act_as
    finally:
        app.dependency_overrides.clear()


def _parties(db: Session, status: str = "sent"):
    client = _user(db, name="عميل خاص")
    profile = _lawyer(db, name="أ. محمود")
    intake = _intake(db, client)
    req = Request(
        client_id=client.id, lawyer_id=profile.id, intake_id=intake.id, status=status
    )
    db.add(req)
    db.commit()
    lawyer = db.get(User, profile.user_id)
    return client, lawyer, profile, req


def _notify_many(db: Session, user: User, req: Request, n: int) -> list[Notification]:
    rows = [
        notify(db, user.id, "request_declined", "request", req.id) for _ in range(n)
    ]
    db.commit()
    return rows


# --- endpoints -------------------------------------------------------------------


def test_list_count_read_and_read_all(api, db) -> None:
    c, act_as = api
    client, lawyer, profile, req = _parties(db, status="accepted")
    accepted = notify(db, client.id, "request_accepted", "request", req.id)
    received = notify(db, lawyer.id, "request_received", "request", req.id)
    approved = notify(
        db, lawyer.id, "verification_approved", "verification", profile.id
    )
    db.commit()

    act_as(client)
    assert c.get("/notifications/unread-count").json() == {"unread": 1}
    body = c.get("/notifications").json()
    assert body["next_before"] is None
    [item] = body["items"]
    assert set(item) == ITEM_KEYS and ISO_Z.match(item["created_at"])
    assert item == {
        "id": str(accepted.id),
        "type": "request_accepted",
        "message": "تم قبول طلبك من أ. محمود.",
        "link": f"/client/requests/{req.intake_id}",
        "target_type": "request",
        "target_id": str(req.id),
        "is_read": False,
        "created_at": item["created_at"],
    }

    first = c.post(f"/notifications/{accepted.id}/read")
    assert first.status_code == 200 and first.json()["is_read"] is True
    read_at = db.get(Notification, accepted.id).read_at
    assert read_at is not None
    again = c.post(f"/notifications/{accepted.id}/read")  # idempotent
    assert again.status_code == 200 and again.json() == first.json()
    db.expire_all()
    assert db.get(Notification, accepted.id).read_at == read_at
    assert c.get("/notifications/unread-count").json() == {"unread": 0}
    assert c.get("/notifications?unread_only=true").json()["items"] == []

    act_as(lawyer)
    items = c.get("/notifications").json()["items"]
    assert {i["id"] for i in items} == {str(received.id), str(approved.id)}
    links = {i["type"]: i["link"] for i in items}
    assert links == {
        "request_received": f"/lawyer/requests/{req.id}",
        "verification_approved": "/lawyer/verification",
    }
    # accepted, so the lawyer may see the client's name
    assert any("عميل خاص" in i["message"] for i in items)
    assert c.post("/notifications/read-all").json() == {"updated": 2}
    assert c.post("/notifications/read-all").json() == {"updated": 0}
    assert c.get("/notifications/unread-count").json() == {"unread": 0}


def test_another_users_notifications_are_never_listed_read_or_marked(api, db) -> None:
    c, act_as = api
    client, lawyer, _, req = _parties(db)
    [theirs] = _notify_many(db, client, req, 1)
    [mine] = [notify(db, lawyer.id, "request_received", "request", req.id)]
    db.commit()

    act_as(lawyer)
    assert [i["id"] for i in c.get("/notifications").json()["items"]] == [str(mine.id)]
    assert c.get("/notifications/unread-count").json() == {"unread": 1}
    missing = c.post(f"/notifications/{uuid.uuid4()}/read")
    other = c.post(f"/notifications/{theirs.id}/read")
    assert other.status_code == missing.status_code == 404
    assert other.json() == missing.json()  # can't tell "theirs" from "none"
    assert c.get(f"/notifications?before={theirs.id}").status_code == 400
    assert c.post("/notifications/read-all").json() == {"updated": 1}

    db.expire_all()
    assert db.get(Notification, theirs.id).read_at is None
    act_as(client)
    assert c.get("/notifications/unread-count").json() == {"unread": 1}


def test_cursor_pagination_is_stable_with_no_duplicates(api, db) -> None:
    c, act_as = api
    client, _, _, req = _parties(db)
    same_time = _notify_many(db, client, req, 12)  # one created_at: id breaks ties
    older = _notify_many(db, client, req, 5)
    base = datetime(2026, 12, 1, 9, 0)
    for i, n in enumerate(older):
        n.created_at = base - timedelta(minutes=i)
    newest = _notify_many(db, client, req, 1)[0]
    newest.created_at = datetime(2099, 1, 1)
    db.commit()
    expected = [newest.id] + sorted((n.id for n in same_time), reverse=True)
    expected += [n.id for n in older]

    act_as(client)
    seen, before, pages = [], None, 0
    while True:
        query = "limit=5" + (f"&before={before}" if before else "")
        body = c.get(f"/notifications?{query}").json()
        assert len(body["items"]) <= 5
        seen += [uuid.UUID(i["id"]) for i in body["items"]]
        pages += 1
        before = body["next_before"]
        if before is None:
            break
    assert seen == expected
    assert len(set(seen)) == len(seen) == 18
    assert pages == 4

    # A new notification while paging doesn't shift what comes after the cursor.
    page_one = c.get("/notifications?limit=5").json()
    _notify_many(db, client, req, 1)[0].created_at = datetime(2100, 1, 1)
    db.commit()
    page_two = c.get(f"/notifications?limit=5&before={page_one['next_before']}")
    assert [uuid.UUID(i["id"]) for i in page_two.json()["items"]] == expected[5:10]


def test_unread_only_and_count_agree(api, db) -> None:
    c, act_as = api
    client, _, _, req = _parties(db)
    rows = _notify_many(db, client, req, 7)
    act_as(client)
    for n in rows[:3]:
        c.post(f"/notifications/{n.id}/read")
    assert c.get("/notifications/unread-count").json() == {"unread": 4}
    unread = c.get("/notifications?unread_only=true&limit=50").json()["items"]
    assert {i["id"] for i in unread} == {str(n.id) for n in rows[3:]}
    assert all(i["is_read"] is False for i in unread)
    assert len(c.get("/notifications?limit=50").json()["items"]) == 7


def test_default_limit_is_20(api, db) -> None:
    c, act_as = api
    client, _, _, req = _parties(db)
    _notify_many(db, client, req, 21)
    act_as(client)
    body = c.get("/notifications").json()
    assert len(body["items"]) == 20 and body["next_before"] is not None


# --- names, rendered when read ---------------------------------------------------


def _message(c: TestClient, notification: Notification) -> str:
    items = c.get("/notifications?limit=50").json()["items"]
    return next(i["message"] for i in items if i["id"] == str(notification.id))


def test_a_lawyer_sees_the_client_name_only_while_accepted(api, db) -> None:
    c, act_as = api
    client, lawyer, _, req = _parties(db)
    n = notify(db, lawyer.id, "request_received", "request", req.id)
    db.commit()
    act_as(lawyer)
    assert "عميل خاص" not in _message(c, n)
    req.status = "accepted"
    db.commit()
    assert "عميل خاص" in _message(c, n)  # the current status decides


def test_deleting_the_lawyers_data_removes_their_name_from_the_client(api, db) -> None:
    c, act_as = api
    client, lawyer, _, req = _parties(db, status="declined")
    n = notify(db, client.id, "request_declined", "request", req.id)
    db.commit()
    act_as(client)
    assert "أ. محمود" in _message(c, n)

    delete_user_personal_data(db, user_id=lawyer.id)
    db.commit()

    message = _message(c, n)
    assert "أ. محمود" not in message
    assert message == "لم يُقبل طلبك. يمكنك اختيار محامٍ آخر."
    columns = {
        col["name"] for col in inspect(db.connection()).get_columns("notifications")
    }
    assert "message" not in columns  # no stored copy anywhere


def test_mark_read_returns_the_rendered_text(api, db) -> None:
    c, act_as = api
    client, _, _, req = _parties(db, status="accepted")
    n = notify(db, client.id, "request_accepted", "request", req.id)
    db.commit()
    act_as(client)
    body = c.post(f"/notifications/{n.id}/read").json()
    assert body["message"] == "تم قبول طلبك من أ. محمود."


# --- schema ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("column", "value"),
    [("type", "x"), ("target_type", "elsewhere"), ("params", "'[]'::jsonb")],
)
def test_checks_refuse_unknown_values(db, column, value) -> None:
    client = _user(db)
    values = {
        "type": "'request_accepted'",
        "target_type": "'request'",
        "params": "'{}'",
    }
    values[column] = value if column == "params" else f"'{value}'"
    with pytest.raises(IntegrityError), db.begin_nested():
        db.execute(
            text(
                "INSERT INTO notifications (id, user_id, type, target_type, params) "
                f"VALUES (:id, :u, {values['type']}, {values['target_type']}, "
                f"{values['params']})"
            ),
            {"id": uuid.uuid4(), "u": client.id},
        )


def _migration():
    namespace: dict = {}
    exec(compile(MIGRATION.read_text(), str(MIGRATION), "exec"), namespace)
    return namespace


def _run(db: Session, step: str) -> None:
    db.flush()
    context = MigrationContext.configure(db.connection())
    with Operations.context(context):
        _migration()[step]()
    db.expire_all()


def test_migration_down_and_up_keeps_rows_and_read_state(db) -> None:
    client, lawyer, profile, req = _parties(db)
    read = notify(db, client.id, "request_declined", "request", req.id)
    unread = notify(db, lawyer.id, "verification_approved", "verification", profile.id)
    db.commit()
    read.read_at = datetime(2026, 12, 2, 10, 0).astimezone()
    db.commit()
    ids = {"read": read.id, "unread": unread.id}

    _run(db, "downgrade")
    rows = dict(
        db.execute(
            text("SELECT id, is_read FROM notifications WHERE id IN (:a, :b)"),
            {"a": ids["read"], "b": ids["unread"]},
        ).all()
    )
    assert rows == {ids["read"]: True, ids["unread"]: False}
    columns = {c["name"] for c in inspect(db.connection()).get_columns("notifications")}
    assert {"read_at", "params", "target_type", "target_id"}.isdisjoint(columns)
    # Old free-form types are allowed again, and dropped by the upgrade.
    db.execute(
        text(
            "INSERT INTO notifications (id, user_id, type, message, is_read) "
            "VALUES (:id, :u, 'x', 'نص', false)"
        ),
        {"id": uuid.uuid4(), "u": client.id},
    )

    _run(db, "upgrade")
    got = {
        n.id: n
        for n in db.scalars(
            select(Notification).where(Notification.user_id.in_([client.id, lawyer.id]))
        )
    }
    assert set(got) == set(ids.values())
    assert got[ids["read"]].read_at is not None
    assert got[ids["unread"]].read_at is None
    assert (got[ids["read"]].target_type, got[ids["read"]].target_id) == (
        "request",
        req.id,
    )
    assert got[ids["unread"]].target_type == "verification"


# --- deletion ----------------------------------------------------------------------


def test_deleting_a_client_removes_their_notifications_and_those_about_them(
    db,
) -> None:
    client, lawyer, _, req = _parties(db)
    other_client, _, _, other_req = _parties(db)
    _notify_many(db, client, req, 2)
    about_client = notify(db, lawyer.id, "request_received", "request", req.id)
    kept = notify(db, other_client.id, "request_declined", "request", other_req.id)
    db.commit()

    result = delete_user_personal_data(db, user_id=client.id)
    db.commit()

    assert result.counts["notifications"] == 3
    left = set(db.scalars(select(Notification.id)))
    assert about_client.id not in left
    assert kept.id in left
    # A deleted receiver gets nothing new.
    assert notify(db, client.id, "request_declined", "request", req.id) is None
