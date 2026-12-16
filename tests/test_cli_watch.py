from typer.testing import CliRunner

from panoptis.cli.main import app

runner = CliRunner()


def test_watch_dry_run():
    result = runner.invoke(
        app,
        ["session", "watch", "hello", "--dry-run"],
    )

    assert result.exit_code == 0
    assert "DRY-RUN MODE" in result.stdout
    assert "Prompt:" in result.stdout
    assert "hello" in result.stdout
    assert "Model:" in result.stdout
    assert "claude-opus-4-5" in result.stdout
    assert "Safety:" in result.stdout
    assert "on" in result.stdout
    assert "Nothing was executed or written." in result.stdout


def test_watch_dry_run_no_safety():
    result = runner.invoke(
        app,
        ["session", "watch", "hello", "--dry-run", "--no-safety"],
    )

    assert result.exit_code == 0
    assert "DRY-RUN MODE" in result.stdout
    assert "DISABLED" in result.stdout
    assert "Safety:" in result.stdout
    assert "off" in result.stdout


def test_watch_dry_run_output_file(tmp_path):
    output = tmp_path / "session.json"

    result = runner.invoke(
        app,
        [
            "session",
            "watch",
            "hello",
            "--dry-run",
            "--output",
            str(output),
        ],
    )

    assert result.exit_code == 0
    assert "Path:" in result.stdout
    assert "Would save session to file" in result.stdout
    assert output.name in result.stdout.replace("\n", "")  # Rich wraps long paths


def test_watch_dry_run_displays_cost_and_token_ceilings():
    result = runner.invoke(
        app,
        [
            "session",
            "watch",
            "hello",
            "--dry-run",
            "--max-cost",
            "1.5",
            "--max-tokens",
            "500",
        ],
    )

    assert result.exit_code == 0
    assert "Max Tokens:" in result.stdout
    assert "500" in result.stdout
    assert "Max Cost:" in result.stdout
    assert "$1.5000 USD" in result.stdout


def test_watch_rejects_invalid_ceiling_values():
    for args in [
        ["session", "watch", "hello", "--max-tokens", "0"],
        ["session", "watch", "hello", "--max-tokens", "-5"],
        ["session", "watch", "hello", "--max-cost", "0"],
        ["session", "watch", "hello", "--max-cost", "-1.25"],
    ]:
        result = runner.invoke(app, args)
        assert result.exit_code == 2


def test_watch_rejects_ceilings_for_generic_agents():
    for agent in ("ollama", "opencode", "antigravity"):
        res = runner.invoke(
            app,
            ["session", "watch", "hello", "--agent", agent, "--max-tokens", "100"],
        )
        assert res.exit_code == 2
        assert "only supported for --agent claude" in res.stdout


def test_watch_rejects_max_cost_for_unknown_model():
    result = runner.invoke(
        app,
        [
            "session",
            "watch",
            "hello",
            "--model",
            "unlisted-model-v1",
            "--max-cost",
            "1.0",
        ],
    )
    assert result.exit_code == 2
    assert "DEFAULT_PRICING" in result.stdout


def test_watch_exits_1_and_emits_alert_when_max_tokens_exceeded(monkeypatch):
    import json
    import shutil

    monkeypatch.setattr(shutil, "which", lambda name: name)

    async def stream():
        yield (
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "id": "m1",
                        "content": [{"type": "text", "text": "hi"}],
                        "usage": {"input_tokens": 120, "output_tokens": 40},
                    },
                }
            ).encode()
            + b"\n"
        )

    class Proc:
        def __init__(self) -> None:
            self.returncode = None
            self.stderr = None
            self.stdout = stream()

        def terminate(self) -> None:
            self.returncode = -15

        def kill(self) -> None:
            self.returncode = -9

        async def wait(self) -> int:
            return self.returncode if self.returncode is not None else 0

    async def fake_exec(*argv, **kwargs):
        return Proc()

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)

    result = runner.invoke(
        app,
        ["session", "watch", "hello", "--max-tokens", "100"],
    )

    assert result.exit_code == 1
    assert "COST_LIMIT_EXCEEDED" in result.stdout
    assert "PANOPTIS Summary" in result.stdout


def test_watch_exits_0_when_within_max_tokens(monkeypatch):
    import json
    import shutil

    monkeypatch.setattr(shutil, "which", lambda name: name)

    async def stream():
        yield (
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "id": "m1",
                        "content": [{"type": "text", "text": "hi"}],
                        "usage": {"input_tokens": 40, "output_tokens": 20},
                    },
                }
            ).encode()
            + b"\n"
        )

    class Proc:
        def __init__(self) -> None:
            self.returncode = 0
            self.stderr = None
            self.stdout = stream()

        async def wait(self) -> int:
            return 0

    async def fake_exec(*argv, **kwargs):
        return Proc()

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)

    result = runner.invoke(
        app,
        ["session", "watch", "hello", "--max-tokens", "100"],
    )

    assert result.exit_code == 0
    assert "COST_LIMIT_EXCEEDED" not in result.stdout
    assert "PANOPTIS Summary" in result.stdout


def test_watch_exits_1_when_max_cost_exceeded(monkeypatch):
    import json
    import shutil

    monkeypatch.setattr(shutil, "which", lambda name: name)

    # claude-sonnet-4-5: $3/1M input, $15/1M output -> 100k in ($0.30) + 10k out ($0.15) = $0.45
    async def stream():
        yield (
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "id": "m1",
                        "content": [{"type": "text", "text": "expensive"}],
                        "usage": {"input_tokens": 100_000, "output_tokens": 10_000},
                    },
                }
            ).encode()
            + b"\n"
        )

    class Proc:
        def __init__(self) -> None:
            self.returncode = None
            self.stderr = None
            self.stdout = stream()

        def terminate(self) -> None:
            self.returncode = -15

        def kill(self) -> None:
            self.returncode = -9

        async def wait(self) -> int:
            return self.returncode if self.returncode is not None else 0

    async def fake_exec(*argv, **kwargs):
        return Proc()

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)

    result = runner.invoke(
        app,
        [
            "session",
            "watch",
            "hello",
            "--model",
            "claude-sonnet-4-5",
            "--max-cost",
            "0.25",
        ],
    )

    assert result.exit_code == 1
    assert "COST_LIMIT_EXCEEDED" in result.stdout
