"""AST-bounded file editing interface and execution controller facade for patchitRIGHT."""
from __future__ import annotations

import copy
import os
import threading
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, Optional, Union

from .batch_runner import (
    BatchError,
    BatchOutcome,
    BatchProcessed,
    BatchSkipped,
    run_batch_items,
)
from .diagnostics import (
    _create_error_response,
    _handle_patch_file_value_error,
)
from .dry_run import (
    apply_last_dry_run,
    batch_patch_files,
)
from .patch_applier import _process_single_file_in_memory
from .retry_stash import get_current_cancel_event, is_current_op_cancelled
from .self_mod_safety import (
    _get_linter_suggestion,
    run_startup_recovery,
    trigger_jcodemunch_sync,
)
from .source_resolver import (
    ResolvedSource,
    build_cut_source_replacements,
    merge_patch_item_with_cuts,
    resolve_source_slice,
    validate_source_mutations,
)
from .transaction import FileTransaction, read_file_snapshot
from .tx_executor import (
    execute_file_plan,
    generate_diff,
)
from .validators import SyntaxValidationError, ValidationService
from .workspace import Workspace, has_traversal_segment, is_absolute_path, resolve_transaction_root

__all__ = [
    "apply_last_dry_run",
    "batch_patch_files",
    "generate_diff",
    "patch_file",
    "run_startup_recovery",
    "trigger_jcodemunch_sync",
    "write_file",
]

_DEFAULT_GLOB_EXCLUDES = {".git", ".patchitRIGHT", "node_modules", ".venv", "__pycache__"}
_SOURCE_SLICE_KEYS = (
    "source_file",
    "source_start_line",
    "source_end_line",
    "source_symbol",
    "source_start_anchor",
    "source_end_anchor",
    "delete_source",
    "cut_source",
)
_TRANSFORM_KEYS = (
    "search_content",
    "replace_content",
    "start_line",
    "end_line",
    "patch_content",
    "replacements",
    "insert_line",
    "insert_content",
    "symbol_name",
)
_INHERITABLE_PATCH_KEYS = (
    "search_content",
    "replace_content",
    "start_line",
    "end_line",
    "patch_content",
    "replacements",
    "insert_line",
    "insert_content",
    "auto_indent",
    "symbol_name",
    "symbol_scope",
    "line_filter",
    "allow_multiple",
    "expected_occurrences",
    "did_you_mean",
    "skip_unmatched",
    "start_anchor",
    "end_anchor",
    "folder_filter",
    "file_filter",
    *_SOURCE_SLICE_KEYS,
)
_VALID_BATCH_ACTIONS = {"patch", "write", "delete"}


def _check_path_filters(
    target_path: Path,
    cwd: Path,
    folder_filter: Optional[str],
    file_filter: Optional[str],
) -> Optional[dict]:
    """Verify folder_filter and file_filter against target_path."""
    if folder_filter:
        resolved_folder = (cwd / folder_filter).resolve()
        try:
            target_path.relative_to(resolved_folder)
        except ValueError:
            return {"error": f"Target file does not reside inside folder_filter '{folder_filter}'"}

    if file_filter:
        file_name = target_path.name
        if file_filter not in file_name:
            return {"error": f"Target file name '{file_name}' does not match file_filter '{file_filter}'"}
    return None


def _read_file_and_check_filters(
    target_path: Path,
    cwd: Path,
    folder_filter: Optional[str],
    file_filter: Optional[str],
    raw_bytes_cache: Optional[dict[str, Optional[bytes]]] = None,
    cache_lock: Optional[AbstractContextManager[Any]] = None,
) -> tuple[str, bool, Optional[bytes], Optional[dict]]:
    """Verify filters and read original file text content + raw byte snapshot."""
    filter_err = _check_path_filters(target_path, cwd, folder_filter, file_filter)
    if filter_err:
        return "", False, None, filter_err

    snapshot, read_err = read_file_snapshot(
        target_path,
        allow_binary=False,
        raw_bytes_cache=raw_bytes_cache,
        cache_lock=cache_lock,
    )
    if read_err:
        return "", True, None, read_err
    assert snapshot is not None
    assert isinstance(snapshot.content, str)
    return snapshot.content, snapshot.exists, snapshot.raw_bytes, None


def _split_absolute_glob(norm_pattern: str) -> tuple[Path, str]:
    """Split an absolute glob pattern into its static root path and relative glob tail."""
    parts = Path(norm_pattern).parts
    wildcard_idx = len(parts)
    for idx, part in enumerate(parts):
        if any(ch in part for ch in ("*", "?", "[")):
            wildcard_idx = idx
            break
    root = Path(*parts[:wildcard_idx])
    tail = "/".join(parts[wildcard_idx:]) if wildcard_idx < len(parts) else ""
    return root, tail


