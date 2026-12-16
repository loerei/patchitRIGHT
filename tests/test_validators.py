import errno
import os
import subprocess
import sys
import threading
from pathlib import Path
import pytest
from unittest.mock import MagicMock, patch
from patchitright_mcp.validators import ValidationService, SyntaxValidationError
from patchitright_mcp.validators._tool_lookup import (
    ToolLookupCache,
    clear_tool_lookup_cache,
)
from patchitright_mcp.validators.python import PythonValidator
from patchitright_mcp.validators.javascript import JsTsValidator
from patchitright_mcp.validators.config_files import JsonValidator, TomlValidator, YamlValidator


@pytest.fixture(autouse=True)
def _reset_tool_lookup_cache():
    clear_tool_lookup_cache()
    try:
        yield
    finally:
        clear_tool_lookup_cache()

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
        target_file=str(f),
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
    with patch("yaml.load", side_effect=Exception("Generic YAML fail")):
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

        # 2b. Adversarial filename with .jsonc extension -> sanitized to stdin.jsonc
        val.lint('{"a": 1}\n', "a&calc.jsonc")
        cmd, kwargs = mock_run.call_args.args[0], mock_run.call_args.kwargs
        assert cmd == [r"C:\tools\biome.cmd", "check", "--stdin-file-path=stdin.jsonc"]
        assert kwargs.get("shell", False) is False
        assert kwargs.get("encoding") == "utf-8"
        assert kwargs.get("errors") == "replace"
        assert any("sanitized stdin-file-path to stdin.jsonc" in call.args[0] for call in mock_log.call_args_list)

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


