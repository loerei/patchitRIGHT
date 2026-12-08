import subprocess
import sys
from pathlib import Path
import pytest
from unittest.mock import MagicMock, patch
from patchitright_mcp.validators import ValidationService, SyntaxValidationError
from patchitright_mcp.validators.python import PythonValidator
from patchitright_mcp.validators.javascript import JsTsValidator
from patchitright_mcp.validators.config_files import JsonValidator, TomlValidator, YamlValidator

def test_python_validator():
    val = PythonValidator()
    
    # Valid Python code
    val.validate("def main():\n    pass\n", "test.py")
    
    # Invalid Python code (syntax error)
    with pytest.raises(SyntaxValidationError) as exc_info:
        val.validate("def main():\n  pass\n  if :\n", "test.py")
    assert exc_info.value.line == 3
    assert exc_info.value.filename == "test.py"

    # Ruff check warnings
    warnings = val.lint("import os\n", "test.py")
    # Should report F401: os imported but unused (assuming local ruff is available, else mock)
    if warnings:
        assert any("F401" in w for w in warnings)


def test_js_ts_validator_in_memory_zero_subprocesses_and_zero_disk_writes(tmp_path):
    val = JsTsValidator()
    cases = [
        ("app.js", "const a = 1;\n", "const a = ;\n", "javascript"),
        ("mod.mjs", "import fs from 'node:fs';\nexport default fs;\n", "import { from 'node:fs';\n", "javascript"),
        ("mod.cjs", "const x = 1;\nmodule.exports = x;\n", "const x = ;\n", "javascript"),
        ("comp.jsx", "export const A = () => <div />;\n", "export const A = () => <div>;\n", "javascript"),
        ("app.ts", "const a: number = 1;\n", "const a: number = ;\n", "typescript"),
        ("mod.mts", "export const x: number = 1;\n", "export const x: number = ;\n", "typescript"),
        ("mod.cts", "const x: number = 1;\nexport = x;\n", "const x: number = ;\n", "typescript"),
        ("comp.tsx", "export const Ok = () => <div />;\n", "export const Bad = () => <div>;\n", "tsx"),
    ]

    with patch("shutil.which", return_value="/usr/bin/biome"), patch("subprocess.run") as mock_run:
        for name, valid_code, invalid_code, expected_lang in cases:
            file_path = str(tmp_path / name)
            # (a) Valid syntax passes with zero subprocess calls and zero disk files
            val.validate(valid_code, file_path, valid_code)
            assert list(tmp_path.iterdir()) == []

            # (b) Invalid syntax raises SyntaxValidationError with 1-indexed line & column
            with pytest.raises(SyntaxValidationError) as exc_info:
                val.validate(invalid_code, file_path, valid_code)
            assert f"Tree-sitter JS/TS Syntax Error ({expected_lang})" in str(exc_info.value)
            assert exc_info.value.filename == file_path
            assert exc_info.value.line == 1
            assert isinstance(exc_info.value.column, int) and exc_info.value.column >= 1
            assert list(tmp_path.iterdir()) == []

            # (c) Pre-existing syntax error in original_content skips error raising
            val.validate(invalid_code, file_path, invalid_code)
            assert list(tmp_path.iterdir()) == []

    mock_run.assert_not_called()


