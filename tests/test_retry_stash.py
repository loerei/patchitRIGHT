"""Unit and end-to-end tests for failed-call auto-stash and retry_run_id."""

from __future__ import annotations

import threading

import pytest

from patchitright_mcp.retry_stash import RetryStash, merge_retry_arguments


# ---------------------------------------------------------------------------
# Unit tests: RetryStash
# ---------------------------------------------------------------------------


def test_retry_stash_store_get_delete_and_non_destructive():
    stash = RetryStash()
    payload = {
        "target_file": "a.py",
        "search_content": "old",
        "replace_content": "new",
        "retry_run_id": "ignored",
        "set_timeout": 30,
    }
    run_id = stash.store("patch_file", payload)
    assert run_id is not None
    assert len(run_id) == 8
    int(run_id, 16)  # valid hex

    # Mutating original payload does not affect stashed copy
    payload["replace_content"] = "mutated"

    entry1 = stash.get(run_id)
    assert entry1 is not None
    assert entry1.tool_name == "patch_file"
    assert entry1.arguments == {
        "target_file": "a.py",
        "search_content": "old",
        "replace_content": "new",
    }
    assert "retry_run_id" not in entry1.arguments
    assert "set_timeout" not in entry1.arguments

    # Non-destructive get: mutating returned entry does not affect stash
    entry1.arguments["replace_content"] = "mutated_again"
    entry2 = stash.get(run_id)
    assert entry2 is not None
    assert entry2.arguments["replace_content"] == "new"

    stash.delete(run_id)
    assert stash.get(run_id) is None
    # Deleting non-existent key is a safe no-op
    stash.delete(run_id)


def test_retry_stash_lru_max_entries_eviction():
    stash = RetryStash(max_entries=2, max_total_bytes=1024 * 1024, ttl=300)
    id1 = stash.store("patch_file", {"target_file": "1.py"})
    id2 = stash.store("patch_file", {"target_file": "2.py"})
    assert id1 and id2

    # Access id1 so id2 becomes LRU
    assert stash.get(id1) is not None

    id3 = stash.store("patch_file", {"target_file": "3.py"})
    assert id3 is not None
    assert stash.get(id2) is None
    assert stash.get(id1) is not None
    assert stash.get(id3) is not None


def test_retry_stash_max_total_bytes_eviction_and_oversize_skip():
    stash = RetryStash(max_entries=10, max_total_bytes=120, ttl=300)

    # Single entry exceeding max_total_bytes is skipped
    oversize_id = stash.store("write_file", {"code_content": "x" * 200})
    assert oversize_id is None

    id1 = stash.store("write_file", {"code_content": "a" * 50})
    id2 = stash.store("write_file", {"code_content": "b" * 50})
    assert id1 is not None and id2 is not None
    # Both fit or oldest evicted; adding a third must evict oldest to stay <= 120 bytes
    id3 = stash.store("write_file", {"code_content": "c" * 50})
    assert id3 is not None
    assert stash.get(id1) is None
    assert stash.get(id3) is not None


