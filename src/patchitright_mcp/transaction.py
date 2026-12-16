from __future__ import annotations

import errno
import os
import shutil
import hashlib
import sys
import uuid
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional, Union

from .fs_atomic import atomic_write_bytes, atomic_write_text
from .workspace import has_traversal_segment

_UNSET = object()
_UNWRITABLE_ERRNOS = frozenset({errno.EACCES, errno.EPERM, errno.EROFS})


def resolve_fallback_backup_dir(
    *,
    platform_name: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    home_dir: Optional[Path] = None,
) -> Path:
    """Resolve the OS-standard per-user fallback directory for transaction backups."""
    active_env = os.environ if env is None else env
    raw_override = active_env.get("PATCHITRIGHT_BACKUP_DIR", "").strip()
    if raw_override:
        return Path(raw_override).expanduser().resolve()

    plat = sys.platform if platform_name is None else platform_name
    home = Path.home() if home_dir is None else home_dir

    if plat == "win32":
        local_app_data = active_env.get("LOCALAPPDATA", "").strip()
        base = Path(local_app_data) if local_app_data else (home / "AppData" / "Local")
        return base / "patchitright" / "tx_backups"
    if plat == "darwin":
        return home / "Library" / "Application Support" / "patchitright" / "tx_backups"

    xdg_state = active_env.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg_state) if xdg_state else (home / ".local" / "state")
    return base / "patchitright" / "tx_backups"


def _is_permission_or_readonly_error(exc: OSError) -> bool:
    if isinstance(exc, PermissionError):
        return True
    if exc.errno in _UNWRITABLE_ERRNOS:
        return True
    if getattr(exc, "winerror", None) in (5, 19):  # ACCESS_DENIED, WRITE_PROTECT
        return True
    return False


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return ctypes.get_last_error() == ERROR_ACCESS_DENIED
        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _parse_tx_dir_pid(dir_name: str) -> Optional[int]:
    if not dir_name.startswith("tx-"):
        return None
    parts = dir_name.split("-", 2)
    if len(parts) < 3 or not parts[1].isdigit():
        return None
    return int(parts[1])


@dataclass(frozen=True)
class FileSnapshot:
    raw_bytes: Optional[bytes]
    content: Union[str, bytes]
    exists: bool
    is_binary: bool


def read_file_snapshot(
    target_path: Path,
    *,
    allow_binary: bool = False,
    raw_bytes_cache: Optional[dict[str, Optional[bytes]]] = None,
    cache_lock: Optional[AbstractContextManager[Any]] = None,
) -> tuple[Optional[FileSnapshot], Optional[dict]]:
    """Read raw bytes once (cached by normcase resolved path) and project per caller's allow_binary mode."""
    try:
        resolved = target_path.resolve()
        norm_key = os.path.normcase(str(resolved))
    except OSError as e:
        return None, {"error": f"Failed to read file: {e}"}

    cached: Any = _UNSET
    if raw_bytes_cache is not None:
        if cache_lock is not None:
            with cache_lock:
                cached = raw_bytes_cache.get(norm_key, _UNSET)
        else:
            cached = raw_bytes_cache.get(norm_key, _UNSET)

    if cached is not _UNSET:
        raw_bytes: Optional[bytes] = cached
    else:
        try:
            raw_bytes = resolved.read_bytes()
        except FileNotFoundError:
            raw_bytes = None
        except OSError as e:
            return None, {"error": f"Failed to read file: {e}"}
        if raw_bytes_cache is not None:
            if cache_lock is not None:
                with cache_lock:
                    raw_bytes = raw_bytes_cache.setdefault(norm_key, raw_bytes)
            else:
                raw_bytes = raw_bytes_cache.setdefault(norm_key, raw_bytes)

    if raw_bytes is None:
        return FileSnapshot(raw_bytes=None, content="", exists=False, is_binary=False), None

    has_null = b"\x00" in raw_bytes
    if not allow_binary:
        content = raw_bytes.decode("utf-8", errors="replace")
        return FileSnapshot(raw_bytes=raw_bytes, content=content, exists=True, is_binary=has_null), None

    if has_null:
        return FileSnapshot(raw_bytes=raw_bytes, content=raw_bytes, exists=True, is_binary=True), None
    try:
        decoded_utf8 = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return FileSnapshot(raw_bytes=raw_bytes, content=raw_bytes, exists=True, is_binary=True), None
    return FileSnapshot(raw_bytes=raw_bytes, content=decoded_utf8, exists=True, is_binary=False), None


