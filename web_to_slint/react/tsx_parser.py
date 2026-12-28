from __future__ import annotations

import re

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup

from ..assets import is_remote_url, resolve_web_asset
from ..ir import Diagnostic, IRStruct, IRStructField, IRType
from ..javascript.module_scope import ModuleScope
from ..javascript.script_ast import (
    JSArrayLiteral,
    JSArrayPattern,
    JSArrowFunc,
    JSAssignExpr,
    JSBinaryExpr,
    JSBreakStmt,
    JSCallExpr,
    JSDestructVarDecl,
    JSExportDecl,
    JSExpr,
    JSExprStmt,
    JSForOfStmt,
    JSFuncDecl,
    JSIdent,
    JSIfStmt,
    JSImportDecl,
    JSLiteral,
    JSMemberExpr,
    JSNewExpr,
    JSObjectLiteral,
    JSObjectPattern,
    JSObjectPatternEntry,
    JSReturnStmt,
    JSSpreadElement,
    JSStmt,
    JSSwitchCase,
    JSSwitchStmt,
    JSTemplateLiteral,
    JSTernaryExpr,
    JSTryStmt,
    JSUnaryExpr,
    JSUnsupportedExpr,
    JSUnsupportedStmt,
    JSUpdateExpr,
    JSVarDecl,
    SourceSpan,
    _node_text,
    _parse_number,
    _span_of,
    has_array_holes,
    has_optional_chain,
    combine_js_surrogates,
    decode_js_escapes,
    _unquote_js_string,
    parse_destructuring_pattern,
)
from .memo_model import contains_return, memo_calls, statement_names
from .react_ast import (
    ReactAppModel,
    ReactChild,
    ReactComponentDef,
    ReactElementNode,
    ReactExpr,
    ReactExprChild,
    ReactFragmentNode,
    ReactPropParam,
    ReactReturnBranch,
    ReactReducerHook,
    ReactStateHook,
    ReactTextNode,
)

_ASSET_EXTS = frozenset(
    {".png", ".jpg", ".jpeg", ".svg", ".webp", ".gif", ".avif", ".bmp", ".ico"}
)
_CSS_EXTS = frozenset({".css"})
_JS_TS_EXTS = (".tsx", ".ts", ".jsx", ".js", ".mjs")
_REACT_HOOK_PREFIX = "use"
_BUILTIN_WRAPPERS = frozenset({"StrictMode", "React.StrictMode"})
_FRAGMENT_TAGS = frozenset({"Fragment", "React.Fragment"})


# ---------------------------------------------------------------------------
# Lazy Tree-sitter loaders (isolate tree-sitter-typescript as optional)
# ---------------------------------------------------------------------------


def _load_parser_for_suffix(suffix: str):
    low = suffix.lower()
    if low in (".ts", ".tsx"):
        try:
            import tree_sitter_typescript as tsts
            from tree_sitter import Language, Parser
        except ImportError as exc:
            raise RuntimeError(
                "TypeScript/TSX translation requires 'tree-sitter' and 'tree-sitter-typescript'. "
                "Install with: pip install 'web-to-slint[react]'"
            ) from exc
        lang_fn = tsts.language_tsx if low == ".tsx" else tsts.language_typescript
        return Parser(Language(lang_fn()))
    try:
        import tree_sitter_javascript as tsjs
        from tree_sitter import Language, Parser
    except ImportError as exc:
        raise RuntimeError(
            "React JSX translation requires 'tree-sitter' and 'tree-sitter-javascript'. "
            "Install with: pip install 'web-to-slint[javascript]'"
        ) from exc
    return Parser(Language(tsjs.language()))


# ---------------------------------------------------------------------------
# React JSX text whitespace collapsing (matches React / Babel JSX semantics)
# ---------------------------------------------------------------------------


def collapse_jsx_text(raw: str) -> str:
    """Collapse JSX text newlines and indentation following React's JSX rules."""
    if "\n" not in raw and "\r" not in raw:
        return raw
    lines = raw.splitlines()
    last_non_empty = -1
    for i, ln in enumerate(lines):
        if ln.strip():
            last_non_empty = i
    if last_non_empty == -1:
        return ""
    out_parts: list[str] = []
    for i, ln in enumerate(lines):
        is_first = i == 0
        is_last = i == len(lines) - 1
        trimmed = ln if is_first else ln.lstrip(" \t")
        trimmed = trimmed if is_last else trimmed.rstrip(" \t")
        if trimmed:
            if not is_first:
                # Replace leading indentation on subsequent lines (already stripped)
                pass
            out_parts.append(trimmed)
    if not out_parts:
        return ""
    joined = " ".join(out_parts)
    # Trim leading/trailing pure-whitespace newlines if original first/last lines were blank
    if not lines[0].strip():
        joined = joined.lstrip()
    if not lines[-1].strip():
        joined = joined.rstrip()
    return joined


# ---------------------------------------------------------------------------
# TypeScript type annotation parsing
# ---------------------------------------------------------------------------


def _parse_ts_type_node(
    node: Any,
    type_aliases: dict[str, dict[str, IRType]],
    cb_aliases: dict[str, dict[str, tuple[list[IRType], IRType | None]]],
    *,
    inline_counter: list[int] | None = None,
    type_value_aliases: dict[str, IRType] | None = None,
) -> tuple[IRType, tuple[list[IRType], IRType | None] | None]:
    """Convert a Tree-sitter TS type node into (IRType, optional callback signature)."""
    if node is None:
        return IRType.unknown(), None
    t = node.type
    if t == "type_annotation":
        named = [c for c in node.named_children if c.type != "comment"]
        if named:
            return _parse_ts_type_node(
                named[0],
                type_aliases,
                cb_aliases,
                inline_counter=inline_counter,
                type_value_aliases=type_value_aliases,
            )
        return IRType.unknown(), None
    if t == "predefined_type":
        txt = _node_text(node).strip()
        if txt == "string":
            return IRType.string(), None
        if txt == "number":
            return IRType.float(), None
        if txt == "boolean":
            return IRType.bool(), None
        if txt == "void":
            return IRType.void(), None
        if txt == "undefined":
            return IRType("undefined"), None
        return IRType.unknown(), None
    if t == "literal_type" and node.named_children:
        kind = node.named_children[0].type
        return {
            "string": IRType.string(), "number": IRType.float(),
            "true": IRType.bool(), "false": IRType.bool(),
            "null": IRType("null"), "undefined": IRType("undefined"),
        }.get(kind, IRType.unknown()), None
    if t == "type_identifier":
        name = _node_text(node).strip()
        if type_value_aliases is not None and name in type_value_aliases:
            resolved = type_value_aliases[name]
            callback = cb_aliases.get(name, {}).get("#call") if resolved.kind == "void" else None
            return resolved, callback
        if name in type_aliases:
            return IRType.struct_ref(name), None
        return IRType.unknown(), None
    if t == "object_type":
        if inline_counter is None:
            inline_counter = [0]
        inline_counter[0] += 1
        synth_name = f"InlineStruct{inline_counter[0]}"
        while synth_name in type_aliases:
            inline_counter[0] += 1
            synth_name = f"InlineStruct{inline_counter[0]}"
        f_hints, c_hints = _extract_object_type_members(
            node,
            type_aliases,
            cb_aliases,
            inline_counter=inline_counter,
            type_value_aliases=type_value_aliases,
        )
        type_aliases[synth_name] = f_hints
        cb_aliases[synth_name] = c_hints
        return IRType.struct_ref(synth_name), None
    if t == "array_type":
        elem = node.named_children[0] if node.named_children else None
        elem_t, _ = _parse_ts_type_node(
            elem,
            type_aliases,
            cb_aliases,
            inline_counter=inline_counter,
            type_value_aliases=type_value_aliases,
        )
        return IRType.list_of(elem_t), None
    if t == "generic_type":
        name_node = node.child_by_field_name("name")
        args_node = node.child_by_field_name("type_arguments")
        gname = _node_text(name_node).strip() if name_node is not None else ""
        if gname in ("Array", "ReadonlyArray", "Partial") and args_node is not None and args_node.named_children:
            elem_t, _ = _parse_ts_type_node(
                args_node.named_children[0],
                type_aliases,
                cb_aliases,
                inline_counter=inline_counter,
                type_value_aliases=type_value_aliases,
            )
            if gname != "Partial":
                return IRType.list_of(elem_t), None
            if elem_t.struct_name in type_aliases:
                name = f"#Partial_{elem_t.struct_name}"
                type_aliases.setdefault(name, {
                    k: IRType.nullable(ft, "undefined") for k, ft in type_aliases[elem_t.struct_name].items()
                })
                return IRType.struct_ref(name), None
        return IRType.unknown(), None
    if t == "function_type":
        params_node = node.child_by_field_name("parameters")
        ret_node = node.child_by_field_name("return_type")
        p_types: list[IRType] = []
        if params_node is not None:
            for p in params_node.named_children:
                if p.type in ("required_parameter", "optional_parameter"):
                    pattern = p.child_by_field_name("pattern")
                    if pattern is not None and pattern.type == "rest_pattern":
                        p_types.append(IRType.void())
                        continue
                    ann = p.child_by_field_name("type")
                    pt, _ = _parse_ts_type_node(
                        ann,
                        type_aliases,
                        cb_aliases,
                        inline_counter=inline_counter,
                        type_value_aliases=type_value_aliases,
                    )
                    p_types.append(IRType.nullable(pt, "undefined") if p.type == "optional_parameter" else pt)
        ret_t, _ = _parse_ts_type_node(
            ret_node,
            type_aliases,
            cb_aliases,
            inline_counter=inline_counter,
            type_value_aliases=type_value_aliases,
        )
        return IRType.void(), (p_types, ret_t if ret_t.kind != "void" else None)
    if t == "union_type":
        members = [c for c in node.named_children if c.type != "comment"]
        payloads: list[IRType] = []
        absence: set[str] = set()
        callback = None
        for m in members:
            txt = _node_text(m).strip()
            if txt in ("null", "undefined"):
                absence.add(txt)
                continue
            member, cb = _parse_ts_type_node(
                m, type_aliases, cb_aliases, inline_counter=inline_counter,
                type_value_aliases=type_value_aliases,
            )
            if member.kind == "nullable" and member.element_type is not None:
                absence.update(member.absence)
                member = member.element_type
            payloads.append(member)
            callback = cb or callback
        if payloads and all(p == payloads[0] for p in payloads):
            payload = payloads[0]
            return (IRType.nullable(payload, *absence) if absence and callback is None else payload), callback
        return IRType.unknown(), None
    if t == "parenthesized_type" and node.named_children:
        return _parse_ts_type_node(
            node.named_children[0],
            type_aliases,
            cb_aliases,
            inline_counter=inline_counter,
            type_value_aliases=type_value_aliases,
        )
    return IRType.unknown(), None


