import json

from typer.testing import CliRunner

from panoptis.cli.main import app

runner = CliRunner()


def test_protect_control_history_json_option_exists() -> None:
    result = runner.invoke(app, ["protect", "control", "history", "--help"])
    assert result.exit_code == 0
    assert "--json" in result.output


def test_protect_control_history_json_output() -> None:
    result = runner.invoke(app, ["protect", "control", "history", "--limit", "5", "--json"])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert isinstance(data, (list, dict))
