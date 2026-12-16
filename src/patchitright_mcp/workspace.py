import functools
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Optional, Union

_PATH_FIELD_NAMES: tuple[str, ...] = ("target_file", "path", "file_path", "source_file")


def is_absolute_path(path_str: str) -> bool:
    """Return True when path_str is a non-empty, truly absolute path."""
    if not isinstance(path_str, str):
        return False
    stripped = path_str.strip()
    if not stripped:
        return False
    return Path(stripped).is_absolute()


def has_traversal_segment(path: Union[str, os.PathLike[str]]) -> bool:
    """Return True when path contains a '..' parent-directory traversal segment."""
    if isinstance(path, os.PathLike):
        raw = os.fspath(path)
    elif isinstance(path, str):
        raw = path
    else:
        return False
    if not isinstance(raw, str):
        return False
    stripped = raw.strip()
    if not stripped:
        return False
    return (
        ".." in PurePosixPath(stripped.replace("\\", "/")).parts
        or ".." in PureWindowsPath(stripped).parts
    )


def format_relative_path_error(offenders: list[tuple[str, str]]) -> str:
    """Build a concise error message for one or more relative path arguments."""
    if len(offenders) == 1:
        field_name, raw_val = offenders[0]
        return f"Error: Absolute path required for '{field_name}' (got '{raw_val}'). Pass a full path."
    max_shown = 5
    shown = ", ".join(f"{field_name}='{raw_val}'" for field_name, raw_val in offenders[:max_shown])
    extra = f" (+{len(offenders) - max_shown} more)" if len(offenders) > max_shown else ""
    return f"Error: Absolute paths required ({shown}{extra}). Pass full paths."


def find_relative_path_arguments(
    arguments: dict[str, Any],
    *,
    include_patches: bool = False,
) -> list[tuple[str, str]]:
    """Collect (field_label, raw_value) pairs for any non-absolute path arguments."""
    offenders: list[tuple[str, str]] = []

    def _check(label: str, val: Any) -> None:
        if isinstance(val, str) and val.strip() and not has_traversal_segment(val) and not is_absolute_path(val):
            offenders.append((label, val))

    for key in (*_PATH_FIELD_NAMES, "target_glob"):
        _check(key, arguments.get(key))

    target_files = arguments.get("target_files")
    if isinstance(target_files, list):
        for idx, item in enumerate(target_files):
            _check(f"target_files[{idx}]", item)

    replacements = arguments.get("replacements")
    if isinstance(replacements, list):
        for idx, rep in enumerate(replacements):
            if isinstance(rep, dict):
                _check(f"replacements[{idx}].source_file", rep.get("source_file"))

    files = arguments.get("files")
    if isinstance(files, list):
        for idx, entry in enumerate(files):
            if not isinstance(entry, dict):
                continue
            for key in _PATH_FIELD_NAMES:
                _check(f"files[{idx}].{key}", entry.get(key))
            entry_reps = entry.get("replacements")
            if isinstance(entry_reps, list):
                for r_idx, rep in enumerate(entry_reps):
                    if isinstance(rep, dict):
                        _check(f"files[{idx}].replacements[{r_idx}].source_file", rep.get("source_file"))

    if include_patches:
        patches = arguments.get("patches")
        if isinstance(patches, list):
            for idx, patch_entry in enumerate(patches):
                if isinstance(patch_entry, dict):
                    for key in ("target_file", "path", "file_path"):
                        _check(f"patches[{idx}].{key}", patch_entry.get(key))

    return offenders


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
        """Resolve an absolute target path and reject relative paths or traversal sequences."""
        # Validate input to prevent path traversal vulnerability (pythonsecurity:S2083)
        if has_traversal_segment(target_file):
            raise ValueError("fatal_context_mismatch")

        if not is_absolute_path(target_file):
            raise ValueError(f"absolute_path_required:{target_file}")

        tf_clean = target_file.replace("\\", "/") if os.sep != "\\" else target_file
        return Path(os.path.realpath(tf_clean))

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
