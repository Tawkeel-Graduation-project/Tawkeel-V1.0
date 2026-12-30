"""Lawyer matching scenarios, end to end (SCRUM-354, PRD C7, story SCRUM-255).

The cases live in ``tests/data/matching_scenarios.toml``, which explains its
own format, so people can read and add cases without reading this file. Each
case runs through the real code: ``parse_budget`` -> ``match_lawyers`` ->
``explain``. The cases marked ``database = true`` also run through
``match_intake`` against PostgreSQL, from a real approved intake. Cases with
unverified or deleted lawyers (which the database query removes before
matching) run only there.
"""

import os
import tomllib
import uuid
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from services.availability.slots import WeeklySlot
from services.matching.budget import parse_budget
from services.matching.explanation import explain
from services.matching.rules import (
    NOTES_AR,
    Candidate,
    Criteria,
    MatchResult,
    match_lawyers,
)

SCENARIOS = Path(__file__).parent / "data" / "matching_scenarios.toml"
DATA = tomllib.loads(SCENARIOS.read_text(encoding="utf-8"))
NOW: datetime = DATA["now"]
POOL: dict[str, dict] = DATA["lawyer"]
CASES: list[dict] = DATA["case"]
# Notes that depend on every lawyer in the database, not just the case's own:
# a database case can't expect them, because the test database is shared.
POOL_WIDE_NOTES = {"no_niche_match", "no_budget_fit", "no_fee_info"}


def _hidden(name: str) -> bool:
    """Unverified or deleted: only the database query removes these."""
    lawyer = POOL[name]
    return not lawyer.get("verified", True) or lawyer.get("deleted", False)


PURE_CASES = [c for c in CASES if not any(_hidden(n) for n in c["lawyers"])]
DATABASE_CASES = [c for c in CASES if c.get("database")]

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")  # 0 = Monday

# One case per item in the ticket's "Cases must cover" list. Renaming or
# deleting one of these fails the test, so coverage can't drop silently.
REQUIRED = {
    "niche filter": "niche-filter",
    "unsure niche": "niche-unsure",
    "budget fit": "budget-fit-arabic-digits",
    "budget as a range": "budget-range-with-alf",
    "budget with ألف": "budget-thousands-word",
    "no readable budget": "budget-unreadable",
    "nobody fits the budget": "nobody-fits-budget",
    "nobody in the niche has fees": "nobody-in-niche-has-fees",
    "order by rating, unrated last": "order-unrated-last",
    "then next free slot": "order-next-free-slot",
    "no slots last": "order-no-slots-last",
    "time off skipped": "order-time-off-skipped",
    "ties by id": "order-ties-by-number",
    "no paid placement": "no-paid-placement",
    "unverified never appear": "unverified-never-appear",
    "deleted never appear": "deleted-never-appear",
    "why line uses only profile fields": "why-line-ignores-client-text",
}


def _number(name: str) -> int:
    """L07 -> 7. The id order is the number order, so ties read naturally."""
    return int(name.removeprefix("L"))


def _slots(lawyer: dict) -> tuple[WeeklySlot, ...]:
    slots = []
    for text in lawyer.get("slots", []):
        day, hours = text.split()
        start, end = hours.split("-")
        slots.append(WeeklySlot.parse(WEEKDAYS.index(day), start, end))
    return tuple(slots)


def _time_off(lawyer: dict) -> tuple[tuple[datetime, datetime], ...]:
    return tuple((start, end) for start, end in lawyer.get("time_off", []))


def _candidate(name: str) -> Candidate:
    lawyer = POOL[name]
    return Candidate(
        id=uuid.UUID(int=_number(name)),
        niches=tuple(lawyer.get("niches", ())),
        fee_min=lawyer.get("fee_min"),
        fee_max=lawyer.get("fee_max"),
        years_experience=lawyer.get("years"),
        city=lawyer.get("city"),
        rating=lawyer.get("rating"),
        slots=_slots(lawyer),
        blocks=_time_off(lawyer),
    )


