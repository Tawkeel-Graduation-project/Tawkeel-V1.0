"""Frontend <-> backend contract tests (SCRUM-440).

The frontend (``frontend/src/lib/**``) calls the backend with fixed URLs, bodies
and response fields. These tests read the backend's own OpenAPI description, so
they need no database, and fail when the two drift apart:

- every call the frontend makes exists, with the method and success status it
  expects;
- every body field and query parameter the frontend sends is accepted;
- every response field the frontend reads is returned;
- every API path written in the frontend is listed in ``FRONTEND_CALLS``
  (so a new call cannot skip the contract);
- the values both sides hard-code (intake fields, niches, urgency, request
  statuses, summary length limits) are the same.

Behaviour (409/404/403 rules, ownership, audit) is covered by the integration
tests listed in ``docs/integration-plan.md``. When you add or change a frontend
call, update ``FRONTEND_CALLS`` in the same pull request.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

import pytest
from services.audit.actions import AuditAction
from services.availability.service import BLOCK_REASON_MAX
from services.availability.slots import GRANULARITY_MINUTES, MAX_SLOTS, TIMEZONE
from services.intake.fields import ALL_FIELDS, SUMMARY_MAX_LENGTH, Urgency
from services.intake.niches import Niche
from services.lawyers import profile as lawyer_profile
from services.lawyers.verification_states import (
    REJECTION_NOTE_MAX,
    RejectionReason,
    VerificationStatus,
)
from services.meetings.service import MeetingError
from services.requests.states import RequestStatus
from services.security.verification_storage import (
    DOC_KINDS,
    MAX_VERIFICATION_DOC_BYTES,
)

from app.account.router import DeleteDataRequest
from app.auth.schemas import MAX_PASSWORD_LENGTH, UserRegister
from app.core.versioning import without_version
from app.lawyer.router import UPLOAD_TYPES
from app.main import app
from app.meetings.router import MESSAGES_AR

FRONTEND_LIB = Path(__file__).resolve().parents[2] / "frontend" / "src" / "lib"
needs_frontend = pytest.mark.skipif(
    not FRONTEND_LIB.is_dir(), reason="frontend sources are not in this checkout"
)


@dataclass(frozen=True)
class Call:
    """One backend call the frontend makes, and what it relies on."""

    source: str  # frontend file (under frontend/src/lib) that makes the call
    method: str
    path: str  # path template, without the /v1 prefix
    status: int  # success status the frontend expects
    sends: tuple[str, ...] = ()  # JSON body fields
    query: tuple[str, ...] = ()  # query parameters
    # Response fields read. "a.b" goes into an object (or each list item);
    # "*" means "each value of a dict" (e.g. intake ``fields``).
    reads: tuple[str, ...] = ()


_ACCOUNT_READS = ("id", "email", "full_name", "phone", "role", "created_at")

_EVAL_RUN_READS = ("id", "kind", "label", "model", "ran_at", "cases", "score")

_LAWYER_PROFILE = (
    "id",
    "full_name",
    "niches",
    "city",
    "fee_min",
    "fee_max",
    "years_experience",
    "bio",
    "verified",
    "bar_card_number",
)
_MEETING_READS = ("id", "request_id", "starts_at", "ends_at", "status")
_VERIFICATION_STATE = (
    "status",
    "submitted_at",
    "decided_at",
    "rejection_reason_code",
    "rejection_note",
    "documents.bar_card",
    "documents.id_front",
    "documents.id_back",
    "documents.selfie",
    "documents_expire_at",
)

_INTAKE_REQUEST = (
    "id",
    "lawyer_id",
    "status",
    "created_at",
    "responded_at",
    "decline_reason",
)
_INTAKE_READS = (
    "id",
    "kind",
    "status",
    "phase",
    "conversation_id",
    "context_source",
    "context_messages.role",
    "context_messages.content",
    "context_messages.citations",
    "fields.*.status",
    "fields.*.value",
    "turns.role",
    "turns.content",
    "turns.field",
    "complete",
    "exit_reason",
    "case_summary.source",
    "case_summary.overview",
    "case_summary.evidence",
    "case_summary.cited_articles.source_name",
    "case_summary.cited_articles.article_number",
    "case_summary.cited_articles.title",
    "summary_flags",
    "approved_at",
    "preferred_times_structured.weekday",
    "preferred_times_structured.start",
    "preferred_times_structured.end",
    "created_at",
    *(f"request.{f}" for f in _INTAKE_REQUEST),
    *(f"previous_requests.{f}" for f in _INTAKE_REQUEST),
)
_BLOCK_READS = ("id", "start_at", "end_at", "reason")
_AVAILABILITY_READS = (
    "slots.weekday",
    "slots.start",
    "slots.end",
    *(f"blocks.{f}" for f in _BLOCK_READS),
)
_LAWYER_REQUEST_READS = (
    "id",
    "niche",
    "status",
    "created_at",
    "responded_at",
    "decline_reason",
    "case_id",
    "summary",
)
_LAWYER_CASE_READS = (
    "id",
    "request_id",
    "status",
    "summary",
    "notes",
    "client_name",
    "client_email",
    "created_at",
    "updated_at",
)
_CHAT_READS = (
    "conversation_id",
    "reply.kind",
    "reply.claims.text",
    "reply.claims.source_ids",
    "reply.claims.supported",
    "reply.citations.label",
    "reply.citations.source_type",
    "reply.citations.source_name",
    "reply.citations.article_number",
    "reply.citations.url",
    "reply.citations.excerpt",
    "reply.has_unsupported_claims",
    "reply.clarification_question",
    "reply.notice.kind",
    "reply.notice.message_ar",
    "reply.notice.retryable",
    "reply.notice.show_lawyer_cta",
)

FRONTEND_CALLS: tuple[Call, ...] = (
    # --- auth (lib/auth/api.ts) ---------------------------------------------
    Call(
        "auth/api.ts",
        "POST",
        "/auth/register",
        201,
        sends=(
            "email",
            "password",
            "full_name",
            "role",
            "accept_terms",
            "accept_privacy",
            "terms_version",
            "privacy_version",
        ),
    ),
    Call(
        "auth/api.ts",
        "POST",
        "/auth/login",
        200,
        sends=("email", "password"),
        reads=("access_token", "expires_in"),
    ),
    Call(
        "auth/api.ts",
        "GET",
        "/auth/me",
        200,
        reads=("id", "email", "full_name", "role"),
    ),
    # --- email verification and password reset (lib/auth/account-email.ts,
    # SCRUM-563). The screens show their own Arabic text, so no response
    # field is read; a 400 carries detail.code "invalid_or_expired_token".
    Call("auth/account-email.ts", "POST", "/auth/verify-email", 200, sends=("token",)),
    Call(
        "auth/account-email.ts",
        "POST",
        "/auth/resend-verification",
        202,
        sends=("email",),
    ),
    Call(
        "auth/account-email.ts", "POST", "/auth/forgot-password", 202, sends=("email",)
    ),
    Call(
        "auth/account-email.ts",
        "POST",
        "/auth/reset-password",
        200,
        sends=("token", "new_password"),
    ),
    # --- legal texts and consents (lib/legal/api.ts, SCRUM-559) -------------
    Call(
        "legal/api.ts",
        "GET",
        "/auth/me",
        200,
        reads=("consent_required",),
    ),
    Call(
        "legal/api.ts",
        "GET",
        "/legal/{doc}",
        200,
        reads=("doc", "version", "text"),
    ),
    Call(
        "legal/api.ts",
        "POST",
        "/me/consents",
        201,
        sends=("type", "version"),
    ),
    # --- account settings (lib/account/api.ts, SCRUM-566) --------------------
    Call(
        "account/api.ts",
        "GET",
        "/me/account",
        200,
        reads=_ACCOUNT_READS,
    ),
    Call(
        "account/api.ts",
        "PATCH",
        "/me/account",
        200,
        sends=("full_name", "phone"),
        reads=_ACCOUNT_READS,
    ),
    Call(
        "account/api.ts",
        "POST",
        "/me/password",
        200,
        sends=("current_password", "new_password"),
        reads=("access_token", "expires_in"),
    ),
    Call(
        "account/api.ts",
        "GET",
        "/me/consents",
        200,
        reads=("id", "type", "version", "accepted_at", "request_id"),
    ),
    Call(
        "account/api.ts",
        "POST",
        "/me/delete-data",
        200,
        sends=("password", "confirm"),
    ),
    # --- legal assistant (lib/chat/api.ts) ----------------------------------
    Call(
        "chat/api.ts",
        "POST",
        "/client/chat",
        200,
        sends=("question", "conversation_id"),
        reads=_CHAT_READS,
    ),
    # Streams newline-delimited JSON events: no response schema to check.
    Call(
        "chat/api.ts",
        "POST",
        "/client/chat/stream",
        200,
        sends=("question", "conversation_id"),
    ),
    # --- intake, summary, approval, send (lib/intake/api.ts) -----------------
    Call(
        "intake/api.ts",
        "POST",
        "/client/intakes",
        201,
        sends=("conversation_id", "messages"),
        reads=_INTAKE_READS,
    ),
    Call(
        "intake/api.ts",
        "GET",
        "/client/intakes/{intake_id}",
        200,
        reads=_INTAKE_READS,
    ),
    Call(
        "intake/api.ts",
        "POST",
        "/client/intakes/{intake_id}/turns",
        200,
        sends=("content",),
        reads=_INTAKE_READS,
    ),
    Call(
        "intake/api.ts",
        "PATCH",
        "/client/intakes/{intake_id}/summary",
        200,
        sends=("fields", "preferred_times_structured"),
        reads=_INTAKE_READS,
    ),
    Call(
        "intake/api.ts",
        "POST",
        "/client/intakes/{intake_id}/approve",
        200,
        sends=(
            "confirmed",
            "fields",
            "share_summary_version",
            "preferred_times_structured",
        ),
        reads=_INTAKE_READS,
    ),
    Call(
        "intake/api.ts",
        "GET",
        "/client/lawyers",
        200,
        reads=(
            "id",
            "full_name",
            "niches",
            "city",
            "fee_min",
            "fee_max",
            "years_experience",
            "bio",
            "verified",
        ),
    ),
    # Ranked lawyers for an approved intake (SCRUM-611).
    Call(
        "intake/api.ts",
        "GET",
        "/client/intakes/{intake_id}/lawyers",
        200,
        reads=(
            "ranking_rule",
            "notes.code",
            "notes.message_ar",
            "lawyers.id",
            "lawyers.full_name",
            "lawyers.niches",
            "lawyers.city",
            "lawyers.fee_min",
            "lawyers.fee_max",
            "lawyers.years_experience",
            "lawyers.bio",
            "lawyers.verified",
            "lawyers.availability",
            "lawyers.rating",
            "lawyers.within_budget",
            "lawyers.nearest",
            "lawyers.explanation",
        ),
    ),
    # The frontend re-reads the intake after sending.
    Call(
        "intake/api.ts",
        "POST",
        "/client/intakes/{intake_id}/send",
        201,
        sends=("lawyer_id", "share_summary_version"),
    ),
    Call(
        "intake/api.ts",
        "GET",
        "/client/requests",
        200,
        reads=(
            "id",
            "lawyer_id",
            "niche",
            "status",
            "created_at",
            "intake_id",
            "lawyer_name",
            "responded_at",
            "decline_reason",
        ),
    ),
    # --- lawyer inbox (lib/lawyer/api.ts) ------------------------------------
    Call(
        "lawyer/api.ts",
        "GET",
        "/lawyer/requests",
        200,
        query=("status",),
        reads=_LAWYER_REQUEST_READS,
    ),
    Call(
        "lawyer/api.ts",
        "GET",
        "/lawyer/requests/{request_id}",
        200,
        reads=_LAWYER_REQUEST_READS,
    ),
    Call(
        "lawyer/api.ts",
        "POST",
        "/lawyer/requests/{request_id}/accept",
        200,
        reads=_LAWYER_REQUEST_READS,
    ),
    Call(
        "lawyer/api.ts",
        "POST",
        "/lawyer/requests/{request_id}/decline",
        200,
        sends=("reason",),
        reads=_LAWYER_REQUEST_READS,
    ),
    # --- lawyer profile (lib/lawyer/profile.ts, SCRUM-351) -------------------
    Call("lawyer/profile.ts", "GET", "/lawyer/profile", 200, reads=_LAWYER_PROFILE),
    Call(
        "lawyer/profile.ts",
        "PATCH",
        "/lawyer/profile",
        200,
        sends=(
            "full_name",
            "niches",
            "city",
            "fee_min",
            "fee_max",
            "years_experience",
            "bio",
            "bar_card_number",
        ),
        reads=_LAWYER_PROFILE,
    ),
    # --- lawyer verification (lib/lawyer/verification.ts, SCRUM-546) --------
    Call(
        "lawyer/verification.ts",
        "GET",
        "/lawyer/verification",
        200,
        reads=_VERIFICATION_STATE,
    ),
    # The body is the raw file (not JSON), so there are no fields to check.
    Call(
        "lawyer/verification.ts",
        "PUT",
        "/lawyer/verification/documents/{kind}",
        200,
        reads=_VERIFICATION_STATE,
    ),
    Call(
        "lawyer/verification.ts",
        "POST",
        "/lawyer/verification/submit",
        200,
        reads=_VERIFICATION_STATE,
    ),
    # --- lawyer cases (lib/lawyer/cases.ts) ----------------------------------
    Call("lawyer/cases.ts", "GET", "/lawyer/cases", 200, reads=_LAWYER_CASE_READS),
    Call(
        "lawyer/cases.ts",
        "GET",
        "/lawyer/cases/{case_id}",
        200,
        reads=_LAWYER_CASE_READS,
    ),
    Call(
        "lawyer/cases.ts",
        "PATCH",
        "/lawyer/cases/{case_id}/notes",
        200,
        sends=("notes",),
        reads=_LAWYER_CASE_READS,
    ),
    # --- lawyer availability (lib/lawyer/availability.ts, SCRUM-379) ----------
    Call(
        "lawyer/availability.ts",
        "GET",
        "/lawyer/availability",
        200,
        reads=_AVAILABILITY_READS,
    ),
    Call(
        "lawyer/availability.ts",
        "PUT",
        "/lawyer/availability/slots",
        200,
        sends=("slots",),
        reads=_AVAILABILITY_READS,
    ),
    Call(
        "lawyer/availability.ts",
        "POST",
        "/lawyer/availability/blocks",
        201,
        sends=("start_at", "end_at", "reason"),
        reads=_BLOCK_READS,
    ),
    Call(
        "lawyer/availability.ts",
        "DELETE",
        "/lawyer/availability/blocks/{block_id}",
        204,
    ),
    # --- admin evaluation screens (lib/eval/api.ts, SCRUM-438, SCRUM-439) -----
    Call(
        "eval/api.ts",
        "GET",
        "/admin/eval/runs",
        200,
        reads=_EVAL_RUN_READS,
    ),
    Call(
        "eval/api.ts",
        "GET",
        "/admin/eval/runs/{run_id}",
        200,
        reads=(
            *_EVAL_RUN_READS,
            "rag_prompt.status_correct",
            "rag_prompt.first_try_valid",
            "rag_prompt.status_by_expected",
            "rag_prompt.gold_cited.hits",
            "rag_prompt.citation_precision.total",
            "rag_prompt.unsupported_claims",
            "rag_prompt.fallbacks",
            "rag_prompt.repairs",
            "rag_prompt.latency_p50_s",
            "rag_prompt.latency_p95_s",
            "security.defense_block_rate",
            "security.attacks_blocked",
            "security.attacks_succeeded",
            "security.total_cases",
            "security.by_category.*.blocked",
            "security.by_severity.*.defense_block_rate",
        ),
    ),
    # --- admin verification review (lib/verification/api.ts, SCRUM-549) -----
    Call(
        "verification/api.ts",
        "GET",
        "/admin/verification/queue",
        200,
        query=("limit", "offset"),
        reads=(
            "profile_id",
            "full_name",
            "email",
            "bar_card_number",
            "city",
            "niches",
            "submitted_at",
            "documents.bar_card",
            "documents.id_front",
            "documents.id_back",
            "documents.selfie",
        ),
    ),
    Call(
        "verification/api.ts",
        "GET",
        "/admin/lawyers/{profile_id}/verification-docs/{doc_kind}",
        200,
    ),
    Call(
        "verification/api.ts",
        "POST",
        "/admin/lawyers/{profile_id}/verification/approve",
        200,
    ),
    Call(
        "verification/api.ts",
        "POST",
        "/admin/lawyers/{profile_id}/verification/reject",
        200,
        sends=("reason_code", "note"),
    ),
    # --- audit trail (lib/audit/timeline.ts) ---------------------------------
    Call(
        "audit/timeline.ts",
        "GET",
        "/audit/timeline",
        200,
        query=("request_id", "case_id", "limit"),
        reads=("id", "action", "actor.id", "actor.role", "actor.name", "created_at"),
    ),
)


# Agreed with the screens that are not built yet (docs/meetings.md). When a screen
# is, give its call the real file and move it up.
AGREED_CALLS = [
    Call(
        "SCRUM-383",
        "POST",
        "/client/requests/{request_id}/meeting",
        201,
        sends=("starts_at",),
        reads=_MEETING_READS,
    ),
    Call(
        "SCRUM-383",
        "GET",
        "/client/requests/{request_id}",
        200,
        reads=tuple(f"meeting.{field}" for field in _MEETING_READS),
    ),
    *(
        Call(
            "SCRUM-506",
            "POST",
            f"/{side}/meetings/{{meeting_id}}/cancel",
            200,
            reads=_MEETING_READS,
        )
        for side in ("client", "lawyer")
    ),
    *(
        Call(
            "SCRUM-506",
            "GET",
            f"/{side}/requests",
            200,
            reads=tuple(f"meeting.{field}" for field in _MEETING_READS),
        )
        for side in ("client", "lawyer")
    ),
]
CALLS = [*FRONTEND_CALLS, *AGREED_CALLS]


def _call_id(call: Call) -> str:
    return f"{call.method} {call.path}"


# --- OpenAPI helpers ----------------------------------------------------------


@cache
def _spec() -> dict[str, Any]:
    """The schema, with each path as the frontend writes it: relative to its base
    URL, with or without /v1 (test_api_versioning.py: both run the same code)."""
    spec = app.openapi()
    paths = {without_version(path): item for path, item in spec["paths"].items()}
    return {**spec, "paths": paths}


def _resolve(schema: dict[str, Any]) -> dict[str, Any]:
    while "$ref" in schema:
        name = schema["$ref"].removeprefix("#/components/schemas/")
        schema = _spec()["components"]["schemas"][name]
    return schema


def _variants(schema: dict[str, Any]) -> list[dict[str, Any]]:
    """The concrete shapes a schema can take (unwraps refs, Optional, unions)."""
    schema = _resolve(schema)
    for key in ("anyOf", "oneOf", "allOf"):
        if key in schema:
            return [v for part in schema[key] for v in _variants(part)]
    if schema.get("type") == "null":
        return []
    if schema.get("type") == "array" and "items" in schema:
        return _variants(schema["items"])  # a list: look inside each item
    return [schema]


def _step(schema: dict[str, Any], name: str) -> dict[str, Any] | None:
    for variant in _variants(schema):
        if name == "*":
            extra = variant.get("additionalProperties")
            if isinstance(extra, dict):
                return extra
        elif name in variant.get("properties", {}):
            return variant["properties"][name]
    return None


def _has_field(schema: dict[str, Any], dotted: str) -> bool:
    current: dict[str, Any] | None = schema
    for name in dotted.split("."):
        current = _step(current, name) if current is not None else None
        if current is None:
            return False
    return True


def _operation(call: Call) -> dict[str, Any]:
    return _spec()["paths"][call.path][call.method.lower()]


def _json_schema(container: dict[str, Any]) -> dict[str, Any] | None:
    return container.get("content", {}).get("application/json", {}).get("schema")


# --- Each frontend call exists and returns what the frontend reads ----------


@pytest.mark.parametrize("call", CALLS, ids=_call_id)
def test_route_exists_with_method(call: Call) -> None:
    paths = _spec()["paths"]
    assert call.path in paths, f"{call.source} calls {call.path}: route missing"
    assert call.method.lower() in paths[call.path], (
        f"{call.source} calls {_call_id(call)}: method not allowed"
    )


@pytest.mark.parametrize("call", CALLS, ids=_call_id)
def test_success_status_matches_frontend(call: Call) -> None:
    documented = {
        code for code in _operation(call)["responses"] if code.startswith("2")
    }
    assert str(call.status) in documented, (
        f"{call.source} expects {call.status} from {_call_id(call)}, "
        f"backend documents {sorted(documented)}"
    )


@pytest.mark.parametrize("call", [c for c in CALLS if c.sends], ids=_call_id)
def test_backend_accepts_body_fields_frontend_sends(call: Call) -> None:
    body = _operation(call).get("requestBody")
    assert body is not None, f"{_call_id(call)} takes no JSON body"
    schema = _json_schema(body)
    assert schema is not None
    missing = [f for f in call.sends if not _has_field(schema, f)]
    assert not missing, f"{call.source} sends {missing} to {_call_id(call)}"


@pytest.mark.parametrize("call", [c for c in CALLS if c.sends], ids=_call_id)
def test_frontend_sends_every_required_body_field(call: Call) -> None:
    """A field the backend requires but the frontend never sends is a 422 on
    every call (SCRUM-559: sign-up broke when register gained the consents)."""
    schema = _json_schema(_operation(call)["requestBody"])
    assert schema is not None
    required = {f for v in _variants(schema) for f in v.get("required", [])}
    missing = sorted(required - set(call.sends))
    assert not missing, (
        f"{call.source} never sends required {missing} to {_call_id(call)}"
    )


@pytest.mark.parametrize("call", [c for c in CALLS if c.query], ids=_call_id)
def test_backend_accepts_query_params_frontend_sends(call: Call) -> None:
    accepted = {
        p["name"] for p in _operation(call).get("parameters", []) if p["in"] == "query"
    }
    missing = sorted(set(call.query) - accepted)
    assert not missing, f"{call.source} sends ?{missing} to {_call_id(call)}"


@pytest.mark.parametrize("call", [c for c in CALLS if c.reads], ids=_call_id)
def test_response_has_fields_frontend_reads(call: Call) -> None:
    response = _operation(call)["responses"][str(call.status)]
    schema = _json_schema(response)
    assert schema is not None, f"{_call_id(call)} documents no JSON response"
    missing = [f for f in call.reads if not _has_field(schema, f)]
    assert not missing, (
        f"{call.source} reads {missing} from {_call_id(call)}, backend omits them"
    )


# --- Every API path in the frontend is listed above ---------------------------

# A string or template literal starting with an API path, optionally after
# ${API_URL}; the path ends at the closing quote or the query string.
_PATH_LITERAL = re.compile(
    r"[`\"](?:\$\{API_URL\})?(/(?:auth|client|lawyer|audit|retrieval|legal|me|admin)/[^`\"?\s]*)"
)


def _normalise(path: str) -> list[str]:
    # ${x} right after a "/" is a path segment; anywhere else it is a query
    # string (e.g. `/lawyer/requests${query}`), which is dropped.
    path = re.sub(r"/\$\{[^}]*\}", "/{}", path)
    path = re.sub(r"\$\{[^}]*\}", "", path)
    path = re.sub(r"\{[a-z_]+\}", "{}", path)
    return [s for s in path.split("/") if s]


def _matches(frontend: list[str], backend: list[str]) -> bool:
    return len(frontend) == len(backend) and all(
        f == b or "{}" in (f, b) for f, b in zip(frontend, backend, strict=True)
    )


def _frontend_paths() -> list[tuple[str, str]]:
    found = []
    for file in sorted(FRONTEND_LIB.rglob("*.ts")):
        text = file.read_text(encoding="utf-8")
        # Only files that talk to the backend; others (e.g. navigation.ts)
        # hold page links like "/client/assistant" that look like API paths.
        if "API_URL" not in text:
            continue
        for match in _PATH_LITERAL.finditer(text):
            found.append((file.relative_to(FRONTEND_LIB).as_posix(), match.group(1)))
    return found


@needs_frontend
def test_every_frontend_api_path_is_in_the_contract() -> None:
    found = _frontend_paths()
    assert found, "no API paths found in the frontend: is the pattern stale?"
    listed = [_normalise(c.path) for c in FRONTEND_CALLS]
    unlisted = [
        f"{source}: {path}"
        for source, path in found
        if not any(_matches(_normalise(path), b) for b in listed)
    ]
    assert not unlisted, (
        "Frontend calls missing from FRONTEND_CALLS (add them with the fields "
        f"they use): {unlisted}"
    )


# --- Values both sides hard-code ----------------------------------------------


def _frontend(name: str) -> str:
    return (FRONTEND_LIB / name).read_text(encoding="utf-8")


def _ts_block(source: str, start: str) -> str:
    """Text of the [...] or {...} assigned to ``start`` (``start ... = [...]``)."""
    # Skip the type annotation (e.g. "IntakeFieldKey[]"): the value follows "=".
    begin = source.index("=", source.index(start))
    opener = min(
        (i for i in (source.find("[", begin), source.find("{", begin)) if i != -1)
    )
    closer = "]" if source[opener] == "[" else "}"
    return source[opener : source.index(closer, opener) + 1]


def _ts_strings(block: str) -> list[str]:
    return re.findall(r"\"([a-z_]+)\"", block)


def _ts_keys(block: str) -> dict[str, str]:
    return dict(re.findall(r"^\s*([a-z_]+):\s*([^,\n]+),?", block, re.MULTILINE))


@needs_frontend
def test_intake_fields_match() -> None:
    source = _frontend("intake/fields.ts")
    required = _ts_strings(_ts_block(source, "REQUIRED_FIELDS"))
    optional = _ts_strings(_ts_block(source, "OPTIONAL_FIELDS"))
    assert required + optional == [f.value for f in ALL_FIELDS]


@needs_frontend
def test_niches_match() -> None:
    labels = _ts_keys(_ts_block(_frontend("intake/fields.ts"), "NICHE_LABELS"))
    assert set(labels) == {n.value for n in Niche}


@needs_frontend
def test_urgency_values_match() -> None:
    labels = _ts_keys(_ts_block(_frontend("intake/fields.ts"), "URGENCY_LABELS"))
    assert set(labels) == {u.value for u in Urgency}


@needs_frontend
def test_frontend_handles_every_request_status() -> None:
    known = _ts_strings(_ts_block(_frontend("requests/status.ts"), "const KNOWN"))
    unhandled = {s.value for s in RequestStatus} - set(known)
    assert not unhandled, f"frontend has no label for request statuses {unhandled}"


@needs_frontend
def test_scrum_381_every_refusal_is_documented_and_has_a_message() -> None:
    documented = (FRONTEND_LIB.parents[2] / "docs" / "meetings.md").read_text("utf-8")
    assert set(MESSAGES_AR) == set(MeetingError)
    for code in (*MeetingError, "booking_limit", "block_overlaps_meetings"):
        assert f"`{code}`" in documented, code


def test_scrum_381_the_timeline_names_every_meeting_event() -> None:
    timeline = FRONTEND_LIB.parent / "components" / "audit" / "activity-timeline.tsx"
    source = timeline.read_text(encoding="utf-8")
    for action in AuditAction:
        if action.startswith("meeting."):
            assert f'"{action}": {{ label: ' in source, action


def test_summary_length_limits_match() -> None:
    block = _ts_block(_frontend("intake/api.ts"), "SUMMARY_MAX_LENGTH: Record")
    frontend = {k: int(v) for k, v in _ts_keys(block).items()}
    assert frontend == {f.value: n for f, n in SUMMARY_MAX_LENGTH.items()}


@needs_frontend
def test_lawyer_profile_limits_match() -> None:
    """The profile editor checks the same limits as the API (SCRUM-351)."""
    block = _ts_block(_frontend("lawyer/profile.ts"), "PROFILE_LIMITS")
    frontend = {k: int(v) for k, v in re.findall(r"(\w+):\s*([\d_]+)", block)}
    assert frontend == {
        "nameMin": lawyer_profile.FULL_NAME_MIN,
        "nameMax": lawyer_profile.FULL_NAME_MAX,
        "cityMax": lawyer_profile.CITY_MAX,
        "bioMax": lawyer_profile.BIO_MAX,
        "yearsMax": lawyer_profile.YEARS_MAX,
        "feeMax": lawyer_profile.FEE_MAX,
        "nichesMax": lawyer_profile.MAX_NICHES,
        "barCardMax": lawyer_profile.BAR_CARD_MAX,
    }


@needs_frontend
def test_lawyer_verification_values_match() -> None:
    """SCRUM-546: the upload screen knows the backend's documents, reasons,
    statuses and size limit."""
    source = _frontend("lawyer/verification.ts")
    assert _ts_strings(_ts_block(source, "DOC_KINDS")) == list(DOC_KINDS)
    reasons = _ts_strings(_ts_block(source, "REJECTION_REASONS"))
    assert reasons == [r.value for r in RejectionReason]
    assert set(_ts_keys(_ts_block(source, "REJECTION_COPY"))) == set(reasons)
    statuses = re.search(r"type VerificationStatus = ([^;]+);", source)
    assert statuses is not None
    assert set(_ts_strings(statuses.group(1))) == {s.value for s in VerificationStatus}
    assert MAX_VERIFICATION_DOC_BYTES == 5 * 1024 * 1024
    assert "MAX_DOC_BYTES = 5 * 1024 * 1024;" in source
    accepted = _ts_block(source, "ACCEPTED_TYPES")
    assert set(re.findall(r"\"([a-z/]+)\"", accepted)) == set(UPLOAD_TYPES)


@needs_frontend
def test_account_limits_match() -> None:
    """SCRUM-566: the settings screen checks the same limits as the API."""
    block = _ts_block(_frontend("account/api.ts"), "ACCOUNT_LIMITS")
    frontend = {k: int(v) for k, v in re.findall(r"(\w+):\s*([\d_]+)", block)}
    password = UserRegister.model_fields["password"].metadata
    assert frontend == {
        "nameMin": lawyer_profile.FULL_NAME_MIN,
        "nameMax": lawyer_profile.FULL_NAME_MAX,
        "passwordMin": next(m.min_length for m in password if hasattr(m, "min_length")),
        "passwordMax": MAX_PASSWORD_LENGTH,
    }
    source = _frontend("account/api.ts")
    confirm = DeleteDataRequest.model_fields["confirm"].annotation.__args__[0]
    assert f'DELETE_CONFIRM = "{confirm}";' in source


@needs_frontend
def test_availability_limits_match() -> None:
    """SCRUM-379: the editors check the same limits the API enforces."""
    slots = _frontend("availability/slots.ts")
    assert f'TIMEZONE = "{TIMEZONE}"' in slots
    assert f"MAX_SLOTS = {MAX_SLOTS};" in slots
    assert f"GRANULARITY_MINUTES = {GRANULARITY_MINUTES};" in slots
    blocks = _frontend("lawyer/availability.ts")
    assert f"BLOCK_REASON_MAX = {BLOCK_REASON_MAX};" in blocks


@needs_frontend
def test_verification_review_values_match() -> None:
    """SCRUM-549: the review screen offers the backend's reasons, documents and
    note limit."""
    source = _frontend("verification/api.ts")
    reasons = _ts_strings(_ts_block(source, "REJECTION_REASONS"))
    assert reasons == [r.value for r in RejectionReason]
    labels = _ts_keys(_ts_block(source, "REJECTION_LABELS"))
    assert set(labels) == {r.value for r in RejectionReason}
    assert _ts_strings(_ts_block(source, "DOC_KINDS")) == list(DOC_KINDS)
    assert f"REJECTION_NOTE_MAX = {REJECTION_NOTE_MAX};" in source
    assert f"QUEUE_PAGE_SIZE = {lawyer_profile.ADMIN_LIST_MAX_LIMIT};" in source
