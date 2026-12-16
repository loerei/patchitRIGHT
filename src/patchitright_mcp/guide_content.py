"""Markdown documentation and guidance content for patchitRIGHT."""

from __future__ import annotations


def generate_patchitright_guide(version: str, file_type: str | list[str] = "general") -> str:
    """Return the markdown guide for patchitright-mcp."""
    base_guide = f"""## patchitright-mcp (v{version})

## Guides

1. **Always pass absolute paths**: Every `target_file`, `path`, `target_files[]`, `source_file`, `target_glob`, and `files[]` path MUST be absolute (e.g. `D:/repo/src/user.ts` or `/repo/src/user.ts`). Relative paths are rejected with a `run_id` for `retry_run_id`.
2. Use `patch_file` for localized edits to existing files and `write_file` to create, copy/move/slice (`source_file`), or intentionally overwrite files. Both validate syntax before writing.
3. Insert code at line: `insert_line` inserts directly **ABOVE** line N (`1` = top of file, `-1` = EOF).
4. If file context is stale or missing (unread file or truncated context), re-read `target_file` before patching.
5. `did_you_mean=true` applies fuzzy matching when similarity >= 80%; if triggered, re-read `target_file` to verify exact state.
6. **Retry failed calls without resending payloads**: Every failed `patch_file` or `write_file` call returns `run_id` (plus 0-based `file_index` / `replacement_index` on batch or multi-hunk errors). Pass `"retry_run_id": "<run_id>"` with only changed fields, `null` to clear a stashed field, or 0-based `"index"` inside `files` / `replacements`.

## Parameters

| Task | Key Arguments |
| :--- | :--- |
| **Single patch** | `search_content`, `replace_content` |
| **Multiple patches in one file** | `replacements: [{{ search_content, replace_content }}, ...]` |
| **Broadcast across files** | `target_files` / `target_glob`, shared edit fields, optional `skip_unmatched=true` |
| **Mixed atomic batch** | `files: [{{ target_file, action="patch"|"write"|"delete", ... }}]` (inherits top-level defaults) |
| **Assert exact match count** | `expected_occurrences: N` (`>= 1`) |
| **Guarded line-range replace/delete** | `start_line`, `end_line`, `replace_content` (`""` removes lines) + `start_anchor`/`end_anchor`/`line_filter` |
| **Insert code at line N** | `insert_line` (`1`=top, `-1`=EOF), `insert_content` (or `source_file` slice) |
| **Edit function / class body** | `symbol_name`, `symbol_scope="body"`, `replace_content` |
| **Edit entire symbol** | `symbol_name`, `symbol_scope="full"`, `replace_content` (or `source_file` slice) |
| **Copy / extract slice / move** | `write_file(target_file, source_file, source_start_line/source_end_line or source_symbol, cut_source/delete_source)` |
| **Fuzzy match for `search_content`** | `did_you_mean=true` |
| **Replace all occurrences** | `allow_multiple=true` |
| **Retry failed call (inherit payload)** | `retry_run_id`, plus changed fields (`null` clears; 0-based `index` in `files`/`replacements`) |

---

## Recipes

### 1. Multiple changes on one file, do this instead of multiple calls on the same file
```json
{{
  "target_file": "/repo/src/user.ts",
  "replacements": [
    {{ "search_content": "import {{ getA }} from './a.js';", "replace_content": "import {{ getA, getB }} from './a.js';" }},
    {{ "search_content": "export function run() {{\\n  return getA();\\n}}", "replace_content": "export function run() {{\\n  return getB();\\n}}" }}
  ]
}}
```

### 2. Search with symbol instead of `search_content`
```json
{{
  "target_file": "/repo/src/auth.ts",
  "symbol_name": "validateSession",
  "symbol_scope": "body",
  "replace_content": "  const session = await auth.get(id);\\n  if (!session) throw new Error('Unauthorized');\\n  return session.user;"
}}
```

### 3. Extract a line range or symbol into a new file (`write_file`) or replace into another file (`patch_file`)
```json
// Extract lines 74-420 of research.md into guard.ts without regenerating text:
{{
  "tool": "write_file",
  "target_file": "/repo/src/guard.ts",
  "source_file": "/repo/research.md",
  "source_start_line": 74,
  "source_end_line": 420,
  "source_start_anchor": "export function checkGuard"
}}
```

```json
// Replace old symbol in update.ts with lines 740-960 from research.md:
{{
  "tool": "patch_file",
  "target_file": "/repo/src/update.ts",
  "symbol_name": "updateRecord",
  "symbol_scope": "full",
  "source_file": "/repo/research.md",
  "source_start_line": 740,
  "source_end_line": 960
}}
```

### 4. Broadcast a change across many files with strict or opt-in skip
```json
{{
  "target_glob": "/repo/src/**/*.ts",
  "search_content": "legacyHelper(",
  "replace_content": "modernHelper(",
  "expected_occurrences": 1,
  "skip_unmatched": true
}}
```

### 5. Retry a failed batch call (override one hunk and clear a stashed constraint)
```json
{{
  "retry_run_id": "<run_id>",
  "line_filter": null,
  "files": [
    {{ "index": 1, "replacements": [{{ "index": 1, "search_content": "exact_line_from_error" }}] }}
  ]
}}
```
"""

    file_types = file_type if isinstance(file_type, list) else [file_type]

    for ft in file_types:
        if ft == "js_ts":
            base_guide += """
### JavaScript / TypeScript Clean-Code Guidelines
- **Native Imports**: MUST prefix built-in Node modules with `node:` (e.g., `node:fs`).
- **Null Safety**: MUST USE optional chaining (`item?.id`) over logical AND (`item && item.id`).
- **Equality**: MUST USE strict equality (`===` / `!==`). NEVER use loose equality (`==` / `!=`).
- **Lookups**: MUST USE `Set.has()` over `Array.includes()` for searching large collections.
- **Types**: NEVER use `any` in TypeScript unless explicitly migrating legacy code. MUST define interfaces/types.
- **Dead Code**: NEVER delete unused functions/methods without running reference/impact analysis. Dynamic callers (e.g., IPC events) may break.
"""
        elif ft == "html_css":
            base_guide += """
### HTML / CSS Accessibility & Standards Guidelines
- **A11y Labels**: MUST link every `<label>` to its input via matching `for` and `id` attributes.
- **A11y Media**: MUST include meaningful `alt` attributes on all `<img>` tags.
- **Semantic Tags**: NEVER use empty heading tags (e.g., `<h2></h2>`) for spacing.
- **Buttons**: MUST explicitly define `type="button"`, `type="submit"`, or `type="reset"` on `<button>` elements.
- **Word Break**: NEVER use deprecated `word-break: break-word`. MUST USE `overflow-wrap: break-word`.
"""
        elif ft == "python":
            base_guide += """
### Python Security Guidelines
- **File Handling**: MUST USE context managers (`with open(...) as f:`) for file operations. NEVER leave files manually unclosed.
- **Default Args**: NEVER use mutable default arguments (e.g., `def func(items=[])`). MUST USE `None` and initialize inside the function (`items = items or []`).
- **None Checks**: MUST USE `is` / `is not` when checking against `None` (e.g., `if x is None:`). NEVER use `== None`.
- **Path Security**: MUST validate user-controlled paths against the expected working directory before opening/writing to prevent directory traversal.
"""

    return base_guide
