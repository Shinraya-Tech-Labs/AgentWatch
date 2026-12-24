"""TO-025: the kill switch and suspensions across the supported runtime topology.

Paths: protect_tool, enforce_call (sync/async), watch() with and without protection,
the MCP gateway; another process sharing the host (kill file) and another process
sharing only the store (ledger); restart; concurrency; in-flight calls, pending
approvals and streams; tenant scoping; the API's authorization and the CLI.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from panoptis.core.watcher import AgentWatchBlockedError, watch
from panoptis.protect import (
    ActionBlocked,
    ApprovalBroker,
    ControlState,
    ProtectionConfig,
    ProtectionPipeline,
    ProtectLedger,
    ToolAction,
    protect_tool,
)
from panoptis.protect.enforce import aenforce_call, enforce_call


def act(
    agent: str = "coder",
    session: str = "s1",
    tenant: str = "default",
    tool: str = "read_file",
    **args: Any,
) -> ToolAction:
    return ToolAction(
        agent_id=agent,
        session_id=session,
        tenant_id=tenant,
        tool=tool,
        arguments=args or {"path": "a.txt"},
    )


def store_url(tmp_path: Path) -> str:
    return f"sqlite:///{(tmp_path / 'shared.db').as_posix()}"


# ── every execution path ────────────────────────────────────────────────────────────


def test_kill_switch_blocks_every_execution_path(ledger):
    p = ProtectionPipeline(ledger=ledger)
    runs: list[str] = []

    @protect_tool(pipeline=p, agent_id="coder", session_id="s1")
    def read_file(path: str) -> str:
        runs.append("protect_tool")
        return "x"

    class Agent:
        def run(self, command: str) -> str:
            runs.append(f"watch:{command}")
            return "ok"

    protected_agent = watch(Agent(), protection=p)
    legacy_agent = watch(Agent())

    async def tool(args):
        runs.append("async")
        return "x"

    p.control.trip("drill", actor="test")
    with pytest.raises(ActionBlocked):
        read_file("a.txt")
    with pytest.raises(ActionBlocked):
        enforce_call(p, act(), lambda a: runs.append("sync"))
    with pytest.raises(ActionBlocked):
        asyncio.run(aenforce_call(p, act(), tool))
    with pytest.raises(AgentWatchBlockedError):
        protected_agent.run("echo hi")
    with pytest.raises(AgentWatchBlockedError):  # the legacy gate shares the kill file
        legacy_agent.run("echo hi")
    assert runs == []
    p.control.reset("drill over", actor="test")
    assert read_file("a.txt") == "x" and legacy_agent.run("echo hi") == "ok"


async def test_kill_switch_blocks_the_mcp_gateway(ledger):
    from panoptis.protect.mcp_gateway import MCPGateway

    p = ProtectionPipeline(ledger=ledger)
    sent: list[dict] = []
    replies: list[dict] = []

    async def up(m):
        sent.append(m)

    async def cl(m):
        replies.append(m)

    gw = MCPGateway(p, send_client=cl, send_upstream=up)
    p.control.trip("drill")
    await gw.from_client(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "echo", "arguments": {"text": "x"}},
        }
    )
    for _ in range(100):
        if replies:
            break
        await asyncio.sleep(0.02)
    assert sent == [] and replies[0]["result"]["isError"] is True
    assert "KILL_SWITCH" in replies[0]["result"]["_meta"]["agentwatch"]["findings"]


# ── across processes ────────────────────────────────────────────────────────────────

AGENT = textwrap.dedent(
    """
    import json, sys, time
    from panoptis.protect import ProtectionPipeline, ProtectLedger, ToolAction, ActionBlocked
    from panoptis.protect.control import ControlState
    from panoptis.protect.enforce import enforce_call
    store, marker, use_ledger = sys.argv[1], sys.argv[2], sys.argv[3] == "1"
    ledger = ProtectLedger(store)
    p = ProtectionPipeline(ledger=ledger, control=ControlState(ledger if use_ledger else None, refresh_s=0.0))
    print("ready", flush=True)
    i = 0
    while True:
        line = sys.stdin.readline()
        if not line or line.strip() == "quit":
            break
        i += 1
        a = ToolAction(agent_id="coder", session_id="proc", tool="read_file", arguments={"path": str(i)})
        try:
            enforce_call(p, a, lambda args: open(marker, "a").write(args["path"] + "\\n"))
            print("ran", flush=True)
        except ActionBlocked as b:
            print("blocked " + b.decision.findings[0].code, flush=True)
    """
)


def _spawn(tmp_path: Path, store: str, use_ledger: bool, kill_file: Path) -> subprocess.Popen[str]:
    script = tmp_path / "agent.py"
    script.write_text(AGENT, encoding="utf-8")
    env = {**os.environ, "AGENTWATCH_KILL_FILE": str(kill_file), "PYTHONIOENCODING": "utf-8"}
    proc = subprocess.Popen(  # noqa: S603
        [
            sys.executable,
            str(script),
            store,
            str(tmp_path / "marker.txt"),
            "1" if use_ledger else "0",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env=env,
        cwd=str(Path(__file__).resolve().parents[2]),
    )
    assert proc.stdout.readline().strip() == "ready"
    return proc


def _call(proc: subprocess.Popen[str]) -> str:
    proc.stdin.write("go\n")
    proc.stdin.flush()
    return proc.stdout.readline().strip()


def test_another_process_on_this_host_stops_and_resumes_through_the_kill_file(tmp_path):
    kill_file = tmp_path / "protect.kill"
    proc = _spawn(tmp_path, store_url(tmp_path), use_ledger=False, kill_file=kill_file)
    try:
        assert _call(proc) == "ran"
        operator = ControlState(None, kill_switch=None)
        operator.kill_switch.kill_file = kill_file
        operator.trip("incident", actor="ops")
        assert _call(proc) == "blocked KILL_SWITCH"
        operator.reset("resolved", actor="ops")  # removes the file: the other process resumes
        assert _call(proc) == "ran"
    finally:
        proc.stdin.write("quit\n")
        proc.stdin.flush()
        proc.wait(timeout=30)
    assert (tmp_path / "marker.txt").read_text().split() == ["1", "3"]


def test_another_process_sharing_only_the_store_stops_through_the_ledger(tmp_path):
    store = store_url(tmp_path)
    proc = _spawn(tmp_path, store, use_ledger=True, kill_file=tmp_path / "agent-host.kill")
    try:
        assert _call(proc) == "ran"
        lg = ProtectLedger(store)
        operator = ControlState(lg)
        operator.kill_switch.kill_file = tmp_path / "operator-host.kill"  # a different host
        operator.trip("incident", actor="ops")
        assert _call(proc) == "blocked KILL_SWITCH"
        operator.suspend_agent("coder", "investigating", actor="ops")
        operator.reset("resolved", actor="ops")
        assert _call(proc) == "blocked AGENT_SUSPENDED"
        operator.resume_agent("coder", "done", actor="ops")
        assert _call(proc) == "ran"
        lg.store.close()
    finally:
        proc.stdin.write("quit\n")
        proc.stdin.flush()
        proc.wait(timeout=30)


def test_state_survives_a_restart(tmp_path):
    store = store_url(tmp_path)
    lg = ProtectLedger(store)
    c = ControlState(lg)
    c.kill_switch.kill_file = tmp_path / "a.kill"
    c.trip("before restart", actor="ops")
    c.suspend_session("s9", "later", actor="ops", tenant_id="acme")
    lg.store.close()
    fresh = ProtectionPipeline(
        ledger=ProtectLedger(store), control=ControlState(ProtectLedger(store))
    )
    fresh.control.kill_switch.kill_file = tmp_path / "other.kill"
    with pytest.raises(ActionBlocked) as exc:
        enforce_call(fresh, act(), lambda a: None)
    assert exc.value.decision.findings[0].code == "KILL_SWITCH"
    assert fresh.control.status(tenant_id="acme")["suspended_sessions"].keys() == {"s9"}


def test_an_unreadable_kill_file_location_fails_closed(tmp_path, monkeypatch):
    c = ControlState(None)

    def boom(self):
        raise PermissionError("denied")

    monkeypatch.setattr(type(c.kill_switch.kill_file), "exists", boom)
    killed, reason = c.local_kill()
    assert killed and "not checkable" in reason


# ── concurrency, in-flight calls, approvals, streams ───────────────────────────────


def test_concurrent_callers_never_start_a_new_call_after_the_trip(ledger):
    """A call that begins after the trip never runs; one admitted just before may finish."""
    p = ProtectionPipeline(ledger=ledger)
    calls: list[tuple[float, bool]] = []  # (when the call began, whether the tool ran)
    lock = threading.Lock()
    tripped: list[float] = []

    def worker(n: int) -> None:
        for i in range(40):
            began = time.perf_counter()
            ran = []
            try:
                enforce_call(p, act(session=f"w{n}", path=f"{n}-{i}"), lambda a: ran.append(1))
            except ActionBlocked:
                pass
            with lock:
                calls.append((began, bool(ran)))

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    time.sleep(0.05)
    p.control.trip("race", actor="test")
    tripped.append(time.perf_counter())
    for t in threads:
        t.join()
    after = [ran for began, ran in calls if began > tripped[0]]
    assert after and not any(after)
    assert any(ran for began, ran in calls if began < tripped[0])


def test_in_flight_call_finishes_and_later_calls_are_blocked(ledger):
    p = ProtectionPipeline(ledger=ledger)
    started, release = threading.Event(), threading.Event()
    results: list[Any] = []

    def slow(args):
        started.set()
        release.wait(5)
        return "finished"

    t = threading.Thread(target=lambda: results.append(enforce_call(p, act(), slow)))
    t.start()
    started.wait(5)
    p.control.trip("mid-call", actor="test")
    release.set()
    t.join(5)
    assert results == ["finished"]  # documented: a running tool is not interrupted
    with pytest.raises(ActionBlocked):
        enforce_call(p, act(), lambda a: "no")


def test_trip_while_waiting_for_approval_cancels_the_request(ledger):
    broker = ApprovalBroker(ledger, timeout_s=30, poll_s=0.02)
    p = ProtectionPipeline(
        ledger=ledger, approvals=broker, config=ProtectionConfig(approval_timeout_s=30)
    )
    runs: list[int] = []
    errors: list[ActionBlocked] = []
    a = act(tool="bash", command="git push --force origin main")

    def agent():
        try:
            enforce_call(p, a, lambda x: runs.append(1))
        except ActionBlocked as b:
            errors.append(b)

    t = threading.Thread(target=agent)
    t.start()
    for _ in range(200):
        if broker.pending():
            break
        time.sleep(0.02)
    req = broker.pending()[0]
    p.control.trip("stop everything", actor="ops")
    t.join(10)
    assert runs == [] and errors
    assert broker.get(req["request_id"])["state"] == "cancelled"
    # a late approval cannot revive it
    out = broker.resolve(req["request_id"], True, "alice", tenant_id="default")
    assert out.approved is False and out.cancelled


def test_trip_after_approval_but_before_execution_still_blocks(ledger):
    tripper: list[ControlState] = []

    def approver(req):
        tripper[0].trip("approved, then stopped", actor="ops")
        return True

    p = ProtectionPipeline(
        ledger=ledger, approvals=ApprovalBroker(ledger, approver=approver, timeout_s=5)
    )
    tripper.append(p.control)
    runs: list[int] = []
    with pytest.raises(ActionBlocked) as exc:
        enforce_call(
            p, act(tool="bash", command="git push --force origin main"), lambda x: runs.append(1)
        )
    assert runs == [] and any(f.code == "KILL_SWITCH" for f in exc.value.decision.findings)


def test_trip_ends_a_streamed_result(ledger):
    p = ProtectionPipeline(ledger=ledger)

    def stream(args):
        for i in range(10):
            if i == 3:
                p.control.trip("mid-stream", actor="test")
            yield f"chunk {i}"

    got: list[str] = []
    with pytest.raises(ActionBlocked):
        for c in enforce_call(p, act(), stream):
            got.append(c)
    assert got == ["chunk 0", "chunk 1", "chunk 2"]  # chunk 3 was produced after the trip


# ── suspensions: scoped, authorized, audited ───────────────────────────────────────


def test_suspensions_are_tenant_scoped(ledger):
    p = ProtectionPipeline(ledger=ledger)
    p.control.suspend_agent("coder", "acme only", actor="ops", tenant_id="acme")
    with pytest.raises(ActionBlocked) as exc:
        enforce_call(p, act(tenant="acme"), lambda a: None)
    assert exc.value.decision.findings[0].code == "AGENT_SUSPENDED"
    assert (
        enforce_call(p, act(tenant="globex"), lambda a: "ok") == "ok"
    )  # same agent id, other tenant
    p.control.suspend_session("s1", "one session", actor="ops", tenant_id="globex")
    with pytest.raises(ActionBlocked):
        enforce_call(p, act(tenant="globex"), lambda a: None)
    assert enforce_call(p, act(tenant="globex", session="s2"), lambda a: "ok") == "ok"


def test_control_actions_need_a_reason_and_are_audited(ledger):
    c = ControlState(ledger)
    with pytest.raises(ValueError):
        c.suspend_agent("coder", "  ", actor="ops")
    c.suspend_agent("coder", "why", actor="ops", tenant_id="acme")
    c.resume_agent("coder", "ok", actor="ops2", tenant_id="acme")
    h = c.history()
    assert [(r["action"], r["actor"], r["tenant_id"]) for r in h[:2]] == [
        ("resume", "ops2", "acme"),
        ("suspend", "ops", "acme"),
    ]


@pytest.fixture
def api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from panoptis.api import protect_control, server

    lg = ProtectLedger(store_url(tmp_path))
    state = ControlState(lg, refresh_s=0.0)
    state.kill_switch.kill_file = tmp_path / "api.kill"
    protect_control.set_control(state)
    monkeypatch.setenv("AGENTWATCH_TENANT_KEYS", "acme=key-acme,globex=key-globex")
    monkeypatch.setattr(server, "_CLOUD_MODE", False)
    monkeypatch.setattr(server, "_API_KEY", "operator-key")
    with TestClient(server.app) as c:
        yield c, state
    protect_control.set_control(None)
    lg.store.close()


def test_api_global_controls_are_operator_only(api):
    c, state = api
    body = {"reason": "drill"}
    assert (
        c.post(
            "/api/v1/protect/control/kill", json=body, headers={"X-API-Key": "key-acme"}
        ).status_code
        == 403
    )
    assert c.post("/api/v1/protect/control/kill", json=body).status_code == 401
    assert not state.status()["killed"]
    r = c.post(
        "/api/v1/protect/control/kill",
        json={"reason": "drill", "actor": "alice"},
        headers={"X-API-Key": "operator-key"},
    )
    assert r.status_code == 200 and state.status()["killed"] and state.local_kill()[0]
    st = c.get("/api/v1/protect/control", headers={"X-API-Key": "key-globex"}).json()
    assert st["killed"] is True and "local_kill_file" not in st  # tenants see that they are stopped
    assert (
        c.post(
            "/api/v1/protect/control/reset", json=body, headers={"X-API-Key": "key-globex"}
        ).status_code
        == 403
    )
    assert (
        c.post(
            "/api/v1/protect/control/reset", json=body, headers={"X-API-Key": "operator-key"}
        ).status_code
        == 200
    )
    assert (
        c.get("/api/v1/protect/control/history", headers={"X-API-Key": "key-acme"}).status_code
        == 403
    )
    hist = c.get("/api/v1/protect/control/history", headers={"X-API-Key": "operator-key"}).json()[
        "records"
    ]
    assert [r["action"] for r in hist[:2]] == ["reset", "trip"] and hist[1][
        "actor"
    ] == "operator:alice"


def test_api_suspensions_are_scoped_to_the_callers_tenant(api):
    c, state = api
    r = c.post(
        "/api/v1/protect/control/agents/coder/suspend",
        json={"reason": "check", "actor": "bob"},
        headers={"X-API-Key": "key-acme"},
    )
    assert r.status_code == 200 and r.json()["actor"] == "acme:bob"
    acme = c.get("/api/v1/protect/control", headers={"X-API-Key": "key-acme"}).json()
    globex = c.get("/api/v1/protect/control", headers={"X-API-Key": "key-globex"}).json()
    assert set(acme["suspended_agents"]) == {"coder"} and globex["suspended_agents"] == {}
    # globex cannot lift acme's suspension: its resume applies to globex/coder only
    c.post(
        "/api/v1/protect/control/agents/coder/resume",
        json={"reason": "x"},
        headers={"X-API-Key": "key-globex"},
    )
    assert "acme/coder" in state.snapshot(force=True).suspended_agents
    assert (
        c.post(
            "/api/v1/protect/control/sessions/s1/suspend",
            json={"reason": ""},
            headers={"X-API-Key": "key-acme"},
        ).status_code
        == 422
    )


def test_cli_controls(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from panoptis.cli.main import app

    monkeypatch.setenv("AGENTWATCH_KILL_FILE", str(tmp_path / "cli.kill"))
    store = store_url(tmp_path)
    run = CliRunner().invoke
    assert (
        run(
            app,
            ["protect", "control", "kill", "--reason", "drill", "--store", store, "--actor", "ci"],
        ).exit_code
        == 0
    )
    st = json.loads(run(app, ["protect", "control", "status", "--store", store]).stdout)
    assert st["killed"] and st["local_killed"] and st["kill_actor"] == "cli:ci"
    assert (
        run(
            app,
            [
                "protect",
                "control",
                "suspend-agent",
                "coder",
                "--reason",
                "x",
                "--tenant",
                "acme",
                "--store",
                store,
            ],
        ).exit_code
        == 0
    )
    assert (
        run(app, ["protect", "control", "reset", "--reason", "done", "--store", store]).exit_code
        == 0
    )
    st = json.loads(
        run(app, ["protect", "control", "status", "--store", store, "--tenant", "acme"]).stdout
    )
    assert not st["killed"] and set(st["suspended_agents"]) == {"coder"}
    hist = json.loads(run(app, ["protect", "control", "history", "--store", store]).stdout)
    assert [h["action"] for h in hist] == ["reset", "suspend", "trip"]


# ── sentinel telemetry & API path redaction (issue #843 phase 3) ────────────────────


def test_sentinel_status_clear_and_kill_file(tmp_path):
    c = ControlState(None)
    c.kill_switch.kill_file = tmp_path / "sentinel.kill"

    clear = c.sentinel_status()
    assert clear == {
        "active": False,
        "file_present": False,
        "latched": False,
        "check_failed": False,
        "channel": "clear",
    }
    st = c.status()
    assert st["sentinel_active"] is False
    assert st["sentinel"] == clear

    c.kill_switch.kill_file.write_text("out-of-band stop", encoding="utf-8")
    present = c.sentinel_status()
    assert present == {
        "active": True,
        "file_present": True,
        "latched": False,
        "check_failed": False,
        "channel": "kill_file",
    }
    st = c.status()
    assert st["killed"] is False  # ledger not tripped, local sentinel is
    assert st["sentinel_active"] is True
    assert st["sentinel"] == present
    assert st["local_kill_reason"] == "out-of-band stop"


def test_sentinel_status_memory_latch_when_kill_file_write_fails(tmp_path, monkeypatch):
    c = ControlState(None)
    c.kill_switch.kill_file = tmp_path / "unwritable.kill"

    def fail_write(*args, **kwargs):
        raise OSError("read-only filesystem")

    monkeypatch.setattr(Path, "write_text", fail_write)
    c.trip("disk full", actor="ops")

    snap = c.sentinel_status()
    assert snap == {
        "active": True,
        "file_present": False,
        "latched": True,
        "check_failed": False,
        "channel": "memory_latch",
    }
    st = c.status()
    assert st["sentinel_active"] is True
    assert st["local_killed"] is True
    assert st["local_kill_reason"] == "disk full"


def test_sentinel_status_fail_closed_and_channel_precedence(tmp_path, monkeypatch):
    c = ControlState(None)
    c.kill_switch.kill_file = tmp_path / "prec.kill"

    # Both file_present and latched -> kill_file wins
    c.kill_switch.kill_file.write_text("file reason", encoding="utf-8")
    c._latched = "latch reason"
    both = c.sentinel_status()
    assert both == {
        "active": True,
        "file_present": True,
        "latched": True,
        "check_failed": False,
        "channel": "kill_file",
    }

    # Both check_failed and latched -> fail_closed wins
    def boom(self):
        raise PermissionError("denied")

    monkeypatch.setattr(type(c.kill_switch.kill_file), "exists", boom)
    failed = c.sentinel_status()
    assert failed == {
        "active": True,
        "file_present": False,
        "latched": True,
        "check_failed": True,
        "channel": "fail_closed",
    }
    assert c.status()["sentinel_active"] is True


def test_ledger_killed_and_local_sentinel_remain_distinguishable(tmp_path):
    store = store_url(tmp_path)
    lg = ProtectLedger(store)
    remote = ControlState(lg, refresh_s=0.0)
    remote.kill_switch.kill_file = tmp_path / "remote.kill"
    remote.trip("remote incident", actor="ops")

    local = ControlState(lg, refresh_s=0.0)
    local.kill_switch.kill_file = tmp_path / "local.kill"
    st = local.status()
    assert st["killed"] is True
    assert st["sentinel_active"] is False
    assert st["sentinel"]["channel"] == "clear"
    lg.store.close()


def test_api_sentinel_and_fleet_telemetry_with_path_redaction(api, monkeypatch):
    c, state = api
    kill_path = str(state.kill_switch.kill_file)

    # 1. Clear state: telemetry flags false, no path exposed
    r = c.get("/api/v1/protect/control", headers={"X-API-Key": "key-acme"})
    assert r.status_code == 200
    body = r.json()
    assert "local_kill_file" not in body
    assert body["sentinel_active"] is False
    assert body["sentinel"] == {
        "active": False,
        "file_present": False,
        "latched": False,
        "check_failed": False,
        "channel": "clear",
    }
    assert body["fleet_telemetry"]["heartbeat_supported"] is False
    assert body["fleet_telemetry"]["worker_acknowledgements_supported"] is False
    assert kill_path not in json.dumps(body)

    # 2. Operator-supplied kill reason is preserved intact
    c.post(
        "/api/v1/protect/control/kill",
        json={"reason": "incident 42: stop fleet", "actor": "alice"},
        headers={"X-API-Key": "operator-key"},
    )
    tripped = c.get("/api/v1/protect/control", headers={"X-API-Key": "key-acme"}).json()
    assert tripped["killed"] is True
    assert tripped["sentinel_active"] is True
    assert tripped["sentinel"]["channel"] == "kill_file"
    assert tripped["local_kill_reason"] == "incident 42: stop fleet"
    assert kill_path not in json.dumps(tripped)

    # 3. Empty kill file: fallback reason redacted (no filesystem path leaked)
    state.kill_switch.kill_file.write_text("", encoding="utf-8")
    empty_file = c.get("/api/v1/protect/control", headers={"X-API-Key": "key-acme"}).json()
    assert empty_file["sentinel_active"] is True
    assert empty_file["sentinel"]["file_present"] is True
    assert empty_file["local_kill_reason"] == "kill file present"
    assert "local_kill_file" not in empty_file
    assert kill_path not in json.dumps(empty_file)

    # 4. Unreadable kill file: fail-closed reason redacted (no filesystem path leaked)
    def boom(self):
        raise PermissionError("denied")

    monkeypatch.setattr(type(state.kill_switch.kill_file), "exists", boom)
    unreadable = c.get("/api/v1/protect/control", headers={"X-API-Key": "key-globex"}).json()
    assert unreadable["sentinel_active"] is True
    assert unreadable["sentinel"]["check_failed"] is True
    assert unreadable["sentinel"]["channel"] == "fail_closed"
    assert unreadable["local_kill_reason"] == "kill file location not checkable"
    assert "local_kill_file" not in unreadable
    assert kill_path not in json.dumps(unreadable)


def test_api_sentinel_telemetry_preserves_tenant_isolation(api):
    c, _ = api
    c.post(
        "/api/v1/protect/control/agents/coder/suspend",
        json={"reason": "acme isolation check"},
        headers={"X-API-Key": "key-acme"},
    )
    acme = c.get("/api/v1/protect/control", headers={"X-API-Key": "key-acme"}).json()
    globex = c.get("/api/v1/protect/control", headers={"X-API-Key": "key-globex"}).json()
    assert set(acme["suspended_agents"]) == {"coder"}
    assert globex["suspended_agents"] == {}
    assert acme["sentinel_active"] is False and globex["sentinel_active"] is False
    assert acme["fleet_telemetry"]["heartbeat_supported"] is False
    assert globex["fleet_telemetry"]["worker_acknowledgements_supported"] is False


# ── Phase 4B: backend control event publishing & WebSocket delivery ────────────────


def test_ws_global_kill_and_reset_delivered_to_multiple_tenants(api):
    from panoptis.api import server

    c, state = api
    kill_path = str(state.kill_switch.kill_file)
    before_sessions = len(server._collector.list_sessions(limit=100))

    with (
        c.websocket_connect("/ws/events?api_key=key-acme") as ws_acme,
        c.websocket_connect("/ws/events?api_key=key-globex") as ws_globex,
    ):
        r = c.post(
            "/api/v1/protect/control/kill",
            json={"reason": "incident 99", "actor": "alice"},
            headers={"X-API-Key": "operator-key"},
        )
        assert r.status_code == 200
        ev_acme = ws_acme.receive_json()
        ev_globex = ws_globex.receive_json()
        for ev in (ev_acme, ev_globex):
            assert ev["event_type"] == "control.tripped"
            assert ev["scope"] == "global"
            assert ev["action"] == "trip"
            assert ev["tenant_id"] is None
            assert ev["actor"] == "operator:alice"
            assert ev["reason"] == "incident 99"
            assert ev["killed"] is True
            assert ev["sentinel_active"] is True
            assert ev["sentinel_channel"] == "kill_file"
            assert ev["obs_id"]
            assert ev["at"]
            assert kill_path not in json.dumps(ev)

        r2 = c.post(
            "/api/v1/protect/control/reset",
            json={"reason": "all clear", "actor": "alice"},
            headers={"X-API-Key": "operator-key"},
        )
        assert r2.status_code == 200
        rst_acme = ws_acme.receive_json()
        rst_globex = ws_globex.receive_json()
        for ev in (rst_acme, rst_globex):
            assert ev["event_type"] == "control.reset"
            assert ev["scope"] == "global"
            assert ev["action"] == "reset"
            assert ev["killed"] is False
            assert ev["sentinel_active"] is False
            assert ev["sentinel_channel"] == "clear"

    # Control events must not pollute the AgentEvent collector with synthetic sessions
    assert len(server._collector.list_sessions(limit=100)) == before_sessions
    # Disconnected clients are cleaned up from the control registry
    with server._control_ws_lock:
        assert server._control_ws_clients == []


def test_ws_scoped_agent_and_session_suspensions_are_tenant_isolated(api):
    c, _ = api
    with (
        c.websocket_connect("/ws/events?api_key=key-acme") as ws_acme,
        c.websocket_connect("/ws/events?api_key=key-globex") as ws_globex,
    ):
        # 1. Agent suspension for acme
        r1 = c.post(
            "/api/v1/protect/control/agents/coder/suspend",
            json={"reason": "acme agent check", "actor": "bob"},
            headers={"X-API-Key": "key-acme"},
        )
        assert r1.status_code == 200
        ev1 = ws_acme.receive_json()
        assert ev1["event_type"] == "control.suspended"
        assert ev1["scope"] == "agent"
        assert ev1["target"] == "coder"
        assert ev1["tenant_id"] == "acme"
        assert ev1["actor"] == "acme:bob"

        # 2. Session suspension for acme
        r2 = c.post(
            "/api/v1/protect/control/sessions/sess-7/suspend",
            json={"reason": "acme session loop", "actor": "bob"},
            headers={"X-API-Key": "key-acme"},
        )
        assert r2.status_code == 200
        ev2 = ws_acme.receive_json()
        assert ev2["event_type"] == "control.suspended"
        assert ev2["scope"] == "session"
        assert ev2["target"] == "sess-7"
        assert ev2["tenant_id"] == "acme"

        # 3. Scoped resume for acme
        r3 = c.post(
            "/api/v1/protect/control/agents/coder/resume",
            json={"reason": "cleared", "actor": "bob"},
            headers={"X-API-Key": "key-acme"},
        )
        assert r3.status_code == 200
        ev3 = ws_acme.receive_json()
        assert ev3["event_type"] == "control.resumed"
        assert ev3["scope"] == "agent"
        assert ev3["target"] == "coder"
        assert ev3["tenant_id"] == "acme"

        # 4. Trigger a global event: globex's VERY FIRST received frame must be the global event
        # (proving none of acme's 3 scoped events leaked to globex)
        c.post(
            "/api/v1/protect/control/kill",
            json={"reason": "sentinel marker"},
            headers={"X-API-Key": "operator-key"},
        )
        globex_first = ws_globex.receive_json()
        assert globex_first["event_type"] == "control.tripped"
        assert globex_first["scope"] == "global"


def test_ws_cloud_operator_receives_global_but_never_tenant_private_events(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from panoptis.api import protect_control, server

    lg = ProtectLedger(store_url(tmp_path))
    state = ControlState(lg, refresh_s=0.0)
    state.kill_switch.kill_file = tmp_path / "cloud.kill"
    protect_control.set_control(state)
    monkeypatch.setattr(server, "_CLOUD_MODE", True)
    monkeypatch.setenv("AGENTWATCH_ADMIN_KEY", "admin-secret")

    class _FakeKey:
        def __init__(self, tenant_id: str) -> None:
            self.tenant_id = tenant_id

    class _FakeTenantStore:
        def validate_api_key(self, raw: str) -> _FakeKey | None:
            return _FakeKey("acme") if raw == "cloud-acme-key" else None

    monkeypatch.setattr(server, "get_tenant_store", lambda: _FakeTenantStore())

    try:
        with TestClient(server.app) as c:
            # Operator connection with X-Tenant-ID is rejected (no fabricated tenant)
            with pytest.raises(Exception):
                with c.websocket_connect(
                    "/ws/events?api_key=admin-secret", headers={"X-Tenant-ID": "acme"}
                ):
                    pass

            with (
                c.websocket_connect("/ws/events?api_key=admin-secret") as ws_op,
                c.websocket_connect("/ws/events?api_key=cloud-acme-key") as ws_acme,
            ):
                # Tenant-private suspension: acme gets it, operator does NOT
                r = c.post(
                    "/api/v1/protect/control/agents/coder/suspend",
                    json={"reason": "private acme stop"},
                    headers={"X-API-Key": "cloud-acme-key"},
                )
                assert r.status_code == 200
                ev_acme = ws_acme.receive_json()
                assert ev_acme["event_type"] == "control.suspended"
                assert ev_acme["tenant_id"] == "acme"

                # Global kill: operator's FIRST frame must be control.tripped
                r_kill = c.post(
                    "/api/v1/protect/control/kill",
                    json={"reason": "cloud global stop"},
                    headers={"X-API-Key": "admin-secret"},
                )
                assert r_kill.status_code == 200
                op_first = ws_op.receive_json()
                assert op_first["event_type"] == "control.tripped"
                assert op_first["scope"] == "global"
                assert op_first["tenant_id"] is None
    finally:
        protect_control.set_control(None)
        lg.store.close()


def test_broadcast_control_event_rejects_malformed_envelopes():
    from panoptis.api import server

    assert server.broadcast_control_event("not-a-dict") is False  # type: ignore[arg-type]
    assert server.broadcast_control_event({"event_type": "", "scope": "global"}) is False
    assert (
        server.broadcast_control_event(
            {"event_type": "control.tripped", "scope": "global", "tenant_id": "acme"}
        )
        is False
    )
    assert (
        server.broadcast_control_event({"event_type": "control.suspended", "scope": "agent"})
        is False
    )
    assert (
        server.broadcast_control_event(
            {"event_type": "control.suspended", "scope": "session", "tenant_id": "  "}
        )
        is False
    )
    assert (
        server.broadcast_control_event({"event_type": "control.unknown", "scope": "unknown"})
        is False
    )


def test_failed_control_mutations_do_not_publish_events(api, monkeypatch):
    from panoptis.api import server

    c, _ = api
    published: list[dict[str, Any]] = []
    orig = server.broadcast_control_event

    def spy(ev: dict[str, Any]) -> bool:
        published.append(ev)
        return orig(ev)

    # Also test callback on router directly via HTTP failures
    monkeypatch.setattr(server, "broadcast_control_event", spy)
    # 403: tenant cannot trip global kill switch
    assert (
        c.post(
            "/api/v1/protect/control/kill",
            json={"reason": "nope"},
            headers={"X-API-Key": "key-acme"},
        ).status_code
        == 403
    )
    # 422: empty reason rejected
    assert (
        c.post(
            "/api/v1/protect/control/agents/coder/suspend",
            json={"reason": ""},
            headers={"X-API-Key": "key-acme"},
        ).status_code
        == 422
    )
    assert published == []


async def test_control_send_failure_does_not_break_other_clients():
    from panoptis.api import server

    delivered: list[dict[str, Any]] = []

    class _BrokenWS:
        async def send_json(self, payload: dict[str, Any]) -> None:
            raise RuntimeError("broken pipe")

    class _HealthyWS:
        async def send_json(self, payload: dict[str, Any]) -> None:
            delivered.append(payload)

    broken = server._ControlWSClient(
        websocket=_BrokenWS(),  # type: ignore[arg-type]
        tenant_id="acme",
        scoped=True,
        is_operator=False,
    )
    healthy = server._ControlWSClient(
        websocket=_HealthyWS(),  # type: ignore[arg-type]
        tenant_id="acme",
        scoped=True,
        is_operator=False,
    )
    with server._control_ws_lock:
        server._control_ws_clients.extend([broken, healthy])
    try:
        await server._send_control_event(
            {"event_type": "control.tripped", "scope": "global", "tenant_id": None}
        )
        assert len(delivered) == 1
        assert delivered[0]["event_type"] == "control.tripped"
        with server._control_ws_lock:
            assert broken not in server._control_ws_clients
            assert healthy in server._control_ws_clients
    finally:
        with server._control_ws_lock:
            for item in (broken, healthy):
                if item in server._control_ws_clients:
                    server._control_ws_clients.remove(item)


def test_broadcast_control_event_returns_false_when_loop_unavailable_or_closed(monkeypatch):
    from panoptis.api import server

    ev = {"event_type": "control.tripped", "scope": "global", "tenant_id": None}

    monkeypatch.setattr(server, "_main_loop", None)
    assert server.broadcast_control_event(ev) is False

    closed_loop = asyncio.new_event_loop()
    closed_loop.close()
    monkeypatch.setattr(server, "_main_loop", closed_loop)
    assert server.broadcast_control_event(ev) is False

    # Simulate race: loop reports open on check, then raises RuntimeError on scheduling
    class _RacyLoop:
        def is_closed(self) -> bool:
            return False

        def call_soon_threadsafe(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("Event loop is closed")

    monkeypatch.setattr(server, "_main_loop", _RacyLoop())
    assert server.broadcast_control_event(ev) is False


async def test_broadcast_control_event_does_not_schedule_on_arbitrary_running_loop(monkeypatch):
    from panoptis.api import server

    called = False

    async def fake_send(_payload: dict[str, Any]) -> None:
        nonlocal called
        called = True

    monkeypatch.setattr(server, "_main_loop", None)
    monkeypatch.setattr(server, "_send_control_event", fake_send)

    ev = {"event_type": "control.tripped", "scope": "global", "tenant_id": None}
    assert server.broadcast_control_event(ev) is False
    await asyncio.sleep(0)
    assert called is False


async def test_control_sends_are_serialized_per_client():
    from panoptis.api import server

    active_sends = 0
    max_concurrent = 0
    order: list[str] = []

    class _SlowWS:
        async def send_json(self, payload: dict[str, Any]) -> None:
            nonlocal active_sends, max_concurrent
            active_sends += 1
            max_concurrent = max(max_concurrent, active_sends)
            order.append(f"start:{payload['event_type']}")
            await asyncio.sleep(0.02)
            order.append(f"end:{payload['event_type']}")
            active_sends -= 1

    client = server._ControlWSClient(
        websocket=_SlowWS(),  # type: ignore[arg-type]
        tenant_id="acme",
        scoped=True,
        is_operator=False,
    )
    with server._control_ws_lock:
        server._control_ws_clients.append(client)
    try:
        await asyncio.gather(
            server._send_control_event(
                {"event_type": "control.tripped", "scope": "global", "tenant_id": None}
            ),
            server._send_control_event(
                {"event_type": "control.reset", "scope": "global", "tenant_id": None}
            ),
        )
        assert max_concurrent == 1
        assert order[0].startswith("start:") and order[1].startswith("end:")
        assert order[2].startswith("start:") and order[3].startswith("end:")
    finally:
        with server._control_ws_lock:
            if client in server._control_ws_clients:
                server._control_ws_clients.remove(client)


def test_ledger_persistence_failure_does_not_publish_control_event(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from panoptis.api import protect_control, server

    lg = ProtectLedger(store_url(tmp_path))
    state = ControlState(lg, refresh_s=0.0)
    state.kill_switch.kill_file = tmp_path / "fail.kill"
    protect_control.set_control(state)
    monkeypatch.setenv("AGENTWATCH_TENANT_KEYS", "acme=key-acme")
    monkeypatch.setattr(server, "_CLOUD_MODE", False)
    monkeypatch.setattr(server, "_API_KEY", "operator-key")

    try:
        with TestClient(server.app, raise_server_exceptions=False) as c:
            with c.websocket_connect("/ws/events?api_key=key-acme") as ws_acme:
                orig_record = lg.record

                def fail_record(*args: Any, **kwargs: Any) -> Any:
                    raise RuntimeError("ledger write failed")

                monkeypatch.setattr(lg, "record", fail_record)
                r_fail = c.post(
                    "/api/v1/protect/control/agents/coder/suspend",
                    json={"reason": "should fail"},
                    headers={"X-API-Key": "key-acme"},
                )
                assert r_fail.status_code == 500

                # Restore ledger and perform a valid global kill: the VERY FIRST frame
                # received by ws_acme must be control.tripped (proving the failed suspend
                # never published any event).
                monkeypatch.setattr(lg, "record", orig_record)
                r_ok = c.post(
                    "/api/v1/protect/control/kill",
                    json={"reason": "after recovery"},
                    headers={"X-API-Key": "operator-key"},
                )
                assert r_ok.status_code == 200
                first_ev = ws_acme.receive_json()
                assert first_ev["event_type"] == "control.tripped"
                assert first_ev["reason"] == "after recovery"
    finally:
        protect_control.set_control(None)
        lg.store.close()


def test_ws_existing_agent_event_forwarding_remains_functional(api):
    from panoptis.core.event_bus import get_event_bus
    from panoptis.core.schema import AgentEvent, EventType

    c, _ = api
    with c.websocket_connect("/ws/events?api_key=key-acme") as ws_acme:
        ev = AgentEvent(
            session_id="ws-s1",
            agent_id="coder",
            event_type=EventType.SESSION_START,
            metadata={"tenant_id": "acme"},
        )
        from panoptis.api import server

        fut = asyncio.run_coroutine_threadsafe(get_event_bus().publish(ev), server._main_loop)
        fut.result(timeout=5)
        got = ws_acme.receive_json()
        assert got["event_type"] == EventType.SESSION_START.value
        assert got["session_id"] == "ws-s1"


def test_protect_status_includes_additive_control_fields_without_path_leak(api, monkeypatch):
    from panoptis.api import protect_api

    c, state = api
    protect_api.set_ledger(state.ledger)
    kill_path = str(state.kill_switch.kill_file)
    try:
        r0 = c.get("/api/v1/protect/status", headers={"X-API-Key": "key-acme"})
        assert r0.status_code == 200
        s0 = r0.json()
        assert s0["killed"] is False
        assert s0["kill_actor"] is None
        assert s0["killed_at"] is None
        assert s0["local_killed"] is False
        assert s0["sentinel_active"] is False
        assert "local_kill_file" not in s0
        assert kill_path not in json.dumps(s0)

        c.post(
            "/api/v1/protect/control/kill",
            json={"reason": "status check", "actor": "alice"},
            headers={"X-API-Key": "operator-key"},
        )
        s1 = c.get("/api/v1/protect/status", headers={"X-API-Key": "key-acme"}).json()
        assert s1["killed"] is True
        assert s1["kill_reason"] == "status check"
        assert s1["kill_actor"] == "operator:alice"
        assert s1["killed_at"] is not None
        assert s1["local_killed"] is True
        assert s1["sentinel_active"] is True
        assert "local_kill_file" not in s1
        assert kill_path not in json.dumps(s1)
    finally:
        protect_api.set_ledger(None)


# ── Phase 4D: out-of-band sentinel & ledger watcher ────────────────────────────────


def _run_watcher_tick_on_loop(server_mod: Any, *, force: bool = False) -> None:
    fut = asyncio.run_coroutine_threadsafe(
        server_mod._control_watcher_tick(force=force), server_mod._main_loop
    )
    fut.result(timeout=5)


def _isolate_manual_watcher_ticks(server_mod: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent the live background watcher loop from calling reset_idle_state() or
    draining pages mid-setup in deterministic force=True unit tests (0 WS clients)."""
    monkeypatch.setattr(server_mod, "_CONTROL_WATCH_INTERVAL_S", 60.0)
    monkeypatch.setattr(server_mod._control_watcher, "reset_idle_state", lambda: None)


