import ast
import sys
import pytest

from patchitright_mcp.symbol_checker import (
    normalize_lf,
    mask_comments_and_strings,
    extract_declarations,
    detect_omitted_symbols,
    detect_net_omitted_symbols,
    extract_net_diff_declarations,
)

def test_normalize_lf():
    crlf_content = "line1\r\nline2\r\nline3"
    assert normalize_lf(crlf_content) == "line1\nline2\nline3"

def test_mask_comments_and_strings_js():
    code = 'const x = "hello world"; // comment here\nconst y = `val is ${firstIndex}`;'
    masked = mask_comments_and_strings(code, "test.ts")
    assert len(masked) == len(code)
    assert "hello world" not in masked
    assert "comment here" not in masked
    assert "${firstIndex}" in masked

def test_extract_declarations_py_args_classes_and_comments():
    # 1. Comments & Docstrings
    code_comments = '"""Docstring top"""\n# Leading comment\nx_val = 10  # trailing comment\n\'\'\'Single triple\'\'\''
    masked = mask_comments_and_strings(code_comments, "test.py")
    assert "Docstring top" not in masked
    assert "Single triple" not in masked
    assert "Leading comment" not in masked
    assert "trailing comment" not in masked
    assert "x_val = 10" in masked

    # 2. Python args, kwargs, varargs, classes
    code_fn = (
        "class StandaloneClass:\n"
        "    def execute(self, param_a, param_b=1, *extra_args, **kw_options):\n"
        "        target_one = target_two = 100\n"
        "        return param_a + target_one\n"
    )
    decls = extract_declarations(code_fn, "test.py")
    assert "StandaloneClass" in decls
    assert "execute" in decls
    assert "param_a" in decls
    assert "param_b" in decls
    assert "extra_args" in decls
    assert "kw_options" in decls
    assert "target_one" in decls
    assert "target_two" in decls

    # 3. Incomplete Python syntax regex fallback
    incomplete_code = "def incomplete_func(arg:\nclass IncompleteClass:\nval_a = 10"
    decls_fallback = extract_declarations(incomplete_code, "test.py")
    assert "incomplete_func" in decls_fallback
    assert "IncompleteClass" in decls_fallback
    assert "val_a" in decls_fallback


def test_extract_declarations_js_arrows_and_imports():
    # 1. Arrow function params
    js_arrow = "(first_item, second_item) => first_item + second_item;"
    decls_arrow = extract_declarations(js_arrow, "test.js")
    assert "first_item" in decls_arrow
    assert "second_item" in decls_arrow

    # 2. Imports default and named
    js_imp = "import DefaultExport from 'lib';\nimport { origName as aliasName, directName } from 'other';"
    decls_imp = extract_declarations(js_imp, "test.js")
    assert "DefaultExport" in decls_imp
    assert "aliasName" in decls_imp
    assert "directName" in decls_imp

    # 3. extract_net_diff_declarations
    patch_str = (
        "--- a/file.js\n"
        "+++ b/file.js\n"
        "@@ -1,3 +1,3 @@\n"
        "-const oldDeclaredSymbol = 1;\n"
        "+const newDeclaredSymbol = 2;\n"
    )
    net_decls = extract_net_diff_declarations(patch_str, "file.js")
    assert "oldDeclaredSymbol" in net_decls
    assert "newDeclaredSymbol" not in net_decls




def test_mask_comments_and_strings_py_fstrings_and_decorators():
    # 1. f-strings with expressions and escaped braces
    code = 'f = f"Result: {compute(val)} and escaped {{brace}}"\n'
    masked = mask_comments_and_strings(code, "test.py")
    assert "compute(val)" in masked
    assert "Result:" not in masked

    # 2. Multi-target assignment and decorators
    code_decls = (
        "@my_decorator\n"
        "class MyService:\n"
        "    field_x = field_y = field_z = 42\n"
        "    def method(self, arg_one, arg_two=10):\n"
        "        pass\n"
    )
    decls = extract_declarations(code_decls, "test.py")
    assert "MyService" in decls
    assert "field_x" in decls
    assert "field_y" in decls
    assert "field_z" in decls
    assert "method" in decls



def test_mask_comments_and_strings_js_block_comments():
    code = '/* Multi line\n   block comment */\nconst z = 10;'
    masked = mask_comments_and_strings(code, "test.js")
    assert "block comment" not in masked
    assert "const z = 10;" in masked


def test_extract_declarations_py_async_and_tuples():
    code = (
        "async def handle_request(req):\n"
        "    alpha_val, beta_val = get_pair()\n"
        "    first_item, *rest_items = get_list()\n"
        "    return alpha_val + beta_val\n"
    )
    decls = extract_declarations(code, "test.py")
    assert "handle_request" in decls
    assert "alpha_val" in decls
    assert "beta_val" in decls
    assert "first_item" in decls



def test_extract_declarations_js():
    code = """
    const firstIndex = 1;
    let lastIndex = 2;
    var count = 3;
    function sortTabs(a, b) {}
    class Sorter {}
    interface Options {}
    type MyType = string;
    const { x, y: alias = 10 } = obj;
    import { foo as myFoo } from 'mod';
    """
    decls = extract_declarations(code, "test.ts")
    assert "firstIndex" in decls
    assert "lastIndex" in decls
    assert "count" in decls
    assert "sortTabs" in decls
    assert "Sorter" in decls
    assert "alias" in decls
    assert "myFoo" in decls
    assert "y" not in decls
    assert "foo" not in decls

def test_extract_declarations_py():
    code = """
    def my_func(arg1, arg2):
        self.attr = 10
        local_var = 20
        var_a, var_b = get_pair()
    """
    decls = extract_declarations(code, "test.py")
    assert "my_func" in decls
    assert "arg1" in decls
    assert "arg2" in decls
    assert "local_var" in decls
    assert "var_a" in decls
    assert "var_b" in decls
    assert "attr" not in decls
    assert "self" not in decls

