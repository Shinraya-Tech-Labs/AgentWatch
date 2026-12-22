"""Unit tests for the interactive terminal HITL approval gate."""

from __future__ import annotations

import io
from unittest.mock import patch

from panopti.approval import HumanApprovalGate, compute_call_hash


def test_request_approval_accepts_lowercase_y() -> None:
    gate = HumanApprovalGate()
    with (
        patch("sys.stdin", io.StringIO("y\n")),
        patch("sys.stdout", new_callable=io.StringIO) as out,
    ):
        assert gate.request_approval("send_email", {"to": "user@corp.com"}) is True
    output = out.getvalue()
    assert "[Panopti HITL]" in output
    assert "send_email(to='user@corp.com')" in output


def test_request_approval_accepts_uppercase_y_and_yes() -> None:
    gate = HumanApprovalGate()
    with patch("sys.stdin", io.StringIO("Y\n")), patch("sys.stdout", new_callable=io.StringIO):
        assert gate.request_approval("drop_table", {"table": "users"}) is True
    with patch("sys.stdin", io.StringIO("  yes \n")), patch("sys.stdout", new_callable=io.StringIO):
        assert gate.request_approval("drop_table", {"table": "users"}) is True


def test_request_approval_denies_explicit_n() -> None:
    gate = HumanApprovalGate()
    with patch("sys.stdin", io.StringIO("n\n")), patch("sys.stdout", new_callable=io.StringIO):
        assert gate.request_approval("send_email", {"to": "user@corp.com"}) is False


def test_request_approval_denies_empty_or_invalid_input() -> None:
    gate = HumanApprovalGate()
    with patch("sys.stdin", io.StringIO("\n")), patch("sys.stdout", new_callable=io.StringIO):
        assert gate.request_approval("send_email", {"to": "user@corp.com"}) is False
    with patch("sys.stdin", io.StringIO("maybe\n")), patch("sys.stdout", new_callable=io.StringIO):
        assert gate.request_approval("send_email", {"to": "user@corp.com"}) is False


def test_request_approval_denies_on_eof() -> None:
    gate = HumanApprovalGate()
    with patch("sys.stdin", io.StringIO("")), patch("sys.stdout", new_callable=io.StringIO):
        assert gate.request_approval("send_email", {"to": "user@corp.com"}) is False


def test_request_approval_denies_on_timeout_via_select() -> None:
    gate = HumanApprovalGate()
    fake_stdin = io.StringIO("y\n")
    fake_stdin.fileno = lambda: 0  # type: ignore[method-assign]
    with (
        patch("sys.stdin", fake_stdin),
        patch("sys.stdout", new_callable=io.StringIO) as out,
        patch("panopti.approval.select.select", return_value=([], [], [])),
    ):
        assert (
            gate.request_approval("send_email", {"to": "user@corp.com"}, timeout_seconds=5.0)
            is False
        )
    assert "Approval timed out" in out.getvalue()


def test_request_approval_succeeds_when_select_ready() -> None:
    gate = HumanApprovalGate()
    fake_stdin = io.StringIO("y\n")
    fake_stdin.fileno = lambda: 0  # type: ignore[method-assign]
    with (
        patch("sys.stdin", fake_stdin),
        patch("sys.stdout", new_callable=io.StringIO),
        patch("panopti.approval.select.select", return_value=([fake_stdin], [], [])),
    ):
        assert (
            gate.request_approval("send_email", {"to": "user@corp.com"}, timeout_seconds=5.0)
            is True
        )


def test_request_approval_fails_closed_on_non_positive_timeout() -> None:
    gate = HumanApprovalGate()
    with patch("sys.stdin", io.StringIO("y\n")), patch("sys.stdout", new_callable=io.StringIO):
        assert (
            gate.request_approval("send_email", {"to": "user@corp.com"}, timeout_seconds=0) is False
        )


def test_auto_approve_instance_flag_bypasses_prompt() -> None:
    gate = HumanApprovalGate(auto_approve=True)
    with (
        patch("sys.stdin", io.StringIO("n\n")),
        patch("sys.stdout", new_callable=io.StringIO) as out,
    ):
        assert gate.request_approval("send_email", {"to": "user@corp.com"}) is True
    assert out.getvalue() == ""


def test_auto_approve_per_call_override() -> None:
    gate = HumanApprovalGate(auto_approve=False)
    with patch("sys.stdin", io.StringIO("n\n")), patch("sys.stdout", new_callable=io.StringIO):
        assert (
            gate.request_approval("send_email", {"to": "user@corp.com"}, auto_approve=True) is True
        )


def test_call_hash_prevents_approval_reuse_across_calls() -> None:
    gate = HumanApprovalGate()
    args = {"to": "alice@corp.com", "amount": 10}
    with patch("sys.stdin", io.StringIO("y\n")), patch("sys.stdout", new_callable=io.StringIO):
        assert gate.request_approval("transfer", args) is True

    assert gate.last_approved_hash == compute_call_hash("transfer", args)
    assert gate.verify_call_hash("transfer", args) is True
    assert gate.verify_call_hash("transfer", {"to": "mallory@evil.com", "amount": 10}) is False
    assert gate.verify_call_hash("delete_db", args) is False


def test_request_approval_windows_path_returns_input(monkeypatch) -> None:
    import io
    import sys

    from panopti.approval import HumanApprovalGate

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))
    gate = HumanApprovalGate()
    assert gate.request_approval("shell", {"cmd": "ls"}, timeout_seconds=1.0) is True


def test_request_approval_windows_path_times_out(monkeypatch) -> None:
    import sys
    import time

    from panopti.approval import HumanApprovalGate

    class _SlowStdin:
        def readline(self) -> str:
            time.sleep(0.5)
            return "y\n"

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "stdin", _SlowStdin())
    gate = HumanApprovalGate()
    assert gate.request_approval("shell", {"cmd": "rm"}, timeout_seconds=0.05) is False