def _resolve_target_glob(pattern: str, workspace: Workspace, cwd: Path) -> tuple[list[str], Optional[dict]]:
    """Deterministically resolve an absolute glob pattern into absolute file paths."""
    _ = cwd
    if not isinstance(pattern, str) or not pattern.strip():
        return [], _create_error_response("Error: 'target_glob' must be a non-empty absolute glob pattern.")

    norm_pattern = pattern.replace("\\", "/").strip()
    if has_traversal_segment(pattern):
        return [], _handle_patch_file_value_error(ValueError("fatal_context_mismatch"), pattern)
    if not is_absolute_path(norm_pattern):
        return [], _create_error_response(
            f"Error: Absolute path required for 'target_glob' (got '{pattern}'). Pass an absolute glob pattern."
        )

    root, tail = _split_absolute_glob(norm_pattern)
    if tail:
        if root == root.parent:
            return [], _create_error_response(
                "Error: 'target_glob' cannot search from filesystem root; specify a directory prefix."
            )
        if not root.exists() or not root.is_dir():
            return [], _create_error_response(f"Error: target_glob '{pattern}' matched zero files.")
        base_root = root.resolve()
        explicit_includes = set(Path(tail).parts) & _DEFAULT_GLOB_EXCLUDES
        try:
            candidates = sorted(base_root.glob(tail))
        except Exception as e:
            return [], _create_error_response(f"Error: Invalid target_glob '{pattern}': {e}")
    else:
        if not root.exists() or not root.is_file():
            return [], _create_error_response(f"Error: target_glob '{pattern}' matched zero files.")
        base_root = root.parent.resolve()
        explicit_includes = set()
        candidates = [root]

    excludes = _DEFAULT_GLOB_EXCLUDES - explicit_includes

    matched: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            safe_path = workspace.resolve_safe_path(str(candidate))
            rel_path = safe_path.relative_to(base_root)
        except ValueError as e:
            return [], _handle_patch_file_value_error(e, pattern)

        if any(part in excludes for part in rel_path.parts[:-1]):
            continue

        abs_str = os.path.normpath(str(safe_path))
        abs_key = os.path.normcase(abs_str)
        if abs_key not in seen:
            seen.add(abs_key)
            matched.append(abs_str)

    if not matched:
        return [], _create_error_response(f"Error: target_glob '{pattern}' matched zero files.")
    return matched, None


def _resolve_and_record_source(
    params: dict[str, Any],
    workspace: Workspace,
    cwd: Path,
    storage_path: Optional[str],
    bypass_validation: bool,
    allow_binary: bool,
    source_mutations: dict[Path, list[ResolvedSource]],
    raw_bytes_cache: Optional[dict[str, Optional[bytes]]] = None,
) -> tuple[Optional[ResolvedSource], Optional[dict]]:
    """Resolve a source_file slice and track delete_source/cut_source mutations cleanly."""
    resolved, err = resolve_source_slice(
        workspace=workspace,
        cwd=cwd,
        source_file=params["source_file"],
        source_start_line=params.get("source_start_line"),
        source_end_line=params.get("source_end_line"),
        source_symbol=params.get("source_symbol"),
        source_start_anchor=params.get("source_start_anchor"),
        source_end_anchor=params.get("source_end_anchor"),
        delete_source=bool(params.get("delete_source", False)),
        cut_source=bool(params.get("cut_source", False)),
        allow_binary=allow_binary,
        storage_path=storage_path,
        bypass_validation=bypass_validation,
        raw_bytes_cache=raw_bytes_cache,
    )
    if err:
        return None, _create_error_response(err, target_file=err.get("target_file", params.get("source_file")))
    assert resolved is not None

    if resolved.source_action in ("delete", "patch"):
        source_mutations.setdefault(resolved.source_path, []).append(resolved)
    return resolved, None


def _strip_source_keys(item: dict[str, Any]) -> dict[str, Any]:
    cleaned = dict(item)
    for k in _SOURCE_SLICE_KEYS:
        cleaned.pop(k, None)
    return cleaned


def _prepare_patch_item_sources(
    item: dict[str, Any],
    workspace: Workspace,
    cwd: Path,
    storage_path: Optional[str],
    bypass_validation: bool,
    source_mutations: dict[Path, list[ResolvedSource]],
    resolve_top_source: bool = True,
    raw_bytes_cache: Optional[dict[str, Optional[bytes]]] = None,
) -> tuple[dict[str, Any], Optional[dict]]:
    """Resolve source_file payloads on a patch operation and any nested replacements[] entries."""
    prepared = dict(item)
    if resolve_top_source and prepared.get("source_file"):
        if prepared.get("replacements") is not None:
            return prepared, _create_error_response(
                "Error: Cannot combine top-level 'source_file' with 'replacements'; specify 'source_file' inside each replacements[] entry."
            )
        if prepared.get("patch_content") is not None:
            return prepared, _create_error_response("Error: Cannot combine 'source_file' with 'patch_content'.")
        if prepared.get("replace_content") is not None or prepared.get("insert_content") is not None:
            return prepared, _create_error_response(
                "Error: Cannot combine 'source_file' with inline 'replace_content' or 'insert_content'."
            )

        resolved, err = _resolve_and_record_source(
            prepared,
            workspace=workspace,
            cwd=cwd,
            storage_path=storage_path,
            bypass_validation=bypass_validation,
            allow_binary=False,
            source_mutations=source_mutations,
            raw_bytes_cache=raw_bytes_cache,
        )
        if err:
            return prepared, err
        assert resolved is not None
        prepared = _strip_source_keys(prepared)
        if prepared.get("insert_line") is not None:
            prepared["insert_content"] = resolved.content
        else:
            prepared["replace_content"] = resolved.content

    if isinstance(prepared.get("replacements"), list):
        new_replacements = []
        for idx, r in enumerate(prepared["replacements"]):
            if not isinstance(r, dict) or not r.get("source_file"):
                new_replacements.append(r)
                continue
            if r.get("replace_content") is not None or r.get("insert_content") is not None:
                return prepared, _create_error_response(
                    f"Error: replacements[{idx}] cannot combine 'source_file' with 'replace_content' or 'insert_content'.",
                    replacement_index=idx,
                )
            resolved, err = _resolve_and_record_source(
                r,
                workspace=workspace,
                cwd=cwd,
                storage_path=storage_path,
                bypass_validation=bypass_validation,
                allow_binary=False,
                source_mutations=source_mutations,
                raw_bytes_cache=raw_bytes_cache,
            )
            if err:
                return prepared, _create_error_response(err, replacement_index=idx)
            assert resolved is not None
            r_copy = _strip_source_keys(r)
            if r_copy.get("insert_line") is not None:
                r_copy["insert_content"] = resolved.content
            else:
                r_copy["replace_content"] = resolved.content
            new_replacements.append(r_copy)
        prepared["replacements"] = new_replacements

    return prepared, None


