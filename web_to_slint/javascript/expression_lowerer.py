from __future__ import annotations

import math
import re
import sys

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from .function_lowerer import FunctionCompiler, FunctionFrame

from ..ir import (
    COLLECTION_ITEM,
    Diagnostic,
    IRBinaryExpr,
    IRCallExpr,
    IRCollectionExpr,
    IRCollectionStage,
    IRExpr,
    IRFieldAccessExpr,
    IRIndexExpr,
    IRLetValueExpr,
    IRJsonParseExpr,
    IRListConcatExpr,
    IRListLiteralExpr,
    IRLiteralExpr,
    IRNode,
    IRStructLiteralExpr,
    IRTemplateExpr,
    IRTernaryExpr,
    IRType,
    IRUnaryExpr,
    IRUnsupportedExpr,
    IRVarRefExpr,
)
from .registry import JSMappingRegistry, get_js_mapping_registry
from .script_ast import (
    JS_UNDEFINED,
    JSArrayLiteral,
    JSArrayPattern,
    JSArrowFunc,
    JSAssignExpr,
    JSBinaryExpr,
    JSCallExpr,
    JSDestructVarDecl,
    JSExpr,
    JSFuncDecl,
    JSIdent,
    JSLetExpr,
    JSLiteral,
    JSMemberExpr,
    JSNewExpr,
    JSObjectLiteral,
    JSObjectPattern,
    JSReturnStmt,
    JSSpreadElement,
    JSTemplateLiteral,
    JSTernaryExpr,
    JSUnaryExpr,
    JSUnsupportedExpr,
    JSUpdateExpr,
    JSVarDecl,
    SourceSpan,
    static_member_key,
)
from .struct_types import (
    StructRegistry, bind_destructuring_pattern, coerce_value, field_expr, has_value,
    nullable_value, own_property, select_present,
)
from .type_infer import infer_expr_type, unify_types


class _UnsetType:
    pass


_UNSET = _UnsetType()
_JS_WHITESPACE = (
    "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
    "\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)


@dataclass
class StaticDictLookup:
    """Represents a runtime string key lookup into a compile-time static dictionary."""

    dict_data: dict[str, Any]
    key_expr: IRExpr
    key_type: IRType
    span: SourceSpan


@dataclass
class JSLoweringEnv:
    """Mutable lowering context shared by expression, action, and DOM lowerers."""

    state_vars: dict[str, IRType] = field(default_factory=dict)
    const_vars: dict[str, IRType] = field(default_factory=dict)
    local_exprs: dict[str, tuple[IRExpr, IRType]] = field(default_factory=dict)
    object_bindings: dict[tuple[str, str], tuple[IRExpr, IRType]] = field(default_factory=dict)
    local_mutated_deps: dict[str, set[str]] = field(default_factory=dict)
    static_values: dict[str, Any] = field(default_factory=dict)
    local_dict_lookups: dict[str, StaticDictLookup] = field(default_factory=dict)
    unsupported_locals: set[str] = field(default_factory=set)
    dom_refs: dict[str, IRNode] = field(default_factory=dict)
    dom_list_refs: dict[str, list[IRNode]] = field(default_factory=dict)
    functions: dict[str, JSFuncDecl | JSArrowFunc] = field(default_factory=dict)
    diagnostics: list[Diagnostic] = field(default_factory=list)
    seen_diagnostics: set[tuple[str, str | None, int | None, int | None, str]] = field(
        default_factory=set
    )
    js_registry: JSMappingRegistry = field(default_factory=get_js_mapping_registry)
    struct_registry: StructRegistry | None = None
    mutated_text_nodes: set[int] = field(default_factory=set)
    active_event_param: str | None = None
    active_event_target_node: IRNode | None = None
    active_event_target_type: IRType | None = None
    call_stack: set[str] = field(default_factory=set)
    in_foreach_callback: bool = False
    non_empty_list_guards: set[str] = field(default_factory=set)
    pure_functions: FunctionCompiler | None = None
    function_frame: FunctionFrame | None = None
    module_id: str | None = None
    strict_pure: bool = False
    collection_target: bool = False
    virtual_objects: set[str] = field(default_factory=set)
    closed_action_structs: frozenset[str] = frozenset()
    # Track excluded nullish tags for chained narrowing (e.g. x === undefined ? ... : x === null ? ... : x).
    json_narrowing: dict[tuple[str, ...], IRType] = field(default_factory=dict)
    inspect_json: bool = False
    inspect_presence: bool = False
    json_return_hint: IRType | None = None
    narrowed_absences: dict[tuple[str, ...], frozenset[str]] = field(default_factory=dict)
    legacy_inline_functions: bool = False
    render_bindings: dict[str, tuple[IRExpr, IRType]] | None = None

    # Hooks supplied by dom_lowerer (keeps expression/action lowerers decoupled from DOM indexing).
    ensure_dom_text_state: Callable[[IRNode], str] | None = None
    ensure_dom_value_state: Callable[[IRNode], str] | None = None
    ensure_dom_checked_state: Callable[[IRNode], str] | None = None
    ensure_dom_disabled_state: Callable[[IRNode], str] | None = None
    ensure_dom_class_state: Callable[[IRNode, str], str] | None = None
    ensure_dom_style_state: Callable[[IRNode, str], tuple[str, IRType] | None] | None = None
    ensure_dom_display_state: Callable[[IRNode], str] | None = None
    ensure_select_index_state: Callable[[IRNode], str] | None = None
    record_classname_assignment: Callable[[IRNode, set[str], list[Any]], None] | None = None
    alloc_scratch_state: Callable[[str, IRType, IRExpr], str] | None = None
    resolve_inline_dom: Callable[[JSExpr], IRNode | None] | None = None
    resolve_inline_dom_list: Callable[[JSExpr], list[IRNode] | None] | None = None

    def diag(
        self,
        level: str,
        message: str,
        span: SourceSpan | None = None,
        tag: str | None = None,
    ) -> None:
        norm_level = "warning" if level != "info" else "info"
        src = span.file if span else None
        line = span.line if span else None
        col = span.column if span else None
        dedup_key = (norm_level, src, line, col, message)
        if dedup_key in self.seen_diagnostics:
            return
        self.seen_diagnostics.add(dedup_key)
        self.diagnostics.append(
            Diagnostic(
                level=norm_level,
                message=message,
                tag=tag,
                source=src,
                line=line,
                column=col,
            )
        )

    def var_types(self) -> dict[str, IRType]:
        merged: dict[str, IRType] = {}
        merged.update(self.const_vars)
        merged.update(self.state_vars)
        for k, (_, vt) in self.local_exprs.items():
            merged[k] = vt
        return merged


def contains_unsupported(expr: IRExpr) -> bool:
    """Return True if an IRExpr contains any IRUnsupportedExpr node."""
    if isinstance(expr, IRUnsupportedExpr):
        return True
    if isinstance(expr, IRUnaryExpr):
        return contains_unsupported(expr.operand)
    if isinstance(expr, IRBinaryExpr):
        return contains_unsupported(expr.left) or contains_unsupported(expr.right)
    if isinstance(expr, IRTernaryExpr):
        return (
            contains_unsupported(expr.condition)
            or contains_unsupported(expr.when_true)
            or contains_unsupported(expr.when_false)
        )
    if isinstance(expr, IRTemplateExpr):
        return any(
            not isinstance(p, str) and contains_unsupported(p) for p in expr.parts
        )
    if isinstance(expr, IRCallExpr):
        return any(contains_unsupported(a) for a in expr.args)
    if isinstance(expr, IRIndexExpr):
        return contains_unsupported(expr.target) or contains_unsupported(expr.index)
    if isinstance(expr, IRFieldAccessExpr):
        return contains_unsupported(expr.target)
    if isinstance(expr, IRListLiteralExpr):
        return any(contains_unsupported(item) for item in expr.items)
    if isinstance(expr, IRListConcatExpr):
        return any(contains_unsupported(item) for item, _ in expr.parts)
    if isinstance(expr, IRCollectionExpr):
        if contains_unsupported(expr.source):
            return True
        for stage in expr.stages:
            if stage.expression is not None and contains_unsupported(stage.expression):
                return True
            if stage.initial is not None and contains_unsupported(stage.initial):
                return True
            if stage.order is not None and contains_unsupported(stage.order.descending):
                return True
        return False
    if isinstance(expr, IRStructLiteralExpr):
        return any(contains_unsupported(v) for v in expr.fields.values())
    return False


def _is_static_nullish(val: Any) -> bool:
    return val is None or val is JS_UNDEFINED


def _is_static_scalar(val: Any) -> bool:
    return _is_static_nullish(val) or isinstance(val, (bool, int, float, str))


def _static_to_ir(val: Any) -> tuple[IRExpr, IRType] | None:
    if isinstance(val, bool):
        return IRLiteralExpr(val, IRType.bool()), IRType.bool()
    if isinstance(val, int):
        return IRLiteralExpr(val, IRType.int()), IRType.int()
    if isinstance(val, float):
        return IRLiteralExpr(val, IRType.float()), IRType.float()
    if isinstance(val, str):
        return IRLiteralExpr(val, IRType.string()), IRType.string()
    if _is_static_nullish(val):
        return IRLiteralExpr(None, IRType.void()), IRType.void()
    return None


def _js_replace_sub(text: str, start: int, end: int, replacement: str) -> str:
    """ECMA-262 GetSubstitution for string-search replaceAll ($$, $&, $`, $')."""
    if "$" not in replacement:
        return replacement
    out: list[str] = []
    i = 0
    n = len(replacement)
    while i < n:
        ch = replacement[i]
        if ch == "$" and i + 1 < n:
            nxt = replacement[i + 1]
            if nxt == "$":
                out.append("$")
            elif nxt == "&":
                out.append(text[start:end])
            elif nxt == "`":
                out.append(text[:start])
            elif nxt == "'":
                out.append(text[end:])
            else:
                out.append("$")
                out.append(nxt)
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _js_replace_all(text: str, search: str, replacement: str) -> str | None:
    """Exact ECMA-262 String.prototype.replaceAll for string search patterns."""
    if search == "":
        if any(ord(c) > 0xFFFF for c in text):
            return None
        out = [_js_replace_sub(text, 0, 0, replacement)]
        for i, ch in enumerate(text):
            out.append(ch)
            out.append(_js_replace_sub(text, i + 1, i + 1, replacement))
        return "".join(out)
    out = []
    pos = 0
    step = len(search)
    while True:
        found = text.find(search, pos)
        if found < 0:
            out.append(text[pos:])
            break
        out.append(text[pos:found])
        out.append(_js_replace_sub(text, found, found + step, replacement))
        pos = found + step
    return "".join(out)


def _static_strict_eq(lv: Any, rv: Any) -> bool:
    if lv is JS_UNDEFINED or rv is JS_UNDEFINED:
        return lv is JS_UNDEFINED and rv is JS_UNDEFINED
    if lv is None or rv is None:
        return lv is None and rv is None
    if isinstance(lv, bool) != isinstance(rv, bool):
        return False
    return bool(lv == rv)


def is_static_truthy(val: Any) -> bool:
    """JavaScript truthiness for compile-time static values."""
    if _is_static_nullish(val) or val is False:
        return False
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0 and val == val
    if isinstance(val, str):
        return val != ""
    if isinstance(val, (dict, list, IRNode)):
        return True
    return bool(val)


def _node_text_is_static(node: IRNode, env: JSLoweringEnv) -> bool:
    if id(node) in env.mutated_text_nodes:
        return False
    if node.dynamic_text is not None:
        return False
    return True


def _substitute_expr(expr: JSExpr, param_map: dict[str, JSExpr]) -> JSExpr:
    if isinstance(expr, JSIdent):
        return param_map.get(expr.name, expr)
    if isinstance(expr, JSMemberExpr):
        return JSMemberExpr(
            _substitute_expr(expr.obj, param_map),
            expr.prop,
            expr.computed,
            expr.span,
            index_expr=(
                _substitute_expr(expr.index_expr, param_map)
                if expr.index_expr is not None
                else None
            ),
            optional=expr.optional,
            chain_boundary=expr.chain_boundary,
        )
    if isinstance(expr, JSSpreadElement):
        return JSSpreadElement(_substitute_expr(expr.argument, param_map), expr.span)
    if isinstance(expr, JSObjectLiteral):
        return JSObjectLiteral(
            [(k, _substitute_expr(v, param_map)) for k, v in expr.entries],
            expr.span,
        )
    if isinstance(expr, JSArrayLiteral):
        return replace(expr, elements=[_substitute_expr(el, param_map) for el in expr.elements])
    if isinstance(expr, JSCallExpr):
        return replace(
            expr,
            callee=_substitute_expr(expr.callee, param_map),
            args=[_substitute_expr(a, param_map) for a in expr.args],
        )
    if isinstance(expr, JSNewExpr):
        return JSNewExpr(
            _substitute_expr(expr.callee, param_map),
            [_substitute_expr(a, param_map) for a in expr.args],
            expr.span,
        )
    if isinstance(expr, JSUnaryExpr):
        return JSUnaryExpr(expr.op, _substitute_expr(expr.arg, param_map), expr.span)
    if isinstance(expr, JSUpdateExpr):
        return JSUpdateExpr(
            expr.op, _substitute_expr(expr.arg, param_map), expr.prefix, expr.span
        )
    if isinstance(expr, JSBinaryExpr):
        return JSBinaryExpr(
            expr.op,
            _substitute_expr(expr.left, param_map),
            _substitute_expr(expr.right, param_map),
            expr.span,
        )
    if isinstance(expr, JSAssignExpr):
        return JSAssignExpr(
            expr.op,
            _substitute_expr(expr.left, param_map),
            _substitute_expr(expr.right, param_map),
            expr.span,
        )
    if isinstance(expr, JSTernaryExpr):
        return JSTernaryExpr(
            _substitute_expr(expr.test, param_map),
            _substitute_expr(expr.consequent, param_map),
            _substitute_expr(expr.alternate, param_map),
            expr.span,
        )
    if isinstance(expr, JSTemplateLiteral):
        return JSTemplateLiteral(
            [
                p if isinstance(p, str) else _substitute_expr(p, param_map)
                for p in expr.parts
            ],
            expr.span,
        )
    return expr


def _js_str(val: Any) -> str:
    if val is JS_UNDEFINED:
        return "undefined"
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, float) and val.is_integer():
        return str(int(val))
    return str(val)


def _eval_static_cb(
    cb: JSArrowFunc,
    args: list[Any],
    env: JSLoweringEnv,
) -> tuple[bool, Any]:
    """Evaluate a pure compile-time callback over static collection elements."""
    saved_static = dict(env.static_values)
    saved_locals = dict(env.local_exprs)
    saved_dom = dict(env.dom_refs)
    saved_dom_lists = dict(env.dom_list_refs)
    try:
        pat_map = dict(cb.param_patterns) if cb.param_patterns else {}
        for p_idx, p_name in enumerate(cb.params):
            val = args[p_idx] if p_idx < len(args) else JS_UNDEFINED
            if p_idx in pat_map:
                if not isinstance(val, (dict, list)):
                    return False, None
                bs, ok = bind_destructuring_pattern(
                    pat_map[p_idx],
                    IRLiteralExpr(None, IRType.unknown()),
                    IRType.unknown(),
                    env.struct_registry,
                    lambda *_a, **_kw: None,
                    cb.span,
                    static_source=val,
                    has_static=True,
                    eval_default_fn=lambda de: (
                        lambda r: (
                            r[0],
                            r[1],
                            _static_to_ir(r[1])[0] if r[0] and _static_to_ir(r[1]) else None,
                            _static_to_ir(r[1])[1] if r[0] and _static_to_ir(r[1]) else IRType.unknown(),
                        )
                    )(try_eval_static(de, env)),
                )
                if not ok:
                    return False, None
                for b_nm, b_ir, b_t, b_sv, _ in bs:
                    env.dom_refs.pop(b_nm, None)
                    env.dom_list_refs.pop(b_nm, None)
                    env.static_values[b_nm] = b_sv
                    if b_t.kind != "unknown" and not _is_static_nullish(b_sv):
                        env.local_exprs[b_nm] = (b_ir, b_t)
                    else:
                        env.local_exprs.pop(b_nm, None)
            else:
                env.dom_refs.pop(p_name, None)
                env.dom_list_refs.pop(p_name, None)
                env.static_values[p_name] = val
                sc = _static_to_ir(val)
                if sc is not None and not _is_static_nullish(val):
                    env.local_exprs[p_name] = sc
                else:
                    env.local_exprs.pop(p_name, None)
        if not isinstance(cb.body, list):
            return try_eval_static(cb.body, env)
        for st in cb.body:
            if isinstance(st, JSVarDecl) and st.init is not None:
                ok, sv = try_eval_static(st.init, env)
                if not ok:
                    return False, None
                env.static_values[st.name] = sv
                sc = _static_to_ir(sv)
                if sc is not None and not _is_static_nullish(sv):
                    env.local_exprs[st.name] = sc
                else:
                    env.local_exprs.pop(st.name, None)
            elif isinstance(st, JSDestructVarDecl):
                ok, sv = try_eval_static(st.init, env)
                if not ok or not isinstance(sv, (dict, list)):
                    return False, None
                bs, b_ok = bind_destructuring_pattern(
                    st.pattern,
                    IRLiteralExpr(None, IRType.unknown()),
                    IRType.unknown(),
                    env.struct_registry,
                    lambda *_a, **_kw: None,
                    st.span,
                    static_source=sv,
                    has_static=True,
                    eval_default_fn=lambda de: (
                        lambda r: (
                            r[0],
                            r[1],
                            _static_to_ir(r[1])[0] if r[0] and _static_to_ir(r[1]) else None,
                            _static_to_ir(r[1])[1] if r[0] and _static_to_ir(r[1]) else IRType.unknown(),
                        )
                    )(try_eval_static(de, env)),
                )
                if not b_ok:
                    return False, None
                for b_nm, b_ir, b_t, b_sv, _ in bs:
                    env.static_values[b_nm] = b_sv
                    if b_t.kind != "unknown" and not _is_static_nullish(b_sv):
                        env.local_exprs[b_nm] = (b_ir, b_t)
                    else:
                        env.local_exprs.pop(b_nm, None)
            elif isinstance(st, JSReturnStmt):
                if st.value is None:
                    return True, JS_UNDEFINED
                return try_eval_static(st.value, env)
            else:
                return False, None
        return True, JS_UNDEFINED
    finally:
        env.static_values = saved_static
        env.local_exprs = saved_locals
        env.dom_refs = saved_dom
        env.dom_list_refs = saved_dom_lists


def _lift_static_list_to_ir(
    st_val: list[Any],
    env: JSLoweringEnv,
    span: SourceSpan,
    *,
    expected_type: IRType | None = None,
    struct_hint: str = "List",
) -> tuple[IRExpr, IRType]:
    if not st_val:
        if (
            expected_type is not None
            and expected_type.kind == "list"
            and expected_type.element_type is not None
            and expected_type.element_type.kind != "unknown"
        ):
            if env.struct_registry is not None:
                env.struct_registry.materialize_type(expected_type)
            return IRListLiteralExpr([], expected_type.element_type), expected_type
        env.diag(
            "warning",
            "empty array literal '[]' requires an explicit element type (e.g., useState<Item[]>([]))",
            span,
        )
        return (
            IRUnsupportedExpr("[]", "untyped empty array literal", IRType.unknown(), reported=True),
            IRType.unknown(),
        )
    if env.struct_registry is None:
        return (
            IRUnsupportedExpr("JSArrayLiteral", "non-scalar literal unsupported at runtime", IRType.unknown(), reported=True),
            IRType.unknown(),
        )
    reg = env.struct_registry
    if all(isinstance(v, dict) for v in st_val):
        first_keys = list(st_val[0].keys())
        if any(list(v.keys()) != first_keys and set(v.keys()) != set(first_keys) for v in st_val[1:]):
            env.diag("warning", "inconsistent object keys across array literal elements", span)
            return (
                IRUnsupportedExpr("[...]", "inconsistent object keys", IRType.unknown(), reported=True),
                IRType.unknown(),
            )
        rows_typed: list[dict[str, tuple[IRExpr, IRType]]] = []
        merged_types: dict[str, IRType] = {}
        for row_d in st_val:
            rt = _lower_static_dict_to_typed_fields(row_d, reg, struct_hint)
            if rt is None:
                env.diag("warning", "array element contains unsupported non-scalar value", span)
                return (
                    IRUnsupportedExpr("[...]", "unsupported array element", IRType.unknown(), reported=True),
                    IRType.unknown(),
                )
            rows_typed.append(rt)
            for k, (_, t) in rt.items():
                merged_types[k] = t if k not in merged_types else unify_types(merged_types[k], t)
        if (
            expected_type is not None
            and expected_type.kind == "list"
            and expected_type.element_type
            and expected_type.element_type.kind == "struct"
            and expected_type.element_type.struct_name
        ):
            s_name = expected_type.element_type.struct_name
            reg.materialize_type(expected_type)
            for rt in rows_typed:
                err = reg.validate_object_fields(s_name, rt)
                if err is not None:
                    env.diag("warning", err, span)
                    return IRUnsupportedExpr("[...]", err, expected_type, reported=True), expected_type
        else:
            s_name = reg.register_inferred(struct_hint, {k: merged_types[k] for k in first_keys})
        items_ir = [IRStructLiteralExpr(s_name, {k: rt[k][0] for k in first_keys}) for rt in rows_typed]
        return IRListLiteralExpr(items_ir, IRType.struct_ref(s_name)), IRType.list_of(IRType.struct_ref(s_name))
    items_sc: list[IRExpr] = []
    elem_t: IRType | None = None
    for v in st_val:
        conv = _static_to_ir(v) if not _is_static_nullish(v) else None
        if conv is None:
            env.diag("warning", "unsupported element inside array literal", span)
            return IRUnsupportedExpr("[...]", "unsupported array element", IRType.unknown(), reported=True), IRType.unknown()
        items_sc.append(conv[0])
        elem_t = conv[1] if elem_t is None else unify_types(elem_t, conv[1])
    et = elem_t or IRType.unknown()
    return IRListLiteralExpr(items_sc, et), IRType.list_of(et)


# JavaScript Number constants have IEEE 754 binary64 values.
_NUMERIC_CONSTANTS = {
    "Math": {
        "E": math.e, "PI": math.pi, "LN2": math.log(2), "LN10": math.log(10),
        "LOG2E": math.log2(math.e), "LOG10E": math.log10(math.e),
        "SQRT1_2": float.fromhex("0x1.6a09e667f3bcdp-1"), "SQRT2": math.sqrt(2),
    },
    "Number": {
        "EPSILON": sys.float_info.epsilon, "MAX_VALUE": sys.float_info.max,
        "MIN_VALUE": float.fromhex("0x0.0000000000001p-1022"),
        "MAX_SAFE_INTEGER": 9007199254740991.0, "MIN_SAFE_INTEGER": -9007199254740991.0,
        "POSITIVE_INFINITY": math.inf, "NEGATIVE_INFINITY": -math.inf, "NaN": math.nan,
    },
}


