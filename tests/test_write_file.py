import os
import shutil
import tempfile
from pathlib import Path
import pytest

from patchitright_mcp.patch_file import write_file, apply_last_dry_run


@pytest.fixture
def temp_workspace():
    """Create a temporary directory for workspace testing."""
    temp_dir = tempfile.mkdtemp()
    old_cwd = os.getcwd()
    os.chdir(temp_dir)
    # Create an anchor file to make it a workspace root
    Path(".patchitRIGHT").touch()
    
    yield Path(temp_dir)
    
    os.chdir(old_cwd)
    try:
        shutil.rmtree(temp_dir)
    except Exception:
        pass


def test_write_file_new(temp_workspace):
    # Test writing a new file in the workspace
    target = str(temp_workspace / 'new_file.py')
    code = "def hello():\n    print('hello')\n"
    res = write_file(target_file=target, code_content=code, allow_overwrite=False)
    
    assert res.get("success") is True
    assert "dryRun" not in res
    assert res.get("action") == "create"
    assert "message" not in res
    
    # Verify file was written
    target_path = temp_workspace / target
    assert target_path.exists()
    assert target_path.read_text(encoding="utf-8") == code


def test_write_file_existing_block(temp_workspace):
    target = str(temp_workspace / 'existing.py')
    target_path = temp_workspace / target
    target_path.write_text("orig_content", encoding="utf-8")
    
    # Try writing without allow_overwrite
    res = write_file(target_file=target, code_content="new_content", allow_overwrite=False)
    assert "error" in res
    assert "already exists" in res["error"]
    assert target_path.read_text(encoding="utf-8") == "orig_content"


def test_write_file_existing_overwrite(temp_workspace):
    target = str(temp_workspace / 'existing.py')
    target_path = temp_workspace / target
    target_path.write_text("orig_content", encoding="utf-8")
    
    # Try writing with allow_overwrite
    res = write_file(target_file=target, code_content="new_content", allow_overwrite=True)
    assert res.get("success") is True
    assert res.get("action") == "overwrite"
    assert "message" not in res
    assert target_path.read_text(encoding="utf-8") == "new_content"


def test_write_file_auto_create_parents(temp_workspace):
    target = str(temp_workspace / 'sub/dir/new_file.py')
    code = "print('hello')\n"
    res = write_file(target_file=target, code_content=code, allow_overwrite=False)
    
    assert res.get("success") is True
    target_path = temp_workspace / target
    assert target_path.exists()
    assert target_path.read_text(encoding="utf-8") == code


def test_write_file_syntax_error(temp_workspace):
    target = str(temp_workspace / 'bad.py')
    # Invalid python code (missing paren)
    code = "print('hello'\n"
    res = write_file(target_file=target, code_content=code, allow_overwrite=False)
    
    assert "error" in res
    assert "Syntax Error" in res["error"]
    assert not (temp_workspace / target).exists()


def test_write_file_bypass_validation(temp_workspace):
    target = str(temp_workspace / 'bad.py')
    code = "print('hello'\n"
    res = write_file(target_file=target, code_content=code, allow_overwrite=False, bypass_validation=True)
    
    assert res.get("success") is True
    assert (temp_workspace / target).exists()
    assert (temp_workspace / target).read_text(encoding="utf-8") == code


def test_write_file_dry_run_and_apply(temp_workspace):
    target = str(temp_workspace / 'dry_run_test.py')
    code = "x = 42\n"
    
    # Dry run
    res = write_file(target_file=target, code_content=code, allow_overwrite=False, dry_run=True)
    assert res.get("success") is True
    assert res.get("dryRun") is True
    assert res.get("action") == "create"
    assert "+x = 42" in res.get("diff_content", "")
    assert "message" not in res
    assert "run_id" in res
    
    target_path = temp_workspace / target
    assert not target_path.exists()
    
    # Apply dry run
    apply_res = apply_last_dry_run(res["run_id"])
    assert apply_res.get("success") is True
    assert target_path.exists()
    assert target_path.read_text(encoding="utf-8") == code


