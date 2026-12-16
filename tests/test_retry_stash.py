"""Unit and end-to-end tests for failed-call auto-stash and retry_run_id."""

from __future__ import annotations

import threading

import pytest

from patchitright_mcp.retry_stash import RetryStash, merge_retry_arguments


@pytest.fixture(autouse=True)
def _isolate_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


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
    assert id1 is not None
    id2 = stash.store("write_file", {"code_content": "b" * 50})
    assert id2 is not None
    # Each entry is ~71 bytes so id2 evicts id1 to stay <= 120 bytes
    assert stash.get(id1) is None
    assert stash.get(id2) is not None
    assert stash._total_bytes <= 120

    # Adding a third entry must evict id2 to stay <= 120 bytes
    id3 = stash.store("write_file", {"code_content": "c" * 50})
    assert id3 is not None
    assert stash.get(id1) is None
    assert stash.get(id2) is None
    assert stash.get(id3) is not None
    assert stash._total_bytes <= 120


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

# ---------------------------------------------------------------------------
# End-to-end MCP call_tool tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_e2e_patch_file_no_match_retry_and_cleanup(tmp_path):
    from patchitright_mcp.retry_stash import get_retry_stash
    from patchitright_mcp.server import call_tool
    import json

    target = tmp_path / "app.py"
    target.write_text("def greet():\n    return 'hello'\n", encoding="utf-8")

    res_fail = await call_tool(
        "patch_file",
        {
            "target_file": str(target),
            "search_content": "return 'wrong'",
            "replace_content": "return 'updated_payload_text'",
        },
    )
    assert res_fail.isError is True
    err_data = json.loads(res_fail.content[0].text)
    run_id = err_data["run_id"]
    assert isinstance(run_id, str) and len(run_id) == 8

    # Retry sending only retry_run_id + corrected search_content
    res_ok = await call_tool(
        "patch_file",
        {
            "retry_run_id": run_id,
            "search_content": "return 'hello'",
        },
    )
    assert res_ok.isError is False
    assert json.loads(res_ok.content[0].text)["success"] is True
    assert "return 'updated_payload_text'" in target.read_text(encoding="utf-8")
    # Succeeded retry cleans up the stashed entry
    assert get_retry_stash().get(run_id) is None


@pytest.mark.asyncio
async def test_e2e_patch_file_clear_line_bounds_with_null(tmp_path):
    from patchitright_mcp.server import call_tool
    import json

    target = tmp_path / "bounds.py"
    target.write_text("a = 1\nb = 2\nval = 1\nval = 1\n", encoding="utf-8")

    # Mistaken start_line/end_line excludes lines 3-4 where 'val = 1' appears twice (no auto-relocation)
    res_fail = await call_tool(
        "patch_file",
        {
            "target_file": str(target),
            "search_content": "val = 1",
            "replace_content": "val = 2",
            "allow_multiple": True,
            "start_line": 1,
            "end_line": 2,
        },
    )
    assert res_fail.isError is True
    run_id = json.loads(res_fail.content[0].text)["run_id"]

    res_ok = await call_tool(
        "patch_file",
        {
            "retry_run_id": run_id,
            "start_line": None,
            "end_line": None,
        },
    )
    assert res_ok.isError is False
    assert target.read_text(encoding="utf-8") == "a = 1\nb = 2\nval = 2\nval = 2\n"


@pytest.mark.asyncio
async def test_e2e_patch_file_multi_hunk_replacement_index_retry(tmp_path):
    from patchitright_mcp.server import call_tool
    import json

    target = tmp_path / "multi_hunk.py"
    target.write_text("x = 1\ny = 2\nz = 3\n", encoding="utf-8")

    res_fail = await call_tool(
        "patch_file",
        {
            "target_file": str(target),
            "replacements": [
                {"search_content": "x = 1", "replace_content": "x = 10"},
                {"search_content": "y = 999", "replace_content": "y = 20"},
                {"search_content": "z = 3", "replace_content": "z = 30"},
            ],
        },
    )
    assert res_fail.isError is True
    err_data = json.loads(res_fail.content[0].text)
    assert err_data["replacement_index"] == 1
    run_id = err_data["run_id"]

    res_ok = await call_tool(
        "patch_file",
        {
            "retry_run_id": run_id,
            "replacements": [{"index": 1, "search_content": "y = 2"}],
        },
    )
    assert res_ok.isError is False
    assert target.read_text(encoding="utf-8") == "x = 10\ny = 20\nz = 30\n"