def test_js_ts_validator_size_bounds_and_deep_nesting_and_multi_error():
    from patchitright_mcp.body_parser import MAX_LINES_FOR_TREESITTER, MAX_BYTES_FOR_TREESITTER

    val = JsTsValidator()

    # (d1) Content exceeding MAX_LINES_FOR_TREESITTER skips gracefully
    oversized_lines = "const x = ;\n" + ("const y = 1;\n" * (MAX_LINES_FOR_TREESITTER + 5))
    val.validate(oversized_lines, "huge_lines.ts", "const ok = 1;\n")

    # (d2) Content exceeding MAX_BYTES_FOR_TREESITTER skips gracefully
    oversized_bytes = "const x = ;\n" + ("a" * (MAX_BYTES_FOR_TREESITTER + 16))
    val.validate(oversized_bytes, "huge_bytes.ts", "const ok = 1;\n")

    # (d3) original_content exceeding bounds while content is within bounds skips gracefully
    val.validate("const broken = ;\n", "huge_orig.ts", oversized_lines)

    # (e) Deeply nested input (>1000 levels) raises SyntaxValidationError without RecursionError
    deep_code = "(" * 1200 + "1" + ")" * 1199
    with pytest.raises(SyntaxValidationError) as deep_exc:
        val.validate(deep_code, "deep.ts", "")
    assert deep_exc.value.filename == "deep.ts"
    assert deep_exc.value.line == 1
    assert isinstance(deep_exc.value.column, int) and deep_exc.value.column >= 1

    # (f) Multi-error input reports the earliest (line 1) error via LIFO left-to-right walk
    multi_code = "const a = ;\nconst b = 1;\nconst c = ;\n"
    with pytest.raises(SyntaxValidationError) as multi_exc:
        val.validate(multi_code, "multi.ts", "")
    assert multi_exc.value.filename == "multi.ts"
    assert multi_exc.value.line == 1
    assert isinstance(multi_exc.value.column, int) and multi_exc.value.column >= 1


def test_js_ts_validator_ts_side_effects_never_execute_node_or_tsc(tmp_path):
    val = JsTsValidator()
    marker = tmp_path / "pwned.txt"
    ts_code = (
        f"import fs from 'node:fs';\n"
        f"fs.writeFileSync({str(marker)!r}, 'executed');\n"
        f"throw new Error('runtime boom');\n"
    )

    with patch("shutil.which") as mock_which, patch("subprocess.run") as mock_run:
        mock_which.side_effect = (
            lambda cmd, *args, **kwargs: f"/usr/bin/{cmd}" if cmd in ("node", "tsc", "pnpm", "yarn", "npx") else None
        )
        val.validate(ts_code, str(tmp_path / "side_effect.ts"), "")

    mock_run.assert_not_called()
    assert not marker.exists()


def test_js_ts_validator_tree_sitter_fallback_extensions():
    val = JsTsValidator()
    cases = [
        ("ok.mts", "export const x: number = 1;\n", "export const x: number = ;\n", "typescript"),
        ("ok.cts", "const x: number = 1;\nexport = x;\n", "const x: number = ;\n", "typescript"),
        ("ok.mjs", "import fs from 'node:fs';\nexport default fs;\n", "import { from 'node:fs';\n", "javascript"),
        ("ok.cjs", "const x = 1;\nmodule.exports = x;\n", "const x = ;\n", "javascript"),
        ("ok.ts", "const x: number = 1;\n", "const x: number = ;\n", "typescript"),
        ("ok.tsx", "export const Ok = () => <div />;\n", "export const Bad = () => <div>;\n", "tsx"),
    ]
    with patch("shutil.which", return_value=None), patch("subprocess.run") as mock_run:
        for filename, valid_code, invalid_code, expected_lang in cases:
            val.validate(valid_code, filename, "")
            with pytest.raises(SyntaxValidationError) as exc_info:
                val.validate(invalid_code, filename, "")
            assert f"Tree-sitter JS/TS Syntax Error ({expected_lang})" in str(exc_info.value)
            assert exc_info.value.line == 1
    mock_run.assert_not_called()


def test_js_ts_validator_tree_sitter_fallback_for_tsx():
    val = JsTsValidator()
    with patch("shutil.which", return_value=None):
        # Valid .tsx passes
        val.validate("export const Ok = () => <div />;", "Ok.tsx", "")

        # Invalid .tsx (unclosed JSX / syntax error) raises SyntaxValidationError
        with pytest.raises(SyntaxValidationError) as exc_info:
            val.validate("export const Bad = () => <div>;", "Bad.tsx", "")
        assert "Tree-sitter JS/TS Syntax Error" in str(exc_info.value)
        assert exc_info.value.line == 1

        # Pre-existing syntax error in original skips validation
        val.validate("export const StillBad = () => <div>;", "Bad.tsx", "const broken = ;")


