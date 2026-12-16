"""Self-modification safety, delayed background writers, and jcodemunch background sync."""
import logging
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Optional, Union
from .fs_atomic import atomic_write_text
from .transaction import FileTransaction
from .workspace import resolve_transaction_root

logger = logging.getLogger(__name__)
_SHUTDOWN_EVENT = threading.Event()


def get_commit_delay() -> float:
    """Get configurable self-modification commit delay in seconds (default 0.5s)."""
    env_delay = os.environ.get("PATCHITRIGHT_COMMIT_DELAY")
    if env_delay is not None:
        try:
            return max(0.0, float(env_delay))
        except ValueError:
            logger.info("Invalid PATCHITRIGHT_COMMIT_DELAY value %r; falling back to default 0.5s", env_delay)
    return 0.5


def set_shutdown_event() -> None:
    """Signal background worker threads to cancel pending operations on server shutdown."""
    _SHUTDOWN_EVENT.set()


def trigger_jcodemunch_sync(file_paths: Union[Path, list[Path]], storage_path: Optional[str] = None) -> None:
    """Trigger optional jCodeMunch CLI file re-indexing when enabled and CLI is installed."""
    enabled = os.environ.get("PATCHITRIGHT_SYNC_JCODEMUNCH", "").lower() in ("true", "1", "yes")
    if not enabled:
        return

    cli_exe = shutil.which("jcodemunch-mcp")
    if not cli_exe:
        return

    if isinstance(file_paths, Path):
        file_paths = [file_paths]

    def worker():
        startupinfo = None
        if sys.platform == "win32":
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW

        for path in file_paths:
            try:
                abs_path = str(path.resolve())
                cmd = [cli_exe, "index-file", abs_path]
                if storage_path:
                    cmd.extend(["--db", storage_path])

                subprocess.run(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    startupinfo=startupinfo,
                )
            except Exception as e:
                print(f"[PATCHITRIGHT] Warning: Failed to trigger jcodemunch sync for {path}: {e}", file=sys.stderr)

    try:
        threading.Thread(target=worker, daemon=True).start()
    except Exception as e:
        print(f"[PATCHITRIGHT] Warning: Failed to spawn jcodemunch sync thread: {e}", file=sys.stderr)


def _get_linter_suggestion(target_file: str) -> str:
    """Get formatting/linter recommendation based on target file extension."""
    suffix = Path(target_file).suffix.lower()
    if suffix in (".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".jsx", ".tsx", ".json", ".jsonc", ".json5"):
        return "You can run `npx --offline @biomejs/biome check --write` on this file to automatically fix lint/format warnings."
    elif suffix == ".py":
        return "You can run `ruff check --fix` on this file to automatically fix lint warnings."
    return ""


def _write_file_with_delay(path: Path, content: str, delay: Optional[float] = None) -> None:
    """Write content to path after a short delay on a background thread."""
    actual_delay = delay if delay is not None else get_commit_delay()

    def worker():
        if actual_delay > 0 and _SHUTDOWN_EVENT.wait(actual_delay):
            return
        try:
            atomic_write_text(path, content, encoding="utf-8", newline="")
            trigger_jcodemunch_sync(path)
        except Exception as e:
            print(f"[PATCHITRIGHT] Warning: Delayed file write failed for {path}: {e}", file=sys.stderr)

    try:
        threading.Thread(target=worker, daemon=True).start()
    except Exception as e:
        print(f"[PATCHITRIGHT] Warning: Failed to spawn delayed file write thread: {e}", file=sys.stderr)


def _write_patched_file(target_path: Path, content: str) -> None:
    """Write patched content to target_path, delaying if it's a self-modification."""
    try:
        is_self_mod = target_path.resolve().is_relative_to(Path(__file__).parent.resolve())
    except Exception:
        is_self_mod = False

    if is_self_mod:
        _write_file_with_delay(target_path, content)
    else:
        atomic_write_text(target_path, content, encoding="utf-8", newline="")
        trigger_jcodemunch_sync(target_path)


def _commit_transaction_with_delay(
    transaction: FileTransaction,
    modifications: dict[Path, Optional[Union[str, bytes]]],
    delay: Optional[float] = None,
) -> None:
    """Commit transaction after a short delay on a background thread for self-modification."""
    actual_delay = delay if delay is not None else get_commit_delay()

    def worker():
        if actual_delay > 0 and _SHUTDOWN_EVENT.wait(actual_delay):
            transaction.cleanup()
            return
        try:
            transaction.commit(modifications)
            transaction.cleanup()
            for target_path, content in modifications.items():
                if content is not None and target_path.exists():
                    trigger_jcodemunch_sync(target_path)
        except Exception as e:
            rollback_ok = getattr(transaction, "last_rollback_succeeded", False)
            print(
                f"[PATCHITRIGHT] Warning: Deferred transaction commit failed "
                f"(rollback_succeeded={rollback_ok}): {e}",
                file=sys.stderr,
            )
            if rollback_ok:
                transaction.cleanup()

    try:
        threading.Thread(target=worker, daemon=True).start()
    except Exception as e:
        print(
            f"[PATCHITRIGHT] Warning: Failed to start deferred transaction commit thread: {e}",
            file=sys.stderr,
        )
        transaction.cleanup()


def _commit_or_defer_transaction(
    transaction: FileTransaction,
    modifications: dict[Path, Optional[Union[str, bytes]]],
) -> Optional[dict]:
    """Commit transaction atomically or schedule deferred commit for self-modifications."""
    is_self_mod = False
    try:
        self_dir = Path(__file__).parent.resolve()
        is_self_mod = any(p.resolve().is_relative_to(self_dir) for p in modifications.keys())
    except Exception:
        is_self_mod = False

    if is_self_mod:
        _commit_transaction_with_delay(transaction, modifications)
    else:
        try:
            transaction.commit(modifications)
            transaction.cleanup()
            for p, content in modifications.items():
                if content is not None and p.exists():
                    trigger_jcodemunch_sync(p)
        except Exception as e:
            if getattr(transaction, "last_rollback_succeeded", False):
                transaction.cleanup()
            return {"error": f"Failed to commit transaction: {e}"}
    return None


def run_startup_recovery(workspace_root: Optional[Path] = None, workspace_path: Optional[Path] = None) -> None:
    """Run transaction recovery logic upon startup."""
    try:
        ws = workspace_root or workspace_path or resolve_transaction_root()
    except OSError:
        return
    FileTransaction.run_startup_recovery(ws)