@pytest.mark.asyncio
async def test_e2e_patch_file_multi_file_nested_index_and_path_typo_retry(tmp_path):
    from patchitright_mcp.server import call_tool
    import json

    file_a = tmp_path / "a.py"
    file_b = tmp_path / "b.py"
    file_a.write_text("a1 = 1\na2 = 2\n", encoding="utf-8")
    file_b.write_text("b1 = 1\n", encoding="utf-8")

    # 1. Nested replacement failure inside files[0].replacements[1]
    res_fail1 = await call_tool(
        "patch_file",
        {
            "files": [
                {
                    "target_file": str(file_a),
                    "replacements": [
                        {"search_content": "a1 = 1", "replace_content": "a1 = 10"},
                        {"search_content": "a2 = WRONG", "replace_content": "a2 = 20"},
                    ],
                },
                {
                    "target_file": str(tmp_path / "b_typo.py"),
                    "search_content": "b1 = 1",
                    "replace_content": "b1 = 10",
                },
            ]
        },
    )
    assert res_fail1.isError is True
    err1 = json.loads(res_fail1.content[0].text)
    assert err1["file_index"] == 0
    assert err1["replacement_index"] == 1

    # Fix files[0].replacements[1]; now files[1] fails due to target_file typo (chained retry)
    res_fail2 = await call_tool(
        "patch_file",
        {
            "retry_run_id": err1["run_id"],
            "files": [
                {
                    "index": 0,
                    "replacements": [{"index": 1, "search_content": "a2 = 2"}],
                }
            ],
        },
    )
    assert res_fail2.isError is True
    err2 = json.loads(res_fail2.content[0].text)
    assert err2["file_index"] == 1
    assert err2["run_id"] != err1["run_id"]

    # Fix files[1].target_file
    res_ok = await call_tool(
        "patch_file",
        {
            "retry_run_id": err2["run_id"],
            "files": [{"index": 1, "target_file": str(file_b)}],
        },
    )
    assert res_ok.isError is False
    assert file_a.read_text(encoding="utf-8") == "a1 = 10\na2 = 20\n"
    assert file_b.read_text(encoding="utf-8") == "b1 = 10\n"


@pytest.mark.asyncio
async def test_e2e_write_file_missing_target_and_allow_overwrite_retry(tmp_path):
    from patchitright_mcp.server import call_tool
    import json

    # 1. Missing target_file on large write_file -> retry supplying only target_file
    res_missing = await call_tool(
        "write_file",
        {"code_content": "x = 42\n"},
    )
    assert res_missing.isError is True
    err_missing = json.loads(res_missing.content[0].text)
    assert "target_file" in err_missing["error"]
    target = tmp_path / "created.py"

    res_created = await call_tool(
        "write_file",
        {"retry_run_id": err_missing["run_id"], "target_file": str(target)},
    )
    assert res_created.isError is False
    assert target.read_text(encoding="utf-8") == "x = 42\n"

    # 2. Existing file with allow_overwrite=False -> retry with allow_overwrite=True
    res_exists = await call_tool(
        "write_file",
        {"target_file": str(target), "code_content": "x = 99\n"},
    )
    assert res_exists.isError is True
    err_exists = json.loads(res_exists.content[0].text)

    res_overwritten = await call_tool(
        "write_file",
        {"retry_run_id": err_exists["run_id"], "allow_overwrite": True},
    )
    assert res_overwritten.isError is False
    assert target.read_text(encoding="utf-8") == "x = 99\n"


@pytest.mark.asyncio
async def test_e2e_timeout_stashes_and_retries_with_higher_timeout(tmp_path):
    from unittest.mock import patch
    from patchitright_mcp.server import _execute_patch_file, call_tool
    import json
    import time

    target = tmp_path / "slow.py"
    target.write_text("val = 1\n", encoding="utf-8")

    def slow_exec(args):
        time.sleep(0.1)
        return _execute_patch_file(args)

    with patch("patchitright_mcp.server._execute_patch_file", side_effect=slow_exec):
        res_timeout = await call_tool(
            "patch_file",
            {
                "target_file": str(target),
                "search_content": "val = 1",
                "replace_content": "val = 2",
                "set_timeout": 0.001,
            },
        )
    assert res_timeout.isError is True
    err_data = json.loads(res_timeout.content[0].text)
    assert "TimeoutError" in err_data["error"]
    timeout_run_id = err_data["run_id"]
    assert isinstance(timeout_run_id, str) and len(timeout_run_id) == 8

    # Retry with higher set_timeout and no payload resend
    res_ok = await call_tool(
        "patch_file",
        {"retry_run_id": timeout_run_id, "set_timeout": 10},
    )
    assert res_ok.isError is False
    assert target.read_text(encoding="utf-8") == "val = 2\n"