def _extract_object_type_members(
    obj_type_node: Any,
    type_aliases: dict[str, dict[str, IRType]],
    cb_aliases: dict[str, dict[str, tuple[list[IRType], IRType | None]]],
    *,
    inline_counter: list[int] | None = None,
    type_value_aliases: dict[str, IRType] | None = None,
) -> tuple[dict[str, IRType], dict[str, tuple[list[IRType], IRType | None]]]:
    fields: dict[str, IRType] = {}
    callbacks: dict[str, tuple[list[IRType], IRType | None]] = {}
    for ch in obj_type_node.named_children:
        if ch.type not in ("property_signature", "method_signature"):
            continue
        name_node = ch.child_by_field_name("name")
        type_node = ch.child_by_field_name("type")
        if name_node is None:
            continue
        prop_name = _node_text(name_node).strip()
        if ch.type == "method_signature":
            params_node = ch.child_by_field_name("parameters")
            p_types: list[IRType] = []
            if params_node is not None:
                for p in params_node.named_children:
                    pattern = p.child_by_field_name("pattern")
                    if pattern is not None and pattern.type == "rest_pattern":
                        p_types.append(IRType.void())
                        continue
                    ann = p.child_by_field_name("type")
                    pt, _ = _parse_ts_type_node(
                        ann,
                        type_aliases,
                        cb_aliases,
                        inline_counter=inline_counter,
                        type_value_aliases=type_value_aliases,
                    )
                    p_types.append(IRType.nullable(pt, "undefined") if p.type == "optional_parameter" else pt)
            ret_t, _ = _parse_ts_type_node(
                type_node,
                type_aliases,
                cb_aliases,
                inline_counter=inline_counter,
                type_value_aliases=type_value_aliases,
            )
            callbacks[prop_name] = (p_types, ret_t if ret_t.kind != "void" else None)
            fields[prop_name] = IRType.void()
        else:
            ft, cb_sig = _parse_ts_type_node(
                type_node,
                type_aliases,
                cb_aliases,
                inline_counter=inline_counter,
                type_value_aliases=type_value_aliases,
            )
            fields[prop_name] = (
                IRType.nullable(ft, "undefined")
                if cb_sig is None and any(c.type == "?" for c in ch.children)
                else ft
            )
            if cb_sig is not None:
                callbacks[prop_name] = cb_sig
    return fields, callbacks


# ---------------------------------------------------------------------------
# Parsed module representation
# ---------------------------------------------------------------------------


@dataclass
class _ParsedModule:
    path: Path
    imports: list[JSImportDecl] = field(default_factory=list)
    exports: list[JSExportDecl] = field(default_factory=list)
    constants: dict[str, tuple[JSExpr, SourceSpan | None]] = field(default_factory=dict)
    functions: dict[str, JSFuncDecl | JSArrowFunc] = field(default_factory=dict)
    components: dict[str, ReactComponentDef] = field(default_factory=dict)
    statements: list[JSStmt] = field(default_factory=list)
    default_export_name: str | None = None
    default_export_comp: ReactComponentDef | None = None
    exported_names: dict[str, str] = field(default_factory=dict)  # exported -> local
    type_aliases: dict[str, dict[str, IRType]] = field(default_factory=dict)
    type_value_aliases: dict[str, IRType] = field(default_factory=dict)
    cb_aliases: dict[str, dict[str, tuple[list[IRType], IRType | None]]] = field(
        default_factory=dict
    )
    diagnostics: list[Diagnostic] = field(default_factory=list)


# ---------------------------------------------------------------------------
# TSX / JSX CST -> ReactExpr / JSStmt converter
# ---------------------------------------------------------------------------