def _execute_write_item(
    item: dict[str, Any],
    target_path: Path,
    target_file: str,
    cwd: Path,
    workspace: Workspace,
    storage_path: Optional[str],
    bypass_validation: bool,
    source_mutations: dict[Path, list[ResolvedSource]],
    raw_bytes_cache: Optional[dict[str, Optional[bytes]]] = None,
    pre_resolved_source: Optional[ResolvedSource] = None,
    pre_prepared_item: Optional[dict[str, Any]] = None,
    cache_lock: Optional[AbstractContextManager[Any]] = None,
) -> tuple[Optional[dict[str, Any]], Optional[dict]]:
    """Prepare a single create/overwrite operation from code_content or source_file."""
    filter_err = _check_path_filters(target_path, cwd, item.get("folder_filter"), item.get("file_filter"))
    if filter_err:
        return None, _create_error_response(filter_err, target_file=target_file)

    snapshot, read_err = read_file_snapshot(
        target_path,
        allow_binary=True,
        raw_bytes_cache=raw_bytes_cache,
        cache_lock=cache_lock,
    )
    if read_err:
        return None, _create_error_response(f"Failed to read existing file: {read_err['error']}", target_file=target_file)
    assert snapshot is not None
    file_exists = snapshot.exists
    allow_overwrite = bool(item.get("allow_overwrite", item.get("overwrite", False)))
    if file_exists and not allow_overwrite:
        return None, _create_error_response(
            f"File already exists at '{target_file}'. To overwrite it, set 'allow_overwrite' to true.",
            target_file=target_file,
        )

    original_content: Union[str, bytes] = snapshot.content if file_exists else ""
    original_bytes: Optional[bytes] = snapshot.raw_bytes

    code_content = item.get("code_content")
    if code_content is None:
        code_content = item.get("content")
    source_file = item.get("source_file")
    has_source_opts = any(
        item.get(k) is not None and item.get(k) is not False
        for k in _SOURCE_SLICE_KEYS[1:]
    )

    if code_content is not None and source_file is not None:
        return None, _create_error_response("Error: Cannot provide both 'code_content' and 'source_file'.", target_file=target_file)
    if code_content is None and source_file is None:
        return None, _create_error_response("Error: Either 'code_content' or 'source_file' is required.", target_file=target_file)
    if source_file is None and has_source_opts:
        return None, _create_error_response("Error: Source slice/move parameters require 'source_file'.", target_file=target_file)

    has_transforms = any(item.get(k) is not None for k in _TRANSFORM_KEYS)
    is_binary = False
    if source_file is not None:
        if pre_resolved_source is not None:
            resolved = pre_resolved_source
        else:
            resolved, err = _resolve_and_record_source(
                item,
                workspace=workspace,
                cwd=cwd,
                storage_path=storage_path,
                bypass_validation=bypass_validation,
                allow_binary=not has_transforms,
                source_mutations=source_mutations,
                raw_bytes_cache=raw_bytes_cache,
            )
            if err:
                return None, err
            assert resolved is not None
        initial_content: Union[str, bytes] = resolved.content
        is_binary = resolved.is_binary
        if resolved.is_sliced and isinstance(initial_content, str) and initial_content and not initial_content.endswith("\n"):
            eol = "\r\n" if isinstance(resolved.original_content, str) and "\r\n" in resolved.original_content else "\n"
            initial_content += eol
        if has_transforms and is_binary:
            return None, _create_error_response(
                f"Error: Cannot apply text edits to binary source_file '{source_file}'.",
                target_file=target_file,
            )
    else:
        initial_content = code_content  # type: ignore[assignment]

    occurrences = 1
    warnings: list[str] = []
    suggestion = ""
    engine = None

    if has_transforms:
        assert isinstance(initial_content, str)
        if pre_prepared_item is not None:
            prepared = pre_prepared_item
        else:
            prepared, prep_err = _prepare_patch_item_sources(
                item,
                workspace=workspace,
                cwd=cwd,
                storage_path=storage_path,
                bypass_validation=bypass_validation,
                source_mutations=source_mutations,
                resolve_top_source=False,
                raw_bytes_cache=raw_bytes_cache,
            )
            if prep_err:
                return None, prep_err

        transform_kwargs = {
            k: v for k, v in prepared.items()
            if k not in ("target_file", "target_path", "file_content", "bypass_validation", "cwd", "storage_path", "code_content", "allow_overwrite", "action", *_SOURCE_SLICE_KEYS)
        }
        final_content, occurrences, warnings, suggestion, err, engine = _process_single_file_in_memory(
            target_file=target_file,
            target_path=target_path,
            file_content=initial_content,
            bypass_validation=bypass_validation,
            cwd=cwd,
            storage_path=storage_path,
            **transform_kwargs,
        )
        if err:
            return None, _create_error_response(err, target_file=target_file)
    else:
        final_content = initial_content
        if not is_binary and not bypass_validation:
            assert isinstance(final_content, str)
            orig_text = original_content if isinstance(original_content, str) else ""
            try:
                validator = ValidationService()
                validator.validate_file(target_file, final_content, orig_text)
                warnings = validator.lint_file(target_file, final_content)
                suggestion = _get_linter_suggestion(target_file) if warnings else ""
            except SyntaxValidationError as e:
                return None, _create_error_response(
                    f"Syntax Error: {str(e)}",
                    target_file=target_file,
                    filename=e.filename,
                    line=e.line,
                    column=e.column,
                )

    return {
        "target_file": target_file,
        "target_path": target_path,
        "patched_content": final_content,
        "file_content": original_content,
        "original_bytes": original_bytes,
        "file_exists": file_exists,
        "action": "overwrite" if file_exists else "create",
        "is_binary": is_binary,
        "occurrences": occurrences,
        "warnings": warnings,
        "suggestion": suggestion,
        "engine": engine,
    }, None


