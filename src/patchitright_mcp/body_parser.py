"""Extract function body boundaries from JS/TS/TSX source code.

Primary: tree-sitter (via tree-sitter-language-pack) for 100% correct parsing.
Fallback: bracket-matching state machine for environments without tree-sitter.
"""

from __future__ import annotations

import logging
import os
import re
import threading
from dataclasses import dataclass
from typing import Any, Optional

logger = logging.getLogger(__name__)

# Tree-sitter node types that represent function-like constructs with a "body" field.
FUNCTION_LIKE_TYPES = frozenset({
    "function_declaration",
    "function_expression",
    "arrow_function",
    "method_definition",
    "generator_function",
    "generator_function_declaration",
    # Group 1: C-Style
    "method_declaration",        # Java, C#
    "constructor_declaration",   # Java, C#
    "function_item",             # Rust
    "function_definition",       # C/C++, Python
    # Group 2: Python
    "async_function_definition", # Python async def
    "class_definition",          # Python, JS, C++
    # Group 3: CSS & HTML
    "rule_set",                  # CSS / SCSS
    "element",                   # HTML
})

# File extensions that are JSX/TSX — fallback bracket matcher is explicitly
# unsupported for these because JSX tags with nested braces confuse the state machine.
JSX_EXTENSIONS = frozenset({".jsx", ".tsx"})

# File size limits beyond which tree-sitter is skipped.
MAX_LINES_FOR_TREESITTER = 50_000
MAX_BYTES_FOR_TREESITTER = 5 * 1024 * 1024  # 5 MB

# Language mapping from file extension.
EXTENSION_TO_LANGUAGE = {
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",  # tree-sitter-javascript handles JSX
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "tsx",
    # Group 1: C-Style
    ".go": "go",
    ".rs": "rust",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".hpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".hh": "cpp",
    ".hxx": "cpp",
    ".java": "java",
    ".cs": "csharp",
    # Group 2: Python
    ".py": "python",
    ".pyi": "python",
    ".pyw": "python",
    # Group 3: CSS & HTML
    ".css": "css",
    ".scss": "scss",
    ".html": "html",
}

_CPP_HEADER_HINT_RE = re.compile(
    r"(?:^|\s)(?:class|namespace|template)\b"
    r"|\b(?:public|private|protected)\s*:"
    r"|::"
)


def detect_language(file_path: str, source_text: Optional[str] = None) -> Optional[str]:
    """Resolve tree-sitter/AST language name from extension, promoting C++ .h headers."""
    ext = os.path.splitext(file_path)[1].lower()
    language = EXTENSION_TO_LANGUAGE.get(ext)
    if language == "c" and ext == ".h" and source_text and _CPP_HEADER_HINT_RE.search(source_text):
        return "cpp"
    return language


@dataclass(frozen=True, slots=True)
class BodyRange:
    """Boundaries of a function body within a source file.

    All line numbers are 1-indexed. Column values are **character indices**
    (Python ``str`` offsets), NOT UTF-8 byte offsets.

    ``start_col`` / ``end_col`` point to the first / one-past-last character
    of the *inner* content:
    - For brace blocks: after ``{``, before ``}``
    - For arrow expressions: start/end of the expression node
    """

    start_line: int
    start_col: int
    end_line: int
    end_col: int
    is_expression: bool  # True for arrow expression bodies (no braces)
    delimiter_type: str = "brace"  # "brace", "indent", "tag", "expression"


@dataclass(frozen=True, slots=True)
class ParsedTreeContext:
    """Immutable tree-sitter parse context coupled to LF-normalized text and language."""

    tree: Any
    source_bytes: bytes
    norm_source: str
    language: str


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def is_treesitter_size_exceeded(file_content: str) -> bool:
    """Return True if file exceeds lines or bytes limits for Tree-sitter parsing."""
    line_count = file_content.count("\n") + 1
    large_file, _ = _check_large_file(file_content, line_count)
    return large_file


_TS_PARSER_LOCAL = threading.local()