class TestToolLookupCache:
    """Deterministic unit tests for ToolLookupCache (zero time.sleep)."""

    def test_init_rejects_invalid_bounds(self):
        invalid_kwargs = [
            {"max_entries": 0},
            {"max_entries": -1},
            {"max_entries": True},
            {"max_entries": False},
            {"max_entries": 1.5},
            {"racy_mtime_window_ns": -1},
            {"racy_mtime_window_ns": True},
            {"racy_mtime_window_ns": 1.5},
            {"ttl_seconds": -0.1},
            {"ttl_seconds": True},
            {"ttl_seconds": False},
            {"ttl_seconds": float("nan")},
            {"ttl_seconds": float("inf")},
            {"ttl_seconds": float("-inf")},
        ]
        for kwargs in invalid_kwargs:
            with pytest.raises(ValueError):
                ToolLookupCache(**kwargs)

    def test_negative_none_caching_ttl_and_lru_eviction(self):
        now = 100.0
        cache = ToolLookupCache(max_entries=2, ttl_seconds=30.0, clock=lambda: now)

        # Negative (None) lookup cached across 10 calls within TTL
        with patch("shutil.which", return_value=None) as mock_which:
            for _ in range(10):
                assert cache.resolve_which("biome") is None
            assert mock_which.call_count == 1

        # LRU eviction with max_entries=2
        cache.clear()
        with patch("shutil.which", side_effect=lambda cmd: f"/bin/{cmd}") as mock_which:
            assert cache.resolve_which("a") == "/bin/a"
            assert cache.resolve_which("b") == "/bin/b"
            # Touch "a" so "b" becomes LRU
            assert cache.resolve_which("a") == "/bin/a"
            assert mock_which.call_count == 2
            # Inserting "c" evicts "b", keeping "a"
            assert cache.resolve_which("c") == "/bin/c"
            assert cache.resolve_which("a") == "/bin/a"
            assert mock_which.call_count == 3
            assert cache.resolve_which("b") == "/bin/b"
            assert mock_which.call_count == 4

    def test_strict_half_open_ttl_and_zero_ttl_frozen_clock(self):
        now = 100.0
        cache_zero = ToolLookupCache(ttl_seconds=0.0, clock=lambda: now)
        with patch("shutil.which", return_value="/usr/bin/biome") as mock_which:
            assert cache_zero.resolve_which("biome") == "/usr/bin/biome"
            assert cache_zero.resolve_which("biome") == "/usr/bin/biome"
            assert mock_which.call_count == 2

        cache_boundary = ToolLookupCache(ttl_seconds=30.0, clock=lambda: now)
        with patch("shutil.which", return_value="/usr/bin/biome") as mock_which:
            assert cache_boundary.resolve_which("biome") == "/usr/bin/biome"
            now = 129.999
            assert cache_boundary.resolve_which("biome") == "/usr/bin/biome"
            assert mock_which.call_count == 1
            now = 130.0
            assert cache_boundary.resolve_which("biome") == "/usr/bin/biome"
            assert mock_which.call_count == 2

    def test_generation_guard_prevents_stale_write_after_clear(self, tmp_path):
        # 1. resolve_which mid-probe clear()
        cache_gen = ToolLookupCache(ttl_seconds=30.0, clock=lambda: 100.0)
        calls = 0

        def _which_with_mid_clear(cmd):
            nonlocal calls
            calls += 1
            if calls == 1:
                cache_gen.clear()
                return "/stale/biome"
            return "/fresh/biome"

        with patch("shutil.which", side_effect=_which_with_mid_clear):
            assert cache_gen.resolve_which("biome") == "/stale/biome"
            assert cache_gen.resolve_which("biome") == "/fresh/biome"
            assert cache_gen.resolve_which("biome") == "/fresh/biome"
            assert calls == 2

        # 2. resolve_local_bin mid-probe clear() inside Path.is_file
        bin_dir = tmp_path / "node_modules" / ".bin"
        bin_dir.mkdir(parents=True)
        local_biome = bin_dir / "biome"
        local_biome.write_text("", encoding="utf-8")
        st = os.stat(bin_dir)

        cache_local = ToolLookupCache(
            ttl_seconds=30.0,
            clock=lambda: 100.0,
            wall_clock_ns=lambda: st.st_mtime_ns + 1_000_000_000,
        )
        orig_is_file = Path.is_file
        probe_calls = 0

        def _is_file_with_mid_clear(self: Path) -> bool:
            nonlocal probe_calls
            if self.name == "biome":
                probe_calls += 1
                if probe_calls == 1:
                    cache_local.clear()
                    return False
            return orig_is_file(self)

        with patch.object(Path, "is_file", _is_file_with_mid_clear):
            assert cache_local.resolve_local_bin(tmp_path, ("biome",)) is None
            assert cache_local.resolve_local_bin(tmp_path, ("biome",)) == str(local_biome.resolve())
            assert cache_local.resolve_local_bin(tmp_path, ("biome",)) == str(local_biome.resolve())
            assert probe_calls == 2

    def test_which_arity_path_cwd_platform_isolation_and_unhashable_bypass(self, tmp_path, monkeypatch):
        cache = ToolLookupCache(ttl_seconds=30.0, clock=lambda: 100.0)

        # 1-arg lambda compatibility when path is None
        with patch("shutil.which", side_effect=lambda cmd: f"/one-arg/{cmd}"):
            assert cache.resolve_which("biome") == "/one-arg/biome"

        # path= forwarded only when path is not None
        seen_calls = []

        def _track_which(cmd, **kwargs):
            seen_calls.append((cmd, kwargs))
            return f"/found/{cmd}/{kwargs.get('path')}"

        with patch("shutil.which", side_effect=_track_which):
            assert cache.resolve_which("ruff", path="/venv/bin") == "/found/ruff//venv/bin"
            assert cache.resolve_which("ruff") == "/found/ruff/None"
            assert seen_calls == [("ruff", {"path": "/venv/bin"}), ("ruff", {})]

        # PATH unset (None) vs PATH="" vs explicit path="" isolation
        cache.clear()
        calls_env = 0

        def _env_which(cmd, **kwargs):
            nonlocal calls_env
            calls_env += 1
            return f"/hit/{calls_env}"

        with patch("shutil.which", side_effect=_env_which):
            monkeypatch.delenv("PATH", raising=False)
            assert cache.resolve_which("tool") == "/hit/1"
            monkeypatch.setenv("PATH", "")
            assert cache.resolve_which("tool") == "/hit/2"
            assert cache.resolve_which("tool", path="") == "/hit/3"
            assert calls_env == 3

        # os.getcwd() and sys.platform isolation
        dir_a = tmp_path / "dir_a"
        dir_b = tmp_path / "dir_b"
        dir_a.mkdir()
        dir_b.mkdir()
        cache.clear()
        calls_ctx = 0

        def _ctx_which(cmd):
            nonlocal calls_ctx
            calls_ctx += 1
            return f"/ctx/{calls_ctx}"

        with patch("shutil.which", side_effect=_ctx_which):
            monkeypatch.setattr(sys, "platform", "win32")
            monkeypatch.chdir(dir_a)
            assert cache.resolve_which("tool") == "/ctx/1"
            monkeypatch.chdir(dir_b)
            assert cache.resolve_which("tool") == "/ctx/2"
            monkeypatch.setattr(sys, "platform", "linux")
            assert cache.resolve_which("tool") == "/ctx/3"
            monkeypatch.setattr(sys, "platform", "darwin")
            assert cache.resolve_which("tool") == "/ctx/4"
            # Returning to (dir_b, win32) hits cached entry "/ctx/2"
            monkeypatch.setattr(sys, "platform", "win32")
            assert cache.resolve_which("tool") == "/ctx/2"

        # Unhashable callable bypasses cache without TypeError (preserving 1-arg / path= arity)
        class _UnhashableWhich:
            __hash__ = None  # type: ignore[assignment]

            def __init__(self):
                self.calls = []

            def __call__(self, cmd, **kwargs):
                self.calls.append((cmd, kwargs))
                return f"/unhashable/{cmd}"

        unhashable = _UnhashableWhich()
        with patch("shutil.which", unhashable):
            assert cache.resolve_which("biome") == "/unhashable/biome"
            assert cache.resolve_which("ruff", path="/venv") == "/unhashable/ruff"
            assert unhashable.calls == [("biome", {}), ("ruff", {"path": "/venv"})]

    def test_local_bin_cache_hit_utime_invalidation_racy_bypass_and_non_dir(self, tmp_path):
        # Non-directory node_modules/.bin returns None
        bad_root = tmp_path / "bad"
        (bad_root / "node_modules").mkdir(parents=True)
        (bad_root / "node_modules" / ".bin").write_text("not a dir", encoding="utf-8")
        cache = ToolLookupCache(ttl_seconds=30.0, clock=lambda: 100.0)
        assert cache.resolve_local_bin(bad_root, ("biome",)) is None

        # True cache hit outside racy window + invalidation after os.utime
        repo = tmp_path / "repo"
        bin_dir = repo / "node_modules" / ".bin"
        bin_dir.mkdir(parents=True)
        biome_bin = bin_dir / "biome"
        biome_bin.write_text("", encoding="utf-8")
        st = os.stat(bin_dir)

        wall_ns = st.st_mtime_ns + 1_000_000_000
        cache_aged = ToolLookupCache(
            ttl_seconds=30.0,
            clock=lambda: 100.0,
            wall_clock_ns=lambda: wall_ns,
        )
        orig_is_file = Path.is_file
        is_file_calls = 0

        def _spy_is_file(self: Path) -> bool:
            nonlocal is_file_calls
            if self.name == "biome":
                is_file_calls += 1
            return orig_is_file(self)

        with patch.object(Path, "is_file", _spy_is_file):
            assert cache_aged.resolve_local_bin(repo, ("biome",)) == str(biome_bin.resolve())
            assert cache_aged.resolve_local_bin(repo, ("biome",)) == str(biome_bin.resolve())
            assert is_file_calls == 1

            # Bump directory mtime -> cache invalidates and re-probes
            new_mtime_ns = st.st_mtime_ns + 5_000_000_000
            os.utime(bin_dir, ns=(st.st_atime_ns, new_mtime_ns))
            wall_ns = new_mtime_ns + 1_000_000_000
            assert cache_aged.resolve_local_bin(repo, ("biome",)) == str(biome_bin.resolve())
            assert is_file_calls == 2

        # Racy-mtime bypass within racy_mtime_window_ns sees rapid back-to-back binary creation
        racy_repo = tmp_path / "racy"
        racy_bin_dir = racy_repo / "node_modules" / ".bin"
        racy_bin_dir.mkdir(parents=True)
        racy_st = os.stat(racy_bin_dir)
        cache_racy = ToolLookupCache(
            ttl_seconds=30.0,
            clock=lambda: 100.0,
            wall_clock_ns=lambda: racy_st.st_mtime_ns + 10_000_000,
            racy_mtime_window_ns=200_000_000,
        )
        assert cache_racy.resolve_local_bin(racy_repo, ("biome",)) is None
        created_bin = racy_bin_dir / "biome"
        created_bin.write_text("", encoding="utf-8")
        assert cache_racy.resolve_local_bin(racy_repo, ("biome",)) == str(created_bin.resolve())

    def test_local_bin_permission_error_resilience_and_non_poisoning(self, tmp_path):
        # 1. Single-candidate transient PermissionError & recovery caching
        repo1 = tmp_path / "repo1"
        bin1 = repo1 / "node_modules" / ".bin"
        bin1.mkdir(parents=True)
        biome1 = bin1 / "biome"
        biome1.write_text("", encoding="utf-8")
        st1 = os.stat(bin1)

        cache1 = ToolLookupCache(
            ttl_seconds=30.0,
            clock=lambda: 100.0,
            wall_clock_ns=lambda: st1.st_mtime_ns + 1_000_000_000,
        )
        orig_is_file = Path.is_file
        calls1 = 0

        def _transient_perm_error(self: Path) -> bool:
            nonlocal calls1
            if self.name == "biome":
                calls1 += 1
                if calls1 == 1:
                    raise PermissionError(errno.EACCES, "denied")
            return orig_is_file(self)

        with patch.object(Path, "is_file", _transient_perm_error):
            assert cache1.resolve_local_bin(repo1, ("biome",)) is None
            assert cache1.resolve_local_bin(repo1, ("biome",)) == str(biome1.resolve())
            assert cache1.resolve_local_bin(repo1, ("biome",)) == str(biome1.resolve())
            assert calls1 == 2

        # 2. Multi-candidate precedence non-poisoning ("biome.cmd", "biome")
        repo2 = tmp_path / "repo2"
        bin2 = repo2 / "node_modules" / ".bin"
        bin2.mkdir(parents=True)
        biome2_cmd = bin2 / "biome.cmd"
        biome2_posix = bin2 / "biome"
        biome2_cmd.write_text("", encoding="utf-8")
        biome2_posix.write_text("", encoding="utf-8")
        st2 = os.stat(bin2)

        cache2 = ToolLookupCache(
            ttl_seconds=30.0,
            clock=lambda: 100.0,
            wall_clock_ns=lambda: st2.st_mtime_ns + 1_000_000_000,
        )
        cmd_attempts = 0

        def _first_candidate_perm_error(self: Path) -> bool:
            nonlocal cmd_attempts
            if self.name == "biome.cmd":
                cmd_attempts += 1
                if cmd_attempts == 1:
                    raise PermissionError(errno.EACCES, "denied")
            return orig_is_file(self)

        with patch.object(Path, "is_file", _first_candidate_perm_error):
            assert cache2.resolve_local_bin(repo2, ("biome.cmd", "biome")) == str(biome2_posix.resolve())
            assert cache2.resolve_local_bin(repo2, ("biome.cmd", "biome")) == str(biome2_cmd.resolve())

        # 3. Racy-mtime bypass PermissionError resilience
        cache3 = ToolLookupCache(
            ttl_seconds=30.0,
            clock=lambda: 100.0,
            wall_clock_ns=lambda: st1.st_mtime_ns,
        )

        def _always_perm_error(self: Path) -> bool:
            if self.name == "biome":
                raise PermissionError(errno.EACCES, "denied")
            return orig_is_file(self)

        with patch.object(Path, "is_file", _always_perm_error):
            assert cache3.resolve_local_bin(repo1, ("biome",)) is None

    def test_lock_free_probe_concurrency_barrier(self, tmp_path):
        # 1. resolve_which runs shutil.which outside the cache lock
        cache_which = ToolLookupCache(ttl_seconds=30.0, clock=lambda: 100.0)
        barrier_which = threading.Barrier(2, timeout=5.0)
        results_which: dict[str, str | None] = {}
        errors_which: list[BaseException] = []

        def _concurrent_which(cmd):
            barrier_which.wait()
            return f"/bin/{cmd}"

        def _worker_which(name: str):
            try:
                results_which[name] = cache_which.resolve_which(name)
            except BaseException as exc:  # noqa: BLE001
                errors_which.append(exc)

        with patch("shutil.which", side_effect=_concurrent_which):
            t1 = threading.Thread(target=_worker_which, args=("tool_a",))
            t2 = threading.Thread(target=_worker_which, args=("tool_b",))
            t1.start()
            t2.start()
            try:
                t1.join(timeout=5.0)
                t2.join(timeout=5.0)
            finally:
                t1.join(timeout=5.0)
                t2.join(timeout=5.0)

        assert not errors_which
        assert results_which == {"tool_a": "/bin/tool_a", "tool_b": "/bin/tool_b"}

        # 2. resolve_local_bin runs Path.is_file outside the cache lock
        root_a = tmp_path / "root_a"
        root_b = tmp_path / "root_b"
        bin_a = root_a / "node_modules" / ".bin"
        bin_b = root_b / "node_modules" / ".bin"
        bin_a.mkdir(parents=True)
        bin_b.mkdir(parents=True)
        exe_a = bin_a / "biome"
        exe_b = bin_b / "biome"
        exe_a.write_text("", encoding="utf-8")
        exe_b.write_text("", encoding="utf-8")
        max_mtime = max(os.stat(bin_a).st_mtime_ns, os.stat(bin_b).st_mtime_ns)

        cache_local = ToolLookupCache(
            ttl_seconds=30.0,
            clock=lambda: 100.0,
            wall_clock_ns=lambda: max_mtime + 1_000_000_000,
        )
        barrier_local = threading.Barrier(2, timeout=5.0)
        orig_is_file = Path.is_file
        results_local: dict[str, str | None] = {}
        errors_local: list[BaseException] = []

        def _concurrent_is_file(self: Path) -> bool:
            if self.name == "biome":
                barrier_local.wait()
            return orig_is_file(self)

        def _worker_local(label: str, root: Path):
            try:
                results_local[label] = cache_local.resolve_local_bin(root, ("biome",))
            except BaseException as exc:  # noqa: BLE001
                errors_local.append(exc)

        with patch.object(Path, "is_file", _concurrent_is_file):
            t1 = threading.Thread(target=_worker_local, args=("a", root_a))
            t2 = threading.Thread(target=_worker_local, args=("b", root_b))
            t1.start()
            t2.start()
            try:
                t1.join(timeout=5.0)
                t2.join(timeout=5.0)
            finally:
                t1.join(timeout=5.0)
                t2.join(timeout=5.0)

        assert not errors_local
        assert results_local == {"a": str(exe_a.resolve()), "b": str(exe_b.resolve())}