def test_phase4d_api_global_and_scoped_scheduling_failure_and_retry(api, monkeypatch):
    from panoptis.api import server

    c, _ = api
    orig_broadcast = server.broadcast_control_event
    allow_schedule = True

    def gated_broadcast(ev: dict[str, Any]) -> bool:
        if not allow_schedule:
            return False
        return orig_broadcast(ev)

    monkeypatch.setattr(server, "broadcast_control_event", gated_broadcast)

    with (
        c.websocket_connect("/ws/events?api_key=key-acme") as ws_acme,
        c.websocket_connect("/ws/events?api_key=key-globex") as ws_globex,
    ):
        # Establish baseline
        _run_watcher_tick_on_loop(server)

        # Force scheduling failure during API global trip, scoped suspend, scoped resume, global reset
        allow_schedule = False
        assert (
            c.post(
                "/api/v1/protect/control/kill",
                json={"reason": "retry global trip", "actor": "alice"},
                headers={"X-API-Key": "operator-key"},
            ).status_code
            == 200
        )
        assert (
            c.post(
                "/api/v1/protect/control/agents/coder/suspend",
                json={"reason": "retry acme suspend", "actor": "bob"},
                headers={"X-API-Key": "key-acme"},
            ).status_code
            == 200
        )
        assert (
            c.post(
                "/api/v1/protect/control/agents/coder/resume",
                json={"reason": "retry acme resume", "actor": "bob"},
                headers={"X-API-Key": "key-acme"},
            ).status_code
            == 200
        )
        assert (
            c.post(
                "/api/v1/protect/control/reset",
                json={"reason": "retry global reset", "actor": "alice"},
                headers={"X-API-Key": "operator-key"},
            ).status_code
            == 200
        )
        assert server._control_watcher.health_status()["pending_broadcasts"] == 4

        # Tick while still failing -> stays queued
        _run_watcher_tick_on_loop(server)
        assert server._control_watcher.health_status()["pending_broadcasts"] == 4

        # Recover scheduling -> FIFO flush delivers all 4 in exact order, zero duplicates on ledger drain
        allow_schedule = True
        _run_watcher_tick_on_loop(server)
        assert server._control_watcher.health_status()["pending_broadcasts"] == 0

        acme_events = [ws_acme.receive_json() for _ in range(4)]
        assert [e["event_type"] for e in acme_events] == [
            "control.tripped",
            "control.suspended",
            "control.resumed",
            "control.reset",
        ]
        # globex only receives the 2 global events (never acme's scoped events)
        globex_events = [ws_globex.receive_json() for _ in range(2)]
        assert [e["event_type"] for e in globex_events] == ["control.tripped", "control.reset"]