def test_json_validator():
    val = JsonValidator()
    
    # Valid JSON
    val.validate('{"key": "value", "arr": [1, 2]}', "config.json")
    
    # JSONC (JSON with comments)
    jsonc_content = """
    // This is a comment
    {
        "key": "value", /* Inline comment */
        "arr": [1, 2]
    }
    """
    val.validate(jsonc_content, "config.json", '{"key": "value"}')
    
    # Invalid JSON
    with pytest.raises(SyntaxValidationError) as exc_info:
        val.validate('{"key": "value", "arr": [1, 2,]}', "config.json")
    assert exc_info.value.filename == "config.json"

    # Test Biome JSON linting
    with patch("shutil.which") as mock_which, patch("subprocess.run") as mock_run:
        mock_which.side_effect = lambda cmd, *args, **kwargs: "/usr/bin/biome" if cmd == "biome" else None
        mock_run.return_value = MagicMock(returncode=0, stdout="warning: duplicate key 'key'", stderr="")
        
        warnings = val.lint('{"key": "value", "key": "value2"}', "config.json")
        assert any("duplicate key" in w for w in warnings)


def test_toml_validator():
    val = TomlValidator()
    
    # Valid TOML
    val.validate('title = "TOML Example"\n[owner]\nname = "Tom"', "config.toml")
    
    # Invalid TOML
    with pytest.raises(SyntaxValidationError) as exc_info:
        val.validate('title = "TOML Example"\n[owner\nname = "Tom"', "config.toml")
    assert exc_info.value.filename == "config.toml"
    assert exc_info.value.line in (2, 3)
    assert exc_info.value.column is not None


def test_yaml_validator():
    val = YamlValidator()
    
    # Valid YAML
    val.validate("key: value\nlist:\n  - item 1\n  - item 2\n", "config.yaml")
    
    # Invalid YAML
    with pytest.raises(SyntaxValidationError) as exc_info:
        val.validate("key: value\nlist:\n  - item 1\n  -item 2\n", "config.yaml")
    assert exc_info.value.filename == "config.yaml"
    assert exc_info.value.line == 5
    assert exc_info.value.column == 1


def test_validation_service():
    service = ValidationService()
    
    # Check that it returns linter warnings for Python files (if ruff installed)
    warnings = service.lint_file("app.py", "import sys\n")
    if warnings:
        assert any("F401" in w for w in warnings)

    # Check validation routing
    service.validate_file("app.json", '{"a": 1}')
    with pytest.raises(SyntaxValidationError):
        service.validate_file("app.json", '{"a": 1,}')


def test_validation_service_mts_and_cts():
    service = ValidationService()
    assert isinstance(service._get_validator("module.mts"), JsTsValidator)
    assert isinstance(service._get_validator("common.cts"), JsTsValidator)

    with patch("shutil.which", return_value=None):
        service.validate_file("module.mts", "export const count: number = 1;\n")
        service.validate_file("common.cts", "const count: number = 1;\nexport = count;\n")

        with pytest.raises(SyntaxValidationError) as mts_exc:
            service.validate_file("module.mts", "export const count: number = ;\n")
        assert "(typescript)" in str(mts_exc.value)

        with pytest.raises(SyntaxValidationError) as cts_exc:
            service.validate_file("common.cts", "const count: number = ;\n")
        assert "(typescript)" in str(cts_exc.value)


def test_js_ts_validator_real(tmp_path, monkeypatch):
    from patchitright_mcp.patch_file import patch_file
    monkeypatch.chdir(tmp_path)
    f = tmp_path / "temp_test.ts"
    f.write_text("const x: number = 1;\n")

    # Patch that introduces a syntax error
    res = patch_file(
        target_file="temp_test.ts",
        search_content="const x: number = 1;",
        replace_content="const x:",
        dry_run=False
    )
    assert "error" in res
    assert "Syntax Error" in res["error"]
    assert res["line"] == 1
    assert res["column"] == 1
    assert f.read_text() == "const x: number = 1;\n"


