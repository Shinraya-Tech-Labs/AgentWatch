import pytest
from typer.testing import CliRunner

from panoptis.cli.main import app


@pytest.mark.parametrize("command", ["replay", "score"])
@pytest.mark.parametrize(
    "content",
    [b"", b"{broken", b"[1, 2, 3]", b"{}", b"\xff\xfe\x00\x01"],
)
def test_invalid_session_file(tmp_path, command, content):
    path = tmp_path / "session.json"
    path.write_bytes(content)

    result = CliRunner().invoke(app, ["session", command, str(path)])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "session file" in result.output


@pytest.mark.parametrize("command", ["replay", "score"])
def test_session_path_is_a_folder(tmp_path, command):
    result = CliRunner().invoke(app, ["session", command, str(tmp_path)])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)


def test_rbac_validate_non_utf8_file(tmp_path):
    path = tmp_path / "policy.yaml"
    path.write_bytes(b"\xff\xfe\x00\x01")

    result = CliRunner().invoke(app, ["protect", "rbac", "validate", str(path)])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "cannot read" in result.output
