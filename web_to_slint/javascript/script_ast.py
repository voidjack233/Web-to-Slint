from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Literal

from ..ir import Diagnostic, IRType, SourceSpan


class _JSUndefinedType:
    """Singleton sentinel distinguishing static JS `undefined` from `null` (None)."""

    def __repr__(self) -> str:
        return "JS_UNDEFINED"


JS_UNDEFINED = _JSUndefinedType()


# ---------------------------------------------------------------------------
# Framework-agnostic internal JS AST (zero Tree-sitter types leak past here)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class JSLiteral:
    value: int | float | str | bool | None
    kind: Literal["int", "float", "string", "bool", "null", "undefined"]
    span: SourceSpan


@dataclass(frozen=True)
class JSIdent:
    name: str
    span: SourceSpan


@dataclass(frozen=True)
class JSMemberExpr:
    obj: JSExpr
    prop: str
    computed: bool
    span: SourceSpan
    index_expr: JSExpr | None = None
    optional: bool = False
    chain_boundary: bool = False


def static_member_key(expr: JSMemberExpr) -> str | None:
    if not expr.computed:
        return expr.prop
    if isinstance(expr.index_expr, JSLiteral) and expr.index_expr.kind == "string":
        return str(expr.index_expr.value)
    return None


@dataclass(frozen=True)
class JSSpreadElement:
    argument: JSExpr
    span: SourceSpan


@dataclass(frozen=True)
class JSObjectLiteral:
    entries: list[tuple[str | None, JSExpr]]
    span: SourceSpan


@dataclass(frozen=True)
class JSArrayLiteral:
    elements: list[JSExpr]
    span: SourceSpan
    sparse: bool = False


def has_array_holes(node) -> bool:
    """Distinguish an elision from a legal trailing comma."""
    expecting_element = True
    for child in node.children:
        if child.type == ",":
            if expecting_element:
                return True
            expecting_element = True
        elif child.type not in ("[", "]", "comment"):
            expecting_element = False
    return False


@dataclass(frozen=True)
class JSCallExpr:
    callee: JSExpr
    args: list[JSExpr]
    span: SourceSpan
    optional: bool = False
    chain_boundary: bool = False
    type_hint: IRType | None = None


@dataclass(frozen=True)
class JSNewExpr:
    callee: JSExpr
    args: list[JSExpr]
    span: SourceSpan


@dataclass(frozen=True)
class JSUnaryExpr:
    op: str
    arg: JSExpr
    span: SourceSpan


@dataclass(frozen=True)
class JSUpdateExpr:
    op: Literal["++", "--"]
    arg: JSExpr
    prefix: bool
    span: SourceSpan


@dataclass(frozen=True)
class JSBinaryExpr:
    op: str
    left: JSExpr
    right: JSExpr
    span: SourceSpan


@dataclass(frozen=True)
class JSAssignExpr:
    op: Literal["=", "+=", "-=", "*=", "/="]
    left: JSExpr
    right: JSExpr
    span: SourceSpan


@dataclass(frozen=True)
class JSTernaryExpr:
    test: JSExpr
    consequent: JSExpr
    alternate: JSExpr
    span: SourceSpan


@dataclass(frozen=True)
class JSLetExpr:
    """A once-evaluated temporary recovered from a bundled expression."""

    name: str
    value: JSExpr
    body: JSExpr
    span: SourceSpan


@dataclass(frozen=True)
class JSTemplateLiteral:
    parts: list[str | JSExpr]
    span: SourceSpan


@dataclass(frozen=True)
class JSArrowFunc:
    params: list[str]
    body: JSExpr | list[JSStmt]
    span: SourceSpan
    param_patterns: tuple[tuple[int, JSArrayPattern | JSObjectPattern], ...] = ()
    param_types: tuple[IRType, ...] = ()
    param_defaults: tuple[tuple[int, JSExpr], ...] = ()
    return_type: IRType | None = None
    variadic: bool = False


@dataclass(frozen=True)
class JSUnsupportedExpr:
    source: str
    reason: str
    span: SourceSpan


JSExpr = (
    JSLiteral
    | JSIdent
    | JSMemberExpr
    | JSSpreadElement
    | JSObjectLiteral
    | JSArrayLiteral
    | JSCallExpr
    | JSNewExpr
    | JSUnaryExpr
    | JSUpdateExpr
    | JSBinaryExpr
    | JSAssignExpr
    | JSTernaryExpr
    | JSLetExpr
    | JSTemplateLiteral
    | JSArrowFunc
    | JSUnsupportedExpr
)


@dataclass(frozen=True)
class JSArrayPattern:
    elements: list[str | JSArrayPattern | JSObjectPattern | None]
    span: SourceSpan
    rest_name: str | None = None
    defaults: tuple[tuple[int, JSExpr], ...] = ()


@dataclass(frozen=True)
class JSObjectPatternEntry:
    key: str
    local_name: str
    default: JSExpr | None = None
    nested: JSArrayPattern | JSObjectPattern | None = None


@dataclass(frozen=True)
class JSObjectPattern:
    entries: list[JSObjectPatternEntry]
    rest_name: str | None
    span: SourceSpan


