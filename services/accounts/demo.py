"""Which accounts are demo accounts (SCRUM-443).

The marker is the email domain, ``@demo.tawkeel.test``. Only the demo seed
(``scripts.demo_data``) can create such an address: ``.test`` is a reserved
domain, so registration refuses it. No column is needed.
"""

import uuid

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.orm import InstrumentedAttribute, aliased

from app.db.models import User

DEMO_EMAIL_DOMAIN = "demo.tawkeel.test"


def _is_demo(email: InstrumentedAttribute[str]) -> ColumnElement[bool]:
    return func.lower(email).endswith(f"@{DEMO_EMAIL_DOMAIN}", autoescape=True)


def same_side_as_client(client_id: uuid.UUID) -> ColumnElement[bool]:
    """SQL condition on ``users``: a demo account for a demo client, a real
    account for a real client. The invented lawyers must never reach a real
    client, and a rehearsal must never reach a real lawyer."""
    client = aliased(User)
    client_is_demo = (
        select(_is_demo(client.email)).where(client.id == client_id).scalar_subquery()
    )
    return _is_demo(User.email) == client_is_demo
