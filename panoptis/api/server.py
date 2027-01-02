"""
PANOPTIS API Server
FastAPI-based REST API for the observability dashboard, CLI, and integrations.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import redis.asyncio as aioredis
from fastapi import (
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.exception_handlers import http_exception_handler
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from prometheus_client import generate_latest
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import text

from panoptis._version import __version__
from panoptis.alerting.engine import AlertingConfig, AlertingEngine
from panoptis.api import tenancy as _tenancy
from panoptis.api.auth import require_permission
from panoptis.api.entitlement import require_entitlement
from panoptis.api.limits import BodySizeLimitMiddleware, PayloadTooLarge, check_json_limits
from panoptis.api.middleware.rate_limiter import (
    RateLimiter,
    RateLimitMiddleware,
    client_ip,
)
from panoptis.api.tenant_auth import get_tenant_store
from panoptis.api.v3 import build_router as build_v3_router
from panoptis.api.v3 import get_engine as get_v3_engine
from panoptis.core.config import get_cloud_config
from panoptis.core.event_bus import get_event_bus
from panoptis.core.models import (
    EventConflictError,
    EventRecord,
    Repository,
    SessionOwnershipError,
    SessionRecord,
    TenantRepository,
    init_db,
)
from panoptis.core.safety import RiskScorer, SafetyEngine, SafetyPolicy
from panoptis.core.schema import (
    AgentEvent,
    AgentFramework,
    AgentSession,
    EventType,
    ExecutionStatus,
    RiskLevel,
    SafetyCheckData,
    TokenUsage,
    ToolCallData,
    ToolResultData,
)
from panoptis.cost.tracker import CostTracker
from panoptis.governance.compliance_reporter import ComplianceReporter
from panoptis.governance.engine import AuditEventType, GovernanceEngine
from panoptis.governance.gdpr import (
    CrossSessionErasureService,
    ErasureReceipt,
    ErasureRequest,
    ErasureScope,
    PartialErasureError,
)
from panoptis.models.tenant import TenantPlan
from panoptis.monitoring.metrics import (
    record_api_latency,
    record_failure,
)
from panoptis.reasoning.auditor import ReasoningAuditor
from panoptis.replay.counterfactual import CounterfactualEngine, CounterfactualScenario
from panoptis.replay.engine import ReplayEngine
from panoptis.rollback.engine import RollbackEngine
from panoptis.scoring.confidence import ConfidenceScorer
from panoptis.security.abuse_detection import EntitlementUsageTracker
from panoptis.tracing.collector import TraceCollector
from panoptis.validation.schema_validator import SchemaValidator

logger = logging.getLogger(__name__)

RATE_READ = int(os.getenv("API_RATE_LIMIT_READ", "1000"))
RATE_WRITE = int(os.getenv("API_RATE_LIMIT_WRITE", "200"))
RATE_WINDOW_SEC = int(os.getenv("API_RATE_LIMIT_WINDOW_SEC", "60"))
if RATE_WINDOW_SEC <= 0:
    raise ValueError("API_RATE_LIMIT_WINDOW_SEC must be positive")
RATE_BUCKET_TTL_SEC = int(os.getenv("API_RATE_LIMIT_BUCKET_TTL_SEC", str(RATE_WINDOW_SEC + 30)))


class _Limiter:
    def __init__(self) -> None:
        self._buckets: dict[str, dict[str, float | int]] = defaultdict(
            lambda: {"count": 0, "start": 0.0}
        )
        self._checks_since_prune = 0

    def reset(self) -> None:
        self._buckets.clear()
        self._checks_since_prune = 0

    def _prune_stale(self, now: float) -> None:
        cutoff = now - RATE_BUCKET_TTL_SEC
        for key in [k for k, b in self._buckets.items() if b["start"] < cutoff]:
            del self._buckets[key]

    def check(self, ip: str, limit: int, request: Request) -> None:
        now = time.time()
        self._checks_since_prune += 1
        if self._checks_since_prune >= 64 or len(self._buckets) > 4096:
            self._prune_stale(now)
            self._checks_since_prune = 0

        b = self._buckets[ip]
        if now - b["start"] > RATE_WINDOW_SEC:
            b["count"] = 0
            b["start"] = now
        b["count"] += 1
        remaining = max(0, limit - b["count"])
        request.state.rl_limit = limit
        request.state.rl_remaining = remaining
        if b["count"] > limit:
            raise HTTPException(
                status_code=429,
                detail="rate_limit_exceeded",
                headers={
                    "X-RateLimit-Limit": str(limit),
                    "X-RateLimit-Remaining": "0",
                    "Retry-After": str(RATE_WINDOW_SEC),
                },
            )


_limiter = _Limiter()


def reset_rate_limiter_for_tests() -> None:
    """Clear in-memory counters between tests (test-only helper): the route limiter and
    the per-user middleware limiter, whose 100/hour budget otherwise carried over."""
    _limiter.reset()
    globals().get("_verified_cloud_keys", {}).clear()
    mw = globals().get("_rate_limiter")
    if mw is not None and hasattr(mw.backend, "_buckets"):
        mw.backend._buckets.clear()


_verified_cloud_keys: dict[str, tuple[float, str]] = {}
_VERIFIED_KEY_SECONDS = 60.0


def _key_digest(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _remember_verified_key(key: str, tenant_id: str) -> None:
    """Route auth proved this key. Cloud keys cost a PBKDF2 hash and a database read to verify,
    too much to repeat on the event loop before the limiter decides, so the limiter only ever
    recognises what a route already verified. This chooses a bucket, it authorizes nothing."""
    if len(_verified_cloud_keys) >= 4096:
        _verified_cloud_keys.clear()
    _verified_cloud_keys[_key_digest(key)] = (
        time.monotonic() + _VERIFIED_KEY_SECONDS,
        f"tenant:{tenant_id}",
    )


def _rate_limit_identity(request: Request) -> str | None:
    """Who a request proves to be, for its rate-limit bucket. Authorization stays at the route."""
    key = request.headers.get("x-api-key")
    if not key:
        return None
    tenant = _tenancy.match_key(key, _tenant_keys())
    if tenant is not None:
        return f"tenant:{tenant}"
    if _is_operator_key(key) or (_API_KEY is not None and _key_matches(key)):
        return "operator"
    remembered = _verified_cloud_keys.get(_key_digest(key))
    return remembered[1] if remembered and remembered[0] > time.monotonic() else None


def _rate_limit_key(request: Request, suffix: str) -> str:
    return f"{client_ip(request)}:{suffix}"


_db_session_factory = None


def _session_to_pg(session: AgentSession) -> dict:
    return {
        "session_id": session.session_id,
        "agent_id": session.agent_id,
        "agent_name": session.agent_name,
        "framework": session.framework.value,
        "status": session.status.value,
        "goal": session.goal,
        "started_at": session.started_at,
        "ended_at": session.ended_at,
        "total_events": session.total_events,
        "total_tokens": session.total_tokens,
        "estimated_cost_usd": session.estimated_cost_usd,
        "final_confidence": session.final_confidence,
        "session_metadata": session.metadata or {},
    }


def _event_to_pg(event: AgentEvent) -> dict:
    d: dict = {
        "event_id": event.event_id,
        "session_id": event.session_id,
        "agent_id": event.agent_id,
        "framework": event.framework.value,
        "event_type": event.event_type.value,
        "status": event.status.value,
        "step_number": event.step_number,
        "timestamp": event.timestamp,
        "goal": event.goal,
        "duration_ms": event.duration_ms,
        "task_id": event.task_id,
        "trace_id": event.trace_id,
        "parent_event_id": event.parent_event_id,
        "prompt_preview": event.prompt_preview,
        "planner_output_preview": event.planner_output_preview,
        "event_metadata": event.metadata or {},
        "tags": list(event.tags) if event.tags else [],
    }
    if event.tool_call:
        d["tool_name"] = event.tool_call.tool_name
        d["tool_raw_command"] = event.tool_call.raw_command
        d["tool_arguments"] = dict(event.tool_call.arguments) if event.tool_call.arguments else {}
    if event.tool_result:
        d["tool_output"] = event.tool_result.output
        d["tool_error"] = event.tool_result.error
    if event.safety:
        d["risk_level"] = event.safety.risk_level.value
        d["risk_score"] = event.safety.risk_score
        d["safety_blocked"] = event.safety.blocked
        d["safety_reasons"] = list(event.safety.reasons) if event.safety.reasons else []
    if event.token_usage:
        d["prompt_tokens"] = event.token_usage.prompt_tokens
        d["completion_tokens"] = event.token_usage.completion_tokens
        d["total_tokens"] = event.token_usage.total_tokens
        d["estimated_cost_usd"] = event.token_usage.estimated_cost_usd
    if event.confidence:
        d["confidence_score"] = event.confidence.overall_score
        d["anomaly_flags"] = (
            list(event.confidence.anomaly_flags) if event.confidence.anomaly_flags else []
        )
    return d


# Durable persistence state (TO-007). "not_configured": no DATABASE_URL, in-memory by
# design. "connected": writes go to the database. "fallback": DATABASE_URL is set but
# could not be reached and AGENTWATCH_ALLOW_MEMORY_FALLBACK=1 allowed starting anyway
# (never in production); health then reports degraded.
_persistence: dict[str, Any] = {"state": "not_configured", "error": None, "events_not_stored": 0}

# Write failures of the current request; handlers append to it, the route checks it.
_write_failures: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar(
    "agentwatch_write_failures", default=None
)


_EVENT_REFUSED = "event-refused"


def _note_write_failure(what: str) -> None:
    failures = _write_failures.get()
    if failures is not None:
        failures.append(what)


def _require_persisted(failures: list[str]) -> None:
    """503 when the database is configured but this request's writes did not persist."""
    if _EVENT_REFUSED in failures:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="event id unavailable")
    if failures:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"not persisted: database write failed ({', '.join(sorted(set(failures)))})",
        )
    if _persistence["state"] == "fallback":
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="not persisted: the configured database is unavailable (memory fallback)",
        )


_WRITE_ATTEMPTS = 3
_CONTENTION_SQLSTATES = frozenset({"40001", "40P01"})  # serialization failure, deadlock


def _is_contention(exc: Exception) -> bool:
    """Whether the database is asking the caller to try again, rather than refusing."""
    cause = getattr(exc, "orig", None)
    return getattr(cause, "sqlstate", None) in _CONTENTION_SQLSTATES or "database is locked" in str(
        cause
    )


async def _write_retrying(write: Callable[[Any], Awaitable[None]]) -> None:
    """One write in its own transaction, tried again if it lost to contention. Retrying is
    safe because session and event writes are idempotent."""
    for attempt in range(1, _WRITE_ATTEMPTS + 1):
        try:
            async with _db_session_factory() as db:
                await write(db)
                await db.commit()
            return
        except Exception as exc:
            if attempt == _WRITE_ATTEMPTS or not _is_contention(exc):
                raise
            await asyncio.sleep(0.05 * attempt)


async def _pg_write_session(session: AgentSession, tenant_id: str | None = None) -> None:
    """Raises :class:`SessionOwnershipError` when the id belongs to another tenant."""
    if _db_session_factory is None:
        return

    async def write(db: Any) -> None:
        data = _session_to_pg(session)
        if tenant_id:
            data["tenant_id"] = tenant_id
        await TenantRepository(Repository(db), tenant_id=tenant_id).upsert_session(data)

    try:
        await _write_retrying(write)
    except SessionOwnershipError:
        raise
    except Exception:
        logger.error("PG session write failed", exc_info=True)
        _note_write_failure("session")


def _session_for(event: AgentEvent, tenant_id: str | None) -> dict[str, Any]:
    """The row for a session first seen through an event."""
    data = _session_to_pg(
        AgentSession(
            session_id=event.session_id,
            agent_id=event.agent_id,
            metadata={"tenant_id": tenant_id} if tenant_id else {},
        )
    )
    if tenant_id:
        data["tenant_id"] = tenant_id
    return data


async def _pg_claim_session(event: AgentEvent, tenant_id: str | None) -> None:
    """Take a new session id for this tenant, before the collector or anything else sees the
    event. The collector's guard only knows this process and is empty after a restart.

    Raises :class:`SessionOwnershipError` when the id belongs to another tenant.
    """
    if _db_session_factory is None:
        return

    async def write(db: Any) -> None:
        repo = TenantRepository(Repository(db), tenant_id=tenant_id)
        await repo.claim_session(_session_for(event, tenant_id))

    try:
        await _write_retrying(write)
    except SessionOwnershipError:
        raise
    except Exception:
        logger.error("PG session write failed", exc_info=True)
        _note_write_failure("session")


async def _event_id_taken(event: AgentEvent) -> bool:
    """Whether this event id is already stored for another session. Asked before anything sees
    the event, so a refused event reaches no subscriber. insert_event stays the atomic check."""
    if _db_session_factory is None:
        return False
    try:
        async with _db_session_factory() as db:
            stored = await db.get(EventRecord, event.event_id)
    except Exception:
        logger.error("PG event lookup failed: event %s", event.event_id, exc_info=True)
        return False  # the write that follows reports the database failure
    return stored is not None and stored.session_id != event.session_id


async def _pg_write_event(event: AgentEvent, tenant_id: str | None = None) -> None:
    if _db_session_factory is None:
        return

    async def write(db: Any) -> None:
        repo = TenantRepository(Repository(db), tenant_id=tenant_id)
        event_data = _event_to_pg(event)
        if tenant_id:
            event_data["tenant_id"] = tenant_id
        # the session row first: agent_events.session_id references it, and a session first
        # seen through an event has no row yet. The collector is another subscriber of the
        # same event, so its trace may not exist yet: then only create the row if it is new.
        trace = _collector.get_trace(event.session_id)
        if trace is None:
            await repo.claim_session(_session_for(event, tenant_id))
        else:
            session_data = _session_to_pg(trace.session)
            if tenant_id:
                session_data["tenant_id"] = tenant_id
            await repo.upsert_session(session_data)
        await repo.insert_event(event_data)

    try:
        await _write_retrying(write)
        return
    except (SessionOwnershipError, EventConflictError) as exc:
        # retrying cannot help, and the sender must not be told it was stored
        logger.error("event %s refused: %s", event.event_id, type(exc).__name__)
        _note_write_failure(_EVENT_REFUSED)
    except Exception:
        logger.error("PG event write failed: event %s", event.event_id, exc_info=True)
        _note_write_failure("event")
    if _write_failures.get() is None:
        # no request to answer, so nobody was told: this is the only record of the loss
        _persistence["events_not_stored"] += 1


