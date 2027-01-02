import os
import subprocess
import sys

import pytest

from panoptis.api.middleware.rate_limiter import RateLimiter


@pytest.mark.parametrize("window", [0, -1])
def test_rate_limiter_rejects_non_positive_window(window):
    with pytest.raises(ValueError, match="window_sec"):
        RateLimiter(window_sec=window)


def test_rate_limiter_accepts_positive_window():
    assert RateLimiter(window_sec=1).window_sec == 1


@pytest.mark.parametrize("window", ["0", "-1"])
def test_server_rejects_non_positive_window(window):
    result = subprocess.run(
        [sys.executable, "-c", "import panoptis.api.server"],
        env={**os.environ, "API_RATE_LIMIT_WINDOW_SEC": window},
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "API_RATE_LIMIT_WINDOW_SEC must be positive" in result.stderr
