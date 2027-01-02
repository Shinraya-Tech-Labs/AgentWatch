import pytest
from typer.testing import CliRunner

from panoptis.cli.main import app

runner = CliRunner()


@pytest.mark.parametrize(
    "args",
    [
        ["runs", "--limit", "0"],
        ["runs", "--limit", "-1"],
        ["session", "list", "--limit", "0"],
        ["session", "list", "--limit", "-1"],
        ["protect", "control", "history", "--limit", "0"],
        ["protect", "control", "history", "--limit", "-1"],
        ["protect", "decisions", "--limit", "0"],
        ["protect", "decisions", "--limit", "-1"],
    ],
)
def test_limit_rejects_non_positive_values(args: list[str]) -> None:
    result = runner.invoke(app, args, env={"NO_COLOR": "1", "TERM": "dumb"})
    assert result.exit_code == 2
    assert "Invalid value for '--limit'" in result.output
