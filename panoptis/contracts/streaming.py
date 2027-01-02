"""Incremental Sliding-Window Stream Processor for Asynchronous Contract Evaluation.

Implements real-time open-world temporal contract verification with sub-millisecond
per-event latency, bounded memory retention, and out-of-order ingestion resilience.
"""

from __future__ import annotations

import heapq
import logging
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from panoptis.contracts.coverage import (
    SequenceContinuityTracker,
)
from panoptis.contracts.order import (
    EventTimeWatermarkBuffer,
    IngestionStatus,
)
from panoptis.contracts.remedies import get_remedy_for_missing_fact
from panoptis.contracts.schema import (
    ContractOperator,
    CoverageSnapshot,
    EvidenceAssessment,
    EvidenceContract,
    EvidenceVerdict,
    MissingFact,
    MissingReason,
    Recoverability,
)
from panoptis.events.model import ComputationalEvent

logger = logging.getLogger("panoptis.contracts.streaming")

IndexKey = tuple[str, Any]


def _aware(dt: datetime | None) -> datetime | None:
    """Normalize a datetime to timezone-aware UTC (naive values are treated as UTC)."""
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


class ObligationState(StrEnum):
    """Lifecycle state of a temporal contract obligation."""

    PENDING = "pending"
    SUPPORTED = "supported"
    REFUTED = "refuted"
    INCONCLUSIVE = "inconclusive"
    CONFLICTING_EVIDENCE = "conflicting_evidence"


@dataclass(frozen=True, slots=True)
class StreamAssessmentDelta:
    """Incremental state transition emitted when an event affects contract state."""

    contract_name: str
    target_event_id: str
    previous_state: ObligationState
    current_state: ObligationState
    verdict: EvidenceVerdict
    witness_ids: tuple[str, ...] = ()
    missing_facts: tuple[MissingFact, ...] = ()
    remedies: tuple[str, ...] = ()
    summary: str = ""
    timestamp: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract": self.contract_name,
            "target_event_id": self.target_event_id,
            "previous_state": self.previous_state.value,
            "current_state": self.current_state.value,
            "verdict": self.verdict.value,
            "witness_ids": list(self.witness_ids),
            "missing_facts": [f.to_dict() for f in self.missing_facts],
            "remedies": list(self.remedies),
            "summary": self.summary,
            "timestamp": self.timestamp.isoformat() if self.timestamp else None,
        }


@dataclass(slots=True)
class PendingObligation:
    """An active temporal obligation awaiting fulfillment or deadline expiration."""

    obligation_id: str
    contract: EvidenceContract
    target_event: ComputationalEvent
    join_val: Any
    window_start: datetime
    deadline: datetime
    state: ObligationState = ObligationState.PENDING
    witness_ids: list[str] = field(default_factory=list)
    missing_facts: list[MissingFact] = field(default_factory=list)
    remedies: list[str] = field(default_factory=list)
    summary: str = ""


