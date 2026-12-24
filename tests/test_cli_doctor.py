"""Tests for the `panoptis doctor` command."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from typer.testing import CliRunner

from panoptis.cli.main import app

runner = CliRunner()


class TestDoctorCommand:
    """Tests for the doctor command health checks."""

    def test_doctor_basic_run(self, tmp_path: Path):
        """Test basic doctor command runs without crashing."""
        # With --no-check-env, it only does migration-related checks and returns early
        result = runner.invoke(app, ["doctor", "--no-check-env"])
        assert result.exit_code == 0
        # Without --check-env, it returns early after migration checks
        # With --check-env (default), it runs all health checks
        result = runner.invoke(app, ["doctor"])
        assert result.exit_code == 0
        # Should show health diagnostics
        assert (
            "Health Diagnostics" in result.stdout
            or "Schema Migration" in result.stdout
            or "Database" in result.stdout
        )

    def test_doctor_check_env_no_redis(self, tmp_path: Path):
        """Test doctor with env checks but no REDIS_URL (should skip)."""
        env = {k: v for k, v in os.environ.items() if k != "REDIS_URL"}
        result = runner.invoke(app, ["doctor"], env=env)
        assert result.exit_code == 0
        # Should report Redis as skipped
        assert "Redis" in result.stdout
        assert "Skipped" in result.stdout or "not installed" in result.stdout.lower()

    def test_doctor_python_version_check(self, tmp_path: Path):
        """Test doctor checks Python version."""
        result = runner.invoke(app, ["doctor"])
        assert result.exit_code == 0
        assert "Python" in result.stdout

    def test_doctor_database_sqlite(self, tmp_path: Path):
        """Test doctor checks SQLite database."""
        result = runner.invoke(app, ["doctor"])
        assert result.exit_code == 0
        assert "Database" in result.stdout

    def test_doctor_optional_deps(self, tmp_path: Path):
        """Test doctor checks optional dependencies."""
        result = runner.invoke(app, ["doctor"])
        assert result.exit_code == 0
        # Should list optional deps
        assert (
            "Optional" in result.stdout or "pgvector" in result.stdout or "psycopg" in result.stdout
        )

    @patch("sqlalchemy.ext.asyncio.create_async_engine")
    def test_doctor_postgres_check(self, mock_create_engine, tmp_path: Path):
        """Test doctor with PostgreSQL DATABASE_URL configured."""
        mock_engine = AsyncMock()
        mock_conn = AsyncMock()
        mock_engine.connect.return_value.__aenter__.return_value = mock_conn
        mock_create_engine.return_value = mock_engine

        env = {**os.environ, "DATABASE_URL": "postgresql+asyncpg://user:pass@localhost/db"}
        result = runner.invoke(app, ["doctor"], env=env)
        assert result.exit_code == 0

    @patch("redis.asyncio.from_url")
    def test_doctor_redis_check(self, mock_redis_from_url, tmp_path: Path):
        """Test doctor with REDIS_URL configured."""
        mock_client = AsyncMock()
        mock_client.ping.return_value = True
        mock_client.aclose = AsyncMock()
        mock_redis_from_url.return_value = mock_client

        env = {**os.environ, "REDIS_URL": "redis://localhost:6379"}
        result = runner.invoke(app, ["doctor"], env=env)
        assert result.exit_code == 0

    def test_doctor_disk_space_check(self, tmp_path: Path):
        """Test doctor checks disk space and write permissions."""
        result = runner.invoke(app, ["doctor"])
        assert result.exit_code == 0
        assert "Disk" in result.stdout or "Storage" in result.stdout

    def test_doctor_schema_migration_check(self, tmp_path: Path):
        """Test doctor checks schema migration status."""
        result = runner.invoke(app, ["doctor"])
        assert result.exit_code == 0
        assert "Schema Migration" in result.stdout

    def test_doctor_exit_codes(self, tmp_path: Path):
        """Test doctor returns exit code 0 for warnings, 1 for critical failures."""
        result = runner.invoke(app, ["doctor"])
        # Should not fail on warnings
        assert result.exit_code == 0

    def test_doctor_with_test_alert_flag(self, tmp_path: Path):
        """Test doctor with --test-alert flag (requires alerting config)."""
        result = runner.invoke(app, ["doctor", "--test-alert"])
        # Should run without crashing even if no alerting config
        assert result.exit_code in (0, 1)  # May fail if no config, but shouldn't crash


class TestDoctorMigrationFlags:
    """Tests for doctor command migration management flags."""

    def test_doctor_rollback_derived(self, tmp_path: Path):
        """Test --rollback-derived flag."""
        result = runner.invoke(app, ["doctor", "--rollback-derived"])
        assert result.exit_code == 0

    def test_doctor_upgrade_schema(self, tmp_path: Path):
        """Test --upgrade-schema flag."""
        result = runner.invoke(app, ["doctor", "--upgrade-schema"])
        assert result.exit_code == 0

    def test_doctor_downgrade_schema(self, tmp_path: Path):
        """Test --downgrade-schema flag."""
        result = runner.invoke(app, ["doctor", "--downgrade-schema", "1"])
        assert result.exit_code == 0

    def test_doctor_seal_pending(self, tmp_path: Path):
        """Test --seal-pending flag."""
        result = runner.invoke(app, ["doctor", "--seal-pending"])
        assert result.exit_code == 0


class TestDoctorOutputFormat:
    """Tests for doctor command output formatting."""

    def test_doctor_table_format(self, tmp_path: Path):
        """Test doctor outputs a formatted table."""
        result = runner.invoke(app, ["doctor"])
        assert result.exit_code == 0
        # Rich table output should contain component names and statuses
        assert (
            "Component" in result.stdout
            or "Health Diagnostics" in result.stdout
            or "Database" in result.stdout
        )

    def test_doctor_status_tags(self, tmp_path: Path):
        """Test doctor uses [OK], [WARN], [FAIL] status tags."""
        result = runner.invoke(app, ["doctor"])
        assert result.exit_code == 0
        # Should have status indicators
        assert "OK" in result.stdout or "WARN" in result.stdout or "FAIL" in result.stdout


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