def test_detect_omitted_symbols_sorter_replica():
    file_content = """
    const domainTabs = targetTabs.filter(t => t.domain === movedDomain);
    const firstIndex = targetTabs.findIndex(t => t.domain === movedDomain);
    let lastIndex = -1;
    for (let i = targetTabs.length - 1; i >= 0; i -= 1) {
        if (targetTabs[i].domain === movedDomain) {
            lastIndex = i;
            break;
        }
    }

    let isContiguous = true;
    for (let i = firstIndex; i <= lastIndex; i += 1) {
        if (targetTabs[i].domain !== movedDomain) {
            isContiguous = false;
            break;
        }
    }
    """
    search_content = """    const firstIndex = targetTabs.findIndex(t => t.domain === movedDomain);
    let lastIndex = -1;"""
    replace_content = """    // removed indices"""

    match_start = file_content.find(search_content)
    match_end = match_start + len(search_content)

    warnings = detect_omitted_symbols(
        file_content=file_content,
        match_start=match_start,
        match_end=match_end,
        original_slice=search_content,
        replace_content=replace_content,
        filename="sorter.ts"
    )

    assert len(warnings) > 0
    warning_str = "\n".join(warnings)
    assert "firstIndex" in warning_str
    assert "lastIndex" in warning_str
    assert "Symbol Omission Alert" in warning_str

def test_property_access_and_object_keys_not_flagged():
    file_content = """
    function test() {
        const firstIndex = 1;
        console.log(obj.firstIndex);
        const cfg = { firstIndex: 2 };
        interface Config { firstIndex?: number; }
    }
    """
    search_content = "        const firstIndex = 1;"
    replace_content = ""

    match_start = file_content.find(search_content)
    match_end = match_start + len(search_content)

    warnings = detect_omitted_symbols(
        file_content=file_content,
        match_start=match_start,
        match_end=match_end,
        original_slice=search_content,
        replace_content=replace_content,
        filename="test.ts"
    )

    assert len(warnings) == 0

def test_non_code_files_bypassed():
    file_content = "# Title\nfirstIndex = 1\nsecondIndex = 2"
    warnings = detect_omitted_symbols(
        file_content=file_content,
        match_start=0,
        match_end=10,
        original_slice="firstIndex",
        replace_content="",
        filename="readme.md"
    )
    assert len(warnings) == 0

def test_detect_net_omitted_symbols_batch():
    patched_content = """
    const y = 20;
    console.log(x + y);
    """
    deleted_symbols = {"x"}

    warnings = detect_net_omitted_symbols(
        patched_content=patched_content,
        deleted_symbols=deleted_symbols,
        filename="test.js"
    )
    assert len(warnings) == 1
    assert "x" in warnings[0]

def test_patch_engine_symbol_warnings():
    from patchitright_mcp.engine import PatchEngine
    file_content = """
    const firstIndex = 1;
    let lastIndex = 2;
    console.log(firstIndex + lastIndex);
    """
    engine = PatchEngine(file_content, "test.ts", bypass_validation=True)
    assert hasattr(engine, "symbol_warnings")
    engine.apply_classic_patch(
        search_content="    const firstIndex = 1;\n    let lastIndex = 2;",
        replace_content="// indices removed"
    )
    assert len(engine.symbol_warnings) > 0
    assert "firstIndex" in "\n".join(engine.symbol_warnings)

def test_run_cache_symbol_warnings_persistence():
    from pathlib import Path
    from patchitright_mcp.run_cache import RunCache
    cache = RunCache()
    target_path = Path("d:/Projects/patchitRIGHT/test.ts")
    entries = [{
        "target_path": target_path,
        "patched_content": "const y = 10;",
        "symbol_warnings": ["Symbol Omission Alert: 'firstIndex'..."],
        "warnings": ["Symbol Omission Alert: 'firstIndex'..."]
    }]
    run_id = cache.store(entries, {str(target_path): "const firstIndex = 1;"})
    consumed_files = cache.consume(run_id)
    assert consumed_files is not None
    assert "symbol_warnings" in consumed_files["files"][0]
    assert len(consumed_files["files"][0]["symbol_warnings"]) == 1





def test_patch_file_batch_replacements_net_omitted_symbols(tmp_path, monkeypatch):
    from patchitright_mcp.patch_file import patch_file
    monkeypatch.delenv("PATCHITRIGHT_IGNORE_WARNINGS", raising=False)
    monkeypatch.chdir(tmp_path)
    f = tmp_path / "batch.ts"
    f.write_text("const firstIndex = 1;\nconst lastIndex = 2;\nconsole.log(firstIndex + lastIndex);")

    res = patch_file(
        target_file=str(f),
        replacements=[
            {"search_content": "const firstIndex = 1;", "replace_content": "// firstIndex deleted"},
            {"search_content": "const lastIndex = 2;", "replace_content": "const lastIndex = 2; // lastIndex kept"}
        ],
        dry_run=False,
        bypass_validation=True,
    )
    assert res["success"] is True
    assert "warnings" in res
    assert any("Symbol Omission Alert: 'firstIndex'" in w for w in res["warnings"])


def test_apply_last_dry_run_cache_retrieval_symbol_warnings(tmp_path, monkeypatch):
    from patchitright_mcp.patch_file import patch_file, apply_last_dry_run
    monkeypatch.chdir(tmp_path)
    f = tmp_path / "dry.ts"
    f.write_text("const firstIndex = 1;\nconsole.log(firstIndex);")

    dry_res = patch_file(
        target_file=str(f),
        search_content="const firstIndex = 1;",
        replace_content="// removed",
        dry_run=True,
        bypass_validation=True,
    )
    assert dry_res["success"] is True
    run_id = dry_res["run_id"]

    apply_res = apply_last_dry_run(run_id=run_id)
    assert apply_res["success"] is True
    assert "warnings" in apply_res
    assert any("Symbol Omission Alert: 'firstIndex'" in w for w in apply_res["warnings"])


def test_dynamic_is_transient_symbol(monkeypatch):
    from patchitright_mcp.symbol_checker import is_transient_symbol
    # 1-char symbols automatically transient
    assert is_transient_symbol("a") is True
    assert is_transient_symbol("z") is True
    assert is_transient_symbol("1") is True

    # Default transient symbols
    assert is_transient_symbol("item") is True
    assert is_transient_symbol("req") is True

    # Custom variable non-transient by default
    assert is_transient_symbol("myCustomVar") is False

    # Custom variable transient via env var
    monkeypatch.setenv("PATCHITRIGHT_TRANSIENT_SYMBOLS", "myCustomVar, tempFlag")
    assert is_transient_symbol("myCustomVar") is True
    assert is_transient_symbol("tempFlag") is True



