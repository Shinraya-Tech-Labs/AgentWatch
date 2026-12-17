from __future__ import annotations

import shutil

import pytest

from panoptis.adapters.claude_code import ClaudeCodeAdapter


async def _empty_stream():
    if False:  # pragma: no cover - makes this an async generator
        yield b""


class _FakeProcess:
    returncode = 0
    stderr = None

    def __init__(self) -> None:
        self.stdout = _empty_stream()

    async def wait(self) -> int:
        return 0


async def test_missing_cli_reports_a_clear_error(monkeypatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    with pytest.raises(RuntimeError, match="not found on PATH"):
        await ClaudeCodeAdapter()._run_subprocess(["claude", "-p", "hi"])


async def test_spawns_the_shim_resolved_from_path(monkeypatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: rf"C:\nodejs\{name}.CMD")
    captured: dict[str, object] = {}

    async def fake_exec(*argv, **kwargs):
        captured["argv"] = argv
        return _FakeProcess()

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)

    await ClaudeCodeAdapter()._run_subprocess(["claude", "-p", "hi"])

    # Windows npm shims are .CMD files; the bare name is not executable.
    assert captured["argv"] == (r"C:\nodejs\claude.CMD", "-p", "hi")


async def _lines(*lines: bytes):
    for line in lines:
        yield line


async def test_a_violation_in_the_stream_is_a_detection_not_a_block(monkeypatch) -> None:
    """TO-012: the CLI has already run the tool when its stream event is read."""
    import json

    from panoptis.core.schema import EventType, ExecutionStatus

    monkeypatch.setattr(shutil, "which", lambda name: name)
    call = {"type": "tool_use", "name": "Bash", "id": "t1", "input": {"command": "rm -rf /"}}

    class Proc(_FakeProcess):
        def __init__(self) -> None:
            self.stdout = _lines(json.dumps(call).encode() + b"\n")

    async def fake_exec(*argv, **kwargs):
        return Proc()

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)
    adapter = ClaudeCodeAdapter()
    await adapter._run_subprocess(["claude", "-p", "hi"])

    assert not any(e.is_blocked for e in adapter._events), "nothing was prevented"
    assert not any(e.event_type == EventType.SAFETY_BLOCK for e in adapter._events)
    tool = next(e for e in adapter._events if e.event_type == EventType.TOOL_CALL)
    assert tool.metadata["policy_violation"] is True
    assert tool.metadata["enforcement"] == "observation_only"
    check = next(e for e in adapter._events if e.event_type == EventType.SAFETY_CHECK)
    assert check.status == ExecutionStatus.FAILURE
    assert check.metadata["detected_after_execution"] is True


async def test_cooperative_stop_terminates_process_and_marks_session_blocked(monkeypatch) -> None:
    import json

    from panoptis.core.event_bus import EventBus, EventFilter
    from panoptis.core.schema import EventType, ExecutionStatus
    from panoptis.cost.ceiling import CostCeilingEnforcer

    monkeypatch.setattr(shutil, "which", lambda name: name)

    msg1 = {
        "type": "assistant",
        "message": {
            "id": "m1",
            "content": [{"type": "text", "text": "step 1"}],
            "usage": {"input_tokens": 60, "output_tokens": 50},
        },
    }
    msg2 = {
        "type": "assistant",
        "message": {
            "id": "m2",
            "content": [{"type": "text", "text": "step 2 should never emit"}],
            "usage": {"input_tokens": 60, "output_tokens": 50},
        },
    }

    class RunningProc:
        def __init__(self) -> None:
            self.returncode: int | None = None
            self.stderr = None
            self.terminated = False
            self.killed = False
            self.stdout = _lines(
                json.dumps(msg1).encode() + b"\n",
                json.dumps(msg2).encode() + b"\n",
            )

        def terminate(self) -> None:
            self.terminated = True
            self.returncode = -15

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9

        async def wait(self) -> int:
            return self.returncode if self.returncode is not None else 0

    proc = RunningProc()

    async def fake_exec(*argv, **kwargs):
        return proc

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)

    bus = EventBus()
    adapter = ClaudeCodeAdapter(event_bus=bus)
    enforcer = CostCeilingEnforcer(
        session_id=adapter.session_id,
        max_tokens=100,
        event_bus=bus,
        emit_event=adapter.emit_event,
        on_exceeded=lambda _breach: adapter.request_stop("cost_limit_exceeded"),
    )
    bus.subscribe_fn(
        enforcer.on_event,
        handler_id="test.ceiling",
        event_filter=EventFilter(session_ids={adapter.session_id}),
    )

    session = await adapter.run("test prompt", model="claude-sonnet-4-5")

    assert enforcer.triggered
    assert proc.terminated
    assert not proc.killed
    assert session.status == ExecutionStatus.BLOCKED
    assert session.metadata["stop_reason"] == "cost_limit_exceeded"
    # Second assistant line must not have been emitted
    planner_events = [e for e in adapter.events if e.event_type == EventType.PLANNER_OUTPUT]
    assert len(planner_events) == 1
    assert any(e.event_type == EventType.COST_LIMIT_EXCEEDED for e in adapter.events)
    assert not any(e.event_type == EventType.AGENT_ERROR for e in adapter.events)
    assert adapter.events[-1].event_type == EventType.SESSION_END
    assert adapter.events[-1].status == ExecutionStatus.BLOCKED