def test_write_file_es_module_js_node_fallback(temp_workspace, monkeypatch):
    """Test writing ES Module .js file when Biome is unavailable and tree-sitter validates syntax."""
    from patchitright_mcp.validators.javascript import JsTsValidator
    monkeypatch.setattr(JsTsValidator, "_get_biome_command", lambda self, filename="", mode="check": None)

    # Set up package.json with "type": "module"
    pkg_json = temp_workspace / "package.json"
    pkg_json.write_text('{"type": "module"}', encoding="utf-8")

    target = str(temp_workspace / 'bin/agents.js')
    code = "#!/usr/bin/env node\nimport fs from 'node:fs';\nimport path from 'node:path';\nexport function run() { return fs; }\n"

    res = write_file(target_file=target, code_content=code, allow_overwrite=False)
    assert res.get("success") is True
    assert res.get("target_file") == os.path.normpath(target)
    assert res.get("diff_content") is None
    assert res.get("occurrences") == 1
    assert res.get("modified_files") is None
    target_path = temp_workspace / target
    assert target_path.exists()
    assert target_path.read_text(encoding="utf-8") == code


def test_write_file_mjs_and_cjs_syntax(temp_workspace, monkeypatch):
    """Test syntax validation for .mjs and .cjs extensions when Biome is unavailable."""
    from patchitright_mcp.validators.javascript import JsTsValidator
    monkeypatch.setattr(JsTsValidator, "_get_biome_command", lambda self, filename="", mode="check": None)

    # Valid .mjs file
    mjs_target = str(temp_workspace / 'module.mjs')
    mjs_code = "import fs from 'node:fs';\nexport default fs;\n"
    res_mjs = write_file(target_file=mjs_target, code_content=mjs_code, allow_overwrite=False)
    assert res_mjs.get("success") is True

    # Valid .cjs file
    cjs_target = str(temp_workspace / 'script.cjs')
    cjs_code = "const fs = require('node:fs');\nmodule.exports = fs;\n"
    res_cjs = write_file(target_file=cjs_target, code_content=cjs_code, allow_overwrite=False)
    assert res_cjs.get("success") is True

    # Invalid .mjs file (syntax error)
    bad_mjs_target = str(temp_workspace / 'bad.mjs')
    bad_mjs_code = "import { from 'node:fs';\n"
    res_bad = write_file(target_file=bad_mjs_target, code_content=bad_mjs_code, allow_overwrite=False)
    assert "error" in res_bad
    assert "Syntax Error" in res_bad["error"]
    assert res_bad.get("target_file") == os.path.normpath(bad_mjs_target)
    assert res_bad.get("diff_content") is None
    assert res_bad.get("occurrences") is None
    assert res_bad.get("modified_files") is None


def test_write_file_pure_copy_and_binary_copy(temp_workspace):
    """write_file copies text files (validated) and binary files cleanly, including dry-run apply."""
    src_text = temp_workspace / "src_mod.py"
    src_text.write_text("def greet():\n    return 'hi'\n", encoding="utf-8")

    res_text = write_file(target_file=str(temp_workspace / 'dst_mod.py'), source_file=str(temp_workspace / 'src_mod.py'))
    assert res_text["success"] is True
    assert (temp_workspace / "dst_mod.py").read_text(encoding="utf-8") == src_text.read_text(encoding="utf-8")
    assert src_text.exists()

    raw_bytes = b"\x89PNG\r\n\x1a\n\x00\x01\x02\xff\xfe"
    src_bin = temp_workspace / "asset.bin"
    src_bin.write_bytes(raw_bytes)

    dry_res = write_file(target_file=str(temp_workspace / 'copied/asset.bin'), source_file=str(temp_workspace / 'asset.bin'), dry_run=True)
    assert dry_res["success"] is True
    assert dry_res["dryRun"] is True
    assert "Binary file" in dry_res["diff_content"]
    assert not (temp_workspace / "copied/asset.bin").exists()

    apply_res = apply_last_dry_run(dry_res["run_id"])
    assert apply_res["success"] is True
    assert (temp_workspace / "copied/asset.bin").read_bytes() == raw_bytes


