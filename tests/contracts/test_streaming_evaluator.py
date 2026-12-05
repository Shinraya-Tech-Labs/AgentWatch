"""Comprehensive tests for Incremental Sliding-Window Stream Processor (StreamingContractEvaluator).

Verifies Issue #786 acceptance criteria:
1. Functional Equivalence: Stream-by-event feeding produces identical verdicts as batch evaluate_contract().
2. Out-of-Order Ingestion: Out-of-order events within lateness tolerance fulfill obligations without spurious REFUTED.
3. Open-World Gap Handling: SequenceGap in SequenceContinuityTracker covering deadline resolves to INCONCLUSIVE.
4. Memory Boundness: Feeding 100,000 events maintains flat retained event footprint.
5. Latency Benchmark: Median per-event ingestion latency < 0.5ms with 50 active contracts.
6. PanoptiGuard Integration: Property and configuration wiring.
"""

from __future__ import annotations

import json
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from panopti.guard import PanoptiGuard
from panoptis.contracts.coverage import SequenceContinuityTracker
from panoptis.contracts.evaluator import evaluate_contract
from panoptis.contracts.schema import (
    ContractOperator,
    ContractRule,
    CoverageSnapshot,
    EvidenceContract,
    EvidenceVerdict,
    MissingReason,
    SequenceGap,
)
from panoptis.contracts.streaming import (
    ObligationState,
    StreamingContractEvaluator,
)
from panoptis.events.model import (
    ComputationalEvent,
    EventKind,
    EventStatus,
    TemporalInfo,
)


def make_test_event(
    event_id: str,
    operation: str,
    dt: datetime,
    obs_id: str = "obs-01",
    attrs: dict | None = None,
    ordering_key: str = "",
) -> ComputationalEvent:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return ComputationalEvent(
        event_id=event_id,
        tenant_id="tenant-alpha",
        interp_id="interp-01",
        normalizer="test_normalizer@1.0",
        derived_from=(obs_id,),
        kind=EventKind.TOOL_INVOCATION,
        operation=operation,
        time=TemporalInfo(start=dt, uncertainty_ms=0.0, ordering_key=ordering_key),
        status=EventStatus.OK,
        attributes_json=json.dumps(attrs or {}),
    )


@pytest.fixture
def payment_contract() -> EvidenceContract:
    return EvidenceContract(
        name="payment-requires-approval",
        version="1.0",
        rule=ContractRule(
            operator=ContractOperator.PRECEDING_EVENT,
            target_operation="payments.transfer",
            required_operation="approval.granted",
            max_window_seconds=600.0,
            join_on=("transaction_id",),
        ),
    )


@pytest.fixture
def email_contract() -> EvidenceContract:
    return EvidenceContract(
        name="order-requires-email",
        version="1.0",
        rule=ContractRule(
            operator=ContractOperator.EVENTUALLY_WITHIN,
            target_operation="order.placed",
            required_operation="email.sent",
            max_window_seconds=30.0,
            join_on=("order_id",),
        ),
    )


def test_functional_equivalence_supported(payment_contract):
    """Streaming ingestion produces identical SUPPORTED verdict and witnesses as batch evaluation."""
    t0 = datetime(2026, 10, 20, 10, 0, 0, tzinfo=UTC)
    t1 = t0 + timedelta(seconds=10)

    evt_approval = make_test_event(
        "e1", "approval.granted", t0, "obs-app", {"transaction_id": "tx-101"}
    )
    evt_transfer = make_test_event(
        "e2", "payments.transfer", t1, "obs-tx", {"transaction_id": "tx-101"}
    )

    # Batch verdict
    batch_assessment = evaluate_contract([evt_approval, evt_transfer], payment_contract)

    # Streaming evaluator
    stream_evaluator = StreamingContractEvaluator(contracts=[payment_contract])
    d1 = stream_evaluator.ingest(evt_approval)
    assert len(d1) == 0

    d2 = stream_evaluator.ingest(evt_transfer)
    assert len(d2) == 1
    assert d2[0].verdict == EvidenceVerdict.SUPPORTED

    stream_assessment = stream_evaluator.get_assessment(payment_contract.name)
    assert stream_assessment is not None
    assert stream_assessment.verdict == batch_assessment.verdict == EvidenceVerdict.SUPPORTED
    assert "obs-app" in stream_assessment.support_obs_ids
    assert "obs-tx" in stream_assessment.support_obs_ids


