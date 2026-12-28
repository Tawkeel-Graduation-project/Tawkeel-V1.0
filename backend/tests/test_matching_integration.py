"""Database tests for ``GET /client/intakes/{id}/lawyers`` (SCRUM-352).

Real endpoint against PostgreSQL in a rolled-back transaction. The test
database may hold other lawyers, so every check looks only at the lawyers the
test made.
"""

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from services.intake.agent import new_intake_state
from services.intake.summary import approve_summary
from services.matching.rules import RANKING_RULE_AR
from services.matching.service import match_intake
from services.security.deletion import delete_user_personal_data
from sqlalchemy import create_engine, inspect, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.db.models import (
    Conversation,
    GuestSession,
    LawyerProfile,
    Request,
    User,
    Workflow,
)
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

VALUES = {
    "facts": "فصلني صاحب العمل بدون إخطار",
    "niche": "labor",
    "parties": "صاحب العمل",
    "key_dates": "يناير 2026",
    "urgency": "soon",
    "city": "طنطا",
    "budget": "حوالي ٣٠٠٠ جنيه",
    "documents": None,
    "deadlines": None,
    "preferred_times": "بعد الخامسة",
}


@pytest.fixture(scope="module")
def test_engine():
    url = os.environ["TEST_DATABASE_URL"].replace(
        "postgresql://", "postgresql+psycopg://", 1
    )
    engine = create_engine(url, pool_pre_ping=True)
    if "workflows" not in inspect(engine).get_table_names():
        pytest.fail(
            "Table 'workflows' missing; run alembic upgrade head", pytrace=False
        )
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
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield client, lambda user: acting.__setitem__("user", user)
    finally:
        app.dependency_overrides.clear()


def _user(db: Session, role: str = "client") -> User:
    user = User(
        role=role,
        email=f"{uuid.uuid4().hex[:10]}@example.com",
        password_hash="x",
        full_name="أ. محامٍ" if role == "lawyer" else None,
    )
    db.add(user)
    db.commit()
    return user


def _lawyer(
    db: Session,
    *,
    niches=("labor",),
    fee_min: int = 500,
    rating: float | None = None,
    verified: bool = True,
) -> LawyerProfile:
    profile = LawyerProfile(
        user_id=_user(db, role="lawyer").id,
        niches=list(niches),
        city="طنطا",
        fee_min=fee_min,
        fee_max=fee_min * 2,
        years_experience=7,
        rating=rating,
        verified=verified,
    )
    db.add(profile)
    db.commit()
    return profile


def _intake(
    db: Session,
    owner: User,
    approve: bool = True,
    conversation: Conversation | None = None,
) -> Workflow:
    conversation = conversation or Conversation(user_id=owner.id, type="qa")
    db.add(conversation)
    db.flush()
    intake = new_intake_state()
    for f, v in VALUES.items():
        intake["fields"][f] = (
            {"status": "provided", "value": v}
            if v
            else {"status": "not_provided", "value": None}
        )
    intake["complete"] = True
    wf = Workflow(
        kind="intake",
        status="awaiting_approval",
        conversation_id=conversation.id,
        state={
            "phase": "SUMMARY_REVIEW",
            "context": {"messages": []},
            "intake": intake,
        },
    )
    db.add(wf)
    db.flush()
    if approve:
        approve_summary(db, wf.id, dict(VALUES), actor_id=owner.id)
    db.commit()
    return wf


def _ours(resp, *lawyers: LawyerProfile) -> list[dict]:
    mine = {str(p.id) for p in lawyers}
    return [item for item in resp.json()["lawyers"] if item["id"] in mine]


def test_scrum_443_claimed_guest_chat_gets_lawyers(api, db) -> None:
    """The chat began as a guest's: no user until the new account claimed it
    (SCRUM-544: user_id set and guest_session_id cleared in one UPDATE)."""
    client, act_as = api
    guest = GuestSession(
        token_hash=uuid.uuid4().hex,
        device_hash="d",
        expires_at=datetime.now(UTC) + timedelta(days=1),
    )
    db.add(guest)
    db.flush()
    chat = Conversation(guest_session_id=guest.id, type="qa")
    db.add(chat)
    db.commit()
    assert chat.user_id is None

    owner, lawyer = _user(db), _lawyer(db, rating=4.0)
    db.execute(
        update(Conversation)
        .where(Conversation.id == chat.id)
        .values(user_id=owner.id, guest_session_id=None)
        .execution_options(synchronize_session=False)  # as a separate request
    )
    wf = _intake(db, owner, conversation=chat)
    act_as(owner)

    resp = client.get(f"/client/intakes/{wf.id}/lawyers")

    assert resp.status_code == 200
    assert len(_ours(resp, lawyer)) == 1