def pattern_names(pattern: JSArrayPattern | JSObjectPattern) -> set[str]:
    names = {pattern.rest_name} if pattern.rest_name else set()
    entries = pattern.elements if isinstance(pattern, JSArrayPattern) else [
        e.nested if e.nested is not None else e.local_name for e in pattern.entries
    ]
    for entry in entries:
        if isinstance(entry, str):
            names.add(entry)
        elif entry is not None:
            names.update(pattern_names(entry))
    return names


@dataclass(frozen=True)
class JSDestructVarDecl:
    kind: Literal["let", "const", "var"]
    pattern: JSArrayPattern | JSObjectPattern
    init: JSExpr
    span: SourceSpan


@dataclass(frozen=True)
class JSVarDecl:
    kind: Literal["let", "const", "var"]
    name: str
    init: JSExpr | None
    span: SourceSpan
    type_hint: IRType | None = None


@dataclass(frozen=True)
class JSFuncDecl:
    name: str
    params: list[str]
    body: list[JSStmt]
    span: SourceSpan
    param_patterns: tuple[tuple[int, JSArrayPattern | JSObjectPattern], ...] = ()
    param_types: tuple[IRType, ...] = ()
    param_defaults: tuple[tuple[int, JSExpr], ...] = ()
    return_type: IRType | None = None
    variadic: bool = False


@dataclass(frozen=True)
class JSExprStmt:
    expr: JSExpr
    span: SourceSpan


@dataclass(frozen=True)
class JSIfStmt:
    test: JSExpr
    consequent: list[JSStmt]
    alternate: list[JSStmt]
    span: SourceSpan


@dataclass(frozen=True)
class JSSwitchCase:
    test: JSExpr | None
    body: list[JSStmt]


@dataclass(frozen=True)
class JSSwitchStmt:
    discriminant: JSExpr
    cases: list[JSSwitchCase]
    span: SourceSpan


@dataclass(frozen=True)
class JSBreakStmt:
    span: SourceSpan


@dataclass(frozen=True)
class JSReturnStmt:
    value: JSExpr | None
    span: SourceSpan


@dataclass(frozen=True)
class JSForOfStmt:
    var_name: str
    iterable: JSExpr
    body: list[JSStmt]
    span: SourceSpan
    binding_kind: str | None = None


@dataclass(frozen=True)
class JSImportDecl:
    specifiers: list[tuple[str, str]]  # (imported_name, local_name)
    default_local: str | None
    source: str
    span: SourceSpan


@dataclass(frozen=True)
class JSExportDecl:
    declaration: JSStmt | JSExpr | None
    default: bool
    named_exports: list[tuple[str, str]] = field(default_factory=list)
    span: SourceSpan | None = None
    source: str | None = None
    export_all: bool = False


@dataclass(frozen=True)
class JSTryStmt:
    try_body: list[JSStmt]
    catch_param: str | None
    catch_body: list[JSStmt] | None
    finally_body: list[JSStmt] | None
    span: SourceSpan


@dataclass(frozen=True)
class JSUnsupportedStmt:
    source: str
    reason: str
    span: SourceSpan


JSStmt = (
    JSVarDecl
    | JSDestructVarDecl
    | JSFuncDecl
    | JSExprStmt
    | JSIfStmt
    | JSSwitchStmt
    | JSBreakStmt
    | JSReturnStmt
    | JSForOfStmt
    | JSTryStmt
    | JSImportDecl
    | JSExportDecl
    | JSUnsupportedStmt
)


@dataclass
class JSProgram:
    filename: str
    body: list[JSStmt] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Tree-sitter JavaScript CST -> internal JS AST (lazy import, isolated here)
# ---------------------------------------------------------------------------


def _load_ts_parser():
    try:
        import tree_sitter_javascript as tsjs
        from tree_sitter import Language, Parser
    except ImportError as exc:
        raise RuntimeError(
            "JavaScript translation requires 'tree-sitter' and 'tree-sitter-javascript'. "
            "Install with: pip install 'web-to-slint[javascript]'"
        ) from exc
    return Parser(Language(tsjs.language()))


def for_of_binding(node, left) -> str | None:
    if left.type != "identifier" or any(c.type == "await" for c in node.children):
        return None
    return next((c.type for c in node.children if c.type in ("const", "let", "var")), None)


def _span_of(node, filename: str) -> SourceSpan:
    row, col = node.start_point
    return SourceSpan(file=filename, line=row + 1, column=col + 1)


def _node_text(node) -> str:
    return node.text.decode("utf-8", errors="replace")


def combine_js_surrogates(value: str) -> str:
    return value.encode("utf-16-le", errors="surrogatepass").decode("utf-16-le", errors="surrogatepass")


def decode_js_escapes(inner: str) -> str:
    out: list[str] = []
    escapes = {
        "n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "v": "\v", "0": "\0",
    }
    i = 0
    while i < len(inner):
        ch = inner[i]
        i += 1
        if ch != "\\" or i == len(inner):
            out.append(ch)
            continue
        ch = inner[i]
        i += 1
        if ch in ("\n", "\r", "\u2028", "\u2029"):
            if ch == "\r" and inner[i:i + 1] == "\n":
                i += 1
            continue
        if ch in ("x", "u"):
            start = i
            end = i + (2 if ch == "x" else 4)
            next_i = end
            if ch == "u" and inner[i:i + 1] == "{":
                start = i + 1
                end = inner.find("}", start)
                next_i = end + 1
            digits = inner[start:end] if start < end <= len(inner) else ""
            if digits and all(d in "0123456789abcdefABCDEF" for d in digits):
                scalar = int(digits, 16)
                if scalar <= 0x10ffff:
                    out.append(chr(scalar))
                    i = next_i
                    continue
        out.append(escapes.get(ch, ch))
    return combine_js_surrogates("".join(out))


