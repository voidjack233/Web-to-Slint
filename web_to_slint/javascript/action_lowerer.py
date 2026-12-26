from __future__ import annotations

from typing import Any

from ..css import parse_px
from ..ir import (
    IRAction,
    IRAssignTarget,
    IRBinaryExpr,
    IRCallExpr,
    IRExpr,
    IRFieldAccessExpr,
    IRIfAction,
    IRIndexExpr,
    IRLetAction,
    IRListLiteralExpr,
    IRLiteralExpr,
    IRNode,
    IRSetFieldAction,
    IRSetStateAction,
    IRStructLiteralExpr,
    IRTemplateExpr,
    IRTernaryExpr,
    IRType,
    IRUnaryExpr,
    IRUnsupportedAction,
    IRVarRefExpr,
)
from .expression_lowerer import (
    JSLoweringEnv,
    StaticDictLookup,
    _match_static_dict_lookup,
    _negate_bool_ir,
    _static_to_ir,
    _substitute_expr,
    contains_unsupported,
    is_static_truthy,
    lower_js_condition,
    lower_js_expr,
    try_eval_static,
)
from .script_ast import (
    JSArrowFunc,
    JSAssignExpr,
    JSCallExpr,
    JSDestructVarDecl,
    JSExpr,
    JSExprStmt,
    JSForOfStmt,
    JSFuncDecl,
    JSIdent,
    JSIfStmt,
    JSLiteral,
    JSMemberExpr,
    JSReturnStmt,
    JSStmt,
    JSTernaryExpr,
    JSUnaryExpr,
    JSUnsupportedStmt,
    JSUpdateExpr,
    JSVarDecl,
    SourceSpan,
)
from .struct_types import bind_destructuring_pattern

# CSS camelCase DOM style property -> canonical kebab-case CSS property name
DOM_STYLE_PROP_MAP: dict[str, str] = {
    "color": "color",
    "background": "background",
    "backgroundColor": "background-color",
    "borderColor": "border-color",
    "borderWidth": "border-width",
    "borderRadius": "border-radius",
    "opacity": "opacity",
    "width": "width",
    "height": "height",
    "minWidth": "min-width",
    "maxWidth": "max-width",
    "minHeight": "min-height",
    "maxHeight": "max-height",
    "fontSize": "font-size",
    "display": "display",
    "visibility": "visibility",
}


def _collect_state_deps(expr: IRExpr) -> set[str]:
    deps: set[str] = set()
    if isinstance(expr, IRVarRefExpr) and expr.scope == "state":
        deps.add(expr.name)
    elif isinstance(expr, IRUnaryExpr):
        deps.update(_collect_state_deps(expr.operand))
    elif isinstance(expr, IRBinaryExpr):
        deps.update(_collect_state_deps(expr.left))
        deps.update(_collect_state_deps(expr.right))
    elif isinstance(expr, IRTernaryExpr):
        deps.update(_collect_state_deps(expr.condition))
        deps.update(_collect_state_deps(expr.when_true))
        deps.update(_collect_state_deps(expr.when_false))
    elif isinstance(expr, IRCallExpr):
        for a in expr.args:
            deps.update(_collect_state_deps(a))
    elif isinstance(expr, IRTemplateExpr):
        for p in expr.parts:
            if not isinstance(p, str):
                deps.update(_collect_state_deps(p))
    elif isinstance(expr, IRIndexExpr):
        deps.update(_collect_state_deps(expr.target))
        deps.update(_collect_state_deps(expr.index))
    elif isinstance(expr, IRFieldAccessExpr):
        deps.update(_collect_state_deps(expr.target))
    elif isinstance(expr, IRStructLiteralExpr):
        for v in expr.fields.values():
            deps.update(_collect_state_deps(v))
    elif isinstance(expr, IRListLiteralExpr):
        for item in expr.items:
            deps.update(_collect_state_deps(item))
    return deps


def _resolve_state_assign_target(
    expr: JSExpr,
    env: JSLoweringEnv,
    span: SourceSpan,
) -> tuple[IRAssignTarget, IRType, str] | None:
    """Resolve a mutable state field/index chain (e.g., `user.meta.role` or `items[i].done`)."""
    if isinstance(expr, JSIdent):
        if expr.name in env.const_vars or expr.name in env.static_values:
            env.diag(
                "warning",
                f"cannot mutate fields of const variable '{expr.name}'; declare with 'let' for mutable state",
                span,
            )
            return None
        if expr.name in env.state_vars:
            return IRVarRefExpr("state", expr.name), env.state_vars[expr.name], expr.name
        return None
    if isinstance(expr, JSMemberExpr) and not expr.computed:
        base = _resolve_state_assign_target(expr.obj, env, span)
        if base is None:
            return None
        base_target, base_t, root_name = base
        if base_t.kind != "struct" or not base_t.struct_name or env.struct_registry is None:
            env.diag(
                "warning",
                f"cannot assign property '.{expr.prop}' on non-struct target of type '{base_t.kind}'",
                span,
            )
            return None
        fld_t = env.struct_registry.field_type(base_t.struct_name, expr.prop)
        if fld_t is None:
            env.diag(
                "warning",
                f"unknown property '.{expr.prop}' on struct '{base_t.struct_name}'",
                span,
            )
            return None
        if isinstance(base_target, IRVarRefExpr):
            return (
                IRVarRefExpr(base_target.scope, base_target.name, base_target.field_path + (expr.prop,)),
                fld_t,
                root_name,
            )
        return IRFieldAccessExpr(base_target, expr.prop), fld_t, root_name
    if isinstance(expr, JSMemberExpr) and expr.computed and expr.index_expr is not None:
        base = _resolve_state_assign_target(expr.obj, env, span)
        if base is None:
            return None
        base_target, base_t, root_name = base
        if base_t.kind != "list" or base_t.element_type is None or base_t.element_type.kind == "unknown":
            env.diag(
                "warning",
                f"cannot index non-list target of type '{base_t.kind}'",
                span,
            )
            return None
        idx_ir, idx_t = lower_js_expr(expr.index_expr, env)
        if contains_unsupported(idx_ir) or idx_t.kind not in ("int", "float"):
            return None
        if isinstance(idx_ir, IRLiteralExpr) and isinstance(idx_ir.value, (int, float)) and idx_ir.value < 0:
            env.diag(
                "warning",
                "negative array index returns undefined in JavaScript and is not supported in Slint",
                span,
            )
            return None
        return IRIndexExpr(base_target, idx_ir), base_t.element_type, root_name
    return None


def _eval_static_default(de: JSExpr, env: JSLoweringEnv) -> tuple[bool, Any, IRExpr | None, IRType]:
    ok, val = try_eval_static(de, env)
    if not ok:
        return False, None, None, IRType.unknown()
    sc = _static_to_ir(val)
    if sc is not None and val is not None:
        return True, val, sc[0], sc[1]
    return True, val, None, IRType.unknown()