def test_phase4d_watcher_scheduling_failure_shared_fifo_and_overflow(api, monkeypatch):
    from panoptis.api import server

    c, state = api
    scheduled: list[dict[str, Any]] = []
    allow_schedule = False

    def spy_broadcast(ev: dict[str, Any]) -> bool:
        if not allow_schedule:
            return False
        scheduled.append(dict(ev))
        return True

    monkeypatch.setattr(server, "broadcast_control_event", spy_broadcast)
    _isolate_manual_watcher_ticks(server, monkeypatch)
    server._control_watcher.reset_state()

    # Baseline with force=True
    _run_watcher_tick_on_loop(server, force=True)

    # 1. External watcher-originated event fails scheduling -> queued
    state.suspend_agent("ext-1", "watcher first", actor="cli:ops", tenant_id="acme")
    _run_watcher_tick_on_loop(server, force=True)
    assert len(server._control_watcher.pending_broadcasts) == 1

    # 2. API event arrives while watcher event is still pending -> MUST queue behind it (FIFO)
    c.post(
        "/api/v1/protect/control/agents/api-2/suspend",
        json={"reason": "api second", "actor": "bob"},
        headers={"X-API-Key": "key-acme"},
    )
    assert [e["target"] for e in server._control_watcher.pending_broadcasts] == ["ext-1", "api-2"]

    # 3. Recover -> flushes in exact FIFO order: ext-1 then api-2
    allow_schedule = True
    _run_watcher_tick_on_loop(server, force=True)
    assert [e["target"] for e in scheduled] == ["ext-1", "api-2"]
    assert len(server._control_watcher.pending_broadcasts) == 0

    # 4. Outbox overflow with cap=3 coalesces to global resync marker with no tenant leakage
    scheduled.clear()
    allow_schedule = False
    monkeypatch.setattr(server, "_CONTROL_MAX_PENDING_BROADCASTS", 3)
    for i in range(5):
        state.suspend_agent(f"a-{i}", f"r-{i}", actor="cli:ops", tenant_id="acme")
    _run_watcher_tick_on_loop(server, force=True)
    assert len(server._control_watcher.pending_broadcasts) == 3
    last_ev = server._control_watcher.pending_broadcasts[-1]
    assert last_ev["event_type"] == "control.sentinel_changed"
    assert last_ev["scope"] == "global"
    assert last_ev["tenant_id"] is None
    assert last_ev["reason"] == "control event resync"


