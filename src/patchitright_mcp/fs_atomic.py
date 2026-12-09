"""OS-level atomic file write helpers using sibling staging files and os.replace()."""

from __future__ import annotations

import errno
import os
import secrets
import stat
import time
from pathlib import Path
from typing import Optional


def _validate_retry_policy(max_retries: int, retry_base_delay: float) -> None:
    if max_retries < 1:
        raise ValueError("max_retries must be >= 1")
    if retry_base_delay < 0:
        raise ValueError("retry_base_delay must be >= 0")


def atomic_write_bytes(
    target_path: Path,
    data: bytes,
    *,
    max_retries: int = 5,
    retry_base_delay: float = 0.02,
) -> None:
    """Atomically write bytes to target_path via a sibling .patchitright.tmp file and os.replace()."""
    _validate_retry_policy(max_retries, retry_base_delay)

    target_path = Path(target_path)
    target_path.parent.mkdir(parents=True, exist_ok=True)

    existing_mode: Optional[int] = None
    try:
        existing_mode = stat.S_IMODE(target_path.stat().st_mode)
    except FileNotFoundError:
        existing_mode = None

    # Existing files start at 0o600 so restricted files (e.g. .env) are never briefly world-readable;
    # new files use 0o666 so the OS kernel applies the process umask atomically without calling os.umask().
    open_mode = 0o600 if existing_mode is not None else 0o666
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd: Optional[int] = None
    tmp_path: Optional[Path] = None
    try:
        for _ in range(16):
            candidate = target_path.parent / f".{target_path.name}.{secrets.token_hex(8)}.patchitright.tmp"
            try:
                fd = os.open(candidate, flags, open_mode)
                tmp_path = candidate
                break
            except FileExistsError:
                continue
        if fd is None or tmp_path is None:
            raise FileExistsError(f"Failed to allocate unique staging file in {target_path.parent}")

        f = os.fdopen(fd, "wb")
        fd = None  # Ownership transferred to file object; prevent double os.close(fd) on error
        with f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())

        if existing_mode is not None and os.name != "nt":
            os.chmod(tmp_path, existing_mode)

        for attempt in range(max_retries):
            try:
                os.replace(tmp_path, target_path)
                tmp_path = None
                break
            except OSError as exc:
                is_transient = isinstance(exc, PermissionError) or exc.errno == errno.EBUSY
                if not is_transient or attempt >= max_retries - 1:
                    raise
                if retry_base_delay > 0:
                    time.sleep(retry_base_delay * (2**attempt))
    except BaseException:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def atomic_write_text(
    target_path: Path,
    content: str,
    encoding: str = "utf-8",
    newline: str = "",
    *,
    max_retries: int = 5,
    retry_base_delay: float = 0.02,
) -> None:
    """Atomically write text to target_path via atomic_write_bytes(), preserving newline semantics."""
    _validate_retry_policy(max_retries, retry_base_delay)

    if newline == "":
        encoded = content.encode(encoding)
    elif newline is None:
        encoded = content.replace("\n", os.linesep).encode(encoding)
    else:
        encoded = content.replace("\n", newline).encode(encoding)

    atomic_write_bytes(
        target_path,
        encoded,
        max_retries=max_retries,
        retry_base_delay=retry_base_delay,
    )
