"""Unit tests for the Panopti CLI command center."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from panopti.attest import AttestationEngine
from panopti.cli import main
from panopti.replay import ReplayTape
from panopti.witness import WitnessChain


@pytest.mark.parametrize(
    "args",
    [
        ["--kill-file"],
        ["--kill-file", ""],
        ["--kill-file", "--fast"],
        ["--kill-file", "--no-color"],
        ["--kill-file", "--theme", "matrix"],
        ["--kill-file", "--kill-file", "stop"],
        ["--kill-file", "stop", "--kill-file"],
    ],
)
def test_demo_rejects_missing_kill_file(
    args: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """Reject missing kill-file paths before starting the demo."""
    with patch("panopti.demo.run_interactive_demo") as run_demo:
        assert main(["demo", *args]) == 2

    run_demo.assert_not_called()
    captured = capsys.readouterr()
    assert captured.err == "Error: --kill-file needs a value\n"
    assert captured.out == ""


def test_demo_accepts_kill_file_path(tmp_path: Path) -> None:
    """Allow a kill file that will be created while the demo runs."""
    kill_file = tmp_path / "emergency.stop"
    assert not kill_file.exists()

    with patch("panopti.demo.run_interactive_demo", return_value=0) as run_demo:
        assert main(["demo", "--kill-file", str(kill_file), "--fast"]) == 0

    run_demo.assert_called_once_with(
        fast=True,
        no_color=False,
        theme=None,
        kill_file=str(kill_file),
    )


def test_demo_without_kill_file() -> None:
    """Keep the kill-file option optional."""
    with patch("panopti.demo.run_interactive_demo", return_value=0) as run_demo:
        assert main(["demo", "--no-color"]) == 0

    run_demo.assert_called_once_with(
        fast=False,
        no_color=True,
        theme=None,
        kill_file=None,
    )


def test_cli_doctor_command(capsys: pytest.CaptureFixture[str]) -> None:
    """panopti doctor prints diagnostic report and banner."""
    ret = main(["doctor"])
    assert ret == 0
    captured = capsys.readouterr().out
    assert "PANOPTI RUNTIME DOCTOR" in captured
    assert "Overall Status" in captured


def test_cli_live_command(capsys: pytest.CaptureFixture[str]) -> None:
    """panopti top / live prints the live monitor."""
    ret = main(["live"])
    assert ret == 0
    captured = capsys.readouterr().out
    assert "PANOPTI LIVE MONITOR [PROFILE" in captured


def test_cli_witness_verify_valid(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """panopti witness verify confirms valid cryptographic proof."""
    chain = WitnessChain("test-cli-witness")
    chain.record("agent", "action_1", {"key": "val"})
    proof = chain.export_proof()

    proof_file = tmp_path / "test_proof.json"
    proof_file.write_text(json.dumps(proof), encoding="utf-8")

    ret = main(["witness", "verify", str(proof_file)])
    assert ret == 0
    # the old command name still works for existing scripts
    ret = main(["court", "verify", str(proof_file)])
    assert ret == 0
    captured = capsys.readouterr().out
    assert "VERIFIED: Witness proof" in captured


def test_cli_attest_verify(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """panopti attest verify confirms signed attestation seal."""
    key = "cli-test-key-" + "x" * 32  # at least 32 bytes; not a published key
    seal = AttestationEngine.create_seal(
        merkle_root="abc123merkle",
        tool_count=3,
        confidence_floor=0.95,
        secret_key=key,
    )
    seal_file = tmp_path / "seal.json"
    seal_file.write_text(seal.to_json(), encoding="utf-8")

    ret = main(["attest", "verify", str(seal_file), "--key", key])
    assert ret == 0
    captured = capsys.readouterr().out
    assert "VERIFIED ATTESTATION SEAL" in captured


def test_cli_attest_verify_has_no_default_key(tmp_path: Path, monkeypatch, capsys) -> None:
    """Without --key or AGENTWATCH_ATTEST_KEYS, verify refuses instead of using a public key."""
    for var in ("AGENTWATCH_ATTEST_KEYS", "AGENTWATCH_ATTEST_DEV_KEY"):
        monkeypatch.delenv(var, raising=False)
    seal = AttestationEngine.create_seal(merkle_root="m", tool_count=1, secret_key="k" * 40)
    seal_file = tmp_path / "seal.json"
    seal_file.write_text(seal.to_json(), encoding="utf-8")
    assert main(["attest", "verify", str(seal_file)]) == 2
    assert "no attestation signing key" in capsys.readouterr().err
    assert main(["attest", "verify", str(seal_file), "--key", "wrong" * 10]) == 1


def test_cli_replay(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """panopti replay replays recorded tape deterministically."""
    tape = ReplayTape()
    tape.record("step_a", {"x": 1}, "ok")
    tape_file = tmp_path / "tape.json"
    tape_file.write_text(tape.to_json(), encoding="utf-8")

    ret = main(["replay", str(tape_file)])
    assert ret == 0
    captured = capsys.readouterr().out
    assert "REPLAY CONGRUENT" in captured


def test_cli_synth(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """panopti synth analyzes trace and outputs synthesized invariants."""
    events = [
        {"tool_name": "fetch"},
        {"tool_name": "fetch"},
        {"tool_name": "fetch"},
    ]
    trace_file = tmp_path / "trace.json"
    trace_file.write_text(json.dumps(events), encoding="utf-8")

    ret = main(["synth", str(trace_file)])
    assert ret == 0
    captured = capsys.readouterr().out
    assert "SYNTHESIS COMPLETED" in captured
    assert "REPETITIVE_HAMMERING" in captured