def test_write_file_and_markdown_bypass(tmp_path, monkeypatch):
    from patchitright_mcp.patch_file import write_file, patch_file
    monkeypatch.chdir(tmp_path)

    # 1. write_file bypass
    f1 = tmp_path / "overwrite.ts"
    f1.write_text("const unusedVar = 100;\nconsole.log(unusedVar);")
    res1 = write_file(target_file=str(f1), code_content="// completely new content", allow_overwrite=True)
    assert res1["success"] is True
    assert "warnings" not in res1

    # 2. .md file bypass
    f2 = tmp_path / "doc.md"
    f2.write_text("# Heading\nconst x = 1;\nconsole.log(x);")
    res2 = patch_file(
        target_file=str(f2),
        search_content="const x = 1;",
        replace_content="// removed",
        dry_run=False
    )
    assert res2["success"] is True
    assert "warnings" not in res2


def test_python_hash_inside_string_literal():
    from patchitright_mcp.symbol_checker import mask_comments_and_strings
    code = 'hash_str = "# not a comment"\nmy_var = 123'
    masked = mask_comments_and_strings(code, "test.py")
    assert "my_var" in masked


def test_mask_comments_and_strings_shebang_and_division():
    from patchitright_mcp.symbol_checker import mask_comments_and_strings
    code = "#!/usr/bin/env node\nconst a = 10;\nconst b = 2;\nconst c = a / b;\n// comment\nconst d = 4;"
    masked = mask_comments_and_strings(code, "test.js")
    assert "const a = 10;" in masked
    assert "const c = a / b;" in masked
    assert "const d = 4;" in masked
    assert "// comment" not in masked


def test_mask_comments_and_strings_escaped_quotes():
    from patchitright_mcp.symbol_checker import mask_comments_and_strings
    # String ending with escaped backslash: "C:\\path\\"
    code = 'const winPath = "C:\\\\path\\\\";\nconst targetVar = 999;'
    masked = mask_comments_and_strings(code, "test.js")
    assert "targetVar" in masked


def test_detect_omitted_symbols_shebang_js_no_hang():
    from patchitright_mcp.symbol_checker import detect_omitted_symbols
    code = "#!/usr/bin/env node\nconst helper = 1;\nconst ratio = 10 / 2;\nconsole.log(helper);"
    warnings = detect_omitted_symbols(
        file_content=code,
        match_start=code.find("const helper = 1;"),
        match_end=code.find("const helper = 1;") + len("const helper = 1;"),
        original_slice="const helper = 1;",
        replace_content="// removed",
        filename="cli.js"
    )
    assert len(warnings) == 1
    assert "Symbol Omission Alert: 'helper'" in warnings[0]


def test_python_scope_aware_no_false_positives_on_types_prose_kwargs_and_local_imports():
    file_content = (
        "from typing import Any\n"
        "\n"
        "def func_a(auto_indent: bool = False) -> dict[str, Any]:\n"
        "    from .indent_utils import detect_indent, normalize_indent\n"
        "    schema = dict(name='tool', description='Check tool, and files')\n"
        "    indent = detect_indent('  x')\n"
        "    return {'indent': indent, 'schema': schema, 'flag': auto_indent}\n"
        "\n"
        "def func_b(text: str) -> str:\n"
        "    from .indent_utils import normalize_indent\n"
        "    return normalize_indent(text)\n"
    )
    original_slice = (
        "def func_a(auto_indent: bool = False) -> dict[str, Any]:\n"
        "    from .indent_utils import detect_indent, normalize_indent\n"
        "    schema = dict(name='tool', description='Check tool, and files')"
    )
    replace_content = (
        "def func_a(auto_indent: bool = True) -> dict[str, Any]:\n"
        "    from .indent_utils import detect_indent\n"
        "    schema = dict(label='updated')"
    )
    match_start = file_content.find(original_slice)
    match_end = match_start + len(original_slice)

    warnings = detect_omitted_symbols(
        file_content=file_content,
        match_start=match_start,
        match_end=match_end,
        original_slice=original_slice,
        replace_content=replace_content,
        filename="engine.py",
    )
    assert warnings == []


def test_python_scope_aware_detects_real_omitted_binding_and_param():
    file_content = (
        "def compute(scale_factor: int) -> int:\n"
        "    base_offset = 10\n"
        "    return base_offset * scale_factor\n"
    )
    original_slice = "    base_offset = 10\n"
    replace_content = "    # removed\n"
    match_start = file_content.find(original_slice)
    match_end = match_start + len(original_slice)

    warnings = detect_omitted_symbols(
        file_content=file_content,
        match_start=match_start,
        match_end=match_end,
        original_slice=original_slice,
        replace_content=replace_content,
        filename="calc.py",
    )
    assert len(warnings) == 1
    assert "Symbol Omission Alert: 'base_offset'" in warnings[0]
    assert "lines 3" in warnings[0]

    # Deleting a parameter still referenced in the body
    sig_old = "def compute(scale_factor: int) -> int:"
    sig_new = "def compute() -> int:"
    s_start = file_content.find(sig_old)
    s_end = s_start + len(sig_old)
    param_warnings = detect_omitted_symbols(
        file_content=file_content,
        match_start=s_start,
        match_end=s_end,
        original_slice=sig_old,
        replace_content=sig_new,
        filename="calc.py",
    )
    assert len(param_warnings) == 1
    assert "Symbol Omission Alert: 'scale_factor'" in param_warnings[0]


def test_python_star_import_does_not_false_positive():
    file_content = (
        "from helpers import *\n"
        "def run():\n"
        "    helper_fn = lambda: 1\n"
        "    return helper_fn()\n"
    )
    original_slice = "    helper_fn = lambda: 1\n"
    replace_content = ""
    match_start = file_content.find(original_slice)
    match_end = match_start + len(original_slice)

    warnings = detect_omitted_symbols(
        file_content=file_content,
        match_start=match_start,
        match_end=match_end,
        original_slice=original_slice,
        replace_content=replace_content,
        filename="star.py",
    )
    assert warnings == []


def test_python_extract_declarations_fallback_ignores_prose_kwargs_and_types():
    incomplete = (
        "    def broken_fn(auto_indent: bool = False, items: dict[str, Any] = None:\n"
        "        msg = 'alpha, and beta, tool, files'\n"
        "        call_fn(name='x', description='y')\n"
        "        if left_val == right_val:\n"
        "            real_var = 42\n"
    )
    decls = extract_declarations(incomplete, "partial.py")
    assert "broken_fn" in decls
    assert "real_var" in decls
    for fp in ("bool", "Any", "and", "tool", "files", "name", "description", "left_val", "right_val"):
        assert fp not in decls