def get_treesitter_parser(language: str):
    """Return a thread-local tree-sitter Parser for language (safe across worker threads)."""
    from tree_sitter_language_pack import get_parser  # type: ignore[import-untyped]

    try:
        key = (language, get_parser)
        hash(key)
    except TypeError:
        return get_parser(language)
    parsers: dict[tuple[str, Any], Any] | None = getattr(_TS_PARSER_LOCAL, "parsers", None)
    if parsers is None:
        parsers = {}
        _TS_PARSER_LOCAL.parsers = parsers
    parser = parsers.get(key)
    if parser is None:
        parser = get_parser(language)
        parsers[key] = parser
    return parser


def _check_large_file(source: str, line_count: int) -> tuple[bool, int]:
    """Return (is_large_file, byte_count) based on size thresholds."""
    char_count = len(source)
    if char_count > MAX_BYTES_FOR_TREESITTER:
        return True, char_count
    byte_count = len(source.encode("utf-8"))
    large_file = line_count > MAX_LINES_FOR_TREESITTER or byte_count > MAX_BYTES_FOR_TREESITTER
    return large_file, byte_count


def _run_tree_sitter_safe(
    source: str,
    language: str,
    symbol_start_line: int,
    symbol_end_line: int,
    *,
    parsed_context: Optional[ParsedTreeContext] = None,
) -> Optional[BodyRange]:
    """Execute _try_tree_sitter catching exceptions safely."""
    try:
        return _try_tree_sitter(
            source,
            language,
            symbol_start_line,
            symbol_end_line,
            parsed_context=parsed_context,
        )
    except ImportError:
        logger.warning(
            "tree-sitter-language-pack not available; falling back to bracket matching."
        )
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("tree-sitter parsing failed (%s); falling back to bracket matching.", exc)
    return None


def get_body_range(
    source: str,
    file_path: str,
    symbol_start_line: int,
    symbol_end_line: int,
    *,
    parsed_context: Optional[ParsedTreeContext] = None,
) -> BodyRange:
    """Return the body range for the function at the given symbol line range.

    Parameters
    ----------
    source:
        Full file content as a Python string.
    file_path:
        File path (used to determine language from extension).
    symbol_start_line, symbol_end_line:
        1-indexed inclusive line range of the symbol (from the AST symbol resolver).

    Raises
    ------
    ValueError
        If the body cannot be determined (unsupported language, no body, etc.).
    """
    ext = os.path.splitext(file_path)[1].lower()
    language = detect_language(file_path, source)
    if not language:
        raise ValueError(
            f"Unsupported file extension '{ext}' for body parsing. "
            f"Supported: {', '.join(sorted(EXTENSION_TO_LANGUAGE.keys()))}"
        )

    line_count = source.count("\n") + 1
    if parsed_context is not None and parsed_context.language == language:
        byte_count = len(parsed_context.source_bytes)
        large_file = line_count > MAX_LINES_FOR_TREESITTER or byte_count > MAX_BYTES_FOR_TREESITTER
    else:
        large_file, byte_count = _check_large_file(source, line_count)

    if not large_file:
        result = _run_tree_sitter_safe(
            source,
            language,
            symbol_start_line,
            symbol_end_line,
            parsed_context=parsed_context,
        )
        if result is not None:
            return result
    else:
        logger.info(
            "File exceeds size limits (%d lines, %d bytes); skipping tree-sitter.",
            line_count,
            byte_count,
        )

    # Fallback: bracket matcher / AST parser.
    if language == "python":
        py_result = _python_ast_fallback(source, symbol_start_line, symbol_end_line)
        if py_result is not None:
            return py_result
        raise ValueError(
            f"Could not determine Python function body boundaries in '{file_path}' "
            f"(lines {symbol_start_line}-{symbol_end_line})."
        )

    if language == "html":
        html_result = _html_tag_match_fallback(source, symbol_start_line, symbol_end_line)
        if html_result is not None:
            return html_result
        raise ValueError(
            f"Could not determine HTML element boundaries in '{file_path}' "
            f"(lines {symbol_start_line}-{symbol_end_line})."
        )

    if ext in JSX_EXTENSIONS:
        if large_file:
            raise ValueError(
                f"Cannot use AST body replacement for JSX/TSX file '{file_path}' because it exceeds size limits "
                f"({MAX_LINES_FOR_TREESITTER} lines / {MAX_BYTES_FOR_TREESITTER // (1024*1024)}MB). "
                "Use start_line/end_line manual scoping."
            )
        raise ValueError(
            f"Cannot use bracket-matching fallback for JSX/TSX file '{file_path}'. "
            "Install tree-sitter-language-pack or use start_line/end_line manual scoping."
        )

    result = _bracket_match_fallback(source, symbol_start_line, symbol_end_line)
    if result is None:
        raise ValueError(
            f"Could not determine function body boundaries in '{file_path}' "
            f"(lines {symbol_start_line}-{symbol_end_line})."
        )
    return result


