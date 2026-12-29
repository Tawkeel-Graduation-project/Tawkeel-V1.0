"""What the app does when it starts, and in which order."""

import pytest
from fastapi.testclient import TestClient

import app.main as app_main
from app.core import preflight


@pytest.fixture
def steps(monkeypatch, tmp_path) -> list[str]:
    """The startup steps that ran; the answer cache is an old, unsafe file."""
    done: list[str] = []

    def spy(name: str, original=None):
        def call(*args):
            done.append(name)
            return original(*args) if original else None

        return call

    path = tmp_path / "rag_answers.json"
    path.write_text('[{"question": "raw text"}]', encoding="utf-8")
    monkeypatch.setattr(
        app_main,
        "settings",
        app_main.settings.model_copy(update={"rag_answer_cache_path": str(path)}),
    )
    monkeypatch.setattr(app_main, "check_config", spy("check", app_main.check_config))
    monkeypatch.setattr(
        app_main,
        "purge_legacy_answer_cache",
        spy("purge", app_main.purge_legacy_answer_cache),
    )
    monkeypatch.setattr(app_main, "start_warmup", spy("warmup"))
    return done


def test_startup_checks_the_settings_then_purges_the_old_answer_cache(
    steps, tmp_path
) -> None:
    with TestClient(app_main.app) as client:
        assert client.get("/health").status_code == 200
    assert steps == ["check", "purge", "warmup"]
    assert not (tmp_path / "rag_answers.json").exists()


def test_a_wrong_setting_stops_the_app_before_the_purge(
    steps, tmp_path, monkeypatch
) -> None:
    def fail(_settings) -> None:
        raise RuntimeError("wrong setting")

    monkeypatch.setattr(app_main, "check_config", fail)
    with pytest.raises(RuntimeError, match="wrong setting"), TestClient(app_main.app):
        pass
    assert steps == []
    assert (tmp_path / "rag_answers.json").exists()


def test_the_preflight_changes_nothing(steps, tmp_path, monkeypatch) -> None:
    """It runs before the migrations, when the old version may still be in use."""
    monkeypatch.setattr(preflight, "get_settings", lambda: app_main.settings)
    preflight.main()
    assert (tmp_path / "rag_answers.json").exists()
