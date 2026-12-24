"""Emergency controls API (TO-025).

``GET  /api/v1/protect/control``                          kill-switch state and the caller tenant's suspensions
``GET  /api/v1/protect/control/history``                  the control audit trail (operator)
``POST /api/v1/protect/control/kill``     {"reason"}       stop every agent (operator)
``POST /api/v1/protect/control/reset``    {"reason"}       lift the emergency stop (operator)
``POST /api/v1/protect/control/agents/{agent_id}/suspend|resume``      {"reason"}
``POST /api/v1/protect/control/sessions/{session_id}/suspend|resume``  {"reason"}

The global switch is operator-only. Suspensions are scoped to the caller's authenticated
tenant: a tenant can stop its own agents and sessions, never another tenant's. Every
action is an append-only ``protect.control`` record naming its actor; agents sharing the
store (``AGENTWATCH_STORE``) pick it up before their next tool call, and agents on this
host see the kill switch immediately through the kill file.
"""

from __future__ import annotations

import contextlib
import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from panoptis.protect.control import ControlState

logger = logging.getLogger(__name__)

_state: ControlState | None = None
_lock = threading.Lock()


def get_control() -> ControlState:
    global _state
    with _lock:
        if _state is None:
            from panoptis.api.protect_api import get_ledger  # the API's one store

            _state = ControlState(get_ledger(), refresh_s=0.0)
        return _state


def set_control(state: ControlState | None) -> None:
    global _state
    with _lock:
        _state = state


class ControlRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=500)
    actor: str = Field(default="api", min_length=1, max_length=200)


_FLEET_TELEMETRY: dict[str, Any] = {
    "heartbeat_supported": False,
    "worker_acknowledgements_supported": False,
    "note": (
        "API-host local sentinel only; live worker heartbeats and enforcement "
        "acknowledgements are not implemented."
    ),
}


def _sanitize_local_kill_reason(reason: Any, kill_file: str | None) -> str | None:
    """Replace path-bearing fallback kill reasons without altering operator-supplied text."""
    if not isinstance(reason, str):
        return None
    if kill_file:
        if reason == f"kill file present: {kill_file}":
            return "kill file present"
        if reason == f"kill file not checkable: {kill_file}":
            return "kill file location not checkable"
        if reason == f"Kill file detected: {kill_file}":
            return "kill file present"
        if kill_file in reason:
            return reason.replace(kill_file, "<redacted>")
    return reason


def build_router(
    auth: Callable[..., Any],
    operator: Callable[..., Any],
    tenant: Callable[..., str],
    on_change: Callable[[dict[str, Any]], Any] | None = None,
    sync_lock: Any = None,
    watcher_health: Callable[[], dict[str, Any]] | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/api/v1/protect/control")

    def _guard() -> Any:
        return sync_lock if sync_lock is not None else contextlib.nullcontext()

    def _emit(
        event_type: str,
        result: dict[str, Any],
        control: ControlState,
        *,
        include_sentinel: bool = False,
    ) -> None:
        if on_change is None:
            return
        kill_file = str(control.kill_switch.kill_file)
        payload: dict[str, Any] = {
            "event_type": event_type,
            "scope": result.get("scope"),
            "action": result.get("action"),
            "target": result.get("target"),
            "tenant_id": result.get("tenant_id"),
            "actor": result.get("actor"),
            "reason": _sanitize_local_kill_reason(result.get("reason"), kill_file),
            "obs_id": result.get("obs_id"),
            "at": datetime.now(UTC).isoformat(),
        }
        if include_sentinel:
            sentinel = control.sentinel_status()
            payload["killed"] = result.get("action") == "trip"
            payload["sentinel_active"] = bool(sentinel["active"])
            payload["sentinel_channel"] = sentinel["channel"]
        try:
            on_change(payload)
        except Exception:
            logger.debug("Control change callback failed", exc_info=True)

    @router.get("", dependencies=[Depends(auth)])
    def status(tenant_id: str = Depends(tenant)) -> dict[str, Any]:
        st = get_control().status(tenant_id=tenant_id)
        kill_file = st.pop("local_kill_file", None)  # a server path: not a tenant's business
        st["local_kill_reason"] = _sanitize_local_kill_reason(
            st.get("local_kill_reason"), kill_file if isinstance(kill_file, str) else None
        )
        return {
            "tenant_id": tenant_id,
            **st,
            "fleet_telemetry": dict(_FLEET_TELEMETRY),
        }

    @router.get("/history", dependencies=[Depends(operator)])
    def history(limit: int = Query(default=100, ge=1, le=1000)) -> dict[str, Any]:
        rows = get_control().history(limit)
        return {"records": rows, "count": len(rows)}

    @router.get("/watcher", dependencies=[Depends(operator)])
    def watcher() -> dict[str, Any]:
        if watcher_health is not None:
            return watcher_health()
        return {
            "healthy": True,
            "degraded_reason": None,
            "pending_broadcasts": 0,
            "initialized": False,
        }

    @router.post("/kill", dependencies=[Depends(operator)])
    def kill(body: ControlRequest) -> dict[str, Any]:
        with _guard():
            c = get_control()
            result = c.trip(body.reason, actor=f"operator:{body.actor}")
            _emit("control.tripped", result, c, include_sentinel=True)
            return result

    @router.post("/reset", dependencies=[Depends(operator)])
    def reset(body: ControlRequest) -> dict[str, Any]:
        with _guard():
            c = get_control()
            result = c.reset(body.reason, actor=f"operator:{body.actor}")
            _emit("control.reset", result, c, include_sentinel=True)
            return result

    def scoped(kind: str, op: str) -> Callable[..., dict[str, Any]]:
        event_type = "control.suspended" if op == "suspend" else "control.resumed"

        def handler(
            target: str, body: ControlRequest, tenant_id: str = Depends(tenant)
        ) -> dict[str, Any]:
            with _guard():
                c = get_control()
                fn = getattr(c, f"{op}_{kind}")
                try:
                    result = fn(
                        target, body.reason, actor=f"{tenant_id}:{body.actor}", tenant_id=tenant_id
                    )
                except ValueError as exc:
                    raise HTTPException(status_code=422, detail=str(exc)) from exc
                _emit(event_type, result, c)
                return result

        return handler

    for kind, path in (("agent", "agents/{target}"), ("session", "sessions/{target}")):
        for op in ("suspend", "resume"):
            router.add_api_route(
                f"/{path}/{op}", scoped(kind, op), methods=["POST"], dependencies=[Depends(auth)]
            )

    return router