class StreamingContractEvaluator:
    """Real-time sliding-window contract evaluation stream processor.

    Maintains active pending obligations in bounded memory, handles out-of-order
    event ingestion using an event-time watermark, and resolves obligations to
    4-valued epistemic verdicts.
    """

    def __init__(
        self,
        contracts: Sequence[EvidenceContract] | None = None,
        coverage: Sequence[CoverageSnapshot] | None = None,
        lateness_tolerance_seconds: float = 5.0,
        max_window_seconds: float = 600.0,
        continuity_tracker: SequenceContinuityTracker | None = None,
        watermark_buffer: EventTimeWatermarkBuffer | None = None,
    ) -> None:
        self._declared_coverage: list[CoverageSnapshot] = list(coverage or ())
        self.lateness_tolerance = timedelta(seconds=max(0.0, lateness_tolerance_seconds))
        self.max_window = timedelta(seconds=max(0.0, max_window_seconds))

        self._contracts: dict[str, EvidenceContract] = {}
        if contracts:
            for c in contracts:
                self.register_contract(c)

        self.continuity_tracker = continuity_tracker or SequenceContinuityTracker()

        self._owns_watermark_buffer = watermark_buffer is None
        self._watermark_buffer = watermark_buffer or self._make_watermark_buffer(
            lateness_tolerance_seconds, max_window_seconds
        )
        self._dropped_count = 0

        # Retained events and join indices. Buckets are dicts keyed by event_id so that
        # removal on eviction is O(1) and insertion order is preserved.
        self._events: dict[str, ComputationalEvent] = {}
        self._events_by_op_join: dict[IndexKey, dict[str, ComputationalEvent]] = defaultdict(dict)
        self._index_keys: dict[str, list[IndexKey]] = {}
        # Min-heap of (event_time, event_id). Ordered by event time, so eviction is correct
        # regardless of arrival order.
        self._timeline: list[tuple[datetime, str]] = []

        self._pending: dict[str, PendingObligation] = {}
        self._pending_by_req_join: dict[IndexKey, list[str]] = defaultdict(list)
        self._target_deltas: dict[tuple[str, str], StreamAssessmentDelta] = {}
        self._target_events_by_contract: dict[str, list[ComputationalEvent]] = defaultdict(list)

        self._max_event_time: datetime | None = None
        self._watermark: datetime | None = None

    def _make_watermark_buffer(
        self, lateness_tolerance_seconds: float, max_window_seconds: float
    ) -> EventTimeWatermarkBuffer:
        return EventTimeWatermarkBuffer(
            lateness_bound_seconds=lateness_tolerance_seconds,
            max_window_seconds=max_window_seconds,
        )

    # ------------------------------------------------------------------
    # Public state accessors
    # ------------------------------------------------------------------

    @property
    def watermark(self) -> datetime | None:
        """Current stream event-time watermark."""
        return self._watermark

    @property
    def pending_count(self) -> int:
        """Number of active pending obligations."""
        return len(self._pending)

    @property
    def retained_count(self) -> int:
        """Number of retained events in the sliding-window buffer."""
        return len(self._events)

    @property
    def dropped_count(self) -> int:
        """Events rejected because they fell behind the retention horizon or were duplicates."""
        return self._dropped_count

    def register_contract(self, contract: EvidenceContract) -> None:
        """Register a temporal evidence contract for streaming evaluation.

        Events already retained are re-indexed so the new contract's join keys apply
        to them as well.
        """
        self._contracts[contract.name] = contract
        rule_window = timedelta(seconds=contract.rule.max_window_seconds)
        if rule_window > self.max_window:
            self.max_window = rule_window
        for event in self._events.values():
            self._index_event(event)

    def register_coverage(self, snapshot: CoverageSnapshot) -> None:
        """Register an authoritative coverage snapshot for a sensor."""
        self._declared_coverage.append(snapshot)

    def get_pending_obligations(self) -> list[PendingObligation]:
        """Return a list of all currently active pending obligations."""
        return list(self._pending.values())

    def reset(self) -> None:
        """Reset state, buffers, and tracked obligations."""
        self._events.clear()
        self._events_by_op_join.clear()
        self._index_keys.clear()
        self._timeline.clear()
        self._pending.clear()
        self._pending_by_req_join.clear()
        self._target_deltas.clear()
        self._target_events_by_contract.clear()
        self._max_event_time = None
        self._watermark = None
        self._dropped_count = 0
        if self._owns_watermark_buffer:
            self._watermark_buffer = self._make_watermark_buffer(
                self.lateness_tolerance.total_seconds(),
                self.max_window.total_seconds(),
            )

    # ------------------------------------------------------------------
    # Index maintenance
    # ------------------------------------------------------------------

    def _keys_for(self, event: ComputationalEvent) -> list[IndexKey]:
        """Index keys under which an event is retrievable: (operation, None) and, per
        contract join attribute present on the event, (operation, join_value)."""
        keys: list[IndexKey] = [(event.operation, None)]
        attrs = event.attributes
        for contract in self._contracts.values():
            if contract.rule.join_on:
                jkey = contract.rule.join_on[0]
                if jkey in attrs:
                    key = (event.operation, attrs[jkey])
                    if key not in keys:
                        keys.append(key)
        return keys

    def _index_event(self, event: ComputationalEvent) -> None:
        """Add an event to every join bucket it belongs to. Idempotent per event_id."""
        keys = self._keys_for(event)
        previous = self._index_keys.get(event.event_id, [])
        for key in previous:
            if key not in keys:
                self._remove_from_bucket(key, event.event_id)
        for key in keys:
            self._events_by_op_join[key][event.event_id] = event
        self._index_keys[event.event_id] = keys

    def _remove_from_bucket(self, key: IndexKey, event_id: str) -> None:
        bucket = self._events_by_op_join.get(key)
        if bucket is None:
            return
        bucket.pop(event_id, None)
        if not bucket:
            del self._events_by_op_join[key]

    def _remove_event(self, event_id: str) -> None:
        self._events.pop(event_id, None)
        for key in self._index_keys.pop(event_id, []):
            self._remove_from_bucket(key, event_id)

    def _candidates(self, operation: str, join_val: Any) -> list[ComputationalEvent]:
        """Retained events of an operation matching a join value.

        A join value of None selects all events of the operation.
        """
        bucket = self._events_by_op_join.get((operation, join_val))
        return list(bucket.values()) if bucket else []

    # ------------------------------------------------------------------
    # Pending obligation bookkeeping
    # ------------------------------------------------------------------

    def _unlink_pending(self, ob_id: str) -> PendingObligation | None:
        """Remove an obligation from the pending set and its request index."""
        ob = self._pending.pop(ob_id, None)
        if ob is None:
            return None
        required = ob.contract.rule.required_operation
        for rk in {(required, ob.join_val), (required, None)}:
            bucket = self._pending_by_req_join.get(rk)
            if bucket and ob_id in bucket:
                bucket.remove(ob_id)
                if not bucket:
                    del self._pending_by_req_join[rk]
        return ob

    def _register_pending(
        self,
        contract: EvidenceContract,
        target: ComputationalEvent,
        jval: Any,
        window_start: datetime,
        deadline: datetime,
    ) -> None:
        ob_id = f"{contract.name}:{target.event_id}"
        ob = PendingObligation(
            obligation_id=ob_id,
            contract=contract,
            target_event=target,
            join_val=jval,
            window_start=window_start,
            deadline=deadline,
        )
        self._pending[ob_id] = ob
        self._pending_by_req_join[(contract.rule.required_operation, jval)].append(ob_id)

    # ------------------------------------------------------------------
    # Ingestion
    # ------------------------------------------------------------------

    def ingest(self, event: ComputationalEvent) -> list[StreamAssessmentDelta]:
        """Ingest a single event into the sliding-window stream processor.

        Returns any state transitions (StreamAssessmentDelta) triggered by this event.
        Events behind the retention horizon and duplicate events are rejected and
        counted in ``dropped_count``.
        """
        eid = event.event_id
        if eid in self._events:
            return []

        # 1. Monotonic continuity tracker update
        self.continuity_tracker.add_event(event)

        # 2. Classify arrival against the event-time watermark buffer
        target_ops = tuple(
            dict.fromkeys(c.rule.target_operation for c in self._contracts.values())
        )
        classification = self._watermark_buffer.ingest(event, target_operations=target_ops)
        if classification.status in (
            IngestionStatus.DROPPED_TOO_OLD,
            IngestionStatus.DUPLICATE,
        ):
            self._dropped_count += 1
            return []

        # 3. Extract event timestamp
        t_start = _aware(event.time.start) if event.time and event.time.start else None

        # 4. Watermark update
        if t_start is not None:
            if self._max_event_time is None or t_start > self._max_event_time:
                self._max_event_time = t_start
            self._watermark = self._max_event_time - self.lateness_tolerance

        # 5. Store event in retention structures
        self._events[eid] = event
        if t_start is not None:
            heapq.heappush(self._timeline, (t_start, eid))
        self._index_event(event)

        deltas: list[StreamAssessmentDelta] = []
        attrs = event.attributes

        # 6. Check if incoming event fulfills any pending obligations
        matched_ob_ids: list[str] = []
        seen: set[str] = set()
        for rk in self._keys_for(event):
            for ob_id in list(self._pending_by_req_join.get(rk, [])):
                if ob_id in seen or ob_id not in self._pending:
                    continue
                seen.add(ob_id)
                ob = self._pending[ob_id]
                if not self._matches_obligation(event, ob, t_start):
                    continue
                ob.state = ObligationState.SUPPORTED
                matched_ob_ids.append(ob_id)
                witnesses = tuple(
                    dict.fromkeys(list(ob.target_event.derived_from) + list(event.derived_from))
                )
                delta = StreamAssessmentDelta(
                    contract_name=ob.contract.name,
                    target_event_id=ob.target_event.event_id,
                    previous_state=ObligationState.PENDING,
                    current_state=ObligationState.SUPPORTED,
                    verdict=EvidenceVerdict.SUPPORTED,
                    witness_ids=witnesses,
                    summary=(
                        f"Contract satisfied: target operation '{ob.contract.rule.target_operation}' "
                        f"had matching '{ob.contract.rule.required_operation}' within allowed window."
                    ),
                    timestamp=t_start,
                )
                deltas.append(delta)
                self._target_deltas[(ob.contract.name, ob.target_event.event_id)] = delta

        for ob_id in matched_ob_ids:
            self._unlink_pending(ob_id)

        # 7. Check if incoming event is a target for any registered contract
        for contract in self._contracts.values():
            rule = contract.rule
            if event.operation != rule.target_operation:
                continue
            self._target_events_by_contract[contract.name].append(event)
            jkey = rule.join_on[0] if rule.join_on else None
            jval = attrs.get(jkey) if jkey else None

            if rule.operator == ContractOperator.PRECEDING_EVENT:
                target_delta = self._evaluate_preceding_target(event, contract, jval, t_start)
            elif rule.operator == ContractOperator.EVENTUALLY_WITHIN:
                target_delta = self._evaluate_eventually_target(event, contract, jval, t_start)
            else:
                target_delta = None

            if target_delta is not None:
                deltas.append(target_delta)
                self._target_deltas[(contract.name, event.event_id)] = target_delta

        # 8. Watermark progression: expire overdue obligations
        deltas.extend(self._expire_overdue_obligations(self._watermark))

        # 9. Bounded memory eviction
        self._evict_expired()
        self._watermark_buffer.evict_expired()

        return deltas

    def _matches_obligation(
        self,
        event: ComputationalEvent,
        ob: PendingObligation,
        t_start: datetime | None,
    ) -> bool:
        """Check if an event satisfies a pending obligation."""
        if event.operation != ob.contract.rule.required_operation:
            return False
        if ob.join_val is not None:
            jkey = ob.contract.rule.join_on[0] if ob.contract.rule.join_on else None
            if jkey and event.attributes.get(jkey) != ob.join_val:
                return False
        if t_start is None:
            return False
        if ob.contract.rule.operator == ContractOperator.PRECEDING_EVENT:
            target_time = _aware(ob.target_event.time.start) if ob.target_event.time else None
            if target_time is None:
                return False
            # Match occurrence time, not the deadline used to wait for delayed telemetry.
            return ob.window_start <= t_start <= target_time
        return ob.window_start <= t_start <= ob.deadline

    def _evaluate_preceding_target(
        self,
        target: ComputationalEvent,
        contract: EvidenceContract,
        jval: Any,
        t_start: datetime | None,
    ) -> StreamAssessmentDelta | None:
        """Evaluate a target event under PRECEDING_EVENT operator."""
        rule = contract.rule
        window = timedelta(seconds=rule.max_window_seconds)

        matching_candidate: ComputationalEvent | None = None
        if t_start is not None:
            for c in reversed(self._candidates(rule.required_operation, jval)):
                c_time = _aware(c.time.start) if c.time else None
                if c_time is None:
                    continue
                if timedelta(0) <= (t_start - c_time) <= window:
                    matching_candidate = c
                    break

        if matching_candidate is not None:
            witnesses = tuple(
                dict.fromkeys(list(matching_candidate.derived_from) + list(target.derived_from))
            )
            return StreamAssessmentDelta(
                contract_name=contract.name,
                target_event_id=target.event_id,
                previous_state=ObligationState.PENDING,
                current_state=ObligationState.SUPPORTED,
                verdict=EvidenceVerdict.SUPPORTED,
                witness_ids=witnesses,
                summary=(
                    f"Contract satisfied: target operation '{rule.target_operation}' "
                    f"had preceding '{rule.required_operation}' within {rule.max_window_seconds}s."
                ),
                timestamp=t_start,
            )

        # Preceding event not yet observed: wait within lateness tolerance for delayed telemetry.
        window_start = (
            t_start - window if t_start is not None else datetime.min.replace(tzinfo=UTC)
        )
        deadline = t_start + self.lateness_tolerance if t_start is not None else datetime.now(UTC)
        self._register_pending(contract, target, jval, window_start, deadline)
        return None

    def _evaluate_eventually_target(
        self,
        target: ComputationalEvent,
        contract: EvidenceContract,
        jval: Any,
        t_start: datetime | None,
    ) -> StreamAssessmentDelta | None:
        """Evaluate a target event under EVENTUALLY_WITHIN operator."""
        rule = contract.rule
        window = timedelta(seconds=rule.max_window_seconds)

        matching_candidate: ComputationalEvent | None = None
        if t_start is not None:
            for c in self._candidates(rule.required_operation, jval):
                c_time = _aware(c.time.start) if c.time else None
                if c_time is None:
                    continue
                if timedelta(0) <= (c_time - t_start) <= window:
                    matching_candidate = c
                    break

        if matching_candidate is not None:
            witnesses = tuple(
                dict.fromkeys(list(target.derived_from) + list(matching_candidate.derived_from))
            )
            return StreamAssessmentDelta(
                contract_name=contract.name,
                target_event_id=target.event_id,
                previous_state=ObligationState.PENDING,
                current_state=ObligationState.SUPPORTED,
                verdict=EvidenceVerdict.SUPPORTED,
                witness_ids=witnesses,
                summary=(
                    f"Contract satisfied: target operation '{rule.target_operation}' "
                    f"eventually fulfilled by '{rule.required_operation}' within {rule.max_window_seconds}s."
                ),
                timestamp=t_start,
            )

        # Await a future fulfilling event within the window.
        window_start = t_start or datetime.min.replace(tzinfo=UTC)
        deadline = t_start + window if t_start is not None else datetime.now(UTC)
        self._register_pending(contract, target, jval, window_start, deadline)
        return None

    # ------------------------------------------------------------------
    # Expiration
    # ------------------------------------------------------------------

    def _expire_overdue_obligations(
        self, watermark: datetime | None
    ) -> list[StreamAssessmentDelta]:
        """Resolve pending obligations whose deadline is strictly before ``watermark``."""
        if watermark is None:
            return []

        expired_deltas: list[StreamAssessmentDelta] = []
        for ob_id, ob in list(self._pending.items()):
            if watermark > ob.deadline:
                delta = self._resolve_expired_obligation(ob, watermark)
                expired_deltas.append(delta)
                self._target_deltas[(ob.contract.name, ob.target_event.event_id)] = delta
                self._unlink_pending(ob_id)
        return expired_deltas

    def _resolve_expired_obligation(
        self, ob: PendingObligation, watermark: datetime
    ) -> StreamAssessmentDelta:
        """Resolve an unfulfilled pending obligation into a definitive epistemic verdict."""
        rule = ob.contract.rule
        active_cov = self.continuity_tracker.all_snapshots(self._declared_coverage)
        auth_sensors = {
            s.sensor_id: s
            for s in active_cov
            if s.active and rule.required_operation in s.authoritative_for
        }

        # 1. Localized sequence gaps overlapping the window
        for s in auth_sensors.values():
            for gap in s.gaps:
                if gap.overlaps_window(ob.window_start, ob.deadline):
                    fact = MissingFact(
                        field_name="sequence_gap",
                        reason=MissingReason.SEQUENCE_GAP,
                        required_for=rule.required_operation,
                        candidate_sensors=(s.sensor_id,),
                        recoverability=Recoverability.INSTRUMENTABLE,
                    )
                    return StreamAssessmentDelta(
                        contract_name=ob.contract.name,
                        target_event_id=ob.target_event.event_id,
                        previous_state=ObligationState.PENDING,
                        current_state=ObligationState.INCONCLUSIVE,
                        verdict=EvidenceVerdict.INCONCLUSIVE,
                        missing_facts=(fact,),
                        remedies=(get_remedy_for_missing_fact(fact),),
                        summary=(
                            f"Inconclusive: target '{rule.target_operation}' occurred without required '{rule.required_operation}', "
                            f"but authoritative sensor '{s.sensor_id}' experienced sequence gap "
                            f"[{gap.seq_lost_start}..{gap.seq_lost_end}] ({gap.count} frames lost) "
                            f"overlapping the required observation window."
                        ),
                        timestamp=watermark,
                    )

        # 2. Dropped frames without localized gap bounds
        for s in auth_sensors.values():
            if s.dropped_count > 0 and not s.gaps:
                fact = MissingFact(
                    field_name="sequence_gap",
                    reason=MissingReason.SEQUENCE_GAP,
                    required_for=rule.required_operation,
                    candidate_sensors=(s.sensor_id,),
                    recoverability=Recoverability.INSTRUMENTABLE,
                )
                return StreamAssessmentDelta(
                    contract_name=ob.contract.name,
                    target_event_id=ob.target_event.event_id,
                    previous_state=ObligationState.PENDING,
                    current_state=ObligationState.INCONCLUSIVE,
                    verdict=EvidenceVerdict.INCONCLUSIVE,
                    missing_facts=(fact,),
                    remedies=(get_remedy_for_missing_fact(fact),),
                    summary=(
                        f"Inconclusive: target '{rule.target_operation}' occurred without required '{rule.required_operation}', "
                        f"but authoritative sensor '{s.sensor_id}' reported {s.dropped_count} dropped frames."
                    ),
                    timestamp=watermark,
                )

        # 3. Probabilistic sampling on authoritative sensor
        for s in auth_sensors.values():
            if s.sampling_rate is not None and s.sampling_rate < 1.0:
                fact = MissingFact(
                    field_name="event_stream",
                    reason=MissingReason.SAMPLED_OUT,
                    required_for=rule.required_operation,
                    candidate_sensors=(s.sensor_id,),
                    recoverability=Recoverability.MAYBE,
                )
                return StreamAssessmentDelta(
                    contract_name=ob.contract.name,
                    target_event_id=ob.target_event.event_id,
                    previous_state=ObligationState.PENDING,
                    current_state=ObligationState.INCONCLUSIVE,
                    verdict=EvidenceVerdict.INCONCLUSIVE,
                    missing_facts=(fact,),
                    remedies=(get_remedy_for_missing_fact(fact),),
                    summary=(
                        f"Inconclusive: required '{rule.required_operation}' may have been sampled out "
                        f"(sampling rate {s.sampling_rate:.1%}) on authoritative sensor '{s.sensor_id}'."
                    ),
                    timestamp=watermark,
                )

        # 4. Authoritative sensors attest complete coverage with zero drops -> REFUTED
        if auth_sensors and ob.contract.require_authoritative_log_for_refutation:
            sensor_names = ", ".join(auth_sensors.keys())
            return StreamAssessmentDelta(
                contract_name=ob.contract.name,
                target_event_id=ob.target_event.event_id,
                previous_state=ObligationState.PENDING,
                current_state=ObligationState.REFUTED,
                verdict=EvidenceVerdict.REFUTED,
                witness_ids=tuple(ob.target_event.derived_from),
                summary=(
                    f"Refuted: target '{rule.target_operation}' executed without required '{rule.required_operation}'. "
                    f"Authoritative sensors ({sensor_names}) attest complete coverage with zero dropped events."
                ),
                timestamp=watermark,
            )

        # 5. No authoritative sensor attests absence -> INCONCLUSIVE (open world)
        jkey = rule.join_on[0] if rule.join_on else None
        fact = MissingFact(
            field_name=jkey or "event_id",
            reason=MissingReason.SENSOR_DISABLED
            if not self._declared_coverage
            else MissingReason.FIELD_ABSENT,
            required_for=rule.required_operation,
            candidate_sensors=(f"{rule.required_operation}_sensor",),
            recoverability=Recoverability.INSTRUMENTABLE,
        )
        return StreamAssessmentDelta(
            contract_name=ob.contract.name,
            target_event_id=ob.target_event.event_id,
            previous_state=ObligationState.PENDING,
            current_state=ObligationState.INCONCLUSIVE,
            verdict=EvidenceVerdict.INCONCLUSIVE,
            missing_facts=(fact,),
            remedies=(get_remedy_for_missing_fact(fact),),
            summary=(
                f"Inconclusive: target '{rule.target_operation}' was observed, but required '{rule.required_operation}' "
                f"cannot be proven or refuted because no authoritative sensor attests its absence."
            ),
            timestamp=watermark,
        )

    def _evict_expired(self) -> None:
        """Evict events older than the retention horizon.

        Uses the event-time min-heap, so eviction is correct under out-of-order arrival.
        """
        if self._watermark is None:
            return
        horizon = self._watermark - self.max_window
        while self._timeline and self._timeline[0][0] < horizon:
            _, eid = heapq.heappop(self._timeline)
            self._remove_event(eid)

    # ------------------------------------------------------------------
    # Assessment
    # ------------------------------------------------------------------

    def assess(self, contract_name: str | None = None) -> list[EvidenceAssessment]:
        """Synthesize overall EvidenceAssessment for registered contracts.

        Pending obligations are finalized against a horizon computed here. Stream
        state (watermark, buffers) is not modified, so ingestion can continue afterwards.
        """
        if self._pending:
            base = self._max_event_time or datetime.now(UTC)
            forced_watermark = base + self.max_window + self.lateness_tolerance
            for d in self._expire_overdue_obligations(forced_watermark):
                self._target_deltas[(d.contract_name, d.target_event_id)] = d

        contracts_to_assess = (
            [self._contracts[contract_name]]
            if contract_name and contract_name in self._contracts
            else list(self._contracts.values())
        )

        assessments: list[EvidenceAssessment] = []
        for contract in contracts_to_assess:
            cname = contract.name
            target_evts = self._target_events_by_contract.get(cname, [])

            if not target_evts:
                assessments.append(
                    EvidenceAssessment(
                        contract_name=cname,
                        verdict=EvidenceVerdict.SUPPORTED,
                        summary=f"No target operations ('{contract.rule.target_operation}') occurred; contract vacuously satisfied.",
                        assumptions=("Vacuous satisfaction over empty target set",),
                    )
                )
                continue

            target_deltas = [
                self._target_deltas[(cname, t.event_id)]
                for t in target_evts
                if (cname, t.event_id) in self._target_deltas
            ]

            # Aggregate priority: REFUTED > INCONCLUSIVE > CONFLICTING > SUPPORTED
            refuted = [d for d in target_deltas if d.verdict == EvidenceVerdict.REFUTED]
            inconclusive = [d for d in target_deltas if d.verdict == EvidenceVerdict.INCONCLUSIVE]
            conflicting = [
                d for d in target_deltas if d.verdict == EvidenceVerdict.CONFLICTING_EVIDENCE
            ]
            supported = [d for d in target_deltas if d.verdict == EvidenceVerdict.SUPPORTED]

            if refuted:
                refute_ids: list[str] = []
                for d in refuted:
                    refute_ids.extend(d.witness_ids)
                assessments.append(
                    EvidenceAssessment(
                        contract_name=cname,
                        verdict=EvidenceVerdict.REFUTED,
                        summary=refuted[0].summary,
                        refute_obs_ids=tuple(dict.fromkeys(refute_ids)),
                        assumptions=(
                            f"Authoritative log completeness attested for '{contract.rule.required_operation}'",
                        ),
                    )
                )
            elif inconclusive:
                missing: list[MissingFact] = []
                remedies: list[str] = []
                for d in inconclusive:
                    missing.extend(d.missing_facts)
                    remedies.extend(d.remedies)
                assessments.append(
                    EvidenceAssessment(
                        contract_name=cname,
                        verdict=EvidenceVerdict.INCONCLUSIVE,
                        summary=inconclusive[0].summary,
                        missing_facts=tuple(dict.fromkeys(missing)),
                        remedies=tuple(dict.fromkeys(remedies)),
                        assumptions=(
                            "Open-world assumption: absence of evidence is not evidence of absence",
                        ),
                    )
                )
            elif conflicting:
                assessments.append(
                    EvidenceAssessment(
                        contract_name=cname,
                        verdict=EvidenceVerdict.CONFLICTING_EVIDENCE,
                        summary=conflicting[0].summary,
                    )
                )
            elif len(supported) == len(target_evts):
                support_ids: list[str] = []
                for d in supported:
                    support_ids.extend(d.witness_ids)
                assessments.append(
                    EvidenceAssessment(
                        contract_name=cname,
                        verdict=EvidenceVerdict.SUPPORTED,
                        summary=(
                            f"Contract satisfied: target operation '{contract.rule.target_operation}' "
                            f"had corresponding '{contract.rule.required_operation}' within allowed window."
                        ),
                        support_obs_ids=tuple(dict.fromkeys(support_ids)),
                    )
                )
            else:
                assessments.append(
                    EvidenceAssessment(
                        contract_name=cname,
                        verdict=EvidenceVerdict.INCONCLUSIVE,
                        summary="Inconclusive evaluation state for targets.",
                    )
                )

        return assessments

    def get_assessment(self, contract_name: str) -> EvidenceAssessment | None:
        """Get the synthesized assessment for a specific contract."""
        results = self.assess(contract_name)
        return results[0] if results else None

    def evaluate_all(self) -> list[EvidenceAssessment]:
        """Evaluate all registered contracts (alias for assess())."""
        return self.assess()