# ---------------------------------------------------------------------------
# Indentation helpers
# ---------------------------------------------------------------------------

def _indent_width(indent: str, tabsize: int = 4) -> int:
    """Return visual column width of a leading whitespace string."""
    return len(indent.expandtabs(tabsize))


def get_base_indent(lines_or_text: str | list[str]) -> str:
    """Extract the minimum leading whitespace indentation across non-empty lines."""
    lines = lines_or_text if isinstance(lines_or_text, list) else lines_or_text.split("\n")
    non_empty = [line for line in lines if line.strip()]
    if not non_empty:
        return ""
    return min(
        (line[: len(line) - len(line.lstrip())] for line in non_empty),
        key=_indent_width,
    )


def get_first_non_empty_indent(lines_or_text: str | list[str]) -> str:
    """Extract the leading whitespace of the first non-empty line."""
    lines = lines_or_text if isinstance(lines_or_text, list) else lines_or_text.split("\n")
    for line in lines:
        if line.strip():
            return line[: len(line) - len(line.lstrip())]
    return ""


def maybe_normalize_indent_to_level(
    replace_text: str,
    target_indent: str,
    *,
    target_first_indent: str | None = None,
) -> tuple[str, bool, str]:
    """Re-indent ``replace_text`` to ``target_indent`` only when safe.

    Skips global re-indentation when:
    - The first non-empty line of ``replace_text`` already matches
      ``target_first_indent`` (defaults to ``target_indent``).
    - ``replace_text`` explicitly dedents (by visual column width) below its
      own first non-empty line while the target does not.
    """
    replace_base = get_base_indent(replace_text)
    if target_indent == replace_base:
        return replace_text, False, ""

    effective_target_first = target_indent if target_first_indent is None else target_first_indent
    replace_first = get_first_non_empty_indent(replace_text)
    if replace_first == effective_target_first:
        return replace_text, False, ""

    if (
        _indent_width(replace_base) < _indent_width(replace_first)
        and _indent_width(target_indent) == _indent_width(effective_target_first)
    ):
        return replace_text, False, ""

    return normalize_indent(replace_text, target_indent)


def maybe_normalize_indent(
    target_text: str,
    replace_text: str,
    *,
    require_target_indent: bool = True,
) -> tuple[str, bool, str]:
    """Re-indent ``replace_text`` to match ``target_text`` only when safe."""
    target_base = get_base_indent(target_text)
    if require_target_indent and not target_base:
        return replace_text, False, ""

    return maybe_normalize_indent_to_level(
        replace_text,
        target_base,
        target_first_indent=get_first_non_empty_indent(target_text),
    )


def detect_indent(body_lines: list[str], signature_line: str, all_file_lines: list[str]) -> str:
    """Detect the base indentation of the body content.

    Returns the whitespace prefix that each body line should start with.
    """
    base = get_base_indent(body_lines)
    if base or any(line.strip() for line in body_lines):
        return base

    # Empty body fallback: signature indent + 1 level.
    sig_indent = signature_line[: len(signature_line) - len(signature_line.lstrip())]
    indent_unit = infer_indent_unit(all_file_lines)
    return sig_indent + indent_unit


