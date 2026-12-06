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
