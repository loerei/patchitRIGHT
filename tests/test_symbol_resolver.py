"""Unit tests for clean-room on-demand AST symbol resolution."""

from pathlib import Path

import pytest

from patchitright_mcp.body_parser import ParsedTreeContext, get_body_range
from patchitright_mcp.line_matcher import _resolve_ast_boundaries
from patchitright_mcp.symbol_resolver import (
    extract_symbols,
    resolve_symbol,
    resolve_symbol_with_tree,
)


class TestPythonSymbolResolution:
    """Tests for Python AST symbol resolution."""

    def test_top_level_and_async_functions(self):
        src = (
            "def first(a):\n"
            "    return a + 1\n\n"
            "async def second(b):\n"
            "    return b\n"
        )
        m1 = resolve_symbol("mod.py", src, "first")
        assert (m1.start_line, m1.end_line) == (1, 2)
        m2 = resolve_symbol("mod.py", src, "second")
        assert (m2.start_line, m2.end_line) == (4, 5)

    def test_decorated_python_function_includes_decorators(self):
        src = (
            "@first_dec\n"
            "@second_dec(arg=1)\n"
            "def handler(req):\n"
            "    return req\n"
        )
        m = resolve_symbol("mod.py", src, "handler")
        assert (m.start_line, m.end_line) == (1, 4)

    def test_class_and_qualified_methods(self):
        src = (
            "class Alpha:\n"
            "    def run(self):\n"
            "        return 1\n\n"
            "class Beta:\n"
            "    def run(self):\n"
            "        return 2\n"
        )
        cls = resolve_symbol("mod.py", src, "Alpha")
        assert (cls.start_line, cls.end_line) == (1, 3)

        m_beta = resolve_symbol("mod.py", src, "Beta.run")
        assert (m_beta.start_line, m_beta.end_line) == (6, 7)

        # Unqualified ambiguous short name raises clear error with candidates
        with pytest.raises(ValueError, match="Multiple symbols"):
            resolve_symbol("mod.py", src, "run")

        # Line hints disambiguate unqualified short name
        m_hint = resolve_symbol("mod.py", src, "run", hint_start=1, hint_end=4)
        assert (m_hint.start_line, m_hint.end_line) == (2, 3)

    def test_python_overload_prefers_concrete_implementation(self):
        src = (
            "from typing import overload\n\n"
            "@overload\n"
            "def parse(x: int) -> int: ...\n\n"
            "@overload\n"
            "def parse(x: str) -> str: ...\n\n"
            "def parse(x):\n"
            "    return x\n"
        )
        m = resolve_symbol("mod.py", src, "parse")
        assert (m.start_line, m.end_line) == (9, 10)

    def test_symbol_not_found_lists_candidates(self):
        src = "def existing_fn():\n    pass\n"
        with pytest.raises(ValueError, match="not found"):
            resolve_symbol("mod.py", src, "missing_fn")