def normalize_indent(replace_content: str, target_indent: str) -> tuple[str, bool, str]:
    """Re-indent ``replace_content`` to match ``target_indent``.

    Returns (re-indented content, was_adjusted, delta_description).
    """
    lines = replace_content.split("\n")
    non_empty = [line for line in lines if line.strip()]
    if not non_empty:
        return replace_content, False, ""

    src_indent = get_base_indent(lines)
    if src_indent == target_indent:
        return replace_content, False, ""

    src_len = len(src_indent)
    result_lines: list[str] = []
    for line in lines:
        if line.strip():
            # Strip source base indent and prepend target.
            if line.startswith(src_indent):
                line = target_indent + line[src_len:]
            else:
                # Line has less indent than source base — keep relative.
                line = target_indent + line.lstrip()
        result_lines.append(line)

    delta = f"{repr(src_indent)} → {repr(target_indent)}"
    return "\n".join(result_lines), True, delta


def pad_block_newlines(
    replace_content: str,
    signature_indent: str,
    is_crlf: bool,
) -> tuple[str, bool]:
    """Ensure ``replace_content`` has leading/trailing newlines for brace blocks.

    Returns (padded content, was_padded).
    """
    eol = "\r\n" if is_crlf else "\n"
    padded = False

    if not replace_content.startswith(("\n", "\r\n")):
        replace_content = eol + replace_content
        padded = True

    content_stripped = replace_content.rstrip(" \t")
    if not content_stripped.endswith(("\n", "\r\n")):
        replace_content = content_stripped + eol
        padded = True

    # Ensure the trailing newline is followed by the signature indent
    # so the closing `}` aligns with the function signature.
    if not replace_content.endswith(signature_indent + eol) and not replace_content.endswith(
        eol + signature_indent
    ):
        # Strip trailing whitespace-only portion after last newline and re-add indent.
        last_eol = replace_content.rfind("\n")
        if last_eol != -1:
            after_last_eol = replace_content[last_eol + 1 :]
            if not after_last_eol.strip():
                replace_content = replace_content[: last_eol + 1] + signature_indent
                padded = True

    return replace_content, padded


# ---------------------------------------------------------------------------
# Tree-sitter primary path
# ---------------------------------------------------------------------------

def _bytes_to_char_col(line_text: str, byte_col: int) -> int:
    """Convert a tree-sitter UTF-8 byte column to a Python str character index."""
    line_bytes = line_text.encode("utf-8")
    byte_prefix = line_bytes[:byte_col]
    return len(byte_prefix.decode("utf-8"))


def _get_node_body(node, language: str):
    """Retrieve the logical body node of a function-like AST node."""
    if language == "html" and node.type == "element":
        # HTML element has a body only if it contains a closing end_tag
        has_end_tag = any(child.type == "end_tag" for child in node.children)
        return node if has_end_tag else None

    if language in ("css", "scss") and node.type == "rule_set":
        # CSS/SCSS block (the portion inside braces) is the body node
        for child in node.children:
            if child.type == "block":
                return child
        return None

    # Default fallback for JS/TS/Go/Rust/C++/Python
    return node.child_by_field_name("body")


