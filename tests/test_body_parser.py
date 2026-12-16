"""Unit tests for body_parser.py — body boundary extraction from JS/TS/TSX."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from patchitright_mcp.body_parser import (
    BodyRange,
    ParsedTreeContext,
    detect_indent,
    detect_language,
    get_body_range,
    normalize_indent,
    pad_block_newlines,
)


# ---------------------------------------------------------------------------
# Tree-sitter primary path
# ---------------------------------------------------------------------------


class TestTreeSitterBodyParsing:
    """Tests that exercise the tree-sitter primary parser."""

    def test_function_declaration(self):
        src = "function foo() { return 1; }"
        r = get_body_range(src, "test.js", 1, 1)
        assert r.is_expression is False
        inner = src[r.start_col : r.end_col]
        assert inner.strip() == "return 1;"

    def test_arrow_block_body(self):
        src = "const fn = () => { return 1; }"
        r = get_body_range(src, "test.js", 1, 1)
        assert r.is_expression is False
        inner = src[r.start_col : r.end_col]
        assert inner.strip() == "return 1;"

    def test_arrow_expression_body(self):
        src = "const fn = () => 42"
        r = get_body_range(src, "test.js", 1, 1)
        assert r.is_expression is True
        inner = src[r.start_col : r.end_col]
        assert inner == "42"

    def test_class_method(self):
        src = "class C {\n  m() { body_here }\n}"
        r = get_body_range(src, "test.js", 2, 2)
        lines = src.split("\n")
        inner = lines[r.start_line - 1][r.start_col : r.end_col]
        assert inner.strip() == "body_here"

    def test_getter(self):
        src = "class C {\n  get x() { return 1; }\n}"
        r = get_body_range(src, "test.js", 2, 2)
        assert r.is_expression is False
        lines = src.split("\n")
        inner = lines[r.start_line - 1][r.start_col : r.end_col]
        assert inner.strip() == "return 1;"

    def test_setter(self):
        src = "class C {\n  set x(v) { this._x = v; }\n}"
        r = get_body_range(src, "test.js", 2, 2)
        assert r.is_expression is False
        lines = src.split("\n")
        inner = lines[r.start_line - 1][r.start_col : r.end_col]
        assert inner.strip() == "this._x = v;"

    def test_async_function(self):
        src = "async function f() { await x(); }"
        r = get_body_range(src, "test.js", 1, 1)
        assert r.is_expression is False
        inner = src[r.start_col : r.end_col]
        assert inner.strip() == "await x();"

    def test_generator(self):
        src = "function* g() { yield 1; }"
        r = get_body_range(src, "test.js", 1, 1)
        assert r.is_expression is False
        inner = src[r.start_col : r.end_col]
        assert inner.strip() == "yield 1;"

    def test_destructured_params(self):
        src = "function f({ a, b }) { return a; }"
        r = get_body_range(src, "test.js", 1, 1)
        inner = src[r.start_col : r.end_col]
        assert inner.strip() == "return a;"
        # The `{` in params must NOT be confused with body start.
        assert r.start_col > src.index(")")

    def test_template_literal_braces(self):
        src = "function f() {\n  const s = `hello ${world}`;\n  return s;\n}"
        r = get_body_range(src, "test.js", 1, 4)
        assert r.is_expression is False
        lines = src.split("\n")
        # Body should span the inner lines (2-3).
        body_lines = lines[r.start_line - 1 : r.end_line]
        body_text = "\n".join(body_lines)
        assert "${world}" in body_text

    def test_string_braces(self):
        src = 'function f() {\n  const s = "{ not a brace }";\n  return s;\n}'
        r = get_body_range(src, "test.js", 1, 4)
        assert r.is_expression is False
        assert r.start_line == 1
        assert r.end_line == 4

    def test_comment_braces(self):
        src = "function f() {\n  // { comment }\n  return 1;\n}"
        r = get_body_range(src, "test.js", 1, 4)
        assert r.is_expression is False
        assert r.end_line == 4

    def test_nested_functions(self):
        src = (
            "function outer() {\n"
            "  function inner() { return 1; }\n"
            "  return inner();\n"
            "}"
        )
        r = get_body_range(src, "test.js", 1, 4)
        assert r.is_expression is False
        # Should return the OUTER body.
        assert r.start_line == 1
        assert r.end_line == 4

    def test_multiline_signature(self):
        src = "function foo(\n  a,\n  b\n) {\n  return a + b;\n}"
        r = get_body_range(src, "test.js", 1, 6)
        assert r.is_expression is False
        # Body `{` is on line 4.
        assert r.start_line == 4
        assert r.end_line == 6

    def test_ts_type_annotations(self):
        src = "function f<T>(x: { a: number }): { b: string } { return { b: 'ok' }; }"
        r = get_body_range(src, "test.ts", 1, 1)
        assert r.is_expression is False
        inner = src[r.start_col : r.end_col]
        assert "return" in inner
        # The `{` in type annotations must NOT be confused with body.
        assert "a: number" not in inner

    def test_ts_overloads_skip_bodiless(self):
        src = "function f(x: string): string;\nfunction f(x: any): any { return x; }"
        # The symbol range covers both lines (both have name "f").
        r = get_body_range(src, "test.ts", 1, 2)
        assert r.is_expression is False
        lines = src.split("\n")
        inner = lines[r.start_line - 1][r.start_col : r.end_col]
        assert inner.strip() == "return x;"

    def test_single_line_function_columns(self):
        src = "const f = () => { return 1; };"
        r = get_body_range(src, "test.js", 1, 1)
        assert r.is_expression is False
        assert r.start_line == 1
        assert r.end_line == 1
        # Verify column-level precision.
        inner = src[r.start_col : r.end_col]
        assert inner.strip() == "return 1;"

    def test_arrow_expression_no_semicolon_leak(self):
        src = "const fn = () => expr;"
        r = get_body_range(src, "test.js", 1, 1)
        assert r.is_expression is True
        inner = src[r.start_col : r.end_col]
        assert inner == "expr"
        assert ";" not in inner


# ---------------------------------------------------------------------------
# Fallback bracket matcher
# ---------------------------------------------------------------------------


class TestBracketMatchFallback:
    """Tests that exercise the bracket-matching fallback."""

    def _get_with_fallback(self, src: str, ext: str, start: int, end: int) -> BodyRange:
        """Force fallback by mocking tree-sitter import failure."""
        with patch("patchitright_mcp.body_parser._try_tree_sitter", side_effect=ImportError):
            return get_body_range(src, f"test{ext}", start, end)

    def test_fallback_when_treesitter_unavailable(self):
        src = "function foo() { return 1; }"
        r = self._get_with_fallback(src, ".js", 1, 1)
        assert r.is_expression is False
        inner = src[r.start_col : r.end_col]
        assert inner.strip() == "return 1;"

    def test_jsx_fallback_returns_error(self):
        src = "function foo() { return <div />; }"
        with pytest.raises(ValueError, match="JSX/TSX"):
            self._get_with_fallback(src, ".tsx", 1, 1)


# ---------------------------------------------------------------------------
# Indentation helpers
# ---------------------------------------------------------------------------


class TestIndentation:

    def test_indentation_min_baseline(self):
        # First line is deeply indented (comment), but body baseline is 2 spaces.
        body_lines = [
            "      // deeply indented comment",
            "  const a = 1;",
            "  return a;",
        ]
        indent = detect_indent(body_lines, "function f() {", [])
        assert indent == "  "

    def test_indentation_rebase(self):
        content = "const a = 1;\nreturn a;"
        result, adjusted, _ = normalize_indent(content, "    ")
        assert adjusted is True
        assert result == "    const a = 1;\n    return a;"

    def test_empty_body_indent_fallback(self):
        sig = "  function foo() {"
        file_lines = [
            "function outer() {",
            "  function foo() {}",
            "  const x = 1;",
            "}",
        ]
        indent = detect_indent([], sig, file_lines)
        # Signature has 2 spaces, file uses 2-space indent → fallback = "  " + "  " = "    "
        assert indent == "    "

    def test_empty_body_indent_fallback_tabs(self):
        sig = "\tfunction foo() {"
        file_lines = [
            "function outer() {",
            "\tfunction foo() {}",
            "\tconst x = 1;",
            "}",
        ]
        indent = detect_indent([], sig, file_lines)
        assert indent == "\t\t"


# ---------------------------------------------------------------------------
# Multibyte character handling
# ---------------------------------------------------------------------------


class TestMultibyte:

    def test_multibyte_column_conversion(self):
        # "🐛" is 4 bytes in UTF-8 but 1 character in Python.
        src = 'const a = "🐛";\nfunction f() { return 1; }'
        r = get_body_range(src, "test.js", 2, 2)
        lines = src.split("\n")
        inner = lines[r.start_line - 1][r.start_col : r.end_col]
        assert inner.strip() == "return 1;"


# ---------------------------------------------------------------------------
# Newline padding
# ---------------------------------------------------------------------------


class TestNewlinePadding:

    def test_newline_padding_block(self):
        content = "  console.log('hello');"
        result, padded = pad_block_newlines(content, "", is_crlf=False)
        assert padded is True
        assert result.startswith("\n")
        assert result.endswith("\n")

    def test_no_padding_expression(self):
        # Expression bodies should NOT be padded — caller decides.
        content = "x + 1"
        # pad_block_newlines is only called for brace blocks,
        # so this test just verifies the function exists and works.
        _, padded = pad_block_newlines(content, "", is_crlf=False)
        # Even though it pads, the caller won't call this for expressions.
        assert padded is True

    def test_crlf_padding(self):
        content = "  console.log('hello');"
        result, padded = pad_block_newlines(content, "", is_crlf=True)
        assert padded is True
        assert result.startswith("\r\n")

    def test_already_padded(self):
        content = "\n  console.log('hello');\n"
        _, padded = pad_block_newlines(content, "", is_crlf=False)
        assert padded is False


# ---------------------------------------------------------------------------
# Error cases
# ---------------------------------------------------------------------------


class TestErrorCases:

    def test_unsupported_extension(self):
        with pytest.raises(ValueError, match="Unsupported file extension"):
            get_body_range("some code", "test.unknown", 1, 1)

    def test_abstract_method_raises(self):
        src = "abstract class C {\n  abstract m(): void;\n}"
        with pytest.raises(ValueError, match="without a body"):
            get_body_range(src, "test.ts", 2, 2)

    # ---------------------------------------------------------------------------
    # Group 1 Languages (Go, Rust, C/C++, Java, C#) Tests
    # ---------------------------------------------------------------------------

    def test_go_function(self):
        src = "func add(a int, b int) int {\n  return a + b\n}"
        r = get_body_range(src, "test.go", 1, 3)
        assert r.is_expression is False
        # Body start/end checking:
        # start_line is 1 (where '{' is).
        # end_line is 3 (where '}' is).
        # inner is the content between { and }
        lines = src.split("\n")
        inner_first_line = lines[r.start_line - 1][r.start_col:]
        inner_last_line = lines[r.end_line - 1][:r.end_col]
        assert inner_first_line.strip() == ""
        assert inner_last_line.strip() == ""
        assert lines[1].strip() == "return a + b"

    def test_rust_function(self):
        src = "fn compute() -> u32 {\n    let x = 42;\n    x\n}"
        r = get_body_range(src, "test.rs", 1, 4)
        assert r.is_expression is False
        assert r.start_line == 1
        assert r.end_line == 4
        # Slice check
        body_lines = src.split("\n")
        # Line 1 start col is after '{'
        # Line 4 end col is before '}'
        assert body_lines[1].strip() == "let x = 42;"

    def test_cpp_function(self):
        src = "int calculateTotal(int x, int y) {\n    return x + y;\n}"
        r = get_body_range(src, "test.cpp", 1, 3)
        assert r.is_expression is False
        assert r.start_line == 1
        assert r.end_line == 3

    def test_cpp_header_prototype_raises(self):
        src = "int calculateTotal(int x, int y);"
        with pytest.raises(ValueError, match="without a body"):
            get_body_range(src, "test.h", 1, 1)

    def test_java_method(self):
        src = "public class A {\n    public int compute() {\n        return 10;\n    }\n}"
        r = get_body_range(src, "A.java", 2, 4)
        assert r.is_expression is False
        assert r.start_line == 2
        assert r.end_line == 4

    def test_csharp_expression_bodied(self):
        src = "public class C {\n    public int Add(int a, int b) => a + b;\n}"
        r = get_body_range(src, "test.cs", 2, 2)
        assert r.is_expression is True
        # Check that it extracted "=> a + b;" or similar body node
        lines = src.split("\n")
        inner = lines[r.start_line - 1][r.start_col : r.end_col]
        assert inner.strip() == "=> a + b"


# ---------------------------------------------------------------------------
# Group 2 Languages (Python) Tests
# ---------------------------------------------------------------------------


class TestPythonBodyParsing:
    """Tests for Python symbol_scope body range extraction."""

    def test_python_function(self):
        src = "def add(a, b):\n    return a + b\n"
        r = get_body_range(src, "test.py", 1, 2)
        assert r.is_expression is False
        lines = src.split("\n")
        body_slice = lines[r.start_line - 1][r.start_col : r.end_col]
        assert body_slice.strip() == "return a + b"

    def test_python_async_function(self):
        src = "async def fetch():\n    val = await get()\n    return val\n"
        r = get_body_range(src, "test.py", 1, 3)
        assert r.is_expression is False
        assert r.start_line == 2
        assert r.end_line == 3

    def test_python_class_definition(self):
        src = "class Calc:\n    def add(self, a, b):\n        return a + b\n"
        r = get_body_range(src, "test.py", 1, 3)
        assert r.is_expression is False
        assert r.start_line == 2

    def test_python_decorators(self):
        src = "@staticmethod\n@dec(a=1)\ndef target():\n    return 42\n"
        r = get_body_range(src, "test.py", 1, 4)
        assert r.is_expression is False
        assert r.start_line == 4

    def test_python_type_hints_with_colons(self):
        src = 'def process(time_str: str = "12:00", mode: dict = {"a": 1}):\n    return time_str\n'
        r = get_body_range(src, "test.py", 1, 2)
        assert r.is_expression is False
        lines = src.split("\n")
        body_slice = lines[r.start_line - 1][r.start_col : r.end_col]
        assert body_slice.strip() == "return time_str"

    def test_python_multiline_docstring(self):
        src = 'def foo():\n    """\nDocstring line 1\nLine 2\n    """\n    return 42\n'
        r = get_body_range(src, "test.py", 1, 6)
        assert r.is_expression is False
        assert r.start_line == 2
        assert r.end_line == 6

    def test_python_ast_fallback(self):
        src = "def fallback_fn():\n    x = 10\n    return x\n"
        with patch("patchitright_mcp.body_parser._run_tree_sitter_safe", return_value=None):
            r = get_body_range(src, "test.py", 1, 3)
            assert r.is_expression is False
            assert r.start_line == 2
            assert r.end_line == 3

    def test_python_one_liner(self):
        src = "def quick(): pass\n"
        r = get_body_range(src, "test.py", 1, 1)
        assert r.is_expression is False
        lines = src.split("\n")
        body_slice = lines[r.start_line - 1][r.start_col : r.end_col]
        assert body_slice.strip() == "pass"

    def test_python_eof_without_newline(self):
        src = "def eof_fn():\n    return 'done'"
        r = get_body_range(src, "test.py", 1, 2)
        assert r.is_expression is False
        assert r.start_line == 2
        assert r.end_line == 2


# ---------------------------------------------------------------------------
# Group 3 Languages (CSS, SCSS, HTML) Tests
# ---------------------------------------------------------------------------

class TestCssHtmlBodyParsing:
    """Tests for CSS/SCSS and HTML symbol_scope body range extraction."""

    def test_css_rule_set_tree_sitter(self):
        src = ".btn {\n  color: red;\n  background: blue;\n}\n"
        r = get_body_range(src, "test.css", 1, 4)
        assert r.is_expression is False
        assert r.start_line == 1
        assert r.end_line == 4
        # Slice check: after { and before }
        lines = src.split("\n")
        inner_first = lines[r.start_line - 1][r.start_col:]
        inner_last = lines[r.end_line - 1][:r.end_col]
        assert inner_first.strip() == ""
        assert inner_last.strip() == ""
        assert lines[1].strip() == "color: red;"

    def test_css_rule_set_fallback(self):
        src = ".btn {\n  color: red;\n  background: blue;\n}\n"
        with patch("patchitright_mcp.body_parser._run_tree_sitter_safe", return_value=None):
            r = get_body_range(src, "test.css", 1, 4)
            assert r.is_expression is False
            assert r.start_line == 1
            assert r.end_line == 4
            lines = src.split("\n")
            assert lines[1].strip() == "color: red;"

    def test_html_element_tree_sitter(self):
        src = '<div class="test">\n  <p>Hello</p>\n</div>\n'
        r = get_body_range(src, "test.html", 1, 3)
        assert r.is_expression is False
        # Body starts on line 1, end tag is on line 3
        assert r.start_line == 1
        assert r.end_line == 3
        # Check slice of body content
        lines = src.split("\n")
        body_text = lines[0][r.start_col:] + "\n" + lines[1] + "\n" + lines[2][:r.end_col]
        assert body_text.strip() == "<p>Hello</p>"

    def test_html_element_fallback(self):
        src = '<div class="test">\n  <p>Hello</p>\n</div>\n'
        with patch("patchitright_mcp.body_parser._run_tree_sitter_safe", return_value=None):
            r = get_body_range(src, "test.html", 1, 3)
            assert r.is_expression is False
            assert r.start_line == 1
            assert r.end_line == 3
            lines = src.split("\n")
            body_text = lines[0][r.start_col:] + "\n" + lines[1] + "\n" + lines[2][:r.end_col]
            assert body_text.strip() == "<p>Hello</p>"

    def test_html_void_element_raises(self):
        # Void tag has no body, should raise ValueError
        src = '<img src="a.png" />'
        with pytest.raises(ValueError, match="without a body"):
            get_body_range(src, "test.html", 1, 1)

        with patch("patchitright_mcp.body_parser._run_tree_sitter_safe", return_value=None):
            with pytest.raises(ValueError, match="without a body"):
                get_body_range(src, "test.html", 1, 1)

    def test_html_self_closing_raises(self):
        src = '<div />'
        with pytest.raises(ValueError, match="without a body"):
            get_body_range(src, "test.html", 1, 1)

        with patch("patchitright_mcp.body_parser._run_tree_sitter_safe", return_value=None):
            with pytest.raises(ValueError, match="without a body"):
                get_body_range(src, "test.html", 1, 1)

    def test_html_fallback_nested(self):
        src = '<div class="outer">\n  <div class="inner">\n    <p>nested</p>\n  </div>\n</div>'
        with patch("patchitright_mcp.body_parser._run_tree_sitter_safe", return_value=None):
            r = get_body_range(src, "test.html", 1, 5)
            assert r.start_line == 1
            assert r.end_line == 5
            lines = src.split("\n")
            body_text = "\n".join([lines[0][r.start_col:]] + lines[1:4] + [lines[4][:r.end_col]])
            assert "<div class=\"inner\">" in body_text
            assert "</div>" in body_text

    def test_html_fallback_quotes_in_attr(self):
        src = '<div data-val="a > b">\n  <span>ok</span>\n</div>'
        with patch("patchitright_mcp.body_parser._run_tree_sitter_safe", return_value=None):
            r = get_body_range(src, "test.html", 1, 3)
            assert r.start_line == 1
            assert r.end_line == 3
            lines = src.split("\n")
            body_text = "\n".join([lines[0][r.start_col:]] + lines[1:2] + [lines[2][:r.end_col]])
            assert body_text.strip() == "<span>ok</span>"

    def test_html_fallback_comments(self):
        src = '<div>\n  <!-- <div> nested dummy comment </div> -->\n  ok\n</div>'
        with patch("patchitright_mcp.body_parser._run_tree_sitter_safe", return_value=None):
            r = get_body_range(src, "test.html", 1, 4)
            assert r.start_line == 1
            assert r.end_line == 4
            lines = src.split("\n")
            body_text = "\n".join([lines[0][r.start_col:]] + lines[1:3] + [lines[3][:r.end_col]])
            assert "ok" in body_text

    def test_html_fallback_script_style(self):
        src = '<script>\n  if (a < b && c > d) { console.log("ok"); }\n</script>'
        with patch("patchitright_mcp.body_parser._run_tree_sitter_safe", return_value=None):
            r = get_body_range(src, "test.html", 1, 3)
            assert r.start_line == 1
            assert r.end_line == 3
            lines = src.split("\n")
            body_text = "\n".join([lines[0][r.start_col:]] + lines[1:2] + [lines[2][:r.end_col]])
            assert "if (a < b" in body_text

    def test_js_ts_fallback_comments_escapes_templates(self):
        # JS code with comments containing braces, escaped strings, and nested template literals
        src = (
            "function process(x) {\n"
            "  // Line comment with { not a brace }\n"
            "  /* Block comment with { not a brace } */\n"
            "  const s1 = \"Escaped \\\" { quote\";\n"
            "  const s2 = 'Single \\' { quote';\n"
            "  const s3 = `Template with ${`nested ${x}`}`;\n"
            "  return x + 1;\n"
            "}\n"
        )
        with patch("patchitright_mcp.body_parser._run_tree_sitter_safe", return_value=None):
            r = get_body_range(src, "test.js", 1, 8)
            assert r.start_line == 1
            assert r.end_line == 8
            assert r.is_expression is False


# ---------------------------------------------------------------------------
# ParsedTreeContext reuse & subtree pruning regression tests
# ---------------------------------------------------------------------------


def _count_ast_nodes(root_node) -> int:
    """Iteratively count all AST nodes under root_node."""
    total = 0
    stack = [root_node]
    while stack:
        node = stack.pop()
        total += 1
        stack.extend(node.children)
    return total


class _CountingNodeProxy:
    """Proxy wrapping a tree-sitter Node to count `.children` traversals deterministically."""

    def __init__(self, node, counter: dict[str, int]):
        self._node = node
        self._counter = counter

    @property
    def children(self):
        self._counter["children_calls"] += 1
        raw_children = self._node.children
        self._counter["visited_nodes"] += len(raw_children)
        return [_CountingNodeProxy(c, self._counter) for c in raw_children]

    def child_by_field_name(self, name: str):
        child = self._node.child_by_field_name(name)
        return _CountingNodeProxy(child, self._counter) if child is not None else None

    def __getattr__(self, item: str):
        return getattr(self._node, item)


class _CountingTreeProxy:
    """Proxy wrapping a tree-sitter Tree to expose a counting root_node."""

    def __init__(self, tree):
        self.counter = {"children_calls": 0, "visited_nodes": 1}
        self.root_node = _CountingNodeProxy(tree.root_node, self.counter)


def _make_parsed_context(source: str, file_path: str) -> ParsedTreeContext:
    """Build a ParsedTreeContext from LF-normalized source for test parity checks."""
    from tree_sitter_language_pack import get_parser  # type: ignore[import-untyped]

    norm_source = source.replace("\r\n", "\n").replace("\r", "")
    language = detect_language(file_path, norm_source)
    assert language is not None
    source_bytes = norm_source.encode("utf-8")
    tree = get_parser(language).parse(source_bytes)
    return ParsedTreeContext(
        tree=tree,
        source_bytes=source_bytes,
        norm_source=norm_source,
        language=language,
    )


class TestParsedTreeContextAndPruning:
    """Tests for ParsedTreeContext reuse, language guards, and subtree pruning."""

    def test_parsed_tree_context_is_frozen_with_slots(self):
        ctx = ParsedTreeContext(tree=None, source_bytes=b"", norm_source="", language="typescript")
        assert not hasattr(ctx, "__dict__")
        with pytest.raises(AttributeError):
            ctx.language = "python"  # type: ignore[misc]

    def test_parsed_context_reuses_byte_count_without_reencoding(self):
        src = "export function add(a: number, b: number): number {\n  return a + b;\n}\n"
        ctx = _make_parsed_context(src, "math.ts")
        with patch(
            "patchitright_mcp.body_parser._check_large_file",
            side_effect=AssertionError("_check_large_file should not run when parsed_context matches language"),
        ):
            r = get_body_range(src, "math.ts", 1, 3, parsed_context=ctx)
        assert (r.start_line, r.end_line) == (1, 3)

    @pytest.mark.parametrize(
        ("file_path", "lf_source", "start_line", "end_line"),
        [
            (
                "sample.ts",
                "// café 日本語 comment\nexport function calcΩ(val: number): number {\n  const msg = 'héllo 🚀';\n  return val + msg.length;\n}\n",
                2,
                5,
            ),
            (
                "component.tsx",
                "// こんにちは TSX\nexport const Badgeλ = ({ label }: { label: string }) => {\n  return <span title=\"café\">{label}</span>;\n};\n",
                2,
                4,
            ),
            (
                "service.go",
                "package srv\n\n// Привет comment\nfunc ComputeΩ(n int) int {\n\tmsg := \"café\"\n\treturn n + len(msg)\n}\n",
                4,
                7,
            ),
            (
                "lib.rs",
                "// 日本語 doc\npub fn compute_val(n: usize) -> usize {\n    let s = \"café 🚀\";\n    n + s.len()\n}\n",
                2,
                5,
            ),
        ],
    )
    def test_parsed_context_body_range_parity_lf_and_crlf(
        self,
        monkeypatch,
        file_path: str,
        lf_source: str,
        start_line: int,
        end_line: int,
    ):
        import tree_sitter

        crlf_source = lf_source.replace("\n", "\r\n")
        expected = get_body_range(lf_source, file_path, start_line, end_line)
        ctx = _make_parsed_context(crlf_source, file_path)

        parse_calls = 0
        orig_parse = tree_sitter.Parser.parse

        def spy_parse(self, *args, **kwargs):
            nonlocal parse_calls
            parse_calls += 1
            return orig_parse(self, *args, **kwargs)

        monkeypatch.setattr(tree_sitter.Parser, "parse", spy_parse)

        # Reusing matching ParsedTreeContext must match LF baseline for both LF and CRLF inputs
        # and avoid re-parsing with tree-sitter.
        reused_lf = get_body_range(lf_source, file_path, start_line, end_line, parsed_context=ctx)
        reused_crlf = get_body_range(crlf_source, file_path, start_line, end_line, parsed_context=ctx)

        assert reused_lf == expected
        assert reused_crlf == expected
        assert parse_calls == 0

    def test_mismatched_language_parsed_context_reparses_cleanly(self, monkeypatch):
        import tree_sitter

        src = "export function greet(name: string): string {\n  return `hi ${name}`;\n}\n"
        expected = get_body_range(src, "greet.ts", 1, 3)

        stale_ctx = ParsedTreeContext(
            tree=None,
            source_bytes=b"def wrong(): pass\n",
            norm_source="def wrong(): pass\n",
            language="python",
        )

        parse_calls = 0
        orig_parse = tree_sitter.Parser.parse

        def spy_parse(self, *args, **kwargs):
            nonlocal parse_calls
            parse_calls += 1
            return orig_parse(self, *args, **kwargs)

        monkeypatch.setattr(tree_sitter.Parser, "parse", spy_parse)

        actual = get_body_range(src, "greet.ts", 1, 3, parsed_context=stale_ctx)
        assert actual == expected
        assert parse_calls == 1

    def test_pruning_end_of_file_concrete_function_in_large_ts(self):
        from tree_sitter_language_pack import get_parser  # type: ignore[import-untyped]

        filler_funcs: list[str] = []
        for idx in range(30):
            stmts = "\n".join(
                f"  const v_{idx}_{j} = (a: number) => a + {j};"
                for j in range(68)
            )
            filler_funcs.append(f"function filler_{idx}(x: number): number {{\n{stmts}\n  return x;\n}}")

        prefix = "\n".join(filler_funcs) + "\n"
        target_start = prefix.count("\n") + 1
        target_fn = (
            "function targetTail(x: number): number {\n"
            "  const doubled = x * 2;\n"
            "  return doubled + 1;\n"
            "}\n"
        )
        src = prefix + target_fn
        target_end = target_start + 3
        assert src.count("\n") >= 2_000

        source_bytes = src.encode("utf-8")
        real_tree = get_parser("typescript").parse(source_bytes)
        total_ast_nodes = _count_ast_nodes(real_tree.root_node)
        assert total_ast_nodes > 5_000

        proxy_tree = _CountingTreeProxy(real_tree)
        ctx = ParsedTreeContext(
            tree=proxy_tree,
            source_bytes=source_bytes,
            norm_source=src,
            language="typescript",
        )

        body = get_body_range(src, "large.ts", target_start, target_end, parsed_context=ctx)
        assert body.start_line == target_start
        assert body.end_line == target_end
        assert body.is_expression is False
        assert proxy_tree.counter["children_calls"] < 10
        assert proxy_tree.counter["visited_nodes"] < 100

    def test_pruning_large_outer_ts_function_skips_descendants(self):
        from tree_sitter_language_pack import get_parser  # type: ignore[import-untyped]

        inner_lines = [
            f"  const helper_{i} = (n: number) => {{ return n + {i}; }};"
            for i in range(2_010)
        ]
        src = (
            "function giantOuter(seed: number): number {\n"
            + "\n".join(inner_lines)
            + "\n  return seed;\n"
            "}\n"
        )
        total_lines = src.count("\n")
        assert total_lines >= 2_000

        source_bytes = src.encode("utf-8")
        real_tree = get_parser("typescript").parse(source_bytes)
        total_ast_nodes = _count_ast_nodes(real_tree.root_node)
        assert total_ast_nodes > 5_000

        proxy_tree = _CountingTreeProxy(real_tree)
        ctx = ParsedTreeContext(
            tree=proxy_tree,
            source_bytes=source_bytes,
            norm_source=src,
            language="typescript",
        )

        body = get_body_range(src, "giant.ts", 1, total_lines, parsed_context=ctx)
        assert body.start_line == 1
        assert body.end_line == total_lines
        assert body.is_expression is False
        assert proxy_tree.counter["visited_nodes"] < 50

    def test_pruning_large_outer_python_class_skips_descendants(self):
        from tree_sitter_language_pack import get_parser  # type: ignore[import-untyped]

        methods = [
            f"    def method_{i}(self, x):\n        return x + {i}\n"
            for i in range(1_010)
        ]
        src = "class GiantClass:\n" + "".join(methods)
        total_lines = src.count("\n")
        assert total_lines >= 2_000

        source_bytes = src.encode("utf-8")
        real_tree = get_parser("python").parse(source_bytes)
        total_ast_nodes = _count_ast_nodes(real_tree.root_node)
        assert total_ast_nodes > 5_000

        proxy_tree = _CountingTreeProxy(real_tree)
        ctx = ParsedTreeContext(
            tree=proxy_tree,
            source_bytes=source_bytes,
            norm_source=src,
            language="python",
        )

        body = get_body_range(src, "giant.py", 1, total_lines, parsed_context=ctx)
        assert body.start_line == 2
        assert body.end_line == total_lines
        assert body.delimiter_type == "indent"
        assert proxy_tree.counter["visited_nodes"] < 50

    def test_pruning_end_of_file_bodiless_signature_in_large_ts(self):
        from tree_sitter_language_pack import get_parser  # type: ignore[import-untyped]

        filler_funcs: list[str] = []
        for idx in range(20):
            stmts = "\n".join(
                f"  const v_{idx}_{j} = (a: number) => a + {j};"
                for j in range(102)
            )
            filler_funcs.append(f"function filler_{idx}(x: number): number {{\n{stmts}\n  return x;\n}}")

        prefix = "\n".join(filler_funcs) + "\n"
        sig_line = prefix.count("\n") + 2  # method_signature inside interface placed after fillers
        src = (
            prefix
            + "interface TailContract {\n"
            + "  computeTail(x: number): number;\n"
            + "}\n"
        )
        assert src.count("\n") >= 2_000

        source_bytes = src.encode("utf-8")
        real_tree = get_parser("typescript").parse(source_bytes)
        total_ast_nodes = _count_ast_nodes(real_tree.root_node)
        assert total_ast_nodes > 5_000

        proxy_tree = _CountingTreeProxy(real_tree)
        ctx = ParsedTreeContext(
            tree=proxy_tree,
            source_bytes=source_bytes,
            norm_source=src,
            language="typescript",
        )

        with pytest.raises(ValueError, match="without a body"):
            get_body_range(src, "large_iface.ts", sig_line, sig_line, parsed_context=ctx)

        assert proxy_tree.counter["children_calls"] < 50
        assert proxy_tree.counter["visited_nodes"] < 100


class TestThreadSafeTreeSitterParserAcquisition:
    """Thread-local isolation, invalidation, unhashable fallback, ImportError, and reuse tests."""

    def test_get_treesitter_parser_thread_isolation_invalidation_and_unhashable(self, monkeypatch):
        import threading
        import tree_sitter_language_pack

        from patchitright_mcp.body_parser import get_treesitter_parser

        # Same thread returns identical cached Parser instance
        p1 = get_treesitter_parser("typescript")
        p2 = get_treesitter_parser("typescript")
        assert p1 is p2

        # Concurrent threads get distinct Parser instances (never shared across threads)
        barrier = threading.Barrier(2, timeout=5.0)
        results: dict[str, object] = {}
        errors: list[BaseException] = []

        def _worker(label: str) -> None:
            try:
                barrier.wait()
                first = get_treesitter_parser("typescript")
                second = get_treesitter_parser("typescript")
                assert first is second
                results[label] = first
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        t1 = threading.Thread(target=_worker, args=("t1",))
        t2 = threading.Thread(target=_worker, args=("t2",))
        t1.start()
        t2.start()
        try:
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)
        finally:
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)

        assert not t1.is_alive() and not t2.is_alive()
        assert not errors
        assert results["t1"] is not results["t2"]
        assert results["t1"] is not p1

        # Monkeypatching tree_sitter_language_pack.get_parser invalidates the thread-local cache
        orig_get_parser = tree_sitter_language_pack.get_parser
        sentinel_parser = object()
        monkeypatch.setattr("tree_sitter_language_pack.get_parser", lambda lang: sentinel_parser)
        assert get_treesitter_parser("typescript") is sentinel_parser

        # Unhashable callable bypasses caching without raising TypeError
        class _UnhashableCallable:
            __hash__ = None

            def __init__(self) -> None:
                self.calls = 0

            def __call__(self, lang: str):
                self.calls += 1
                return orig_get_parser(lang)

        unhashable = _UnhashableCallable()
        monkeypatch.setattr("tree_sitter_language_pack.get_parser", unhashable)
        u1 = get_treesitter_parser("typescript")
        u2 = get_treesitter_parser("typescript")
        assert u1 is not None and u2 is not None
        assert unhashable.calls == 2

    def test_get_treesitter_parser_import_error_and_bracket_matcher_fallback(self, monkeypatch):
        import sys

        from patchitright_mcp.body_parser import get_treesitter_parser

        monkeypatch.setitem(sys.modules, "tree_sitter_language_pack", None)
        with pytest.raises(ImportError):
            get_treesitter_parser("typescript")

        body = get_body_range("function foo() { return 1; }", "app.js", 1, 1)
        assert body == BodyRange(
            start_line=1,
            start_col=16,
            end_line=1,
            end_col=27,
            is_expression=False,
            delimiter_type="brace",
        )

    def test_get_body_range_reuses_thread_local_parser_on_same_thread(self, monkeypatch):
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

        src = "function a() { return 1; }\n"
        r1 = get_body_range(src, "app.ts", 1, 1)
        r2 = get_body_range(src, "app.ts", 1, 1)

        expected = BodyRange(
            start_line=1,
            start_col=14,
            end_line=1,
            end_col=25,
            is_expression=False,
            delimiter_type="brace",
        )
        assert r1 == expected
        assert r2 == expected
        assert spy.call_count == 1