@pytest.mark.asyncio
async def test_e2e_legacy_show_legacy_run_id_alignment(tmp_path, monkeypatch):
    from patchitright_mcp.server import call_tool
    import json

    monkeypatch.setenv("PATCHITRIGHT_SHOW_LEGACY", "true")
    target = tmp_path / "legacy.py"
    target.write_text("def hello_world():\n    return 'hello'\n", encoding="utf-8")

    res_fail = await call_tool(
        "patch_file",
        {
            "target_file": str(target),
            "search_content": "def hello_world():\n    return 'helloo'",
            "replace_content": "def hello_world():\n    return 'hi'",
        },
    )
    assert res_fail.isError is True
    err_data = json.loads(res_fail.content[0].text)
    run_id = err_data["run_id"]
    assert isinstance(run_id, str) and len(run_id) >= 8

    # Exact returned run_id resolves via retry_run_id without collision
    res_ok = await call_tool(
        "patch_file",
        {
            "retry_run_id": run_id,
            "search_content": "def hello_world():\n    return 'hello'",
        },
    )
    assert res_ok.isError is False
    assert "return 'hi'" in target.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_e2e_retry_run_id_error_cases(tmp_path, monkeypatch):
    from patchitright_mcp.retry_stash import get_retry_stash
    from patchitright_mcp.server import call_tool
    import json

    # 1. Empty string
    res_empty = await call_tool("patch_file", {"retry_run_id": ""})
    assert res_empty.isError is True
    d_empty = json.loads(res_empty.content[0].text)
    assert "non-empty string" in d_empty["error"]
    assert "run_id" not in d_empty

    # 2. Non-string
    res_non_str = await call_tool("patch_file", {"retry_run_id": 12345})
    assert res_non_str.isError is True
    d_non_str = json.loads(res_non_str.content[0].text)
    assert "non-empty string" in d_non_str["error"]
    assert "run_id" not in d_non_str

    # 3. Unknown id
    res_unknown = await call_tool("patch_file", {"retry_run_id": "deadbeef"})
    assert res_unknown.isError is True
    d_unknown = json.loads(res_unknown.content[0].text)
    assert "not found or expired" in d_unknown["error"]
    assert "run_id" not in d_unknown

    # 4. Cross-tool mismatch (patch_file run_id passed to write_file)
    target = tmp_path / "cross.py"
    target.write_text("x = 1\n", encoding="utf-8")
    res_pf_fail = await call_tool(
        "patch_file",
        {"target_file": str(target), "search_content": "nope", "replace_content": "x = 2"},
    )
    pf_run_id = json.loads(res_pf_fail.content[0].text)["run_id"]

    res_cross = await call_tool("write_file", {"retry_run_id": pf_run_id})
    assert res_cross.isError is True
    d_cross = json.loads(res_cross.content[0].text)
    assert "belongs to 'patch_file', not 'write_file'" in d_cross["error"]
    assert "run_id" not in d_cross

    # 5. Expired run_id
    stash = get_retry_stash()
    expired_id = stash.store("patch_file", {"target_file": str(target)})
    assert expired_id is not None
    # Fast-forward monotonic clock past TTL
    real_monotonic = __import__("time").monotonic
    monkeypatch.setattr("patchitright_mcp.retry_stash.time.monotonic", lambda: real_monotonic() + 1000)
    res_expired = await call_tool("patch_file", {"retry_run_id": expired_id})
    assert res_expired.isError is True
    d_expired = json.loads(res_expired.content[0].text)
    assert "not found or expired" in d_expired["error"]
    assert "run_id" not in d_expired


