"""Pre-flight validation for computational events and evidence envelopes."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from panoptis.events.model import EventKind, EventStatus

JITTER_TOLERANCE_SECONDS = 1.0
_EVENT_FIELDS = (
    "event_id",
    "tenant_id",
    "interp_id",
    "normalizer",
    "derived_from",
    "kind",
    "operation",
    "status",
    "time",
)
_EVIDENCE_FIELDS = (
    "obs_id",
    "tenant_id",
    "sensor",
    "source_kind",
    "received_at",
    "payload_sha256",
    "clock",
)


@dataclass(frozen=True, slots=True)
class ValidationWarning:
    code: str
    message: str
    event_id: str | None = None


@dataclass(slots=True)
class ValidationReport:
    total: int = 0
    invalid_count: int = 0
    warnings: list[ValidationWarning] = field(default_factory=list)

    @property
    def valid(self) -> bool:
        return not self.warnings

    @property
    def valid_count(self) -> int:
        return self.total - self.invalid_count


def _timestamp(value: Any) -> datetime | None:
    try:
        parsed = (
            value
            if isinstance(value, datetime)
            else datetime.fromisoformat(value.replace("Z", "+00:00"))
        )
    except (AttributeError, TypeError, ValueError):
        return None
    parsed = parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed
    return parsed.astimezone(UTC)


def _stream_key(event: Mapping[str, Any], ordering_key: Any = None) -> str | None:
    """Resolve a stable stream identity, excluding the per-event sequence suffix."""
    for name in ("thread_id", "stream_id", "trace_id"):
        value = event.get(name)
        if value:
            return str(value)

    attrs = event.get("attributes")
    if isinstance(attrs, Mapping):
        for name in ("thread_id", "stream_id", "trace_id", "sensor_id"):
            value = attrs.get(name)
            if value:
                return str(value)

    run = event.get("run_key")
    if isinstance(run, (list, tuple)) and run:
        return ":".join(map(str, run))

    if isinstance(ordering_key, str) and ":" in ordering_key:
        stream, _, _sequence = ordering_key.rpartition(":")
        return stream or None
    return None


def validate_event_stream(
    events: Iterable[dict[str, Any]],
    jitter_tolerance_seconds: float = JITTER_TOLERANCE_SECONDS,
) -> ValidationReport:
    """Validate envelope schemas, duplicate IDs, timestamps, and per-stream ordering."""
    if (
        not isinstance(jitter_tolerance_seconds, (int, float))
        or not math.isfinite(jitter_tolerance_seconds)
        or jitter_tolerance_seconds < 0
    ):
        raise ValueError("jitter_tolerance_seconds must be a finite, non-negative number")

    report, seen, last = ValidationReport(), set(), {}

    for event in events:
        report.total += 1
        if not isinstance(event, Mapping):
            report.invalid_count += 1
            report.warnings.append(
                ValidationWarning("MISSING_FIELD", "Envelope must be a mapping.")
            )
            continue

        evidence = "event_id" not in event and any(
            name in event for name in ("obs_id", "sensor", "source_kind", "received_at", "clock")
        )
        required = _EVIDENCE_FIELDS if evidence else _EVENT_FIELDS
        id_field = "obs_id" if evidence else "event_id"
        identifier = event.get(id_field)
        identifier = str(identifier) if identifier is not None else None
        invalid = False

        def warn(code: str, message: str) -> None:
            nonlocal invalid
            invalid = True
            report.warnings.append(ValidationWarning(code, message, identifier))

        for name in required:
            if event.get(name) is None:
                warn("MISSING_FIELD", f"Missing required field '{name}'.")

        if identifier is not None:
            if identifier in seen:
                warn("DUPLICATE_EVENT_ID", f"Duplicate identifier '{identifier}'.")
            seen.add(identifier)

        stream: Any = None
        ordering_field: str | None = None
        timestamp_fields: list[tuple[str, Any]] = []

        if evidence:
            for name in ("obs_id", "tenant_id", "source_kind", "payload_sha256"):
                if event.get(name) is not None and not isinstance(event[name], str):
                    warn("INVALID_FIELD_TYPE", f"Field '{name}' must be a string.")

            sensor = event.get("sensor")
            if not isinstance(sensor, Mapping):
                warn("MISSING_FIELD", "Field 'sensor' must be a mapping.")
                sensor = {}
            for name in ("sensor_type", "sensor_version", "instance_id"):
                value = sensor.get(name)
                if not isinstance(value, str) or not value:
                    warn("INVALID_FIELD_TYPE", f"Field 'sensor.{name}' must be a non-empty string.")

            clock = event.get("clock")
            if not isinstance(clock, Mapping):
                warn("MISSING_FIELD", "Field 'clock' must be a mapping.")
            elif not isinstance(clock.get("source"), str) or not clock.get("source"):
                warn("INVALID_FIELD_TYPE", "Field 'clock.source' must be a non-empty string.")

            stream = sensor.get("instance_id")
            timestamp_fields.append(("received_at", event.get("received_at")))
            if event.get("observed_at") is not None:
                timestamp_fields.append(("observed_at", event.get("observed_at")))
                ordering_field = "observed_at"
        else:
            for name in ("event_id", "tenant_id", "interp_id", "normalizer", "operation"):
                value = event.get(name)
                if value is not None and (not isinstance(value, str) or not value):
                    warn("INVALID_FIELD_TYPE", f"Field '{name}' must be a non-empty string.")

            parents = event.get("derived_from")
            if parents is not None and (
                not isinstance(parents, (list, tuple))
                or any(not isinstance(parent, str) for parent in parents)
            ):
                warn("INVALID_FIELD_TYPE", "Field 'derived_from' must be a list of strings.")

            if event.get("kind") is not None:
                try:
                    EventKind(event["kind"])
                except (TypeError, ValueError):
                    warn("INVALID_FIELD_TYPE", "Field 'kind' must be a valid EventKind value.")

            if event.get("status") is not None:
                try:
                    EventStatus(event["status"])
                except (TypeError, ValueError):
                    warn("INVALID_FIELD_TYPE", "Field 'status' must be a valid EventStatus value.")

            temporal = event.get("time")
            if not isinstance(temporal, Mapping):
                warn("MISSING_FIELD", "Field 'time' must be a mapping.")
                temporal = {}
            else:
                if temporal.get("basis") is not None and not isinstance(temporal["basis"], str):
                    warn("INVALID_FIELD_TYPE", "Field 'time.basis' must be a string.")
                if temporal.get("ordering_key") is not None and not isinstance(
                    temporal["ordering_key"], str
                ):
                    warn("INVALID_FIELD_TYPE", "Field 'time.ordering_key' must be a string.")
            stream = _stream_key(event, temporal.get("ordering_key"))
            for name in ("start", "end"):
                if temporal.get(name) is not None:
                    timestamp_fields.append((f"time.{name}", temporal[name]))
            ordering_field = "time.start"

        for field_name, raw_time in timestamp_fields:
            if raw_time is None:
                if field_name == "received_at":
                    warn("MISSING_FIELD", "Missing required field 'received_at'.")
                continue
            stamp = _timestamp(raw_time)
            if stamp is None:
                warn("INVALID_TIMESTAMP", f"Timestamp field '{field_name}' is not valid ISO-8601.")
                continue
            if field_name != ordering_field or not stream:
                continue

            stream_id = str(stream)
            previous = last.get(stream_id)
            delta = (stamp - previous).total_seconds() if previous else 0
            if previous and delta < -jitter_tolerance_seconds:
                warn(
                    "CLOCK_SKEW_DETECTED",
                    f"Timestamp moved backwards by {-delta:.3f}s on stream '{stream_id}'.",
                )
            if previous is None or stamp > previous:
                last[stream_id] = stamp

        report.invalid_count += int(invalid)

    return report