def test_phase4d_dedup_cursor_eviction_beyond_512_records(api, monkeypatch):
    from panoptis.api import server

    _, state = api
    scheduled: list[dict[str, Any]] = []
    monkeypatch.setattr(
        server, "broadcast_control_event", lambda ev: (scheduled.append(dict(ev)), True)[1]
    )
    # Keep watcher active and prevent background loop from draining mid-setup
    monkeypatch.setattr(server, "_has_control_ws_clients", lambda: True)
    monkeypatch.setattr(server, "_CONTROL_WATCH_INTERVAL_S", 60.0)
    server._control_watcher.reset_state()
    _run_watcher_tick_on_loop(server, force=True)

    # Hold _control_sync_lock is not needed because background loop is sleeping;
    # simulate 550 API-originated records emitted BEFORE the watcher ticks
    with server._control_sync_lock:
        for i in range(550):
            res = state.suspend_agent(f"agent-{i}", "bulk", actor="acme:api", tenant_id="acme")
            server._control_watcher.publish_api_event(
                {
                    "event_type": "control.suspended",
                    "scope": "agent",
                    "action": "suspend",
                    "target": f"agent-{i}",
                    "tenant_id": "acme",
                    "actor": "acme:api",
                    "reason": "bulk",
                    "obs_id": res["obs_id"],
                    "at": "2026-12-20T00:00:00+00:00",
                }
            )

        assert len(scheduled) == 550
        assert len(server._control_watcher.emitted_obs_ids) == 550

    # Watcher drains all 6 pages -> zero duplicates AND all 550 dedup IDs evicted!
    scheduled.clear()
    _run_watcher_tick_on_loop(server, force=True)
    assert scheduled == []
    assert server._control_watcher.emitted_obs_ids == set()


