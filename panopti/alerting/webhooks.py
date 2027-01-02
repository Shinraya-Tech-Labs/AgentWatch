"""Lightweight standard-library Discord and Slack webhook notification dispatcher."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from datetime import UTC, datetime
from typing import Any

DEFAULT_TIMEOUT_SECONDS = 3.0
DISCORD_DANGER_COLOR = 0xEF4444


def _event_fields(event_data: dict[str, Any]) -> tuple[str, str, str, str]:
    rule = str(event_data.get("rule") or event_data.get("matched_rule") or "sentinel_veto")
    tool = str(event_data.get("tool_name") or event_data.get("tool") or "unknown_tool")
    reason = str(event_data.get("reason") or event_data.get("message") or "Pre-execution veto triggered")
    timestamp = str(event_data.get("timestamp") or datetime.now(UTC).isoformat())
    return rule, tool, reason, timestamp


def build_slack_payload(event_data: dict[str, Any]) -> dict[str, Any]:
    """Build a Slack Block Kit alert payload for a Panopti Sentinel veto."""
    rule, tool, reason, timestamp = _event_fields(event_data)
    return {
        "text": f"[Panopti Sentinel] Blocked {tool} (rule: {rule})",
        "blocks": [
            {
                "type": "header",
                "text": {"type": "plain_text", "text": "Panopti Active Sentinel Alert"},
            },
            {
                "type": "section",
                "fields": [
                    {"type": "mrkdwn", "text": f"*Tool:*\n`{tool}`"},
                    {"type": "mrkdwn", "text": f"*Matched Rule:*\n`{rule}`"},
                    {"type": "mrkdwn", "text": f"*Reason:*\n{reason}"},
                    {"type": "mrkdwn", "text": f"*Timestamp:*\n{timestamp}"},
                ],
            },
        ],
    }


def build_discord_payload(event_data: dict[str, Any]) -> dict[str, Any]:
    """Build a Discord embed payload with red danger border and matched invariant rule."""
    rule, tool, reason, timestamp = _event_fields(event_data)
    return {
        "embeds": [
            {
                "title": "Panopti Active Sentinel Veto",
                "description": reason,
                "color": DISCORD_DANGER_COLOR,
                "timestamp": timestamp,
                "fields": [
                    {"name": "Tool", "value": f"`{tool}`", "inline": True},
                    {"name": "Matched Invariant Rule", "value": f"`{rule}`", "inline": True},
                ],
            }
        ]
    }


def _post_json(webhook_url: str, payload: dict[str, Any], timeout: float = DEFAULT_TIMEOUT_SECONDS) -> bool:
    if not webhook_url or not webhook_url.startswith(("http://", "https://")):
        return False
    bounded_timeout = min(max(timeout, 0.1), DEFAULT_TIMEOUT_SECONDS)
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(  # noqa: S310
        webhook_url,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "Panopti-Sentinel/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=bounded_timeout) as resp:  # noqa: S310  # nosec B310
            return 200 <= getattr(resp, "status", 200) < 300
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False


def send_slack_alert(
    webhook_url: str,
    event_data: dict[str, Any],
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> bool:
    """Send a Slack Block Kit alert payload; fail gracefully on timeout or network error."""
    return _post_json(webhook_url, build_slack_payload(event_data), timeout=timeout)


def send_discord_alert(
    webhook_url: str,
    event_data: dict[str, Any],
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> bool:
    """Send a Discord embed alert payload; fail gracefully on timeout or network error."""
    return _post_json(webhook_url, build_discord_payload(event_data), timeout=timeout)