class FileTransaction:
    """Manages transactional backup, rollback, and startup recovery of files."""

    BACKUP_DIR = ".patchitRIGHT"
    MISSING_MARKER_SUFFIX = ".missing"

    def __init__(self, workspace_root: Path):
        self.workspace_root = workspace_root.resolve()
        self.backup_base_dir = self.workspace_root / self.BACKUP_DIR
        self.backup_root = self.backup_base_dir / "backups"
        self._using_fallback: bool = False
        self._backups = []  # List of tuples: (target_path, original_bytes, original_hash, backup_path)
        self.last_rollback_succeeded: bool = False

    def register_file(
        self,
        target_path: Path,
        original_bytes: Union[bytes, None, object] = _UNSET,
    ) -> str:
        """Records target file state from an optional pre-read snapshot or disk, returning original text."""
        target_abs = target_path.resolve()
        if original_bytes is _UNSET:
            if not target_abs.exists():
                resolved_bytes: Optional[bytes] = None
                original_hash = hashlib.sha256(b"").hexdigest()
                original_content = ""
            else:
                resolved_bytes = target_abs.read_bytes()
                original_hash = hashlib.sha256(resolved_bytes).hexdigest()
                original_content = resolved_bytes.decode("utf-8", errors="replace").replace("\r\n", "\n")
        elif original_bytes is None:
            resolved_bytes = None
            original_hash = hashlib.sha256(b"").hexdigest()
            original_content = ""
        elif isinstance(original_bytes, bytes):
            resolved_bytes = original_bytes
            original_hash = hashlib.sha256(resolved_bytes).hexdigest()
            original_content = resolved_bytes.decode("utf-8", errors="replace").replace("\r\n", "\n")
        else:
            raise TypeError(f"original_bytes must be bytes or None, got {type(original_bytes).__name__}")

        backup_path = self._get_backup_path(target_abs)
        self._backups.append((target_abs, resolved_bytes, original_hash, backup_path))

        return original_content

    def _get_absolute_backup_path(self, target_path: Path) -> Path:
        parts = list(target_path.parts)
        if parts and parts[0].endswith((":\\", ":/", ":")):
            drive = parts[0][0]
            parts[0] = drive
        elif parts and (parts[0] == "/" or parts[0] == "\\"):
            parts = parts[1:]
        return self.backup_root / "absolute" / Path(*parts)

    def _get_backup_path(self, target_path: Path) -> Path:
        """Resolve a safe, collision-free backup path inside .patchitRIGHT/backups/."""
        target_abs = target_path.resolve()
        if self._using_fallback:
            return self._get_absolute_backup_path(target_abs)
        try:
            target_norm = Path(os.path.normcase(str(target_abs)))
            base_norm = Path(os.path.normcase(str(self.workspace_root)))
            # Check relative structure
            _ = target_norm.relative_to(base_norm)
            rel_parts = target_abs.parts[len(self.workspace_root.parts):]
            return self.backup_root / "relative" / Path(*rel_parts)
        except ValueError:
            return self._get_absolute_backup_path(target_path)

    def _activate_fallback_backup_store(self) -> None:
        """Switch backup storage to a per-transaction dir under the OS user state directory."""
        fallback_parent = resolve_fallback_backup_dir()
        tx_dir = fallback_parent / f"tx-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._using_fallback = True
        self.backup_base_dir = tx_dir
        self.backup_root = tx_dir / "backups"
        self._backups = [
            (target_abs, original_bytes, original_hash, self._get_absolute_backup_path(target_abs))
            for target_abs, original_bytes, original_hash, _ in self._backups
        ]
        if os.name != "nt":
            os.makedirs(self.backup_base_dir, mode=0o700, exist_ok=True)
        else:
            os.makedirs(self.backup_base_dir, exist_ok=True)
        os.makedirs(self.backup_root, exist_ok=True)

    def write_backups(self) -> None:
        """Writes backup files to disk (prepared phase)."""
        backup_dir = self.backup_base_dir
        if backup_dir.is_file():
            try:
                backup_dir.unlink()
            except Exception:
                pass
        try:
            if os.name != "nt":
                os.makedirs(backup_dir, mode=0o700, exist_ok=True)
            else:
                os.makedirs(backup_dir, exist_ok=True)
            os.makedirs(self.backup_root, exist_ok=True)
        except OSError as exc:
            if not self._using_fallback and _is_permission_or_readonly_error(exc):
                self._activate_fallback_backup_store()
            else:
                raise
        for _, original_bytes, _, backup_path in self._backups:
            if original_bytes is None:
                marker_path = Path(str(backup_path) + self.MISSING_MARKER_SUFFIX)
                atomic_write_bytes(marker_path, b"")
            else:
                atomic_write_bytes(backup_path, original_bytes)

    def check_optimistic_locking(self) -> tuple[bool, Optional[Path]]:
        """Verifies that none of the registered files have changed since they were read."""
        for target_path, original_bytes, original_hash, _ in self._backups:
            if original_bytes is None:
                if target_path.exists():
                    return False, target_path
            else:
                try:
                    current_bytes = target_path.read_bytes()
                    current_hash = hashlib.sha256(current_bytes).hexdigest()
                    if current_hash != original_hash:
                        return False, target_path
                except Exception:
                    return False, target_path
        return True, None

    def commit(self, modifications: dict[Path, Optional[Union[str, bytes]]]) -> None:
        """Writes or deletes the target files. Throws if an operation fails."""
        self.last_rollback_succeeded = False
        written: list[Path] = []
        try:
            for target_path, content in modifications.items():
                if content is None:
                    target_path.unlink(missing_ok=True)
                elif isinstance(content, bytes):
                    atomic_write_bytes(target_path, content)
                else:
                    atomic_write_text(target_path, content, encoding="utf-8", newline="")
                written.append(target_path.resolve())
        except Exception as e:
            # Rollback written ones and propagate error
            self.last_rollback_succeeded = self.rollback(written)
            raise e

    def rollback(self, targets_to_restore: Optional[list[Path]] = None) -> bool:
        """Rolls back the modified target files using memory state or backup files."""
        self.last_rollback_succeeded = False
        targets = {p.resolve() for p in targets_to_restore} if targets_to_restore is not None else None
        all_ok = True

        for target_path, original_bytes, _, backup_path in self._backups:
            if targets is not None and target_path not in targets:
                continue
            if original_bytes is None:
                try:
                    target_path.unlink(missing_ok=True)
                except Exception as e:
                    all_ok = False
                    print(
                        f"[PATCHITRIGHT] Warning: Rollback failed for '{target_path.name}': {e}",
                        file=sys.stderr,
                    )
            else:
                try:
                    atomic_write_bytes(target_path, original_bytes)
                except Exception as e:
                    # Fallback to backup files if memory write fails
                    if not self._restore_from_backup_file(backup_path, target_path):
                        all_ok = False
                        print(
                            f"[PATCHITRIGHT] Warning: Rollback failed for '{target_path.name}': {e}",
                            file=sys.stderr,
                        )
        self.last_rollback_succeeded = all_ok
        return all_ok

    def _restore_from_backup_file(self, backup_path: Path, target_path: Path) -> bool:
        """Helper to restore a backup file under safety check."""
        try:
            if (
                has_traversal_segment(backup_path)
                or has_traversal_segment(target_path)
                or backup_path.is_symlink()
                or target_path.is_symlink()
            ):
                return False
            # Security guard: prevent path traversal outside backup_root
            backup_root_norm = self.backup_root.resolve()
            backup_path_norm = backup_path.resolve()
            target_path_norm = target_path.resolve()
            if (
                backup_path_norm.exists()
                and backup_root_norm in backup_path_norm.parents
                and target_path_norm.is_absolute()
            ):
                atomic_write_bytes(target_path_norm, backup_path_norm.read_bytes())  # NOSONAR
                return True
            return False
        except Exception as e:
            print(
                f"[PATCHITRIGHT] Warning: Rollback failed for '{target_path.name}': {e}",
                file=sys.stderr,
            )
            return False

    def cleanup(self) -> None:
        """Deletes the hidden backup directory structure completely."""
        shutil.rmtree(self.backup_base_dir, ignore_errors=True)

    @staticmethod
    def _is_within_root(path: Path, root: Path) -> bool:
        try:
            path_norm = Path(os.path.normcase(str(path.resolve())))
            root_norm = Path(os.path.normcase(str(root.resolve())))
            path_norm.relative_to(root_norm)
            return True
        except (ValueError, OSError, RuntimeError):
            return False

    @classmethod
    def run_startup_recovery(cls, workspace_root: Path) -> None:
        """Scan for dirty backups in workspace .patchitRIGHT/backups and fallback store."""
        cls._recover_workspace_backup_dir(workspace_root)
        cls._recover_fallback_backup_store()

    @classmethod
    def _recover_workspace_backup_dir(cls, workspace_root: Path) -> None:
        try:
            workspace_root = workspace_root.resolve()
            backup_root = workspace_root / cls.BACKUP_DIR / "backups"
            if not backup_root.exists():
                return
        except OSError:
            return

        try:
            # 1. Recover legacy top-level backups (excluding reserved namespaces) and relative backups
            cls._recover_root_backups(
                backup_root, workspace_root, exclude_top_dirs=("relative", "absolute")
            )
            rel_root = backup_root / "relative"
            if rel_root.exists():
                cls._recover_root_backups(rel_root, workspace_root)

            # 2. Recover absolute backups
            abs_root = backup_root / "absolute"
            cls._recover_absolute_backups(abs_root)

            # Clean up backups
            shutil.rmtree(workspace_root / cls.BACKUP_DIR, ignore_errors=True)
        except Exception:
            pass

    @classmethod
    def _recover_fallback_backup_store(cls) -> None:
        try:
            fallback_root = resolve_fallback_backup_dir()
            if not fallback_root.exists() or not fallback_root.is_dir():
                return
            entries = list(fallback_root.iterdir())
        except OSError:
            return

        for tx_dir in entries:
            try:
                if not tx_dir.is_dir() or tx_dir.is_symlink():
                    continue
                pid = _parse_tx_dir_pid(tx_dir.name)
                if pid is None or _is_pid_alive(pid):
                    continue
                abs_root = tx_dir / "backups" / "absolute"
                if abs_root.exists():
                    cls._recover_absolute_backups(abs_root)
                shutil.rmtree(tx_dir, ignore_errors=True)
            except Exception:
                pass

    @classmethod
    def _recover_root_backups(
        cls,
        rel_root: Path,
        workspace_root: Path,
        exclude_top_dirs: tuple[str, ...] = (),
    ) -> None:
        if not rel_root.exists():
            return
        for root, dirnames, files in os.walk(rel_root):
            if exclude_top_dirs and Path(root) == rel_root:
                dirnames[:] = [d for d in dirnames if d not in exclude_top_dirs]
            for file in files:
                if file.endswith(".patchitright.tmp"):
                    continue
                bak_path = Path(root) / file
                if bak_path.is_symlink():
                    continue
                if file.endswith(cls.MISSING_MARKER_SUFFIX):
                    rel_file_path = bak_path.relative_to(rel_root)
                    str_rel = str(rel_file_path)[:-len(cls.MISSING_MARKER_SUFFIX)]
                    target_path = workspace_root / Path(str_rel)
                    cls._unlink_missing_target(
                        bak_path, target_path, rel_root, allowed_target_root=workspace_root
                    )
                else:
                    rel_file_path = bak_path.relative_to(rel_root)
                    target_path = workspace_root / rel_file_path
                    cls._restore_single_backup(
                        bak_path, target_path, rel_root, allowed_target_root=workspace_root
                    )

    @classmethod
    def _recover_absolute_backups(cls, abs_root: Path) -> None:
        if not abs_root.exists():
            return
        for root, _, files in os.walk(abs_root):
            for file in files:
                if file.endswith(".patchitright.tmp"):
                    continue
                bak_path = Path(root) / file
                if bak_path.is_symlink():
                    continue
                if file.endswith(cls.MISSING_MARKER_SUFFIX):
                    rel_file_path = bak_path.relative_to(abs_root)
                    str_rel = str(rel_file_path)[:-len(cls.MISSING_MARKER_SUFFIX)]
                    parts = list(Path(str_rel).parts)
                    if not parts:
                        continue
                    if len(parts[0]) == 1 and parts[0].isalpha():
                        drive = parts[0] + ":\\"
                        target_path = Path(drive) / Path(*parts[1:])
                    else:
                        target_path = Path("/") / Path(*parts)
                    cls._unlink_missing_target(bak_path, target_path, abs_root)
                else:
                    rel_file_path = bak_path.relative_to(abs_root)
                    parts = list(rel_file_path.parts)
                    if not parts:
                        continue
                    if len(parts[0]) == 1 and parts[0].isalpha():
                        drive = parts[0] + ":\\"
                        target_path = Path(drive) / Path(*parts[1:])
                    else:
                        target_path = Path("/") / Path(*parts)
                    cls._restore_single_backup(bak_path, target_path, abs_root)

    @staticmethod
    def _unlink_missing_target(
        bak_path: Path,
        target_path: Path,
        allowed_root: Path,
        allowed_target_root: Optional[Path] = None,
    ) -> None:
        """Unlink a target created during a crashed commit only if safe and not recreated after the backup."""
        try:
            if has_traversal_segment(bak_path) or has_traversal_segment(target_path):
                return
            if bak_path.is_symlink() or target_path.is_symlink():
                return
            allowed_root_norm = allowed_root.resolve()
            bak_path_norm = bak_path.resolve()
            target_path_norm = target_path.resolve()
            if not bak_path_norm.exists() or not target_path_norm.exists():
                return
            if not target_path_norm.is_file() or not target_path_norm.is_absolute():
                return
            bak_case = Path(os.path.normcase(str(bak_path_norm)))
            root_case = Path(os.path.normcase(str(allowed_root_norm)))
            if bak_case == root_case:
                return
            try:
                bak_case.relative_to(root_case)
            except ValueError:
                return
            if allowed_target_root is not None:
                target_case = Path(os.path.normcase(str(target_path_norm)))
                allowed_target_case = Path(os.path.normcase(str(allowed_target_root.resolve())))
                if target_case == allowed_target_case:
                    return
                try:
                    target_case.relative_to(allowed_target_case)
                except ValueError:
                    return
            bak_mtime = bak_path_norm.stat().st_mtime
            target_mtime = target_path_norm.stat().st_mtime
            if target_mtime <= bak_mtime + 2:
                target_path_norm.unlink(missing_ok=True)
        except Exception as e:
            print(
                f"[PATCHITRIGHT] Warning: Startup recovery failed for '{target_path.name}': {e}",
                file=sys.stderr,
            )

    @staticmethod
    def _restore_single_backup(
        bak_path: Path,
        target_path: Path,
        allowed_root: Path,
        allowed_target_root: Optional[Path] = None,
    ) -> None:
        """Restore target file from .bak with timestamps and security path check."""
        try:
            if (
                has_traversal_segment(bak_path)
                or has_traversal_segment(target_path)
                or bak_path.is_symlink()
                or target_path.is_symlink()
            ):
                return
            # Security check: ensure bak_path is inside allowed_root
            allowed_root_norm = allowed_root.resolve()
            bak_path_norm = bak_path.resolve()
            target_path_norm = target_path.resolve()

            if not bak_path_norm.exists() or allowed_root_norm not in bak_path_norm.parents:
                return

            if not target_path_norm.is_absolute():
                return
            if allowed_target_root is not None and not FileTransaction._is_within_root(
                target_path_norm, allowed_target_root
            ):
                return

            if not target_path_norm.exists():
                atomic_write_bytes(target_path_norm, bak_path_norm.read_bytes())  # NOSONAR
                return

            bak_mtime = bak_path_norm.stat().st_mtime
            target_mtime = target_path_norm.stat().st_mtime
            if target_mtime <= bak_mtime + 2:
                atomic_write_bytes(target_path_norm, bak_path_norm.read_bytes())  # NOSONAR
        except Exception as e:
            print(
                f"[PATCHITRIGHT] Warning: Startup recovery failed for '{target_path.name}': {e}",
                file=sys.stderr,
            )
