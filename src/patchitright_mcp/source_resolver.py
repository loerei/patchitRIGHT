"""Source file reading, partial line/symbol slicing, anchor verification, and cut/move helpers."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Union

from .line_matcher import _resolve_ast_boundaries
from .transaction import read_file_snapshot
from .workspace import Workspace


@dataclass
class ResolvedSource:
    """Result of resolving and optionally slicing content from source_file."""

    source_file: str
    source_path: Path
    content: Union[str, bytes]
    original_content: Union[str, bytes]
    is_sliced: bool
    is_binary: bool
    original_bytes: Optional[bytes] = None
    start_line: Optional[int] = None
    end_line: Optional[int] = None
    start_anchor: Optional[str] = None
    end_anchor: Optional[str] = None
    source_modified_content: Optional[str] = None
    source_action: Optional[str] = None
    warnings: list[str] = field(default_factory=list)
    suggestion: str = ""


def build_cut_source_replacements(slices: list[ResolvedSource]) -> list[dict[str, Any]]:
    """Convert cut_source ResolvedSource slices into patch_applier replacement dicts."""
    replacements: list[dict[str, Any]] = []
    for s in slices:
        entry: dict[str, Any] = {
            "start_line": s.start_line,
            "end_line": s.end_line,
            "replace_content": "",
            "line_filter": s.start_line,
        }
        if s.start_anchor is not None:
            entry["start_anchor"] = s.start_anchor
        if s.end_anchor is not None:
            entry["end_anchor"] = s.end_anchor
        replacements.append(entry)
    return replacements


_SINGLE_OP_PRIMARY_KEYS = (
    "search_content",
    "replace_content",
    "insert_line",
    "insert_content",
    "symbol_name",
)
_SINGLE_OP_MODIFIER_KEYS = (
    "symbol_scope",
    "start_line",
    "end_line",
    "start_anchor",
    "end_anchor",
    "line_filter",
    "allow_multiple",
    "expected_occurrences",
    "auto_indent",
    "did_you_mean",
)


def validate_source_mutations(
    source_mutations: dict[Path, list[ResolvedSource]],
    file_items: list[dict[str, Any]],
    resolved_paths: list[Path],
) -> Optional[dict]:
    """Validate delete_source exclusivity, cut_source non-overlap, and target compatibility."""
    target_map: dict[str, list[dict[str, Any]]] = {}
    for item, target_path in zip(file_items, resolved_paths):
        norm_target = os.path.normcase(str(target_path))
        target_map.setdefault(norm_target, []).append(item)

    for source_path, mutations in source_mutations.items():
        if not mutations:
            continue
        norm_src = os.path.normcase(str(source_path))
        src_label = mutations[0].source_file
        target_items = target_map.get(norm_src, [])

        has_delete = any(m.source_action == "delete" for m in mutations)
        if has_delete:
            if len(mutations) > 1:
                return {
                    "error": f"Error: Multiple conflicting cut_source/delete_source operations target '{src_label}'.",
                    "target_file": src_label,
                }
            if target_items:
                return {
                    "error": f"Error: Source file '{src_label}' cannot also be a target_file when delete_source is enabled.",
                    "target_file": src_label,
                }
            continue

        sorted_cuts = sorted(mutations, key=lambda m: (m.start_line or 0, m.end_line or 0))
        for prev, nxt in zip(sorted_cuts, sorted_cuts[1:]):
            if prev.end_line is None or nxt.start_line is None or prev.end_line >= nxt.start_line:
                return {
                    "error": (
                        f"Error: Overlapping cut_source slices on '{src_label}' "
                        f"(lines {prev.start_line}-{prev.end_line} and {nxt.start_line}-{nxt.end_line})."
                    ),
                    "target_file": src_label,
                }

        for t_item in target_items:
            action = t_item.get("action", "patch")
            if action in ("write", "delete"):
                return {
                    "error": f"Error: Source file '{src_label}' cannot combine cut_source with action='{action}'.",
                    "target_file": src_label,
                }
            if t_item.get("patch_content") is not None:
                return {
                    "error": f"Error: Source file '{src_label}' cannot combine cut_source with 'patch_content'.",
                    "target_file": src_label,
                }

    return None


def merge_patch_item_with_cuts(
    item: dict[str, Any],
    cut_replacements: list[dict[str, Any]],
) -> dict[str, Any]:
    """Coalesce cut_source deletions into an action='patch' item without leaking top-level modifiers."""
    merged = dict(item)
    if merged.get("replacements") is None:
        first_op: dict[str, Any] = {}
        for key in (*_SINGLE_OP_PRIMARY_KEYS, *_SINGLE_OP_MODIFIER_KEYS):
            val = merged.pop(key, None)
            if val is not None:
                first_op[key] = val
        merged["replacements"] = ([first_op] if first_op else []) + list(cut_replacements)
    else:
        merged["replacements"] = list(merged["replacements"]) + list(cut_replacements)
    merged["skip_unmatched"] = False
    return merged


def resolve_source_slice(
    workspace: Workspace,
    cwd: Path,
    source_file: str,
    source_start_line: Optional[int] = None,
    source_end_line: Optional[int] = None,
    source_symbol: Optional[str] = None,
    source_start_anchor: Optional[str] = None,
    source_end_anchor: Optional[str] = None,
    delete_source: bool = False,
    cut_source: bool = False,
    allow_binary: bool = False,
    storage_path: Optional[str] = None,
    bypass_validation: bool = False,
    raw_bytes_cache: Optional[dict[str, Optional[bytes]]] = None,
) -> tuple[Optional[ResolvedSource], Optional[dict]]:
    """Load source_file and optionally extract a guarded line range or AST symbol slice."""
    norm_source = os.path.normpath(source_file)
    try:
        source_path = workspace.resolve_safe_path(norm_source)
    except ValueError as err:
        from .diagnostics import _handle_patch_file_value_error
        return None, _handle_patch_file_value_error(err, norm_source)

    if not source_path.exists():
        return None, {"error": f"Source file not found at {source_path}.", "target_file": norm_source}
    if source_path.is_dir():
        return None, {"error": f"Source path '{norm_source}' is a directory, not a file.", "target_file": norm_source}

    if delete_source and cut_source:
        return None, {"error": "Error: Cannot combine 'delete_source=true' with 'cut_source=true'."}

    has_line_bounds = source_start_line is not None or source_end_line is not None
    has_symbol = bool(source_symbol)
    if has_line_bounds and has_symbol:
        return None, {"error": "Error: Cannot combine 'source_symbol' with 'source_start_line' or 'source_end_line'."}

    if has_line_bounds and (source_start_line is None or source_end_line is None):
        return None, {"error": "Error: Both 'source_start_line' and 'source_end_line' must be provided together."}

    is_sliced = has_line_bounds or has_symbol
    if not is_sliced and (source_start_anchor is not None or source_end_anchor is not None):
        return None, {
            "error": "Error: 'source_start_anchor' and 'source_end_anchor' require 'source_start_line'/'source_end_line' or 'source_symbol'."
        }

    if delete_source and is_sliced:
        return None, {
            "error": (
                "Error: Cannot use 'delete_source=true' with a partial slice. "
                "Use 'cut_source=true' to remove only the extracted slice, or omit slice parameters to move the whole file."
            )
        }
    if cut_source and not is_sliced:
        return None, {
            "error": (
                "Error: Cannot use 'cut_source=true' without a slice ('source_start_line'/'source_end_line' or 'source_symbol'). "
                "Use 'delete_source=true' to move/delete the entire source file."
            )
        }

    snapshot, read_err = read_file_snapshot(
        source_path,
        allow_binary=(allow_binary and not is_sliced),
        raw_bytes_cache=raw_bytes_cache,
    )
    if read_err:
        return None, {"error": f"Failed to read source_file '{norm_source}': {read_err['error']}"}
    assert snapshot is not None
    if not snapshot.exists:
        return None, {"error": f"Source file not found at {source_path}.", "target_file": norm_source}

    if snapshot.is_binary:
        if not allow_binary or is_sliced or cut_source:
            return None, {"error": f"Error: Cannot read or slice binary source_file '{norm_source}' as text."}
        return ResolvedSource(
            source_file=norm_source,
            source_path=source_path,
            content=snapshot.content,
            original_content=snapshot.content,
            is_sliced=False,
            is_binary=True,
            original_bytes=snapshot.raw_bytes,
            source_modified_content=None,
            source_action="delete" if delete_source else None,
        ), None

    assert isinstance(snapshot.content, str)
    decoded_text = snapshot.content
    is_crlf = "\r\n" in decoded_text
    norm_text = decoded_text.replace("\r\n", "\n").replace("\r", "")

    if not is_sliced:
        return ResolvedSource(
            source_file=norm_source,
            source_path=source_path,
            content=decoded_text,
            original_content=decoded_text,
            is_sliced=False,
            is_binary=False,
            original_bytes=snapshot.raw_bytes,
            source_modified_content=None,
            source_action="delete" if delete_source else None,
        ), None

    lines = norm_text.split("\n")
    total_lines = len(lines)

    if has_symbol:
        assert source_symbol is not None
        sym_start, sym_end, sym_err, _ = _resolve_ast_boundaries(
            cwd=cwd,
            target_path=source_path,
            symbol_name=source_symbol,
            storage_path=storage_path,
            start_line=None,
            end_line=None,
            symbol_scope="full",
            file_content=norm_text,
        )
        if sym_err:
            return None, sym_err
        assert sym_start is not None and sym_end is not None
        start_l, end_l = sym_start, sym_end
    else:
        assert source_start_line is not None and source_end_line is not None
        start_l, end_l = source_start_line, source_end_line

    if start_l < 1 or end_l < start_l:
        return None, {"error": f"Error: Invalid source line range {start_l}-{end_l} in '{norm_source}'."}
    if end_l > total_lines:
        return None, {
            "error": f"Error: Source line range {start_l}-{end_l} exceeds total lines ({total_lines}) in '{norm_source}'."
        }

    start_line_text = lines[start_l - 1]
    end_line_text = lines[end_l - 1]
    if source_start_anchor is not None and source_start_anchor not in start_line_text:
        return None, {
            "error": (
                f"Error: source_start_anchor mismatch at line {start_l} of '{norm_source}'. "
                f"Expected '{source_start_anchor}', found: {start_line_text!r}"
            )
        }
    if source_end_anchor is not None and source_end_anchor not in end_line_text:
        return None, {
            "error": (
                f"Error: source_end_anchor mismatch at line {end_l} of '{norm_source}'. "
                f"Expected '{source_end_anchor}', found: {end_line_text!r}"
            )
        }

    extracted = "\n".join(lines[start_l - 1 : end_l])
    if is_crlf:
        extracted = extracted.replace("\n", "\r\n")

    return ResolvedSource(
        source_file=norm_source,
        source_path=source_path,
        content=extracted,
        original_content=decoded_text,
        is_sliced=True,
        is_binary=False,
        original_bytes=snapshot.raw_bytes,
        start_line=start_l,
        end_line=end_l,
        start_anchor=source_start_anchor,
        end_anchor=source_end_anchor,
        source_modified_content=None,
        source_action="patch" if cut_source else None,
        warnings=[],
        suggestion="",
    ), None
