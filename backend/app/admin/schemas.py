"""Schemas for admin endpoints."""

from app.core.timestamps import UTCDateTime
from app.lawyer.schemas import LawyerProfileResponse


class AdminLawyerResponse(LawyerProfileResponse):
    """A lawyer profile as an admin sees it: the lawyer's own view plus how to
    reach them and when they registered."""

    email: str
    created_at: UTCDateTime