def _unquote_js_string(raw: str) -> str:
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
        raw = raw[1:-1]
    return decode_js_escapes(raw)


def parse_destructuring_pattern(
    node,
    filename: str,
    diagnostics: list[Diagnostic],
    convert_expr_fn,
) -> JSArrayPattern | JSObjectPattern | None:
    """Parse an object or array destructuring pattern with nesting, defaults, holes, and rest."""
    span = _span_of(node, filename)
    if node.type == "array_pattern":
        elems: list[str | JSArrayPattern | JSObjectPattern | None] = []
        defaults: list[tuple[int, JSExpr]] = []
        rest_name: str | None = None
        expecting_item = True
        for ch in node.children:
            if ch.type in ("[", "]", "comment"):
                continue
            if ch.type == ",":
                if expecting_item:
                    elems.append(None)
                expecting_item = True
                continue
            if ch.type == "identifier":
                elems.append(_node_text(ch))
                expecting_item = False
            elif ch.type in ("array_pattern", "object_pattern"):
                nested = parse_destructuring_pattern(ch, filename, diagnostics, convert_expr_fn)
                elems.append(nested)
                expecting_item = False
            elif ch.type == "assignment_pattern":
                lv = ch.child_by_field_name("left")
                rv = ch.child_by_field_name("right")
                idx = len(elems)
                if lv is not None and lv.type == "identifier":
                    elems.append(_node_text(lv))
                elif lv is not None and lv.type in ("array_pattern", "object_pattern"):
                    elems.append(parse_destructuring_pattern(lv, filename, diagnostics, convert_expr_fn))
                else:
                    elems.append(None)
                if rv is not None:
                    defaults.append((idx, convert_expr_fn(rv)))
                expecting_item = False
            elif ch.type == "rest_pattern" and ch.named_children:
                rest_name = _node_text(ch.named_children[0])
                expecting_item = False
            else:
                elems.append(None)
                expecting_item = False
        return JSArrayPattern(elems, span, rest_name=rest_name, defaults=tuple(defaults))

    if node.type == "object_pattern":
        entries: list[JSObjectPatternEntry] = []
        rest_name = None
        for ch in node.named_children:
            if ch.type == "comment":
                continue
            if ch.type == "shorthand_property_identifier_pattern":
                nm = _node_text(ch)
                entries.append(JSObjectPatternEntry(nm, nm))
            elif ch.type == "pair_pattern":
                k_node = ch.child_by_field_name("key")
                v_node = ch.child_by_field_name("value")
                if k_node is None or v_node is None:
                    continue
                k_txt = _node_text(k_node).strip()
                if k_node.type == "string":
                    k_txt = _unquote_js_string(k_txt)
                if v_node.type == "assignment_pattern":
                    lv = v_node.child_by_field_name("left")
                    rv = v_node.child_by_field_name("right")
                    def_expr = convert_expr_fn(rv) if rv is not None else None
                    if lv is not None and lv.type in ("array_pattern", "object_pattern"):
                        nested = parse_destructuring_pattern(lv, filename, diagnostics, convert_expr_fn)
                        entries.append(JSObjectPatternEntry(k_txt, k_txt, default=def_expr, nested=nested))
                    else:
                        local_nm = _node_text(lv) if lv is not None else k_txt
                        entries.append(JSObjectPatternEntry(k_txt, local_nm, default=def_expr))
                elif v_node.type in ("array_pattern", "object_pattern"):
                    nested = parse_destructuring_pattern(v_node, filename, diagnostics, convert_expr_fn)
                    entries.append(JSObjectPatternEntry(k_txt, k_txt, nested=nested))
                else:
                    entries.append(JSObjectPatternEntry(k_txt, _node_text(v_node)))
            elif ch.type == "object_assignment_pattern":
                lv = ch.child_by_field_name("left")
                rv = ch.child_by_field_name("right")
                if lv is not None:
                    nm = _node_text(lv)
                    def_expr = convert_expr_fn(rv) if rv is not None else None
                    entries.append(JSObjectPatternEntry(nm, nm, default=def_expr))
            elif ch.type == "rest_pattern" and ch.named_children:
                rest_name = _node_text(ch.named_children[0])
        return JSObjectPattern(entries, rest_name, span)
    return None


