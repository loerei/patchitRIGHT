import ast
import builtins
from collections.abc import Callable
import keyword
import os
import re
import textwrap
from pathlib import Path

SUPPORTED_EXTENSIONS = {".js", ".ts", ".jsx", ".tsx", ".py"}
MAX_FILE_LINES = 5000
MAX_FILE_BYTES = 500 * 1024

_PYTHON_BUILTINS = frozenset(dir(builtins)) | frozenset({
    "__file__",
    "__name__",
    "__doc__",
    "__package__",
    "__spec__",
    "__loader__",
    "__cached__",
    "__annotations__",
    "__builtins__",
    "__debug__",
})
_PYTHON_KEYWORDS = frozenset(keyword.kwlist) | frozenset(getattr(keyword, "softkwlist", ()))
_PYTHON_NON_DECLS = _PYTHON_BUILTINS | _PYTHON_KEYWORDS | frozenset({"self", "cls"})
_AST_TYPE_ALIAS = getattr(ast, "TypeAlias", None)
_AST_MATCH_CASE = getattr(ast, "match_case", None)
_EMPTY_FROZENSET: frozenset[str] = frozenset()
_PY_COMPOUND_HEADER_RE = re.compile(
    r"^\s*(?:if|elif|else|for|async|while|with|try|except|finally|def|class|match|case)(?=[\s:*(])(?!\s*\.(?!\d))"
)
_PY_MULTILINE_HEADER_CLOSE_RE = re.compile(r"^\s*\)(?:\s*->[^:]+)?:$")
_ORIG_SCOPE_BAILOUT_NODES: tuple[type[ast.AST], ...] = (
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
    ast.Lambda,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.GeneratorExp,
    ast.Global,
    ast.Nonlocal,
    *((ast.Match,) if hasattr(ast, "Match") else ()),
    *((_AST_TYPE_ALIAS,) if _AST_TYPE_ALIAS is not None else ()),
)
_REPL_SCOPE_BAILOUT_NODES: tuple[type[ast.AST], ...] = (
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
    ast.Global,
    ast.Nonlocal,
)
_ORIG_COMPOUND_BAILOUT_NODES: tuple[type[ast.AST], ...] = (
    ast.If,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.With,
    ast.AsyncWith,
    ast.Try,
    *((ast.TryStar,) if hasattr(ast, "TryStar") else ()),
)

DEFAULT_TRANSIENT_SYMBOLS = {
    "err", "val", "key", "id", "req", "res", "data", "item", "config", "buf", "str", "self", "cls"
}

def is_transient_symbol(symbol: str) -> bool:
    """
    Dynamic transient symbol checker.
    1. Any 1-character identifier (len <= 1) is automatically transient (e.g. i, j, k, x, y, t, e).
    2. Respects PATCHITRIGHT_TRANSIENT_SYMBOLS environment variable (comma-separated list).
    3. Checks DEFAULT_TRANSIENT_SYMBOLS.
    """
    if not symbol or len(symbol) <= 1:
        return True
    
    custom_env = os.environ.get("PATCHITRIGHT_TRANSIENT_SYMBOLS", "")
    if custom_env:
        extra_set = {s.strip() for s in custom_env.split(",") if s.strip()}
        if symbol in extra_set:
            return True
            
    return symbol in DEFAULT_TRANSIENT_SYMBOLS

def normalize_lf(content: str) -> str:
    """Enforces LF line endings."""
    return content.replace("\r\n", "\n")

def is_supported_file(filename: str) -> bool:
    if not filename:
        return False
    ext = Path(filename).suffix.lower()
    return ext in SUPPORTED_EXTENSIONS


def _exceeds_symbol_check_limits(text: str) -> bool:
    """Checks MAX_FILE_BYTES / MAX_FILE_LINES bounds without splitlines() or ASCII UTF-8 copies."""
    if len(text) > MAX_FILE_BYTES:
        return True
    line_count = text.count("\n") + (0 if not text or text.endswith("\n") else 1)
    if line_count > MAX_FILE_LINES:
        return True
    if text.isascii():
        return False
    return len(text.encode("utf-8")) > MAX_FILE_BYTES

_JS_TOKEN_RE = re.compile(r"//|/\*|['\"`]")
_PY_TOKEN_RE = re.compile(
    r'(?<![\w])(?:[rR]?[fFbB]|[fFbB][rR]|[rRuU])(?:"""|\'\'\'|["\'])|"""|\'\'\'|["\'#]'
)
_PY_FSTRING_START_RE = re.compile(
    r'(?<![\w])(?:[rR]?[fF]|[fF][rR])(?:"""|\'\'\'|["\'])'
)
_NON_NL_RE = re.compile(r"[^\n]+")
_JS_TEMPLATE_RE = re.compile(r"`|\$\{")
_PY_FSTRING_DQ_RE = re.compile(r'["{]')
_PY_FSTRING_SQ_RE = re.compile(r"['{]")
_PY_FSTRING_TDQ_RE = re.compile(r'"""|\{')
_PY_FSTRING_TSQ_RE = re.compile(r"'''|\{")
_PY_FSTRING_INNER_RE: dict[str, re.Pattern[str]] = {
    '"': _PY_FSTRING_DQ_RE,
    "'": _PY_FSTRING_SQ_RE,
    '"""': _PY_FSTRING_TDQ_RE,
    "'''": _PY_FSTRING_TSQ_RE,
}
_JS_IDENT_RE = re.compile(r"\b([a-zA-Z_$][\w$]*)\b")
_JS_DECL_RE = re.compile(
    r"\b(?:const|let|var|function|class|interface|type)\s+([a-zA-Z_$][\w$]*)"
)
_JS_FUNC_PAREN_RE = re.compile(r"\b(?:function|constructor)\b[^(]*\(")
_JS_PAREN_RE = re.compile(r"[()]")
_JS_ARROW_PARAMS_RE = re.compile(r"\(\s*([a-zA-Z_$][\w$,\s:]*)\)\s*=>")
_JS_BRACE_RE = re.compile(r"[{}]")
_JS_EQ_AFTER_BRACE_RE = re.compile(r"\s*=(?![=>])")
_JS_IMPORT_RE = re.compile(
    r"\bimport\s+(?:\{([^{}]+)\}|([a-zA-Z_$][a-zA-Z0-9_$]*))\s+from"
)
_JS_PARAM_SKIP = frozenset(
    {"number", "string", "boolean", "any", "void", "object", "const", "let", "var"}
)
_JS_UNCLOSED_PARAM_CAP = 512