async def test_terminate_escalates_to_kill_after_grace_timeout() -> None:
    import asyncio

    class StubbornProc:
        def __init__(self) -> None:
            self.returncode: int | None = None
            self.terminated = False
            self.killed = False
            self._kill_event = asyncio.Event()

        def terminate(self) -> None:
            self.terminated = True

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9
            self._kill_event.set()

        async def wait(self) -> int:
            await self._kill_event.wait()
            return self.returncode or -9

    proc = StubbornProc()
    adapter = ClaudeCodeAdapter()
    await adapter._terminate_process(proc, grace_seconds=0.02)

    assert proc.terminated
    assert proc.killed


async def test_terminate_handles_process_lookup_error() -> None:
    class ExitedProc:
        returncode = None

        def terminate(self) -> None:
            raise ProcessLookupError

        async def wait(self) -> int:
            return 0

    adapter = ClaudeCodeAdapter()
    await adapter._terminate_process(ExitedProc(), grace_seconds=0.05)


async def test_windows_tree_kill_uses_run_cmd_taskkill(monkeypatch) -> None:
    import os

    from panoptis.cli._utils import run_cmd

    captured: list[list[str]] = []

    def fake_run(args, **kwargs):
        captured.append(list(args))
        return None

    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(run_cmd, "run", fake_run)

    class WinProc:
        pid = 4321
        returncode = None

        def terminate(self) -> None:
            self.returncode = 1

        async def wait(self) -> int:
            return 1

    adapter = ClaudeCodeAdapter()
    await adapter._terminate_process(WinProc(), grace_seconds=1.0)

    assert captured == [["taskkill", "/PID", "4321", "/T", "/F"]]


async def test_cancellation_cleans_up_subprocess(monkeypatch) -> None:
    import asyncio

    monkeypatch.setattr(shutil, "which", lambda name: name)
    started = asyncio.Event()

    async def hanging_stream():
        started.set()
        await asyncio.sleep(60)
        yield b""

    class HangingProc:
        def __init__(self) -> None:
            self.returncode: int | None = None
            self.stderr = None
            self.terminated = False
            self.stdout = hanging_stream()

        def terminate(self) -> None:
            self.terminated = True
            self.returncode = -15

        def kill(self) -> None:
            self.returncode = -9

        async def wait(self) -> int:
            return self.returncode if self.returncode is not None else -15

    proc = HangingProc()

    async def fake_exec(*argv, **kwargs):
        return proc

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)

    adapter = ClaudeCodeAdapter()
    task = asyncio.create_task(adapter._run_subprocess(["claude", "-p", "hi"]))
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert proc.terminated


async def test_session_totals_do_not_double_count_result_or_duplicate_messages(monkeypatch) -> None:
    import json

    monkeypatch.setattr(shutil, "which", lambda name: name)

    lines = [
        {
            "type": "assistant",
            "message": {
                "id": "m1",
                "content": [{"type": "text", "text": "part 1"}],
                "usage": {"input_tokens": 100, "output_tokens": 50},
            },
        },
        {
            "type": "assistant",
            "message": {
                "id": "m1",
                "content": [{"type": "text", "text": "part 2 same msg"}],
                "usage": {"input_tokens": 100, "output_tokens": 50},
            },
        },
        {
            "type": "result",
            "subtype": "success",
            "usage": {"input_tokens": 100, "output_tokens": 50},
            "total_cost_usd": 0.0025,
        },
    ]

    class Proc(_FakeProcess):
        def __init__(self) -> None:
            self.stdout = _lines(*(json.dumps(item).encode() + b"\n" for item in lines))

    async def fake_exec(*argv, **kwargs):
        return Proc()

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)

    adapter = ClaudeCodeAdapter()
    session = await adapter.run("hello", model="claude-sonnet-4-5")

    assert session.total_tokens == 150
    assert session.estimated_cost_usd == pytest.approx(0.0025)