def _parse_params(params_node, filename: str, diagnostics: list[Diagnostic]):
    names: list[str] = []
    patterns: list[tuple[int, JSArrayPattern | JSObjectPattern]] = []
    defaults: list[tuple[int, JSExpr]] = []
    variadic = False
    if params_node is None or params_node.type == "identifier":
        return ([_node_text(params_node)] if params_node is not None else []), (), (), False
    for child in params_node.named_children:
        if child.type == "comment":
            continue
        idx = len(names)
        pattern_node = child
        if child.type == "assignment_pattern":
            pattern_node = child.child_by_field_name("left")
            rhs = child.child_by_field_name("right")
            if rhs is not None:
                defaults.append((idx, _convert_expr(rhs, filename, diagnostics)))
        if pattern_node is None:
            continue
        if pattern_node.type == "identifier":
            names.append(_node_text(pattern_node))
        elif pattern_node.type in ("object_pattern", "array_pattern"):
            pat = parse_destructuring_pattern(
                pattern_node, filename, diagnostics, lambda n: _convert_expr(n, filename, diagnostics),
            )
            names.append(f"__param_{idx}")
            if pat is not None:
                patterns.append((idx, pat))
        elif pattern_node.type == "rest_pattern":
            variadic = True
            names.append(_node_text(pattern_node))
        else:
            sp = _span_of(child, filename)
            diagnostics.append(Diagnostic(
                "warning", f"unsupported parameter pattern '{_node_text(child)}'",
                source=sp.file, line=sp.line, column=sp.column,
            ))
    return names, tuple(patterns), tuple(defaults), variadic


def _parse_number(raw: str, span: SourceSpan) -> JSLiteral | JSUnsupportedExpr:
    cleaned = raw.replace("_", "").strip()
    try:
        if cleaned.startswith(("0x", "0X")):
            return JSLiteral(int(cleaned, 16), "int", span)
        if cleaned.startswith(("0b", "0B")):
            return JSLiteral(int(cleaned, 2), "int", span)
        if cleaned.startswith(("0o", "0O")):
            return JSLiteral(int(cleaned, 8), "int", span)
        if "." in cleaned or "e" in cleaned or "E" in cleaned:
            return JSLiteral(float(cleaned), "float", span)
        return JSLiteral(int(cleaned), "int", span)
    except ValueError:
        return JSUnsupportedExpr(raw, f"unsupported numeric literal '{raw}'", span)


def _convert_stmt_block(block_node, filename: str, diagnostics: list[Diagnostic]) -> list[JSStmt]:
    if block_node is None:
        return []
    if block_node.type != "statement_block":
        return _convert_stmt(block_node, filename, diagnostics)
    stmts: list[JSStmt] = []
    for child in block_node.named_children:
        if child.type == "comment":
            continue
        stmts.extend(_convert_stmt(child, filename, diagnostics))
    return stmts


def _effect_statements(expr: JSExpr) -> list[JSStmt]:
    """Normalize minified statement expressions before batching their effects."""
    if isinstance(expr, JSBinaryExpr):
        if expr.op == ",":
            return [*_effect_statements(expr.left), *_effect_statements(expr.right)]
        if expr.op in ("&&", "||"):
            body = _effect_statements(expr.right)
            then, otherwise = (body, []) if expr.op == "&&" else ([], body)
            return [JSIfStmt(expr.left, then, otherwise, expr.span)]
    if isinstance(expr, JSTernaryExpr):
        return [JSIfStmt(expr.test, _effect_statements(expr.consequent),
                         _effect_statements(expr.alternate), expr.span)]
    if isinstance(expr, JSUnaryExpr) and expr.op == "void":
        return _effect_statements(expr.arg)
    if isinstance(expr, (JSLiteral, JSIdent)):
        return []
    return [JSExprStmt(expr, expr.span)]


def normalize_handler_statements(stmts: list[JSStmt]) -> list[JSStmt]:
    """Expose effect expressions to ownership analysis and ordered handler lowering."""
    expanded = []
    for st in stmts:
        if isinstance(st, JSExprStmt):
            expanded.extend(_effect_statements(st.expr))
        elif isinstance(st, JSReturnStmt) and st.value is not None:
            expanded.extend(_effect_statements(st.value))
            expanded.append(JSReturnStmt(None, st.span))
        else:
            expanded.append(st)
    return expanded


def has_optional_chain(node) -> bool:
    # JavaScript and TypeScript grammars name the optional token differently.
    return any(child.type in ("optional_chain", "?.") for child in node.children)