def test_python_detect_net_omitted_symbols_scope_aware():
    patched_ok = (
        "def func_a():\n"
        "    return 1\n"
        "\n"
        "def func_b(x):\n"
        "    from .mod import normalize_indent\n"
        "    return normalize_indent(x)\n"
    )
    assert detect_net_omitted_symbols(patched_ok, {"normalize_indent"}, "mod.py") == []

    patched_broken = (
        "def func_a(x):\n"
        "    return normalize_indent(x)\n"
    )
    warnings = detect_net_omitted_symbols(patched_broken, {"normalize_indent"}, "mod.py")
    assert len(warnings) == 1
    assert "Symbol Omission Alert: 'normalize_indent'" in warnings[0]





def _assert_mask_parity(code: str, filename: str) -> str:
    norm = normalize_lf(code)
    masked = mask_comments_and_strings(code, filename)
    assert len(masked) == len(norm)
    assert masked.count("\n") == norm.count("\n")
    return masked


def test_mask_comments_and_strings_py_edge_case_matrix():
    from patchitright_mcp import symbol_checker

    # Docstrings (double and single triple-quoted)
    doc_code = '"""Top doc\nsecond line"""\nkeep_a = 1\n\'\'\'Bottom doc\'\'\'\nkeep_b = 2\n'
    masked = _assert_mask_parity(doc_code, "mod.py")
    assert "Top doc" not in masked
    assert "Bottom doc" not in masked
    assert "keep_a = 1" in masked
    assert "keep_b = 2" in masked

    # f-strings with {{brace}} and triple-brace f"{{{helper_val}}}"
    f_brace = 'out = f"prefix {{brace}} and {{{helper_val}}} suffix"\n'
    masked = _assert_mask_parity(f_brace, "mod.py")
    assert "prefix" not in masked
    assert "brace" not in masked
    assert "{helper_val}" in masked

    # Triple-quoted f-string interpolation
    f_triple = 'msg = f"""hello {helper_val}"""\nresult = helper_val\n'
    masked = _assert_mask_parity(f_triple, "mod.py")
    assert "{helper_val}" in masked.splitlines()[0]
    assert "hello" not in masked
    assert "result = helper_val" in masked

    # Triple-quoted f-string with an odd number of embedded double quotes
    f_triple_odd = 'msg = f"""say "hi\n"""\nresult = helper_val\n'
    masked = _assert_mask_parity(f_triple_odd, "mod.py")
    assert "hi" not in masked
    assert "result = helper_val" in masked

    # Keyword-adjacent strings and Python string prefixes
    kw_if = 'if"a":\n    helper_val = 1\n'
    masked = _assert_mask_parity(kw_if, "mod.py")
    assert masked.startswith("if")
    assert '"a"' not in masked
    assert "helper_val = 1" in masked

    kw_or = 'x = a or"b"\n'
    masked = _assert_mask_parity(kw_or, "mod.py")
    assert "a or" in masked
    assert '"b"' not in masked

    prefixed_f = 'v1 = rf"v={alpha}"\nv2 = fr"v={beta}"\n'
    masked = _assert_mask_parity(prefixed_f, "mod.py")
    assert "{alpha}" in masked
    assert "{beta}" in masked
    assert "v=" not in masked

    for standalone in ('    r"abc"', '    b"abc"', '    br"""abc"""'):
        masked_ws = _assert_mask_parity(standalone, "mod.py")
        assert masked_ws.strip() == ""

    # Escaped quotes immediately before closing triple-quotes
    esc_t1 = 's = """a\\"""" + helper_val\n'
    masked = _assert_mask_parity(esc_t1, "mod.py")
    assert " + helper_val" in masked
    assert "a" not in masked.split("+")[0]

    esc_t2 = 's = f"""a\\"{x}\\"""" + helper_val\n'
    masked = _assert_mask_parity(esc_t2, "mod.py")
    assert "{x}" in masked
    assert " + helper_val" in masked

    # Python f-string format specifiers followed by trailing string and comment
    for expr in (
        'f"{val:#x}"',
        'f"{-42:=#10x}"',
        'f"{val=:#x}"',
        'f"{title:\'^20}"',
        'f"{arr[1:2]:#x}"',
        'f"{val:#{width}x}"',
        'f"{ {\'k\': \'#\'} }"',
    ):
        src = f'out = {expr}\nsecret = "hidden_val"  # secret_comment\n'
        masked = _assert_mask_parity(src, "mod.py")
        assert "hidden_val" not in masked
        assert "secret_comment" not in masked
        assert "secret = " in masked

    # Multi-line #-comment inside interpolation
    ml_comment = 's = f"prefix {x # }\n + helper_val}"'
    masked = _assert_mask_parity(ml_comment, "mod.py")
    assert "helper_val" in masked
    assert "prefix" not in masked

    # Nested PEP 701 f-string with quoted format spec
    pep701 = 'msg = f\'outer {f"inner {title:"^20}" + outer_val}\'\nsecret = "hidden_val"'
    masked = _assert_mask_parity(pep701, "mod.py")
    assert "outer_val" in masked
    assert "hidden_val" not in masked

    # Even/odd backslash escapes and malformed unclosed Python inputs
    esc_py = 'p = "C:\\\\path\\\\"\nq = "a\\\\\\"b"\nr = \'a\\\'b\'\nkeep_sym = 1\n'
    masked = _assert_mask_parity(esc_py, "mod.py")
    assert "keep_sym = 1" in masked
    assert "path" not in masked

    for unclosed in ('"unclosed\\', '"""unclosed', 'f"unclosed {expr'):
        masked_u = _assert_mask_parity(unclosed, "mod.py")
        _, ended_unclosed = symbol_checker._scan_comments_and_strings(unclosed, True)
        assert ended_unclosed is True
        if unclosed != 'f"unclosed {expr':
            assert masked_u.strip() == ""