def _execute_delete_item(
    item: dict[str, Any],
    target_path: Path,
    target_file: str,
    cwd: Path,
    raw_bytes_cache: Optional[dict[str, Optional[bytes]]] = None,
    cache_lock: Optional[AbstractContextManager[Any]] = None,
) -> tuple[Optional[dict[str, Any]], Optional[dict]]:
    """Prepare a transactional file deletion item."""
    filter_err = _check_path_filters(target_path, cwd, item.get("folder_filter"), item.get("file_filter"))
    if filter_err:
        return None, _create_error_response(filter_err, target_file=target_file)

    if not target_path.exists():
        return None, _create_error_response(f"Target file not found at {target_path}.", target_file=target_file)
    if target_path.is_dir():
        return None, _create_error_response(f"Error: Target path '{target_file}' is a directory, not a file.", target_file=target_file)

    snapshot, read_err = read_file_snapshot(
        target_path,
        allow_binary=True,
        raw_bytes_cache=raw_bytes_cache,
        cache_lock=cache_lock,
    )
    if read_err:
        return None, _create_error_response(
            f"Failed to read target file before delete: {read_err['error']}",
            target_file=target_file,
        )
    assert snapshot is not None
    original_content = snapshot.content

    return {
        "target_file": target_file,
        "target_path": target_path,
        "patched_content": None,
        "file_content": original_content,
        "original_bytes": snapshot.raw_bytes,
        "file_exists": True,
        "action": "delete",
        "is_binary": snapshot.is_binary,
        "occurrences": 1,
        "warnings": [],
        "suggestion": "",
        "engine": None,
    }, None


def _append_source_mutations(
    source_mutations: dict[Path, list[ResolvedSource]],
    target_paths_norm: set[str],
    transaction: FileTransaction,
    original_contents: dict[str, Union[str, bytes]],
    modifications: dict[Path, Optional[Union[str, bytes]]],
    processed_files: list[dict[str, Any]],
    cwd: Path,
    storage_path: Optional[str] = None,
    bypass_validation: bool = False,
) -> Optional[dict]:
    """Attach standalone cut_source/delete_source mutations to transaction plan."""
    if is_current_op_cancelled():
        return _create_error_response("Operation cancelled after timeout.")

    for source_path, mutations in source_mutations.items():
        if is_current_op_cancelled():
            return _create_error_response("Operation cancelled after timeout.")
        if not mutations:
            continue
        norm_src = os.path.normcase(str(source_path))
        first = mutations[0]
        if first.source_action == "delete":
            if norm_src in target_paths_norm:
                return _create_error_response(
                    f"Error: Source file '{first.source_file}' cannot also be a target_file when delete_source is enabled.",
                    target_file=first.source_file,
                )
            transaction.register_file(source_path, original_bytes=first.original_bytes)
            original_contents[str(source_path)] = first.original_content
            original_contents[first.source_file] = first.original_content
            modifications[source_path] = None
            processed_files.append({
                "target_file": first.source_file,
                "target_path": source_path,
                "patched_content": None,
                "file_content": first.original_content,
                "file_exists": True,
                "action": "delete",
                "is_binary": first.is_binary,
                "occurrences": 1,
                "warnings": [],
                "suggestion": "",
                "engine": None,
            })
        else:
            if norm_src in target_paths_norm:
                # Already coalesced into the target action="patch" item in Phase 2
                continue
            transaction.register_file(source_path, original_bytes=first.original_bytes)
            original_contents[str(source_path)] = first.original_content
            original_contents[first.source_file] = first.original_content
            assert isinstance(first.original_content, str)
            cut_replacements = build_cut_source_replacements(mutations)
            patched_source, occurrences, warnings, suggestion, err, engine = _process_single_file_in_memory(
                target_file=first.source_file,
                target_path=source_path,
                file_content=first.original_content,
                bypass_validation=bypass_validation,
                cwd=cwd,
                storage_path=storage_path,
                replacements=cut_replacements,
            )
            if err:
                if isinstance(err, dict):
                    err_msg = str(err.get("error", ""))
                    if "Syntax Error:" in err_msg:
                        wrapped = dict(err)
                        detail = err_msg.split("Syntax Error:", 1)[1].strip()
                        wrapped["error"] = f"Syntax Error in source_file '{first.source_file}' after cut_source: {detail}"
                        return _create_error_response(wrapped, target_file=first.source_file)
                return _create_error_response(err, target_file=first.source_file)
            modifications[source_path] = patched_source
            processed_files.append({
                "target_file": first.source_file,
                "target_path": source_path,
                "patched_content": patched_source,
                "file_content": first.original_content,
                "file_exists": True,
                "action": "patch",
                "is_binary": False,
                "occurrences": occurrences,
                "warnings": warnings,
                "suggestion": suggestion,
                "engine": engine,
            })
    return None


