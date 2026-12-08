import os
import shutil
import subprocess
import json
import re
from pathlib import Path
from .base import BaseValidator
from .errors import SyntaxValidationError
from ..body_parser import detect_language, is_treesitter_size_exceeded
from ..utils_log import log_step

class BiomeRunnerError(Exception):
    """Exception raised when Biome fails to run due to launcher, installation, or cache errors."""
    pass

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
    """Validator adapter for JavaScript and TypeScript using Biome or Node.js --check fallback."""

    BIOME_PACKAGE = "@biomejs/biome"

    def _detect_package_manager(self, filename: str) -> str | None:
        # Find closest project root by walking up from the target file
        target_dir = Path(filename).parent if filename else Path.cwd()
        project_root = Path.cwd()
        for p in [target_dir] + list(target_dir.parents):
            if (p / "package.json").exists() or (p / "node_modules").exists():
                project_root = p
                break

        # 1. Check active node_modules structure
        node_modules = project_root / "node_modules"
        if node_modules.exists():
            if (node_modules / ".pnpm").exists():
                return "pnpm"
            if (project_root / "package-lock.json").exists():
                return "npm"
            if (project_root / "yarn.lock").exists():
                return "yarn"

        # 2. Check lockfile modification times (mtime) if node_modules is missing/empty
        pnpm_lock = project_root / "pnpm-lock.yaml"
        npm_lock = project_root / "package-lock.json"
        yarn_lock = project_root / "yarn.lock"

        lockfiles = []
        if pnpm_lock.exists():
            lockfiles.append(("pnpm", pnpm_lock.stat().st_mtime))
        if npm_lock.exists():
            lockfiles.append(("npm", npm_lock.stat().st_mtime))
        if yarn_lock.exists():
            lockfiles.append(("yarn", yarn_lock.stat().st_mtime))

        if lockfiles:
            # Sort by modification time descending (newest first)
            lockfiles.sort(key=lambda x: x[1], reverse=True)
            return lockfiles[0][0]

        return None

    def _get_biome_command(self, filename: str = "", mode: str = "check") -> tuple[str, list[str]] | None:
        log_step(f"JsTsValidator: Checking for biome (mode={mode})...")
        # Check standard PATH
        exe = shutil.which("biome")
        if exe:
            log_step(f"JsTsValidator: Found biome globally: {exe}")
            return exe, [mode]
        
        # Check local node_modules relative to the project root
        target_dir = Path(filename).parent if filename else Path.cwd()
        project_root = Path.cwd()
        for p in [target_dir] + list(target_dir.parents):
            if (p / "package.json").exists() or (p / "node_modules").exists():
                project_root = p
                break

        local_paths = [
            project_root / "node_modules" / ".bin" / "biome",
            project_root / "node_modules" / ".bin" / "biome.cmd"
        ]
        for p in local_paths:
            if p.exists():
                log_step(f"JsTsValidator: Found biome locally: {p}")
                return str(p), [mode]

        # Check package runners globally/locally using smart detection
        pm = self._detect_package_manager(filename)
        if pm == "pnpm":
            pnpm = shutil.which("pnpm")
            if pnpm:
                log_step("JsTsValidator: Detected active pnpm project, using pnpm dlx")
                return pnpm, ["dlx", self.BIOME_PACKAGE, mode]
        elif pm == "yarn":
            yarn = shutil.which("yarn")
            if yarn:
                log_step("JsTsValidator: Detected active yarn project, using yarn dlx")
                return yarn, ["dlx", self.BIOME_PACKAGE, mode]
        elif pm == "npm":
            npx = shutil.which("npx")
            if npx:
                log_step("JsTsValidator: Detected active npm project, using npx")
                return npx, ["--offline", self.BIOME_PACKAGE, mode]

        # Fallback if no package manager detected or preferred runner not found
        npx = shutil.which("npx")
        if npx:
            log_step(f"JsTsValidator: Falling back to npx: {npx}")
            return npx, ["--offline", self.BIOME_PACKAGE, mode]
        yarn = shutil.which("yarn")
        if yarn:
            log_step(f"JsTsValidator: Falling back to yarn dlx: {yarn}")
            return yarn, ["dlx", self.BIOME_PACKAGE, mode]
        pnpm = shutil.which("pnpm")
        if pnpm:
            log_step(f"JsTsValidator: Falling back to pnpm dlx: {pnpm}")
            return pnpm, ["dlx", self.BIOME_PACKAGE, mode]

        log_step("JsTsValidator: No biome runner found")
        return None

    def _parse_biome_json(self, output: str) -> tuple[dict | None, bool]:
        """Attempt to parse output as structured JSON. Returns (data, success)."""
        try:
            json_start = output.find('{')
            json_end = output.rfind('}')
            if json_start != -1 and json_end != -1 and json_end > json_start:
                data = json.loads(output[json_start:json_end+1])
                return data, True
        except Exception:
            pass
        return None, False

    def _find_json_syntax_error(self, diagnostics: list) -> dict | None:
        """Find the earliest syntax error diagnostic in the list, if any."""
        syntax_errors = [
            d for d in diagnostics
            if d.get("category", "").startswith("parse") or d.get("category", "").startswith("syntax")
        ]
        if not syntax_errors:
            return None
        
        # Sort syntax errors so the earliest in the file is selected
        def get_sort_key(d):
            loc = d.get("location", {})
            start = loc.get("start") or loc.get("range", {}).get("start", {})
            line_val = start.get("line") if start else None
            col_val = start.get("column") if start else None
            return (line_val if line_val is not None else 999999, col_val if col_val is not None else 999999)
        
        syntax_errors.sort(key=get_sort_key)
        return syntax_errors[0]

    def _find_text_syntax_error(self, output: str, temp_name: str) -> tuple[str, int | None, int | None] | None:
        """Fallback check for syntax errors in plain-text output."""
        if ("pars" in output.lower() or "syntax" in output.lower() or "error[" in output.lower()) and "error[lint/" not in output.lower():
            clean_lines = [
                l.strip() for l in output.splitlines()
                if l.strip() and "━━" not in l
            ]
            err_line = clean_lines[0] if clean_lines else "Unknown parse error"
            err_line = _clean_biome_output(err_line)
            line, column = None, None
            match = re.search(rf"{re.escape(temp_name)}:(\d+):(\d+)", output)
            if match:
                line = int(match.group(1))
                column = int(match.group(2))
            return err_line, line, column
        return None

    def _get_tsc_command(self, filename: str = "") -> list[str] | None:
        """Check for tsc globally or locally in node_modules."""
        tsc_exe = shutil.which("tsc")
        log_step(f"JsTsValidator.validate: fallback tsc check path: {tsc_exe}")
        if tsc_exe:
            return [tsc_exe]
        target_dir = Path(filename).parent if filename else Path.cwd()
        for p in [target_dir] + list(target_dir.parents):
            local_tsc = p / "node_modules" / ".bin" / ("tsc.cmd" if os.name == 'nt' else "tsc")
            if local_tsc.exists():
                return [str(local_tsc)]
        return None

    _TSC_SYNTAX_ERROR_RE = re.compile(
        r"^(?P<file>.*?)\((?P<line>\d+),(?P<col>\d+)\):\s*error\s+TS(?P<code>1\d{3}|17\d{3}):\s*(?P<msg>.+)$",
        re.MULTILINE,
    )

    def _run_tsc_check(self, tsc_cmd: list[str], temp_path: Path, content: str) -> subprocess.CompletedProcess:
        """Run tsc check on a temp file."""
        with open(temp_path, "w", encoding="utf-8", newline="") as f:
            f.write(content)
        return subprocess.run(
            tsc_cmd + ["--noEmit", "--skipLibCheck", "--noResolve", "--jsx", "preserve", str(temp_path)],
            text=True,
            capture_output=True,
            check=False,
            shell=(os.name == 'nt'),
            encoding="utf-8",
            stdin=subprocess.DEVNULL,
            timeout=15
        )

    def _parse_tsc_error(self, err_msg: str, temp_name: str, filename: str) -> SyntaxValidationError | None:
        """Parse tsc error output and return SyntaxValidationError if a syntax error is present."""
        err_msg = err_msg.encode("ascii", errors="replace").decode("ascii")
        matches = list(self._TSC_SYNTAX_ERROR_RE.finditer(err_msg))
        if not matches:
            return None
        match = next((m for m in matches if temp_name in m.group("file")), matches[0])
        return SyntaxValidationError(
            message=f"TSC TS Syntax Error: {match.group(0).strip()}",
            filename=filename,
            line=int(match.group("line")),
            column=int(match.group("col"))
        )

    def _cleanup_temp_path(self, temp_path: Path) -> None:
        """Clean up the temporary validation file."""
        if temp_path.exists():
            try:
                temp_path.unlink()
                log_step("JsTsValidator.validate: deleted temp path")
            except Exception as e:
                log_step(f"JsTsValidator.validate: failed to delete temp path: {e}")

    def _extract_json_error_details(self, err: dict) -> tuple[str, int | None, int | None]:
        """Extract error message, line, and column from JSON diagnostic."""
        err_line = err.get("description") or err.get("message", "Syntax error")
        err_line = _clean_biome_output(err_line)
        line, column = None, None
        location = err.get("location", {})
        if location:
            start_pos = location.get("start") or location.get("range", {}).get("start", {})
            if start_pos:
                line = start_pos.get("line")
                column = start_pos.get("column")
        return err_line, line, column

    def _is_orig_output_invalid(self, orig_output: str, temp_name: str) -> bool:
        """Helper to determine if the original output contains syntax errors."""
        data, json_parsed_successfully = self._parse_biome_json(orig_output)
        if json_parsed_successfully:
            diagnostics = data.get("diagnostics", []) if data else []
            return self._find_json_syntax_error(diagnostics) is not None
        return self._find_text_syntax_error(orig_output, temp_name) is not None

    def _check_original_validity(self, biome_exe: str, base_args: list[str], temp_path: Path, original_content: str) -> bool:
        """Return True if original content has syntax errors, indicating we should skip validation."""
        log_step("JsTsValidator.validate: writing original content to temp path...")
        with open(temp_path, "w", encoding="utf-8", newline="") as f:
            f.write(original_content)
        log_step(f"JsTsValidator.validate: running orig check with {biome_exe}...")
        try:
            orig_process = subprocess.run(
                [biome_exe] + base_args + ["--reporter=json", str(temp_path)],
                text=True,
                capture_output=True,
                check=False,
                shell=(os.name == 'nt'),
                encoding="utf-8",
                stdin=subprocess.DEVNULL,
                timeout=20
            )
            log_step(f"JsTsValidator.validate: orig check done. Code={orig_process.returncode}")
            if orig_process.returncode != 0:
                orig_output = (orig_process.stdout or "") + "\n" + (orig_process.stderr or "")
                if self._is_orig_output_invalid(orig_output, temp_path.name):
                    log_step("JsTsValidator.validate: original content has syntax error, skipping validation")
                    return True
        except (OSError, subprocess.SubprocessError) as e:
            log_step(f"JsTsValidator.validate: biome original check failed: {e}")
        return False

    def _parse_biome_error(self, output: str, temp_name: str, filename: str) -> SyntaxValidationError | None:
        """Parse Biome output for syntax error diagnostics and return SyntaxValidationError if found."""
        is_syntax_err = False
        err_line = "Unknown parse error"
        line, column = None, None

        # Attempt to parse as structured JSON
        data, json_parsed_successfully = self._parse_biome_json(output)
        if json_parsed_successfully:
            diagnostics = data.get("diagnostics", []) if data else []
            err = self._find_json_syntax_error(diagnostics)
            if err:
                is_syntax_err = True
                err_line, line, column = self._extract_json_error_details(err)
        else:
            # Fallback to plain text check
            text_err = self._find_text_syntax_error(output, temp_name)
            if text_err:
                is_syntax_err = True
                err_line, line, column = text_err

        if is_syntax_err:
            return SyntaxValidationError(
                message=f"Biome Syntax Error: {err_line}",
                filename=filename,
                line=line,
                column=column
            )
        return None

    def _validate_with_biome(self, biome_cmd: tuple[str, list[str]], content: str, filename: str, original_content: str) -> None:
        biome_exe, base_args = biome_cmd
        # Create a temporary file next to the target file to get full diagnostics (Biome stdin does not output line/col)
        # Keep the original extension so that Biome/linter processes it correctly
        suffix = f".patchitright_temp{Path(filename).suffix}"
        temp_path = Path(filename).with_suffix(suffix)
        log_step(f"JsTsValidator.validate: using temp path {temp_path}")
        try:
            if self._check_original_validity(biome_exe, base_args, temp_path, original_content):
                return

            # Check new
            log_step("JsTsValidator.validate: writing new content to temp path...")
            with open(temp_path, "w", encoding="utf-8", newline="") as f:
                f.write(content)
            log_step(f"JsTsValidator.validate: running new check with {biome_exe}...")
            process = subprocess.run(
                [biome_exe] + base_args + ["--reporter=json", str(temp_path)],
                text=True,
                capture_output=True,
                check=False,
                shell=(os.name == 'nt'),
                encoding="utf-8",
                stdin=subprocess.DEVNULL,
                timeout=20
            )
            log_step(f"JsTsValidator.validate: new check done. Code={process.returncode}")
            # Biome formats syntax errors in stderr/stdout with "pars" or "error"
            if process.returncode != 0:
                output = (process.stdout or "") + "\n" + (process.stderr or "")
                err = self._parse_biome_error(output, temp_path.name, filename)
                if err:
                    log_step(f"JsTsValidator.validate: raising SyntaxValidationError for line={err.line} col={err.column}")
                    raise err
                else:
                    # Non-zero exit code but no syntax error parsed -> launcher / package runner error
                    raise BiomeRunnerError("Biome failed to run (non-zero exit code, no syntax errors parsed)")
        except SyntaxValidationError:
            raise
        except (OSError, subprocess.SubprocessError) as e:
            log_step(f"JsTsValidator.validate: biome execution failed: {e}")
            raise BiomeRunnerError(f"Biome execution failed: {e}") from e
        finally:
            self._cleanup_temp_path(temp_path)
        log_step("JsTsValidator.validate: Biome check finished successfully")

    def _find_first_tree_sitter_error(self, node) -> tuple[int, int] | None:
        """Return 1-indexed (line, column) of the first ERROR or MISSING node."""
        if node.type == "ERROR" or node.is_missing:
            return node.start_point[0] + 1, node.start_point[1] + 1
        for child in node.children:
            if child.has_error:
                found = self._find_first_tree_sitter_error(child)
                if found is not None:
                    return found
        return None

    def _validate_with_tree_sitter(self, content: str, filename: str, original_content: str = "") -> None:
        """In-process syntax fallback using tree-sitter when Biome is unavailable or unsupported."""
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

        if original_content:
            if is_treesitter_size_exceeded(original_content):
                log_step("JsTsValidator.validate: original content exceeds tree-sitter size limit, skipping validation")
                return
            orig_tree = parser.parse(original_content.encode("utf-8"))
            if orig_tree.root_node.has_error:
                log_step("JsTsValidator.validate: original failed tree-sitter check, skipping validation")
                return

        tree = parser.parse(content.encode("utf-8"))
        if tree.root_node.has_error:
            loc = self._find_first_tree_sitter_error(tree.root_node)
            line, column = loc if loc is not None else (1, 1)
            log_step(f"JsTsValidator.validate: raising tree-sitter SyntaxValidationError at {line}:{column}")
            raise SyntaxValidationError(
                message=f"Tree-sitter JS/TS Syntax Error ({lang}) near line {line}, column {column}",
                filename=filename,
                line=line,
                column=column,
            )

    def _validate_with_node(self, content: str, filename: str, original_content: str) -> None:
        # Node does not support JSX/TSX; route directly to tree-sitter
        if filename.endswith((".jsx", ".tsx")):
            self._validate_with_tree_sitter(content, filename, original_content)
            return

        # Fallback to node if node is available
        node_exe = shutil.which("node")
        log_step(f"JsTsValidator.validate: fallback node check path: {node_exe}")
        if not node_exe:
            self._validate_with_tree_sitter(content, filename, original_content)
            return

        is_ts = filename.endswith((".ts", ".tsx"))
        suffix = f".patchitright_temp{Path(filename).suffix}"
        temp_path = Path(filename).with_suffix(suffix)
        log_step(f"JsTsValidator.validate: node checking via temp path {temp_path}")

        cmd = [node_exe, "--experimental-strip-types", str(temp_path)] if is_ts else [node_exe, "--check", str(temp_path)]

        try:
            temp_path.parent.mkdir(parents=True, exist_ok=True)
            # Check if original was valid
            if original_content:
                with open(temp_path, "w", encoding="utf-8", newline="") as f:
                    f.write(original_content)
                orig_process = subprocess.run(
                    cmd,
                    text=True,
                    encoding="utf-8",
                    capture_output=True,
                    check=False,
                    stdin=subprocess.DEVNULL,
                    timeout=10
                )
                if orig_process.returncode != 0:
                    log_step("JsTsValidator.validate: original failed node check, skipping")
                    return

            with open(temp_path, "w", encoding="utf-8", newline="") as f:
                f.write(content)
            process = subprocess.run(
                cmd,
                text=True,
                encoding="utf-8",
                capture_output=True,
                check=False,
                stdin=subprocess.DEVNULL,
                timeout=10
            )
            if process.returncode != 0:
                err_msg = process.stderr.strip() if process.stderr else "Syntax Error"
                # Convert to ASCII-safe representation to prevent Windows stdout encoding crashes
                err_msg = err_msg.encode("ascii", errors="replace").decode("ascii")
                # Only raise SyntaxValidationError if this is an actual syntax error (not a runtime ReferenceError/TypeError)
                if "SyntaxError" not in err_msg and "ERR_INVALID_TYPESCRIPT_SYNTAX" not in err_msg:
                    log_step(f"JsTsValidator.validate: ignoring runtime error during node check: {err_msg[:100]}")
                    return
                line, column = None, None
                match = re.search(rf"{re.escape(temp_path.name)}:(\d+)(?::(\d+))?", err_msg)
                if not match:
                    match = re.search(r"\[stdin\]:(\d+)(?::(\d+))?", err_msg)
                if match:
                    line = int(match.group(1))
                    if match.group(2):
                        column = int(match.group(2))
                caret_match = re.search(r"\n( *)\^\n", err_msg)
                if caret_match:
                    column = len(caret_match.group(1)) + 1
                elif line and not column:
                    lines = content.splitlines()
                    if 1 <= line <= len(lines):
                        column = len(lines[line - 1]) + 1
                log_step(f"JsTsValidator.validate: raising node SyntaxValidationError for line={line}")
                raise SyntaxValidationError(
                    message=f"Node JS Syntax Error: {err_msg}",
                    filename=filename,
                    line=line,
                    column=column
                )
        except SyntaxValidationError:
            raise
        except OSError as e:
            log_step(f"JsTsValidator.validate: node execution failed: {e}")
            self._validate_with_tree_sitter(content, filename, original_content)
        finally:
            self._cleanup_temp_path(temp_path)

    def _validate_with_tsc(self, content: str, filename: str, original_content: str) -> None:
        if not filename.endswith((".ts", ".tsx")):
            return
        tsc_cmd = self._get_tsc_command(filename)
        if not tsc_cmd:
            self._validate_with_node(content, filename, original_content)
            return

        suffix = f".patchitright_temp{Path(filename).suffix}"
        temp_path = Path(filename).with_suffix(suffix)
        try:
            # Check original first
            orig_process = self._run_tsc_check(tsc_cmd, temp_path, original_content)
            if orig_process.returncode != 0:
                err_output = ((orig_process.stderr or "") + (orig_process.stdout or "")).lower()
                missing_markers = ("not found", "error code", "could not determine executable", "cannot find", "this is not the tsc command", "npm install typescript")
                if not re.search(r"error\s+ts\d+:", err_output) and any(m in err_output for m in missing_markers):
                    self._validate_with_node(content, filename, original_content)
                    return
                orig_err_msg = orig_process.stdout or orig_process.stderr or ""
                if self._parse_tsc_error(orig_err_msg, temp_path.name, filename) is not None:
                    log_step("JsTsValidator.validate: original failed tsc syntax check, skipping validation")
                    return

            # Check new content
            process = self._run_tsc_check(tsc_cmd, temp_path, content)
            if process.returncode != 0:
                err_msg = process.stdout or process.stderr or ""
                syntax_err = self._parse_tsc_error(err_msg, temp_path.name, filename)
                if syntax_err is not None:
                    log_step("JsTsValidator.validate: raising tsc SyntaxValidationError")
                    raise syntax_err
        except SyntaxValidationError:
            raise
        except (OSError, subprocess.SubprocessError) as e:
            log_step(f"JsTsValidator.validate: tsc execution failed: {e}. Falling back to node check...")
            self._validate_with_node(content, filename, original_content)
        finally:
            if temp_path.exists():
                try:
                    temp_path.unlink()
                except Exception:
                    pass

    def validate(self, content: str, filename: str, original_content: str = "") -> None:
        log_step(f"JsTsValidator.validate: starting for {filename}...")
        biome_cmd = self._get_biome_command(filename)
        if biome_cmd:
            try:
                self._validate_with_biome(biome_cmd, content, filename, original_content)
                return
            except BiomeRunnerError as e:
                log_step(f"JsTsValidator.validate: Biome runner failed: {e}. Falling back to node/tsc check...")
        
        # Fallback to node or tsc
        if filename.endswith((".ts", ".tsx")):
            self._validate_with_tsc(content, filename, original_content)
        else:
            self._validate_with_node(content, filename, original_content)

    def lint(self, content: str, filename: str, ignore_format: bool = False, ignore_codesmell: bool = False) -> list[str]:
        log_step(f"JsTsValidator.lint: starting for {filename} (ignore_format={ignore_format}, ignore_codesmell={ignore_codesmell})...")
        if ignore_format and ignore_codesmell:
            return []

        mode = "check"
        if ignore_format:
            mode = "lint"
        elif ignore_codesmell:
            mode = "format"

        try:
            biome_cmd = self._get_biome_command(filename, mode=mode)
        except TypeError:
            biome_cmd = self._get_biome_command(filename)
        if not biome_cmd:
            log_step("JsTsValidator.lint: biome not found, skipping lint")
            return []
        
        biome_exe, base_args = biome_cmd
        suffix = f".patchitright_temp{Path(filename).suffix}"
        temp_path = Path(filename).with_suffix(suffix)
        log_step(f"JsTsValidator.lint: using temp path {temp_path}")
        try:
            with open(temp_path, "w", encoding="utf-8", newline="") as f:
                f.write(content)
            log_step(f"JsTsValidator.lint: running check with {biome_exe}...")
            process = subprocess.run(
                [biome_exe] + base_args + [str(temp_path)],
                text=True,
                capture_output=True,
                check=False,
                shell=(os.name == 'nt'),
                encoding="utf-8",
                stdin=subprocess.DEVNULL,
                timeout=10
            )
            log_step(f"JsTsValidator.lint: check completed with code={process.returncode}")
            output = process.stderr or process.stdout
            warnings = []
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

                    # Clean up the temp filename from warnings
                    line = line.replace(temp_path.name, Path(filename).name)
                    # Convert to ASCII-safe representation (preserving normal spaces)
                    line = _clean_biome_output(line)
                    warnings.append(line)
            log_step(f"JsTsValidator.lint: returning {len(warnings)} warnings")
            return warnings
        except OSError as e:
            log_step(f"JsTsValidator.lint: biome execution failed: {e}")
        finally:
            if temp_path.exists():
                try:
                    temp_path.unlink()
                    log_step("JsTsValidator.lint: deleted temp path")
                except Exception as e:
                    log_step(f"JsTsValidator.lint: failed to delete temp path: {e}")
        return []