class TestJsTsSymbolResolution:
    """Tests for JavaScript, TypeScript, and TSX symbol resolution."""

    def test_js_functions_arrows_and_exports(self):
        src = (
            "function plain(a) {\n"
            "  return a;\n"
            "}\n\n"
            "export async function fetchItem(id) {\n"
            "  return id;\n"
            "}\n\n"
            "export default function main() {\n"
            "  return 0;\n"
            "}\n\n"
            "export const add = (a, b) => {\n"
            "  return a + b;\n"
            "};\n\n"
            "const dbl = x => x * 2;\n"
        )
        assert (resolve_symbol("app.js", src, "plain").start_line, resolve_symbol("app.js", src, "plain").end_line) == (1, 3)
        assert (resolve_symbol("app.js", src, "fetchItem").start_line, resolve_symbol("app.js", src, "fetchItem").end_line) == (5, 7)
        assert (resolve_symbol("app.js", src, "main").start_line, resolve_symbol("app.js", src, "main").end_line) == (9, 11)
        assert (resolve_symbol("app.js", src, "add").start_line, resolve_symbol("app.js", src, "add").end_line) == (13, 15)
        assert (resolve_symbol("app.js", src, "dbl").start_line, resolve_symbol("app.js", src, "dbl").end_line) == (17, 17)

    def test_ts_decorators_jsdoc_class_and_methods(self):
        src = (
            "/** Service doc */\n"
            "@Injectable()\n"
            "export class UserService {\n"
            "  /** Update user */\n"
            "  @Log()\n"
            "  async update(id: string) {\n"
            "    return id;\n"
            "  }\n\n"
            "  get count() {\n"
            "    return 1;\n"
            "  }\n\n"
            "  set count(v: number) {\n"
            "    void v;\n"
            "  }\n"
            "}\n"
        )
        cls = resolve_symbol("svc.ts", src, "UserService")
        assert (cls.start_line, cls.end_line) == (1, 17)

        upd = resolve_symbol("svc.ts", src, "UserService.update")
        assert (upd.start_line, upd.end_line) == (4, 8)

        # Getter & setter share property name; line hint disambiguates
        getter = resolve_symbol("svc.ts", src, "count", hint_start=9, hint_end=12)
        assert (getter.start_line, getter.end_line) == (10, 12)
        setter = resolve_symbol("svc.ts", src, "count", hint_start=13, hint_end=16)
        assert (setter.start_line, setter.end_line) == (14, 16)

    def test_ts_overloads_generics_and_tsx(self):
        src = (
            "function format(v: number): string;\n"
            "function format(v: string): string;\n"
            "function format<T>(v: T): string {\n"
            "  return String(v);\n"
            "}\n\n"
            "export const Badge = ({ label }: { label: string }) => {\n"
            "  return <span>{label}</span>;\n"
            "};\n"
        )
        fmt = resolve_symbol("ui.tsx", src, "format")
        assert (fmt.start_line, fmt.end_line) == (3, 5)

        badge = resolve_symbol("ui.tsx", src, "Badge")
        assert (badge.start_line, badge.end_line) == (7, 9)