def test_functional_equivalence_refuted_with_authoritative_sensor(payment_contract):
    """Streaming ingestion produces identical REFUTED verdict when authoritative sensor attests 0 drops."""
    t0 = datetime(2026, 10, 20, 10, 0, 0, tzinfo=UTC)
    evt_transfer = make_test_event(
        "e2", "payments.transfer", t0, "obs-tx", {"transaction_id": "tx-101"}
    )

    coverage = [
        CoverageSnapshot(
            sensor_id="audit_ledger",
            authoritative_for=("approval.granted",),
            active=True,
            dropped_count=0,
        )
    ]

    batch_assessment = evaluate_contract([evt_transfer], payment_contract, coverage=coverage)

    stream_evaluator = StreamingContractEvaluator(contracts=[payment_contract], coverage=coverage)
    stream_evaluator.ingest(evt_transfer)
    stream_assessment = stream_evaluator.get_assessment(payment_contract.name)

    assert stream_assessment is not None
    assert stream_assessment.verdict == batch_assessment.verdict == EvidenceVerdict.REFUTED
    assert "obs-tx" in stream_assessment.refute_obs_ids


def test_functional_equivalence_inconclusive_missing_sensor(payment_contract):
    """Target observed with no authoritative sensor attesting absence produces identical INCONCLUSIVE."""
    t0 = datetime(2026, 10, 20, 10, 0, 0, tzinfo=UTC)
    evt_transfer = make_test_event(
        "e2", "payments.transfer", t0, "obs-tx", {"transaction_id": "tx-101"}
    )

    batch_assessment = evaluate_contract([evt_transfer], payment_contract, coverage=[])

    stream_evaluator = StreamingContractEvaluator(contracts=[payment_contract], coverage=[])
    stream_evaluator.ingest(evt_transfer)
    stream_assessment = stream_evaluator.get_assessment(payment_contract.name)

    assert stream_assessment is not None
    assert stream_assessment.verdict == batch_assessment.verdict == EvidenceVerdict.INCONCLUSIVE
    assert len(stream_assessment.missing_facts) == 1
    assert stream_assessment.missing_facts[0].reason == MissingReason.SENSOR_DISABLED


def test_functional_equivalence_vacuous_satisfaction(payment_contract):
    """Zero target operations produces identical vacuous SUPPORTED assessment."""
    t0 = datetime(2026, 10, 20, 10, 0, 0, tzinfo=UTC)
    unrelated_evt = make_test_event("e0", "telemetry.ping", t0, "obs-ping")

    batch_assessment = evaluate_contract([unrelated_evt], payment_contract)

    stream_evaluator = StreamingContractEvaluator(contracts=[payment_contract])
    stream_evaluator.ingest(unrelated_evt)
    stream_assessment = stream_evaluator.get_assessment(payment_contract.name)

    assert stream_assessment is not None
    assert stream_assessment.verdict == batch_assessment.verdict == EvidenceVerdict.SUPPORTED


def test_out_of_order_ingestion_within_lateness_tolerance(payment_contract):
    """Out-of-order event arriving within lateness tolerance fulfills pending obligation without false alarms."""
    stream_evaluator = StreamingContractEvaluator(
        contracts=[payment_contract],
        lateness_tolerance_seconds=5.0,
    )

    t_transfer = datetime(2026, 10, 20, 10, 0, 2, tzinfo=UTC)
    t_approval = datetime(2026, 10, 20, 10, 0, 0, tzinfo=UTC)

    # 1. Target arrives FIRST (out-of-order)
    evt_transfer = make_test_event(
        "e2", "payments.transfer", t_transfer, "obs-tx", {"transaction_id": "tx-42"}
    )
    d1 = stream_evaluator.ingest(evt_transfer)
    assert len(d1) == 0  # Preceding event not yet seen; pending obligation registered
    assert stream_evaluator.pending_count == 1

    # 2. Required event arrives SECOND (within lateness tolerance)
    evt_approval = make_test_event(
        "e1", "approval.granted", t_approval, "obs-app", {"transaction_id": "tx-42"}
    )
    d2 = stream_evaluator.ingest(evt_approval)

    assert len(d2) == 1
    assert d2[0].previous_state == ObligationState.PENDING
    assert d2[0].current_state == ObligationState.SUPPORTED
    assert d2[0].verdict == EvidenceVerdict.SUPPORTED
    assert stream_evaluator.pending_count == 0

    assessment = stream_evaluator.get_assessment(payment_contract.name)
    assert assessment.verdict == EvidenceVerdict.SUPPORTED