def test_write_file_move_with_delete_source_dry_run_and_apply(temp_workspace):
    """delete_source=True atomically unlinks source_file on whole-file copy and blocks on partial slices."""
    src = temp_workspace / "old_name.py"
    src.write_text("VALUE = 1\nNEXT = 2\n", encoding="utf-8")

    err_slice = write_file(
        target_file=str(temp_workspace / 'sliced.py'),
        source_file=str(temp_workspace / 'old_name.py'),
        source_start_line=1,
        source_end_line=1,
        delete_source=True,
    )
    assert "error" in err_slice
    assert src.exists()

    dry_move = write_file(
        target_file=str(temp_workspace / 'moved/new_name.py'),
        source_file=str(temp_workspace / 'old_name.py'),
        delete_source=True,
        dry_run=True,
    )
    assert dry_move["success"] is True
    assert dry_move["dryRun"] is True
    assert src.exists()
    assert not (temp_workspace / "moved/new_name.py").exists()

    applied = apply_last_dry_run(dry_move["run_id"])
    assert applied["success"] is True
    assert not src.exists()
    assert (temp_workspace / "moved/new_name.py").read_text(encoding="utf-8") == "VALUE = 1\nNEXT = 2\n"


def test_write_file_copy_then_patch_and_line_slice_cut_source(temp_workspace):
    """write_file supports inline copy-then-patch transforms, anchored line slices, and atomic cut_source."""
    src = temp_workspace / "monolith.py"
    src.write_text(
        "def keep_first():\n"
        "    return 1\n"
        "\n"
        "def extracted_helper(x):\n"
        "    return x + 10\n",
        encoding="utf-8",
    )

    res_patch = write_file(
        target_file=str(temp_workspace / 'copy_patched.py'),
        source_file=str(temp_workspace / 'monolith.py'),
        replacements=[
            {"search_content": "return 1", "replace_content": "return 99"},
            {"search_content": "return x + 10", "replace_content": "return x + 20"},
        ],
    )
    assert res_patch["success"] is True
    assert "return 99" in (temp_workspace / "copy_patched.py").read_text(encoding="utf-8")
    assert "return 1\n" in src.read_text(encoding="utf-8")

    bad_anchor = write_file(
        target_file=str(temp_workspace / 'helper.py'),
        source_file=str(temp_workspace / 'monolith.py'),
        source_start_line=4,
        source_end_line=5,
        source_start_anchor="def missing_fn",
        cut_source=True,
    )
    assert "error" in bad_anchor
    assert not (temp_workspace / "helper.py").exists()
    assert "extracted_helper" in src.read_text(encoding="utf-8")

    bad_syntax_cut = write_file(
        target_file=str(temp_workspace / 'broken_slice.py'),
        source_file=str(temp_workspace / 'monolith.py'),
        source_start_line=5,
        source_end_line=5,
        source_start_anchor="return x + 10",
        cut_source=True,
        insert_line=1,
        insert_content="def incomplete(:\n",
    )
    assert "error" in bad_syntax_cut
    assert "extracted_helper" in src.read_text(encoding="utf-8")

    res_cut = write_file(
        target_file=str(temp_workspace / 'helper.py'),
        source_file=str(temp_workspace / 'monolith.py'),
        source_start_line=4,
        source_end_line=5,
        source_start_anchor="def extracted_helper",
        cut_source=True,
    )
    assert res_cut["success"] is True
    assert (temp_workspace / "helper.py").read_text(encoding="utf-8") == "def extracted_helper(x):\n    return x + 10\n"
    assert src.read_text(encoding="utf-8") == "def keep_first():\n    return 1\n\n"