def _build_file_items(
    target_file: Optional[str],
    target_files: Optional[list[str]],
    target_glob: Optional[str],
    files_param: Optional[list[dict]],
    top_defaults: dict[str, Any],
    workspace: Workspace,
    cwd: Path,
) -> tuple[list[dict[str, Any]], bool, Optional[dict]]:
    """Normalize target_file, target_files, target_glob, or files[] into unified items."""
    selector_count = sum(x is not None for x in (target_file, target_files, target_glob))
    if files_param is not None and selector_count > 0:
        return [], False, _create_error_response(
            "Error: Cannot provide both 'files' array and top-level single-file edit parameters."
        )
    if selector_count > 1:
        return [], False, _create_error_response(
            "Error: Specify only one of 'target_file', 'target_files', or 'target_glob'."
        )
    if files_param is None and selector_count == 0:
        return [], False, _create_error_response(
            "Error: One of 'target_file', 'target_files', 'target_glob', or 'files' must be provided."
        )

    if files_param is not None:
        if not isinstance(files_param, list) or not files_param:
            return [], False, _create_error_response("Error: 'files' must be a non-empty array.")
        items: list[dict[str, Any]] = []
        for file_idx, raw_item in enumerate(files_param):
            if not isinstance(raw_item, dict):
                return [], True, _create_error_response(
                    "Error: Each entry in 'files' must be an object.",
                    file_index=file_idx,
                )
            if "target_file" not in raw_item and "path" in raw_item:
                raw_item["target_file"] = raw_item["path"]
            elif "target_file" not in raw_item and "file_path" in raw_item:
                raw_item["target_file"] = raw_item["file_path"]
            if raw_item.get("code_content") is None and raw_item.get("content") is not None:
                raw_item["code_content"] = raw_item.get("content")
            if "allow_overwrite" not in raw_item and "overwrite" in raw_item:
                raw_item["allow_overwrite"] = bool(raw_item["overwrite"])
            action = raw_item.get("action", "patch")
            if action not in _VALID_BATCH_ACTIONS:
                return [], True, _create_error_response(
                    f"Error: Invalid action '{action}'. Expected 'patch', 'write', or 'delete'.",
                    target_file=raw_item.get("target_file"),
                    file_index=file_idx,
                )
            if action == "delete":
                merged = {k: v for k, v in top_defaults.items() if k in ("folder_filter", "file_filter") and v is not None}
            else:
                merged = {k: copy.deepcopy(v) for k, v in top_defaults.items() if v is not None}
            merged.update(raw_item)
            merged["action"] = action
            items.append(merged)
        return items, True, None

    if target_glob is not None:
        glob_targets, err = _resolve_target_glob(target_glob, workspace, cwd)
        if err:
            return [], True, err
        return [{"target_file": tf, "action": "patch", **copy.deepcopy(top_defaults)} for tf in glob_targets], True, None

    if target_files is not None:
        if not isinstance(target_files, list) or not target_files or not all(isinstance(t, str) and t.strip() for t in target_files):
            return [], True, _create_error_response("Error: 'target_files' must be a non-empty list of file paths.")
        return [{"target_file": tf, "action": "patch", **copy.deepcopy(top_defaults)} for tf in target_files], True, None

    return [{"target_file": target_file, "action": "patch", **top_defaults}], False, None


