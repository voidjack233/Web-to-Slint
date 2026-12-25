from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from ..ir import Diagnostic


@dataclass(frozen=True)
class SourceSpan:
    """1-based source location for diagnostics."""

    file: str
    line: int
    column: int

    def format(self) -> str:
        return f"{self.file}:{self.line}:{self.column}"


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


@dataclass(frozen=True)
class JSObjectLiteral:
    entries: list[tuple[str, JSExpr]]
    span: SourceSpan


@dataclass(frozen=True)
class JSArrayLiteral:
    elements: list[JSExpr]
    span: SourceSpan


@dataclass(frozen=True)
class JSCallExpr:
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
class JSTemplateLiteral:
    parts: list[str | JSExpr]
    span: SourceSpan


@dataclass(frozen=True)
class JSArrowFunc:
    params: list[str]
    body: JSExpr | list[JSStmt]
    span: SourceSpan


@dataclass(frozen=True)
class JSUnsupportedExpr:
    source: str
    reason: str
    span: SourceSpan


JSExpr = (
    JSLiteral
    | JSIdent
    | JSMemberExpr
    | JSObjectLiteral
    | JSArrayLiteral
    | JSCallExpr
    | JSUnaryExpr
    | JSUpdateExpr
    | JSBinaryExpr
    | JSAssignExpr
    | JSTernaryExpr
    | JSTemplateLiteral
    | JSArrowFunc
    | JSUnsupportedExpr
)


@dataclass(frozen=True)
class JSArrayPattern:
    elements: list[str | None]
    span: SourceSpan


@dataclass(frozen=True)
class JSObjectPatternEntry:
    key: str
    local_name: str
    default: JSExpr | None = None


@dataclass(frozen=True)
class JSObjectPattern:
    entries: list[JSObjectPatternEntry]
    rest_name: str | None
    span: SourceSpan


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


@dataclass(frozen=True)
class JSFuncDecl:
    name: str
    params: list[str]
    body: list[JSStmt]
    span: SourceSpan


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
class JSReturnStmt:
    value: JSExpr | None
    span: SourceSpan


@dataclass(frozen=True)
class JSForOfStmt:
    var_name: str
    iterable: JSExpr
    body: list[JSStmt]
    span: SourceSpan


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
    | JSReturnStmt
    | JSForOfStmt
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


def _span_of(node, filename: str) -> SourceSpan:
    row, col = node.start_point
    return SourceSpan(file=filename, line=row + 1, column=col + 1)


def _node_text(node) -> str:
    return node.text.decode("utf-8", errors="replace")


