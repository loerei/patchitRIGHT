"""Comprehensive unit tests for MCP server dispatch, tool routing, and argument validation."""

import json
from unittest.mock import patch

import pytest
from mcp.types import CallToolResult, TextContent

from patchitright_mcp.server import (
    _execute_apply_last_dry_run,
    _execute_batch_patch_files,
    _execute_patch_file,
    _execute_write_file,
    call_tool,
    list_tools,
    main,
)


@pytest.mark.asyncio
async def test_list_tools_environment_flags(monkeypatch):
    """Test list_tools with various environment variable toggles."""
    monkeypatch.delenv("PATCHITRIGHT_EXPOSE_BYPASS_VALIDATION", raising=False)
    monkeypatch.delenv("PATCHITRIGHT_SHOW_LEGACY", raising=False)
    monkeypatch.delenv("SHOW_LEGACY", raising=False)

    tools = await list_tools()
    tool_names = [t.name for t in tools]
    assert "patch_file" in tool_names
    assert "write_file" in tool_names
    assert "patchitright_guide" in tool_names
    assert "batch_patch_files" not in tool_names

    # Test exposing bypass validation and legacy batch tool
    monkeypatch.setenv("PATCHITRIGHT_EXPOSE_BYPASS_VALIDATION", "true")
    monkeypatch.setenv("PATCHITRIGHT_SHOW_LEGACY", "true")

    tools_enriched = await list_tools()
    tool_names_enriched = [t.name for t in tools_enriched]
    assert "batch_patch_files" in tool_names_enriched
    patch_tool = next(t for t in tools_enriched if t.name == "patch_file")
    assert "bypass_validation" in patch_tool.inputSchema["properties"]


@pytest.mark.asyncio
async def test_call_tool_unknown_tool():
    """call_tool must raise ValueError for unrecognised tool names."""
    with pytest.raises(ValueError, match="Unknown tool: invalid_tool"):
        await call_tool("invalid_tool", {})


@pytest.mark.asyncio
async def test_call_tool_guide_arguments():
    """patchitright_guide handles string, array, and empty file_type arguments."""
    # 1. No arguments (defaults to ['general'])
    res1 = await call_tool("patchitright_guide", {})
    assert isinstance(res1, CallToolResult)
    assert res1.isError is False
    data1 = json.loads(res1.content[0].text)
    assert "content" in data1
    assert "patchitright" in data1["content"].lower()

    # 2. String argument
    res2 = await call_tool("patchitright_guide", {"file_type": "python"})
    assert res2.isError is False
    data2 = json.loads(res2.content[0].text)
    assert "python" in data2["content"].lower()

    # 3. Array argument
    res3 = await call_tool("patchitright_guide", {"file_type": ["js_ts", "python"]})
    assert res3.isError is False
    data3 = json.loads(res3.content[0].text)
    assert "content" in data3


@pytest.mark.asyncio
async def test_call_tool_timeout_parsing_and_trigger(tmp_path):
    """call_tool handles custom timeouts, negative timeouts, and TimeoutError payloads."""
    test_file = tmp_path / "timeout_test.txt"
    test_file.write_text("Hello\n")

    # 1. Invalid string timeout falls back to default without crashing
    res = await call_tool("patch_file", {
        "target_file": str(test_file),
        "search_content": "Hello",
        "replace_content": "World",
        "set_timeout": "invalid_number"
    })
    assert isinstance(res, CallToolResult)
    assert res.isError is False
    assert res.content[0].type == "text"

    # 2. Negative timeout disables timeout
    await call_tool("patch_file", {
        "target_file": str(test_file),
        "search_content": "World",
        "replace_content": "Universe",
        "set_timeout": -1
    })
    assert "Universe" in test_file.read_text()

    # 3. Microsecond timeout triggers TimeoutError payload
    with patch("patchitright_mcp.server._execute_patch_file") as mock_exec:
        import time
        def slow_exec(args):
            time.sleep(0.1)
            return CallToolResult(content=[TextContent(type="text", text="done")], isError=False)
        mock_exec.side_effect = slow_exec

        res_timeout = await call_tool("patch_file", {
            "target_file": str(test_file),
            "search_content": "Universe",
            "replace_content": "Cosmos",
            "set_timeout": 0.001
        })
        assert isinstance(res_timeout, CallToolResult)
        assert res_timeout.isError is True
        error_payload = json.loads(res_timeout.content[0].text)
        assert error_payload["success"] is False
        assert "TimeoutError" in error_payload["error"]
        assert error_payload["details"]["tool"] == "patch_file"


