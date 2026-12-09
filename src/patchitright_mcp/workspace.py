import functools
import os
from pathlib import Path
from typing import Optional


@functools.lru_cache(maxsize=256)
def _cached_resolve_allowed_base_dir(cwd_str: str, target_file_norm: str, storage_path: Optional[str] = None) -> str:
    """Module-level LRU cached helper returning the workspace cwd string.

    ``storage_path`` is retained strictly for Python caller compatibility and
    is ignored now that symbol resolution runs on-demand without an index DB.
    """
    _ = (target_file_norm, storage_path)
    return cwd_str


def clear_workspace_cache() -> None:
    """Clear the workspace base directory LRU cache."""
    _cached_resolve_allowed_base_dir.cache_clear()


class Workspace:
    """Manages path safe-resolution, context mismatch checks, and root directory discovery."""

    def __init__(self, cwd: Path, storage_path: Optional[str] = None):
        self.cwd = cwd.resolve()
        self.storage_path = storage_path

    @property
    def base_dir(self) -> Path:
        return self.cwd

    def resolve_allowed_base_dir(self, target_file: str) -> Path:
        """Resolve the allowed base directory locally to ``self.cwd`` (LRU cached)."""
        cwd_str = str(self.cwd)
        tf_clean = target_file.replace("\\", "/") if os.sep != "\\" else target_file
        tf_norm = os.path.normpath(tf_clean)
        resolved_str = _cached_resolve_allowed_base_dir(cwd_str, tf_norm, self.storage_path)
        return Path(resolved_str)

    def resolve_safe_path(self, target_file: str) -> Path:
        """Resolve the target path and check context mismatch constraint for relative paths."""
        # Validate input to prevent path traversal vulnerability (pythonsecurity:S2083)
        if ".." in target_file or "/../" in target_file or "\\..\\" in target_file:
            raise ValueError("fatal_context_mismatch")

        tf_clean = target_file.replace("\\", "/") if os.sep != "\\" else target_file
        base_dir = self.resolve_allowed_base_dir(tf_clean)
        
        # Resolve all symlinks and directory traversal sequences first to get the canonical path
        resolved_path = Path(os.path.realpath(os.path.join(base_dir, tf_clean)))

        # Guard relative paths from escaping the active workspace
        if not os.path.isabs(tf_clean):
            try:
                # Windows path case-insensitivity relative-to checks can be touchy.
                # Use normcase to compare normalized path structures.
                resolved_norm = Path(os.path.normcase(str(resolved_path)))
                base_norm = Path(os.path.normcase(str(base_dir)))
                resolved_norm.relative_to(base_norm)
            except ValueError:
                # Fallback checking string-based starts
                base_str = str(base_dir) + os.sep
                res_str = str(resolved_path)
                if not res_str.startswith(base_str) and res_str != str(base_dir):
                    raise ValueError("fatal_context_mismatch")
        return resolved_path

    def find_workspace_root(self, path: Path) -> Path:
        """Walk up to locate a project root using common anchor files, never escaping above self.cwd."""
        current = path.resolve()
        if current.is_file() or not current.exists():
            current = current.parent
        if current == self.cwd:
            return current
        anchors = {".git", ".gitignore", "pyproject.toml", "package.json", "go.mod", "cargo.toml", ".patchitRIGHT"}
        search_parents = [current]
        for p in current.parents:
            if p == self.cwd or p == p.parent:
                search_parents.append(p)
                break
            if p.name.lower() in ("temp", "tmp", "users") or p == Path.home():
                break
            search_parents.append(p)
        for parent in search_parents:
            if any((parent / anchor).exists() for anchor in anchors):
                return parent
        return current


def resolve_transaction_root(cwd: Optional[Path] = None) -> Path:
    """Resolve the canonical workspace root anchored to cwd without escaping above cwd."""
    return (cwd or Path.cwd()).resolve()