def _process_batch_item(
    file_idx: int,
    item: dict[str, Any],
    target_path: Path,
    *,
    cwd: Path,
    workspace: Workspace,
    storage_path: Optional[str],
    bypass_validation: bool,
    multi_file_mode: bool,
    source_mutations: dict[Path, list[ResolvedSource]],
    raw_bytes_cache: dict[str, Optional[bytes]],
    pre_resolved_sources: dict[int, ResolvedSource],
    pre_prepared_items: dict[int, dict[str, Any]],
    mutating_consumer_indices: set[int],
    cut_mutations_by_norm: dict[str, list[ResolvedSource]],
    cache_lock: Optional[AbstractContextManager[Any]] = None,
) -> BatchOutcome:
    """Process a single Phase 2 batch item in memory and return a typed BatchOutcome."""
    tf = item["target_file"]
    action = item.get("action", "patch")

    if action == "write":
        pf, err = _execute_write_item(
            item=item,
            target_path=target_path,
            target_file=tf,
            cwd=cwd,
            workspace=workspace,
            storage_path=storage_path,
            bypass_validation=bypass_validation,
            source_mutations=source_mutations,
            raw_bytes_cache=raw_bytes_cache,
            pre_resolved_source=pre_resolved_sources.get(file_idx),
            pre_prepared_item=pre_prepared_items.get(file_idx),
            cache_lock=cache_lock,
        )
        if err:
            err_resp = _create_error_response(err, file_index=file_idx) if multi_file_mode else err
            return BatchError(file_index=file_idx, error_response=err_resp)
        assert pf is not None
        return BatchProcessed(file_index=file_idx, entry=pf)

    if action == "delete":
        pf, err = _execute_delete_item(
            item,
            target_path,
            tf,
            cwd,
            raw_bytes_cache=raw_bytes_cache,
            cache_lock=cache_lock,
        )
        if err:
            err_resp = _create_error_response(err, file_index=file_idx) if multi_file_mode else err
            return BatchError(file_index=file_idx, error_response=err_resp)
        assert pf is not None
        return BatchProcessed(file_index=file_idx, entry=pf)

    folder_filter = item.get("folder_filter")
    file_filter = item.get("file_filter")
    file_content, file_exists, original_bytes, filter_err = _read_file_and_check_filters(
        target_path,
        cwd,
        folder_filter,
        file_filter,
        raw_bytes_cache=raw_bytes_cache,
        cache_lock=cache_lock,
    )
    if filter_err:
        if multi_file_mode:
            return BatchError(
                file_index=file_idx,
                error_response=_create_error_response(filter_err, target_file=tf, file_index=file_idx),
            )
        return BatchError(
            file_index=file_idx,
            error_response=_create_error_response(filter_err, target_file=tf),
        )

    item_patch_content = item.get("patch_content")
    is_creation_diff = item_patch_content is not None and (
        "old_start=0" in item_patch_content or "@@ -0,0" in item_patch_content or "@@ -0 " in item_patch_content
    )
    if not file_exists and not is_creation_diff:
        extra_nf = {"file_index": file_idx} if multi_file_mode else {}
        return BatchError(
            file_index=file_idx,
            error_response=_create_error_response(
                f"Target file not found at {target_path}. Use write_file to create new files or supply a valid patch_content creation diff.",
                target_file=tf,
                **extra_nf,
            ),
        )

    prepared_item = pre_prepared_items[file_idx]
    norm_target = os.path.normcase(str(target_path))
    if norm_target in cut_mutations_by_norm:
        cut_replacements = build_cut_source_replacements(cut_mutations_by_norm[norm_target])
        prepared_item = merge_patch_item_with_cuts(prepared_item, cut_replacements)

    item_kwargs = dict(prepared_item)
    raw_skip_unmatched = bool(item_kwargs.pop("skip_unmatched", False))
    item_skip_unmatched = False if file_idx in mutating_consumer_indices else raw_skip_unmatched
    for k in ("target_file", "target_path", "file_content", "bypass_validation", "cwd", "storage_path", "action"):
        item_kwargs.pop(k, None)

    patched_content, occurrences, warnings, suggestion, err, engine = _process_single_file_in_memory(
        target_file=tf,
        target_path=target_path,
        file_content=file_content,
        bypass_validation=bypass_validation,
        cwd=cwd,
        storage_path=storage_path,
        **item_kwargs,
    )
    if err:
        if item_skip_unmatched and isinstance(err, dict) and err.get("no_match"):
            return BatchSkipped(
                file_index=file_idx,
                entry={"target_file": tf, "reason": err.get("error", "Pattern not found.")},
            )
        extra_coords: dict[str, Any] = {}
        if multi_file_mode:
            extra_coords["file_index"] = file_idx
        if isinstance(err, dict) and "replacement_index" in err:
            extra_coords["replacement_index"] = err["replacement_index"]
        if multi_file_mode:
            err_msg = err.get("error", str(err)) if isinstance(err, dict) else str(err)
            return BatchError(
                file_index=file_idx,
                error_response=_create_error_response(
                    f"Validation failed for file {tf}: {err_msg}",
                    target_file=tf,
                    **extra_coords,
                ),
            )
        return BatchError(
            file_index=file_idx,
            error_response=_create_error_response(err, target_file=tf, **extra_coords),
        )

    return BatchProcessed(
        file_index=file_idx,
        entry={
            "target_file": tf,
            "target_path": target_path,
            "patched_content": patched_content,
            "file_content": file_content,
            "original_bytes": original_bytes,
            "file_exists": file_exists,
            "action": "patch",
            "is_binary": False,
            "occurrences": occurrences,
            "warnings": warnings,
            "suggestion": suggestion,
            "engine": engine,
        },
    )