def _unshadowed(name: str, env: JSLoweringEnv) -> bool:
    return not (
        name in env.local_exprs or name in env.unsupported_locals or name in env.virtual_objects
        or name in env.const_vars or name in env.static_values or name in env.state_vars or name in env.functions
        or (env.pure_functions is not None and env.pure_functions.shadows_builtin(name, env))
    )


def _number_literal(value: int | float) -> int | float:
    if isinstance(value, float) and -(2**31) <= value < 2**31 and value.is_integer():
        if value != 0 or math.copysign(1.0, value) > 0:
            return int(value)
    if isinstance(value, int) and not -(2**31) <= value < 2**31:
        try:
            return float(value)
        except OverflowError:
            return math.inf if value > 0 else -math.inf
    return value


def _native_numeric_literal(expr: JSExpr, env: JSLoweringEnv):
    if isinstance(expr, JSLiteral) and expr.kind in ("int", "float"):
        return _number_literal(expr.value)
    if isinstance(expr, JSUnaryExpr) and expr.op == "-" and isinstance(expr.arg, JSLiteral):
        if expr.arg.kind in ("int", "float"):
            return -0.0 if expr.arg.value == 0 else _number_literal(-expr.arg.value)
    if isinstance(expr, JSIdent) and expr.name in ("NaN", "Infinity") and _unshadowed(expr.name, env):
        return math.nan if expr.name == "NaN" else math.inf
    if isinstance(expr, JSMemberExpr) and isinstance(expr.obj, JSIdent):
        namespace = _NUMERIC_CONSTANTS.get(expr.obj.name)
        if namespace is not None and _unshadowed(expr.obj.name, env):
            return namespace.get(static_member_key(expr), _UNSET)
    return _UNSET


_STATIC_UTC_ISO_RE = re.compile(
    r"^(?:[+-]\d{6}|\d{4})(?:-\d{2}(?:-\d{2})?)?(?:T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:[Zz]|[+-]\d{2}:\d{2}))?$"
)


def _is_static_utc_iso(raw: str) -> bool:
    """Return True when an ISO string is strictly UTC (date-only or explicit Z/±HH:MM offset)."""
    if "T" not in raw:
        return True
    return bool(_STATIC_UTC_ISO_RE.match(raw))


_DATE_UTC_GETTERS = {
    "getUTCFullYear": "date.get_utc_full_year",
    "getUTCMonth": "date.get_utc_month",
    "getUTCDate": "date.get_utc_date",
    "getUTCDay": "date.get_utc_day",
    "getUTCHours": "date.get_utc_hours",
    "getUTCMinutes": "date.get_utc_minutes",
    "getUTCSeconds": "date.get_utc_seconds",
    "getUTCMilliseconds": "date.get_utc_milliseconds",
}

_DATE_LOCAL_GETTERS = {
    "getFullYear": "date.get_local_full_year",
    "getMonth": "date.get_local_month",
    "getDate": "date.get_local_date",
    "getDay": "date.get_local_day",
    "getHours": "date.get_local_hours",
    "getMinutes": "date.get_local_minutes",
    "getSeconds": "date.get_local_seconds",
    "getMilliseconds": "date.get_local_milliseconds",
    "getTimezoneOffset": "date.get_timezone_offset",
}

DATE_MUTATOR_BUILTINS: dict[str, tuple[str, int, int]] = {
    "setTime": ("date.set_time", 1, 1),
    "setUTCFullYear": ("date.set_utc_full_year", 1, 3),
    "setUTCMonth": ("date.set_utc_month", 1, 2),
    "setUTCDate": ("date.set_utc_date", 1, 1),
    "setUTCHours": ("date.set_utc_hours", 1, 4),
    "setUTCMinutes": ("date.set_utc_minutes", 1, 3),
    "setUTCSeconds": ("date.set_utc_seconds", 1, 2),
    "setUTCMilliseconds": ("date.set_utc_milliseconds", 1, 1),
    "setFullYear": ("date.set_local_full_year", 1, 3),
    "setMonth": ("date.set_local_month", 1, 2),
    "setDate": ("date.set_local_date", 1, 1),
    "setHours": ("date.set_local_hours", 1, 4),
    "setMinutes": ("date.set_local_minutes", 1, 3),
    "setSeconds": ("date.set_local_seconds", 1, 2),
    "setMilliseconds": ("date.set_local_milliseconds", 1, 1),
}


def _is_local_storage_ref(expr: JSExpr, env: JSLoweringEnv) -> bool:
    if isinstance(expr, JSIdent) and expr.name == "localStorage" and _unshadowed("localStorage", env):
        return True
    if (
        isinstance(expr, JSMemberExpr)
        and not expr.optional
        and static_member_key(expr) == "localStorage"
        and isinstance(expr.obj, JSIdent)
        and expr.obj.name == "window"
        and _unshadowed("window", env)
    ):
        return True
    return False


def _lower_env_api_call(
    expr: JSCallExpr,
    env: JSLoweringEnv,
    expected_type: IRType | None,
) -> tuple[IRExpr, IRType] | None:
    """Lower dual-target Rust environment APIs (Date, Math.random, JSON, localStorage, radix/string)."""
    callee = expr.callee
    if not isinstance(callee, JSMemberExpr) or callee.optional:
        return None
    method = static_member_key(callee)
    if method is None:
        return None

    # Math.random()
    if isinstance(callee.obj, JSIdent) and callee.obj.name == "Math" and method == "random" and _unshadowed("Math", env):
        if expr.args:
            return _type_error(expr, env, "Math.random() takes no arguments")
        return IRCallExpr("env.random.next_f64", []), IRType.float()

    # Date.now() / Date.UTC(...) / Date.parse(...)
    if isinstance(callee.obj, JSIdent) and callee.obj.name == "Date" and _unshadowed("Date", env):
        if method == "now":
            if expr.args:
                return _type_error(expr, env, "Date.now() takes no arguments")
            return IRCallExpr("date.now", []), IRType.float()
        if method == "UTC":
            if not (1 <= len(expr.args) <= 7):
                return _type_error(expr, env, "Date.UTC() requires 1 to 7 numeric arguments")
            lowered = [lower_js_expr(a, env) for a in expr.args]
            if any(contains_unsupported(a) for a, _ in lowered):
                return next((a, t) for a, t in lowered if contains_unsupported(a))
            numbers = [_to_number(value, t, env, expr.span) for value, t in lowered]
            if any(number is None for number in numbers):
                return _type_error(expr, env, "Date.UTC() requires numeric arguments or coercible primitives")
            return IRCallExpr("date.utc", [number[0] for number in numbers]), IRType.float()
        if method == "parse":
            if len(expr.args) != 1:
                return _type_error(expr, env, "Date.parse() requires exactly 1 string argument")
            arg_ir, arg_t = lower_js_expr(expr.args[0], env)
            if contains_unsupported(arg_ir):
                return arg_ir, IRType.float()
            if arg_t.kind != "string":
                return _type_error(expr, env, "Date.parse() requires a string argument")
            if isinstance(arg_ir, IRLiteralExpr) and isinstance(arg_ir.value, str) and _is_static_utc_iso(arg_ir.value):
                return IRCallExpr("date.parse_utc", [arg_ir]), IRType.float()
            return IRCallExpr("date.parse_local", [arg_ir]), IRType.float()
        return _type_error(expr, env, f"unsupported Date static method 'Date.{method}()'")

    # JSON.stringify(...) / JSON.parse(...)
    if isinstance(callee.obj, JSIdent) and callee.obj.name == "JSON" and _unshadowed("JSON", env):
        if method == "stringify":
            if len(expr.args) != 1:
                return _type_error(expr, env, "JSON.stringify() supports a single value argument (replacer and space arguments are unsupported)")
            val_ir, val_t = lower_js_expr(expr.args[0], env)
            if contains_unsupported(val_ir):
                return val_ir, IRType.string()
            if val_t.kind == "undefined" or (val_t.kind == "nullable" and "undefined" in val_t.absence):
                return _type_error(expr, env, "top-level JSON.stringify() of undefined or a potentially undefined value may return undefined rather than a string")
            if val_t.kind != "null" and (
                env.struct_registry is None or
                not env.struct_registry.is_resolved(val_t, allow_undefined_fields=env.collection_target)
            ):
                return _type_error(expr, env, f"JSON.stringify() requires a statically resolved value type, got '{val_t}'")
            return IRCallExpr("env.json.stringify", [val_ir]), IRType.string()
        if method == "parse":
            if len(expr.args) != 1:
                return _type_error(expr, env, "JSON.parse() supports a single JSON string argument (reviver is unsupported)")
            raw_ir, raw_t = lower_js_expr(expr.args[0], env)
            if contains_unsupported(raw_ir):
                return raw_ir, IRType.unknown()
            if raw_t.kind != "string":
                return _type_error(expr, env, "JSON.parse() requires a string argument")
            target_t = IRType("json") if env.inspect_json else (expr.type_hint or expected_type)
            if target_t is None or env.struct_registry is None or not env.struct_registry.is_resolved(target_t):
                return _type_error(
                    expr,
                    env,
                    "JSON.parse() requires a statically known target type (add a TypeScript type annotation or 'as Type' assertion)",
                )
            env.struct_registry.materialize_type(target_t)
            return IRJsonParseExpr(raw_ir, target_t), target_t
        return _type_error(expr, env, f"unsupported JSON method 'JSON.{method}()'")

    # localStorage.getItem(...) / window.localStorage.getItem(...)
    if _is_local_storage_ref(callee.obj, env):
        if method == "getItem":
            if len(expr.args) != 1:
                return _type_error(expr, env, "localStorage.getItem() requires 1 string key argument")
            key_ir, key_t = lower_js_expr(expr.args[0], env)
            if contains_unsupported(key_ir):
                return key_ir, IRType.nullable(IRType.string(), "null")
            if key_t.kind != "string":
                return _type_error(expr, env, "localStorage.getItem() requires a string key")
            return IRCallExpr("env.storage.get", [key_ir]), IRType.nullable(IRType.string(), "null")
        if method in ("setItem", "removeItem", "clear"):
            return _type_error(
                expr,
                env,
                f"localStorage.{method}() is a post-commit persistence side effect and is only supported as a statement in a hosted useEffect",
            )
        return _type_error(expr, env, f"unsupported localStorage method 'localStorage.{method}()'")

    # Receiver-typed methods: Date instance, Number.toString(radix), String.slice/padStart/padEnd/split
    if method in (
        *_DATE_UTC_GETTERS,
        *_DATE_LOCAL_GETTERS,
        *DATE_MUTATOR_BUILTINS,
        "getTime", "valueOf", "toISOString", "toUTCString", "toDateString",
        "toLocaleDateString", "toLocaleString", "toLocaleTimeString",
        "toString", "slice", "padStart", "padEnd", "split", "join", "localeCompare",
    ):
        prev_len = len(env.diagnostics)
        prev_seen = set(env.seen_diagnostics)
        recv_ir, recv_t = lower_js_expr(callee.obj, env)
        if contains_unsupported(recv_ir):
            if recv_t.kind == "date" or isinstance(callee.obj, JSNewExpr):
                return recv_ir, IRType.unknown()
            del env.diagnostics[prev_len:]
            env.seen_diagnostics = prev_seen
            return None

        if recv_t.kind == "date":
            if method in ("getTime", "valueOf"):
                if expr.args:
                    return _type_error(expr, env, f"Date.{method}() takes no arguments")
                return IRCallExpr("date.get_time", [recv_ir]), IRType.float()
            if method in _DATE_UTC_GETTERS:
                if expr.args:
                    return _type_error(expr, env, f"Date.{method}() takes no arguments")
                return IRCallExpr(_DATE_UTC_GETTERS[method], [recv_ir]), IRType.float()
            if method in _DATE_LOCAL_GETTERS:
                if expr.args:
                    return _type_error(expr, env, f"Date.{method}() takes no arguments")
                return IRCallExpr(_DATE_LOCAL_GETTERS[method], [recv_ir]), IRType.float()
            if method == "toISOString":
                if expr.args:
                    return _type_error(expr, env, "Date.toISOString() takes no arguments")
                return IRCallExpr("date.to_iso_string", [recv_ir]), IRType.string()
            if method == "toUTCString":
                if expr.args:
                    return _type_error(expr, env, "Date.toUTCString() takes no arguments")
                return IRCallExpr("date.to_utc_string", [recv_ir]), IRType.string()
            if method == "toDateString":
                if expr.args:
                    return _type_error(expr, env, "Date.toDateString() takes no arguments")
                return IRCallExpr("date.to_date_string", [recv_ir]), IRType.string()
            if method in ("toLocaleDateString", "toLocaleString", "toLocaleTimeString"):
                if method == "toLocaleDateString" and len(expr.args) == 2:
                    locale_ok, locale = try_eval_static(expr.args[0], env)
                    options_ok, options = try_eval_static(expr.args[1], env)
                    if locale_ok and locale == "en-US" and options_ok and isinstance(options, dict):
                        month = options.get("month")
                        if (options.keys() == {"month", "day", "timeZone"}
                                and month in ("short", "long") and options["day"] == "numeric"
                                and options["timeZone"] == "UTC"):
                            return IRCallExpr("date.locale_month_day_utc", [
                                recv_ir, IRLiteralExpr(month == "long", IRType.bool()),
                            ]), IRType.string()
                return _type_error(
                    expr,
                    env,
                    f"Date.{method}() depends on Intl locale data and is unsupported; format explicitly with calendar getters or toISOString()",
                )
            if method in DATE_MUTATOR_BUILTINS:
                return _type_error(
                    expr,
                    env,
                    f"Date mutation '.{method}()' is only supported as a statement on an unaliased local Date variable",
                )
            return _type_error(expr, env, f"unsupported Date method '.{method}()'")

        if recv_t.kind in ("int", "float") and method == "toString":
            if not expr.args:
                return IRCallExpr("str", [recv_ir]), IRType.string()
            if len(expr.args) != 1:
                return _type_error(expr, env, "Number.toString() takes at most 1 radix argument")
            rad_ir, rad_t = lower_js_expr(expr.args[0], env)
            if contains_unsupported(rad_ir):
                return rad_ir, IRType.string()
            if rad_t.kind == "undefined":
                return IRCallExpr("str", [recv_ir]), IRType.string()
            if rad_t.kind not in ("int", "float"):
                return _type_error(expr, env, "Number.toString() radix must be numeric")
            if isinstance(rad_ir, IRLiteralExpr) and rad_ir.value == 10:
                return IRCallExpr("str", [recv_ir]), IRType.string()
            return IRCallExpr("num.to_radix_string", [recv_ir, rad_ir]), IRType.string()

        if recv_t.kind == "string":
            if method == "slice":
                if not (1 <= len(expr.args) <= 2):
                    return _type_error(expr, env, "String.slice() requires 1 or 2 numeric arguments")
                a0, t0 = lower_js_expr(expr.args[0], env)
                if contains_unsupported(a0):
                    return a0, IRType.string()
                if t0.kind not in ("int", "float"):
                    return _type_error(expr, env, "String.slice() indices must be numeric")
                if len(expr.args) == 2:
                    a1, t1 = lower_js_expr(expr.args[1], env)
                    if contains_unsupported(a1):
                        return a1, IRType.string()
                    if t1.kind == "undefined":
                        return IRCallExpr("str.slice", [recv_ir, a0]), IRType.string()
                    if t1.kind not in ("int", "float"):
                        return _type_error(expr, env, "String.slice() end index must be numeric")
                    return IRCallExpr("str.slice", [recv_ir, a0, a1]), IRType.string()
                return IRCallExpr("str.slice", [recv_ir, a0]), IRType.string()
            if method in ("padStart", "padEnd"):
                if not (1 <= len(expr.args) <= 2):
                    return _type_error(expr, env, f"String.{method}() requires 1 or 2 arguments")
                len_ir, len_t = lower_js_expr(expr.args[0], env)
                if contains_unsupported(len_ir):
                    return len_ir, IRType.string()
                if len_t.kind not in ("int", "float"):
                    return _type_error(expr, env, f"String.{method}() targetLength must be numeric")
                ir_fn = "str.pad_start" if method == "padStart" else "str.pad_end"
                if len(expr.args) == 2:
                    pad_ir, pad_t = lower_js_expr(expr.args[1], env)
                    if contains_unsupported(pad_ir):
                        return pad_ir, IRType.string()
                    if pad_t.kind == "undefined":
                        return IRCallExpr(ir_fn, [recv_ir, len_ir]), IRType.string()
                    if pad_t.kind != "string":
                        return _type_error(expr, env, f"String.{method}() padString must be a string")
                    return IRCallExpr(ir_fn, [recv_ir, len_ir, pad_ir]), IRType.string()
                return IRCallExpr(ir_fn, [recv_ir, len_ir]), IRType.string()
            if method == "localeCompare":
                if not 2 <= len(expr.args) <= 3:
                    return _type_error(expr, env, 'localeCompare() requires explicit "en-US" decimal-string collation')
                ok, locale = try_eval_static(expr.args[1], env)
                if not ok or locale != "en-US":
                    return _type_error(expr, env, 'localeCompare() only supports the explicit "en-US" locale')
                numeric = False
                if len(expr.args) == 3:
                    known, options = try_eval_static(expr.args[2], env)
                    if not known or not isinstance(options, dict) or set(options) - {"numeric"} or (
                        "numeric" in options and not isinstance(options["numeric"], bool)
                    ):
                        return _type_error(expr, env, "localeCompare() only supports the static numeric option")
                    numeric = options.get("numeric", False)
                other, other_t = lower_js_expr(expr.args[0], env)
                if other_t.kind != "string" or contains_unsupported(other):
                    return _type_error(expr, env, "localeCompare() requires a string argument")
                mode = "numeric" if numeric else "lexical"
                return IRCallExpr(f"str.locale_decimal_{mode}", [recv_ir, other]), IRType.int()
            if method == "split":
                if len(expr.args) != 1:
                    return _type_error(expr, env, "String.split() requires 1 string separator argument")
                sep_ir, sep_t = lower_js_expr(expr.args[0], env)
                if contains_unsupported(sep_ir):
                    return sep_ir, IRType.list_of(IRType.string())
                if sep_t.kind != "string":
                    return _type_error(expr, env, "String.split() only supports string separators (regex unsupported)")
                return IRCallExpr("str.split", [recv_ir, sep_ir]), IRType.list_of(IRType.string())

        if recv_t.kind == "list" and method == "join" and recv_t.element_type.kind in ("string", "int", "float", "bool"):
            if len(expr.args) > 1:
                return _type_error(expr, env, "Array.join() accepts at most 1 separator argument")
            if len(expr.args) == 1:
                sep_ir, sep_t = lower_js_expr(expr.args[0], env)
                if contains_unsupported(sep_ir):
                    return sep_ir, IRType.string()
                if sep_t.kind == "undefined":
                    sep_ir = IRLiteralExpr(",", IRType.string())
                elif sep_t.kind != "string":
                    return _type_error(expr, env, "Array.join() separator must be a string")
            else:
                sep_ir = IRLiteralExpr(",", IRType.string())
            if recv_t.element_type != IRType.string():
                elem = recv_t.element_type
                text = _js_string_expr(IRVarRefExpr("local", COLLECTION_ITEM), elem)
                recv_ir = IRCollectionExpr(recv_ir, recv_t, False, (
                    IRCollectionStage("map", elem, IRType.list_of(IRType.string()), text),
                ))
            return IRCallExpr("list.join", [recv_ir, sep_ir]), IRType.string()

        del env.diagnostics[prev_len:]
        env.seen_diagnostics = prev_seen
    return None


def js_property_path(expr):
    if isinstance(expr, JSIdent):
        return (expr.name,)
    if isinstance(expr, JSMemberExpr) and not expr.optional:
        key = static_member_key(expr)
        base = js_property_path(expr.obj)
        if base is not None and key is not None:
            return (*base, key)
    return None


# Parsed objects have no custom prototype. Inherited built-ins aren't JSON values.
_JSON_OBJECT_MEMBERS = frozenset("""
    constructor __proto__ __defineGetter__ __defineSetter__ __lookupGetter__ __lookupSetter__
    hasOwnProperty isPrototypeOf propertyIsEnumerable toString toLocaleString valueOf
""".split())
_JSON_PROTOTYPE_MEMBERS = _JSON_OBJECT_MEMBERS | frozenset("""
    at concat copyWithin entries every fill filter find findIndex findLast findLastIndex
    flat flatMap forEach includes indexOf join keys lastIndexOf map pop push reduce reduceRight
    reverse shift slice some sort splice toReversed toSorted toSpliced unshift values with
    anchor big blink bold charAt charCodeAt codePointAt endsWith fixed fontcolor fontsize
    isWellFormed italics link localeCompare match matchAll normalize padEnd padStart repeat
    replace replaceAll search small split startsWith strike sub substr substring sup
    toExponential toFixed toLocaleLowerCase toLocaleUpperCase toLowerCase toPrecision
    toUpperCase toWellFormed trim trimEnd trimLeft trimRight trimStart
""".split())


def _json_own_test(expr, env):
    callee = expr.callee
    return (
        not expr.optional and isinstance(callee, JSMemberExpr) and not callee.optional
        and isinstance(callee.obj, JSIdent) and callee.obj.name == "Object"
        and static_member_key(callee) == "hasOwn" and _unshadowed("Object", env)
    )


def _array_test(expr, env):
    return (
        isinstance(expr, JSCallExpr) and not expr.optional and len(expr.args) == 1
        and isinstance(expr.callee, JSMemberExpr) and not expr.callee.optional
        and isinstance(expr.callee.obj, JSIdent) and expr.callee.obj.name == "Array"
        and static_member_key(expr.callee) == "isArray" and _unshadowed("Array", env)
    )


def _json_guard_scopes(test, env):
    if isinstance(test, JSUnaryExpr) and test.op == "!":
        yes, no = _json_guard_scopes(test.arg, env)
        return no, yes
    if isinstance(test, JSBinaryExpr) and test.op in ("&&", "||"):
        yes, no = _json_guard_scopes(test.left, env)
        if test.op == "&&":
            yes, _ = _json_guard_scopes(test.right, yes)
            return yes, env
        _, no = _json_guard_scopes(test.right, no)
        return env, no

    operand = None
    goal = None
    negated = False
    if _array_test(test, env):
        operand, goal = test.args[0], IRType.list_of(IRType("json"))
    elif (isinstance(test, JSCallExpr) and isinstance(test.callee, JSMemberExpr)
          and not _has_optional_segment(test) and static_member_key(test.callee) == "has" and len(test.args) == 1):
        probe = replace(env, diagnostics=[], seen_diagnostics=set())
        _, source = lower_js_expr(test.callee.obj, probe)
        if source.kind == "set":
            operand = test.args[0]
            goal = IRType.float() if source.element_type.kind == "int" else source.element_type
    elif isinstance(test, JSBinaryExpr) and test.op in ("===", "!==", "==", "!="):
        for unary, literal in ((test.left, test.right), (test.right, test.left)):
            if isinstance(unary, JSUnaryExpr) and unary.op == "typeof" and isinstance(literal, JSLiteral):
                goal = {"string": IRType.string(), "boolean": IRType.bool(), "number": IRType.float()}.get(literal.value)
                operand = unary.arg
                negated = test.op in ("!==", "!=")
                break
    path = js_property_path(operand)
    if path is None or goal is None or path in env.json_narrowing:
        return env, env
    probe = replace(env, diagnostics=[], seen_diagnostics=set())
    _, actual = lower_js_expr(operand, probe)
    if actual.kind != "json":
        return env, env
    narrowed = replace(env, json_narrowing={**env.json_narrowing, path: goal})
    return (env, narrowed) if negated else (narrowed, env)