def test_phase4d_direct_sentinel_file_lifecycle_and_fail_closed_recovery(api, monkeypatch):
    from panoptis.api import server

    c, state = api
    kill_path = str(state.kill_switch.kill_file)

    with c.websocket_connect("/ws/events?api_key=key-acme") as ws_acme:
        _run_watcher_tick_on_loop(server)

        # 1. Direct file creation
        state.kill_switch.kill_file.write_text("manual host stop", encoding="utf-8")
        _run_watcher_tick_on_loop(server)
        ev1 = ws_acme.receive_json()
        assert ev1["event_type"] == "control.sentinel_changed"
        assert ev1["sentinel_active"] is True
        assert ev1["sentinel_channel"] == "kill_file"
        assert ev1["reason"] == "manual host stop"
        assert kill_path not in json.dumps(ev1)

        # 2. Direct file modification (empty content -> safe redacted reason)
        state.kill_switch.kill_file.write_text("", encoding="utf-8")
        _run_watcher_tick_on_loop(server)
        ev2 = ws_acme.receive_json()
        assert ev2["event_type"] == "control.sentinel_changed"
        assert ev2["reason"] == "kill file present"
        assert kill_path not in json.dumps(ev2)

        # 3. Direct file deletion -> clear
        state.kill_switch.kill_file.unlink()
        _run_watcher_tick_on_loop(server)
        ev3 = ws_acme.receive_json()
        assert ev3["event_type"] == "control.sentinel_changed"
        assert ev3["sentinel_active"] is False
        assert ev3["sentinel_channel"] == "clear"

        # 4. Permission failure -> fail_closed (no path leaked)
        orig_exists = type(state.kill_switch.kill_file).exists

        def boom(self):
            raise PermissionError("denied")

        monkeypatch.setattr(type(state.kill_switch.kill_file), "exists", boom)
        _run_watcher_tick_on_loop(server)
        ev4 = ws_acme.receive_json()
        assert ev4["event_type"] == "control.sentinel_changed"
        assert ev4["sentinel_active"] is True
        assert ev4["sentinel_channel"] == "fail_closed"
        assert ev4["reason"] == "kill file location not checkable"
        assert kill_path not in json.dumps(ev4)

        # 5. Recovery -> clear
        monkeypatch.setattr(type(state.kill_switch.kill_file), "exists", orig_exists)
        _run_watcher_tick_on_loop(server)
        ev5 = ws_acme.receive_json()
        assert ev5["event_type"] == "control.sentinel_changed"
        assert ev5["sentinel_active"] is False
        assert ev5["sentinel_channel"] == "clear"