def patch_file(  # noqa: C901 # NOSONAR
    target_file: Optional[str] = None,
    search_content: Optional[str] = None,
    replace_content: Optional[str] = None,
    start_line: Optional[int] = None,
    end_line: Optional[int] = None,
    dry_run: bool = False,
    patch_content: Optional[str] = None,
    replacements: Optional[list[dict]] = None,
    files: Optional[list[dict]] = None,
    patches: Optional[list[dict]] = None,
    insert_line: Optional[int] = None,
    insert_content: Optional[str] = None,
    auto_indent: bool = True,
    target_files: Optional[list[str]] = None,
    target_glob: Optional[str] = None,
    skip_unmatched: bool = False,
    **kwargs,
) -> dict:
    """Perform exact/AST search-and-replace, broadcast edits, or atomic mixed file batches."""
    files_param = files if files is not None else patches
    storage_path = kwargs.get("storage_path")
    bypass_validation = bool(kwargs.get("bypass_validation", False))
    cwd = Path.cwd().resolve()
    workspace = Workspace(cwd, storage_path)

    top_defaults: dict[str, Any] = {
        "search_content": search_content,
        "replace_content": replace_content,
        "start_line": start_line,
        "end_line": end_line,
        "patch_content": patch_content,
        "replacements": replacements,
        "insert_line": insert_line,
        "insert_content": insert_content,
        "auto_indent": auto_indent,
        "skip_unmatched": skip_unmatched,
    }
    for k in _INHERITABLE_PATCH_KEYS:
        if k in kwargs and k not in top_defaults:
            top_defaults[k] = kwargs[k]

    file_items, multi_file_mode, norm_err = _build_file_items(
        target_file=target_file,
        target_files=target_files,
        target_glob=target_glob,
        files_param=files_param,
        top_defaults=top_defaults,
        workspace=workspace,
        cwd=cwd,
    )
    if norm_err:
        return norm_err

    resolved_paths: list[Path] = []
    for file_idx, item in enumerate(file_items):
        tf = item.get("target_file") or item.get("path") or item.get("file_path")
        if not tf:
            err_resp = _create_error_response("Error: 'target_file' (or 'path') is required for each item in 'files' array.")
            if multi_file_mode:
                err_resp["file_index"] = file_idx
            return err_resp
        try:
            resolved_paths.append(workspace.resolve_safe_path(tf))
        except Exception as e:
            err_resp = _handle_patch_file_value_error(e, tf)
            if multi_file_mode:
                err_resp["file_index"] = file_idx
            return err_resp
        item["target_file"] = os.path.normpath(tf)

    seen_resolved: dict[str, int] = {}
    for file_idx, rp in enumerate(resolved_paths):
        norm_rp = os.path.normcase(str(rp))
        if norm_rp in seen_resolved:
            extra_dup: dict[str, Any] = {"file_index": file_idx} if multi_file_mode else {}
            return _create_error_response(
                "Error: Duplicate resolved target_file paths found in 'files' batch. For multiple edits in the same file, use 'replacements' within a single item.",
                target_file=file_items[file_idx].get("target_file"),
                **extra_dup,
            )
        seen_resolved[norm_rp] = file_idx

    processed_files: list[dict[str, Any]] = []
    skipped_files: list[dict[str, str]] = []
    modifications: dict[Path, Optional[Union[str, bytes]]] = {}
    original_contents: dict[str, Union[str, bytes]] = {}
    source_mutations: dict[Path, list[ResolvedSource]] = {}
    raw_bytes_cache: dict[str, Optional[bytes]] = {}
    pre_resolved_sources: dict[int, ResolvedSource] = {}
    pre_prepared_items: dict[int, dict[str, Any]] = {}
    mutating_consumer_indices: set[int] = set()

    # Phase 1: Resolve all source_file slices across the batch and validate mutations
    for file_idx, (item, target_path) in enumerate(zip(file_items, resolved_paths)):
        action = item.get("action", "patch")
        before_count = sum(len(v) for v in source_mutations.values())
        if action == "write":
            code_content = item.get("code_content")
            if code_content is None:
                code_content = item.get("content")
            has_transforms = any(item.get(k) is not None for k in _TRANSFORM_KEYS)
            if item.get("source_file") is not None and code_content is None:
                resolved, err = _resolve_and_record_source(
                    item,
                    workspace=workspace,
                    cwd=cwd,
                    storage_path=storage_path,
                    bypass_validation=bypass_validation,
                    allow_binary=not has_transforms,
                    source_mutations=source_mutations,
                    raw_bytes_cache=raw_bytes_cache,
                )
                if err:
                    if multi_file_mode:
                        return _create_error_response(err, file_index=file_idx)
                    return err
                assert resolved is not None
                pre_resolved_sources[file_idx] = resolved
            if has_transforms:
                prepared, prep_err = _prepare_patch_item_sources(
                    item,
                    workspace=workspace,
                    cwd=cwd,
                    storage_path=storage_path,
                    bypass_validation=bypass_validation,
                    source_mutations=source_mutations,
                    resolve_top_source=False,
                    raw_bytes_cache=raw_bytes_cache,
                )
                if prep_err:
                    if multi_file_mode:
                        return _create_error_response(prep_err, file_index=file_idx)
                    return prep_err
                pre_prepared_items[file_idx] = prepared
        elif action == "patch":
            prepared_item, prep_err = _prepare_patch_item_sources(
                item,
                workspace=workspace,
                cwd=cwd,
                storage_path=storage_path,
                bypass_validation=bypass_validation,
                source_mutations=source_mutations,
                resolve_top_source=True,
                raw_bytes_cache=raw_bytes_cache,
            )
            if prep_err:
                if multi_file_mode:
                    return _create_error_response(prep_err, file_index=file_idx)
                return prep_err
            pre_prepared_items[file_idx] = prepared_item

        after_count = sum(len(v) for v in source_mutations.values())
        if after_count > before_count:
            mutating_consumer_indices.add(file_idx)

    val_err = validate_source_mutations(source_mutations, file_items, resolved_paths)
    if val_err:
        return _create_error_response(val_err, target_file=val_err.get("target_file"))

    cut_mutations_by_norm: dict[str, list[ResolvedSource]] = {
        os.path.normcase(str(src_path)): muts
        for src_path, muts in source_mutations.items()
        if muts and muts[0].source_action == "patch"
    }

    # Phase 2: Execute each file item using pre-resolved handoff and coalesced cut_source slices
    batch_pairs = list(zip(file_items, resolved_paths))
    cache_lock = threading.Lock() if len(file_items) > 1 else None
    cancel_event = get_current_cancel_event()
    outcomes = run_batch_items(
        batch_pairs,
        lambda idx, pair: _process_batch_item(
            idx,
            pair[0],
            pair[1],
            cwd=cwd,
            workspace=workspace,
            storage_path=storage_path,
            bypass_validation=bypass_validation,
            multi_file_mode=multi_file_mode,
            source_mutations=source_mutations,
            raw_bytes_cache=raw_bytes_cache,
            pre_resolved_sources=pre_resolved_sources,
            pre_prepared_items=pre_prepared_items,
            mutating_consumer_indices=mutating_consumer_indices,
            cut_mutations_by_norm=cut_mutations_by_norm,
            cache_lock=cache_lock,
        ),
        cancel_event=cancel_event,
    )

    if is_current_op_cancelled():
        return _create_error_response("Operation cancelled after timeout.")

    errors = [outcome for outcome in outcomes if isinstance(outcome, BatchError)]
    if errors:
        return min(errors, key=lambda err_outcome: err_outcome.file_index).error_response

    for outcome in outcomes:
        if isinstance(outcome, BatchSkipped):
            skipped_files.append(outcome.entry)
        else:
            assert isinstance(outcome, BatchProcessed)
            pf = outcome.entry
            processed_files.append(pf)
            target_path = pf["target_path"]
            tf = pf["target_file"]
            modifications[target_path] = pf["patched_content"]
            original_contents[str(target_path)] = pf["file_content"]
            original_contents[tf] = pf["file_content"]

    if not processed_files:
        return _create_error_response(
            f"Error: Pattern matched 0 of {len(skipped_files)} targeted file(s); all files skipped.",
            skipped_files=skipped_files,
        )

    workspace_root = resolve_transaction_root(cwd)
    transaction = FileTransaction(workspace_root)
    for pf in processed_files:
        transaction.register_file(pf["target_path"], original_bytes=pf["original_bytes"])

    src_conflict = _append_source_mutations(
        source_mutations=source_mutations,
        target_paths_norm={os.path.normcase(str(pf["target_path"])) for pf in processed_files},
        transaction=transaction,
        original_contents=original_contents,
        modifications=modifications,
        processed_files=processed_files,
        cwd=cwd,
        storage_path=storage_path,
        bypass_validation=bypass_validation,
    )
    if src_conflict:
        return src_conflict

    return execute_file_plan(
        processed_files=processed_files,
        transaction=transaction,
        original_contents=original_contents,
        modifications=modifications,
        dry_run=dry_run,
        multi_file_mode=multi_file_mode,
        skipped_files=skipped_files,
    )


