"""The meetings migration on a database that already has meetings (SCRUM-381)."""

import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from test_migrations_integration import (  # skips without a database
    _finish,
    _start,
    empty_database,  # noqa: F401 - a fixture
)

BEFORE, AFTER = "b8e2c5f9a417", "e4a7c1d95b38"
TEN = datetime(2026, 11, 3, 10)
HALF_HOUR = timedelta(minutes=30)


class Old:
    """A database from before the migration, with requests and meetings."""

    def __init__(self, url) -> None:
        self.url = url
        assert self.alembic("upgrade", BEFORE)[0] == 0
        self.engine = create_engine(url)
        self.meetings: dict[str, uuid.UUID] = {}

    def alembic(self, *arguments: str, **env: str) -> tuple[int, str]:
        return _finish(_start(self.url, *arguments, **env))

    def run(self, sql: str, **values):
        with self.engine.begin() as conn:
            result = conn.execute(text(sql), values)
            return result.mappings().all() if result.returns_rows else None

    def person(self, role: str) -> uuid.UUID:
        """A client's user id, or a lawyer's profile id."""
        user, profile = uuid.uuid4(), uuid.uuid4()
        self.run(
            "INSERT INTO users (id, email, password_hash, role)"
            " VALUES (:id, :email, 'x', :role)",
            id=user,
            email=f"{user}@example.com",
            role=role,
        )
        if role == "client":
            return user
        self.run(
            "INSERT INTO lawyer_profiles (id, user_id, verified, verification_status)"
            " VALUES (:id, :user, true, 'approved')",
            id=profile,
            user=user,
        )
        return profile

    def request(self, client: uuid.UUID, lawyer: uuid.UUID) -> uuid.UUID:
        request = uuid.uuid4()
        self.run(
            "INSERT INTO requests (id, client_id, lawyer_id, status, created_at)"
            " VALUES (:id, :client, :lawyer, 'accepted', '2026-10-01')",
            id=request,
            client=client,
            lawyer=lawyer,
        )
        return request

    def meeting(self, name, request, start=TEN, end=None, status="booked") -> None:
        self.meetings[name] = uuid.uuid4()
        self.run(
            "INSERT INTO meetings (id, request_id, starts_at, ends_at, status)"
            " VALUES (:id, :request, :start, :end, :status)",
            id=self.meetings[name],
            request=request,
            start=start,
            end=end or start + HALF_HOUR,
            status=status,
        )

    def rows(self) -> list[dict]:
        return [
            dict(r)
            for r in self.run(
                "SELECT id, request_id, starts_at, ends_at, status FROM meetings"
                " ORDER BY id"
            )
        ]

    def revision(self) -> str:
        return self.run("SELECT version_num FROM alembic_version")[0]["version_num"]


@pytest.fixture
def old(empty_database):  # noqa: F811
    database = Old(empty_database)
    yield database
    database.engine.dispose()


def test_scrum_381_good_meetings_are_kept_up_and_down(old) -> None:
    client, lawyer = old.person("client"), old.person("lawyer")
    request = old.request(client, lawyer)
    old.meeting("booked", request)
    old.meeting("right after", old.request(client, lawyer), TEN + HALF_HOUR)
    # Cancelled ones take no time, whatever they look like.
    old.meeting("cancelled", request, status="cancelled")
    old.meeting("reversed", request, TEN, TEN - HALF_HOUR, status="cancelled")
    before = old.rows()

    code, output = old.alembic("upgrade", AFTER)

    assert code == 0, output
    assert old.rows() == before
    for row in old.run("SELECT client_id, lawyer_id, created_at FROM meetings"):
        # When it was booked isn't known: the request's own date.
        assert row == {
            "client_id": client,
            "lawyer_id": lawyer,
            "created_at": datetime(2026, 10, 1),
        }

    code, output = old.alembic("downgrade", BEFORE)
    assert code == 0, output
    assert old.rows() == before
    assert old.alembic("upgrade", AFTER)[0] == 0  # and up again
    assert old.rows() == before