def test_python_validator_lint_cache_reuse_and_two_tier_fallback():
    val = PythonValidator()
    venv_dir = str(Path(sys.executable).parent)

    # 1. Venv-hit case: 5 calls -> 1 shutil.which call, 5 subprocess.run calls
    clear_tool_lookup_cache()
    with patch(
        "shutil.which",
        side_effect=lambda cmd, path=None: "/venv/bin/ruff" if cmd == "ruff" and path == venv_dir else None,
    ) as mock_which, patch(
        "subprocess.run",
        return_value=MagicMock(returncode=0, stdout="", stderr=""),
    ) as mock_run:
        for _ in range(5):
            assert val.lint("import os\n", "app.py") == []
        assert mock_which.call_count == 1
        assert mock_run.call_count == 5
        assert mock_run.call_args.args[0][0] == "/venv/bin/ruff"

    # 2. Venv-miss -> global-PATH fallback: 5 calls -> 2 shutil.which calls (1 venv miss + 1 global hit)
    clear_tool_lookup_cache()
    with patch(
        "shutil.which",
        side_effect=lambda cmd, path=None: None if path is not None else "/usr/bin/ruff",
    ) as mock_which, patch(
        "subprocess.run",
        return_value=MagicMock(returncode=0, stdout="", stderr=""),
    ) as mock_run:
        for _ in range(5):
            assert val.lint("import os\n", "app.py") == []
        assert mock_which.call_count == 2
        assert mock_run.call_count == 5
        assert mock_run.call_args.args[0][0] == "/usr/bin/ruff"


