"""MCP tool schema definitions and enrichment utilities for patchitRIGHT."""

from __future__ import annotations

import copy
from typing import Any

from mcp.types import Tool

_INDEX_PROP_DESC = "0-based item index for sparse retry_run_id overrides."


def _make_nullable_schema(prop: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of a JSON Schema property dict that also permits null (for retry_run_id field clearing)."""
    out = copy.deepcopy(prop)
    if "anyOf" in out:
        if not any(isinstance(b, dict) and b.get("type") == "null" for b in out["anyOf"]):
            out["anyOf"].append({"type": "null"})
        return out
    if "enum" in out:
        branch: dict[str, Any] = {"enum": out.pop("enum")}
        if "type" in out:
            branch["type"] = out.pop("type")
        out["anyOf"] = [branch, {"type": "null"}]
        return out
    prop_type = out.get("type")
    if isinstance(prop_type, str) and prop_type != "null":
        out["type"] = [prop_type, "null"]
    elif isinstance(prop_type, list) and "null" not in prop_type:
        out["type"] = [*prop_type, "null"]
    return out


def _make_nullable_properties(
    props: dict[str, Any],
    exclude: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Return a properties mapping where every non-excluded property accepts null."""
    return {
        k: (copy.deepcopy(v) if k in exclude else _make_nullable_schema(v))
        for k, v in props.items()
    }

_PATCH_SLICE_PROPERTIES: dict[str, Any] = {
    "source_file": {
        "type": "string",
        "description": "Absolute file path to read or slice instead of inline text.",
    },
    "source_start_line": {
        "type": "integer",
        "minimum": 1,
        "description": "1-indexed start line from source_file (requires source_end_line).",
    },
    "source_end_line": {
        "type": "integer",
        "minimum": 1,
        "description": "1-indexed inclusive end line from source_file (>= source_start_line).",
    },
    "source_symbol": {
        "type": "string",
        "description": "Symbol name in source_file to extract completely.",
    },
    "source_start_anchor": {
        "type": "string",
        "description": "Substring guard on first extracted line of source_file.",
    },
    "source_end_anchor": {
        "type": "string",
        "description": "Substring guard on last extracted line of source_file.",
    },
    "cut_source": {
        "type": "boolean",
        "default": False,
        "description": "Remove extracted slice from source_file atomically.",
    },
}

_WRITE_SLICE_PROPERTIES: dict[str, Any] = {
    **_PATCH_SLICE_PROPERTIES,
    "delete_source": {
        "type": "boolean",
        "default": False,
        "description": "Unlink source_file atomically on whole-file move.",
    },
}

_PATCH_OP_PROPERTIES: dict[str, Any] = {
    "search_content": {
        "type": "string",
        "description": "Exact block to match uniquely in scope unless allow_multiple=true or expected_occurrences > 1.",
    },
    "replace_content": {
        "type": "string",
        "description": "Replacement text ('' deletes match or guarded line range).",
    },
    "start_line": {
        "type": "integer",
        "minimum": 1,
        "description": "1-indexed start line of search scope or guarded range.",
    },
    "end_line": {
        "type": "integer",
        "minimum": 1,
        "description": "1-indexed inclusive end line (>= start_line).",
    },
    "start_anchor": {
        "type": "string",
        "description": "Substring guard on start_line (required with start_line/end_line when search_content omitted, unless end_anchor or line_filter given).",
    },
    "end_anchor": {
        "type": "string",
        "description": "Substring guard on end_line.",
    },
    "insert_line": {
        "type": "integer",
        "description": "1-indexed line to insert above (1=top of file, -1=append at EOF).",
    },
    "insert_content": {
        "type": "string",
        "description": "Text to insert at insert_line.",
    },
    "auto_indent": {
        "type": "boolean",
        "default": True,
        "description": "Match indentation of target line.",
    },
    "symbol_name": {
        "type": "string",
        "description": "Symbol name (function/class) resolved on-demand to scope or replace.",
    },
    "symbol_scope": {
        "type": "string",
        "enum": ["boundary", "full", "body"],
        "default": "boundary",
        "description": (
            "'boundary' scopes search_content; "
            "'full' replaces entire symbol incl. decorators/export/JSDoc (no search_content); "
            "'body' replaces body only (wrap arrow object returns in parens)."
        ),
    },
    "allow_multiple": {
        "type": "boolean",
        "description": "Replace all matches in scope.",
    },
    "expected_occurrences": {
        "type": "integer",
        "minimum": 1,
        "description": "Exact match count assertion.",
    },
    "line_filter": {
        "anyOf": [
            {"type": "string"},
            {"type": "integer"},
        ],
        "description": "Int asserts match starts at that line; string asserts scope contains substring.",
    },
}

_PATCH_OP_DEF: dict[str, Any] = {
    "type": "object",
    "properties": {
        "index": {
            "type": "integer",
            "minimum": 0,
            "description": _INDEX_PROP_DESC,
        },
        **_make_nullable_properties(_PATCH_OP_PROPERTIES),
    },
}

_FILE_LEVEL_EXTRAS: dict[str, Any] = {
    "patch_content": {
        "type": "string",
        "description": "Strict unified diff (Fuzz=0); mutually exclusive with search_content, replacements, and insert_line.",
    },
    "folder_filter": {
        "type": "string",
        "description": "Assert target file resides in this subdirectory.",
    },
    "file_filter": {
        "type": "string",
        "description": "Assert target file name contains this substring.",
    },
    "did_you_mean": {
        "type": "boolean",
        "default": False,
        "description": "Apply closest match when similarity >= 80%.",
    },
    "skip_unmatched": {
        "type": "boolean",
        "default": False,
        "description": "In multi-file mode, skip files with 0 matches.",
    },
    "replacements": {
        "type": "array",
        "items": {"$ref": "#/$defs/PatchOp"},
        "description": "Non-contiguous replacements applied bottom-up in one file.",
    },
}

_WRITE_CORE_PROPERTIES: dict[str, Any] = {
    "target_file": {
        "type": "string",
        "description": "Absolute target file path to create or overwrite (relative paths are rejected).",
    },
    "path": {
        "type": "string",
        "description": "Alias for target_file (absolute path required).",
    },
    "code_content": {
        "type": "string",
        "description": "Complete file content (required unless source_file or content is provided).",
    },
    "content": {
        "type": "string",
        "description": "Alias for code_content.",
    },
    "allow_overwrite": {
        "type": "boolean",
        "description": "Allow overwriting an existing file.",
        "default": False,
    },
    "overwrite": {
        "type": "boolean",
        "description": "Alias for allow_overwrite.",
        "default": False,
    },
    **copy.deepcopy(_WRITE_SLICE_PROPERTIES),
}

_WRITE_BATCH_ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "Accepts any top-level write_file property per file.",
    "properties": _make_nullable_properties(
        {
            "index": {
                "type": "integer",
                "minimum": 0,
                "description": _INDEX_PROP_DESC,
            },
            "target_file": {"type": "string", "description": "Absolute target file path."},
            "path": {"type": "string", "description": "Alias for target_file (absolute path required)."},
            "code_content": {"type": "string"},
            "content": {"type": "string"},
            "source_file": {"type": "string", "description": "Absolute source file path."},
            "allow_overwrite": {"type": "boolean", "default": False},
            "overwrite": {"type": "boolean", "default": False},
        },
        exclude=frozenset({"index"}),
    ),
    "anyOf": [
        {"required": ["target_file"]},
        {"required": ["path"]},
        {"required": ["index"]},
    ],
}