def _unquote_js_string(raw: str) -> str:
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
        inner = raw[1:-1]
    else:
        inner = raw
    out: list[str] = []
    i = 0
    n = len(inner)
    esc = {"n": "\n", "r": "\r", "t": "\t", "\\": "\\", "'": "'", '"': '"', "`": "`", "0": "\0"}
    while i < n:
        ch = inner[i]
        if ch == "\\" and i + 1 < n:
            nxt = inner[i + 1]
            out.append(esc.get(nxt, nxt))
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _parse_params(params_node, filename: str, diagnostics: list[Diagnostic]) -> list[str]:
    names: list[str] = []
    if params_node is None:
        return names
    if params_node.type == "identifier":
        return [_node_text(params_node)]
    for child in params_node.named_children:
        if child.type == "identifier":
            names.append(_node_text(child))
        elif child.type == "assignment_pattern":
            left = child.child_by_field_name("left")
            if left is not None and left.type == "identifier":
                names.append(_node_text(left))
                sp = _span_of(child, filename)
                diagnostics.append(
                    Diagnostic(
                        level="warning",
                        message=f"default parameter value on '{_node_text(left)}' is not supported",
                        source=sp.file,
                        line=sp.line,
                        column=sp.column,
                    )
                )
        elif child.type in ("object_pattern", "array_pattern"):
            sp = _span_of(child, filename)
            raw_pat = _node_text(child).replace("\n", " ").strip()
            if len(raw_pat) > 48:
                raw_pat = raw_pat[:45] + "..."
            diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=f"destructured parameter pattern '{raw_pat}' is not supported",
                    source=sp.file,
                    line=sp.line,
                    column=sp.column,
                )
            )
            names.append(f"__destructured_{len(names)}")
        else:
            sp = _span_of(child, filename)
            diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=f"unsupported parameter pattern '{_node_text(child)}'",
                    source=sp.file,
                    line=sp.line,
                    column=sp.column,
                )
            )
    return names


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
            return _convert_expr(named[0], filename, diagnostics)
        return JSUnsupportedExpr(_node_text(node), "unsupported parenthesized expression", span)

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
                parts.append(_unquote_js_string(_node_text(child)))
            elif child.type == "escape_sequence":
                parts.append(_unquote_js_string(_node_text(child)))
            elif child.type == "template_substitution":
                sub_named = [c for c in child.named_children if c.type != "comment"]
                if sub_named:
                    parts.append(_convert_expr(sub_named[0], filename, diagnostics))
        if not parts:
            return JSLiteral("", "string", span)
        if all(isinstance(p, str) for p in parts):
            return JSLiteral("".join(parts), "string", span)
        return JSTemplateLiteral(parts, span)

    if t == "member_expression":
        obj = node.child_by_field_name("object")
        prop = node.child_by_field_name("property")
        if obj is not None and prop is not None:
            return JSMemberExpr(_convert_expr(obj, filename, diagnostics), _node_text(prop), False, span)
        return JSUnsupportedExpr(_node_text(node), "unsupported member expression", span)

    if t == "object":
        entries: list[tuple[str, JSExpr]] = []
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
            else:
                return JSUnsupportedExpr(_node_text(child)[:80], f"unsupported object property '{child.type}'", _span_of(child, filename))
        return JSObjectLiteral(entries, span)

    if t == "array":
        elements: list[JSExpr] = []
        for child in node.named_children:
            if child.type == "comment":
                continue
            if child.type == "spread_element":
                elements.append(JSUnsupportedExpr(_node_text(child)[:80], "spread element unsupported", _span_of(child, filename)))
            else:
                elements.append(_convert_expr(child, filename, diagnostics))
        return JSArrayLiteral(elements, span)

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
        return JSCallExpr(_convert_expr(fn, filename, diagnostics), args, span)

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
        if raw_text.startswith("async "):
            return JSUnsupportedExpr(_node_text(node)[:80], "async arrow function unsupported", span)
        params_node = node.child_by_field_name("parameters") or node.child_by_field_name("parameter")
        body_node = node.child_by_field_name("body")
        params = _parse_params(params_node, filename, diagnostics)
        if body_node is not None and body_node.type == "statement_block":
            body: JSExpr | list[JSStmt] = _convert_stmt_block(body_node, filename, diagnostics)
        elif body_node is not None:
            body = _convert_expr(body_node, filename, diagnostics)
        else:
            body = []
        return JSArrowFunc(params, body, span)

    if t == "function_expression":
        raw_text = _node_text(node).lstrip()
        if raw_text.startswith("async "):
            return JSUnsupportedExpr(_node_text(node)[:80], "async function unsupported", span)
        params_node = node.child_by_field_name("parameters")
        body_node = node.child_by_field_name("body")
        params = _parse_params(params_node, filename, diagnostics)
        body_stmts = _convert_stmt_block(body_node, filename, diagnostics)
        return JSArrowFunc(params, body_stmts, span)

    if t == "await_expression":
        return JSUnsupportedExpr(_node_text(node)[:80], "await/async is not supported in standalone Slint", span)
    if t == "new_expression":
        return JSUnsupportedExpr(_node_text(node)[:80], "new expression is not supported", span)
    if t == "regex":
        return JSUnsupportedExpr(_node_text(node)[:80], "regular expression literals are not supported", span)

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
        if raw_text.startswith("async "):
            return [JSUnsupportedStmt(raw_text[:80], "async function declaration is not supported", span)]
        name_node = node.child_by_field_name("name")
        params_node = node.child_by_field_name("parameters")
        body_node = node.child_by_field_name("body")
        if name_node is None:
            return [JSUnsupportedStmt(_node_text(node)[:80], "anonymous function declaration unsupported", span)]
        return [
            JSFuncDecl(
                _node_text(name_node),
                _parse_params(params_node, filename, diagnostics),
                _convert_stmt_block(body_node, filename, diagnostics),
                span,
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

    if t == "return_statement":
        named = [c for c in node.named_children if c.type != "comment"]
        val = _convert_expr(named[0], filename, diagnostics) if named else None
        return [JSReturnStmt(val, span)]

    if t == "statement_block":
        return _convert_stmt_block(node, filename, diagnostics)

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
                    return [JSUnsupportedStmt(_node_text(node)[:80], "namespace import (* as) is not supported", span)]
        return [JSImportDecl(specifiers, default_local, source_str, span)]

    if t == "export_statement":
        is_default = any(c.type == "default" for c in node.children)
        decl_node = node.child_by_field_name("declaration")
        val_node = node.child_by_field_name("value")
        clause = next((c for c in node.named_children if c.type == "export_clause"), None)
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
            return [JSExportDecl(None, False, named_exports, span)]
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