def test_js_ts_validator_lint_repeated_call_cache_reuse(tmp_path):
    val = JsTsValidator()
    ts_file = str(tmp_path / "app.ts")

    # 1. Negative miss (absent Biome)
    clear_tool_lookup_cache()
    with patch("shutil.which", return_value=None) as mock_which, patch("subprocess.run") as mock_run:
        for _ in range(5):
            assert val.lint("const x = 1;\n", ts_file) == []
        assert mock_which.call_count == 1
        assert mock_run.call_count == 0

    # 2. Positive hit
    clear_tool_lookup_cache()
    with patch("shutil.which", return_value="/usr/bin/biome") as mock_which, patch(
        "subprocess.run",
        return_value=MagicMock(returncode=0, stdout="", stderr=""),
    ) as mock_run:
        for _ in range(5):
            assert val.lint("const x = 1;\n", ts_file) == []
        assert mock_which.call_count == 1
        assert mock_run.call_count == 5


def test_js_ts_validator_get_biome_command_override_tiers_and_project_root_dedup(tmp_path):
    ts_file = str(tmp_path / "app.ts")

    # 1. 2-arg override (self, filename="", mode="check") returning command
    class _TwoArgOverride(JsTsValidator):
        def _get_biome_command(self, filename: str = "", mode: str = "check"):
            return ("/usr/bin/biome", [mode])

    with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")) as mock_run:
        _TwoArgOverride().lint("const x = 1;\n", ts_file, ignore_format=True)
        assert mock_run.call_args.args[0] == ["/usr/bin/biome", "lint", f"--stdin-file-path={ts_file}"]
        _TwoArgOverride().lint("const x = 1;\n", ts_file, ignore_codesmell=True)
        assert mock_run.call_args.args[0] == ["/usr/bin/biome", "format", f"--stdin-file-path={ts_file}"]

    # 2. 2-arg override returning None
    class _TwoArgNoneOverride(JsTsValidator):
        def _get_biome_command(self, filename: str = "", mode: str = "check"):
            return None

    with patch("subprocess.run") as mock_run:
        assert _TwoArgNoneOverride().lint("const x = 1;\n", ts_file) == []
        assert mock_run.call_count == 0

    # 3. Legacy 1-arg override (self, filename="")
    class _OneArgOverride(JsTsValidator):
        def _get_biome_command(self, filename: str = ""):
            return ("/usr/bin/biome", ["check"])

    with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")) as mock_run:
        _OneArgOverride().lint("const x = 1;\n", ts_file)
        assert mock_run.call_args.args[0] == ["/usr/bin/biome", "check", f"--stdin-file-path={ts_file}"]

    # 4. Local-binary _resolve_project_root deduplication (called once per lint)
    clear_tool_lookup_cache()
    bin_dir = tmp_path / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True)
    local_name = "biome.cmd" if sys.platform == "win32" else "biome"
    local_bin = bin_dir / local_name
    local_bin.write_text("", encoding="utf-8")

    val = JsTsValidator()
    orig_resolve = val._resolve_project_root
    with patch("shutil.which", return_value=None), patch(
        "subprocess.run",
        return_value=MagicMock(returncode=0, stdout="", stderr=""),
    ) as mock_run, patch.object(val, "_resolve_project_root", wraps=orig_resolve) as spy_root:
        val.lint("const x = 1;\n", ts_file)
        assert spy_root.call_count == 1
        assert mock_run.call_args.args[0][0] == str(local_bin.resolve())
        assert mock_run.call_args.kwargs["cwd"] == tmp_path.resolve()


