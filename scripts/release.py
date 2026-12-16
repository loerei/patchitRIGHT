"""Deterministic SemVer bump, changelog synthesis, and fragment validator for patchitRIGHT."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date
from pathlib import Path
import re
import subprocess
import sys

try:
    import tomllib
except ImportError:  # pragma: no cover - Python 3.10 fallback
    import tomli as tomllib  # type: ignore[no-redef]

BUMP_ORDER: dict[str, int] = {"patch": 0, "minor": 1, "major": 2}
_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_FRONTMATTER_RE = re.compile(r"^---\r?\n(.*?)\r?\n---\r?\n(.*)$", re.DOTALL)
_BUMP_KEY_RE = re.compile(r"^bump\s*:\s*([a-z]+)\s*$", re.MULTILINE)
_PYPROJECT_VERSION_RE = re.compile(r'(?m)^version\s*=\s*"[^"]+"')
_INIT_VERSION_RE = re.compile(r'(?m)^(\s*__version__\s*=\s*)"[^"]+"')


@dataclass(frozen=True)
class ChangeFragment:
    """Single parsed changelog fragment from .changes/*.md."""

    path: Path
    bump: str
    body: str


def parse_fragment(path: Path) -> ChangeFragment:
    """Parse and validate a .changes/<slug>.md fragment file."""
    text = path.read_text(encoding="utf-8")
    match = _FRONTMATTER_RE.match(text)
    if not match:
        raise ValueError(f"{path.name}: missing YAML frontmatter delimited by '---'.")

    frontmatter, raw_body = match.group(1), match.group(2).strip()
    bump_match = _BUMP_KEY_RE.search(frontmatter)
    if not bump_match:
        raise ValueError(f"{path.name}: frontmatter must define 'bump: patch | minor | major'.")

    bump = bump_match.group(1).strip().lower()
    if bump not in BUMP_ORDER:
        raise ValueError(
            f"{path.name}: invalid bump '{bump}' (expected one of: patch, minor, major)."
        )

    if not raw_body:
        raise ValueError(f"{path.name}: fragment body cannot be empty.")

    return ChangeFragment(path=path, bump=bump, body=raw_body)


def load_fragments(changes_dir: Path) -> list[ChangeFragment]:
    """Load and validate all pending .changes/*.md fragments in deterministic order."""
    if not changes_dir.exists():
        return []
    files = sorted(
        p
        for p in changes_dir.glob("*.md")
        if p.is_file() and p.name.lower() != "readme.md"
    )
    return [parse_fragment(p) for p in files]


def compute_next_version(current: str, bumps: list[str]) -> str:
    """Compute next SemVer version deterministically from the highest requested bump."""
    match = _SEMVER_RE.match(current.strip())
    if not match:
        raise ValueError(f"Unsupported version format '{current}' (expected X.Y.Z).")
    if not bumps:
        raise ValueError("At least one bump is required to compute the next version.")

    major, minor, patch = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
    highest = max(bumps, key=lambda b: BUMP_ORDER[b])

    if highest == "major":
        return f"{major + 1}.0.0"
    if highest == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def read_current_version(repo_root: Path) -> str:
    """Read project.version from pyproject.toml."""
    pyproject = repo_root / "pyproject.toml"
    with pyproject.open("rb") as fh:
        data = tomllib.load(fh)
    return str(data["project"]["version"])


def render_changelog_section(
    version: str,
    fragments: list[ChangeFragment],
    release_date: str | None = None,
) -> str:
    """Render a flat Markdown changelog section from consumed fragments."""
    day = release_date or date.today().isoformat()
    lines: list[str] = [f"## [{version}] - {day}", ""]
    for frag in fragments:
        for raw_line in frag.body.splitlines():
            stripped = raw_line.strip()
            if not stripped:
                continue
            if stripped.startswith(("- ", "* ")):
                lines.append(f"- {stripped[2:].strip()}")
            else:
                lines.append(f"- {stripped}")
    return "\n".join(lines) + "\n"


def prepend_changelog_section(changelog_path: Path, section: str) -> None:
    """Insert the new release section directly below the top-level heading."""
    header = "# Changelog\n\nAll notable changes to `patchitright-mcp` are documented in this file.\n"
    if not changelog_path.exists():
        changelog_path.write_text(f"{header}\n{section}", encoding="utf-8")
        return

    existing = changelog_path.read_text(encoding="utf-8")
    first_release = re.search(r"(?m)^## \[", existing)
    if first_release:
        prefix = existing[: first_release.start()].rstrip() + "\n\n"
        suffix = existing[first_release.start() :]
        updated = f"{prefix}{section}\n{suffix}"
    else:
        updated = existing.rstrip() + "\n\n" + section
    changelog_path.write_text(updated, encoding="utf-8")


def update_manifest_versions(repo_root: Path, next_version: str) -> None:
    """Update version strings in pyproject.toml and src/patchitright_mcp/__init__.py."""
    pyproject_path = repo_root / "pyproject.toml"
    pyproject_text = pyproject_path.read_text(encoding="utf-8")
    new_pyproject, count_py = _PYPROJECT_VERSION_RE.subn(
        f'version = "{next_version}"', pyproject_text, count=1
    )
    if count_py != 1:
        raise RuntimeError("Failed to update version in pyproject.toml.")
    pyproject_path.write_text(new_pyproject, encoding="utf-8")

    init_path = repo_root / "src" / "patchitright_mcp" / "__init__.py"
    if init_path.exists():
        init_text = init_path.read_text(encoding="utf-8")
        new_init, count_init = _INIT_VERSION_RE.subn(
            rf'\1"{next_version}"', init_text, count=1
        )
        if count_init != 1:
            raise RuntimeError("Failed to update fallback __version__ in __init__.py.")
        init_path.write_text(new_init, encoding="utf-8")


def extract_release_notes(changelog_path: Path, version: str) -> str:
    """Extract the body of a specific version section from CHANGELOG.md."""
    if not changelog_path.exists():
        raise ValueError(f"Changelog not found at {changelog_path}.")
    text = changelog_path.read_text(encoding="utf-8")
    pattern = re.compile(
        rf"(?m)^## \[{re.escape(version)}\][^\r\n]*\r?\n(.*?)(?=^## \[|\Z)",
        re.DOTALL,
    )
    match = pattern.search(text)
    if not match:
        raise ValueError(f"Version '{version}' not found in {changelog_path.name}.")
    return match.group(1).strip() + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="patchitRIGHT release helper")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Repository root directory (defaults to parent of scripts/).",
    )
    parser.add_argument(
        "--plan",
        action="store_true",
        help="Preview next version and changelog section without modifying files.",
    )
    parser.add_argument(
        "--validate-fragments",
        action="store_true",
        help="Validate all pending .changes/*.md files and exit.",
    )
    parser.add_argument(
        "--extract-notes",
        metavar="VERSION",
        help="Extract release notes for VERSION (without leading 'v') from CHANGELOG.md.",
    )
    parser.add_argument(
        "--no-lock",
        action="store_true",
        help="Skip running 'uv lock' after updating pyproject.toml.",
    )
    parser.add_argument(
        "--date",
        default=None,
        help="Override release date (YYYY-MM-DD) for deterministic output.",
    )
    args = parser.parse_args(argv)
    repo_root: Path = args.repo_root.resolve()
    changes_dir = repo_root / ".changes"
    changelog_path = repo_root / "CHANGELOG.md"

    if args.extract_notes:
        try:
            sys.stdout.write(extract_release_notes(changelog_path, args.extract_notes.lstrip("v")))
            return 0
        except ValueError as exc:
            sys.stderr.write(f"Error: {exc}\n")
            return 1

    try:
        fragments = load_fragments(changes_dir)
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1

    if args.validate_fragments:
        print(f"Validated {len(fragments)} changelog fragment(s).")
        return 0

    if not fragments:
        sys.stderr.write("Error: No pending changelog fragments found in .changes/.\n")
        return 1

    current_version = read_current_version(repo_root)
    next_version = compute_next_version(current_version, [f.bump for f in fragments])
    section = render_changelog_section(next_version, fragments, release_date=args.date)

    if args.plan:
        print(f"Current version: {current_version}")
        print(f"Next version:    {next_version}")
        print(f"Fragments ({len(fragments)}): {', '.join(f.path.name for f in fragments)}")
        print()
        print(section, end="")
        return 0

    update_manifest_versions(repo_root, next_version)
    prepend_changelog_section(changelog_path, section)

    if not args.no_lock:
        subprocess.run(["uv", "lock"], cwd=repo_root, check=True)

    for frag in fragments:
        frag.path.unlink()

    print(f"Prepared release v{next_version} from {len(fragments)} fragment(s).")
    print(f"Next steps: review git diff, commit 'chore(release): bump version to {next_version}', tag 'v{next_version}', and push.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