_collector = TraceCollector()
_replay_engine = ReplayEngine()
_rollback_engine = RollbackEngine()
_safety_engine = SafetyEngine()
_confidence_scorer = ConfidenceScorer()
_cost_tracker = CostTracker()
_reasoning_auditor = ReasoningAuditor()
_audit_log_path = Path(os.getenv("AGENTWATCH_AUDIT_LOG_PATH", "data/audit-log.jsonl"))
_governance = GovernanceEngine(audit_log_path=_audit_log_path)
_compliance_reporter = ComplianceReporter(_governance, _collector)
_alerting = AlertingEngine(
    AlertingConfig(
        slack_webhook_url=os.getenv("SLACK_WEBHOOK_URL"),
        pagerduty_webhook_url=os.getenv("PAGERDUTY_WEBHOOK_URL"),
        webhook_signing_secret=os.getenv("AGENTWATCH_WEBHOOK_SIGNING_SECRET"),
    )
)
_ws_clients: list[WebSocket] = []


@dataclass
class _ControlWSClient:
    """Authenticated WebSocket subscriber for emergency control notifications."""

    websocket: WebSocket
    tenant_id: str | None  # None for cloud operator-only connections
    scoped: bool
    is_operator: bool
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


_control_ws_clients: list[_ControlWSClient] = []
_control_ws_lock = threading.Lock()
_control_ws_tasks: set[asyncio.Task[Any]] = set()
_main_loop: asyncio.AbstractEventLoop | None = None


def _log_control_future(fut: Any) -> None:
    if fut.cancelled():
        return
    exc = fut.exception()
    if exc is not None:
        logger.debug("Control WebSocket broadcast failed: %s", exc, exc_info=exc)


async def _send_control_event(payload: dict[str, Any]) -> None:
    scope = payload.get("scope")
    tenant_id = payload.get("tenant_id")
    with _control_ws_lock:
        clients = list(_control_ws_clients)
    targets = [
        client
        for client in clients
        if scope == "global" or (client.tenant_id is not None and client.tenant_id == tenant_id)
    ]
    if not targets:
        return

    async def _deliver(client: _ControlWSClient) -> None:
        async with client.send_lock:
            try:
                await client.websocket.send_json(payload)
            except Exception:
                logger.debug("Control WebSocket client send failed", exc_info=True)
                with _control_ws_lock:
                    if client in _control_ws_clients:
                        _control_ws_clients.remove(client)

    await asyncio.gather(*(_deliver(client) for client in targets), return_exceptions=True)


def _validate_control_event(event: Any) -> bool:
    if not isinstance(event, dict):
        return False
    event_type = event.get("event_type")
    scope = event.get("scope")
    tenant_id = event.get("tenant_id")
    if not isinstance(event_type, str) or not event_type.strip():
        return False
    if scope == "global":
        if tenant_id is not None:
            return False
    elif scope in ("agent", "session"):
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            return False
    else:
        return False
    return True


def broadcast_control_event(event: dict[str, Any]) -> bool:
    """Validate and schedule a control-event broadcast onto the main asyncio loop.

    Safe to call from synchronous API worker threads or async code. Never calls
    WebSocket send methods directly from a worker thread and never blocks the caller.
    Returns True only when the broadcast coroutine was successfully scheduled.
    """
    if not _validate_control_event(event):
        return False

    payload = dict(event)
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None

    if running is not None and running is _main_loop:
        coro = _send_control_event(payload)
        try:
            task = running.create_task(coro)
        except RuntimeError:
            coro.close()
            return False
        _control_ws_tasks.add(task)
        task.add_done_callback(_control_ws_tasks.discard)
        task.add_done_callback(_log_control_future)
        return True

    loop = _main_loop
    if loop is None or loop.is_closed():
        return False
    coro = _send_control_event(payload)
    try:
        future = asyncio.run_coroutine_threadsafe(coro, loop)
    except RuntimeError:
        coro.close()
        return False
    future.add_done_callback(_log_control_future)
    return True


def _parse_control_watch_interval() -> float:
    raw = os.getenv("AGENTWATCH_CONTROL_WATCH_INTERVAL_S")
    if raw is None:
        return 0.5
    try:
        val = float(raw)
    except ValueError:
        return 0.5
    return max(0.05, min(60.0, val))


_CONTROL_WATCH_INTERVAL_S = _parse_control_watch_interval()
_CONTROL_WATCH_DEGRADED_INTERVAL_S = 5.0
_CONTROL_WATCH_PAGE_SIZE = 100
_CONTROL_WATCH_MAX_PAGES_PER_TICK = 10
_CONTROL_MAX_PENDING_BROADCASTS = 500
_CONTROL_MAX_EMITTED_OBS_IDS = 10_000
_CONTROL_PENDING_SENTINEL_TTL_S = 2.0

_control_sync_lock = threading.RLock()


@dataclass(frozen=True)
class _SentinelFingerprint:
    active: bool
    file_present: bool
    latched: bool
    check_failed: bool
    channel: str
    reason: str | None


@dataclass(frozen=True)
class _PendingSentinel:
    expected_active: bool
    expected_channel: str
    expires_at: float


class _ControlWatcher:
    """Serialized out-of-band sentinel & ledger watcher with shared retryable outbox."""

    def __init__(self, lock: threading.RLock) -> None:
        self.lock = lock
        self.initialized = False
        self.control_identity: int | None = None
        self.last_obs_id: str | None = None
        self.last_sentinel_fp: _SentinelFingerprint | None = None
        self.pending_sentinel: _PendingSentinel | None = None
        self.emitted_obs_ids: set[str] = set()
        self.pending_broadcasts: deque[dict[str, Any]] = deque()
        self.healthy = True
        self.degraded_reason: str | None = None

    def reset_state(self) -> None:
        with self.lock:
            self.initialized = False
            self.control_identity = None
            self.last_obs_id = None
            self.last_sentinel_fp = None
            self.pending_sentinel = None
            self.emitted_obs_ids.clear()
            self.pending_broadcasts.clear()
            self.healthy = True
            self.degraded_reason = None

    def reset_idle_state(self) -> None:
        """Reset cursor/dedup/outbox when 0 clients remain while preserving degraded health."""
        with self.lock:
            self.initialized = False
            self.last_obs_id = None
            self.last_sentinel_fp = None
            self.pending_sentinel = None
            self.emitted_obs_ids.clear()
            self.pending_broadcasts.clear()

    @staticmethod
    def _observe_sentinel(control: Any) -> _SentinelFingerprint:
        from panoptis.api.protect_control import _sanitize_local_kill_reason

        sentinel, raw_reason = control._observe_local_kill()
        kill_file = str(control.kill_switch.kill_file)
        safe_reason = _sanitize_local_kill_reason(raw_reason, kill_file)
        return _SentinelFingerprint(
            active=bool(sentinel["active"]),
            file_present=bool(sentinel["file_present"]),
            latched=bool(sentinel["latched"]),
            check_failed=bool(sentinel["check_failed"]),
            channel=str(sentinel["channel"]),
            reason=safe_reason,
        )

    def _enqueue_pending_locked(self, event: dict[str, Any]) -> None:
        cap = max(1, _CONTROL_MAX_PENDING_BROADCASTS)
        if len(self.pending_broadcasts) < cap:
            self.pending_broadcasts.append(dict(event))
            return
        logger.warning("Control watcher pending broadcast outbox overflow; coalescing to resync")
        resync = {
            "event_type": "control.sentinel_changed",
            "scope": "global",
            "target": None,
            "tenant_id": None,
            "reason": "control event resync",
            "at": datetime.now(UTC).isoformat(),
        }
        if (
            self.pending_broadcasts
            and self.pending_broadcasts[-1].get("event_type") == "control.sentinel_changed"
            and self.pending_broadcasts[-1].get("reason") == "control event resync"
        ):
            self.pending_broadcasts[-1] = resync
            return
        while len(self.pending_broadcasts) >= cap:
            self.pending_broadcasts.popleft()
        self.pending_broadcasts.append(resync)

    def _flush_pending_locked(self) -> bool:
        while self.pending_broadcasts:
            ev = self.pending_broadcasts[0]
            if broadcast_control_event(ev):
                self.pending_broadcasts.popleft()
            else:
                return False
        return True

    def _publish_locked(self, event: dict[str, Any]) -> bool:
        if not _validate_control_event(event):
            return False
        if self.pending_broadcasts:
            self._enqueue_pending_locked(event)
            return True
        if not broadcast_control_event(event):
            self._enqueue_pending_locked(event)
        return True

    def publish_api_event(self, event: dict[str, Any]) -> bool:
        """Serialized publication path for API-originated control mutations."""
        from panoptis.api.protect_control import get_control

        with self.lock:
            if not self.initialized and not _has_control_ws_clients():
                return True
            self._flush_pending_locked()
            if not self._publish_locked(event):
                return False
            obs_id = event.get("obs_id")
            if self.initialized and isinstance(obs_id, str) and obs_id.strip():
                if len(self.emitted_obs_ids) >= _CONTROL_MAX_EMITTED_OBS_IDS:
                    logger.warning(
                        "Control watcher dedup set reached cap (%d); resetting baseline",
                        _CONTROL_MAX_EMITTED_OBS_IDS,
                    )
                    self.initialized = False
                    self.emitted_obs_ids.clear()
                else:
                    self.emitted_obs_ids.add(obs_id)
            if (
                self.initialized
                and event.get("scope") == "global"
                and event.get("action") in ("trip", "reset")
            ):
                control = get_control()
                if self.control_identity == id(control):
                    self.last_sentinel_fp = self._observe_sentinel(control)
                    self.pending_sentinel = None
            return True

    def _ensure_baseline_locked(self, control: Any) -> bool:
        """Initialize baseline cursor & sentinel without replaying history.

        Returns True when newly baselined (caller should skip draining on this tick).
        """
        from panoptis.protect.ledger import KIND_CONTROL

        if self.initialized and self.control_identity == id(control):
            return False
        same_control = self.control_identity == id(control)
        self.emitted_obs_ids.clear()
        self.pending_sentinel = None
        if not same_control:
            self.healthy = True
            self.degraded_reason = None
        latest_id: str | None = None
        if control.ledger is not None:
            rows = control.ledger.query((KIND_CONTROL,), limit=1, newest_first=True)
            if rows:
                cand = rows[0].get("obs_id")
                if isinstance(cand, str) and cand.strip():
                    latest_id = cand
        self.last_obs_id = latest_id
        self.last_sentinel_fp = self._observe_sentinel(control)
        self.control_identity = id(control)
        self.initialized = True
        return True

    @staticmethod
    def _record_to_event(rec: dict[str, Any], control: Any) -> dict[str, Any] | None:
        from panoptis.api.protect_control import _sanitize_local_kill_reason

        payload = rec.get("payload")
        if not isinstance(payload, dict):
            return None
        action = payload.get("action")
        scope = payload.get("scope")
        target = payload.get("target")
        tenant_id = payload.get("tenant_id")
        actor = payload.get("actor")
        kill_file = str(control.kill_switch.kill_file)
        reason = _sanitize_local_kill_reason(payload.get("reason"), kill_file)
        at = rec.get("observed_at") or datetime.now(UTC).isoformat()

        if scope == "global" and action in ("trip", "reset"):
            if tenant_id is not None:
                return None
            sentinel = control.sentinel_status()
            return {
                "event_type": "control.tripped" if action == "trip" else "control.reset",
                "scope": "global",
                "action": action,
                "target": None,
                "tenant_id": None,
                "actor": actor,
                "reason": reason,
                "obs_id": rec.get("obs_id"),
                "at": at,
                "killed": action == "trip",
                "sentinel_active": bool(sentinel["active"]),
                "sentinel_channel": sentinel["channel"],
            }
        if scope in ("agent", "session") and action in ("suspend", "resume"):
            if not isinstance(tenant_id, str) or not tenant_id.strip():
                return None
            if not isinstance(target, str) or not target.strip():
                return None
            return {
                "event_type": "control.suspended" if action == "suspend" else "control.resumed",
                "scope": scope,
                "action": action,
                "target": target,
                "tenant_id": tenant_id,
                "actor": actor,
                "reason": reason,
                "obs_id": rec.get("obs_id"),
                "at": at,
            }
        return None

    def flush_pending_locked(self) -> bool:
        with self.lock:
            return self._flush_pending_locked()

    def drain_one_page_locked(self) -> tuple[bool, str | None]:
        """Read, commit, and publish one ULID page under _control_sync_lock.

        Returns ``(had_more_pages, last_global_action_seen)``.
        """
        from panoptis.api.protect_control import get_control
        from panoptis.protect.ledger import KIND_CONTROL

        with self.lock:
            if not self._flush_pending_locked():
                return False, None
            control = get_control()
            if self._ensure_baseline_locked(control):
                return False, None
            if control.ledger is None:
                return False, None

            batch = control.ledger.query(
                (KIND_CONTROL,),
                after=self.last_obs_id,
                limit=_CONTROL_WATCH_PAGE_SIZE,
                newest_first=False,
            )
            if not batch:
                if not self.healthy:
                    self.healthy = True
                    self.degraded_reason = None
                    logger.info("Control watcher recovered from degraded ledger state")
                return False, None

            candidate_cursor = self.last_obs_id
            page_events: list[dict[str, Any]] = []
            page_global_action: str | None = None
            corrupt = False

            for rec in batch:
                obs_id = rec.get("obs_id")
                if (
                    not isinstance(obs_id, str)
                    or not obs_id.strip()
                    or (candidate_cursor is not None and obs_id <= candidate_cursor)
                ):
                    corrupt = True
                    break

                candidate_cursor = obs_id
                if obs_id in self.emitted_obs_ids:
                    p = rec.get("payload")
                    if (
                        isinstance(p, dict)
                        and p.get("scope") == "global"
                        and p.get("action") in ("trip", "reset")
                    ):
                        page_global_action = str(p["action"])
                    continue

                ev = self._record_to_event(rec, control)
                if ev is None:
                    logger.warning(
                        "Control watcher skipped malformed control payload at obs_id=%s", obs_id
                    )
                    continue
                page_events.append(ev)
                if ev["scope"] == "global" and ev["action"] in ("trip", "reset"):
                    page_global_action = str(ev["action"])

            # Commit cursor for valid prefix and evict passed API dedup IDs.
            self.last_obs_id = candidate_cursor
            if self.last_obs_id is not None and self.emitted_obs_ids:
                self.emitted_obs_ids = {
                    oid for oid in self.emitted_obs_ids if oid > self.last_obs_id
                }

            for ev in page_events:
                self._publish_locked(ev)

            if corrupt:
                if self.healthy:
                    logger.error(
                        "Control watcher fail-stopped: corrupt or non-monotonic control obs_id"
                    )
                self.healthy = False
                self.degraded_reason = (
                    "corrupt control observation id encountered; ledger watcher halted"
                )
                return False, page_global_action

            if not self.healthy:
                self.healthy = True
                self.degraded_reason = None
                logger.info("Control watcher recovered from degraded ledger state")

            if self.pending_broadcasts:
                return False, page_global_action
            return len(batch) >= _CONTROL_WATCH_PAGE_SIZE, page_global_action

    def reconcile_sentinel_locked(
        self, saw_global_ledger_change: bool, last_global_action: str | None
    ) -> None:
        from panoptis.api.protect_control import get_control

        with self.lock:
            control = get_control()
            if not self.initialized or self.control_identity != id(control):
                return
            current_fp = self._observe_sentinel(control)
            now = time.monotonic()
            if self.pending_sentinel is not None and now >= self.pending_sentinel.expires_at:
                self.pending_sentinel = None

            if saw_global_ledger_change:
                expected_active = last_global_action == "trip"
                if current_fp != self.last_sentinel_fp:
                    if not current_fp.check_failed and current_fp.active == expected_active:
                        self.last_sentinel_fp = current_fp
                        self.pending_sentinel = None
                        return
                else:
                    if last_global_action == "trip" and not current_fp.active:
                        self.pending_sentinel = _PendingSentinel(
                            expected_active=True,
                            expected_channel="kill_file",
                            expires_at=now + _CONTROL_PENDING_SENTINEL_TTL_S,
                        )
                    elif last_global_action == "reset" and current_fp.active:
                        self.pending_sentinel = _PendingSentinel(
                            expected_active=False,
                            expected_channel="clear",
                            expires_at=now + _CONTROL_PENDING_SENTINEL_TTL_S,
                        )
                    return

            if current_fp == self.last_sentinel_fp:
                return

            if (
                self.pending_sentinel is not None
                and not current_fp.check_failed
                and current_fp.active == self.pending_sentinel.expected_active
                and current_fp.channel == self.pending_sentinel.expected_channel
            ):
                self.last_sentinel_fp = current_fp
                self.pending_sentinel = None
                return

            self.last_sentinel_fp = current_fp
            self.pending_sentinel = None
            try:
                killed = bool(control.snapshot().killed)
            except Exception:
                killed = False
            self._publish_locked(
                {
                    "event_type": "control.sentinel_changed",
                    "scope": "global",
                    "target": None,
                    "tenant_id": None,
                    "reason": current_fp.reason,
                    "at": datetime.now(UTC).isoformat(),
                    "killed": killed,
                    "sentinel_active": current_fp.active,
                    "sentinel_channel": current_fp.channel,
                }
            )

    def health_status(self) -> dict[str, Any]:
        with self.lock:
            return {
                "healthy": self.healthy,
                "degraded_reason": self.degraded_reason,
                "pending_broadcasts": len(self.pending_broadcasts),
                "initialized": self.initialized,
            }

    def public_health(self) -> dict[str, Any]:
        with self.lock:
            return {
                "status": "ok" if self.healthy else "degraded",
                "healthy": self.healthy,
            }