def _mask_span(seg: str) -> str:
    if "\n" not in seg:
        return " " * len(seg)
    return _NON_NL_RE.sub(lambda m: " " * len(m.group(0)), seg)


def _is_escaped(text: str, idx: int) -> bool:
    """Returns True if character at idx is preceded by an odd number of backslashes."""
    slash_count = 0
    k = idx - 1
    while k >= 0 and text[k] == "\\":
        slash_count += 1
        k -= 1
    return (slash_count % 2) != 0


def _scan_interp_end(norm: str, start: int, is_python: bool) -> tuple[int, bool]:
    """Iterative, O(N), zero-recursion scanner from '{' to matching '}'; returns (end_idx, closed)."""
    n = len(norm)
    j = start + 1

    if is_python:
        modes: list[str] = ["expr"]
        depths: list[int] = [0]
        fdelims: list[str] = []
        while j < n and modes:
            mode = modes[-1]
            if mode == "fstr":
                bm = _PY_FSTRING_INNER_RE[fdelims[-1]].search(norm, j)
                if bm is None:
                    return n, False
                b_start, b_end = bm.span()
                if norm[b_start] == "{":
                    if b_start + 1 < n and norm[b_start + 1] == "{":
                        j = b_start + 2
                    else:
                        modes.append("expr")
                        depths.append(0)
                        j = b_end
                else:
                    if _is_escaped(norm, b_start):
                        j = b_start + 1
                    else:
                        modes.pop()
                        depths.pop()
                        fdelims.pop()
                        j = b_end
                continue

            ch = norm[j]
            if mode == "fmt":
                if ch == "{":
                    modes.append("expr")
                    depths.append(0)
                elif ch == "}":
                    modes.pop()
                    depths.pop()
                j += 1
                continue

            if ch in ("f", "F", "r", "R"):
                fm = _PY_FSTRING_START_RE.match(norm, j)
                if fm is not None:
                    ftok = fm.group(0)
                    fdelim = ftok[-3:] if ftok.endswith(('"""', "'''")) else ftok[-1]
                    modes.append("fstr")
                    depths.append(0)
                    fdelims.append(fdelim)
                    j = fm.end()
                    continue

            if ch in ('"', "'"):
                if norm.startswith('"""', j) or norm.startswith("'''", j):
                    q3 = norm[j : j + 3]
                    k = j + 3
                    while k < n:
                        close = norm.find(q3, k)
                        if close == -1:
                            return n, False
                        if _is_escaped(norm, close):
                            k = close + 1
                            continue
                        j = close + 3
                        break
                    else:
                        return n, False
                    continue
                q = ch
                j += 1
                while j < n:
                    q_idx = norm.find(q, j)
                    if q_idx == -1:
                        return n, False
                    if _is_escaped(norm, q_idx):
                        j = q_idx + 1
                        continue
                    j = q_idx + 1
                    break
                else:
                    return n, False
                continue

            if ch == "#":
                nl = norm.find("\n", j)
                if nl == -1:
                    return n, False
                j = nl + 1
                continue

            if ch in ("(", "["):
                depths[-1] += 1
            elif ch in (")", "]"):
                if depths[-1] > 0:
                    depths[-1] -= 1
            elif ch == ":" and mode == "expr" and depths[-1] == 0:
                modes[-1] = "fmt"
            elif ch == "{":
                modes.append("dict")
                depths.append(0)
            elif ch == "}":
                modes.pop()
                depths.pop()
            j += 1
        return j, not modes

    js_frames: list[str] = ["brace"]
    while j < n and js_frames:
        mode = js_frames[-1]
        if mode == "template":
            bm = _JS_TEMPLATE_RE.search(norm, j)
            if bm is None:
                return n, False
            b_start, b_end = bm.span()
            if norm[b_start] == "`":
                if _is_escaped(norm, b_start):
                    j = b_start + 1
                else:
                    js_frames.pop()
                    j = b_end
            else:
                if _is_escaped(norm, b_start):
                    j = b_end
                else:
                    js_frames.append("brace")
                    j = b_end
            continue

        ch = norm[j]
        if ch in ('"', "'"):
            q = ch
            j += 1
            while j < n:
                q_idx = norm.find(q, j)
                if q_idx == -1:
                    return n, False
                if _is_escaped(norm, q_idx):
                    j = q_idx + 1
                    continue
                j = q_idx + 1
                break
            else:
                return n, False
            continue
        if ch == "/" and j + 1 < n:
            nxt = norm[j + 1]
            if nxt == "/":
                nl = norm.find("\n", j + 2)
                if nl == -1:
                    return n, False
                j = nl + 1
                continue
            if nxt == "*":
                close = norm.find("*/", j + 2)
                if close == -1:
                    return n, False
                j = close + 2
                continue
        if ch == "`":
            js_frames.append("template")
        elif ch == "{":
            js_frames.append("brace")
        elif ch == "}":
            js_frames.pop()
        j += 1
    return j, not js_frames