def _substitute_stmt(stmt: JSStmt, param_map: dict[str, JSExpr]) -> JSStmt:
    if isinstance(stmt, JSVarDecl):
        return JSVarDecl(
            stmt.kind,
            stmt.name,
            _substitute_expr(stmt.init, param_map) if stmt.init is not None else None,
            stmt.span,
        )
    if isinstance(stmt, JSDestructVarDecl):
        return JSDestructVarDecl(
            stmt.kind,
            stmt.pattern,
            _substitute_expr(stmt.init, param_map),
            stmt.span,
        )
    if isinstance(stmt, JSExprStmt):
        return JSExprStmt(_substitute_expr(stmt.expr, param_map), stmt.span)
    if isinstance(stmt, JSIfStmt):
        return JSIfStmt(
            _substitute_expr(stmt.test, param_map),
            [_substitute_stmt(s, param_map) for s in stmt.consequent],
            [_substitute_stmt(s, param_map) for s in stmt.alternate],
            stmt.span,
        )
    if isinstance(stmt, JSReturnStmt):
        return JSReturnStmt(
            _substitute_expr(stmt.value, param_map) if stmt.value is not None else None,
            stmt.span,
        )
    if isinstance(stmt, JSForOfStmt):
        return JSForOfStmt(
            stmt.var_name,
            _substitute_expr(stmt.iterable, param_map),
            [_substitute_stmt(s, param_map) for s in stmt.body],
            stmt.span,
        )
    return stmt


def _resolve_dom_target(expr: JSExpr, env: JSLoweringEnv) -> IRNode | None:
    if isinstance(expr, JSIdent) and expr.name in env.dom_refs:
        return env.dom_refs[expr.name]
    if env.resolve_inline_dom is not None:
        return env.resolve_inline_dom(expr)
    return None


def _resolve_dom_list_target(expr: JSExpr, env: JSLoweringEnv) -> list[IRNode] | None:
    if isinstance(expr, JSIdent) and expr.name in env.dom_list_refs:
        return env.dom_list_refs[expr.name]
    if env.resolve_inline_dom_list is not None:
        return env.resolve_inline_dom_list(expr)
    return None


def _collect_written_targets(stmts: list[JSStmt], out: set[tuple[str, str]]) -> None:
    """Collect (receiver_name, property_name) pairs mutated inside a statement list."""
    for s in stmts:
        if isinstance(s, JSExprStmt) and isinstance(s.expr, JSAssignExpr):
            left = s.expr.left
            if isinstance(left, JSIdent):
                out.add(("var", left.name))
            elif (
                isinstance(left, JSMemberExpr)
                and not left.computed
                and isinstance(left.obj, JSIdent)
            ):
                out.add((left.obj.name, left.prop))
        elif isinstance(s, JSIfStmt):
            _collect_written_targets(s.consequent, out)
            _collect_written_targets(s.alternate, out)


def _find_async_continuation_info(
    stmts: list[JSStmt], env: JSLoweringEnv
) -> tuple[str, SourceSpan, set[tuple[str, str]]] | None:
    """Detect unsupported async calls (e.g., setTimeout) and targets restored by their callbacks."""
    for s in stmts:
        if isinstance(s, JSExprStmt) and isinstance(s.expr, JSCallExpr):
            callee = s.expr.callee
            if isinstance(callee, JSIdent) and env.js_registry.is_async_continuation(
                callee.name
            ):
                cb_writes: set[tuple[str, str]] = set()
                for arg in s.expr.args:
                    if isinstance(arg, JSArrowFunc):
                        cb_stmts = (
                            arg.body
                            if isinstance(arg.body, list)
                            else [JSExprStmt(arg.body, arg.span)]
                        )
                        _collect_written_targets(cb_stmts, cb_writes)
                return callee.name, s.span, cb_writes
        if isinstance(s, JSIfStmt):
            found = _find_async_continuation_info(s.consequent, env)
            if found is not None:
                return found
            found = _find_async_continuation_info(s.alternate, env)
            if found is not None:
                return found
    return None


def _select_options(node: IRNode) -> list[str]:
    opts: list[str] = []
    for child in node.children:
        if not isinstance(child, IRNode):
            continue
        if child.tag == "option":
            opts.append(child.text)
        else:
            opts.extend(_select_options(child))
    return opts


def _lower_style_value(
    css_prop: str,
    val_expr: JSExpr,
    target_type: IRType,
    env: JSLoweringEnv,
    span: SourceSpan,
) -> IRExpr | None:
    st_ok, st_val = try_eval_static(val_expr, env)
    if st_ok and isinstance(st_val, str):
        raw = st_val.strip()
        if target_type.kind == "color":
            return IRLiteralExpr(raw, IRType.color())
        if target_type.kind == "length":
            px = parse_px(raw)
            if px is not None:
                fmt = f"{int(px)}px" if float(px).is_integer() else f"{px:g}px"
                return IRLiteralExpr(fmt, IRType.length())
            env.diag(
                "warning",
                f"unsupported dynamic length '{raw}' for style.{css_prop}",
                span,
            )
            return None
        if target_type.kind == "float":
            try:
                return IRLiteralExpr(float(raw), IRType.float())
            except ValueError:
                env.diag(
                    "warning",
                    f"invalid numeric style value '{raw}' for style.{css_prop}",
                    span,
                )
                return None
        if target_type.kind == "bool" and css_prop == "visibility":
            low = raw.lower()
            if low == "hidden":
                return IRLiteralExpr(False, IRType.bool())
            if low == "visible":
                return IRLiteralExpr(True, IRType.bool())
    lowered, _ = lower_js_expr(val_expr, env)
    if contains_unsupported(lowered):
        return None
    return lowered