class TestMultiLanguageAndFallbackSymbolResolution:
    """Tests for Go, Rust, C/C++, Java, C#, CSS, HTML, and no-treesitter fallback."""

    def test_go_functions_methods_and_types(self):
        src = (
            "package srv\n\n"
            "type Server struct {\n"
            "    port int\n"
            "}\n\n"
            "func (s *Server) Start() int {\n"
            "    return s.port\n"
            "}\n\n"
            "func TopHelper() {}\n"
        )
        assert (resolve_symbol("srv.go", src, "Server").start_line, resolve_symbol("srv.go", src, "Server").end_line) == (3, 5)
        assert (resolve_symbol("srv.go", src, "Server.Start").start_line, resolve_symbol("srv.go", src, "Server.Start").end_line) == (7, 9)
        assert (resolve_symbol("srv.go", src, "TopHelper").start_line, resolve_symbol("srv.go", src, "TopHelper").end_line) == (11, 11)

    def test_rust_attributes_structs_and_impl_methods(self):
        src = (
            "#[inline]\n"
            "fn compute() -> u32 {\n"
            "    42\n"
            "}\n\n"
            "struct Pt {\n"
            "    x: i32,\n"
            "}\n\n"
            "impl Pt {\n"
            "    fn get(&self) -> i32 {\n"
            "        self.x\n"
            "    }\n"
            "}\n"
        )
        comp = resolve_symbol("lib.rs", src, "compute")
        assert (comp.start_line, comp.end_line) == (1, 4)
        get_m = resolve_symbol("lib.rs", src, "Pt::get")
        assert (get_m.start_line, get_m.end_line) == (11, 13)

    def test_cpp_definition_beats_forward_declaration(self):
        src = (
            "int calculate(int x);\n\n"
            "namespace math {\n"
            "class Calc {\n"
            "public:\n"
            "    int run();\n"
            "};\n"
            "}\n\n"
            "int math::Calc::run() {\n"
            "    return 1;\n"
            "}\n\n"
            "int calculate(int x) {\n"
            "    return x * 2;\n"
            "}\n"
        )
        calc = resolve_symbol("calc.cpp", src, "calculate")
        assert (calc.start_line, calc.end_line) == (14, 16)
        assert calc.has_body is True

        m = resolve_symbol("calc.cpp", src, "math::Calc::run")
        assert (m.start_line, m.end_line) == (10, 12)

        proto = resolve_symbol("proto.h", "int proto_only(int x);\n", "proto_only")
        assert (proto.start_line, proto.end_line) == (1, 1)
        assert proto.has_body is False

    def test_java_and_csharp(self):
        java_src = (
            "public class Service {\n"
            "    @Override\n"
            "    public int compute() {\n"
            "        return 10;\n"
            "    }\n"
            "}\n"
        )
        jm = resolve_symbol("Service.java", java_src, "Service.compute")
        assert (jm.start_line, jm.end_line) == (2, 5)

        cs_src = (
            "namespace N {\n"
            "    public class C {\n"
            "        public int Add(int a, int b) => a + b;\n"
            "    }\n"
            "}\n"
        )
        cm = resolve_symbol("C.cs", cs_src, "N.C.Add")
        assert (cm.start_line, cm.end_line) == (3, 3)

    def test_css_and_html(self):
        css_src = ".btn {\n  color: red;\n}\n\n#main {\n  margin: 0;\n}\n"
        btn = resolve_symbol("app.css", css_src, ".btn")
        assert (btn.start_line, btn.end_line) == (1, 3)
        main = resolve_symbol("app.css", css_src, "#main")
        assert (main.start_line, main.end_line) == (5, 7)

        html_src = '<div id="app" class="shell">\n  <p>Hello</p>\n</div>\n<img src="a.png" />\n'
        app_div = resolve_symbol("index.html", html_src, "#app")
        assert (app_div.start_line, app_div.end_line) == (1, 3)
        assert app_div.has_body is True

        p_el = resolve_symbol("index.html", html_src, "p")
        assert (p_el.start_line, p_el.end_line) == (2, 2)

        img = resolve_symbol("index.html", html_src, "img")
        assert (img.start_line, img.end_line) == (4, 4)
        assert img.has_body is False

    def test_js_fallback_when_treesitter_unavailable(self, monkeypatch):
        from patchitright_mcp import symbol_resolver

        src = "function helper(x) {\n  return x + 1;\n}\n"
        monkeypatch.setattr(symbol_resolver, "_get_ts_parser", lambda _lang: None)
        m = resolve_symbol("app.js", src, "helper")
        assert (m.start_line, m.end_line) == (1, 3)

def test_getter_preferred_over_setter_when_unhinted():
    js_src = "class Box {\n  get v() {\n    return 1;\n  }\n  set v(x) {\n    void x;\n  }\n}\n"
    gm = resolve_symbol("box.js", js_src, "v")
    assert (gm.start_line, gm.end_line) == (2, 4)

    py_src = (
        "class Box:\n"
        "    @property\n"
        "    def v(self):\n"
        "        return 1\n\n"
        "    @v.setter\n"
        "    def v(self, x):\n"
        "        pass\n"
    )
    pm = resolve_symbol("box.py", py_src, "v")
    assert (pm.start_line, pm.end_line) == (2, 4)


def test_cpp_header_and_anonymous_namespace_and_inline_struct():
    from patchitright_mcp.body_parser import get_body_range

    header_src = (
        "#pragma once\n"
        "class Widget {\n"
        "public:\n"
        "    int size() { return 1; }\n"
        "};\n"
        "namespace {\n"
        "void hidden() {}\n"
        "}\n"
        "struct InlineBox {\n"
        "    void pack() {}\n"
        "} box_inst;\n"
    )
    cls = resolve_symbol("widget.h", header_src, "Widget")
    assert (cls.start_line, cls.end_line) == (2, 5)
    meth = resolve_symbol("widget.h", header_src, "Widget.size")
    assert (meth.start_line, meth.end_line) == (4, 4)
    body_range = get_body_range(header_src, "widget.h", 4, 4)
    assert body_range is not None
    assert (body_range.start_line, body_range.end_line) == (4, 4)

    hidden = resolve_symbol("widget.h", header_src, "hidden")
    assert (hidden.start_line, hidden.end_line) == (7, 7)

    pack = resolve_symbol("widget.h", header_src, "InlineBox.pack")
    assert (pack.start_line, pack.end_line) == (10, 10)