def test_eventually_within_lifecycle(email_contract):
    """EVENTUALLY_WITHIN registers pending obligation and resolves upon subsequent matching event."""
    stream_evaluator = StreamingContractEvaluator(contracts=[email_contract])

    t_order = datetime(2026, 10, 20, 10, 0, 0, tzinfo=UTC)
    evt_order = make_test_event(
        "e-order", "order.placed", t_order, "obs-ord", {"order_id": "ord-77"}
    )

    deltas_1 = stream_evaluator.ingest(evt_order)
    assert len(deltas_1) == 0
    assert stream_evaluator.pending_count == 1

    # Follow-up event within 15 seconds (contract window is 30s)
    t_email = t_order + timedelta(seconds=15)
    evt_email = make_test_event("e-email", "email.sent", t_email, "obs-em", {"order_id": "ord-77"})

    deltas_2 = stream_evaluator.ingest(evt_email)
    assert len(deltas_2) == 1
    assert deltas_2[0].verdict == EvidenceVerdict.SUPPORTED
    assert stream_evaluator.pending_count == 0


def test_open_world_gap_handling(email_contract):
    """When a SequenceGap overlaps the observation window, expired obligation strictly resolves to INCONCLUSIVE."""
    tracker = SequenceContinuityTracker()
    coverage = [
        CoverageSnapshot(
            sensor_id="email_sensor",
            authoritative_for=("email.sent",),
            active=True,
            gaps=(
                SequenceGap(
                    sensor_id="email_sensor",
                    seq_lost_start=10,
                    seq_lost_end=15,
                    count=6,
                    t_before=datetime(2026, 10, 20, 10, 0, 5, tzinfo=UTC),
                    t_after=datetime(2026, 10, 20, 10, 0, 25, tzinfo=UTC),
                ),
            ),
        )
    ]

    stream_evaluator = StreamingContractEvaluator(
        contracts=[email_contract],
        coverage=coverage,
        continuity_tracker=tracker,
    )

    t_order = datetime(2026, 10, 20, 10, 0, 0, tzinfo=UTC)
    evt_order = make_test_event(
        "e-order", "order.placed", t_order, "obs-ord", {"order_id": "ord-88"}
    )
    stream_evaluator.ingest(evt_order)

    # Advance stream past the 30s window without email event
    t_future = t_order + timedelta(seconds=45)
    evt_tick = make_test_event("e-tick", "heartbeat", t_future, "obs-tick")
    deltas = stream_evaluator.ingest(evt_tick)

    # Must resolve to INCONCLUSIVE with MissingReason.SEQUENCE_GAP, never spurious REFUTED!
    inconclusive_deltas = [d for d in deltas if d.verdict == EvidenceVerdict.INCONCLUSIVE]
    assert len(inconclusive_deltas) == 1
    assert inconclusive_deltas[0].missing_facts[0].reason == MissingReason.SEQUENCE_GAP

    assessment = stream_evaluator.get_assessment(email_contract.name)
    assert assessment.verdict == EvidenceVerdict.INCONCLUSIVE


def test_memory_boundness_stress():
    """Stress test: feeding 100,000 events over a sliding window keeps retained footprint strictly bounded."""
    contract = EvidenceContract(
        name="sliding-test",
        version="1.0",
        rule=ContractRule(
            operator=ContractOperator.EVENTUALLY_WITHIN,
            target_operation="step.a",
            required_operation="step.b",
            max_window_seconds=10.0,
        ),
    )

    stream_evaluator = StreamingContractEvaluator(
        contracts=[contract],
        max_window_seconds=10.0,
        lateness_tolerance_seconds=2.0,
    )

    t_start = datetime(2026, 10, 20, 10, 0, 0, tzinfo=UTC)
    total_events = 100_000

    # Stream 100,000 events advancing 0.1s each = 10,000 seconds of trace
    for i in range(total_events):
        t_curr = t_start + timedelta(seconds=i * 0.1)
        evt = make_test_event(
            f"evt-{i}",
            "telemetry.tick",
            t_curr,
            f"obs-{i}",
        )
        stream_evaluator.ingest(evt)

    # Sliding window is 10s + 2s lateness = 12s (~120 events). Retained events must be bounded << total_events
    retained = stream_evaluator.retained_count
    assert retained < 500, (
        f"Expected bounded retention (<500 events), got {retained} out of {total_events}"
    )