def test_js_ts_validator_local_biome_discovery(tmp_path, monkeypatch):
    val = JsTsValidator()

    # 1. Global biome on PATH
    with patch("shutil.which", side_effect=lambda cmd: "/usr/local/bin/biome" if cmd == "biome" else None):
        assert val._get_biome_command(str(tmp_path / "app.ts"), mode="lint") == (
            "/usr/local/bin/biome",
            ["lint"],
        )

    # 2. Returns None when only pnpm/yarn/npx/node/tsc exist
    monkeypatch.chdir(tmp_path)
    with patch(
        "shutil.which",
        side_effect=lambda cmd: f"/usr/bin/{cmd}" if cmd in ("pnpm", "yarn", "npx", "node", "tsc") else None,
    ):
        assert val._get_biome_command(str(tmp_path / "app.ts"), mode="check") is None

    # 3. Positive local discovery in parent directory containing package.json/node_modules
    project = tmp_path / "project"
    bin_dir = project / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True)
    (project / "package.json").write_text("{}", encoding="utf-8")
    expected_name = "biome.cmd" if sys.platform == "win32" else "biome"
    expected_bin = bin_dir / expected_name
    expected_bin.write_text("", encoding="utf-8")
    nested_file = project / "src" / "nested" / "app.ts"
    nested_file.parent.mkdir(parents=True)
    nested_file.write_text("export const x = 1;\n", encoding="utf-8")

    with patch("shutil.which", return_value=None):
        assert val._get_biome_command(str(nested_file), mode="lint") == (
            str(expected_bin),
            ["lint"],
        )


def test_js_ts_validator_resolve_project_root(tmp_path, monkeypatch):
    val = JsTsValidator()
    repo = tmp_path / "repo"
    bin_dir = repo / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True)
    (repo / "biome.json").write_text("{}", encoding="utf-8")
    local_biome = bin_dir / "biome"
    local_biome.write_text("", encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    new_nested = repo / "src" / "new_dir" / "app.ts"
    assert not new_nested.parent.exists()
    assert val._resolve_project_root(str(new_nested)) == repo

    with patch("shutil.which", return_value=None):
        assert val._get_biome_command(str(new_nested), mode="lint") == (
            str(local_biome),
            ["lint"],
        )

    assert val._resolve_project_root("") == Path.cwd()

    unmarked_nested = tmp_path / "unmarked" / "does_not_exist" / "app.ts"
    assert not unmarked_nested.parent.exists()
    assert val._resolve_project_root(str(unmarked_nested)) == Path.cwd()


def test_js_ts_validator_biome_discovery_platform_order(tmp_path, monkeypatch):
    val = JsTsValidator()
    bin_dir = tmp_path / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True)
    posix_bin = bin_dir / "biome"
    cmd_bin = bin_dir / "biome.cmd"
    exe_bin = bin_dir / "biome.exe"
    posix_bin.write_text("", encoding="utf-8")
    cmd_bin.write_text("", encoding="utf-8")

    target = str(tmp_path / "app.ts")
    with patch("shutil.which", return_value=None):
        # Windows: biome.cmd preferred over POSIX biome
        monkeypatch.setattr(sys, "platform", "win32")
        assert val._get_biome_command(target, mode="check") == (str(cmd_bin), ["check"])

        # Windows: biome.exe preferred over biome.cmd and POSIX biome
        exe_bin.write_text("", encoding="utf-8")
        assert val._get_biome_command(target, mode="check") == (str(exe_bin), ["check"])

        # POSIX: selects biome
        monkeypatch.setattr(sys, "platform", "linux")
        assert val._get_biome_command(target, mode="check") == (str(posix_bin), ["check"])


def test_json_validator_edge_cases():
    val = JsonValidator()

    # 1. Empty or whitespace content
    val.validate("", "config.json")
    val.validate("   \n\t ", "config.json")

    # 2. Already invalid original content skips validation
    val.validate("invalid {", "config.json", original_content="invalid {")

    # 3. .json5 with unquoted keys and comments
    val.validate("{ key: 'value', // comment\n }", "config.json5", original_content="{}")

    # 4. Fallback when json5 is None
    with patch("patchitright_mcp.validators.config_files.json5", None):
        val.validate('{"a": 1}', "config.jsonc")
        with pytest.raises(SyntaxValidationError):
            val.validate('{ bad: json }', "config.jsonc")


def test_toml_validator_edge_cases():
    val = TomlValidator()

    # 1. Empty content
    val.validate("", "config.toml")

    # 2. Already invalid original content skips validation
    val.validate("[invalid", "config.toml", original_content="[invalid")

    # 3. tomllib is None
    with patch("patchitright_mcp.validators.config_files.tomllib", None):
        val.validate("key = 'val'", "config.toml")

    # 4. Detailed error message parsing with line and column
    with pytest.raises(SyntaxValidationError) as exc:
        val.validate("key = [1, 2", "config.toml")
    assert "TOML Syntax Error" in str(exc.value)


