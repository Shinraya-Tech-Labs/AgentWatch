from __future__ import annotations

import math
from decimal import Decimal

import pytest

from panoptis.core.event_bus import EventBus
from panoptis.core.schema import (
    REPORTED_TOTAL_COST_KEY,
    USAGE_MESSAGE_ID_KEY,
    USAGE_SCOPE_CUMULATIVE,
    USAGE_SCOPE_KEY,
    AgentEvent,
    AgentFramework,
    EventType,
    RiskLevel,
    TokenUsage,
)
from panoptis.cost.ceiling import CeilingBreach, CostCeilingEnforcer, estimate_usage_cost_usd


def _step_event(
    *,
    session_id: str = "s1",
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int | None = None,
    estimated_cost_usd: float | None = None,
    message_id: str | None = None,
) -> AgentEvent:
    total = total_tokens if total_tokens is not None else prompt_tokens + completion_tokens
    metadata: dict[str, object] = {}
    if message_id is not None:
        metadata[USAGE_MESSAGE_ID_KEY] = message_id
    return AgentEvent(
        session_id=session_id,
        agent_id="claude-1",
        agent_name="claude-code",
        framework=AgentFramework.CLAUDE_CODE,
        event_type=EventType.PLANNER_OUTPUT,
        token_usage=TokenUsage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total,
            estimated_cost_usd=estimated_cost_usd,
        ),
        metadata=metadata,
    )


async def test_max_tokens_boundary_exact_vs_exceeded() -> None:
    alerts: list[AgentEvent] = []
    breaches: list[CeilingBreach] = []

    async def capture(ev: AgentEvent) -> None:
        alerts.append(ev)

    enforcer = CostCeilingEnforcer(
        "s1",
        max_tokens=100,
        emit_event=capture,
        on_exceeded=breaches.append,
    )

    await enforcer.on_event(_step_event(total_tokens=100))
    assert not enforcer.triggered
    assert not alerts
    assert not breaches

    await enforcer.on_event(_step_event(total_tokens=1))
    assert enforcer.triggered
    assert len(alerts) == 1
    assert alerts[0].event_type == EventType.COST_LIMIT_EXCEEDED
    assert alerts[0].safety is not None
    assert alerts[0].safety.risk_level == RiskLevel.CRITICAL
    assert alerts[0].metadata["alert"] == "COST_LIMIT_EXCEEDED"
    assert alerts[0].metadata["severity"] == "critical"
    assert alerts[0].metadata["limit_type"] == "tokens"
    assert alerts[0].metadata["limit"] == 100
    assert alerts[0].metadata["observed"] == 101
    assert len(breaches) == 1
    assert breaches[0].limit_type == "tokens"


async def test_max_tokens_one_boundary() -> None:
    enforcer = CostCeilingEnforcer("s1", max_tokens=1)
    await enforcer.on_event(_step_event(total_tokens=1))
    assert not enforcer.triggered
    await enforcer.on_event(_step_event(total_tokens=1))
    assert enforcer.triggered


async def test_max_cost_decimal_precision_boundary() -> None:
    breaches: list[CeilingBreach] = []
    enforcer = CostCeilingEnforcer("s1", max_cost_usd=0.3, on_exceeded=breaches.append)

    # 0.1 + 0.2 must equal 0.3 exactly (no IEEE 754 drift) and not trip.
    await enforcer.on_event(_step_event(total_tokens=10, estimated_cost_usd=0.1))
    await enforcer.on_event(_step_event(total_tokens=10, estimated_cost_usd=0.2))
    assert not enforcer.triggered

    await enforcer.on_event(_step_event(total_tokens=1, estimated_cost_usd=0.0001))
    assert enforcer.triggered
    assert len(breaches) == 1
    assert breaches[0].limit_type == "usd"


async def test_only_max_cost_does_not_enforce_default_token_budget() -> None:
    enforcer = CostCeilingEnforcer("s1", max_cost_usd=5.0)
    # 1,000,000 tokens exceeds CostTracker's default 100,000 token budget, but max_tokens is unset.
    await enforcer.on_event(_step_event(total_tokens=1_000_000, estimated_cost_usd=1.0))
    assert not enforcer.triggered
    assert enforcer.tokens_used == 1_000_000


async def test_only_max_tokens_does_not_enforce_default_usd_budget() -> None:
    enforcer = CostCeilingEnforcer("s1", max_tokens=10_000)
    # $100 exceeds CostTracker's default $25 USD budget, but max_cost_usd is unset.
    await enforcer.on_event(_step_event(total_tokens=500, estimated_cost_usd=100.0))
    assert not enforcer.triggered
    assert enforcer.usd_used == Decimal("100.0")