def test_mask_comments_and_strings_js_edge_case_matrix():
    from patchitright_mcp import symbol_checker

    tail = '\nconst secret = "hiddenVal"; // secret_comment\n'
    cases = (
        'const a = `basic ${firstIndex}`;',
        'const b = `val ${obj["}"] + helperVal}`;',
        'const c = `outer ${`it\'s } ready` + helperVal}`;',
        'const d = `cmt ${\n// don\'t\nhelperVal /* don\'t } */\n}`;',
        'const e = `esc \\${"unclosed} ${helperVal}`;',
        'const f = `dbl \\\\${helperVal}`;',
    )
    for prefix in cases:
        src = prefix + tail
        masked = _assert_mask_parity(src, "app.ts")
        assert "hiddenVal" not in masked
        assert "secret_comment" not in masked
        assert "const secret = " in masked
        if "firstIndex" in prefix:
            assert "${firstIndex}" in masked
        else:
            assert "helperVal" in masked
        if "unclosed" in prefix:
            assert "unclosed" not in masked

    # Division, even/odd backslash escapes, template backtick escape, destructuring string default
    misc_js = (
        'const ratio = a / b;\n'
        'const p = "C:\\\\path\\\\";\n'
        'const q = "a\\\\\\"b";\n'
        "const r = 'a\\'b';\n"
        'const t = `hi \\` ${x}`;\n'
        'const { alpha = "\\"}", beta } = obj;\n'
        'const keepTail = 1;\n'
    )
    masked = _assert_mask_parity(misc_js, "app.ts")
    assert "a / b" in masked
    assert "${x}" in masked
    assert "keepTail = 1;" in masked
    assert "path" not in masked

    # Unclosed block comment /*/ and malformed unclosed inputs
    unclosed_block = "/*/"
    masked_ub = _assert_mask_parity(unclosed_block, "app.ts")
    assert masked_ub == "   "

    for unclosed_js, expect_unclosed_str in (
        ('"unclosed\\', True),
        ("/* unclosed", False),
        ("`unclosed ${expr", True),
    ):
        _assert_mask_parity(unclosed_js, "app.ts")
        _, ended_unclosed = symbol_checker._scan_comments_and_strings(unclosed_js, False)
        assert ended_unclosed is expect_unclosed_str


def test_mask_comments_and_strings_linear_scan_proxies(monkeypatch):
    from patchitright_mcp import symbol_checker

    class _SearchProxy:
        def __init__(self, real_pattern):
            self._real = real_pattern
            self.positions: list[int] = []

        def search(self, text: str, pos: int = 0):
            self.positions.append(pos)
            return self._real.search(text, pos)

    # 1. 2,000 static JS/TS template literals with zero ${}
    js_proxy = _SearchProxy(symbol_checker._JS_TEMPLATE_RE)
    monkeypatch.setattr(symbol_checker, "_JS_TEMPLATE_RE", js_proxy)
    static_js = "".join(f"const s_{i} = `static_{i}`;\n" for i in range(2000))
    masked_static_js = _assert_mask_parity(static_js, "large.ts")
    assert len(js_proxy.positions) == 2000
    assert all(a < b for a, b in zip(js_proxy.positions, js_proxy.positions[1:]))
    assert "static_0" not in masked_static_js
    assert "static_1999" not in masked_static_js

    # 2. 1 JS/TS template literal with 1,000 ${item_i} interpolations + inner string "}" + escaped \${
    js_interp_proxy = _SearchProxy(symbol_checker._JS_TEMPLATE_RE)
    monkeypatch.setattr(symbol_checker, "_JS_TEMPLATE_RE", js_interp_proxy)
    parts = ['${obj["}"] + item_0}', '\\${notInterp}'] + [f"seg_{i} ${{item_{i}}}" for i in range(1, 1000)]
    interp_js = "const out = `" + " ".join(parts) + "`;\n"
    masked_interp_js = _assert_mask_parity(interp_js, "interp.ts")
    assert len(js_interp_proxy.positions) >= 1001
    assert all(a < b for a, b in zip(js_interp_proxy.positions, js_interp_proxy.positions[1:]))
    assert all(f"item_{i}" in masked_interp_js for i in range(1000))
    assert "notInterp" not in masked_interp_js
    assert "seg_1" not in masked_interp_js

    # 3. Static Python f-strings across all four delimiters
    for quote, count in (('"', 1000), ("'", 1000), ('"""', 500), ("'''", 500)):
        py_proxy = _SearchProxy(symbol_checker._PY_FSTRING_INNER_RE[quote])
        monkeypatch.setitem(symbol_checker._PY_FSTRING_INNER_RE, quote, py_proxy)
        src = "".join(f"s_{i} = f{quote}static_{i}{quote}\n" for i in range(count))
        masked = _assert_mask_parity(src, "static.py")
        assert len(py_proxy.positions) == count
        assert all(a < b for a, b in zip(py_proxy.positions, py_proxy.positions[1:]))
        assert "static_0" not in masked
        assert f"static_{count - 1}" not in masked

    # 4. 1 Python f-string with 1,000 {item_i} interpolations + {{escaped_tok}} + escaped triple-quote
    for quote in ('"', '"""'):
        py_interp_proxy = _SearchProxy(symbol_checker._PY_FSTRING_INNER_RE[quote])
        monkeypatch.setitem(symbol_checker._PY_FSTRING_INNER_RE, quote, py_interp_proxy)
        body = "{{escaped_tok}} " + " ".join(f"seg_{i} {{item_{i}}}" for i in range(1000))
        if quote == '"""':
            src = f'msg = f"""{body} hello \\"""" + tail_sym\n'
        else:
            src = f'msg = f"{body}" + tail_sym\n'
        masked = _assert_mask_parity(src, "interp.py")
        assert len(py_interp_proxy.positions) >= 1001
        assert all(a < b for a, b in zip(py_interp_proxy.positions, py_interp_proxy.positions[1:]))
        assert "item_0" in masked
        assert "item_999" in masked
        assert "escaped_tok" not in masked
        assert "tail_sym" in masked


