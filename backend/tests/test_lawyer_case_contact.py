"""The lawyer sees the client's name and email on an accepted case (SCRUM-360)."""

import uuid
from datetime import UTC, datetime
from unittest.mock import Mock

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.db.models import Case, LawyerProfile, User
from app.db.session import get_db
from app.lawyer.schemas import LawyerRequestResponse
from app.main import app


def test_own_case_includes_client_contact() -> None:
    lawyer = User(
        id=uuid.uuid4(), email="l@example.com", role="lawyer", password_hash="h"
    )
    profile = LawyerProfile(id=uuid.uuid4(), user_id=lawyer.id)
    now = datetime.now(UTC)
    case = Case(
        id=uuid.uuid4(),
        request_id=uuid.uuid4(),
        lawyer_id=profile.id,
        status="open",
        summary={"fields": {}},
        notes=None,
        created_at=now,
        updated_at=now,
    )
    db = Mock(spec=Session)
    db.scalar.side_effect = [case, profile]
    db.execute.return_value.all.return_value = [
        (case.request_id, "مريم أمجد", "mariam@example.com")
    ]
    app.dependency_overrides[get_current_user] = lambda: lawyer
    app.dependency_overrides[get_db] = lambda: db
    try:
        with TestClient(app) as client:
            resp = client.get(f"/lawyer/cases/{case.id}")
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 200
    assert resp.json()["client_name"] == "مريم أمجد"
    assert resp.json()["client_email"] == "mariam@example.com"


def test_request_before_acceptance_never_has_client_contact() -> None:
    assert "client_email" not in LawyerRequestResponse.model_fields
    assert "client_name" not in LawyerRequestResponse.model_fields