def test_phase4d_same_tick_and_split_tick_sentinel_reconciliation(api, monkeypatch):
    from panoptis.api import server

    _, state = api
    scheduled: list[dict[str, Any]] = []
    monkeypatch.setattr(
        server, "broadcast_control_event", lambda ev: (scheduled.append(dict(ev)), True)[1]
    )
    _isolate_manual_watcher_ticks(server, monkeypatch)
    server._control_watcher.reset_state()
    _run_watcher_tick_on_loop(server, force=True)

    # 1. Same-tick external CLI trip (writes file + ledger) -> only control.tripped, no sentinel_changed
    state.trip("cli same tick", actor="cli:alice")
    _run_watcher_tick_on_loop(server, force=True)
    assert [e["event_type"] for e in scheduled] == ["control.tripped"]

    # Reset cleanly
    scheduled.clear()
    state.reset("cli reset", actor="cli:alice")
    _run_watcher_tick_on_loop(server, force=True)
    assert [e["event_type"] for e in scheduled] == ["control.reset"]

    # 2. Split-tick: ledger trip arrives BEFORE protect.kill appears on disk -> absorbed within TTL
    scheduled.clear()
    state._command("trip", "global", None, "remote trip", "cli:remote")
    _run_watcher_tick_on_loop(server, force=True)
    assert [e["event_type"] for e in scheduled] == ["control.tripped"]
    assert server._control_watcher.pending_sentinel is not None

    # Now protect.kill appears within TTL -> absorbed (no redundant sentinel_changed)
    scheduled.clear()
    state.kill_switch.kill_file.write_text("remote trip", encoding="utf-8")
    _run_watcher_tick_on_loop(server, force=True)
    assert scheduled == []
    assert server._control_watcher.pending_sentinel is None

    # 3. Reset cleanly, then verify fail_closed during pending TTL is NOT absorbed
    state.reset("clear for fail-closed test", actor="cli:alice")
    _run_watcher_tick_on_loop(server, force=True)
    scheduled.clear()

    state._command("trip", "global", None, "remote trip 2", "cli:remote")
    _run_watcher_tick_on_loop(server, force=True)
    assert [e["event_type"] for e in scheduled] == ["control.tripped"]
    assert server._control_watcher.pending_sentinel is not None

    scheduled.clear()
    orig_exists = type(state.kill_switch.kill_file).exists

    def boom(self):
        raise PermissionError("denied")

    monkeypatch.setattr(type(state.kill_switch.kill_file), "exists", boom)
    _run_watcher_tick_on_loop(server, force=True)
    assert [e["event_type"] for e in scheduled] == ["control.sentinel_changed"]
    assert scheduled[0]["sentinel_channel"] == "fail_closed"
    monkeypatch.setattr(type(state.kill_switch.kill_file), "exists", orig_exists)
    _run_watcher_tick_on_loop(server, force=True)

    # 4. Expired pending_sentinel does NOT absorb a subsequent direct protect.kill creation
    scheduled.clear()
    state._command("trip", "global", None, "remote trip 3", "cli:remote")
    _run_watcher_tick_on_loop(server, force=True)
    assert [e["event_type"] for e in scheduled] == ["control.tripped"]
    assert server._control_watcher.pending_sentinel is not None

    # Force pending_sentinel to expire
    server._control_watcher.pending_sentinel = server._PendingSentinel(
        expected_active=True,
        expected_channel="kill_file",
        expires_at=time.monotonic() - 1.0,
    )
    scheduled.clear()
    state.kill_switch.kill_file.write_text("direct after expiry", encoding="utf-8")
    _run_watcher_tick_on_loop(server, force=True)
    assert [e["event_type"] for e in scheduled] == ["control.sentinel_changed"]
    assert scheduled[0]["sentinel_channel"] == "kill_file"


