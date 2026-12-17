# Changelog

All notable changes to `patchitright-mcp` are documented in this file.

## [0.4.0] - 2026-12-17

- Optimize Python and JS/TS patching hot paths: linearize comment/string masking and JS/TS declaration extraction, add single-hunk Python fast-path and net-omission batching in `symbol_checker` and `patch_applier`, prune tree-sitter `body_parser` traversal with `ParsedTreeContext` single-parse reuse, and use `yaml.CSafeLoader` with validate-new-first across validators.
- Add bounded thread-safe `ToolLookupCache` for `biome`/`ruff` lookup, register `.jsonc`/`.json5` in `ValidationService` with a C-accelerated `json.loads` fast-path, and prevent `biome format` exit-code-0 stdout from leaking into lint warnings.
- Parallelize multi-file Phase 2 batch pre-processing and linting via a bounded `batch_runner` worker pool (`<= 8` workers) with cooperative timeout cancellation and thread-local tree-sitter parsers while keeping `FileTransaction` durability commits strictly sequential.

## [0.3.1] - 2026-12-16

- Fix naive `".."` substring checks in `workspace.py` and `transaction.py` by centralizing cross-platform path-segment traversal detection (`has_traversal_segment`) so valid filenames containing consecutive dots (such as `foo..bar.ts` and `dir..v2/`) work across `patch_file`, `write_file`, `target_glob`, `source_file`, and transaction recovery.
- Validate raw paths before `os.path.normpath` and `Path.resolve()` in `patch_file.py`, `source_resolver.py`, and `transaction.py` so mid-path parent-traversal sequences (`sub/../`) are consistently rejected.

## [0.3.0] - 2026-12-16

- Require absolute paths across `patch_file`, `write_file`, `batch_patch_files`, and `target_glob`; reject relative and Windows drive-relative paths upfront with a stashed `run_id`.
- Attach a concise `retry_hint` alongside `run_id` on failed and timed-out retryable calls, conditionally including 0-based `index` guidance for `files` and `replacements` arrays.
- Update MCP tool schemas, `patchitright_guide`, and `instructions.md` to mandate absolute paths.
- Fall back to a per-user backup directory when the workspace `cwd` is unwritable.
- Add transactional multi-slice `cut_source` and same-file coalescing for monolith splitting.