def _check(case: dict, result: MatchResult, names: dict[uuid.UUID, str]) -> None:
    """Compare a result with the case; a failure names the case and shows
    the expected and actual order."""
    label = f"case {case['name']!r} ({case['why']})"
    got = [names[m.candidate.id] for m in result.matches]
    assert got == case["expect"], (
        f"{label}\n  expected order: {case['expect']}\n  actual order:   {got}"
    )
    assert result.notes == case.get("notes", []), (
        f"{label}\n  expected notes: {case.get('notes', [])}\n"
        f"  actual notes:   {result.notes}"
    )
    lines = {
        names[m.candidate.id]: explain(m, niche=case.get("niche"))
        for m in result.matches
    }
    for name, line in case.get("why_line", {}).items():
        assert lines.get(name) == line, (
            f"{label}\n  why line for {name}:\n"
            f"    expected: {line}\n    actual:   {lines.get(name)}"
        )


# --- The file itself -----------------------------------------------------------


def test_scrum_354_every_required_item_has_a_case() -> None:
    names = [c["name"] for c in CASES]
    assert len(names) == len(set(names)), "case names must be unique"
    missing = {item: n for item, n in REQUIRED.items() if n not in names}
    assert not missing, f"no case for: {missing}"


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["name"])
def test_scrum_354_case_is_well_formed(case: dict) -> None:
    assert case["why"].strip()
    assert len(case["lawyers"]) == len(set(case["lawyers"])), "a lawyer is listed twice"
    unknown = set(case["lawyers"]) - POOL.keys()
    assert not unknown, f"lawyers not in the pool: {unknown}"
    assert set(case["expect"]) <= set(case["lawyers"])
    assert set(case.get("notes", [])) <= NOTES_AR.keys()
    assert set(case.get("why_line", {})) <= set(case["expect"])
    hidden = [n for n in case["lawyers"] if _hidden(n)]
    # Only the database run removes these; the pure run would keep them.
    assert not hidden or case.get("database"), (
        f"{hidden} are unverified or deleted: mark the case database = true"
    )
    if case.get("database"):
        # Other lawyers in the shared test database must not change the
        # result: at least one of the case's lawyers is shown, and no note
        # that depends on the whole pool is expected.
        assert case["expect"], "a database case must expect at least one lawyer"
        assert not POOL_WIDE_NOTES & set(case.get("notes", [])), (
            f"a database case can't expect {sorted(POOL_WIDE_NOTES)}"
        )


def test_scrum_354_pool_dates_are_dates() -> None:
    assert NOW.tzinfo is not None
    for name, lawyer in POOL.items():
        assert isinstance(lawyer.get("joined"), date), name
        for start, end in _time_off(lawyer):
            assert start.tzinfo and end.tzinfo and start < end, name


# --- Pure run: parse_budget -> match_lawyers -> explain -------------------------


@pytest.mark.parametrize("case", PURE_CASES, ids=lambda c: c["name"])
def test_scrum_354_scenario(case: dict) -> None:
    candidates = [_candidate(n) for n in case["lawyers"]]
    criteria = Criteria(
        niche=case.get("niche"), budget_max=parse_budget(case["budget"])
    )
    result = match_lawyers(candidates, criteria, now=NOW)
    _check(case, result, {c.id: n for n, c in zip(case["lawyers"], candidates)})


# --- Database run: unverified and deleted lawyers ------------------------------

test_db_url = os.environ.get("TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(
    not test_db_url and not os.environ.get("CI"),
    reason="TEST_DATABASE_URL is not set; skipping database scenarios.",
)


@pytest.fixture(scope="module")
def db_engine():
    if not test_db_url:
        pytest.fail("TEST_DATABASE_URL is required in CI but was not set.")
    from sqlalchemy import create_engine, inspect

    engine = create_engine(
        test_db_url.replace("postgresql://", "postgresql+psycopg://", 1),
        pool_pre_ping=True,
    )
    if "lawyer_profiles" not in inspect(engine).get_table_names():
        pytest.fail("Table 'lawyer_profiles' missing; run alembic upgrade head")
    yield engine
    engine.dispose()