def builtin_callback_arity(expr, env):
    """Built-ins whose callback invocation can safely ignore extra array arguments."""
    if isinstance(expr, JSIdent) and expr.name in {"Number", "String", "Boolean"} and _unshadowed(expr.name, env):
        return 1
    if isinstance(expr, JSMemberExpr) and isinstance(expr.obj, JSIdent) and _unshadowed(expr.obj.name, env):
        methods = {
            "Number": {"isNaN", "isFinite", "isInteger", "isSafeInteger"},
            "Math": {"abs", "floor", "ceil", "round", "trunc", "sqrt", "sign"},
        }
        if static_member_key(expr) in methods.get(expr.obj.name, ()):
            return 1
    return None


def _to_number(value, t, env, span):
    if t.kind in ("int", "float"):
        return value, t
    if t.kind == "bool":
        return IRTernaryExpr(value, IRLiteralExpr(1, IRType.int()), IRLiteralExpr(0, IRType.int())), IRType.int()
    if t.kind == "string":
        return IRCallExpr("num.from_string", [value]), IRType.float()
    if t.kind in ("null", "undefined"):
        return IRLiteralExpr(0.0 if t.kind == "null" else math.nan, IRType.float()), IRType.float()
    if t.kind == "nullable":
        def convert(ref):
            inner = _to_number(field_expr(ref, "value"), t.element_type, env, span)
            if inner is None:
                return IRUnsupportedExpr("Number", "unsupported nullable numeric conversion"), IRType.unknown()
            absent = IRLiteralExpr(math.nan if "undefined" in t.absence else 0.0, IRType.float())
            if t.absence == {"undefined", "null"}:
                absent = IRTernaryExpr(
                    IRBinaryExpr("==", field_expr(ref, "tag"), IRLiteralExpr(1, IRType.int())),
                    IRLiteralExpr(0.0, IRType.float()), absent,
                )
            return IRTernaryExpr(has_value(ref), inner[0], absent), IRType.float()

        if _numeric_payload(t.element_type):
            if env.pure_functions is not None:
                return env.pure_functions.once(value, t, env, span, convert)
            if isinstance(value, IRVarRefExpr):
                return convert(value)
    return None


def _numeric_payload(t):
    return t is not None and t.kind in {"int", "float", "bool", "string"}


def _map_entries(expr):
    """Translate statically described key/value pairs before homogenous array lowering."""
    def pair(value):
        if isinstance(value, JSArrayLiteral) and not value.sparse and len(value.elements) == 2:
            if not any(isinstance(item, JSSpreadElement) for item in value.elements):
                return JSObjectLiteral(list(zip(("key", "value"), value.elements)), value.span)
        return None

    if isinstance(expr, JSArrayLiteral):
        entries = [pair(item) for item in expr.elements]
        return replace(expr, elements=entries) if all(item is not None for item in entries) else None
    if (isinstance(expr, JSCallExpr) and isinstance(expr.callee, JSMemberExpr)
            and not _has_optional_segment(expr) and static_member_key(expr.callee) == "map"
            and len(expr.args) == 1 and isinstance(expr.args[0], JSArrowFunc)):
        fn = expr.args[0]
        if isinstance(fn.body, list):
            if len(fn.body) != 1 or not isinstance(fn.body[0], JSReturnStmt):
                return None
            entry = pair(fn.body[0].value)
            body = [replace(fn.body[0], value=entry)]
        else:
            entry = pair(fn.body)
            body = entry
        if entry is not None:
            return replace(expr, args=[replace(fn, body=body)])
    return None


def _string_key_entry_value(t, env):
    entry = t.element_type if t.kind == "list" else None
    if entry is None or entry.kind != "struct":
        return None
    key = env.struct_registry.field_type(entry.struct_name, "key")
    payload = env.struct_registry.field_type(entry.struct_name, "value")
    if key == IRType.string() and payload is not None and payload.kind != "nullable":
        return payload if env.struct_registry.is_resolved(payload) else None
    return None


def _record_literal(expr, expected, env):
    payload = expected.element_type
    if payload.kind == "nullable" or not env.struct_registry.is_resolved(payload):
        return _type_error(expr, env, "dynamic Record values require a resolved non-nullable type")
    pairs = []
    for key, item in expr.entries:
        if key is None or key == "__proto__":
            return _type_error(expr, env, "dynamic Record literals require ordinary own property names")
        value, t = lower_js_expr(item, env, expected_type=payload)
        if contains_unsupported(value):
            return value, t
        value = coerce_value(value, t, payload, env.struct_registry)
        if value is None:
            return _type_error(item, env, f"dynamic Record value '{t}' does not match '{payload}'")
        pairs.append((key, value))
    entry = env.struct_registry.register_inferred("RecordEntry", {"key": IRType.string(), "value": payload})
    entry_t = IRType.struct_ref(entry)
    rows = [IRStructLiteralExpr(entry, {"key": IRLiteralExpr(k, IRType.string()), "value": v}) for k, v in pairs]
    return IRCallExpr("record.from", [IRListLiteralExpr(rows, entry_t)]), expected


def _record_read(expr, env):
    probe = replace(env, diagnostics=[], seen_diagnostics=set())
    value, t = lower_js_expr(expr.obj, probe)
    if contains_unsupported(value):
        return None
    if t.kind == "record":
        key_expr = expr.index_expr if expr.computed else JSLiteral(expr.prop, "string", expr.span)
        key, kt = lower_js_expr(key_expr, env)
        if kt.kind != "string" or contains_unsupported(key):
            return _type_error(expr, env, "dynamic Record access requires a string key")
        return IRCallExpr("record.get", [value, key]), IRType.nullable(t.element_type, "undefined")
    if isinstance(value, IRCallExpr) and value.callee == "record.get" and t.element_type.kind == "struct":
        field = static_member_key(expr)
        ft = env.struct_registry.field_type(t.element_type.struct_name, field) if field is not None else None
        if ft is not None:
            return field_expr(IRCallExpr("record.require", value.args), field), ft
    return None


def _lower_regex_call(expr, env):
    from .regex_subset import ascii_run, edge_pair, fixed_mask

    callee = expr.callee
    if not isinstance(callee, JSMemberExpr):
        return None
    method = static_member_key(callee)
    regex = callee.obj if method == "test" else expr.args[0] if method == "replace" and expr.args else None
    if not isinstance(regex, JSUnsupportedExpr) or not regex.reason.startswith("regular expression"):
        return None
    pattern, flags = regex.source[1:].rsplit("/", 1)
    lit = lambda value: IRLiteralExpr(value, IRType.string())
    if method == "test" and len(expr.args) == 1 and not flags and (mask := fixed_mask(pattern)) is not None:
        text, t = lower_js_expr(expr.args[0], env)
        if t.kind == "string":
            return IRCallExpr("regex.fixed_test", [text, lit(mask)]), IRType.bool()
    if method == "replace" and len(expr.args) == 2 and flags == "g":
        known, rep = try_eval_static(expr.args[1], env)
        if known and isinstance(rep, str) and "$" not in rep:
            text, t = lower_js_expr(callee.obj, env)
            if t.kind == "string":
                if (run := ascii_run(pattern)) is not None:
                    chars, negate = run
                    return IRCallExpr("regex.replace_run", [
                        text, lit(rep), lit(chars), IRLiteralExpr(negate, IRType.bool()),
                    ]), IRType.string()
                if (edge := edge_pair(pattern)) is not None:
                    return IRCallExpr("regex.replace_edges", [text, lit(rep), lit(edge)]), IRType.string()
    return _type_error(expr, env, "regular expression is outside the supported native test/replace subset")


def _lower_numeric_call(expr: JSCallExpr, env: JSLoweringEnv):
    callee = expr.callee
    if (isinstance(callee, JSMemberExpr) and isinstance(callee.obj, JSIdent) and callee.obj.name == "Object"
            and static_member_key(callee) == "fromEntries" and _unshadowed("Object", env)):
        entries = _map_entries(expr.args[0]) if len(expr.args) == 1 else None
        if entries is None:
            return _type_error(expr, env, "Object.fromEntries() requires inline pairs or an inline pair-producing map")
        value, t = lower_js_expr(entries, env, struct_hint="RecordEntry")
        payload = _string_key_entry_value(t, env)
        if payload is None:
            return _type_error(expr, env, "Object.fromEntries() requires string keys and resolved non-nullable values")
        return IRCallExpr("record.from", [value]), IRType("record", element_type=payload)
    if _json_own_test(expr, env):
        if len(expr.args) != 2:
            return _type_error(expr, env, "Object.hasOwn() requires a JSON value and a string key")
        value, t = lower_js_expr(expr.args[0], replace(env, inspect_presence=True))
        key, kt = lower_js_expr(expr.args[1], env)
        if contains_unsupported(value) or contains_unsupported(key):
            return value if contains_unsupported(value) else key, IRType.bool()
        if t.kind == "struct" and isinstance(key, IRLiteralExpr) and kt.kind == "string":
            ft = env.struct_registry.field_type(t.struct_name, key.value)
            if ft is None or not ft.optional_property:
                present = IRLiteralExpr(ft is not None, IRType.bool())
                if isinstance(value, (IRVarRefExpr, IRLiteralExpr)):
                    return present, IRType.bool()
                name = env.struct_registry.expression_local()
                return IRLetValueExpr(name, t, value, present), IRType.bool()
            if isinstance(value, IRVarRefExpr):
                return own_property(value, key.value, True), IRType.bool()
            name = env.struct_registry.expression_local()
            ref = IRVarRefExpr("local", name)
            return IRLetValueExpr(name, t, value, own_property(ref, key.value, True)), IRType.bool()
        if t.kind not in ("json", "record") or kt.kind != "string":
            return _type_error(expr, env, "Object.hasOwn() requires a guarded JSON value or Record and a string key")
        callee = "record.has" if t.kind == "record" else "json.has_own"
        return IRCallExpr(callee, [value, key]), IRType.bool()
    if _array_test(expr, env):
        value, t = lower_js_expr(expr.args[0], env)
        if contains_unsupported(value):
            return value, IRType.bool()
        if t.kind == "json":
            return IRCallExpr("json.is_array", [value]), IRType.bool()

        def test(ref):
            result = has_value(ref) if t.kind == "nullable" and t.element_type.kind == "list" else (
                IRLiteralExpr(t.kind == "list", IRType.bool())
            )
            return result, IRType.bool()

        if env.pure_functions is not None and not isinstance(value, (IRVarRefExpr, IRLiteralExpr)):
            return env.pure_functions.once(value, t, env, expr.span, test, force=True)
        return test(value)
    if isinstance(callee, JSIdent) and callee.name == "Number" and _unshadowed("Number", env):
        if not expr.args:
            return IRLiteralExpr(0, IRType.int()), IRType.int()
        if len(expr.args) != 1:
            return _type_error(expr, env, "Number() supports at most one argument")
        arg, t = lower_js_expr(expr.args[0], env)
        if contains_unsupported(arg):
            return arg, t
        return _to_number(arg, t, env, expr.span) or _type_error(expr, env, "Number() requires a supported primitive")
    if isinstance(callee, JSIdent) and callee.name == "Boolean" and _unshadowed("Boolean", env):
        if not expr.args:
            return IRLiteralExpr(False, IRType.bool()), IRType.bool()
        if len(expr.args) != 1:
            return _type_error(expr, env, "Boolean() supports at most one argument")
        arg, t = lower_js_expr(expr.args[0], env)
        truth, _ = to_bool_expr(arg, t, env, expr.span)
        return truth, IRType.bool()
    if not isinstance(callee, JSMemberExpr) or not isinstance(callee.obj, JSIdent):
        return None
    receiver, method = callee.obj.name, static_member_key(callee)
    if receiver not in ("Math", "Number") or not _unshadowed(receiver, env):
        return None
    predicates = {
        "isNaN": "is_nan", "isFinite": "is_finite",
        "isInteger": "is_integer", "isSafeInteger": "is_safe_integer",
    }
    if receiver == "Number" and method in predicates:
        if len(expr.args) != 1:
            return _type_error(expr, env, f"Number.{method}() requires one argument")
        arg, t = lower_js_expr(expr.args[0], env)
        if contains_unsupported(arg):
            return arg, IRType.bool()

        def predicate(value, value_type):
            if value_type.kind in ("int", "float"):
                return IRCallExpr("math." + predicates[method], [value])
            return IRLiteralExpr(False, IRType.bool())

        def test(value):
            if t.kind == "nullable" and t.element_type is not None:
                return IRBinaryExpr(
                    "&&", has_value(value), predicate(field_expr(value, "value"), t.element_type)
                ), IRType.bool()
            return predicate(value, t), IRType.bool()

        if t.kind in ("int", "float", "null", "undefined") or isinstance(arg, (IRLiteralExpr, IRVarRefExpr)):
            return test(arg)
        if env.pure_functions is not None:
            return env.pure_functions.once(arg, t, env, expr.span, test, force=True)
        return _type_error(expr, env, f"cannot preserve argument evaluation for Number.{method}()")
    fixed_arity = {"abs": 1, "floor": 1, "ceil": 1, "round": 1, "trunc": 1,
                   "sqrt": 1, "sign": 1, "pow": 2}
    if receiver != "Math" or (method not in fixed_arity and method not in ("min", "max")):
        return None
    if method in fixed_arity and len(expr.args) != fixed_arity[method]:
        return _type_error(expr, env, f"Math.{method}() requires {fixed_arity[method]} argument(s)")
    if not expr.args:
        return IRLiteralExpr(math.inf if method == "min" else -math.inf, IRType.float()), IRType.float()
    args = [lower_js_expr(arg, env) for arg in expr.args]
    if any(contains_unsupported(arg) for arg, _ in args):
        return next((arg, t) for arg, t in args if contains_unsupported(arg))
    if any(t.kind not in ("int", "float") for _, t in args):
        return _type_error(expr, env, f"Math.{method}() requires numeric arguments")
    result = IRType.int() if method in ("abs", "min", "max") and all(t.kind == "int" for _, t in args) else IRType.float()
    return IRCallExpr(f"math.{method}", [arg for arg, _ in args]), result