def test_js_ts_lint_format_mode_state_matrix():
    val = JsTsValidator()
    code = "const x = 1;\n"

    with patch("shutil.which", return_value="/usr/bin/biome"), patch("subprocess.run") as mock_run:
        # 1. rc=0 with formatted source on stdout and empty / None / whitespace stderr -> []
        for stderr_val in ("", None, "   \n"):
            mock_run.return_value = MagicMock(
                returncode=0,
                stdout="const x = 1;\n",
                stderr=stderr_val,
            )
            assert val.lint(code, "app.ts", ignore_codesmell=True) == []

        # 2. rc=0 with non-empty stderr -> stderr preserved with <stdin> normalized, stdout ignored
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="const x = 1;\n",
            stderr="<stdin>:1:1 format warning\n",
        )
        assert val.lint(code, "app.ts", ignore_codesmell=True) == ["app.ts:1:1 format warning"]

        # 3a. rc=1 with diagnostic on stderr
        mock_run.return_value = MagicMock(
            returncode=1,
            stdout="",
            stderr="<stdin>:1:1 Formatter would have printed...\n",
        )
        warnings_stderr = val.lint(code, "app.ts", ignore_codesmell=True)
        assert warnings_stderr == ["app.ts:1:1 Formatter would have printed..."]

        # 3b. rc=1 with diagnostic on stdout and empty or whitespace-only stderr
        for stderr_val in ("", "  \n"):
            mock_run.return_value = MagicMock(
                returncode=1,
                stdout="<stdin>:1:1 Formatter would have printed...\n",
                stderr=stderr_val,
            )
            warnings_stdout = val.lint(code, "app.ts", ignore_codesmell=True)
            assert warnings_stdout == ["app.ts:1:1 Formatter would have printed..."]


