from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from ..ir import (
    Diagnostic,
    IRAction,
    IRBinaryExpr,
    IREmitCallbackAction,
    IRExpr,
    IRIfAction,
    IRIndexExpr,
    IRListLiteralExpr,
    IRLiteralExpr,
    IRSetStateAction,
    IRStructLiteralExpr,
    IRTemplateExpr,
    IRTernaryExpr,
    IRType,
    IRUnaryExpr,
    IRUnsupportedAction,
    IRUnsupportedExpr,
    IRVarRefExpr,
)
from ..javascript.expression_lowerer import (
    JSLoweringEnv,
    contains_unsupported,
    lower_js_condition,
    lower_js_expr,
    to_bool_expr,
)
from ..javascript.script_ast import (
    JSArrayLiteral,
    JSArrowFunc,
    JSAssignExpr,
    JSBinaryExpr,
    JSCallExpr,
    JSExpr,
    JSExprStmt,
    JSFuncDecl,
    JSIdent,
    JSIfStmt,
    JSLiteral,
    JSMemberExpr,
    JSObjectLiteral,
    JSReturnStmt,
    JSStmt,
    JSTemplateLiteral,
    JSTernaryExpr,
    JSUnaryExpr,
    JSUnsupportedExpr,
    JSUnsupportedStmt,
    JSUpdateExpr,
    JSVarDecl,
    SourceSpan,
)


def _substitute_state_ref(expr: IRExpr, old_name: str, new_expr: IRExpr) -> IRExpr:
    if isinstance(expr, IRVarRefExpr):
        if expr.scope == "state" and expr.name == old_name and not expr.field_path:
            return new_expr
        return expr
    if isinstance(expr, IRUnaryExpr):
        return IRUnaryExpr(expr.op, _substitute_state_ref(expr.operand, old_name, new_expr))
    if isinstance(expr, IRBinaryExpr):
        return IRBinaryExpr(
            expr.op,
            _substitute_state_ref(expr.left, old_name, new_expr),
            _substitute_state_ref(expr.right, old_name, new_expr),
        )
    if isinstance(expr, IRTernaryExpr):
        return IRTernaryExpr(
            _substitute_state_ref(expr.condition, old_name, new_expr),
            _substitute_state_ref(expr.when_true, old_name, new_expr),
            _substitute_state_ref(expr.when_false, old_name, new_expr),
        )
    if isinstance(expr, IRTemplateExpr):
        return IRTemplateExpr(
            [
                p if isinstance(p, str) else _substitute_state_ref(p, old_name, new_expr)
                for p in expr.parts
            ]
        )
    if isinstance(expr, IRIndexExpr):
        return IRIndexExpr(
            _substitute_state_ref(expr.target, old_name, new_expr),
            _substitute_state_ref(expr.index, old_name, new_expr),
        )
    if isinstance(expr, IRListLiteralExpr):
        return IRListLiteralExpr(
            [_substitute_state_ref(it, old_name, new_expr) for it in expr.items],
            expr.element_type,
        )
    if isinstance(expr, IRStructLiteralExpr):
        return IRStructLiteralExpr(
            expr.struct_name,
            {k: _substitute_state_ref(v, old_name, new_expr) for k, v in expr.fields.items()},
        )
    return expr


def _collect_state_refs(expr: IRExpr, out: set[str]) -> None:
    if isinstance(expr, IRVarRefExpr):
        if expr.scope == "state":
            out.add(expr.name)
    elif isinstance(expr, IRUnaryExpr):
        _collect_state_refs(expr.operand, out)
    elif isinstance(expr, IRBinaryExpr):
        _collect_state_refs(expr.left, out)
        _collect_state_refs(expr.right, out)
    elif isinstance(expr, IRTernaryExpr):
        _collect_state_refs(expr.condition, out)
        _collect_state_refs(expr.when_true, out)
        _collect_state_refs(expr.when_false, out)
    elif isinstance(expr, IRTemplateExpr):
        for p in expr.parts:
            if not isinstance(p, str):
                _collect_state_refs(p, out)
    elif isinstance(expr, IRIndexExpr):
        _collect_state_refs(expr.target, out)
        _collect_state_refs(expr.index, out)
    elif isinstance(expr, IRListLiteralExpr):
        for it in expr.items:
            _collect_state_refs(it, out)
    elif isinstance(expr, IRStructLiteralExpr):
        for v in expr.fields.values():
            _collect_state_refs(v, out)


