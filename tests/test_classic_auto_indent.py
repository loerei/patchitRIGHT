"""Tests for Smart Indent Alignment in classic search-and-replace and did_you_mean."""

from patchitright_mcp.patch_file import patch_file
from patchitright_mcp.engine import PatchEngine


class TestClassicAutoIndent:

    def test_classic_patch_auto_indent_flat_replace(self, tmp_path, monkeypatch):
        """Classic patch automatically rebases 0-indented replace_content to match search_content indentation."""
        monkeypatch.chdir(tmp_path)
        test_file = tmp_path / "calc.py"
        test_file.write_text(
            "def calculate():\n"
            "    a = 1\n"
            "    b = 2\n"
            "    return a + b\n"
        )

        # Agent provides 0-indent replace_content
        res = patch_file(
            target_file=str(tmp_path / "calc.py"),
            search_content="    a = 1\n    b = 2",
            replace_content="a = 10\nb = 20",
            auto_indent=True,
        )

        assert res.get("success") is True
        content = test_file.read_text()
        assert content == (
            "def calculate():\n"
            "    a = 10\n"
            "    b = 20\n"
            "    return a + b\n"
        )

    def test_classic_patch_auto_indent_preserves_relative_indent(self, tmp_path, monkeypatch):
        """Classic patch auto-indent preserves internal relative indentation of nested blocks."""
        monkeypatch.chdir(tmp_path)
        test_file = tmp_path / "proc.py"
        test_file.write_text(
            "class Processor:\n"
            "    def process(self, data):\n"
            "        # old code\n"
            "        return None\n"
        )

        # Agent provides flat base with relative internal 4-space indent
        res = patch_file(
            target_file=str(tmp_path / "proc.py"),
            search_content="        # old code\n        return None",
            replace_content=(
                "if data:\n"
                "    return data.strip()\n"
                "return None"
            ),
            auto_indent=True,
        )

        assert res.get("success") is True
        content = test_file.read_text()
        assert content == (
            "class Processor:\n"
            "    def process(self, data):\n"
            "        if data:\n"
            "            return data.strip()\n"
            "        return None\n"
        )

    def test_classic_patch_auto_indent_disabled(self, tmp_path, monkeypatch):
        """When auto_indent=False, replace_content is placed verbatim without re-indentation."""
        engine = PatchEngine(
            "def foo():\n    return 1\n",
            "dummy.py",
            bypass_validation=True,
        )
        # With auto_indent=False, 0-indent is kept verbatim
        patched, count = engine.apply_classic_patch(
            search_content="    return 1",
            replace_content="return 2",
            auto_indent=False,
            validate=False,
        )
        assert count == 1
        assert patched == "def foo():\nreturn 2\n"

    def test_classic_patch_did_you_mean_auto_rebase(self, tmp_path, monkeypatch):
        """When did_you_mean applies and target on disk has different indent, auto-rebase to disk indent."""
        monkeypatch.chdir(tmp_path)
        test_file = tmp_path / "nested.py"
        test_file.write_text(
            "class Container:\n"
            "    def run(self):\n"
            "        val = 'hello_world'\n"
            "        return val\n"
        )

        # Agent searched with 4-space indent and typo, while disk is 8-space indent
        res = patch_file(
            target_file=str(tmp_path / "nested.py"),
            search_content="    val = 'hello_worl'",
            replace_content="    val = 'new_val'",
            did_you_mean=True,
            auto_indent=True,
        )

        assert res.get("success") is True
        content = test_file.read_text()
        assert content == (
            "class Container:\n"
            "    def run(self):\n"
            "        val = 'new_val'\n"
            "        return val\n"
        )

    def test_classic_patch_did_you_mean_full_line_indent_drift(self, tmp_path, monkeypatch):
        """Whole-line did_you_mean replaces line cleanly without dangling trailing chars from partial ratio alignment."""
        monkeypatch.chdir(tmp_path)
        test_file = tmp_path / "calc.py"
        test_file.write_text(
            "class Foo:\n"
            "    def run(self):\n"
            "        total = sum(result) * 102\n"
            "        return total\n"
        )

        res = patch_file(
            target_file=str(tmp_path / "calc.py"),
            search_content="    totl = sum(result) * 102",
            replace_content="    total = sum(result) * 10",
            did_you_mean=True,
            auto_indent=True,
        )

        assert res.get("success") is True
        content = test_file.read_text()
        assert content == (
            "class Foo:\n"
            "    def run(self):\n"
            "        total = sum(result) * 10\n"
            "        return total\n"
        )

    def test_replacements_batch_auto_indent(self, tmp_path, monkeypatch):
        """replacements array applies auto_indent per item."""
        monkeypatch.chdir(tmp_path)
        test_file = tmp_path / "batch.py"
        test_file.write_text(
            "def f():\n"
            "    x = 1\n"
            "    y = 2\n"
            "    return x + y\n"
        )

        res = patch_file(
            target_file=str(tmp_path / "batch.py"),
            replacements=[
                {
                    "search_content": "    x = 1",
                    "replace_content": "x = 10",
                    "auto_indent": True,
                },
                {
                    "search_content": "    y = 2",
                    "replace_content": "y = 20",
                    "auto_indent": True,
                },
            ],
        )

        assert res.get("success") is True
        content = test_file.read_text()
        assert content == (
            "def f():\n"
            "    x = 10\n"
            "    y = 20\n"
            "    return x + y\n"
        )

    def test_batch_telemetry_aggregation(self, tmp_path, monkeypatch):
        """Batch replacements aggregates telemetry (e.g. indentation_adjusted) from any item."""
        monkeypatch.chdir(tmp_path)
        test_file = tmp_path / "telemetry.py"
        test_file.write_text(
            "def f():\n"
            "    x = 1\n"
            "    y = 2\n"
            "    return x + y\n"
        )

        res = patch_file(
            target_file=str(tmp_path / "telemetry.py"),
            replacements=[
                {
                    "search_content": "    x = 1",
                    "replace_content": "x = 10",  # Triggers auto_indent
                    "auto_indent": True,
                },
                {
                    "search_content": "    y = 2",
                    "replace_content": "    y = 20",  # Matches exact indent, no adjust
                    "auto_indent": True,
                },
            ],
        )

        assert res.get("success") is True
        assert res.get("indentation_adjusted") is True
        assert "indent_delta" in res

    def test_insertion_at_replacement_end_line_collision(self, tmp_path, monkeypatch):
        """Inserting at repl['end_line'] is caught as a replacement collision."""
        from patchitright_mcp.line_matcher import check_replacement_collisions

        items = [
            {"start_line": 10, "end_line": 15, "is_insertion": False},
            {"insert_line": 15, "is_insertion": True},
        ]
        err = check_replacement_collisions(items)
        assert err is not None
        assert "Cannot insert code inside an active replacement range" in err["error"]

    def test_classic_patch_empty_search_content_error(self, tmp_path, monkeypatch):
        """Empty search_content raises ValueError."""
        monkeypatch.chdir(tmp_path)
        test_file = tmp_path / "empty.py"
        test_file.write_text("print('hello')\n")

        res = patch_file(
            target_file=str(tmp_path / "empty.py"),
            search_content="",
            replace_content="print('bye')",
        )
        assert "error" in res
        assert "cannot be empty" in res.get("error", "")

    def test_classic_patch_auto_indent_skips_aligned_append_top_level(self, tmp_path, monkeypatch):
        """Appending a 0-indent top-level function after a 4-space anchor must not double-indent."""
        monkeypatch.chdir(tmp_path)
        test_file = tmp_path / "funcs.py"
        test_file.write_text(
            "def test_first():\n"
            "    x = 1\n"
            "    assert x == 1\n"
        )

        res = patch_file(
            target_file=str(tmp_path / "funcs.py"),
            search_content="    x = 1\n    assert x == 1",
            replace_content=(
                "    x = 1\n"
                "    assert x == 1\n"
                "\n"
                "\n"
                "def test_second():\n"
                "    assert True"
            ),
            auto_indent=True,
        )

        assert res.get("success") is True
        assert res.get("indentation_adjusted") is not True
        assert test_file.read_text() == (
            "def test_first():\n"
            "    x = 1\n"
            "    assert x == 1\n"
            "\n"
            "\n"
            "def test_second():\n"
            "    assert True\n"
        )

    def test_classic_patch_auto_indent_skips_nested_sibling_method(self, tmp_path, monkeypatch):
        """Appending a 4-space sibling method after an 8-space body tail preserves indentation."""
        monkeypatch.chdir(tmp_path)
        test_file = tmp_path / "cls.py"
        test_file.write_text(
            "class Foo:\n"
            "    def a(self):\n"
            "        return 1\n"
        )

        res = patch_file(
            target_file=str(tmp_path / "cls.py"),
            search_content="        return 1",
            replace_content=(
                "        return 1\n"
                "\n"
                "    def b(self):\n"
                "        return 2"
            ),
            auto_indent=True,
        )

        assert res.get("success") is True
        assert res.get("indentation_adjusted") is not True
        assert test_file.read_text() == (
            "class Foo:\n"
            "    def a(self):\n"
            "        return 1\n"
            "\n"
            "    def b(self):\n"
            "        return 2\n"
        )

    def test_classic_patch_auto_indent_preserves_col0_multiline_string(self, tmp_path, monkeypatch):
        """Column-0 lines inside a multiline string must not trigger global indent shifting."""
        monkeypatch.chdir(tmp_path)
        test_file = tmp_path / "multiline.py"
        test_file.write_text("def f():\n    return 'old'\n")

        res = patch_file(
            target_file=str(tmp_path / "multiline.py"),
            search_content="    return 'old'",
            replace_content="    return '''line1\nline2'''",
            auto_indent=True,
        )

        assert res.get("success") is True
        assert res.get("indentation_adjusted") is not True
        assert test_file.read_text() == "def f():\n    return '''line1\nline2'''\n"

    def test_classic_patch_auto_indent_preserves_js_dedent(self, tmp_path, monkeypatch):
        """JS replacement closing an inner block must not shift aligned leading lines right."""
        monkeypatch.chdir(tmp_path)
        test_file = tmp_path / "sample.js"
        test_file.write_text(
            "function a() {\n"
            "  if (true) {\n"
            "    return 1;\n"
            "  }\n"
            "}\n"
        )

        res = patch_file(
            target_file=str(tmp_path / "sample.js"),
            search_content="    return 1;",
            replace_content="    return 1;\n  }\n  return 2;\n  if (false) {",
            auto_indent=True,
        )

        assert res.get("success") is True
        assert res.get("indentation_adjusted") is not True
        assert test_file.read_text() == (
            "function a() {\n"
            "  if (true) {\n"
            "    return 1;\n"
            "  }\n"
            "  return 2;\n"
            "  if (false) {\n"
            "  }\n"
            "}\n"
        )

    def test_line_range_auto_indent_skips_aligned_append_top_level(self, tmp_path, monkeypatch):
        """Guarded line-range replacement preserves mixed-scope dedent when first line aligns."""
        monkeypatch.chdir(tmp_path)
        test_file = tmp_path / "range_funcs.py"
        test_file.write_text(
            "def test_first():\n"
            "    x = 1\n"
            "    assert x == 1\n"
        )

        res = patch_file(
            target_file=str(tmp_path / "range_funcs.py"),
            start_line=3,
            end_line=3,
            start_anchor="assert x == 1",
            replace_content="    assert x == 1\n\n\ndef test_second():\n    assert True",
            auto_indent=True,
        )

        assert res.get("success") is True
        assert res.get("indentation_adjusted") is not True
        assert test_file.read_text() == (
            "def test_first():\n"
            "    x = 1\n"
            "    assert x == 1\n"
            "\n"
            "\n"
            "def test_second():\n"
            "    assert True\n"
        )

    def test_did_you_mean_auto_indent_skips_mixed_scope_dedent(self, tmp_path, monkeypatch):
        """did_you_mean skips global min-indent shift when replace_content explicitly dedents below line 1."""
        monkeypatch.chdir(tmp_path)
        test_file = tmp_path / "dym_dedent.py"
        test_file.write_text(
            "def test_first():\n"
            "    value_name = 1\n"
        )

        res = patch_file(
            target_file=str(tmp_path / "dym_dedent.py"),
            search_content="    value_nam = 1",
            replace_content=(
                "    value_name = 2\n"
                "\n"
                "\n"
                "def test_second():\n"
                "    return 3"
            ),
            did_you_mean=True,
            auto_indent=True,
        )

        assert res.get("success") is True
        assert res.get("indentation_adjusted") is not True
        assert test_file.read_text() == (
            "def test_first():\n"
            "    value_name = 2\n"
            "\n"
            "\n"
            "def test_second():\n"
            "    return 3\n"
        )

    def test_symbol_body_replacement_preserves_aligned_col0_multiline_string(self, tmp_path, monkeypatch):
        """Symbol-scoped body replacement must not shift aligned lines with a column-0 multiline string."""
        monkeypatch.chdir(tmp_path)
        test_file = tmp_path / "sym_multiline.py"
        test_file.write_text("def greet():\n    return 'hi'\n")

        res = patch_file(
            target_file=str(tmp_path / "sym_multiline.py"),
            symbol_name="greet",
            symbol_scope="body",
            replace_content="    return '''line1\nline2'''",
        )

        assert res.get("success") is True
        assert res.get("indentation_adjusted") is not True
        assert test_file.read_text() == "def greet():\n    return '''line1\nline2'''\n"

    def test_mixed_tabs_and_spaces_not_misclassified_as_dedent(self):
        """A tab (4 visual cols) after 4 spaces is not shallower than line 1 and should still normalize."""
        from patchitright_mcp.body_parser import maybe_normalize_indent

        target = "        x = 1\n        y = 2"
        replace = "    if True:\n\t    x = 2"
        adjusted_text, adjusted, _ = maybe_normalize_indent(target, replace)

        assert adjusted is True
        assert adjusted_text.startswith("        if True:")
