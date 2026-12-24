"""Interactive terminal Human-in-the-Loop (HITL) approval gate with timeout."""

from __future__ import annotations

import hashlib
import io
import json
import queue
import select
import sys
import threading
from typing import Any


def compute_call_hash(tool_name: str, arguments: dict[str, Any]) -> str:
    """Return a deterministic SHA-256 digest for a tool invocation."""
    payload = json.dumps({"tool": tool_name, "arguments": arguments}, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _format_arguments(arguments: dict[str, Any]) -> str:
    return ", ".join(f"{key}={value!r}" for key, value in arguments.items())


def _read_line_with_thread(timeout_seconds: float) -> str | None:
    result: queue.Queue[str] = queue.Queue(maxsize=1)

    def _reader() -> None:
        try:
            result.put(sys.stdin.readline())
        except Exception:
            result.put("")

    thread = threading.Thread(target=_reader, daemon=True)
    thread.start()
    try:
        return result.get(timeout=timeout_seconds)
    except queue.Empty:
        return None


def _read_line_with_timeout(timeout_seconds: float) -> str | None:
    if timeout_seconds <= 0:
        return None
    if sys.platform == "win32":
        return _read_line_with_thread(timeout_seconds)
    try:
        sys.stdin.fileno()
    except (AttributeError, io.UnsupportedOperation, ValueError):
        return sys.stdin.readline()
    ready, _, _ = select.select([sys.stdin], [], [], timeout_seconds)
    return sys.stdin.readline() if ready else None


class HumanApprovalGate:
    """Prompt a human supervisor in the terminal before sensitive tool execution."""

    def __init__(self, *, auto_approve: bool = False) -> None:
        self.auto_approve = auto_approve
        self.last_approved_hash: str | None = None

    def request_approval(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        timeout_seconds: float = 30.0,
        *,
        auto_approve: bool | None = None,
    ) -> bool:
        """Request terminal approval; fail closed on denial, EOF, or timeout."""
        call_hash = compute_call_hash(tool_name, arguments)
        if self.auto_approve if auto_approve is None else auto_approve:
            self.last_approved_hash = call_hash
            return True

        formatted_args = _format_arguments(arguments)
        sys.stdout.write(
            f"\033[33m⚠️  [Panopti HITL] Agent requested tool call: {tool_name}({formatted_args})\033[0m\n"
            f"Approve execution? [y/N] (Auto-denies in {int(timeout_seconds)}s): "
        )
        sys.stdout.flush()

        response = _read_line_with_timeout(timeout_seconds)
        if response is None:
            sys.stdout.write(
                "\n\033[31m✖ [Panopti HITL] Approval timed out — execution denied.\033[0m\n"
            )
            sys.stdout.flush()
            return False

        approved = response.strip().lower() in {"y", "yes"}
        if approved:
            self.last_approved_hash = call_hash
        return approved

    def verify_call_hash(self, tool_name: str, arguments: dict[str, Any]) -> bool:
        """Verify that a pending execution matches the most recently approved call."""
        return self.last_approved_hash == compute_call_hash(tool_name, arguments)