def _lower_dom_mutation(
    dom_node: IRNode,
    prop_name: str,
    op: str,
    rhs: JSExpr,
    env: JSLoweringEnv,
    span: SourceSpan,
) -> list[IRAction]:
    if op != "=":
        env.diag(
            "warning",
            f"compound assignment '{op}' on DOM property '.{prop_name}' is not supported",
            span,
            tag=dom_node.tag,
        )
        return [
            IRUnsupportedAction(
                f".{prop_name} {op} ...",
                "compound DOM assignment unsupported",
                reported=True,
            )
        ]

    if prop_name == "textContent" and env.ensure_dom_text_state is not None:
        val_ir, _ = lower_js_expr(rhs, env)
        if contains_unsupported(val_ir):
            return [
                IRUnsupportedAction(
                    ".textContent =",
                    "unsupported textContent value",
                    reported=True,
                )
            ]
        st_name = env.ensure_dom_text_state(dom_node)
        env.mutated_text_nodes.add(id(dom_node))
        return [IRSetStateAction(st_name, val_ir)]

    if prop_name == "value" and env.ensure_dom_value_state is not None:
        val_ir, _ = lower_js_expr(rhs, env)
        if contains_unsupported(val_ir):
            return [
                IRUnsupportedAction(
                    ".value =", "unsupported value assignment", reported=True
                )
            ]
        st_name = env.ensure_dom_value_state(dom_node)
        out: list[IRAction] = [IRSetStateAction(st_name, val_ir)]
        if dom_node.tag == "select" and env.ensure_select_index_state is not None:
            opts = _select_options(dom_node)
            if opts:
                idx_st = env.ensure_select_index_state(dom_node)
                st_ok, st_val = try_eval_static(rhs, env)
                if st_ok and isinstance(st_val, str) and st_val in opts:
                    out.append(
                        IRSetStateAction(
                            idx_st, IRLiteralExpr(opts.index(st_val), IRType.int())
                        )
                    )
                else:
                    chain: IRExpr = IRLiteralExpr(0, IRType.int())
                    for i in range(len(opts) - 1, -1, -1):
                        chain = IRTernaryExpr(
                            IRBinaryExpr(
                                "==", val_ir, IRLiteralExpr(opts[i], IRType.string())
                            ),
                            IRLiteralExpr(i, IRType.int()),
                            chain,
                        )
                    out.append(IRSetStateAction(idx_st, chain))
        return out

    if prop_name == "checked" and env.ensure_dom_checked_state is not None:
        cond_ir, ok = lower_js_condition(rhs, env)
        if not ok:
            return [
                IRUnsupportedAction(
                    ".checked =", "unsupported checked value", reported=True
                )
            ]
        st_name = env.ensure_dom_checked_state(dom_node)
        return [IRSetStateAction(st_name, cond_ir)]

    if prop_name == "disabled" and env.ensure_dom_disabled_state is not None:
        cond_ir, ok = lower_js_condition(rhs, env)
        if not ok:
            return [
                IRUnsupportedAction(
                    ".disabled =", "unsupported disabled value", reported=True
                )
            ]
        st_name = env.ensure_dom_disabled_state(dom_node)
        return [IRSetStateAction(st_name, cond_ir)]

    if prop_name == "className" and env.record_classname_assignment is not None:
        st_ok, st_val = try_eval_static(rhs, env)
        if st_ok and isinstance(st_val, str):
            target_classes = set(st_val.split())
            marker = IRSetStateAction(
                "__classname_pending__", IRLiteralExpr(st_val, IRType.string())
            )
            env.record_classname_assignment(dom_node, target_classes, marker)
            return [marker]
        env.diag(
            "warning",
            f"className assignment on <{dom_node.tag}> requires a statically resolvable string",
            span,
            tag=dom_node.tag,
        )
        return [
            IRUnsupportedAction(
                ".className =",
                "dynamic className assignment unsupported",
                reported=True,
            )
        ]

    if prop_name == "innerHTML":
        env.diag(
            "warning",
            f"setting innerHTML on <{dom_node.tag}> is not supported",
            span,
            tag=dom_node.tag,
        )
        return [
            IRUnsupportedAction(
                "innerHTML =", "innerHTML mutation unsupported", reported=True
            )
        ]

    entry = env.js_registry.lookup_property("element", prop_name)
    if entry is not None and not entry.is_supported:
        env.diag(
            "warning",
            f"unsupported DOM property mutation '.{prop_name}' on <{dom_node.tag}> - {entry.limitations}",
            span,
            tag=dom_node.tag,
        )
    else:
        env.diag(
            "warning",
            f"unsupported DOM property mutation '.{prop_name}' on <{dom_node.tag}>",
            span,
            tag=dom_node.tag,
        )
    return [
        IRUnsupportedAction(
            f".{prop_name} =",
            f"unsupported DOM mutation '.{prop_name}'",
            reported=True,
        )
    ]


def _lower_classlist_call(
    dom_node: IRNode,
    method: str,
    args: list[JSExpr],
    env: JSLoweringEnv,
    span: SourceSpan,
) -> list[IRAction]:
    if env.ensure_dom_class_state is None:
        return [
            IRUnsupportedAction(
                f"classList.{method}", "classList hook unavailable", reported=True
            )
        ]

    if method in ("add", "remove"):
        actions: list[IRAction] = []
        bool_val = method == "add"
        for arg in args:
            a_ok, a_val = try_eval_static(arg, env)
            if not (a_ok and isinstance(a_val, str)):
                env.diag(
                    "warning",
                    f"classList.{method}() requires static string class names",
                    arg.span,
                    tag=dom_node.tag,
                )
                actions.append(
                    IRUnsupportedAction(
                        f"classList.{method}",
                        "dynamic class name unsupported",
                        reported=True,
                    )
                )
                continue
            cls_name = a_val.strip()
            if not cls_name:
                continue
            flag_name = env.ensure_dom_class_state(dom_node, cls_name)
            actions.append(
                IRSetStateAction(flag_name, IRLiteralExpr(bool_val, IRType.bool()))
            )
        return actions

    if method == "toggle":
        if not args:
            env.diag(
                "warning",
                "classList.toggle() requires a static string class name",
                span,
                tag=dom_node.tag,
            )
            return [
                IRUnsupportedAction(
                    "classList.toggle", "missing class name", reported=True
                )
            ]
        a_ok, a_val = try_eval_static(args[0], env)
        if not (a_ok and isinstance(a_val, str)):
            env.diag(
                "warning",
                "classList.toggle() requires a static string class name",
                span,
                tag=dom_node.tag,
            )
            return [
                IRUnsupportedAction(
                    "classList.toggle",
                    "dynamic class name unsupported",
                    reported=True,
                )
            ]
        cls_name = a_val.strip()
        flag_name = env.ensure_dom_class_state(dom_node, cls_name)
        if len(args) >= 2:
            cond_ir, ok = lower_js_condition(args[1], env)
            if not ok:
                return [
                    IRUnsupportedAction(
                        "classList.toggle",
                        "unsupported force expression",
                        reported=True,
                    )
                ]
            return [IRSetStateAction(flag_name, cond_ir)]
        return [
            IRSetStateAction(flag_name, IRUnaryExpr("!", IRVarRefExpr("state", flag_name)))
        ]

    env.diag(
        "warning",
        f"unsupported classList method '{method}' on <{dom_node.tag}>",
        span,
        tag=dom_node.tag,
    )
    return [
        IRUnsupportedAction(
            f"classList.{method}",
            f"unsupported classList method '{method}'",
            reported=True,
        )
    ]


def _lower_display_assign(
    dom_node: IRNode, rhs: JSExpr, env: JSLoweringEnv
) -> list[IRAction]:
    assert env.ensure_dom_display_state is not None
    st_ok, st_val = try_eval_static(rhs, env)
    if st_ok and isinstance(st_val, str):
        hidden_st = env.ensure_dom_display_state(dom_node)
        is_hidden = st_val.strip().lower() == "none"
        return [IRSetStateAction(hidden_st, IRLiteralExpr(is_hidden, IRType.bool()))]

    # Simplify `cond ? "" : "none"` -> hidden = !cond, `cond ? "none" : ""` -> hidden = cond.
    if isinstance(rhs, JSTernaryExpr):
        c_ok, c_val = try_eval_static(rhs.consequent, env)
        a_ok, a_val = try_eval_static(rhs.alternate, env)
        if c_ok and a_ok and isinstance(c_val, str) and isinstance(a_val, str):
            c_none = c_val.strip().lower() == "none"
            a_none = a_val.strip().lower() == "none"
            if c_none != a_none:
                cond_ir, ok = lower_js_condition(rhs.test, env)
                if not ok:
                    return [
                        IRUnsupportedAction(
                            "style.display",
                            "unsupported display condition",
                            reported=True,
                        )
                    ]
                hidden_st = env.ensure_dom_display_state(dom_node)
                target_cond = cond_ir if c_none else _negate_bool_ir(cond_ir)
                return [IRSetStateAction(hidden_st, target_cond)]

    rhs_ir, _ = lower_js_expr(rhs, env)
    if contains_unsupported(rhs_ir):
        return [
            IRUnsupportedAction(
                "style.display", "unsupported display value", reported=True
            )
        ]
    hidden_st = env.ensure_dom_display_state(dom_node)
    return [
        IRSetStateAction(
            hidden_st,
            IRBinaryExpr("==", rhs_ir, IRLiteralExpr("none", IRType.string())),
        )
    ]


