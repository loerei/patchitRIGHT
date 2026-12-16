# patchitright MCP — Usage Instructions

## Path Handling

All path arguments (`target_file`, `path`, `target_files`, `source_file`, `target_glob`, and items inside `files[]`) **MUST be absolute paths** (drive-qualified on Windows, leading `/` on POSIX). Relative paths are rejected upfront with a concise error and a `run_id` so the caller can pass `retry_run_id` with absolute paths without resending file content.

Requiring absolute paths eliminates silent cross-repo writes when the MCP server's process `cwd` does not match the active IDE workspace.

### Examples

```
target_file: "D:/Projects/app/src/main.py"
target_glob: "D:/Projects/app/src/**/*.ts"
```

## Scope & Source-Slice Options

Use `start_line`/`end_line` or `symbol_name` to limit the search scope:

- `symbol_name` — resolves function/class boundaries on-demand via built-in AST parsing (no external index required)
- `start_line` / `end_line` — explicit line range (1-indexed, inclusive). Can omit `search_content` only when guarded by `start_anchor`, `end_anchor`, or `line_filter` (`replace_content: ""` removes those lines cleanly).
- Omit both — entire file is the scope
- `source_file` — copy a whole file (`write_file`), extract a line range (`source_start_line`/`source_end_line` + optional `source_start_anchor`/`source_end_anchor`) or `source_symbol` into a new file (`write_file`) or as replacement/insertion text in `patch_file` / `replacements[]`. Add `delete_source: true` to move whole files, or `cut_source: true` to atomically cut the extracted slice out of `source_file`.

## Safety Checks & Broadcasts

- **Occurrence check**: by default, `search_content` must match exactly once in scope. Use `expected_occurrences: N` (`>= 1`) to assert an exact count, or `allow_multiple: true` to replace all occurrences.
- **Broadcast & Skip**: use `target_files` or `target_glob` to share edit fields across files; set `skip_unmatched: true` to skip non-matching files (still fails if 0 files match overall). Mixed `files[]` batches support `action: "patch" | "write" | "delete"`.
- **`line_filter` / `start_anchor` / `end_anchor`**: assert that the match starts at a specific line number (int), contains a substring (str), or matches explicit boundary anchors.
- **`file_filter`** / **`folder_filter`**: additional guards to ensure the target file is the intended one.

## Error: `fatal_context_mismatch`

Returned when a path contains parent-directory traversal (`..`). Fix: pass a canonical absolute path without `..` segments.