@pytest.mark.asyncio
async def test_e2e_concurrent_retries_are_serialized_atomically(tmp_path):
    """Two concurrent retries using the same retry_run_id cannot both execute."""
    import asyncio
    import json
    from unittest.mock import patch
    from patchitright_mcp.server import _execute_patch_file, call_tool

    target = tmp_path / "concurrent.py"
    target.write_text("x = 1\n", encoding="utf-8")

    res_fail = await call_tool(
        "patch_file",
        {"target_file": str(target), "search_content": "nope", "replace_content": "x = 2"},
    )
    run_id = json.loads(res_fail.content[0].text)["run_id"]

    entered = threading.Event()
    release = threading.Event()

    def gated_exec(args):
        entered.set()
        release.wait(timeout=2.0)
        return _execute_patch_file(args)

    with patch("patchitright_mcp.server._execute_patch_file", side_effect=gated_exec):
        task1 = asyncio.create_task(
            call_tool("patch_file", {"retry_run_id": run_id, "search_content": "x = 1", "replace_content": "x = 10"})
        )
        # Wait until task1 has claimed run_id and entered worker
        await asyncio.to_thread(entered.wait, 2.0)
        res2 = await call_tool(
            "patch_file",
            {"retry_run_id": run_id, "search_content": "x = 1", "replace_content": "x = 20"},
        )
        release.set()
        res1 = await task1

    assert res1.isError is False
    assert res2.isError is True
    assert "already in use" in json.loads(res2.content[0].text)["error"]
    assert target.read_text(encoding="utf-8") == "x = 10\n"


@pytest.mark.asyncio
async def test_e2e_failed_retry_invalidates_previous_run_id(tmp_path):
    """When a retry fails and issues a new run_id, the previous run_id is invalidated."""
    import json
    from patchitright_mcp.server import call_tool

    target = tmp_path / "chain.py"
    target.write_text("val = 1\n", encoding="utf-8")

    r1 = await call_tool(
        "patch_file",
        {"target_file": str(target), "search_content": "bad1", "replace_content": "val = 2"},
    )
    id1 = json.loads(r1.content[0].text)["run_id"]

    r2 = await call_tool("patch_file", {"retry_run_id": id1, "search_content": "bad2"})
    assert r2.isError is True
    id2 = json.loads(r2.content[0].text)["run_id"]
    assert id2 != id1

    # Old id1 must no longer be usable
    r_stale = await call_tool("patch_file", {"retry_run_id": id1, "search_content": "val = 1"})
    assert r_stale.isError is True
    assert "not found or expired" in json.loads(r_stale.content[0].text)["error"]

    # New id2 still works
    r3 = await call_tool("patch_file", {"retry_run_id": id2, "search_content": "val = 1"})
    assert r3.isError is False
    assert target.read_text(encoding="utf-8") == "val = 2\n"


@pytest.mark.asyncio
async def test_e2e_dry_run_retry_preserves_stash_entry(tmp_path):
    """A successful dry_run retry keeps the stash entry so the caller can revise or apply it."""
    import json
    from patchitright_mcp.server import call_tool

    target = tmp_path / "preview.py"
    target.write_text("val = 1\n", encoding="utf-8")

    r_fail = await call_tool(
        "patch_file",
        {"target_file": str(target), "search_content": "wrong", "replace_content": "val = 2"},
    )
    rid = json.loads(r_fail.content[0].text)["run_id"]

    # Preview via dry_run=True
    r_preview = await call_tool(
        "patch_file",
        {"retry_run_id": rid, "search_content": "val = 1", "dry_run": True},
    )
    assert r_preview.isError is False
    assert json.loads(r_preview.content[0].text)["dryRun"] is True
    assert target.read_text(encoding="utf-8") == "val = 1\n"

    # Now apply using the same rid with dry_run=False (and revised replace_content)
    r_apply = await call_tool(
        "patch_file",
        {"retry_run_id": rid, "replace_content": "val = 3", "dry_run": False},
    )
    assert r_apply.isError is False
    assert target.read_text(encoding="utf-8") == "val = 3\n"


@pytest.mark.asyncio
async def test_e2e_exception_in_execution_stashes_retry_run_id(tmp_path):
    """Exceptions raised during patch_file/write_file execution return JSON with run_id."""
    import json
    from unittest.mock import patch
    from patchitright_mcp.server import call_tool

    target = tmp_path / "boom.py"
    target.write_text("x = 1\n", encoding="utf-8")

    with patch("patchitright_mcp.server.patch_file", side_effect=RuntimeError("disk hiccup")):
        res = await call_tool(
            "patch_file",
            {"target_file": str(target), "search_content": "x = 1", "replace_content": "x = 2"},
        )
    assert res.isError is True
    data = json.loads(res.content[0].text)
    assert "disk hiccup" in data["error"]
    rid = data["run_id"]
    assert isinstance(rid, str)

    # Retrying with rid succeeds without resending payload
    res_ok = await call_tool("patch_file", {"retry_run_id": rid})
    assert res_ok.isError is False
    assert target.read_text(encoding="utf-8") == "x = 2\n"


