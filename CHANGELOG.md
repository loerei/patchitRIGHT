# Changelog

All notable changes to `patchitright-mcp` are documented in this file.

## [0.3.0] - 2026-12-16

- Require absolute paths across `patch_file`, `write_file`, `batch_patch_files`, and `target_glob`; reject relative and Windows drive-relative paths upfront with a stashed `run_id`.
- Attach a concise `retry_hint` alongside `run_id` on failed and timed-out retryable calls, conditionally including 0-based `index` guidance for `files` and `replacements` arrays.
- Update MCP tool schemas, `patchitright_guide`, and `instructions.md` to mandate absolute paths.
- Fall back to a per-user backup directory when the workspace `cwd` is unwritable.
- Add transactional multi-slice `cut_source` and same-file coalescing for monolith splitting.