def _scan_comments_and_strings(norm: str, is_python: bool) -> tuple[str, bool]:
    """
    Strictly linear-time comment and string masking scanner preserving exact length and newlines.
    Returns (masked_text, ended_in_unclosed_string).
    """
    n = len(norm)
    token_re = _PY_TOKEN_RE if is_python else _JS_TOKEN_RE
    out: list[str] = []
    pos = 0
    last = 0
    ended_unclosed = False

    while pos < n:
        m = token_re.search(norm, pos)
        if m is None:
            break
        start, end = m.span()
        tok = m.group(0)
        if start > last:
            out.append(norm[last:start])

        if is_python and tok == "#":
            nl = norm.find("\n", end)
            stop = n if nl == -1 else nl
            out.append(" " * (stop - start))
            pos = last = stop
        elif not is_python and tok == "//":
            nl = norm.find("\n", end)
            stop = n if nl == -1 else nl
            out.append(" " * (stop - start))
            pos = last = stop
        elif not is_python and tok == "/*":
            close = norm.find("*/", start + 2)
            stop = n if close == -1 else close + 2
            out.append(_mask_span(norm[start:stop]))
            pos = last = stop
        elif is_python and any(ch in ("f", "F") for ch in tok[:-1]):
            delim = tok[-3:] if tok.endswith(('"""', "'''")) else tok[-1]
            body_re = _PY_FSTRING_INNER_RE[delim]
            out.append(" " * len(tok))
            cur = end
            closed = False
            while cur < n:
                bm = body_re.search(norm, cur)
                if bm is None:
                    out.append(_mask_span(norm[cur:n]))
                    cur = n
                    break
                b_start, b_end = bm.span()
                if norm[b_start] == "{":
                    out.append(_mask_span(norm[cur:b_start]))
                    if b_start + 1 < n and norm[b_start + 1] == "{":
                        out.append("  ")
                        cur = b_start + 2
                        continue
                    interp_end, interp_closed = _scan_interp_end(norm, b_start, is_python=True)
                    out.append(norm[b_start:interp_end])
                    cur = interp_end
                    if not interp_closed:
                        break
                else:
                    if _is_escaped(norm, b_start):
                        out.append(_mask_span(norm[cur : b_start + 1]))
                        cur = b_start + 1
                        continue
                    out.append(_mask_span(norm[cur:b_end]))
                    cur = b_end
                    closed = True
                    break
            if not closed:
                ended_unclosed = True
            pos = last = cur
        elif is_python and tok.endswith(('"""', "'''")):
            delim = tok[-3:]
            cur = end
            closed = False
            while cur < n:
                close = norm.find(delim, cur)
                if close == -1:
                    cur = n
                    break
                if _is_escaped(norm, close):
                    cur = close + 1
                    continue
                cur = close + 3
                closed = True
                break
            if not closed:
                ended_unclosed = True
            out.append(_mask_span(norm[start:cur]))
            pos = last = cur
        elif not is_python and tok == "`":
            out.append(" ")
            cur = start + 1
            closed = False
            while cur < n:
                bm = _JS_TEMPLATE_RE.search(norm, cur)
                if bm is None:
                    out.append(_mask_span(norm[cur:n]))
                    cur = n
                    break
                b_start, b_end = bm.span()
                if norm[b_start] == "`":
                    if _is_escaped(norm, b_start):
                        out.append(_mask_span(norm[cur : b_start + 1]))
                        cur = b_start + 1
                        continue
                    out.append(_mask_span(norm[cur:b_end]))
                    cur = b_end
                    closed = True
                    break
                else:
                    if _is_escaped(norm, b_start):
                        out.append(_mask_span(norm[cur:b_end]))
                        cur = b_end
                        continue
                    out.append(_mask_span(norm[cur:b_start]))
                    interp_end, interp_closed = _scan_interp_end(norm, b_start + 1, is_python=False)
                    out.append(norm[b_start:interp_end])
                    cur = interp_end
                    if not interp_closed:
                        break
            if not closed:
                ended_unclosed = True
            pos = last = cur
        else:
            quote = tok[-1]
            cur = end
            closed = False
            while cur < n:
                q_idx = norm.find(quote, cur)
                if q_idx == -1:
                    cur = n
                    break
                if _is_escaped(norm, q_idx):
                    cur = q_idx + 1
                    continue
                cur = q_idx + 1
                closed = True
                break
            if not closed:
                ended_unclosed = True
            out.append(_mask_span(norm[start:cur]))
            pos = last = cur

    if last < n:
        out.append(norm[last:])
    return "".join(out), ended_unclosed


def mask_comments_and_strings(content: str, filename: str) -> str:
    """
    Space-preserving masking of string literals and comments while preserving all \n linebreaks.
    Unmasks JS template literal ${expr} and Python f-string {expr} expressions.
    """
    ext = Path(filename).suffix.lower() if filename else ""
    is_python = ext == ".py"
    return _scan_comments_and_strings(normalize_lf(content), is_python)[0]

