"""Typed Phase 2 batch outcome DTOs and bounded batch runner contract."""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Optional, TypeVar, Union

MAX_BATCH_WORKERS = 8

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class BatchProcessed:
    """Successful in-memory processing outcome for a single batch item."""

    file_index: int
    entry: dict[str, Any]


@dataclass(frozen=True, slots=True)
class BatchSkipped:
    """Unmatched-skip outcome for a single batch item."""

    file_index: int
    entry: dict[str, str]


@dataclass(frozen=True, slots=True)
class BatchError:
    """Failure outcome carrying the structured error response for a single batch item."""

    file_index: int
    error_response: dict[str, Any]


BatchOutcome = Union[BatchProcessed, BatchSkipped, BatchError]


def run_batch_items(
    items: Sequence[T],
    worker_fn: Callable[[int, T], BatchOutcome],
    *,
    cancel_event: Optional[threading.Event] = None,
    max_workers: Optional[int] = None,
) -> list[BatchOutcome]:
    """Execute worker_fn over items in deterministic 0..N-1 order."""
    if max_workers is not None and (
        isinstance(max_workers, bool) or not isinstance(max_workers, int) or max_workers < 1
    ):
        raise ValueError(f"max_workers must be a positive integer, got {max_workers!r}")
    if not items:
        return []
    _ = cancel_event
    return [worker_fn(idx, item) for idx, item in enumerate(items)]