class _TSXConverter:
    def __init__(self, filename: str, diagnostics: list[Diagnostic]):
        self.filename = filename
        self.diagnostics = diagnostics
        self.type_aliases: dict[str, dict[str, IRType]] = {}
        self.type_value_aliases: dict[str, IRType] = {}
        self.cb_aliases: dict[str, dict[str, tuple[list[IRType], IRType | None]]] = {}
        self.inline_counter: list[int] = [0]
        self.local_schema_names: dict[str, str] = {}
        self.components: dict[str, ReactComponentDef] = {}
        self.call_type_hints: dict[int, IRType] = {}
        self.memo_imports: set[tuple[str, str | None]] = set()
        self.effect_imports: set[tuple[str, str | None]] = set()
        self.arrow_prop_params: dict[int, tuple[list[ReactPropParam], str | None, dict[str, IRType], dict[str, tuple[list[IRType], IRType | None]]]] = {}

    def _span(self, node: Any) -> SourceSpan:
        return _span_of(node, self.filename)

    def _jsx_tag_name(self, node: Any) -> str:
        if node is None:
            return ""
        return _node_text(node).strip()

    def _is_component_tag(self, tag: str) -> bool:
        if not tag:
            return False
        if "." in tag:
            return True
        return tag[0].isupper()

    def convert_jsx_element(self, node: Any) -> ReactElementNode | ReactFragmentNode:
        span = self._span(node)
        if node.type == "jsx_fragment":
            children = self._convert_jsx_children(node)
            return ReactFragmentNode(children=children, span=span)

        if node.type == "jsx_self_closing_element":
            open_tag = node
            child_nodes: list[Any] = []
        else:
            open_tag = node.child_by_field_name("open_tag")
            child_nodes = node.named_children

        name_node = open_tag.child_by_field_name("name") if open_tag is not None else None
        tag = self._jsx_tag_name(name_node)
        props: dict[str, ReactExpr] = {}
        key_expr: ReactExpr | None = None
        spread_props: list[JSExpr] = []

        if open_tag is not None:
            for attr in open_tag.named_children:
                if attr.type == "jsx_attribute":
                    attr_name_node = attr.named_children[0] if attr.named_children else None
                    if attr_name_node is None:
                        continue
                    attr_name = _node_text(attr_name_node).strip()
                    if len(attr.named_children) < 2:
                        val_expr: ReactExpr = JSLiteral(True, "bool", self._span(attr))
                    else:
                        vnode = attr.named_children[1]
                        if vnode.type == "string":
                            val_expr = JSLiteral(
                                _unquote_js_string(_node_text(vnode)),
                                "string",
                                self._span(vnode),
                            )
                        elif vnode.type == "jsx_expression":
                            inner = [c for c in vnode.named_children if c.type != "comment"]
                            if inner:
                                val_expr = self.convert_expr(inner[0])
                            else:
                                val_expr = JSLiteral(True, "bool", self._span(vnode))
                        elif vnode.type in ("jsx_element", "jsx_self_closing_element", "jsx_fragment"):
                            val_expr = self.convert_jsx_element(vnode)
                        else:
                            val_expr = self.convert_expr(vnode)
                    if attr_name == "key":
                        key_expr = val_expr
                    else:
                        props[attr_name] = val_expr
                elif attr.type == "jsx_expression":
                    # Handles JSX spread attribute `{...props}`
                    for sub in attr.named_children:
                        if sub.type == "spread_element" and sub.named_children:
                            spread_props.append(self.convert_expr(sub.named_children[0]))
                            self.diagnostics.append(
                                Diagnostic(
                                    level="warning",
                                    message=f"JSX spread attributes on <{tag}> are not supported",
                                    tag=tag if not self._is_component_tag(tag) else None,
                                    source=span.file,
                                    line=span.line,
                                    column=span.column,
                                )
                            )

        children = self._convert_jsx_children_from_nodes(child_nodes)
        # The TSX grammar also represents shorthand fragments as JSX
        # elements with an empty opening tag.
        if tag in _FRAGMENT_TAGS or (not tag and open_tag is not None and _node_text(open_tag) == "<>"):
            return ReactFragmentNode(children=children, span=span)

        return ReactElementNode(
            tag=tag,
            is_component=self._is_component_tag(tag),
            props=props,
            key_expr=key_expr,
            children=children,
            spread_props=spread_props,
            span=span,
        )

    def _convert_jsx_children(self, frag_node: Any) -> list[ReactChild]:
        return self._convert_jsx_children_from_nodes(frag_node.named_children)

    def _convert_jsx_children_from_nodes(self, nodes: list[Any]) -> list[ReactChild]:
        out: list[ReactChild] = []
        for ch in nodes:
            t = ch.type
            if t in ("jsx_opening_element", "jsx_closing_element", "comment"):
                continue
            if t in ("jsx_element", "jsx_self_closing_element", "jsx_fragment"):
                out.append(self.convert_jsx_element(ch))
            elif t == "jsx_text":
                collapsed = collapse_jsx_text(_node_text(ch))
                if collapsed:
                    out.append(ReactTextNode(collapsed, self._span(ch)))
            elif t == "jsx_expression":
                inner = [c for c in ch.named_children if c.type != "comment"]
                if not inner:
                    # JSX comment `{/* ... */}` or empty `{}`
                    continue
                expr = self.convert_expr(inner[0])
                if isinstance(expr, (ReactElementNode, ReactFragmentNode)):
                    out.append(expr)
                elif isinstance(expr, JSLiteral) and expr.kind == "string":
                    if expr.value:
                        out.append(ReactTextNode(str(expr.value), self._span(ch)))
                else:
                    out.append(ReactExprChild(expr, self._span(ch)))
        return out

    def _parse_params_full(
        self, params_node: Any, *, allow_rest_pattern: bool = False
    ) -> tuple[
        list[str],
        list[ReactPropParam],
        str | None,
        dict[str, IRType],
        dict[str, tuple[list[IRType], IRType | None]],
        tuple[tuple[int, JSArrayPattern | JSObjectPattern], ...],
    ]:
        """Parse function/arrow params supporting TS annotations and React destructuring."""
        simple_names: list[str] = []
        prop_params: list[ReactPropParam] = []
        props_obj_name: str | None = None
        prop_hints: dict[str, IRType] = {}
        cb_hints: dict[str, tuple[list[IRType], IRType | None]] = {}
        param_patterns: list[tuple[int, JSArrayPattern | JSObjectPattern]] = []

        if params_node is None:
            return simple_names, prop_params, props_obj_name, prop_hints, cb_hints, ()
        if params_node.type == "identifier":
            nm = _node_text(params_node)
            return [nm], [], nm, prop_hints, cb_hints, ()

        raw_params = [c for c in params_node.named_children if c.type != "comment"]
        for p in raw_params:
            p_node = p
            ann_node = None
            default_node = None
            if p.type in ("required_parameter", "optional_parameter"):
                p_node = p.child_by_field_name("pattern")
                ann_node = p.child_by_field_name("type")
                default_node = p.child_by_field_name("value")
            elif p.type == "assignment_pattern":
                p_node = p.child_by_field_name("left")
                default_node = p.child_by_field_name("right")
                if p_node is not None and p_node.type == "identifier":
                    ann_node = p_node.child_by_field_name("type")

            if p_node is None:
                continue

            if ann_node is not None:
                inner_ann = next((c for c in ann_node.named_children if c.type != "comment"), None)
                if inner_ann is not None and inner_ann.type == "object_type":
                    f_hints, c_hints = _extract_object_type_members(
                        inner_ann,
                        self.type_aliases,
                        self.cb_aliases,
                        inline_counter=self.inline_counter,
                        type_value_aliases=self.type_value_aliases,
                    )
                    prop_hints.update(f_hints)
                    cb_hints.update(c_hints)
                elif inner_ann is not None and inner_ann.type == "type_identifier":
                    alias_name = _node_text(inner_ann).strip()
                    binding = self.type_value_aliases.get(alias_name)
                    if binding is not None and binding.struct_name is not None:
                        alias_name = binding.struct_name
                    if alias_name in self.type_aliases:
                        prop_hints.update(self.type_aliases[alias_name])
                    if alias_name in self.cb_aliases:
                        cb_hints.update(self.cb_aliases[alias_name])

            if p_node.type == "identifier":
                nm = _node_text(p_node)
                simple_names.append(nm)
                if props_obj_name is None:
                    props_obj_name = nm
            elif p_node.type == "object_pattern":
                p_idx = len(simple_names)
                simple_names.append("__props" if p_idx == 0 else f"__param_{p_idx}")
                pat = self._parse_destructuring_pattern(p_node)
                if pat is not None:
                    param_patterns.append((p_idx, pat))
                for entry in p_node.named_children:
                    if entry.type == "shorthand_property_identifier_pattern":
                        k = _node_text(entry)
                        prop_params.append(
                            ReactPropParam(
                                name=k,
                                local_name=k,
                                default_expr=None,
                                type_hint=prop_hints.get(k),
                                callback_param_types=cb_hints[k][0] if k in cb_hints else None,
                                callback_return_type=cb_hints[k][1] if k in cb_hints else None,
                                is_children=(k == "children"),
                                span=self._span(entry),
                            )
                        )
                    elif entry.type == "pair_pattern":
                        k_node = entry.child_by_field_name("key")
                        v_node = entry.child_by_field_name("value")
                        k = _node_text(k_node) if k_node is not None else ""
                        local_nm = k
                        def_expr: JSExpr | None = None
                        if v_node is not None and v_node.type == "assignment_pattern":
                            lv = v_node.child_by_field_name("left")
                            rv = v_node.child_by_field_name("right")
                            local_nm = _node_text(lv) if lv is not None else k
                            def_expr = self.convert_expr(rv) if rv is not None else None
                        elif v_node is not None:
                            local_nm = _node_text(v_node)
                        prop_params.append(
                            ReactPropParam(
                                name=k,
                                local_name=local_nm,
                                default_expr=def_expr,
                                type_hint=prop_hints.get(k),
                                callback_param_types=cb_hints[k][0] if k in cb_hints else None,
                                callback_return_type=cb_hints[k][1] if k in cb_hints else None,
                                is_children=(k == "children"),
                                span=self._span(entry),
                            )
                        )
                    elif entry.type == "object_assignment_pattern":
                        lv = entry.child_by_field_name("left")
                        rv = entry.child_by_field_name("right")
                        if lv is not None:
                            k = _node_text(lv)
                            def_expr = self.convert_expr(rv) if rv is not None else None
                            prop_params.append(
                                ReactPropParam(
                                    name=k,
                                    local_name=k,
                                    default_expr=def_expr,
                                    type_hint=prop_hints.get(k),
                                    callback_param_types=cb_hints[k][0] if k in cb_hints else None,
                                    callback_return_type=cb_hints[k][1] if k in cb_hints else None,
                                    is_children=(k == "children"),
                                    span=self._span(entry),
                                )
                            )
                    elif entry.type == "rest_pattern":
                        if not allow_rest_pattern:
                            sp = self._span(entry)
                            self.diagnostics.append(
                                Diagnostic(
                                    level="warning",
                                    message="rest prop destructuring (...rest) is not supported",
                                    source=sp.file,
                                    line=sp.line,
                                    column=sp.column,
                                )
                            )
            elif p_node.type == "array_pattern":
                p_idx = len(simple_names)
                simple_names.append(f"__arr_{p_idx}")
                pat = self._parse_destructuring_pattern(p_node)
                if pat is not None:
                    param_patterns.append((p_idx, pat))
            else:
                simple_names.append(_node_text(p_node))

        return simple_names, prop_params, props_obj_name, prop_hints, cb_hints, tuple(param_patterns)

    def _parse_destructuring_pattern(self, node: Any) -> JSArrayPattern | JSObjectPattern | None:
        return parse_destructuring_pattern(node, self.filename, self.diagnostics, self.convert_expr)

    def _function_annotations(self, node: Any, params: Any) -> dict[str, Any]:
        types = []
        defaults = []
        variadic = False
        if params is not None and params.type != "identifier":
            for param in params.named_children:
                if param.type == "comment":
                    continue
                pattern = param.child_by_field_name("pattern") or param.child_by_field_name("left") or param
                if pattern.type == "rest_pattern":
                    variadic = True
                value = param.child_by_field_name("value")
                if param.type == "assignment_pattern":
                    value = param.child_by_field_name("right")
                if value is not None:
                    defaults.append((len(types), self.convert_expr(value)))
                t, _ = _parse_ts_type_node(
                    param.child_by_field_name("type"), self.type_aliases, self.cb_aliases,
                    inline_counter=self.inline_counter, type_value_aliases=self.type_value_aliases,
                )
                types.append(IRType.nullable(t, "undefined") if param.type == "optional_parameter" else t)
        ret_node = node.child_by_field_name("return_type")
        ret_type = None
        if ret_node is not None:
            ret_type, _ = _parse_ts_type_node(
                ret_node, self.type_aliases, self.cb_aliases,
                inline_counter=self.inline_counter, type_value_aliases=self.type_value_aliases,
            )
        return {"param_types": tuple(types), "param_defaults": tuple(defaults),
                "return_type": ret_type, "variadic": variadic}

    def convert_expr(self, node: Any) -> ReactExpr:
        span = self._span(node)
        t = node.type

        if t == "ERROR" or node.is_missing:
            txt = _node_text(node)
            self.diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=f"syntax error near '{txt[:60]}'",
                    source=span.file,
                    line=span.line,
                    column=span.column,
                )
            )
            return JSUnsupportedExpr(txt[:80], "syntax error", span)

        # Unwrap TypeScript-only expression wrappers cleanly, retaining type hints on JSON.parse() calls.
        if t in ("as_expression", "satisfies_expression", "non_null_expression", "type_assertion"):
            inner = [c for c in node.named_children if c.type not in ("comment", "type_annotation")]
            if inner:
                expr_node = inner[0] if t != "type_assertion" else inner[-1]
                converted = self.convert_expr(expr_node)
                if (
                    t in ("as_expression", "satisfies_expression", "type_assertion")
                    and len(inner) >= 2
                    and isinstance(converted, JSCallExpr)
                    and isinstance(converted.callee, JSMemberExpr)
                    and isinstance(converted.callee.obj, JSIdent)
                    and converted.callee.obj.name == "JSON"
                    and converted.callee.prop == "parse"
                ):
                    type_node = inner[-1] if t != "type_assertion" else inner[0]
                    hint_t, _ = _parse_ts_type_node(
                        type_node,
                        self.type_aliases,
                        self.cb_aliases,
                        inline_counter=self.inline_counter,
                        type_value_aliases=self.type_value_aliases,
                    )
                    if hint_t.kind != "unknown":
                        converted = replace(converted, type_hint=hint_t)
                return converted

        if t in ("jsx_element", "jsx_self_closing_element", "jsx_fragment"):
            return self.convert_jsx_element(node)

        if t == "parenthesized_expression":
            named = [c for c in node.named_children if c.type != "comment"]
            if len(named) == 1:
                inner = self.convert_expr(named[0])
                return replace(inner, chain_boundary=True) if isinstance(inner, (JSMemberExpr, JSCallExpr)) else inner
            return JSUnsupportedExpr(_node_text(node)[:80], "unsupported parenthesized expression", span)

        if t == "sequence_expression":
            items = [self.convert_expr(ch) for ch in node.named_children if ch.type != "comment"]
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
                        parts.append(self.convert_expr(sub_named[0]))
            if not parts:
                return JSLiteral("", "string", span)
            if all(isinstance(p, str) for p in parts):
                return JSLiteral(combine_js_surrogates("".join(parts)), "string", span)
            return JSTemplateLiteral(parts, span)

        if t == "member_expression":
            obj = node.child_by_field_name("object")
            prop = node.child_by_field_name("property")
            if obj is not None and prop is not None:
                return JSMemberExpr(
                    self.convert_expr(obj), _node_text(prop), False, span, optional=has_optional_chain(node)
                )
            return JSUnsupportedExpr(_node_text(node)[:80], "unsupported member expression", span)

        if t == "subscript_expression":
            obj = node.child_by_field_name("object")
            idx = node.child_by_field_name("index")
            if obj is not None and idx is not None:
                idx_expr = self.convert_expr(idx)
                prop_str = str(idx_expr.value) if isinstance(idx_expr, JSLiteral) else ""
                return JSMemberExpr(
                    self.convert_expr(obj), prop_str, True, span, index_expr=idx_expr,
                    optional=has_optional_chain(node),
                )

        if t == "object":
            entries: list[tuple[str | None, JSExpr]] = []
            for ch in node.named_children:
                if ch.type == "comment":
                    continue
                if ch.type == "pair":
                    k = ch.child_by_field_name("key")
                    v = ch.child_by_field_name("value")
                    if k is not None and v is not None:
                        k_txt = _node_text(k).strip()
                        if k.type == "string":
                            k_txt = _unquote_js_string(k_txt)
                        entries.append((k_txt, self.convert_expr(v)))
                elif ch.type == "shorthand_property_identifier":
                    nm = _node_text(ch)
                    entries.append((nm, JSIdent(nm, self._span(ch))))
                elif ch.type == "spread_element" and ch.named_children:
                    arg_node = next((c for c in ch.named_children if c.type != "comment"), None)
                    if arg_node is None:
                        return JSUnsupportedExpr(_node_text(ch)[:80], "malformed object spread", self._span(ch))
                    entries.append((None, JSSpreadElement(self.convert_expr(arg_node), self._span(ch))))
            return JSObjectLiteral(entries, span)

        if t == "array":
            elems: list[JSExpr] = []
            for ch in node.named_children:
                if ch.type == "comment":
                    continue
                if ch.type == "spread_element":
                    arg_node = next((c for c in ch.named_children if c.type != "comment"), None)
                    if arg_node is None:
                        return JSUnsupportedExpr(_node_text(ch)[:80], "malformed array spread", self._span(ch))
                    elems.append(JSSpreadElement(self.convert_expr(arg_node), self._span(ch)))
                else:
                    elems.append(self.convert_expr(ch))
            return JSArrayLiteral(elems, span, sparse=has_array_holes(node))

        if t == "call_expression":
            fn_node = node.child_by_field_name("function")
            args_node = node.child_by_field_name("arguments")
            type_args_node = node.child_by_field_name("type_arguments")
            callee = self.convert_expr(fn_node) if fn_node is not None else JSUnsupportedExpr("", "missing callee", span)
            args: list[JSExpr] = []
            if args_node is not None:
                for a in args_node.named_children:
                    if a.type == "comment":
                        continue
                    if a.type == "spread_element":
                        return JSUnsupportedExpr(_node_text(node)[:80], "spread call argument is not supported", span)
                    args.append(self.convert_expr(a))
            call_expr = JSCallExpr(callee, args, span, optional=has_optional_chain(node))
            if type_args_node is not None and type_args_node.named_children:
                hint_t, _ = _parse_ts_type_node(
                    type_args_node.named_children[0],
                    self.type_aliases,
                    self.cb_aliases,
                    inline_counter=self.inline_counter,
                    type_value_aliases=self.type_value_aliases,
                )
                if hint_t.kind != "unknown":
                    self.call_type_hints[id(call_expr)] = hint_t
            return call_expr

        if t == "unary_expression":
            op_node = node.child_by_field_name("operator")
            arg_node = node.child_by_field_name("argument")
            if op_node is not None and arg_node is not None:
                return JSUnaryExpr(_node_text(op_node), self.convert_expr(arg_node), span)

        if t == "update_expression":
            op_node = node.child_by_field_name("operator")
            arg_node = node.child_by_field_name("argument")
            if op_node is not None and arg_node is not None:
                op_txt = _node_text(op_node)
                prefix = op_node.start_byte < arg_node.start_byte
                if op_txt in ("++", "--"):
                    return JSUpdateExpr(op_txt, self.convert_expr(arg_node), prefix, span)

        if t == "binary_expression":
            left = node.child_by_field_name("left")
            op_node = node.child_by_field_name("operator")
            right = node.child_by_field_name("right")
            if left is not None and op_node is not None and right is not None:
                return JSBinaryExpr(
                    _node_text(op_node),
                    self.convert_expr(left),
                    self.convert_expr(right),
                    span,
                )

        if t in ("assignment_expression", "augmented_assignment_expression"):
            left = node.child_by_field_name("left")
            op_node = node.child_by_field_name("operator")
            right = node.child_by_field_name("right")
            op_txt = _node_text(op_node) if op_node is not None else "="
            if left is not None and right is not None and op_txt in ("=", "+=", "-=", "*=", "/="):
                return JSAssignExpr(op_txt, self.convert_expr(left), self.convert_expr(right), span)
            return JSUnsupportedExpr(_node_text(node)[:80], f"unsupported assignment operator '{op_txt}'", span)

        if t == "ternary_expression":
            cond = node.child_by_field_name("condition")
            cons = node.child_by_field_name("consequence")
            alt = node.child_by_field_name("alternative")
            if cond is not None and cons is not None and alt is not None:
                return JSTernaryExpr(
                    self.convert_expr(cond),
                    self.convert_expr(cons),
                    self.convert_expr(alt),
                    span,
                )

        if t == "arrow_function":
            raw_text = _node_text(node).lstrip()
            if any(child.type == "async" for child in node.children):
                return JSUnsupportedExpr(raw_text[:80], "async arrow function unsupported", span)
            params_node = node.child_by_field_name("parameters") or node.child_by_field_name("parameter")
            body_node = node.child_by_field_name("body")
            simple_params, prop_params, props_obj_name, prop_hints, cb_hints, param_patterns = self._parse_params_full(
                params_node, allow_rest_pattern=True
            )
            if body_node is not None and body_node.type == "statement_block":
                body: JSExpr | list[JSStmt] = self.convert_block(body_node)
            elif body_node is not None:
                body = self.convert_expr(body_node)
            else:
                body = []
            arrow = JSArrowFunc(simple_params, body, span, param_patterns=param_patterns,
                                **self._function_annotations(node, params_node))
            self.arrow_prop_params[id(arrow)] = (prop_params, props_obj_name, prop_hints, cb_hints)
            return arrow

        if t == "function_expression":
            raw_text = _node_text(node).lstrip()
            if any(child.type == "async" for child in node.children):
                return JSUnsupportedExpr(raw_text[:80], "async function unsupported", span)
            params_node = node.child_by_field_name("parameters")
            body_node = node.child_by_field_name("body")
            simple_params, _, _, _, _, param_patterns = self._parse_params_full(
                params_node, allow_rest_pattern=True
            )
            return JSArrowFunc(simple_params, self.convert_block(body_node), span, param_patterns=param_patterns,
                               **self._function_annotations(node, params_node))

        if t == "await_expression":
            return JSUnsupportedExpr(_node_text(node)[:80], "await/async is not supported", span)
        if t == "new_expression":
            ctor = node.child_by_field_name("constructor")
            args_node = node.child_by_field_name("arguments")
            if ctor is None:
                return JSUnsupportedExpr(_node_text(node)[:80], "malformed new expression", span)
            args: list[JSExpr] = []
            if args_node is not None:
                for a in args_node.named_children:
                    if a.type == "comment":
                        continue
                    if a.type == "spread_element":
                        return JSUnsupportedExpr(_node_text(node)[:80], "spread call argument is not supported", span)
                    args.append(self.convert_expr(a))
            return JSNewExpr(self.convert_expr(ctor), args, span)
        if t == "regex":
            return JSUnsupportedExpr(_node_text(node)[:80], "regular expression literals are not supported", span)

        return JSUnsupportedExpr(_node_text(node)[:80], f"unsupported expression '{t}'", span)

    def convert_block(self, node: Any | None) -> list[JSStmt]:
        if node is None:
            return []
        if node.type != "statement_block":
            return self.convert_stmt(node)
        out: list[JSStmt] = []
        for ch in node.named_children:
            out.extend(self.convert_stmt(ch))
        return out

    def convert_stmt(self, node: Any) -> list[JSStmt]:
        span = self._span(node)
        t = node.type

        if t in ("comment", "empty_statement"):
            return []

        if t == "interface_declaration":
            name_node = node.child_by_field_name("name")
            body_node = node.child_by_field_name("body")
            if name_node is not None and body_node is not None:
                f_hints, c_hints = _extract_object_type_members(
                    body_node,
                    self.type_aliases,
                    self.cb_aliases,
                    inline_counter=self.inline_counter,
                    type_value_aliases=self.type_value_aliases,
                )
                name = _node_text(name_node).strip()
                schema = self.local_schema_names.get(name, name)
                self.type_aliases[schema] = f_hints
                self.cb_aliases[schema] = c_hints
            return []

        if t == "type_alias_declaration":
            name_node = node.child_by_field_name("name")
            val_node = node.child_by_field_name("value")
            if name_node is not None and val_node is not None:
                nm = _node_text(name_node).strip()
                if val_node.type == "object_type":
                    f_hints, c_hints = _extract_object_type_members(
                        val_node,
                        self.type_aliases,
                        self.cb_aliases,
                        inline_counter=self.inline_counter,
                        type_value_aliases=self.type_value_aliases,
                    )
                    schema = self.local_schema_names.get(nm, nm)
                    self.type_aliases[schema] = f_hints
                    self.cb_aliases[schema] = c_hints
                else:
                    vt, callback = _parse_ts_type_node(
                        val_node,
                        self.type_aliases,
                        self.cb_aliases,
                        inline_counter=self.inline_counter,
                        type_value_aliases=self.type_value_aliases,
                    )
                    if vt.kind != "unknown":
                        self.type_value_aliases[nm] = vt
                        if callback is not None:
                            self.cb_aliases[nm] = {"#call": callback}
            return []

        if t == "ERROR" or node.is_missing:
            txt = _node_text(node)
            self.diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=f"syntax error near '{txt[:60]}'",
                    source=span.file,
                    line=span.line,
                    column=span.column,
                )
            )
            return [JSUnsupportedStmt(txt[:80], "syntax error", span)]

        if t in ("lexical_declaration", "variable_declaration"):
            kind_tok = node.children[0].type if node.children else "let"
            kind = kind_tok if kind_tok in ("let", "const", "var") else "let"
            out: list[JSStmt] = []
            for ch in node.named_children:
                if ch.type != "variable_declarator":
                    continue
                name_node = ch.child_by_field_name("name")
                val_node = ch.child_by_field_name("value")
                ch_span = self._span(ch)
                if name_node is None:
                    continue
                if name_node.type == "identifier":
                    init_expr = self.convert_expr(val_node) if val_node is not None else None
                    type_node = ch.child_by_field_name("type")
                    var_hint: IRType | None = None
                    if (
                        type_node is not None
                        and isinstance(init_expr, JSCallExpr)
                        and isinstance(init_expr.callee, JSMemberExpr)
                        and isinstance(init_expr.callee.obj, JSIdent)
                        and init_expr.callee.obj.name == "JSON"
                        and init_expr.callee.prop == "parse"
                    ):
                        ht, _ = _parse_ts_type_node(
                            type_node,
                            self.type_aliases,
                            self.cb_aliases,
                            inline_counter=self.inline_counter,
                            type_value_aliases=self.type_value_aliases,
                        )
                        if ht.kind != "unknown":
                            var_hint = ht
                    out.append(JSVarDecl(kind, _node_text(name_node), init_expr, ch_span, type_hint=var_hint))
                elif name_node.type in ("array_pattern", "object_pattern"):
                    pat = self._parse_destructuring_pattern(name_node)
                    if pat is not None and val_node is not None:
                        out.append(JSDestructVarDecl(kind, pat, self.convert_expr(val_node), ch_span))
                    else:
                        out.append(JSUnsupportedStmt(_node_text(ch)[:80], "unsupported destructuring declaration", ch_span))
                else:
                    out.append(JSUnsupportedStmt(_node_text(ch)[:80], "unsupported variable pattern", ch_span))
            return out

        if t == "function_declaration":
            raw_text = _node_text(node).lstrip()
            if any(child.type == "async" for child in node.children):
                return [JSUnsupportedStmt(raw_text[:80], "async function declaration is not supported", span)]
            name_node = node.child_by_field_name("name")
            params_node = node.child_by_field_name("parameters")
            body_node = node.child_by_field_name("body")
            fn_name = _node_text(name_node) if name_node is not None else "#default"
            simple_params, prop_params, props_obj_name, prop_hints, cb_hints, param_patterns = self._parse_params_full(params_node)
            body_stmts = self.convert_block(body_node)
            fn_decl = JSFuncDecl(fn_name, simple_params, body_stmts, span, param_patterns=param_patterns,
                                 **self._function_annotations(node, params_node))
            comp = _try_extract_component_def(
                fn_name,
                prop_params,
                props_obj_name,
                body_stmts,
                prop_hints,
                cb_hints,
                self.call_type_hints,
                span,
                memo_imports=self.memo_imports,
                effect_imports=self.effect_imports,
            )
            if comp is not None:
                self.components[fn_name] = comp
            return [fn_decl]

        if t == "expression_statement":
            named = [c for c in node.named_children if c.type != "comment"]
            if not named:
                return []
            return [JSExprStmt(self.convert_expr(named[0]), span)]

        if t == "if_statement":
            cond = node.child_by_field_name("condition")
            cons = node.child_by_field_name("consequence")
            alt = node.child_by_field_name("alternative")
            if cond is None or cons is None:
                return [JSUnsupportedStmt(_node_text(node)[:80], "malformed if statement", span)]
            alt_stmts: list[JSStmt] = []
            if alt is not None:
                if alt.type == "else_clause":
                    inner = [c for c in alt.named_children if c.type != "comment"]
                    if inner:
                        alt_stmts = self.convert_block(inner[0])
                else:
                    alt_stmts = self.convert_block(alt)
            return [JSIfStmt(self.convert_expr(cond), self.convert_block(cons), alt_stmts, span)]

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
                            case_body.extend(self.convert_stmt(stmt_node))
                    cases.append(JSSwitchCase(self.convert_expr(test_node), case_body))
                elif child.type == "switch_default":
                    case_body = []
                    for stmt_node in child.children_by_field_name("body"):
                        if stmt_node.type != "comment":
                            case_body.extend(self.convert_stmt(stmt_node))
                    cases.append(JSSwitchCase(None, case_body))
                else:
                    return [JSUnsupportedStmt(_node_text(child)[:80], f"unsupported switch clause '{child.type}'", span)]
            return [JSSwitchStmt(self.convert_expr(val), cases, span)]

        if t == "break_statement":
            if node.child_by_field_name("label") is not None:
                return [JSUnsupportedStmt(_node_text(node)[:80], "labeled break is not supported", span)]
            return [JSBreakStmt(span)]

        if t == "return_statement":
            named = [c for c in node.named_children if c.type != "comment"]
            val = self.convert_expr(named[0]) if named else None
            return [JSReturnStmt(val, span)]

        if t == "statement_block":
            return self.convert_block(node)

        if t == "try_statement":
            body_node = node.child_by_field_name("body")
            handler_node = node.child_by_field_name("handler")
            finalizer_node = node.child_by_field_name("finalizer")
            if body_node is None:
                return [JSUnsupportedStmt(_node_text(node)[:80], "malformed try statement", span)]
            try_body = self.convert_block(body_node)
            catch_param: str | None = None
            catch_body: list[JSStmt] | None = None
            if handler_node is not None:
                param_node = handler_node.child_by_field_name("parameter")
                if param_node is not None:
                    if param_node.type == "identifier":
                        catch_param = _node_text(param_node)
                    else:
                        return [JSUnsupportedStmt(_node_text(handler_node)[:80], "destructured catch parameter is not supported", self._span(handler_node))]
                cb_node = handler_node.child_by_field_name("body")
                catch_body = self.convert_block(cb_node) if cb_node is not None else []
            finally_body: list[JSStmt] | None = None
            if finalizer_node is not None:
                fb_node = finalizer_node.child_by_field_name("body")
                finally_body = self.convert_block(fb_node) if fb_node is not None else []
            return [JSTryStmt(try_body, catch_param, catch_body, finally_body, span)]

        if t == "for_in_statement":
            is_for_of = any(c.type == "of" for c in node.children)
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            body = node.child_by_field_name("body")
            if is_for_of and left is not None and right is not None and body is not None:
                return [JSForOfStmt(_node_text(left).strip(), self.convert_expr(right), self.convert_block(body), span)]
            return [JSUnsupportedStmt(_node_text(node)[:80], "for..in loop is not supported", span)]

        if t == "import_statement":
            # Skip TypeScript `import type ...`.
            raw_hdr = _node_text(node).lstrip()
            if raw_hdr.startswith("import type ") or raw_hdr.startswith("import type{"):
                return []
            src_node = node.child_by_field_name("source")
            if src_node is None:
                return []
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
                            spec_txt = _node_text(spec).lstrip()
                            if spec_txt.startswith("type "):
                                continue
                            orig = spec.child_by_field_name("name")
                            alias = spec.child_by_field_name("alias")
                            if orig is not None:
                                orig_name = _node_text(orig)
                                local_name = _node_text(alias) if alias is not None else orig_name
                                specifiers.append((orig_name, local_name))
                    elif c.type == "namespace_import":
                        ident = next((sc for sc in c.named_children if sc.type == "identifier"), None)
                        if ident is not None:
                            specifiers.append(("*", _node_text(ident)))
            return [JSImportDecl(specifiers, default_local, source_str, span)]

        if t == "export_statement":
            raw_hdr = _node_text(node).lstrip()
            if raw_hdr.startswith("export type ") or raw_hdr.startswith("export interface "):
                # Still register exported interface/type aliases for prop typing!
                decl_node = node.child_by_field_name("declaration")
                if decl_node is not None and decl_node.type in ("interface_declaration", "type_alias_declaration"):
                    self.convert_stmt(decl_node)
                return []
            is_default = any(c.type == "default" for c in node.children)
            decl_node = node.child_by_field_name("declaration")
            val_node = node.child_by_field_name("value")
            clause = next((c for c in node.named_children if c.type == "export_clause"), None)
            src_node = node.child_by_field_name("source")
            source = _unquote_js_string(_node_text(src_node)) if src_node is not None else None
            if clause is not None:
                named_exports: list[tuple[str, str]] = []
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
                if decl_node.type in ("interface_declaration", "type_alias_declaration"):
                    self.convert_stmt(decl_node)
                    return []
                decls = self.convert_stmt(decl_node)
                for d in decls:
                    if isinstance(d, JSFuncDecl) and d.name in self.components:
                        self.components[d.name].exported = True
                return [JSExportDecl(d, is_default, [], span) for d in decls]
            if val_node is not None:
                return [JSExportDecl(self.convert_expr(val_node), is_default, [], span)]
            return [JSUnsupportedStmt(_node_text(node)[:80], "unsupported export statement", span)]

        return [JSUnsupportedStmt(_node_text(node)[:80], f"unsupported statement '{t}'", span)]