def test_write_file_source_symbol_extraction(temp_workspace):
    """write_file extracts an AST symbol completely on demand without indexing."""
    src = temp_workspace / "source_syms.py"
    src.write_text(
        "def alpha():\n"
        "    return 1\n\n"
        "def beta(v):\n"
        "    return v * 2\n",
        encoding="utf-8",
    )

    res = write_file(
        target_file=str(temp_workspace / 'beta_only.py'),
        source_file=str(temp_workspace / 'source_syms.py'),
        source_symbol="beta",
        cut_source=True,
    )
    assert res["success"] is True
    assert (temp_workspace / "beta_only.py").read_text(encoding="utf-8") == "def beta(v):\n    return v * 2\n"
    assert "def beta" not in src.read_text(encoding="utf-8")
    assert "def alpha():" in src.read_text(encoding="utf-8")


def test_resolve_source_slice_decoupled_metadata_and_no_eager_validation(temp_workspace):
    """resolve_source_slice returns slice metadata without invoking ValidationService."""
    from unittest.mock import patch
    from patchitright_mcp.source_resolver import resolve_source_slice
    from patchitright_mcp.validators import ValidationService
    from patchitright_mcp.workspace import Workspace

    src = temp_workspace / "mod.py"
    raw = b"def alpha():\n    return 1\n\ndef beta(v):\n    return v * 2\n"
    src.write_bytes(raw)
    ws = Workspace(temp_workspace)

    with (
        patch.object(ValidationService, "validate_file", side_effect=AssertionError("must not validate")) as m_val,
        patch.object(ValidationService, "lint_file", side_effect=AssertionError("must not lint")) as m_lint,
    ):
        # 1. Line-range cut_source slice
        res_range, err_range = resolve_source_slice(
            workspace=ws,
            cwd=temp_workspace,
            source_file=str(temp_workspace / 'mod.py'),
            source_start_line=4,
            source_end_line=5,
            source_start_anchor="def beta",
            source_end_anchor="return v * 2",
            cut_source=True,
        )
        assert err_range is None
        assert res_range is not None
        assert res_range.source_modified_content is None
        assert res_range.source_action == "patch"
        assert res_range.content == "def beta(v):\n    return v * 2"
        assert res_range.start_line == 4
        assert res_range.end_line == 5
        assert res_range.start_anchor == "def beta"
        assert res_range.end_anchor == "return v * 2"
        assert res_range.original_bytes == raw

        # 2. Symbol-based cut_source slice
        res_sym, err_sym = resolve_source_slice(
            workspace=ws,
            cwd=temp_workspace,
            source_file=str(temp_workspace / 'mod.py'),
            source_symbol="beta",
            cut_source=True,
        )
        assert err_sym is None
        assert res_sym is not None
        assert res_sym.source_modified_content is None
        assert res_sym.source_action == "patch"
        assert res_sym.content == "def beta(v):\n    return v * 2"
        assert res_sym.start_line == 4
        assert res_sym.end_line == 5
        assert res_sym.start_anchor is None
        assert res_sym.end_anchor is None
        assert res_sym.original_bytes == raw

        m_val.assert_not_called()
        m_lint.assert_not_called()


@pytest.mark.parametrize("entrypoint", ["write_file", "patch_file"])
def test_standalone_cut_source_syntax_error_parity(temp_workspace, entrypoint):
    """Standalone cut_source syntax failures preserve 'Syntax Error in source_file ... after cut_source' with zero disk writes."""
    from patchitright_mcp.patch_file import patch_file

    src = temp_workspace / "broken_cut.py"
    original = "def alpha():\n    return 1\n"
    src.write_text(original, encoding="utf-8")
    target = temp_workspace / "dest.txt"

    if entrypoint == "write_file":
        res = write_file(
            target_file=str(temp_workspace / 'dest.txt'),
            source_file=str(temp_workspace / 'broken_cut.py'),
            source_start_line=1,
            source_end_line=1,
            cut_source=True,
        )
    else:
        target.write_text("# placeholder\n", encoding="utf-8")
        res = patch_file(
            target_file=str(temp_workspace / 'dest.txt'),
            search_content="# placeholder",
            source_file=str(temp_workspace / 'broken_cut.py'),
            source_start_line=1,
            source_end_line=1,
            cut_source=True,
        )

    assert "error" in res
    assert "Syntax Error in source_file" in res["error"]
    assert "after cut_source" in res["error"]
    assert src.read_text(encoding="utf-8") == original
    if entrypoint == "write_file":
        assert not target.exists()
    else:
        assert target.read_text(encoding="utf-8") == "# placeholder\n"


