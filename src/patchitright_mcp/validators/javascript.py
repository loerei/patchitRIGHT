import re
import subprocess
import sys
from pathlib import Path
from ._tool_lookup import get_tool_lookup_cache
from .base import BaseValidator
from .errors import SyntaxValidationError
from ..body_parser import detect_language, is_treesitter_size_exceeded
from ..utils_log import log_step

_WIN_CMD_META_RE = re.compile(r'[&|<>^%!"\r\n]')

def _clean_biome_output(text: str) -> str:
    replacements = {
        "│": "|",
        "┌": "+",
        "─": "-",
        "▲": "^",
        "×": "x",
        "␍": "",
        "━━": "--",
        "━": "-",
        "\xa0": " ",      # Replace non-breaking space with normal space
        "\u200b": "",      # Replace zero-width space with empty
    }
    for k, v in replacements.items():
        text = text.replace(k, v)
    # Ignore any other unicode characters instead of turning them into '?'
    return text.encode("ascii", errors="ignore").decode("ascii")

class JsTsValidator(BaseValidator):
    """Validator adapter for JavaScript and TypeScript using in-memory tree-sitter validation and local Biome linting."""

    def _resolve_project_root(self, filename: str) -> Path:
        target_dir = Path(filename).resolve().parent if filename else Path.cwd()
        for p in [target_dir, *target_dir.parents]:
            if (
                (p / "biome.json").exists()
                or (p / "package.json").exists()
                or (p / "node_modules").exists()
            ):
                return p
        return target_dir if target_dir.exists() else Path.cwd()

    def _get_biome_command(
        self,
        filename: str = "",
        mode: str = "check",
        project_root: Path | None = None,
    ) -> tuple[str, list[str]] | None:
        log_step(f"JsTsValidator: Checking for biome (mode={mode})...")
        cache = get_tool_lookup_cache()
        # Check standard PATH
        exe = cache.resolve_which("biome")
        if exe:
            log_step(f"JsTsValidator: Found biome globally: {exe}")
            return exe, [mode]

        # Check local node_modules relative to the project root
        resolved_root = project_root if project_root is not None else self._resolve_project_root(filename)
        candidate_names = ("biome.exe", "biome.cmd", "biome") if sys.platform == "win32" else ("biome",)
        local_exe = cache.resolve_local_bin(resolved_root, candidate_names)
        if local_exe:
            log_step(f"JsTsValidator: Found biome locally: {local_exe}")
            return local_exe, [mode]

        log_step("JsTsValidator: No local biome binary found")
        return None

    def _find_first_tree_sitter_error(self, node) -> tuple[int, int] | None:
        """Return 1-indexed (line, column) of the first ERROR or MISSING node."""
        stack = [node]
        while stack:
            current = stack.pop()
            if current.type == "ERROR" or current.is_missing:
                return current.start_point[0] + 1, current.start_point[1] + 1
            for child in reversed(current.children):
                if child.has_error:
                    stack.append(child)
        return None

    def _validate_with_tree_sitter(self, content: str, filename: str, original_content: str = "") -> None:
        """In-memory syntax validation using tree-sitter."""
        if is_treesitter_size_exceeded(content):
            log_step("JsTsValidator.validate: content exceeds tree-sitter size limit, skipping validation")
            return

        lang = detect_language(filename) or "javascript"
        try:
            from tree_sitter_language_pack import get_parser  # type: ignore[import-untyped]
            parser = get_parser(lang)
        except Exception as e:
            log_step(f"JsTsValidator.validate: tree-sitter unavailable ({e}), skipping")
            return

        tree = parser.parse(content.encode("utf-8"))
        if not tree.root_node.has_error:
            return

        if original_content:
            if is_treesitter_size_exceeded(original_content):
                log_step("JsTsValidator.validate: original content exceeds tree-sitter size limit, skipping validation")
                return
            orig_tree = parser.parse(original_content.encode("utf-8"))
            if orig_tree.root_node.has_error:
                log_step("JsTsValidator.validate: original failed tree-sitter check, skipping validation")
                return

        loc = self._find_first_tree_sitter_error(tree.root_node)
        line, column = loc if loc is not None else (1, 1)
        log_step(f"JsTsValidator.validate: raising tree-sitter SyntaxValidationError at {line}:{column}")
        raise SyntaxValidationError(
            message=f"Tree-sitter JS/TS Syntax Error ({lang}) near line {line}, column {column}",
            filename=filename,
            line=line,
            column=column,
        )

    def validate(self, content: str, filename: str, original_content: str = "") -> None:
        log_step(f"JsTsValidator.validate: starting for {filename}...")
        self._validate_with_tree_sitter(content, filename, original_content)

    def lint(self, content: str, filename: str, ignore_format: bool = False, ignore_codesmell: bool = False) -> list[str]:
        log_step(f"JsTsValidator.lint: starting for {filename} (ignore_format={ignore_format}, ignore_codesmell={ignore_codesmell})...")
        if ignore_format and ignore_codesmell:
            return []

        mode = "check"
        if ignore_format:
            mode = "lint"
        elif ignore_codesmell:
            mode = "format"

        project_root = self._resolve_project_root(filename)
        try:
            biome_cmd = self._get_biome_command(filename, mode=mode, project_root=project_root)
        except TypeError:
            try:
                biome_cmd = self._get_biome_command(filename, mode=mode)
            except TypeError:
                biome_cmd = self._get_biome_command(filename)
        if not biome_cmd:
            log_step("JsTsValidator.lint: biome not found, skipping lint")
            return []

        biome_exe, base_args = biome_cmd
        stdin_path = filename
        if sys.platform == "win32" and biome_exe.lower().endswith((".cmd", ".bat")):
            if _WIN_CMD_META_RE.search(filename):
                ext = Path(filename).suffix.lower()
                stdin_path = f"stdin{ext}" if re.fullmatch(r"\.[a-z0-9]+", ext) else "stdin.js"
                log_step(f"JsTsValidator.lint: sanitized stdin-file-path to {stdin_path}")

        try:
            log_step(f"JsTsValidator.lint: running {mode} via stdin with {biome_exe}...")
            process = subprocess.run(
                [biome_exe, *base_args, f"--stdin-file-path={stdin_path}"],
                input=content,
                text=True,
                capture_output=True,
                check=False,
                encoding="utf-8",
                errors="replace",
                cwd=project_root,
                timeout=10,
                shell=False,
            )
            log_step(f"JsTsValidator.lint: check completed with code={process.returncode}")
            if mode == "format" and process.returncode == 0:
                if not (process.stderr or "").strip():
                    log_step("JsTsValidator.lint: format completed cleanly, returning 0 warnings")
                    return []
                output = process.stderr
            else:
                output = process.stderr if (process.stderr or "").strip() else process.stdout
            warnings = []
            display_name = Path(filename).name if filename else "stdin"
            if output:
                for line in output.splitlines():
                    # Preserve indentation spaces (which are important for alignment)
                    # but strip trailing spaces
                    line = line.rstrip()
                    if not line.strip() or "\u2501\u2501" in line or "Found" in line or "Checked" in line or "emitted" in line:
                        continue

                    # Skip package manager/runner logs that are not actual linter warnings
                    lower_line = line.lower().strip()
                    if lower_line.startswith(("npm error", "npm err!", "npm warn", "pnpm err!", "pnpm warn", "yarn error", "yarn warn")):
                        continue

                    # Normalize <stdin> or sanitized stdin_path references to target basename
                    line = line.replace("<stdin>", display_name)
                    if stdin_path != filename and stdin_path in line:
                        line = line.replace(stdin_path, display_name)
                    # Convert to ASCII-safe representation (preserving normal spaces)
                    line = _clean_biome_output(line)
                    warnings.append(line)
            log_step(f"JsTsValidator.lint: returning {len(warnings)} warnings")
            return warnings
        except (OSError, subprocess.SubprocessError) as e:
            log_step(f"JsTsValidator.lint: biome execution failed: {e}")
        return []
