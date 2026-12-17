import ast
import subprocess
import sys
from pathlib import Path
from ._tool_lookup import get_tool_lookup_cache
from .base import BaseValidator
from .errors import SyntaxValidationError

class PythonValidator(BaseValidator):
    """Validator adapter for Python using built-in ast module and local Ruff CLI."""

    def validate(self, content: str, filename: str, original_content: str = "") -> None:
        try:
            ast.parse(content)
            return
        except (SyntaxError, ValueError) as e:
            if original_content:
                try:
                    ast.parse(original_content)
                except (SyntaxError, ValueError):
                    return
            raise SyntaxValidationError(
                message=str(e),
                filename=filename,
                line=getattr(e, "lineno", None),
                column=getattr(e, "offset", None),
            )

    def lint(self, content: str, filename: str, ignore_format: bool = False, ignore_codesmell: bool = False) -> list[str]:
        if ignore_codesmell:
            return []

        executable_dir = Path(sys.executable).parent
        cache = get_tool_lookup_cache()
        ruff_exe = cache.resolve_which("ruff", path=str(executable_dir)) or cache.resolve_which("ruff")
        if not ruff_exe:
            return []

        try:
            process = subprocess.run(
                [ruff_exe, "check", "-", "--no-cache"],
                input=content,
                text=True,
                capture_output=True,
                check=False,
                timeout=10
            )
            warnings = []
            if process.stdout:
                for line in process.stdout.splitlines():
                    line = line.strip()
                    if line and not line.startswith("Found ") and not line.startswith("[*] ") and not line.startswith("All checks passed"):
                        if line.startswith("-:"):
                            line = line[2:]
                        warnings.append(line)
            return warnings
        except Exception:
            return []