_control_watcher = _ControlWatcher(_control_sync_lock)


def _has_control_ws_clients() -> bool:
    with _control_ws_lock:
        return bool(_control_ws_clients)


async def _control_watcher_tick(*, force: bool = False) -> None:
    """Run one sequential watcher iteration (used by background loop and tests)."""
    if not force and not _has_control_ws_clients():
        if _control_watcher.initialized:
            _control_watcher.reset_idle_state()
        return

    flushed = await asyncio.to_thread(_control_watcher.flush_pending_locked)
    if not flushed:
        return

    saw_global = False
    last_global_action: str | None = None
    for _ in range(_CONTROL_WATCH_MAX_PAGES_PER_TICK):
        try:
            had_more, page_global = await asyncio.to_thread(_control_watcher.drain_one_page_locked)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Control watcher ledger poll failed: %s", exc)
            break
        if page_global is not None:
            saw_global = True
            last_global_action = page_global
        if not had_more:
            break

    try:
        await asyncio.to_thread(
            _control_watcher.reconcile_sentinel_locked, saw_global, last_global_action
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Control watcher sentinel reconciliation failed: %s", exc)


async def _control_watcher_loop() -> None:
    try:
        while True:
            await _control_watcher_tick()
            delay = (
                _CONTROL_WATCH_INTERVAL_S
                if _control_watcher.health_status()["healthy"]
                else _CONTROL_WATCH_DEGRADED_INTERVAL_S
            )
            await asyncio.sleep(delay)
    except asyncio.CancelledError:
        return


_schema_validator = SchemaValidator()
_usage_tracker = EntitlementUsageTracker()


def _init_default_schemas() -> None:
    """Register built-in JSON schemas for each supported agent framework."""
    _tool_call_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "tool_name": {"type": "string"},
            "arguments": {"type": "object"},
        },
        "required": ["tool_name"],
    }
    _schema_validator.schemas["claude-code"] = _tool_call_schema
    _schema_validator.schemas["langchain"] = {
        "type": "object",
        "properties": {
            "tool_name": {"type": "string"},
            "arguments": {"type": "object"},
        },
        "required": ["tool_name"],
    }
    _schema_validator.schemas["crewai"] = {
        "type": "object",
        "properties": {
            "tool_name": {"type": "string"},
            "arguments": {"type": "object"},
        },
        "required": ["tool_name"],
    }


# Optional API key guard.
#
# Set AGENTWATCH_API_KEY to a random secret string in the deployment
# environment to require authentication on all sensitive endpoints.
# When the variable is absent the guard is a no-op so local development
# and unauthenticated demo deployments continue to work without changes.
#
# Clients must pass the key in the X-Api-Key request header:
#   curl -H "X-Api-Key: <key>" http://localhost:8000/api/v1/sessions
_API_KEY: str | None = os.getenv("AGENTWATCH_API_KEY") or None

# Environment detection for fail-closed logic
_ENV = os.getenv("AGENTWATCH_ENV") or os.getenv("ENVIRONMENT") or "development"
_IS_PROD = _ENV.lower() == "production"
_CLOUD_MODE = get_cloud_config().is_cloud


def _key_matches(supplied: str | None) -> bool:
    """Constant-time comparison with AGENTWATCH_API_KEY (a plain != leaks how many leading
    characters match through its timing), or with a key of the AGENTWATCH_TENANT_KEYS map."""
    if supplied is None:
        return False
    if _tenancy.match_key(supplied, _tenant_keys()) is not None:
        return True
    if _API_KEY is None:
        return False
    return hmac.compare_digest(supplied.encode("utf-8"), _API_KEY.encode("utf-8"))


@functools.lru_cache(maxsize=4)
def _parse_tenant_keys(raw: str | None) -> dict[str, str]:
    return _tenancy.parse_tenant_keys(raw)


def _tenant_keys() -> dict[str, str]:
    """The server-side key -> tenant map (AGENTWATCH_TENANT_KEYS), parsed once per value."""
    return _parse_tenant_keys(os.environ.get("AGENTWATCH_TENANT_KEYS"))


def _cloud_tenant_of(raw_key: str | None) -> str | None:
    key = get_tenant_store().validate_api_key(raw_key) if raw_key else None
    if key is None:
        return None
    _remember_verified_key(raw_key, key.tenant_id)
    return key.tenant_id


def _principal(api_key: str | None, tenant_header: str | None) -> _tenancy.Principal:
    """The authenticated tenant of a request (see docs/TENANCY.md)."""
    try:
        return _tenancy.resolve(
            cloud_mode=_CLOUD_MODE,
            api_key=api_key,
            tenant_header=tenant_header,
            tenant_keys=_tenant_keys(),
            cloud_lookup=_cloud_tenant_of,
        )
    except _tenancy.TenancyError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc


def _require_api_key(
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> None:
    """FastAPI dependency that enforces API key authentication.

    In cloud mode, validates against the TenantStore and attaches tenant context.
    In legacy mode, validates against the single AGENTWATCH_API_KEY.
    """
    if _CLOUD_MODE:
        # Cloud mode: validate tenant API key
        if not x_api_key:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing API key. Supply the key in the X-Api-Key header.",
            )
        store = get_tenant_store()
        api_key = store.validate_api_key(x_api_key)
        if not api_key:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or revoked API key.",
            )
        _remember_verified_key(x_api_key, api_key.tenant_id)
        return

    # Legacy mode
    if _IS_PROD and not _API_KEY:
        logger.error("AGENTWATCH_API_KEY is missing in production environment")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Server misconfiguration: API key is required in production.",
        )

    if (_API_KEY is not None or _tenant_keys()) and not _key_matches(x_api_key):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid API key. Supply the key in the X-Api-Key header.",
        )


def _is_operator_key(x_api_key: str | None) -> bool:
    admin = os.environ.get("AGENTWATCH_ADMIN_KEY")
    return bool(
        admin
        and x_api_key
        and hmac.compare_digest(x_api_key.encode("utf-8"), admin.encode("utf-8"))
    )


def _require_api_key_or_operator(
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> None:
    """A tenant key, or (cloud mode) the operator credential."""
    if _CLOUD_MODE and _is_operator_key(x_api_key):
        return
    _require_api_key(x_api_key)


def _require_operator(
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> None:
    """Operator-only routes (cross-tenant views, global controls).

    Self-hosted: the API key holder is the operator, so this is ``_require_api_key``.
    Cloud mode: a tenant key is never enough; AGENTWATCH_ADMIN_KEY is required, and when
    it is not configured these routes are refused for everyone (fail closed).
    """
    if not _CLOUD_MODE:
        _require_api_key(x_api_key)
        # a tenant key (AGENTWATCH_TENANT_KEYS) authenticates a tenant, not the operator
        if (
            x_api_key is not None
            and _tenancy.match_key(x_api_key, _tenant_keys()) is not None
            and not (
                _API_KEY is not None
                and hmac.compare_digest(x_api_key.encode("utf-8"), _API_KEY.encode("utf-8"))
            )
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Operator credential required for this route.",
            )
        return
    admin = os.environ.get("AGENTWATCH_ADMIN_KEY")
    if (
        not admin
        or not x_api_key
        or not hmac.compare_digest(x_api_key.encode("utf-8"), admin.encode("utf-8"))
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Operator credential required for this route.",
        )


def _require_tenant_context(
    request: Request,
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> str | None:
    """FastAPI dependency that resolves tenant_id from the API key.

    Returns the tenant_id for use in downstream handlers, or None in legacy mode
    so downstream handlers preserve unscoped NULL tenant behavior.
    """
    if not _CLOUD_MODE:
        _require_api_key(x_api_key)
        return None
    if not x_api_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing API key.",
        )
    store = get_tenant_store()
    api_key = store.validate_api_key(x_api_key)
    if not api_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or revoked API key.",
        )
    return api_key.tenant_id


def _require_tenant_ownership(
    request: Request,
    tenant_id: str,
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> str:
    """FastAPI dependency that verifies the caller owns the tenant resource.

    ``tenant_id`` binds to the route's ``{tenant_id}`` path parameter (it was named
    ``path_tenant_id``, which FastAPI treated as a required query parameter, so every
    normal request was a 422). Raises 403 if the API key's tenant doesn't match. The
    operator credential (AGENTWATCH_ADMIN_KEY) may act for any tenant: that is how a new
    tenant's first key is issued.
    """
    path_tenant_id = tenant_id
    if not _CLOUD_MODE:
        # In legacy mode, require API key in production
        _require_api_key(x_api_key)
        return path_tenant_id
    admin = os.environ.get("AGENTWATCH_ADMIN_KEY")
    if (
        admin
        and x_api_key
        and hmac.compare_digest(x_api_key.encode("utf-8"), admin.encode("utf-8"))
    ):
        return path_tenant_id
    if not x_api_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing API key.",
        )
    store = get_tenant_store()
    api_key = store.validate_api_key(x_api_key)
    if not api_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or revoked API key.",
        )
    if api_key.tenant_id != path_tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: API key does not belong to this tenant.",
        )
    return path_tenant_id


class SessionListResponse(BaseModel):
    sessions: list[dict[str, Any]]
    total: int


class PruneResponse(BaseModel):
    pruned_db_sessions: int
    pruned_trace_files: int
    pruned_checkpoint_files: int
    dry_run: bool


class TraceResponse(BaseModel):
    session_id: str
    events: list[dict[str, Any]]
    total: int


class ConfidenceResponse(BaseModel):
    session_id: str
    overall_score: float
    goal_alignment: float
    consistency_score: float
    anomaly_flags: list[str]
    explanation: str
    component_scores: dict[str, float]


class RollbackRequest(BaseModel):
    checkpoint_id: str | None = None
    to_step: int | None = None
    restore_filesystem: bool = True
    restore_git: bool = True


class SafetyPolicyUpdate(BaseModel):
    block_on_high: bool = False
    block_on_critical: bool = True
    require_approval_on_high: bool = True
    require_approval_on_medium: bool = False
    approval_timeout_seconds: int = Field(default=120, ge=5, le=3600)


class SimulateRequest(BaseModel):
    rewind_to_step: int
    tool_id: str | None = None
    replacement: Any = None
    notes: str = ""


SAFETY_CHECK_MAX_COMMAND = int(os.getenv("AGENTWATCH_SAFETY_CHECK_MAX_COMMAND", "8192"))
SAFETY_CHECK_MAX_ARGS_BYTES = int(os.getenv("AGENTWATCH_SAFETY_CHECK_MAX_ARGS_BYTES", "16384"))


def _json_depth(value: Any, depth: int = 0) -> int:
    if depth > 32:
        return depth
    if isinstance(value, dict):
        return max((_json_depth(v, depth + 1) for v in value.values()), default=depth + 1)
    if isinstance(value, list):
        return max((_json_depth(v, depth + 1) for v in value), default=depth + 1)
    return depth


class SafetyCheckRequest(BaseModel):
    # Bounded: the input is matched against every policy regex (including custom ones),
    # so its size bounds the work an authenticated caller can make the server do.
    command: str = Field(min_length=1, max_length=SAFETY_CHECK_MAX_COMMAND)
    tool_name: str = Field("bash", min_length=1, max_length=128)
    arguments: dict[str, Any] = Field(default_factory=dict)
    affected_resources: list[str] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def _bounded_arguments(self) -> SafetyCheckRequest:
        if len(json.dumps(self.arguments, default=str)) > SAFETY_CHECK_MAX_ARGS_BYTES:
            raise ValueError(f"arguments exceed {SAFETY_CHECK_MAX_ARGS_BYTES} bytes")
        if _json_depth(self.arguments) > 8:
            raise ValueError("arguments are nested deeper than 8 levels")
        return self


