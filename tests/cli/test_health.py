"""The environment checks behind `panoptis doctor`: healthy and degraded paths."""

from __future__ import annotations

from sqlalchemy import create_engine
from typer.testing import CliRunner

from panoptis.cli._utils import health
from panoptis.cli.main import app

runner = CliRunner()


class _Redis:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    def ping(self) -> bool:
        if self.error:
            raise self.error
        return True


def test_python_too_old_fails_and_current_passes():
    assert health.check_runtime((3, 9, 1))[0][1] == "FAIL"
    assert health.check_runtime((3, 12, 0))[0] == ("Python", "OK", "3.12.0")


def test_missing_optional_package_only_warns(monkeypatch):
    monkeypatch.setattr(health.importlib.util, "find_spec", lambda name: None)
    rows = health.check_runtime((3, 12, 0))
    optional = [state for name, state, _ in rows if name.startswith("Package ")]
    assert optional and set(optional) == {"WARN"}


def test_storage_writable_low_space_and_unwritable(tmp_path):
    assert health.check_storage(tmp_path)[1] == "OK"
    assert health.check_storage(tmp_path, min_free_mb=10**9)[1] == "WARN"
    blocker = tmp_path / "a-file"
    blocker.write_text("x", encoding="utf-8")
    assert health.check_storage(blocker / "inside")[1] == "FAIL"


def test_database_reachable_and_broken(tmp_path):
    good = create_engine(f"sqlite:///{(tmp_path / 'ok.db').as_posix()}")
    assert health.check_database(good)[1] == "OK"
    bad = create_engine(f"sqlite:///{(tmp_path / 'missing-dir' / 'x.db').as_posix()}")
    assert health.check_database(bad)[1] == "FAIL"


def test_redis_skipped_healthy_and_down(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    assert health.check_redis() == ("Redis", "OK", "skipped, REDIS_URL is not set")
    url = "redis://user:secret@cache.internal:6380/0"
    ok = health.check_redis(url, client_factory=lambda _: _Redis())
    assert ok[1] == "OK" and "cache.internal:6380" in ok[2]
    down = health.check_redis(url, client_factory=lambda _: _Redis(ConnectionError("no route")))
    assert down[1] == "FAIL" and "secret" not in down[2]


def test_doctor_exits_zero_when_healthy(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTWATCH_HOME", str(tmp_path))
    monkeypatch.delenv("REDIS_URL", raising=False)
    result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 0, result.output
    for label in ("Python", "Storage", "Database connection", "Redis"):
        assert label in result.output


def test_doctor_exits_one_when_a_critical_check_fails(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTWATCH_HOME", str(tmp_path))
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")  # nothing listens on port 1
    result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 1, result.output
    assert "FAIL" in result.output