def test_phase4d_pagination_and_partial_page_failure_recovery(api, monkeypatch):
    from panoptis.api import server

    _, state = api
    scheduled: list[dict[str, Any]] = []
    monkeypatch.setattr(
        server, "broadcast_control_event", lambda ev: (scheduled.append(dict(ev)), True)[1]
    )
    _isolate_manual_watcher_ticks(server, monkeypatch)
    server._control_watcher.reset_state()
    _run_watcher_tick_on_loop(server, force=True)

    # Insert 250 external records (3 pages: 100 + 100 + 50)
    for i in range(250):
        state.suspend_agent(f"p-{i}", "paginated", actor="cli:ops", tenant_id="acme")

    orig_query = state.ledger.query
    call_count = 0

    # Fail on page 2 (call #2) after page 1 succeeds
    def fail_on_second(*args: Any, **kwargs: Any) -> Any:
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise RuntimeError("transient db blip on page 2")
        return orig_query(*args, **kwargs)

    monkeypatch.setattr(state.ledger, "query", fail_on_second)
    _run_watcher_tick_on_loop(server, force=True)
    # Page 1's 100 events WERE broadcast; cursor stopped cleanly at end of page 1
    assert len(scheduled) == 100
    assert scheduled[0]["target"] == "p-0"
    assert scheduled[-1]["target"] == "p-99"

    # Now fail on page 3 (2nd call of this next tick) after page 2 succeeds
    call_count = 0
    monkeypatch.setattr(state.ledger, "query", fail_on_second)
    _run_watcher_tick_on_loop(server, force=True)
    assert len(scheduled) == 200
    assert scheduled[-1]["target"] == "p-199"

    # Restore query -> remaining 50 delivered, zero loss, zero duplicates
    monkeypatch.setattr(state.ledger, "query", orig_query)
    _run_watcher_tick_on_loop(server, force=True)
    assert len(scheduled) == 250
    assert [e["target"] for e in scheduled] == [f"p-{i}" for i in range(250)]


