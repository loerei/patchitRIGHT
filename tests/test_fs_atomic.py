"""Unit tests for OS-level atomic file writes (fs_atomic)."""

from __future__ import annotations

import errno
import os
import stat
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from patchitright_mcp.fs_atomic import atomic_write_bytes, atomic_write_text


def test_atomic_write_bytes_places_sibling_tmp_and_persists(tmp_path: Path):
    """Staging temp file is placed in target_path.parent and renamed atomically."""
    target = tmp_path / "nested" / "data.bin"
    seen_tmp_paths: list[Path] = []
    real_replace = os.replace

    def _spy_replace(src, dst):
        src_path = Path(src)
        seen_tmp_paths.append(src_path)
        assert src_path.parent == target.parent
        assert src_path.name.endswith(".patchitright.tmp")
        assert src_path.exists()
        return real_replace(src, dst)

    with patch("patchitright_mcp.fs_atomic.os.replace", side_effect=_spy_replace):
        atomic_write_bytes(target, b"hello atomic world")

    assert len(seen_tmp_paths) == 1
    assert target.read_bytes() == b"hello atomic world"
    assert not list(target.parent.glob("*.patchitright.tmp"))


def test_atomic_write_bytes_never_calls_os_umask(tmp_path: Path):
    """atomic_write_bytes must never invoke process-global os.umask()."""
    target = tmp_path / "no_umask.txt"

    def _forbid_umask(*_args, **_kwargs):
        raise AssertionError("os.umask must never be called")

    with patch("os.umask", side_effect=_forbid_umask):
        atomic_write_bytes(target, b"safe")

    assert target.read_bytes() == b"safe"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode/umask semantics are not enforced on Windows")
def test_atomic_write_bytes_preserves_posix_modes_without_widening(tmp_path: Path):
    """Overwriting existing files preserves 0o600/0o644/0o755 without widening restricted temp files."""
    for mode in (0o600, 0o644, 0o755):
        target = tmp_path / f"mode_{oct(mode)}.txt"
        target.write_bytes(b"old")
        os.chmod(target, mode)

        observed_open_modes: list[int] = []
        real_open = os.open

        def _spy_open(path, flags, open_mode=0o777):
            observed_open_modes.append(open_mode)
            return real_open(path, flags, open_mode)

        with patch("patchitright_mcp.fs_atomic.os.open", side_effect=_spy_open):
            atomic_write_bytes(target, b"new")

        assert observed_open_modes == [0o600]
        assert stat.S_IMODE(target.stat().st_mode) == mode
        assert target.read_bytes() == b"new"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode/umask semantics are not enforced on Windows")
def test_atomic_write_bytes_new_file_respects_process_umask(tmp_path: Path):
    """New files use 0o666 so the OS kernel applies the active process umask."""
    current_umask = os.umask(0o022)
    os.umask(current_umask)
    expected_mode = 0o666 & ~current_umask

    target = tmp_path / "brand_new.txt"
    atomic_write_bytes(target, b"fresh")
    assert stat.S_IMODE(target.stat().st_mode) == expected_mode


def test_atomic_write_bytes_retries_transient_permission_and_ebusy(tmp_path: Path):
    """Transient PermissionError and OSError(EBUSY) on os.replace recover within max_retries."""
    target = tmp_path / "retry_ok.txt"
    real_replace = os.replace
    attempts = {"count": 0}

    def _flaky_replace(src, dst):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise PermissionError("Windows AV lock")
        if attempts["count"] == 2:
            raise OSError(errno.EBUSY, "Resource busy")
        return real_replace(src, dst)

    with patch("patchitright_mcp.fs_atomic.os.replace", side_effect=_flaky_replace):
        atomic_write_bytes(target, b"recovered", max_retries=4, retry_base_delay=0.0)

    assert attempts["count"] == 3
    assert target.read_bytes() == b"recovered"
    assert not list(tmp_path.glob("*.patchitright.tmp"))


def test_atomic_write_bytes_propagates_exhausted_retries_and_cleans_tmp(tmp_path: Path):
    """Exhausted retries raise the OSError, keep prior content intact, and delete orphan tmp files."""
    target = tmp_path / "exhausted.txt"
    target.write_bytes(b"original content")

    with patch("patchitright_mcp.fs_atomic.os.replace", side_effect=PermissionError("permanently locked")):
        with pytest.raises(PermissionError, match="permanently locked"):
            atomic_write_bytes(target, b"new content", max_retries=3, retry_base_delay=0.0)

    assert target.read_bytes() == b"original content"
    assert not list(tmp_path.glob("*.patchitright.tmp"))


def test_atomic_write_text_preserves_crlf_bytes(tmp_path: Path):
    """atomic_write_text(..., newline='') preserves exact CRLF bytes across platforms."""
    target = tmp_path / "crlf.txt"
    atomic_write_text(target, "a\r\nb\r\n", newline="")
    assert target.read_bytes() == b"a\r\nb\r\n"


def test_atomic_write_validates_retry_policy_bounds(tmp_path: Path):
    """Invalid max_retries or retry_base_delay raises ValueError before touching disk."""
    target = tmp_path / "invalid.txt"

    with pytest.raises(ValueError, match="max_retries must be >= 1"):
        atomic_write_bytes(target, b"x", max_retries=0)
    with pytest.raises(ValueError, match="retry_base_delay must be >= 0"):
        atomic_write_bytes(target, b"x", retry_base_delay=-0.01)
    with pytest.raises(ValueError, match="max_retries must be >= 1"):
        atomic_write_text(target, "x", max_retries=0)
    with pytest.raises(ValueError, match="retry_base_delay must be >= 0"):
        atomic_write_text(target, "x", retry_base_delay=-1.0)

    assert not target.exists()
    assert not list(tmp_path.glob("*.patchitright.tmp"))


def test_atomic_write_cleans_orphan_tmp_on_write_failure(tmp_path: Path):
    """Write/fsync failure cleans up orphan .patchitright.tmp and leaves prior target untouched."""
    target = tmp_path / "fsync_fail.txt"
    target.write_bytes(b"intact")

    with patch("patchitright_mcp.fs_atomic.os.fsync", side_effect=OSError("disk full")):
        with pytest.raises(OSError, match="disk full"):
            atomic_write_bytes(target, b"corrupted")

    assert target.read_bytes() == b"intact"
    assert not list(tmp_path.glob("*.patchitright.tmp"))