def _try_tree_sitter(
    source: str,
    language: str,
    symbol_start_line: int,
    symbol_end_line: int,
    *,
    parsed_context: Optional[ParsedTreeContext] = None,
) -> Optional[BodyRange]:
    """Parse with tree-sitter and find the function body overlapping the target range."""
    if parsed_context is not None and parsed_context.language == language:
        tree = parsed_context.tree
        source_bytes = parsed_context.source_bytes
        lines = parsed_context.norm_source.split("\n")
    else:
        parser = get_treesitter_parser(language)
        source_bytes = source.encode("utf-8")
        tree = parser.parse(source_bytes)
        lines = source.split("\n")

    # 0-indexed target range.
    target_start = symbol_start_line - 1
    target_end = symbol_end_line - 1

    def _find_best_function(node) -> Optional[tuple]:
        """Walk tree to find the widest function-like node within the target range.

        The target range comes from the symbol resolver, which may include
        leading JSDoc / decorators, so the AST node will typically be *inside*
        the target range.  Among all matching nodes we pick the largest
        (outermost) one because the symbol range describes the whole
        symbol, not an inner nested function.
        """
        if node.end_point[0] < target_start or node.start_point[0] > target_end:
            return None

        # In C/C++, function declarations in header files (prototypes) are parsed as "function_declaration".
        # We need to recognize them to raise a ValueError, but _find_best_function should only return nodes that actually have a body.
        # So we check that node.type is FUNCTION_LIKE_TYPES or function_declaration, but body must not be None.
        is_func = node.type in FUNCTION_LIKE_TYPES or node.type == "function_declaration"
        if is_func:
            n_start = node.start_point[0]
            n_end = node.end_point[0]
            if n_start >= target_start and n_end <= target_end:
                body = _get_node_body(node, language)
                if body is not None:
                    return (node, body)

        best = None
        for child in node.children:
            result = _find_best_function(child)
            if result is not None:
                # Prefer wider (outermost) match — the symbol index
                # targets the outer function, not inner nested ones.
                if best is None:
                    best = result
                else:
                    _, prev_body = best
                    _, new_body = result
                    if (new_body.end_byte - new_body.start_byte) > (prev_body.end_byte - prev_body.start_byte):
                        best = result

        return best

    match = _find_best_function(tree.root_node)

    if match is None:
        # Check if there's a function node without a body (abstract / interface).
        def _has_bodiless_function(node) -> bool:
            if node.end_point[0] < target_start or node.start_point[0] > target_end:
                return False
            if (
                node.type in FUNCTION_LIKE_TYPES
                or node.type in ("function_signature", "method_signature", "abstract_method_signature")
                or node.type == "function_declaration"  # C/C++ forward declarations can be function_declaration
                or node.type == "function_definition"  # C/C++ function definitions
                or node.type == "declaration"           # generic declaration node which tree-sitter C/C++ might use
            ):
                n_start = node.start_point[0]
                n_end = node.end_point[0]
                if n_start >= target_start and n_end <= target_end:
                    body = _get_node_body(node, language)
                    if body is None:
                        return True
                    # In C/C++, a function_definition AST node has a body but it might be missing in a prototype.
                    # Some TS overload signatures might have type declarations as their child but no body.
            return any(_has_bodiless_function(c) for c in node.children)

        if _has_bodiless_function(tree.root_node):
            raise ValueError(
                "Cannot use scope 'body' on a symbol without a body "
                "(e.g., abstract method, interface signature, or type declaration)."
            )
        return None

    _, body_node = match

    if language == "html" and body_node.type == "element":
        start_tag = next((c for c in body_node.children if c.type == "start_tag"), None)
        end_tag = next((c for c in body_node.children if c.type == "end_tag"), None)
        if start_tag and end_tag:
            start_row, start_byte_col = start_tag.end_point
            end_row, end_byte_col = end_tag.start_point
            return BodyRange(
                start_line=start_row + 1,
                start_col=_bytes_to_char_col(lines[start_row], start_byte_col),
                end_line=end_row + 1,
                end_col=_bytes_to_char_col(lines[end_row], end_byte_col),
                is_expression=False,
                delimiter_type="tag",
            )

    if body_node.type == "arrow_expression_clause":
        expr_child = body_node.child_by_field_name("expression")
        if expr_child is not None:
            body_node = expr_child

    if language == "python":
        block_start_row, block_start_byte_col = body_node.start_point
        block_end_row, block_end_byte_col = body_node.end_point
        return BodyRange(
            start_line=block_start_row + 1,
            start_col=_bytes_to_char_col(lines[block_start_row], block_start_byte_col),
            end_line=block_end_row + 1,
            end_col=_bytes_to_char_col(lines[block_end_row], block_end_byte_col),
            is_expression=False,
            delimiter_type="indent",
        )

    # Extract body node source to check if it's a brace block (starts with `{` and ends with `}`).
    body_bytes = source_bytes[body_node.start_byte : body_node.end_byte]
    try:
        body_text = body_bytes.decode("utf-8").strip()
    except Exception:
        body_text = ""

    is_expression = not (body_text.startswith("{") and body_text.endswith("}"))

    if is_expression:
        # Arrow expression body — return exact expression boundaries.
        start_row, start_byte_col = body_node.start_point
        end_row, end_byte_col = body_node.end_point
        return BodyRange(
            start_line=start_row + 1,
            start_col=_bytes_to_char_col(lines[start_row], start_byte_col),
            end_line=end_row + 1,
            end_col=_bytes_to_char_col(lines[end_row], end_byte_col),
            is_expression=True,
            delimiter_type="expression",
        )

    # Brace block — return inner content boundaries (after `{`, before `}`).
    block_start_row, block_start_byte_col = body_node.start_point
    block_end_row, block_end_byte_col = body_node.end_point

    # The statement_block node spans from `{` to `}` inclusive.
    # Inner content starts at column after `{` and ends at column before `}`.
    inner_start_col = _bytes_to_char_col(lines[block_start_row], block_start_byte_col) + 1  # after `{`
    inner_end_col = _bytes_to_char_col(lines[block_end_row], block_end_byte_col) - 1  # before `}`

    # Handle edge case: if `{` is at end of line, inner starts at next line col 0.
    # But we keep the raw column — the splice logic handles this via prefix/suffix.

    return BodyRange(
        start_line=block_start_row + 1,
        start_col=inner_start_col,
        end_line=block_end_row + 1,
        end_col=inner_end_col,
        is_expression=False,
        delimiter_type="brace",
    )


