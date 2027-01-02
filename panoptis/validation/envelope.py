"""Pre-flight validation for computational events and evidence envelopes."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

JITTER_TOLERANCE_SECONDS = 1.0
_EVENT_FIELDS = ("event_id", "tenant_id", "interp_id", "normalizer", "kind", "operation", "time")
_EVIDENCE_FIELDS = (
    "obs_id",
    "tenant_id",
    "sensor",
    "source_kind",
    "received_at",
    "payload_sha256",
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
    key = ordering_key or event.get("thread_id") or event.get("stream_id") or event.get("trace_id")
    attrs = event.get("attributes")
    if not key and isinstance(attrs, Mapping):
        key = attrs.get("thread_id") or attrs.get("stream_id")
    run = event.get("run_key")
    if key:
        return str(key)
    return ":".join(map(str, run)) if isinstance(run, (list, tuple)) and run else None


def validate_event_stream(
    events: Iterable[dict[str, Any]],
    jitter_tolerance_seconds: float = JITTER_TOLERANCE_SECONDS,
) -> ValidationReport:
    """Validate event/evidence envelopes, duplicate IDs, and per-stream timestamp order."""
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

        evidence = "obs_id" in event and "event_id" not in event
        required = _EVIDENCE_FIELDS if evidence else _EVENT_FIELDS
        identifier = event.get("obs_id" if evidence else "event_id")
        identifier = str(identifier) if identifier is not None else None
        invalid = False

        for name in required:
            if event.get(name) is None:
                invalid = True
                report.warnings.append(
                    ValidationWarning(
                        "MISSING_FIELD",
                        f"Missing required field '{name}'.",
                        identifier,
                    )
                )

        if identifier is not None:
            if identifier in seen:
                invalid = True
                report.warnings.append(
                    ValidationWarning(
                        "DUPLICATE_EVENT_ID",
                        f"Duplicate identifier '{identifier}'.",
                        identifier,
                    )
                )
            seen.add(identifier)

        if evidence:
            raw_time = event.get("observed_at")
            sensor = event.get("sensor")
            stream = sensor.get("instance_id") if isinstance(sensor, Mapping) else None
        else:
            temporal = event.get("time")
            raw_time = (
                temporal.get("start") if isinstance(temporal, Mapping) else event.get("timestamp")
            )
            order = temporal.get("ordering_key") if isinstance(temporal, Mapping) else None
            stream = _stream_key(event, order)

        if raw_time is not None:
            stamp = _timestamp(raw_time)
            if stamp is None:
                invalid = True
                report.warnings.append(
                    ValidationWarning(
                        "INVALID_TIMESTAMP",
                        "Timestamp is not valid ISO-8601.",
                        identifier,
                    )
                )
            elif stream:
                previous = last.get(str(stream))
                delta = (stamp - previous).total_seconds() if previous else 0
                if previous and delta < -jitter_tolerance_seconds:
                    invalid = True
                    report.warnings.append(
                        ValidationWarning(
                            "CLOCK_SKEW_DETECTED",
                            f"Timestamp moved backwards by {-delta:.3f}s on stream '{stream}'.",
                            identifier,
                        )
                    )
                if previous is None or stamp > previous:
                    last[str(stream)] = stamp

        report.invalid_count += int(invalid)
    return report