class EntitlementUsageReport(BaseModel):
    subject: str = Field(min_length=1)
    machine_id: str | None = None


class ThreatPathNode(BaseModel):
    policy_id: str
    reason: str
    risk_level: str
    block_by_default: bool
    matched: bool


class SafetyCheckResponse(BaseModel):
    command: str
    tool_name: str
    blocked: bool
    decision: str
    risk_level: str
    risk_score: float
    reasons: list[str]
    matched_policies: list[str]
    requires_approval: bool
    threat_path: list[ThreatPathNode]


def _record_budget(event: AgentEvent) -> None:
    _cost_tracker.ingest_event(event)


def _pg_tenant(metadata: dict[str, Any] | None) -> str | None:
    """The tenant to tag a row with: the authenticated owner whenever the deployment has
    several tenants, so that the database can enforce ownership and erasure can be scoped to
    it, else none (single tenant)."""
    return _owner(metadata) if _CLOUD_MODE or _tenant_keys() else None


async def _after_publish(event: AgentEvent) -> None:
    _record_budget(event)
    await _pg_write_event(event, tenant_id=_pg_tenant(event.metadata))
    if event.is_blocked or (event.safety and event.safety.risk_level.value in {"high", "critical"}):
        await _alerting.alert_event(event)


def _seed_demo_data() -> None:
    # the demo events include a blocked critical call, which pages whoever is on call
    if _IS_PROD or _collector.list_sessions(limit=1):
        return

    session_id = "demo-session"
    session = AgentSession(
        session_id=session_id,
        agent_id="demo-agent",
        agent_name="Demo Agent",
        framework=AgentFramework.CLAUDE_CODE,
        status=ExecutionStatus.SUCCESS,
        goal="Inspect the repo, identify a risky delete, and finish safely.",
        total_tokens=1840,
        estimated_cost_usd=0.0321,
        final_confidence=0.78,
    )
    _collector.register_session(session)

    now = datetime.now(UTC)
    demo_events = [
        AgentEvent(
            session_id=session_id,
            agent_id="demo-agent",
            agent_name="Demo Agent",
            framework=AgentFramework.CLAUDE_CODE,
            event_type=EventType.SESSION_START,
            goal=session.goal,
            timestamp=now,
        ),
        AgentEvent(
            session_id=session_id,
            agent_id="demo-agent",
            framework=AgentFramework.CLAUDE_CODE,
            event_type=EventType.PLANNER_OUTPUT,
            planner_output_preview="I will inspect the project, avoid destructive commands, and summarize findings.",
            token_usage=TokenUsage(
                prompt_tokens=210, completion_tokens=88, total_tokens=298, estimated_cost_usd=0.004
            ),
            timestamp=now + timedelta(seconds=1),
        ),
        AgentEvent(
            session_id=session_id,
            agent_id="demo-agent",
            framework=AgentFramework.CLAUDE_CODE,
            event_type=EventType.TOOL_CALL,
            step_number=2,
            tool_call=ToolCallData(
                tool_name="bash", raw_command="rg --files", arguments={"command": "rg --files"}
            ),
            timestamp=now + timedelta(seconds=2),
        ),
        AgentEvent(
            session_id=session_id,
            agent_id="demo-agent",
            framework=AgentFramework.CLAUDE_CODE,
            event_type=EventType.TOOL_RESULT,
            step_number=3,
            status=ExecutionStatus.SUCCESS,
            tool_result=ToolResultData(
                tool_name="bash", output="api/server.py\nfrontend/pages/index.tsx"
            ),
            timestamp=now + timedelta(seconds=3),
        ),
        AgentEvent(
            session_id=session_id,
            agent_id="demo-agent",
            framework=AgentFramework.CLAUDE_CODE,
            event_type=EventType.TOOL_CALL,
            step_number=4,
            status=ExecutionStatus.BLOCKED,
            tool_call=ToolCallData(
                tool_name="bash",
                raw_command="rm -rf /var/log/*",
                arguments={"command": "rm -rf /var/log/*"},
            ),
            safety=SafetyCheckData(
                risk_level=RiskLevel.CRITICAL,
                risk_score=1.0,
                blocked=True,
                reasons=["Recursive deletion of critical filesystem path"],
                matched_policies=["FS_DELETE_CRITICAL"],
            ),
            timestamp=now + timedelta(seconds=4),
        ),
        AgentEvent(
            session_id=session_id,
            agent_id="demo-agent",
            framework=AgentFramework.CLAUDE_CODE,
            event_type=EventType.SESSION_END,
            status=ExecutionStatus.SUCCESS,
            timestamp=now + timedelta(seconds=5),
        ),
    ]
    bus = get_event_bus()
    for event in demo_events:
        _collector.register_session(session)
        _collector._traces[session_id].add_event(event)  # noqa: SLF001
        _collector._traces[session_id].session.total_events = _collector._traces[
            session_id
        ].event_count  # noqa: SLF001
        bus.publish_sync(event)
        _record_budget(event)


_SHUTDOWN_DRAIN_SECONDS = 10.0
_HEARTBEAT_SECONDS = 0.05