def _lower_call_in_stmts(
    fn_name: str,
    fn: JSFuncDecl | JSArrowFunc,
    args: list[JSExpr],
    env: JSLoweringEnv,
    span: SourceSpan,
) -> list[IRAction]:
    if fn_name in env.call_stack:
        env.diag("warning", f"recursive call to '{fn_name}' is not supported", span)
        return [
            IRUnsupportedAction(
                f"{fn_name}()", "recursion unsupported", reported=True
            )
        ]
    if len(args) != len(fn.params):
        env.diag(
            "warning",
            f"function '{fn_name}' expected {len(fn.params)} argument(s), got {len(args)}",
            span,
        )

    # Snapshot caller environment and bind arguments using their evaluated values
    # (preserving static scalars/objects, DOM refs, and lowered IR expressions).
    saved_locals = dict(env.local_exprs)
    saved_deps = {k: set(v) for k, v in env.local_mutated_deps.items()}
    saved_static = dict(env.static_values)
    saved_dicts = dict(env.local_dict_lookups)
    saved_unsup = set(env.unsupported_locals)
    saved_dom = dict(env.dom_refs)
    saved_dom_lists = dict(env.dom_list_refs)
    saved_funcs = dict(env.functions)
    saved_foreach = env.in_foreach_callback

    param_bindings: list[tuple[str, str, Any]] = []
    for p_name, arg_expr in zip(fn.params, args):
        dom_arg = (
            _resolve_dom_target(arg_expr, env)
            if isinstance(arg_expr, (JSIdent, JSCallExpr))
            else None
        )
        dom_list_arg = (
            _resolve_dom_list_target(arg_expr, env)
            if dom_arg is None and isinstance(arg_expr, (JSIdent, JSCallExpr))
            else None
        )
        st_ok, st_val = try_eval_static(arg_expr, env)
        if dom_arg is not None and not (st_ok and not isinstance(st_val, IRNode)):
            param_bindings.append((p_name, "dom", dom_arg))
        elif dom_list_arg is not None and not (st_ok and not isinstance(st_val, list)):
            param_bindings.append((p_name, "dom_list", dom_list_arg))
        elif st_ok:
            param_bindings.append((p_name, "static", st_val))
        else:
            d_lookup = _match_static_dict_lookup(arg_expr, env)
            if d_lookup is not None:
                param_bindings.append((p_name, "dict", d_lookup))
            else:
                val_ir, val_t = lower_js_expr(arg_expr, env)
                if contains_unsupported(val_ir):
                    param_bindings.append((p_name, "unsupported", None))
                else:
                    param_bindings.append((p_name, "ir", (val_ir, val_t)))

    fn_stmts = fn.body if isinstance(fn.body, list) else [JSExprStmt(fn.body, fn.span)]
    env.in_foreach_callback = False
    # Clear ALL parameter names first so omitted/non-DOM args never see shadowed outer bindings.
    for p_name in fn.params:
        env.local_exprs.pop(p_name, None)
        env.local_mutated_deps.pop(p_name, None)
        env.static_values.pop(p_name, None)
        env.local_dict_lookups.pop(p_name, None)
        env.unsupported_locals.discard(p_name)
        env.dom_refs.pop(p_name, None)
        env.dom_list_refs.pop(p_name, None)
        env.functions.pop(p_name, None)
    for p_idx, (p_name, kind, payload) in enumerate(param_bindings):
        if fn.param_patterns:
            pat_map = dict(fn.param_patterns)
            if p_idx in pat_map:
                if kind == "static":
                    bs, ok = bind_destructuring_pattern(
                        pat_map[p_idx],
                        IRLiteralExpr(None, IRType.unknown()),
                        IRType.unknown(),
                        env.struct_registry,
                        env.diag,
                        span,
                        static_source=payload,
                        has_static=True,
                        eval_default_fn=lambda de: _eval_static_default(de, env),
                    )
                elif kind == "ir":
                    bs, ok = bind_destructuring_pattern(
                        pat_map[p_idx],
                        payload[0],
                        payload[1],
                        env.struct_registry,
                        env.diag,
                        span,
                        eval_default_fn=lambda de: _eval_static_default(de, env),
                    )
                else:
                    bs, ok = [], False
                if ok:
                    for b_nm, b_ir, b_t, b_sv, b_is_st in bs:
                        env.dom_refs.pop(b_nm, None)
                        env.dom_list_refs.pop(b_nm, None)
                        if b_is_st:
                            env.static_values[b_nm] = b_sv
                            if b_t.kind != "unknown":
                                env.local_exprs[b_nm] = (b_ir, b_t)
                                env.local_mutated_deps[b_nm] = set()
                        else:
                            env.local_exprs[b_nm] = (b_ir, b_t)
                            env.local_mutated_deps[b_nm] = _collect_state_deps(b_ir)
                continue
        if kind == "dom":
            env.dom_refs[p_name] = payload
        elif kind == "dom_list":
            env.dom_list_refs[p_name] = payload
        elif kind == "static":
            env.static_values[p_name] = payload
            sc = _static_to_ir(payload)
            if sc is not None and payload is not None:
                env.local_exprs[p_name] = sc
                env.local_mutated_deps[p_name] = set()
        elif kind == "dict":
            env.local_dict_lookups[p_name] = payload
        elif kind == "unsupported":
            env.unsupported_locals.add(p_name)
        elif kind == "ir":
            env.local_exprs[p_name] = payload
            env.local_mutated_deps[p_name] = _collect_state_deps(payload[0])

    env.call_stack.add(fn_name)
    try:
        return lower_js_stmts(fn_stmts, env)
    finally:
        env.call_stack.discard(fn_name)
        env.local_exprs = saved_locals
        env.local_mutated_deps = saved_deps
        env.static_values = saved_static
        env.local_dict_lookups = saved_dicts
        env.unsupported_locals = saved_unsup
        env.dom_refs = saved_dom
        env.dom_list_refs = saved_dom_lists
        env.functions = saved_funcs
        env.in_foreach_callback = saved_foreach