def test_scrum_443_match_uses_the_client_it_is_given(db) -> None:
    """Not the chat's owner, which is NULL for a guest's chat."""
    owner, lawyer = _user(db), _lawyer(db, rating=4.0)
    wf = _intake(db, owner)
    wf.conversation_id = None
    db.flush()
    found = match_intake(db, wf, client_id=owner.id, now=datetime.now(UTC))
    assert lawyer.id in found.profiles


def test_scrum_352_owner_gets_the_ranked_list(api, db) -> None:
    client, act_as = api
    owner = _user(db)
    wf = _intake(db, owner)
    good = _lawyer(db, fee_min=500, rating=4.0)
    best = _lawyer(db, fee_min=300, rating=4.9)
    unrated = _lawyer(db, fee_min=1000, rating=None)
    too_dear = _lawyer(db, fee_min=5000, rating=5.0)
    other_niche = _lawyer(db, niches=("criminal",), fee_min=300, rating=5.0)
    unverified = _lawyer(db, fee_min=300, rating=5.0, verified=False)
    act_as(owner)

    resp = client.get(f"/client/intakes/{wf.id}/lawyers")

    assert resp.status_code == 200
    body = resp.json()
    assert body["ranking_rule"] == RANKING_RULE_AR
    assert body["notes"] == []
    everyone = (good, best, unrated, too_dear, other_niche, unverified)
    ours = _ours(resp, *everyone)
    assert [item["id"] for item in ours] == [
        str(best.id),
        str(good.id),
        str(unrated.id),
    ]
    assert ours[0]["rating"] == 4.9
    assert ours[2]["rating"] is None
    assert all(item["within_budget"] is True for item in ours)
    assert all(item["nearest"] is False for item in ours)
    # SCRUM-551: every suggested lawyer carries the verified badge flag.
    assert all(item["verified"] is True for item in resp.json()["lawyers"])
    # SCRUM-353: the "why suggested" line, from profile data only.
    assert ours[0]["explanation"] == (
        "تخصص عمل وعمال، الأتعاب 300–600 ج.م وتبدأ في حدود ميزانيتك، "
        "خبرة 7 سنوات، التقييم 4.9 من 5، في طنطا"
    )


def test_scrum_352_lawyers_who_declined_this_intake_are_left_out(api, db) -> None:
    client, act_as = api
    owner = _user(db)
    wf = _intake(db, owner)
    declined = _lawyer(db, rating=5.0)
    other = _lawyer(db, rating=4.0)
    db.add(
        Request(
            client_id=owner.id,
            lawyer_id=declined.id,
            conversation_id=wf.conversation_id,
            intake_id=wf.id,
            status="declined",
            summary={},
        )
    )
    db.commit()
    act_as(owner)

    resp = client.get(f"/client/intakes/{wf.id}/lawyers")

    assert [item["id"] for item in _ours(resp, declined, other)] == [str(other.id)]


def test_scrum_352_deleted_lawyers_never_appear(api, db) -> None:
    """A lawyer who deleted their account is not matched: neither after the
    real deletion, nor if only ``deleted_at`` is set (verified left on)."""
    client, act_as = api
    owner = _user(db)
    wf = _intake(db, owner)
    deleted = _lawyer(db, rating=5.0)
    tombstoned = _lawyer(db, rating=5.0)
    kept = _lawyer(db, rating=4.0)
    delete_user_personal_data(db, user_id=deleted.user_id)
    db.get(User, tombstoned.user_id).deleted_at = datetime(2026, 12, 1)
    db.commit()
    act_as(owner)

    resp = client.get(f"/client/intakes/{wf.id}/lawyers")

    assert resp.status_code == 200
    ours = _ours(resp, deleted, tombstoned, kept)
    assert [item["id"] for item in ours] == [str(kept.id)]


def test_scrum_352_not_approved_is_409(api, db) -> None:
    client, act_as = api
    owner = _user(db)
    wf = _intake(db, owner, approve=False)
    act_as(owner)

    assert client.get(f"/client/intakes/{wf.id}/lawyers").status_code == 409


def test_scrum_352_only_the_owning_client_may_see_matches(api, db) -> None:
    client, act_as = api
    wf = _intake(db, _user(db))
    url = f"/client/intakes/{wf.id}/lawyers"

    act_as(_user(db))
    assert client.get(url).status_code in (403, 404)
    act_as(_user(db, role="lawyer"))
    assert client.get(url).status_code == 403
    act_as(_user(db))
    assert client.get(f"/client/intakes/{uuid.uuid4()}/lawyers").status_code == 404


def test_scrum_352_rating_must_be_between_1_and_5(db) -> None:
    with pytest.raises(IntegrityError):
        _lawyer(db, rating=5.5)