def _convert_expr(node, filename: str, diagnostics: list[Diagnostic]) -> JSExpr:
    span = _span_of(node, filename)
    t = node.type

    if t == "ERROR" or node.is_missing:
        txt = _node_text(node)
        diagnostics.append(
            Diagnostic(
                level="warning",
                message=f"JavaScript syntax error near '{txt[:60]}'",
                source=span.file,
                line=span.line,
                column=span.column,
            )
        )
        return JSUnsupportedExpr(txt, "syntax error", span)

    if t == "parenthesized_expression":
        named = [c for c in node.named_children if c.type != "comment"]
        if len(named) == 1:
            inner = _convert_expr(named[0], filename, diagnostics)
            return replace(inner, chain_boundary=True) if isinstance(inner, (JSMemberExpr, JSCallExpr)) else inner
        return JSUnsupportedExpr(_node_text(node), "unsupported parenthesized expression", span)

    if t == "sequence_expression":
        items = [_convert_expr(ch, filename, diagnostics) for ch in node.named_children if ch.type != "comment"]
        if items:
            result = items[0]
            for item in items[1:]:
                result = JSBinaryExpr(",", result, item, span)
            return result

    if t == "identifier":
        return JSIdent(_node_text(node), span)
    if t == "number":
        return _parse_number(_node_text(node), span)
    if t == "string":
        return JSLiteral(_unquote_js_string(_node_text(node)), "string", span)
    if t == "true":
        return JSLiteral(True, "bool", span)
    if t == "false":
        return JSLiteral(False, "bool", span)
    if t == "null":
        return JSLiteral(None, "null", span)
    if t == "undefined":
        return JSLiteral(None, "undefined", span)

    if t == "template_string":
        parts: list[str | JSExpr] = []
        for child in node.children:
            if child.type in ("`", "comment"):
                continue
            if child.type == "string_fragment":
                parts.append(_node_text(child))
            elif child.type == "escape_sequence":
                parts.append(decode_js_escapes(_node_text(child)))
            elif child.type == "template_substitution":
                sub_named = [c for c in child.named_children if c.type != "comment"]
                if sub_named:
                    parts.append(_convert_expr(sub_named[0], filename, diagnostics))
        if not parts:
            return JSLiteral("", "string", span)
        if all(isinstance(p, str) for p in parts):
            return JSLiteral(combine_js_surrogates("".join(parts)), "string", span)
        return JSTemplateLiteral(parts, span)

    if t == "member_expression":
        obj = node.child_by_field_name("object")
        prop = node.child_by_field_name("property")
        if obj is not None and prop is not None:
            return JSMemberExpr(_convert_expr(obj, filename, diagnostics), _node_text(prop), False, span,
                                optional=has_optional_chain(node))
        return JSUnsupportedExpr(_node_text(node), "unsupported member expression", span)

    if t == "object":
        entries: list[tuple[str | None, JSExpr]] = []
        for child in node.named_children:
            if child.type == "comment":
                continue
            if child.type == "pair":
                key_node = child.child_by_field_name("key")
                val_node = child.child_by_field_name("value")
                if key_node is None or val_node is None:
                    return JSUnsupportedExpr(_node_text(child)[:80], "malformed object property", _span_of(child, filename))
                if key_node.type == "string":
                    key_str = _unquote_js_string(_node_text(key_node))
                elif key_node.type in ("property_identifier", "number"):
                    key_str = _node_text(key_node)
                else:
                    return JSUnsupportedExpr(_node_text(child)[:80], "computed object property key unsupported", _span_of(child, filename))
                entries.append((key_str, _convert_expr(val_node, filename, diagnostics)))
            elif child.type == "shorthand_property_identifier":
                name = _node_text(child)
                entries.append((name, JSIdent(name, _span_of(child, filename))))
            elif child.type == "spread_element" and child.named_children:
                arg_node = next((c for c in child.named_children if c.type != "comment"), None)
                if arg_node is None:
                    return JSUnsupportedExpr(_node_text(child)[:80], "malformed object spread", _span_of(child, filename))
                entries.append(
                    (
                        None,
                        JSSpreadElement(
                            _convert_expr(arg_node, filename, diagnostics),
                            _span_of(child, filename),
                        ),
                    )
                )
            else:
                return JSUnsupportedExpr(_node_text(child)[:80], f"unsupported object property '{child.type}'", _span_of(child, filename))
        return JSObjectLiteral(entries, span)

    if t == "array":
        elements: list[JSExpr] = []
        for child in node.named_children:
            if child.type == "comment":
                continue
            if child.type == "spread_element":
                arg_node = next((c for c in child.named_children if c.type != "comment"), None)
                if arg_node is None:
                    elements.append(JSUnsupportedExpr(_node_text(child)[:80], "malformed spread element", _span_of(child, filename)))
                else:
                    elements.append(
                        JSSpreadElement(
                            _convert_expr(arg_node, filename, diagnostics),
                            _span_of(child, filename),
                        )
                    )
            else:
                elements.append(_convert_expr(child, filename, diagnostics))
        return JSArrayLiteral(elements, span, sparse=has_array_holes(node))

    if t == "subscript_expression":
        obj = node.child_by_field_name("object")
        idx = node.child_by_field_name("index")
        if obj is not None and idx is not None:
            return JSMemberExpr(
                _convert_expr(obj, filename, diagnostics),
                _node_text(idx),
                True,
                span,
                index_expr=_convert_expr(idx, filename, diagnostics),
                optional=has_optional_chain(node),
            )
        return JSUnsupportedExpr(_node_text(node), "unsupported subscript expression", span)

    if t == "call_expression":
        fn = node.child_by_field_name("function")
        args_node = node.child_by_field_name("arguments")
        if fn is None or args_node is None:
            return JSUnsupportedExpr(_node_text(node), "malformed call expression", span)
        args: list[JSExpr] = []
        for arg in args_node.named_children:
            if arg.type == "comment":
                continue
            if arg.type == "spread_element":
                args.append(JSUnsupportedExpr(_node_text(arg), "spread argument unsupported", _span_of(arg, filename)))
            else:
                args.append(_convert_expr(arg, filename, diagnostics))
        return JSCallExpr(_convert_expr(fn, filename, diagnostics), args, span,
                          optional=has_optional_chain(node))

    if t == "unary_expression":
        op_node = node.child_by_field_name("operator")
        arg_node = node.child_by_field_name("argument")
        if op_node is not None and arg_node is not None:
            return JSUnaryExpr(_node_text(op_node), _convert_expr(arg_node, filename, diagnostics), span)

    if t == "update_expression":
        op_node = node.child_by_field_name("operator")
        arg_node = node.child_by_field_name("argument")
        if op_node is not None and arg_node is not None:
            op_txt = _node_text(op_node)
            prefix = node.children[0].type in ("++", "--")
            if op_txt in ("++", "--"):
                return JSUpdateExpr(op_txt, _convert_expr(arg_node, filename, diagnostics), prefix, span)

    if t == "binary_expression":
        left = node.child_by_field_name("left")
        op_node = node.child_by_field_name("operator")
        right = node.child_by_field_name("right")
        if left is not None and op_node is not None and right is not None:
            return JSBinaryExpr(
                _node_text(op_node),
                _convert_expr(left, filename, diagnostics),
                _convert_expr(right, filename, diagnostics),
                span,
            )

    if t in ("assignment_expression", "augmented_assignment_expression"):
        left = node.child_by_field_name("left")
        op_node = node.child_by_field_name("operator")
        right = node.child_by_field_name("right")
        op_txt = _node_text(op_node) if op_node is not None else "="
        if left is not None and right is not None and op_txt in ("=", "+=", "-=", "*=", "/="):
            return JSAssignExpr(
                op_txt,
                _convert_expr(left, filename, diagnostics),
                _convert_expr(right, filename, diagnostics),
                span,
            )
        return JSUnsupportedExpr(_node_text(node), f"unsupported assignment operator '{op_txt}'", span)

    if t == "ternary_expression":
        cond = node.child_by_field_name("condition")
        cons = node.child_by_field_name("consequence")
        alt = node.child_by_field_name("alternative")
        if cond is not None and cons is not None and alt is not None:
            return JSTernaryExpr(
                _convert_expr(cond, filename, diagnostics),
                _convert_expr(cons, filename, diagnostics),
                _convert_expr(alt, filename, diagnostics),
                span,
            )

    if t == "arrow_function":
        raw_text = _node_text(node).lstrip()
        if any(child.type == "async" for child in node.children):
            return JSUnsupportedExpr(_node_text(node)[:80], "async arrow function unsupported", span)
        params_node = node.child_by_field_name("parameters") or node.child_by_field_name("parameter")
        body_node = node.child_by_field_name("body")
        params, param_patterns, defaults, variadic = _parse_params(params_node, filename, diagnostics)
        if body_node is not None and body_node.type == "statement_block":
            body: JSExpr | list[JSStmt] = _convert_stmt_block(body_node, filename, diagnostics)
        elif body_node is not None:
            body = _convert_expr(body_node, filename, diagnostics)
        else:
            body = []
        return JSArrowFunc(params, body, span, param_patterns=param_patterns, param_defaults=defaults, variadic=variadic)

    if t == "function_expression":
        raw_text = _node_text(node).lstrip()
        if any(child.type == "async" for child in node.children):
            return JSUnsupportedExpr(_node_text(node)[:80], "async function unsupported", span)
        params_node = node.child_by_field_name("parameters")
        body_node = node.child_by_field_name("body")
        params, param_patterns, defaults, variadic = _parse_params(params_node, filename, diagnostics)
        body_stmts = _convert_stmt_block(body_node, filename, diagnostics)
        return JSArrowFunc(params, body_stmts, span, param_patterns=param_patterns, param_defaults=defaults, variadic=variadic)

    if t == "await_expression":
        return JSUnsupportedExpr(_node_text(node)[:80], "await/async is not supported in standalone Slint", span)
    if t == "new_expression":
        ctor = node.child_by_field_name("constructor")
        args_node = node.child_by_field_name("arguments")
        if ctor is None:
            return JSUnsupportedExpr(_node_text(node)[:80], "malformed new expression", span)
        args: list[JSExpr] = []
        if args_node is not None:
            for arg in args_node.named_children:
                if arg.type == "comment":
                    continue
                if arg.type == "spread_element":
                    args.append(JSUnsupportedExpr(_node_text(arg), "spread argument unsupported", _span_of(arg, filename)))
                else:
                    args.append(_convert_expr(arg, filename, diagnostics))
        return JSNewExpr(_convert_expr(ctor, filename, diagnostics), args, span)
    if t == "regex":
        return JSUnsupportedExpr(_node_text(node), "regular expression literal requires a supported native operation", span)

    return JSUnsupportedExpr(_node_text(node)[:80], f"unsupported JavaScript expression '{t}'", span)