class TestValidateNewFirstAndYamlLoader:
    """Validate-new-first matrix across Python, YAML (CSafeLoader/SafeLoader), JSON, and TOML."""

    def test_yaml_validate_new_first_loader_selection_and_unsafe_tag_rejection(self, monkeypatch):
        import yaml

        val = YamlValidator()
        orig_yaml_load = yaml.load
        unsafe_payload = "!!python/object/apply:os.system ['echo pwned']"

        modes = []
        if hasattr(yaml, "CSafeLoader"):
            modes.append(("csafeloader", yaml.CSafeLoader, False))
        modes.append(("safeloader", yaml.SafeLoader, True))

        for _label, expected_loader, delete_c_loader in modes:
            if delete_c_loader:
                monkeypatch.delattr(yaml, "CSafeLoader", raising=False)

            seen_loaders = []

            def _spy_yaml_load(stream, *args, **kwargs):
                seen_loaders.append(kwargs.get("Loader"))
                return orig_yaml_load(stream, *args, **kwargs)

            with patch("yaml.load", side_effect=_spy_yaml_load) as spy_load:
                # (a) Valid content + non-empty original_content -> 1 parse
                val.validate("key: 1\n", "config.yaml", original_content="key: 0\n")
                assert spy_load.call_count == 1

                # (b) Invalid content + valid original_content -> 2 parses + SyntaxValidationError
                spy_load.reset_mock()
                with pytest.raises(SyntaxValidationError):
                    val.validate("key: [unclosed\n", "config.yaml", original_content="key: 0\n")
                assert spy_load.call_count == 2

                # (c) Invalid content + invalid original_content -> 2 parses + silent return
                spy_load.reset_mock()
                val.validate("key: [unclosed\n", "config.yaml", original_content="bad: [also\n")
                assert spy_load.call_count == 2

                # (d1) Adversarial unsafe tag with empty original_content -> 1 parse + SyntaxValidationError
                spy_load.reset_mock()
                with pytest.raises(SyntaxValidationError):
                    val.validate(unsafe_payload, "config.yaml", original_content="")
                assert spy_load.call_count == 1

                # (d2) Adversarial unsafe tag with valid original_content -> 2 parses + SyntaxValidationError
                spy_load.reset_mock()
                with pytest.raises(SyntaxValidationError):
                    val.validate(unsafe_payload, "config.yaml", original_content="key: val\n")
                assert spy_load.call_count == 2

            assert seen_loaders
            assert all(loader is expected_loader for loader in seen_loaders)

    def test_python_validate_new_first_and_py310_null_byte_value_error(self):
        from patchitright_mcp.validators import python as python_validator_mod

        val = PythonValidator()
        orig_ast_parse = python_validator_mod.ast.parse

        with patch("patchitright_mcp.validators.python.ast.parse", side_effect=orig_ast_parse) as spy_parse:
            # (a) Valid content + non-empty original_content -> 1 parse
            val.validate("x = 1\n", "app.py", original_content="x = 0\n")
            assert spy_parse.call_count == 1

            # (b) Invalid content + valid original_content -> 2 parses + SyntaxValidationError
            spy_parse.reset_mock()
            with pytest.raises(SyntaxValidationError):
                val.validate("def broken(:\n", "app.py", original_content="x = 0\n")
            assert spy_parse.call_count == 2

            # (c) Invalid content + invalid original_content -> 2 parses + silent return
            spy_parse.reset_mock()
            val.validate("def broken(:\n", "app.py", original_content="def also_broken(:\n")
            assert spy_parse.call_count == 2

        # Version-independent Python 3.10 null-byte ValueError handling
        def _py310_null_byte_parse(src, *args, **kwargs):
            if "\x00" in src:
                raise ValueError("source code string cannot contain null bytes")
            return orig_ast_parse(src, *args, **kwargs)

        with patch("patchitright_mcp.validators.python.ast.parse", side_effect=_py310_null_byte_parse) as spy_parse:
            # 1. Null byte in content, valid original_content -> SyntaxValidationError(line=None, column=None), 2 parses
            with pytest.raises(SyntaxValidationError) as exc_info:
                val.validate("x = 1\x00\n", "app.py", original_content="x = 1\n")
            assert exc_info.value.filename == "app.py"
            assert exc_info.value.line is None
            assert exc_info.value.column is None
            assert "null bytes" in str(exc_info.value)
            assert spy_parse.call_count == 2

            # 2. Null byte in BOTH content and original_content -> silent return, +2 parses
            val.validate("x = 1\x00\n", "app.py", original_content="y = 2\x00\n")
            assert spy_parse.call_count == 4

    def test_json_and_toml_validate_new_first_matrix(self):
        from patchitright_mcp.validators import config_files

        # JsonValidator with commented .jsonc payloads via json5.loads spy
        assert config_files.json5 is not None
        jval = JsonValidator()
        orig_json5_loads = config_files.json5.loads
        valid_jsonc = '{\n  // ok\n  "a": 1,\n}'
        invalid_jsonc = '{\n  // bad\n  "a": \n}'

        with patch("patchitright_mcp.validators.config_files.json5.loads", side_effect=orig_json5_loads) as spy_json5:
            # (a) Valid content + non-empty original_content -> 1 parse
            jval.validate(valid_jsonc, "tsconfig.jsonc", original_content=valid_jsonc)
            assert spy_json5.call_count == 1

            # (b) Invalid content + valid original_content -> 2 parses + SyntaxValidationError
            spy_json5.reset_mock()
            with pytest.raises(SyntaxValidationError):
                jval.validate(invalid_jsonc, "tsconfig.jsonc", original_content=valid_jsonc)
            assert spy_json5.call_count == 2

            # (c) Invalid content + invalid original_content -> 2 parses + silent return
            spy_json5.reset_mock()
            jval.validate(invalid_jsonc, "tsconfig.jsonc", original_content=invalid_jsonc)
            assert spy_json5.call_count == 2

        # TomlValidator via tomllib.loads spy
        if config_files.tomllib is not None:
            tval = TomlValidator()
            orig_toml_loads = config_files.tomllib.loads
            with patch("patchitright_mcp.validators.config_files.tomllib.loads", side_effect=orig_toml_loads) as spy_toml:
                # (a) Valid content + non-empty original_content -> 1 parse
                tval.validate('a = 1\n', "config.toml", original_content='a = 0\n')
                assert spy_toml.call_count == 1

                # (b) Invalid content + valid original_content -> 2 parses + SyntaxValidationError
                spy_toml.reset_mock()
                with pytest.raises(SyntaxValidationError):
                    tval.validate('a = [1\n', "config.toml", original_content='a = 0\n')
                assert spy_toml.call_count == 2

                # (c) Invalid content + invalid original_content -> 2 parses + silent return
                spy_toml.reset_mock()
                tval.validate('a = [1\n', "config.toml", original_content='b = [2\n')
                assert spy_toml.call_count == 2