def _ir_expr_equal(a: IRExpr, b: IRExpr) -> bool:
    return repr(a) == repr(b)


def _eval_js_with_env(
    expr: JSExpr,
    state_env: HandlerStateEnv,
    local_exprs: dict[str, tuple[IRExpr, IRType]],
    js_env: JSLoweringEnv,
    *,
    is_condition: bool = False,
) -> tuple[IRExpr, IRType]:
    """Lower a JS expression using render-time state snapshot + local bindings."""
    prev_locals = dict(js_env.local_exprs)
    prev_ev = js_env.active_event_param
    try:
        js_env.local_exprs = dict(local_exprs)
        # Resolve React props & state references via snapshot (never pending!).
        for s_name, snap_e in state_env.snapshot.items():
            if s_name not in js_env.local_exprs:
                js_env.local_exprs[s_name] = (snap_e, state_env.state_types[s_name])
        for p_name, (p_e, p_t) in state_env.prop_bindings.items():
            if p_name not in js_env.local_exprs:
                js_env.local_exprs[p_name] = (p_e, p_t)
        for d_name, (d_e, d_t) in state_env.derived_bindings.items():
            if d_name not in js_env.local_exprs:
                js_env.local_exprs[d_name] = (d_e, d_t)
        for ev_nm in state_env.event_param_names:
            js_env.active_event_param = ev_nm
            break

        # Intercept React `e.target.value` / `e.target.checked` cleanly before generic JS lowerer.
        rewritten = _rewrite_react_event_access(expr, state_env.event_param_names, state_env.extra_locals)
        if rewritten is not None:
            return rewritten

        # Rewrite nested e.target.value / e.target.checked / prop refs inside compound expressions.
        expr_clean = _substitute_react_expr(
            expr, state_env.event_param_names, state_env.props_object_name, state_env.prop_bindings
        )
        # Intercept JS event params like `e` in `onSelect={(id) => setSelected(id)}`
        if is_condition:
            return lower_js_condition(expr_clean, js_env)
        return lower_js_expr(expr_clean, js_env)
    finally:
        js_env.local_exprs = prev_locals
        js_env.active_event_param = prev_ev


def _rewrite_react_event_access(
    expr: JSExpr,
    ev_params: set[str],
    extra_locals: dict[str, tuple[IRExpr, IRType]],
) -> tuple[IRExpr, IRType] | None:
    if (
        isinstance(expr, JSMemberExpr)
        and not expr.computed
        and isinstance(expr.obj, JSMemberExpr)
        and not expr.obj.computed
        and expr.obj.prop == "target"
        and isinstance(expr.obj.obj, JSIdent)
        and expr.obj.obj.name in ev_params
    ):
        if expr.prop == "value":
            return IRVarRefExpr("event", "value"), IRType.string()
        if expr.prop == "checked":
            return IRVarRefExpr("event", "checked"), IRType.bool()
    if isinstance(expr, JSIdent) and expr.name in extra_locals:
        return extra_locals[expr.name]
    return None