def test_partial_declaration_rejected_for_full_scope():
    from pathlib import Path
    from patchitright_mcp.line_matcher import _resolve_ast_boundaries

    src = "const a = () => 1,\n      b = () => 2;\n"
    sym = resolve_symbol("app.js", src, "a")
    assert sym.is_partial_declaration is True

    _, _, full_err, _ = _resolve_ast_boundaries(
        Path("."), Path("app.js"), "a", symbol_scope="full", file_content=src
    )
    assert isinstance(full_err, dict)
    assert "shares a declaration with other symbols" in full_err["error"]

    b_start, b_end, b_err, _ = _resolve_ast_boundaries(
        Path("."), Path("app.js"), "a", symbol_scope="boundary", file_content=src
    )
    assert b_err is None
    assert (b_start, b_end) == (1, 1)

    body_start, body_end, body_err, _ = _resolve_ast_boundaries(
        Path("."), Path("app.js"), "a", symbol_scope="body", file_content=src
    )
    assert body_err is None
    assert (body_start, body_end) == (1, 1)


def test_go_multiline_doc_comments_and_nested_wrappers():
    go_src = (
        "// Run executes the job.\n"
        "// It retries on transient failure.\n"
        "func Run() {\n"
        "    return\n"
        "}\n"
    )
    go_sym = resolve_symbol("main.go", go_src, "Run")
    assert (go_sym.start_line, go_sym.end_line) == (1, 5)

    js_src = (
        "class C {\n"
        "  m() {\n"
        "    function inner() {\n"
        "      return 1;\n"
        "    }\n"
        "    return inner();\n"
        "  }\n"
        "}\n"
        "if (true) {\n"
        "  function conditionalFn() { return 2; }\n"
        "}\n"
    )
    assert resolve_symbol("app.js", js_src, "C.m.inner").start_line == 3
    assert resolve_symbol("app.js", js_src, "conditionalFn").start_line == 10

    rust_src = "fn outer() {\n    fn inner() {}\n}\n"
    assert resolve_symbol("lib.rs", rust_src, "outer.inner").start_line == 2

    py_src = (
        "def dispatch(x):\n"
        "    match x:\n"
        "        case 1:\n"
        "            def handler():\n"
        "                return 1\n"
    )
    assert resolve_symbol("disp.py", py_src, "dispatch.handler").start_line == 4

    css_src = "@supports (display: grid) {\n  .card {\n    color: red;\n  }\n}\n"
    card = resolve_symbol("app.css", css_src, ".card")
    assert (card.start_line, card.end_line) == (2, 4)


def test_fallback_ignores_braces_in_strings_and_comments(monkeypatch):
    from patchitright_mcp import symbol_resolver

    monkeypatch.setattr(symbol_resolver, "_get_ts_parser", lambda _lang: None)

    js_src = (
        "function demo() {\n"
        '  const s = "}";\n'
        "  // }\n"
        "  /* } */\n"
        "  return s;\n"
        "}\n"
    )
    demo = resolve_symbol("app.js", js_src, "demo")
    assert (demo.start_line, demo.end_line) == (1, 6)

    rust_src = "pub struct Point {\n    x: i32,\n}\n"
    pt = resolve_symbol("point.rs", rust_src, "Point")
    assert (pt.start_line, pt.end_line) == (1, 3)

    go_src = "func (s *Srv) Handle() {\n    return\n}\n"
    hdl = resolve_symbol("srv.go", go_src, "Handle")
    assert (hdl.start_line, hdl.end_line) == (1, 3)


