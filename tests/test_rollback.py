import asyncio
import tarfile
from pathlib import Path

import pytest

from panoptis.rollback.engine import FilesystemSnapshot


def test_valid_archive_restore(tmp_path: Path):
    """Test that a valid archive restores successfully."""
    # Create target directory
    target_path = tmp_path / "target"
    target_path.mkdir()

    # Create valid archive
    archive_path = tmp_path / "backup.tar.gz"

    # Create some dummy files to archive
    source_path = tmp_path / "source"
    source_path.mkdir()
    (source_path / "config.json").write_text('{"foo": "bar"}')
    (source_path / "state.db").write_text("dummy db content")

    with tarfile.open(archive_path, "w:gz") as tar:
        # Add files with relative paths
        tar.add(source_path / "config.json", arcname="config.json")
        tar.add(source_path / "state.db", arcname="state.db")

    # Restore archive
    restored = asyncio.run(FilesystemSnapshot.restore(archive_path, target_path))

    # Verify files were restored
    assert (target_path / "config.json").exists()
    assert (target_path / "state.db").exists()
    assert len(restored) == 2
    assert "config.json" in restored
    assert "state.db" in restored


def test_malicious_archive_rejected(tmp_path: Path):
    """Test that a malicious archive with path traversal is rejected."""
    # Create target directory
    target_path = tmp_path / "target"
    target_path.mkdir()

    # Create malicious archive manually (tarfile allows writing any arcname)
    archive_path = tmp_path / "evil.tar.gz"

    dummy_file = tmp_path / "dummy.txt"
    dummy_file.write_text("evil content")

    with tarfile.open(archive_path, "w:gz") as tar:
        # Intentionally create path traversal
        tar.add(dummy_file, arcname="../../../../etc/passwd")

    # Restore archive - should be rejected by the data filter
    with pytest.raises(tarfile.FilterError):
        asyncio.run(FilesystemSnapshot.restore(archive_path, target_path))

    # Ensure nothing was extracted to our target path unexpectedly
    assert not (target_path / "etc" / "passwd").exists()


def _archive_files(archive_path: Path) -> set[str]:
    with tarfile.open(archive_path, "r:gz") as tar:
        return {m.name.removeprefix("./") for m in tar.getmembers() if m.isfile()}


def test_snapshot_exclude_preserves_lookalike_files(tmp_path: Path):
    """Default exclude patterns must not drop valid files whose names contain substrings."""
    source = tmp_path / "workspace"
    snap_dir = tmp_path / "snaps"

    excluded = [
        ".git/HEAD",
        "sub/.git/config",
        "__pycache__/mod.cpython-312.pyc",
        "node_modules/pkg/index.js",
        "frontend/node_modules/react/index.js",
        ".agentwatch/local.json",
        "app.log",
        "logs/error.log",
        "compiled.pyc",
        "cache.tmp",
    ]
    kept = [
        "login.ts",
        "logger.py",
        "catalog.py",
        "blog/post.md",
        "tmpfile.py",
        "attempts.py",
        "pycharm/settings.xml",
        ".gitignore",
        ".github/workflows/ci.yml",
        "digital.py",
        "my_node_modules_note.md",
    ]
    for rel in [*excluded, *kept]:
        p = source / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"content:{rel}")

    archive = asyncio.run(FilesystemSnapshot.create(source, snap_dir, "ckpt-lookalike"))
    names = _archive_files(archive)

    for rel in kept:
        assert rel in names, f"expected valid file {rel!r} to be kept"
    for rel in excluded:
        assert rel not in names, f"expected excluded file {rel!r} to be omitted"


def test_snapshot_custom_path_and_trailing_slash_excludes(tmp_path: Path):
    """Custom path globs, trailing slashes, leading ./, **/, and empty exclude lists work."""
    source = tmp_path / "blog_git_workspace"
    snap_dir = tmp_path / "snaps"

    files = [
        "sub/cache/a.bin",
        "sub/cache_notes.txt",
        "dist/app.js.map",
        "dist/app.js",
        ".env",
        ".env.example",
        "secret.env",
        "nested/secret.env",
        "my_secret.env",
        "nested/sub/drop/item.txt",
    ]
    for rel in files:
        p = source / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(rel)

    archive = asyncio.run(
        FilesystemSnapshot.create(
            source,
            snap_dir,
            "ckpt-custom",
            exclude_patterns=[
                "sub/cache/",
                "dist/*.map",
                "././.env",
                "**/secret.env",
                "**/sub/drop",
                "",
                "./",
            ],
        )
    )
    names = _archive_files(archive)

    assert "sub/cache/a.bin" not in names
    assert "dist/app.js.map" not in names
    assert ".env" not in names
    assert "secret.env" not in names
    assert "nested/secret.env" not in names
    assert "nested/sub/drop/item.txt" not in names
    assert "sub/cache_notes.txt" in names
    assert "dist/app.js" in names
    assert ".env.example" in names
    assert "my_secret.env" in names

    # Explicit empty list excludes nothing (does not silently fall back to defaults)
    (source / "app.log").write_text("log")
    archive_all = asyncio.run(
        FilesystemSnapshot.create(source, snap_dir, "ckpt-all", exclude_patterns=[])
    )
    assert "app.log" in _archive_files(archive_all)