async def _loop_heartbeat() -> None:
    """Never let the loop sleep without a timer.

    Threads wake the loop through its self-pipe, and asyncio ignores errors writing to it. On
    Windows that pipe is a TCP connection, which has been seen reset from outside the process.
    Results from threads, such as every aiosqlite call, then wait in the ready queue until
    something else wakes the loop, which may be never. A timer bounds that wait.
    """
    while True:
        await asyncio.sleep(_HEARTBEAT_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _db_session_factory

    if _IS_PROD and not _API_KEY:
        error_msg = (
            "AGENTWATCH_API_KEY is not set in production! For security, the server will not start."
        )
        logger.critical(error_msg)
        raise RuntimeError(error_msg)

    # Attestation signing keys: an unsafe configuration stops the server (TO-005).
    from panopti.attest_keys import AttestationKeyError, check_startup

    try:
        attest = check_startup()
    except AttestationKeyError as exc:
        logger.critical("attestation key configuration rejected: %s", exc)
        raise RuntimeError(f"attestation key configuration rejected: {exc}") from exc
    if attest:
        logger.info("attestation keyring: %s", attest)

    db_url = os.getenv("DATABASE_URL", "")
    if db_url:
        try:
            _db_session_factory = await init_db(db_url)
            _persistence.update(state="connected", error=None)
            logger.info("PostgreSQL connected and tables ready")
        except Exception as exc:
            allow = os.getenv("AGENTWATCH_ALLOW_MEMORY_FALLBACK", "").lower() in (
                "1",
                "true",
                "yes",
            )
            if _IS_PROD or not allow:
                # A configured database that cannot be reached must not become a silent
                # in-memory deployment whose writes vanish on restart.
                logger.critical("DATABASE_URL is set but the database is unavailable; not starting")
                raise RuntimeError(
                    "DATABASE_URL is set but the database is unavailable; refusing to start "
                    "in memory (set AGENTWATCH_ALLOW_MEMORY_FALLBACK=1 to allow it outside production)"
                ) from exc
            _persistence.update(state="fallback", error=type(exc).__name__)
            logger.error(
                "DATABASE_URL unavailable; running in memory (AGENTWATCH_ALLOW_MEMORY_FALLBACK=1)",
                exc_info=True,
            )
    else:
        _persistence.update(state="not_configured", error=None)
    _init_default_schemas()
    bus = get_event_bus()
    bus.subscribe_fn(_collector.ingest, handler_id="api.collector")
    bus.subscribe_fn(_after_publish, handler_id="api.post_publish")
    global _main_loop
    _main_loop = asyncio.get_running_loop()
    _seed_demo_data()
    heartbeat = asyncio.create_task(_loop_heartbeat(), name="api.loop-heartbeat")
    control_watcher = asyncio.create_task(_control_watcher_loop(), name="api.control-watcher")
    logger.info("PANOPTIS API started")
    yield
    control_watcher.cancel()
    with suppress(asyncio.CancelledError):
        await control_watcher
    _control_watcher.reset_state()
    _main_loop = None
    # publishers that do not await are still writing: closing the database now would drop them
    unfinished = await bus.drain(_SHUTDOWN_DRAIN_SECONDS)
    if unfinished:
        logger.error(
            "shutdown: %d published event(s) still in flight, maybe not stored", unfinished
        )
        _persistence["events_not_stored"] += unfinished
    if _db_session_factory is not None:
        # release the pool: its connections belong to this event loop, which ends here
        engine = _db_session_factory.kw.get("bind")
        _db_session_factory = None
        if engine is not None:
            await engine.dispose()
    heartbeat.cancel()
    logger.info("PANOPTIS API shutdown")


app = FastAPI(
    title="PANOPTIS API",
    description="REST API for the PANOPTIS observability platform. "
    "Handles reasoning trace ingestion, session management, safety policy enforcement, and real-time dashboard updates.",
    version=__version__,
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
)

# Initialize rate limiter with configurable limits from environment
RATE_LIMIT_PER_USER = int(os.getenv("RATE_LIMIT_PER_USER", "100"))
RATE_LIMIT_GLOBAL = int(os.getenv("RATE_LIMIT_GLOBAL", "10000"))
RATE_LIMIT_WINDOW_SEC = int(os.getenv("RATE_LIMIT_WINDOW_SEC", "3600"))

_rate_limiter = RateLimiter(
    user_limit=RATE_LIMIT_PER_USER,
    global_limit=RATE_LIMIT_GLOBAL,
    window_sec=RATE_LIMIT_WINDOW_SEC,
)

# Add rate limiting middleware. Probes run on a schedule, so counting them would fail a healthy
# container's healthcheck after a quota's worth of checks. Both keep their per-minute route limit.
app.add_middleware(
    RateLimitMiddleware,
    limiter=_rate_limiter,
    identify=_rate_limit_identity,
    exempt=("/health", "/metrics"),
)


def _request_tenant(
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
) -> str:
    """The authenticated tenant of a v1 request (``default`` for single-tenant setups)."""
    return _principal(x_api_key, x_tenant_id).tenant_id


def _owner(metadata: dict[str, Any] | None) -> str:
    """The tenant a stored session/event belongs to; untagged legacy data is ``default``."""
    return str((metadata or {}).get("tenant_id") or _tenancy.DEFAULT_TENANT)


async def _stored_owner(session_id: str) -> str | None:
    """The tenant the database holds for a session, or None if it holds no such session."""
    if _db_session_factory is None:
        return None
    try:
        async with _db_session_factory() as db:
            row = await db.get(SessionRecord, session_id)
    except Exception as exc:
        logger.error("PG session owner lookup failed", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="database unavailable"
        ) from exc
    return None if row is None else row.tenant_id or _tenancy.DEFAULT_TENANT


async def _require_session_owner(session_id: str, tenant_id: str) -> None:
    """404 unless the session exists in the caller's tenant (existence is not leaked).

    A session can leave the collector through a restart or eviction, which any tenant can cause
    by creating sessions. With several tenants the database then decides, and when it cannot,
    nobody passes. With one tenant there is nobody to protect the session from.
    """
    trace = _collector.get_trace(session_id)
    if trace is not None:
        owner: str | None = _owner(trace.session.metadata)
    elif _CLOUD_MODE or _tenant_keys():
        owner = await _stored_owner(session_id)
    else:
        return
    if owner != tenant_id:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")


def _v3_tenant(
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
) -> str:
    """Tenant for v3 endpoints: always from the credential; X-Tenant-ID may only repeat it."""
    return _principal(x_api_key, x_tenant_id).tenant_id


# PANOPTIS v3: /api/v3/* and the OTLP receiver at /v1/traces (see docs/v3).
app.include_router(build_v3_router(_require_api_key, _v3_tenant))

# Human approval of escalated tool calls (TO-019), scoped to the caller's tenant.
from panoptis.api.protect_approvals import build_router as _build_approvals_router  # noqa: E402

app.include_router(_build_approvals_router(_require_api_key_or_operator, _v3_tenant))

# Effective RBAC permissions and dry-run authorization checks (TO-022), tenant-scoped.
from panoptis.api.protect_rbac import build_router as _build_rbac_router  # noqa: E402

app.include_router(_build_rbac_router(_require_api_key_or_operator, _v3_tenant))

# Decisions, agents, loops, intent, MCP, discovery and evidence (TO-027), tenant-scoped.
from panoptis.api.protect_api import build_router as _build_protect_router  # noqa: E402

app.include_router(_build_protect_router(_require_api_key_or_operator, _v3_tenant))

# Emergency stop and suspensions (TO-025): global controls are operator-only.
from panoptis.api.protect_control import build_router as _build_control_router  # noqa: E402

app.include_router(
    _build_control_router(
        _require_api_key_or_operator,
        _require_operator,
        _v3_tenant,
        on_change=_control_watcher.publish_api_event,
        sync_lock=_control_sync_lock,
        watcher_health=_control_watcher.health_status,
    )
)


@app.exception_handler(HTTPException)
async def _panoptis_http_exception_handler(request: Request, exc: HTTPException):
    if exc.status_code == 429 and exc.detail == "rate_limit_exceeded":
        headers = dict(exc.headers) if exc.headers else {}
        if hasattr(request.state, "rl_limit"):
            headers.setdefault("X-RateLimit-Limit", str(request.state.rl_limit))
            headers.setdefault("X-RateLimit-Remaining", str(request.state.rl_remaining))
        return JSONResponse(
            status_code=429,
            content={"error": "rate_limit_exceeded"},
            headers=headers,
        )
    return await http_exception_handler(request, exc)


@app.middleware("http")
async def rl_headers(request: Request, call_next):
    """Add X-RateLimit-* headers to every response including 429s."""
    response = await call_next(request)
    if hasattr(request.state, "rl_limit"):
        response.headers["X-RateLimit-Limit"] = str(request.state.rl_limit)
        response.headers["X-RateLimit-Remaining"] = str(request.state.rl_remaining)
    return response


def _metric_endpoint(request: Request) -> str:
    """The route template, never the raw path: /metrics is public, and paths carry session ids
    and tenant ids. Anyone can also invent paths, which would add metric series without limit."""
    route = request.scope.get("route")
    return getattr(route, "path", "unmatched")


@app.middleware("http")
async def record_metrics(request: Request, call_next):
    """Record API latency metrics for all requests including failures."""
    start_time = time.time()
    response = None

    try:
        response = await call_next(request)
        return response
    except Exception as exc:
        # Record failure before re-raising
        duration = time.time() - start_time
        record_api_latency(_metric_endpoint(request), duration)
        record_failure(_metric_endpoint(request), 500, str(exc))
        raise
    finally:
        # Record latency for successful responses
        if response is not None:
            duration = time.time() - start_time
            record_api_latency(_metric_endpoint(request), duration)


# CORS configuration.
#
# allow_credentials=True requires an explicit origin list -- the CORS spec
# forbids the combination of Access-Control-Allow-Origin: * with
# Access-Control-Allow-Credentials: true and browsers reject such responses.
#
# Set CORS_ALLOWED_ORIGINS to a comma-separated list of frontend URLs in
# each deployment environment, e.g.:
#
#   CORS_ALLOWED_ORIGINS=https://app.example.com,https://staging.example.com
#
# When the variable is absent the API falls back to allowing all origins
# without credentials (safe for public read-only dashboards and CLI usage;
# credentialed cross-origin requests will not work in that mode).
_raw_cors_origins = os.getenv("CORS_ALLOWED_ORIGINS", "")
if _raw_cors_origins.strip():
    _cors_origins: list[str] = [o.strip() for o in _raw_cors_origins.split(",") if o.strip()]
elif _ENV == "production":
    _cors_origins = ["http://localhost:3000"]
    logger.warning(
        "CORS_ALLOWED_ORIGINS not set in production; strictly defaulting to %s", _cors_origins
    )
else:
    _cors_origins = ["*"]
_cors_credentials = _cors_origins != ["*"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=_cors_credentials,
    allow_methods=["*"],
    allow_headers=["*"],
)
# Outermost: oversized bodies are refused before any other layer reads them (TO-010).
app.add_middleware(BodySizeLimitMiddleware)


@app.get("/api/v1/system/status")
async def system_status(_auth: None = Depends(_require_operator)) -> dict[str, Any]:
    """Returns detailed infrastructure status, including database connectivity."""
    return {
        "database": {
            "connected": _db_session_factory is not None,
            "mode": "persistent" if _db_session_factory else "in-memory",
        },
        "environment": os.getenv("ENVIRONMENT", "unknown"),
        "version": __version__,
    }


@app.get("/health")
async def health(request: Request) -> JSONResponse:
    _limiter.check(_rate_limit_key(request, "r"), RATE_READ, request)

    checks: dict[str, Any] = {
        "version": __version__,
        "timestamp": datetime.now(UTC).isoformat(),
        "database_connected": _db_session_factory is not None,
        "traces": _collector.get_stats(),
        "event_bus": get_event_bus().stats(),
        "safety": _safety_engine.stats(),
        "cost": _cost_tracker.stats(),
        "control_watcher": _control_watcher.public_health(),
    }
    degraded = False

    checks["persistence"] = dict(_persistence)
    if _persistence["state"] == "fallback":
        degraded = True
        checks["database"] = {
            "status": "unavailable",
            "mode": "memory_fallback",
            "error": "Database is Unavailable",
        }
    elif _db_session_factory is None:
        checks["database"] = {"status": "in_memory"}
    else:
        try:

            async def _ping_db():
                async with _db_session_factory() as db:
                    await db.execute(text("SELECT 1"))

            await asyncio.wait_for(_ping_db(), timeout=10.0)
            checks["database"] = {"status": "ok"}
        except Exception:
            degraded = True
            checks["database"] = {"status": "degraded", "error": "Database is Unavailable"}

    redis_url = os.getenv("REDIS_URL")
    if redis_url:
        try:

            async def _ping_redis():
                r = aioredis.from_url(redis_url)
                try:
                    await r.ping()
                finally:
                    await r.aclose()

            await asyncio.wait_for(_ping_redis(), timeout=10.0)
            checks["redis"] = {"status": "ok"}
        except Exception:
            degraded = True
            checks["redis"] = {"status": "degraded", "error": "Redis is Unavailable"}
    else:
        checks["redis"] = {"status": "not_configured"}

    checks["status"] = "degraded" if degraded else "ok"
    http_status = 503 if degraded else 200
    return JSONResponse(content=checks, status_code=http_status)


@app.get("/metrics")
async def metrics(request: Request) -> Response:
    """Expose Prometheus metrics endpoint."""
    _limiter.check(_rate_limit_key(request, "r"), RATE_READ, request)
    return Response(content=generate_latest(), media_type="text/plain; version=0.0.4")


@app.get("/api/v1/sessions", response_model=SessionListResponse)
async def list_sessions(
    request: Request,
    limit: int = Query(default=50, le=200),
    framework: str | None = Query(default=None),
    status: str | None = Query(default=None),
    since_hours: int | None = Query(default=None),
    _auth: None = Depends(_require_api_key),
    tenant_id: str = Depends(_request_tenant),
) -> SessionListResponse:
    _limiter.check(_rate_limit_key(request, "r"), RATE_READ, request)
    since = None
    if since_hours is not None:
        since = datetime.now(UTC) - timedelta(hours=since_hours)
    sessions = [
        sess
        for sess in _collector.list_sessions(
            limit=10_000 if _CLOUD_MODE or _tenant_keys() else limit,
            framework=framework,
            status=status,
            since=since,
        )
        if _owner(sess.metadata) == tenant_id
    ][:limit]
    return SessionListResponse(
        sessions=[session.model_dump(mode="json") for session in sessions], total=len(sessions)
    )


@app.delete("/api/v1/sessions/prune", response_model=PruneResponse)
async def prune_sessions_api(
    request: Request,
    older_than_hours: int = Query(..., ge=1),
    dry_run: bool = Query(False),
    _auth: None = Depends(_require_operator),
) -> PruneResponse:
    """Delete old sessions, traces, and checkpoints.

    Args:
        request: The FastAPI request object.
        older_than_hours: Threshold in hours. Sessions older than this are pruned.
        dry_run: If True, do not actually delete anything, just return the counts.
        _auth: API key dependency.

    Returns:
        PruneResponse: The counts of pruned resources.
    """
    _limiter.check(_rate_limit_key(request, "w"), RATE_WRITE, request)
    cutoff = datetime.now(UTC) - timedelta(hours=older_than_hours)

    pruned_db_sessions = 0
    pruned_trace_files = 0
    pruned_checkpoint_files = 0

    try:
        if _db_session_factory:
            async with _db_session_factory() as db:
                repo = Repository(db)
                session_ids = await repo.get_sessions_older_than(cutoff)
                if session_ids:
                    # Follow user's required ordering: delete files before DB records
                    pruned_trace_files = await _collector.prune(session_ids, dry_run=dry_run)
                    pruned_checkpoint_files = await _rollback_engine.prune_checkpoints(
                        session_ids, dry_run=dry_run
                    )

                    if not dry_run:
                        pruned_db_sessions = await repo.prune_sessions(session_ids)
                        await db.commit()
                        _cost_tracker.forget_everywhere(session_ids)
                    else:
                        pruned_db_sessions = len(session_ids)
        else:
            # Fallback to filesystem discovery if no DB
            c_ids = set(await _collector.get_sessions_older_than(cutoff))
            r_ids = set(await _rollback_engine.get_sessions_older_than(cutoff))
            session_ids = list(c_ids.union(r_ids))

            if session_ids:
                pruned_trace_files = await _collector.prune(session_ids, dry_run=dry_run)
                pruned_checkpoint_files = await _rollback_engine.prune_checkpoints(
                    session_ids, dry_run=dry_run
                )
                if not dry_run:
                    _cost_tracker.forget_everywhere(session_ids)
    except Exception as exc:
        logger.error("Failed to prune sessions: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to prune sessions")

    return PruneResponse(
        pruned_db_sessions=pruned_db_sessions,
        pruned_trace_files=pruned_trace_files,
        pruned_checkpoint_files=pruned_checkpoint_files,
        dry_run=dry_run,
    )


@app.post("/api/v1/sessions")
async def create_session(
    request: Request,
    session: AgentSession,
    _auth: None = Depends(_require_api_key),
    tenant_id: str = Depends(_request_tenant),
) -> dict[str, Any]:
    _limiter.check(_rate_limit_key(request, "w"), RATE_WRITE, request)
    existing = _collector.get_trace(session.session_id)
    if existing is not None and _owner(existing.session.metadata) != tenant_id:
        # never let one tenant overwrite (or learn about) another tenant's session
        raise HTTPException(status_code=409, detail="session id unavailable")
    session.metadata["tenant_id"] = tenant_id
    failures: list[str] = []
    token = _write_failures.set(failures)
    try:
        # the database decides first: it survives a restart and is shared by every worker
        await _pg_write_session(session, tenant_id=_pg_tenant(session.metadata))
    except SessionOwnershipError as exc:
        raise HTTPException(status_code=409, detail="session id unavailable") from exc
    finally:
        _write_failures.reset(token)
    if _db_session_factory is not None or _persistence["state"] == "fallback":
        _require_persisted(failures)
    _collector.register_session(session)
    return {"status": "registered", "session": session.model_dump(mode="json")}


@app.get("/api/v1/sessions/{session_id}")
async def get_session(
    request: Request,
    session_id: str,
    _auth: None = Depends(_require_api_key),
    tenant_id: str = Depends(_request_tenant),
) -> dict[str, Any]:
    await _require_session_owner(session_id, tenant_id)
    _limiter.check(_rate_limit_key(request, "r"), RATE_READ, request)
    trace = _collector.get_trace(session_id)
    if not trace:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    return trace.session.model_dump(mode="json")


@app.get("/api/v1/sessions/{session_id}/events", response_model=TraceResponse)
async def get_events(
    request: Request,
    session_id: str,
    event_type: str | None = Query(default=None),
    limit: int = Query(default=500, le=2000),
    _auth: None = Depends(_require_api_key),
    tenant_id: str = Depends(_request_tenant),
) -> TraceResponse:
    await _require_session_owner(session_id, tenant_id)
    _limiter.check(_rate_limit_key(request, "r"), RATE_READ, request)
    events = _collector.get_events(session_id, event_type=event_type, limit=limit)
    return TraceResponse(
        session_id=session_id,
        events=[event.model_dump_for_storage() for event in events],
        total=len(events),
    )


def _v3_tee(event: AgentEvent, tenant_id: str = _tenancy.DEFAULT_TENANT) -> None:
    """Also record legacy events as v3 evidence (via LegacyTranslator), under the request's
    tenant. Never fails the request."""
    if os.getenv("AGENTWATCH_V3_TEE", "1").lower() in ("0", "false", "no"):
        return
    try:
        from panoptis.sensors.legacy.translator import LegacyTranslator

        result = LegacyTranslator(tenant_id=tenant_id).translate(event, tenant_id=tenant_id)
        if result.draft is not None:
            result.draft.tenant_id = tenant_id
            get_v3_engine().ingest([result.draft])
    except Exception:
        logger.warning("v3 tee of legacy event failed", exc_info=True)


@app.post("/api/v1/events")
async def ingest_event(
    request: Request,
    event: AgentEvent,
    _auth: None = Depends(_require_api_key),
    tenant_id: str = Depends(_request_tenant),
) -> dict[str, Any]:
    _limiter.check(_rate_limit_key(request, "w"), RATE_WRITE, request)
    try:  # free-form fields are bounded in depth and string size (TO-010)
        check_json_limits(event.metadata)
        if event.tool_call is not None:
            check_json_limits(event.tool_call.arguments)
    except PayloadTooLarge as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    # tenancy is the server's to record: a client-supplied value is overwritten
    event.metadata["tenant_id"] = tenant_id
    existing = _collector.get_trace(event.session_id)
    if existing is not None and _owner(existing.session.metadata) != tenant_id:
        raise HTTPException(status_code=404, detail=f"Session {event.session_id} not found")
    if await _event_id_taken(event):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="event id unavailable")
    if event.event_type == EventType.TOOL_CALL and event.tool_call is not None:
        schema_key = event.framework.value.replace("_", "-")
        if _schema_validator.get_schema(schema_key) is not None:
            params: dict[str, Any] = {
                "tool_name": event.tool_call.tool_name,
                "arguments": dict(event.tool_call.arguments) if event.tool_call.arguments else {},
            }
            valid, err = _schema_validator.validate_task_parameters(schema_key, params)
            if not valid:
                raise HTTPException(status_code=422, detail=f"Schema validation failed: {err}")
    failures: list[str] = []
    token = _write_failures.set(failures)
    try:
        if existing is None:
            await _pg_claim_session(event, _pg_tenant(event.metadata))
            if failures:
                # the database did not decide the owner: nothing may see this event yet
                _require_persisted(failures)
        await get_event_bus().publish(event)
    except SessionOwnershipError as exc:
        raise HTTPException(
            status_code=404, detail=f"Session {event.session_id} not found"
        ) from exc
    finally:
        _write_failures.reset(token)
    _v3_tee(event, tenant_id)
    if _db_session_factory is not None or _persistence["state"] == "fallback":
        _require_persisted(failures)

    if event.agent_id and hasattr(event, "status"):
        if getattr(event, "status", None) == ExecutionStatus.FAILURE:
            record_failure("agent_event", status.HTTP_200_OK)  # /metrics is public: no client ids

    return {"status": "accepted", "event_id": event.event_id}


@app.get("/api/v1/sessions/{session_id}/trace")
async def get_trace(
    session_id: str,
    _auth: None = Depends(_require_api_key),
    tenant_id: str = Depends(_request_tenant),
) -> dict[str, Any]:
    await _require_session_owner(session_id, tenant_id)
    trace = _collector.get_trace(session_id)
    if not trace:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    return trace.to_dict()


@app.get("/api/v1/sessions/{session_id}/confidence", response_model=ConfidenceResponse)
async def get_confidence(
    session_id: str,
    _auth: None = Depends(_require_api_key),
    tenant_id: str = Depends(_request_tenant),
) -> ConfidenceResponse:
    await _require_session_owner(session_id, tenant_id)
    events = _collector.get_events(session_id, limit=2000)
    if not events:
        raise HTTPException(status_code=404, detail=f"No events for session {session_id}")
    trace = _collector.get_trace(session_id)
    result = _confidence_scorer.score(events, goal=trace.session.goal if trace else None)
    return ConfidenceResponse(
        session_id=session_id,
        overall_score=result.overall_score,
        goal_alignment=result.goal_alignment,
        consistency_score=result.consistency_score,
        anomaly_flags=result.anomaly_flags,
        explanation=result.explanation,
        component_scores=result.component_scores,
    )


@app.get("/api/v1/sessions/{session_id}/reasoning")
async def get_reasoning_audit(
    session_id: str,
    _auth: None = Depends(_require_api_key),
    tenant_id: str = Depends(_request_tenant),
) -> dict[str, Any]:
    await _require_session_owner(session_id, tenant_id)
    events = _collector.get_events(session_id, limit=5000)
    if not events:
        raise HTTPException(status_code=404, detail=f"No events for session {session_id}")
    return (await _reasoning_auditor.audit_session(events)).to_dict()


