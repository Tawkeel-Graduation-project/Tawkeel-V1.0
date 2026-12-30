"""Credits: the free question quota and its ledger (SCRUM-542).

A subject is a user or a guest session. Each has one ``credit_accounts`` row;
every change of its balance happens with that row locked (``SELECT ... FOR
UPDATE``) together with one append-only ``credit_ledger`` row, so parallel
requests are serialized per subject and the balance can never go below 0.

Lock order: the user, then their credit account, as deleting an account does.
Without the user lock, an admin's note could be saved after the deletion cleared
the notes, and the two could deadlock: changing an account row twice checks its
foreign key, which locks the user (SCRUM-560).

- An account's balance is brought up to the monthly allowance at its first
  use in each Cairo month (``monthly_grant``; it never lowers the balance).
- A guest session gets the guest allowance once (``guest_grant``).
- One legal-chat question costs 1 (``question``); a question that got no
  answer is given back (``refund``).
- A charge stays in ``open_charges`` until its question is settled. If that
  never happens (the server stopped, the refund failed), it is given back at
  the account's next use after ``STALE_AFTER``.
- Admins can grant more (``admin_grant``).
- Admins and lawyers are unlimited: nothing is written for them.

Idempotency keys are unique per account, so a replayed key never charges or
grants twice. These functions only flush: **the caller commits right away**
(also after ``CreditsExhaustedError``, to keep a new account or this month's
grant), which releases the row lock.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.db.models import CreditAccount, CreditLedger, User
from services.accounts.live import AccountDeletedError, lock_live_user
from services.credits.types import GUEST_ID_MAX, CreditReason
from services.llm.usage import cairo_month

UNLIMITED_ROLES = frozenset({"admin", "lawyer"})
LEDGER_DEFAULT_LIMIT, LEDGER_MAX_LIMIT = 20, 100
# Longer than a question takes, even when OpenAI times out and the local model
# answers. One that is slower still is charged again by ``keep_charge``.
STALE_AFTER = timedelta(minutes=15)


@dataclass(frozen=True)
class Subject:
    """Who is charged: exactly one of a user id or a guest session id (the
    guest token's ``sub``, as in ``llm_usage.guest_session_id``)."""

    user_id: uuid.UUID | None = None
    guest_session_id: str | None = None

    def __post_init__(self) -> None:
        if (self.user_id is None) == (self.guest_session_id is None):
            raise ValueError("a subject is a user or a guest session")
        if self.guest_session_id is not None and not (
            0 < len(self.guest_session_id) <= GUEST_ID_MAX
        ):
            raise ValueError("guest_session_id must be 1-64 characters")

    @classmethod
    def user(cls, user_id: uuid.UUID) -> Subject:
        return cls(user_id=user_id)

    @classmethod
    def guest(cls, guest_session_id: str) -> Subject:
        return cls(guest_session_id=guest_session_id)

    @property
    def is_guest(self) -> bool:
        return self.guest_session_id is not None


@dataclass(frozen=True)
class Policy:
    monthly: int  # an account's allowance per Cairo month
    guest: int  # a guest session's allowance, once

    @classmethod
    def from_settings(cls) -> Policy:
        from app.core.config import get_settings

        s = get_settings()
        return cls(monthly=s.credits_account_monthly, guest=s.credits_guest_grant)


@dataclass(frozen=True)
class Charge:
    balance: int  # left after this question
    replayed: bool  # the key was already charged: nothing was charged now
    key: str = ""  # the ledger key of this attempt, to settle exactly it


class CreditsExhaustedError(Exception):
    """No credit left. Guests must log in; accounts wait for ``resets_at``."""

    def __init__(self, subject: Subject, resets_at: datetime | None) -> None:
        super().__init__("no credits left")
        self.login_required = subject.is_guest
        self.resets_at = resets_at


class UnknownCursorError(LookupError):
    """``before`` is not one of the user's ledger rows."""


def is_unlimited(user: User) -> bool:
    return user.role in UNLIMITED_ROLES


def resets_at(subject: Subject, now: datetime) -> datetime | None:
    """When an account's next monthly grant applies; None for a guest."""
    if subject.is_guest:
        return None
    return cairo_month(now).end.replace(tzinfo=UTC)


def _column(subject: Subject):
    if subject.is_guest:
        return CreditAccount.guest_session_id, subject.guest_session_id
    return CreditAccount.user_id, subject.user_id


def _add(
    db: Session,
    account: CreditAccount,
    delta: int,
    reason: CreditReason,
    key: str,
    now: datetime,
    *,
    ref_type: str | None = None,
    ref_id: uuid.UUID | None = None,
    note: str | None = None,
) -> CreditLedger:
    account.balance += delta
    account.updated_at = now
    row = CreditLedger(
        account_id=account.id,
        delta=delta,
        reason=reason,
        balance_after=account.balance,
        ref_type=ref_type,
        ref_id=ref_id,
        idempotency_key=key,
        note=note,
    )
    db.add(row)
    db.flush()
    return row


def _find(db: Session, account: CreditAccount, key: str) -> CreditLedger | None:
    return db.scalar(
        select(CreditLedger).where(
            CreditLedger.account_id == account.id, CreditLedger.idempotency_key == key
        )
    )


def _refund_key(question: str) -> str:
    return question.replace("question:", "refund:", 1)


def _stale(account: CreditAccount, now: datetime) -> list[str]:
    """The ledger keys of charges nobody settled in time."""
    return [
        key
        for key, at in account.open_charges.items()
        if now - datetime.fromisoformat(at) >= STALE_AFTER
    ]


def _close(account: CreditAccount, *keys: str) -> None:
    # A new dict: the ORM doesn't see changes inside a JSONB value.
    account.open_charges = {
        k: at for k, at in account.open_charges.items() if k not in keys
    }


def _give_back_stale(db: Session, account: CreditAccount, now: datetime) -> None:
    for key in _stale(account, now):
        question = _find(db, account, key)
        refund = _refund_key(key)
        if question is not None and _find(db, account, refund) is None:
            _add(
                db,
                account,
                1,
                CreditReason.REFUND,
                refund,
                now,
                ref_type=question.ref_type,
                ref_id=question.ref_id,
            )
        _close(account, key)
    db.flush()


def _select_locked(db: Session, subject: Subject) -> CreditAccount | None:
    column, value = _column(subject)
    return db.scalar(
        select(CreditAccount)
        .where(column == value)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def _existing_account(db: Session, subject: Subject) -> CreditAccount | None:
    """The subject's account, locked; None if they have none, or deleted their
    data meanwhile."""
    if subject.user_id is not None:
        try:
            lock_live_user(db, subject.user_id)
        except AccountDeletedError:
            return None
    return _select_locked(db, subject)


def _locked_account(
    db: Session, subject: Subject, policy: Policy, now: datetime
) -> CreditAccount:
    """The subject's account, created if missing and locked, with stale charges
    given back and this month's grant applied (an account) or the one-time
    grant (a guest). AccountDeletedError if the user deleted their data."""
    if subject.user_id is not None:
        lock_live_user(db, subject.user_id)
    column, value = _column(subject)
    # Safe under concurrency: one insert wins, the others wait and do nothing.
    created = db.execute(
        insert(CreditAccount)
        .values(id=uuid.uuid4(), **{column.key: value}, balance=0)
        .on_conflict_do_nothing(index_elements=[column.key])
        .returning(CreditAccount.id)
    ).scalar()
    account = _select_locked(db, subject)
    # Before the grant, which then tops up to the allowance and not above it.
    _give_back_stale(db, account, now)
    if subject.is_guest:
        if created is not None and policy.guest > 0:
            _add(
                db, account, policy.guest, CreditReason.GUEST_GRANT, "guest_grant", now
            )
        return account
    period = cairo_month(now).key
    # Only forward ("YYYY-MM" sorts by date): a request that read the clock
    # before the new month's grant, then waited for the lock, changes nothing.
    if account.period is None or account.period < period:
        top_up = policy.monthly - account.balance
        if top_up > 0:
            _add(
                db,
                account,
                top_up,
                CreditReason.MONTHLY_GRANT,
                f"monthly:{period}",
                now,
            )
        account.period = period
        db.flush()
    return account


def _attempt(db: Session, account: CreditAccount, idempotency_key: str):
    """The key's open attempt: ``(question key, refund key, charged)``.

    A question given back (a failure) may be retried with the same
    Idempotency-Key: each retry is a new attempt, ``question:<key>``, then
    ``question:<key>#2`` ... (refund keys alike). ``charged``: the latest
    attempt is charged and not given back, so the key is a replay.
    """
    n = 1
    while True:
        suffix = "" if n == 1 else f"#{n}"
        question, refund = (
            f"question:{idempotency_key}{suffix}",
            (f"refund:{idempotency_key}{suffix}"),
        )
        if _find(db, account, question) is None:
            return question, refund, False
        if _find(db, account, refund) is None:
            return question, refund, True
        n += 1


def consume_credit(
    db: Session,
    subject: Subject,
    idempotency_key: str,
    *,
    ref_type: str | None = None,
    ref_id: uuid.UUID | None = None,
    now: datetime | None = None,
    policy: Policy | None = None,
) -> Charge:
    """Charge one question. A key already charged (and not given back)
    returns that charge (``replayed=True``) and charges nothing; a key whose
    charge was given back is charged again, as a new attempt.
    CreditsExhaustedError at 0. The caller commits right away, in both cases."""
    now = now or datetime.now(UTC)
    account = _locked_account(db, subject, policy or Policy.from_settings(), now)
    key, _, charged = _attempt(db, account, idempotency_key)
    if charged:
        balance = _find(db, account, key).balance_after
        return Charge(balance=balance, replayed=True, key=key)
    if account.balance < 1:
        raise CreditsExhaustedError(subject, resets_at(subject, now))
    row = _add(
        db,
        account,
        -1,
        CreditReason.QUESTION,
        key,
        now,
        ref_type=ref_type,
        ref_id=ref_id,
    )
    account.open_charges = {**account.open_charges, key: now.isoformat()}
    db.flush()
    return Charge(balance=row.balance_after, replayed=False, key=key)


def keep_charge(
    db: Session,
    subject: Subject,
    idempotency_key: str,
    *,
    attempt: str,
    now: datetime | None = None,
) -> int | None:
    """The question got its answer: settle its charge (``attempt``, the
    ``Charge.key``). The caller commits right away.

    If it took so long that the credit was given back meanwhile, charge it
    again and return the new balance; not if the client resent the question
    and pays for that one, nor if no credit is left. Else None."""
    account = _existing_account(db, subject)
    if account is None:
        return None
    if attempt in account.open_charges:
        _close(account, attempt)
        db.flush()
        return None
    given_back = _find(db, account, _refund_key(attempt))
    if given_back is None:
        return None
    key, _, charged = _attempt(db, account, idempotency_key)
    if charged or account.balance < 1:
        return None
    row = _add(
        db,
        account,
        -1,
        CreditReason.QUESTION,
        key,
        now or datetime.now(UTC),
        ref_type=given_back.ref_type,
        ref_id=given_back.ref_id,
    )
    return row.balance_after


def refund_credit(
    db: Session,
    subject: Subject,
    idempotency_key: str,
    *,
    ref_type: str | None = None,
    ref_id: uuid.UUID | None = None,
    attempt: str | None = None,
    now: datetime | None = None,
) -> int | None:
    """Give back the question charged with this key (its latest attempt, and
    only if that is ``attempt`` when given): the new balance, or None when
    there is nothing to give back (never charged, or already refunded). The
    caller commits right away."""
    now = now or datetime.now(UTC)
    account = _existing_account(db, subject)
    if account is None:
        return None
    question, refund, charged = _attempt(db, account, idempotency_key)
    if not charged or attempt not in (None, question):
        return None
    _close(account, question)
    row = _add(
        db,
        account,
        1,
        CreditReason.REFUND,
        refund,
        now,
        ref_type=ref_type,
        ref_id=ref_id,
    )
    return row.balance_after


def grant_credits(
    db: Session,
    user_id: uuid.UUID,
    amount: int,
    *,
    idempotency_key: str,
    note: str | None = None,
    now: datetime | None = None,
    policy: Policy | None = None,
) -> tuple[int, bool]:
    """An admin grant: (balance after, replayed). This month's grant is applied
    first, so the extra credits are on top of it. The caller commits.
    AccountDeletedError if the user deleted their data."""
    now = now or datetime.now(UTC)
    subject = Subject.user(user_id)
    account = _locked_account(db, subject, policy or Policy.from_settings(), now)
    key = f"admin:{idempotency_key}"
    prior = _find(db, account, key)
    if prior is not None:
        return prior.balance_after, True
    row = _add(db, account, amount, CreditReason.ADMIN_GRANT, key, now, note=note)
    return row.balance_after, False


def restore_allowance(
    db: Session,
    user_id: uuid.UUID,
    *,
    idempotency_key: str,
    now: datetime | None = None,
) -> int:
    """Bring a user's balance back up to what their latest monthly grant left,
    as an ``admin_grant`` row: for ``scripts.reset_demo`` only. Returns the
    credits added (0 with no account or nothing spent). The caller commits."""
    account = _existing_account(db, Subject.user(user_id))
    if account is None:
        return 0
    account.open_charges = {}  # restored below, so never given back as well
    db.flush()
    allowance = db.scalar(
        select(CreditLedger.balance_after)
        .where(
            CreditLedger.account_id == account.id,
            CreditLedger.reason == CreditReason.MONTHLY_GRANT,
        )
        .order_by(CreditLedger.created_at.desc(), CreditLedger.id.desc())
        .limit(1)
    )
    missing = (allowance or 0) - account.balance
    if missing <= 0:
        return 0
    _add(
        db,
        account,
        missing,
        CreditReason.ADMIN_GRANT,
        f"admin:{idempotency_key}",
        now or datetime.now(UTC),
    )
    return missing


def balance_of(
    db: Session,
    subject: Subject,
    *,
    now: datetime | None = None,
    policy: Policy | None = None,
) -> int:
    """What the next question would see, without writing anything (stale
    charges and the monthly grant are applied lazily, at the next charge)."""
    now = now or datetime.now(UTC)
    policy = policy or Policy.from_settings()
    column, value = _column(subject)
    account = db.scalar(select(CreditAccount).where(column == value))
    if account is None:
        return policy.guest if subject.is_guest else policy.monthly
    balance = account.balance + len(_stale(account, now))
    if subject.is_guest:
        return balance
    if account.period is None or account.period < cairo_month(now).key:
        return max(balance, policy.monthly)
    return balance


def list_ledger(
    db: Session,
    user_id: uuid.UUID,
    *,
    limit: int = LEDGER_DEFAULT_LIMIT,
    before: uuid.UUID | None = None,
) -> tuple[list[CreditLedger], uuid.UUID | None]:
    """The user's own ledger rows, newest first, and the cursor of the next
    page (``before`` = the id of the last row already shown)."""
    stmt = (
        select(CreditLedger)
        .join(CreditAccount, CreditLedger.account_id == CreditAccount.id)
        .where(CreditAccount.user_id == user_id)
    )
    if before is not None:
        cursor = db.execute(
            select(CreditLedger.created_at, CreditLedger.id)
            .join(CreditAccount, CreditLedger.account_id == CreditAccount.id)
            .where(CreditLedger.id == before, CreditAccount.user_id == user_id)
        ).first()
        if cursor is None:
            raise UnknownCursorError(before)
        stmt = stmt.where(
            (CreditLedger.created_at < cursor.created_at)
            | (
                (CreditLedger.created_at == cursor.created_at)
                & (CreditLedger.id < cursor.id)
            )
        )
    rows = list(
        db.scalars(
            stmt.order_by(CreditLedger.created_at.desc(), CreditLedger.id.desc()).limit(
                limit + 1
            )
        )
    )
    more = len(rows) > limit
    rows = rows[:limit]
    return rows, (rows[-1].id if more and rows else None)
