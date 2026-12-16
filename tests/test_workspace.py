"""Unit tests for Workspace LRU caching and path resolution safety."""
from pathlib import Path
import pytest
from patchitright_mcp.workspace import (
    Workspace,
    _cached_resolve_allowed_base_dir,
    clear_workspace_cache,
    find_relative_path_arguments,
    has_traversal_segment,
)


@pytest.fixture(autouse=True)
def setup_teardown_workspace_cache():
    clear_workspace_cache()
    yield
    clear_workspace_cache()


def test_allowed_base_dir_cache_hit_and_eviction(tmp_path):
    ws = Workspace(cwd=tmp_path)
    target = "test_file.py"

    # Initial call populates cache
    info0 = _cached_resolve_allowed_base_dir.cache_info()
    res1 = ws.resolve_allowed_base_dir(target)
    info1 = _cached_resolve_allowed_base_dir.cache_info()

    assert res1 == tmp_path
    assert info1.hits == info0.hits
    assert info1.misses == info0.misses + 1

    # Second call hits cache
    res2 = ws.resolve_allowed_base_dir(target)
    info2 = _cached_resolve_allowed_base_dir.cache_info()

    assert res2 == tmp_path
    assert info2.hits == info1.hits + 1
    assert info2.misses == info1.misses


def test_allowed_base_dir_ignores_storage_path_and_returns_cwd(tmp_path):
    ignored_db = tmp_path / "ignored_index"
    ignored_db.mkdir()

    ws = Workspace(cwd=tmp_path, storage_path=str(ignored_db))
    assert ws.base_dir == tmp_path.resolve()

    res1 = ws.resolve_allowed_base_dir("src/main.py")
    assert res1 == tmp_path.resolve()

    # Verify second call hits cache
    info1 = _cached_resolve_allowed_base_dir.cache_info()
    res2 = ws.resolve_allowed_base_dir("src/main.py")
    info2 = _cached_resolve_allowed_base_dir.cache_info()
    assert res2 == tmp_path.resolve()
    assert info2.hits == info1.hits + 1


def test_clear_workspace_cache(tmp_path):
    ws = Workspace(cwd=tmp_path)
    ws.resolve_allowed_base_dir("sample.py")
    assert _cached_resolve_allowed_base_dir.cache_info().currsize > 0

    clear_workspace_cache()
    assert _cached_resolve_allowed_base_dir.cache_info().currsize == 0

    # Post-clear call causes a new cache miss and repopulates cache
    info_before = _cached_resolve_allowed_base_dir.cache_info()
    ws.resolve_allowed_base_dir("sample.py")
    info_after = _cached_resolve_allowed_base_dir.cache_info()

    assert info_after.misses == info_before.misses + 1
    assert info_after.currsize == 1


@pytest.mark.parametrize(
    "sample",
    [
        "..",
        "../outside.py",
        "..\\outside.py",
        "/workspace/sub/../secret.txt",
        "/workspace/sub\\..\\secret.txt",
        "C:/workspace/sub/../secret.txt",
        "C:\\workspace\\sub\\..\\secret.txt",
        "C:..",
        "C:..\\secret.txt",
        "\\\\?\\C:\\a\\..\\b.py",
        "\\\\server\\share\\..\\secret.py",
        "//../share/file.py",
        "\\\\..\\share\\file.py",
        "/a/b/..",
        "  ../spaced.py  ",
        Path("/workspace/sub/../secret.txt"),
    ],
)
def test_has_traversal_segment_detects_parent_segments(sample):
    assert has_traversal_segment(sample) is True


@pytest.mark.parametrize(
    "sample",
    [
        "foo..bar.ts",
        "D:/repo/foo..bar.ts",
        "/repo/foo..bar.ts",
        "/repo/dir..v2/app.py",
        "/repo/..hidden/file.py",
        "/repo/hidden../file.py",
        "/repo/file...ts",
        "/repo/.../file.ts",
        "\\\\?\\C:\\repo\\foo..bar.ts",
        "\\\\server\\share\\foo..bar.ts",
        "/tmp/foo:bar/a..b.py",
        "",
        "   ",
        Path("/repo/foo..bar.ts"),
        None,
        123,
    ],
)
def test_has_traversal_segment_allows_consecutive_dots_in_names(sample):
    assert has_traversal_segment(sample) is False


def test_resolve_safe_path_and_relative_check_allow_consecutive_dot_names(tmp_path):
    ws = Workspace(cwd=tmp_path)

    dot_file = tmp_path / "foo..bar.ts"
    dot_dir_file = tmp_path / "dir..v2" / "..hidden" / "file...ts"
    dot_dir_file.parent.mkdir(parents=True)
    dot_file.write_text("export const x = 1;\n", encoding="utf-8")
    dot_dir_file.write_text("export const y = 2;\n", encoding="utf-8")

    assert ws.resolve_safe_path(str(dot_file)) == dot_file.resolve()
    assert ws.resolve_safe_path(str(dot_dir_file)) == dot_dir_file.resolve()

    # Relative path containing consecutive dots is reported as relative, not traversal
    assert find_relative_path_arguments({"target_file": "foo..bar.ts"}) == [
        ("target_file", "foo..bar.ts")
    ]
    with pytest.raises(ValueError, match="absolute_path_required"):
        ws.resolve_safe_path("foo..bar.ts")

    # Actual mid-path traversal inside an absolute path is rejected
    mid_traversal = f"{tmp_path}/sub/../foo..bar.ts"
    with pytest.raises(ValueError, match="fatal_context_mismatch"):
        ws.resolve_safe_path(mid_traversal)
