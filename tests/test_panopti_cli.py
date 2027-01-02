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
    "command",
    [
        ["doctor"],
        ["demo"],
        ["top"],
        ["live"],
        ["witness", "verify"],
        ["attest", "verify"],
        ["attest", "report"],
        ["replay"],
        ["synth"],
    ],
)
@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_cli_subcommand_help(command, flag, capsys: pytest.CaptureFixture[str]) -> None:
    """Each documented subcommand help path exits before doing command work."""
    assert main([*command, flag]) == 0
    assert "Usage: panopti" in capsys.readouterr().out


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


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["top", "--profile", "fintec"], "unknown profile 'fintec'"),
        (["top", "--profile"], "--profile needs a value"),
        (["demo", "--theme", "cyberpunx"], "unknown theme 'cyberpunx'"),
        (["demo", "--theme"], "--theme needs a value"),
    ],
)
def test_cli_rejects_unknown_or_missing_profile_and_theme(
    args: list[str], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(args) == 2
    assert message in capsys.readouterr().err


def test_cli_profile_accepts_mixed_case(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["top", "--profile", "FiNtEcH"]) == 0
    assert "PROFILE: FINTECH" in capsys.readouterr().out


def test_cli_theme_accepts_mixed_case(monkeypatch) -> None:
    called = {}

    def capture_demo(**kwargs):
        called.update(kwargs)
        return 0

    monkeypatch.setattr("panopti.demo.run_interactive_demo", capture_demo)
    assert main(["demo", "--theme", "MaTrIx"]) == 0
    assert called["theme"] == "matrix"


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


def test_cli_witness_verify_rejects_forged_empty_proof(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """panopti witness verify exits 1 and reports tampering for a forged empty proof."""
    forged = {
        "version": "1.0",
        "session_id": "forged",
        "root_hash": "f" * 64,
        "entry_count": 1,
        "entries": [],
    }
    proof_file = tmp_path / "forged_proof.json"
    proof_file.write_text(json.dumps(forged), encoding="utf-8")

    ret = main(["witness", "verify", str(proof_file)])

    assert ret == 1
    captured = capsys.readouterr().out
    assert "TAMPER DETECTED" in captured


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


def test_cli_attest_verify_key_before_and_after_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--key works both before and after the seal file path."""
    key = "cli-test-key-" + "x" * 32
    seal = AttestationEngine.create_seal(
        merkle_root="abc123merkle",
        tool_count=3,
        confidence_floor=0.95,
        secret_key=key,
    )
    seal_file = tmp_path / "seal.json"
    seal_file.write_text(seal.to_json(), encoding="utf-8")

    # --key after path
    assert main(["attest", "verify", str(seal_file), "--key", key]) == 0
    assert "VERIFIED ATTESTATION SEAL" in capsys.readouterr().out

    # --key before path
    assert main(["attest", "verify", "--key", key, str(seal_file)]) == 0
    assert "VERIFIED ATTESTATION SEAL" in capsys.readouterr().out


def test_cli_attest_verify_missing_key_value(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--key without a value returns exit code 1 with a usage error."""
    seal_file = tmp_path / "seal.json"
    seal_file.write_text("{}", encoding="utf-8")

    assert main(["attest", "verify", str(seal_file), "--key"]) == 1
    err = capsys.readouterr().err
    assert "--key needs a value" in err
    assert "Usage:" in err


def test_cli_attest_verify_unexpected_extra_arg(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Extra positional arguments return exit code 1 with a usage error."""
    seal_file = tmp_path / "seal.json"
    seal_file.write_text("{}", encoding="utf-8")

    assert main(["attest", "verify", str(seal_file), "extra_arg"]) == 1
    err = capsys.readouterr().err
    assert "unexpected argument" in err
    assert "Usage:" in err
