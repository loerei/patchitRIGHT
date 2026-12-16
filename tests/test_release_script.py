"""Unit tests for scripts/release.py deterministic versioning, fragment validation, and changelog synthesis."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

import pytest

_SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "release.py"
_SPEC = importlib.util.spec_from_file_location("patchitright_release_script", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
release = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = release
_SPEC.loader.exec_module(release)


def _seed_repo(root: Path, version: str = "0.3.0") -> None:
    (root / "src" / "patchitright_mcp").mkdir(parents=True)
    (root / ".changes").mkdir()
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "patchitright-mcp"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    (root / "src" / "patchitright_mcp" / "__init__.py").write_text(
        f'__version__ = "{version}"\n',
        encoding="utf-8",
    )
    (root / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [0.3.0] - 2026-12-16\n\n- Initial release.\n",
        encoding="utf-8",
    )


def test_compute_next_version_precedence():
    assert release.compute_next_version("0.3.0", ["patch"]) == "0.3.1"
    assert release.compute_next_version("0.3.2", ["patch", "minor"]) == "0.4.0"
    assert release.compute_next_version("0.3.2", ["patch", "major", "minor"]) == "1.0.0"

    with pytest.raises(ValueError, match="Unsupported version format"):
        release.compute_next_version("invalid", ["patch"])


def test_parse_fragment_validation(tmp_path: Path):
    good = tmp_path / "good.md"
    good.write_text("---\nbump: minor\n---\nAdd new tool flag.\n", encoding="utf-8")
    frag = release.parse_fragment(good)
    assert frag.bump == "minor"
    assert frag.body == "Add new tool flag."

    bad_fm = tmp_path / "no_fm.md"
    bad_fm.write_text("Missing frontmatter\n", encoding="utf-8")
    with pytest.raises(ValueError, match="missing YAML frontmatter"):
        release.parse_fragment(bad_fm)

    bad_bump = tmp_path / "bad_bump.md"
    bad_bump.write_text("---\nbump: micro\n---\nInvalid bump level.\n", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid bump"):
        release.parse_fragment(bad_bump)

    empty_body = tmp_path / "empty_body.md"
    empty_body.write_text("---\nbump: patch\n---\n\n", encoding="utf-8")
    with pytest.raises(ValueError, match="cannot be empty"):
        release.parse_fragment(empty_body)


def test_plan_and_apply_release_end_to_end(tmp_path: Path, capsys):
    _seed_repo(tmp_path, version="0.3.0")
    (tmp_path / ".changes" / "fix-a.md").write_text(
        "---\nbump: patch\n---\n- Fix edge case A.\n",
        encoding="utf-8",
    )
    (tmp_path / ".changes" / "feat-b.md").write_text(
        "---\nbump: minor\n---\nAdd feature B.\n",
        encoding="utf-8",
    )

    # 1. --plan previews without mutating disk
    rc_plan = release.main(["--repo-root", str(tmp_path), "--plan", "--date", "2026-12-20"])
    assert rc_plan == 0
    out_plan = capsys.readouterr().out
    assert "Next version:    0.4.0" in out_plan
    assert "## [0.4.0] - 2026-12-20" in out_plan
    assert release.read_current_version(tmp_path) == "0.3.0"
    assert (tmp_path / ".changes" / "fix-a.md").exists()

    # 2. Apply with --no-lock updates manifests, prepends CHANGELOG.md, and deletes fragments
    rc_apply = release.main(["--repo-root", str(tmp_path), "--no-lock", "--date", "2026-12-20"])
    assert rc_apply == 0
    assert release.read_current_version(tmp_path) == "0.4.0"
    assert '__version__ = "0.4.0"' in (tmp_path / "src" / "patchitright_mcp" / "__init__.py").read_text(encoding="utf-8")
    assert not (tmp_path / ".changes" / "fix-a.md").exists()
    assert not (tmp_path / ".changes" / "feat-b.md").exists()

    changelog = (tmp_path / "CHANGELOG.md").read_text(encoding="utf-8")
    assert changelog.index("## [0.4.0] - 2026-12-20") < changelog.index("## [0.3.0] - 2026-12-16")

    # 3. --extract-notes returns exact body for 0.4.0
    notes = release.extract_release_notes(tmp_path / "CHANGELOG.md", "0.4.0")
    assert "- Add feature B." in notes
    assert "- Fix edge case A." in notes
    assert "Initial release." not in notes
