import shutil
import subprocess
from pathlib import Path

import pytest

from panoptis.rollback.engine import GitCheckpointer


def _git(repo: Path, *args: str) -> str:
    git_bin = shutil.which("git")
    assert git_bin is not None
    res = subprocess.run(  # noqa: S603
        [git_bin, *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "tracked.txt").write_text("base\n")
    _git(repo, "add", "tracked.txt")
    _git(repo, "commit", "-m", "init")
    return repo


@pytest.mark.asyncio
async def test_restore_stash_restores_requested_hash_and_errors_when_missing(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    cp = GitCheckpointer(repo)

    # First stash
    (repo / "tracked.txt").write_text("first change\n")
    first_hash = await cp.stash("first")
    assert first_hash is not None

    # Second stash
    (repo / "tracked.txt").write_text("second change\n")
    second_hash = await cp.stash("second")
    assert second_hash is not None
    assert second_hash != first_hash

    # Restore specifically the first stash
    await cp.restore_stash(first_hash)
    assert (repo / "tracked.txt").read_text() == "first change\n"

    # Restoring a non-existent stash raises RuntimeError
    with pytest.raises(RuntimeError, match="Stash not found"):
        await cp.restore_stash("deadbeef" * 5)


@pytest.mark.asyncio
async def test_stash_returns_none_when_only_untracked_files_exist(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    cp = GitCheckpointer(repo)

    # Create an existing stash so stash list is non-empty
    (repo / "tracked.txt").write_text("existing stash\n")
    existing_hash = await cp.stash("existing")
    assert existing_hash is not None

    # With only an untracked file, git stash push creates no stash; must return None
    (repo / "untracked.txt").write_text("hello\n")
    result = await cp.stash("untracked-only")
    assert result is None