def test_monolith_split_multi_cut_and_same_file_imports_order_independent_and_dry_run(temp_workspace):
    """Extract 2 functions from monolith.ts while inserting imports in one batch (both orders and dry_run->apply)."""
    from patchitright_mcp.dry_run import apply_last_dry_run
    from patchitright_mcp.patch_file import patch_file

    monolith_content = (
        "export const keep = 0;\n"
        "export function fnA(): number {\n"
        "  return 1;\n"
        "}\n"
        "export function fnB(): number {\n"
        "  return 2;\n"
        "}\n"
        "export const total = fnA() + fnB();\n"
    )
    monolith = temp_workspace / "monolith.ts"
    monolith.write_text(monolith_content, encoding="utf-8")

    # 1. dry_run=True -> apply_last_dry_run with monolith.ts listed FIRST in files[]
    batch = [
        {
            "target_file": str(temp_workspace / 'monolith.ts'),
            "action": "patch",
            "insert_line": 1,
            "insert_content": "import { fnA } from './a';\nimport { fnB } from './b';",
        },
        {
            "target_file": str(temp_workspace / 'a.ts'),
            "action": "write",
            "source_file": str(temp_workspace / 'monolith.ts'),
            "source_symbol": "fnA",
            "cut_source": True,
        },
        {
            "target_file": str(temp_workspace / 'b.ts'),
            "action": "write",
            "source_file": str(temp_workspace / 'monolith.ts'),
            "source_symbol": "fnB",
            "cut_source": True,
        },
    ]
    dry_res = patch_file(files=batch, dry_run=True)
    assert dry_res["success"] is True
    assert not (temp_workspace / "a.ts").exists()
    assert not (temp_workspace / "b.ts").exists()
    assert monolith.read_text(encoding="utf-8") == monolith_content

    apply_res = apply_last_dry_run(dry_res["run_id"])
    assert apply_res["success"] is True
    assert "export function fnA" in (temp_workspace / "a.ts").read_text(encoding="utf-8")
    assert "export function fnB" in (temp_workspace / "b.ts").read_text(encoding="utf-8")
    updated = monolith.read_text(encoding="utf-8")
    assert "import { fnA } from './a';" in updated
    assert "import { fnB } from './b';" in updated
    assert "export function fnA" not in updated
    assert "export function fnB" not in updated
    assert "export const total = fnA() + fnB();" in updated

    # 2. Direct dry_run=False with monolith.ts listed LAST
    monolith.write_text(monolith_content, encoding="utf-8")
    (temp_workspace / "a.ts").unlink()
    (temp_workspace / "b.ts").unlink()

    res = patch_file(files=[batch[1], batch[2], batch[0]], dry_run=False)
    assert res["success"] is True
    assert "export function fnA" in (temp_workspace / "a.ts").read_text(encoding="utf-8")
    assert "export function fnB" in (temp_workspace / "b.ts").read_text(encoding="utf-8")
    assert "import { fnA } from './a';" in monolith.read_text(encoding="utf-8")


