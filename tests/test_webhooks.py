"""Unit tests for the Discord and Slack webhook notification dispatcher."""

from __future__ import annotations

import json
import unittest
import urllib.error
from unittest.mock import MagicMock, patch

from panopti.alerting.webhooks import (
    DISCORD_DANGER_COLOR,
    send_discord_alert,
    send_slack_alert,
)


class TestWebhookDispatcher(unittest.TestCase):
    def test_send_slack_alert_formats_block_kit_payload(self) -> None:
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_resp

        event = {
            "tool_name": "execute_sql",
            "rule": "no_destructive_sql",
            "reason": "Blocked DROP TABLE in production",
            "timestamp": "2026-12-16T09:00:00+00:00",
        }
        with patch("panopti.alerting.webhooks.urllib.request.urlopen", return_value=mock_cm) as mock_open:
            ok = send_slack_alert("https://hooks.slack.com/services/T000/B000/XXXX", event)

        self.assertTrue(ok)
        req = mock_open.call_args[0][0]
        self.assertEqual(mock_open.call_args[1]["timeout"], 3.0)
        payload = json.loads(req.data.decode("utf-8"))
        self.assertIn("blocks", payload)
        self.assertEqual(payload["blocks"][0]["type"], "header")
        fields_text = " ".join(f["text"] for f in payload["blocks"][1]["fields"])
        self.assertIn("execute_sql", fields_text)
        self.assertIn("no_destructive_sql", fields_text)

    def test_send_discord_alert_formats_red_embed_payload(self) -> None:
        mock_resp = MagicMock()
        mock_resp.status = 204
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_resp

        event = {
            "tool_name": "delete_bucket",
            "matched_rule": "require_hitl_infra",
            "reason": "Unauthorized bucket deletion blocked",
            "timestamp": "2026-12-16T09:00:00+00:00",
        }
        with patch("panopti.alerting.webhooks.urllib.request.urlopen", return_value=mock_cm) as mock_open:
            ok = send_discord_alert("https://discord.com/api/webhooks/123/abc", event)

        self.assertTrue(ok)
        req = mock_open.call_args[0][0]
        payload = json.loads(req.data.decode("utf-8"))
        embed = payload["embeds"][0]
        self.assertEqual(embed["color"], DISCORD_DANGER_COLOR)
        self.assertEqual(embed["timestamp"], "2026-12-16T09:00:00+00:00")
        self.assertEqual(embed["fields"][1]["value"], "`require_hitl_infra`")

    def test_timeout_and_network_errors_return_false_gracefully(self) -> None:
        with patch(
            "panopti.alerting.webhooks.urllib.request.urlopen",
            side_effect=urllib.error.URLError("timed out"),
        ):
            self.assertFalse(send_slack_alert("https://hooks.slack.com/services/a/b/c", {}))
            self.assertFalse(send_discord_alert("https://discord.com/api/webhooks/1/2", {}))

    def test_invalid_webhook_url_returns_false_without_request(self) -> None:
        with patch("panopti.alerting.webhooks.urllib.request.urlopen") as mock_open:
            self.assertFalse(send_slack_alert("", {}))
            self.assertFalse(send_discord_alert("ftp://invalid.local/hook", {}))
            mock_open.assert_not_called()


if __name__ == "__main__":
    unittest.main()