def test_extract_declarations_js_destructuring_edge_cases_and_scaling():
    from patchitright_mcp import symbol_checker

    assert not hasattr(symbol_checker, "_extract_balanced_group")

    code = (
        "const { alpha, nested: { gamma } } = obj;\n"
        "function outerFn(inputObj) {\n"
        "    const { innerAlpha, innerBeta = 42 } = inputObj;\n"
        "    return innerAlpha + innerBeta;\n"
        "}\n"
        "}\n"  # unmatched closing brace in partial slice
        'const { defaultBraceA = "}", betaAfterBrace } = sourceA;\n'
        'const { defaultBraceB = "\\"}", gammaAfterBrace } = sourceB;\n'
        "const cfg = { propName: 1 };\n"
        "if ({ notEqA: 1 } == otherObj) {}\n"
        "if ({ notEqB: 1 } === otherObj) {}\n"
        "const fnArrow = () => ({ notArrowProp: 1 });\n"
    )
    decls = extract_declarations(code, "edge.ts")
    assert {
        "alpha",
        "gamma",
        "outerFn",
        "inputObj",
        "innerAlpha",
        "innerBeta",
        "defaultBraceA",
        "betaAfterBrace",
        "defaultBraceB",
        "gammaAfterBrace",
        "cfg",
        "fnArrow",
    } <= decls
    assert {"propName", "notEqA", "notEqB", "notArrowProp"}.isdisjoint(decls)

    # Large-file (~3,000 lines) scaling sanity without wall-clock assertions
    blocks = [
        (
            f"export function handler_{i}(param_{i}: number) {{\n"
            f"    const {{ field_{i} }} = source_{i};\n"
            f"    const cfg_{i} = {{ litKey_{i}: param_{i} }};\n"
            f"    return cfg_{i};\n"
            f"}}\n"
        )
        for i in range(600)
    ]
    large_code = "".join(blocks)
    large_decls = extract_declarations(large_code, "large.ts")
    assert {"handler_0", "param_0", "field_0", "cfg_0", "handler_599", "field_599"} <= large_decls
    assert "litKey_0" not in large_decls
    assert "litKey_599" not in large_decls


def test_extract_declarations_js_paren_and_func_paren_proxies(monkeypatch):
    from patchitright_mcp import symbol_checker

    class _FinditerProxy:
        def __init__(self, real_pattern):
            self._real = real_pattern
            self.calls: list[tuple[int, int, int]] = []

        def finditer(self, text: str, pos: int = 0, endpos: int | None = None):
            actual_endpos = len(text) if endpos is None else endpos
            self.calls.append((len(text), pos, actual_endpos))
            if endpos is None:
                return self._real.finditer(text, pos)
            return self._real.finditer(text, pos, endpos)

    # 1. Combined multi-function TS fixture: single _JS_PAREN_RE.finditer pass + exact decls
    paren_proxy = _FinditerProxy(symbol_checker._JS_PAREN_RE)
    monkeypatch.setattr(symbol_checker, "_JS_PAREN_RE", paren_proxy)
    fixture = (
        'export function parse_0(prefix: string = "("): string {\n'
        "    // const fakeDecl = 1;\n"
        '    const msg = "const fakeDecl = 2;";\n'
        "    return prefix + msg;\n"
        "}\n"
        "function outer(cb = function inner(paramA) { return paramA; }) {\n"
        "    return cb;\n"
        "}\n"
        "function broken_0(alpha_0, beta_0\n"
    )
    decls = extract_declarations(fixture, "combined.ts")
    assert len(paren_proxy.calls) == 1
    assert {"parse_0", "prefix", "broken_0", "alpha_0", "beta_0", "outer", "inner", "paramA"} <= decls
    assert "fakeDecl" not in decls

    # 2. _JS_FUNC_PAREN_RE rfind("(") ReDoS guard: zero calls when no "(" exists
    func_proxy_none = _FinditerProxy(symbol_checker._JS_FUNC_PAREN_RE)
    paren_proxy_none = _FinditerProxy(symbol_checker._JS_PAREN_RE)
    monkeypatch.setattr(symbol_checker, "_JS_FUNC_PAREN_RE", func_proxy_none)
    monkeypatch.setattr(symbol_checker, "_JS_PAREN_RE", paren_proxy_none)
    no_paren_code = "function " * 100 + "\nconst keepMe = 1;\n"
    decls_none = extract_declarations(no_paren_code, "noparen.ts")
    assert len(func_proxy_none.calls) == 0
    assert len(paren_proxy_none.calls) == 0
    assert "keepMe" in decls_none

    # 3. _JS_FUNC_PAREN_RE bounded endpos on trailing "function " spam
    func_proxy_bound = _FinditerProxy(symbol_checker._JS_FUNC_PAREN_RE)
    monkeypatch.setattr(symbol_checker, "_JS_FUNC_PAREN_RE", func_proxy_bound)
    prefix_up_to_paren = "function alpha("
    bounded_code = f"{prefix_up_to_paren}paramOne) {{}} " + "function " * 50
    decls_bound = extract_declarations(bounded_code, "bounded.ts")
    assert len(func_proxy_bound.calls) == 1
    _, _, observed_endpos = func_proxy_bound.calls[0]
    assert observed_endpos == len(prefix_up_to_paren) < len(normalize_lf(bounded_code))
    assert {"alpha", "paramOne"} <= decls_bound


def test_extract_declarations_js_import_es2022_and_unclosed_param_cap():
    # 1. _JS_IMPORT_RE [^{}]+ & ES2022 string-literal export alias
    imp_code = (
        "import { unclosedFoo\n"
        'import { origName as aliasName, directName, "my-export" as strAlias } from \'mod\';\n'
    )
    decls_imp = extract_declarations(imp_code, "app.ts")
    assert {"aliasName", "directName", "strAlias"} <= decls_imp
    assert "unclosedFoo" not in decls_imp
    assert "as strAlias" not in decls_imp

    # 2. _JS_UNCLOSED_PARAM_CAP = 512 & mid-identifier boundary step-back
    header = "function broken("
    open_idx = len(header) - 1
    first_part = "alphaParam, "
    straddle_ident = "longIdentifierName"
    # Place straddle_ident so open_idx + 512 falls strictly inside it
    pad_len = (open_idx + 512) - (len(header) + len(first_part)) - 6
    assert pad_len > 0
    unclosed_code = f"{header}{first_part}{' ' * pad_len}{straddle_ident}, beyondCapParam"
    decls_cap = extract_declarations(unclosed_code, "cap.ts")
    assert "alphaParam" in decls_cap
    assert "beyondCapParam" not in decls_cap
    for cut in range(1, len(straddle_ident) + 1):
        assert straddle_ident[:cut] not in decls_cap