def _substitute_react_expr(
    expr: JSExpr,
    ev_params: set[str],
    props_obj_name: str | None,
    prop_bindings: dict[str, tuple[IRExpr, IRType]],
) -> JSExpr:
    """Rewrite React-specific `props.foo` into `foo` when using single props object."""
    if props_obj_name and isinstance(expr, JSMemberExpr) and not expr.computed:
        if isinstance(expr.obj, JSIdent) and expr.obj.name == props_obj_name and expr.prop in prop_bindings:
            return JSIdent(expr.prop, expr.span)
    if isinstance(expr, JSBinaryExpr):
        return JSBinaryExpr(
            expr.op,
            _substitute_react_expr(expr.left, ev_params, props_obj_name, prop_bindings),
            _substitute_react_expr(expr.right, ev_params, props_obj_name, prop_bindings),
            expr.span,
        )
    if isinstance(expr, JSUnaryExpr):
        return JSUnaryExpr(
            expr.op,
            _substitute_react_expr(expr.arg, ev_params, props_obj_name, prop_bindings),
            expr.span,
        )
    if isinstance(expr, JSTernaryExpr):
        return JSTernaryExpr(
            _substitute_react_expr(expr.test, ev_params, props_obj_name, prop_bindings),
            _substitute_react_expr(expr.consequent, ev_params, props_obj_name, prop_bindings),
            _substitute_react_expr(expr.alternate, ev_params, props_obj_name, prop_bindings),
            expr.span,
        )
    if isinstance(expr, JSCallExpr):
        return JSCallExpr(
            _substitute_react_expr(expr.callee, ev_params, props_obj_name, prop_bindings),
            [_substitute_react_expr(a, ev_params, props_obj_name, prop_bindings) for a in expr.args],
            expr.span,
        )
    if isinstance(expr, JSMemberExpr):
        idx = (
            _substitute_react_expr(expr.index_expr, ev_params, props_obj_name, prop_bindings)
            if expr.index_expr is not None
            else None
        )
        return JSMemberExpr(
            _substitute_react_expr(expr.obj, ev_params, props_obj_name, prop_bindings),
            expr.prop,
            expr.computed,
            expr.span,
            index_expr=idx,
        )
    if isinstance(expr, JSTemplateLiteral):
        return JSTemplateLiteral(
            [
                p if isinstance(p, str) else _substitute_react_expr(p, ev_params, props_obj_name, prop_bindings)
                for p in expr.parts
            ],
            expr.span,
        )
    return expr


def _is_prevent_default_or_stop(expr: JSCallExpr, ev_params: set[str]) -> str | None:
    if (
        isinstance(expr.callee, JSMemberExpr)
        and not expr.callee.computed
        and isinstance(expr.callee.obj, JSIdent)
        and expr.callee.obj.name in ev_params
    ):
        if expr.callee.prop in ("preventDefault", "stopPropagation"):
            return expr.callee.prop
    return None


@dataclass
class HandlerStateEnv:
    state_order: list[str]
    state_types: dict[str, IRType]
    setter_to_state: dict[str, str]
    callback_names: set[str]
    prop_bindings: dict[str, tuple[IRExpr, IRType]]
    derived_bindings: dict[str, tuple[IRExpr, IRType]]
    helpers: dict[str, JSFuncDecl | JSArrowFunc]
    alloc_scratch: Callable[[str, IRType, IRExpr], str]
    props_object_name: str | None = None
    event_param_names: set[str] = field(default_factory=set)
    extra_locals: dict[str, tuple[IRExpr, IRType]] = field(default_factory=dict)
    snapshot: dict[str, IRExpr] = field(default_factory=dict)
    pending: dict[str, IRExpr] = field(default_factory=dict)
    side_effects: list[IRAction] = field(default_factory=list)
    call_stack: set[str] = field(default_factory=set)

    def init_snapshot(self) -> None:
        self.snapshot = {s: IRVarRefExpr("state", s) for s in self.state_order}
        self.pending = dict(self.snapshot)