def extract_declarations(
    code_slice: str,
    filename: str,
    *,
    _masked_content: str | None = None,
) -> set[str]:
    """
    Extracts declared identifiers from code_slice based on language semantics.
    """
    if not code_slice:
        return set()

    ext = Path(filename).suffix.lower() if filename else ""
    is_python = ext == ".py"
    decls = set()
    norm = normalize_lf(code_slice)

    if is_python:
        dedented = textwrap.dedent(norm)
        try:
            tree = ast.parse(dedented)
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    decls.add(node.name)
                    all_args = (
                        list(getattr(node.args, "posonlyargs", ()))
                        + list(node.args.args)
                        + list(node.args.kwonlyargs)
                        + ([node.args.vararg] if node.args.vararg else [])
                        + ([node.args.kwarg] if node.args.kwarg else [])
                    )
                    for arg in all_args:
                        if arg and arg.arg not in _PYTHON_NON_DECLS:
                            decls.add(arg.arg)
                elif isinstance(node, ast.ClassDef):
                    decls.add(node.name)
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        bound = alias.asname or alias.name.split(".")[0]
                        if bound not in _PYTHON_NON_DECLS:
                            decls.add(bound)
                elif isinstance(node, ast.ImportFrom):
                    for alias in node.names:
                        if alias.name == "*":
                            continue
                        bound = alias.asname or alias.name
                        if bound not in _PYTHON_NON_DECLS:
                            decls.add(bound)
                elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                    if node.id not in _PYTHON_NON_DECLS:
                        decls.add(node.id)
                elif isinstance(node, ast.ExceptHandler) and node.name:
                    if node.name not in _PYTHON_NON_DECLS:
                        decls.add(node.name)
        except (SyntaxError, ValueError):
            # Fallback for partial/incomplete Python code snippets (masked first to avoid prose/string FPs)
            masked = mask_comments_and_strings(dedented, filename)
            for m in re.finditer(r'\bdef\s+([a-zA-Z_]\w*)', masked):
                decls.add(m.group(1))
            for m in re.finditer(r'\bclass\s+([a-zA-Z_]\w*)', masked):
                decls.add(m.group(1))
            for m in re.finditer(
                r'^[ \t]*([a-zA-Z_]\w*(?:\s*,\s*[a-zA-Z_]\w*)*)\s*(?::[^=\n]+)?=(?!=)',
                masked,
                re.MULTILINE,
            ):
                for part in m.group(1).split(","):
                    ident = part.strip()
                    if ident and ident not in _PYTHON_NON_DECLS:
                        decls.add(ident)
            for m in re.finditer(r'^[ \t]*from\s+[\w.]+\s+import\s+([^\n#\\]+)', masked, re.MULTILINE):
                for item in m.group(1).strip(" ()").split(","):
                    item = item.strip()
                    if not item or item == "*":
                        continue
                    bound = item.split(" as ")[1].strip() if " as " in item else item
                    if bound and bound.isidentifier() and bound not in _PYTHON_NON_DECLS:
                        decls.add(bound)
            for m in re.finditer(r'^[ \t]*import\s+([^\n#\\]+)', masked, re.MULTILINE):
                for item in m.group(1).split(","):
                    item = item.strip()
                    if not item:
                        continue
                    bound = item.split(" as ")[1].strip() if " as " in item else item.split(".")[0].strip()
                    if bound and bound.isidentifier() and bound not in _PYTHON_NON_DECLS:
                        decls.add(bound)
        decls -= _PYTHON_NON_DECLS
    else:
        masked = _masked_content if _masked_content is not None else mask_comments_and_strings(norm, filename)

        # 1. const/let/var/function/class/interface/type
        for m in _JS_DECL_RE.finditer(masked):
            decls.add(m.group(1))

        # 2. Function & constructor parameters: strictly O(N) via paren stack + disjoint span merge
        last_paren = masked.rfind("(")
        if last_paren != -1:
            func_open_positions = {
                m.end() - 1
                for m in _JS_FUNC_PAREN_RE.finditer(masked, 0, last_paren + 1)
            }
            if func_open_positions:
                p_stack: list[int] = []
                param_spans: list[tuple[int, int]] = []
                for pm in _JS_PAREN_RE.finditer(masked):
                    if pm.group(0) == "(":
                        p_stack.append(pm.start())
                    elif p_stack:
                        open_idx = p_stack.pop()
                        if open_idx in func_open_positions:
                            close_idx = pm.start()
                            while param_spans and param_spans[-1][0] > open_idx:
                                param_spans.pop()
                            param_spans.append((open_idx + 1, close_idx))
                unclosed = func_open_positions.intersection(p_stack)
                if unclosed:
                    n_masked = len(masked)
                    for open_idx in unclosed:
                        cap_end = min(n_masked, open_idx + _JS_UNCLOSED_PARAM_CAP)
                        if cap_end < n_masked and (masked[cap_end].isalnum() or masked[cap_end] in ("_", "$")):
                            while cap_end > open_idx + 1 and (
                                masked[cap_end - 1].isalnum() or masked[cap_end - 1] in ("_", "$")
                            ):
                                cap_end -= 1
                        param_spans.append((open_idx + 1, cap_end))
                if param_spans:
                    param_spans.sort()
                    merged_spans: list[tuple[int, int]] = []
                    for start, end in param_spans:
                        if merged_spans and start <= merged_spans[-1][1]:
                            if end > merged_spans[-1][1]:
                                merged_spans[-1] = (merged_spans[-1][0], end)
                        else:
                            merged_spans.append((start, end))
                    for start, end in merged_spans:
                        for p in _JS_IDENT_RE.finditer(masked, start, end):
                            pname = p.group(1)
                            if pname not in _JS_PARAM_SKIP:
                                decls.add(pname)

        # 3. Arrow function parameters (zero _extract_balanced_group, zero slicing)
        for m in _JS_ARROW_PARAMS_RE.finditer(masked):
            for p in _JS_IDENT_RE.finditer(masked, m.start(1), m.end(1)):
                pname = p.group(1)
                if pname not in _JS_PARAM_SKIP:
                    decls.add(pname)

        # 4. Destructuring: strictly O(N) brace stack + zero-slice anchored post-'}' matcher
        open_stack: list[int] = []
        accepted_spans: list[tuple[int, int]] = []
        for m in _JS_BRACE_RE.finditer(masked):
            if m.group(0) == "{":
                open_stack.append(m.start())
            elif open_stack:
                open_idx = open_stack.pop()
                close_idx = m.start()
                if _JS_EQ_AFTER_BRACE_RE.match(masked, close_idx + 1) is not None:
                    while accepted_spans and accepted_spans[-1][0] > open_idx:
                        accepted_spans.pop()
                    accepted_spans.append((open_idx + 1, close_idx))
        for start, end in accepted_spans:
            for im in _JS_IDENT_RE.finditer(masked, start, end):
                decls.add(im.group(1))

        # 5. Imports ([^{}]+ prevents polynomial backtracking on unclosed '{';
        #    also handle leading `"as "` produced when ES2022 string-literal export names
        #    like `import { "my-export" as myAlias } from "mod";` are masked to spaces)
        for m in _JS_IMPORT_RE.finditer(masked):
            named, default_imp = m.groups()
            if default_imp:
                decls.add(default_imp)
            if named:
                for item in named.split(","):
                    item = item.strip()
                    if " as " in item:
                        alias = item.split(" as ", 1)[1].strip()
                        if alias:
                            decls.add(alias)
                    elif item.startswith("as "):
                        alias = item[3:].strip()
                        if alias:
                            decls.add(alias)
                    elif item:
                        decls.add(item)

    # Filter out transient short symbols
    return {d for d in decls if not is_transient_symbol(d)}