def try_eval_static(expr: JSExpr, env: JSLoweringEnv) -> tuple[bool, Any]:
    """Attempt side-effect-free compile-time evaluation of a JSExpr."""
    if _has_optional_segment(expr):
        return False, None
    if env.collection_target:
        number = _native_numeric_literal(expr, env)
        if number is not _UNSET:
            return True, number
    if isinstance(expr, JSLiteral):
        if expr.kind == "undefined":
            return True, JS_UNDEFINED
        if expr.kind == "null":
            return True, None
        return True, expr.value

    if isinstance(expr, JSIdent):
        if expr.name in env.unsupported_locals:
            return False, None
        if expr.name in env.static_values:
            return True, env.static_values[expr.name]
        if expr.name in env.local_exprs:
            l_ir, _ = env.local_exprs[expr.name]
            if isinstance(l_ir, IRLiteralExpr):
                return True, JS_UNDEFINED if l_ir.value_type.kind == "undefined" else l_ir.value
            if isinstance(l_ir, IRVarRefExpr) and l_ir.scope != "const":
                return False, None
        if expr.name in env.dom_refs:
            return True, env.dom_refs[expr.name]
        if expr.name in env.dom_list_refs:
            return True, env.dom_list_refs[expr.name]
        if env.pure_functions is not None:
            return env.pure_functions.constant(expr, env, static=True)
        return False, None

    if isinstance(expr, JSObjectLiteral):
        obj: dict[str, Any] = {}
        for k, v_expr in expr.entries:
            if k is None and isinstance(v_expr, JSSpreadElement):
                ok, sv = try_eval_static(v_expr.argument, env)
                if not ok or not isinstance(sv, dict):
                    return False, None
                obj.update(sv)
            elif k is not None:
                ok, v = try_eval_static(v_expr, env)
                if not ok:
                    return False, None
                obj[k] = v
            else:
                return False, None
        return True, obj

    if isinstance(expr, JSArrayLiteral):
        if env.collection_target and expr.sparse:
            return False, None
        arr: list[Any] = []
        for el_expr in expr.elements:
            if isinstance(el_expr, JSSpreadElement):
                ok, sv = try_eval_static(el_expr.argument, env)
                if not ok or not isinstance(sv, list):
                    return False, None
                arr.extend(sv)
            else:
                ok, v = try_eval_static(el_expr, env)
                if not ok:
                    return False, None
                arr.append(v)
        return True, arr

    if isinstance(expr, JSTemplateLiteral):
        out_parts: list[str] = []
        for p in expr.parts:
            if isinstance(p, str):
                out_parts.append(p)
            else:
                ok, v = try_eval_static(p, env)
                if not ok:
                    return False, None
                if env.collection_target and isinstance(v, float):
                    return False, None
                out_parts.append(_js_str(v))
        return True, "".join(out_parts)

    if isinstance(expr, JSUnaryExpr):
        ok, v = try_eval_static(expr.arg, env)
        if not ok:
            return False, None
        if expr.op == "void":
            return True, JS_UNDEFINED
        if expr.op == "!":
            return True, not is_static_truthy(v)
        if expr.op == "-" and isinstance(v, (int, float)) and not isinstance(v, bool):
            return True, -0.0 if env.collection_target and type(v) is int and v == 0 else -v
        if expr.op == "+" and isinstance(v, (int, float)) and not isinstance(v, bool):
            return True, +v
        return False, None

    if isinstance(expr, JSBinaryExpr):
        # Short-circuit logical operators first so falsy/truthy left guards unsupported right.
        if expr.op == "&&":
            l_ok, lv = try_eval_static(expr.left, env)
            if not l_ok:
                return False, None
            if not is_static_truthy(lv):
                return True, lv
            return try_eval_static(expr.right, env)
        if expr.op == "||":
            l_ok, lv = try_eval_static(expr.left, env)
            if not l_ok:
                return False, None
            if is_static_truthy(lv):
                return True, lv
            return try_eval_static(expr.right, env)
        if expr.op == "??":
            l_ok, lv = try_eval_static(expr.left, env)
            if not l_ok:
                return False, None
            return try_eval_static(expr.right, env) if _is_static_nullish(lv) else (True, lv)

        l_ok, lv = try_eval_static(expr.left, env)
        r_ok, rv = try_eval_static(expr.right, env)
        if not (l_ok and r_ok):
            return False, None
        op = expr.op
        if op in ("===", "=="):
            if isinstance(lv, IRNode) or isinstance(rv, IRNode):
                return True, lv is rv
            if not (_is_static_scalar(lv) and _is_static_scalar(rv)):
                return False, None
            if op == "===":
                return True, _static_strict_eq(lv, rv)
            if _is_static_nullish(lv) and _is_static_nullish(rv):
                return True, True
            if _is_static_nullish(lv) or _is_static_nullish(rv):
                return True, False
            return True, lv == rv
        if op in ("!==", "!="):
            if isinstance(lv, IRNode) or isinstance(rv, IRNode):
                return True, lv is not rv
            if not (_is_static_scalar(lv) and _is_static_scalar(rv)):
                return False, None
            if op == "!==":
                return True, not _static_strict_eq(lv, rv)
            if _is_static_nullish(lv) and _is_static_nullish(rv):
                return True, False
            if _is_static_nullish(lv) or _is_static_nullish(rv):
                return True, True
            return True, lv != rv
        if env.collection_target and op in ("+", "-", "*", "/", "%", "**"):
            if isinstance(lv, float) or isinstance(rv, float) or op in ("/", "**"):
                return False, None
            if type(lv) is int and type(rv) is int:
                # Folding these into an integer would lose the sign of zero.
                if op == "*" and ((lv == 0 and rv < 0) or (rv == 0 and lv < 0)):
                    return False, None
                if op == "%" and lv < 0 and rv != 0 and lv % rv == 0:
                    return False, None
                if op == "*" and abs(lv * rv) > 2**53:
                    return False, None
        if op == "+":
            if isinstance(lv, str) or isinstance(rv, str):
                return True, _js_str(lv) + _js_str(rv)
            if isinstance(lv, (int, float)) and isinstance(rv, (int, float)) and not isinstance(lv, bool) and not isinstance(rv, bool):
                return True, lv + rv
            return False, None
        if isinstance(lv, (int, float)) and isinstance(rv, (int, float)) and not isinstance(lv, bool) and not isinstance(rv, bool):
            if op == "-":
                return True, lv - rv
            if op == "*":
                return True, lv * rv
            if op == "/":
                return (True, lv / rv) if rv != 0 else (False, None)
            if op == "%":
                if rv == 0:
                    return False, None
                if isinstance(lv, int) and isinstance(rv, int):
                    rem = abs(lv) % abs(rv)
                    return True, (-rem if lv < 0 else rem)
                return True, math.fmod(lv, rv)
            if op == "<":
                return True, lv < rv
            if op == "<=":
                return True, lv <= rv
            if op == ">":
                return True, lv > rv
            if op == ">=":
                return True, lv >= rv
        if isinstance(lv, str) and isinstance(rv, str):
            if op == "<":
                return True, lv < rv
            if op == "<=":
                return True, lv <= rv
            if op == ">":
                return True, lv > rv
            if op == ">=":
                return True, lv >= rv
        return False, None

    if isinstance(expr, JSTernaryExpr):
        t_ok, tv = try_eval_static(expr.test, env)
        if not t_ok:
            return False, None
        branch = expr.consequent if is_static_truthy(tv) else expr.alternate
        return try_eval_static(branch, env)

    if isinstance(expr, JSMemberExpr):
        if (
            isinstance(expr.obj, JSIdent)
            and expr.obj.name not in env.local_exprs
            and not expr.computed
        ):
            bound = env.object_bindings.get((expr.obj.name, expr.prop))
            if bound is not None and isinstance(bound[0], IRLiteralExpr):
                val = JS_UNDEFINED if bound[0].value_type.kind == "undefined" else bound[0].value
                return True, val
            if expr.obj.name in env.virtual_objects and bound is None:
                return True, JS_UNDEFINED
        if env.strict_pure and env.pure_functions is not None:
            found, value = env.pure_functions.constant(expr, env, static=True)
            if found:
                return True, value
        ok, obj_val = try_eval_static(expr.obj, env)
        if not ok:
            return False, None
        if not expr.computed:
            if isinstance(obj_val, dict):
                return True, obj_val.get(expr.prop, JS_UNDEFINED)
            if isinstance(obj_val, (str, list)) and expr.prop == "length":
                if isinstance(obj_val, str) and (env.strict_pure or env.collection_target):
                    return True, len(obj_val.encode("utf-16-le", errors="surrogatepass")) // 2
                return True, len(obj_val)
            if isinstance(obj_val, IRNode):
                if expr.prop == "textContent" and _node_text_is_static(obj_val, env):
                    return True, obj_val.text
                if expr.prop == "className":
                    return True, obj_val.attributes.get("class", "")
            return False, None
        # Computed subscript: obj[idx]
        if expr.index_expr is None:
            return False, None
        idx_ok, idx_val = try_eval_static(expr.index_expr, env)
        if not idx_ok:
            return False, None
        if isinstance(obj_val, dict):
            return True, obj_val.get(_js_str(idx_val), JS_UNDEFINED)
        if isinstance(obj_val, list) and isinstance(idx_val, int) and not isinstance(idx_val, bool):
            if 0 <= idx_val < len(obj_val):
                return True, obj_val[idx_val]
            return True, JS_UNDEFINED
        return False, None

    if isinstance(expr, JSCallExpr):
        callee = expr.callee
        if env.strict_pure and env.pure_functions is not None:
            receiver = callee.obj if isinstance(callee, JSMemberExpr) else callee
            if isinstance(receiver, JSIdent) and env.pure_functions.shadows_builtin(receiver.name, env):
                if isinstance(callee, JSIdent) or receiver.name in ("Math", "String", "Number", "Boolean"):
                    return False, None
        if isinstance(callee, JSMemberExpr) and not callee.computed:
            recv_ok, recv_val = try_eval_static(callee.obj, env)
            if recv_ok:
                # el.getAttribute("attr")
                if isinstance(recv_val, IRNode) and callee.prop == "getAttribute" and len(expr.args) == 1:
                    a_ok, a_val = try_eval_static(expr.args[0], env)
                    if a_ok and isinstance(a_val, str):
                        return True, recv_val.attributes.get(a_val, None)
                # Static string methods
                if isinstance(recv_val, str):
                    if callee.prop == "trim" and len(expr.args) == 0:
                        return True, recv_val.strip(_JS_WHITESPACE)
                    if callee.prop == "toLowerCase" and len(expr.args) == 0:
                        return True, recv_val.lower()
                    if callee.prop == "toUpperCase" and len(expr.args) == 0:
                        return True, recv_val.upper()
                    if callee.prop == "includes" and len(expr.args) == 1:
                        a_ok, a_val = try_eval_static(expr.args[0], env)
                        if a_ok and isinstance(a_val, str):
                            return True, a_val in recv_val
                    if callee.prop == "startsWith" and len(expr.args) == 1:
                        a_ok, a_val = try_eval_static(expr.args[0], env)
                        if a_ok and isinstance(a_val, str):
                            return True, recv_val.startswith(a_val)
                    if callee.prop == "endsWith" and len(expr.args) == 1:
                        a_ok, a_val = try_eval_static(expr.args[0], env)
                        if a_ok and isinstance(a_val, str):
                            return True, recv_val.endswith(a_val)
                    if callee.prop == "replaceAll" and len(expr.args) == 2:
                        a_ok, a_val = try_eval_static(expr.args[0], env)
                        b_ok, b_val = try_eval_static(expr.args[1], env)
                        if a_ok and b_ok and isinstance(a_val, str) and isinstance(b_val, str):
                            if env.strict_pure or env.collection_target:
                                res = _js_replace_all(recv_val, a_val, b_val)
                                return (True, res) if res is not None else (False, None)
                            return True, recv_val.replace(a_val, b_val)
                # Static array collection methods (compile-time evaluation)
                if isinstance(recv_val, list):
                    m = callee.prop
                    n = len(recv_val)
                    if m == "includes" and len(expr.args) == 1:
                        a_ok, a_val = try_eval_static(expr.args[0], env)
                        if not a_ok or not _is_static_scalar(a_val):
                            return False, None
                        for el in recv_val:
                            if _is_static_scalar(el) and _static_strict_eq(el, a_val):
                                return True, True
                        if any(not _is_static_scalar(el) for el in recv_val):
                            return False, None
                        return True, False
                    if m == "indexOf" and len(expr.args) == 1:
                        a_ok, a_val = try_eval_static(expr.args[0], env)
                        if not a_ok or not _is_static_scalar(a_val):
                            return False, None
                        for i, el in enumerate(recv_val):
                            if not _is_static_scalar(el):
                                return False, None
                            if _static_strict_eq(el, a_val):
                                return True, i
                        return True, -1
                    if m == "join" and len(expr.args) <= 1:
                        sep = ","
                        if len(expr.args) == 1:
                            a_ok, a_val = try_eval_static(expr.args[0], env)
                            if not a_ok:
                                return False, None
                            sep = "," if a_val is JS_UNDEFINED else _js_str(a_val)
                        parts: list[str] = []
                        for el in recv_val:
                            if _is_static_nullish(el):
                                parts.append("")
                            elif _is_static_scalar(el):
                                parts.append(_js_str(el))
                            else:
                                return False, None
                        return True, sep.join(parts)
                    if m == "slice" and len(expr.args) <= 2:
                        s_idx = 0
                        e_idx = n
                        if len(expr.args) >= 1:
                            ok1, v1 = try_eval_static(expr.args[0], env)
                            if not ok1:
                                return False, None
                            if v1 is not JS_UNDEFINED:
                                if not isinstance(v1, int) or isinstance(v1, bool):
                                    return False, None
                                s_idx = max(n + v1, 0) if v1 < 0 else min(v1, n)
                        if len(expr.args) == 2:
                            ok2, v2 = try_eval_static(expr.args[1], env)
                            if not ok2:
                                return False, None
                            if v2 is not JS_UNDEFINED:
                                if not isinstance(v2, int) or isinstance(v2, bool):
                                    return False, None
                                e_idx = max(n + v2, 0) if v2 < 0 else min(v2, n)
                        return True, list(recv_val[s_idx:e_idx]) if s_idx < e_idx else []
                    if m == "concat":
                        out_c = list(recv_val)
                        for a in expr.args:
                            ok_a, v_a = try_eval_static(a, env)
                            if not ok_a:
                                return False, None
                            if isinstance(v_a, list):
                                out_c.extend(v_a)
                            else:
                                out_c.append(v_a)
                        return True, out_c
                    if m == "at" and len(expr.args) == 1:
                        ok_a, v_a = try_eval_static(expr.args[0], env)
                        if not ok_a or not isinstance(v_a, int) or isinstance(v_a, bool):
                            return False, None
                        norm = n + v_a if v_a < 0 else v_a
                        return True, recv_val[norm] if 0 <= norm < n else JS_UNDEFINED
                    if m == "map" and len(expr.args) >= 1 and isinstance(expr.args[0], JSArrowFunc):
                        cb = expr.args[0]
                        out_m: list[Any] = []
                        for i, el in enumerate(recv_val):
                            ok_c, v_c = _eval_static_cb(cb, [el, i], env)
                            if not ok_c:
                                return False, None
                            out_m.append(v_c)
                        return True, out_m
                    if m == "filter" and len(expr.args) >= 1 and isinstance(expr.args[0], JSArrowFunc):
                        cb = expr.args[0]
                        out_f: list[Any] = []
                        for i, el in enumerate(recv_val):
                            ok_c, v_c = _eval_static_cb(cb, [el, i], env)
                            if not ok_c:
                                return False, None
                            if is_static_truthy(v_c):
                                out_f.append(el)
                        return True, out_f
                    if m == "find" and len(expr.args) >= 1 and isinstance(expr.args[0], JSArrowFunc):
                        cb = expr.args[0]
                        for i, el in enumerate(recv_val):
                            ok_c, v_c = _eval_static_cb(cb, [el, i], env)
                            if not ok_c:
                                return False, None
                            if is_static_truthy(v_c):
                                return True, el
                        return True, JS_UNDEFINED
                    if m == "findIndex" and len(expr.args) >= 1 and isinstance(expr.args[0], JSArrowFunc):
                        cb = expr.args[0]
                        for i, el in enumerate(recv_val):
                            ok_c, v_c = _eval_static_cb(cb, [el, i], env)
                            if not ok_c:
                                return False, None
                            if is_static_truthy(v_c):
                                return True, i
                        return True, -1
                    if m == "some" and len(expr.args) >= 1 and isinstance(expr.args[0], JSArrowFunc):
                        cb = expr.args[0]
                        for i, el in enumerate(recv_val):
                            ok_c, v_c = _eval_static_cb(cb, [el, i], env)
                            if not ok_c:
                                return False, None
                            if is_static_truthy(v_c):
                                return True, True
                        return True, False
                    if m == "every" and len(expr.args) >= 1 and isinstance(expr.args[0], JSArrowFunc):
                        cb = expr.args[0]
                        for i, el in enumerate(recv_val):
                            ok_c, v_c = _eval_static_cb(cb, [el, i], env)
                            if not ok_c:
                                return False, None
                            if not is_static_truthy(v_c):
                                return True, False
                        return True, True
                    if m == "reduce" and len(expr.args) >= 1 and isinstance(expr.args[0], JSArrowFunc):
                        cb = expr.args[0]
                        if len(expr.args) >= 2:
                            ok_i, acc = try_eval_static(expr.args[1], env)
                            if not ok_i:
                                return False, None
                            start_i = 0
                        elif n > 0:
                            acc = recv_val[0]
                            start_i = 1
                        else:
                            return False, None
                        for i in range(start_i, n):
                            ok_c, acc = _eval_static_cb(cb, [acc, recv_val[i], i], env)
                            if not ok_c:
                                return False, None
                        return True, acc
        if isinstance(callee, JSIdent) and callee.name == "String" and len(expr.args) == 1:
            a_ok, a_val = try_eval_static(expr.args[0], env)
            if a_ok and _is_static_scalar(a_val) and not (env.collection_target and isinstance(a_val, float)):
                return True, _js_str(a_val)
        return False, None

    return False, None


def to_bool_expr(
    ir_expr: IRExpr,
    ir_type: IRType,
    env: JSLoweringEnv,
    span: SourceSpan,
    *,
    silent_on_unsupported: bool = False,
) -> tuple[IRExpr, bool]:
    """Coerce a typed IRExpr to a Slint bool using JavaScript truthiness."""
    if contains_unsupported(ir_expr):
        return ir_expr, False
    if ir_type.kind == "bool":
        return ir_expr, True
    if ir_type.kind == "json":
        return IRCallExpr("json.truthy", [ir_expr]), True
    if ir_type.kind == "int":
        if isinstance(ir_expr, IRLiteralExpr) and isinstance(ir_expr.value, int):
            return IRLiteralExpr(bool(ir_expr.value), IRType.bool()), True
        return IRBinaryExpr("!=", ir_expr, IRLiteralExpr(0, IRType.int())), True
    if ir_type.kind == "float":
        if isinstance(ir_expr, IRLiteralExpr) and isinstance(ir_expr.value, (int, float)):
            return IRLiteralExpr(is_static_truthy(ir_expr.value), IRType.bool()), True
        if env.collection_target:
            return IRCallExpr("bool.from_float", [ir_expr]), True
        return IRBinaryExpr("!=", ir_expr, IRLiteralExpr(0.0, IRType.float())), True
    if ir_type.kind == "string":
        if isinstance(ir_expr, IRLiteralExpr) and isinstance(ir_expr.value, str):
            return IRLiteralExpr(ir_expr.value != "", IRType.bool()), True
        return IRBinaryExpr("!=", ir_expr, IRLiteralExpr("", IRType.string())), True
    if ir_type.kind == "void":
        return IRLiteralExpr(False, IRType.bool()), True
    if ir_type.kind in ("null", "undefined"):
        return IRLiteralExpr(False, IRType.bool()), True
    if ir_type.kind in ("struct", "list", "image"):
        return IRLiteralExpr(True, IRType.bool()), True
    if ir_type.kind == "nullable" and ir_type.element_type is not None:
        truth, ok = to_bool_expr(field_expr(ir_expr, "value"), ir_type.element_type, env, span)
        return IRBinaryExpr("&&", has_value(ir_expr), truth), ok
    if not silent_on_unsupported:
        env.diag(
            "warning",
            f"cannot convert expression of type '{ir_type.kind}' to boolean condition",
            span,
        )
    return (
        IRUnsupportedExpr(
            "truthiness",
            f"unsupported truthiness for '{ir_type.kind}'",
            IRType.bool(),
            reported=True,
        ),
        False,
    )


def _negate_bool_ir(expr: IRExpr) -> IRExpr:
    if isinstance(expr, IRLiteralExpr) and expr.value_type.kind == "bool":
        return IRLiteralExpr(not bool(expr.value), IRType.bool())
    if isinstance(expr, IRBinaryExpr) and expr.op == "!=":
        return IRBinaryExpr("==", expr.left, expr.right)
    if isinstance(expr, IRBinaryExpr) and expr.op == "==":
        return IRBinaryExpr("!=", expr.left, expr.right)
    if isinstance(expr, IRUnaryExpr) and expr.op == "!":
        return expr.operand
    return IRUnaryExpr("!", expr)


def lower_js_condition(expr: JSExpr, env: JSLoweringEnv) -> tuple[IRExpr, bool]:
    """Lower a JSExpr specifically into a guaranteed bool IRExpr for conditions."""
    st_ok, st_val = try_eval_static(expr, env)
    if st_ok:
        return IRLiteralExpr(is_static_truthy(st_val), IRType.bool()), True

    if not env.collection_target and env.pure_functions is not None and (receiver := _trim_receiver(expr)) is not None:
        result, _ = _nonblank_string(receiver, env)
        return result, not contains_unsupported(result)

    if isinstance(expr, JSUnaryExpr) and expr.op == "!":
        inner_ir, ok = lower_js_condition(expr.arg, env)
        if not ok:
            return inner_ir, False
        return _negate_bool_ir(inner_ir), True

    if isinstance(expr, JSBinaryExpr) and expr.op in ("&&", "||"):
        left_ir, l_ok = lower_js_condition(expr.left, env)
        if not l_ok:
            return left_ir, False
        # Short-circuit statically known boolean left side.
        if isinstance(left_ir, IRLiteralExpr) and left_ir.value_type.kind == "bool":
            if expr.op == "&&" and not left_ir.value:
                return IRLiteralExpr(False, IRType.bool()), True
            if expr.op == "||" and left_ir.value:
                return IRLiteralExpr(True, IRType.bool()), True
            return lower_js_condition(expr.right, env)
        yes, no = _ternary_scopes(expr.left, env) if env.collection_target else (env, env)
        right_ir, r_ok = lower_js_condition(expr.right, yes if expr.op == "&&" else no)
        if not r_ok:
            return right_ir, False
        return IRBinaryExpr(expr.op, left_ir, right_ir), True  # type: ignore[arg-type]

    val_ir, val_t = lower_js_expr(expr, env)
    if contains_unsupported(val_ir):
        return val_ir, False
    return to_bool_expr(val_ir, val_t, env, expr.span)


def _match_static_dict_lookup(expr: JSExpr, env: JSLoweringEnv) -> StaticDictLookup | None:
    """Detect `STATIC_DICT[dynamicStringExpr]` for finite if/else-if dispatch."""
    if not (isinstance(expr, JSMemberExpr) and expr.computed and expr.index_expr is not None):
        return None
    obj_ok, obj_val = try_eval_static(expr.obj, env)
    if not (obj_ok and isinstance(obj_val, dict)):
        return None
    key_ir, key_t = lower_js_expr(expr.index_expr, env)
    if contains_unsupported(key_ir):
        return None
    if key_t.kind != "string":
        env.diag(
            "warning",
            f"dynamic dictionary lookup requires a string key, got '{key_t.kind}'",
            expr.span,
        )
        return None
    return StaticDictLookup(dict_data=obj_val, key_expr=key_ir, key_type=key_t, span=expr.span)


_BINARY_OP_MAP: dict[str, str] = {
    "+": "+",
    "-": "-",
    "*": "*",
    "/": "/",
    "%": "%",
    "==": "==",
    "===": "==",
    "!=": "!=",
    "!==": "!=",
    "<": "<",
    "<=": "<=",
    ">": ">",
    ">=": ">=",
    "&&": "&&",
    "||": "||",
}


def _lower_string_method(
    recv_ir: IRExpr,
    method: str,
    args: list[JSExpr],
    env: JSLoweringEnv,
    span: SourceSpan,
) -> tuple[IRExpr, IRType] | None:
    entry = env.js_registry.lookup_method("string", method)
    if entry is None:
        return None
    if not entry.is_supported:
        msg = f"unsupported string method '.{method}()'"
        if entry.limitations:
            msg = f"{msg} - {entry.limitations}"
        env.diag("warning", msg, span)
        return (
            IRUnsupportedExpr(
                f".{method}()",
                f"unsupported string method '.{method}'",
                IRType.unknown(),
                reported=True,
            ),
            IRType.unknown(),
        )

    handler = entry.handler
    if handler == "string_trim":
        if env.strict_pure and not env.collection_target:
            env.diag("warning", "Slint 1.19.1 has no exact runtime String.trim()", span)
            return IRUnsupportedExpr("trim()", "runtime trimming requires native string slicing", IRType.string(), reported=True), IRType.string()
        if len(args) != 0:
            env.diag("warning", "String.trim() takes no arguments", span)
        if not env.collection_target:
            env.diag(
                "info",
                "dynamic String.trim() approximated (collapses whitespace-only strings to \"\"; leading/trailing spaces on non-empty text are preserved in Slint 1.19.1)",
                span,
            )
        return IRCallExpr("str.trim", [recv_ir]), IRType.string()

    if handler == "string_to_lower":
        return IRCallExpr("str.to_lowercase", [recv_ir]), IRType.string()

    if handler == "string_to_upper":
        return IRCallExpr("str.to_uppercase", [recv_ir]), IRType.string()

    if handler in ("string_includes", "string_starts_with", "string_ends_with"):
        if len(args) != 1:
            env.diag(
                "warning",
                f"String.{method}() requires 1 argument for native Slint lowering",
                span,
            )
            return (
                IRUnsupportedExpr(
                    f".{method}()",
                    f"unsupported .{method}() overload",
                    IRType.bool(),
                    reported=True,
                ),
                IRType.bool(),
            )
        arg_ir, _ = lower_js_expr(args[0], env)
        if contains_unsupported(arg_ir):
            return arg_ir, IRType.bool()
        ir_fn = {
            "string_includes": "str.includes",
            "string_starts_with": "str.starts_with",
            "string_ends_with": "str.ends_with",
        }[handler]
        return IRCallExpr(ir_fn, [recv_ir, arg_ir]), IRType.bool()

    if handler == "string_replace_all":
        if len(args) != 2:
            env.diag(
                "warning",
                "String.replaceAll() requires exactly 2 string arguments",
                span,
            )
            return (
                IRUnsupportedExpr(
                    ".replaceAll()",
                    "invalid replaceAll args",
                    IRType.string(),
                    reported=True,
                ),
                IRType.string(),
            )
        pat_ir, pat_t = lower_js_expr(args[0], env)
        rep_ir, rep_t = lower_js_expr(args[1], env)
        if contains_unsupported(pat_ir) or contains_unsupported(rep_ir):
            return (
                IRUnsupportedExpr(
                    ".replaceAll()",
                    "unsupported replaceAll argument",
                    IRType.string(),
                    reported=True,
                ),
                IRType.string(),
            )
        if pat_t.kind != "string":
            env.diag(
                "warning",
                "String.replaceAll() only supports string search patterns (regex unsupported)",
                span,
            )
            return (
                IRUnsupportedExpr(
                    ".replaceAll()",
                    "non-string replaceAll pattern",
                    IRType.string(),
                    reported=True,
                ),
                IRType.string(),
            )
        if rep_t.kind != "string":
            env.diag(
                "warning",
                "String.replaceAll() requires a string replacement argument",
                span,
            )
            return (
                IRUnsupportedExpr(
                    ".replaceAll()",
                    "non-string replaceAll replacement",
                    IRType.string(),
                    reported=True,
                ),
                IRType.string(),
            )
        return IRCallExpr("str.replace_all", [recv_ir, pat_ir, rep_ir]), IRType.string()

    return None


def _resolve_dom_expr(expr: JSExpr, env: JSLoweringEnv) -> IRNode | None:
    if isinstance(expr, JSIdent) and expr.name in env.dom_refs:
        return env.dom_refs[expr.name]
    if env.resolve_inline_dom is not None:
        return env.resolve_inline_dom(expr)
    return None


def _lower_static_dict_to_typed_fields(
    data: dict[str, Any],
    struct_registry: StructRegistry,
    hint: str,
) -> dict[str, tuple[IRExpr, IRType]] | None:
    out: dict[str, tuple[IRExpr, IRType]] = {}
    for k, v in data.items():
        if isinstance(v, dict):
            sub = _lower_static_dict_to_typed_fields(v, struct_registry, f"{hint}_{k}")
            if sub is None:
                return None
            sn = struct_registry.register_inferred(f"{hint}_{k}", {sk: st for sk, (_, st) in sub.items()})
            out[k] = (IRStructLiteralExpr(sn, {sk: se for sk, (se, _) in sub.items()}), IRType.struct_ref(sn))
        elif v is not None and _is_static_scalar(v):
            conv = _static_to_ir(v)
            if conv is None:
                return None
            out[k] = conv
        else:
            return None
    return out


def _extract_struct_field_ir(base_ir: IRExpr, field_name: str) -> IRExpr:
    return field_expr(base_ir, field_name)


def _has_optional_segment(expr: JSExpr) -> bool:
    while isinstance(expr, (JSMemberExpr, JSCallExpr)):
        if expr.optional:
            return True
        expr = expr.obj if isinstance(expr, JSMemberExpr) else expr.callee
        if isinstance(expr, (JSMemberExpr, JSCallExpr)) and expr.chain_boundary:
            break
    return False


def _type_error(expr: JSExpr, env: JSLoweringEnv, message: str) -> tuple[IRExpr, IRType]:
    env.diag("warning", message, expr.span)
    return IRUnsupportedExpr("", message, IRType.unknown(), reported=True), IRType.unknown()


def _trim_receiver(expr: JSExpr) -> JSExpr | None:
    if isinstance(expr, JSCallExpr) and not expr.optional and not expr.args and isinstance(expr.callee, JSMemberExpr):
        if not expr.callee.optional and static_member_key(expr.callee) == "trim":
            return expr.callee.obj
    return None


def _nonblank_string(receiver: JSExpr, env: JSLoweringEnv) -> tuple[IRExpr, IRType]:
    value, t = lower_js_expr(receiver, env)
    if t.kind != "string" or contains_unsupported(value):
        return _type_error(receiver, env, "String.trim() requires a string receiver")
    empty = IRLiteralExpr("", IRType.string())
    for char in _JS_WHITESPACE:
        value = IRCallExpr("str.replace_all", [value, IRLiteralExpr(char, IRType.string()), empty])
    return IRBinaryExpr("!=", value, empty), IRType.bool()


def _js_string_expr(value: IRExpr, t: IRType) -> IRExpr | None:
    if t.kind in ("null", "undefined"):
        return IRLiteralExpr(t.kind, IRType.string())
    if t.kind == "nullable" and t.element_type is not None:
        payload = _js_string_expr(field_expr(value, "value"), t.element_type)
        if payload is None:
            return None
        absent: IRExpr = IRLiteralExpr("null" if t.absence == {"null"} else "undefined", IRType.string())
        if t.absence == {"null", "undefined"}:
            absent = IRTernaryExpr(
                IRBinaryExpr("==", field_expr(value, "tag"), IRLiteralExpr(1, IRType.int())),
                IRLiteralExpr("null", IRType.string()), absent,
            )
        return IRTernaryExpr(has_value(value), payload, absent)
    if t.kind == "string":
        return value
    if t.kind == "bool":
        return IRTernaryExpr(value, IRLiteralExpr("true", IRType.string()), IRLiteralExpr("false", IRType.string()))
    if t.kind in ("int", "float"):
        return IRCallExpr("str", [value])
    return None