@pytest.fixture
def db(db_engine):
    from sqlalchemy.orm import Session

    connection = db_engine.connect()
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


def _store_lawyer(db, name: str):
    from app.db.models import AvailabilityBlock, AvailabilitySlot, LawyerProfile, User

    lawyer = POOL[name]
    user = User(
        role="lawyer",
        email=f"{uuid.uuid4().hex[:10]}@example.com",
        password_hash="x",
        full_name=f"محامٍ {name}",
        deleted_at=datetime(2026, 12, 1) if lawyer.get("deleted") else None,
    )
    db.add(user)
    db.flush()
    profile = LawyerProfile(
        user_id=user.id,
        niches=list(lawyer.get("niches", ())),
        city=lawyer.get("city"),
        fee_min=lawyer.get("fee_min"),
        fee_max=lawyer.get("fee_max"),
        years_experience=lawyer.get("years"),
        rating=lawyer.get("rating"),
        verified=lawyer.get("verified", True),
        # The sign-up date: stored, so a ranking that used it would show here.
        created_at=datetime.combine(lawyer["joined"], datetime.min.time()),
    )
    db.add(profile)
    db.flush()
    for slot in _slots(lawyer):
        db.add(
            AvailabilitySlot(
                lawyer_id=profile.id,
                weekday=slot.weekday,
                start_time=slot.start,
                end_time=slot.end,
            )
        )
    for start, end in _time_off(lawyer):  # stored as naive UTC
        db.add(
            AvailabilityBlock(
                lawyer_id=profile.id,
                starts_at=start.astimezone(UTC).replace(tzinfo=None),
                ends_at=end.astimezone(UTC).replace(tzinfo=None),
            )
        )
    db.flush()
    return profile


def _approved_intake(db, case: dict):
    from services.intake.agent import new_intake_state
    from services.intake.summary import approve_summary

    from app.db.models import Conversation, User, Workflow

    owner = User(
        role="client", email=f"{uuid.uuid4().hex[:10]}@example.com", password_hash="x"
    )
    db.add(owner)
    db.flush()
    values = {
        "facts": "فصلني صاحب العمل بدون إخطار",
        "niche": case.get("niche"),
        "parties": "صاحب العمل",
        "key_dates": "يناير 2026",
        "urgency": "soon",
        # The client's own city, which no lawyer in the pool lists, so a
        # why line that leaked client text would show it.
        "city": "المنصورة",
        "budget": case["budget"],
        "documents": None,
        "deadlines": None,
        "preferred_times": None,
    }
    conversation = Conversation(user_id=owner.id, type="qa")
    db.add(conversation)
    db.flush()
    intake = new_intake_state()
    for key, value in values.items():
        intake["fields"][key] = (
            {"status": "provided", "value": value}
            if value
            else {"status": "not_provided", "value": None}
        )
    intake["complete"] = True
    run = Workflow(
        kind="intake",
        status="awaiting_approval",
        conversation_id=conversation.id,
        state={
            "phase": "SUMMARY_REVIEW",
            "context": {"messages": []},
            "intake": intake,
        },
    )
    db.add(run)
    db.flush()
    approve_summary(db, run.id, dict(values), actor_id=owner.id)
    db.flush()
    return run


@needs_db
@pytest.mark.parametrize("case", DATABASE_CASES, ids=lambda c: c["name"])
def test_scrum_354_database_scenario(case: dict, db) -> None:
    """The test database may hold other lawyers, so only this case's lawyers
    are compared. The cases use a budget every listed verified lawyer fits,
    so other lawyers can't push them out of the list."""
    from services.matching.service import match_intake

    from app.db.models import Conversation

    names = {_store_lawyer(db, n).id: n for n in case["lawyers"]}
    run = _approved_intake(db, case)
    client_id = db.get(Conversation, run.conversation_id).user_id
    result = match_intake(db, run, client_id=client_id, now=NOW).result
    ours = MatchResult(
        [m for m in result.matches if m.candidate.id in names], result.notes
    )
    _check(case, ours, names)