def _is_hook_call(expr: JSExpr) -> tuple[str, list[JSExpr], SourceSpan] | None:
    if not isinstance(expr, JSCallExpr):
        return None
    if isinstance(expr.callee, JSIdent) and expr.callee.name.startswith(_REACT_HOOK_PREFIX):
        name = expr.callee.name
        if len(name) > 3 and name[3].isupper():
            return name, expr.args, expr.span
    if (
        isinstance(expr.callee, JSMemberExpr)
        and not expr.callee.computed
        and expr.callee.prop.startswith(_REACT_HOOK_PREFIX)
        and len(expr.callee.prop) > 3
        and expr.callee.prop[3].isupper()
    ):
        return expr.callee.prop, expr.args, expr.span
    return None


def _expr_to_react_child(expr: Any, span: SourceSpan | None = None) -> ReactChild | None:
    if expr is None:
        return None
    if isinstance(expr, (ReactElementNode, ReactFragmentNode)):
        return expr
    if isinstance(expr, JSLiteral):
        if expr.kind in ("null", "undefined", "bool"):
            return None
        if expr.kind == "string":
            return ReactTextNode(str(expr.value), expr.span) if expr.value else None
        return ReactExprChild(expr, expr.span)
    return ReactExprChild(expr, span or getattr(expr, "span", None))


