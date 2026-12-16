"""Tests for strict absolute path enforcement, concise errors with run_id, and absolute target_glob."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from patchitright_mcp.patch_file import patch_file, write_file
from patchitright_mcp.retry_stash import get_retry_stash
from patchitright_mcp.server import call_tool
from patchitright_mcp.tool_schemas import get_tool_schemas
from patchitright_mcp.workspace import is_absolute_path


@pytest.fixture(autouse=True)
def _clean_stash():
    get_retry_stash().clear()
    yield
    get_retry_stash().clear()


@pytest.mark.asyncio
async def test_write_file_rejects_relative_path_and_recovers_via_retry_run_id(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    payload_text = "x = 42\n"

    first = await call_tool(
        "write_file",
        {
            "target_file": "sub/output.py",
            "code_content": payload_text,
        },
    )
    assert first.isError is True
    err_data = json.loads(first.content[0].text)
    assert err_data["success"] is False
    assert "Absolute path required" in err_data["error"]
    assert "sub/output.py" in err_data["error"]
    assert isinstance(err_data.get("run_id"), str) and err_data["run_id"]
    assert not (tmp_path / "sub" / "output.py").exists()

    target = tmp_path / "sub" / "output.py"
    retry = await call_tool(
        "write_file",
        {
            "retry_run_id": err_data["run_id"],
            "target_file": str(target),
        },
    )
    assert retry.isError is False
    ok_data = json.loads(retry.content[0].text)
    assert ok_data["success"] is True
    assert target.read_text(encoding="utf-8") == payload_text


@pytest.mark.asyncio
async def test_write_file_batch_rejects_relative_paths_and_recovers_via_indexed_retry(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    first = await call_tool(
        "write_file",
        {
            "files": [
                {"target_file": "a.py", "code_content": "A = 1\n"},
                {"path": "b.py", "content": "B = 2\n"},
            ]
        },
    )
    assert first.isError is True
    err_data = json.loads(first.content[0].text)
    assert "files[0].target_file='a.py'" in err_data["error"]
    assert "files[1].path='b.py'" in err_data["error"]
    run_id = err_data["run_id"]
    assert isinstance(run_id, str) and run_id
    assert not (tmp_path / "a.py").exists()
    assert not (tmp_path / "b.py").exists()

    retry = await call_tool(
        "write_file",
        {
            "retry_run_id": run_id,
            "files": [
                {"index": 0, "target_file": str(tmp_path / "a.py")},
                {"index": 1, "path": str(tmp_path / "b.py")},
            ],
        },
    )
    assert retry.isError is False
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "A = 1\n"
    assert (tmp_path / "b.py").read_text(encoding="utf-8") == "B = 2\n"


@pytest.mark.asyncio
async def test_patch_file_rejects_relative_path_and_recovers_via_retry_run_id(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "app.py"
    target.write_text("VALUE = 1\n", encoding="utf-8")

    first = await call_tool(
        "patch_file",
        {
            "target_file": "app.py",
            "search_content": "VALUE = 1",
            "replace_content": "VALUE = 2",
        },
    )
    assert first.isError is True
    err_data = json.loads(first.content[0].text)
    assert "Absolute path required" in err_data["error"]
    assert isinstance(err_data.get("run_id"), str) and err_data["run_id"]
    assert target.read_text(encoding="utf-8") == "VALUE = 1\n"

    retry = await call_tool(
        "patch_file",
        {
            "retry_run_id": err_data["run_id"],
            "target_file": str(target),
        },
    )
    assert retry.isError is False
    assert target.read_text(encoding="utf-8") == "VALUE = 2\n"


@pytest.mark.asyncio
async def test_patch_file_rejects_relative_source_file_target_files_and_glob(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "app.py"
    target.write_text("VALUE = 1\n", encoding="utf-8")

    res_src = await call_tool(
        "patch_file",
        {
            "target_file": str(target),
            "search_content": "VALUE = 1",
            "source_file": "snippet.py",
        },
    )
    assert res_src.isError is True
    assert "source_file" in json.loads(res_src.content[0].text)["error"]

    res_files = await call_tool(
        "patch_file",
        {
            "target_files": [str(target), "other.py"],
            "search_content": "VALUE = 1",
            "replace_content": "VALUE = 2",
        },
    )
    assert res_files.isError is True
    assert "target_files[1]" in json.loads(res_files.content[0].text)["error"]

    res_glob = await call_tool(
        "patch_file",
        {
            "target_glob": "src/**/*.py",
            "search_content": "VALUE = 1",
            "replace_content": "VALUE = 2",
        },
    )
    assert res_glob.isError is True
    err_glob = json.loads(res_glob.content[0].text)
    assert "target_glob" in err_glob["error"]
    assert isinstance(err_glob.get("run_id"), str)


def test_windows_drive_relative_path_rejected_as_non_absolute():
    if os.name == "nt":
        assert is_absolute_path("/docs/PRD.md") is False
        assert is_absolute_path("\\docs\\PRD.md") is False
        assert is_absolute_path("D:/docs/PRD.md") is True
    else:
        assert is_absolute_path("/docs/PRD.md") is True
    assert is_absolute_path("docs/PRD.md") is False
    assert is_absolute_path("") is False


def test_target_glob_rejects_relative_and_filesystem_root(tmp_path: Path):
    rel_res = patch_file(
        target_glob="**/*.py",
        search_content="A",
        replace_content="B",
    )
    assert "error" in rel_res
    assert "Absolute path required" in rel_res["error"]

    fs_root = Path(tmp_path.anchor).as_posix().rstrip("/")
    root_pattern = f"{fs_root}/**/*.py"
    root_res = patch_file(
        target_glob=root_pattern,
        search_content="A",
        replace_content="B",
    )
    assert "error" in root_res
    assert "filesystem root" in root_res["error"]


def test_parent_traversal_still_triggers_fatal_context_mismatch():
    res = write_file(target_file="../escape.py", code_content="x = 1\n")
    assert res.get("error") == "fatal_context_mismatch"


def test_tool_schemas_mandate_absolute_paths():
    tools = get_tool_schemas(show_legacy=True)
    serialized = json.dumps([t.model_dump() for t in tools])
    assert "workspace-relative" not in serialized.lower()

    by_name = {t.name: t for t in tools}
    assert "absolute" in by_name["patch_file"].description.lower()
    assert "absolute" in by_name["write_file"].description.lower()
    assert "absolute" in by_name["patch_file"].inputSchema["properties"]["target_file"]["description"].lower()
    assert "absolute" in by_name["patch_file"].inputSchema["properties"]["target_glob"]["description"].lower()
    assert "absolute" in by_name["write_file"].inputSchema["properties"]["target_file"]["description"].lower()
    assert "absolute" in by_name["write_file"].inputSchema["properties"]["source_file"]["description"].lower()


@pytest.mark.asyncio
async def test_retry_hint_attached_on_errors_and_conditional_on_arrays(tmp_path: Path):
    target = tmp_path / "hint.py"
    target.write_text("A = 1\n", encoding="utf-8")

    # 1. Single-file failure includes base retry_hint without array-index clause
    single_err = await call_tool(
        "patch_file",
        {
            "target_file": str(target),
            "search_content": "MISSING = 0",
            "replace_content": "A = 2",
        },
    )
    assert single_err.isError is True
    single_data = json.loads(single_err.content[0].text)
    assert isinstance(single_data.get("run_id"), str)
    assert "retry_run_id" in single_data["retry_hint"]
    assert "without resending unchanged payloads" in single_data["retry_hint"]
    assert "null" in single_data["retry_hint"]
    assert "files/replacements" not in single_data["retry_hint"]

    # 2. replacements[] failure includes the 0-based index clause
    rep_err = await call_tool(
        "patch_file",
        {
            "target_file": str(target),
            "replacements": [{"search_content": "MISSING = 0", "replace_content": "A = 2"}],
        },
    )
    assert rep_err.isError is True
    rep_data = json.loads(rep_err.content[0].text)
    assert "0-based index" in rep_data["retry_hint"]
    assert "omitting index replaces the entire array" in rep_data["retry_hint"]

    # 3. files[] failure includes the 0-based index clause
    batch_err = await call_tool(
        "write_file",
        {"files": [{"target_file": "rel.py", "code_content": "x = 1\n"}]},
    )
    assert batch_err.isError is True
    batch_data = json.loads(batch_err.content[0].text)
    assert "0-based index" in batch_data["retry_hint"]

    # 4. dry_run=True success returns run_id WITHOUT retry_hint
    dry_ok = await call_tool(
        "patch_file",
        {
            "target_file": str(target),
            "search_content": "A = 1",
            "replace_content": "A = 2",
            "dry_run": True,
        },
    )
    assert dry_ok.isError is False
    dry_data = json.loads(dry_ok.content[0].text)
    assert isinstance(dry_data.get("run_id"), str)
    assert "retry_hint" not in dry_data


@pytest.mark.asyncio
async def test_consecutive_dot_filenames_work_end_to_end_and_relative_reports_absolute_required(
    tmp_path: Path, monkeypatch
):
    monkeypatch.chdir(tmp_path)

    # 1. Relative foo..bar.ts triggers Absolute path required (not fatal_context_mismatch)
    rel_res = await call_tool(
        "write_file",
        {"target_file": "foo..bar.ts", "code_content": "const x = 1;\n"},
    )
    assert rel_res.isError is True
    rel_data = json.loads(rel_res.content[0].text)
    assert "Absolute path required" in rel_data["error"]
    assert rel_data["error"] != "fatal_context_mismatch"

    # 2. Absolute write_file, patch_file, target_glob, and source_file succeed on '..' names
    dot_file = tmp_path / "dir..v2" / "foo..bar.py"
    w_res = write_file(target_file=str(dot_file), code_content="VAL = 1\n")
    assert w_res.get("success") is True, w_res
    assert dot_file.read_text(encoding="utf-8") == "VAL = 1\n"

    p_res = patch_file(
        target_file=str(dot_file),
        search_content="VAL = 1",
        replace_content="VAL = 2",
    )
    assert p_res.get("success") is True, p_res
    assert dot_file.read_text(encoding="utf-8") == "VAL = 2\n"

    glob_res = patch_file(
        target_glob=str(tmp_path / "dir..v2" / "*.py"),
        search_content="VAL = 2",
        replace_content="VAL = 3",
    )
    assert glob_res.get("success") is True, glob_res
    assert dot_file.read_text(encoding="utf-8") == "VAL = 3\n"

    copied = tmp_path / "copied..out.py"
    src_res = write_file(target_file=str(copied), source_file=str(dot_file))
    assert src_res.get("success") is True, src_res
    assert copied.read_text(encoding="utf-8") == "VAL = 3\n"


def test_mid_path_absolute_traversal_rejected_before_normpath(tmp_path: Path):
    sub = tmp_path / "sub"
    sub.mkdir()
    victim = tmp_path / "victim.py"
    victim.write_text("KEEP = 1\n", encoding="utf-8")

    # 1. write_file rejects <tmp>/sub/../escaped.py without writing to disk
    escaped_new = f"{tmp_path}/sub/../escaped.py"
    res_write = write_file(target_file=escaped_new, code_content="BAD = True\n")
    assert res_write.get("error") == "fatal_context_mismatch"
    assert not (tmp_path / "escaped.py").exists()

    # 2. patch_file rejects <tmp>/sub/../victim.py without modifying victim.py
    escaped_victim = f"{tmp_path}/sub/../victim.py"
    res_patch = patch_file(
        target_file=escaped_victim,
        search_content="KEEP = 1",
        replace_content="KEEP = 999",
    )
    assert res_patch.get("error") == "fatal_context_mismatch"
    assert victim.read_text(encoding="utf-8") == "KEEP = 1\n"

    # 3. write_file(source_file=...) rejects <tmp>/sub/../victim.py
    out_file = tmp_path / "out.py"
    res_src = write_file(target_file=str(out_file), source_file=escaped_victim)
    assert res_src.get("error") == "fatal_context_mismatch"
    assert not out_file.exists()

    # 4. patch_file(target_glob=...) rejects <tmp>/sub/../*.py
    res_glob = patch_file(
        target_glob=f"{tmp_path}/sub/../*.py",
        search_content="KEEP = 1",
        replace_content="KEEP = 999",
    )
    assert res_glob.get("error") == "fatal_context_mismatch"
    assert victim.read_text(encoding="utf-8") == "KEEP = 1\n"