@pytest.mark.asyncio
async def test_call_tool_unhandled_exception():
    """call_tool catches unhandled exceptions and formats error text."""
    with patch("patchitright_mcp.server._execute_patch_file", side_effect=RuntimeError("Fatal DB Error")):
        res = await call_tool("patch_file", {"target_file": "dummy.py"})
        assert isinstance(res, CallToolResult)
        assert res.isError is True
        assert "Error executing patch_file: Fatal DB Error" in res.content[0].text


def test_execute_write_file_validation(tmp_path):
    """_execute_write_file validates required arguments and source_file copy dispatch."""
    # 1. Missing target_file
    res1 = _execute_write_file({})
    assert res1.isError is True
    assert "Error: target_file is required." in res1.content[0].text
    data1 = json.loads(res1.content[0].text)
    assert data1["success"] is False
    assert isinstance(data1.get("run_id"), str) and len(data1["run_id"]) == 8

    # 2. Missing code_content and source_file
    res2 = _execute_write_file({"target_file": str(tmp_path / "out.txt")})
    assert res2.isError is True
    assert "Error: Either code_content or source_file is required." in res2.content[0].text
    data2 = json.loads(res2.content[0].text)
    assert isinstance(data2.get("run_id"), str) and len(data2["run_id"]) == 8

    # 3. Successful write
    target = tmp_path / "out.txt"
    res3 = _execute_write_file({
        "target_file": str(target),
        "code_content": "Hello World\n",
        "allow_overwrite": True,
        "dry_run": False
    })
    assert res3.isError is False
    data = json.loads(res3.content[0].text)
    assert data["success"] is True
    assert target.read_text() == "Hello World\n"

    # 4. Copy slice via source_file
    copied = tmp_path / "copied.txt"
    res4 = _execute_write_file({
        "target_file": str(copied),
        "source_file": str(target),
        "source_start_line": 1,
        "source_end_line": 1,
    })
    assert res4.isError is False
    assert json.loads(res4.content[0].text)["success"] is True
    assert copied.read_text() == "Hello World\n"


def test_execute_apply_last_dry_run_validation():
    """_execute_apply_last_dry_run validates run_id."""
    res1 = _execute_apply_last_dry_run({})
    assert res1.isError is True
    assert "Error: run_id is required for apply_last_dry_run." in res1.content[0].text

    with patch("patchitright_mcp.server.apply_last_dry_run", return_value={"success": True}) as mock_apply:
        res2 = _execute_apply_last_dry_run({"run_id": "test_run_123"})
        mock_apply.assert_called_once_with(run_id="test_run_123")
        assert res2.isError is False
        data = json.loads(res2.content[0].text)
        assert data["success"] is True


def test_execute_batch_patch_files_validation(tmp_path):
    """_execute_batch_patch_files validates patches parameter."""
    res1 = _execute_batch_patch_files({})
    assert res1.isError is True
    assert "Error: patches array is required for batch_patch_files." in res1.content[0].text

    with patch("patchitright_mcp.server.batch_patch_files", return_value={"success": True}) as mock_batch:
        res2 = _execute_batch_patch_files({"patches": [{"target_file": str(tmp_path / "a.txt"), "patch_content": "@@ -1 +1 @@"}]})
        mock_batch.assert_called_once()
        assert res2.isError is False
        data = json.loads(res2.content[0].text)
        assert data["success"] is True