_PATCH_BATCH_ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "Accepts any top-level patch_file or write_file property per file; omitted fields inherit top-level defaults.",
    "allOf": [{"$ref": "#/$defs/PatchOp"}],
    "properties": _make_nullable_properties(
        {
            "index": {
                "type": "integer",
                "minimum": 0,
                "description": _INDEX_PROP_DESC,
            },
            "target_file": {"type": "string", "description": "Absolute target file path."},
            "path": {"type": "string", "description": "Alias for target_file (absolute path required)."},
            "action": {
                "type": "string",
                "enum": ["patch", "write", "delete"],
                "default": "patch",
            },
            "code_content": {"type": "string"},
            "content": {"type": "string"},
            "allow_overwrite": {"type": "boolean", "default": False},
            "overwrite": {"type": "boolean", "default": False},
            "replacements": {
                "type": "array",
                "items": {"$ref": "#/$defs/PatchOp"},
            },
        },
        exclude=frozenset({"index", "action"}),
    ),
    "anyOf": [
        {"required": ["target_file"]},
        {"required": ["path"]},
        {"required": ["index"]},
    ],
}


def _enrich_tool_schema(tool: Tool, expose_bypass: bool) -> Tool:
    """Return an enriched Tool instance without dropping non-schema model attributes."""
    props = dict(tool.inputSchema.get("properties", {}))
    if expose_bypass and tool.name in ("patch_file", "batch_patch_files", "write_file"):
        props["bypass_validation"] = {
            "type": "boolean",
            "description": "If True, bypasses syntax validation and linting checks. Use with caution.",
            "default": False,
        }
    props["set_timeout"] = {
        "type": "number",
        "description": "Optional timeout in seconds (-1 disables timeout).",
    }
    new_schema = dict(tool.inputSchema)
    new_schema["properties"] = props

    if hasattr(tool, "model_copy"):
        return tool.model_copy(update={"inputSchema": new_schema})

    new_tool = copy.copy(tool)
    new_tool.inputSchema = new_schema
    return new_tool


