from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from panoptis.cli.main import app


def test_validate_command_accepts_valid_jsonl(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    event = {
        "event_id": "e1",
        "tenant_id": "t",
        "interp_id": "i",
        "normalizer": "n@1",
        "derived_from": [],
        "kind": "TOOL_INVOCATION",
        "status": "OK",
        "operation": "tool.call",
        "time": {"start": "2026-01-01T00:00:00+00:00", "ordering_key": "worker"},
    }
    path.write_text(json.dumps(event) + "\n", encoding="utf-8")
    result = CliRunner().invoke(app, ["validate", str(path)])
    assert result.exit_code == 0, result.output
    assert "Events: 1" in result.output


def test_validate_command_rejects_invalid_jsonl(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    path.write_text("{invalid}\n", encoding="utf-8")
    result = CliRunner().invoke(app, ["validate", str(path)])
    assert result.exit_code == 1
    assert "Invalid JSON on line 1" in result.output
