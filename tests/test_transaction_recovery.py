"""Unit tests for transaction rollback, crash recovery, and self-modification safety."""

import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch
import pytest

from patchitright_mcp.transaction import FileTransaction
from patchitright_mcp.workspace import resolve_transaction_root
from patchitright_mcp.self_mod_safety import (
    get_commit_delay,
    set_shutdown_event,
    trigger_jcodemunch_sync,
    _get_linter_suggestion,
    _write_file_with_delay,
    _write_patched_file,
    _commit_transaction_with_delay,
    _commit_or_defer_transaction,
    run_startup_recovery,
)


def test_get_backup_path_relative_and_absolute(tmp_path):
    """FileTransaction resolves correct relative and absolute backup paths."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    tx = FileTransaction(ws)

    # 1. Relative path within workspace
    rel_file = ws / "src" / "index.ts"
    rel_bak = tx._get_backup_path(rel_file)
    assert tx.backup_root / "relative" / "src" / "index.ts" == rel_bak

    # 2. Absolute path outside workspace (drive letter)
    ext_file = tmp_path / "external" / "other.ts"
    ext_bak = tx._get_backup_path(ext_file)
    assert "absolute" in ext_bak.parts

    # 3. POSIX-style root path
    posix_path = Path("/etc/config.json")
    posix_bak = tx._get_backup_path(posix_path)
    assert "absolute" in posix_bak.parts


def test_write_backups_cleans_file_collision_and_writes_markers(tmp_path):
    """write_backups cleans up if .patchitRIGHT is a file and writes .missing markers."""
    ws = tmp_path / "ws"
    ws.mkdir()

    # Create .patchitRIGHT as a file to trigger cleanup
    bad_dir = ws / FileTransaction.BACKUP_DIR
    bad_dir.write_text("collision file")

    tx = FileTransaction(ws)
    non_existent = ws / "created_file.txt"
    existing = ws / "existing.txt"
    existing.write_text("orig")

    tx.register_file(non_existent)
    tx.register_file(existing)

    tx.write_backups()
    assert tx.backup_root.exists()

    missing_marker = Path(str(tx._get_backup_path(non_existent)) + FileTransaction.MISSING_MARKER_SUFFIX)
    assert missing_marker.exists()
    assert tx._get_backup_path(existing).read_text() == "orig"


def test_optimistic_locking_scenarios(tmp_path):
    """check_optimistic_locking detects concurrent creation, modification, and file errors."""
    ws = tmp_path / "ws_opt"
    ws.mkdir()
    tx = FileTransaction(ws)

    file_new = ws / "new.txt"
    file_mod = ws / "mod.txt"
    file_mod.write_text("v1")

    tx.register_file(file_new)
    tx.register_file(file_mod)

    # 1. Initial state is valid
    ok, err_path = tx.check_optimistic_locking()
    assert ok is True
    assert err_path is None

    # 2. File created concurrently
    file_new.write_text("created concurrently")
    ok, err_path = tx.check_optimistic_locking()
    assert ok is False
    assert err_path == file_new.resolve()
    file_new.unlink()

    # 3. File modified concurrently
    file_mod.write_text("v2")
    ok, err_path = tx.check_optimistic_locking()
    assert ok is False
    assert err_path == file_mod.resolve()

    # 4. File read error / permission error
    with patch.object(Path, "read_bytes", side_effect=PermissionError("Locked")):
        ok, err_path = tx.check_optimistic_locking()
        assert ok is False
        assert err_path == file_mod.resolve()


def test_commit_failure_triggers_rollback(tmp_path):
    """commit failure on intermediate file rolls back previously written files."""
    ws = tmp_path / "ws_commit"
    ws.mkdir()

    f1 = ws / "f1.txt"
    f2 = ws / "f2.txt"
    f1.write_text("orig1")
    f2.write_text("orig2")

    tx = FileTransaction(ws)
    tx.register_file(f1)
    tx.register_file(f2)
    tx.write_backups()

    from patchitright_mcp.fs_atomic import atomic_write_text as real_atomic_write_text

    calls = {"n": 0}

    def _fail_on_second(path, content, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("Disk Full")
        return real_atomic_write_text(path, content, *args, **kwargs)

    with patch("patchitright_mcp.transaction.atomic_write_text", side_effect=_fail_on_second):
        with pytest.raises(OSError, match="Disk Full"):
            tx.commit({f1: "new1", f2: "new2"})

    # Check that f1 was rolled back to orig1
    assert f1.read_text() == "orig1"


def test_rollback_with_target_filter_and_backup_restore(tmp_path):
    """rollback handles target filters, unlinking created files, and backup fallback."""
    ws = tmp_path / "ws_rb"
    ws.mkdir()
    f_new = ws / "new.txt"
    f_exist = ws / "exist.txt"
    f_exist.write_text("original")

    tx = FileTransaction(ws)
    tx.register_file(f_new)
    tx.register_file(f_exist)
    tx.write_backups()

    f_new.write_text("dirty new")
    f_exist.write_text("dirty exist")

    # 1. Rollback only f_new
    tx.rollback(targets_to_restore=[f_new.resolve()])
    assert not f_new.exists()
    assert f_exist.read_text() == "dirty exist"

    # 2. Rollback f_exist
    tx.rollback(targets_to_restore=[f_exist.resolve()])
    assert f_exist.read_text() == "original"

    # 3. Test _restore_from_backup_file directly
    f_exist.write_text("corrupted again")
    backup_path = tx._get_backup_path(f_exist)
    tx._restore_from_backup_file(backup_path, f_exist)
    assert f_exist.read_text() == "original"


def test_restore_single_backup_security_guards(tmp_path):
    """_restore_single_backup guards against path traversal and relative paths."""
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    bak = allowed / "file.bak"
    bak.write_text("backup")

    # 1. Target with traversal .. is rejected
    traversal_target = Path(str(allowed / ".." / "evil.txt"))
    FileTransaction._restore_single_backup(bak, traversal_target, allowed)
    assert not (tmp_path / "evil.txt").exists()

    # 2. Bak outside allowed_root is rejected
    outside_bak = outside / "leak.bak"
    outside_bak.write_text("leaked")
    target = allowed / "safe.txt"
    FileTransaction._restore_single_backup(outside_bak, target, allowed)
    assert not target.exists()

    # 3. Valid restore when target does not exist
    FileTransaction._restore_single_backup(bak, target, allowed)
    assert target.read_text() == "backup"


def test_run_startup_recovery_relative_and_absolute(tmp_path):
    """run_startup_recovery restores relative and tmp_path-isolated absolute backups without double-walk."""
    ws = tmp_path / "ws_rec"
    ws.mkdir()

    # 1. Relative backup recovery
    rel_bak_dir = ws / FileTransaction.BACKUP_DIR / "backups" / "relative" / "pkg"
    rel_bak_dir.mkdir(parents=True)
    bak_file = rel_bak_dir / "mod.ts"
    bak_file.write_text("recovered mod")
    target_mod = ws / "pkg" / "mod.ts"
    target_mod.parent.mkdir(parents=True, exist_ok=True)
    target_mod.write_text("corrupted mod")

    # Missing marker for file that shouldn't exist
    missing_marker = rel_bak_dir / ("deleted.ts" + FileTransaction.MISSING_MARKER_SUFFIX)
    missing_marker.write_bytes(b"")
    target_deleted = ws / "pkg" / "deleted.ts"
    target_deleted.write_text("should be deleted")

    # Stray .patchitright.tmp staging file inside backups/relative/
    stray_rel_tmp = rel_bak_dir / "ghost.ts.patchitright.tmp"
    stray_rel_tmp.write_text("partial staging bytes")

    now = time.time()
    os.utime(bak_file, (now, now))
    os.utime(target_mod, (now, now))
    os.utime(missing_marker, (now, now))
    os.utime(target_deleted, (now, now))

    # 2. Absolute backup recovery isolated strictly inside tmp_path
    ext_dir = tmp_path / "external_abs"
    ext_dir.mkdir()
    ext_mod = ext_dir / "abs_mod.ts"
    ext_mod.write_text("corrupted abs mod")
    ext_del = ext_dir / "abs_del.ts"
    ext_del.write_text("should be deleted abs")

    tx_helper = FileTransaction(ws)
    abs_bak_file = tx_helper._get_backup_path(ext_mod)
    abs_bak_file.parent.mkdir(parents=True, exist_ok=True)
    abs_bak_file.write_text("recovered abs mod")
    os.utime(abs_bak_file, (now, now))
    os.utime(ext_mod, (now, now))

    abs_missing = Path(str(tx_helper._get_backup_path(ext_del)) + FileTransaction.MISSING_MARKER_SUFFIX)
    abs_missing.write_bytes(b"")
    os.utime(abs_missing, (now, now))
    os.utime(ext_del, (now, now))

    stray_abs_tmp = abs_bak_file.parent / "ghost_abs.ts.patchitright.tmp"
    stray_abs_tmp.write_text("partial abs staging")

    FileTransaction.run_startup_recovery(ws)

    assert not (ws / FileTransaction.BACKUP_DIR).exists()
    assert target_mod.read_text() == "recovered mod"
    assert not target_deleted.exists()
    assert ext_mod.read_text() == "recovered abs mod"
    assert not ext_del.exists()
    assert not (ws / "relative").exists()
    assert not (ws / "absolute").exists()
    assert not (ws / "pkg" / "ghost.ts.patchitright.tmp").exists()
    assert not (ext_dir / "ghost_abs.ts.patchitright.tmp").exists()


def test_run_startup_recovery_preserves_legitimate_relative_and_absolute_user_dirs(tmp_path):
    """Legitimate user files under <ws>/relative/ and <ws>/src/absolute/ are restored intact."""
    ws = tmp_path / "ws_legit"
    ws.mkdir()

    rel_user = ws / "relative" / "user.ts"
    rel_user.parent.mkdir(parents=True, exist_ok=True)
    rel_user.write_text("corrupted user")

    abs_user = ws / "src" / "absolute" / "mod.ts"
    abs_user.parent.mkdir(parents=True, exist_ok=True)
    abs_user.write_text("corrupted abs")

    bak_rel_user = ws / FileTransaction.BACKUP_DIR / "backups" / "relative" / "relative" / "user.ts"
    bak_rel_user.parent.mkdir(parents=True, exist_ok=True)
    bak_rel_user.write_text("original user")

    bak_abs_user = ws / FileTransaction.BACKUP_DIR / "backups" / "relative" / "src" / "absolute" / "mod.ts"
    bak_abs_user.parent.mkdir(parents=True, exist_ok=True)
    bak_abs_user.write_text("original abs")

    now = time.time()
    for p in (rel_user, abs_user, bak_rel_user, bak_abs_user):
        os.utime(p, (now, now))

    FileTransaction.run_startup_recovery(ws)

    assert not (ws / FileTransaction.BACKUP_DIR).exists()
    assert rel_user.read_text() == "original user"
    assert abs_user.read_text() == "original abs"


def test_resolve_transaction_root_upward_containment(tmp_path, monkeypatch):
    """resolve_transaction_root anchors to child_ws even when parent has .git/.gitignore."""
    from patchitright_mcp.patch_file import patch_file

    (tmp_path / ".git").mkdir()
    (tmp_path / ".gitignore").write_text("*.pyc\n")
    child_ws = tmp_path / "child_ws"
    (child_ws / "src").mkdir(parents=True)
    target = child_ws / "src" / "a.ts"
    target.write_text("export const x = 1;\n")

    assert resolve_transaction_root(child_ws) == child_ws.resolve()

    monkeypatch.chdir(child_ws)

    def _boom(self, modifications):
        raise OSError("Simulated mid-commit crash")

    monkeypatch.setattr(FileTransaction, "commit", _boom)
    res = patch_file(target_file=str(target), search_content="x = 1", replace_content="x = 2")
    assert "error" in res
    assert (child_ws / ".patchitRIGHT" / "backups" / "relative" / "src" / "a.ts").exists()
    assert not (tmp_path / ".patchitRIGHT").exists()
    assert not (child_ws / "src" / ".patchitRIGHT").exists()


def test_startup_recovery_rejects_symlink_escape(tmp_path):
    """Symlinked workspace dir pointing outside workspace_root cannot be overwritten or unlinked."""
    ws = tmp_path / "ws_sym"
    ws.mkdir()
    outside = tmp_path / "outside_dir"
    outside.mkdir()
    outside_keep = outside / "secret.txt"
    outside_keep.write_text("do not overwrite")
    outside_del = outside / "do_not_delete.txt"
    outside_del.write_text("do not delete")

    link_dir = ws / "escape_link"
    try:
        link_dir.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation requires elevated privileges on Windows")

    rel_bak_dir = ws / FileTransaction.BACKUP_DIR / "backups" / "relative" / "escape_link"
    rel_bak_dir.mkdir(parents=True)
    bak_keep = rel_bak_dir / "secret.txt"
    bak_keep.write_text("overwritten by backup")
    bak_missing = rel_bak_dir / ("do_not_delete.txt" + FileTransaction.MISSING_MARKER_SUFFIX)
    bak_missing.write_bytes(b"")

    now = time.time()
    for p in (outside_keep, outside_del, bak_keep, bak_missing):
        os.utime(p, (now, now))

    FileTransaction.run_startup_recovery(ws)

    assert outside_keep.read_text() == "do not overwrite"
    assert outside_del.exists()
    assert outside_del.read_text() == "do not delete"


def test_startup_recovery_stale_missing_marker_protection(tmp_path):
    """Stale .missing markers skip unlinking files recreated after the crash (mtime > marker + 2)."""
    ws = tmp_path / "ws_stale"
    ws.mkdir()
    rel_bak_dir = ws / FileTransaction.BACKUP_DIR / "backups" / "relative"
    rel_bak_dir.mkdir(parents=True)

    now = time.time()
    # 1. File recreated after crash -> must NOT be unlinked
    recreated = ws / "recreated.txt"
    recreated.write_text("user recreated after crash")
    stale_marker = rel_bak_dir / ("recreated.txt" + FileTransaction.MISSING_MARKER_SUFFIX)
    stale_marker.write_bytes(b"")
    os.utime(stale_marker, (now - 100, now - 100))
    os.utime(recreated, (now, now))

    # 2. File created during crash -> MUST be unlinked
    crashed = ws / "crashed.txt"
    crashed.write_text("created during crash")
    fresh_marker = rel_bak_dir / ("crashed.txt" + FileTransaction.MISSING_MARKER_SUFFIX)
    fresh_marker.write_bytes(b"")
    os.utime(fresh_marker, (now, now))
    os.utime(crashed, (now, now))

    FileTransaction.run_startup_recovery(ws)

    assert recreated.exists()
    assert recreated.read_text() == "user recreated after crash"
    assert not crashed.exists()
    assert not (ws / FileTransaction.BACKUP_DIR).exists()


def test_startup_recovery_emits_warning_to_stderr_on_io_error(tmp_path, capsys):
    """Recovery I/O errors emit [PATCHITRIGHT] Warning to stderr and leave stdout empty."""
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    bak = allowed / "file.txt"
    bak.write_text("orig")
    target = tmp_path / "target.txt"
    target.write_text("dirty")

    with patch.object(Path, "read_bytes", side_effect=PermissionError("access denied")):
        FileTransaction._restore_single_backup(bak, target, allowed)

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "[PATCHITRIGHT] Warning: Startup recovery failed for 'target.txt'" in captured.err


def test_cold_start_subprocess_imports_are_acyclic(tmp_path):
    """Cold-start imports of transaction modules succeed in any order without circular ImportError."""
    for mod in ("self_mod_safety", "tx_executor", "patch_file", "dry_run"):
        proc = subprocess.run(
            [sys.executable, "-c", f"import patchitright_mcp.{mod}"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"Import of {mod} failed: {proc.stderr}"

    nested = tmp_path / "a" / "b"
    nested.mkdir(parents=True)
    assert resolve_transaction_root(tmp_path) == tmp_path.resolve()
    assert resolve_transaction_root(nested) == nested.resolve()


def test_self_mod_safety_helpers(monkeypatch):
    """Tests for commit delay, shutdown event, and linter recommendations."""
    # 1. Commit delay parsing
    monkeypatch.delenv("PATCHITRIGHT_COMMIT_DELAY", raising=False)
    assert get_commit_delay() == 0.5

    monkeypatch.setenv("PATCHITRIGHT_COMMIT_DELAY", "1.8")
    assert get_commit_delay() == 1.8

    monkeypatch.setenv("PATCHITRIGHT_COMMIT_DELAY", "not_a_float")
    assert get_commit_delay() == 0.5

    # 2. Linter suggestions
    assert "biome" in _get_linter_suggestion("app.ts")
    assert "ruff" in _get_linter_suggestion("server.py")
    assert _get_linter_suggestion("doc.md") == ""

    # 3. Shutdown event
    set_shutdown_event()


def test_trigger_jcodemunch_sync_subprocesses(monkeypatch, tmp_path, capsys):
    """trigger_jcodemunch_sync spawns CLI subprocess only when enabled and binary is on PATH."""
    # 1. Disabled by default
    monkeypatch.delenv("PATCHITRIGHT_SYNC_JCODEMUNCH", raising=False)
    with patch("threading.Thread") as mock_thread:
        trigger_jcodemunch_sync(tmp_path / "a.py")
        mock_thread.assert_not_called()

    # 2. Enabled, CLI missing on PATH -> silent no-op
    monkeypatch.setenv("PATCHITRIGHT_SYNC_JCODEMUNCH", "true")
    with patch("shutil.which", return_value=None), patch("threading.Thread") as mock_thread:
        trigger_jcodemunch_sync(tmp_path / "b.py", storage_path="db.sqlite")
        mock_thread.assert_not_called()

    # 3. Enabled, CLI present -> runs CLI subprocess with --db
    cli_path = "/usr/local/bin/jcodemunch-mcp"
    with patch("shutil.which", return_value=cli_path), patch("subprocess.run") as mock_subproc:
        target = tmp_path / "c.py"
        trigger_jcodemunch_sync(target, storage_path="db.sqlite")
        retries = 20
        while mock_subproc.call_count == 0 and retries > 0:
            time.sleep(0.02)
            retries -= 1
        mock_subproc.assert_called_once()
        assert mock_subproc.call_args[0][0] == [
            cli_path,
            "index-file",
            str(target.resolve()),
            "--db",
            "db.sqlite",
        ]

    # 4. CLI failure in worker does not raise and logs warning to stderr
    import threading
    worker_ran = threading.Event()

    def _boom(*_args, **_kwargs):
        worker_ran.set()
        raise OSError("boom")

    with patch("shutil.which", return_value=cli_path), patch("subprocess.run", side_effect=_boom):
        trigger_jcodemunch_sync(tmp_path / "d.py")
        assert worker_ran.wait(timeout=1.0)
        time.sleep(0.02)
    assert "Failed to trigger jcodemunch sync" in capsys.readouterr().err


def test_delayed_writers_and_self_mod(tmp_path, monkeypatch):
    """_write_file_with_delay, _write_patched_file, and _commit_transaction_with_delay execute in background."""
    from patchitright_mcp.self_mod_safety import _SHUTDOWN_EVENT
    _SHUTDOWN_EVENT.clear()
    monkeypatch.setenv("PATCHITRIGHT_COMMIT_DELAY", "0.01")
    f = tmp_path / "delayed.txt"

    def _wait_for_text(path: Path, expected: str, timeout: float = 2.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path.exists() and path.read_text() == expected:
                return
            time.sleep(0.02)
        assert path.read_text() == expected

    # 1. _write_file_with_delay
    _write_file_with_delay(f, "delayed content", delay=0.01)
    _wait_for_text(f, "delayed content")

    # 2. _write_patched_file for self-mod vs external
    from patchitright_mcp import __file__ as pkg_file
    pkg_dir = Path(pkg_file).parent.resolve()
    self_file = pkg_dir / "scratch_self.py"
    try:
        _write_patched_file(self_file, "# self mod test")
        _wait_for_text(self_file, "# self mod test")
    finally:
        self_file.unlink(missing_ok=True)

    # 3. _commit_transaction_with_delay
    tx = FileTransaction(tmp_path)
    tx.register_file(f)
    tx.write_backups()
    _commit_transaction_with_delay(tx, {f: "committed delayed"}, delay=0.01)
    _wait_for_text(f, "committed delayed")

    # 4. _commit_or_defer_transaction on self_mod
    tx2 = FileTransaction(tmp_path)
    tx2.register_file(self_file)
    tx2.write_backups()
    err = _commit_or_defer_transaction(tx2, {self_file: "# self mod defer"})
    assert err is None
    _wait_for_text(self_file, "# self mod defer")
    self_file.unlink(missing_ok=True)


def test_absolute_backup_posix_and_shutdown_cancellation(tmp_path):
    """Test absolute backups with POSIX paths and shutdown event early cancellation."""
    from patchitright_mcp.self_mod_safety import _SHUTDOWN_EVENT, _write_file_with_delay, _commit_transaction_with_delay

    ws = tmp_path / "ws_posix"
    ws.mkdir()

    # 1. Absolute backup with POSIX-style path (not a single letter drive)
    abs_bak_dir = ws / FileTransaction.BACKUP_DIR / "backups" / "absolute" / "tmp" / "test_posix"
    abs_bak_dir.mkdir(parents=True)
    posix_bak_file = abs_bak_dir / "file.txt"
    posix_bak_file.write_text("posix content")
    now = time.time()
    os.utime(posix_bak_file, (now, now))

    posix_missing = abs_bak_dir / ("del.txt" + FileTransaction.MISSING_MARKER_SUFFIX)
    posix_missing.write_bytes(b"")

    with patch.object(FileTransaction, "_restore_single_backup") as mock_restore:
        FileTransaction.run_startup_recovery(ws)
        assert mock_restore.called

    # 2. Early shutdown cancellation in delayed writers
    _SHUTDOWN_EVENT.set()
    f_cancel = tmp_path / "cancelled.txt"
    _write_file_with_delay(f_cancel, "should not be written", delay=1.0)
    time.sleep(0.05)
    assert not f_cancel.exists()

    import threading

    cleanup_done = threading.Event()
    tx = FileTransaction(tmp_path)
    tx.register_file(f_cancel)
    tx.write_backups()
    real_cleanup = tx.cleanup

    def _wrapped_cleanup():
        real_cleanup()
        cleanup_done.set()

    tx.cleanup = _wrapped_cleanup
    _commit_transaction_with_delay(tx, {f_cancel: "should not be written"}, delay=1.0)
    assert cleanup_done.wait(timeout=2.0)
    assert not f_cancel.exists()
    assert not (tmp_path / FileTransaction.BACKUP_DIR).exists()

    _SHUTDOWN_EVENT.clear()


def test_run_startup_recovery_wrapper(tmp_path):
    """run_startup_recovery wrapper accepts workspace_root or workspace_path."""
    ws = tmp_path / "ws_wrap"
    ws.mkdir()
    run_startup_recovery(workspace_root=ws)
    run_startup_recovery(workspace_path=ws)


def test_all_transaction_and_self_mod_writers_route_through_fs_atomic(tmp_path):
    """Every FileTransaction and self_mod_safety file writer routes through fs_atomic with zero orphan tmps."""
    from patchitright_mcp.fs_atomic import (
        atomic_write_bytes as real_write_bytes,
        atomic_write_text as real_write_text,
    )
    from patchitright_mcp.self_mod_safety import _SHUTDOWN_EVENT

    _SHUTDOWN_EVENT.clear()
    ws = tmp_path / "ws_atomic_route"
    ws.mkdir()

    recorded_bytes: list[Path] = []
    recorded_text: list[Path] = []

    def _wrap_bytes(path, data, *args, **kwargs):
        recorded_bytes.append(Path(path).resolve())
        return real_write_bytes(path, data, *args, **kwargs)

    def _wrap_text(path, content, *args, **kwargs):
        recorded_text.append(Path(path).resolve())
        return real_write_text(path, content, *args, **kwargs)

    f_text = ws / "doc.txt"
    f_bin = ws / "data.bin"
    f_text.write_text("orig text")
    f_bin.write_bytes(b"\x00\x01")
    f_delayed = ws / "delayed.txt"
    f_patched = ws / "patched.txt"

    with (
        patch("patchitright_mcp.transaction.atomic_write_bytes", side_effect=_wrap_bytes),
        patch("patchitright_mcp.transaction.atomic_write_text", side_effect=_wrap_text),
        patch("patchitright_mcp.self_mod_safety.atomic_write_text", side_effect=_wrap_text),
    ):
        tx = FileTransaction(ws)
        tx.register_file(f_text)
        tx.register_file(f_bin)

        # 1. write_backups()
        tx.write_backups()
        assert tx._get_backup_path(f_text).resolve() in recorded_bytes
        assert tx._get_backup_path(f_bin).resolve() in recorded_bytes

        # 2. commit()
        tx.commit({f_text: "new text", f_bin: b"\x02\x03"})
        assert f_text.resolve() in recorded_text
        assert f_bin.resolve() in recorded_bytes
        assert f_text.read_text() == "new text"
        assert f_bin.read_bytes() == b"\x02\x03"

        # 3. rollback()
        recorded_bytes.clear()
        tx.rollback()
        assert f_text.resolve() in recorded_bytes
        assert f_bin.resolve() in recorded_bytes
        assert f_text.read_text() == "orig text"
        assert f_bin.read_bytes() == b"\x00\x01"

        # 4. _restore_from_backup_file()
        recorded_bytes.clear()
        f_text.write_text("corrupted")
        tx._restore_from_backup_file(tx._get_backup_path(f_text), f_text)
        assert f_text.resolve() in recorded_bytes
        assert f_text.read_text() == "orig text"

        # 5. _restore_single_backup()
        recorded_bytes.clear()
        f_text.write_text("corrupted again")
        FileTransaction._restore_single_backup(
            tx._get_backup_path(f_text), f_text, tx.backup_root, allowed_target_root=ws
        )
        assert f_text.resolve() in recorded_bytes
        assert f_text.read_text() == "orig text"

        # 6. _write_patched_file()
        recorded_text.clear()
        _write_patched_file(f_patched, "patched via atomic")
        assert f_patched.resolve() in recorded_text
        assert f_patched.read_text() == "patched via atomic"

        # 7. _write_file_with_delay()
        recorded_text.clear()
        _write_file_with_delay(f_delayed, "delayed via atomic", delay=0.01)
        retries = 40
        while not f_delayed.exists() and retries > 0:
            time.sleep(0.02)
            retries -= 1
        assert f_delayed.resolve() in recorded_text
        assert f_delayed.read_text() == "delayed via atomic"

    assert not list(ws.rglob("*.patchitright.tmp"))


def test_register_file_with_explicit_snapshot_bytes_and_none(tmp_path):
    """register_file with explicit original_bytes or None computes lock hash without reading disk."""
    ws = tmp_path / "ws_snap_reg"
    ws.mkdir()

    existing = ws / "file.txt"
    existing.write_bytes(b"v2")

    created_concurrently = ws / "new.txt"
    created_concurrently.write_bytes(b"appeared")

    tx = FileTransaction(ws)
    with patch.object(Path, "read_bytes", side_effect=AssertionError("read_bytes must not be called")):
        content_existing = tx.register_file(existing, original_bytes=b"v1")
        content_missing = tx.register_file(created_concurrently, original_bytes=None)

    assert content_existing == "v1"
    assert content_missing == ""

    ok, conflict_path = tx.check_optimistic_locking()
    assert ok is False
    assert conflict_path == existing.resolve()

    # Check None snapshot conflict independently
    tx2 = FileTransaction(ws)
    with patch.object(Path, "read_bytes", side_effect=AssertionError("read_bytes must not be called")):
        tx2.register_file(created_concurrently, original_bytes=None)
    ok2, conflict_path2 = tx2.check_optimistic_locking()
    assert ok2 is False
    assert conflict_path2 == created_concurrently.resolve()


def test_read_file_snapshot_contract_and_cache(tmp_path, monkeypatch):
    """read_file_snapshot handles missing, UTF-8, binary/non-UTF-8, mixed-mode cache, path aliases, and OSError."""
    from patchitright_mcp.transaction import FileSnapshot, read_file_snapshot

    # 1. Missing file
    cache: dict[str, bytes | None] = {}
    missing_path = tmp_path / "does_not_exist.txt"
    snap, err = read_file_snapshot(missing_path, raw_bytes_cache=cache)
    assert err is None
    assert snap == FileSnapshot(raw_bytes=None, content="", exists=False, is_binary=False)
    assert cache[os.path.normcase(str(missing_path.resolve()))] is None

    # 2. Existing UTF-8 text file read in a single read_bytes() call
    sample = tmp_path / "sample.txt"
    sample.write_bytes(b"hello\r\nworld\n")
    real_read_bytes = Path.read_bytes
    read_count = {"n": 0}

    def _counting_read_bytes(self_path: Path):
        read_count["n"] += 1
        return real_read_bytes(self_path)

    alias_cache: dict[str, bytes | None] = {}
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(os.path, "normcase", str.lower)
    with patch.object(Path, "read_bytes", _counting_read_bytes):
        s_rel, err1 = read_file_snapshot(Path("sample.txt"), raw_bytes_cache=alias_cache)
        s_abs, err2 = read_file_snapshot(sample, raw_bytes_cache=alias_cache)
        s_case, err3 = read_file_snapshot(Path("SAMPLE.TXT"), raw_bytes_cache=alias_cache)

    assert err1 is None and err2 is None and err3 is None
    assert read_count["n"] == 1
    assert s_rel == FileSnapshot(raw_bytes=b"hello\r\nworld\n", content="hello\r\nworld\n", exists=True, is_binary=False)
    assert s_abs == s_rel
    assert s_case == s_rel

    # 3. Non-UTF-8 and NUL-byte files under both allow_binary=True and allow_binary=False sharing one cache
    non_utf8 = tmp_path / "non_utf8.bin"
    non_utf8.write_bytes(b"\xff\xfe")
    nul_file = tmp_path / "nul.bin"
    nul_file.write_bytes(b"a\x00b")

    mixed_cache: dict[str, bytes | None] = {}
    read_count["n"] = 0
    with patch.object(Path, "read_bytes", _counting_read_bytes):
        s_non_bin, e1 = read_file_snapshot(non_utf8, allow_binary=True, raw_bytes_cache=mixed_cache)
        s_non_txt, e2 = read_file_snapshot(non_utf8, allow_binary=False, raw_bytes_cache=mixed_cache)
        s_nul_bin, e3 = read_file_snapshot(nul_file, allow_binary=True, raw_bytes_cache=mixed_cache)
        s_nul_txt, e4 = read_file_snapshot(nul_file, allow_binary=False, raw_bytes_cache=mixed_cache)

    assert e1 is None and e2 is None and e3 is None and e4 is None
    assert read_count["n"] == 2
    assert s_non_bin == FileSnapshot(raw_bytes=b"\xff\xfe", content=b"\xff\xfe", exists=True, is_binary=True)
    assert s_non_txt == FileSnapshot(
        raw_bytes=b"\xff\xfe", content=b"\xff\xfe".decode("utf-8", errors="replace"), exists=True, is_binary=False
    )
    assert s_nul_bin == FileSnapshot(raw_bytes=b"a\x00b", content=b"a\x00b", exists=True, is_binary=True)
    assert s_nul_txt == FileSnapshot(raw_bytes=b"a\x00b", content="a\x00b", exists=True, is_binary=True)

    # 4. Non-FileNotFoundError OSError (reading a directory) returns (None, err_dict) without caching
    dir_path = tmp_path / "a_dir"
    dir_path.mkdir()
    err_cache: dict[str, bytes | None] = {}
    s_dir, err_dir = read_file_snapshot(dir_path, raw_bytes_cache=err_cache)
    assert s_dir is None
    assert err_dir is not None and "error" in err_dir
    assert err_cache == {}


def test_commit_or_defer_cleanup_on_rollback_success_and_failure(tmp_path, capsys):
    """_commit_or_defer_transaction cleans up .patchitRIGHT on clean rollback, preserves it on rollback failure."""
    from patchitright_mcp.fs_atomic import atomic_write_text as real_atomic_write_text

    # 1. Clean rollback on second file failure -> .patchitRIGHT removed so future file survives startup recovery
    ws1 = tmp_path / "ws_rb_ok"
    ws1.mkdir()
    f_exist = ws1 / "exist.txt"
    f_exist.write_text("orig")
    f_new = ws1 / "new.txt"

    tx1 = FileTransaction(ws1)
    tx1.register_file(f_exist)
    tx1.register_file(f_new)
    tx1.write_backups()

    calls = {"n": 0}

    def _fail_second(path, content, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full")
        return real_atomic_write_text(path, content, *args, **kwargs)

    with patch("patchitright_mcp.transaction.atomic_write_text", side_effect=_fail_second):
        err = _commit_or_defer_transaction(tx1, {f_exist: "dirty", f_new: "created"})

    assert err is not None and "Failed to commit transaction" in err["error"]
    assert f_exist.read_text() == "orig"
    assert not (ws1 / FileTransaction.BACKUP_DIR).exists()

    # Subsequent user file at f_new survives startup recovery (no stale .missing marker)
    f_new.write_text("user created later")
    FileTransaction.run_startup_recovery(ws1)
    assert f_new.read_text() == "user created later"

    # 2. Rollback failure -> .patchitRIGHT preserved and warning emitted to stderr (stdout empty)
    ws2 = tmp_path / "ws_rb_fail"
    ws2.mkdir()
    f_exist2 = ws2 / "exist2.txt"
    f_exist2.write_text("orig2")
    f_new2 = ws2 / "new2.txt"

    tx2 = FileTransaction(ws2)
    tx2.register_file(f_exist2)
    tx2.register_file(f_new2)
    tx2.write_backups()

    calls2 = {"n": 0}

    def _fail_second2(path, content, *args, **kwargs):
        calls2["n"] += 1
        if calls2["n"] == 2:
            raise OSError("disk full 2")
        return real_atomic_write_text(path, content, *args, **kwargs)

    with (
        patch("patchitright_mcp.transaction.atomic_write_text", side_effect=_fail_second2),
        patch("patchitright_mcp.transaction.atomic_write_bytes", side_effect=PermissionError("locked")),
    ):
        err2 = _commit_or_defer_transaction(tx2, {f_exist2: "dirty2", f_new2: "created2"})

    assert err2 is not None
    assert (ws2 / FileTransaction.BACKUP_DIR).exists()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "[PATCHITRIGHT] Warning: Rollback failed for 'exist2.txt'" in captured.err


def test_commit_transaction_with_delay_failure_diagnostics_and_cleanup(tmp_path, capsys):
    """_commit_transaction_with_delay handles rollback_succeeded=True/False and thread-start failure cleanly."""
    import threading
    from patchitright_mcp.self_mod_safety import _SHUTDOWN_EVENT

    _SHUTDOWN_EVENT.clear()

    # 1. commit() raises OSError with last_rollback_succeeded=True -> cleanup runs, stderr warning
    ws1 = tmp_path / "ws_delay_ok"
    ws1.mkdir()
    f1 = ws1 / "a.txt"
    f1.write_text("v1")
    tx1 = FileTransaction(ws1)
    tx1.register_file(f1)
    tx1.write_backups()
    done1 = threading.Event()
    real_cleanup1 = tx1.cleanup

    def _cleanup1():
        real_cleanup1()
        done1.set()

    def _commit_fail_rb_ok(_mods):
        tx1.last_rollback_succeeded = True
        raise OSError("commit boom 1")

    tx1.cleanup = _cleanup1
    tx1.commit = _commit_fail_rb_ok
    _commit_transaction_with_delay(tx1, {f1: "v2"}, delay=0.0)
    assert done1.wait(timeout=2.0)
    assert not (ws1 / FileTransaction.BACKUP_DIR).exists()
    cap1 = capsys.readouterr()
    assert cap1.out == ""
    assert "[PATCHITRIGHT] Warning: Deferred transaction commit failed (rollback_succeeded=True)" in cap1.err

    # 2. commit() raises OSError with last_rollback_succeeded=False -> .patchitRIGHT preserved, stderr warning
    ws2 = tmp_path / "ws_delay_fail"
    ws2.mkdir()
    f2 = ws2 / "b.txt"
    f2.write_text("v1")
    tx2 = FileTransaction(ws2)
    tx2.register_file(f2)
    tx2.write_backups()
    done2 = threading.Event()

    def _commit_fail_rb_bad(_mods):
        tx2.last_rollback_succeeded = False
        done2.set()
        raise OSError("commit boom 2")

    tx2.commit = _commit_fail_rb_bad
    _commit_transaction_with_delay(tx2, {f2: "v2"}, delay=0.0)
    assert done2.wait(timeout=2.0)
    time.sleep(0.05)
    assert (ws2 / FileTransaction.BACKUP_DIR).exists()
    cap2 = capsys.readouterr()
    assert cap2.out == ""
    assert "[PATCHITRIGHT] Warning: Deferred transaction commit failed (rollback_succeeded=False)" in cap2.err

    # 3. threading.Thread.start raises RuntimeError -> .patchitRIGHT removed, stderr warning
    ws3 = tmp_path / "ws_delay_thread_err"
    ws3.mkdir()
    f3 = ws3 / "c.txt"
    f3.write_text("v1")
    tx3 = FileTransaction(ws3)
    tx3.register_file(f3)
    tx3.write_backups()

    with patch("threading.Thread.start", side_effect=RuntimeError("cannot start thread")):
        _commit_transaction_with_delay(tx3, {f3: "v2"}, delay=0.0)

    assert not (ws3 / FileTransaction.BACKUP_DIR).exists()
    cap3 = capsys.readouterr()
    assert cap3.out == ""
    assert "[PATCHITRIGHT] Warning: Failed to start deferred transaction commit thread" in cap3.err


def test_resolve_fallback_backup_dir_platforms_and_override(tmp_path):
    """resolve_fallback_backup_dir respects PATCHITRIGHT_BACKUP_DIR and OS-standard state dirs."""
    from patchitright_mcp.transaction import resolve_fallback_backup_dir

    custom = tmp_path / "custom_backups"
    assert (
        resolve_fallback_backup_dir(env={"PATCHITRIGHT_BACKUP_DIR": str(custom)})
        == custom.resolve()
    )

    home = tmp_path / "home"
    assert resolve_fallback_backup_dir(
        platform_name="win32",
        env={"LOCALAPPDATA": str(tmp_path / "LocalAppData")},
        home_dir=home,
    ) == (tmp_path / "LocalAppData" / "patchitright" / "tx_backups")
    assert resolve_fallback_backup_dir(
        platform_name="win32",
        env={},
        home_dir=home,
    ) == (home / "AppData" / "Local" / "patchitright" / "tx_backups")
    assert resolve_fallback_backup_dir(
        platform_name="darwin",
        env={},
        home_dir=home,
    ) == (home / "Library" / "Application Support" / "patchitright" / "tx_backups")
    assert resolve_fallback_backup_dir(
        platform_name="linux",
        env={"XDG_STATE_HOME": str(tmp_path / "xdg")},
        home_dir=home,
    ) == (tmp_path / "xdg" / "patchitright" / "tx_backups")
    assert resolve_fallback_backup_dir(
        platform_name="linux",
        env={},
        home_dir=home,
    ) == (home / ".local" / "state" / "patchitright" / "tx_backups")


def test_write_backups_falls_back_on_unwritable_workspace_and_cleans_up(tmp_path, monkeypatch):
    """When workspace_root/.patchitRIGHT raises PermissionError, FileTransaction uses fallback store and cleans up."""
    from patchitright_mcp.patch_file import patch_file, write_file

    readonly_ws = tmp_path / "readonly_ws"
    readonly_ws.mkdir()
    fallback_dir = tmp_path / "fallback_tx_backups"
    target_dir = tmp_path / "writable_project"
    target_dir.mkdir()
    target_patch = target_dir / "app.py"
    target_patch.write_text("value = 1\n", encoding="utf-8")
    target_write = target_dir / "created.py"

    monkeypatch.setenv("PATCHITRIGHT_BACKUP_DIR", str(fallback_dir))
    monkeypatch.chdir(readonly_ws)

    real_makedirs = os.makedirs
    blocked_dir = os.path.normcase(str((readonly_ws / FileTransaction.BACKUP_DIR).resolve()))

    def _guarded_makedirs(name, mode=0o777, exist_ok=False):
        if os.path.normcase(str(Path(name).resolve())) == blocked_dir:
            raise PermissionError(13, "Access is denied", str(name))
        return real_makedirs(name, mode=mode, exist_ok=exist_ok)

    monkeypatch.setattr(os, "makedirs", _guarded_makedirs)

    res_patch = patch_file(
        target_file=str(target_patch),
        search_content="value = 1",
        replace_content="value = 2",
    )
    assert res_patch.get("success") is True, res_patch
    assert target_patch.read_text(encoding="utf-8") == "value = 2\n"

    res_write = write_file(
        target_file=str(target_write),
        code_content="created = True\n",
        allow_overwrite=True,
    )
    assert res_write.get("success") is True, res_write
    assert target_write.read_text(encoding="utf-8") == "created = True\n"

    assert not (readonly_ws / FileTransaction.BACKUP_DIR).exists()
    leftover = list(fallback_dir.iterdir()) if fallback_dir.exists() else []
    assert leftover == []


def test_startup_recovery_recovers_dead_pid_fallback_and_skips_live_pid(tmp_path, monkeypatch):
    """Startup recovery restores dead-PID fallback tx dirs and skips active sibling PID tx dirs."""
    ws = tmp_path / "ws"
    ws.mkdir()
    fallback_dir = tmp_path / "fallback_tx_backups"
    monkeypatch.setenv("PATCHITRIGHT_BACKUP_DIR", str(fallback_dir))

    dead_target = tmp_path / "dead_victim.txt"
    dead_target.write_text("corrupted\n", encoding="utf-8")
    live_target = tmp_path / "live_inflight.txt"
    live_target.write_text("in-flight\n", encoding="utf-8")

    def _seed_tx(dir_name: str, target: Path, backup_text: str) -> Path:
        tx_dir = fallback_dir / dir_name
        parts = list(target.resolve().parts)
        if parts and parts[0].endswith((":\\", ":/", ":")):
            parts[0] = parts[0][0]
        elif parts and parts[0] in ("/", "\\"):
            parts = parts[1:]
        bak_path = tx_dir / "backups" / "absolute" / Path(*parts)
        bak_path.parent.mkdir(parents=True, exist_ok=True)
        bak_path.write_text(backup_text, encoding="utf-8")
        return tx_dir

    dead_tx = _seed_tx("tx-99999999-deadbeef", dead_target, "restored original\n")
    live_tx = _seed_tx(f"tx-{os.getpid()}-livecafe", live_target, "should not overwrite\n")

    FileTransaction.run_startup_recovery(ws)

    assert dead_target.read_text(encoding="utf-8") == "restored original\n"
    assert not dead_tx.exists()
    assert live_target.read_text(encoding="utf-8") == "in-flight\n"
    assert live_tx.exists()


def test_restore_and_startup_recovery_support_consecutive_dot_filenames(tmp_path):
    """Backup restore and startup recovery succeed on valid filenames containing '..'."""
    ws = tmp_path / "ws_dots"
    ws.mkdir()

    dot_file = ws / "dir..v2" / "foo..bar.ts"
    dot_file.parent.mkdir(parents=True)
    dot_file.write_text("original dot content\n", encoding="utf-8")

    # 1. _restore_from_backup_file restores foo..bar.ts cleanly
    tx = FileTransaction(ws)
    tx.register_file(dot_file)
    tx.write_backups()
    dot_file.write_text("corrupted\n", encoding="utf-8")
    bak_path = tx._get_backup_path(dot_file)
    assert tx._restore_from_backup_file(bak_path, dot_file) is True
    assert dot_file.read_text(encoding="utf-8") == "original dot content\n"

    # 2. run_startup_recovery restores foo..bar.ts and removes .missing marker for created..file.ts
    dot_file.write_text("corrupted during crash\n", encoding="utf-8")
    created_dot = ws / "dir..v2" / "created..file.ts"
    created_dot.write_text("crashed partial\n", encoding="utf-8")
    missing_marker = Path(str(tx._get_backup_path(created_dot)) + FileTransaction.MISSING_MARKER_SUFFIX)
    missing_marker.parent.mkdir(parents=True, exist_ok=True)
    missing_marker.write_bytes(b"")

    now = time.time()
    for p in (dot_file, bak_path, created_dot, missing_marker):
        os.utime(p, (now, now))

    FileTransaction.run_startup_recovery(ws)
    assert dot_file.read_text(encoding="utf-8") == "original dot content\n"
    assert not created_dot.exists()
    assert not (ws / FileTransaction.BACKUP_DIR).exists()


def test_restore_guards_reject_mid_path_traversal_and_symlinks_before_resolve(tmp_path):
    """_restore_from_backup_file and _restore_single_backup reject '..' segments and symlinks before resolve()."""
    ws = tmp_path / "ws_guard"
    (ws / "sub").mkdir(parents=True)

    seed = ws / "seed.txt"
    seed.write_text("BACKUP_PAYLOAD\n", encoding="utf-8")
    victim = ws / "victim.txt"
    victim.write_text("ORIGINAL_VICTIM\n", encoding="utf-8")

    tx = FileTransaction(ws)
    tx.register_file(seed)
    tx.write_backups()
    seed_bak = tx._get_backup_path(seed)

    # 1. Mid-path traversal in target_path rejected before .resolve()
    traversal_target = Path(f"{ws}/sub/../victim.txt")
    assert tx._restore_from_backup_file(seed_bak, traversal_target) is False
    assert victim.read_text(encoding="utf-8") == "ORIGINAL_VICTIM\n"

    # 2. Mid-path traversal in backup_path rejected before .resolve()
    traversal_bak = Path(f"{seed_bak.parent}/nested/../{seed_bak.name}")
    assert tx._restore_from_backup_file(traversal_bak, victim) is False
    assert victim.read_text(encoding="utf-8") == "ORIGINAL_VICTIM\n"

    # 3. _restore_single_backup rejects traversal in bak_path as well as target_path
    FileTransaction._restore_single_backup(traversal_bak, victim, tx.backup_root, allowed_target_root=ws)
    assert victim.read_text(encoding="utf-8") == "ORIGINAL_VICTIM\n"

    # 4. Symlinked target_path rejected in _restore_from_backup_file
    link_target = ws / "link_victim.txt"
    try:
        link_target.symlink_to(victim)
    except OSError:
        return
    assert tx._restore_from_backup_file(seed_bak, link_target) is False
    assert victim.read_text(encoding="utf-8") == "ORIGINAL_VICTIM\n"


def test_read_file_snapshot_dict_scoped_cache_lock_and_concurrent_miss_race(tmp_path):
    """read_file_snapshot holds cache_lock strictly around dict ops, never across disk I/O, and uses setdefault."""
    import threading

    from patchitright_mcp.transaction import read_file_snapshot

    class _TrackingLock:
        def __init__(self) -> None:
            self._lock = threading.Lock()
            self.enter_count = 0
            self.exit_count = 0
            self.held = False

        def reset(self) -> None:
            self.enter_count = 0
            self.exit_count = 0

        def __enter__(self) -> None:
            self._lock.acquire()
            self.enter_count += 1
            self.held = True

        def __exit__(self, exc_type, exc, tb) -> None:
            self.held = False
            self.exit_count += 1
            self._lock.release()

    tracking_lock = _TrackingLock()
    cache: dict[str, bytes | None] = {}
    sample = tmp_path / "sample.txt"
    sample.write_bytes(b"hello\n")

    real_read_bytes = Path.read_bytes
    read_calls = 0
    lock_held_during_read: list[bool] = []

    def _spy_read_bytes(self_path: Path) -> bytes:
        nonlocal read_calls
        read_calls += 1
        lock_held_during_read.append(tracking_lock.held)
        return real_read_bytes(self_path)

    with patch.object(Path, "read_bytes", _spy_read_bytes):
        # 1. Cache miss: lock released across read_bytes, 2 lock acquisitions (get + setdefault)
        snap, err = read_file_snapshot(sample, raw_bytes_cache=cache, cache_lock=tracking_lock)
        assert err is None and snap is not None
        assert snap.raw_bytes == b"hello\n"
        assert lock_held_during_read == [False]
        assert read_calls == 1
        assert tracking_lock.enter_count == 2
        assert tracking_lock.exit_count == 2
        assert not tracking_lock.held

        # 2. Cache hit (populated bytes): 1 lock acquisition, 0 new disk reads
        tracking_lock.reset()
        snap_hit, err_hit = read_file_snapshot(sample, raw_bytes_cache=cache, cache_lock=tracking_lock)
        assert err_hit is None and snap_hit is not None
        assert snap_hit.raw_bytes == b"hello\n"
        assert read_calls == 1
        assert tracking_lock.enter_count == 1
        assert tracking_lock.exit_count == 1

        # 3. Missing file miss then cached None hit via _UNSET sentinel
        missing = tmp_path / "missing.txt"
        tracking_lock.reset()
        snap_miss_none, err_none = read_file_snapshot(missing, raw_bytes_cache=cache, cache_lock=tracking_lock)
        assert err_none is None and snap_miss_none is not None
        assert snap_miss_none.exists is False
        assert snap_miss_none.raw_bytes is None
        assert read_calls == 2
        assert lock_held_during_read == [False, False]
        assert tracking_lock.enter_count == 2
        assert tracking_lock.exit_count == 2

        tracking_lock.reset()
        snap_hit_none, err_none2 = read_file_snapshot(missing, raw_bytes_cache=cache, cache_lock=tracking_lock)
        assert err_none2 is None and snap_hit_none is not None
        assert snap_hit_none.exists is False
        assert snap_hit_none.raw_bytes is None
        assert read_calls == 2
        assert tracking_lock.enter_count == 1
        assert tracking_lock.exit_count == 1

    # 4. Simulated concurrent miss race: pre-populate canonical bytes inside read_bytes
    race_file = tmp_path / "race.txt"
    race_file.write_bytes(b"racy-disk\n")
    race_norm_key = os.path.normcase(str(race_file.resolve()))
    race_cache: dict[str, bytes | None] = {}
    tracking_lock.reset()

    def _racy_read_bytes(self_path: Path) -> bytes:
        assert not tracking_lock.held
        race_cache[race_norm_key] = b"canonical\n"
        return b"racy-disk\n"

    with patch.object(Path, "read_bytes", _racy_read_bytes):
        race_snap, race_err = read_file_snapshot(race_file, raw_bytes_cache=race_cache, cache_lock=tracking_lock)

    assert race_err is None and race_snap is not None
    assert race_snap.raw_bytes == b"canonical\n"
    assert race_snap.content == "canonical\n"
    assert race_cache[race_norm_key] == b"canonical\n"
    assert tracking_lock.enter_count == 2
    assert tracking_lock.exit_count == 2