def test_execute_patch_file_validation(tmp_path):
    """_execute_patch_file validates target selectors, replacements, symbol scope, and expected_occurrences."""
    # 1. Missing target selector
    res1 = _execute_patch_file({})
    assert res1.isError is True
    assert "Error: Either 'target_file', 'target_files', 'target_glob', or 'files' is required." in res1.content[0].text
    assert isinstance(json.loads(res1.content[0].text).get("run_id"), str)

    # 2. Symbol scope full/body missing symbol_name or replace_content/source_file
    res2 = _execute_patch_file({
        "target_file": str(tmp_path / "foo.py"),
        "symbol_scope": "full",
        "replace_content": "def bar(): pass"
    })
    assert res2.isError is True
    assert "Error: Both symbol_name and replace_content (or source_file) are required" in res2.content[0].text

    # 3. Missing replacement directives
    res3 = _execute_patch_file({
        "target_file": str(tmp_path / "foo.py"),
        "symbol_scope": "boundary"
    })
    assert res3.isError is True
    assert "Error: Either replacements, patch_content, insert_content, guarded start_line/end_line, OR search_content with replace_content/source_file are required." in res3.content[0].text

    # 4. Line filter parsing (integer and string)
    target = tmp_path / "sample.py"
    target.write_text("a = 1\nb = 2\nc = 3\n")

    res_line_int = _execute_patch_file({
        "target_file": str(target),
        "search_content": "b = 2",
        "replace_content": "b = 20",
        "line_filter": 2
    })
    assert res_line_int.isError is False
    assert json.loads(res_line_int.content[0].text)["success"] is True

    res_line_str = _execute_patch_file({
        "target_file": str(target),
        "search_content": "b = 20",
        "replace_content": "b = 200",
        "line_filter": "b = 20"
    })
    assert res_line_str.isError is False
    assert json.loads(res_line_str.content[0].text)["success"] is True

    # 5. expected_occurrences > 1 works when allow_multiple is omitted
    dup_target = tmp_path / "dup.py"
    dup_target.write_text("x = OLD\ny = OLD\n")
    res_expected = _execute_patch_file({
        "target_file": str(dup_target),
        "search_content": "OLD",
        "replace_content": "NEW",
        "expected_occurrences": 2,
    })
    assert res_expected.isError is False
    data_expected = json.loads(res_expected.content[0].text)
    assert data_expected["success"] is True
    assert data_expected["occurrences"] == 2
    assert dup_target.read_text() == "x = NEW\ny = NEW\n"


@pytest.mark.asyncio
async def test_call_tool_no_match_sets_is_error_and_compact_json(tmp_path, monkeypatch):
    """no_match returns CallToolResult(isError=True) with compact sparse JSON and no dead legacy hints."""
    monkeypatch.delenv("PATCHITRIGHT_SHOW_LEGACY", raising=False)
    monkeypatch.delenv("SHOW_LEGACY", raising=False)

    target = tmp_path / "sample.py"
    target.write_text("def greet():\n    return 'hello'\n")

    res = await call_tool("patch_file", {
        "target_file": str(target),
        "search_content": "def greet():\n    return 'goodbye'",
        "replace_content": "def greet():\n    return 'hi'",
    })
    assert isinstance(res, CallToolResult)
    assert res.isError is True
    raw = res.content[0].text
    assert "\n  " not in raw
    data = json.loads(raw)
    assert data.get("no_match") is True
    assert "error" in data
    assert "message" not in data
    assert isinstance(data.get("run_id"), str) and len(data["run_id"]) == 8
    assert "apply_last_dry_run" not in data["error"]
    assert all(v is not None for v in data.values())


@pytest.mark.asyncio
async def test_call_tool_success_compact_sparse_payload(tmp_path):
    """Routine patch_file success emits compact JSON with no null fields, no dryRun:false, and no boilerplate message."""
    target = tmp_path / "compact.py"
    target.write_text("value = 1\n")

    res = await call_tool("patch_file", {
        "target_file": str(target),
        "search_content": "value = 1",
        "replace_content": "value = 2",
    })
    assert isinstance(res, CallToolResult)
    assert res.isError is False
    raw = res.content[0].text
    assert "\n  " not in raw
    data = json.loads(raw)
    assert data == {
        "success": True,
        "target_file": str(target),
        "occurrences": 1,
    }


def test_main_cli_arguments_and_env(monkeypatch):
    """main parses CLI flags, honors environment variable timeouts, and runs startup recovery."""
    def _close_coro(coro):
        if hasattr(coro, "close"):
            coro.close()

    with patch("patchitright_mcp.server.run_startup_recovery") as mock_recovery, \
         patch("mcp.server.stdio.stdio_server"), \
         patch("asyncio.run", side_effect=_close_coro):

        # 1. CLI default-timeout flag
        monkeypatch.setattr("sys.argv", ["server.py", "--default-timeout", "25.5"])
        main()
        mock_recovery.assert_called()

        # 2. Environment variable timeout override
        monkeypatch.setenv("PATCHITRIGHT_DEFAULT_TIMEOUT", "45.0")
        monkeypatch.setattr("sys.argv", ["server.py"])
        main()