def test_retry_stash_monotonic_ttl_expiry(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("patchitright_mcp.retry_stash.time.monotonic", lambda: clock[0])

    stash = RetryStash(ttl=10.0)
    run_id = stash.store("patch_file", {"target_file": "a.py"})
    assert run_id is not None

    clock[0] = 109.9
    assert stash.get(run_id) is not None

    clock[0] = 110.1
    assert stash.get(run_id) is None


def test_retry_stash_custom_run_id_reuse():
    stash = RetryStash()
    assigned = stash.store("patch_file", {"target_file": "a.py"}, run_id="legacy123456")
    assert assigned == "legacy123456"
    entry = stash.get("legacy123456")
    assert entry is not None
    assert entry.arguments["target_file"] == "a.py"

    # Re-storing with same run_id replaces cleanly
    assigned2 = stash.store("patch_file", {"target_file": "b.py"}, run_id="legacy123456")
    assert assigned2 == "legacy123456"
    entry2 = stash.get("legacy123456")
    assert entry2 is not None
    assert entry2.arguments["target_file"] == "b.py"


def test_retry_stash_thread_safety():
    stash = RetryStash(max_entries=100, max_total_bytes=1024 * 1024)
    errors: list[Exception] = []

    def worker(worker_idx: int) -> None:
        try:
            for i in range(25):
                rid = stash.store("patch_file", {"target_file": f"f_{worker_idx}_{i}.py"})
                if rid:
                    _ = stash.get(rid)
                    if i % 3 == 0:
                        stash.delete(rid)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors


# ---------------------------------------------------------------------------
# Unit tests: merge_retry_arguments
# ---------------------------------------------------------------------------


def test_merge_field_inheritance_and_null_deletion():
    stashed = {
        "target_file": "a.py",
        "search_content": "old",
        "replace_content": "huge_replacement_block",
        "start_line": 10,
        "end_line": 20,
    }
    merged = merge_retry_arguments(
        stashed,
        {
            "retry_run_id": "abc12345",
            "search_content": "exact_old",
            "start_line": None,
            "end_line": None,
        },
    )
    assert merged == {
        "target_file": "a.py",
        "search_content": "exact_old",
        "replace_content": "huge_replacement_block",
    }
    # Original stashed dict was not mutated
    assert stashed["start_line"] == 10
    assert stashed["search_content"] == "old"


def test_merge_alias_conflict_cleanup():
    # Overriding path with target_file removes stale path
    stashed = {"path": "old.py", "content": "hello", "overwrite": False}
    merged = merge_retry_arguments(
        stashed,
        {"target_file": "new.py", "code_content": "world", "allow_overwrite": True},
    )
    assert merged == {
        "target_file": "new.py",
        "code_content": "world",
        "allow_overwrite": True,
    }

    # Deleting via one alias removes competing alias too
    cleared = merge_retry_arguments(stashed, {"target_file": None, "code_content": None, "allow_overwrite": None})
    assert cleared == {}


def test_merge_indexed_replacements_and_nested_files():
    stashed = {
        "files": [
            {
                "target_file": "a.py",
                "replacements": [
                    {"search_content": "a1", "replace_content": "A1"},
                    {"search_content": "a2_wrong", "replace_content": "A2"},
                ],
            },
            {
                "target_file": "b_typo.py",
                "search_content": "b1",
                "replace_content": "B1",
            },
        ]
    }
    overrides = {
        "files": [
            {
                "index": 0,
                "replacements": [
                    {"index": 1, "search_content": "a2_exact"},
                ],
            },
            {
                "index": 1,
                "target_file": "b.py",
            },
        ]
    }
    merged = merge_retry_arguments(stashed, overrides)
    assert merged == {
        "files": [
            {
                "target_file": "a.py",
                "replacements": [
                    {"search_content": "a1", "replace_content": "A1"},
                    {"search_content": "a2_exact", "replace_content": "A2"},
                ],
            },
            {
                "target_file": "b.py",
                "search_content": "b1",
                "replace_content": "B1",
            },
        ]
    }


def test_merge_non_indexed_array_replaces_entire_array():
    stashed = {
        "replacements": [
            {"search_content": "a", "replace_content": "A"},
            {"search_content": "b", "replace_content": "B"},
        ]
    }
    merged = merge_retry_arguments(
        stashed,
        {"replacements": [{"search_content": "c", "replace_content": "C"}]},
    )
    assert merged == {"replacements": [{"search_content": "c", "replace_content": "C"}]}


def test_merge_replaces_non_dict_stashed_item_at_index():
    stashed = {"files": ["corrupted_entry", {"target_file": "ok.py"}]}
    merged = merge_retry_arguments(
        stashed,
        {"files": [{"index": 0, "target_file": "fixed.py", "search_content": "x", "replace_content": "y"}]},
    )
    assert merged["files"][0] == {"target_file": "fixed.py", "search_content": "x", "replace_content": "y"}
    assert merged["files"][1] == {"target_file": "ok.py"}


@pytest.mark.parametrize(
    "stashed,overrides,match_pattern",
    [
        (
            {"replacements": [{"search_content": "a", "replace_content": "b"}]},
            {"replacements": [{"index": 0, "search_content": "x"}, {"index": 0, "search_content": "y"}]},
            "Duplicate index",
        ),
        (
            {"replacements": [{"search_content": "a", "replace_content": "b"}]},
            {"replacements": [{"index": 0, "search_content": "x"}, {"search_content": "y"}]},
            "Cannot mix indexed and non-indexed",
        ),
        (
            {"replacements": [{"search_content": "a", "replace_content": "b"}]},
            {"replacements": [{"index": 1, "search_content": "x"}]},
            "out of range",
        ),
        (
            {"replacements": [{"search_content": "a", "replace_content": "b"}]},
            {"replacements": [{"index": -1, "search_content": "x"}]},
            "out of range",
        ),
        (
            {"replacements": [{"search_content": "a", "replace_content": "b"}]},
            {"replacements": [{"index": True, "search_content": "x"}]},
            "Invalid index",
        ),
        (
            {"replacements": [{"search_content": "a", "replace_content": "b"}]},
            {"replacements": [{"index": "0", "search_content": "x"}]},
            "Invalid index",
        ),
        (
            {"target_file": "a.py"},
            {"replacements": [{"index": 0, "search_content": "x"}]},
            "stashed value is not a list",
        ),
    ],
)
def test_merge_indexed_array_validation_errors(stashed, overrides, match_pattern):
    with pytest.raises(ValueError, match=match_pattern):
        merge_retry_arguments(stashed, overrides)
