---
bump: patch
---

- Fix naive `".."` substring checks in `workspace.py` and `transaction.py` by centralizing cross-platform path-segment traversal detection (`has_traversal_segment`) so valid filenames containing consecutive dots (such as `foo..bar.ts` and `dir..v2/`) work across `patch_file`, `write_file`, `target_glob`, `source_file`, and transaction recovery.
- Validate raw paths before `os.path.normpath` and `Path.resolve()` in `patch_file.py`, `source_resolver.py`, and `transaction.py` so mid-path parent-traversal sequences (`sub/../`) are consistently rejected.