@pytest.mark.asyncio
async def test_e2e_error_indices_for_duplicates_broadcast_collisions_and_multihunk_syntax(tmp_path):
    """Per-file and per-hunk indices are accurate for duplicates, target_files, collisions, and syntax errors."""
    import json
    from patchitright_mcp.server import call_tool

    f1 = tmp_path / "f1.py"
    f2 = tmp_path / "f2.py"
    f1.write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
    f2.write_text("x = 10\n", encoding="utf-8")

    # 1. Duplicate resolved path reports file_index=1
    r_dup = await call_tool(
        "patch_file",
        {
            "files": [
                {"target_file": str(f1), "search_content": "a = 1", "replace_content": "a = 2"},
                {"target_file": str(f1), "search_content": "b = 2", "replace_content": "b = 3"},
            ]
        },
    )
    assert r_dup.isError is True
    d_dup = json.loads(r_dup.content[0].text)
    assert d_dup["file_index"] == 1

    # 2. target_files failure reports file_index=1
    r_bcast = await call_tool(
        "patch_file",
        {
            "target_files": [str(f1), str(f2)],
            "search_content": "a = 1",
            "replace_content": "a = 9",
        },
    )
    assert r_bcast.isError is True
    d_bcast = json.loads(r_bcast.content[0].text)
    assert d_bcast["file_index"] == 1

    # 3. Overlapping replacements report replacement_index
    r_coll = await call_tool(
        "patch_file",
        {
            "target_file": str(f1),
            "replacements": [
                {"start_line": 1, "end_line": 2, "start_anchor": "a = 1", "replace_content": "a = 10\nb = 20"},
                {"start_line": 2, "end_line": 3, "start_anchor": "b = 2", "replace_content": "b = 20\nc = 30"},
            ],
        },
    )
    assert r_coll.isError is True
    d_coll = json.loads(r_coll.content[0].text)
    assert d_coll["replacement_index"] == 1

    # 4. Multi-hunk aggregate syntax error does not misattribute replacement_index
    r_syn = await call_tool(
        "patch_file",
        {
            "target_file": str(f1),
            "replacements": [
                {"search_content": "a = 1", "replace_content": "a = ("},
                {"search_content": "c = 3", "replace_content": "c = 30"},
            ],
        },
    )
    assert r_syn.isError is True
    d_syn = json.loads(r_syn.content[0].text)
    assert "Syntax Error" in d_syn["error"]
    assert "replacement_index" not in d_syn


def test_get_current_cancel_event_lifecycle_and_thread_isolation():
    from patchitright_mcp.retry_stash import (
        get_current_cancel_event,
        is_current_op_cancelled,
        set_current_cancel_event,
    )

    assert get_current_cancel_event() is None
    assert is_current_op_cancelled() is False

    main_ev = threading.Event()
    worker_ev = threading.Event()
    barrier = threading.Barrier(2, timeout=5.0)
    worker_observed: dict[str, object] = {}
    worker_errors: list[BaseException] = []

    def _worker() -> None:
        try:
            worker_observed["initial"] = get_current_cancel_event()
            barrier.wait()
            set_current_cancel_event(worker_ev)
            worker_observed["bound"] = get_current_cancel_event()
            barrier.wait()
        except BaseException as exc:  # noqa: BLE001
            worker_errors.append(exc)
        finally:
            set_current_cancel_event(None)
            worker_observed["after_clear"] = get_current_cancel_event()

    t = threading.Thread(target=_worker)
    try:
        set_current_cancel_event(main_ev)
        assert get_current_cancel_event() is main_ev
        assert is_current_op_cancelled() is False

        t.start()
        barrier.wait()
        assert get_current_cancel_event() is main_ev

        main_ev.set()
        assert is_current_op_cancelled() is True
        barrier.wait()
    finally:
        t.join(timeout=5.0)
        set_current_cancel_event(None)

    assert not t.is_alive()
    assert not worker_errors
    assert worker_observed["initial"] is None
    assert worker_observed["bound"] is worker_ev
    assert worker_observed["after_clear"] is None
    assert get_current_cancel_event() is None
    assert is_current_op_cancelled() is False