def test_validation_service_jsonc_json5_routing_fastpath_and_linter_suggestions():
    from patchitright_mcp.self_mod_safety import _get_linter_suggestion
    from patchitright_mcp.validators import config_files

    service = ValidationService()
    valid_jsonc = '{\n  // comment\n  "a": 1,\n}'
    valid_json5 = "{ key: 'value', }"

    # Case-insensitive .jsonc and .json5 routing with trailing commas before '}'
    for fname in ("tsconfig.jsonc", "TSCONFIG.JSONC"):
        service.validate_file(fname, valid_jsonc)
        with pytest.raises(SyntaxValidationError):
            service.validate_file(fname, '{"a": }')

    for fname in ("config.json5", "CONFIG.JSON5"):
        service.validate_file(fname, valid_json5)
        with pytest.raises(SyntaxValidationError):
            service.validate_file(fname, "{ key: }")

    # Negative control: standard .json still rejects trailing commas
    with pytest.raises(SyntaxValidationError):
        service.validate_file("config.json", '{"a": 1,}')

    # C-accelerated json.loads fast-path bypasses pure-Python json5.loads on comment-free payloads
    assert config_files.json5 is not None
    orig_json5_loads = config_files.json5.loads
    with patch("patchitright_mcp.validators.config_files.json5.loads", side_effect=orig_json5_loads) as spy_json5:
        for fname in ("tsconfig.jsonc", "TSCONFIG.JSONC", "config.json5", "CONFIG.JSON5"):
            service.validate_file(fname, '{"compilerOptions": {"strict": true}}')
        assert spy_json5.call_count == 0

        # Commented / trailing-comma .jsonc falls back to json5.loads
        service.validate_file("tsconfig.jsonc", valid_jsonc)
        assert spy_json5.call_count == 1

    # Symmetrical Biome linter suggestions for JS/TS/JSONC/JSON5 extensions
    for ext in (".jsonc", ".json5", ".mjs", ".cjs", ".mts", ".cts"):
        suggestion = _get_linter_suggestion(f"project/file{ext}")
        assert "@biomejs/biome" in suggestion