# ---------------------------------------------------------------------------
# Python AST fallback
# ---------------------------------------------------------------------------

def _python_ast_fallback(
    source: str,
    symbol_start_line: int,
    symbol_end_line: int,
) -> Optional[BodyRange]:
    """Extract Python function or class body range using stdlib ast module."""
    import ast

    try:
        tree = ast.parse(source)
    except Exception as exc:
        logger.warning("ast.parse failed on Python source: %s", exc)
        return None

    lines = source.split("\n")
    best_node = None
    best_span = -1

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            n_start = node.lineno
            n_end = getattr(node, "end_lineno", n_start)
            # Find node within target range (1-indexed line bounds from symbol resolver)
            if n_start >= symbol_start_line and n_end <= symbol_end_line:
                if node.body:
                    first_stmt = node.body[0]
                    last_stmt = node.body[-1]
                    s_line = first_stmt.lineno
                    e_line = getattr(last_stmt, "end_lineno", s_line)
                    span = (e_line - s_line + 1) * 1000 + (getattr(last_stmt, "end_col_offset", 0) - first_stmt.col_offset)
                    if span > best_span:
                        best_span = span
                        best_node = node

    if best_node and best_node.body:
        first_stmt = best_node.body[0]
        last_stmt = best_node.body[-1]
        start_line = first_stmt.lineno
        start_col = first_stmt.col_offset
        end_line = getattr(last_stmt, "end_lineno", last_stmt.lineno)
        end_col = getattr(last_stmt, "end_col_offset", len(lines[end_line - 1]))
        return BodyRange(
            start_line=start_line,
            start_col=start_col,
            end_line=end_line,
            end_col=end_col,
            is_expression=False,
            delimiter_type="indent",
        )

    return None


# ---------------------------------------------------------------------------
# Bracket-matching fallback
# ---------------------------------------------------------------------------