def _eval_updater_body(
    updater: JSArrowFunc,
    prev_expr: IRExpr,
    prev_type: IRType,
    state_env: HandlerStateEnv,
    local_exprs: dict[str, tuple[IRExpr, IRType]],
    js_env: JSLoweringEnv,
) -> tuple[IRExpr, IRType] | None:
    """Evaluate a React functional updater `prev => body` against queued `prev_expr`."""
    upd_locals = dict(local_exprs)
    if updater.params:
        upd_locals[updater.params[0]] = (prev_expr, prev_type)
    body = updater.body
    if isinstance(body, list):
        # Support simple local declarations followed by `return expr;`.
        for st in body:
            if isinstance(st, JSVarDecl) and st.init is not None:
                val_e, val_t = _eval_js_with_env(st.init, state_env, upd_locals, js_env)
                if contains_unsupported(val_e):
                    return None
                upd_locals[st.name] = (val_e, val_t)
            elif isinstance(st, JSReturnStmt) and st.value is not None:
                val_e, val_t = _eval_js_with_env(st.value, state_env, upd_locals, js_env)
                if contains_unsupported(val_e):
                    return None
                return val_e, val_t
            else:
                js_env.diag(
                    "warning",
                    "unsupported statement inside React functional state updater",
                    getattr(st, "span", updater.span),
                )
                return None
        return None
    val_e, val_t = _eval_js_with_env(body, state_env, upd_locals, js_env)
    if contains_unsupported(val_e):
        return None
    return val_e, val_t