def test_scrum_381_bad_meetings_stop_the_upgrade_before_it_changes_anything(
    old,
) -> None:
    client, lawyer = old.person("client"), old.person("lawyer")

    def request(client=None, lawyer=None):
        return old.request(
            client or old.person("client"), lawyer or old.person("lawyer")
        )

    old.meeting("fine", request())
    old.meeting("equal", request(), TEN, TEN)
    old.meeting("reversed", request(), TEN, TEN - HALF_HOUR)
    old.meeting("same lawyer 1", request(lawyer=lawyer))
    old.meeting("same lawyer 2", request(lawyer=lawyer), TEN + HALF_HOUR / 2)
    old.meeting("same client 1", request(client=client))
    old.meeting("same client 2", request(client=client), TEN - HALF_HOUR / 2)
    twice = request()
    old.meeting("same request 1", twice)
    old.meeting("same request 2", twice, TEN + timedelta(days=1))
    old.meeting("status", request(), status="done")
    before = old.rows()

    code, output = old.alembic("upgrade", AFTER)

    assert code != 0
    assert "Nothing was changed" in output and "docs/meetings.md" in output
    for name, meeting_id in old.meetings.items():
        assert (str(meeting_id) in output) == (name != "fine"), name
    assert old.revision() == BEFORE
    assert old.rows() == before

    # What the docs say to do: a person decides which ones to cancel.
    keep = [old.meetings[n] for n in ("fine", "same lawyer 1", "same client 1")]
    old.run(
        "UPDATE meetings SET status = 'cancelled' WHERE id <> ALL(:keep)", keep=keep
    )
    code, output = old.alembic("upgrade", AFTER)
    assert code == 0, output
    assert len(old.rows()) == len(before)  # nothing deleted


def test_scrum_381_no_btree_gist_no_changes(old) -> None:
    """A hosted database where this user may not install the extension."""
    old.meeting("booked", old.request(old.person("client"), old.person("lawyer")))
    role = f"plain_{uuid.uuid4().hex[:8]}"
    old.run(f"CREATE ROLE {role} LOGIN PASSWORD 'plain'")
    try:
        old.run(f"GRANT ALL ON ALL TABLES IN SCHEMA public TO {role}")
        plain = old.url.set(username=role, password="plain")
        code, output = _finish(_start(plain, "upgrade", AFTER))
        assert code != 0
        assert "btree_gist" in output and "Nothing was changed" in output
        assert "docs/meetings.md" in output
        assert old.revision() == BEFORE

        # The way out in the docs: its owner installs it, then migrates.
        old.run("CREATE EXTENSION btree_gist")
        assert old.alembic("upgrade", AFTER)[0] == 0
    finally:
        old.run(f"DROP OWNED BY {role}")
        old.run(f"DROP ROLE {role}")


def test_scrum_381_the_database_itself_refuses_a_double_booking(old) -> None:
    client, lawyer = old.person("client"), old.person("lawyer")
    first = old.request(client, lawyer)
    code, output = old.alembic("upgrade", AFTER)
    assert code == 0, output

    def book(request, client, lawyer, start=TEN, minutes=30, status="booked"):
        old.run(
            "INSERT INTO meetings"
            " (id, request_id, client_id, lawyer_id, starts_at, ends_at, status)"
            " VALUES (gen_random_uuid(), :r, :c, :l, :s, :e, :status)",
            r=request,
            c=client,
            l=lawyer,
            s=start,
            e=start + timedelta(minutes=minutes),
            status=status,
        )

    def refused(constraint, *args, **kwargs) -> None:
        with pytest.raises(IntegrityError, match=constraint):
            book(*args, **kwargs)

    book(first, client, lawyer)
    later = TEN + timedelta(minutes=15)
    new_client, new_lawyer = old.person("client"), old.person("lawyer")
    refused(
        "ex_meetings_lawyer", old.request(new_client, lawyer), new_client, lawyer, later
    )
    refused(
        "ex_meetings_client", old.request(client, new_lawyer), client, new_lawyer, later
    )
    refused(
        "uq_meetings_booked_request", first, client, lawyer, TEN + timedelta(days=1)
    )
    refused("ck_meetings_times", first, client, lawyer, minutes=0)
    refused("ck_meetings_status", first, client, lawyer, status="done")
    # Touching meetings and cancelled ones are fine.
    book(old.request(client, lawyer), client, lawyer, TEN + HALF_HOUR)
    book(first, client, lawyer, status="cancelled")