def test_monolith_split_coalesces_all_single_op_forms_with_modifiers(temp_workspace):
    """cut_source coalesces cleanly with guarded-range, symbol_scope='body', and classic search/replace with modifiers."""
    from patchitright_mcp.patch_file import patch_file

    # 1. Guarded line-range edit + cut_source
    src1 = temp_workspace / "m1.py"
    src1.write_text("X = 1\ndef helper():\n    return 2\n", encoding="utf-8")
    res1 = patch_file(
        files=[
            {"target_file": str(temp_workspace / 'h1.py'), "action": "write", "source_file": str(temp_workspace / 'm1.py'), "source_start_line": 2, "source_end_line": 3, "cut_source": True},
            {"target_file": str(temp_workspace / 'm1.py'), "action": "patch", "start_line": 1, "end_line": 1, "start_anchor": "X = 1", "replace_content": "X = 10"},
        ]
    )
    assert res1["success"] is True
    assert src1.read_text(encoding="utf-8").strip() == "X = 10"
    assert "def helper" in (temp_workspace / "h1.py").read_text(encoding="utf-8")

    # 2. symbol_scope="body" + cut_source
    src2 = temp_workspace / "m2.py"
    src2.write_text("def keep():\n    return 1\n\ndef move_me():\n    return 2\n", encoding="utf-8")
    res2 = patch_file(
        files=[
            {"target_file": str(temp_workspace / 'h2.py'), "action": "write", "source_file": str(temp_workspace / 'm2.py'), "source_symbol": "move_me", "cut_source": True},
            {"target_file": str(temp_workspace / 'm2.py'), "action": "patch", "symbol_name": "keep", "symbol_scope": "body", "replace_content": "    return 99"},
        ]
    )
    assert res2["success"] is True
    assert "return 99" in src2.read_text(encoding="utf-8")
    assert "move_me" not in src2.read_text(encoding="utf-8")

    # 3. Classic search_content/replace_content + expected_occurrences=1 + cut_source
    src3 = temp_workspace / "m3.py"
    src3.write_text("VAL = 1\ndef cut_me():\n    return 3\n", encoding="utf-8")
    res3 = patch_file(
        files=[
            {"target_file": str(temp_workspace / 'h3.py'), "action": "write", "source_file": str(temp_workspace / 'm3.py'), "source_symbol": "cut_me", "cut_source": True},
            {"target_file": str(temp_workspace / 'm3.py'), "action": "patch", "search_content": "VAL = 1", "replace_content": "VAL = 2", "expected_occurrences": 1},
        ]
    )
    assert res3["success"] is True
    assert src3.read_text(encoding="utf-8").strip() == "VAL = 2"


def test_monolith_split_write_with_transforms_and_phase1_precedence(temp_workspace):
    """action='write' with has_transforms + nested cut_source avoids double-recording, and code_content+source_file errors first."""
    from patchitright_mcp.patch_file import patch_file

    # 1. Phase 1 mutual-exclusivity precedence: code_content + source_file (even if source_file doesn't exist)
    res_prec = patch_file(
        files=[
            {
                "action": "write",
                "target_file": str(temp_workspace / 'out.py'),
                "code_content": "x = 1\n",
                "source_file": str(temp_workspace / 'nonexistent.py'),
            }
        ]
    )
    assert "error" in res_prec
    assert "Cannot provide both 'code_content' and 'source_file'" in res_prec["error"]

    # 2. action="write" with has_transforms=True + nested replacements[] cut_source=True
    src = temp_workspace / "lib.py"
    src.write_text("A = 1\nB = 2\n", encoding="utf-8")
    res_tx = patch_file(
        files=[
            {
                "action": "write",
                "target_file": str(temp_workspace / 'out.py'),
                "code_content": "PLACEHOLDER\n",
                "replacements": [
                    {
                        "search_content": "PLACEHOLDER",
                        "source_file": str(temp_workspace / 'lib.py'),
                        "source_start_line": 2,
                        "source_end_line": 2,
                        "cut_source": True,
                    }
                ],
            }
        ]
    )
    assert res_tx["success"] is True
    assert (temp_workspace / "out.py").read_text(encoding="utf-8") == "B = 2\n"
    assert src.read_text(encoding="utf-8") == "A = 1\n"

    # 3. Single-file write_file(..., has_transforms=True) validates overlapping cuts & delete_source + cut_source
    src2 = temp_workspace / "lib2.py"
    src2.write_text("A = 1\nB = 2\nC = 3\n", encoding="utf-8")
    res_overlap = write_file(
        target_file=str(temp_workspace / 'out2.py'),
        source_file=str(temp_workspace / 'lib2.py'),
        source_start_line=1,
        source_end_line=2,
        cut_source=True,
        replacements=[
            {
                "search_content": "A = 1",
                "source_file": str(temp_workspace / 'lib2.py'),
                "source_start_line": 2,
                "source_end_line": 3,
                "cut_source": True,
            }
        ],
    )
    assert "error" in res_overlap
    assert "Overlapping cut_source" in res_overlap["error"]
    assert not (temp_workspace / "out2.py").exists()


