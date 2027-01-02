import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from panoptis.alerting.engine import AlertingEngine

URL = "https://hooks.example.com/services/FAKE-SECRET"


@pytest.mark.parametrize(
    "outcome",
    [
        {"side_effect": httpx.ConnectError(f"cannot reach {URL}")},
        {"return_value": httpx.Response(404, request=httpx.Request("POST", URL))},
    ],
)
async def test_failed_delivery_does_not_log_the_url(caplog, outcome):
    engine = AlertingEngine.__new__(AlertingEngine)
    engine._config = SimpleNamespace(webhook_signing_secret=None)

    with patch.object(httpx.AsyncClient, "post", AsyncMock(**outcome)):
        assert await engine._post(URL, {}, max_retries=1) is False

    assert "hooks.example.com" in caplog.text
    assert "FAKE-SECRET" not in caplog.text


async def test_httpx_info_log_does_not_show_the_url(caplog):
    caplog.set_level(logging.INFO)
    engine = AlertingEngine.__new__(AlertingEngine)
    engine._config = SimpleNamespace(webhook_signing_secret=None)
    fake = AsyncMock(return_value=httpx.Response(404))

    with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", fake):
        assert await engine._post(URL, {}, max_retries=1) is False

    assert "HTTP Request: POST https://hooks.example.com/[redacted]" in caplog.text
    assert "FAKE-SECRET" not in caplog.text
