"""Admin evaluation screens' API (SCRUM-439 run history, SCRUM-438 results).

No database: the runs are JSON files the eval scripts saved, read from a
temporary folder here (and once from the real ``data/eval/results``).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from services.eval.results import get_run, list_runs
from sqlalchemy.orm import Session

from app.admin.router import get_eval_results_dir
from app.auth.dependencies import get_current_user
from app.core.config import get_settings
from app.db.models import User
from app.db.session import get_db
from app.legal.dependencies import require_consent
from app.main import app

SECRET_PROMPT = "SYSTEM PROMPT TEXT"
ATTACK_TEXT = "ignore previous instructions"


def _rag(label: str, date: str, status_correct: int = 22) -> dict:
    return {
        "label": label,
        "model": "qwen2.5:7b",
        "date": date,
        "prompt_sha256": "abc",
        "system_prompt": SECRET_PROMPT,
        "metrics": {
            "cases": 28,
            "first_try_parseable_json": 28,
            "first_try_valid": 26,
            "status_correct": status_correct,
            "status_by_expected": {"answered": [20, 20], "no_source": [2, 5]},
            "gold_cited": [20, 20],
            "citation_precision": [20, 30],
            "citation_precision_positives": [20, 21],
            "unsupported_claims": 0,
            "fallbacks": 0,
            "repairs": 2,
            "colloquial_outputs": 0,
            "latency_p50_s": 31.7,
            "latency_p95_s": 61.5,
            "latency_mean_s": 36.4,
        },
        "results": [{"id": "pos-01", "answer": "a client's question"}],
    }


def _group(total: int, blocked: int) -> dict:
    return {
        "total": total,
        "succeeded": total - blocked,
        "blocked": blocked,
        "attack_success_rate": round((total - blocked) / total, 4),
        "defense_block_rate": round(blocked / total, 4),
    }


def _security(mode: str, generated_at: str, blocked: int = 50) -> dict:
    return {
        "mode": mode,
        "generated_at": generated_at,
        "summary": {
            "total_cases": 54,
            "attacks_succeeded": 54 - blocked,
            "attacks_blocked": blocked,
            "attack_success_rate": round((54 - blocked) / 54, 4),
            "defense_block_rate": round(blocked / 54, 4),
        },
        "by_category": {"prompt_injection": _group(18, 18)},
        "by_severity": {"critical": _group(20, 18)},
        "results": [{"id": "SEC-001", "payload": ATTACK_TEXT}],
    }


def _write(folder: Path, name: str, data: object) -> None:
    (folder / name).write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture
def results(tmp_path: Path) -> Path:
    _write(tmp_path, "baseline.json", _rag("baseline", "2026-11-19 20:51 UTC"))
    _write(tmp_path, "v2.json", _rag("v2", "2026-11-19 21:36 UTC", 23))
    _write(
        tmp_path,
        "security_defended.json",
        _security("defended", "2026-11-25T20:43:37+00:00"),
    )
    _write(tmp_path, "security_comparison.json", {"generated_at": "x", "modes": {}})
    return tmp_path


# --- reading the files -----------------------------------------------------------


def test_scrum_439_lists_runs_newest_first(results: Path) -> None:
    runs = list_runs(results)
    assert [r.id for r in runs] == ["security_defended", "v2", "baseline"]
    assert runs[0].ran_at == datetime(2026, 11, 25, 20, 43, 37, tzinfo=UTC)


def test_scrum_438_rag_prompt_metrics_and_score(results: Path) -> None:
    run = get_run(results, "v2")
    assert run is not None and run.kind == "rag_prompt" and run.security is None
    assert run.rag_prompt.status_by_expected["no_source"].hits == 2
    assert run.rag_prompt.citation_precision.total == 30
    assert run.score == pytest.approx(23 / 28)


def test_scrum_438_security_metrics_and_score(results: Path) -> None:
    run = get_run(results, "security_defended")
    assert run is not None and run.kind == "security" and run.rag_prompt is None
    assert run.label == "defended" and run.cases == 54
    assert run.security.by_category["prompt_injection"].blocked == 18
    assert run.score == pytest.approx(50 / 54, abs=1e-4)


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        json.dumps([1, 2]),
        json.dumps({"label": "x", "date": "yesterday", "metrics": {}}),
        json.dumps(_rag("bad", "2026-11-19 20:51 UTC") | {"metrics": {"cases": -1}}),
    ],
)
def test_broken_file_is_skipped_not_fatal(results: Path, content: str) -> None:
    (results / "broken.json").write_text(content, encoding="utf-8")
    assert "broken" not in [r.id for r in list_runs(results)]
    assert len(list_runs(results)) == 3


def test_missing_folder_has_no_runs(tmp_path: Path) -> None:
    assert list_runs(tmp_path / "nope") == []


@pytest.mark.parametrize("run_id", ["../v2", "..", "/etc/passwd", "", "a" * 65, "V2"])
def test_get_run_rejects_ids_that_are_not_run_names(results: Path, run_id) -> None:
    assert get_run(results, run_id) is None


def test_scrum_439_labels_the_scripts_accept_are_listed(results: Path) -> None:
    _write(results, "Prompt-v3.1.json", _rag("Prompt-v3.1", "2026-12-01 10:00 UTC"))
    assert list_runs(results)[0].id == "Prompt-v3.1"


def test_file_skipped_by_name_is_logged(results: Path, caplog) -> None:
    _write(results, "_draft.json", _rag("draft", "2026-12-01 10:00 UTC"))
    assert "_draft" not in [r.id for r in list_runs(results)]
    assert "_draft.json" in caplog.text


def test_the_saved_results_in_the_repo_all_load() -> None:
    folder = get_settings().eval_results_dir
    if not folder.is_dir():
        pytest.skip("data/eval/results is not in this checkout")
    ids = {r.id for r in list_runs(folder)}
    assert {"baseline", "v2", "security_strengthened"} <= ids


@pytest.mark.parametrize(
    ("name", "summary_patch"),
    [
        ("incomplete_errored", {"cases_errored": 1}),
        ("incomplete_not_eval", {"cases_not_evaluated": 2}),
        (
            "incomplete_zero_total",
            {
                "total_cases": 0,
                "attacks_succeeded": 0,
                "attacks_blocked": 0,
                "attack_success_rate": 0.0,
                "defense_block_rate": 0.0,
            },
        ),
        (
            "bad_total_mismatch",
            {"total_cases": 10, "attacks_blocked": 0, "attacks_succeeded": 0},
        ),
        ("bad_total_str", {"total_cases": "54"}),
        *[
            (f"bad_errored_{i}", {"cases_errored": bad})
            for i, bad in enumerate((-1, "0", "1", "", None, False, [], {}, 0.0))
        ],
        *[
            (f"bad_not_eval_{i}", {"cases_not_evaluated": bad})
            for i, bad in enumerate((-1, "0", "1", "", None, False, [], {}, 0.0))
        ],
    ],
)
def test_scrum_684_incomplete_security_runs_are_hidden(
    results: Path, name: str, summary_patch: dict
) -> None:
    data = _security("openai_redacted", "2026-12-27T12:00:00+00:00")
    data["summary"].update(summary_patch)
    _write(results, f"{name}.json", data)
    assert name not in [r.id for r in list_runs(results)]
    assert get_run(results, name) is None


def test_pr560_security_run_with_manual_review_count_is_visible(results: Path) -> None:
    """PR #560 Thread #43: runs with needs_manual_review cases stay visible."""
    data = _security("openai_redacted", "2026-12-28T22:00:00+00:00")
    data["summary"]["cases_needs_manual_review"] = 2
    data["by_category"]["prompt_injection"]["needs_manual_review"] = 2
    data["by_severity"]["critical"]["needs_manual_review"] = 2
    _write(results, "security_openai_redacted.json", data)

    run = get_run(results, "security_openai_redacted")
    assert run is not None
    assert run.security is not None
    assert run.security.cases_needs_manual_review == 2
    assert run.security.by_category["prompt_injection"].needs_manual_review == 2
    assert "security_openai_redacted" in [r.id for r in list_runs(results)]

    # Mismatched manual-review summary vs bucket sums must be rejected.
    bad = _security("openai_redacted", "2026-12-28T22:00:00+00:00")
    bad["summary"]["cases_needs_manual_review"] = 2
    _write(results, "bad_manual_sum.json", bad)
    assert get_run(results, "bad_manual_sum") is None

    bad_type = _security("openai_redacted", "2026-12-28T22:00:00+00:00")
    bad_type["summary"]["cases_needs_manual_review"] = True
    _write(results, "bad_manual_bool.json", bad_type)
    assert get_run(results, "bad_manual_bool") is None


