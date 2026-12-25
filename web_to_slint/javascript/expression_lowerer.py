from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from ..ir import (
    Diagnostic,
    IRBinaryExpr,
    IRCallExpr,
    IRExpr,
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
    JSArrayLiteral,
    JSArrowFunc,
    JSAssignExpr,
    JSBinaryExpr,
    JSCallExpr,
    JSExpr,
    JSFuncDecl,
    JSIdent,
    JSLiteral,
    JSMemberExpr,
    JSObjectLiteral,
    JSReturnStmt,
    JSTemplateLiteral,
    JSTernaryExpr,
    JSUnaryExpr,
    JSUnsupportedExpr,
    JSUpdateExpr,
    SourceSpan,
)
from .type_infer import infer_expr_type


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
    mutated_text_nodes: set[int] = field(default_factory=set)
    mutated_text_idents: set[str] = field(default_factory=set)
    active_event_param: str | None = None
    active_event_target_node: IRNode | None = None
    active_event_target_type: IRType | None = None
    call_stack: set[str] = field(default_factory=set)
    in_foreach_callback: bool = False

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
    if isinstance(expr, IRListLiteralExpr):
        return any(contains_unsupported(item) for item in expr.items)
    if isinstance(expr, IRStructLiteralExpr):
        return any(contains_unsupported(v) for v in expr.fields.values())
    return False


def _is_static_scalar(val: Any) -> bool:
    return val is None or isinstance(val, (bool, int, float, str))


def _static_to_ir(val: Any) -> tuple[IRExpr, IRType] | None:
    if isinstance(val, bool):
        return IRLiteralExpr(val, IRType.bool()), IRType.bool()
    if isinstance(val, int):
        return IRLiteralExpr(val, IRType.int()), IRType.int()
    if isinstance(val, float):
        return IRLiteralExpr(val, IRType.float()), IRType.float()
    if isinstance(val, str):
        return IRLiteralExpr(val, IRType.string()), IRType.string()
    if val is None:
        return IRLiteralExpr(None, IRType.void()), IRType.void()
    return None


def is_static_truthy(val: Any) -> bool:
    """JavaScript truthiness for compile-time static values."""
    if val is None or val is False:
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


def _node_has_element_children(node: IRNode) -> bool:
    return any(
        isinstance(c, IRNode) and c.role != "text_node" for c in node.children
    )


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
    if val is None:
        return "undefined"
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, float) and val.is_integer():
        return str(int(val))
    return str(val)


def try_eval_static(expr: JSExpr, env: JSLoweringEnv) -> tuple[bool, Any]:
    """Attempt side-effect-free compile-time evaluation of a JSExpr."""
    if isinstance(expr, JSLiteral):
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
            ok, v = try_eval_static(v_expr, env)
            if not ok:
                return False, None
            obj[k] = v
        return True, obj

    if isinstance(expr, JSArrayLiteral):
        arr: list[Any] = []
        for el_expr in expr.elements:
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
            if isinstance(lv, bool) != isinstance(rv, bool):
                if op == "===":
                    return True, False
            return True, lv == rv
        if op in ("!==", "!="):
            if isinstance(lv, IRNode) or isinstance(rv, IRNode):
                return True, lv is not rv
            if isinstance(lv, bool) != isinstance(rv, bool):
                if op == "!==":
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
                return True, obj_val.get(expr.prop, None)
            if isinstance(obj_val, (str, list)) and expr.prop == "length":
                return True, len(obj_val)
            if isinstance(obj_val, IRNode):
                if expr.prop == "textContent" and (
                    _node_has_element_children(obj_val)
                    or _node_text_is_static(obj_val, env)
                ):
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
            return True, obj_val.get(_js_str(idx_val), None)
        if isinstance(obj_val, list) and isinstance(idx_val, int) and not isinstance(idx_val, bool):
            if 0 <= idx_val < len(obj_val):
                return True, obj_val[idx_val]
            return True, None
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


def lower_js_expr(expr: JSExpr, env: JSLoweringEnv) -> tuple[IRExpr, IRType]:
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
            if conv is not None and sv is not None:
                return conv
            if sv is None:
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
        if st_ok and st_val is not None and _is_static_scalar(st_val):
            conv = _static_to_ir(st_val)
            if conv is not None:
                return conv

    if isinstance(expr, (JSObjectLiteral, JSArrayLiteral)):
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
                if _node_has_element_children(dom_node) or _node_text_is_static(
                    dom_node, env
                ):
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
                try:
                    return lower_js_expr(_substitute_expr(ret_expr, pmap), env)
                finally:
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