def _lower_stmts(
    stmts: list[JSStmt],
    state_env: HandlerStateEnv,
    local_exprs: dict[str, tuple[IRExpr, IRType]],
    js_env: JSLoweringEnv,
    pending: dict[str, IRExpr],
    effects: list[IRAction],
) -> tuple[dict[str, IRExpr], list[IRAction], bool]:
    """Lower handler statements returning (updated_pending, new_effects, did_return)."""
    cur_pending = dict(pending)
    cur_effects = list(effects)
    cur_locals = dict(local_exprs)
    idx = 0
    while idx < len(stmts):
        st = stmts[idx]
        idx += 1

        if isinstance(st, JSReturnStmt):
            return cur_pending, cur_effects, True

        if isinstance(st, JSFuncDecl):
            state_env.helpers[st.name] = st
            continue

        if isinstance(st, JSVarDecl):
            if st.init is None:
                continue
            if isinstance(st.init, JSArrowFunc):
                state_env.helpers[st.name] = st.init
                continue
            val_e, val_t = _eval_js_with_env(st.init, state_env, cur_locals, js_env)
            if contains_unsupported(val_e):
                js_env.diag(
                    "warning",
                    f"unsupported local initializer for '{st.name}' in React event handler",
                    st.span,
                )
                cur_effects.append(
                    IRUnsupportedAction(st.name, "unsupported local initializer", reported=True)
                )
                continue
            cur_locals[st.name] = (val_e, val_t)
            continue

        if isinstance(st, JSIfStmt):
            cond_e, _ = _eval_js_with_env(
                st.test, state_env, cur_locals, js_env, is_condition=True
            )
            if contains_unsupported(cond_e):
                js_env.diag(
                    "warning",
                    "unsupported condition in React event handler",
                    st.span,
                )
                cur_effects.append(
                    IRUnsupportedAction("if (...)", "unsupported condition", reported=True)
                )
                continue

            then_pend, then_eff, then_ret = _lower_stmts(
                st.consequent, state_env, cur_locals, js_env, cur_pending, []
            )
            if then_ret and not st.alternate and idx < len(stmts):
                # Treat remaining statements after guarded early return as the `else` branch.
                rest = stmts[idx:]
                else_pend, else_eff, _ = _lower_stmts(
                    rest, state_env, cur_locals, js_env, cur_pending, []
                )
                idx = len(stmts)
            else:
                else_pend, else_eff, _ = _lower_stmts(
                    st.alternate, state_env, cur_locals, js_env, cur_pending, []
                )

            # Merge queued state updates symbolically using IRTernaryExpr — zero premature flush!
            for s_name in state_env.state_order:
                t_val = then_pend[s_name]
                e_val = else_pend[s_name]
                if not _ir_expr_equal(t_val, e_val):
                    cur_pending[s_name] = IRTernaryExpr(cond_e, t_val, e_val)

            if then_eff or else_eff:
                cur_effects.append(IRIfAction(cond_e, then_eff, else_eff))
            continue

        if isinstance(st, JSExprStmt):
            expr = st.expr
            if isinstance(expr, JSCallExpr):
                ev_ctrl = _is_prevent_default_or_stop(expr, state_env.event_param_names)
                if ev_ctrl == "preventDefault":
                    continue
                if ev_ctrl == "stopPropagation":
                    js_env.diag(
                        "info",
                        "e.stopPropagation() has no DOM bubbling equivalent in Slint TouchArea",
                        expr.span,
                    )
                    continue

                if isinstance(expr.callee, JSIdent):
                    callee_name = expr.callee.name
                    # React useState setter call.
                    if callee_name in state_env.setter_to_state:
                        target_state = state_env.setter_to_state[callee_name]
                        s_type = state_env.state_types[target_state]
                        if not expr.args:
                            js_env.diag(
                                "warning",
                                f"state setter '{callee_name}()' called with no arguments",
                                expr.span,
                            )
                            continue
                        arg0 = expr.args[0]
                        if isinstance(arg0, JSArrowFunc):
                            upd = _eval_updater_body(
                                arg0,
                                cur_pending[target_state],
                                s_type,
                                state_env,
                                cur_locals,
                                js_env,
                            )
                            if upd is not None:
                                cur_pending[target_state] = upd[0]
                            else:
                                cur_effects.append(
                                    IRUnsupportedAction(
                                        f"{callee_name}(...)",
                                        "unsupported functional updater",
                                        reported=True,
                                    )
                                )
                        else:
                            val_e, _ = _eval_js_with_env(arg0, state_env, cur_locals, js_env)
                            if contains_unsupported(val_e):
                                js_env.diag(
                                    "warning",
                                    f"unsupported expression passed to '{callee_name}()'",
                                    expr.span,
                                )
                                cur_effects.append(
                                    IRUnsupportedAction(
                                        f"{callee_name}(...)",
                                        "unsupported state update expression",
                                        reported=True,
                                    )
                                )
                            else:
                                cur_pending[target_state] = val_e
                        continue

                    # Component callback prop invocation.
                    if callee_name in state_env.callback_names:
                        lowered_args: list[IRExpr] = []
                        bad = False
                        for a in expr.args:
                            ae, _ = _eval_js_with_env(a, state_env, cur_locals, js_env)
                            if contains_unsupported(ae):
                                bad = True
                                break
                            lowered_args.append(ae)
                        if bad:
                            js_env.diag(
                                "warning",
                                f"unsupported argument passed to callback '{callee_name}()'",
                                expr.span,
                            )
                            cur_effects.append(
                                IRUnsupportedAction(
                                    f"{callee_name}(...)",
                                    "unsupported callback argument",
                                    reported=True,
                                )
                            )
                        else:
                            cur_effects.append(IREmitCallbackAction(callee_name, lowered_args))
                        continue

                    # Nested component-local / module-local helper call.
                    if callee_name in state_env.helpers:
                        if callee_name in state_env.call_stack:
                            js_env.diag(
                                "warning",
                                f"recursive helper call '{callee_name}()' is not supported",
                                expr.span,
                            )
                            cur_effects.append(
                                IRUnsupportedAction(
                                    f"{callee_name}()", "recursive call", reported=True
                                )
                            )
                            continue
                        helper = state_env.helpers[callee_name]
                        h_locals = dict(cur_locals)
                        for p_i, p_nm in enumerate(helper.params):
                            if p_i < len(expr.args):
                                ae, at = _eval_js_with_env(
                                    expr.args[p_i], state_env, cur_locals, js_env
                                )
                                h_locals[p_nm] = (ae, at)
                        h_body = (
                            helper.body
                            if isinstance(helper.body, list)
                            else [JSExprStmt(helper.body, helper.span)]
                        )
                        state_env.call_stack.add(callee_name)
                        try:
                            cur_pending, cur_effects, _ = _lower_stmts(
                                h_body, state_env, h_locals, js_env, cur_pending, cur_effects
                            )
                        finally:
                            state_env.call_stack.discard(callee_name)
                        continue

                # props.onSomething(...) callback invocation.
                if (
                    state_env.props_object_name
                    and isinstance(expr.callee, JSMemberExpr)
                    and not expr.callee.computed
                    and isinstance(expr.callee.obj, JSIdent)
                    and expr.callee.obj.name == state_env.props_object_name
                    and expr.callee.prop in state_env.callback_names
                ):
                    cb_nm = expr.callee.prop
                    lowered_args = []
                    bad = False
                    for a in expr.args:
                        ae, _ = _eval_js_with_env(a, state_env, cur_locals, js_env)
                        if contains_unsupported(ae):
                            bad = True
                            break
                        lowered_args.append(ae)
                    if not bad:
                        cur_effects.append(IREmitCallbackAction(cb_nm, lowered_args))
                    continue

                callee_label = (
                    expr.callee.name
                    if isinstance(expr.callee, JSIdent)
                    else (expr.callee.prop if isinstance(expr.callee, JSMemberExpr) else "call")
                )
                js_env.diag(
                    "warning",
                    f"unsupported React handler call '{callee_label}()'",
                    expr.span,
                )
                cur_effects.append(
                    IRUnsupportedAction(
                        f"{callee_label}()", "unsupported call in React handler", reported=True
                    )
                )
                continue

            if isinstance(expr, JSAssignExpr) and isinstance(expr.left, JSIdent):
                if expr.left.name in cur_locals:
                    cur_v, cur_t = cur_locals[expr.left.name]
                    rhs_e, rhs_t = _eval_js_with_env(expr.right, state_env, cur_locals, js_env)
                    if expr.op == "=":
                        cur_locals[expr.left.name] = (rhs_e, rhs_t)
                    else:
                        bin_op = expr.op[0]
                        cur_locals[expr.left.name] = (IRBinaryExpr(bin_op, cur_v, rhs_e), cur_t)
                    continue

            js_env.diag(
                "warning",
                "unsupported statement in React event handler",
                st.span,
            )
            cur_effects.append(
                IRUnsupportedAction("statement", "unsupported React handler statement", reported=True)
            )
            continue

        if isinstance(st, JSUnsupportedStmt):
            js_env.diag("warning", f"unsupported statement: {st.reason}", st.span)
            cur_effects.append(IRUnsupportedAction(st.source, st.reason, reported=True))
            continue

        js_env.diag("warning", "unsupported control flow in React event handler", getattr(st, "span", None))
        cur_effects.append(
            IRUnsupportedAction(type(st).__name__, "unsupported handler statement", reported=True)
        )

    return cur_pending, cur_effects, False


