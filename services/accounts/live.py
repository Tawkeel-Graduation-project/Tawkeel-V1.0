"""Writing about a user next to their "delete my data" (SCRUM-560).

A deletion leaves the user row as a tombstone, so a foreign key to it still
holds: only this lock keeps a request that signed in earlier from saving
something about a user who is gone.
"""

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import User


class AccountDeletedError(Exception):
    """The user deleted their data (HTTP 401 for their own requests)."""


def lock_live_user(db: Session, user_id: uuid.UUID) -> None:
    """Keep the user from being deleted until the caller commits: the deletion
    waits, then finds what the caller wrote. AccountDeletedError if it was
    first. Take it before any other row of theirs but the lawyer profile (the
    lock order in ``services.requests.service``)."""
    # KEY SHARE: waits only for a deletion, which locks the row FOR UPDATE.
    found = db.scalar(
        select(User.id)
        .where(User.id == user_id, User.deleted_at.is_(None))
        .with_for_update(read=True, key_share=True)
    )
    if found is None:
        raise AccountDeletedError