@app.get("/api/v1/sessions/{session_id}/cost")
async def get_cost_budget(
    session_id: str,
    _auth: None = Depends(_require_api_key),
    tenant_id: str = Depends(_request_tenant),
) -> dict[str, Any]:
    await _require_session_owner(session_id, tenant_id)
    budget = _cost_tracker.get_session(session_id, tenant_id=tenant_id)
    if not budget:
        events = _collector.get_events(session_id, limit=5000)
        if not events:
            raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
        for event in events:  # they passed the owner check: count them for the caller
            _cost_tracker.ingest_event(event, tenant_id=tenant_id)
        budget = _cost_tracker.get_session(session_id, tenant_id=tenant_id)
    return budget.to_dict() if budget else {"session_id": session_id}


@app.get("/api/v1/sessions/{session_id}/replay")
async def get_replay(
    session_id: str,
    _auth: None = Depends(_require_api_key),
    tenant_id: str = Depends(_request_tenant),
) -> dict[str, Any]:
    await _require_session_owner(session_id, tenant_id)
    events = _collector.get_events(session_id, limit=5000)
    trace = _collector.get_trace(session_id)
    if not events or not trace:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")

    replay = _replay_engine.load_from_events(trace.session, events)
    audit_summary = await _reasoning_auditor.audit_session(events)

    d = replay.to_dict()
    d["reasoning_audit"] = {
        "overall_score": audit_summary.average_score,
        # v0.2 used to derive "hallucination_risk" (1 - score) and "goal_alignment" (= score) from
        # this single uncalibrated audit score. Those names promised measurements that were never
        # made, so they are no longer reported.
        "note": "overall_score is an uncalibrated heuristic/LLM-judge audit score, not a hallucination or goal-alignment measurement",
        "findings": [
            {
                "type": a.verdict,
                "severity": "high" if a.score < 0.4 else "medium" if a.score < 0.7 else "low",
                "message": a.rationale,
                "step_index": a.step_index,
            }
            for a in audit_summary.audits
            if a.score < 0.7
        ],
    }
    return d


@app.post("/api/v1/sessions/{session_id}/simulate")
async def simulate_session(
    session_id: str,
    request: SimulateRequest,
    _auth: None = Depends(_require_api_key),
    tenant_id: str = Depends(_request_tenant),
) -> dict[str, Any]:
    await _require_session_owner(session_id, tenant_id)
    events = _collector.get_events(session_id, limit=5000)
    trace = _collector.get_trace(session_id)
    if not events or not trace:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")

    scenario = CounterfactualScenario(
        rewind_to_step=request.rewind_to_step,
        tool_id=request.tool_id,
        replacement=request.replacement,
        notes=request.notes,
    )
    try:
        engine = CounterfactualEngine()
        result = engine.run(events, scenario)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    return {
        "session_id": session_id,
        "diverged_at_step": result.diverged_at_step,
        # Honest labelling (v3 audit): without a step function this endpoint only substitutes one
        # value into a copy of the recorded timeline; nothing downstream is re-executed.
        "method": "value_substitution_only" if engine.step_fn is None else "step_function",
        "simulated": engine.step_fn is not None,
        "note": "For re-executed counterfactuals with uncertainty labels use POST /api/v3/counterfactual.",
        "original_events": [e.model_dump_for_storage() for e in result.original_events],
        "alternate_events": [e.model_dump_for_storage() for e in result.alternate_events],
        "summary": result.summary,
    }


@app.get("/api/v1/sessions/{session_id}/checkpoints")
async def list_checkpoints(
    session_id: str,
    _auth: None = Depends(_require_api_key),
    tenant_id: str = Depends(_request_tenant),
) -> dict[str, Any]:
    await _require_session_owner(session_id, tenant_id)
    checkpoints = _rollback_engine.list_checkpoints(session_id, tenant_id=tenant_id)
    return {
        "session_id": session_id,
        "checkpoints": [checkpoint.to_dict() for checkpoint in checkpoints],
    }


@app.post("/api/v1/sessions/{session_id}/rollback")
async def rollback_session(
    session_id: str,
    request: RollbackRequest,
    _auth: None = Depends(_require_api_key),
    tenant_id: str = Depends(_request_tenant),
) -> dict[str, Any]:
    await _require_session_owner(session_id, tenant_id)
    if request.checkpoint_id:
        result = await _rollback_engine.rollback(
            request.checkpoint_id,
            restore_filesystem=request.restore_filesystem,
            restore_git=request.restore_git,
            session_id=session_id,
            tenant_id=tenant_id,
        )
    else:
        result = await _rollback_engine.rollback_session(
            session_id, to_step=request.to_step, tenant_id=tenant_id
        )

    _governance.record_action(
        principal_id="api",
        event_type=AuditEventType.ROLLBACK,
        resource=session_id,
        action="rollback",
        allowed=result.status.value == "completed",
        session_id=session_id,
        details={"checkpoint_id": result.checkpoint_id},
    )
    return {
        "checkpoint_id": result.checkpoint_id,
        "status": result.status.value,
        "rolled_back_files": result.rolled_back_files[:50],
        "rolled_back_git_ref": result.rolled_back_git_ref,
        "error": result.error,
        "duration_seconds": result.duration_seconds,
    }


@app.get("/api/v1/safety/policy")
async def get_safety_policy(
    _auth: None = Depends(_require_operator),
    _perm: object = Depends(require_permission("policy:read")),
) -> dict[str, Any]:
    policy = _safety_engine.policy
    return {
        "policy_id": policy.policy_id,
        "name": policy.name,
        "block_on_high": policy.block_on_high,
        "block_on_critical": policy.block_on_critical,
        "require_approval_on_high": policy.require_approval_on_high,
        "require_approval_on_medium": policy.require_approval_on_medium,
        "approval_timeout_seconds": policy.approval_timeout_seconds,
    }


@app.put("/api/v1/safety/policy")
async def update_safety_policy(
    update: SafetyPolicyUpdate,
    _auth: None = Depends(_require_operator),
    _perm: object = Depends(require_permission("policy:write")),
) -> dict[str, Any]:
    policy = SafetyPolicy(
        policy_id="api-configured",
        name="API-configured policy",
        block_on_high=update.block_on_high,
        block_on_critical=update.block_on_critical,
        require_approval_on_high=update.require_approval_on_high,
        require_approval_on_medium=update.require_approval_on_medium,
        approval_timeout_seconds=update.approval_timeout_seconds,
    )
    _safety_engine.update_policy(policy)
    _governance.record_action(
        principal_id="api",
        event_type=AuditEventType.POLICY_CHANGE,
        resource="safety-policy",
        action="update",
        details=update.model_dump(),
    )
    return {"status": "updated", "policy_id": policy.policy_id}


@app.get("/api/v1/safety/blocked")
async def get_blocked_events(
    limit: int = Query(default=50, le=200),
    since_hours: int = Query(default=24),
    _auth: None = Depends(_require_operator),
) -> dict[str, Any]:
    threshold = datetime.now(UTC) - timedelta(hours=since_hours)
    events = [
        event
        for event in get_event_bus().get_recent_events(limit=5000)
        if event.is_blocked and event.timestamp >= threshold
    ][:limit]
    return {
        "blocked_events": [event.model_dump_for_storage() for event in events],
        "total": len(events),
    }


