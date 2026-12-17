"""Typed Phase 2 batch outcome DTOs and bounded batch runner contract."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from typing import Any, Optional, TypeVar, Union

from .diagnostics import _create_error_response
from .retry_stash import (
    get_current_cancel_event,
    is_current_op_cancelled,
    set_current_cancel_event,
)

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
    """Execute worker_fn over items in deterministic 0..N-1 order with bounded concurrency."""
    if max_workers is not None and (
        isinstance(max_workers, bool) or not isinstance(max_workers, int) or max_workers < 1
    ):
        raise ValueError("max_workers must be an integer >= 1.")
    if not items:
        return []

    effective_cancel = cancel_event if cancel_event is not None else get_current_cancel_event()
    if effective_cancel is not None and effective_cancel.is_set():
        return [
            BatchError(
                file_index=idx,
                error_response=_create_error_response("Operation cancelled after timeout."),
            )
            for idx in range(len(items))
        ]

    if len(items) == 1:
        prev_event = get_current_cancel_event()
        rebound = cancel_event is not None and cancel_event is not prev_event
        if rebound:
            set_current_cancel_event(cancel_event)
        try:
            return [worker_fn(0, items[0])]
        finally:
            if rebound:
                set_current_cancel_event(prev_event)

    raw_workers = (os.cpu_count() or 1) if max_workers is None else max_workers
    resolved_workers = min(len(items), max(1, min(raw_workers, MAX_BATCH_WORKERS)))

    def _run_in_worker(idx: int, item: T) -> BatchOutcome:
        set_current_cancel_event(effective_cancel)
        try:
            if is_current_op_cancelled():
                return BatchError(
                    file_index=idx,
                    error_response=_create_error_response("Operation cancelled after timeout."),
                )
            return worker_fn(idx, item)
        finally:
            set_current_cancel_event(None)

    pool = ThreadPoolExecutor(max_workers=resolved_workers)
    futures: list[Future[BatchOutcome]] = []
    was_cancelled = False
    completed_normally = False
    try:
        futures = [pool.submit(_run_in_worker, idx, item) for idx, item in enumerate(items)]
        pending: set[Future[BatchOutcome]] = set(futures)
        poll_timeout = 0.02 if effective_cancel is not None else None
        while pending:
            if effective_cancel is not None and effective_cancel.is_set():
                was_cancelled = True
                for fut in pending:
                    fut.cancel()
                break
            _done, pending = wait(pending, timeout=poll_timeout, return_when=FIRST_COMPLETED)
            if effective_cancel is not None and effective_cancel.is_set():
                was_cancelled = True
                for fut in pending:
                    fut.cancel()
                break
        completed_normally = True
    finally:
        pool.shutdown(wait=True, cancel_futures=(was_cancelled or not completed_normally))

    outcomes: list[BatchOutcome] = []
    first_exc: Optional[BaseException] = None
    for idx, fut in enumerate(futures):
        if fut.cancelled():
            outcomes.append(
                BatchError(
                    file_index=idx,
                    error_response=_create_error_response("Operation cancelled after timeout."),
                )
            )
            continue
        exc = fut.exception()
        if exc is not None:
            if first_exc is None:
                first_exc = exc
            continue
        outcomes.append(fut.result())

    if first_exc is not None:
        raise first_exc
    return outcomes