def extract_net_diff_declarations(patch_content: str, filename: str) -> set[str]:
    """Extracts net deleted symbol declarations across unified diff hunks."""
    if not patch_content:
        return set()

    minus_lines = []
    plus_lines = []

    for line in patch_content.splitlines():
        if line.startswith("-") and not line.startswith("---"):
            minus_lines.append(line[1:])
        elif line.startswith("+") and not line.startswith("+++"):
            plus_lines.append(line[1:])

    deleted_decls = extract_declarations("\n".join(minus_lines), filename)
    readded_decls = extract_declarations("\n".join(plus_lines), filename)
    return deleted_decls - readded_decls

def _find_symbol_reference_lines(symbol: str, patched_lines: list[str]) -> list[int]:
    """Finds line numbers where symbol is referenced outside properties or interface keys."""
    pattern = re.compile(r'\b' + re.escape(symbol) + r'\b')
    ref_lines = []
    for line_idx, line in enumerate(patched_lines, start=1):
        for match in pattern.finditer(line):
            start_col = match.start()
            prefix = line[:start_col].rstrip()
            if prefix.endswith((".", "?.")):
                continue
            suffix = line[match.end():].lstrip()
            if suffix.startswith(("?", "?:")):
                continue
            if suffix.startswith(":") and not suffix.startswith("::"):
                if prefix.endswith(("{", ",", "interface")) or "interface " in prefix:
                    continue
            ref_lines.append(line_idx)
    return sorted(set(ref_lines))

def _collect_scope_bindings(
    stmts: list[ast.stmt],
    module_bindings: set[str],
    is_module: bool,
) -> tuple[set[str], bool]:
    """
    Collects names bound directly in a scope's statement list (without descending
    into nested function/class/lambda/comprehension scopes, except `NamedExpr`
    inside comprehensions and `global` stores into module_bindings).
    """
    bindings: set[str] = set()
    global_names: set[str] = set()
    has_star_import = False

    def _collect_pattern_names(pattern: ast.AST) -> None:
        if isinstance(pattern, ast.MatchAs) and pattern.name:
            bindings.add(pattern.name)
        elif isinstance(pattern, ast.MatchStar) and pattern.name:
            bindings.add(pattern.name)
        elif isinstance(pattern, ast.MatchMapping) and pattern.rest:
            bindings.add(pattern.rest)
        for child in ast.iter_child_nodes(pattern):
            _collect_pattern_names(child)

    def _collect_walrus_in_comp(node: ast.AST) -> None:
        if isinstance(node, ast.NamedExpr) and isinstance(node.target, ast.Name):
            bindings.add(node.target.id)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            return
        for child in ast.iter_child_nodes(node):
            _collect_walrus_in_comp(child)

    def _walk(node: ast.AST) -> None:
        nonlocal has_star_import
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            bindings.add(node.name)
            for dec in node.decorator_list:
                _walk(dec)
            for default in node.args.defaults:
                _walk(default)
            for default in node.args.kw_defaults:
                if default is not None:
                    _walk(default)
            return
        if isinstance(node, ast.ClassDef):
            bindings.add(node.name)
            for dec in node.decorator_list:
                _walk(dec)
            for base in node.bases:
                _walk(base)
            for kw in node.keywords:
                _walk(kw)
            return
        if isinstance(node, ast.Lambda):
            for default in node.args.defaults:
                _walk(default)
            for default in node.args.kw_defaults:
                if default is not None:
                    _walk(default)
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            if node.generators:
                _walk(node.generators[0].iter)
            _collect_walrus_in_comp(node)
            return
        if isinstance(node, ast.Import):
            for alias in node.names:
                bindings.add(alias.asname or alias.name.split(".")[0])
            return
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "*":
                    has_star_import = True
                else:
                    bindings.add(alias.asname or alias.name)
            return
        if isinstance(node, ast.Global):
            global_names.update(node.names)
            return
        if isinstance(node, ast.Nonlocal):
            return
        if isinstance(node, ast.ExceptHandler):
            if node.name:
                bindings.add(node.name)
        elif _AST_TYPE_ALIAS is not None and isinstance(node, _AST_TYPE_ALIAS):
            if isinstance(node.name, ast.Name):
                bindings.add(node.name.id)
            return
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            if not is_module and node.id in global_names:
                module_bindings.add(node.id)
            else:
                bindings.add(node.id)
            return
        elif _AST_MATCH_CASE is not None and isinstance(node, _AST_MATCH_CASE):
            _collect_pattern_names(node.pattern)
            if node.guard is not None:
                _walk(node.guard)
            for s in node.body:
                _walk(s)
            return

        for child in ast.iter_child_nodes(node):
            _walk(child)

    for stmt in stmts:
        _walk(stmt)

    return bindings, has_star_import