def test_monolith_split_run_chain_validates_against_pre_edit_contents(temp_workspace):
    """Coalescing insert_line=1 with a syntax-breaking cut_source rejects with Syntax Error and zero disk writes."""
    from patchitright_mcp.patch_file import patch_file

    src = temp_workspace / "broken.py"
    original = "X = 1\ndef fn():\n    return 2\n"
    src.write_text(original, encoding="utf-8")

    res = patch_file(
        files=[
            {"target_file": str(temp_workspace / 'out.txt'), "action": "write", "source_file": str(temp_workspace / 'broken.py'), "source_start_line": 2, "source_end_line": 2, "cut_source": True},
            {"target_file": str(temp_workspace / 'broken.py'), "action": "patch", "insert_line": 1, "insert_content": "# header"},
        ]
    )
    assert "error" in res
    assert "Syntax Error" in res["error"]
    assert src.read_text(encoding="utf-8") == original
    assert not (temp_workspace / "out.txt").exists()


def test_monolith_split_mid_batch_concurrent_edit_optimistic_lock(temp_workspace, monkeypatch):
    """Real mid-batch concurrent edit to monolith.ts aborts multi-cut batch and preserves external edit."""
    from patchitright_mcp.patch_file import patch_file
    from patchitright_mcp.validators import ValidationService

    monolith = temp_workspace / "monolith.ts"
    monolith.write_text(
        "export const keep = 0;\nexport function fnA() { return 1; }\nexport function fnB() { return 2; }\n",
        encoding="utf-8",
    )

    real_validate = ValidationService.validate_file

    def _mutate_monolith(self, filename, content, original_content=None):
        monolith.write_text("// external concurrent edit\n", encoding="utf-8")
        return real_validate(self, filename, content, original_content)

    monkeypatch.setattr(ValidationService, "validate_file", _mutate_monolith)

    res = patch_file(
        files=[
            {"target_file": str(temp_workspace / 'a.ts'), "action": "write", "source_file": str(temp_workspace / 'monolith.ts'), "source_symbol": "fnA", "cut_source": True},
            {"target_file": str(temp_workspace / 'monolith.ts'), "action": "patch", "insert_line": 1, "insert_content": "import { fnA } from './a';"},
        ]
    )
    assert "error" in res
    assert "Optimistic Locking Conflict" in res["error"]
    assert monolith.read_text(encoding="utf-8") == "// external concurrent edit\n"
    assert not (temp_workspace / "a.ts").exists()


