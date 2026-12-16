"""Pre-flight token and USD cost ceiling enforcer for CLI watch sessions."""

from __future__ import annotations

import inspect
import sys
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from panoptis.core.event_bus import EventBus
from panoptis.core.schema import (
    REPORTED_TOTAL_COST_KEY,
    USAGE_MESSAGE_ID_KEY,
    USAGE_SCOPE_CUMULATIVE,
    USAGE_SCOPE_KEY,
    AgentEvent,
    EventType,
    ExecutionStatus,
    RiskLevel,
    SafetyCheckData,
    TokenUsage,
)
from panoptis.cost.comparator import DEFAULT_PRICING
from panoptis.cost.tracker import CostTracker

StopCallback = Callable[["CeilingBreach"], None | Coroutine[Any, Any, None]]
EmitCallback = Callable[[AgentEvent], Coroutine[Any, Any, None]]


@dataclass(frozen=True)
class CeilingBreach:
    """Details of a cost or token ceiling breach."""

    limit_type: str  # "tokens" or "usd"
    limit: int | Decimal
    observed: int | Decimal
    tokens_used: int
    usd_used: Decimal
    reason: str


def estimate_usage_cost_usd(
    usage: TokenUsage,
    model: str | None,
    *,
    pricing: dict[str, tuple[float, float]] | None = None,
) -> Decimal | None:
    """Return USD cost for a single ``TokenUsage`` record.

    Prefers ``usage.estimated_cost_usd`` when already populated. Otherwise computes
    an estimate from the exact ``model`` key in ``DEFAULT_PRICING`` (or ``pricing``).
    Returns ``None`` if no pricing entry matches; never invents rates.
    """
    if usage.estimated_cost_usd is not None:
        return Decimal(str(usage.estimated_cost_usd))
    if not model:
        return None
    table = pricing if pricing is not None else DEFAULT_PRICING
    rates = table.get(model)
    if rates is None:
        return None
    in_rate, out_rate = rates
    in_cost = (Decimal(usage.prompt_tokens) * Decimal(str(in_rate))) / Decimal(1_000_000)
    out_cost = (Decimal(usage.completion_tokens) * Decimal(str(out_rate))) / Decimal(1_000_000)
    return in_cost + out_cost