def _flush_pending_states(
    state_env: HandlerStateEnv,
    final_pending: dict[str, IRExpr],
    effects: list[IRAction],
) -> list[IRAction]:
    """Emit side effects (observing render-time snapshot) + ordered state updates.

    Uses reverse-dependency topological order when acyclic; allocates private scratch
    snapshot states only when cyclic cross-state dependencies exist (e.g. setA(b); setB(a);).
    """
    actions: list[IRAction] = list(effects)
    dirty = [
        s
        for s in state_env.state_order
        if not _ir_expr_equal(final_pending[s], state_env.snapshot[s])
    ]
    if not dirty:
        return actions

    dirty_set = set(dirty)
    deps: dict[str, set[str]] = {}
    for s in dirty:
        refs: set[str] = set()
        _collect_state_refs(final_pending[s], refs)
        deps[s] = (refs & dirty_set) - {s}

    emitted: list[str] = []
    remaining = list(dirty)
    pending_mut = dict(final_pending)
    scratch_prefix: list[IRAction] = []

    while remaining:
        # Pick any state `s` that NO other remaining state depends on (safe to overwrite now).
        ready = next(
            (s for s in remaining if all(s not in deps[other] for other in remaining if other != s)),
            None,
        )
        if ready is not None:
            emitted.append(ready)
            remaining.remove(ready)
        else:
            # Break cycle by snapshotting the first remaining state before overwriting it.
            victim = remaining[0]
            scratch_name = state_env.alloc_scratch(
                f"snap_{victim}",
                state_env.state_types[victim],
                IRVarRefExpr("state", victim),
            )
            scratch_prefix.append(
                IRSetStateAction(scratch_name, IRVarRefExpr("state", victim))
            )
            snap_ref = IRVarRefExpr("state", scratch_name)
            for other in remaining:
                if other != victim:
                    pending_mut[other] = _substitute_state_ref(
                        pending_mut[other], victim, snap_ref
                    )
                    deps[other].discard(victim)
            emitted.append(victim)
            remaining.remove(victim)

    # Save cycle-breaking snapshots BEFORE side effects? Side effects only read state,
    # and we emit state writes AFTER side effects, so placing scratch saves right before
    # the state writes guarantees side effects see pre-flush state too.
    actions.extend(scratch_prefix)
    for s in emitted:
        actions.append(IRSetStateAction(s, pending_mut[s]))
    return actions