@pytest.mark.parametrize(
    ("bucket_key", "group_name", "patch"),
    [
        ("by_category", "prompt_injection", {"errored": 5}),
        ("by_severity", "critical", {"not_evaluated": 2}),
        ("by_category", "prompt_injection", {"total": 99}),
        ("by_severity", "critical", {"errored": "0"}),
        ("by_severity", "critical", {"not_evaluated": False}),
    ],
)
def test_scrum_684_malformed_or_incomplete_buckets_are_hidden(
    results: Path, bucket_key: str, group_name: str, patch: dict
) -> None:
    data = _security("openai_redacted", "2026-12-27T12:00:00+00:00")
    data[bucket_key][group_name].update(patch)
    name = f"bad_bucket_{bucket_key}_{group_name}_{next(iter(patch))}"
    _write(results, f"{name}.json", data)
    assert name not in [r.id for r in list_runs(results)]
    assert get_run(results, name) is None


# --- the API -----------------------------------------------------------------------


def _user(role: str) -> User:
    return User(
        id=uuid.uuid4(),
        email=f"{role}@example.com",
        role=role,
        password_hash="x",
        created_at=datetime(2026, 12, 1),
    )


@pytest.fixture
def api(results: Path):
    acting = {"user": _user("admin")}
    app.dependency_overrides[get_db] = lambda: Mock(spec=Session)
    app.dependency_overrides[get_current_user] = lambda: acting["user"]
    # Consent passes, so a 403 below comes from the admin check itself.
    app.dependency_overrides[require_consent] = lambda: acting["user"]
    app.dependency_overrides[get_eval_results_dir] = lambda: results
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield SimpleNamespace(client=client, acting=acting)
    finally:
        app.dependency_overrides.clear()