class CostCeilingEnforcer:
    """Enforces per-session ``--max-tokens`` and ``--max-cost`` ceilings.

    Reuses :class:`~panoptis.cost.tracker.CostTracker` as the accumulator while
    keeping configured ceilings independent of ``CostTracker``'s built-in defaults.
    """

    def __init__(
        self,
        session_id: str,
        *,
        max_tokens: int | None = None,
        max_cost_usd: float | Decimal | None = None,
        model: str | None = None,
        event_bus: EventBus | None = None,
        emit_event: EmitCallback | None = None,
        on_exceeded: StopCallback | None = None,
        pricing: dict[str, tuple[float, float]] | None = None,
    ) -> None:
        if max_tokens is not None and max_tokens <= 0:
            raise ValueError("max_tokens must be a positive integer")
        if max_cost_usd is not None and Decimal(str(max_cost_usd)) <= 0:
            raise ValueError("max_cost_usd must be greater than 0")

        self.session_id = session_id
        self._max_tokens = max_tokens
        self._max_cost: Decimal | None = (
            Decimal(str(max_cost_usd)) if max_cost_usd is not None else None
        )
        self._model = model
        self._bus = event_bus
        self._emit_event = emit_event
        self._on_exceeded = on_exceeded
        self._pricing = pricing

        # Use a dedicated, TTL-free CostTracker whose unselected dimension is
        # effectively unbounded so setting one CLI flag never trips the other's default.
        self._tracker = CostTracker(
            default_token_budget=max_tokens if max_tokens is not None else sys.maxsize,
            default_usd_budget=(
                self._max_cost if self._max_cost is not None else Decimal("Infinity")
            ),
            ttl_seconds=float("inf"),
        )
        self._tracker.configure_session(
            session_id,
            token_budget=max_tokens if max_tokens is not None else sys.maxsize,
            usd_budget=self._max_cost if self._max_cost is not None else Decimal("Infinity"),
        )

        self._seen_message_ids: set[str] = set()
        self._triggered = False
        self._breach: CeilingBreach | None = None
        self._reported_tokens: int = 0
        self._reported_cost: Decimal | None = None

    @property
    def triggered(self) -> bool:
        return self._triggered

    @property
    def breach(self) -> CeilingBreach | None:
        return self._breach

    @property
    def tokens_used(self) -> int:
        budget = self._tracker.get_session(self.session_id)
        tracked = budget.tokens_used if budget is not None else 0
        return max(tracked, self._reported_tokens)

    @property
    def usd_used(self) -> Decimal:
        budget = self._tracker.get_session(self.session_id)
        tracked = budget.usd_used if budget is not None else Decimal("0.0")
        if self._reported_cost is not None:
            return max(tracked, self._reported_cost)
        return tracked

    async def on_event(self, event: AgentEvent) -> None:
        """Process a single event from the EventBus and enforce ceilings."""
        if self._triggered:
            return
        if event.session_id != self.session_id:
            return
        if event.event_type == EventType.COST_LIMIT_EXCEEDED:
            return

        metadata = event.metadata or {}
        is_cumulative = metadata.get(USAGE_SCOPE_KEY) == USAGE_SCOPE_CUMULATIVE

        if is_cumulative:
            await self._handle_cumulative_event(event, metadata)
            return

        if event.token_usage is None:
            return

        msg_id = metadata.get(USAGE_MESSAGE_ID_KEY)
        if isinstance(msg_id, str) and msg_id:
            if msg_id in self._seen_message_ids:
                return
            self._seen_message_ids.add(msg_id)

        event_for_tracker = event
        if event.token_usage.estimated_cost_usd is None and self._model is not None:
            estimated = estimate_usage_cost_usd(
                event.token_usage, self._model, pricing=self._pricing
            )
            if estimated is not None:
                updated_usage = event.token_usage.model_copy(
                    update={"estimated_cost_usd": float(estimated)}
                )
                event_for_tracker = event.model_copy(update={"token_usage": updated_usage})

        budget = self._tracker.ingest_event(event_for_tracker)
        await self._check_limits(event, budget.tokens_used, budget.usd_used)

    async def _handle_cumulative_event(self, event: AgentEvent, metadata: dict[str, Any]) -> None:
        """Check authoritative end-of-run totals without adding them to per-step sums."""
        budget = self._tracker.get_session(self.session_id)
        tracked_tokens = budget.tokens_used if budget is not None else 0
        tracked_usd = budget.usd_used if budget is not None else Decimal("0.0")

        if event.token_usage is not None:
            self._reported_tokens = max(self._reported_tokens, event.token_usage.total_tokens)

        reported_cost = metadata.get(REPORTED_TOTAL_COST_KEY)
        if reported_cost is not None:
            self._reported_cost = Decimal(str(reported_cost))
        elif event.token_usage is not None and event.token_usage.estimated_cost_usd is not None:
            self._reported_cost = Decimal(str(event.token_usage.estimated_cost_usd))

        effective_tokens = max(tracked_tokens, self._reported_tokens)
        effective_usd = (
            max(tracked_usd, self._reported_cost)
            if self._reported_cost is not None
            else tracked_usd
        )
        await self._check_limits(event, effective_tokens, effective_usd)

    async def _check_limits(
        self,
        trigger_event: AgentEvent,
        tokens_used: int,
        usd_used: Decimal,
    ) -> None:
        breach: CeilingBreach | None = None
        if self._max_tokens is not None and tokens_used > self._max_tokens:
            breach = CeilingBreach(
                limit_type="tokens",
                limit=self._max_tokens,
                observed=tokens_used,
                tokens_used=tokens_used,
                usd_used=usd_used,
                reason=(
                    f"Token ceiling exceeded: {tokens_used:,} tokens used "
                    f"(limit: {self._max_tokens:,})"
                ),
            )
        elif self._max_cost is not None and usd_used > self._max_cost:
            breach = CeilingBreach(
                limit_type="usd",
                limit=self._max_cost,
                observed=usd_used,
                tokens_used=tokens_used,
                usd_used=usd_used,
                reason=(
                    f"Cost ceiling exceeded: ${usd_used:.6f} USD used "
                    f"(limit: ${self._max_cost:.6f} USD)"
                ),
            )

        if breach is None:
            return

        self._triggered = True
        self._breach = breach

        alert_event = AgentEvent(
            session_id=self.session_id,
            agent_id=trigger_event.agent_id,
            agent_name=trigger_event.agent_name,
            framework=trigger_event.framework,
            event_type=EventType.COST_LIMIT_EXCEEDED,
            status=ExecutionStatus.FAILURE,
            safety=SafetyCheckData(
                risk_level=RiskLevel.CRITICAL,
                risk_score=1.0,
                blocked=True,
                reasons=[breach.reason],
                matched_policies=["cost_ceiling"],
            ),
            metadata={
                "alert": "COST_LIMIT_EXCEEDED",
                "severity": "critical",
                "limit_type": breach.limit_type,
                "limit": (
                    int(breach.limit) if breach.limit_type == "tokens" else float(breach.limit)
                ),
                "observed": (
                    int(breach.observed)
                    if breach.limit_type == "tokens"
                    else float(round(breach.observed, 6))
                ),
                "tokens_used": tokens_used,
                "usd_used": float(round(usd_used, 6)),
            },
        )

        if self._emit_event is not None:
            await self._emit_event(alert_event)
        elif self._bus is not None:
            await self._bus.publish(alert_event)

        if self._on_exceeded is not None:
            result = self._on_exceeded(breach)
            if inspect.isawaitable(result):
                await result
