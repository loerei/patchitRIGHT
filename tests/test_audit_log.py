"""Tests for structured JSONL server audit logging and call_tool integration."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from unittest.mock import patch

import pytest
from mcp.types import CallToolResult, TextContent

from patchitright_mcp.audit_log import (
    AuditLogger,
    redact_text,
    resolve_log_path,
    sanitize_path,
)
from patchitright_mcp.server import call_tool
from patchitright_mcp.utils_log import log_step


def _read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_resolve_log_path_per_os_and_env_override(tmp_path):
    """OS-standard paths and PATCHITRIGHT_LOG_PATH file/dir overrides resolve deterministically."""
    fake_home = Path("/home/tester")

    win_path = resolve_log_path(
        platform_name="win32",
        env={"LOCALAPPDATA": "C:/Users/tester/AppData/Local"},
        home_dir=fake_home,
    )
    assert win_path == Path("C:/Users/tester/AppData/Local") / "patchitright" / "logs" / "server.jsonl"

    mac_path = resolve_log_path(platform_name="darwin", env={}, home_dir=fake_home)
    assert mac_path == fake_home / "Library" / "Logs" / "patchitright" / "server.jsonl"

    linux_default = resolve_log_path(platform_name="linux", env={}, home_dir=fake_home)
    assert linux_default == fake_home / ".local" / "state" / "patchitright" / "logs" / "server.jsonl"

    linux_xdg = resolve_log_path(
        platform_name="linux",
        env={"XDG_STATE_HOME": "/var/state/custom"},
        home_dir=fake_home,
    )
    assert linux_xdg == Path("/var/state/custom") / "patchitright" / "logs" / "server.jsonl"

    explicit_file = tmp_path / "custom.jsonl"
    assert resolve_log_path(env={"PATCHITRIGHT_LOG_PATH": str(explicit_file)}) == explicit_file

    explicit_dir = tmp_path / "logdir"
    explicit_dir.mkdir()
    assert resolve_log_path(env={"PATCHITRIGHT_LOG_PATH": str(explicit_dir)}) == explicit_dir / "server.jsonl"


def test_sanitize_path_and_redact_text():
    """Home directory prefixes are scrubbed and credentials/long errors are redacted and bounded."""
    home = str(Path.home())
    nested = str(Path.home() / "secret_project" / "file.py")
    assert sanitize_path(nested) == "~" + nested[len(home):]
    assert sanitize_path(None) is None

    raw_err = "Auth failed: Bearer eyJhbGciOiJIUzI1NiJ9.payload token=ghp_1234567890abcdef key=sk-abcdefghijkl1234"
    clean = redact_text(raw_err)
    assert "eyJhbGciOiJIUzI1NiJ9" not in clean
    assert "ghp_1234567890abcdef" not in clean
    assert "sk-abcdefghijkl1234" not in clean
    assert "[REDACTED]" in clean

    long_msg = "x" * 500
    bounded = redact_text(long_msg, max_chars=50)
    assert bounded.endswith("...[truncated]")
    assert len(bounded) == 50 + len("...[truncated]")


def test_rolling_rotation_caps_file_count(tmp_path):
    """Rolling size rotation creates numbered backups and never exceeds max_files on disk."""
    log_file = tmp_path / "server.jsonl"
    logger = AuditLogger(log_path=log_file, max_bytes=250, max_files=3)

    for idx in range(25):
        logger.emit("info", {"event": "rot_test", "idx": idx, "note": "a" * 60})

    created = sorted(p.name for p in tmp_path.iterdir())
    assert len(created) <= 3
    assert "server.jsonl" in created
    assert "server.jsonl.1" in created
    assert "server.jsonl.3" not in created
    # Active file remains valid JSONL
    records = _read_jsonl(log_file)
    assert records and records[-1]["idx"] == 24


@pytest.mark.asyncio
async def test_call_tool_audit_log_redacts_payloads_and_keeps_stdout_clean(tmp_path, monkeypatch, capsys):
    """call_tool writes correlated start/end JSONL without logging file contents or polluting stdout."""
    log_file = tmp_path / "audit.jsonl"
    target = tmp_path / "demo.txt"
    monkeypatch.setenv("PATCHITRIGHT_LOG_PATH", str(log_file))
    monkeypatch.setenv("PATCHITRIGHT_LOG_ENABLED", "1")
    monkeypatch.setenv("PATCHITRIGHT_LOG_LEVEL", "info")

    secret_body = "SUPER_SECRET_BODY_CONTENT_DO_NOT_LOG\n"
    res = await call_tool("write_file", {
        "target_file": str(target),
        "code_content": secret_body,
    })
    assert res.isError is False

    captured = capsys.readouterr()
    assert captured.out == ""

    raw_log = log_file.read_text(encoding="utf-8")
    assert secret_body.strip() not in raw_log

    records = _read_jsonl(log_file)
    assert len(records) == 2
    start_rec, end_rec = records
    assert start_rec["event"] == "tool_start"
    assert end_rec["event"] == "tool_end"
    assert start_rec["req_id"] == end_rec["req_id"]
    assert start_rec["tool"] == "write_file"
    assert start_rec["in_flight"] == 1
    assert start_rec["target_in_flight"] == 1
    assert end_rec["action"] == "create"
    assert end_rec["outcome"] == "ok"
    assert end_rec["is_error"] is False
    assert end_rec["in_flight"] == 0
    assert isinstance(end_rec["duration_ms"], (int, float))


@pytest.mark.asyncio
async def test_call_tool_logs_concurrency_overlap_and_exceptions(tmp_path, monkeypatch):
    """Overlapping calls surface target_in_flight > 1, and unknown-tool exceptions still log tool_end."""
    log_file = tmp_path / "concurrency.jsonl"
    target = tmp_path / "shared.txt"
    target.write_text("hello\n", encoding="utf-8")
    monkeypatch.setenv("PATCHITRIGHT_LOG_PATH", str(log_file))
    monkeypatch.setenv("PATCHITRIGHT_LOG_ENABLED", "1")

    barrier = threading.Barrier(2, timeout=3.0)

    def _blocking_exec(_args):
        barrier.wait()
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps({"success": True, "action": "patch"}))],
            isError=False,
        )

    with patch("patchitright_mcp.server._execute_patch_file", side_effect=_blocking_exec):
        res1, res2 = await asyncio.gather(
            call_tool("patch_file", {"target_file": str(target), "search_content": "hello", "replace_content": "a"}),
            call_tool("patch_file", {"target_file": str(target), "search_content": "hello", "replace_content": "b"}),
        )
    assert res1.isError is False and res2.isError is False

    records = _read_jsonl(log_file)
    starts = [r for r in records if r["event"] == "tool_start"]
    ends = [r for r in records if r["event"] == "tool_end"]
    assert len(starts) == 2 and len(ends) == 2
    assert max(r["in_flight"] for r in starts) == 2
    assert max(r["target_in_flight"] for r in starts) == 2
    assert ends[-1]["in_flight"] == 0

    with pytest.raises(ValueError, match="Unknown tool"):
        await call_tool("nonexistent_tool", {})

    records_after = _read_jsonl(log_file)
    assert records_after[-1]["event"] == "tool_end"
    assert records_after[-1]["outcome"] == "exception"
    assert records_after[-1]["is_error"] is True
    assert records_after[-1]["in_flight"] == 0


@pytest.mark.asyncio
async def test_call_tool_non_blocking_on_sink_failure_and_disable_flag(tmp_path, monkeypatch):
    """Unwritable log sink never breaks tool execution, and PATCHITRIGHT_LOG_ENABLED=0 suppresses writes."""
    log_file = tmp_path / "disabled.jsonl"
    target = tmp_path / "ok.txt"
    monkeypatch.setenv("PATCHITRIGHT_LOG_PATH", str(log_file))
    monkeypatch.setenv("PATCHITRIGHT_LOG_ENABLED", "0")

    res = await call_tool("write_file", {"target_file": str(target), "code_content": "ok\n"})
    assert res.isError is False
    assert not log_file.exists()

    # Now enable logging, force sink failure, and verify tool succeeds while stderr warns
    monkeypatch.setenv("PATCHITRIGHT_LOG_ENABLED", "1")
    with patch("patchitright_mcp.audit_log._open_append_restricted", side_effect=PermissionError("disk locked")):
        res2 = await call_tool("patchitright_guide", {})
    assert res2.isError is False


def test_utils_log_step_respects_log_level(tmp_path, monkeypatch):
    """Legacy utils_log.log_step routes to AuditLogger at debug level only."""
    log_file = tmp_path / "debug.jsonl"
    monkeypatch.setenv("PATCHITRIGHT_LOG_PATH", str(log_file))
    monkeypatch.setenv("PATCHITRIGHT_LOG_ENABLED", "1")
    monkeypatch.setenv("PATCHITRIGHT_LOG_LEVEL", "info")

    log_step("hidden at info level")
    assert not log_file.exists()

    monkeypatch.setenv("PATCHITRIGHT_LOG_LEVEL", "debug")
    log_step("visible at debug level")
    records = _read_jsonl(log_file)
    assert len(records) == 1
    assert records[0]["event"] == "debug_step"
    assert records[0]["source"] == "validator"
    assert "visible at debug level" in records[0]["message"]


def test_quoted_credentials_home_scrubbing_and_multiline_error_summary(tmp_path):
    """Quoted credentials, embedded home paths, and multiline source excerpts are scrubbed."""
    home = str(Path.home())
    raw = f'Error in {home}/app/main.py: token="quoted-secret-123" password=\'single-secret-456\''
    cleaned = redact_text(raw)
    assert "quoted-secret-123" not in cleaned
    assert "single-secret-456" not in cleaned
    assert home not in cleaned
    assert "~" in cleaned

    log_file = tmp_path / "hardened.jsonl"
    logger = AuditLogger(log_path=log_file)
    ctx = logger.begin_tool_call(
        "patch_file",
        {
            "target_file": str(tmp_path / "a.py"),
            "target_glob": f"{home}/repo/**/*.py",
            "retry_run_id": "raw_retry_token_999",
        },
    )
    multiline_res = CallToolResult(
        content=[
            TextContent(
                type="text",
                text=json.dumps({
                    "success": False,
                    "run_id": "raw_run_token_888",
                    "error": "SyntaxValidationError: invalid syntax\n  12 | SECRET_SOURCE_LINE = 42\n",
                }),
            )
        ],
        isError=True,
    )
    logger.end_tool_call(ctx, result=multiline_res)

    raw_text = log_file.read_text(encoding="utf-8")
    assert "raw_retry_token_999" not in raw_text
    assert "raw_run_token_888" not in raw_text
    assert "SECRET_SOURCE_LINE" not in raw_text
    assert home not in raw_text

    records = _read_jsonl(log_file)
    assert "retry_ref" in records[0] and "retry_run_id" not in records[0]
    assert "run_ref" in records[1] and "run_id" not in records[1]
    assert records[1]["error"] == "SyntaxValidationError: invalid syntax"


def test_canonical_path_overlap_and_backup_pruning_and_size_cap(tmp_path, monkeypatch, capsys):
    """Relative vs absolute aliases share overlap keys; stale backups are pruned; failed rotation respects cap."""
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "same.py"
    target.write_text("x = 1\n", encoding="utf-8")

    # 1. Canonical path overlap (independent of OS tmp_path length)
    overlap_log = tmp_path / "overlap.jsonl"
    overlap_logger = AuditLogger(log_path=overlap_log)
    ctx_rel = overlap_logger.begin_tool_call("patch_file", {"target_file": "same.py"})
    ctx_abs = overlap_logger.begin_tool_call("patch_file", {"target_file": str(target)})
    overlap_logger.end_tool_call(
        ctx_abs,
        result=CallToolResult(content=[TextContent(type="text", text='{"success":true}')], isError=False),
    )
    overlap_logger.end_tool_call(
        ctx_rel,
        result=CallToolResult(content=[TextContent(type="text", text='{"success":true}')], isError=False),
    )

    starts = [r for r in _read_jsonl(overlap_log) if r["event"] == "tool_start"]
    assert max(r["target_in_flight"] for r in starts) == 2

    # 2. Stale backup pruning and failed-rotation size cap
    rot_log = tmp_path / "server.jsonl"
    stale_backup = tmp_path / "server.jsonl.5"
    stale_backup.write_text("stale\n", encoding="utf-8")

    rot_logger = AuditLogger(log_path=rot_log, max_bytes=350, max_files=2)
    for idx in range(6):
        rot_logger.emit("info", {"event": "rot_prune", "idx": idx, "note": "a" * 80})
    assert not stale_backup.exists()

    # If rotation fails, emit must not append past max_bytes and must warn on stderr (not stdout)
    size_before = rot_log.stat().st_size
    with patch.object(rot_logger, "_rotate_locked", return_value=False):
        rot_logger.emit("info", {"event": "overflow_test", "note": "z" * 200})
    assert rot_log.stat().st_size == size_before
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "[patchitright-audit]" in captured.err
