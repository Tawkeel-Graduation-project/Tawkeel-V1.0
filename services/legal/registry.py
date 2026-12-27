"""Versioned legal texts: terms, privacy notice, share-summary consent (SCRUM-558)
and the guest notice (SCRUM-538).

Each version is a file ``texts/<doc>/<version>.ar.md`` that never changes once
published: a change is a new file and a new entry in ``CURRENT``. Consents
store the version and the SHA-256 of the exact text served.
"""

import hashlib
from dataclasses import dataclass
from functools import cache
from pathlib import Path

TEXTS_DIR = Path(__file__).parent / "texts"

TERMS = "terms"
PRIVACY = "privacy"
SHARE_SUMMARY = "share_summary"
# Accepted once per guest session before the first question (SCRUM-538);
# stored on the guest session, not in ``consents``.
GUEST_NOTICE = "guest_notice"
DOCS = (TERMS, PRIVACY, SHARE_SUMMARY, GUEST_NOTICE)
# Accepted once per account; the rest of the app needs the current ones.
ACCOUNT_DOCS = (TERMS, PRIVACY)

CURRENT: dict[str, str] = {
    TERMS: "terms-2026-12-v1",
    PRIVACY: "privacy-2026-12-v1",
    SHARE_SUMMARY: "share-summary-2026-12-v1",
    GUEST_NOTICE: "guest-notice-2026-12-v1",
}

# DRAFT — PENDING LEGAL REVIEW. The current guest notice (guest-notice-2026-12-v1)
# was written by the team, not a lawyer; its text starts with a DRAFT banner.
# Publish the approved text as a new file and version (v2, which also makes
# every guest accept it again) and remove the document from this set.
DRAFT_PENDING_LEGAL_REVIEW: frozenset[str] = frozenset({GUEST_NOTICE})


@dataclass(frozen=True)
class LegalText:
    doc: str
    version: str
    text: str
    sha256: str


class UnknownLegalTextError(LookupError):
    """No such document or version (HTTP 404)."""


class StaleVersionError(ValueError):
    """The user saw a version that is no longer current (HTTP 409)."""

    def __init__(self, docs: tuple[str, ...] | list[str]) -> None:
        self.versions = {doc: CURRENT[doc] for doc in docs}
        super().__init__(f"Not the current version: {self.versions}")


@cache
def _all() -> dict[tuple[str, str], LegalText]:
    texts = {}
    for doc in DOCS:
        for path in sorted((TEXTS_DIR / doc).glob("*.ar.md")):
            raw = path.read_bytes()
            version = path.name.removesuffix(".ar.md")
            texts[doc, version] = LegalText(
                doc, version, raw.decode("utf-8"), hashlib.sha256(raw).hexdigest()
            )
    return texts


def get_text(doc: str, version: str | None = None) -> LegalText:
    """A document's text; the current version when ``version`` is None."""
    if doc not in CURRENT:
        raise UnknownLegalTextError(f"Unknown document: {doc}")
    found = _all().get((doc, version or CURRENT[doc]))
    if found is None:
        raise UnknownLegalTextError(f"Unknown version of {doc}")
    return found


def current_versions(docs: tuple[str, ...] | list[str] = DOCS) -> dict[str, str]:
    return {doc: CURRENT[doc] for doc in docs}


def check_current(doc: str, version: str | None) -> LegalText:
    """The current text of ``doc``; StaleVersionError if ``version`` is older.

    ``None`` means "the current one" (callers that predate versioning).
    """
    if version is not None and version != CURRENT[doc]:
        raise StaleVersionError([doc])
    return get_text(doc)