def _bracket_match_fallback(
    source: str,
    symbol_start_line: int,
    symbol_end_line: int,
) -> Optional[BodyRange]:
    """Find function body boundaries using a bracket-matching state machine.

    Known limitations:
    - Cannot handle regex literals (would need a partial lexer).
    - Cannot detect arrow expression bodies (no braces).
    - Explicitly unsupported for JSX/TSX (caller must check).
    - Parameter destructuring ``function foo({ a, b }) { ... }`` will be
      misidentified: the state machine treats the first ``{`` as the body
      opening brace and returns immediately when it finds the matching ``}``
      after the parameters.  Tree-sitter handles this correctly and is
      always preferred; this limitation only affects the fallback path.
    """
    lines = source.split("\n")
    start_idx = symbol_start_line - 1
    end_idx = min(symbol_end_line, len(lines)) - 1

    # State machine flags.
    in_single_quote = False
    in_double_quote = False
    in_template = False
    in_line_comment = False
    in_block_comment = False
    template_depth_stack: list[int] = []  # stack for nested ${} in template literals

    depth = 0
    body_start: Optional[tuple[int, int]] = None  # (line_0idx, col)
    prev_char = ""

    for line_idx in range(start_idx, end_idx + 1):
        line = lines[line_idx]
        i = 0

        if in_line_comment:
            in_line_comment = False  # line comments end at newline

        while i < len(line):
            c = line[i]

            # Handle escape sequences — skip the escaped character.
            is_escaped = False
            if prev_char == "\\":
                # Check if the backslash itself is escaped (count consecutive backslashes).
                backslash_count = 0
                j = i - 1
                while j >= 0 and line[j] == "\\":
                    backslash_count += 1
                    j -= 1
                is_escaped = backslash_count % 2 == 1

            if is_escaped:
                prev_char = ""  # reset so next char isn't considered escaped
                i += 1
                continue

            # Block comment.
            if in_block_comment:
                if c == "*" and i + 1 < len(line) and line[i + 1] == "/":
                    in_block_comment = False
                    prev_char = "/"
                    i += 2
                    continue
                prev_char = c
                i += 1
                continue

            # Line comment.
            if in_line_comment:
                prev_char = c
                i += 1
                continue

            # String states.
            if in_single_quote:
                if c == "'":
                    in_single_quote = False
                prev_char = c
                i += 1
                continue

            if in_double_quote:
                if c == '"':
                    in_double_quote = False
                prev_char = c
                i += 1
                continue

            if in_template:
                if c == "`":
                    in_template = False
                elif c == "$" and i + 1 < len(line) and line[i + 1] == "{":
                    template_depth_stack.append(depth)
                    in_template = False  # exit template mode, enter normal mode for expression
                    depth += 1
                    prev_char = "{"
                    i += 2
                    continue
                prev_char = c
                i += 1
                continue

            # Detect start of strings, comments, templates.
            if c == "'":
                in_single_quote = True
            elif c == '"':
                in_double_quote = True
            elif c == "`":
                in_template = True
            elif c == "/" and i + 1 < len(line):
                next_c = line[i + 1]
                if next_c == "/":
                    in_line_comment = True
                    prev_char = "/"
                    i += 2
                    continue
                elif next_c == "*":
                    in_block_comment = True
                    prev_char = "*"
                    i += 2
                    continue
                # Note: regex disambiguation NOT handled — known limitation.
            elif c == "{":
                depth += 1
                if body_start is None:
                    # This is the opening brace of the function body.
                    body_start = (line_idx, i)
            elif c == "}":
                depth -= 1
                if depth == 0 and body_start is not None:
                    # Found the matching closing brace.
                    return BodyRange(
                        start_line=body_start[0] + 1,
                        start_col=body_start[1] + 1,  # after `{`
                        end_line=line_idx + 1,
                        end_col=i,  # before `}`
                        is_expression=False,
                    )
                # Check if we're returning from a template expression.
                if template_depth_stack and depth == template_depth_stack[-1]:
                    template_depth_stack.pop()
                    in_template = True  # re-enter template literal mode

            prev_char = c
            i += 1

    return None