def test_jsts_validator_reuses_thread_local_treesitter_parser(monkeypatch):
    import tree_sitter_language_pack

    orig_get_parser = tree_sitter_language_pack.get_parser

    class _SpyGetParser:
        def __init__(self) -> None:
            self.call_count = 0

        def __call__(self, lang: str):
            self.call_count += 1
            return orig_get_parser(lang)

    spy = _SpyGetParser()
    monkeypatch.setattr("tree_sitter_language_pack.get_parser", spy)

    val = JsTsValidator()
    val.validate("const a: number = 1;\n", "a.ts")
    val.validate("const a: number = 1;\n", "a.ts")
    with pytest.raises(SyntaxValidationError):
        val.validate("const a: number = ;\n", "a.ts")

    assert spy.call_count == 1


def test_validation_service_lint_file_short_circuits_when_cancelled():
    from patchitright_mcp.retry_stash import set_current_cancel_event

    ev = threading.Event()
    ev.set()
    service = ValidationService()

    try:
        set_current_cancel_event(ev)
        with (
            patch("subprocess.run") as mock_run,
            patch.object(PythonValidator, "lint") as mock_py_lint,
            patch.object(JsTsValidator, "lint") as mock_js_lint,
        ):
            assert service.lint_file("app.py", "import os\n") == []
            assert service.lint_file("app.ts", "const x = 1;\n") == []
            assert mock_run.call_count == 0
            assert mock_py_lint.call_count == 0
            assert mock_js_lint.call_count == 0
    finally:
        set_current_cancel_event(None)