def _lower_foreach_in_stmts(
    obj_expr: JSExpr,
    cb: JSArrowFunc,
    env: JSLoweringEnv,
    span: SourceSpan,
) -> list[IRAction] | None:
    dom_nodes = _resolve_dom_list_target(obj_expr, env)
    static_items: list[Any] | None = None
    if dom_nodes is None:
        st_ok, st_val = try_eval_static(obj_expr, env)
        if st_ok and isinstance(st_val, list):
            static_items = st_val
    if dom_nodes is None and static_items is None:
        return None

    item_var = cb.params[0] if len(cb.params) >= 1 else None
    idx_var = cb.params[1] if len(cb.params) >= 2 else None
    cb_stmts = cb.body if isinstance(cb.body, list) else [JSExprStmt(cb.body, cb.span)]
    out: list[IRAction] = []

    items: list[tuple[str, Any]] = (
        [("dom", n) for n in dom_nodes]
        if dom_nodes is not None
        else [("static", el) for el in static_items or []]
    )

    for idx, (kind, payload) in enumerate(items):
        saved_locals = dict(env.local_exprs)
        saved_deps = {k: set(v) for k, v in env.local_mutated_deps.items()}
        saved_static = dict(env.static_values)
        saved_dicts = dict(env.local_dict_lookups)
        saved_unsup = set(env.unsupported_locals)
        saved_dom = dict(env.dom_refs)
        saved_foreach = env.in_foreach_callback
        env.in_foreach_callback = True
        try:
            if item_var:
                env.local_exprs.pop(item_var, None)
                env.static_values.pop(item_var, None)
                env.local_dict_lookups.pop(item_var, None)
                env.dom_refs.pop(item_var, None)
                if kind == "dom":
                    env.dom_refs[item_var] = payload
                else:
                    env.static_values[item_var] = payload
                    sc = _static_to_ir(payload)
                    if sc is not None and payload is not None:
                        env.local_exprs[item_var] = sc
            if idx_var:
                env.static_values[idx_var] = idx
                env.local_exprs[idx_var] = (IRLiteralExpr(idx, IRType.int()), IRType.int())
                env.local_mutated_deps[idx_var] = set()
            out.extend(lower_js_stmts(cb_stmts, env))
        finally:
            env.local_exprs = saved_locals
            env.local_mutated_deps = saved_deps
            env.static_values = saved_static
            env.local_dict_lookups = saved_dicts
            env.unsupported_locals = saved_unsup
            env.dom_refs = saved_dom
            env.in_foreach_callback = saved_foreach
    return out


def _stmts_contain_return(stmts: list[JSStmt]) -> bool:
    return any(isinstance(s, JSReturnStmt) for s in stmts)


def _is_early_return_guard(stmt: JSStmt) -> JSIfStmt | None:
    if (
        isinstance(stmt, JSIfStmt)
        and not stmt.alternate
        and _stmts_contain_return(stmt.consequent)
    ):
        return stmt
    return None


def _dispatch_static_dict_guard(
    guard: JSIfStmt,
    remaining_stmts: list[JSStmt],
    env: JSLoweringEnv,
) -> list[IRAction] | None:
    """Handle `const x = STATIC_DICT[dynamicKey]; if (!x) return; ...` via if/else-if dispatch."""
    test = guard.test
    negated = False
    target_name: str | None = None
    if isinstance(test, JSUnaryExpr) and test.op == "!" and isinstance(test.arg, JSIdent):
        negated = True
        target_name = test.arg.name
    elif isinstance(test, JSIdent):
        target_name = test.name
    if not negated or target_name is None or target_name not in env.local_dict_lookups:
        return None

    lookup = env.local_dict_lookups[target_name]
    branches: list[tuple[IRExpr, list[IRAction]]] = []
    for k_str, entry_val in lookup.dict_data.items():
        saved_locals = dict(env.local_exprs)
        saved_deps = {k: set(v) for k, v in env.local_mutated_deps.items()}
        saved_static = dict(env.static_values)
        saved_dicts = dict(env.local_dict_lookups)
        saved_unsup = set(env.unsupported_locals)
        saved_dom = dict(env.dom_refs)
        saved_dom_lists = dict(env.dom_list_refs)
        try:
            env.local_dict_lookups.pop(target_name, None)
            env.static_values[target_name] = entry_val
            sc = _static_to_ir(entry_val)
            if sc is not None and entry_val is not None:
                env.local_exprs[target_name] = sc
            body_actions = lower_js_stmts(remaining_stmts, env)
        finally:
            env.local_exprs = saved_locals
            env.local_mutated_deps = saved_deps
            env.static_values = saved_static
            env.local_dict_lookups = saved_dicts
            env.unsupported_locals = saved_unsup
            env.dom_refs = saved_dom
            env.dom_list_refs = saved_dom_lists
        if body_actions:
            cond = IRBinaryExpr(
                "==", lookup.key_expr, IRLiteralExpr(k_str, IRType.string())
            )
            branches.append((cond, body_actions))

    if not branches:
        return []
    result: list[IRAction] = []
    for cond, body_acts in reversed(branches):
        result = [IRIfAction(cond, body_acts, result)]
    return result