def _checked_model_read(expr: JSExpr, env: JSLoweringEnv) -> tuple[IRExpr, IRType] | None:
    """Array reads in a nullish context must distinguish missing rows from default rows."""
    if not isinstance(expr, JSMemberExpr) or expr.optional or not expr.computed or expr.index_expr is None:
        return None
    model, model_t = lower_js_expr(expr.obj, env)
    if model_t.kind != "list" or model_t.element_type is None or contains_unsupported(model):
        return None
    key = static_member_key(expr)
    if key == "length":
        return IRCallExpr("len", [model]), IRType.int()
    index, index_t = lower_js_expr(expr.index_expr, env)
    if key is not None:
        if not key.isascii() or not key.isdecimal() or len(key) > 10 or str(int(key)) != key or int(key) > 2**31 - 1:
            return IRLiteralExpr(None, IRType("undefined")), IRType("undefined")
        index, index_t = IRLiteralExpr(int(key), IRType.int()), IRType.int()
    if index_t.kind not in ("int", "float") or contains_unsupported(index):
        return _type_error(expr, env, "nullish array read requires a numeric index")
    in_range = IRBinaryExpr(
        "&&", IRBinaryExpr(">=", index, IRLiteralExpr(0, IRType.int())),
        IRBinaryExpr("<", index, IRCallExpr("len", [model])),
    )
    if index_t.kind == "float":
        in_range = IRBinaryExpr("&&", in_range, IRBinaryExpr("==", index, IRCallExpr("math.floor", [index])))
    item_t = model_t.element_type
    item = IRIndexExpr(model, index)
    present = item if item_t.kind == "nullable" else nullable_value(item)
    return IRTernaryExpr(in_range, present, nullable_value()), IRType.nullable(item_t, "undefined")


def _lower_optional_chain(
    expr: JSMemberExpr | JSCallExpr, env: JSLoweringEnv
) -> tuple[IRExpr, IRType]:
    segments: list[tuple[JSMemberExpr | JSCallExpr, JSCallExpr | None]] = []
    base: JSExpr = expr
    while isinstance(base, (JSMemberExpr, JSCallExpr)):
        if base is not expr and (base.chain_boundary or not _has_optional_segment(base)):
            break
        if isinstance(base, JSCallExpr) and isinstance(base.callee, JSMemberExpr) and not base.callee.chain_boundary:
            segments.append((base.callee, base))
            base = base.callee.obj
        else:
            segments.append((base, None))
            base = base.obj if isinstance(base, JSMemberExpr) else base.callee
    segments.reverse()

    def step(i: int, value: IRExpr, t: IRType) -> tuple[IRExpr, IRType]:
        if i == len(segments) or contains_unsupported(value):
            return value, t
        member, method = segments[i]
        if member.optional and t.kind in ("null", "undefined"):
            return IRLiteralExpr(None, IRType("undefined")), IRType("undefined")
        if isinstance(member, JSCallExpr) or (method is not None and method.optional):
            return _type_error(member, env, "optional call through a function value is unsupported")
        if t.kind in ("nullable", "null", "undefined") and not member.optional:
            return _type_error(member, env, "member access on a nullable value requires optional chaining")
        payload_type = t.element_type if t.kind == "nullable" else t
        assert payload_type is not None
        payload = field_expr(value, "value") if t.kind == "nullable" else value
        key = f"#optional-chain-{i}"
        env.local_exprs[key] = (payload, payload_type)
        try:
            access = replace(member, obj=JSIdent(key, member.span), optional=False, chain_boundary=False)
            if method is not None:
                result, rt = lower_js_expr(replace(method, callee=access), env)
            elif member.optional or (i + 1 < len(segments) and segments[i + 1][0].optional):
                result, rt = _checked_model_read(access, env) or lower_js_expr(access, env)
            else:
                result, rt = lower_js_expr(access, env)
        finally:
            del env.local_exprs[key]
        result, rt = step(i + 1, result, rt)
        if t.kind != "nullable" or contains_unsupported(result):
            return result, rt
        if rt.kind in ("null", "undefined"):
            # A statically absent continuation still preserves null vs undefined.
            if rt.kind == "undefined":
                return result, rt
            return _type_error(member, env, "optional chain has no inferred payload type")
        wrapped = result if rt.kind == "nullable" else nullable_value(result)
        return IRTernaryExpr(has_value(value), wrapped, nullable_value()), IRType.nullable(rt, "undefined")

    first = segments[0][0]
    checked = _checked_model_read(base, env) if isinstance(first, JSMemberExpr) and first.optional else None
    value, t = checked or lower_js_expr(base, env)
    if env.pure_functions is not None:
        return env.pure_functions.once(value, t, env, expr.span, lambda ref: step(0, ref, t))
    return step(0, value, t)


def _ternary_scopes(test: JSExpr, env: JSLoweringEnv) -> tuple[JSLoweringEnv, JSLoweringEnv]:
    """Narrow the present branch of nullish and truthiness tests."""
    if env.collection_target:
        yes, no = _json_guard_scopes(test, env)
        if yes is not env or no is not env:
            return yes, no

    def _candidate_key(candidate: JSExpr):
        if isinstance(candidate, JSIdent):
            return (candidate.name,), None
        path = js_property_path(candidate)
        if path is not None and len(path) == 2 and path in env.object_bindings:
            return path, path
        return (path, None) if env.collection_target and env.strict_pure else (None, None)

    def _with_present(candidate, path, object_key, value, t):
        narrowed = (field_expr(value, "value"), t.element_type)
        if isinstance(candidate, JSIdent):
            return replace(env, local_exprs={**env.local_exprs, candidate.name: narrowed})
        if object_key is not None:
            return replace(env, object_bindings={**env.object_bindings, object_key: narrowed})
        return replace(env, narrowed_absences={**env.narrowed_absences, path: t.absence})

    def _narrow_present(candidate: JSExpr) -> JSLoweringEnv | None:
        ckey, obj_key = _candidate_key(candidate)
        if ckey is None:
            return None
        probe = replace(env, diagnostics=[], seen_diagnostics=set())
        ref, t = lower_js_expr(candidate, probe)
        if contains_unsupported(ref) or t.kind != "nullable" or t.element_type is None:
            return None
        return _with_present(candidate, ckey, obj_key, ref, t)

    # Truthy / negated-truthy narrowing: `if (raw)` or `if (!raw)` (dual-target Rust backend).
    if env.collection_target:
        if isinstance(test, (JSIdent, JSMemberExpr)):
            scoped = _narrow_present(test)
            if scoped is not None:
                return scoped, env
            return env, env
        if isinstance(test, JSUnaryExpr) and test.op == "!" and isinstance(test.arg, (JSIdent, JSMemberExpr)):
            scoped = _narrow_present(test.arg)
            if scoped is not None:
                return env, scoped
            return env, env

    if not isinstance(test, JSBinaryExpr) or test.op not in ("==", "===", "!=", "!=="):
        return env, env
    for candidate, sentinel in ((test.left, test.right), (test.right, test.left)):
        known, value = try_eval_static(sentinel, env)
        if not known or not _is_static_nullish(value):
            continue
        ckey, object_key = _candidate_key(candidate)
        if ckey is None:
            continue
        ref, t = lower_js_expr(candidate, env)
        if t.kind != "nullable" or t.element_type is None:
            continue
        excluded = {"null" if value is None else "undefined"} if len(test.op) == 3 else {"null", "undefined"}
        prior = env.narrowed_absences.get(ckey, frozenset())
        combined = prior | excluded
        if t.absence <= combined:
            scoped = _with_present(candidate, ckey, object_key, ref, t)
        else:
            scoped = replace(env, narrowed_absences={**env.narrowed_absences, ckey: combined})
        return (scoped, env) if test.op in ("!=", "!==") else (env, scoped)
    return env, env


def _coerce_collection_parts(parts, element_type, env, expr, operation):
    """Build a fresh list, widening spread items through the existing map stage."""
    registry = env.struct_registry
    output = []
    for part, actual, spread in parts:
        if spread:
            if registry.shape(actual) != registry.shape(element_type):
                item = coerce_value(IRVarRefExpr("local", COLLECTION_ITEM), actual, element_type, registry)
                if item is None:
                    return _type_error(expr, env, f"incompatible {operation} list element type '{actual}' for '{element_type}'")
                part = IRCollectionExpr(part, IRType.list_of(actual), False, (
                    IRCollectionStage("map", actual, IRType.list_of(element_type), item),
                ))
        else:
            part = coerce_value(part, actual, element_type, registry)
            if part is None:
                return _type_error(expr, env, f"incompatible {operation} element type '{actual}' for '{element_type}'")
        output.append((part, spread))
    return IRListConcatExpr(output, element_type), IRType.list_of(element_type)


def lower_js_expr(
    expr: JSExpr,
    env: JSLoweringEnv,
    *,
    expected_type: IRType | None = None,
    struct_hint: str = "Object",
) -> tuple[IRExpr, IRType]:
    """Lower a JSExpr into a typed framework-neutral IRExpr."""
    if env.json_narrowing and (path := js_property_path(expr)) in env.json_narrowing:
        goal = env.json_narrowing[path]
        raw_env = replace(env, json_narrowing={k: v for k, v in env.json_narrowing.items() if k != path})
        raw, actual = _lower_js_expr(expr, raw_env, None, struct_hint)
        if actual.kind == "json" and not contains_unsupported(raw):
            name = {"list": "array", "float": "number", "bool": "boolean", "string": "string"}[goal.kind]
            value = IRCallExpr(f"json.as_{name}", [raw])
            if expected_type is not None and expected_type.kind == "nullable":
                converted = coerce_value(value, goal, expected_type, env.struct_registry)
                if converted is not None:
                    return converted, expected_type
            return value, goal
    if (env.collection_target and isinstance(expr, JSMemberExpr) and env.narrowed_absences
            and (path := js_property_path(expr)) in env.narrowed_absences):
        raw, actual = _lower_js_expr(expr, env, None, struct_hint)
        if (actual.kind == "nullable" and actual.absence <= env.narrowed_absences[path]
                and not contains_unsupported(raw)):
            value, payload = field_expr(raw, "value"), actual.element_type
            if expected_type is not None and expected_type.kind == "nullable":
                converted = coerce_value(value, payload, expected_type, env.struct_registry)
                if converted is not None:
                    return converted, expected_type
            return value, payload
    if expected_type is not None and expected_type.kind == "nullable":
        resolved = None
        if isinstance(expr, JSCallExpr) and env.pure_functions is not None and not _has_optional_segment(expr):
            resolved = env.pure_functions.call(expr, env, expected_type)
        value, actual = resolved or _lower_js_expr(expr, env, expected_type.element_type, struct_hint)
        if contains_unsupported(value):
            return value, actual
        wrapped = coerce_value(value, actual, expected_type, env.struct_registry)
        if wrapped is None:
            return _type_error(expr, env, f"incompatible value of type '{actual.kind}' for nullable '{expected_type.element_type}'")
        return wrapped, expected_type
    return _lower_js_expr(expr, env, expected_type, struct_hint)


def _missing_action_property(value, t, env):
    absent = IRType("undefined")
    result = IRLiteralExpr(None, absent)
    if isinstance(value, IRVarRefExpr):
        return result, absent
    name = env.struct_registry.expression_local()
    return IRLetValueExpr(name, t, value, result), absent


def _primitive_nullable_equality(left, lt, right, rt, negate, env, span):
    def base(t):
        return t.element_type if t.kind == "nullable" else t

    a, b = base(lt), base(rt)
    if {a.kind, b.kind} - {"bool", "int", "float", "string"}:
        return None

    def compare(lhs, rhs):
        left_tag = field_expr(lhs, "tag") if lt.kind == "nullable" else IRLiteralExpr(2, IRType.int())
        right_tag = field_expr(rhs, "tag") if rt.kind == "nullable" else IRLiteralExpr(2, IRType.int())
        left_value = field_expr(lhs, "value") if lt.kind == "nullable" else lhs
        right_value = field_expr(rhs, "value") if rt.kind == "nullable" else rhs
        matches = (IRBinaryExpr("==", left_value, right_value)
                   if a == b or {a.kind, b.kind} <= {"int", "float"}
                   else IRLiteralExpr(False, IRType.bool()))
        equal = IRBinaryExpr("&&", IRBinaryExpr("==", left_tag, right_tag), IRBinaryExpr(
            "||", IRBinaryExpr("!=", left_tag, IRLiteralExpr(2, IRType.int())), matches,
        ))
        return (_negate_bool_ir(equal) if negate else equal), IRType.bool()

    def once(value, t, build):
        if isinstance(value, (IRLiteralExpr, IRVarRefExpr)):
            return build(value)
        if env.pure_functions is None:
            return None
        return env.pure_functions.once(value, t, env, span, build, force=True)

    if env.pure_functions is None and not all(isinstance(v, (IRLiteralExpr, IRVarRefExpr)) for v in (left, right)):
        return None
    return once(left, lt, lambda lhs: once(right, rt, lambda rhs: compare(lhs, rhs)))


