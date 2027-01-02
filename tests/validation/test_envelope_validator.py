from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from panoptis.validation.envelope import validate_event_stream


def _event(
    event_id: str,
    at: datetime,
    stream: str = "worker-1",
    sequence: int = 1,
) -> dict[str, object]:
    return {
        "event_id": event_id,
        "tenant_id": "tenant",
        "interp_id": "interp",
        "normalizer": "test@1",
        "derived_from": [],
        "status": "OK",
        "kind": "TOOL_INVOCATION",
        "operation": "tool.call",
        "time": {
            "start": at.isoformat(),
            "ordering_key": f"{stream}:{sequence:012d}",
        },
    }


def _evidence() -> dict[str, object]:
    return {
        "obs_id": "obs-1",
        "tenant_id": "tenant",
        "sensor": {
            "sensor_type": "otel",
            "sensor_version": "1",
            "instance_id": "sensor-a",
        },
        "source_kind": "span",
        "received_at": "2026-01-01T00:00:00+00:00",
        "payload_sha256": "abc",
        "observed_at": "2026-01-01T00:00:00+00:00",
        "clock": {"source": "sensor"},
    }


def test_valid_monotonic_stream() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    report = validate_event_stream(
        [
            _event("e1", start, sequence=1),
            _event("e2", start + timedelta(seconds=1), sequence=2),
        ]
    )
    assert report.valid
    assert report.total == 2


def test_missing_required_fields_are_reported() -> None:
    report = validate_event_stream([{"event_id": "e1"}])
    assert {warning.code for warning in report.warnings} == {"MISSING_FIELD"}
    assert any("tenant_id" in warning.message for warning in report.warnings)
    assert any("derived_from" in warning.message for warning in report.warnings)


def test_duplicate_event_id_is_reported() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    report = validate_event_stream(
        [
            _event("same", start, sequence=1),
            _event("same", start + timedelta(seconds=1), sequence=2),
        ]
    )
    assert any(w.code == "DUPLICATE_EVENT_ID" and w.event_id == "same" for w in report.warnings)


def test_clock_skew_is_detected_across_per_event_ordering_keys() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    report = validate_event_stream(
        [
            _event("e1", start + timedelta(seconds=5), sequence=1),
            _event("e2", start, sequence=2),
        ]
    )
    assert any(w.code == "CLOCK_SKEW_DETECTED" and w.event_id == "e2" for w in report.warnings)


def test_small_negative_delta_within_jitter_is_accepted() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    report = validate_event_stream(
        [
            _event("e1", start + timedelta(milliseconds=500), sequence=1),
            _event("e2", start, sequence=2),
        ],
        jitter_tolerance_seconds=1,
    )
    assert not any(w.code == "CLOCK_SKEW_DETECTED" for w in report.warnings)


def test_streams_are_checked_independently() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    report = validate_event_stream(
        [
            _event("a1", start + timedelta(seconds=5), "stream-a", 1),
            _event("b1", start, "stream-b", 1),
        ]
    )
    assert not any(w.code == "CLOCK_SKEW_DETECTED" for w in report.warnings)


def test_explicit_stream_id_takes_precedence_over_ordering_key() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    first = _event("e1", start + timedelta(seconds=5), "sensor-a", 1)
    second = _event("e2", start, "sensor-b", 2)
    first["stream_id"] = "shared"
    second["stream_id"] = "shared"
    report = validate_event_stream([first, second])
    assert any(w.code == "CLOCK_SKEW_DETECTED" for w in report.warnings)


def test_invalid_timestamp_is_reported() -> None:
    event = _event("e1", datetime.now(UTC))
    event["time"] = {"start": "not-a-date", "ordering_key": "worker:1"}
    report = validate_event_stream([event])
    assert any(w.code == "INVALID_TIMESTAMP" for w in report.warnings)


def test_invalid_time_structure_is_reported() -> None:
    event = _event("e1", datetime.now(UTC))
    event["time"] = []
    report = validate_event_stream([event])
    assert any("time" in warning.message for warning in report.warnings)


def test_invalid_optional_end_timestamp_is_reported() -> None:
    event = _event("e1", datetime.now(UTC))
    event["time"] = {"start": None, "end": "not-a-date"}
    report = validate_event_stream([event])
    assert any("time.end" in warning.message for warning in report.warnings)


def test_invalid_jitter_tolerance_is_rejected() -> None:
    with pytest.raises(ValueError):
        validate_event_stream([], jitter_tolerance_seconds=-1)


def test_evidence_envelope_schema_is_supported() -> None:
    assert validate_event_stream([_evidence()]).valid


def test_missing_nested_sensor_fields_are_reported() -> None:
    event = _evidence()
    event["sensor"] = {}
    report = validate_event_stream([event])
    assert any("sensor.sensor_type" in warning.message for warning in report.warnings)
    assert any("sensor.sensor_version" in warning.message for warning in report.warnings)
    assert any("sensor.instance_id" in warning.message for warning in report.warnings)


def test_invalid_received_at_is_reported() -> None:
    event = _evidence()
    event["received_at"] = "not-a-date"
    report = validate_event_stream([event])
    assert any(
        warning.code == "INVALID_TIMESTAMP" and "received_at" in warning.message
        for warning in report.warnings
    )


def test_observed_at_is_optional() -> None:
    event = _evidence()
    event["observed_at"] = None
    assert validate_event_stream([event]).valid


def test_missing_nested_clock_source_is_reported() -> None:
    event = _evidence()
    event["clock"] = {}
    report = validate_event_stream([event])
    assert any("clock.source" in warning.message for warning in report.warnings)


def test_valid_count_counts_invalid_events_not_individual_warnings() -> None:
    report = validate_event_stream([{"event_id": "e1"}])
    assert report.total == 1
    assert report.valid_count == 0


def test_invalid_event_kind_and_derived_from_types_are_reported() -> None:
    event = _event("e1", datetime.now(UTC))
    event["kind"] = "NOT_A_REAL_KIND"
    event["derived_from"] = "obs-1"
    report = validate_event_stream([event])
    assert any("kind" in warning.message for warning in report.warnings)
    assert any("derived_from" in warning.message for warning in report.warnings)


def test_missing_obs_id_is_reported_for_evidence_shaped_envelope() -> None:
    event = _evidence()
    event.pop("obs_id")
    report = validate_event_stream([event])
    assert any("obs_id" in warning.message for warning in report.warnings)
    assert not any("event_id" in warning.message for warning in report.warnings)


def test_evidence_ordering_uses_observed_at_not_received_at() -> None:
    first = _evidence()
    second = _evidence()
    first["obs_id"] = "obs-1"
    second["obs_id"] = "obs-2"
    first["received_at"] = "2026-01-01T00:00:01+00:00"
    second["received_at"] = "2026-01-01T00:00:02+00:00"
    first["observed_at"] = "2026-01-01T00:00:05+00:00"
    second["observed_at"] = "2026-01-01T00:00:00+00:00"
    report = validate_event_stream([first, second])
    assert any(w.code == "CLOCK_SKEW_DETECTED" for w in report.warnings)
