from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from ..ir import (
    Diagnostic,
    IRBinaryExpr,
    IRCallExpr,
    IRExpr,
    IRFieldAccessExpr,
    IRIndexExpr,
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
    JSLiteral,
    JSMemberExpr,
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
)
from .struct_types import StructRegistry, bind_destructuring_pattern, types_compatible
from .type_infer import infer_expr_type, unify_types


class _UnsetType:
    pass


_UNSET = _UnsetType()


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
        return val != 0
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
        )
    if isinstance(expr, JSSpreadElement):
        return JSSpreadElement(_substitute_expr(expr.argument, param_map), expr.span)
    if isinstance(expr, JSObjectLiteral):
        return JSObjectLiteral(
            [(k, _substitute_expr(v, param_map)) for k, v in expr.entries],
            expr.span,
        )
    if isinstance(expr, JSArrayLiteral):
        return JSArrayLiteral(
            [_substitute_expr(el, param_map) for el in expr.elements],
            expr.span,
        )
    if isinstance(expr, JSCallExpr):
        return JSCallExpr(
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


def try_eval_static(expr: JSExpr, env: JSLoweringEnv) -> tuple[bool, Any]:
    """Attempt side-effect-free compile-time evaluation of a JSExpr."""
    if isinstance(expr, JSLiteral):
        if expr.kind == "undefined":
            return True, JS_UNDEFINED
        if expr.kind == "null":
            return True, None
        return True, expr.value

    if isinstance(expr, JSIdent):
        if expr.name in env.static_values:
            return True, env.static_values[expr.name]
        if expr.name in env.local_exprs:
            l_ir, _ = env.local_exprs[expr.name]
            if isinstance(l_ir, IRLiteralExpr):
                return True, l_ir.value
        if expr.name in env.dom_refs:
            return True, env.dom_refs[expr.name]
        if expr.name in env.dom_list_refs:
            return True, env.dom_list_refs[expr.name]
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
                out_parts.append(_js_str(v))
        return True, "".join(out_parts)

    if isinstance(expr, JSUnaryExpr):
        ok, v = try_eval_static(expr.arg, env)
        if not ok:
            return False, None
        if expr.op == "!":
            return True, not is_static_truthy(v)
        if expr.op == "-" and isinstance(v, (int, float)) and not isinstance(v, bool):
            return True, -v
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
                return (True, lv % rv) if rv != 0 else (False, None)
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
        ok, obj_val = try_eval_static(expr.obj, env)
        if not ok:
            return False, None
        if not expr.computed:
            if isinstance(obj_val, dict):
                return True, obj_val.get(expr.prop, JS_UNDEFINED)
            if isinstance(obj_val, (str, list)) and expr.prop == "length":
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
                        return True, recv_val.strip()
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
            if a_ok and _is_static_scalar(a_val):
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
    if ir_type.kind == "int":
        if isinstance(ir_expr, IRLiteralExpr) and isinstance(ir_expr.value, int):
            return IRLiteralExpr(bool(ir_expr.value), IRType.bool()), True
        return IRBinaryExpr("!=", ir_expr, IRLiteralExpr(0, IRType.int())), True
    if ir_type.kind == "float":
        if isinstance(ir_expr, IRLiteralExpr) and isinstance(ir_expr.value, (int, float)):
            return IRLiteralExpr(bool(ir_expr.value), IRType.bool()), True
        return IRBinaryExpr("!=", ir_expr, IRLiteralExpr(0.0, IRType.float())), True
    if ir_type.kind == "string":
        if isinstance(ir_expr, IRLiteralExpr) and isinstance(ir_expr.value, str):
            return IRLiteralExpr(ir_expr.value != "", IRType.bool()), True
        return IRBinaryExpr("!=", ir_expr, IRLiteralExpr("", IRType.string())), True
    if ir_type.kind == "void":
        return IRLiteralExpr(False, IRType.bool()), True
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
        right_ir, r_ok = lower_js_condition(expr.right, env)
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
        if len(args) != 0:
            env.diag("warning", "String.trim() takes no arguments", span)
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
        rep_ir, _ = lower_js_expr(args[1], env)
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
    if isinstance(base_ir, IRStructLiteralExpr) and field_name in base_ir.fields:
        return base_ir.fields[field_name]
    if isinstance(base_ir, IRVarRefExpr):
        return IRVarRefExpr(base_ir.scope, base_ir.name, base_ir.field_path + (field_name,))
    return IRFieldAccessExpr(base_ir, field_name)


def lower_js_expr(
    expr: JSExpr,
    env: JSLoweringEnv,
    *,
    expected_type: IRType | None = None,
    struct_hint: str = "Object",
) -> tuple[IRExpr, IRType]:
    """Lower a JSExpr into a typed framework-neutral IRExpr."""
    if isinstance(expr, JSLiteral):
        if expr.kind == "int":
            return IRLiteralExpr(int(expr.value), IRType.int()), IRType.int()
        if expr.kind == "float":
            return IRLiteralExpr(float(expr.value), IRType.float()), IRType.float()
        if expr.kind == "string":
            return IRLiteralExpr(str(expr.value), IRType.string()), IRType.string()
        if expr.kind == "bool":
            return IRLiteralExpr(bool(expr.value), IRType.bool()), IRType.bool()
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
        if st_ok and isinstance(st_val, list) and isinstance(expr, JSCallExpr) and env.struct_registry is not None:
            return _lift_static_list_to_ir(st_val, env, expr.span, expected_type=expected_type, struct_hint=struct_hint)

    if isinstance(expr, JSObjectLiteral):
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

            ordered: dict[str, tuple[IRExpr, IRType]] = {}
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
                                ordered.update(conv_fields)
                                continue
                    sp_ir, sp_t = lower_js_expr(v_expr.argument, env, struct_hint=struct_hint)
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
                    for f in sp_st.fields:
                        ordered[f.name] = (_extract_struct_field_ir(sp_ir, f.name), f.field_type)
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
                    ordered[k] = (val_ir, val_t)
                else:
                    env.diag("warning", "unsupported object literal entry", expr.span)
                    return (
                        IRUnsupportedExpr("{...}", "unsupported object entry", IRType.unknown(), reported=True),
                        IRType.unknown(),
                    )

            if expected_type is not None and expected_type.kind == "struct" and expected_type.struct_name:
                err = reg.validate_object_fields(expected_type.struct_name, ordered)
                if err is not None:
                    env.diag("warning", err, expr.span)
                    return (
                        IRUnsupportedExpr("{...}", err, expected_type, reported=True),
                        expected_type,
                    )
                assert exp_st_def is not None
                return (
                    IRStructLiteralExpr(
                        expected_type.struct_name,
                        {f.name: ordered[f.name][0] for f in exp_st_def.fields},
                    ),
                    expected_type,
                )
            if not ordered:
                env.diag("warning", "empty object literal '{}' requires an explicit struct type", expr.span)
                return (
                    IRUnsupportedExpr("{}", "empty object literal unsupported", IRType.unknown(), reported=True),
                    IRType.unknown(),
                )
            s_name = reg.register_inferred(struct_hint, {k: t for k, (_, t) in ordered.items()})
            return (
                IRStructLiteralExpr(s_name, {k: e for k, (e, _) in ordered.items()}),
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
        if any(isinstance(el, JSSpreadElement) for el in expr.elements):
            st_ok, st_val = try_eval_static(expr, env)
            if not (st_ok and isinstance(st_val, list)):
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
                    if not types_compatible(el_t, elem_exp):
                        env.diag(
                            "warning",
                            f"array element type '{el_t.kind}' is incompatible with expected '{elem_exp.kind}'",
                            getattr(el, "span", expr.span),
                        )
                        return IRUnsupportedExpr("[...]", "array element type mismatch", expected_type, reported=True), expected_type  # type: ignore[arg-type]
                    items_out.append(el_ir)
                return IRListLiteralExpr(items_out, elem_exp), IRType.list_of(elem_exp)

            if all(isinstance(el, JSObjectLiteral) for el in expr.elements):
                row_dicts: list[dict[str, tuple[IRExpr, IRType]]] = []
                all_keys: list[str] = []
                merged_types = {}
                key_set_ref: set[str] | None = None
                for el in expr.elements:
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
                        merged_types[k] = t if k not in merged_types else unify_types(merged_types[k], t)
                        if merged_types[k].kind == "unknown":
                            env.diag("warning", f"incompatible types for field '{k}' across array elements", el.span)
                            return IRUnsupportedExpr("[...]", f"incompatible field '{k}' types", IRType.unknown(), reported=True), IRType.unknown()
                    row_dicts.append(row_map)
                s_name = reg.register_inferred(struct_hint, {k: merged_types[k] for k in all_keys})
                items_ir = [IRStructLiteralExpr(s_name, {k: rm[k][0] for k in all_keys}) for rm in row_dicts]
                return IRListLiteralExpr(items_ir, IRType.struct_ref(s_name)), IRType.list_of(IRType.struct_ref(s_name))

            items_gen: list[IRExpr] = []
            elem_t = None
            for el in expr.elements:
                sub_ir, sub_t = lower_js_expr(el, env, struct_hint=f"{struct_hint}Item")
                if contains_unsupported(sub_ir) or sub_t.kind == "unknown":
                    return IRUnsupportedExpr("[...]", "unsupported array element", IRType.unknown(), reported=True), IRType.unknown()
                items_gen.append(sub_ir)
                elem_t = sub_t if elem_t is None else unify_types(elem_t, sub_t)
                if elem_t.kind == "unknown":
                    env.diag("warning", "heterogeneous array literal is not supported in Slint", expr.span)
                    return IRUnsupportedExpr("[...]", "heterogeneous array literal", IRType.unknown(), reported=True), IRType.unknown()
            et = elem_t or IRType.unknown()
            return IRListLiteralExpr(items_gen, et), IRType.list_of(et)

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
                sub_ir, _ = lower_js_expr(p, env)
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
                parts.append(sub_ir)
        return IRTemplateExpr(parts), IRType.string()

    if isinstance(expr, JSUnaryExpr):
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
            return lower_js_expr(expr.arg, env)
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

        mapped_op = _BINARY_OP_MAP.get(expr.op)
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
        elif mapped_op == "/" and left_t.kind == "int" and right_t.kind == "int":
            res_t = IRType.float()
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
                expr.consequent if is_static_truthy(t_st_val) else expr.alternate, env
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
        cons_ir, cons_t = lower_js_expr(expr.consequent, env)
        alt_ir, alt_t = lower_js_expr(expr.alternate, env)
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
        res_t = cons_t if cons_t.kind != "unknown" else alt_t
        if {cons_t.kind, alt_t.kind} == {"int", "float"}:
            res_t = IRType.float()
        return IRTernaryExpr(test_ir, cons_ir, alt_ir), res_t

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
            obj_ir, _ = lower_js_expr(expr.obj, env)
            if contains_unsupported(obj_ir):
                return obj_ir, IRType.int()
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
                res_t = infer_expr_type(expr, env.var_types())
                return IRCallExpr(f"math.{callee.prop}", [a[0] for a in lowered_args]), res_t

        # String(x)
        if isinstance(callee, JSIdent) and callee.name == "String" and len(expr.args) == 1:
            arg_ir, _ = lower_js_expr(expr.args[0], env)
            if contains_unsupported(arg_ir):
                return arg_ir, IRType.string()
            return IRCallExpr("str", [arg_ir]), IRType.string()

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

    if isinstance(expr, JSUnsupportedExpr):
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