def _lower_js_expr(
    expr: JSExpr, env: JSLoweringEnv, expected_type: IRType | None, struct_hint: str
) -> tuple[IRExpr, IRType]:
    if isinstance(expr, JSLetExpr):
        value, t = lower_js_expr(expr.value, env)
        if contains_unsupported(value):
            return value, t

        def use(ref: IRExpr) -> tuple[IRExpr, IRType]:
            scoped = replace(env, local_exprs={**env.local_exprs, expr.name: (ref, t)})
            return lower_js_expr(expr.body, scoped, expected_type=expected_type, struct_hint=struct_hint)

        if env.pure_functions is not None:
            return env.pure_functions.once(value, t, env, expr.span, use, force=True)
        return use(value)
    if env.strict_pure and (
        isinstance(expr, (JSAssignExpr, JSUpdateExpr))
        or isinstance(expr, JSUnaryExpr) and expr.op == "delete"
    ):
        return _type_error(expr, env, "assignment or mutation is unsupported in a pure function")
    if isinstance(expr, (JSMemberExpr, JSCallExpr)) and _has_optional_segment(expr):
        return _lower_optional_chain(expr, env)
    if isinstance(expr, JSMemberExpr) and isinstance(expr.obj, JSIdent) and expr.obj.name not in env.local_exprs:
        key = static_member_key(expr)
        binding = env.object_bindings.get((expr.obj.name, key))
        if binding is not None:
            return binding
        if expr.obj.name in env.virtual_objects and key is not None:
            return IRLiteralExpr(None, IRType("undefined")), IRType("undefined")
    if env.pure_functions is not None:
        if isinstance(expr, JSCallExpr):
            resolved = env.pure_functions.call(expr, env, expected_type)
            if resolved is not None:
                return resolved
            if env.strict_pure and isinstance(expr.callee, JSIdent) and expr.callee.name in env.local_exprs:
                return _type_error(expr, env, f"dynamic dispatch through '{expr.callee.name}' is unsupported")
        if isinstance(expr, JSMemberExpr):
            resolved = env.pure_functions.constant(expr, env)
            if resolved is not None:
                return resolved
    if env.collection_target:
        number = _native_numeric_literal(expr, env)
        if number is not _UNSET:
            return _static_to_ir(number)
        if isinstance(expr, JSCallExpr):
            regex = _lower_regex_call(expr, env)
            if regex is not None:
                return regex
            numeric = _lower_numeric_call(expr, env)
            if numeric is not None:
                return numeric
    if isinstance(expr, JSLiteral):
        if expr.kind == "int":
            return IRLiteralExpr(int(expr.value), IRType.int()), IRType.int()
        if expr.kind == "float":
            return IRLiteralExpr(float(expr.value), IRType.float()), IRType.float()
        if expr.kind == "string":
            if any(0xd800 <= ord(c) <= 0xdfff for c in str(expr.value)):
                return _type_error(expr, env, "native Slint strings cannot represent an unpaired JavaScript UTF-16 surrogate")
            return IRLiteralExpr(str(expr.value), IRType.string()), IRType.string()
        if expr.kind == "bool":
            return IRLiteralExpr(bool(expr.value), IRType.bool()), IRType.bool()
        if expr.kind in ("null", "undefined") and env.struct_registry is not None:
            t = IRType(expr.kind)
            return IRLiteralExpr(None, t), t
        env.diag(
            "warning",
            f"'{expr.kind}' literal is not supported in standalone Slint expressions",
            expr.span,
        )
        return (
            IRUnsupportedExpr(
                str(expr.kind),
                f"{expr.kind} literal unsupported",
                IRType.unknown(),
                reported=True,
            ),
            IRType.unknown(),
        )

    if isinstance(expr, JSIdent):
        if expr.name in env.unsupported_locals:
            return (
                IRUnsupportedExpr(
                    expr.name,
                    f"depends on unsupported local '{expr.name}'",
                    IRType.unknown(),
                    reported=True,
                ),
                IRType.unknown(),
            )
        if expr.name in env.local_exprs:
            return env.local_exprs[expr.name]
        if expr.name in env.virtual_objects:
            return _type_error(expr, env, "action object is used as a value")
        if expr.name in env.static_values:
            sv = env.static_values[expr.name]
            conv = _static_to_ir(sv)
            if conv is not None and not _is_static_nullish(sv):
                return conv
            if _is_static_nullish(sv):
                env.diag(
                    "warning",
                    f"identifier '{expr.name}' resolves to null/undefined",
                    expr.span,
                )
                return (
                    IRUnsupportedExpr(
                        expr.name,
                        "null/undefined value",
                        IRType.unknown(),
                        reported=True,
                    ),
                    IRType.unknown(),
                )
            env.diag(
                "warning",
                f"static object/array '{expr.name}' cannot be emitted as a scalar Slint expression",
                expr.span,
            )
            return (
                IRUnsupportedExpr(
                    expr.name,
                    "non-scalar static value",
                    IRType.unknown(),
                    reported=True,
                ),
                IRType.unknown(),
            )
        if expr.name in env.state_vars:
            return IRVarRefExpr("state", expr.name), env.state_vars[expr.name]
        if expr.name in env.const_vars:
            return IRVarRefExpr("const", expr.name), env.const_vars[expr.name]
        if env.pure_functions is not None:
            resolved = env.pure_functions.constant(expr, env)
            if resolved is not None:
                return resolved
        if expr.name in env.dom_refs:
            env.diag(
                "warning",
                f"DOM element reference '{expr.name}' cannot be used as a value",
                expr.span,
            )
            return (
                IRUnsupportedExpr(
                    expr.name,
                    "DOM element used as value",
                    IRType.unknown(),
                    reported=True,
                ),
                IRType.unknown(),
            )
        env.diag("warning", f"unresolved JavaScript identifier '{expr.name}'", expr.span)
        return (
            IRUnsupportedExpr(
                expr.name,
                "unresolved identifier",
                IRType.unknown(),
                reported=True,
            ),
            IRType.unknown(),
        )

    # Constant-fold pure static expressions (member access, static dicts, getAttribute, static strings).
    if isinstance(expr, (JSMemberExpr, JSCallExpr, JSTemplateLiteral, JSUnaryExpr, JSBinaryExpr, JSTernaryExpr)):
        st_ok, st_val = try_eval_static(expr, env)
        if st_ok and not _is_static_nullish(st_val) and _is_static_scalar(st_val):
            conv = _static_to_ir(st_val)
            if conv is not None:
                return conv
        if st_ok and _is_static_nullish(st_val) and env.struct_registry is not None:
            t = IRType("null" if st_val is None else "undefined")
            return IRLiteralExpr(None, t), t
        if st_ok and isinstance(st_val, list) and isinstance(expr, JSCallExpr) and env.struct_registry is not None:
            return _lift_static_list_to_ir(st_val, env, expr.span, expected_type=expected_type, struct_hint=struct_hint)

    if isinstance(expr, JSObjectLiteral):
        if env.collection_target and expected_type is not None and expected_type.kind == "record":
            return _record_literal(expr, expected_type, env)
        if env.struct_registry is not None:
            reg = env.struct_registry
            if expected_type is not None and expected_type.kind == "struct" and expected_type.struct_name:
                reg.materialize_type(expected_type)
            exp_st_def = (
                reg.get(expected_type.struct_name)
                if expected_type is not None and expected_type.kind == "struct" and expected_type.struct_name
                else None
            )
            exp_field_map = {f.name: f.field_type for f in exp_st_def.fields} if exp_st_def is not None else {}

            entries = []
            track_presence = env.collection_target and any(t.optional_property for t in exp_field_map.values())
            for k, v_expr in expr.entries:
                if k is None and isinstance(v_expr, JSSpreadElement):
                    sp_st_ok, sp_st_val = try_eval_static(v_expr.argument, env)
                    if sp_st_ok and isinstance(sp_st_val, dict):
                        # If argument is also a typed struct var/expr, prefer runtime ref over stale static dict.
                        use_static = not (
                            isinstance(v_expr.argument, JSIdent)
                            and (
                                v_expr.argument.name in env.local_exprs
                                or v_expr.argument.name in env.state_vars
                                or v_expr.argument.name in env.const_vars
                            )
                        )
                        if use_static:
                            conv_fields = _lower_static_dict_to_typed_fields(sp_st_val, reg, struct_hint)
                            if conv_fields is not None:
                                entries.extend((field, value, t, None) for field, (value, t) in conv_fields.items())
                                continue
                    spread_env = replace(env, inspect_presence=True) if env.collection_target else env
                    sp_ir, sp_t = lower_js_expr(v_expr.argument, spread_env, struct_hint=struct_hint)
                    if contains_unsupported(sp_ir):
                        return (
                            IRUnsupportedExpr("...", "unsupported object spread source", IRType.unknown(), reported=True),
                            IRType.unknown(),
                        )
                    sp_st = reg.get(sp_t.struct_name) if sp_t.kind == "struct" else None
                    if sp_st is None:
                        env.diag(
                            "warning",
                            "object spread requires a typed struct or statically known object",
                            v_expr.span,
                        )
                        return (
                            IRUnsupportedExpr("...", "object spread requires typed struct", IRType.unknown(), reported=True),
                            IRType.unknown(),
                        )
                    entries.append((None, sp_ir, sp_t, sp_st))
                    track_presence |= env.collection_target and any(f.field_type.optional_property for f in sp_st.fields)
                elif k is not None:
                    f_exp = exp_field_map.get(k)
                    val_ir, val_t = lower_js_expr(
                        v_expr,
                        env,
                        expected_type=f_exp,
                        struct_hint=f"{struct_hint}_{k}",
                    )
                    if contains_unsupported(val_ir):
                        return (
                            IRUnsupportedExpr(k, f"unsupported value for field '{k}'", IRType.unknown(), reported=True),
                            IRType.unknown(),
                        )
                    if val_t.kind == "unknown":
                        env.diag(
                            "warning",
                            f"could not infer type for object field '{k}'",
                            getattr(v_expr, "span", expr.span),
                        )
                        return (
                            IRUnsupportedExpr(k, f"unknown type for field '{k}'", IRType.unknown(), reported=True),
                            IRType.unknown(),
                        )
                    entries.append((k, val_ir, val_t, None))
                else:
                    env.diag("warning", "unsupported object literal entry", expr.span)
                    return (
                        IRUnsupportedExpr("{...}", "unsupported object entry", IRType.unknown(), reported=True),
                        IRType.unknown(),
                    )

            ordered_evaluation = track_presence
            if env.collection_target and not ordered_evaluation:
                effects = set()
                for key, value, _, schema in entries:
                    keys = {f.name for f in schema.fields} if schema is not None else {key}
                    if effects & keys:
                        ordered_evaluation = True
                        break
                    if not isinstance(value, (IRLiteralExpr, IRVarRefExpr)):
                        effects.update(keys)

            ordered: dict[str, tuple[IRExpr, IRType]] = {}
            presence: dict[str, IRExpr] = {}
            lets: list[tuple[str, IRType, IRExpr]] = []

            def stable(value, t):
                if not ordered_evaluation or isinstance(value, (IRLiteralExpr, IRVarRefExpr)):
                    return value
                name = reg.expression_local()
                lets.append((name, t, value))
                return IRVarRefExpr("local", name)

            def finish(name, values, flags):
                result = IRStructLiteralExpr(name, values, flags)
                for local, t, value in reversed(lets):
                    result = IRLetValueExpr(local, t, value, result)
                return result

            for key, value, t, schema in entries:
                value = stable(value, t)
                if schema is None:
                    ordered[key] = (value, replace(t, optional_property=False) if track_presence else t)
                    presence.pop(key, None)
                    continue
                for f in schema.fields:
                    ft = f.field_type
                    new = _extract_struct_field_ir(value, f.name)
                    if not track_presence:
                        if f.name in ordered and "undefined" in ft.absence:
                            return _type_error(expr, env, f"object spread may omit optional field '{f.name}' that would overwrite an earlier value")
                        ordered[f.name] = (new, ft)
                        continue
                    if not ft.optional_property:
                        ordered[f.name] = (new, ft)
                        presence.pop(f.name, None)
                        continue
                    own = own_property(value, f.name, True)
                    if f.name not in ordered:
                        ordered[f.name] = (new, ft)
                        presence[f.name] = own
                        continue
                    old, old_t = ordered[f.name]
                    merged = unify_types(old_t, ft, registry=reg)
                    a, b = coerce_value(new, ft, merged, reg), coerce_value(old, old_t, merged, reg)
                    if a is None or b is None or not reg.is_resolved(merged):
                        return _type_error(expr, env, f"incompatible values for optional spread field '{f.name}'")
                    maybe_absent = f.name in presence
                    ordered[f.name] = (IRTernaryExpr(own, a, b), replace(merged, optional_property=maybe_absent))
                    if maybe_absent:
                        presence[f.name] = IRBinaryExpr("||", own, presence[f.name])

            if expected_type is not None and expected_type.kind == "struct" and expected_type.struct_name:
                if exp_st_def is not None:
                    for f in exp_st_def.fields:
                        if f.name in ordered:
                            value, actual = ordered[f.name]
                            if track_presence and f.name in presence and not f.field_type.optional_property:
                                return _type_error(expr, env, f"spread may omit required field '{f.name}'")
                            converted = coerce_value(value, actual, f.field_type, reg)
                            if converted is not None:
                                ordered[f.name] = (converted, f.field_type)
                err = reg.validate_object_fields(expected_type.struct_name, ordered)
                if err is not None:
                    env.diag("warning", err, expr.span)
                    return (
                        IRUnsupportedExpr("{...}", err, expected_type, reported=True),
                        expected_type,
                    )
                assert exp_st_def is not None
                return (
                    finish(
                        expected_type.struct_name,
                        {f.name: ordered[f.name][0] for f in exp_st_def.fields if f.name in ordered},
                        presence,
                    ),
                    expected_type,
                )
            if not ordered and not env.strict_pure:
                env.diag("warning", "empty object literal '{}' requires an explicit struct type", expr.span)
                return (
                    IRUnsupportedExpr("{}", "empty object literal unsupported", IRType.unknown(), reported=True),
                    IRType.unknown(),
                )
            s_name = reg.register_inferred(struct_hint, {k: t for k, (_, t) in ordered.items()})
            return (
                finish(s_name, {k: e for k, (e, _) in ordered.items()}, presence),
                IRType.struct_ref(s_name),
            )

        env.diag(
            "warning",
            "object/array literals can only be used in static compile-time lookups or iterations",
            expr.span,
        )
        return (
            IRUnsupportedExpr(
                type(expr).__name__,
                "non-scalar literal unsupported at runtime",
                IRType.unknown(),
                reported=True,
            ),
            IRType.unknown(),
        )

    if isinstance(expr, JSArrayLiteral):
        if env.collection_target and expr.sparse:
            return _type_error(expr, env, "sparse arrays are unsupported by the Rust collection target")
        if any(isinstance(el, JSSpreadElement) for el in expr.elements):
            st_ok, st_val = try_eval_static(expr, env)
            if not (st_ok and isinstance(st_val, list)):
                if env.collection_target and env.struct_registry is not None:
                    reg = env.struct_registry
                    elem_exp = (
                        expected_type.element_type
                        if (
                            expected_type is not None
                            and expected_type.kind == "list"
                            and expected_type.element_type is not None
                            and expected_type.element_type.kind != "unknown"
                        )
                        else None
                    )
                    if elem_exp is not None:
                        reg.materialize_type(elem_exp)
                    raw_parts: list[tuple[IRExpr, IRType, bool]] = []
                    elem_t = elem_exp
                    for el in expr.elements:
                        if isinstance(el, JSSpreadElement):
                            part_ir, part_t = lower_js_expr(
                                el.argument, env, expected_type=expected_type, struct_hint=struct_hint
                            )
                            if contains_unsupported(part_ir):
                                return part_ir, IRType.unknown()
                            if part_t.kind != "list" or part_t.element_type is None:
                                return _type_error(el, env, "array spread requires a typed list")
                            raw_parts.append((part_ir, part_t.element_type, True))
                            if elem_exp is None and part_t.element_type.kind != "unknown":
                                next_t = part_t.element_type if elem_t is None else unify_types(elem_t, part_t.element_type, registry=reg)
                                if next_t.kind == "unknown":
                                    return _type_error(expr, env, "incompatible element types in array spread")
                                elem_t = next_t
                        else:
                            part_ir, part_t = lower_js_expr(
                                el, env, expected_type=elem_exp, struct_hint=f"{struct_hint}Item"
                            )
                            if contains_unsupported(part_ir):
                                return part_ir, IRType.unknown()
                            raw_parts.append((part_ir, part_t, False))
                            if elem_exp is None and part_t.kind != "unknown":
                                next_t = part_t if elem_t is None else unify_types(elem_t, part_t, registry=reg)
                                if next_t.kind == "unknown":
                                    return _type_error(expr, env, "incompatible element types in array spread")
                                elem_t = next_t
                    if elem_t is None or not reg.is_resolved(elem_t):
                        return _type_error(expr, env, "array spread requires a resolved element type")
                    if any(actual.kind == "unknown" for _, actual, _ in raw_parts):
                        return IRListConcatExpr([(p, sp) for p, _, sp in raw_parts], elem_t), IRType.list_of(elem_t)
                    return _coerce_collection_parts(raw_parts, elem_t, env, expr, "spread")
                env.diag(
                    "warning",
                    "runtime array spread is only supported in recognized collection update idioms (append/prepend/splice)",
                    expr.span,
                )
                return (
                    IRUnsupportedExpr("[...]", "runtime array spread unsupported", IRType.unknown(), reported=True),
                    IRType.unknown(),
                )
            return _lift_static_list_to_ir(st_val, env, expr.span, expected_type=expected_type, struct_hint=struct_hint)

        if not expr.elements:
            if (
                expected_type is not None
                and expected_type.kind == "list"
                and expected_type.element_type is not None
                and expected_type.element_type.kind != "unknown"
            ):
                if env.struct_registry is not None:
                    env.struct_registry.materialize_type(expected_type)
                return IRListLiteralExpr([], expected_type.element_type), expected_type
            env.diag(
                "warning",
                "empty array literal '[]' requires an explicit element type (e.g., useState<Item[]>([]))",
                expr.span,
            )
            return (
                IRUnsupportedExpr("[]", "untyped empty array literal", IRType.unknown(), reported=True),
                IRType.unknown(),
            )

        if env.struct_registry is not None:
            reg = env.struct_registry
            elem_exp = (
                expected_type.element_type
                if (expected_type is not None and expected_type.kind == "list" and expected_type.element_type is not None and expected_type.element_type.kind != "unknown")
                else None
            )
            if elem_exp is not None:
                reg.materialize_type(elem_exp)
                items_out: list[IRExpr] = []
                for el in expr.elements:
                    el_ir, el_t = lower_js_expr(el, env, expected_type=elem_exp, struct_hint=f"{struct_hint}Item")
                    if contains_unsupported(el_ir):
                        return IRUnsupportedExpr("[...]", "unsupported array element", expected_type, reported=True), expected_type  # type: ignore[arg-type]
                    converted = coerce_value(el_ir, el_t, elem_exp, reg)
                    if converted is None:
                        env.diag(
                            "warning",
                            f"array element type '{el_t.kind}' is incompatible with expected '{elem_exp.kind}'",
                            getattr(el, "span", expr.span),
                        )
                        return IRUnsupportedExpr("[...]", "array element type mismatch", expected_type, reported=True), expected_type  # type: ignore[arg-type]
                    items_out.append(converted)
                return IRListLiteralExpr(items_out, elem_exp), IRType.list_of(elem_exp)

            if all(isinstance(el, JSObjectLiteral) for el in expr.elements):
                row_dicts: list[dict[str, tuple[IRExpr, IRType]]] = []
                deferred_empty: list[tuple[int, str, JSArrayLiteral]] = []
                all_keys: list[str] = []
                merged_types = {}
                key_set_ref: set[str] | None = None
                for row_idx, el in enumerate(expr.elements):
                    assert isinstance(el, JSObjectLiteral)
                    row_map: dict[str, tuple[IRExpr, IRType]] = {}
                    for k, v in el.entries:
                        if k is None and isinstance(v, JSSpreadElement):
                            sp_ir, sp_t = lower_js_expr(v.argument, env, struct_hint=struct_hint)
                            if contains_unsupported(sp_ir) or sp_t.kind != "struct":
                                env.diag("warning", "object spread inside array literal requires a typed struct", v.span)
                                return IRUnsupportedExpr("[...]", "unsupported spread in array element", IRType.unknown(), reported=True), IRType.unknown()
                            sp_st = reg.get(sp_t.struct_name)
                            if sp_st is None:
                                return IRUnsupportedExpr("[...]", "unknown struct in array element spread", IRType.unknown(), reported=True), IRType.unknown()
                            for f in sp_st.fields:
                                row_map[f.name] = (_extract_struct_field_ir(sp_ir, f.name), f.field_type)
                        elif k is not None:
                            if env.collection_target and isinstance(v, JSArrayLiteral) and not v.elements:
                                row_map[k] = (IRListLiteralExpr([], IRType.unknown()), IRType.list_of(IRType.unknown()))
                                deferred_empty.append((row_idx, k, v))
                                continue
                            sub_ir, sub_t = lower_js_expr(v, env, struct_hint=f"{struct_hint}_{k}")
                            if contains_unsupported(sub_ir) or sub_t.kind == "unknown":
                                return IRUnsupportedExpr("[...]", f"unsupported field '{k}' in array element", IRType.unknown(), reported=True), IRType.unknown()
                            row_map[k] = (sub_ir, sub_t)
                        else:
                            return IRUnsupportedExpr("[...]", "unsupported object entry in array element", IRType.unknown(), reported=True), IRType.unknown()
                    cur_keys = set(row_map.keys())
                    if key_set_ref is None:
                        key_set_ref = cur_keys
                        all_keys = list(row_map.keys())
                    elif cur_keys != key_set_ref:
                        env.diag(
                            "warning",
                            "inconsistent object keys across array literal elements",
                            el.span,
                        )
                        return IRUnsupportedExpr("[...]", "inconsistent object keys", IRType.unknown(), reported=True), IRType.unknown()
                    for k, (_, t) in row_map.items():
                        if t.kind == "list" and t.element_type is not None and t.element_type.kind == "unknown":
                            continue
                        merged_types[k] = t if k not in merged_types else unify_types(merged_types[k], t, registry=reg)
                        if merged_types[k].kind == "unknown":
                            env.diag("warning", f"incompatible types for field '{k}' across array elements", el.span)
                            return IRUnsupportedExpr("[...]", f"incompatible field '{k}' types", IRType.unknown(), reported=True), IRType.unknown()
                    row_dicts.append(row_map)
                for row_idx, k, arr_expr in deferred_empty:
                    inferred = merged_types.get(k)
                    if inferred is None or inferred.kind != "list" or inferred.element_type is None or inferred.element_type.kind == "unknown":
                        env.diag(
                            "warning",
                            "empty array literal '[]' requires an explicit element type (e.g., useState<Item[]>([]))",
                            arr_expr.span,
                        )
                        return IRUnsupportedExpr("[]", "untyped empty array literal", IRType.unknown(), reported=True), IRType.unknown()
                    row_dicts[row_idx][k] = (IRListLiteralExpr([], inferred.element_type), inferred)
                s_name = reg.register_inferred(struct_hint, {k: merged_types[k] for k in all_keys})
                items_ir = []
                for row in row_dicts:
                    values = {k: coerce_value(*row[k], merged_types[k], reg) for k in all_keys}
                    if any(v is None for v in values.values()):
                        return _type_error(expr, env, "incompatible object fields across array elements")
                    items_ir.append(IRStructLiteralExpr(s_name, {k: v for k, v in values.items() if v is not None}))
                return IRListLiteralExpr(items_ir, IRType.struct_ref(s_name)), IRType.list_of(IRType.struct_ref(s_name))

            items_gen: list[tuple[IRExpr, IRType]] = []
            elem_t = None
            for el in expr.elements:
                sub_ir, sub_t = lower_js_expr(el, env, struct_hint=f"{struct_hint}Item")
                if contains_unsupported(sub_ir) or sub_t.kind == "unknown":
                    return IRUnsupportedExpr("[...]", "unsupported array element", IRType.unknown(), reported=True), IRType.unknown()
                items_gen.append((sub_ir, sub_t))
                elem_t = sub_t if elem_t is None else unify_types(elem_t, sub_t, registry=reg)
                if elem_t.kind == "unknown":
                    env.diag("warning", "heterogeneous array literal is not supported in Slint", expr.span)
                    return IRUnsupportedExpr("[...]", "heterogeneous array literal", IRType.unknown(), reported=True), IRType.unknown()
            et = elem_t or IRType.unknown()
            items = [coerce_value(v, t, et, reg) for v, t in items_gen]
            if any(v is None for v in items):
                return _type_error(expr, env, "incompatible types across array elements")
            return IRListLiteralExpr([v for v in items if v is not None], et), IRType.list_of(et)

        env.diag(
            "warning",
            "object/array literals can only be used in static compile-time lookups or iterations",
            expr.span,
        )
        return (
            IRUnsupportedExpr(
                type(expr).__name__,
                "non-scalar literal unsupported at runtime",
                IRType.unknown(),
                reported=True,
            ),
            IRType.unknown(),
        )

    if isinstance(expr, JSTemplateLiteral):
        parts: list[str | IRExpr] = []
        for p in expr.parts:
            if isinstance(p, str):
                parts.append(p)
            else:
                sub_ir, sub_t = lower_js_expr(p, env)
                if contains_unsupported(sub_ir):
                    return (
                        IRUnsupportedExpr(
                            "template",
                            "unsupported template interpolation",
                            IRType.string(),
                            reported=True,
                        ),
                        IRType.string(),
                    )
                if sub_t.kind in ("nullable", "null", "undefined", "struct", "list", "bool"):
                    converted = _js_string_expr(sub_ir, sub_t)
                    if converted is None:
                        return _type_error(expr, env, f"cannot interpolate '{sub_t.kind}' in a JavaScript template")
                    sub_ir = converted
                parts.append(sub_ir)
        return IRTemplateExpr(parts), IRType.string()

    if isinstance(expr, JSUnaryExpr):
        if expr.op == "void":
            ok, _ = try_eval_static(expr.arg, env)
            if ok:
                return IRLiteralExpr(None, IRType("undefined")), IRType("undefined")
            return _type_error(expr, env, "void operand has unsupported or unproven effects")
        if env.collection_target and expr.op == "typeof":
            value, t = lower_js_expr(expr.arg, env)
            if contains_unsupported(value):
                return value, IRType.string()
            if t.kind == "json":
                return IRCallExpr("json.typeof", [value]), IRType.string()
            kinds = {"int": "number", "float": "number", "bool": "boolean", "string": "string",
                     "date": "object", "null": "object", "undefined": "undefined", "struct": "object", "list": "object"}
            def typeof(ref, current):
                if current.kind == "nullable":
                    absent = IRLiteralExpr("object" if current.absence == {"null"} else "undefined", IRType.string())
                    if current.absence == {"null", "undefined"}:
                        tag = IRBinaryExpr("==", field_expr(ref, "tag"), IRLiteralExpr(1, IRType.int()))
                        absent = IRTernaryExpr(tag, IRLiteralExpr("object", IRType.string()), absent)
                    return IRTernaryExpr(has_value(ref), typeof(field_expr(ref, "value"), current.element_type), absent)
                return IRLiteralExpr(kinds[current.kind], IRType.string())
            payload = t.element_type if t.kind == "nullable" else t
            if payload.kind not in kinds:
                return _type_error(expr, env, f"unsupported typeof operand '{t}'")
            if env.pure_functions is not None and not isinstance(value, (IRVarRefExpr, IRLiteralExpr)):
                return env.pure_functions.once(value, t, env, expr.span,
                                               lambda ref: (typeof(ref, t), IRType.string()), force=True)
            return typeof(value, t), IRType.string()
        if expr.op == "!":
            bool_ir, ok = lower_js_condition(expr.arg, env)
            if not ok:
                return (
                    IRUnsupportedExpr(
                        "!",
                        "unsupported operand for '!'",
                        IRType.bool(),
                        reported=True,
                    ),
                    IRType.bool(),
                )
            return _negate_bool_ir(bool_ir), IRType.bool()
        if expr.op == "-":
            arg_ir, arg_t = lower_js_expr(expr.arg, env)
            if contains_unsupported(arg_ir):
                return arg_ir, IRType.unknown()
            return IRUnaryExpr("-", arg_ir), arg_t
        if expr.op == "+":
            arg, t = lower_js_expr(expr.arg, env)
            if not env.collection_target or contains_unsupported(arg) or t.kind in ("int", "float"):
                return arg, t
            if t.kind == "bool":
                return IRTernaryExpr(arg, IRLiteralExpr(1, IRType.int()), IRLiteralExpr(0, IRType.int())), IRType.int()
            return _type_error(expr, env, "unsupported coercion in unary '+'; expected a number or boolean")
        env.diag("warning", f"unsupported unary operator '{expr.op}'", expr.span)
        return (
            IRUnsupportedExpr(
                expr.op,
                f"unsupported unary operator '{expr.op}'",
                IRType.unknown(),
                reported=True,
            ),
            IRType.unknown(),
        )

    if isinstance(expr, JSBinaryExpr):
        if env.pure_functions is not None:
            reversed_op = {">": "<", ">=": "<=", "<": ">", "<=": ">="}.get(expr.op, expr.op)
            for lhs, rhs, op in ((expr.left, expr.right, expr.op), (expr.right, expr.left, reversed_op)):
                if isinstance(lhs, JSMemberExpr) and static_member_key(lhs) == "length" and not lhs.optional:
                    receiver = _trim_receiver(lhs.obj)
                    if (receiver is not None and isinstance(rhs, JSLiteral)
                            and rhs.kind in ("int", "float") and rhs.value == 0
                            and op in (">", "!==", "!=", "==", "===", "<=")):
                        nonblank, t = _nonblank_string(receiver, env)
                        return (_negate_bool_ir(nonblank) if op in ("==", "===", "<=") else nonblank), t
                    if (
                        env.strict_pure and isinstance(rhs, JSLiteral) and rhs.kind in ("int", "float")
                        and rhs.value == 0 and op in (">", "!==", "!=", "==", "===", "<=")
                    ):
                        value, t = lower_js_expr(lhs.obj, env)
                        if t.kind == "string" and not contains_unsupported(value):
                            empty = IRLiteralExpr("", IRType.string())
                            return IRBinaryExpr("==" if op in ("==", "===", "<=") else "!=", value, empty), IRType.bool()
        if expr.op == "??":
            known, value = try_eval_static(expr.left, env)
            if known:
                selected = expr.right if _is_static_nullish(value) else expr.left
                return lower_js_expr(selected, env, expected_type=expected_type, struct_hint=struct_hint)
            left, lt = _checked_model_read(expr.left, env) or lower_js_expr(expr.left, env)
            if contains_unsupported(left):
                return left, lt
            if lt.kind in ("null", "undefined"):
                right, rt = lower_js_expr(expr.right, env, expected_type=expected_type, struct_hint=struct_hint)
                if env.collection_target and isinstance(left, IRLetValueExpr):
                    local = env.struct_registry.expression_local()
                    return IRLetValueExpr(local, lt, left, right), rt
                return right, rt
            if lt.kind != "nullable" or lt.element_type is None:
                return left, lt
            right, rt = lower_js_expr(expr.right, env, expected_type=expected_type or lt.element_type)
            if contains_unsupported(right):
                return right, rt
            result_t = unify_types(lt.element_type, rt, registry=env.struct_registry)
            absent = coerce_value(right, rt, result_t, env.struct_registry)
            probe = coerce_value(field_expr(left, "value"), lt.element_type, result_t, env.struct_registry)
            if probe is None or absent is None or result_t.kind == "unknown":
                return _type_error(expr, env, f"incompatible operands of '??' ({lt.element_type.kind} and {rt.kind})")
            def present(value: IRExpr) -> IRExpr:
                converted = coerce_value(value, lt.element_type, result_t, env.struct_registry)
                assert converted is not None
                return converted
            if env.pure_functions is not None:
                return env.pure_functions.once(
                    left, lt, env, expr.span, lambda ref: (select_present(ref, present, absent), result_t)
                )
            return select_present(left, present, absent), result_t
        # Preserve JavaScript operand-returning & short-circuit semantics for && and ||.
        if expr.op in ("&&", "||"):
            # Short-circuit statically known left side (even if right is unsupported or non-scalar).
            l_st_ok, l_st_val = try_eval_static(expr.left, env)
            if l_st_ok:
                truthy = is_static_truthy(l_st_val)
                if expr.op == "||":
                    if truthy:
                        return lower_js_expr(expr.left, env)
                    return lower_js_expr(expr.right, env)
                if expr.op == "&&":
                    if not truthy:
                        return lower_js_expr(expr.left, env)
                    return lower_js_expr(expr.right, env)

            left_ir, left_t = lower_js_expr(expr.left, env)
            if contains_unsupported(left_ir):
                return (
                    IRUnsupportedExpr(
                        expr.op,
                        f"unsupported left operand in '{expr.op}'",
                        IRType.unknown(),
                        reported=True,
                    ),
                    IRType.unknown(),
                )
            if env.collection_target and env.strict_pure and left_t.kind in ("null", "undefined"):
                if expr.op == "&&":
                    return left_ir, left_t
                right, rt = lower_js_expr(expr.right, env, expected_type=expected_type)
                if isinstance(left_ir, (IRVarRefExpr, IRLiteralExpr)):
                    return right, rt
                local = env.struct_registry.expression_local()
                return IRLetValueExpr(local, left_t, left_ir, right), rt
            yes, no = _json_guard_scopes(expr.left, env) if env.collection_target else (env, env)
            right_ir, right_t = lower_js_expr(expr.right, yes if expr.op == "&&" else no)
            if contains_unsupported(right_ir):
                return (
                    IRUnsupportedExpr(
                        expr.op,
                        f"unsupported right operand in '{expr.op}'",
                        IRType.unknown(),
                        reported=True,
                    ),
                    IRType.unknown(),
                )
            if (env.collection_target and env.strict_pure and expr.op == "||"
                    and left_t.kind == "nullable" and right_t.kind in ("null", "undefined")):
                result_t = IRType.nullable(left_t.element_type, right_t.kind)
                absent = coerce_value(right_ir, right_t, result_t, env.struct_registry)
                name = None
                if not isinstance(left_ir, IRVarRefExpr):
                    name = env.struct_registry.expression_local()
                ref = IRVarRefExpr("local", name) if name else left_ir
                truth, ok = to_bool_expr(ref, left_t, env, expr.left.span)
                if ok and absent is not None:
                    result = IRTernaryExpr(truth, nullable_value(field_expr(ref, "value")), absent)
                    return (IRLetValueExpr(name, left_t, left_ir, result) if name else result), result_t
            if left_t.kind == "bool" and right_t.kind == "bool":
                return IRBinaryExpr(expr.op, left_ir, right_ir), IRType.bool()  # type: ignore[arg-type]
            # Operand-returning semantics for matching value types.
            if left_t == right_t and left_t.kind in ("string", "int", "float"):
                cond_ir, c_ok = to_bool_expr(left_ir, left_t, env, expr.left.span)
                if not c_ok:
                    return cond_ir, IRType.unknown()
                if expr.op == "||":
                    return IRTernaryExpr(cond_ir, left_ir, right_ir), left_t
                return IRTernaryExpr(cond_ir, right_ir, left_ir), left_t
            if {left_t.kind, right_t.kind} == {"int", "float"}:
                cond_ir, c_ok = to_bool_expr(left_ir, left_t, env, expr.left.span)
                if not c_ok:
                    return cond_ir, IRType.unknown()
                if expr.op == "||":
                    return IRTernaryExpr(cond_ir, left_ir, right_ir), IRType.float()
                return IRTernaryExpr(cond_ir, right_ir, left_ir), IRType.float()

            env.diag(
                "warning",
                f"incompatible operand types '{left_t.kind}' and '{right_t.kind}' for JavaScript '{expr.op}'",
                expr.span,
            )
            return (
                IRUnsupportedExpr(
                    expr.op,
                    f"incompatible types for '{expr.op}'",
                    IRType.unknown(),
                    reported=True,
                ),
                IRType.unknown(),
            )

        if env.collection_target and expr.op == "in":
            key, kt = lower_js_expr(expr.left, env)
            obj, ot = lower_js_expr(expr.right, env)
            if kt.kind == "string" and ot.kind == "record":
                return IRCallExpr("record.in", [key, obj]), IRType.bool()
            if (kt.kind == "string" and ot.kind == "json" and isinstance(expr.left, JSLiteral)
                    and expr.left.value not in _JSON_PROTOTYPE_MEMBERS):
                return IRCallExpr("json.has_property", [key, obj]), IRType.bool()
            return _type_error(expr, env, "'in' requires a literal non-prototype key and a guarded JSON value")
        mapped_op = "**" if env.collection_target and expr.op == "**" else _BINARY_OP_MAP.get(expr.op)
        if mapped_op is None:
            env.diag("warning", f"unsupported binary operator '{expr.op}'", expr.span)
            return (
                IRUnsupportedExpr(
                    expr.op,
                    f"unsupported binary operator '{expr.op}'",
                    IRType.unknown(),
                    reported=True,
                ),
                IRType.unknown(),
            )
        # Runtime bounds check idiom: `arr[idx] === undefined` / `!== undefined` on typed dense lists.
        if mapped_op in ("==", "!="):
            idx_side: JSMemberExpr | None = None
            if (
                isinstance(expr.left, JSMemberExpr)
                and expr.left.computed
                and expr.left.index_expr is not None
                and isinstance(expr.right, JSLiteral)
                and expr.right.kind == "undefined"
            ):
                idx_side = expr.left
            elif (
                isinstance(expr.right, JSMemberExpr)
                and expr.right.computed
                and expr.right.index_expr is not None
                and isinstance(expr.left, JSLiteral)
                and expr.left.kind == "undefined"
            ):
                idx_side = expr.right
            if idx_side is not None and idx_side.index_expr is not None:
                arr_ir, arr_t = lower_js_expr(idx_side.obj, env)
                if not contains_unsupported(arr_ir) and arr_t.kind == "list":
                    idx_ir, idx_t = lower_js_expr(idx_side.index_expr, env)
                    if not contains_unsupported(idx_ir) and idx_t.kind in ("int", "float"):
                        zero_lit = IRLiteralExpr(0, IRType.int())
                        len_call = IRCallExpr("len", [arr_ir])
                        if mapped_op == "==":
                            return (
                                IRBinaryExpr(
                                    "||",
                                    IRBinaryExpr("<", idx_ir, zero_lit),
                                    IRBinaryExpr(">=", idx_ir, len_call),
                                ),
                                IRType.bool(),
                            )
                        return (
                            IRBinaryExpr(
                                "&&",
                                IRBinaryExpr(">=", idx_ir, zero_lit),
                                IRBinaryExpr("<", idx_ir, len_call),
                            ),
                            IRType.bool(),
                        )
        left_ir, left_t = lower_js_expr(expr.left, env)
        if contains_unsupported(left_ir):
            return (
                IRUnsupportedExpr(
                    expr.op,
                    f"unsupported left operand in '{expr.op}'",
                    IRType.unknown(),
                    reported=True,
                ),
                IRType.unknown(),
            )
        right_ir, right_t = lower_js_expr(expr.right, env)
        if contains_unsupported(right_ir):
            return (
                IRUnsupportedExpr(
                    expr.op,
                    f"unsupported right operand in '{expr.op}'",
                    IRType.unknown(),
                    reported=True,
                ),
                IRType.unknown(),
            )
        nullish = ("null", "undefined")
        if mapped_op in ("==", "!=") and (left_t.kind in nullish or right_t.kind in nullish):
            other, other_t, tag_t = (
                (right_ir, right_t, left_t) if left_t.kind in nullish else (left_ir, left_t, right_t)
            )
            strict = expr.op in ("===", "!==")
            if other_t.kind == "json":
                match = IRCallExpr("json.is_absent", [
                    other, IRLiteralExpr(tag_t.kind == "null", IRType.bool()),
                    IRLiteralExpr(strict, IRType.bool()),
                ])
            elif other_t.kind == "nullable":
                if strict:
                    match = IRBinaryExpr(
                        "==", field_expr(other, "tag"), IRLiteralExpr(int(tag_t.kind == "null"), IRType.int())
                    )
                else:
                    match = _negate_bool_ir(has_value(other))
            else:
                equal = other_t.kind == tag_t.kind or (not strict and other_t.kind in nullish)
                match = IRLiteralExpr(equal, IRType.bool())
            return (_negate_bool_ir(match) if mapped_op == "!=" else match), IRType.bool()
        if env.collection_target and mapped_op in ("+", "-", "*", "/", "%", "**"):
            # A missing numeric array entry behaves like undefined in arithmetic.
            # Nullable object properties still require an explicit nullish policy.
            def numeric_or_missing(t):
                return t.kind in ("int", "float") or (
                    t.kind == "nullable" and t.absence == {"undefined"}
                    and t.element_type.kind in ("int", "float")
                )
            if "nullable" in (left_t.kind, right_t.kind) and all(map(numeric_or_missing, (left_t, right_t))):
                left = _to_number(left_ir, left_t, env, expr.left.span)
                right = _to_number(right_ir, right_t, env, expr.right.span)
                if left is not None and right is not None:
                    return IRBinaryExpr(mapped_op, left[0], right[0]), IRType.float()
        if (env.collection_target and env.strict_pure and expr.op in ("===", "!==")
                and "nullable" in (left_t.kind, right_t.kind)):
            comparison = _primitive_nullable_equality(left_ir, left_t, right_ir, right_t, expr.op == "!==", env, expr.span)
            if comparison is not None:
                return comparison
        if any(t.kind in (*nullish, "nullable") for t in (left_t, right_t)):
            if mapped_op == "+" and (left_t.kind == "string" or right_t.kind == "string"):
                a, b = _js_string_expr(left_ir, left_t), _js_string_expr(right_ir, right_t)
                if a is not None and b is not None:
                    return IRBinaryExpr("+", a, b), IRType.string()
            return _type_error(expr, env, f"operator '{expr.op}' on nullable operands is unsupported; use '??' or a nullish comparison")
        if env.strict_pure or (env.collection_target and "float" in (left_t.kind, right_t.kind)):
            kinds = {left_t.kind, right_t.kind}
            numeric = kinds <= {"int", "float"}
            if mapped_op == "+" and "string" in kinds:
                left = _js_string_expr(left_ir, left_t)
                right = _js_string_expr(right_ir, right_t)
                if left is not None and right is not None:
                    return IRBinaryExpr("+", left, right), IRType.string()
            if mapped_op in ("+", "-", "*", "/", "%") and not numeric:
                return _type_error(expr, env, f"unsupported JavaScript coercion for '{expr.op}' on '{left_t}' and '{right_t}'")
            if mapped_op in ("==", "!=") and len(kinds) > 1 and not numeric:
                if expr.op in ("===", "!=="):
                    return IRLiteralExpr(mapped_op == "!=", IRType.bool()), IRType.bool()
                return _type_error(expr, env, "loose equality across different types is unsupported in a pure function")
            if mapped_op in ("<", "<=", ">", ">=") and not (numeric or kinds == {"string"}):
                return _type_error(expr, env, f"unsupported JavaScript comparison of '{left_t}' and '{right_t}'")
        if mapped_op in ("==", "!=", "<", "<=", ">", ">="):
            if mapped_op in ("==", "!=") and (left_t.kind == "struct" or right_t.kind == "struct"):
                env.diag(
                    "warning",
                    f"JavaScript object reference equality ('{expr.op}') cannot be translated to Slint structural struct equality",
                    expr.span,
                )
                return (
                    IRUnsupportedExpr(
                        expr.op,
                        "object reference equality unsupported",
                        IRType.bool(),
                        reported=True,
                    ),
                    IRType.bool(),
                )
            if mapped_op in ("==", "!=") and (left_t.kind == "list" or right_t.kind == "list"):
                env.diag(
                    "warning",
                    f"JavaScript array reference equality ('{expr.op}') cannot be translated to Slint structural array equality",
                    expr.span,
                )
                return (
                    IRUnsupportedExpr(
                        expr.op,
                        "array reference equality unsupported",
                        IRType.bool(),
                        reported=True,
                    ),
                    IRType.bool(),
                )
            res_t = IRType.bool()
        elif mapped_op == "+" and (left_t.kind == "string" or right_t.kind == "string"):
            res_t = IRType.string()
        elif mapped_op in ("/", "**") and left_t.kind in ("int", "float") and right_t.kind in ("int", "float"):
            res_t = IRType.float()
        elif mapped_op == "**":
            return _type_error(expr, env, "exponentiation requires numeric operands")
        elif left_t.kind == "float" or right_t.kind == "float":
            res_t = IRType.float()
        else:
            res_t = left_t if left_t.kind != "unknown" else right_t
        return IRBinaryExpr(mapped_op, left_ir, right_ir), res_t  # type: ignore[arg-type]

    if isinstance(expr, JSTernaryExpr):
        # Fold statically known conditions without touching untaken branch.
        t_st_ok, t_st_val = try_eval_static(expr.test, env)
        if t_st_ok:
            return lower_js_expr(
                expr.consequent if is_static_truthy(t_st_val) else expr.alternate, env,
                expected_type=expected_type, struct_hint=struct_hint,
            )
        test_ir, t_ok = lower_js_condition(expr.test, env)
        if not t_ok:
            return (
                IRUnsupportedExpr(
                    "?:",
                    "unsupported ternary condition",
                    IRType.unknown(),
                    reported=True,
                ),
                IRType.unknown(),
            )
        cons_env, alt_env = _ternary_scopes(expr.test, env)
        if env.collection_target and env.closed_action_structs and isinstance(test_ir, IRLiteralExpr):
            branch, scope = (expr.consequent, cons_env) if test_ir.value else (expr.alternate, alt_env)
            return lower_js_expr(branch, scope, expected_type=expected_type, struct_hint=struct_hint)
        empty_cons = env.collection_target and isinstance(expr.consequent, JSArrayLiteral) and not expr.consequent.elements
        empty_alt = env.collection_target and isinstance(expr.alternate, JSArrayLiteral) and not expr.alternate.elements
        if empty_cons and not empty_alt and expected_type is None:
            alt_ir, alt_t = lower_js_expr(expr.alternate, alt_env, struct_hint=struct_hint)
            cons_ir, cons_t = lower_js_expr(expr.consequent, cons_env, expected_type=alt_t, struct_hint=struct_hint)
        else:
            cons_ir, cons_t = lower_js_expr(expr.consequent, cons_env, expected_type=expected_type, struct_hint=struct_hint)
            alt_ir, alt_t = lower_js_expr(
                expr.alternate, alt_env, expected_type=cons_t if empty_alt and not empty_cons and expected_type is None else expected_type,
                struct_hint=struct_hint,
            )
        if contains_unsupported(cons_ir) or contains_unsupported(alt_ir):
            return (
                IRUnsupportedExpr(
                    "?:",
                    "unsupported ternary branch",
                    IRType.unknown(),
                    reported=True,
                ),
                IRType.unknown(),
            )
        res_t = unify_types(cons_t, alt_t, registry=env.struct_registry,
                            merge_missing=env.collection_target and env.strict_pure)
        cons = coerce_value(cons_ir, cons_t, res_t, env.struct_registry)
        alt = coerce_value(alt_ir, alt_t, res_t, env.struct_registry)
        if res_t.kind == "unknown" or cons is None or alt is None:
            return _type_error(expr, env, f"incompatible conditional branches ('{cons_t.kind}' and '{alt_t.kind}')")
        return IRTernaryExpr(test_ir, cons, alt), res_t

    if env.collection_target and isinstance(expr, JSMemberExpr):
        record = _record_read(expr, env)
        if record is not None:
            return record

    if env.collection_target and isinstance(expr, JSMemberExpr) and (key := static_member_key(expr)) is not None:
        probe = replace(env, diagnostics=[], seen_diagnostics=set())
        value, t = lower_js_expr(expr.obj, probe)
        if t.kind == "json" and not contains_unsupported(value):
            if key in _JSON_OBJECT_MEMBERS:
                return _type_error(expr, env, "guarded JSON reads of Object prototype member names are unsupported")
            return IRCallExpr("json.property", [
                value, IRLiteralExpr(key, IRType.string()),
                IRLiteralExpr(key in _JSON_PROTOTYPE_MEMBERS, IRType.bool()),
            ]), t
        if t.kind in ("map", "set") and key == "size" and not contains_unsupported(value):
            return IRCallExpr(f"{t.kind}.size", [value]), IRType.int()

    if isinstance(expr, JSMemberExpr) and expr.computed:
        # Check for dynamic string key on static dictionary — only valid inside local decl dispatch
        # or if all values share a scalar type we can lower to a ternary chain.
        dict_lookup = _match_static_dict_lookup(expr, env)
        if dict_lookup is not None:
            scalars = [
                (k, _static_to_ir(v))
                for k, v in dict_lookup.dict_data.items()
                if v is not None and _is_static_scalar(v)
            ]
            if len(scalars) == len(dict_lookup.dict_data) and scalars:
                first_t = scalars[0][1][1]  # type: ignore[index]
                if all(item[1][1] == first_t for item in scalars):  # type: ignore[index]
                    fallback_v: IRExpr = (
                        IRLiteralExpr("", IRType.string())
                        if first_t.kind == "string"
                        else (
                            IRLiteralExpr(0, IRType.int())
                            if first_t.kind == "int"
                            else (
                                IRLiteralExpr(0.0, IRType.float())
                                if first_t.kind == "float"
                                else IRLiteralExpr(False, IRType.bool())
                            )
                        )
                    )
                    chain = fallback_v
                    for k_str, pair in reversed(scalars):
                        assert pair is not None
                        chain = IRTernaryExpr(
                            IRBinaryExpr(
                                "==",
                                dict_lookup.key_expr,
                                IRLiteralExpr(k_str, IRType.string()),
                            ),
                            pair[0],
                            chain,
                        )
                    return chain, first_t
        # Typed runtime list indexing: arr[i]
        if expr.index_expr is not None:
            obj_ir, obj_t = lower_js_expr(expr.obj, env)
            key = static_member_key(expr)
            if key is not None and obj_t.kind == "struct" and obj_t.struct_name and env.struct_registry is not None:
                field_t = env.struct_registry.field_type(obj_t.struct_name, key)
                if field_t is not None:
                    return field_expr(obj_ir, key), field_t
                if obj_t.struct_name in env.closed_action_structs and key not in _JSON_OBJECT_MEMBERS:
                    return _missing_action_property(obj_ir, obj_t, env)
                return _type_error(expr, env, f"unknown field '{key}' on struct '{obj_t}'")
            if (
                not contains_unsupported(obj_ir)
                and obj_t.kind == "list"
                and obj_t.element_type is not None
                and obj_t.element_type.kind != "unknown"
            ):
                idx_ir, idx_t = lower_js_expr(expr.index_expr, env)
                if not contains_unsupported(idx_ir) and idx_t.kind in ("int", "float"):
                    if (
                        isinstance(idx_ir, IRLiteralExpr)
                        and isinstance(idx_ir.value, (int, float))
                    ):
                        if isinstance(idx_ir.value, float) and not idx_ir.value.is_integer():
                            env.diag(
                                "warning",
                                "fractional array index returns undefined in JavaScript and is not supported in Slint",
                                expr.span,
                            )
                            return (
                                IRUnsupportedExpr(
                                    f"[{expr.prop}]",
                                    "fractional array index unsupported",
                                    IRType.unknown(),
                                    reported=True,
                                ),
                                IRType.unknown(),
                            )
                        if idx_ir.value < 0:
                            env.diag(
                                "warning",
                                "negative array index returns undefined in JavaScript and is not supported in Slint",
                                expr.span,
                            )
                            return (
                                IRUnsupportedExpr(
                                    f"[{expr.prop}]",
                                    "negative array index unsupported",
                                    IRType.unknown(),
                                    reported=True,
                                ),
                                IRType.unknown(),
                            )
                        if isinstance(idx_ir.value, float):
                            idx_ir = IRLiteralExpr(int(idx_ir.value), IRType.int())
                            idx_t = IRType.int()
                    if idx_t.kind == "float":
                        env.diag(
                            "warning",
                            "non-integer runtime float array index cannot preserve JavaScript 'undefined' for fractional values; use Math.floor() or an integer index",
                            expr.span,
                        )
                        return (
                            IRUnsupportedExpr(
                                f"[{expr.prop}]",
                                "runtime float array index unsupported",
                                IRType.unknown(),
                                reported=True,
                            ),
                            IRType.unknown(),
                        )
                    return IRIndexExpr(obj_ir, idx_ir), obj_t.element_type
        env.diag(
            "warning",
            f"unsupported computed member access '[{expr.prop}]'",
            expr.span,
        )
        return (
            IRUnsupportedExpr(
                f"[{expr.prop}]",
                f"unsupported subscript '[{expr.prop}]'",
                IRType.unknown(),
                reported=True,
            ),
            IRType.unknown(),
        )

    if isinstance(expr, JSMemberExpr) and not expr.computed:
        # Event target reads: e.target.value / e.target.checked
        if (
            env.active_event_param
            and isinstance(expr.obj, JSMemberExpr)
            and not expr.obj.computed
            and isinstance(expr.obj.obj, JSIdent)
            and expr.obj.obj.name == env.active_event_param
            and expr.obj.prop == "target"
        ):
            if expr.prop == "value":
                return IRVarRefExpr("event", "value"), IRType.string()
            if expr.prop == "checked":
                return IRVarRefExpr("event", "checked"), IRType.bool()

        # Browser globals (window.location, etc.)
        if isinstance(expr.obj, JSIdent):
            b_entry = env.js_registry.lookup_browser(expr.obj.name, expr.prop)
            if b_entry is not None and not b_entry.is_supported:
                env.diag(
                    "warning",
                    f"unsupported browser API '{expr.obj.name}.{expr.prop}'",
                    expr.span,
                )
                return (
                    IRUnsupportedExpr(
                        f"{expr.obj.name}.{expr.prop}",
                        f"unsupported browser API '{expr.obj.name}.{expr.prop}'",
                        IRType.unknown(),
                        reported=True,
                    ),
                    IRType.unknown(),
                )
        if (
            isinstance(expr.obj, JSMemberExpr)
            and not expr.obj.computed
            and isinstance(expr.obj.obj, JSIdent)
            and env.js_registry.lookup_browser(expr.obj.obj.name, expr.obj.prop) is not None
        ):
            b_entry = env.js_registry.lookup_browser(expr.obj.obj.name, expr.obj.prop)
            if b_entry is not None and not b_entry.is_supported:
                env.diag(
                    "warning",
                    f"unsupported browser API '{expr.obj.obj.name}.{expr.obj.prop}.{expr.prop}'",
                    expr.span,
                )
                return (
                    IRUnsupportedExpr(
                        f"{expr.obj.obj.name}.{expr.obj.prop}.{expr.prop}",
                        f"unsupported browser API '{expr.obj.obj.name}.{expr.obj.prop}.{expr.prop}'",
                        IRType.unknown(),
                        reported=True,
                    ),
                    IRType.unknown(),
                )

        # String/array .length
        if expr.prop == "length":
            obj_ir, obj_t = lower_js_expr(expr.obj, env)
            if contains_unsupported(obj_ir):
                return obj_ir, IRType.int()
            if env.collection_target and obj_t.kind == "string":
                return IRCallExpr("str.utf16_len", [obj_ir]), IRType.int()
            if env.strict_pure:
                if obj_t.kind == "string":
                    return _type_error(expr, env, "runtime String.length counts UTF-16 units; Slint 1.19.1 only counts graphemes")
                if obj_t.kind == "struct" and env.struct_registry is not None:
                    field_type = env.struct_registry.field_type(obj_t.struct_name, "length")
                    if field_type is not None:
                        return field_expr(obj_ir, "length"), field_type
                if obj_t.kind != "list":
                    return _type_error(expr, env, f"runtime '.length' is unsupported on '{obj_t}'")
            return IRCallExpr("len", [obj_ir]), IRType.int()

        # DOM element property reads (direct ident OR inline querySelector)
        dom_node = _resolve_dom_expr(expr.obj, env)
        if dom_node is not None:
            if expr.prop == "textContent":
                if _node_text_is_static(dom_node, env):
                    return IRLiteralExpr(dom_node.text, IRType.string()), IRType.string()
                if env.ensure_dom_text_state is not None:
                    st_name = env.ensure_dom_text_state(dom_node)
                    return IRVarRefExpr("state", st_name), IRType.string()
            if expr.prop == "value" and env.ensure_dom_value_state is not None:
                st_name = env.ensure_dom_value_state(dom_node)
                return IRVarRefExpr("state", st_name), IRType.string()
            if expr.prop == "checked" and env.ensure_dom_checked_state is not None:
                st_name = env.ensure_dom_checked_state(dom_node)
                return IRVarRefExpr("state", st_name), IRType.bool()
            if expr.prop == "disabled" and env.ensure_dom_disabled_state is not None:
                st_name = env.ensure_dom_disabled_state(dom_node)
                return IRVarRefExpr("state", st_name), IRType.bool()
            if expr.prop == "innerHTML":
                env.diag(
                    "warning",
                    f"reading 'innerHTML' on <{dom_node.tag}> is not supported",
                    expr.span,
                    tag=dom_node.tag,
                )
                return (
                    IRUnsupportedExpr(
                        "innerHTML",
                        "innerHTML unsupported",
                        IRType.string(),
                        reported=True,
                    ),
                    IRType.string(),
                )

        # Typed struct member access (shared between vanilla JS and React)
        if env.struct_registry is not None:
            prev_len = len(env.diagnostics)
            prev_seen = set(env.seen_diagnostics)
            obj_ir, obj_t = lower_js_expr(expr.obj, env)
            if (
                not contains_unsupported(obj_ir)
                and obj_t.kind == "struct"
                and obj_t.struct_name
            ):
                st_def = env.struct_registry.get(obj_t.struct_name)
                if st_def is not None:
                    fld_t = env.struct_registry.field_type(st_def.name, expr.prop)
                    if fld_t is not None:
                        return _extract_struct_field_ir(obj_ir, expr.prop), fld_t
                    if st_def.name in env.closed_action_structs and expr.prop not in _JSON_OBJECT_MEMBERS:
                        return _missing_action_property(obj_ir, obj_t, env)
                    env.diag(
                        "warning",
                        f"unknown property '.{expr.prop}' on struct '{st_def.name}'",
                        expr.span,
                    )
                    return (
                        IRUnsupportedExpr(
                            f".{expr.prop}",
                            f"unknown struct field '.{expr.prop}'",
                            IRType.unknown(),
                            reported=True,
                        ),
                        IRType.unknown(),
                    )
            else:
                # Roll back speculative diagnostics if the object wasn't a typed struct.
                if contains_unsupported(obj_ir):
                    del env.diagnostics[prev_len:]
                    env.seen_diagnostics = prev_seen

        env.diag("warning", f"unsupported member access '.{expr.prop}'", expr.span)
        return (
            IRUnsupportedExpr(
                f".{expr.prop}",
                f"unsupported member '.{expr.prop}'",
                IRType.unknown(),
                reported=True,
            ),
            IRType.unknown(),
        )

    if isinstance(expr, JSCallExpr):
        callee = expr.callee
        if env.collection_target and isinstance(callee, JSMemberExpr) and static_member_key(callee) in ("get", "has"):
            probe = replace(env, diagnostics=[], seen_diagnostics=set())
            source, t = lower_js_expr(callee.obj, probe)
            if t.kind == "map" and not contains_unsupported(source):
                method = static_member_key(callee)
                if len(expr.args) != 1:
                    return _type_error(expr, env, f"Map.{method}() requires one key")
                key, kt = lower_js_expr(expr.args[0], env)
                if kt.kind != "string" or contains_unsupported(key):
                    return _type_error(expr, env, f"Map.{method}() requires a string key in this subset")
                payload = env.struct_registry.field_type(t.element_type.struct_name, "value")
                return IRCallExpr("map." + method, [source, key]), (
                    IRType.bool() if method == "has" else IRType.nullable(payload, "undefined")
                )
        if env.collection_target and isinstance(callee, JSMemberExpr) and static_member_key(callee) == "has":
            probe = replace(env, diagnostics=[], seen_diagnostics=set())
            source, st = lower_js_expr(callee.obj, probe)
            if st.kind == "set" and not contains_unsupported(source):
                if len(expr.args) != 1:
                    return _type_error(expr, env, "Set.has() requires exactly one argument")
                item, t = lower_js_expr(expr.args[0], env)
                if contains_unsupported(item):
                    return item, t
                elem = st.element_type
                if t.kind == "json":
                    tag = {"int": "number", "float": "number", "bool": "boolean", "string": "string"}[elem.kind]
                    return IRCallExpr(f"set.has_json_{tag}", [source, item]), IRType.bool()
                if t == elem or {t.kind, elem.kind} == {"int", "float"}:
                    return IRCallExpr("set.has", [source, item]), IRType.bool()
                if t.kind == "nullable":
                    return _type_error(expr, env, "Set.has() with a nullable key requires explicit narrowing")
                args = [source] if t.kind in ("null", "undefined") else [source, item]
                return IRCallExpr("set.no_match", args), IRType.bool()
        if env.strict_pure and env.pure_functions is not None:
            receiver = callee.obj if isinstance(callee, JSMemberExpr) else callee
            if isinstance(receiver, JSIdent) and receiver.name in ("Math", "String", "Number", "Boolean"):
                if env.pure_functions.shadows_builtin(receiver.name, env):
                    return _type_error(expr, env, f"dynamic dispatch through shadowed '{receiver.name}' is unsupported")
        if env.strict_pure and isinstance(callee, JSMemberExpr) and isinstance(callee.obj, JSUnsupportedExpr):
            return lower_js_expr(callee.obj, env)
        if not env.collection_target and env.strict_pure and isinstance(callee, JSMemberExpr) and isinstance(callee.obj, JSNewExpr):
            return lower_js_expr(callee.obj, env)
        if (
            env.collection_target
            and env.pure_functions is not None
            and env.struct_registry is not None
            and isinstance(callee, JSMemberExpr)
            and not callee.optional
            and not callee.computed
        ):
            method = callee.prop
            if method == "concat":
                prev_len = len(env.diagnostics)
                prev_seen = set(env.seen_diagnostics)
                recv_ir, recv_t = lower_js_expr(callee.obj, env, expected_type=expected_type)
                if not contains_unsupported(recv_ir) and recv_t.kind == "list" and recv_t.element_type is not None:
                    reg = env.struct_registry
                    target = expected_type if expected_type is not None and expected_type.kind == "list" else None
                    elem_t = target.element_type if target is not None else recv_t.element_type
                    parts = [(recv_ir, recv_t.element_type, True)]
                    for arg in expr.args:
                        context = target
                        if context is None and isinstance(arg, JSArrayLiteral) and not arg.elements:
                            context = recv_t
                        if not isinstance(arg, JSArrayLiteral):
                            context = target.element_type if target is not None else None
                        arg_ir, arg_t = lower_js_expr(arg, env, expected_type=context)
                        if contains_unsupported(arg_ir):
                            return arg_ir, IRType.unknown()
                        spread = arg_t.kind == "list" and arg_t.element_type is not None
                        part_type = arg_t.element_type if spread else arg_t
                        parts.append((arg_ir, part_type, spread))
                        if target is None:
                            elem_t = unify_types(elem_t, part_type, registry=reg)
                    if not reg.is_resolved(elem_t):
                        return _type_error(expr, env, "concat requires compatible, resolved element types")
                    return _coerce_collection_parts(parts, elem_t, env, expr, "concat")
                del env.diagnostics[prev_len:]
                env.seen_diagnostics = prev_seen
            _col_methods = {"filter", "map", "sort", "toSorted", "slice", "find", "findIndex", "some", "every", "reduce"}
            if method in _col_methods:
                calls = []
                cur_expr: JSExpr = expr
                while (
                    isinstance(cur_expr, JSCallExpr)
                    and not cur_expr.optional
                    and isinstance(cur_expr.callee, JSMemberExpr)
                    and not cur_expr.callee.optional
                    and not cur_expr.callee.computed
                    and cur_expr.callee.prop in _col_methods
                ):
                    calls.append(cur_expr)
                    cur_expr = cur_expr.callee.obj
                calls.reverse()
                prev_len = len(env.diagnostics)
                prev_seen = set(env.seen_diagnostics)
                probe_ir, probe_t = lower_js_expr(cur_expr, env)
                if not contains_unsupported(probe_ir) and probe_t.kind == "list" and probe_t.element_type is not None:
                    from ..react.collection_derivation import lower_collection_expr

                    lowered_col = lower_collection_expr(cur_expr, calls, env, expected_type=expected_type)
                    if lowered_col is None:
                        return IRUnsupportedExpr(f".{method}()", "unsupported collection expression", IRType.unknown(), reported=True), IRType.unknown()
                    return lowered_col
                if contains_unsupported(probe_ir):
                    del env.diagnostics[prev_len:]
                    env.seen_diagnostics = prev_seen
        if env.collection_target:
            env_call = _lower_env_api_call(expr, env, expected_type)
            if env_call is not None:
                return env_call
        if env.strict_pure and isinstance(callee, JSMemberExpr):
            method = static_member_key(callee)
            if method in ("some", "every", "map", "filter", "reduce", "find", "sort"):
                note = " and mutates its receiver" if method == "sort" else ""
                return _type_error(expr, env, f"runtime '.{method}()' requires model iteration in a Slint pure function{note}")
            api_path = [method or "[computed]"]
            root = callee.obj
            while isinstance(root, JSMemberExpr):
                api_path.insert(0, static_member_key(root) or "[computed]")
                root = root.obj
            if isinstance(root, JSIdent) and root.name in (
                "Date", "Intl", "window", "document", "localStorage", "navigator", "performance", "crypto", "console",
            ):
                name = ".".join([root.name, *api_path])
                return _type_error(expr, env, f"browser-dependent or effectful call '{name}()' is unsupported")
        if env.strict_pure and not isinstance(callee, (JSIdent, JSMemberExpr)):
            return _type_error(expr, env, "dynamic function dispatch is unsupported")
        # el.classList.contains("cls")
        if (
            isinstance(callee, JSMemberExpr)
            and not callee.computed
            and callee.prop == "contains"
            and isinstance(callee.obj, JSMemberExpr)
            and not callee.obj.computed
            and callee.obj.prop == "classList"
            and len(expr.args) == 1
            and isinstance(expr.args[0], JSLiteral)
            and expr.args[0].kind == "string"
        ):
            dom_node = _resolve_dom_expr(callee.obj.obj, env)
            if dom_node is not None and env.ensure_dom_class_state is not None:
                cls_name = str(expr.args[0].value)
                flag_name = env.ensure_dom_class_state(dom_node, cls_name)
                return IRVarRefExpr("state", flag_name), IRType.bool()

        # el.getAttribute("attr") on dynamic/non-folded path
        if (
            isinstance(callee, JSMemberExpr)
            and not callee.computed
            and callee.prop == "getAttribute"
            and len(expr.args) == 1
        ):
            dom_node = _resolve_dom_expr(callee.obj, env)
            a_ok, a_val = try_eval_static(expr.args[0], env)
            if dom_node is not None and a_ok and isinstance(a_val, str):
                raw_attr = dom_node.attributes.get(a_val)
                if raw_attr is None:
                    env.diag(
                        "info",
                        f"getAttribute('{a_val}') on <{dom_node.tag}> is absent (null)",
                        expr.span,
                        tag=dom_node.tag,
                    )
                    return (
                        IRUnsupportedExpr(
                            f"getAttribute('{a_val}')",
                            "missing HTML attribute",
                            IRType.string(),
                            reported=True,
                        ),
                        IRType.string(),
                    )
                return IRLiteralExpr(raw_attr, IRType.string()), IRType.string()

        # String methods via declarative mapping registry (e.g., trim, toLowerCase, includes).
        if isinstance(callee, JSMemberExpr) and not callee.computed:
            str_entry = env.js_registry.lookup_method("string", callee.prop)
            if str_entry is not None:
                recv_ir, recv_t = lower_js_expr(callee.obj, env)
                if contains_unsupported(recv_ir):
                    return (
                        IRUnsupportedExpr(
                            f".{callee.prop}()",
                            f"unsupported receiver for '.{callee.prop}()'",
                            IRType.unknown(),
                            reported=True,
                        ),
                        IRType.unknown(),
                    )
                if recv_t.kind == "string" or not str_entry.is_supported:
                    lowered_str = _lower_string_method(
                        recv_ir, callee.prop, expr.args, env, expr.span
                    )
                    if lowered_str is not None:
                        return lowered_str

        # Math.* pure helpers
        if (
            isinstance(callee, JSMemberExpr)
            and not callee.computed
            and isinstance(callee.obj, JSIdent)
            and callee.obj.name == "Math"
        ):
            m_entry = env.js_registry.lookup_method("Math", callee.prop)
            if m_entry is not None and m_entry.is_supported:
                if callee.prop in ("abs", "floor", "ceil", "round") and len(expr.args) != 1:
                    env.diag("warning", f"Math.{callee.prop}() requires 1 argument, got {len(expr.args)}", expr.span)
                    return IRUnsupportedExpr(f"Math.{callee.prop}()", "invalid Math arg count", IRType.unknown(), reported=True), IRType.unknown()
                if callee.prop in ("min", "max") and len(expr.args) < 1:
                    env.diag("warning", f"Math.{callee.prop}() requires at least 1 argument", expr.span)
                    return IRUnsupportedExpr(f"Math.{callee.prop}()", "invalid Math arg count", IRType.unknown(), reported=True), IRType.unknown()
                lowered_args = [lower_js_expr(a, env) for a in expr.args]
                if any(contains_unsupported(a[0]) for a in lowered_args):
                    return (
                        IRUnsupportedExpr(
                            f"Math.{callee.prop}()",
                            "unsupported Math argument",
                            IRType.unknown(),
                            reported=True,
                        ),
                        IRType.unknown(),
                    )
                if env.strict_pure or env.collection_target:
                    for _, a_t in lowered_args:
                        if a_t.kind not in ("int", "float"):
                            env.diag("warning", f"Math.{callee.prop}() requires numeric arguments, got '{a_t}'", expr.span)
                            return IRUnsupportedExpr(f"Math.{callee.prop}()", "non-numeric Math argument", IRType.unknown(), reported=True), IRType.unknown()
                if callee.prop in ("floor", "ceil", "round"):
                    res_t = IRType.int()
                elif any(a[1].kind == "float" for a in lowered_args):
                    res_t = IRType.float()
                elif lowered_args and all(a[1].kind == "int" for a in lowered_args):
                    res_t = IRType.int()
                else:
                    res_t = infer_expr_type(expr, env.var_types())
                return IRCallExpr(f"math.{callee.prop}", [a[0] for a in lowered_args]), res_t

        # String(x)
        if isinstance(callee, JSIdent) and callee.name == "String" and len(expr.args) == 1:
            arg_ir, arg_t = lower_js_expr(expr.args[0], env)
            if contains_unsupported(arg_ir):
                return arg_ir, IRType.string()
            converted = _js_string_expr(arg_ir, arg_t)
            if converted is None:
                return _type_error(expr, env, f"cannot convert '{arg_t.kind}' to a JavaScript string")
            return converted, IRType.string()

        # Inline pure user functions / arrow functions returning a single expression
        if isinstance(callee, JSIdent) and callee.name in env.functions:
            fn = env.functions[callee.name]
            if callee.name in env.call_stack:
                env.diag(
                    "warning",
                    f"recursive call to '{callee.name}' is not supported",
                    expr.span,
                )
                return (
                    IRUnsupportedExpr(
                        callee.name,
                        "recursion unsupported",
                        IRType.unknown(),
                        reported=True,
                    ),
                    IRType.unknown(),
                )
            ret_expr: JSExpr | None = None
            if isinstance(fn, JSArrowFunc) and not isinstance(fn.body, list):
                ret_expr = fn.body
            else:
                stmts = (
                    fn.body
                    if isinstance(fn, JSFuncDecl)
                    else (fn.body if isinstance(fn.body, list) else [])
                )
                if (
                    len(stmts) == 1
                    and isinstance(stmts[0], JSReturnStmt)
                    and stmts[0].value is not None
                ):
                    ret_expr = stmts[0].value
            if ret_expr is not None:
                if len(expr.args) != len(fn.params):
                    env.diag(
                        "warning",
                        f"function '{callee.name}' expected {len(fn.params)} argument(s), got {len(expr.args)}",
                        expr.span,
                    )
                pmap = {p: a for p, a in zip(fn.params, expr.args)}
                env.call_stack.add(callee.name)
                saved_locals = dict(env.local_exprs)
                saved_static = dict(env.static_values)
                try:
                    if fn.param_patterns:
                        pat_map = dict(fn.param_patterns)
                        for p_idx, (p_nm, arg_e) in enumerate(zip(fn.params, expr.args)):
                            if p_idx not in pat_map:
                                continue
                            a_ir, a_t = lower_js_expr(arg_e, env)
                            st_ok, st_val = try_eval_static(arg_e, env)
                            bs, ok = bind_destructuring_pattern(
                                pat_map[p_idx],
                                a_ir,
                                a_t,
                                env.struct_registry,
                                env.diag,
                                expr.span,
                                static_source=st_val,
                                has_static=st_ok and a_t.kind not in ("struct", "list"),
                                eval_default_fn=lambda de: (lambda r: (r[0], r[1], _static_to_ir(r[1])[0] if r[0] and _static_to_ir(r[1]) else None, _static_to_ir(r[1])[1] if r[0] and _static_to_ir(r[1]) else IRType.unknown()))(try_eval_static(de, env)),
                            )
                            if not ok:
                                return IRUnsupportedExpr(callee.name, "invalid destructured argument", IRType.unknown(), reported=True), IRType.unknown()
                            for b_nm, b_ir, b_t, b_sv, b_is_st in bs:
                                if b_is_st:
                                    env.static_values[b_nm] = b_sv
                                env.local_exprs[b_nm] = (b_ir, b_t)
                            pmap.pop(p_nm, None)
                    return lower_js_expr(
                        _substitute_expr(ret_expr, pmap),
                        env,
                        expected_type=expected_type,
                        struct_hint=struct_hint,
                    )
                finally:
                    env.local_exprs = saved_locals
                    env.static_values = saved_static
                    env.call_stack.discard(callee.name)

        callee_label = (
            callee.name
            if isinstance(callee, JSIdent)
            else (
                f"{callee.obj.name}.{callee.prop}"
                if isinstance(callee, JSMemberExpr) and isinstance(callee.obj, JSIdent)
                else (callee.prop if isinstance(callee, JSMemberExpr) else "call")
            )
        )
        env.diag(
            "warning",
            f"unsupported JavaScript call '{callee_label}()'",
            expr.span,
        )
        return (
            IRUnsupportedExpr(
                f"{callee_label}()",
                f"unsupported call '{callee_label}'",
                IRType.unknown(),
                reported=True,
            ),
            IRType.unknown(),
        )

    if isinstance(expr, JSNewExpr):
        if env.collection_target and isinstance(expr.callee, JSIdent) and expr.callee.name == "Map" and _unshadowed("Map", env):
            entries = _map_entries(expr.args[0]) if len(expr.args) == 1 else None
            if entries is None:
                return _type_error(expr, env, "new Map() requires a list of [key, value] pairs or an inline pair-producing map")
            value, t = lower_js_expr(entries, env, struct_hint="MapEntry")
            if contains_unsupported(value):
                return value, t
            if _string_key_entry_value(t, env) is None:
                return _type_error(expr, env, "new Map() requires string keys and a resolved non-nullable value type")
            return IRCallExpr("map.from", [value]), IRType("map", element_type=t.element_type)
        if env.collection_target and isinstance(expr.callee, JSIdent) and expr.callee.name == "Set" and _unshadowed("Set", env):
            if len(expr.args) != 1:
                return _type_error(expr, env, "new Set() requires a typed primitive list in this subset")
            value, t = lower_js_expr(expr.args[0], env)
            if contains_unsupported(value):
                return value, t
            if t.kind != "list" or t.element_type.kind not in ("int", "float", "bool", "string"):
                return _type_error(expr, env, "new Set() requires a list of supported primitive keys")
            return IRCallExpr("set.from", [value]), IRType("set", element_type=t.element_type)
        if isinstance(expr.callee, JSIdent) and expr.callee.name == "Date" and _unshadowed("Date", env):
            if not env.collection_target:
                return _type_error(expr, env, "JavaScript Date construction and calendar/time-zone operations are unsupported")
            if not expr.args:
                return IRCallExpr("date.from_now", []), IRType.date()
            if len(expr.args) == 1:
                arg_ir, arg_t = lower_js_expr(expr.args[0], env)
                if contains_unsupported(arg_ir):
                    return arg_ir, IRType.date()
                if arg_t.kind in ("int", "float"):
                    return IRCallExpr("date.from_ms", [arg_ir]), IRType.date()
                if arg_t.kind == "date":
                    return arg_ir, IRType.date()
                if arg_t.kind == "string":
                    if isinstance(arg_ir, IRLiteralExpr) and isinstance(arg_ir.value, str) and _is_static_utc_iso(arg_ir.value):
                        return IRCallExpr("date.from_string_utc", [arg_ir]), IRType.date()
                    return IRCallExpr("date.from_string_local", [arg_ir]), IRType.date()
                return _type_error(expr, env, f"unsupported argument type '{arg_t}' for new Date()")
            if 2 <= len(expr.args) <= 7:
                lowered = [lower_js_expr(a, env) for a in expr.args]
                if any(contains_unsupported(a) for a, _ in lowered):
                    return next((a, t) for a, t in lowered if contains_unsupported(a))
                if any(t.kind not in ("int", "float") for _, t in lowered):
                    return _type_error(expr, env, "new Date(year, month, ...) requires numeric arguments")
                return IRCallExpr("date.from_local_parts", [a for a, _ in lowered]), IRType.date()
            return _type_error(expr, env, "new Date() supports 0 to 7 arguments")
        ctor_name = expr.callee.name if isinstance(expr.callee, JSIdent) else type(expr.callee).__name__
        return _type_error(expr, env, f"new {ctor_name}() expression is not supported")

    if isinstance(expr, JSUnsupportedExpr):
        if env.strict_pure and expr.source.startswith("new Date"):
            return _type_error(expr, env, "JavaScript Date construction and calendar/time-zone operations are unsupported")
        env.diag(
            "warning",
            f"unsupported JavaScript expression: {expr.reason} ({expr.source})",
            expr.span,
        )
        return (
            IRUnsupportedExpr(
                expr.source,
                expr.reason,
                IRType.unknown(),
                reported=True,
            ),
            IRType.unknown(),
        )

    env.diag(
        "warning",
        f"unsupported JavaScript expression node '{type(expr).__name__}'",
        expr.span,
    )
    return (
        IRUnsupportedExpr(
            type(expr).__name__,
            "unsupported expression",
            IRType.unknown(),
            reported=True,
        ),
        IRType.unknown(),
    )