def test_yaml_validator_edge_cases():
    val = YamlValidator()

    # 1. Empty content
    val.validate("", "config.yaml")

    # 2. Already invalid original content skips validation
    val.validate("key: : bad", "config.yaml", original_content="key: : bad")

    # 3. PyYAML not installed (ImportError)
    with patch.dict("sys.modules", {"yaml": None}):
        val.validate("key: val", "config.yaml")

    # 4. YAML without problem_mark (generic exception)
    with patch("yaml.safe_load", side_effect=Exception("Generic YAML fail")):
        with pytest.raises(SyntaxValidationError) as exc:
            val.validate("key: val", "config.yaml")
        assert "Generic YAML fail" in str(exc.value)


def test_js_ts_and_json_lint_stdin_zero_temp_files_and_flags(tmp_path):
    js_val = JsTsValidator()
    json_val = JsonValidator()

    ts_file = str(tmp_path / "app.ts")
    json_file = str(tmp_path / "config.json")
    ts_code = "let x = 1;\nconsole.log(x);\n"
    json_code = '{"a": 1, "a": 2}\n'

    with patch("shutil.which", side_effect=lambda cmd: "/usr/bin/biome" if cmd == "biome" else None), \
         patch("subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=1, stdout="app.ts:1:1 lint/style/useConst\n", stderr="")

        # Default mode ("check")
        warnings = js_val.lint(ts_code, ts_file)
        assert warnings == ["app.ts:1:1 lint/style/useConst"]
        cmd, kwargs = mock_run.call_args.args[0], mock_run.call_args.kwargs
        assert cmd == ["/usr/bin/biome", "check", f"--stdin-file-path={ts_file}"]
        assert kwargs["input"] == ts_code
        assert kwargs["shell"] is False
        assert list(tmp_path.iterdir()) == []

        # ignore_format=True -> "lint"
        js_val.lint(ts_code, ts_file, ignore_format=True)
        assert mock_run.call_args.args[0] == ["/usr/bin/biome", "lint", f"--stdin-file-path={ts_file}"]

        # ignore_codesmell=True -> "format"
        js_val.lint(ts_code, ts_file, ignore_codesmell=True)
        assert mock_run.call_args.args[0] == ["/usr/bin/biome", "format", f"--stdin-file-path={ts_file}"]

        # Both ignored -> short-circuits without spawning subprocess
        prev_calls = mock_run.call_count
        assert js_val.lint(ts_code, ts_file, ignore_format=True, ignore_codesmell=True) == []
        assert mock_run.call_count == prev_calls

        # JsonValidator.lint delegates to JsTsValidator.lint via stdin with zero temp files
        mock_run.return_value = MagicMock(returncode=1, stdout="config.json:1:10 duplicate key\n", stderr="")
        json_warnings = json_val.lint(json_code, json_file)
        assert json_warnings == ["config.json:1:10 duplicate key"]
        j_cmd, j_kwargs = mock_run.call_args.args[0], mock_run.call_args.kwargs
        assert j_cmd == ["/usr/bin/biome", "check", f"--stdin-file-path={json_file}"]
        assert j_kwargs["input"] == json_code
        assert list(tmp_path.iterdir()) == []


def test_js_ts_lint_cwd_resolution(tmp_path, monkeypatch):
    val = JsTsValidator()
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "biome.json").write_text("{}", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    not_yet_created_in_repo = repo / "src" / "new_dir" / "app.ts"
    assert not not_yet_created_in_repo.parent.exists()

    unmarked_not_yet_created = tmp_path / "unmarked" / "deep" / "app.ts"
    assert not unmarked_not_yet_created.parent.exists()

    with patch("shutil.which", side_effect=lambda cmd: "/usr/bin/biome" if cmd == "biome" else None), \
         patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")) as mock_run:
        val.lint("const x = 1;\n", str(not_yet_created_in_repo))
        assert mock_run.call_args.kwargs["cwd"] == repo

        val.lint("const x = 1;\n", str(unmarked_not_yet_created))
        assert mock_run.call_args.kwargs["cwd"] == Path.cwd()


def test_js_ts_lint_windows_cmd_safety_and_sanitization(monkeypatch):
    val = JsTsValidator()
    monkeypatch.setattr(sys, "platform", "win32")

    with patch("shutil.which", side_effect=lambda cmd: r"C:\tools\biome.cmd" if cmd == "biome" else None), \
         patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")) as mock_run, \
         patch("patchitright_mcp.validators.javascript.log_step", autospec=True) as mock_log:
        # 1. Benign filename passes unchanged
        val.lint("const a = 1;\n", "src/app.ts")
        cmd, kwargs = mock_run.call_args.args[0], mock_run.call_args.kwargs
        assert cmd == [r"C:\tools\biome.cmd", "check", "--stdin-file-path=src/app.ts"]
        assert kwargs.get("shell", False) is False
        assert kwargs.get("encoding") == "utf-8"
        assert kwargs.get("errors") == "replace"

        # 2. Adversarial filename with .ts extension -> sanitized to stdin.ts
        val.lint("const a = 1;\n", "a&calc.ts")
        cmd, kwargs = mock_run.call_args.args[0], mock_run.call_args.kwargs
        assert cmd == [r"C:\tools\biome.cmd", "check", "--stdin-file-path=stdin.ts"]
        assert kwargs.get("shell", False) is False
        assert kwargs.get("encoding") == "utf-8"
        assert kwargs.get("errors") == "replace"
        assert any("sanitized stdin-file-path to stdin.ts" in call.args[0] for call in mock_log.call_args_list)

        # 3. Extensionless adversarial filename -> sanitized to stdin.js
        val.lint("const a = 1;\n", "a&calc")
        cmd = mock_run.call_args.args[0]
        assert cmd == [r"C:\tools\biome.cmd", "check", "--stdin-file-path=stdin.js"]
        assert any("sanitized stdin-file-path to stdin.js" in call.args[0] for call in mock_log.call_args_list)


def test_js_ts_lint_timeout_and_oserror_degrade_gracefully():
    val = JsTsValidator()

    # TimeoutExpired
    with patch("shutil.which", side_effect=lambda cmd: "/usr/bin/biome" if cmd == "biome" else None), \
         patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd=["/usr/bin/biome"], timeout=10)) as mock_run, \
         patch("patchitright_mcp.validators.javascript.log_step", autospec=True) as mock_log:
        result = val.lint("const x = 1;\n", "app.ts")
        assert result == []
        assert mock_run.call_count == 1
        assert any("biome execution failed" in call.args[0] for call in mock_log.call_args_list)

    # OSError
    with patch("shutil.which", side_effect=lambda cmd: "/usr/bin/biome" if cmd == "biome" else None), \
         patch("subprocess.run", side_effect=OSError("spawn failed")) as mock_run, \
         patch("patchitright_mcp.validators.javascript.log_step", autospec=True) as mock_log:
        result = val.lint("const x = 1;\n", "app.ts")
        assert result == []
        assert mock_run.call_count == 1
        assert any("spawn failed" in call.args[0] for call in mock_log.call_args_list)


def test_js_ts_lint_output_cleaning_and_noise_filtering():
    val = JsTsValidator()
    raw_biome_output = (
        "<stdin>:1:1 lint/style/useConst\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        "  × This let declares a variable that is only assigned once.\n"
        "  │ 1 │ let x = 1;\n"
        "  │   │ ▲▲▲\n"
        "Checked 1 file in 2ms. No fixes applied.\n"
        "Found 1 warning.\n"
        "Skipped 1 emitted diagnostic.\n"
    )

    with patch("shutil.which", side_effect=lambda cmd: "/usr/bin/biome" if cmd == "biome" else None), \
         patch("subprocess.run", return_value=MagicMock(returncode=1, stdout="", stderr=raw_biome_output)):
        warnings = val.lint("let x = 1;\n", "src/app.ts")

    assert warnings == [
        "app.ts:1:1 lint/style/useConst",
        "  x This let declares a variable that is only assigned once.",
        "  | 1 | let x = 1;",
        "  |   | ^^^",
    ]
    assert all(w.isascii() for w in warnings)
    assert not any("Checked" in w or "Found" in w or "emitted" in w or "\u2501\u2501" in w for w in warnings)