def _analyze_python_scopes(tree: ast.Module) -> tuple[dict[str, set[int]], set[str], bool]:
    """
    Performs LEGB scope analysis on a parsed Python module.
    Returns:
      - unbound_refs: mapping of symbol -> set of 1-based line numbers where referenced unbound
      - all_bound: set of all symbol names bound in any scope of the module
      - has_star_import: True if a wildcard import (`from x import *`) is present
    """
    module_bindings: set[str] = set()
    top_bindings, has_star_import = _collect_scope_bindings(tree.body, module_bindings, is_module=True)
    module_bindings.update(top_bindings)

    all_bound: set[str] = set(module_bindings)
    unbound_refs: dict[str, set[int]] = {}

    def _record_load(name_node: ast.Name, visible: set[str] | frozenset[str]) -> None:
        sym = name_node.id
        if sym in visible or sym in module_bindings or sym in _PYTHON_BUILTINS:
            return
        unbound_refs.setdefault(sym, set()).add(getattr(name_node, "lineno", 1))

    def _type_param_names(node: ast.AST) -> set[str] | frozenset[str]:
        tps = getattr(node, "type_params", ())
        if not tps:
            return _EMPTY_FROZENSET
        return {tp.name for tp in tps if isinstance(getattr(tp, "name", None), str)}

    def _arg_names(args: ast.arguments) -> set[str]:
        names: set[str] = set()
        for arg in (
            list(getattr(args, "posonlyargs", ()))
            + list(args.args)
            + list(args.kwonlyargs)
            + ([args.vararg] if args.vararg else [])
            + ([args.kwarg] if args.kwarg else [])
        ):
            if arg:
                names.add(arg.arg)
        return names

    def _visit(
        node: ast.AST,
        visible: set[str] | frozenset[str],
        closure_visible: set[str] | frozenset[str],
    ) -> None:
        nonlocal has_star_import
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load):
                _record_load(node, visible)
            return

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                _visit(dec, visible, closure_visible)
            tp_names = _type_param_names(node)
            sig_visible = (visible | tp_names) if tp_names else visible
            for arg in (
                list(getattr(node.args, "posonlyargs", ()))
                + list(node.args.args)
                + list(node.args.kwonlyargs)
                + ([node.args.vararg] if node.args.vararg else [])
                + ([node.args.kwarg] if node.args.kwarg else [])
            ):
                if arg and arg.annotation is not None:
                    _visit(arg.annotation, sig_visible, closure_visible)
            if node.returns is not None:
                _visit(node.returns, sig_visible, closure_visible)
            for default in node.args.defaults:
                _visit(default, visible, closure_visible)
            for default in node.args.kw_defaults:
                if default is not None:
                    _visit(default, visible, closure_visible)

            body_bindings, body_star = _collect_scope_bindings(node.body, module_bindings, is_module=False)
            if body_star:
                has_star_import = True
            local_bindings = body_bindings | _arg_names(node.args)
            if tp_names:
                local_bindings |= tp_names
            all_bound.update(local_bindings)
            fn_visible = (closure_visible | local_bindings) if closure_visible else local_bindings
            for stmt in node.body:
                _visit(stmt, fn_visible, fn_visible)
            return

        if isinstance(node, ast.ClassDef):
            for dec in node.decorator_list:
                _visit(dec, visible, closure_visible)
            tp_names = _type_param_names(node)
            base_visible = (visible | tp_names) if tp_names else visible
            for base in node.bases:
                _visit(base, base_visible, closure_visible)
            for kw in node.keywords:
                _visit(kw.value, base_visible, closure_visible)

            class_bindings, class_star = _collect_scope_bindings(node.body, module_bindings, is_module=False)
            if class_star:
                has_star_import = True
            local_bindings = (class_bindings | tp_names) if tp_names else class_bindings
            all_bound.update(local_bindings)
            # Class body sees class bindings, but methods inside do NOT inherit class scope in LEGB
            class_visible = (closure_visible | local_bindings) if closure_visible else local_bindings
            nested_closure = (closure_visible | tp_names) if tp_names else closure_visible
            for stmt in node.body:
                _visit(stmt, class_visible, nested_closure)
            return

        if isinstance(node, ast.Lambda):
            for default in node.args.defaults:
                _visit(default, visible, closure_visible)
            for default in node.args.kw_defaults:
                if default is not None:
                    _visit(default, visible, closure_visible)
            params = _arg_names(node.args)
            all_bound.update(params)
            lam_visible = (closure_visible | params) if closure_visible else params
            _visit(node.body, lam_visible, lam_visible)
            return

        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            comp_bindings: set[str] = set()
            for idx, gen in enumerate(node.generators):
                if idx == 0:
                    _visit(gen.iter, visible, closure_visible)
                for target_node in ast.walk(gen.target):
                    if isinstance(target_node, ast.Name) and isinstance(target_node.ctx, ast.Store):
                        comp_bindings.add(target_node.id)
                comp_visible = (visible | comp_bindings) if visible else comp_bindings
                comp_closure = (closure_visible | comp_bindings) if closure_visible else comp_bindings
                if idx > 0:
                    _visit(gen.iter, comp_visible, comp_closure)
                for if_clause in gen.ifs:
                    _visit(if_clause, comp_visible, comp_closure)
            all_bound.update(comp_bindings)
            comp_visible = (visible | comp_bindings) if visible else comp_bindings
            comp_closure = (closure_visible | comp_bindings) if closure_visible else comp_bindings
            if isinstance(node, ast.DictComp):
                _visit(node.key, comp_visible, comp_closure)
                _visit(node.value, comp_visible, comp_closure)
            else:
                _visit(node.elt, comp_visible, comp_closure)
            return

        if _AST_TYPE_ALIAS is not None and isinstance(node, _AST_TYPE_ALIAS):
            tp_names = _type_param_names(node)
            if tp_names:
                all_bound.update(tp_names)
            _visit(
                node.value,
                (visible | tp_names) if tp_names else visible,
                (closure_visible | tp_names) if tp_names else closure_visible,
            )
            return

        for child in ast.iter_child_nodes(node):
            _visit(child, visible, closure_visible)

    for stmt in tree.body:
        _visit(stmt, _EMPTY_FROZENSET, _EMPTY_FROZENSET)

    all_bound.update(module_bindings)
    return unbound_refs, all_bound, has_star_import


