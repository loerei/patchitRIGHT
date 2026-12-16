"""Unit tests for batch_runner outcome DTOs, ingress validation, and sequential parity."""

from __future__ import annotations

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

    def _worker(idx: int, item: str) -> BatchOutcome:
        seen.append((idx, item))
        if idx == 1:
            return BatchSkipped(file_index=idx, entry={"target_file": item, "reason": "unmatched"})
        if idx == 2:
            return BatchError(file_index=idx, error_response={"error": "bad", "file_index": idx})
        return BatchProcessed(file_index=idx, entry={"target_file": item})

    items = ["a.py", "b.py", "c.py", "d.py"]
    outcomes = run_batch_items(items, _worker, max_workers=4)

    assert seen == [(0, "a.py"), (1, "b.py"), (2, "c.py"), (3, "d.py")]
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
