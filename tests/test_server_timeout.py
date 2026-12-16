import pytest
import json
from unittest.mock import patch
from mcp.types import CallToolResult, TextContent
from patchitright_mcp.server import call_tool

@pytest.mark.asyncio
async def test_tool_call_success():
    mock_result = CallToolResult(content=[TextContent(type="text", text='{"success":true}')], isError=False)
    with patch("patchitright_mcp.server._execute_patch_file", return_value=mock_result):
        res = await call_tool("patch_file", {"target_file": "test.txt", "set_timeout": 2})
        assert isinstance(res, CallToolResult)
        assert res.isError is False
        assert len(res.content) == 1
        assert isinstance(res.content[0], TextContent)
        data = json.loads(res.content[0].text)
        assert data["success"] is True

@pytest.mark.asyncio
async def test_tool_call_timeout():
    import time
    def slow_sync_executor(*args, **kwargs):
        time.sleep(1.5)
        return CallToolResult(content=[TextContent(type="text", text='{"success":true}')], isError=False)

    with patch("patchitright_mcp.server._execute_patch_file", side_effect=slow_sync_executor):
        res = await call_tool("patch_file", {"target_file": "test.txt", "set_timeout": 0.1})
        assert isinstance(res, CallToolResult)
        assert res.isError is True
        assert len(res.content) == 1
        data = json.loads(res.content[0].text)
        assert data["success"] is False
        assert "TimeoutError" in data["error"]
        assert "The operation timed out during verification" in data["details"]["suggestion"]

@pytest.mark.asyncio
async def test_tool_call_no_timeout():
    import time
    def slow_sync_executor(*args, **kwargs):
        time.sleep(0.3)
        return CallToolResult(content=[TextContent(type="text", text='{"success":true}')], isError=False)

    with patch("patchitright_mcp.server._execute_patch_file", side_effect=slow_sync_executor):
        res = await call_tool("patch_file", {"target_file": "test.txt", "set_timeout": -1})
        assert isinstance(res, CallToolResult)
        assert res.isError is False
        assert len(res.content) == 1
        data = json.loads(res.content[0].text)
        assert data["success"] is True


@pytest.mark.asyncio
async def test_batch_timeout_aborts_phase2_workers_without_lint_or_disk_writes(tmp_path, monkeypatch):
    import threading

    from patchitright_mcp.retry_stash import get_retry_stash
    from patchitright_mcp.validators.python import PythonValidator
    from patchitright_mcp.validators.service import ValidationService

    monkeypatch.chdir(tmp_path)
    targets = []
    for i in range(6):
        fp = tmp_path / f"file_{i}.py"
        fp.write_text(f"x = {i}\n", encoding="utf-8")
        targets.append(fp)

    worker_entered = threading.Event()
    release_gate = threading.Event()
    orig_validate_file = ValidationService.validate_file

    def _gated_validate_file(self, filename, content, original_content=""):
        worker_entered.set()
        release_gate.wait(timeout=5.0)
        return orig_validate_file(self, filename, content, original_content)

    with (
        patch.object(ValidationService, "validate_file", _gated_validate_file),
        patch.object(PythonValidator, "lint") as mock_py_lint,
        patch("subprocess.run") as mock_subprocess_run,
    ):
        try:
            res = await call_tool(
                "patch_file",
                {
                    "files": [
                        {
                            "target_file": str(fp),
                            "search_content": f"x = {i}",
                            "replace_content": f"x = {i + 100}",
                        }
                        for i, fp in enumerate(targets)
                    ],
                    "set_timeout": 0.5,
                },
            )
        finally:
            release_gate.set()

        assert res.isError is True
        err_data = json.loads(res.content[0].text)
        assert "TimeoutError" in err_data["error"]
        assert worker_entered.is_set()

        entry = get_retry_stash().get(err_data["run_id"])
        assert entry is not None and entry.pending_done is not None
        assert entry.pending_done.wait(timeout=5.0) is True

        assert mock_py_lint.call_count == 0
        assert mock_subprocess_run.call_count == 0

    for i, fp in enumerate(targets):
        assert fp.read_text(encoding="utf-8") == f"x = {i}\n"