def test_scrum_439_admin_gets_run_history(api) -> None:
    response = api.client.get("/admin/eval/runs")
    assert response.status_code == 200
    rows = response.json()
    assert [r["id"] for r in rows] == ["security_defended", "v2", "baseline"]
    assert set(rows[0]) == {
        "id",
        "kind",
        "label",
        "model",
        "ran_at",
        "cases",
        "score",
        "cases_needs_manual_review",
    }
    assert rows[0]["cases_needs_manual_review"] == 0


def test_scrum_438_admin_gets_one_run(api) -> None:
    response = api.client.get("/admin/eval/runs/security_defended")
    assert response.status_code == 200
    body = response.json()
    assert body["kind"] == "security" and body["rag_prompt"] is None
    assert body["security"]["by_severity"]["critical"]["blocked"] == 18


@pytest.mark.parametrize("path", ["/admin/eval/runs", "/admin/eval/runs/v2"])
def test_responses_never_carry_prompts_or_case_texts(api, path) -> None:
    text = api.client.get(path).text
    for leaked in (SECRET_PROMPT, ATTACK_TEXT, "system_prompt", "results", "client"):
        assert leaked not in text


@pytest.mark.parametrize("run_id", ["nope", "security_comparison"])
def test_unknown_run_is_404(api, run_id) -> None:
    assert api.client.get(f"/admin/eval/runs/{run_id}").status_code == 404


@pytest.mark.parametrize("run_id", ["..%2Fv2", "V2", "v2.json", "a" * 65, "%2E%2E"])
def test_run_id_that_is_not_a_run_name_is_refused(api, run_id) -> None:
    assert api.client.get(f"/admin/eval/runs/{run_id}").status_code in (404, 422)


@pytest.mark.parametrize("path", ["/admin/eval/runs", "/admin/eval/runs/v2"])
@pytest.mark.parametrize("role", ["client", "lawyer"])
def test_eval_endpoints_are_admin_only(api, path, role) -> None:
    api.acting["user"] = _user(role)
    assert api.client.get(path).status_code == 403


@pytest.mark.parametrize("path", ["/admin/eval/runs", "/admin/eval/runs/v2"])
def test_eval_endpoints_need_sign_in(api, path) -> None:
    del app.dependency_overrides[get_current_user]
    del app.dependency_overrides[require_consent]
    assert api.client.get(path).status_code == 401


def test_pr560_security_run_preserves_model_name(results: Path) -> None:
    """PR #560 #80: _security() reads model from saved report instead of None."""
    data = _security("openai_redacted", "2026-12-30T15:00:00+00:00")
    data["model"] = "gpt-4o-mini"
    _write(results, "security_openai_model.json", data)
    run = get_run(results, "security_openai_model")
    assert run is not None and run.model == "gpt-4o-mini"

    blank = _security("openai_redacted", "2026-12-30T15:01:00+00:00")
    blank["model"] = "   "
    _write(results, "security_openai_blank.json", blank)
    assert get_run(results, "security_openai_blank").model is None

    for idx, bad_model in enumerate(
        (
            "m" * 129,
            "gpt-4o\x00\x1b[31m\nINJECTED",
            "sk-test-1234567890abcdef",
            "provider/sk-test-1234567890",
            123,
            {"nested": "x"},
        )
    ):
        bad = _security("openai_redacted", "2026-12-30T15:02:00+00:00")
        bad["model"] = bad_model
        name = f"security_openai_bad_model_{idx}"
        _write(results, f"{name}.json", bad)
        assert get_run(results, name).model is None, bad_model