def _detect_python_omitted_symbols(norm_file: str, patched_content: str) -> list[str] | None:
    """
    Scope-aware Python omission detector comparing full-file AST before vs after patch.
    Returns None if either file fails to parse (caller should fall back to heuristic path).
    """
    try:
        before_tree = ast.parse(norm_file)
        after_tree = ast.parse(patched_content)
    except (SyntaxError, ValueError):
        return None

    unbound_before, bound_before, _ = _analyze_python_scopes(before_tree)
    unbound_after, _, after_star = _analyze_python_scopes(after_tree)
    if after_star:
        return []

    warnings = []
    for sym in sorted(unbound_after):
        if is_transient_symbol(sym):
            continue
        if sym not in bound_before:
            continue
        if sym in unbound_before:
            continue
        ref_lines = sorted(unbound_after[sym])
        if ref_lines:
            line_str = ", ".join(map(str, ref_lines))
            warnings.append(
                f"Symbol Omission Alert: '{sym}' was declared in original slice and referenced on lines {line_str}, but is missing from replace_content."
            )
    return warnings


def _min_leading_ws(text: str) -> str | None:
    min_ws: str | None = None
    for line in text.splitlines():
        if not line.strip():
            continue
        ws = line[: len(line) - len(line.lstrip())]
        if min_ws is None or len(ws) < len(min_ws):
            min_ws = ws
    return min_ws


def _line_ends_in_unclosed_py_string(line: str) -> bool:
    return _scan_comments_and_strings(normalize_lf(line), is_python=True)[1]


def _has_unbalanced_brackets(line: str) -> bool:
    stack: list[str] = []
    pairs = {")": "(", "]": "[", "}": "{"}
    for ch in line:
        if ch in "([{":
            stack.append(ch)
        elif ch in ")]}":
            if not stack or stack[-1] != pairs[ch]:
                return True
            stack.pop()
    return bool(stack)


def _has_preceding_continuation(norm_file: str, orig_lines_start: int, filename: str) -> bool:
    pos = orig_lines_start
    while pos > 0:
        line_end = pos - 1  # index of '\n' immediately preceding pos
        prev_nl = norm_file.rfind("\n", 0, line_end)
        line_start = prev_nl + 1
        line = norm_file[line_start:line_end]
        if line_start >= 2 and norm_file[line_start - 2] == "\\":
            return True
        stripped = line.strip()
        if not stripped:
            pos = line_start
            continue
        if '"""' in line or "'''" in line:
            if (
                line.count('"""') % 2 != 0
                or line.count("'''") % 2 != 0
                or "\\" in line
                or "#" in line
                or '""""' in line
                or "''''" in line
            ):
                return True
        if stripped.startswith("#"):
            pos = line_start
            continue
        masked_line = mask_comments_and_strings(line, filename).rstrip()
        if _line_ends_in_unclosed_py_string(line):
            return True
        if not masked_line:
            pos = line_start
            continue
        if masked_line.endswith(("(", "[", "{", ",", "\\", "|", "=")):
            return True
        if masked_line.endswith("as") and (
            len(masked_line) == 2 or not f"_{masked_line[-3]}".isidentifier()
        ):
            return True
        if masked_line.endswith(":"):
            if _PY_COMPOUND_HEADER_RE.match(masked_line) is not None:
                return _has_unbalanced_brackets(masked_line)
            if _PY_MULTILINE_HEADER_CLOSE_RE.match(masked_line) is not None:
                return _has_unbalanced_brackets(masked_line.lstrip()[1:])
            return True
        return False
    return False


def _can_short_circuit_python_single_hunk(
    norm_file: str,
    match_start: int,
    match_end: int,
    norm_replace: str,
    filename: str,
) -> bool:
    """
    Conservative single-hunk Python fast-path check.
    Returns True ONLY when skipping full-file LEGB analysis is provably sound.
    """
    orig_lines_start = norm_file.rfind("\n", 0, match_start) + 1
    if match_end > match_start and norm_file[match_end - 1] == "\n":
        orig_lines_end = match_end
    else:
        nl = norm_file.find("\n", match_end)
        orig_lines_end = len(norm_file) if nl == -1 else nl + 1

    orig_lines = norm_file[orig_lines_start:orig_lines_end]
    repl_lines = (
        norm_file[orig_lines_start:match_start]
        + norm_replace
        + norm_file[match_end:orig_lines_end]
    )

    if orig_lines_end < len(norm_file) and repl_lines and not repl_lines.endswith("\n"):
        return False

    if '"""' in orig_lines or "'''" in orig_lines or '"""' in repl_lines or "'''" in repl_lines:
        return False

    orig_ws = _min_leading_ws(orig_lines)
    repl_ws = _min_leading_ws(repl_lines)
    if orig_ws is not None and repl_ws is not None and orig_ws != repl_ws:
        return False

    if _has_preceding_continuation(norm_file, orig_lines_start, filename):
        return False

    try:
        orig_tree = ast.parse(textwrap.dedent(orig_lines))
        repl_tree = ast.parse(textwrap.dedent(repl_lines))
    except (SyntaxError, ValueError):
        return False

    for stmt in orig_tree.body:
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, (ast.Name, ast.Tuple, ast.List)):
            return False

    if any(isinstance(node, _ORIG_SCOPE_BAILOUT_NODES) for node in ast.walk(orig_tree)):
        return False

    if any(isinstance(node, _REPL_SCOPE_BAILOUT_NODES) for node in ast.walk(repl_tree)) or (
        not repl_tree.body
        and any(isinstance(node, _ORIG_COMPOUND_BAILOUT_NODES) for node in ast.walk(orig_tree))
    ):
        return False

    orig_bindings, orig_star = _collect_scope_bindings(orig_tree.body, set(), is_module=False)
    if orig_star:
        return False

    repl_bindings, _ = _collect_scope_bindings(repl_tree.body, set(), is_module=False)
    non_transient_orig = {s for s in orig_bindings if not is_transient_symbol(s)}
    return non_transient_orig <= repl_bindings