def _html_tag_match_fallback(
    source: str,
    symbol_start_line: int,
    symbol_end_line: int,
) -> Optional[BodyRange]:
    """Find HTML element body boundaries using a state-machine tag matcher."""
    lines = source.split("\n")
    start_idx = symbol_start_line - 1
    end_idx = min(symbol_end_line, len(lines)) - 1

    VOID_ELEMENTS = {
        "area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr"
    }

    tag_stack: list[str] = []
    body_start: Optional[tuple[int, int]] = None

    in_comment = False
    in_tag = False
    tag_content: list[str] = []
    in_quote: Optional[str] = None  # None, "'" or '"'
    tag_start_line = 0
    tag_start_col = 0

    for line_idx in range(start_idx, end_idx + 1):
        line = lines[line_idx]
        col_idx = 0
        while col_idx < len(line):
            # Skip script/style content until we see their closing tag prefix
            if not in_tag and tag_stack and tag_stack[-1] in ("script", "style"):
                closing_prefix = f"</{tag_stack[-1]}"
                if not line[col_idx:].lower().startswith(closing_prefix):
                    col_idx += 1
                    continue

            if in_comment:
                if line[col_idx:].startswith("-->"):
                    in_comment = False
                    col_idx += 3
                else:
                    col_idx += 1
                continue

            if in_tag:
                char = line[col_idx]
                if in_quote:
                    if char == in_quote:
                        in_quote = None
                    col_idx += 1
                elif char in ('"', "'"):
                    in_quote = char
                    col_idx += 1
                elif char == ">":
                    in_tag = False
                    tag_str = "".join(tag_content).strip()
                    is_closing = tag_str.startswith("/")
                    
                    # Extract the tag name (first word, case-insensitive)
                    raw_name = tag_str[1:] if is_closing else tag_str
                    tag_name = raw_name.split()[0].lower() if raw_name.split() else ""
                    
                    is_self_closing = tag_str.endswith("/") or tag_name in VOID_ELEMENTS
                    
                    if is_closing:
                        if tag_stack and tag_stack[-1] == tag_name:
                            tag_stack.pop()
                            if not tag_stack and body_start is not None:
                                return BodyRange(
                                    start_line=body_start[0],
                                    start_col=body_start[1],
                                    end_line=tag_start_line,
                                    end_col=tag_start_col,
                                    is_expression=False,
                                    delimiter_type="tag",
                                )
                    elif not is_self_closing:
                        tag_stack.append(tag_name)
                        if len(tag_stack) == 1:
                            # Body starts directly after '>'
                            body_start = (line_idx + 1, col_idx + 1)
                    else:
                        if not tag_stack:
                            # It is self-closing or void, and since tag_stack was empty, this is our targeted outer tag.
                            raise ValueError(
                                "Cannot use scope 'body' on a symbol without a body "
                                "(e.g., abstract method, interface signature, or type declaration)."
                            )
                    col_idx += 1
                else:
                    tag_content.append(char)
                    col_idx += 1
                continue

            # Normal markup
            if line[col_idx:].startswith("<!--"):
                in_comment = True
                col_idx += 4
            elif line[col_idx] == "<":
                in_tag = True
                tag_content = []
                tag_start_line = line_idx + 1
                tag_start_col = col_idx
                col_idx += 1
            else:
                col_idx += 1

    return None


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _gather_indents(sample: list[str]) -> tuple[int, list[int]]:
    """Gather tab counts and space indents from sample lines."""
    tab_count = 0
    space_deltas: list[int] = []
    for line in sample:
        stripped = line.lstrip()
        if stripped:
            leading = line[: len(line) - len(stripped)]
            if leading.startswith("\t"):
                tab_count += 1
            elif leading.startswith(" "):
                space_deltas.append(len(leading))
    return tab_count, space_deltas


def infer_indent_unit(file_lines: list[str], default: str = "  ", filename: str | None = None) -> str:
    """Infer the indentation unit (tab or N spaces) by sampling the file."""
    if filename and filename.endswith((".py", ".pyi", ".pyw")) and default == "  ":
        default = "    "

    tab_count, space_deltas = _gather_indents(file_lines[:50])

    if tab_count > len(space_deltas):
        return "\t"

    if space_deltas:
        import statistics
        valid_deltas = [s for s in space_deltas if s >= 2]
        if valid_deltas:
            try:
                return " " * statistics.mode(valid_deltas)
            except Exception:
                return " " * min(valid_deltas)

    return default


_infer_indent_unit = infer_indent_unit