class TestParsedTreeReuseAndSizeLimits:
    """Tests for resolve_symbol_with_tree, single-parse reuse, and aligned size limits."""

    def test_resolve_symbol_with_tree_returns_context_only_for_treesitter(self, monkeypatch):
        from patchitright_mcp import symbol_resolver

        ts_src = "export function compute(x: number): number {\n  return x * 2;\n}\n"
        ts_match, ts_ctx = resolve_symbol_with_tree("mod.ts", ts_src, "compute")
        assert (ts_match.start_line, ts_match.end_line) == (1, 3)
        assert isinstance(ts_ctx, ParsedTreeContext)
        assert ts_ctx.language == "typescript"
        assert ts_ctx.norm_source == ts_src
        assert ts_ctx.source_bytes == ts_src.encode("utf-8")

        py_src = "def compute(x):\n    return x * 2\n"
        py_match, py_ctx = resolve_symbol_with_tree("mod.py", py_src, "compute")
        assert (py_match.start_line, py_match.end_line) == (1, 2)
        assert py_ctx is None

        # Regex fallback returns None for parsed_ctx.
        monkeypatch.setattr(symbol_resolver, "_get_ts_parser", lambda _lang: None)
        fb_match, fb_ctx = resolve_symbol_with_tree("mod.ts", ts_src, "compute")
        assert fb_match.kind == "fallback"
        assert fb_ctx is None

    @pytest.mark.parametrize("eol", ["\n", "\r\n"], ids=["lf", "crlf"])
    def test_resolve_ast_boundaries_body_parses_ts_once(self, monkeypatch, eol: str):
        import tree_sitter

        src = eol.join([
            "// café 日本語 header",
            "export function greet(name: string): string {",
            "  const greeting = `héllo ${name} 🚀`;",
            "  return greeting;",
            "}",
            "",
        ])

        parse_calls = 0
        orig_parse = tree_sitter.Parser.parse

        def spy_parse(self, *args, **kwargs):
            nonlocal parse_calls
            parse_calls += 1
            return orig_parse(self, *args, **kwargs)

        monkeypatch.setattr(tree_sitter.Parser, "parse", spy_parse)

        start_l, end_l, err, body_range = _resolve_ast_boundaries(
            Path("."),
            Path("greet.ts"),
            "greet",
            symbol_scope="body",
            file_content=src,
        )

        assert err is None
        assert body_range is not None
        assert (start_l, end_l) == (2, 5)
        assert (body_range.start_line, body_range.end_line) == (2, 5)
        assert parse_calls == 1

    @pytest.mark.parametrize(
        ("file_path", "symbol_name", "lf_source"),
        [
            (
                "calc.ts",
                "calcΩ",
                "// café 日本語\nexport function calcΩ(x: number): number {\n  const s = 'héllo';\n  return x + s.length;\n}\n",
            ),
            (
                "ui.tsx",
                "Badgeλ",
                "// 日本語 TSX\nexport const Badgeλ = ({ text }: { text: string }) => {\n  return <span title=\"café\">{text}</span>;\n};\n",
            ),
            (
                "srv.go",
                "Server.ComputeΩ",
                "package srv\n\ntype Server struct{}\n\n// Привет\nfunc (s *Server) ComputeΩ(x int) int {\n\treturn x + len(\"café\")\n}\n",
            ),
            (
                "lib.rs",
                "calc_utf8",
                "// 日本語\npub fn calc_utf8(x: usize) -> usize {\n    let s = \"café 🚀\";\n    x + s.len()\n}\n",
            ),
        ],
    )
    def test_resolve_ast_boundaries_body_parity_across_languages_and_crlf(
        self,
        monkeypatch,
        file_path: str,
        symbol_name: str,
        lf_source: str,
    ):
        import tree_sitter

        sym = resolve_symbol(file_path, lf_source, symbol_name)
        expected = get_body_range(lf_source, file_path, sym.start_line, sym.end_line)

        parse_calls = 0
        orig_parse = tree_sitter.Parser.parse

        def spy_parse(self, *args, **kwargs):
            nonlocal parse_calls
            parse_calls += 1
            return orig_parse(self, *args, **kwargs)

        monkeypatch.setattr(tree_sitter.Parser, "parse", spy_parse)

        for variant in (lf_source, lf_source.replace("\n", "\r\n")):
            parse_calls = 0

            s_line, e_line, err, body_range = _resolve_ast_boundaries(
                Path("."),
                Path(file_path),
                symbol_name,
                symbol_scope="body",
                file_content=variant,
            )
            assert err is None
            assert body_range == expected
            assert (s_line, e_line) == (expected.start_line, expected.end_line)
            assert parse_calls == 1

    def test_over_50k_lines_ts_skips_treesitter_while_py_retains_stdlib_ast(self, monkeypatch):
        import tree_sitter

        parse_calls = 0
        orig_parse = tree_sitter.Parser.parse

        def spy_parse(self, *args, **kwargs):
            nonlocal parse_calls
            parse_calls += 1
            return orig_parse(self, *args, **kwargs)

        monkeypatch.setattr(tree_sitter.Parser, "parse", spy_parse)

        # >50,000 lines, well under 5 MB.
        ts_prefix = "\n" * 50_005
        ts_src = ts_prefix + "function hugeTail(x: number): number {\n  return x;\n}\n"
        assert ts_src.count("\n") > 50_000
        assert len(ts_src.encode("utf-8")) < 5 * 1024 * 1024

        ts_match, ts_ctx = resolve_symbol_with_tree("huge.ts", ts_src, "hugeTail")
        assert parse_calls == 0
        assert ts_ctx is None
        assert ts_match.kind == "fallback"
        assert (ts_match.start_line, ts_match.end_line) == (50_006, 50_008)

        # >50,000 lines (<5 MB) Python file still resolves nested class method via stdlib ast.
        py_prefix = "\n" * 50_005
        py_src = (
            py_prefix
            + "class MyClass:\n"
            + "    def target_method(self, x):\n"
            + "        return x + 1\n"
        )
        assert py_src.count("\n") > 50_000
        assert len(py_src.encode("utf-8")) < 5 * 1024 * 1024

        py_match, py_ctx = resolve_symbol_with_tree("huge.py", py_src, "MyClass.target_method")
        assert py_match.qualified_name == "MyClass.target_method"
        assert py_match.kind == "function"
        assert py_match.kind != "fallback"
        assert py_ctx is None
        assert (py_match.start_line, py_match.end_line) == (50_007, 50_008)
        assert parse_calls == 0

    def test_python_ast_byte_limit_tracks_body_parser_constant(self, monkeypatch):
        from patchitright_mcp import body_parser

        py_src = (
            "class Alpha:\n"
            "    def run(self):\n"
            "        return 1\n"
        )
        monkeypatch.setattr(body_parser, "MAX_BYTES_FOR_TREESITTER", 10)
        syms = extract_symbols("small.py", py_src)
        # When MAX_BYTES_FOR_TREESITTER is patched below file size, stdlib ast is skipped
        # and regex fallback runs instead.
        assert syms
        assert all(s.kind == "fallback" for s in syms)

    def test_resolve_symbol_reuses_thread_local_treesitter_parser(self, monkeypatch):
        import tree_sitter_language_pack

        from patchitright_mcp import body_parser, symbol_resolver

        orig_get_parser = tree_sitter_language_pack.get_parser

        class _SpyGetParser:
            def __init__(self) -> None:
                self.call_count = 0

            def __call__(self, lang: str):
                self.call_count += 1
                return orig_get_parser(lang)

        spy = _SpyGetParser()
        monkeypatch.setattr("tree_sitter_language_pack.get_parser", spy)

        src = "function a() { return 1; }\n"
        m1 = resolve_symbol("app.ts", src, "a")
        m2 = resolve_symbol("app.ts", src, "a")

        assert m1 == m2
        assert m1.name == "a"
        assert (m1.start_line, m1.end_line) == (1, 1)
        assert m1.kind == "function"
        assert spy.call_count == 1
        assert symbol_resolver._get_ts_parser("typescript") is body_parser.get_treesitter_parser("typescript")
        assert spy.call_count == 1

