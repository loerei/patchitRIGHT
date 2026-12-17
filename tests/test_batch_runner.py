"""Unit tests for batch_runner outcome DTOs, ingress validation, and sequential parity."""

from __future__ import annotations

import threading
from dataclasses import FrozenInstanceError

import pytest

from patchitright_mcp.batch_runner import (
    MAX_BATCH_WORKERS,
    BatchError,
    BatchOutcome,
    BatchProcessed,
    BatchSkipped,
    run_batch_items,
)
from patchitright_mcp.patch_file import patch_file


def test_batch_outcome_dtos_are_frozen_and_slotted():
    assert MAX_BATCH_WORKERS == 8

    processed = BatchProcessed(file_index=0, entry={"target_file": "a.py"})
    skipped = BatchSkipped(file_index=1, entry={"target_file": "b.py", "reason": "no match"})
    error = BatchError(file_index=2, error_response={"error": "boom", "file_index": 2})

    for dto in (processed, skipped, error):
        with pytest.raises(FrozenInstanceError):
            dto.file_index = 99  # type: ignore[misc]
        with pytest.raises((AttributeError, TypeError)):
            dto.extra_attr = "nope"  # type: ignore[attr-defined]


@pytest.mark.parametrize("bad_workers", [0, -1, True, False, 1.5, "2"])
def test_run_batch_items_rejects_invalid_max_workers_even_when_empty(bad_workers):
    called = False

    def _worker(idx: int, item: str) -> BatchOutcome:
        nonlocal called
        called = True
        return BatchProcessed(file_index=idx, entry={"item": item})

    with pytest.raises(ValueError, match="max_workers"):
        run_batch_items([], _worker, max_workers=bad_workers)
    assert called is False

    with pytest.raises(ValueError, match="max_workers"):
        run_batch_items(["a"], _worker, max_workers=bad_workers)
    assert called is False


def test_run_batch_items_empty_returns_empty_list():
    called = False

    def _worker(idx: int, item: str) -> BatchOutcome:
        nonlocal called
        called = True
        return BatchProcessed(file_index=idx, entry={"item": item})

    assert run_batch_items([], _worker) == []
    assert run_batch_items([], _worker, max_workers=1) == []
    assert called is False


def test_run_batch_items_sequential_order_parity():
    seen: list[tuple[int, str]] = []
    seen_lock = threading.Lock()

    def _worker(idx: int, item: str) -> BatchOutcome:
        with seen_lock:
            seen.append((idx, item))
        if idx == 1:
            return BatchSkipped(file_index=idx, entry={"target_file": item, "reason": "unmatched"})
        if idx == 2:
            return BatchError(file_index=idx, error_response={"error": "bad", "file_index": idx})
        return BatchProcessed(file_index=idx, entry={"target_file": item})

    items = ["a.py", "b.py", "c.py", "d.py"]
    outcomes = run_batch_items(items, _worker, max_workers=4)

    assert sorted(seen) == [(0, "a.py"), (1, "b.py"), (2, "c.py"), (3, "d.py")]
    assert [o.file_index for o in outcomes] == [0, 1, 2, 3]
    assert isinstance(outcomes[0], BatchProcessed)
    assert isinstance(outcomes[1], BatchSkipped)
    assert isinstance(outcomes[2], BatchError)
    assert isinstance(outcomes[3], BatchProcessed)