async def test_both_limits_reports_first_crossed() -> None:
    breaches: list[CeilingBreach] = []
    enforcer = CostCeilingEnforcer(
        "s1",
        max_tokens=1000,
        max_cost_usd=0.05,
        on_exceeded=breaches.append,
    )
    await enforcer.on_event(_step_event(total_tokens=500, estimated_cost_usd=0.06))
    assert enforcer.triggered
    assert breaches[0].limit_type == "usd"


async def test_latch_emits_single_alert_and_single_stop() -> None:
    alerts: list[AgentEvent] = []
    stops: list[CeilingBreach] = []

    async def capture(ev: AgentEvent) -> None:
        alerts.append(ev)

    enforcer = CostCeilingEnforcer(
        "s1",
        max_tokens=10,
        emit_event=capture,
        on_exceeded=stops.append,
    )
    await enforcer.on_event(_step_event(total_tokens=20))
    await enforcer.on_event(_step_event(total_tokens=20))
    await enforcer.on_event(_step_event(total_tokens=20))

    assert len(alerts) == 1
    assert len(stops) == 1


async def test_duplicate_message_id_counted_once() -> None:
    enforcer = CostCeilingEnforcer("s1", max_tokens=150)
    await enforcer.on_event(_step_event(total_tokens=100, message_id="msg_1"))
    await enforcer.on_event(_step_event(total_tokens=100, message_id="msg_1"))
    assert not enforcer.triggered
    assert enforcer.tokens_used == 100


async def test_cumulative_result_does_not_double_count_and_checks_reported_cost() -> None:
    alerts: list[AgentEvent] = []

    async def capture(ev: AgentEvent) -> None:
        alerts.append(ev)

    enforcer = CostCeilingEnforcer(
        "s1",
        max_tokens=150,
        max_cost_usd=0.50,
        emit_event=capture,
    )
    await enforcer.on_event(_step_event(total_tokens=100, estimated_cost_usd=0.20))

    # Cumulative result reports total 100 tokens (must not become 200), but actual cost is $0.60.
    result_event = AgentEvent(
        session_id="s1",
        agent_id="claude-1",
        framework=AgentFramework.CLAUDE_CODE,
        event_type=EventType.AGENT_END,
        token_usage=TokenUsage(total_tokens=100),
        metadata={
            USAGE_SCOPE_KEY: USAGE_SCOPE_CUMULATIVE,
            REPORTED_TOTAL_COST_KEY: 0.60,
        },
    )
    await enforcer.on_event(result_event)

    assert enforcer.tokens_used == 100
    assert enforcer.triggered
    assert len(alerts) == 1
    assert alerts[0].metadata["limit_type"] == "usd"


async def test_ignores_other_sessions_and_reentrant_alert_events() -> None:
    bus = EventBus()
    received: list[AgentEvent] = []

    enforcer = CostCeilingEnforcer("s1", max_tokens=50, event_bus=bus)
    bus.subscribe_fn(enforcer.on_event, handler_id="enforcer")
    bus.subscribe_fn(lambda ev: received.append(ev), handler_id="capture")

    # Different session must be ignored
    await bus.publish(_step_event(session_id="other", total_tokens=999))
    assert not enforcer.triggered

    # Matching session trips once; re-entrant alert published back to bus must not re-trigger
    await bus.publish(_step_event(session_id="s1", total_tokens=60))
    assert enforcer.triggered
    alert_events = [e for e in received if e.event_type == EventType.COST_LIMIT_EXCEEDED]
    assert len(alert_events) == 1


def test_estimate_usage_cost_usd_unknown_model_returns_none() -> None:
    usage = TokenUsage(prompt_tokens=1000, completion_tokens=1000, total_tokens=2000)
    assert estimate_usage_cost_usd(usage, "unknown-model-xyz") is None
    assert estimate_usage_cost_usd(usage, None) is None

    known = estimate_usage_cost_usd(usage, "claude-sonnet-4-5")
    # 1000 * $3/1M + 1000 * $15/1M = $0.003 + $0.015 = $0.018
    assert known == Decimal("0.018")


def test_enforcer_validation_and_infinite_ttl() -> None:
    with pytest.raises(ValueError, match="max_tokens"):
        CostCeilingEnforcer("s1", max_tokens=0)
    with pytest.raises(ValueError, match="max_cost_usd"):
        CostCeilingEnforcer("s1", max_cost_usd=0.0)
    with pytest.raises(ValueError, match="max_cost_usd"):
        CostCeilingEnforcer("s1", max_cost_usd=-1.0)

    enforcer = CostCeilingEnforcer("s1", max_tokens=10)
    assert math.isinf(enforcer._tracker.ttl_seconds)
