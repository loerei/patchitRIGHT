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


def test_js_ts_validator_mocked():
    val = JsTsValidator()
    
    # 1. Mock biome is found and validate succeeds
    with patch("shutil.which") as mock_which, patch("subprocess.run") as mock_run:
        mock_which.side_effect = lambda cmd, *args, **kwargs: "/usr/bin/biome" if cmd == "biome" else None
        
        # Valid original, valid new
        mock_run.returncode = 0
        mock_run.stdout = ""
        mock_run.stderr = ""
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        
        val.validate("const a = 1;", "app.ts", "const a = 1;")
        assert mock_run.call_count == 2 # 1 for original check, 1 for current check

    # 2. Mock biome is found and validate fails on syntax error
    with patch("shutil.which") as mock_which, patch("subprocess.run") as mock_run:
        mock_which.side_effect = lambda cmd, *args, **kwargs: "/usr/bin/biome" if cmd == "biome" else None
        
        # Valid original check passes (0)
        orig_res = MagicMock(returncode=0, stdout="", stderr="")
        # New check fails (1) with syntax error
        new_res = MagicMock(returncode=1, stdout="parse error: expected ';'", stderr="")
        mock_run.side_effect = [orig_res, new_res]
        
        with pytest.raises(SyntaxValidationError) as exc_info:
            val.validate("const a =", "app.ts", "const a = 1;")
        assert "Biome Syntax Error" in str(exc_info.value)

    # 3. Fallback to tree-sitter for JS files when biome is absent (never calls node)
    with patch("shutil.which") as mock_which, patch("subprocess.run") as mock_run:
        mock_which.side_effect = lambda cmd, *args, **kwargs: "/usr/bin/node" if cmd == "node" else None

        with pytest.raises(SyntaxValidationError) as exc_info:
            val.validate("const a =", "app.js", "const a = 1;")
        assert "Tree-sitter JS/TS Syntax Error" in str(exc_info.value)
        mock_run.assert_not_called()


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


def test_js_ts_validator_biome_warnings_only():
    val = JsTsValidator()
    with patch("shutil.which") as mock_which, patch("subprocess.run") as mock_run:
        mock_which.side_effect = lambda cmd, *args, **kwargs: "/usr/bin/biome" if cmd == "biome" else None
        
        # Valid original check passes (0)
        orig_res = MagicMock(returncode=0, stdout="", stderr="")
        # New check returns 1 (non-zero due to warnings), but only contains a lint warning, no syntax error
        biome_output = '{"summary":{"changed":0,"unchanged":1,"matches":0,"errors":0,"warnings":1,"infos":0},"diagnostics":[{"severity":"warning","message":"This let declares a variable that is only assigned once.","category":"lint/style/useConst"}],"command":"check"}'
        new_res = MagicMock(returncode=1, stdout=biome_output, stderr="")
        mock_run.side_effect = [orig_res, new_res]
        
        # This should NOT raise any SyntaxValidationError because there is no parse/syntax error
        val.validate("let x = 1; console.log(x);", "app.ts", "const x = 1;")
        assert mock_run.call_count == 2


def test_js_ts_validator_biome_original_warnings_only():
    val = JsTsValidator()
    with patch("shutil.which") as mock_which, patch("subprocess.run") as mock_run:
        mock_which.side_effect = lambda cmd, *args, **kwargs: "/usr/bin/biome" if cmd == "biome" else None
        
        # Original check returns 1 (warnings)
        biome_output = '{"summary":{"changed":0,"unchanged":1,"matches":0,"errors":0,"warnings":1,"infos":0},"diagnostics":[{"severity":"warning","message":"This let declares a variable that is only assigned once.","category":"lint/style/useConst"}],"command":"check"}'
        orig_res = MagicMock(returncode=1, stdout=biome_output, stderr="")
        new_res = MagicMock(returncode=0, stdout="", stderr="")
        mock_run.side_effect = [orig_res, new_res]
        
        # This should call the new check because original has no syntax error (so we do not skip validation)
        val.validate("const x = 1;", "app.ts", "let x = 1;")
        assert mock_run.call_count == 2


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
    assert "Syntax Error" in res["error"] or "Biome Syntax Error" in res["error"]
    assert res["line"] == 1
    assert isinstance(res["column"], int) and res["column"] >= 1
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


def test_js_ts_validator_syntax_error_sorting_and_text_fallback():
    val = JsTsValidator()

    # 1. Structured JSON diagnostics with sorting by line/column
    diagnostics = [
        {"category": "parse/error", "location": {"start": {"line": 10, "column": 5}}, "message": "second err"},
        {"category": "parse/error", "location": {"start": {"line": 2, "column": 3}}, "message": "first err"},
        {"category": "lint/style", "location": {"start": {"line": 1, "column": 1}}, "message": "lint warning"},
    ]
    earliest = val._find_json_syntax_error(diagnostics)
    assert earliest["message"] == "first err"

    # 2. Plain-text syntax error detection
    plain_output = "app.ts:5:12 parse ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n  × Expected a semicolon\n"
    res = val._find_text_syntax_error(plain_output, "app.ts")
    assert res is not None
    msg, line, col = res
    assert line == 5
    assert col == 12



