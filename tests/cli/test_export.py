"""`panoptis export`: incident briefs and evidence envelopes for a recorded run."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from panoptis.cli.main import app
from panoptis.lab.observe import observe
from panoptis.query.workspace import Workspace
from panoptis.runtime.engine import Engine
from panoptis.storage.store import Store

EXAMPLE = str(Path(__file__).resolve().parents[2] / "examples" / "research_system.py")
runner = CliRunner()


@pytest.fixture
def recorded(tmp_path):
    """A real run with a failing-then-retried tool, stored in a throwaway SQLite file."""
    url = f"sqlite:///{(tmp_path / 'aw.db').as_posix()}"
    store = Store(url)
    res = observe(Engine(store), ["python", EXAMPLE, "--variant", "flaky_tool"])
    assert res.exit_code == 0 and res.run_id, res.stderr
    store.close()
    return url, res.run_id


def _export(url: str, *args: str):
    return runner.invoke(app, ["export", *args, "--store", url])


def test_jsonl_lines_are_canonical_envelopes(recorded):
    url, run_id = recorded
    result = _export(url, run_id[:8], "--format", "jsonl")
    assert result.exit_code == 0, result.output

    envelopes = [json.loads(line) for line in result.stdout.splitlines()]
    assert envelopes

    store = Store(url)
    try:
        ws = Workspace(store, process=False)
        cited = {o for e in ws.events(run_id) for o in e["derived_from"]}
        for env in envelopes:
            stored = store.get_observation(env["obs_id"], tenant_id="default")
            assert env == json.loads(json.dumps(stored.to_dict(), default=str))
        # every observation the run's events rely on is exported exactly once
        assert sorted(e["obs_id"] for e in envelopes) == sorted(cited)
    finally:
        store.close()


def test_markdown_brief_has_metadata_timeline_and_failures(recorded):
    url, run_id = recorded
    result = _export(url, run_id)  # markdown is the default
    assert result.exit_code == 0, result.output
    brief = result.stdout

    assert f"# Incident brief: run {run_id[:8]}" in brief
    for heading in ("## Run metadata", "## Timeline", "## Failures and divergences"):
        assert heading in brief
    assert f"| Run ID | {run_id} |" in brief
    assert "| Total steps |" in brief
    assert "| # | Start | Kind | Operation | Actor | Status | ms |" in brief
    # the flaky calculator failed twice before succeeding
    assert "TOOL_INVOCATION" in brief and "ERROR" in brief
    assert "- `" in brief


def test_output_option_writes_file_and_keeps_stdout_clean(recorded, tmp_path):
    url, run_id = recorded
    target = tmp_path / "brief.md"
    result = _export(url, run_id, "--output", str(target))
    assert result.exit_code == 0, result.output
    assert target.read_text(encoding="utf-8").startswith("# Incident brief")
    assert "# Incident brief" not in result.stdout  # only a short confirmation


def test_unknown_format_is_a_clean_error(recorded):
    url, run_id = recorded
    result = _export(url, run_id, "--format", "pdf")
    assert result.exit_code == 1
    assert "unknown format" in result.output


def test_unknown_run_is_a_clean_error(recorded):
    url, _ = recorded
    result = _export(url, "does-not-exist")
    assert result.exit_code == 1
    assert "no run matches" in result.output