def _convert_stmt(node, filename: str, diagnostics: list[Diagnostic]) -> list[JSStmt]:
    span = _span_of(node, filename)
    t = node.type

    if t in ("comment", "empty_statement"):
        return []

    if t == "ERROR" or node.is_missing:
        txt = _node_text(node)
        diagnostics.append(
            Diagnostic(
                level="warning",
                message=f"JavaScript syntax error near '{txt[:60]}'",
                source=span.file,
                line=span.line,
                column=span.column,
            )
        )
        return [JSUnsupportedStmt(txt[:80], "syntax error", span)]

    if t in ("lexical_declaration", "variable_declaration"):
        kind_tok = node.children[0].type if node.children else "let"
        kind: Literal["let", "const", "var"] = (
            kind_tok if kind_tok in ("let", "const", "var") else "let"
        )
        out: list[JSStmt] = []
        for child in node.named_children:
            if child.type != "variable_declarator":
                continue
            name_node = child.child_by_field_name("name")
            val_node = child.child_by_field_name("value")
            if name_node is not None and name_node.type in ("array_pattern", "object_pattern") and val_node is not None:
                pat = parse_destructuring_pattern(
                    name_node,
                    filename,
                    diagnostics,
                    lambda n: _convert_expr(n, filename, diagnostics),
                )
                if pat is not None:
                    out.append(
                        JSDestructVarDecl(
                            kind,
                            pat,
                            _convert_expr(val_node, filename, diagnostics),
                            _span_of(child, filename),
                        )
                    )
                    continue
            if name_node is None or name_node.type != "identifier":
                out.append(
                    JSUnsupportedStmt(
                        _node_text(child)[:80],
                        "destructuring variable declaration is not supported",
                        _span_of(child, filename),
                    )
                )
                continue
            init_expr = (
                _convert_expr(val_node, filename, diagnostics)
                if val_node is not None
                else None
            )
            out.append(JSVarDecl(kind, _node_text(name_node), init_expr, _span_of(child, filename)))
        return out

    if t == "function_declaration":
        raw_text = _node_text(node).lstrip()
        if any(child.type == "async" for child in node.children):
            return [JSUnsupportedStmt(raw_text[:80], "async function declaration is not supported", span)]
        name_node = node.child_by_field_name("name")
        params_node = node.child_by_field_name("parameters")
        body_node = node.child_by_field_name("body")
        if name_node is None:
            return [JSUnsupportedStmt(_node_text(node)[:80], "anonymous function declaration unsupported", span)]
        params, param_patterns, defaults, variadic = _parse_params(params_node, filename, diagnostics)
        return [
            JSFuncDecl(
                _node_text(name_node),
                params,
                _convert_stmt_block(body_node, filename, diagnostics),
                span,
                param_patterns=param_patterns,
                param_defaults=defaults,
                variadic=variadic,
            )
        ]

    if t == "expression_statement":
        named = [c for c in node.named_children if c.type != "comment"]
        if not named:
            return []
        return [JSExprStmt(_convert_expr(named[0], filename, diagnostics), span)]

    if t == "if_statement":
        cond = node.child_by_field_name("condition")
        cons = node.child_by_field_name("consequence")
        alt = node.child_by_field_name("alternative")
        if cond is None or cons is None:
            return [JSUnsupportedStmt(_node_text(node)[:80], "malformed if statement", span)]
        alt_stmts: list[JSStmt] = []
        if alt is not None:
            # tree-sitter wraps `else` inside an `else_clause` node.
            if alt.type == "else_clause":
                inner = [c for c in alt.named_children if c.type != "comment"]
                if inner:
                    alt_stmts = _convert_stmt_block(inner[0], filename, diagnostics)
            else:
                alt_stmts = _convert_stmt_block(alt, filename, diagnostics)
        return [
            JSIfStmt(
                _convert_expr(cond, filename, diagnostics),
                _convert_stmt_block(cons, filename, diagnostics),
                alt_stmts,
                span,
            )
        ]

    if t == "switch_statement":
        val = node.child_by_field_name("value")
        body = node.child_by_field_name("body")
        if val is None or body is None:
            return [JSUnsupportedStmt(_node_text(node)[:80], "malformed switch statement", span)]
        cases: list[JSSwitchCase] = []
        for child in body.named_children:
            if child.type == "comment":
                continue
            if child.type == "switch_case":
                test_node = child.child_by_field_name("value")
                if test_node is None:
                    return [JSUnsupportedStmt(_node_text(child)[:80], "malformed switch case", span)]
                case_body: list[JSStmt] = []
                for stmt_node in child.children_by_field_name("body"):
                    if stmt_node.type != "comment":
                        case_body.extend(_convert_stmt(stmt_node, filename, diagnostics))
                cases.append(JSSwitchCase(_convert_expr(test_node, filename, diagnostics), case_body))
            elif child.type == "switch_default":
                case_body = []
                for stmt_node in child.children_by_field_name("body"):
                    if stmt_node.type != "comment":
                        case_body.extend(_convert_stmt(stmt_node, filename, diagnostics))
                cases.append(JSSwitchCase(None, case_body))
            else:
                return [JSUnsupportedStmt(_node_text(child)[:80], f"unsupported switch clause '{child.type}'", span)]
        return [JSSwitchStmt(_convert_expr(val, filename, diagnostics), cases, span)]

    if t == "break_statement":
        if node.child_by_field_name("label") is not None:
            return [JSUnsupportedStmt(_node_text(node)[:80], "labeled break is not supported", span)]
        return [JSBreakStmt(span)]

    if t == "return_statement":
        named = [c for c in node.named_children if c.type != "comment"]
        val = _convert_expr(named[0], filename, diagnostics) if named else None
        return [JSReturnStmt(val, span)]

    if t == "statement_block":
        return _convert_stmt_block(node, filename, diagnostics)

    if t == "try_statement":
        body_node = node.child_by_field_name("body")
        handler_node = node.child_by_field_name("handler")
        finalizer_node = node.child_by_field_name("finalizer")
        if body_node is None:
            return [JSUnsupportedStmt(_node_text(node)[:80], "malformed try statement", span)]
        try_body = _convert_stmt_block(body_node, filename, diagnostics)
        catch_param: str | None = None
        catch_body: list[JSStmt] | None = None
        if handler_node is not None:
            param_node = handler_node.child_by_field_name("parameter")
            if param_node is not None:
                if param_node.type == "identifier":
                    catch_param = _node_text(param_node)
                else:
                    return [JSUnsupportedStmt(_node_text(handler_node)[:80], "destructured catch parameter is not supported", _span_of(handler_node, filename))]
            cb_node = handler_node.child_by_field_name("body")
            catch_body = _convert_stmt_block(cb_node, filename, diagnostics) if cb_node is not None else []
        finally_body: list[JSStmt] | None = None
        if finalizer_node is not None:
            fb_node = finalizer_node.child_by_field_name("body")
            finally_body = _convert_stmt_block(fb_node, filename, diagnostics) if fb_node is not None else []
        return [JSTryStmt(try_body, catch_param, catch_body, finally_body, span)]

    if t == "for_in_statement":
        # tree-sitter uses `for_in_statement` for both `for..in` and `for..of`; check operator token.
        is_for_of = any(c.type == "of" for c in node.children)
        left = node.child_by_field_name("left")
        right = node.child_by_field_name("right")
        body = node.child_by_field_name("body")
        if is_for_of and left is not None and right is not None and body is not None:
            var_name = _node_text(left).strip()
            if left.type == "identifier" or var_name:
                return [
                    JSForOfStmt(
                        var_name,
                        _convert_expr(right, filename, diagnostics),
                        _convert_stmt_block(body, filename, diagnostics),
                        span,
                        for_of_binding(node, left),
                    )
                ]
        return [JSUnsupportedStmt(_node_text(node)[:80], "for..in loop is not supported", span)]

    if t == "import_statement":
        src_node = node.child_by_field_name("source")
        if src_node is None:
            return [JSUnsupportedStmt(_node_text(node)[:80], "malformed import statement", span)]
        source_str = _unquote_js_string(_node_text(src_node))
        default_local: str | None = None
        specifiers: list[tuple[str, str]] = []
        clause = next((c for c in node.named_children if c.type == "import_clause"), None)
        if clause is not None:
            for c in clause.named_children:
                if c.type == "identifier":
                    default_local = _node_text(c)
                elif c.type == "named_imports":
                    for spec in c.named_children:
                        if spec.type != "import_specifier":
                            continue
                        orig = spec.child_by_field_name("name")
                        alias = spec.child_by_field_name("alias")
                        if orig is not None:
                            orig_name = _node_text(orig)
                            local_name = _node_text(alias) if alias is not None else orig_name
                            specifiers.append((orig_name, local_name))
                elif c.type == "namespace_import":
                    ident = next((n for n in c.named_children if n.type == "identifier"), None)
                    if ident is not None:
                        specifiers.append(("*", _node_text(ident)))
        return [JSImportDecl(specifiers, default_local, source_str, span)]

    if t == "export_statement":
        is_default = any(c.type == "default" for c in node.children)
        decl_node = node.child_by_field_name("declaration")
        val_node = node.child_by_field_name("value")
        clause = next((c for c in node.named_children if c.type == "export_clause"), None)
        src_node = node.child_by_field_name("source")
        source = _unquote_js_string(_node_text(src_node)) if src_node is not None else None
        named_exports: list[tuple[str, str]] = []
        if clause is not None:
            for spec in clause.named_children:
                if spec.type != "export_specifier":
                    continue
                orig = spec.child_by_field_name("name")
                alias = spec.child_by_field_name("alias")
                if orig is not None:
                    orig_name = _node_text(orig)
                    exp_name = _node_text(alias) if alias is not None else orig_name
                    named_exports.append((orig_name, exp_name))
            return [JSExportDecl(None, False, named_exports, span, source=source)]
        if source is not None and any(c.type == "*" for c in node.children):
            return [JSExportDecl(None, False, span=span, source=source, export_all=True)]
        if decl_node is not None:
            decls = _convert_stmt(decl_node, filename, diagnostics)
            return [JSExportDecl(d, is_default, [], span) for d in decls]
        if val_node is not None:
            return [JSExportDecl(_convert_expr(val_node, filename, diagnostics), is_default, [], span)]
        return [JSUnsupportedStmt(_node_text(node)[:80], "unsupported export statement", span)]

    return [JSUnsupportedStmt(_node_text(node)[:80], f"unsupported JavaScript statement '{t}'", span)]


def parse_javascript(source: str, filename: str = "<inline>") -> tuple[JSProgram, list[Diagnostic]]:
    """Parse vanilla JavaScript source into an internal AST with structured diagnostics."""
    parser = _load_ts_parser()
    tree = parser.parse(source.encode("utf-8"))
    diagnostics: list[Diagnostic] = []
    stmts: list[JSStmt] = []
    for child in tree.root_node.named_children:
        stmts.extend(_convert_stmt(child, filename, diagnostics))
    return JSProgram(filename=filename, body=stmts), diagnostics