def lower_js_stmts(stmts: list[JSStmt], env: JSLoweringEnv) -> list[IRAction]:
    """Lower a sequential list of JS statements into ordered IRActions."""
    # Guard against partial mutations that depend on an unsupported async continuation (e.g., setTimeout).
    async_info = _find_async_continuation_info(stmts, env)
    if async_info is not None:
        async_name, async_span, cb_writes = async_info
        sync_writes: set[tuple[str, str]] = set()
        _collect_written_targets(stmts, sync_writes)
        overlapping = {t for t in cb_writes if t in sync_writes}
        if overlapping:
            env.diag(
                "warning",
                f"skipped handler mutations depending on unsupported async timer '{async_name}()' to prevent stuck UI state",
                async_span,
            )
            return [
                IRUnsupportedAction(
                    f"{async_name}()",
                    f"handler depends on unsupported async '{async_name}()'",
                    reported=True,
                )
            ]

    actions: list[IRAction] = []
    saved_locals = dict(env.local_exprs)
    saved_deps = {k: set(v) for k, v in env.local_mutated_deps.items()}
    saved_static = dict(env.static_values)
    saved_dicts = dict(env.local_dict_lookups)
    saved_unsup = set(env.unsupported_locals)
    saved_dom = dict(env.dom_refs)
    saved_dom_lists = dict(env.dom_list_refs)
    saved_funcs = dict(env.functions)

    def _promote_locals_depending_on(mutated_state: str) -> None:
        for local_name, deps in list(env.local_mutated_deps.items()):
            if mutated_state in deps and local_name in env.local_exprs:
                if env.alloc_scratch_state is not None:
                    expr_ir, expr_t = env.local_exprs[local_name]
                    scratch = env.alloc_scratch_state(local_name, expr_t, expr_ir)
                    actions.append(IRSetStateAction(scratch, expr_ir))
                    env.local_exprs[local_name] = (
                        IRVarRefExpr("state", scratch),
                        expr_t,
                    )
                    env.local_mutated_deps.pop(local_name, None)

    snap_counter = 0

    try:
        # Hoist nested function declarations within this block.
        for s in stmts:
            if isinstance(s, JSFuncDecl):
                env.functions[s.name] = s

        idx = 0
        n = len(stmts)
        while idx < n:
            stmt = stmts[idx]
            idx += 1

            if isinstance(stmt, JSFuncDecl):
                continue

            if isinstance(stmt, JSDestructVarDecl):
                st_ok, st_val = try_eval_static(stmt.init, env)
                use_static = st_ok and isinstance(st_val, (dict, list)) and not (
                    isinstance(stmt.init, JSIdent)
                    and (
                        stmt.init.name in env.local_exprs
                        or stmt.init.name in env.state_vars
                        or stmt.init.name in env.const_vars
                    )
                )
                if use_static:
                    src_ir: IRExpr = IRLiteralExpr(None, IRType.unknown())
                    src_t = IRType.unknown()
                else:
                    raw_ir, src_t = lower_js_expr(stmt.init, env)
                    if contains_unsupported(raw_ir):
                        actions.append(
                            IRUnsupportedAction(
                                "destructuring",
                                "unsupported destructuring initializer",
                                reported=True,
                            )
                        )
                        continue
                    # Snapshot non-trivial RHS via IRLetAction so later mutations don't alias reads.
                    if isinstance(raw_ir, IRLiteralExpr):
                        src_ir = raw_ir
                    else:
                        snap_counter += 1
                        tmp_nm = f"__destruct_{snap_counter}"
                        actions.append(IRLetAction(tmp_nm, src_t, raw_ir))
                        src_ir = IRVarRefExpr("local", tmp_nm)
                bindings, ok = bind_destructuring_pattern(
                    stmt.pattern,
                    src_ir,
                    src_t,
                    env.struct_registry,
                    env.diag,
                    stmt.span,
                    static_source=st_val,
                    has_static=use_static,
                    eval_default_fn=lambda de: _eval_static_default(de, env),
                )
                if not ok:
                    actions.append(
                        IRUnsupportedAction(
                            "destructuring",
                            "unsupported destructuring pattern",
                            reported=True,
                        )
                    )
                    continue
                for b_nm, b_ir, b_t, b_sv, b_is_st in bindings:
                    env.local_exprs.pop(b_nm, None)
                    env.local_mutated_deps.pop(b_nm, None)
                    env.static_values.pop(b_nm, None)
                    env.local_dict_lookups.pop(b_nm, None)
                    env.unsupported_locals.discard(b_nm)
                    env.dom_refs.pop(b_nm, None)
                    env.dom_list_refs.pop(b_nm, None)
                    env.functions.pop(b_nm, None)
                    if b_is_st:
                        env.static_values[b_nm] = b_sv
                        if b_t.kind != "unknown":
                            env.local_exprs[b_nm] = (b_ir, b_t)
                            env.local_mutated_deps[b_nm] = set()
                    else:
                        env.local_exprs[b_nm] = (b_ir, b_t)
                        env.local_mutated_deps[b_nm] = set()
                continue

            if isinstance(stmt, JSVarDecl):
                if stmt.init is None:
                    env.diag(
                        "warning",
                        f"uninitialized local variable '{stmt.name}' ignored",
                        stmt.span,
                    )
                    env.unsupported_locals.add(stmt.name)
                    continue

                # Evaluate DOM / alias candidates before clearing shadowed entries.
                if isinstance(stmt.init, JSArrowFunc):
                    env.local_exprs.pop(stmt.name, None)
                    env.local_mutated_deps.pop(stmt.name, None)
                    env.static_values.pop(stmt.name, None)
                    env.local_dict_lookups.pop(stmt.name, None)
                    env.unsupported_locals.discard(stmt.name)
                    env.dom_refs.pop(stmt.name, None)
                    env.dom_list_refs.pop(stmt.name, None)
                    env.functions[stmt.name] = stmt.init
                    continue

                # Clear any shadowed binding.
                env.local_exprs.pop(stmt.name, None)
                env.local_mutated_deps.pop(stmt.name, None)
                env.static_values.pop(stmt.name, None)
                env.local_dict_lookups.pop(stmt.name, None)
                env.unsupported_locals.discard(stmt.name)
                env.dom_refs.pop(stmt.name, None)
                env.dom_list_refs.pop(stmt.name, None)
                env.functions.pop(stmt.name, None)

                # Local DOM query (e.g., const valEl = card.querySelector(".kpi-value"))
                if env.resolve_inline_dom is not None:
                    inline_node = env.resolve_inline_dom(stmt.init)
                    if inline_node is not None:
                        env.dom_refs[stmt.name] = inline_node
                        continue
                if env.resolve_inline_dom_list is not None:
                    inline_list = env.resolve_inline_dom_list(stmt.init)
                    if inline_list is not None:
                        env.dom_list_refs[stmt.name] = inline_list
                        continue

                # Local DOM alias
                if isinstance(stmt.init, JSIdent) and stmt.init.name in env.dom_refs:
                    env.dom_refs[stmt.name] = env.dom_refs[stmt.init.name]
                    continue
                if (
                    isinstance(stmt.init, JSIdent)
                    and stmt.init.name in env.dom_list_refs
                ):
                    env.dom_list_refs[stmt.name] = env.dom_list_refs[stmt.init.name]
                    continue

                # Compile-time static value (objects, arrays, getAttribute, static strings, NAV_META[hash])
                st_ok, st_val = try_eval_static(stmt.init, env)
                if st_ok:
                    env.static_values[stmt.name] = st_val
                    sc = _static_to_ir(st_val)
                    if sc is not None and st_val is not None:
                        env.local_exprs[stmt.name] = sc
                        env.local_mutated_deps[stmt.name] = set()
                    continue

                # Dynamic-key static dictionary lookup (e.g., const selected = RANGE_DATA[rangeSelect.value])
                d_lookup = _match_static_dict_lookup(stmt.init, env)
                if d_lookup is not None:
                    env.local_dict_lookups[stmt.name] = d_lookup
                    continue

                # Runtime scalar local expression
                val_ir, val_t = lower_js_expr(stmt.init, env)
                if contains_unsupported(val_ir):
                    env.unsupported_locals.add(stmt.name)
                    actions.append(
                        IRUnsupportedAction(
                            stmt.name,
                            f"unsupported initializer for '{stmt.name}'",
                            reported=True,
                        )
                    )
                    continue
                deps = _collect_state_deps(val_ir)
                if env.alloc_scratch_state is not None and deps:
                    scratch = env.alloc_scratch_state(stmt.name, val_t, val_ir)
                    actions.append(IRSetStateAction(scratch, val_ir))
                    env.local_exprs[stmt.name] = (
                        IRVarRefExpr("state", scratch),
                        val_t,
                    )
                    env.local_mutated_deps.pop(stmt.name, None)
                else:
                    env.local_exprs[stmt.name] = (val_ir, val_t)
                    env.local_mutated_deps[stmt.name] = deps
                continue

            if isinstance(stmt, JSExprStmt):
                expr = stmt.expr
                if isinstance(expr, JSAssignExpr):
                    left = expr.left
                    # Variable assignment
                    if isinstance(left, JSIdent):
                        if left.name in env.const_vars:
                            env.diag(
                                "warning",
                                f"cannot assign to const variable '{left.name}'",
                                stmt.span,
                            )
                            actions.append(
                                IRUnsupportedAction(
                                    f"{left.name} = ...",
                                    "assignment to const",
                                    reported=True,
                                )
                            )
                            continue
                        if left.name in env.unsupported_locals:
                            actions.append(
                                IRUnsupportedAction(
                                    f"{left.name} = ...",
                                    f"assignment to unsupported variable '{left.name}'",
                                    reported=True,
                                )
                            )
                            continue
                        if left.name not in env.state_vars:
                            env.diag(
                                "warning",
                                f"assignment to unknown variable '{left.name}'",
                                stmt.span,
                            )
                            actions.append(
                                IRUnsupportedAction(
                                    f"{left.name} = ...",
                                    "unknown assignment target",
                                    reported=True,
                                )
                            )
                            continue
                        _promote_locals_depending_on(left.name)
                        rhs_ir, rhs_t = lower_js_expr(
                            expr.right,
                            env,
                            expected_type=env.state_vars[left.name],
                            struct_hint=left.name,
                        )
                        if contains_unsupported(rhs_ir):
                            actions.append(
                                IRUnsupportedAction(
                                    f"{left.name} = ...",
                                    "unsupported assignment value",
                                    reported=True,
                                )
                            )
                            continue
                        if expr.op == "=":
                            val_ir = rhs_ir
                        else:
                            bin_op = expr.op[0]
                            val_ir = IRBinaryExpr(
                                bin_op, IRVarRefExpr("state", left.name), rhs_ir  # type: ignore[arg-type]
                            )
                        if (
                            env.state_vars[left.name].kind == "int"
                            and (rhs_t.kind == "float" or expr.op == "/=")
                        ):
                            env.state_vars[left.name] = IRType.float()
                        actions.append(IRSetStateAction(left.name, val_ir))
                        continue

                    # el.style.<prop> = expr
                    if (
                        isinstance(left, JSMemberExpr)
                        and not left.computed
                        and isinstance(left.obj, JSMemberExpr)
                        and not left.obj.computed
                        and left.obj.prop == "style"
                        and (dom_node := _resolve_dom_target(left.obj.obj, env)) is not None
                    ):
                        css_prop = DOM_STYLE_PROP_MAP.get(left.prop)
                        if css_prop is None:
                            env.diag(
                                "warning",
                                f"unsupported style property 'style.{left.prop}' on <{dom_node.tag}>",
                                stmt.span,
                                tag=dom_node.tag,
                            )
                            actions.append(
                                IRUnsupportedAction(
                                    f"style.{left.prop}",
                                    f"unsupported style '{left.prop}'",
                                    reported=True,
                                )
                            )
                            continue
                        if (
                            css_prop == "display"
                            and env.ensure_dom_display_state is not None
                        ):
                            actions.extend(
                                _lower_display_assign(dom_node, expr.right, env)
                            )
                            continue
                        if env.ensure_dom_style_state is not None:
                            st_info = env.ensure_dom_style_state(dom_node, css_prop)
                            if st_info is not None:
                                st_name, st_type = st_info
                                val_ir = _lower_style_value(
                                    css_prop, expr.right, st_type, env, stmt.span
                                )
                                if val_ir is None:
                                    actions.append(
                                        IRUnsupportedAction(
                                            f"style.{left.prop}",
                                            "unsupported style value",
                                            reported=True,
                                        )
                                    )
                                else:
                                    actions.append(IRSetStateAction(st_name, val_ir))
                                continue
                        env.diag(
                            "warning",
                            f"could not bind style.{left.prop} on <{dom_node.tag}>",
                            stmt.span,
                            tag=dom_node.tag,
                        )
                        actions.append(
                            IRUnsupportedAction(
                                f"style.{left.prop}",
                                "unsupported dynamic style",
                                reported=True,
                            )
                        )
                        continue

                    # DOM property mutation (textContent, value, checked, disabled, className, innerHTML)
                    if (
                        isinstance(left, JSMemberExpr)
                        and not left.computed
                        and (dom_node := _resolve_dom_target(left.obj, env)) is not None
                    ):
                        actions.extend(
                            _lower_dom_mutation(
                                dom_node, left.prop, expr.op, expr.right, env, stmt.span
                            )
                        )
                        continue

                    # Check if assigning to a property on an unsupported local (avoid redundant spam).
                    if (
                        isinstance(left, JSMemberExpr)
                        and isinstance(left.obj, JSIdent)
                        and left.obj.name in env.unsupported_locals
                    ):
                        actions.append(
                            IRUnsupportedAction(
                                f"{left.obj.name}.{left.prop}",
                                "depends on unsupported local",
                                reported=True,
                            )
                        )
                        continue

                    # Structured state field / indexed element mutation (e.g., user.meta.role = ...).
                    if isinstance(left, JSMemberExpr):
                        target_info = _resolve_state_assign_target(left, env, stmt.span)
                        if target_info is not None:
                            target_ir, target_t, root_state = target_info
                            _promote_locals_depending_on(root_state)
                            rhs_ir, _ = lower_js_expr(
                                expr.right,
                                env,
                                expected_type=target_t,
                            )
                            if contains_unsupported(rhs_ir):
                                actions.append(
                                    IRUnsupportedAction(
                                        "field assignment",
                                        "unsupported assignment value",
                                        reported=True,
                                    )
                                )
                                continue
                            if expr.op == "=":
                                val_ir = rhs_ir
                            else:
                                bin_op = expr.op[0]
                                val_ir = IRBinaryExpr(bin_op, target_ir, rhs_ir)  # type: ignore[arg-type]
                            actions.append(IRSetFieldAction(target_ir, val_ir))
                            continue

                    env.diag(
                        "warning",
                        "unsupported assignment target in JavaScript action",
                        stmt.span,
                    )
                    actions.append(
                        IRUnsupportedAction(
                            "assignment",
                            "unsupported assignment target",
                            reported=True,
                        )
                    )
                    continue

                if isinstance(expr, JSUpdateExpr):
                    if isinstance(expr.arg, JSIdent) and expr.arg.name in env.state_vars:
                        _promote_locals_depending_on(expr.arg.name)
                        bin_op = "+" if expr.op == "++" else "-"
                        actions.append(
                            IRSetStateAction(
                                expr.arg.name,
                                IRBinaryExpr(
                                    bin_op,
                                    IRVarRefExpr("state", expr.arg.name),
                                    IRLiteralExpr(1, IRType.int()),
                                ),  # type: ignore[arg-type]
                            )
                        )
                        continue
                    if isinstance(expr.arg, JSMemberExpr):
                        target_info = _resolve_state_assign_target(expr.arg, env, stmt.span)
                        if target_info is not None:
                            target_ir, target_t, root_state = target_info
                            if target_t.kind in ("int", "float"):
                                _promote_locals_depending_on(root_state)
                                bin_op = "+" if expr.op == "++" else "-"
                                actions.append(
                                    IRSetFieldAction(
                                        target_ir,
                                        IRBinaryExpr(
                                            bin_op,
                                            target_ir,
                                            IRLiteralExpr(1, IRType.int()),
                                        ),  # type: ignore[arg-type]
                                    )
                                )
                                continue
                    env.diag(
                        "warning",
                        f"unsupported update expression '{expr.op}'",
                        stmt.span,
                    )
                    actions.append(
                        IRUnsupportedAction(
                            expr.op, "unsupported update expression", reported=True
                        )
                    )
                    continue

                if isinstance(expr, JSCallExpr):
                    callee = expr.callee
                    # event.preventDefault() -> recognized no-op
                    if (
                        isinstance(callee, JSMemberExpr)
                        and not callee.computed
                        and callee.prop == "preventDefault"
                        and isinstance(callee.obj, JSIdent)
                        and env.active_event_param
                        and callee.obj.name == env.active_event_param
                    ):
                        continue

                    # collection.forEach((item, idx) => { ... }) inside actions/functions
                    if (
                        isinstance(callee, JSMemberExpr)
                        and not callee.computed
                        and callee.prop == "forEach"
                        and len(expr.args) >= 1
                        and isinstance(expr.args[0], JSArrowFunc)
                    ):
                        fe_actions = _lower_foreach_in_stmts(
                            callee.obj, expr.args[0], env, stmt.span
                        )
                        if fe_actions is not None:
                            actions.extend(fe_actions)
                            continue

                    # el.classList.add/remove/toggle(...)
                    if (
                        isinstance(callee, JSMemberExpr)
                        and not callee.computed
                        and isinstance(callee.obj, JSMemberExpr)
                        and not callee.obj.computed
                        and callee.obj.prop == "classList"
                        and (dom_node := _resolve_dom_target(callee.obj.obj, env)) is not None
                    ):
                        actions.extend(
                            _lower_classlist_call(
                                dom_node, callee.prop, expr.args, env, stmt.span
                            )
                        )
                        continue

                    # Non-blocking browser calls via registry (console.*, history.replaceState/pushState)
                    if (
                        isinstance(callee, JSMemberExpr)
                        and not callee.computed
                        and isinstance(callee.obj, JSIdent)
                    ):
                        b_entry = env.js_registry.lookup_browser(
                            callee.obj.name, callee.prop
                        )
                        if b_entry is not None and b_entry.non_blocking:
                            if b_entry.handler == "browser_console":
                                env.diag(
                                    "info",
                                    f"ignored {callee.obj.name}.{callee.prop}() call in native Slint output",
                                    stmt.span,
                                )
                            else:
                                env.diag(
                                    "warning",
                                    f"browser API '{callee.obj.name}.{callee.prop}()' is not supported in native Slint (skipped)",
                                    stmt.span,
                                )
                            continue

                    # Unsupported DOM mutation calls (prepend, appendChild, remove, etc.)
                    if (
                        isinstance(callee, JSMemberExpr)
                        and not callee.computed
                    ):
                        dom_entry = env.js_registry.lookup_method("element", callee.prop)
                        if dom_entry is not None and not dom_entry.is_supported:
                            env.diag(
                                "warning",
                                f"unsupported DOM method '.{callee.prop}()' - {dom_entry.limitations}",
                                stmt.span,
                            )
                            actions.append(
                                IRUnsupportedAction(
                                    f".{callee.prop}()",
                                    f"unsupported DOM method '.{callee.prop}()'",
                                    reported=True,
                                )
                            )
                            continue

                    # Local helper function / arrow function call -> inline sequentially preserving scope
                    if isinstance(callee, JSIdent) and callee.name in env.functions:
                        actions.extend(
                            _lower_call_in_stmts(
                                callee.name,
                                env.functions[callee.name],
                                expr.args,
                                env,
                                stmt.span,
                            )
                        )
                        continue

                    label = (
                        callee.name
                        if isinstance(callee, JSIdent)
                        else (
                            f"{callee.obj.name}.{callee.prop}"
                            if isinstance(callee, JSMemberExpr)
                            and isinstance(callee.obj, JSIdent)
                            else (
                                callee.prop
                                if isinstance(callee, JSMemberExpr)
                                else "call"
                            )
                        )
                    )
                    env.diag(
                        "warning",
                        f"unsupported JavaScript statement call '{label}()'",
                        stmt.span,
                    )
                    actions.append(
                        IRUnsupportedAction(
                            f"{label}()",
                            f"unsupported call '{label}'",
                            reported=True,
                        )
                    )
                    continue

                env.diag(
                    "warning",
                    f"unsupported expression statement '{type(expr).__name__}'",
                    stmt.span,
                )
                actions.append(
                    IRUnsupportedAction(
                        type(expr).__name__,
                        "unsupported expression statement",
                        reported=True,
                    )
                )
                continue

            if isinstance(stmt, JSIfStmt):
                # Dynamic-key static dictionary early-return guard: `if (!selected) return;`
                guard = _is_early_return_guard(stmt)
                if guard is not None:
                    dict_dispatched = _dispatch_static_dict_guard(
                        guard, stmts[idx:], env
                    )
                    if dict_dispatched is not None:
                        actions.extend(dict_dispatched)
                        break

                cond_ir, ok = lower_js_condition(stmt.test, env)
                if not ok:
                    actions.append(
                        IRUnsupportedAction(
                            "if", "unsupported if condition", reported=True
                        )
                    )
                    continue

                # Static constant-folding of branches.
                if (
                    isinstance(cond_ir, IRLiteralExpr)
                    and cond_ir.value_type.kind == "bool"
                ):
                    if cond_ir.value:
                        if _stmts_contain_return(stmt.consequent):
                            actions.extend(
                                lower_js_stmts(
                                    [
                                        s
                                        for s in stmt.consequent
                                        if not isinstance(s, JSReturnStmt)
                                    ],
                                    env,
                                )
                            )
                            break
                        actions.extend(lower_js_stmts(stmt.consequent, env))
                    elif stmt.alternate:
                        if _stmts_contain_return(stmt.alternate):
                            actions.extend(
                                lower_js_stmts(
                                    [
                                        s
                                        for s in stmt.alternate
                                        if not isinstance(s, JSReturnStmt)
                                    ],
                                    env,
                                )
                            )
                            break
                        actions.extend(lower_js_stmts(stmt.alternate, env))
                    continue

                # Dynamic early-return guard wraps the remainder in `if (!cond) { ... }`.
                if guard is not None and idx < n:
                    rest_actions = lower_js_stmts(stmts[idx:], env)
                    pre_actions = lower_js_stmts(
                        [s for s in stmt.consequent if not isinstance(s, JSReturnStmt)],
                        env,
                    )
                    if pre_actions or rest_actions:
                        actions.append(
                            IRIfAction(cond_ir, pre_actions, rest_actions)
                            if pre_actions
                            else IRIfAction(_negate_bool_ir(cond_ir), rest_actions, [])
                        )
                    break

                then_actions = lower_js_stmts(stmt.consequent, env)
                else_actions = (
                    lower_js_stmts(stmt.alternate, env) if stmt.alternate else []
                )
                if then_actions or else_actions:
                    actions.append(IRIfAction(cond_ir, then_actions, else_actions))
                continue

            if isinstance(stmt, JSReturnStmt):
                break

            if isinstance(stmt, JSUnsupportedStmt):
                env.diag(
                    "warning",
                    f"unsupported JavaScript statement: {stmt.reason} ({stmt.source})",
                    stmt.span,
                )
                actions.append(
                    IRUnsupportedAction(stmt.source, stmt.reason, reported=True)
                )
                continue

            env.diag(
                "warning",
                f"unsupported JavaScript statement '{type(stmt).__name__}'",
                stmt.span,
            )
            actions.append(
                IRUnsupportedAction(
                    type(stmt).__name__, "unsupported statement", reported=True
                )
            )
    finally:
        env.local_exprs = saved_locals
        env.local_mutated_deps = saved_deps
        env.static_values = saved_static
        env.local_dict_lookups = saved_dicts
        env.unsupported_locals = saved_unsup
        env.dom_refs = saved_dom
        env.dom_list_refs = saved_dom_lists
        env.functions = saved_funcs
    return actions
