"""Unit tests for panopti.doctor diagnostics and CLI exit codes."""

from __future__ import annotations

import pytest

from panopti import doctor
from panopti.cli import main


def test_run_diagnostics_healthy() -> None:
    """A normal install reports healthy status with all components ok."""
    diag = doctor.run_diagnostics()
    assert diag["status"] == "healthy"
    assert diag["components"]["guard"]["status"] == "ok"
    assert diag["components"]["witness"]["status"] == "ok"
    assert diag["components"]["storage"]["status"] == "ok"

    report = doctor.format_doctor_report(diag)
    assert "Overall Status: HEALTHY" in report
    assert "All pre-execution interceptors and forensic witnesses operational." in report


def test_run_diagnostics_degraded(monkeypatch: pytest.MonkeyPatch) -> None:
    """A raising component marks status degraded and lists the failing component."""

    def boom(*args, **kwargs):
        raise RuntimeError("witness failure")

    monkeypatch.setattr(doctor.WitnessChain, "record", boom)
    diag = doctor.run_diagnostics()
    assert diag["status"] == "degraded"
    assert diag["components"]["witness"]["status"] == "error"

    report = doctor.format_doctor_report(diag)
    assert "Overall Status: DEGRADED" in report
    assert "All pre-execution interceptors and forensic witnesses operational." not in report
    assert "witness" in report


def test_cli_doctor_exit_codes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """panopti doctor exits 0 when healthy and 1 when degraded."""
    assert main(["doctor"]) == 0
    out_ok = capsys.readouterr().out
    assert "All pre-execution interceptors and forensic witnesses operational." in out_ok

    monkeypatch.setattr(
        doctor,
        "run_diagnostics",
        lambda: {
            "status": "degraded",
            "system": {"python_version": "3.12.0", "machine": "x86_64"},
            "components": {"witness": {"status": "error", "error": "boom"}},
        },
    )
    assert main(["doctor"]) == 1
    out_bad = capsys.readouterr().out
    assert "All pre-execution interceptors and forensic witnesses operational." not in out_bad
    assert "witness" in out_bad