def test_patch_file_returns_lowest_file_index_error_when_multiple_items_fail(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    f0 = tmp_path / "ok.py"
    f1 = tmp_path / "fail_first.py"
    f2 = tmp_path / "fail_second.py"
    f0.write_text("x = 1\n", encoding="utf-8")
    f1.write_text("y = 2\n", encoding="utf-8")
    f2.write_text("z = 3\n", encoding="utf-8")

    res = patch_file(
        files=[
            {"target_file": str(f0), "search_content": "x = 1", "replace_content": "x = 10"},
            {"target_file": str(f1), "search_content": "missing_1", "replace_content": "y = 20"},
            {"target_file": str(f2), "search_content": "missing_2", "replace_content": "z = 30"},
        ]
    )

    assert "error" in res
    assert res["file_index"] == 1
    assert res["target_file"] == str(f1)
    # Atomic failure: first file remains untouched on disk
    assert f0.read_text(encoding="utf-8") == "x = 1\n"


def test_run_batch_items_cancellation_state_machine_and_worker_cleanup(monkeypatch):
    from concurrent.futures import Future

    import patchitright_mcp.batch_runner as br
    from patchitright_mcp.retry_stash import set_current_cancel_event as real_set_cancel

    cancel_event = threading.Event()
    item0_started = threading.Event()
    item0_release = threading.Event()
    cancelled_seen = threading.Event()
    count_lock = threading.Lock()
    cancelled_futures: set[Future] = set()
    executed_indices: list[int] = []
    recorded_bindings: list[tuple[int, object]] = []
    caller_tid = threading.get_ident()

    orig_cancel = Future.cancel

    def _spy_cancel(self: Future) -> bool:
        res = orig_cancel(self)
        if res:
            with count_lock:
                cancelled_futures.add(self)
                if len(cancelled_futures) == 3:
                    cancelled_seen.set()
        return res

    def _spy_set_cancel(ev: threading.Event | None) -> None:
        with count_lock:
            recorded_bindings.append((threading.get_ident(), ev))
        real_set_cancel(ev)

    monkeypatch.setattr(Future, "cancel", _spy_cancel)
    monkeypatch.setattr(br, "set_current_cancel_event", _spy_set_cancel)

    def _worker(idx: int, item: str) -> BatchOutcome:
        executed_indices.append(idx)
        if idx == 0:
            item0_started.set()
            assert item0_release.wait(timeout=5.0)
        return BatchProcessed(file_index=idx, entry={"target_file": item})

    result_box: dict[str, object] = {}

    def _runner() -> None:
        try:
            result_box["outcomes"] = br.run_batch_items(
                ["f0", "f1", "f2", "f3"],
                _worker,
                cancel_event=cancel_event,
                max_workers=1,
            )
        except BaseException as exc:  # noqa: BLE001
            result_box["exc"] = exc

    runner_thread = threading.Thread(target=_runner)
    runner_thread.start()
    try:
        assert item0_started.wait(timeout=5.0) is True
        cancel_event.set()
        assert cancelled_seen.wait(timeout=5.0) is True
    finally:
        item0_release.set()
        runner_thread.join(timeout=5.0)

    assert not runner_thread.is_alive()
    assert "exc" not in result_box
    outcomes = result_box["outcomes"]
    assert isinstance(outcomes, list) and len(outcomes) == 4
    assert executed_indices == [0]
    assert len(cancelled_futures) == 3
    assert isinstance(outcomes[0], BatchProcessed)
    for idx in (1, 2, 3):
        out = outcomes[idx]
        assert isinstance(out, BatchError)
        assert out.file_index == idx
        assert "Operation cancelled after timeout." in out.error_response["error"]

    # Every worker thread that received cancel_event ended with (tid, None)
    worker_tids = {tid for tid, ev in recorded_bindings if tid != caller_tid and ev is cancel_event}
    assert worker_tids
    for tid in worker_tids:
        tid_events = [ev for rec_tid, ev in recorded_bindings if rec_tid == tid]
        assert tid_events[-1] is None

    # Worker cleanup also runs when a worker raises an unexpected exception
    recorded_bindings.clear()
    err_cancel = threading.Event()

    def _raising_worker(idx: int, item: str) -> BatchOutcome:
        if idx == 0:
            raise RuntimeError("worker-boom")
        return BatchProcessed(file_index=idx, entry={"target_file": item})

    with pytest.raises(RuntimeError, match="worker-boom"):
        br.run_batch_items(["a", "b"], _raising_worker, cancel_event=err_cancel, max_workers=2)

    err_worker_tids = {tid for tid, ev in recorded_bindings if tid != caller_tid and ev is err_cancel}
    assert err_worker_tids
    for tid in err_worker_tids:
        tid_events = [ev for rec_tid, ev in recorded_bindings if rec_tid == tid]
        assert tid_events[-1] is None


@pytest.mark.parametrize("items", [["only"], ["a", "b", "c"]])
@pytest.mark.parametrize("use_inherited", [False, True])
def test_run_batch_items_pre_cancelled_short_circuit_parity(monkeypatch, items, use_inherited):
    from unittest.mock import patch

    from patchitright_mcp.retry_stash import get_current_cancel_event, set_current_cancel_event

    pre_set = threading.Event()
    pre_set.set()
    caller_sentinel = threading.Event()
    calls = 0

    def _worker(idx: int, item: str) -> BatchOutcome:
        nonlocal calls
        calls += 1
        return BatchProcessed(file_index=idx, entry={"target_file": item})

    try:
        if use_inherited:
            set_current_cancel_event(pre_set)
            passed_event = None
            expected_after = pre_set
        else:
            set_current_cancel_event(caller_sentinel)
            passed_event = pre_set
            expected_after = caller_sentinel

        with patch(
            "patchitright_mcp.batch_runner.ThreadPoolExecutor",
            side_effect=AssertionError("pool must not be created"),
        ):
            outcomes = run_batch_items(items, _worker, cancel_event=passed_event)

        assert calls == 0
        assert len(outcomes) == len(items)
        for idx, outcome in enumerate(outcomes):
            assert isinstance(outcome, BatchError)
            assert outcome.file_index == idx
            assert "Operation cancelled after timeout." in outcome.error_response["error"]
        assert get_current_cancel_event() is expected_after
    finally:
        set_current_cancel_event(None)


def test_run_batch_items_inline_single_item_pool_bypass_and_cancel_preservation():
    from unittest.mock import patch

    from patchitright_mcp.retry_stash import get_current_cancel_event, set_current_cancel_event

    active_event = threading.Event()
    override_event = threading.Event()
    observed: list[object] = []

    def _recording_worker(idx: int, item: str) -> BatchOutcome:
        observed.append(get_current_cancel_event())
        return BatchProcessed(file_index=idx, entry={"target_file": item})

    def _raising_worker(idx: int, item: str) -> BatchOutcome:
        observed.append(get_current_cancel_event())
        raise ValueError("inline-boom")

    try:
        set_current_cancel_event(active_event)
        with patch(
            "patchitright_mcp.batch_runner.ThreadPoolExecutor",
            side_effect=AssertionError("pool must not be created"),
        ):
            # (a) Inheriting active_event
            out1 = run_batch_items(["one"], _recording_worker)
            assert len(out1) == 1 and isinstance(out1[0], BatchProcessed)
            assert observed == [active_event]
            assert get_current_cancel_event() is active_event

            # (b1) Explicit override_event restored on normal return
            observed.clear()
            out2 = run_batch_items(["one"], _recording_worker, cancel_event=override_event)
            assert len(out2) == 1 and isinstance(out2[0], BatchProcessed)
            assert observed == [override_event]
            assert get_current_cancel_event() is active_event

            # (b2) Explicit override_event restored when worker raises
            observed.clear()
            with pytest.raises(ValueError, match="inline-boom"):
                run_batch_items(["one"], _raising_worker, cancel_event=override_event)
            assert observed == [override_event]
            assert get_current_cancel_event() is active_event
    finally:
        set_current_cancel_event(None)


def test_run_batch_items_hard_concurrency_cap_at_max_batch_workers():
    barrier = threading.Barrier(MAX_BATCH_WORKERS, timeout=5.0)
    state_lock = threading.Lock()
    active = 0
    peak_active = 0
    distinct_tids: set[int] = set()

    def _worker(idx: int, item: int) -> BatchOutcome:
        nonlocal active, peak_active
        tid = threading.get_ident()
        with state_lock:
            distinct_tids.add(tid)
            active += 1
            if active > peak_active:
                peak_active = active
        try:
            barrier.wait()
        finally:
            with state_lock:
                active -= 1
        return BatchProcessed(file_index=idx, entry={"item": item})

    outcomes = run_batch_items(list(range(16)), _worker, max_workers=16)

    assert len(outcomes) == 16
    assert [o.file_index for o in outcomes] == list(range(16))
    assert peak_active == MAX_BATCH_WORKERS
    assert len(distinct_tids) == MAX_BATCH_WORKERS


def test_run_batch_items_deterministic_lowest_index_ordering_and_non_preemption():
    # 1. Unexpected exception ordering: item 4 raises before item 1 -> ValueError("boom-1") wins
    idx4_raised = threading.Event()

    def _exc_worker(idx: int, item: int) -> BatchOutcome:
        if idx == 4:
            idx4_raised.set()
            raise RuntimeError("boom-4")
        if idx == 1:
            assert idx4_raised.wait(timeout=5.0) is True
            raise ValueError("boom-1")
        return BatchProcessed(file_index=idx, entry={"item": item})

    with pytest.raises(ValueError, match="boom-1"):
        run_batch_items(list(range(5)), _exc_worker, max_workers=4)

    # 2. Non-cancellation BatchError non-preemption & 0..4 ordering
    idx4_errored = threading.Event()
    executed: list[int] = []
    exec_lock = threading.Lock()

    def _err_worker(idx: int, item: int) -> BatchOutcome:
        with exec_lock:
            executed.append(idx)
        if idx == 4:
            idx4_errored.set()
            return BatchError(file_index=4, error_response={"error": "err-4", "file_index": 4})
        if idx == 1:
            assert idx4_errored.wait(timeout=5.0) is True
            return BatchError(file_index=1, error_response={"error": "err-1", "file_index": 1})
        return BatchProcessed(file_index=idx, entry={"item": item})

    outcomes = run_batch_items(list(range(5)), _err_worker, max_workers=4)
    assert sorted(executed) == [0, 1, 2, 3, 4]
    assert [o.file_index for o in outcomes] == [0, 1, 2, 3, 4]
    assert isinstance(outcomes[1], BatchError)
    assert outcomes[1].error_response["error"] == "err-1"
    assert isinstance(outcomes[4], BatchError)
    assert outcomes[4].error_response["error"] == "err-4"
