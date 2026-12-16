---
bump: minor
---

- Optimize Python and JS/TS patching hot paths: linearize comment/string masking and JS/TS declaration extraction, add single-hunk Python fast-path and net-omission batching in `symbol_checker` and `patch_applier`, prune tree-sitter `body_parser` traversal with `ParsedTreeContext` single-parse reuse, and use `yaml.CSafeLoader` with validate-new-first across validators.
- Add bounded thread-safe `ToolLookupCache` for `biome`/`ruff` lookup, register `.jsonc`/`.json5` in `ValidationService` with a C-accelerated `json.loads` fast-path, and prevent `biome format` exit-code-0 stdout from leaking into lint warnings.
- Parallelize multi-file Phase 2 batch pre-processing and linting via a bounded `batch_runner` worker pool (`<= 8` workers) with cooperative timeout cancellation and thread-local tree-sitter parsers while keeping `FileTransaction` durability commits strictly sequential.