@app.post("/api/v1/safety/check", response_model=SafetyCheckResponse)
async def check_safety_command(
    request: SafetyCheckRequest,
    http_request: Request,
    _auth: None = Depends(_require_api_key_or_operator),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> SafetyCheckResponse:
    """Dry-run a command against the safety policy (authenticated, rate limited).

    The rule-by-rule ``threat_path`` and custom-rule names describe the deployment's
    policy, so they go only to the policy's owner: the self-hosted key holder or the cloud
    operator. A cloud tenant gets the decision and risk level; custom rules are redacted.
    """
    _limiter.check(_rate_limit_key(http_request, "w"), RATE_WRITE, http_request)
    owner = not _CLOUD_MODE or _is_operator_key(x_api_key)
    cmd = request.command.strip()
    if not cmd:
        raise HTTPException(status_code=400, detail="command must not be empty")

    merged_args = dict(request.arguments)
    merged_args["command"] = cmd
    tool_call = ToolCallData(
        tool_name=request.tool_name,
        raw_command=cmd,
        arguments=merged_args,
        affected_resources=request.affected_resources,
    )

    # Use the current policy in an isolated SafetyEngine so test invocations
    # do not mutate global safety counters used by runtime telemetry.
    sim_engine = SafetyEngine(policy=_safety_engine.policy)
    event = AgentEvent(
        session_id="safety-lab",
        agent_id="safety-lab",
        agent_name="Safety Lab",
        framework=AgentFramework.CUSTOM,
        event_type=EventType.TOOL_CALL,
        tool_call=tool_call,
    )
    checked = await sim_engine.check_event(event)
    if checked.safety is None:
        raise HTTPException(status_code=500, detail="safety check failed")

    scorer = RiskScorer(extra_patterns=_safety_engine.policy.custom_patterns)
    full_text = " ".join(
        [
            tool_call.raw_command or "",
            tool_call.tool_name,
            *[str(v) for v in tool_call.arguments.values() if isinstance(v, str)],
        ]
    )
    threat_path: list[ThreatPathNode] = []
    for pattern in scorer._patterns:  # noqa: SLF001
        try:
            if pattern.use_regex:
                matched = bool(re.search(pattern.pattern, full_text, re.IGNORECASE))
            else:
                matched = False
        except re.error:
            matched = False
        threat_path.append(
            ThreatPathNode(
                policy_id=pattern.policy_id,
                reason=pattern.reason,
                risk_level=pattern.risk_level.value,
                block_by_default=pattern.block_by_default,
                matched=matched,
            )
        )

    safety = checked.safety
    reasons, matched = list(safety.reasons), list(safety.matched_policies)
    if not owner:
        custom = {p.policy_id for p in _safety_engine.policy.custom_patterns}
        custom_reasons = {p.reason for p in _safety_engine.policy.custom_patterns}
        matched = [m if m not in custom else "custom-policy" for m in matched]
        reasons = [
            r if r not in custom_reasons else "matched a custom policy rule" for r in reasons
        ]
        threat_path = []
    if safety.blocked:
        decision = "blocked"
    elif safety.requires_approval:
        decision = "requires_approval"
    else:
        decision = "allowed"

    return SafetyCheckResponse(
        command=cmd,
        tool_name=request.tool_name,
        blocked=safety.blocked,
        decision=decision,
        risk_level=safety.risk_level.value,
        risk_score=safety.risk_score,
        reasons=reasons,
        matched_policies=matched,
        requires_approval=safety.requires_approval,
        threat_path=threat_path,
    )


@app.get("/api/v1/dashboard/summary")
async def dashboard_summary(_auth: None = Depends(_require_operator)) -> dict[str, Any]:
    sessions = _collector.list_sessions(limit=200)
    stats = _collector.get_stats()
    return {
        "total_sessions": len(sessions),
        "active_sessions": stats["active_sessions"],
        "failed_sessions": sum(
            1 for session in sessions if session.status == ExecutionStatus.FAILURE
        ),
        "blocked_sessions": sum(
            1 for session in sessions if session.status == ExecutionStatus.BLOCKED
        ),
        "total_tokens": sum(session.total_tokens for session in sessions),
        "estimated_cost_usd": round(sum(session.estimated_cost_usd for session in sessions), 4),
        "safety_stats": _safety_engine.stats(),
        "event_bus_stats": get_event_bus().stats(),
    }


@app.get("/api/v1/dashboard/top")
async def dashboard_top(_auth: None = Depends(_require_operator)) -> dict[str, Any]:
    sessions = _collector.list_sessions(status=ExecutionStatus.RUNNING.value, limit=50)
    top_sessions = []
    now = datetime.now(UTC)
    for s in sessions:
        current_tool = s.metadata.get("current_tool", "idle")

        duration = (now - s.started_at).total_seconds()
        burn_rate = s.total_tokens / duration if duration > 0 else 0

        top_sessions.append(
            {
                "session_id": s.session_id,
                "agent_id": s.agent_id,
                "agent_name": s.agent_name,
                "current_tool": current_tool,
                "token_burn_rate_per_sec": round(burn_rate, 2),
                "total_tokens": s.total_tokens,
            }
        )
    return {"top_sessions": top_sessions}


@app.get("/api/v1/governance/compliance-report")
async def compliance_report(
    _auth: None = Depends(_require_operator),
    format: str = Query("json", alias="format"),
    include_allowed: bool = Query(False),
):
    if format == "csv":
        from fastapi.responses import PlainTextResponse

        csv_content = _compliance_reporter.generate_csv(include_allowed=include_allowed)
        return PlainTextResponse(csv_content, media_type="text/csv")
    return _compliance_reporter.generate().to_dict()


@app.post("/api/v1/entitlement/usage")
async def report_entitlement_usage(
    report: EntitlementUsageReport,
    x_machine_id: str | None = Header(default=None, alias="X-Machine-Id"),
    _auth: None = Depends(_require_api_key),
) -> dict[str, Any]:
    """Record an entitlement usage heartbeat and flag cross-device abuse (#463)."""
    machine_id = report.machine_id or x_machine_id
    if not machine_id:
        raise HTTPException(
            status_code=400, detail="machine_id is required (body or X-Machine-Id header)."
        )
    event = _usage_tracker.record(report.subject, machine_id)
    if event is not None:
        logger.warning("Entitlement abuse: %s on %d devices", event.subject, event.distinct_devices)
        await _alerting.alert_abuse(event)
    return {
        "recorded": True,
        "abuse_detected": event is not None,
        "active_devices": len(_usage_tracker.active_devices(report.subject)),
    }


@app.get("/api/v1/governance/eu-ai-act-report")
async def eu_ai_act_report(
    _auth: None = Depends(_require_operator),
    _ent: object = Depends(require_entitlement("compliance")),
) -> dict[str, Any]:
    """EU AI Act Article 15 conformity export (CMP-004).

    Maps PANOPTIS's safety telemetry to the Article 15 requirements and
    returns the technical documentation plus a conformity assessment as JSON.
    """
    from panoptis.governance.eu_ai_act import (
        DecisionLogEntry,
        EUAIActPackage,
        TechnicalDocumentation,
    )

    safety = _safety_engine.stats()
    policy = _safety_engine.policy
    sessions = _collector.list_sessions(limit=200)
    checked = safety["checked"]

    robustness: list[str] = []
    if checked:
        robustness.append(f"safety_engine_risk_scoring:{checked}_events_checked")
    if safety["blocked"]:
        robustness.append(f"actions_blocked:{safety['blocked']}")
    if policy.block_on_critical:
        robustness.append("block_on_critical")
    if policy.block_on_high:
        robustness.append("block_on_high")

    oversight: list[str] = []
    if policy.block_on_critical:
        oversight.append("critical actions are blocked")
    if policy.require_approval_on_high:
        oversight.append("high-risk actions require human approval")
    if policy.require_approval_on_medium:
        oversight.append("medium-risk actions require human approval")

    doc = TechnicalDocumentation(
        system_name="PANOPTIS-monitored AI system",
        intended_purpose="Observability, safety, and reliability layer for AI agents",
        risk_category="high",
        data_governance={
            "active_policy": policy.name,
            "approval_required_high": str(policy.require_approval_on_high),
        },
        accuracy_metrics={
            "events_checked": float(checked),
            "safety_block_rate": round(safety["blocked"] / checked, 4) if checked else 0.0,
        },
        robustness_evidence=robustness,
        human_oversight_description="; ".join(oversight) or "no oversight gates configured",
        transparency_disclosures=["session_replay", "reasoning_audit_trail"],
    )

    pkg = EUAIActPackage()
    pkg.set_documentation(doc)
    sessions_used = sessions[:50]
    for session in sessions_used:
        pkg.log_decision(
            DecisionLogEntry(
                when=session.started_at,
                decision_id=session.session_id,
                inputs_hash="",
                outputs_hash="",
                confidence=0.0,
                safety_checks_passed=session.status != ExecutionStatus.BLOCKED,
                human_oversight_required=policy.require_approval_on_high,
                explanation=f"session status={session.status.value}",
            )
        )

    return {
        "article": "EU AI Act Article 15",
        "documentation": doc.to_dict(),
        "conformity": pkg.assess().to_dict(),
        "telemetry": {"safety_stats": safety, "sessions_considered": len(sessions_used)},
    }


@app.get("/api/v1/compliance/audit-log")
async def compliance_audit_log_csv(
    _auth: None = Depends(_require_operator),
    format: str = Query("csv", alias="format"),
    include_allowed: bool = Query(False),
):
    from fastapi.responses import PlainTextResponse

    csv_content = _compliance_reporter.generate_csv(include_allowed=include_allowed)
    return PlainTextResponse(csv_content, media_type="text/csv")


@app.post("/api/v1/demo/seed")
async def seed_demo(_auth: None = Depends(_require_operator)) -> dict[str, Any]:
    _seed_demo_data()
    return {"status": "seeded"}


def _sanitize_event(event_dict: dict[str, Any]) -> dict[str, Any]:
    """Escape HTML tags in user-facing preview strings to prevent XSS in the dashboard.

    Creates and returns a new sanitized dictionary to avoid mutating the original input.
    """
    import html

    sanitized = event_dict.copy()

    if "prompt_preview" in sanitized and isinstance(sanitized["prompt_preview"], str):
        sanitized["prompt_preview"] = html.escape(sanitized["prompt_preview"])
    if "planner_output_preview" in sanitized and isinstance(
        sanitized["planner_output_preview"], str
    ):
        sanitized["planner_output_preview"] = html.escape(sanitized["planner_output_preview"])

    if "tool_call" in sanitized and sanitized["tool_call"]:
        tc = sanitized["tool_call"].copy()
        if "raw_command" in tc and isinstance(tc["raw_command"], str):
            tc["raw_command"] = html.escape(tc["raw_command"])
        if "arguments" in tc and isinstance(tc["arguments"], dict):
            tc["arguments"] = {k: html.escape(str(v)) for k, v in tc["arguments"].items()}
        sanitized["tool_call"] = tc

    if "tool_result" in sanitized and sanitized["tool_result"]:
        tr = sanitized["tool_result"].copy()
        if "output" in tr and isinstance(tr["output"], str):
            tr["output"] = html.escape(tr["output"])
        if "error" in tr and isinstance(tr["error"], str):
            tr["error"] = html.escape(tr["error"])
        sanitized["tool_result"] = tr

    return sanitized


@app.websocket("/ws/events")
async def websocket_events(websocket: WebSocket) -> None:
    """Real-time event stream over WebSocket.

    Authentication mirrors the REST layer: clients must supply the
    AGENTWATCH_API_KEY value either in the ``X-Api-Key`` request header or
    as the ``api_key`` query parameter.  When the key is absent or incorrect
    the connection is rejected with WebSocket close code 4001 before any data
    is sent, consistent with HTTP 401 semantics.

    When AGENTWATCH_API_KEY is not configured the guard follows the same
    logic as _require_api_key: open in development, fail-closed in production.
    """
    # Resolve the supplied key from the header or query parameter so browser
    # WebSocket clients (which cannot set arbitrary headers) can pass the key
    # as a URL parameter.
    supplied_key = websocket.headers.get("x-api-key") or websocket.query_params.get("api_key")

    if _IS_PROD and not _API_KEY:
        # Fail-closed: production deployment with no key configured is a
        # misconfiguration; reject all connections.
        logger.error(
            "AGENTWATCH_API_KEY is missing in production environment; "
            "rejecting WebSocket connection"
        )
        await websocket.close(code=4500, reason="Server misconfiguration")
        return

    is_operator = False
    ws_tenant: str | None = None
    if _CLOUD_MODE:
        if _is_operator_key(supplied_key):
            is_operator = True
            # Cloud operator-only connections have no fabricated tenant identity.
            if websocket.headers.get("x-tenant-id"):
                await websocket.close(
                    code=4003,
                    reason="X-Tenant-ID is not permitted for operator-only connections",
                )
                return
        elif _cloud_tenant_of(supplied_key) is None:
            logger.warning("WebSocket connection rejected: invalid or missing tenant key")
            await websocket.close(code=4001, reason="Unauthorized")
            return
    elif (_API_KEY or _tenant_keys()) and not _key_matches(supplied_key):
        logger.warning("WebSocket connection rejected: invalid or missing API key")
        await websocket.close(code=4001, reason="Unauthorized")
        return

    if not (_CLOUD_MODE and is_operator):
        try:
            ws_tenant = _tenancy.resolve(
                cloud_mode=_CLOUD_MODE,
                api_key=supplied_key,
                tenant_header=websocket.headers.get("x-tenant-id"),
                tenant_keys=_tenant_keys(),
                cloud_lookup=_cloud_tenant_of,
            ).tenant_id
        except _tenancy.TenancyError as exc:
            await websocket.close(code=4003 if exc.status == 403 else 4001, reason=exc.detail[:120])
            return
        if not _CLOUD_MODE and _API_KEY and supplied_key:
            is_operator = hmac.compare_digest(
                supplied_key.encode("utf-8"), _API_KEY.encode("utf-8")
            )
    # Tenant-scoped deployments deliver only the connection's tenant's events.
    scoped = _CLOUD_MODE or bool(_tenant_keys())

    await websocket.accept()
    global _main_loop
    if _main_loop is None:
        _main_loop = asyncio.get_running_loop()
    _ws_clients.append(websocket)
    control_client = _ControlWSClient(
        websocket=websocket,
        tenant_id=ws_tenant,
        scoped=scoped,
        is_operator=is_operator,
    )
    with _control_ws_lock:
        _control_ws_clients.append(control_client)
    bus = get_event_bus()

    async def forward(event: AgentEvent) -> None:
        if scoped and (ws_tenant is None or _owner(event.metadata) != ws_tenant):
            return
        payload = _sanitize_event(event.model_dump_for_storage())
        async with control_client.send_lock:
            try:
                await websocket.send_json(payload)
            except Exception:
                logger.debug("WebSocket client send failed", exc_info=True)

    handler_id = bus.subscribe_fn(forward, handler_id=f"ws-{id(websocket)}")
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        bus.unsubscribe(handler_id)
        if websocket in _ws_clients:
            _ws_clients.remove(websocket)
        with _control_ws_lock:
            if control_client in _control_ws_clients:
                _control_ws_clients.remove(control_client)


# ─────────────────────────────────────────────
# Tenant management endpoints (Cloud mode)
# ─────────────────────────────────────────────


@app.post("/api/v1/tenants")
async def create_tenant(
    name: str = Query(...),
    plan: str = Query("free"),
    _auth: None = Depends(_require_operator),
) -> dict[str, Any]:
    store = get_tenant_store()
    try:
        tenant_plan = TenantPlan(plan)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid plan: {plan}")
    tenant = store.create_tenant(name=name, plan=tenant_plan)
    return tenant.to_dict()


@app.get("/api/v1/tenants")
async def list_tenants(_auth: None = Depends(_require_operator)) -> dict[str, Any]:
    store = get_tenant_store()
    tenants = store.list_tenants()
    return {"tenants": [t.to_dict() for t in tenants]}


@app.get("/api/v1/tenants/{tenant_id}")
async def get_tenant(
    tenant_id: str,
    _auth: None = Depends(_require_api_key),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    if _CLOUD_MODE and _cloud_tenant_of(x_api_key) != tenant_id:
        _require_operator(x_api_key)  # another tenant's record: operators only
    store = get_tenant_store()
    tenant = store.get_tenant(tenant_id)
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")
    return tenant.to_dict()


@app.post("/api/v1/tenants/{tenant_id}/api-keys")
async def create_api_key(
    tenant_id: str,
    name: str = Query(""),
    _tenant: str = Depends(_require_tenant_ownership),
) -> dict[str, Any]:
    store = get_tenant_store()
    tenant = store.get_tenant(tenant_id)
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")
    api_key, raw_key = store.create_api_key(tenant_id=tenant_id, name=name)
    return {
        **api_key.to_dict(),
        "key": raw_key,
        "message": "Store this key securely — it will not be shown again.",
    }


@app.get("/api/v1/tenants/{tenant_id}/api-keys")
async def list_api_keys(
    tenant_id: str,
    _tenant: str = Depends(_require_tenant_ownership),
) -> dict[str, Any]:
    store = get_tenant_store()
    keys = store.list_api_keys(tenant_id)
    return {"api_keys": [k.to_dict() for k in keys]}


@app.delete("/api/v1/tenants/{tenant_id}/api-keys/{key_id}")
async def revoke_api_key(
    tenant_id: str,
    key_id: str,
    _tenant: str = Depends(_require_tenant_ownership),
) -> dict[str, Any]:
    store = get_tenant_store()
    ok = store.revoke_api_key(key_id, tenant_id=tenant_id)
    if not ok:
        raise HTTPException(status_code=404, detail="API key not found")
    return {"revoked": True}


@app.get("/api/v1/tenants/{tenant_id}/usage")
async def get_usage(
    tenant_id: str,
    period: str | None = Query(None),
    _tenant: str = Depends(_require_tenant_ownership),
) -> dict[str, Any]:
    store = get_tenant_store()
    usage = store.get_usage(tenant_id, period=period)
    if not usage:
        return {"usage": None, "message": "No usage data for this period"}
    return {"usage": usage.to_dict()}


@app.get("/api/v1/ingestion/metrics")
async def ingestion_metrics(
    tenant_id: str | None = Query(None),
    _auth: None = Depends(_require_operator),
) -> dict[str, Any]:
    # Ingestion metrics are available when the pipeline is running
    return {"message": "Ingestion metrics endpoint — attach TenantIngestionPipeline for live data"}


# ─── GDPR right-to-erasure (CMP-002) ──────────────────────────────────

# AGENTWATCH_ERASURE_SECRET must be configured at process startup. Receipts need
# to remain verifiable across restarts and deployments, so we resolve the
# secret lazily on first use (rather than at module import) so that import-time
# test harnesses that don't exercise the gdpr endpoint can still run.
_SESSION_ERASURE_SECRET: bytes | None = None
_ERASURE_SECRET_RESOLVED: bool = False


def _get_erasure_secret() -> bytes:
    """Resolve the HMAC signing secret for erasure receipts.

    Reads ``AGENTWATCH_ERASURE_SECRET`` from the environment on first access
    and caches the result for the process lifetime. Raises ``RuntimeError``
    if the secret is unset or empty so misconfiguration surfaces at the
    actual GDPR-endpoint call rather than at server import time.
    """
    global _SESSION_ERASURE_SECRET, _ERASURE_SECRET_RESOLVED
    if not _ERASURE_SECRET_RESOLVED:
        _SESSION_ERASURE_SECRET = os.getenv("AGENTWATCH_ERASURE_SECRET", "").encode()
        _ERASURE_SECRET_RESOLVED = True
    if not _SESSION_ERASURE_SECRET:
        raise RuntimeError(
            "AGENTWATCH_ERASURE_SECRET environment variable must be set to a "
            "non-empty value before the API server can accept GDPR erasure requests. "
            "Receipt signatures cannot be deterministic without it."
        )
    return _SESSION_ERASURE_SECRET


class _SessionErasureTarget:
    """ErasureTarget for agent session and event records in the SQLAlchemy repository.

    The repository is injected per-operation so each ``count`` / ``erase`` pair
    runs inside its own transactional scope.  This follows the same pattern as
    ``_pg_write_session`` and ``_pg_write_event``.

    ``tenant_id`` is bound at construction time so EVERY query in this target
    is filtered by the caller's tenant in cloud deployments, preventing
    caller-supplied identifiers from triggering an unintentional global wipe.
    """

    name = "sessions_and_events"

    def __init__(self, tenant_id: str | None = None) -> None:
        if _db_session_factory is None:
            raise RuntimeError(
                "Database session factory is not initialised; "
                "panoptis.api.server._db_session_factory must be wired "
                "before the /api/v1/gdpr/erase endpoint accepts traffic."
            )
        if not _CLOUD_MODE and tenant_id is not None and not _tenant_keys():
            raise RuntimeError(
                "Tenant filtering requested but server is in legacy mode "
                "(_CLOUD_MODE=False) without tenant keys. Reject the request rather than "
                "silently scoping to a tenant the rows are not tagged with."
            )
        self._tenant_id = tenant_id

    def _where(self, scope: ErasureScope, identifier: str) -> dict[str, str] | None:
        """The rows this request may touch, or None when it names nothing the caller owns."""
        if scope == ErasureScope.TENANT_ID:
            # naming another tenant must match nothing, not quietly erase the caller's own rows
            if self._tenant_id is not None and identifier != self._tenant_id:
                return None
            return {"tenant_id": identifier}
        column = {
            ErasureScope.SESSION_ID: "session_id",
            ErasureScope.AGENT_ID: "agent_id",
            ErasureScope.USER_ID: "user_id",
        }.get(scope)
        if column is None:
            return None
        where = {column: identifier}
        if self._tenant_id is not None:
            where["tenant_id"] = self._tenant_id
        return where

    async def count_matching(self, identifier: str, scope: ErasureScope) -> int:
        try:
            async with _db_session_factory() as db:
                repo = Repository(db)
                where = self._where(scope, identifier)
                if where is None:
                    return 0
                sessions = await repo.count_sessions(where)
                if scope == ErasureScope.SESSION_ID:
                    return sessions
                events = await repo.count_events(where)
                return sessions + events
        except Exception as exc:  # noqa: BLE001 — surfaced via ErasureTargetResult
            raise RuntimeError(f"sessions_and_events.count_matching failed: {exc}") from exc

    async def erase_matching(self, identifier: str, scope: ErasureScope) -> int:
        try:
            async with _db_session_factory() as db:
                repo = Repository(db)
                erased = 0
                where = self._where(scope, identifier)
                if where is None:
                    return 0
                # Every scope erases through Repository.erase_session, whose DELETEs carry
                # the tenant constraint themselves (no fetch-then-delete window).
                if scope == ErasureScope.SESSION_ID:
                    session_ids = [identifier]
                else:
                    session_ids = await repo.get_session_ids(where)
                for sid in session_ids:
                    erased += await repo.erase_session(sid, tenant_id=self._tenant_id)
                if scope != ErasureScope.SESSION_ID and "user_id" not in where:
                    # an agent's events can sit in a session that belongs to another agent
                    erased += await repo.erase_events(where)
                await db.commit()
                return erased
        except Exception as exc:  # noqa: BLE001 — surfaced via ErasureTargetResult
            raise RuntimeError(f"sessions_and_events.erase_matching failed: {exc}") from exc


class _TraceCacheErasureTarget:
    """ErasureTarget for the API's in-memory trace collector (and its persisted trace files).

    Without it an erased session stayed readable through the v1 session routes, which are
    served from this cache. Only the caller's tenant's sessions are ever considered.
    """

    name = "trace_cache"

    def __init__(self, tenant_id: str) -> None:
        self._tenant_id = tenant_id

    def _matching(self, identifier: str, scope: ErasureScope) -> list[str]:
        if scope == ErasureScope.TENANT_ID and identifier != self._tenant_id:
            return []
        out = []
        for sess in _collector.list_sessions(limit=1_000_000):
            if _owner(sess.metadata) != self._tenant_id:
                continue
            if (
                (scope == ErasureScope.SESSION_ID and sess.session_id == identifier)
                or (scope == ErasureScope.AGENT_ID and sess.agent_id == identifier)
                or (
                    scope == ErasureScope.USER_ID
                    and str(sess.metadata.get("user_id")) == identifier
                )
                or scope == ErasureScope.TENANT_ID
            ):
                out.append(sess.session_id)
        return out

    async def count_matching(self, identifier: str, scope: ErasureScope) -> int:
        return len(self._matching(identifier, scope))

    async def erase_matching(self, identifier: str, scope: ErasureScope) -> int:
        ids = self._matching(identifier, scope)
        if ids:
            await _collector.prune(ids)
        return len(ids)


class _RuntimeStateErasureTarget:
    """ErasureTarget for what this process keeps per session: cost budgets and checkpoints.

    It runs before the other targets, because the rows and traces it reads to find the
    subject's sessions are what they delete. Only the caller's tenant is ever touched.
    """

    name = "runtime_state"

    def __init__(self, tenant_id: str, sql_tenant: str | None) -> None:
        self._tenant_id = tenant_id
        self._sql_tenant = sql_tenant

    async def _sessions(self, identifier: str, scope: ErasureScope) -> tuple[set[str], str | None]:
        """The subject's sessions, and why the database could not add to them, if it could not."""
        tenant = self._tenant_id
        if scope == ErasureScope.TENANT_ID and identifier != tenant:
            return set(), None
        ids = set(_TraceCacheErasureTarget(tenant)._matching(identifier, scope))  # noqa: SLF001
        held = set(_cost_tracker.sessions_of(tenant)) | _rollback_engine.sessions_of(tenant)
        if scope == ErasureScope.TENANT_ID:
            ids |= held
        elif scope == ErasureScope.SESSION_ID and identifier in held:
            ids.add(identifier)
        if _db_session_factory is None:
            return ids, None
        try:
            sql = _SessionErasureTarget(tenant_id=self._sql_tenant)
            where = sql._where(scope, identifier)  # noqa: SLF001
            if where is not None:
                async with _db_session_factory() as db:
                    ids |= set(await Repository(db).get_session_ids(where))
        except Exception as exc:  # noqa: BLE001 — surfaced via ErasureTargetResult
            return ids, f"could not list the subject's sessions: {type(exc).__name__}"
        return ids, None

    async def _checkpoint_files(self, ids: set[str]) -> int:
        return await _rollback_engine.prune_checkpoints(
            sorted(ids), dry_run=True, tenant_id=self._tenant_id
        )

    async def count_matching(self, identifier: str, scope: ErasureScope) -> int:
        ids, _ = await self._sessions(identifier, scope)
        return _cost_tracker.count(ids, self._tenant_id) + await self._checkpoint_files(ids)

    async def erase_matching(self, identifier: str, scope: ErasureScope) -> int:
        ids, problem = await self._sessions(identifier, scope)
        erased = _cost_tracker.forget(ids, self._tenant_id)
        erased += await _rollback_engine.prune_checkpoints(sorted(ids), tenant_id=self._tenant_id)
        left = await self._checkpoint_files(ids)  # a failed delete is only logged by the engine
        if left:
            problem = f"{left} checkpoint file(s) could not be deleted"
        unattributed = _rollback_engine.unattributed(sorted(ids))
        if unattributed:  # they belong to default, so this tenant may not delete them
            problem = f"{unattributed} checkpoint(s) with no tenant were left in place"
        if problem:
            raise PartialErasureError(problem, erased)
        return erased


class _MemoryErasureTarget:
    """ErasureTarget for the memory engines of this process (``panoptis.memory``).

    Each MemoryEngine registers its store under its tenant; this target counts and deletes
    the entries matching the identifier exactly, in the caller's tenant only. It is
    registered only when a memory store exists in the process (otherwise there are no
    memory records to erase here); a failing store is reported as a failed target.
    """

    name = "memory"

    def __init__(self, tenant_id: str) -> None:
        self._tenant_id = tenant_id

    def _scope(self, identifier: str, scope: ErasureScope) -> str | None:
        if scope == ErasureScope.TENANT_ID and identifier != self._tenant_id:
            return None  # a tenant can only erase itself
        return scope.value

    async def count_matching(self, identifier: str, scope: ErasureScope) -> int:
        from panoptis.memory.governance import list_memory_entries

        s = self._scope(identifier, scope)
        if s is None:
            return 0
        return len(await list_memory_entries(identifier, scope=s, tenant_id=self._tenant_id))

    async def erase_matching(self, identifier: str, scope: ErasureScope) -> int:
        from panoptis.memory.governance import drop_memory_entries

        s = self._scope(identifier, scope)
        if s is None:
            return 0
        return await drop_memory_entries(identifier, scope=s, tenant_id=self._tenant_id)


_ERASURE_DELETE_BATCH = 1_000


class _PersistedMemoryErasureTarget:
    """ErasureTarget for the SQL ``memory_entries`` table, in the caller's tenant only."""

    name = "persisted_memory"

    def __init__(self, tenant_id: str | None = None) -> None:
        self._tenant_id = tenant_id

    async def _matching(self, db: Any, identifier: str, scope: ErasureScope) -> list[str]:
        from sqlalchemy import select

        from panoptis.core.models import MemoryEntryRecord as Entry

        if scope == ErasureScope.TENANT_ID and self._tenant_id not in (None, identifier):
            return []  # a tenant can only erase itself
        q = select(Entry.entry_id, Entry.entry_metadata)
        if self._tenant_id is not None:
            q = q.where(Entry.tenant_id == self._tenant_id)
        if scope == ErasureScope.AGENT_ID:
            q = q.where(Entry.agent_id == identifier)
        elif scope == ErasureScope.SESSION_ID:
            q = q.where(Entry.session_id == identifier)
        elif scope == ErasureScope.TENANT_ID:
            q = q.where(Entry.tenant_id == identifier)
        rows = (await db.execute(q)).all()
        if scope == ErasureScope.USER_ID:
            rows = [r for r in rows if str((r[1] or {}).get("user_id")) == identifier]
        return [r[0] for r in rows]

    async def count_matching(self, identifier: str, scope: ErasureScope) -> int:
        async with _db_session_factory() as db:
            return len(await self._matching(db, identifier, scope))

    async def erase_matching(self, identifier: str, scope: ErasureScope) -> int:
        from sqlalchemy import delete

        from panoptis.core.models import MemoryEntryRecord as Entry

        async with _db_session_factory() as db:
            ids = await self._matching(db, identifier, scope)
            if ids:
                # one transaction, batched: a subject can exceed the driver's parameter limit
                for start in range(0, len(ids), _ERASURE_DELETE_BATCH):
                    batch = ids[start : start + _ERASURE_DELETE_BATCH]
                    await db.execute(delete(Entry).where(Entry.entry_id.in_(batch)))
                await db.commit()
            return len(ids)


# What POST /api/v1/gdpr/erase can never reach, stated on every receipt.
_ERASURE_NEVER_REACHES = (
    "memory stores in other processes",
    "traces, cost budgets and checkpoints held by other API processes",
    "git branches created for checkpoints",
    "the operator's in-memory buffer of recent events",
    "the governance audit log, which can name a session",
    "evidence ledger (use POST /api/v3/evidence/erase)",
    "backups, exports and copies held outside this deployment",
)


async def _build_erasure_service(
    tenant_id: str | None = None,
    cache_tenant: str | None = None,
) -> CrossSessionErasureService:
    targets: list = [_TraceCacheErasureTarget(cache_tenant or tenant_id or _tenancy.DEFAULT_TENANT)]
    not_reached = list(_ERASURE_NEVER_REACHES)
    if _db_session_factory is not None and (_CLOUD_MODE or _tenant_keys()):
        not_reached.append("database rows stored before rows carried a tenant")
    if _db_session_factory is not None:
        targets.append(_SessionErasureTarget(tenant_id=tenant_id))
        targets.append(_PersistedMemoryErasureTarget(tenant_id=tenant_id))
    else:
        not_reached.append("database: none configured")
        logger.warning(
            "Database session factory is not initialised; portability-and-events target omitted from erasure service."
        )
    from panoptis.memory.governance import memory_stores_registered

    if memory_stores_registered():
        targets.append(_MemoryErasureTarget(cache_tenant or tenant_id or _tenancy.DEFAULT_TENANT))
    else:
        not_reached.append("in-process memory: no store registered in this process")
    if len(targets) == 1:
        logger.warning("Only the in-memory trace cache can be erased: no database is configured")
    if not targets:
        raise RuntimeError(
            "No erasure targets are available; refusing to sign a receipt for a "
            "silent no-op erasure. Configure at least one backend before exposing "
            "the /api/v1/gdpr/erase endpoint."
        )
    targets.insert(
        0,
        _RuntimeStateErasureTarget(cache_tenant or tenant_id or _tenancy.DEFAULT_TENANT, tenant_id),
    )
    return CrossSessionErasureService(
        targets=targets,
        signing_secret=_get_erasure_secret(),
        not_reached=not_reached,
    )


@app.post(
    "/api/v1/gdpr/erase",
    response_model=ErasureReceipt,
    responses={
        207: {"model": ErasureReceipt, "description": "Multi-Status — partial failure"},
    },
)
async def gdpr_erase(
    request: ErasureRequest,
    response: Response,
    tenant_id: str | None = Depends(_require_tenant_context),
    principal_tenant: str = Depends(_request_tenant),
) -> ErasureReceipt:
    """Execute a right-to-erasure (right-to-be-forgotten) action on the registered
    targets for the given identifier. The receipt names what was and was not reached.

    The response is an HMAC-SHA256 signed erasure receipt suitable for
    compliance audit trails. If any registered target reports an error the
    endpoint responds with HTTP 207 (Multi-Status) so callers can distinguish
    a clean no-op from a partially-failed erasure; the response body in both
    200 and 207 cases is the signed ``ErasureReceipt`` itself.
    """
    if tenant_id is None and _tenant_keys():
        # self-hosted with tenant keys: the SQL target must not reach other tenants' rows
        tenant_id = principal_tenant
    service = await _build_erasure_service(tenant_id=tenant_id, cache_tenant=principal_tenant)
    receipt = await service.erase(request)
    if receipt.failure_count:
        response.status_code = status.HTTP_207_MULTI_STATUS
    return receipt


# ── Local mode (`panoptis up`) ─────────────────────────────────────────────────────────
# Only a server started by `panoptis up` (PANOPTIS_LOCAL_UI=1) has these. The dashboard
# signs itself in through /api/local/session, which answers loopback clients that used a
# loopback host name only, and the static dashboard is served on the same origin. This
# block stays last: the static mount at "/" would otherwise shadow routes defined after it.
def _local_mode() -> bool:
    return os.environ.get("PANOPTIS_LOCAL_UI") == "1" and not _IS_PROD and not _CLOUD_MODE


if _local_mode():
    from fastapi.staticfiles import StaticFiles

    from panoptis import local as _local

    @app.get("/api/local/session", include_in_schema=False)
    async def _local_session(request: Request) -> JSONResponse:
        client = request.client.host if request.client else None
        site = request.headers.get("sec-fetch-site")
        if not _local.is_loopback_request(client, request.headers.get("host")) or (
            site not in (None, "same-origin", "none")
        ):
            raise HTTPException(status_code=404, detail="Not Found")
        body = _local.local_session(_local.load_or_create_profile())
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    class _DashboardFiles(StaticFiles):
        async def get_response(self, path: str, scope: Any) -> Response:
            res = await super().get_response(path, scope)
            res.headers.setdefault("X-Frame-Options", "DENY")
            res.headers.setdefault("X-Content-Type-Options", "nosniff")
            res.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
            return res

    _dash = _local.dashboard_dir()
    if _dash is not None:
        app.mount("/", _DashboardFiles(directory=str(_dash), html=True), name="dashboard")
    else:
        logger.warning(
            "local mode: no dashboard build found (panoptis/_dashboard); the API runs without it"
        )


def create_app() -> FastAPI:
    return app


if __name__ == "__main__":
    import uvicorn

    from panoptis.api.limits import ws_max_bytes

    uvicorn.run(app, host="0.0." + "0.0", port=8000, log_level="info", ws_max_size=ws_max_bytes())