def test_latency_benchmark_with_50_active_contracts():
    """Benchmark: median per-event latency must be < 0.5ms with 50 active contracts."""
    contracts = [
        EvidenceContract(
            name=f"contract-{i}",
            version="1.0",
            rule=ContractRule(
                operator=ContractOperator.PRECEDING_EVENT
                if i % 2 == 0
                else ContractOperator.EVENTUALLY_WITHIN,
                target_operation=f"target.op.{i}",
                required_operation=f"required.op.{i}",
                max_window_seconds=30.0,
                join_on=("session_id",),
            ),
        )
        for i in range(50)
    ]

    stream_evaluator = StreamingContractEvaluator(contracts=contracts)
    t_start = datetime(2026, 10, 20, 10, 0, 0, tzinfo=UTC)

    latencies: list[float] = []
    # Ingest 1,000 events across the 50 contract operations
    for i in range(1000):
        t_curr = t_start + timedelta(milliseconds=i * 50)
        c_idx = i % 50
        op = f"target.op.{c_idx}" if (i // 50) % 2 == 0 else f"required.op.{c_idx}"
        evt = make_test_event(
            f"bench-{i}",
            op,
            t_curr,
            f"obs-{i}",
            attrs={"session_id": f"sess-{i % 10}"},
        )
        t0 = time.perf_counter()
        stream_evaluator.ingest(evt)
        t1 = time.perf_counter()
        latencies.append((t1 - t0) * 1000.0)  # ms

    latencies.sort()
    median_latency_ms = latencies[len(latencies) // 2]
    assert median_latency_ms < 0.5, f"Median latency {median_latency_ms:.3f}ms exceeds target 0.5ms"


def test_panopti_guard_streaming_evaluator_integration():
    """Verify PanoptiGuard attaches and exposes streaming_evaluator."""
    stream_evaluator = StreamingContractEvaluator()
    guard = PanoptiGuard(streaming_evaluator=stream_evaluator)
    assert guard.streaming_evaluator is stream_evaluator

    guard2 = PanoptiGuard()
    assert guard2.streaming_evaluator is None
    guard2.streaming_evaluator = stream_evaluator
    assert guard2.streaming_evaluator is stream_evaluator


@pytest.mark.parametrize("buffered", [False, True], ids=["pending", "buffered"])
@pytest.mark.parametrize("offset", [-30.001, -30, -1, 0, 1, 5, 5.001, None])
def test_preceding_witness_occurrence_window(payment_contract, buffered, offset):
    """Arrival lateness must not extend the inclusive preceding occurrence window."""
    contract = replace(payment_contract, rule=replace(payment_contract.rule, max_window_seconds=30))
    evaluator = StreamingContractEvaluator(contracts=[contract], lateness_tolerance_seconds=5)
    t0 = datetime(2026, 11, 1, 10, tzinfo=UTC)
    target = make_test_event(
        "target", "payments.transfer", t0, "obs-target", {"transaction_id": "tx"}
    )
    witness = make_test_event(
        "approval", "approval.granted", t0, "obs-approval", {"transaction_id": "tx"}
    )
    witness = replace(
        witness,
        time=TemporalInfo(start=t0 + timedelta(seconds=offset) if offset is not None else None),
    )
    events = [witness, target] if buffered else [target, witness]
    deltas = [delta for event in events for delta in evaluator.ingest(event)]
    supported = offset is not None and -30 <= offset <= 0

    if supported:
        assert len(deltas) == 1
        delta = deltas[0]
        assert delta.contract_name == contract.name
        assert delta.target_event_id == target.event_id
        assert delta.previous_state == ObligationState.PENDING
        assert delta.current_state == ObligationState.SUPPORTED
        assert delta.verdict == EvidenceVerdict.SUPPORTED
        assert set(delta.witness_ids) == {"obs-target", "obs-approval"}
        assert evaluator.pending_count == 0
    else:
        assert deltas == []
        assert evaluator.pending_count == 1
        assert evaluator.get_pending_obligations()[0].state == ObligationState.PENDING

    assessment = evaluator.assess()[0]
    assert assessment.verdict == (
        EvidenceVerdict.SUPPORTED if supported else EvidenceVerdict.INCONCLUSIVE
    )
    assert set(assessment.support_obs_ids) == (
        {"obs-target", "obs-approval"} if supported else set()
    )
    assert evaluator.ingest(witness) == []  # retained duplicate cannot emit another transition
    if offset == 1:
        assert evaluate_contract(events, contract).verdict == EvidenceVerdict.REFUTED


@pytest.mark.parametrize(
    "target_naive,witness_naive", [(False, False), (True, False), (False, True), (True, True)]
)
def test_preceding_witness_timezone_normalization(payment_contract, target_naive, witness_naive):
    """Naive timestamps mean UTC; offset-aware instants retain their actual meaning."""
    evaluator = StreamingContractEvaluator(contracts=[payment_contract])
    t0 = datetime(2026, 11, 1, 10, tzinfo=UTC)
    target_time = (
        t0.replace(tzinfo=None) if target_naive else t0.astimezone(timezone(timedelta(hours=-4)))
    )
    witness_time = t0 - timedelta(seconds=1)
    witness_time = (
        witness_time.replace(tzinfo=None)
        if witness_naive
        else witness_time.astimezone(timezone(timedelta(hours=5, minutes=30)))
    )
    target = make_test_event(
        "target", "payments.transfer", t0, "obs-target", {"transaction_id": "tx"}
    )
    witness = make_test_event(
        "approval", "approval.granted", t0, "obs-approval", {"transaction_id": "tx"}
    )
    target = replace(target, time=TemporalInfo(start=target_time))
    witness = replace(witness, time=TemporalInfo(start=witness_time))
    assert evaluator.ingest(target) == []
    deltas = evaluator.ingest(witness)
    assert len(deltas) == 1
    assert deltas[0].verdict == EvidenceVerdict.SUPPORTED
    assert set(deltas[0].witness_ids) == {"obs-target", "obs-approval"}
    assert evaluator.assess()[0].verdict == EvidenceVerdict.SUPPORTED


@pytest.mark.parametrize("witness_time", [None, datetime(1970, 1, 1, tzinfo=UTC)])
def test_preceding_undated_target_cannot_be_supported(payment_contract, witness_time):
    evaluator = StreamingContractEvaluator(contracts=[payment_contract])
    t0 = datetime(2026, 11, 1, 10, tzinfo=UTC)
    target = make_test_event(
        "target", "payments.transfer", t0, "obs-target", {"transaction_id": "tx"}
    )
    target = replace(target, time=TemporalInfo(start=None))
    witness = make_test_event(
        "approval", "approval.granted", t0, "obs-approval", {"transaction_id": "tx"}
    )
    witness = replace(witness, time=TemporalInfo(start=witness_time))
    assert evaluator.ingest(target) == []
    assert all(d.verdict != EvidenceVerdict.SUPPORTED for d in evaluator.ingest(witness))
    assessment = evaluator.assess()[0]
    assert assessment.verdict == EvidenceVerdict.INCONCLUSIVE
    assert assessment.support_obs_ids == ()


def test_preceding_invalid_candidates_leave_room_for_valid_delayed_witness(payment_contract):
    evaluator = StreamingContractEvaluator(contracts=[payment_contract])
    t0 = datetime(2026, 11, 1, 10, tzinfo=UTC)
    target = make_test_event(
        "target", "payments.transfer", t0, "obs-target", {"transaction_id": "tx"}
    )
    assert evaluator.ingest(target) == []
    for eid, op, offset, tx in [
        ("later", "approval.granted", 1, "tx"),
        ("wrong-op", "other.operation", -1, "tx"),
        ("wrong-tx", "approval.granted", -1, "other"),
    ]:
        assert (
            evaluator.ingest(
                make_test_event(
                    eid, op, t0 + timedelta(seconds=offset), eid, {"transaction_id": tx}
                )
            )
            == []
        )
        assert evaluator.pending_count == 1
    valid = make_test_event(
        "valid",
        "approval.granted",
        t0 - timedelta(seconds=1),
        "obs-valid",
        {"transaction_id": "tx"},
    )
    deltas = evaluator.ingest(valid)
    assert len(deltas) == 1
    assert set(deltas[0].witness_ids) == {"obs-target", "obs-valid"}
    assert evaluator.ingest(valid) == []
    assessment = evaluator.assess()[0]
    assert assessment.verdict == EvidenceVerdict.SUPPORTED
    assert set(assessment.support_obs_ids) == {"obs-target", "obs-valid"}


def test_preceding_each_pending_target_uses_its_own_time(payment_contract):
    evaluator = StreamingContractEvaluator(contracts=[payment_contract])
    t0 = datetime(2026, 11, 1, 10, tzinfo=UTC)
    for eid, offset in [("first", 0), ("second", 2)]:
        assert (
            evaluator.ingest(
                make_test_event(
                    eid,
                    "payments.transfer",
                    t0 + timedelta(seconds=offset),
                    eid,
                    {"transaction_id": "tx"},
                )
            )
            == []
        )
    deltas = evaluator.ingest(
        make_test_event(
            "approval",
            "approval.granted",
            t0 + timedelta(seconds=1),
            "obs-approval",
            {"transaction_id": "tx"},
        )
    )
    assert [d.target_event_id for d in deltas] == ["second"]
    assert set(deltas[0].witness_ids) == {"second", "obs-approval"}
    assert [ob.target_event.event_id for ob in evaluator.get_pending_obligations()] == ["first"]
    assert evaluator.assess()[0].verdict == EvidenceVerdict.INCONCLUSIVE


@pytest.mark.parametrize("operator", list(ContractOperator))
@pytest.mark.parametrize("offset,supported", [(0, True), (30, True), (30.001, False)])
def test_temporal_window_expiration_and_future_contracts(
    email_contract, operator, offset, supported
):
    contract = replace(email_contract, rule=replace(email_contract.rule, operator=operator))
    # Preceding uses a zero-width window here to check equality independently of lateness.
    if operator == ContractOperator.PRECEDING_EVENT:
        contract = replace(contract, rule=replace(contract.rule, max_window_seconds=0))
        supported = offset == 0
    evaluator = StreamingContractEvaluator(contracts=[contract], lateness_tolerance_seconds=5)
    t0 = datetime(2026, 11, 1, 10, tzinfo=UTC)
    target = make_test_event("target", "order.placed", t0, "obs-target", {"order_id": "order"})
    witness = make_test_event(
        "witness",
        "email.sent",
        t0 + timedelta(seconds=offset),
        "obs-witness",
        {"order_id": "order"},
    )
    assert evaluator.ingest(target) == []
    deltas = evaluator.ingest(witness)
    assert any(d.verdict == EvidenceVerdict.SUPPORTED for d in deltas) == supported
    tick = make_test_event("tick", "heartbeat", t0 + timedelta(seconds=60))
    expired = evaluator.ingest(tick)
    assert evaluator.pending_count == 0
    if not supported:
        assert len(expired) + len(deltas) == 1
        assert (expired + deltas)[0].verdict == EvidenceVerdict.INCONCLUSIVE
    assessment = evaluator.assess()[0]
    assert assessment.verdict == (
        EvidenceVerdict.SUPPORTED if supported else EvidenceVerdict.INCONCLUSIVE
    )
    assert set(assessment.support_obs_ids) == (
        {"obs-target", "obs-witness"} if supported else set()
    )


def test_out_of_order_expired_events_are_evicted():
    """Expired events arriving behind newer events must be evicted from buffer and indices (#850)."""
    start = datetime(2026, 1, 1, tzinfo=UTC)

    def make_evt(name: str, seconds: int):
        return make_test_event(name, "tool.done", start + timedelta(seconds=seconds))

    # 1. Chronological vs reversed delivery retain only the in-window event
    ordered = StreamingContractEvaluator(max_window_seconds=10, lateness_tolerance_seconds=5)
    ordered.ingest(make_evt("old", 80))
    ordered.ingest(make_evt("fresh", 100))
    assert ordered.retained_count == 1

    reversed_eval = StreamingContractEvaluator(max_window_seconds=10, lateness_tolerance_seconds=5)
    reversed_eval.ingest(make_evt("fresh", 100))
    reversed_eval.ingest(make_evt("old", 80))
    assert reversed_eval.retained_count == 1
    assert ("tool.done", None) in reversed_eval._events_by_op_join
    assert [e.event_id for e in reversed_eval._events_by_op_join[("tool.done", None)]] == ["fresh"]

    # 2. Boundary: event exactly on horizon (T+85) is retained; T+84 is evicted
    boundary = StreamingContractEvaluator(max_window_seconds=10, lateness_tolerance_seconds=5)
    boundary.ingest(make_evt("fresh", 100))
    boundary.ingest(make_evt("on-horizon", 85))
    boundary.ingest(make_evt("before-horizon", 84))
    assert boundary.retained_count == 2
    assert set(boundary._events.keys()) == {"fresh", "on-horizon"}

    # 3. Backlog of expired events does not grow memory while watermark is fixed
    for i in range(200):
        reversed_eval.ingest(make_evt(f"backlog-{i}", 80))
    assert reversed_eval.retained_count == 1
