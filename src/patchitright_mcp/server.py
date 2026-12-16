"""MCP server for patchitRIGHT."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import threading

from typing import Optional

from mcp.server import Server
from mcp.types import CallToolResult, TextContent, Tool

from . import __version__
from .audit_log import get_audit_logger
from .guide_content import generate_patchitright_guide
from .patch_file import (
    apply_last_dry_run,
    batch_patch_files,
    patch_file,
    run_startup_recovery,
    write_file,
)
from .retry_stash import (
    get_retry_stash,
    is_current_op_cancelled,
    merge_retry_arguments,
    set_current_cancel_event,
)
from .tool_schemas import get_tool_schemas
from .workspace import find_relative_path_arguments, format_relative_path_error

# Create the MCP server instance
server = Server("patchitright-mcp")

DEFAULT_TIMEOUT = 10.0
_RETRY_EXEC_CTX = threading.local()

_BASE_RETRY_HINT = (
    "Pass retry_run_id with only changed fields to reuse previous arguments without resending unchanged payloads; "
    "set a field to null to remove it from the previous arguments."
)
_ARRAY_RETRY_HINT = (
    " In files/replacements, include 0-based index on each item to update only those entries "
    "(omitting index replaces the entire array)."
)


def _build_retry_hint(effective_args: dict) -> str:
    """Return a concise recovery hint for stashed failed calls."""
    has_indexed_array = bool(effective_args.get("files") or effective_args.get("replacements"))
    return _BASE_RETRY_HINT + _ARRAY_RETRY_HINT if has_indexed_array else _BASE_RETRY_HINT


def _is_show_legacy_enabled() -> bool:
    """Return True when legacy tools and hints (e.g. apply_last_dry_run) are explicitly enabled."""
    return os.environ.get(
        "PATCHITRIGHT_SHOW_LEGACY",
        os.environ.get("SHOW_LEGACY", ""),
    ).lower() in ("true", "1", "yes")


def _format_tool_result(res: dict) -> CallToolResult:
    """Serialize a tool result dict to compact JSON with MCP protocol isError flag."""
    is_error = res.get("success") is False or ("error" in res and not res.get("success"))
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(res, separators=(",", ":")))],
        isError=is_error,
    )


def _format_text_error(msg: str) -> CallToolResult:
    """Return a plain-text MCP tool error result with isError=True."""
    return CallToolResult(
        content=[TextContent(type="text", text=msg)],
        isError=True,
    )


def _resolve_retry_arguments(
    tool_name: str,
    arguments: dict,
) -> tuple[Optional[dict], Optional[str], Optional[threading.Event], Optional[CallToolResult]]:
    """Atomically claim retry_run_id from the failed-call stash and merge caller overrides."""
    if "retry_run_id" not in arguments or arguments["retry_run_id"] is None:
        return arguments, None, None, None

    raw_id = arguments["retry_run_id"]
    if not isinstance(raw_id, str) or not raw_id.strip():
        return (
            None,
            None,
            None,
            _format_tool_result(
                {"success": False, "error": "Error: 'retry_run_id' must be a non-empty string."}
            ),
        )

    rid = raw_id.strip()
    entry, claim_err = get_retry_stash().claim(rid, tool_name)
    if entry is None:
        return (
            None,
            None,
            None,
            _format_tool_result(
                {"success": False, "error": claim_err or f"Error: retry_run_id '{rid}' not found or expired."}
            ),
        )

    try:
        merged = merge_retry_arguments(entry.arguments, arguments)
    except ValueError as exc:
        get_retry_stash().release(rid)
        return (
            None,
            None,
            None,
            _format_tool_result({"success": False, "error": f"Error: {exc}"}),
        )

    return merged, rid, entry.pending_done, None


def _finalize_retryable_result(
    tool_name: str,
    effective_args: dict,
    retry_run_id: Optional[str],
    res: dict,
) -> CallToolResult:
    """Auto-stash failed call arguments, invalidate superseded IDs, and retain dry-run previews."""
    is_error = res.get("success") is False or ("error" in res and not res.get("success"))
    if is_error:
        existing_run_id = res.get("run_id")
        reuse_id = existing_run_id if isinstance(existing_run_id, str) and existing_run_id else None
        new_run_id = get_retry_stash().store(tool_name, effective_args, run_id=reuse_id)
        if retry_run_id is not None and new_run_id != retry_run_id:
            get_retry_stash().delete(retry_run_id)
        if new_run_id is not None:
            res = dict(res)
            res["run_id"] = new_run_id
            res["retry_hint"] = _build_retry_hint(effective_args)
    elif retry_run_id is not None:
        is_dry_run = bool(effective_args.get("dry_run", False)) or bool(res.get("dryRun", False))
        if is_dry_run:
            get_retry_stash().release(retry_run_id, updated_arguments=effective_args)
        else:
            get_retry_stash().delete(retry_run_id)
    return _format_tool_result(res)


@server.list_tools()
async def list_tools() -> list[Tool]:
    """List all available tools."""
    expose_bypass = os.environ.get("PATCHITRIGHT_EXPOSE_BYPASS_VALIDATION", "").lower() in ("true", "1", "yes")
    show_legacy = _is_show_legacy_enabled()
    return get_tool_schemas(expose_bypass=expose_bypass, show_legacy=show_legacy)


@server.call_tool()
async def call_tool(name: str, arguments: dict) -> CallToolResult:
    """Execute the requested tool with structured JSONL audit logging."""
    audit = get_audit_logger()
    ctx = audit.begin_tool_call(name, arguments)
    result: Optional[CallToolResult] = None
    caught_exc: Optional[BaseException] = None
    try:
        result = await _dispatch_tool(name, arguments)
        return result
    except BaseException as exc:
        caught_exc = exc
        raise
    finally:
        audit.end_tool_call(ctx, result=result, exc=caught_exc)


async def _dispatch_tool(name: str, arguments: dict) -> CallToolResult:
    """Route and execute the requested tool."""
    if name not in ("patch_file", "batch_patch_files", "apply_last_dry_run", "write_file", "patchitright_guide"):
        raise ValueError(f"Unknown tool: {name}")

    if name == "patchitright_guide":
        file_type = arguments.get("file_type")
        if not isinstance(file_type, list):
            file_type = [file_type] if file_type else ["general"]
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps({
                "version": __version__,
                "content": generate_patchitright_guide(__version__, file_type),
            }, separators=(",", ":")))],
            isError=False,
        )

    try:
        set_timeout = arguments.get("set_timeout")
        if set_timeout is not None:
            timeout_val = float(set_timeout)
        else:
            timeout_val = DEFAULT_TIMEOUT
    except (ValueError, TypeError):
        timeout_val = DEFAULT_TIMEOUT

    if timeout_val < 0:
        timeout_val = None

    if name == "apply_last_dry_run":
        func = _execute_apply_last_dry_run
    elif name == "batch_patch_files":
        func = _execute_batch_patch_files
    elif name == "write_file":
        func = _execute_write_file
    else:
        func = _execute_patch_file

    is_retryable_tool = name in ("patch_file", "write_file")
    effective_args: dict = arguments
    retry_run_id: Optional[str] = None
    pending_done: Optional[threading.Event] = None

    if is_retryable_tool:
        resolved_args, retry_run_id, pending_done, err_result = _resolve_retry_arguments(name, arguments)
        if err_result is not None:
            return err_result
        assert resolved_args is not None
        effective_args = resolved_args

    cancel_event = threading.Event()
    done_event = threading.Event()

    def _run_worker() -> CallToolResult:
        set_current_cancel_event(cancel_event)
        if is_retryable_tool:
            _RETRY_EXEC_CTX.active = True
            _RETRY_EXEC_CTX.retry_run_id = retry_run_id
        try:
            if pending_done is not None:
                while not pending_done.wait(0.02):
                    if cancel_event.is_set():
                        return _format_tool_result(
                            {"success": False, "error": "Operation cancelled after timeout."}
                        )
            if cancel_event.is_set():
                return _format_tool_result(
                    {"success": False, "error": "Operation cancelled after timeout."}
                )
            return func(effective_args)
        finally:
            if is_retryable_tool:
                _RETRY_EXEC_CTX.active = False
                _RETRY_EXEC_CTX.retry_run_id = None
            set_current_cancel_event(None)
            done_event.set()

    try:
        if timeout_val is not None:
            return await asyncio.wait_for(
                asyncio.to_thread(_run_worker),
                timeout=timeout_val,
            )
        else:
            return await asyncio.to_thread(_run_worker)
    except asyncio.TimeoutError:
        cancel_event.set()
        timeout_run_id: Optional[str] = None
        if is_retryable_tool:
            timeout_run_id = get_retry_stash().store(
                name,
                effective_args,
                pending_done=done_event,
            )
            if retry_run_id is not None and timeout_run_id != retry_run_id:
                get_retry_stash().delete(retry_run_id)
        error_report = {
            "success": False,
            "error": f"TimeoutError: Tool execution exceeded the limit of {timeout_val} seconds.",
            "details": {
                "tool": name,
                "target_file": effective_args.get("target_file"),
                "elapsed_seconds": timeout_val,
                "suggestion": (
                    "The operation timed out during verification. "
                    "Consider increasing the timeout limit by adding 'set_timeout': 30 or 'set_timeout': -1 to your tool arguments. "
                    "If this repeats consider using other patch tools or run scripts, stop and ask your user for permission if needed."
                )
            }
        }
        if timeout_run_id is not None:
            error_report["run_id"] = timeout_run_id
            error_report["retry_hint"] = _build_retry_hint(effective_args)
        return _format_tool_result(error_report)
    except Exception as e:
        if is_retryable_tool:
            return _finalize_retryable_result(
                name,
                effective_args,
                retry_run_id,
                {"success": False, "error": f"Error executing {name}: {e!s}"},
            )
        return _format_text_error(f"Error executing {name}: {e!s}")


def _coerce_opt_int(val: object) -> object:
    """Coerce numeric inputs to int while preserving None and booleans for downstream checks."""
    if val is None or isinstance(val, bool):
        return val
    return int(val)  # type: ignore[arg-type]


def _build_shared_op_kwargs(arguments: dict) -> dict:
    """Extract and normalize common edit and source-slice arguments for patch_file/write_file."""
    op_kwargs: dict = {
        "search_content": arguments.get("search_content"),
        "replace_content": arguments.get("replace_content"),
        "patch_content": arguments.get("patch_content"),
        "replacements": arguments.get("replacements"),
        "insert_content": arguments.get("insert_content"),
        "insert_line": _coerce_opt_int(arguments.get("insert_line")),
        "start_line": _coerce_opt_int(arguments.get("start_line")),
        "end_line": _coerce_opt_int(arguments.get("end_line")),
        "start_anchor": arguments.get("start_anchor"),
        "end_anchor": arguments.get("end_anchor"),
        "symbol_name": arguments.get("symbol_name"),
        "symbol_scope": arguments.get("symbol_scope", "boundary"),
        "expected_occurrences": _coerce_opt_int(arguments.get("expected_occurrences")),
        "folder_filter": arguments.get("folder_filter"),
        "file_filter": arguments.get("file_filter"),
        "source_file": arguments.get("source_file"),
        "source_start_line": _coerce_opt_int(arguments.get("source_start_line")),
        "source_end_line": _coerce_opt_int(arguments.get("source_end_line")),
        "source_symbol": arguments.get("source_symbol"),
        "source_start_anchor": arguments.get("source_start_anchor"),
        "source_end_anchor": arguments.get("source_end_anchor"),
        "delete_source": bool(arguments.get("delete_source", False)),
        "cut_source": bool(arguments.get("cut_source", False)),
        "did_you_mean": bool(arguments.get("did_you_mean", False)),
        "auto_indent": bool(arguments.get("auto_indent", True)) if arguments.get("auto_indent") is not None else True,
        "dry_run": bool(arguments.get("dry_run", False)),
        "bypass_validation": bool(arguments.get("bypass_validation", False)),
    }
    if "allow_multiple" in arguments and arguments["allow_multiple"] is not None:
        op_kwargs["allow_multiple"] = bool(arguments["allow_multiple"])

    line_filter = arguments.get("line_filter")
    if line_filter is not None:
        if isinstance(line_filter, bool):
            op_kwargs["line_filter"] = line_filter
        else:
            try:
                op_kwargs["line_filter"] = int(line_filter)
            except (ValueError, TypeError):
                op_kwargs["line_filter"] = str(line_filter)
    else:
        op_kwargs["line_filter"] = None

    return op_kwargs


def _execute_write_file(arguments: dict) -> CallToolResult:
    if is_current_op_cancelled():
        return _format_tool_result({"success": False, "error": "Operation cancelled after timeout."})

    if getattr(_RETRY_EXEC_CTX, "active", False):
        effective_args: Optional[dict] = arguments
        retry_run_id: Optional[str] = getattr(_RETRY_EXEC_CTX, "retry_run_id", None)
    else:
        effective_args, retry_run_id, pending_done, err_result = _resolve_retry_arguments("write_file", arguments)
        if err_result is not None:
            return err_result
        if pending_done is not None:
            pending_done.wait()
    assert effective_args is not None

    try:
        files = effective_args.get("files")
        target_file = effective_args.get("target_file") or effective_args.get("path") or effective_args.get("file_path")
        code_content = effective_args.get("code_content")
        if code_content is None:
            code_content = effective_args.get("content")
        source_file = effective_args.get("source_file")
        allow_overwrite = bool(effective_args.get("allow_overwrite", effective_args.get("overwrite", False)))

        if not files and not target_file:
            return _finalize_retryable_result(
                "write_file",
                effective_args,
                retry_run_id,
                {"success": False, "error": "Error: target_file is required."},
            )
        if not files and code_content is None and not source_file:
            return _finalize_retryable_result(
                "write_file",
                effective_args,
                retry_run_id,
                {"success": False, "error": "Error: Either code_content or source_file is required."},
            )

        relative_offenders = find_relative_path_arguments(effective_args)
        if relative_offenders:
            return _finalize_retryable_result(
                "write_file",
                effective_args,
                retry_run_id,
                {"success": False, "error": format_relative_path_error(relative_offenders)},
            )

        op_kwargs = _build_shared_op_kwargs(effective_args)
        op_kwargs.pop("source_file", None)
        res = write_file(
            target_file=target_file,
            code_content=code_content,
            allow_overwrite=allow_overwrite,
            source_file=source_file,
            files=files,
            **op_kwargs,
        )
        return _finalize_retryable_result("write_file", effective_args, retry_run_id, res)
    except Exception as exc:
        return _finalize_retryable_result(
            "write_file",
            effective_args,
            retry_run_id,
            {"success": False, "error": f"Error executing write_file: {exc!s}"},
        )


def _execute_apply_last_dry_run(arguments: dict) -> CallToolResult:
    run_id = arguments.get("run_id")
    if not run_id:
        return _format_text_error("Error: run_id is required for apply_last_dry_run.")
    res = apply_last_dry_run(run_id=run_id)
    return _format_tool_result(res)


def _execute_batch_patch_files(arguments: dict) -> CallToolResult:
    patches = arguments.get("patches")
    if not patches:
        return _format_text_error("Error: patches array is required for batch_patch_files.")
    relative_offenders = find_relative_path_arguments(arguments, include_patches=True)
    if relative_offenders:
        return _format_tool_result(
            {"success": False, "error": format_relative_path_error(relative_offenders)}
        )
    dry_run = bool(arguments.get("dry_run", False))
    bypass_validation = bool(arguments.get("bypass_validation", False))

    res = batch_patch_files(
        patches=patches,
        dry_run=dry_run,
        bypass_validation=bypass_validation,
    )
    return _format_tool_result(res)


def _execute_patch_file(arguments: dict) -> CallToolResult:
    if is_current_op_cancelled():
        return _format_tool_result({"success": False, "error": "Operation cancelled after timeout."})

    if getattr(_RETRY_EXEC_CTX, "active", False):
        effective_args: Optional[dict] = arguments
        retry_run_id: Optional[str] = getattr(_RETRY_EXEC_CTX, "retry_run_id", None)
    else:
        effective_args, retry_run_id, pending_done, err_result = _resolve_retry_arguments("patch_file", arguments)
        if err_result is not None:
            return err_result
        if pending_done is not None:
            pending_done.wait()
    assert effective_args is not None

    try:
        files = effective_args.get("files")
        target_file = effective_args.get("target_file")
        target_files = effective_args.get("target_files")
        target_glob = effective_args.get("target_glob")

        if files is None and not target_file and not target_files and not target_glob:
            return _finalize_retryable_result(
                "patch_file",
                effective_args,
                retry_run_id,
                {"success": False, "error": "Error: Either 'target_file', 'target_files', 'target_glob', or 'files' is required."},
            )

        relative_offenders = find_relative_path_arguments(effective_args)
        if relative_offenders:
            return _finalize_retryable_result(
                "patch_file",
                effective_args,
                retry_run_id,
                {"success": False, "error": format_relative_path_error(relative_offenders)},
            )

        op_kwargs = _build_shared_op_kwargs(effective_args)
        has_replacement_payload = op_kwargs["replace_content"] is not None or bool(op_kwargs["source_file"])
        has_insert_payload = op_kwargs["insert_content"] is not None or (
            op_kwargs["insert_line"] is not None and bool(op_kwargs["source_file"])
        )
        has_guarded_range = (
            op_kwargs["start_line"] is not None
            and op_kwargs["end_line"] is not None
            and has_replacement_payload
        )

        if files is None:
            if op_kwargs["symbol_scope"] in ("full", "body"):
                if not op_kwargs["symbol_name"] or not has_replacement_payload:
                    return _finalize_retryable_result(
                        "patch_file",
                        effective_args,
                        retry_run_id,
                        {"success": False, "error": "Error: Both symbol_name and replace_content (or source_file) are required when symbol_scope is 'full' or 'body'."},
                    )
            elif (
                op_kwargs["patch_content"] is None
                and op_kwargs["replacements"] is None
                and not has_insert_payload
                and not has_guarded_range
                and (op_kwargs["search_content"] is None or not has_replacement_payload)
            ):
                return _finalize_retryable_result(
                    "patch_file",
                    effective_args,
                    retry_run_id,
                    {"success": False, "error": "Error: Either replacements, patch_content, insert_content, guarded start_line/end_line, OR search_content with replace_content/source_file are required."},
                )

        res = patch_file(
            target_file=target_file,
            target_files=target_files,
            target_glob=target_glob,
            files=files,
            skip_unmatched=bool(effective_args.get("skip_unmatched", False)),
            **op_kwargs,
        )

        return _finalize_retryable_result("patch_file", effective_args, retry_run_id, res)
    except Exception as exc:
        return _finalize_retryable_result(
            "patch_file",
            effective_args,
            retry_run_id,
            {"success": False, "error": f"Error executing patch_file: {exc!s}"},
        )


def main() -> None:
    """Server entry point."""
    global DEFAULT_TIMEOUT
    parser = argparse.ArgumentParser(description="patchitRIGHT MCP Server")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--default-timeout", type=float, default=10.0, help="Default tool execution timeout in seconds (-1 to disable)")
    args, _unknown = parser.parse_known_args()

    DEFAULT_TIMEOUT = args.default_timeout

    env_timeout = os.environ.get("PATCHITRIGHT_DEFAULT_TIMEOUT")
    if env_timeout is not None:
        try:
            DEFAULT_TIMEOUT = float(env_timeout)
        except ValueError:
            pass

    # Trigger transactional auto-recovery of dirty .bak files on startup
    run_startup_recovery()

    import mcp.server.stdio
    async def _run():
        async with mcp.server.stdio.stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, server.create_initialization_options())

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