def test_phase4d_corrupt_obs_id_fail_stop_health_exposure_and_recovery(api, monkeypatch):
    from panoptis.api import server

    c, state = api
    scheduled: list[dict[str, Any]] = []
    monkeypatch.setattr(
        server, "broadcast_control_event", lambda ev: (scheduled.append(dict(ev)), True)[1]
    )
    _isolate_manual_watcher_ticks(server, monkeypatch)
    server._control_watcher.reset_state()
    _run_watcher_tick_on_loop(server, force=True)

    # Operator-only diagnostics auth check
    assert (
        c.get("/api/v1/protect/control/watcher", headers={"X-API-Key": "key-acme"}).status_code
        == 403
    )
    assert c.get("/api/v1/protect/control/watcher").status_code == 401
    ok_diag = c.get("/api/v1/protect/control/watcher", headers={"X-API-Key": "operator-key"}).json()
    assert ok_diag["healthy"] is True and ok_diag["degraded_reason"] is None

    # Inject a batch with [valid_1, corrupt(None), valid_2]
    orig_query = state.ledger.query
    valid_1 = {
        "obs_id": "99Z00000000000000000000001",
        "observed_at": "2026-12-20T00:00:01+00:00",
        "payload": {
            "action": "suspend",
            "scope": "agent",
            "target": "before-corrupt",
            "tenant_id": "acme",
            "actor": "cli:ops",
            "reason": "ok",
        },
    }
    corrupt_row = {
        "obs_id": None,
        "observed_at": "2026-12-20T00:00:02+00:00",
        "payload": {"action": "trip", "scope": "global", "reason": "bad"},
    }
    valid_2 = {
        "obs_id": "99Z00000000000000000000002",
        "observed_at": "2026-12-20T00:00:03+00:00",
        "payload": {
            "action": "suspend",
            "scope": "agent",
            "target": "after-corrupt",
            "tenant_id": "acme",
            "actor": "cli:ops",
            "reason": "ok2",
        },
    }

    corrupt_present = True

    def mocked_query(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        after = kwargs.get("after")
        rows = [valid_1, corrupt_row, valid_2] if corrupt_present else [valid_1, valid_2]
        out = []
        for r in rows:
            oid = r["obs_id"]
            if oid is None or after is None or oid > after:
                out.append(r)
        return out

    monkeypatch.setattr(state.ledger, "query", mocked_query)

    # Tick 1: valid_1 broadcast, corrupt row triggers fail-stop, cursor stops at valid_1
    _run_watcher_tick_on_loop(server, force=True)
    assert [e["target"] for e in scheduled] == ["before-corrupt"]
    assert server._control_watcher.last_obs_id == valid_1["obs_id"]
    assert server._control_watcher.healthy is False

    # Public /health reflects degraded status without leaking internal details
    h_pub = c.get("/health").json()
    assert h_pub["control_watcher"] == {"status": "degraded", "healthy": False}
    assert "degraded_reason" not in h_pub["control_watcher"]

    # Operator-only /watcher exposes degraded_reason
    h_op = c.get("/api/v1/protect/control/watcher", headers={"X-API-Key": "operator-key"}).json()
    assert h_op["healthy"] is False
    assert "corrupt" in (h_op["degraded_reason"] or "")

    # Tick 2 while corrupt row still exists: stays fail-stopped, valid_2 NOT skipped
    _run_watcher_tick_on_loop(server, force=True)
    assert [e["target"] for e in scheduled] == ["before-corrupt"]
    assert server._control_watcher.healthy is False

    # Repair/quarantine corrupt row -> recovers automatically and delivers valid_2!
    corrupt_present = False
    _run_watcher_tick_on_loop(server, force=True)
    assert [e["target"] for e in scheduled] == ["before-corrupt", "after-corrupt"]
    assert server._control_watcher.healthy is True
    assert c.get("/health").json()["control_watcher"] == {"status": "ok", "healthy": True}
    monkeypatch.setattr(state.ledger, "query", orig_query)


def test_phase4d_external_scoped_events_respect_tenant_isolation(api):
    from panoptis.api import server

    c, state = api
    with (
        c.websocket_connect("/ws/events?api_key=key-acme") as ws_acme,
        c.websocket_connect("/ws/events?api_key=key-globex") as ws_globex,
    ):
        _run_watcher_tick_on_loop(server)

        # External CLI writes acme suspension directly to shared ledger
        state.suspend_agent("coder", "cli acme stop", actor="cli:admin", tenant_id="acme")
        _run_watcher_tick_on_loop(server)

        ev_acme = ws_acme.receive_json()
        assert ev_acme["event_type"] == "control.suspended"
        assert ev_acme["tenant_id"] == "acme"
        assert ev_acme["target"] == "coder"

        # External global trip -> globex's VERY FIRST frame is control.tripped (no acme leak!)
        state.trip("cli global marker", actor="cli:admin")
        _run_watcher_tick_on_loop(server)
        globex_first = ws_globex.receive_json()
        assert globex_first["event_type"] == "control.tripped"
        assert globex_first["scope"] == "global"


def test_phase4d_idle_api_event_does_not_enqueue_and_idle_reset_preserves_degraded_health(
    api, monkeypatch
):
    from panoptis.api import server

    c, state = api
    # 1. With 0 WS clients and uninitialized watcher, API event does NOT accumulate in outbox
    server._control_watcher.reset_state()
    monkeypatch.setattr(server, "broadcast_control_event", lambda _ev: False)
    assert (
        c.post(
            "/api/v1/protect/control/kill",
            json={"reason": "idle api kill", "actor": "alice"},
            headers={"X-API-Key": "operator-key"},
        ).status_code
        == 200
    )
    assert len(server._control_watcher.pending_broadcasts) == 0

    # 2. Degraded health persists after the last WS client disconnects and idle reset runs
    with server._control_sync_lock:
        server._control_watcher.initialized = True
        server._control_watcher.control_identity = id(state)
        server._control_watcher.healthy = False
        server._control_watcher.degraded_reason = "corrupt control observation id"

    # Tick with 0 connected WS clients triggers reset_idle_state()
    _run_watcher_tick_on_loop(server, force=False)
    diag = c.get("/api/v1/protect/control/watcher", headers={"X-API-Key": "operator-key"}).json()
    assert diag["initialized"] is False
    assert diag["healthy"] is False
    assert diag["degraded_reason"] == "corrupt control observation id"
    assert c.get("/health").json()["control_watcher"] == {"status": "degraded", "healthy": False}


def test_ws_agent_event_and_control_event_sends_do_not_overlap_on_same_connection(api):
    """AgentEvent forwarding and control-event delivery share one per-connection send_lock."""
    import asyncio

    from panoptis.api import server
    from panoptis.core.event_bus import get_event_bus
    from panoptis.core.schema import AgentEvent, EventType

    c, _ = api
    with c.websocket_connect("/ws/events?api_key=key-acme") as ws_acme:
        with server._control_ws_lock:
            acme_clients = [cl for cl in server._control_ws_clients if cl.tenant_id == "acme"]
        assert len(acme_clients) == 1
        client = acme_clients[0]

        async def exercise() -> tuple[int, bool]:
            orig_send = client.websocket.send_json
            first_entered = asyncio.Event()
            release_first = asyncio.Event()
            in_flight = 0
            max_in_flight = 0
            send_count = 0

            async def wrapped_send(data: Any, *args: Any, **kwargs: Any) -> Any:
                nonlocal in_flight, max_in_flight, send_count
                send_count += 1
                call_num = send_count
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                try:
                    if call_num == 1:
                        first_entered.set()
                        await release_first.wait()
                    return await orig_send(data, *args, **kwargs)
                finally:
                    in_flight -= 1

            client.websocket.send_json = wrapped_send  # type: ignore[method-assign]
            try:
                agent_ev = AgentEvent(
                    session_id="ws-serial-s1",
                    agent_id="coder",
                    event_type=EventType.SESSION_START,
                    metadata={"tenant_id": "acme"},
                )
                control_ev = {
                    "event_type": "control.tripped",
                    "scope": "global",
                    "action": "trip",
                    "target": None,
                    "tenant_id": None,
                    "actor": "operator:test",
                    "reason": "serialization test",
                }
                t_agent = asyncio.create_task(get_event_bus().publish(agent_ev))
                await asyncio.wait_for(first_entered.wait(), timeout=2.0)

                t_control = asyncio.create_task(server._send_control_event(control_ev))
                # Yield to let t_control attempt to acquire send_lock while t_agent holds it.
                await asyncio.sleep(0.05)
                blocked_while_first_active = (in_flight == 1) and (not t_control.done())

                release_first.set()
                await asyncio.wait_for(asyncio.gather(t_agent, t_control), timeout=2.0)
                return max_in_flight, blocked_while_first_active
            finally:
                client.websocket.send_json = orig_send  # type: ignore[method-assign]

        fut = asyncio.run_coroutine_threadsafe(exercise(), server._main_loop)
        max_in_flight, blocked_while_first_active = fut.result(timeout=5)
        assert max_in_flight == 1
        assert blocked_while_first_active is True

        frames = [ws_acme.receive_json(), ws_acme.receive_json()]
        event_types = {f.get("event_type") for f in frames}
        assert "control.tripped" in event_types
        assert any(f.get("session_id") == "ws-serial-s1" for f in frames)


def test_ws_independent_connections_send_concurrently(api):
    """A stalled send on one WebSocket connection must not block an unrelated connection."""
    import asyncio

    from panoptis.api import server

    c, _ = api
    with (
        c.websocket_connect("/ws/events?api_key=key-acme") as ws_acme,
        c.websocket_connect("/ws/events?api_key=key-globex") as ws_globex,
    ):
        with server._control_ws_lock:
            acme_client = next(cl for cl in server._control_ws_clients if cl.tenant_id == "acme")
            globex_client = next(
                cl for cl in server._control_ws_clients if cl.tenant_id == "globex"
            )

        async def exercise() -> bool:
            orig_acme_send = acme_client.websocket.send_json
            orig_globex_send = globex_client.websocket.send_json
            acme_entered = asyncio.Event()
            release_acme = asyncio.Event()
            globex_done = asyncio.Event()

            async def slow_acme_send(data: Any, *args: Any, **kwargs: Any) -> Any:
                acme_entered.set()
                await release_acme.wait()
                return await orig_acme_send(data, *args, **kwargs)

            async def tracked_globex_send(data: Any, *args: Any, **kwargs: Any) -> Any:
                res = await orig_globex_send(data, *args, **kwargs)
                globex_done.set()
                return res

            acme_client.websocket.send_json = slow_acme_send  # type: ignore[method-assign]
            globex_client.websocket.send_json = tracked_globex_send  # type: ignore[method-assign]
            try:
                control_ev = {
                    "event_type": "control.tripped",
                    "scope": "global",
                    "action": "trip",
                    "target": None,
                    "tenant_id": None,
                    "actor": "operator:test",
                    "reason": "independent clients test",
                }
                task = asyncio.create_task(server._send_control_event(control_ev))
                await asyncio.wait_for(acme_entered.wait(), timeout=2.0)
                # Globex must finish sending while acme is still blocked in send_json.
                await asyncio.wait_for(globex_done.wait(), timeout=2.0)
                globex_finished_while_acme_blocked = not release_acme.is_set()
                release_acme.set()
                await asyncio.wait_for(task, timeout=2.0)
                return globex_finished_while_acme_blocked
            finally:
                acme_client.websocket.send_json = orig_acme_send  # type: ignore[method-assign]
                globex_client.websocket.send_json = orig_globex_send  # type: ignore[method-assign]

        fut = asyncio.run_coroutine_threadsafe(exercise(), server._main_loop)
        assert fut.result(timeout=5) is True

        assert ws_acme.receive_json()["event_type"] == "control.tripped"
        assert ws_globex.receive_json()["event_type"] == "control.tripped"