def _stmts_contain_jsx(stmts: list[JSStmt]) -> bool:
    for s in stmts:
        if isinstance(s, JSReturnStmt) and isinstance(s.value, (ReactElementNode, ReactFragmentNode)):
            return True
        if isinstance(s, JSIfStmt):
            if _stmts_contain_jsx(s.consequent) or _stmts_contain_jsx(s.alternate):
                return True
    return False


def _try_extract_component_def(
    name: str,
    prop_params: list[ReactPropParam],
    props_obj_name: str | None,
    body_stmts: list[JSStmt],
    prop_hints: dict[str, IRType],
    cb_hints: dict[str, tuple[list[IRType], IRType | None]],
    call_type_hints: dict[int, IRType],
    span: SourceSpan | None,
    *,
    force: bool = False,
    memo_imports: set[tuple[str, str | None]] | None = None,
    effect_imports: set[tuple[str, str | None]] | None = None,
) -> ReactComponentDef | None:
    """Extract a ReactComponentDef from a PascalCase function (or forced root fn)."""
    if not force and (not name or not name[0].isupper()):
        return None
    if not force and not _stmts_contain_jsx(body_stmts):
        # Also allow component returning null conditionally or using hooks.
        has_hooks = any(
            isinstance(s, (JSVarDecl, JSDestructVarDecl)) and s.init is not None
            and (_is_hook_call(s.init) is not None or any(memo_calls(s.init, memo_imports or ())))
            or isinstance(s, JSExprStmt) and any(memo_calls(s.expr, effect_imports or ()))
            for s in body_stmts
        )
        if not has_hooks:
            return None

    state_hooks: list[ReactStateHook] = []
    reducer_hooks: list[ReactReducerHook] = []
    unsupported_hooks: list[tuple[str, SourceSpan | None]] = []
    local_stmts: list[JSStmt] = []
    helpers: dict[str, JSFuncDecl | JSArrowFunc] = {}
    returns: list[ReactReturnBranch] = []

    shadowed = {p.local_name for p in prop_params}
    if props_obj_name:
        shadowed.add(props_obj_name)
    for st in body_stmts:
        shadowed.update(statement_names(st))
    memo_symbols = {key for key in (memo_imports or ()) if key[0] not in shadowed}
    memos: dict[SourceSpan, IRType | None] = {}
    effect_symbols = {key for key in (effect_imports or ()) if key[0] not in shadowed}
    effects: list[JSCallExpr] = []
    has_early_return = False

    def _walk_body(stmts: list[JSStmt]) -> None:
        nonlocal has_early_return
        for st in stmts:
            init = st.init if isinstance(st, (JSVarDecl, JSDestructVarDecl)) else None
            direct_memo = False
            for call in memo_calls(st, memo_symbols):
                if call is init:
                    direct_memo = True
                if call is init and not has_early_return and not call.optional:
                    memos[call.span] = call_type_hints.get(id(call))
                else:
                    unsupported_hooks.append(("useMemo", call.span))
            direct_effect = False
            for call in memo_calls(st, effect_symbols):
                if isinstance(st, JSExprStmt) and call is st.expr and not has_early_return and not call.optional:
                    effects.append(call)
                    direct_effect = True
                else:
                    unsupported_hooks.append(("useEffect-location", call.span))
            if isinstance(st, (JSIfStmt, JSReturnStmt, JSSwitchStmt, JSForOfStmt)):
                has_early_return |= contains_return(st)
            if direct_effect:
                continue
            if direct_memo and isinstance(init, JSCallExpr):
                if init.span in memos:
                    local_stmts.append(st)
                continue
            if isinstance(st, JSDestructVarDecl) and isinstance(st.pattern, JSArrayPattern):
                hook = _is_hook_call(st.init)
                if hook is not None and hook[0] not in ("useMemo", "useEffect"):
                    h_name, h_args, h_span = hook
                    if h_name == "useState" and len(st.pattern.elements) >= 1:
                        s_nm = st.pattern.elements[0] if isinstance(st.pattern.elements[0], str) else None
                        set_nm = (
                            st.pattern.elements[1]
                            if len(st.pattern.elements) >= 2 and isinstance(st.pattern.elements[1], str)
                            else None
                        )
                        if s_nm:
                            init_e = h_args[0] if h_args else JSLiteral(None, "undefined", h_span)
                            state_hooks.append(
                                ReactStateHook(
                                    state_name=s_nm,
                                    setter_name=set_nm or f"__no_setter_{s_nm}",
                                    initial_expr=init_e,
                                    type_hint=call_type_hints.get(id(st.init)),
                                    span=h_span,
                                )
                            )
                            continue
                    if h_name == "useReducer" and len(st.pattern.elements) >= 1 and len(h_args) >= 2:
                        s_nm = st.pattern.elements[0] if isinstance(st.pattern.elements[0], str) else None
                        disp_nm = (
                            st.pattern.elements[1]
                            if len(st.pattern.elements) >= 2 and isinstance(st.pattern.elements[1], str)
                            else None
                        )
                        if s_nm:
                            has_init_fn = len(h_args) >= 3 and not (
                                (isinstance(h_args[2], JSIdent) and h_args[2].name == "undefined")
                                or (isinstance(h_args[2], JSLiteral) and h_args[2].kind == "undefined")
                                or (isinstance(h_args[2], JSUnaryExpr) and h_args[2].op == "void")
                            )
                            init_e = (
                                JSCallExpr(h_args[2], [h_args[1]], h_span)
                                if has_init_fn
                                else h_args[1]
                            )
                            reducer_hooks.append(
                                ReactReducerHook(
                                    state_name=s_nm,
                                    dispatch_name=disp_nm or f"__no_dispatch_{s_nm}",
                                    reducer=h_args[0],
                                    initial_expr=init_e,
                                    span=h_span,
                                )
                            )
                            continue
                    unsupported_hooks.append((h_name, h_span))
                    continue
                local_stmts.append(st)
            elif isinstance(st, JSVarDecl):
                if st.init is not None:
                    hook = _is_hook_call(st.init)
                    if hook is not None and hook[0] not in ("useMemo", "useEffect"):
                        unsupported_hooks.append((hook[0], hook[2]))
                        continue
                    if isinstance(st.init, JSArrowFunc):
                        helpers[st.name] = st.init
                        continue
                local_stmts.append(st)
            elif isinstance(st, JSFuncDecl):
                helpers[st.name] = st
            elif isinstance(st, JSExprStmt):
                hook = _is_hook_call(st.expr)
                if hook is not None and hook[0] not in ("useMemo", "useEffect"):
                    unsupported_hooks.append((hook[0], hook[2]))
                    continue
                local_stmts.append(st)
            elif isinstance(st, JSIfStmt):
                # Recognize early return guards: `if (cond) return <Loading />;`
                if len(st.consequent) == 1 and isinstance(st.consequent[0], JSReturnStmt) and not st.alternate:
                    returns.append(
                        ReactReturnBranch(
                            condition=st.test,
                            value=_expr_to_react_child(st.consequent[0].value, st.consequent[0].span),
                            span=st.span,
                        )
                    )
                else:
                    local_stmts.append(st)
            elif isinstance(st, JSReturnStmt):
                returns.append(
                    ReactReturnBranch(
                        condition=None,
                        value=_expr_to_react_child(st.value, st.span),
                        span=st.span,
                    )
                )
            else:
                local_stmts.append(st)

    def split_effect_sequences(stmts):
        # Minifiers join adjacent effect calls into a comma expression statement.
        def parts(expr):
            if isinstance(expr, JSBinaryExpr) and expr.op == ",":
                return [*parts(expr.left), *parts(expr.right)]
            return [expr]

        for stmt in stmts:
            expression = stmt.expr if isinstance(stmt, JSExprStmt) else stmt.value if isinstance(stmt, JSReturnStmt) else None
            if isinstance(expression, JSBinaryExpr) and expression.op == "," and any(memo_calls(expression, effect_symbols)):
                sequence = parts(expression)
                if isinstance(stmt, JSReturnStmt):
                    yield from (JSExprStmt(expr, expr.span) for expr in sequence[:-1])
                    yield replace(stmt, value=sequence[-1])
                else:
                    yield from (JSExprStmt(expr, expr.span) for expr in sequence)
            else:
                yield stmt

    _walk_body(list(split_effect_sequences(body_stmts)))
    return ReactComponentDef(
        name=name,
        params=prop_params,
        props_object_name=props_obj_name,
        state_hooks=state_hooks,
        reducer_hooks=reducer_hooks,
        local_stmts=local_stmts,
        helpers=helpers,
        returns=returns,
        unsupported_hooks=unsupported_hooks,
        memo_calls=memos,
        effect_calls=effects,
        props_type_hints=prop_hints,
        callback_type_hints=cb_hints,
        span=span,
    )