def lower_react_event_handler(
    handler_expr: JSExpr | JSFuncDecl,
    state_env: HandlerStateEnv,
    js_env: JSLoweringEnv,
    *,
    event_param_override: dict[str, tuple[IRExpr, IRType]] | None = None,
) -> tuple[list[str], list[IRAction]]:
    """Lower a React event handler (inline arrow/fn or helper reference) into (params, actions)."""
    state_env.init_snapshot()
    state_env.extra_locals = dict(event_param_override or {})
    state_env.event_param_names = set()

    if isinstance(handler_expr, JSIdent):
        if handler_expr.name in state_env.helpers:
            handler_expr = state_env.helpers[handler_expr.name]
        elif handler_expr.name in state_env.callback_names:
            return [], [IREmitCallbackAction(handler_expr.name, [])]
        else:
            js_env.diag(
                "warning",
                f"unresolved React event handler '{handler_expr.name}'",
                handler_expr.span,
            )
            return [], [
                IRUnsupportedAction(handler_expr.name, "unresolved event handler", reported=True)
            ]

    if isinstance(handler_expr, JSArrowFunc):
        params = list(handler_expr.params)
        stmts = (
            handler_expr.body
            if isinstance(handler_expr.body, list)
            else [JSExprStmt(handler_expr.body, handler_expr.span)]
        )
    elif isinstance(handler_expr, JSFuncDecl):
        params = list(handler_expr.params)
        stmts = list(handler_expr.body)
    else:
        js_env.diag(
            "warning",
            "unsupported React event handler expression",
            getattr(handler_expr, "span", None),
        )
        return [], [IRUnsupportedAction("handler", "unsupported event handler", reported=True)]

    state_env.event_param_names = set(params)
    local_exprs: dict[str, tuple[IRExpr, IRType]] = {}
    if event_param_override is None:
        for p in params:
            local_exprs[p] = (IRVarRefExpr("event", p), IRType.unknown())

    final_pending, effects, _ = _lower_stmts(
        stmts, state_env, local_exprs, js_env, state_env.pending, []
    )
    return params, _flush_pending_states(state_env, final_pending, effects)
