"""Which accounts are not real people (SCRUM-443).

The marker is the email domain. ``.test`` is reserved, so registration refuses
it and only our seeds can create such an address: ``@demo.tawkeel.test`` for the
demo accounts (``scripts.demo_data``), ``@tawkeel.test`` for the development ones
(``scripts.seed``). Everyone else is real. No column is needed.
"""

import uuid

from sqlalchemy import ColumnElement, case, func, select
from sqlalchemy.orm import InstrumentedAttribute, aliased

from app.db.models import User

DEMO_EMAIL_DOMAIN = "demo.tawkeel.test"
RESERVED_TLD = ".test"


def _side(email: InstrumentedAttribute[str]) -> ColumnElement[str]:
    """``demo``, ``test`` (any other ``.test`` address) or ``real``."""
    lowered = func.lower(email)
    return case(
        (lowered.endswith(f"@{DEMO_EMAIL_DOMAIN}", autoescape=True), "demo"),
        (lowered.endswith(RESERVED_TLD, autoescape=True), "test"),
        else_="real",
    )


def same_side_as_client(client_id: uuid.UUID) -> ColumnElement[bool]:
    """SQL condition on ``users``: a real account for a real client, a demo
    account for a demo client, another ``.test`` account for a ``.test`` client.
    The invented lawyers must never reach a real client, and a rehearsal must
    never reach a real lawyer (nor list the development ones)."""
    client = aliased(User)
    client_side = (
        select(_side(client.email)).where(client.id == client_id).scalar_subquery()
    )
    return _side(User.email) == client_side