def test_extract_declarations_js_eq_after_brace_zero_slice_proxy(monkeypatch):
    from patchitright_mcp import symbol_checker

    class _MatchProxy:
        def __init__(self, real_pattern):
            self._real = real_pattern
            self.calls: list[tuple[str, int]] = []

        def match(self, text: str, pos: int = 0):
            self.calls.append((text, pos))
            return self._real.match(text, pos)

    eq_proxy = _MatchProxy(symbol_checker._JS_EQ_AFTER_BRACE_RE)
    monkeypatch.setattr(symbol_checker, "_JS_EQ_AFTER_BRACE_RE", eq_proxy)

    code = (
        "function sample(obj) {\n"
        "    const { alpha, nested: { gamma } } = obj;\n"
        "    const cfg = { propKey: 1 };\n"
        "    const c1 = { notDeclA: 1 } == other;\n"
        "    const c2 = { notDeclB: 1 } === other;\n"
        "    const c3 = { notDeclC: 1 } => other;\n"
        "    return [alpha, gamma, cfg, c1, c2, c3];\n"
        "}"
    )
    norm_len = len(normalize_lf(code))
    decls = extract_declarations(code, "test.ts")
    assert len(eq_proxy.calls) >= 2
    assert all(len(text) == norm_len and 0 < pos <= norm_len for text, pos in eq_proxy.calls)
    assert {"alpha", "gamma", "cfg"} <= decls
    assert {"propKey", "notDeclA", "notDeclB", "notDeclC"}.isdisjoint(decls)


def test_extract_declarations_py_null_byte_value_error_fallback():
    decls = extract_declarations("def valid_fn():\n    kept_var = 1\x00\n", "null_byte.py")
    assert "valid_fn" in decls
    assert "kept_var" in decls


def test_detect_net_omitted_symbols_single_mask_pass_jsts(monkeypatch):
    from patchitright_mcp import symbol_checker

    real_mask = symbol_checker.mask_comments_and_strings

    class _MaskSpy:
        def __init__(self):
            self.call_count = 0

        def __call__(self, content: str, filename: str) -> str:
            self.call_count += 1
            return real_mask(content, filename)

    mask_spy = _MaskSpy()
    monkeypatch.setattr(symbol_checker, "mask_comments_and_strings", mask_spy)

    patched_content = (
        "const keptVal = 10;\n"
        "// helperVal in comment should not count\n"
        "export function run() {\n"
        "    return keptVal + helperVal;\n"
        "}\n"
    )
    warnings = detect_net_omitted_symbols(
        patched_content=patched_content,
        deleted_symbols={"helperVal"},
        filename="app.ts",
    )
    assert mask_spy.call_count == 1
    assert len(warnings) == 1
    assert "Symbol Omission Alert: 'helperVal'" in warnings[0]


def test_detect_net_omitted_symbols_broken_python_indented_fallback():
    patched_content = (
        "    kept_val = 1\n"
        "    def broken(:\n"
        "        return omitted_val\n"
    )
    warnings = detect_net_omitted_symbols(
        patched_content=patched_content,
        deleted_symbols={"kept_val", "omitted_val"},
        filename="broken.py",
    )
    assert len(warnings) == 1
    assert "Symbol Omission Alert: 'omitted_val'" in warnings[0]
    assert all("'kept_val'" not in w for w in warnings)


def test_detect_net_omitted_symbols_py_seam_and_after_tree_legb():
    factory_calls = 0

    def counting_factory() -> set[str]:
        nonlocal factory_calls
        factory_calls += 1
        return {"helper_val"}

    # 1. Valid .py with original_content: 0 factory calls, pre-existing unbound suppressed, real omission detected
    orig_valid = (
        "def run():\n"
        "    helper_val = 10\n"
        "    return helper_val + already_unbound\n"
    )
    patched_valid = (
        "def run():\n"
        "    return helper_val + already_unbound\n"
    )
    warnings = detect_net_omitted_symbols(
        patched_content=patched_valid,
        deleted_symbols=None,
        filename="mod.py",
        original_content=orig_valid,
        deleted_symbols_factory=counting_factory,
    )
    assert factory_calls == 0
    assert len(warnings) == 1
    assert "Symbol Omission Alert: 'helper_val'" in warnings[0]
    assert all("already_unbound" not in w for w in warnings)

    # 2. Broken original_content + clean multi-scope patched: factory called once, after_tree LEGB detects unbound in func_a
    orig_broken = "def broken(:\n    helper_val = 1\n"
    patched_multiscope = (
        "def func_a():\n"
        "    return helper_val\n"
        "\n"
        "def func_b():\n"
        "    helper_val = 2\n"
        "    return helper_val\n"
    )
    warnings_legb = detect_net_omitted_symbols(
        patched_content=patched_multiscope,
        deleted_symbols=None,
        filename="mod.py",
        original_content=orig_broken,
        deleted_symbols_factory=counting_factory,
    )
    assert factory_calls == 1
    assert len(warnings_legb) == 1
    assert "Symbol Omission Alert: 'helper_val'" in warnings_legb[0]

    # 3. Direct JS/TS call with deleted_symbols=None and counting factory
    ts_factory_calls = 0

    def ts_counting_factory() -> set[str]:
        nonlocal ts_factory_calls
        ts_factory_calls += 1
        return {"helperVal"}

    ts_warnings = detect_net_omitted_symbols(
        patched_content="console.log(helperVal);\n",
        deleted_symbols=None,
        filename="app.ts",
        original_content="const helperVal = 1;\nconsole.log(helperVal);\n",
        deleted_symbols_factory=ts_counting_factory,
    )
    assert ts_factory_calls == 1
    assert any("Symbol Omission Alert: 'helperVal'" in w for w in ts_warnings)


