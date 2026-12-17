"""Bounded in-memory LRU stash for failed MCP tool calls and field-inheriting retry merge."""

from __future__ import annotations

import copy
import json
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Optional

_ALIAS_GROUPS: tuple[tuple[str, ...], ...] = (
    ("target_file", "path", "file_path"),
    ("code_content", "content"),
    ("allow_overwrite", "overwrite"),
)

_ALIAS_LOOKUP: dict[str, tuple[str, ...]] = {
    alias: group for group in _ALIAS_GROUPS for alias in group
}

_INDEXED_ARRAY_KEYS = frozenset({"files", "replacements"})
_STRIPPED_STASH_KEYS = frozenset({"retry_run_id", "set_timeout"})


@dataclass
class RetryStashEntry:
    """Single stashed failed-call payload."""

    tool_name: str
    arguments: dict[str, Any]
    size_bytes: int
    created_at: float = field(default_factory=time.monotonic)
    in_use: bool = False
    pending_done: Optional[threading.Event] = None


_cancel_local = threading.local()


def set_current_cancel_event(event: Optional[threading.Event]) -> None:
    """Bind or clear the timeout cancellation event for the current worker thread."""
    _cancel_local.cancel_event = event


def get_current_cancel_event() -> Optional[threading.Event]:
    """Return the timeout cancellation event bound to the current thread, or None."""
    return getattr(_cancel_local, "cancel_event", None)


def is_current_op_cancelled() -> bool:
    """Return True if the current worker thread's operation has timed out."""
    event: Optional[threading.Event] = getattr(_cancel_local, "cancel_event", None)
    return bool(event is not None and event.is_set())


class RetryStash:
    """Thread-safe bounded LRU stash for failed patch_file/write_file calls."""

    MAX_ENTRIES_DEFAULT = 50
    MAX_TOTAL_BYTES_DEFAULT = 10 * 1024 * 1024  # 10 MB
    TTL_DEFAULT = 300

    def __init__(
        self,
        max_entries: int = MAX_ENTRIES_DEFAULT,
        max_total_bytes: int = MAX_TOTAL_BYTES_DEFAULT,
        ttl: float = TTL_DEFAULT,
    ) -> None:
        self._max_entries = max_entries
        self._max_total_bytes = max_total_bytes
        self._ttl = ttl
        self._lock = threading.Lock()
        self._store: OrderedDict[str, RetryStashEntry] = OrderedDict()
        self._total_bytes = 0

    def _evict_expired_locked(self, now: float) -> None:
        expired_keys = [
            key
            for key, entry in self._store.items()
            if now - entry.created_at > self._ttl
        ]
        for key in expired_keys:
            removed = self._store.pop(key)
            self._total_bytes -= removed.size_bytes

    def store(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        run_id: Optional[str] = None,
        pending_done: Optional[threading.Event] = None,
    ) -> Optional[str]:
        """Stash cleaned deep-copied arguments and return a run_id, or None if oversize."""
        cleaned = {
            k: copy.deepcopy(v)
            for k, v in arguments.items()
            if k not in _STRIPPED_STASH_KEYS
        }
        size_bytes = len(
            json.dumps(cleaned, separators=(",", ":"), default=str).encode("utf-8")
        )
        if size_bytes > self._max_total_bytes:
            return None

        now = time.monotonic()
        with self._lock:
            self._evict_expired_locked(now)

            if run_id is not None and isinstance(run_id, str) and run_id:
                assigned_id = run_id
                existing = self._store.pop(assigned_id, None)
                if existing is not None:
                    self._total_bytes -= existing.size_bytes
            else:
                assigned_id = secrets.token_hex(4)
                while assigned_id in self._store:
                    assigned_id = secrets.token_hex(4)

            while self._store and (
                len(self._store) >= self._max_entries
                or self._total_bytes + size_bytes > self._max_total_bytes
            ):
                _, oldest = self._store.popitem(last=False)
                self._total_bytes -= oldest.size_bytes

            self._store[assigned_id] = RetryStashEntry(
                tool_name=tool_name,
                arguments=cleaned,
                size_bytes=size_bytes,
                created_at=now,
                in_use=False,
                pending_done=pending_done,
            )
            self._total_bytes += size_bytes

        return assigned_id

    def get(self, run_id: str) -> Optional[RetryStashEntry]:
        """Non-destructive lookup with monotonic TTL expiry check."""
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(run_id)
            if entry is None:
                return None
            if now - entry.created_at > self._ttl:
                self._store.pop(run_id, None)
                self._total_bytes -= entry.size_bytes
                return None
            self._store.move_to_end(run_id)
            return RetryStashEntry(
                tool_name=entry.tool_name,
                arguments=copy.deepcopy(entry.arguments),
                size_bytes=entry.size_bytes,
                created_at=entry.created_at,
                in_use=entry.in_use,
                pending_done=entry.pending_done,
            )

    def claim(self, run_id: str, tool_name: str) -> tuple[Optional[RetryStashEntry], Optional[str]]:
        """Atomically claim a stashed entry for exclusive retry execution."""
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(run_id)
            if entry is None:
                return None, f"Error: retry_run_id '{run_id}' not found or expired."
            if now - entry.created_at > self._ttl:
                self._store.pop(run_id, None)
                self._total_bytes -= entry.size_bytes
                return None, f"Error: retry_run_id '{run_id}' not found or expired."
            if entry.tool_name != tool_name:
                return (
                    None,
                    f"Error: retry_run_id '{run_id}' belongs to '{entry.tool_name}', not '{tool_name}'.",
                )
            if entry.in_use:
                return (
                    None,
                    f"Error: retry_run_id '{run_id}' is already in use by another active request.",
                )
            entry.in_use = True
            self._store.move_to_end(run_id)
            return (
                RetryStashEntry(
                    tool_name=entry.tool_name,
                    arguments=copy.deepcopy(entry.arguments),
                    size_bytes=entry.size_bytes,
                    created_at=entry.created_at,
                    in_use=True,
                    pending_done=entry.pending_done,
                ),
                None,
            )

    def release(
        self,
        run_id: str,
        updated_arguments: Optional[dict[str, Any]] = None,
    ) -> None:
        """Release an active claim, optionally updating the stashed arguments in place."""
        cleaned: Optional[dict[str, Any]] = None
        new_size: Optional[int] = None
        if updated_arguments is not None:
            cleaned = {
                k: copy.deepcopy(v)
                for k, v in updated_arguments.items()
                if k not in _STRIPPED_STASH_KEYS
            }
            new_size = len(
                json.dumps(cleaned, separators=(",", ":"), default=str).encode("utf-8")
            )

        with self._lock:
            entry = self._store.get(run_id)
            if entry is None:
                return
            entry.in_use = False
            entry.pending_done = None
            if cleaned is not None and new_size is not None and new_size <= self._max_total_bytes:
                self._total_bytes -= entry.size_bytes
                entry.arguments = cleaned
                entry.size_bytes = new_size
                self._total_bytes += new_size
                while self._store and self._total_bytes > self._max_total_bytes:
                    oldest_key, oldest = next(iter(self._store.items()))
                    if oldest_key == run_id:
                        break
                    self._store.pop(oldest_key)
                    self._total_bytes -= oldest.size_bytes

    def delete(self, run_id: str) -> None:
        """Delete a stashed entry if present."""
        with self._lock:
            removed = self._store.pop(run_id, None)
            if removed is not None:
                self._total_bytes -= removed.size_bytes

    def clear(self) -> None:
        """Remove all stashed entries."""
        with self._lock:
            self._store.clear()
            self._total_bytes = 0


