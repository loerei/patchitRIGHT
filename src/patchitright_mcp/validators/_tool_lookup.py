"""Thread-safe bounded lookup cache for validator CLI executables."""

from __future__ import annotations

import math
import os
import shutil
import stat
import sys
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Optional

_MISS = object()


def _call_which(which_fn: Any, command_name: str, path: Optional[str]) -> Optional[str]:
    """Invoke shutil.which preserving 1-arg arity when path is None."""
    if path is None:
        return which_fn(command_name)
    return which_fn(command_name, path=path)


def _probe_local_candidates(
    bin_dir: Path,
    candidate_names: tuple[str, ...],
) -> tuple[Optional[str], bool]:
    """Probe local binary candidates, tracking transient OSError/PermissionError."""
    had_probe_error = False
    for name in candidate_names:
        candidate = bin_dir / name
        try:
            if candidate.is_file():
                return str(candidate), had_probe_error
        except OSError:
            had_probe_error = True
    return None, had_probe_error


class ToolLookupCache:
    """Bounded, thread-safe TTL/LRU cache for PATH and local node_modules/.bin lookups."""

    def __init__(
        self,
        *,
        max_entries: int = 128,
        ttl_seconds: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        wall_clock_ns: Callable[[], int] = time.time_ns,
        racy_mtime_window_ns: int = 200_000_000,
    ) -> None:
        if not isinstance(max_entries, int) or isinstance(max_entries, bool) or max_entries < 1:
            raise ValueError("max_entries must be an integer >= 1")
        if (
            not isinstance(racy_mtime_window_ns, int)
            or isinstance(racy_mtime_window_ns, bool)
            or racy_mtime_window_ns < 0
        ):
            raise ValueError("racy_mtime_window_ns must be an integer >= 0")
        if (
            not isinstance(ttl_seconds, (int, float))
            or isinstance(ttl_seconds, bool)
            or not math.isfinite(ttl_seconds)
            or ttl_seconds < 0
        ):
            raise ValueError("ttl_seconds must be a finite number >= 0")

        self._max_entries = max_entries
        self._ttl_seconds = float(ttl_seconds)
        self._clock = clock
        self._wall_clock_ns = wall_clock_ns
        self._racy_mtime_window_ns = racy_mtime_window_ns
        self._lock = threading.Lock()
        self._store: OrderedDict[Any, tuple[Optional[str], float]] = OrderedDict()
        self._generation: int = 0

    def _get_cached(self, key: Any, now: float) -> tuple[Any, int]:
        with self._lock:
            gen = self._generation
            entry = self._store.get(key)
            if entry is not None:
                value, expires_at = entry
                if now < expires_at:
                    self._store.move_to_end(key)
                    return value, gen
                del self._store[key]
            return _MISS, gen

    def _set_cached(self, key: Any, value: Optional[str], gen: int) -> None:
        expires_at = self._clock() + self._ttl_seconds
        with self._lock:
            if self._generation != gen:
                return
            self._store[key] = (value, expires_at)
            self._store.move_to_end(key)
            while len(self._store) > self._max_entries:
                self._store.popitem(last=False)

    def resolve_which(self, command_name: str, *, path: Optional[str] = None) -> Optional[str]:
        """Resolve an executable via shutil.which with bounded TTL/LRU caching."""
        which_fn = shutil.which
        try:
            hash(which_fn)
        except TypeError:
            return _call_which(which_fn, command_name, path)

        try:
            cwd_key: Optional[str] = os.path.normcase(os.getcwd())
        except OSError:
            cwd_key = None

        key = (
            "which",
            command_name,
            ("explicit", path) if path is not None else ("env", os.environ.get("PATH")),
            os.environ.get("PATHEXT", ""),
            sys.executable,
            sys.platform,
            cwd_key,
            which_fn,
        )
        cached, gen = self._get_cached(key, self._clock())
        if cached is not _MISS:
            return cached

        found = _call_which(which_fn, command_name, path)
        self._set_cached(key, found, gen)
        return found

    def resolve_local_bin(
        self,
        project_root: Path,
        candidate_names: tuple[str, ...],
    ) -> Optional[str]:
        """Resolve a local node_modules/.bin binary with stat-validated TTL/LRU caching."""
        try:
            resolved_root = project_root.resolve()
            bin_dir = resolved_root / "node_modules" / ".bin"
            st = os.stat(bin_dir)
        except (OSError, RuntimeError):
            return None

        if not stat.S_ISDIR(st.st_mode):
            return None

        if abs(self._wall_clock_ns() - st.st_mtime_ns) < self._racy_mtime_window_ns:
            found, _ = _probe_local_candidates(bin_dir, candidate_names)
            return found

        key = (
            "local_bin",
            os.path.normcase(str(resolved_root)),
            sys.platform,
            candidate_names,
            st.st_mtime_ns,
            st.st_ctime_ns,
            st.st_ino,
        )
        cached, gen = self._get_cached(key, self._clock())
        if cached is not _MISS:
            return cached

        found, had_probe_error = _probe_local_candidates(bin_dir, candidate_names)
        if not had_probe_error:
            self._set_cached(key, found, gen)
        return found

    def clear(self) -> None:
        """Clear all cached entries and bump generation to invalidate in-flight misses."""
        with self._lock:
            self._generation += 1
            self._store.clear()


_TOOL_LOOKUP_CACHE = ToolLookupCache()


def get_tool_lookup_cache() -> ToolLookupCache:
    """Return the process-wide shared ToolLookupCache instance."""
    return _TOOL_LOOKUP_CACHE


def clear_tool_lookup_cache() -> None:
    """Clear all cached executable lookup entries."""
    _TOOL_LOOKUP_CACHE.clear()