def detect_omitted_symbols(
    file_content: str,
    match_start: int,
    match_end: int,
    original_slice: str,
    replace_content: str,
    filename: str
) -> list[str]:
    """
    Detects if symbols declared in original_slice are removed from replace_content
    yet still referenced elsewhere in the file.
    """
    if not is_supported_file(filename):
        return []

    norm_file = normalize_lf(file_content)
    if _exceeds_symbol_check_limits(norm_file):
        return []

    norm_replace = normalize_lf(replace_content)
    patched_content = norm_file[:match_start] + norm_replace + norm_file[match_end:]
    if _exceeds_symbol_check_limits(patched_content):
        return []

    ext = Path(filename).suffix.lower() if filename else ""
    if ext == ".py":
        if _can_short_circuit_python_single_hunk(
            norm_file, match_start, match_end, norm_replace, filename
        ):
            return []
        py_warnings = _detect_python_omitted_symbols(norm_file, patched_content)
        if py_warnings is not None:
            return py_warnings

    declared_symbols = extract_declarations(original_slice, filename)
    if not declared_symbols:
        return []

    retained_symbols = extract_declarations(replace_content, filename)
    omitted_symbols = declared_symbols - retained_symbols
    if not omitted_symbols:
        return []

    patched_masked = mask_comments_and_strings(patched_content, filename)
    patched_lines = patched_masked.splitlines()

    warnings = []
    for symbol in sorted(omitted_symbols):
        ref_lines = _find_symbol_reference_lines(symbol, patched_lines)
        if ref_lines:
            line_str = ", ".join(map(str, ref_lines))
            warnings.append(
                f"Symbol Omission Alert: '{symbol}' was declared in original slice and referenced on lines {line_str}, but is missing from replace_content."
            )
    return warnings

def detect_net_omitted_symbols(
    patched_content: str,
    deleted_symbols: set[str] | None,
    filename: str,
    *,
    original_content: str | None = None,
    removed_slices: list[str] | None = None,
    deleted_symbols_factory: Callable[[], set[str]] | None = None,
) -> list[str]:
    """
    Evaluates net symbol omissions across batch replacements on patched_content.
    """
    if not is_supported_file(filename):
        return []
    if (
        original_content is None
        and not deleted_symbols
        and not removed_slices
        and deleted_symbols_factory is None
    ):
        return []

    norm_patched = normalize_lf(patched_content)
    if _exceeds_symbol_check_limits(norm_patched):
        return []

    norm_original: str | None = None
    if original_content is not None:
        norm_original = normalize_lf(original_content)
        if _exceeds_symbol_check_limits(norm_original):
            return []

    ext = Path(filename).suffix.lower() if filename else ""
    if ext == ".py" and norm_original is not None:
        py_warnings = _detect_python_omitted_symbols(norm_original, norm_patched)
        if py_warnings is not None:
            return py_warnings

    effective_deleted: set[str] = set(deleted_symbols) if deleted_symbols else set()
    if removed_slices:
        for code_slice in removed_slices:
            if code_slice:
                effective_deleted.update(extract_declarations(code_slice, filename))
    if deleted_symbols_factory is not None:
        effective_deleted.update(deleted_symbols_factory())
    if not effective_deleted:
        return []

    if ext == ".py":
        try:
            after_tree = ast.parse(norm_patched)
        except (SyntaxError, ValueError):
            after_tree = None
        if after_tree is not None:
            unbound_after, _, after_star = _analyze_python_scopes(after_tree)
            if after_star:
                return []
            warnings = []
            for symbol in sorted(effective_deleted):
                if is_transient_symbol(symbol):
                    continue
                ref_lines = sorted(unbound_after.get(symbol, ()))
                if ref_lines:
                    line_str = ", ".join(map(str, ref_lines))
                    warnings.append(
                        f"Symbol Omission Alert: '{symbol}' was declared in original slice and referenced on lines {line_str}, but is missing from replace_content."
                    )
            return warnings

    patched_masked: str | None = None
    if ext != ".py":
        patched_masked = mask_comments_and_strings(norm_patched, filename)
    retained_symbols = extract_declarations(norm_patched, filename, _masked_content=patched_masked)
    omitted_symbols = effective_deleted - retained_symbols
    if not omitted_symbols:
        return []

    if patched_masked is None:
        patched_masked = mask_comments_and_strings(norm_patched, filename)
    patched_lines = patched_masked.splitlines()

    warnings = []
    for symbol in sorted(omitted_symbols):
        ref_lines = _find_symbol_reference_lines(symbol, patched_lines)
        if ref_lines:
            line_str = ", ".join(map(str, ref_lines))
            warnings.append(
                f"Symbol Omission Alert: '{symbol}' was declared in original slice and referenced on lines {line_str}, but is missing from replace_content."
            )
    return warnings