def get_tool_schemas(expose_bypass: bool = False, show_legacy: bool = False) -> list[Tool]:
    """List all available tools with enriched schemas."""
    patch_file_properties: dict[str, Any] = {
        "target_file": {
            "type": "string",
            "description": "Absolute target file path (relative paths are rejected).",
        },
        "target_files": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "description": "Absolute target file paths sharing top-level edit fields.",
        },
        "target_glob": {
            "type": "string",
            "description": "Absolute glob pattern (e.g. 'D:/repo/src/**/*.ts' or '/repo/src/**/*.ts') sharing top-level edit fields.",
        },
        **copy.deepcopy(_PATCH_OP_PROPERTIES),
        **copy.deepcopy(_PATCH_SLICE_PROPERTIES),
        **copy.deepcopy(_FILE_LEVEL_EXTRAS),
        "files": {
            "type": "array",
            "items": copy.deepcopy(_PATCH_BATCH_ITEM_SCHEMA),
            "description": "Per-file operations ('patch', 'write', or 'delete') executed in one atomic transaction.",
        },
        "retry_run_id": {
            "type": "string",
            "description": "run_id from a failed patch_file call to retry while sending only overridden fields (pass null to clear a field; use 0-based index in files/replacements).",
        },
    }

    write_file_properties: dict[str, Any] = {
        **copy.deepcopy(_WRITE_CORE_PROPERTIES),
        "files": {
            "type": "array",
            "items": copy.deepcopy(_WRITE_BATCH_ITEM_SCHEMA),
            "description": "Batch of file write/copy/slice operations executed in one atomic transaction.",
        },
        "retry_run_id": {
            "type": "string",
            "description": "run_id from a failed write_file call to retry while sending only overridden fields (pass null to clear a field; use 0-based index in files).",
        },
    }

    if show_legacy:
        patch_file_properties["dry_run"] = {
            "type": "boolean",
            "description": "Return unified diff preview without writing to disk.",
            "default": False,
        }
        write_file_properties["dry_run"] = {
            "type": "boolean",
            "description": "Validate and cache preview without writing to disk.",
            "default": False,
        }

    patch_file_properties = _make_nullable_properties(
        patch_file_properties,
        exclude=frozenset({"retry_run_id"}),
    )
    write_file_properties = _make_nullable_properties(
        write_file_properties,
        exclude=frozenset({"retry_run_id"}),
    )

    tools = [
        Tool(
            name="patch_file",
            description=(
                "Edit one file, broadcast across target_files/target_glob, or run mixed atomic patch/write/delete "
                "batches via 'files'. All file paths and globs MUST be absolute. Supports exact match, symbol_name, "
                "guarded line range, unified diff, expected_occurrences, and source_file slice payloads. "
                "On failure, pass returned run_id as retry_run_id with changed fields only."
            ),
            inputSchema={
                "type": "object",
                "$defs": {"PatchOp": copy.deepcopy(_PATCH_OP_DEF)},
                "properties": patch_file_properties,
                "anyOf": [
                    {"required": ["target_file"]},
                    {"required": ["target_files"]},
                    {"required": ["target_glob"]},
                    {"required": ["files"]},
                    {"required": ["retry_run_id"]},
                ],
            },
        ),
        Tool(
            name="write_file",
            description=(
                "Create or overwrite a file from 'code_content' ('content') or 'source_file' (whole-file copy/move with delete_source, "
                "line/symbol slice with cut_source, or binary copy), or create atomic batches of files via 'files'. "
                "All file paths MUST be absolute. For localized edits to existing code files, use patch_file instead. "
                "On failure, pass returned run_id as retry_run_id with changed fields only."
            ),
            inputSchema={
                "type": "object",
                "properties": write_file_properties,
                "anyOf": [
                    {"required": ["code_content"]},
                    {"required": ["content"]},
                    {"required": ["source_file"]},
                    {"required": ["files"]},
                    {"required": ["retry_run_id"]},
                ],
            },
        ),
        Tool(
            name="patchitright_guide",
            description=(
                "Return the patchitright-mcp usage guide, parameter quick-reference, and recipes. "
                "Specify file_type to include target language clean-code rules."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "file_type": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": ["general", "js_ts", "html_css", "python"],
                        },
                        "description": "Optional list of file/language types to retrieve clean-code style rules.",
                        "default": ["general"],
                    }
                },
            },
        ),
    ]

    if show_legacy:
        tools.append(
            Tool(
                name="apply_last_dry_run",
                description=(
                    "Apply changes cached by a prior dry_run=true call (patch_file or write_file). "
                    "Fails if expired (300 s TTL) or any involved file changed on disk."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "run_id": {
                            "type": "string",
                            "description": "run_id from the prior dry_run=true response.",
                        }
                    },
                    "required": ["run_id"],
                },
            )
        )
        tools.append(
            Tool(
                name="batch_patch_files",
                description=(
                    "Apply unified diffs to multiple files in one call. "
                    "All patches are validated before any file is written; if one fails, none are applied."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "patches": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "target_file": {
                                        "type": "string",
                                        "description": "Absolute target file path (relative paths are rejected). Forward slashes (/) recommended.",
                                    },
                                    "patch_content": {
                                        "type": "string",
                                        "description": "The exact Git-style Unified Diff hunk(s) to apply to this file.",
                                    },
                                },
                                "required": ["target_file", "patch_content"],
                            },
                            "description": "List of target files and their corresponding Unified Diffs.",
                        },
                        "dry_run": {
                            "type": "boolean",
                            "description": "If True, returns a unified diff preview of the changes without modifying the files. Defaults to False.",
                            "default": False,
                        },
                    },
                    "required": ["patches"],
                },
            )
        )

    return [_enrich_tool_schema(tool, expose_bypass) for tool in tools]