def _resolve_module_path(
    specifier: str,
    current_dir: Path,
    web_root: Path,
) -> Path | None:
    raw = specifier.strip()
    if not raw.startswith(("./", "../", "/")):
        return None
    base = web_root.resolve() if raw.startswith("/") else current_dir.resolve()
    rel = raw.lstrip("/") if raw.startswith("/") else raw
    cand = (base / rel).resolve()
    try:
        cand.relative_to(web_root.resolve())
    except ValueError:
        return None
    if cand.is_file():
        return cand
    if not cand.suffix:
        for ext in _JS_TS_EXTS:
            alt = cand.with_suffix(ext)
            if alt.is_file():
                return alt
        for ext in _JS_TS_EXTS:
            idx = cand / f"index{ext}"
            if idx.is_file():
                return idx
    return None


def _prescan_module_types(root_node: Any, conv: _TSXConverter, occupied: set[str]) -> None:
    """Two-pass pre-scan for TS interfaces/type aliases (supports forward refs & exports)."""
    type_nodes: list[Any] = []
    for child in root_node.named_children:
        node = child
        if child.type == "export_statement":
            decl = child.child_by_field_name("declaration")
            if decl is not None and decl.type in ("interface_declaration", "type_alias_declaration"):
                node = decl
            else:
                continue
        if node.type in ("interface_declaration", "type_alias_declaration"):
            type_nodes.append(node)
    # Pass 1: register placeholder names so forward references resolve.
    for node in type_nodes:
        name_node = node.child_by_field_name("name")
        if name_node is None:
            continue
        nm = _node_text(name_node).strip()
        value = node.child_by_field_name("value")
        if node.type != "interface_declaration" and (value is None or value.type != "object_type"):
            continue
        if nm not in conv.local_schema_names:
            schema = nm
            suffix = 2
            while schema in occupied:
                schema = f"{nm}_{suffix}"
                suffix += 1
            occupied.add(schema)
            conv.local_schema_names[nm] = schema
            conv.type_aliases[schema] = {}
            conv.type_value_aliases[nm] = IRType.struct_ref(schema)
    # Pass 2: populate bodies using full set of names.
    for node in type_nodes:
        conv.convert_stmt(node)