def _merge_indexed_array(
    key: str,
    stashed_list: Any,
    override_list: list[Any],
) -> list[Any]:
    """Merge sparse indexed overrides into a stashed list or replace it wholesale."""
    has_indexed = any(isinstance(item, dict) and "index" in item for item in override_list)
    if not has_indexed:
        return copy.deepcopy(override_list)

    all_indexed = all(isinstance(item, dict) and "index" in item for item in override_list)
    if not all_indexed:
        raise ValueError(
            f"Cannot mix indexed and non-indexed items in '{key}' override array."
        )

    if not isinstance(stashed_list, list):
        raise ValueError(
            f"Cannot apply indexed overrides to '{key}': stashed value is not a list."
        )

    result = copy.deepcopy(stashed_list)
    seen_indices: set[int] = set()

    for item in override_list:
        idx = item["index"]
        if not isinstance(idx, int) or isinstance(idx, bool):
            raise ValueError(
                f"Invalid index {idx!r} in '{key}' override array: expected non-negative integer."
            )
        if idx < 0 or idx >= len(result):
            raise ValueError(
                f"Index {idx} out of range for '{key}' (length {len(result)})."
            )
        if idx in seen_indices:
            raise ValueError(
                f"Duplicate index {idx} in '{key}' override array."
            )
        seen_indices.add(idx)

        item_overrides = {k: v for k, v in item.items() if k != "index"}
        if isinstance(result[idx], dict):
            result[idx] = merge_retry_arguments(result[idx], item_overrides)
        else:
            result[idx] = merge_retry_arguments({}, item_overrides)

    return result


def merge_retry_arguments(
    stashed: dict[str, Any],
    overrides: dict[str, Any],
) -> dict[str, Any]:
    """Merge caller retry overrides onto a deep copy of stashed arguments."""
    merged = copy.deepcopy(stashed)

    for key, value in overrides.items():
        if key == "retry_run_id":
            continue

        alias_group = _ALIAS_LOOKUP.get(key)

        if value is None:
            merged.pop(key, None)
            if alias_group is not None:
                for alias in alias_group:
                    merged.pop(alias, None)
            continue

        if alias_group is not None:
            for alias in alias_group:
                if alias != key:
                    merged.pop(alias, None)

        if key in _INDEXED_ARRAY_KEYS and isinstance(value, list):
            merged[key] = _merge_indexed_array(key, merged.get(key), value)
        else:
            merged[key] = copy.deepcopy(value)

    return merged


_global_retry_stash = RetryStash()


def get_retry_stash() -> RetryStash:
    """Return the process-global RetryStash instance."""
    return _global_retry_stash