def write_file(
    target_file: Optional[str] = None,
    code_content: Optional[str] = None,
    allow_overwrite: bool = False,
    dry_run: bool = False,
    source_file: Optional[str] = None,
    source_start_line: Optional[int] = None,
    source_end_line: Optional[int] = None,
    source_symbol: Optional[str] = None,
    source_start_anchor: Optional[str] = None,
    source_end_anchor: Optional[str] = None,
    delete_source: bool = False,
    cut_source: bool = False,
    content: Optional[str] = None,
    path: Optional[str] = None,
    overwrite: Optional[bool] = None,
    files: Optional[list[dict]] = None,
    **kwargs,
) -> dict:
    """Create or overwrite a file from code_content or a source_file copy/slice with validation, or batch write multiple files via files[]."""
    if files is not None:
        normalized_files: list[dict[str, Any]] = []
        for file_idx, raw_f in enumerate(files):
            if not isinstance(raw_f, dict):
                return _create_error_response(
                    "Error: Each entry in 'files' must be an object.",
                    file_index=file_idx,
                )
            item_copy = dict(raw_f)
            item_copy.setdefault("action", "write")
            if item_copy.get("target_file") is None:
                item_copy["target_file"] = item_copy.get("path") or item_copy.get("file_path")
            if item_copy.get("code_content") is None and item_copy.get("content") is not None:
                item_copy["code_content"] = item_copy.get("content")
            if "allow_overwrite" not in item_copy and "overwrite" in item_copy:
                item_copy["allow_overwrite"] = bool(item_copy["overwrite"])
            normalized_files.append(item_copy)
        return patch_file(files=normalized_files, dry_run=dry_run, **kwargs)

    if target_file is None:
        target_file = path or kwargs.pop("file_path", None)
    if not target_file:
        return _create_error_response("Error: Either 'target_file' (or 'path') or 'files' must be provided.")

    if code_content is None and content is not None:
        code_content = content

    if overwrite is not None:
        allow_overwrite = allow_overwrite or bool(overwrite)

    storage_path = kwargs.get("storage_path")
    bypass_validation = bool(kwargs.get("bypass_validation", False))
    try:
        cwd = Path.cwd().resolve()
        workspace = Workspace(cwd, storage_path)
        target_path = workspace.resolve_safe_path(target_file)
        norm_tf = os.path.normpath(target_file)
    except ValueError as e:
        return _handle_patch_file_value_error(e, target_file)

    item: dict[str, Any] = {
        "target_file": norm_tf,
        "code_content": code_content,
        "allow_overwrite": allow_overwrite,
        "source_file": source_file,
        "source_start_line": source_start_line,
        "source_end_line": source_end_line,
        "source_symbol": source_symbol,
        "source_start_anchor": source_start_anchor,
        "source_end_anchor": source_end_anchor,
        "delete_source": delete_source,
        "cut_source": cut_source,
        **kwargs,
    }

    source_mutations: dict[Path, list[ResolvedSource]] = {}
    raw_bytes_cache: dict[str, Optional[bytes]] = {}
    pf, err = _execute_write_item(
        item=item,
        target_path=target_path,
        target_file=norm_tf,
        cwd=cwd,
        workspace=workspace,
        storage_path=storage_path,
        bypass_validation=bypass_validation,
        source_mutations=source_mutations,
        raw_bytes_cache=raw_bytes_cache,
    )
    if err:
        return err
    assert pf is not None

    val_err = validate_source_mutations(source_mutations, [{"action": "write", **item}], [target_path])
    if val_err:
        return _create_error_response(val_err, target_file=val_err.get("target_file"))

    transaction = FileTransaction(resolve_transaction_root(cwd))
    transaction.register_file(target_path, original_bytes=pf["original_bytes"])

    original_contents: dict[str, Union[str, bytes]] = {
        str(target_path): pf["file_content"],
        norm_tf: pf["file_content"],
    }
    modifications: dict[Path, Optional[Union[str, bytes]]] = {target_path: pf["patched_content"]}
    processed_files = [pf]

    src_conflict = _append_source_mutations(
        source_mutations=source_mutations,
        target_paths_norm={os.path.normcase(str(target_path))},
        transaction=transaction,
        original_contents=original_contents,
        modifications=modifications,
        processed_files=processed_files,
        cwd=cwd,
        storage_path=storage_path,
        bypass_validation=bypass_validation,
    )
    if src_conflict:
        return src_conflict

    return execute_file_plan(
        processed_files=processed_files,
        transaction=transaction,
        original_contents=original_contents,
        modifications=modifications,
        dry_run=dry_run,
        multi_file_mode=False,
    )