def test_monolith_split_conflict_rejections_and_skip_unmatched_atomic_abort(temp_workspace):
    """Conflicting combinations and skip_unmatched=True on coalesced/consumer cut_source abort atomically."""
    from patchitright_mcp.patch_file import patch_file

    monolith = temp_workspace / "monolith.py"
    original = "A = 1\nB = 2\nC = 3\n"
    monolith.write_text(original, encoding="utf-8")

    # 1. cut_source + same-file action="write" rejected
    res_write = patch_file(
        files=[
            {"target_file": str(temp_workspace / 'a.py'), "action": "write", "source_file": str(temp_workspace / 'monolith.py'), "source_start_line": 2, "source_end_line": 2, "cut_source": True},
            {"target_file": str(temp_workspace / 'monolith.py'), "action": "write", "code_content": "Z = 9\n", "allow_overwrite": True},
        ]
    )
    assert "error" in res_write
    assert monolith.read_text(encoding="utf-8") == original
    assert not (temp_workspace / "a.py").exists()

    # 2. cut_source + same-file action="delete" rejected
    res_del = patch_file(
        files=[
            {"target_file": str(temp_workspace / 'a.py'), "action": "write", "source_file": str(temp_workspace / 'monolith.py'), "source_start_line": 2, "source_end_line": 2, "cut_source": True},
            {"target_file": str(temp_workspace / 'monolith.py'), "action": "delete"},
        ]
    )
    assert "error" in res_del
    assert monolith.read_text(encoding="utf-8") == original

    # 3. cut_source + same-file patch_content rejected
    res_diff = patch_file(
        files=[
            {"target_file": str(temp_workspace / 'a.py'), "action": "write", "source_file": str(temp_workspace / 'monolith.py'), "source_start_line": 2, "source_end_line": 2, "cut_source": True},
            {"target_file": str(temp_workspace / 'monolith.py'), "action": "patch", "patch_content": "@@ -1,1 +1,1 @@\n-A = 1\n+A = 9\n"},
        ]
    )
    assert "error" in res_diff
    assert monolith.read_text(encoding="utf-8") == original

    # 4. delete_source + same-file target_file rejected
    res_del_src = patch_file(
        files=[
            {"target_file": str(temp_workspace / 'a.py'), "action": "write", "source_file": str(temp_workspace / 'monolith.py'), "delete_source": True},
            {"target_file": str(temp_workspace / 'monolith.py'), "action": "patch", "search_content": "A = 1", "replace_content": "A = 9"},
        ]
    )
    assert "error" in res_del_src
    assert monolith.read_text(encoding="utf-8") == original

    # 5a. skip_unmatched=True (item-level and top-level) on coalesced monolith.py aborts atomically
    for top_skip, item_skip in ((False, True), (True, False)):
        res_skip_src = patch_file(
            skip_unmatched=top_skip,
            files=[
                {"target_file": str(temp_workspace / 'a.py'), "action": "write", "source_file": str(temp_workspace / 'monolith.py'), "source_start_line": 2, "source_end_line": 2, "cut_source": True},
                {"target_file": str(temp_workspace / 'monolith.py'), "action": "patch", "search_content": "NO_SUCH_LINE", "replace_content": "X = 0", "skip_unmatched": item_skip},
            ],
        )
        assert "error" in res_skip_src
        assert monolith.read_text(encoding="utf-8") == original
        assert not (temp_workspace / "a.py").exists()

    # 5b. skip_unmatched=True on consumer action="patch" carrying cut_source or delete_source aborts atomically
    other = temp_workspace / "other.py"
    other.write_text("K = 1\n", encoding="utf-8")
    consumer = temp_workspace / "consumer.py"
    consumer.write_text("M = 1\n", encoding="utf-8")

    for mode_kwargs in (
        {"source_start_line": 2, "source_end_line": 2, "cut_source": True},
        {"delete_source": True},
    ):
        res_skip_cons = patch_file(
            skip_unmatched=True,
            files=[
                {"target_file": str(temp_workspace / 'other.py'), "action": "patch", "search_content": "K = 1", "replace_content": "K = 2"},
                {
                    "target_file": str(temp_workspace / 'consumer.py'),
                    "action": "patch",
                    "search_content": "NO_SUCH_LINE",
                    "source_file": str(temp_workspace / 'monolith.py'),
                    **mode_kwargs,
                },
            ],
        )
        assert "error" in res_skip_cons
        assert monolith.exists()
        assert monolith.read_text(encoding="utf-8") == original
        assert other.read_text(encoding="utf-8") == "K = 1\n"
        assert consumer.read_text(encoding="utf-8") == "M = 1\n"