def _scan_raw_type_imports(path: Path) -> list[tuple[str, list[tuple[str, str]]]]:
    """Quickly extract local module import specifiers from raw source so TS types load first."""
    parser = _load_parser_for_suffix(path.suffix)
    tree = parser.parse(path.read_bytes())
    sources: list[tuple[str, list[tuple[str, str]]]] = []
    for child in tree.root_node.named_children:
        if child.type != "import_statement":
            continue
        src_node = child.child_by_field_name("source")
        if src_node is None:
            continue
        src = _unquote_js_string(_node_text(src_node)).strip()
        if not src.startswith(("./", "../", "/")):
            continue
        ext = Path(src.split("?", 1)[0].split("#", 1)[0]).suffix.lower()
        if ext in _CSS_EXTS or ext in _ASSET_EXTS:
            continue
        specifiers = []
        clause = next((n for n in child.named_children if n.type == "import_clause"), None)
        imports = next((n for n in clause.named_children if n.type == "named_imports"), None) if clause else None
        if imports is not None:
            for spec in imports.named_children:
                original = spec.child_by_field_name("name")
                alias = spec.child_by_field_name("alias")
                if original is not None:
                    specifiers.append((_node_text(original), _node_text(alias or original)))
        sources.append((src, specifiers))
    return sources


def _parse_single_module(
    path: Path,
    extra_type_aliases: dict[str, dict[str, IRType]] | None = None,
    extra_type_value_aliases: dict[str, IRType] | None = None,
    extra_cb_aliases: dict[str, dict[str, tuple[list[IRType], IRType | None]]] | None = None,
    *,
    occupied_schemas: set[str] | None = None,
) -> _ParsedModule:
    parser = _load_parser_for_suffix(path.suffix)
    src = path.read_bytes()
    tree = parser.parse(src)
    diags: list[Diagnostic] = []
    conv = _TSXConverter(str(path), diags)
    if extra_type_aliases:
        conv.type_aliases.update(extra_type_aliases)
    if extra_type_value_aliases:
        conv.type_value_aliases.update(extra_type_value_aliases)
    if extra_cb_aliases:
        conv.cb_aliases.update(extra_cb_aliases)
    occupied = set(occupied_schemas or ()) | conv.type_aliases.keys()
    conv.inline_counter[0] = max(
        (int(n.removeprefix("InlineStruct")) for n in occupied
         if n.startswith("InlineStruct") and n.removeprefix("InlineStruct").isdigit()),
        default=0,
    )
    _prescan_module_types(tree.root_node, conv, occupied)
    for child in tree.root_node.named_children:
        if child.type == "import_statement":
            for decl in conv.convert_stmt(child):
                if isinstance(decl, JSImportDecl) and decl.source == "react":
                    for name, symbols in (("useMemo", conv.memo_imports), ("useEffect", conv.effect_imports)):
                        if decl.default_local:
                            symbols.add((decl.default_local, name))
                        for original, local in decl.specifiers:
                            if original in ("*", name):
                                symbols.add((local, name if original == "*" else None))
    mod = _ParsedModule(path=path.resolve(), diagnostics=diags)

    for child in tree.root_node.named_children:
        stmts = conv.convert_stmt(child)
        for st in stmts:
            mod.statements.append(st)
            if isinstance(st, JSImportDecl):
                mod.imports.append(st)
            elif isinstance(st, JSExportDecl):
                mod.exports.append(st)
                if st.named_exports:
                    for orig, exp in st.named_exports:
                        mod.exported_names[exp] = orig
                if isinstance(st.declaration, JSVarDecl):
                    mod.exported_names[st.declaration.name] = st.declaration.name
                    if st.default:
                        mod.default_export_name = st.declaration.name
                    if st.declaration.init is not None:
                        if isinstance(st.declaration.init, JSArrowFunc):
                            mod.functions[st.declaration.name] = st.declaration.init
                        else:
                            mod.constants[st.declaration.name] = (st.declaration.init, st.declaration.span)
                elif isinstance(st.declaration, JSFuncDecl):
                    mod.exported_names[st.declaration.name] = st.declaration.name
                    mod.functions[st.declaration.name] = st.declaration
                    if st.default:
                        mod.default_export_name = st.declaration.name
                elif st.default and isinstance(st.declaration, JSIdent):
                    mod.default_export_name = st.declaration.name
            elif isinstance(st, JSVarDecl) and st.init is not None:
                if isinstance(st.init, JSArrowFunc):
                    mod.functions[st.name] = st.init
                    if st.name[:1].isupper() and isinstance(st.init.body, list):
                        a_params = conv.arrow_prop_params.get(id(st.init), ([], None, {}, {}))
                        comp = _try_extract_component_def(
                            st.name,
                            a_params[0],
                            a_params[1],
                            st.init.body,
                            a_params[2],
                            a_params[3],
                            conv.call_type_hints,
                            st.span,
                            memo_imports=conv.memo_imports,
                            effect_imports=conv.effect_imports,
                        )
                        if comp is not None:
                            conv.components[st.name] = comp
                    elif st.name[:1].isupper() and isinstance(st.init.body, (ReactElementNode, ReactFragmentNode)):
                        a_params = conv.arrow_prop_params.get(id(st.init), ([], None, {}, {}))
                        conv.components[st.name] = ReactComponentDef(
                            name=st.name,
                            params=a_params[0],
                            props_object_name=a_params[1],
                            props_type_hints=a_params[2],
                            callback_type_hints=a_params[3],
                            returns=[ReactReturnBranch(None, st.init.body, st.span)],
                            span=st.span,
                        )
                else:
                    mod.constants[st.name] = (st.init, st.span)
            elif isinstance(st, JSFuncDecl):
                mod.functions[st.name] = st

    mod.components = conv.components
    mod.type_aliases = conv.type_aliases
    mod.type_value_aliases = conv.type_value_aliases
    mod.cb_aliases = conv.cb_aliases
    return mod


def _unwrap_root_jsx(node: ReactChild | None) -> ReactChild | None:
    cur = node
    while isinstance(cur, ReactElementNode) and cur.tag in _BUILTIN_WRAPPERS:
        non_empty = [
            c
            for c in cur.children
            if not (isinstance(c, ReactTextNode) and not c.text.strip())
        ]
        if len(non_empty) == 1:
            cur = non_empty[0]
        elif non_empty:
            return ReactFragmentNode(non_empty, cur.span)
        else:
            return None
    return cur


def _find_create_root_render(stmts: list[JSStmt]) -> ReactChild | None:
    for st in stmts:
        expr: JSExpr | None = None
        if isinstance(st, JSExprStmt):
            expr = st.expr
        if not isinstance(expr, JSCallExpr):
            continue
        callee = expr.callee
        if not isinstance(callee, JSMemberExpr) or callee.prop != "render":
            continue
        obj = callee.obj
        if not isinstance(obj, JSCallExpr):
            continue
        # Match `createRoot(...)` or `ReactDOM.createRoot(...)`.
        is_create_root = (
            isinstance(obj.callee, JSIdent) and obj.callee.name == "createRoot"
        ) or (
            isinstance(obj.callee, JSMemberExpr) and obj.callee.prop == "createRoot"
        )
        if is_create_root and expr.args:
            return _unwrap_root_jsx(_expr_to_react_child(expr.args[0], expr.span))
    return None