def test_detect_net_omitted_symbols_size_limits_zero_ast_parse(monkeypatch):
    from patchitright_mcp import symbol_checker

    real_parse = symbol_checker.ast.parse
    parse_calls = 0

    def spy_parse(*args, **kwargs):
        nonlocal parse_calls
        parse_calls += 1
        return real_parse(*args, **kwargs)

    monkeypatch.setattr(symbol_checker.ast, "parse", spy_parse)

    too_many_lines = "x = 1\n" * (symbol_checker.MAX_FILE_LINES + 1)
    too_many_bytes_ascii = "a = 1  # " + ("x" * symbol_checker.MAX_FILE_BYTES) + "\n"
    # Non-ASCII: len(text) <= MAX_FILE_BYTES, but UTF-8 byte length > MAX_FILE_BYTES (3 bytes per char)
    non_ascii_len = (symbol_checker.MAX_FILE_BYTES // 3) + 10
    too_many_bytes_utf8 = "# " + ("中" * non_ascii_len) + "\n"
    assert len(too_many_bytes_utf8) <= symbol_checker.MAX_FILE_BYTES
    assert len(too_many_bytes_utf8.encode("utf-8")) > symbol_checker.MAX_FILE_BYTES

    small_valid = "def run():\n    return helper_val\n"

    for oversized in (too_many_lines, too_many_bytes_ascii, too_many_bytes_utf8):
        assert (
            detect_net_omitted_symbols(
                patched_content=oversized,
                deleted_symbols={"helper_val"},
                filename="big.py",
                original_content=small_valid,
            )
            == []
        )
        assert (
            detect_net_omitted_symbols(
                patched_content=small_valid,
                deleted_symbols={"helper_val"},
                filename="big.py",
                original_content=oversized,
            )
            == []
        )

    assert parse_calls == 0


def test_python_null_byte_value_error_symmetry_real_and_mocked(monkeypatch):
    from patchitright_mcp import symbol_checker

    patched_multiscope = (
        "def func_a():\n"
        "    return helper_val\n"
        "\n"
        "def func_b():\n"
        "    helper_val = 2\n"
        "    return helper_val\n"
    )

    def _run_null_byte_assertions():
        # 1. extract_declarations with null byte falls back cleanly
        decls = extract_declarations("helper_val = 1\x00\n", "mod.py")
        assert "helper_val" in decls

        # 2. Broken original_content + removed_slices with \x00, clean multi-scope patched_content -> after_tree LEGB
        w1 = detect_net_omitted_symbols(
            patched_content=patched_multiscope,
            deleted_symbols=None,
            filename="mod.py",
            original_content="helper_val = 1\x00\ndef func_a():\n    return helper_val\n",
            removed_slices=["helper_val = 1\x00\n"],
        )
        assert len(w1) == 1
        assert "Symbol Omission Alert: 'helper_val'" in w1[0]

        # 3. Null byte inside patched_content itself (original_content=None) -> masked-reference fallback
        w2 = detect_net_omitted_symbols(
            patched_content="result = helper_val\n# \x00\n",
            deleted_symbols={"helper_val"},
            filename="mod.py",
            original_content=None,
        )
        assert any("Symbol Omission Alert: 'helper_val'" in w for w in w2)

        # 4. Null byte inside patched_content itself (with valid original_content) -> masked-reference fallback
        w3 = detect_net_omitted_symbols(
            patched_content="result = helper_val\n# \x00\n",
            deleted_symbols={"helper_val"},
            filename="mod.py",
            original_content="helper_val = 1\nresult = helper_val\n",
        )
        assert any("Symbol Omission Alert: 'helper_val'" in w for w in w3)

    # Pass A: real runtime behavior on current Python version
    _run_null_byte_assertions()

    # Pass B: version-independent Python 3.10 ValueError simulation
    real_parse = symbol_checker.ast.parse

    def py310_null_byte_parse(source, *args, **kwargs):
        if isinstance(source, str) and "\x00" in source:
            raise ValueError("source code string cannot contain null bytes")
        return real_parse(source, *args, **kwargs)

    monkeypatch.setattr(symbol_checker.ast, "parse", py310_null_byte_parse)
    _run_null_byte_assertions()


def test_analyze_python_scopes_hoisted_constants_and_legb_parity():
    from patchitright_mcp import symbol_checker

    assert symbol_checker._AST_TYPE_ALIAS is getattr(ast, "TypeAlias", None)
    assert symbol_checker._AST_MATCH_CASE is getattr(ast, "match_case", None)

    module_src = (
        "MOD_CONST = 10\n"
        "def init_global():\n"
        "    global glob_state\n"
        "    glob_state = MOD_CONST\n"
        "def outer_fn(outer_arg):\n"
        "    captured_val = outer_arg + 1\n"
        "    def inner_fn():\n"
        "        return captured_val + glob_state\n"
        "    return inner_fn\n"
        "class MyBox:\n"
        "    cls_attr = 5\n"
        "    cls_comp = [c_elem for c_elem in [cls_attr]]\n"
        "    cls_lam = (lambda lv: lv + cls_attr)\n"
        "    def method(self):\n"
        "        return MOD_CONST + glob_state + cls_attr\n"
        "pairs = [(row, col) for row in [[1, 2]] for col in row if col > 0 and ghost_guard]\n"
        "def match_fn(subject):\n"
        "    match subject:\n"
        "        case [pat_head, *pat_rest]:\n"
        "            return pat_head + len(pat_rest) + ghost_match\n"
    )
    tree = ast.parse(module_src)
    unbound_refs, all_bound, has_star_import = symbol_checker._analyze_python_scopes(tree)

    assert unbound_refs == {
        "cls_attr": {13, 15},
        "ghost_guard": {16},
        "ghost_match": {20},
    }
    expected_bound = {
        "MOD_CONST",
        "init_global",
        "glob_state",
        "outer_fn",
        "outer_arg",
        "captured_val",
        "inner_fn",
        "MyBox",
        "cls_attr",
        "cls_comp",
        "c_elem",
        "cls_lam",
        "lv",
        "method",
        "self",
        "pairs",
        "row",
        "col",
        "match_fn",
        "subject",
        "pat_head",
        "pat_rest",
    }
    assert expected_bound <= all_bound
    assert has_star_import is False

    # Public detect_omitted_symbols on same module: deleting MOD_CONST or global binding emits alert
    mod_slice = "MOD_CONST = 10\n"
    m_start = module_src.find(mod_slice)
    w_mod = detect_omitted_symbols(
        file_content=module_src,
        match_start=m_start,
        match_end=m_start + len(mod_slice),
        original_slice=mod_slice,
        replace_content="# removed\n",
        filename="legb.py",
    )
    assert any("Symbol Omission Alert: 'MOD_CONST'" in w for w in w_mod)

    glob_slice = "    global glob_state\n    glob_state = MOD_CONST\n"
    g_start = module_src.find(glob_slice)
    w_glob = detect_omitted_symbols(
        file_content=module_src,
        match_start=g_start,
        match_end=g_start + len(glob_slice),
        original_slice=glob_slice,
        replace_content="    pass\n",
        filename="legb.py",
    )
    assert any("Symbol Omission Alert: 'glob_state'" in w for w in w_glob)


@pytest.mark.skipif(sys.version_info < (3, 12), reason="PEP 695 type params require Python 3.12+")
def test_analyze_python_scopes_pep695_type_params():
    from patchitright_mcp import symbol_checker

    src = (
        "type Alias = int\n"
        "type Box[T] = list[T]\n"
        "def generic_fn[T](x: T) -> T:\n"
        "    return x\n"
    )
    unbound_refs, all_bound, has_star_import = symbol_checker._analyze_python_scopes(ast.parse(src))
    assert "T" not in unbound_refs
    assert {"Alias", "Box", "generic_fn"} <= all_bound
    assert has_star_import is False