def _load_react_module_graph(
    entry_path: Path,
    web_root: Path,
    public_dir: Path | None,
    model: ReactAppModel,
    visited: set[Path],
    *,
    base_url: str = "/",
    loaded_mods: dict[Path, _ParsedModule] | None = None,
) -> _ParsedModule | None:
    resolved = entry_path.resolve()
    if visited is None:
        visited = set()
    if loaded_mods is None:
        loaded_mods = {}
    if resolved in visited:
        return loaded_mods.get(resolved)
    visited.add(resolved)

    # Pre-load local JS/TS dependencies so exported TS types/interfaces are available.
    extra_ta: dict[str, dict[str, IRType]] = {}
    extra_tva: dict[str, IRType] = {}
    extra_cba: dict[str, dict[str, tuple[list[IRType], IRType | None]]] = {}
    if resolved.suffix.lower() in (".ts", ".tsx"):
        for pre_src, specifiers in _scan_raw_type_imports(resolved):
            pre_target = _resolve_module_path(pre_src, resolved.parent, web_root)
            if pre_target is None:
                continue
            pre_sub = _load_react_module_graph(
                pre_target,
                web_root,
                public_dir,
                model,
                visited,
                base_url=base_url,
                loaded_mods=loaded_mods,
            )
            if pre_sub is not None:
                extra_ta.update(pre_sub.type_aliases)
                extra_cba.update({k: v for k, v in pre_sub.cb_aliases.items() if "#call" not in v})
                for original, local in specifiers:
                    typ = pre_sub.type_value_aliases.get(original)
                    if typ is not None:
                        extra_tva[local] = typ
                        callback = pre_sub.cb_aliases.get(original, {}).get("#call")
                        if callback is not None:
                            extra_cba[local] = {"#call": callback}

    mod = _parse_single_module(
        resolved, extra_ta, extra_tva, extra_cba, occupied_schemas=set(model.type_aliases)
    )
    loaded_mods[resolved] = mod
    model.diagnostics.extend(mod.diagnostics)
    model.type_aliases.update(mod.type_aliases)

    module_id = str(resolved)
    scope = ModuleScope(functions=dict(mod.functions))
    model.function_modules[module_id] = scope
    for statement in mod.statements:
        decl = statement.declaration if isinstance(statement, JSExportDecl) else statement
        if isinstance(decl, JSVarDecl):
            if decl.kind != "const":
                scope.mutable.add(decl.name)
                scope.functions.pop(decl.name, None)
            elif decl.init is not None and not isinstance(decl.init, JSArrowFunc):
                scope.constants[decl.name] = decl.init
    for export in mod.exports:
        if export.source is not None:
            target = _resolve_module_path(export.source, resolved.parent, web_root)
            if target is None:
                continue
            if export.export_all:
                scope.export_stars.append(str(target.resolve()))
            for original, name in export.named_exports:
                scope.exports[name] = (str(target.resolve()), original)
            _load_react_module_graph(
                target, web_root, public_dir, model, visited, base_url=base_url, loaded_mods=loaded_mods
            )
            continue
        for original, name in export.named_exports:
            scope.exports[name] = (module_id, original)
        decl = export.declaration
        if isinstance(decl, (JSVarDecl, JSFuncDecl)):
            scope.exports["default" if export.default else decl.name] = (module_id, decl.name)
        elif export.default and isinstance(decl, JSIdent):
            scope.exports["default"] = (module_id, decl.name)
        elif export.default and isinstance(decl, JSArrowFunc):
            scope.functions["#default"] = decl
            scope.exports["default"] = (module_id, "#default")
        elif isinstance(decl, JSUnsupportedStmt) and "async function" in decl.reason:
            m = re.match(r"async\s+function\s+([A-Za-z_$][\w$]*)", decl.source)
            if m:
                fn_nm = m.group(1)
                scope.opaque_exports.add("default" if export.default else fn_nm)
    for statement in mod.statements:
        if isinstance(statement, JSExportDecl) and isinstance(statement.declaration, JSVarDecl):
            vd = statement.declaration
            if isinstance(vd.init, JSUnsupportedExpr) and "async" in vd.init.reason:
                scope.opaque_exports.add("default" if statement.default else vd.name)

    _react_pkgs = {
        "react",
        "react-dom",
        "react-dom/client",
        "react/jsx-runtime",
        "react/jsx-dev-runtime",
    }
    for imp in mod.imports:
        src = imp.source.strip()
        if not src.startswith(("./", "../", "/")):
            # External package import (e.g. 'react', 'react-dom/client'): skip silently,
            # while recording non-React packages for opt-in interface extraction.
            if src not in _react_pkgs:
                if imp.default_local:
                    scope.external_imports[imp.default_local] = src
                for original, local in imp.specifiers:
                    scope.external_imports[local] = src
            continue
        ext = Path(src.split("?", 1)[0].split("#", 1)[0]).suffix.lower()
        if ext in _CSS_EXTS:
            css_path, err = resolve_web_asset(
                src,
                web_root=web_root,
                current_dir=resolved.parent,
                public_dir=public_dir,
                base_url=base_url,
            )
            if css_path is not None and css_path not in model.css_files:
                model.css_files.append(css_path)
            elif err and err != "remote":
                model.diagnostics.append(
                    Diagnostic(
                        level="warning",
                        message=err,
                        source=str(resolved),
                        line=imp.span.line,
                        column=imp.span.column,
                    )
                )
            continue
        if ext in _ASSET_EXTS:
            asset_path, err = resolve_web_asset(
                src,
                web_root=web_root,
                current_dir=resolved.parent,
                public_dir=public_dir,
                base_url=base_url,
            )
            if asset_path is not None and imp.default_local:
                model.asset_bindings[imp.default_local] = asset_path
            elif err and err != "remote":
                model.diagnostics.append(
                    Diagnostic(
                        level="warning",
                        message=err,
                        source=str(resolved),
                        line=imp.span.line,
                        column=imp.span.column,
                    )
                )
            continue
        target = _resolve_module_path(src, resolved.parent, web_root)
        if target is None:
            model.diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=f"local module not found: '{src}'",
                    source=str(resolved),
                    line=imp.span.line,
                    column=imp.span.column,
                )
            )
            continue
        sub = _load_react_module_graph(
            target, web_root, public_dir, model, visited, base_url=base_url, loaded_mods=loaded_mods
        )
        if sub is not None:
            target_id = str(target.resolve())
            if imp.default_local:
                scope.imports[imp.default_local] = (target_id, "default")
            for original, local in imp.specifiers:
                scope.imports[local] = (target_id, original)
            # Handle default/named import aliasing for components & constants.
            if imp.default_local and sub.default_export_name:
                orig = sub.default_export_name
                if orig in sub.components and imp.default_local != orig:
                    model.components[imp.default_local] = replace(sub.components[orig], name=imp.default_local)
            for orig_name, local_name in imp.specifiers:
                mapped_orig = sub.exported_names.get(orig_name, orig_name)
                if mapped_orig in sub.components and local_name != mapped_orig:
                    model.components[local_name] = replace(sub.components[mapped_orig], name=local_name)

    for c_name, c_def in mod.components.items():
        model.components[c_name] = c_def
    for k, v in mod.constants.items():
        model.module_constants[k] = v
    for k, fn in mod.functions.items():
        model.module_functions[k] = fn

    return mod


def parse_react_entry_file(
    entry_path: str | Path,
    *,
    base_url: str = "/",
) -> ReactAppModel:
    """Parse a .tsx/.jsx/.ts/.js React entry file into a shared ReactAppModel."""
    path = Path(entry_path).resolve()
    web_root = path.parent.parent if path.parent.name == "src" else path.parent
    pub = web_root / "public"
    public_dir = pub if pub.is_dir() else None
    model = ReactAppModel(title=path.stem, web_root=web_root, public_dir=public_dir, entry_module=str(path))
    entry_mod = _load_react_module_graph(
        path, web_root, public_dir, model, set(), base_url=base_url
    )
    if entry_mod is None:
        return model
    rendered = _find_create_root_render(entry_mod.statements)
    if isinstance(rendered, ReactElementNode) and rendered.is_component:
        model.root_component = rendered.tag
        model.root_tree = rendered
    elif rendered is not None:
        model.root_tree = rendered
    elif entry_mod.default_export_name and entry_mod.default_export_name in model.components:
        model.root_component = entry_mod.default_export_name
    elif len(model.components) == 1:
        model.root_component = next(iter(model.components))
    return model


def parse_react_html(
    html: str,
    base_dir: Path,
    *,
    public_dir: Path | None = None,
    base_url: str = "/",
) -> ReactAppModel:
    """Parse a React index.html referencing a local TSX/JSX/JS module entry."""
    web_root = base_dir.resolve()
    if public_dir is None:
        pub = web_root / "public"
        public_dir = pub if pub.is_dir() else None
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.string.strip() if soup.title and soup.title.string else "React App"
    model = ReactAppModel(title=title, web_root=web_root, public_dir=public_dir)

    for tag in soup.find_all(["link", "style"]):
        if tag.name == "link" and "stylesheet" in (tag.get("rel") or []):
            href = tag.get("href")
            if href and not is_remote_url(str(href)):
                css_path, err = resolve_web_asset(
                    str(href),
                    web_root=web_root,
                    current_dir=web_root,
                    public_dir=public_dir,
                    base_url=base_url,
                )
                if css_path is not None and css_path not in model.css_files:
                    model.css_files.append(css_path)
                elif err and err != "remote":
                    model.diagnostics.append(Diagnostic(level="warning", message=err))
        elif tag.name == "style" and tag.string:
            model.inline_css.append(tag.string)

    entry_scripts: list[Path] = []
    for tag in soup.find_all("script"):
        src = tag.get("src")
        if not src or is_remote_url(str(src)):
            continue
        resolved, err = resolve_web_asset(
            str(src),
            web_root=web_root,
            current_dir=web_root,
            public_dir=public_dir,
            base_url=base_url,
        )
        if resolved is not None:
            entry_scripts.append(resolved)
        elif err and err != "remote":
            model.diagnostics.append(Diagnostic(level="warning", message=err, tag="script"))

    if not entry_scripts:
        model.diagnostics.append(
            Diagnostic(level="warning", message="no local React entry script found in HTML")
        )
        return model

    entry_mod = _load_react_module_graph(
        entry_scripts[0], web_root, public_dir, model, set(), base_url=base_url
    )
    model.entry_module = str(entry_scripts[0].resolve())
    if entry_mod is not None:
        rendered = _find_create_root_render(entry_mod.statements)
        if isinstance(rendered, ReactElementNode) and rendered.is_component:
            model.root_component = rendered.tag
            model.root_tree = rendered
        elif rendered is not None:
            model.root_tree = rendered
        elif entry_mod.default_export_name and entry_mod.default_export_name in model.components:
            model.root_component = entry_mod.default_export_name
        elif len(model.components) == 1:
            model.root_component = next(iter(model.components))

    return model
