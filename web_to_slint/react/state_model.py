from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from ..ir import (
    Diagnostic,
    IRAction,
    IRBinaryExpr,
    IRCallExpr,
    IREmitCallbackAction,
    IRExpr,
    IRFieldAccessExpr,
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
    JSDestructVarDecl,
    JSExpr,
    JSExprStmt,
    JSFuncDecl,
    JSIdent,
    JSIfStmt,
    JSLiteral,
    JSMemberExpr,
    JSObjectLiteral,
    JSReturnStmt,
    JSSpreadElement,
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
from ..javascript.struct_types import bind_destructuring_pattern


def _apply_field_path_to_expr(base: IRExpr, field_path: tuple[str, ...]) -> IRExpr:
    cur = base
    for fld in field_path:
        if isinstance(cur, IRStructLiteralExpr) and fld in cur.fields:
            cur = cur.fields[fld]
        elif isinstance(cur, IRVarRefExpr):
            cur = IRVarRefExpr(cur.scope, cur.name, cur.field_path + (fld,))
        else:
            cur = IRFieldAccessExpr(cur, fld)
    return cur


def _substitute_state_ref(expr: IRExpr, old_name: str, new_expr: IRExpr) -> IRExpr:
    if isinstance(expr, IRVarRefExpr):
        if expr.scope == "state" and expr.name == old_name:
            if not expr.field_path:
                return new_expr
            return _apply_field_path_to_expr(new_expr, expr.field_path)
        return expr
    if isinstance(expr, IRFieldAccessExpr):
        sub_t = _substitute_state_ref(expr.target, old_name, new_expr)
        return _apply_field_path_to_expr(sub_t, (expr.field,))
    if isinstance(expr, IRCallExpr):
        return IRCallExpr(
            expr.callee,
            [_substitute_state_ref(a, old_name, new_expr) for a in expr.args],
        )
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
    elif isinstance(expr, IRFieldAccessExpr):
        _collect_state_refs(expr.target, out)
    elif isinstance(expr, IRCallExpr):
        for a in expr.args:
            _collect_state_refs(a, out)
    elif isinstance(expr, IRListLiteralExpr):
        for it in expr.items:
            _collect_state_refs(it, out)
    elif isinstance(expr, IRStructLiteralExpr):
        for v in expr.fields.values():
            _collect_state_refs(v, out)


def _substitute_prop_ref(expr: IRExpr, prop_name: str, new_expr: IRExpr) -> IRExpr:
    if isinstance(expr, IRVarRefExpr):
        if expr.scope == "prop" and expr.name == prop_name:
            if not expr.field_path:
                return new_expr
            return _apply_field_path_to_expr(new_expr, expr.field_path)
        return expr
    if isinstance(expr, IRFieldAccessExpr):
        sub_t = _substitute_prop_ref(expr.target, prop_name, new_expr)
        return _apply_field_path_to_expr(sub_t, (expr.field,))
    if isinstance(expr, IRCallExpr):
        return IRCallExpr(
            expr.callee,
            [_substitute_prop_ref(a, prop_name, new_expr) for a in expr.args],
        )
    if isinstance(expr, IRUnaryExpr):
        return IRUnaryExpr(expr.op, _substitute_prop_ref(expr.operand, prop_name, new_expr))
    if isinstance(expr, IRBinaryExpr):
        return IRBinaryExpr(
            expr.op,
            _substitute_prop_ref(expr.left, prop_name, new_expr),
            _substitute_prop_ref(expr.right, prop_name, new_expr),
        )
    if isinstance(expr, IRTernaryExpr):
        return IRTernaryExpr(
            _substitute_prop_ref(expr.condition, prop_name, new_expr),
            _substitute_prop_ref(expr.when_true, prop_name, new_expr),
            _substitute_prop_ref(expr.when_false, prop_name, new_expr),
        )
    if isinstance(expr, IRTemplateExpr):
        return IRTemplateExpr(
            [
                p if isinstance(p, str) else _substitute_prop_ref(p, prop_name, new_expr)
                for p in expr.parts
            ]
        )
    if isinstance(expr, IRIndexExpr):
        return IRIndexExpr(
            _substitute_prop_ref(expr.target, prop_name, new_expr),
            _substitute_prop_ref(expr.index, prop_name, new_expr),
        )
    if isinstance(expr, IRListLiteralExpr):
        return IRListLiteralExpr(
            [_substitute_prop_ref(it, prop_name, new_expr) for it in expr.items],
            expr.element_type,
        )
    if isinstance(expr, IRStructLiteralExpr):
        return IRStructLiteralExpr(
            expr.struct_name,
            {k: _substitute_prop_ref(v, prop_name, new_expr) for k, v in expr.fields.items()},
        )
    return expr


def _collect_prop_refs(expr: IRExpr, out: set[str]) -> None:
    if isinstance(expr, IRVarRefExpr):
        if expr.scope == "prop":
            out.add(expr.name)
    elif isinstance(expr, IRUnaryExpr):
        _collect_prop_refs(expr.operand, out)
    elif isinstance(expr, IRBinaryExpr):
        _collect_prop_refs(expr.left, out)
        _collect_prop_refs(expr.right, out)
    elif isinstance(expr, IRTernaryExpr):
        _collect_prop_refs(expr.condition, out)
        _collect_prop_refs(expr.when_true, out)
        _collect_prop_refs(expr.when_false, out)
    elif isinstance(expr, IRTemplateExpr):
        for p in expr.parts:
            if not isinstance(p, str):
                _collect_prop_refs(p, out)
    elif isinstance(expr, IRIndexExpr):
        _collect_prop_refs(expr.target, out)
        _collect_prop_refs(expr.index, out)
    elif isinstance(expr, IRFieldAccessExpr):
        _collect_prop_refs(expr.target, out)
    elif isinstance(expr, IRCallExpr):
        for a in expr.args:
            _collect_prop_refs(a, out)
    elif isinstance(expr, IRListLiteralExpr):
        for it in expr.items:
            _collect_prop_refs(it, out)
    elif isinstance(expr, IRStructLiteralExpr):
        for v in expr.fields.values():
            _collect_prop_refs(v, out)


def _is_bool_lit(expr: IRExpr | None, value: bool) -> bool:
    return isinstance(expr, IRLiteralExpr) and expr.value_type.kind == "bool" and bool(expr.value) is value


def _combine_exit_and(a: IRExpr, b: IRExpr) -> IRExpr:
    if _is_bool_lit(a, True):
        return b
    if _is_bool_lit(b, True):
        return a
    if _is_bool_lit(a, False) or _is_bool_lit(b, False):
        return IRLiteralExpr(False, IRType.bool())
    return IRBinaryExpr("&&", a, b)


def _combine_exit_or(a: IRExpr, b: IRExpr) -> IRExpr:
    if _is_bool_lit(a, False):
        return b
    if _is_bool_lit(b, False):
        return a
    if _is_bool_lit(a, True) or _is_bool_lit(b, True):
        return IRLiteralExpr(True, IRType.bool())
    return IRBinaryExpr("||", a, b)


def _negate_bool(expr: IRExpr) -> IRExpr:
    if _is_bool_lit(expr, True):
        return IRLiteralExpr(False, IRType.bool())
    if _is_bool_lit(expr, False):
        return IRLiteralExpr(True, IRType.bool())
    if isinstance(expr, IRUnaryExpr) and expr.op == "!":
        return expr.operand
    return IRUnaryExpr("!", expr)


def _actions_have_callback(actions: list[IRAction]) -> bool:
    for act in actions:
        if isinstance(act, IREmitCallbackAction):
            return True
        if isinstance(act, IRIfAction) and (
            _actions_have_callback(act.then_actions) or _actions_have_callback(act.else_actions)
        ):
            return True
    return False


def _collect_props_in_actions(
    actions: list[IRAction], out: set[str], *, seen_cb: bool
) -> bool:
    """Collect prop refs appearing in actions AFTER the first callback invocation."""
    cur_seen = seen_cb
    for act in actions:
        if isinstance(act, IREmitCallbackAction):
            if cur_seen:
                for a in act.args:
                    _collect_prop_refs(a, out)
            cur_seen = True
        elif isinstance(act, IRIfAction):
            if cur_seen:
                _collect_prop_refs(act.condition, out)
            t_seen = _collect_props_in_actions(act.then_actions, out, seen_cb=cur_seen)
            e_seen = _collect_props_in_actions(act.else_actions, out, seen_cb=cur_seen)
            cur_seen = cur_seen or t_seen or e_seen
    return cur_seen


def _substitute_props_in_actions(
    actions: list[IRAction], snap_map: dict[str, IRExpr], *, seen_cb: bool
) -> tuple[list[IRAction], bool]:
    """Replace prop refs with snapshot scratch refs in callbacks after the first one."""
    out: list[IRAction] = []
    cur_seen = seen_cb
    for act in actions:
        if isinstance(act, IREmitCallbackAction):
            if cur_seen:
                new_args = []
                for a in act.args:
                    for p_nm, s_ref in snap_map.items():
                        a = _substitute_prop_ref(a, p_nm, s_ref)
                    new_args.append(a)
                out.append(IREmitCallbackAction(act.callback_name, new_args))
            else:
                out.append(act)
            cur_seen = True
        elif isinstance(act, IRIfAction):
            cond = act.condition
            if cur_seen:
                for p_nm, s_ref in snap_map.items():
                    cond = _substitute_prop_ref(cond, p_nm, s_ref)
            t_acts, t_seen = _substitute_props_in_actions(
                act.then_actions, snap_map, seen_cb=cur_seen
            )
            e_acts, e_seen = _substitute_props_in_actions(
                act.else_actions, snap_map, seen_cb=cur_seen
            )
            out.append(IRIfAction(cond, t_acts, e_acts))
            cur_seen = cur_seen or t_seen or e_seen
        else:
            out.append(act)
    return out, cur_seen


def _collect_callback_paths(actions: list[IRAction]) -> list[list[str]]:
    """Return all reachable ordered callback-name sequences for a handler."""
    paths: list[list[str]] = [[]]
    for act in actions:
        if isinstance(act, IREmitCallbackAction):
            paths = [p + [act.callback_name] for p in paths]
        elif isinstance(act, IRIfAction):
            t_paths = _collect_callback_paths(act.then_actions)
            e_paths = _collect_callback_paths(act.else_actions)
            next_paths: list[list[str]] = []
            for base in paths:
                for tp in t_paths:
                    next_paths.append(base + tp)
                for ep in e_paths:
                    next_paths.append(base + ep)
            # Deduplicate preserving order to avoid exponential blowup.
            seen: set[tuple[str, ...]] = set()
            deduped: list[list[str]] = []
            for p in next_paths:
                key = tuple(p)
                if key not in seen:
                    seen.add(key)
                    deduped.append(p)
            paths = deduped
    return paths


@dataclass
class HandlerBatchSummary:
    """Metadata describing a handler's state writes, snapshot reads, and callback paths."""

    written_states: set[str] = field(default_factory=set)
    snapshot_read_states: set[str] = field(default_factory=set)
    multi_callback_paths: list[list[str]] = field(default_factory=list)
    span: SourceSpan | None = None


@dataclass(frozen=True)
class _ScopedHelper:
    """Lexical closure binding for a React event-handler helper function."""

    func: JSFuncDecl | JSArrowFunc
    captured_locals: dict[str, tuple[IRExpr, IRType]]
    captured_helpers: dict[str, _ScopedHelper]
    captured_event_params: frozenset[str]


def _ir_expr_equal(a: IRExpr, b: IRExpr) -> bool:
    return repr(a) == repr(b)


def _eval_js_with_env(
    expr: JSExpr,
    state_env: HandlerStateEnv,
    local_exprs: dict[str, tuple[IRExpr, IRType]],
    js_env: JSLoweringEnv,
    *,
    is_condition: bool = False,
    expected_type: IRType | None = None,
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
        return lower_js_expr(expr_clean, js_env, expected_type=expected_type)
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
    if isinstance(expr, JSSpreadElement):
        return JSSpreadElement(
            _substitute_react_expr(expr.argument, ev_params, props_obj_name, prop_bindings),
            expr.span,
        )
    if isinstance(expr, JSObjectLiteral):
        return JSObjectLiteral(
            [
                (k, _substitute_react_expr(v, ev_params, props_obj_name, prop_bindings))
                for k, v in expr.entries
            ],
            expr.span,
        )
    if isinstance(expr, JSArrayLiteral):
        return JSArrayLiteral(
            [_substitute_react_expr(el, ev_params, props_obj_name, prop_bindings) for el in expr.elements],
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
    last_summary: HandlerBatchSummary = field(default_factory=HandlerBatchSummary)

    def init_snapshot(self) -> None:
        self.snapshot = {s: IRVarRefExpr("state", s) for s in self.state_order}
        self.pending = dict(self.snapshot)
        self.last_summary = HandlerBatchSummary()


def _record_snapshot_reads(expr: IRExpr, state_env: HandlerStateEnv) -> None:
    refs: set[str] = set()
    _collect_state_refs(expr, refs)
    state_env.last_summary.snapshot_read_states.update(refs & set(state_env.state_order))


def _eval_updater_body(
    updater: JSArrowFunc,
    prev_expr: IRExpr,
    prev_type: IRType,
    state_env: HandlerStateEnv,
    local_exprs: dict[str, tuple[IRExpr, IRType]],
    js_env: JSLoweringEnv,
    *,
    expected_type: IRType | None = None,
) -> tuple[IRExpr, IRType] | None:
    """Evaluate a React functional updater `prev => body` against queued `prev_expr`."""
    upd_locals = dict(local_exprs)
    exp_t = expected_type if expected_type is not None else prev_type
    # Track reads of OTHER state variables (not via the updater's own `prev` parameter).
    prev_param_name = updater.params[0] if updater.params else None
    sentinel_ref = IRVarRefExpr("state", "__updater_prev_sentinel__")
    pat_map = dict(updater.param_patterns) if updater.param_patterns else {}
    if 0 in pat_map:
        bs, ok = bind_destructuring_pattern(
            pat_map[0],
            sentinel_ref,
            prev_type,
            js_env.struct_registry,
            js_env.diag,
            updater.span,
        )
        if not ok:
            return None
        for b_nm, b_ir, b_t, _, _ in bs:
            upd_locals[b_nm] = (b_ir, b_t)
    elif prev_param_name:
        upd_locals[prev_param_name] = (sentinel_ref, prev_type)
    body = updater.body
    if isinstance(body, list):
        # Support simple local declarations (including destructuring) followed by `return expr;`.
        for st in body:
            if isinstance(st, JSVarDecl) and st.init is not None:
                val_e, val_t = _eval_js_with_env(st.init, state_env, upd_locals, js_env)
                if contains_unsupported(val_e):
                    return None
                _record_snapshot_reads(val_e, state_env)
                upd_locals[st.name] = (val_e, val_t)
            elif isinstance(st, JSDestructVarDecl):
                src_e, src_t = _eval_js_with_env(st.init, state_env, upd_locals, js_env)
                if contains_unsupported(src_e):
                    return None
                _record_snapshot_reads(src_e, state_env)
                bs, ok = bind_destructuring_pattern(
                    st.pattern,
                    src_e,
                    src_t,
                    js_env.struct_registry,
                    js_env.diag,
                    st.span,
                )
                if not ok:
                    return None
                for b_nm, b_ir, b_t, _, _ in bs:
                    upd_locals[b_nm] = (b_ir, b_t)
            elif isinstance(st, JSReturnStmt) and st.value is not None:
                val_e, val_t = _eval_js_with_env(
                    st.value, state_env, upd_locals, js_env, expected_type=exp_t
                )
                if contains_unsupported(val_e):
                    return None
                _record_snapshot_reads(val_e, state_env)
                if prev_param_name or 0 in pat_map:
                    val_e = _substitute_state_ref(val_e, "__updater_prev_sentinel__", prev_expr)
                return val_e, val_t
            else:
                js_env.diag(
                    "warning",
                    "unsupported statement inside React functional state updater",
                    getattr(st, "span", updater.span),
                )
                return None
        return None
    val_e, val_t = _eval_js_with_env(
        body, state_env, upd_locals, js_env, expected_type=exp_t
    )
    if contains_unsupported(val_e):
        return None
    _record_snapshot_reads(val_e, state_env)
    if prev_param_name or 0 in pat_map:
        val_e = _substitute_state_ref(val_e, "__updater_prev_sentinel__", prev_expr)
    return val_e, val_t


def _merge_pending_maps(
    state_order: list[str],
    cond_e: IRExpr,
    then_pend: dict[str, IRExpr],
    else_pend: dict[str, IRExpr],
) -> dict[str, IRExpr]:
    merged: dict[str, IRExpr] = {}
    for s_name in state_order:
        t_val = then_pend[s_name]
        e_val = else_pend[s_name]
        if _ir_expr_equal(t_val, e_val):
            merged[s_name] = t_val
        else:
            merged[s_name] = IRTernaryExpr(cond_e, t_val, e_val)
    return merged


def _merge_outer_locals(
    outer_keys: set[str],
    base_locals: dict[str, tuple[IRExpr, IRType]],
    cond_e: IRExpr,
    then_locals: dict[str, tuple[IRExpr, IRType]],
    else_locals: dict[str, tuple[IRExpr, IRType]],
) -> dict[str, tuple[IRExpr, IRType]]:
    merged = dict(base_locals)
    for k in outer_keys:
        t_entry = then_locals.get(k)
        e_entry = else_locals.get(k)
        if t_entry is None and e_entry is None:
            continue
        if t_entry is None:
            merged[k] = e_entry  # type: ignore[assignment]
        elif e_entry is None:
            merged[k] = t_entry
        elif _ir_expr_equal(t_entry[0], e_entry[0]):
            merged[k] = t_entry
        else:
            merged[k] = (IRTernaryExpr(cond_e, t_entry[0], e_entry[0]), t_entry[1])
    return merged


def _lower_stmts(
    stmts: list[JSStmt],
    state_env: HandlerStateEnv,
    local_exprs: dict[str, tuple[IRExpr, IRType]],
    local_helpers: dict[str, _ScopedHelper],
    js_env: JSLoweringEnv,
    pending: dict[str, IRExpr],
    effects: list[IRAction],
) -> tuple[dict[str, IRExpr], list[IRAction], dict[str, tuple[IRExpr, IRType]], IRExpr | None]:
    """Lower handler statements returning (pending, effects, outer_locals, exit_cond).

    `exit_cond`:
      - None: never returns on any path
      - IRLiteralExpr(True, bool): unconditionally returns on all paths
      - other IRExpr: returns when condition holds (partial early return)
    """
    cur_pending = dict(pending)
    cur_effects = list(effects)
    cur_locals = dict(local_exprs)
    cur_helpers = dict(local_helpers)
    outer_local_keys = set(local_exprs.keys())
    block_declared: set[str] = set()

    # Hoist block-local function declarations into this block's lexical scope ONLY.
    for st in stmts:
        if isinstance(st, JSFuncDecl):
            block_declared.add(st.name)
            cur_helpers[st.name] = _ScopedHelper(
                func=st,
                captured_locals=dict(cur_locals),
                captured_helpers=cur_helpers,
                captured_event_params=frozenset(state_env.event_param_names),
            )
            cur_locals.pop(st.name, None)

    def _export_outer_locals() -> dict[str, tuple[IRExpr, IRType]]:
        return {k: v for k, v in cur_locals.items() if k in outer_local_keys and k not in block_declared}

    idx = 0
    while idx < len(stmts):
        st = stmts[idx]
        idx += 1

        if isinstance(st, JSReturnStmt):
            return cur_pending, cur_effects, _export_outer_locals(), IRLiteralExpr(True, IRType.bool())

        if isinstance(st, JSFuncDecl):
            # Already hoisted into block-local `cur_helpers`.
            continue

        if isinstance(st, JSDestructVarDecl):
            src_e, src_t = _eval_js_with_env(st.init, state_env, cur_locals, js_env)
            if contains_unsupported(src_e):
                js_env.diag(
                    "warning",
                    "unsupported destructuring initializer in React event handler",
                    st.span,
                )
                cur_effects.append(
                    IRUnsupportedAction("destructuring", "unsupported destructuring initializer", reported=True)
                )
                continue
            _record_snapshot_reads(src_e, state_env)
            bs, ok = bind_destructuring_pattern(
                st.pattern,
                src_e,
                src_t,
                js_env.struct_registry,
                js_env.diag,
                st.span,
            )
            if not ok:
                cur_effects.append(
                    IRUnsupportedAction("destructuring", "unsupported destructuring pattern", reported=True)
                )
                continue
            for b_nm, b_ir, b_t, _, _ in bs:
                block_declared.add(b_nm)
                cur_locals[b_nm] = (b_ir, b_t)
                cur_helpers.pop(b_nm, None)
            continue

        if isinstance(st, JSVarDecl):
            block_declared.add(st.name)
            if st.init is None:
                cur_locals.pop(st.name, None)
                cur_helpers.pop(st.name, None)
                continue
            if isinstance(st.init, JSArrowFunc):
                cur_helpers[st.name] = _ScopedHelper(
                    func=st.init,
                    captured_locals=dict(cur_locals),
                    captured_helpers=dict(cur_helpers),
                    captured_event_params=frozenset(state_env.event_param_names),
                )
                cur_locals.pop(st.name, None)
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
            _record_snapshot_reads(val_e, state_env)
            cur_locals[st.name] = (val_e, val_t)
            cur_helpers.pop(st.name, None)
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
            _record_snapshot_reads(cond_e, state_env)

            then_pend, then_eff, then_locals, then_exit = _lower_stmts(
                st.consequent, state_env, cur_locals, cur_helpers, js_env, cur_pending, []
            )
            else_pend, else_eff, else_locals, else_exit = _lower_stmts(
                st.alternate, state_env, cur_locals, cur_helpers, js_env, cur_pending, []
            )
            rest = stmts[idx:]

            # Both branches unconditionally return: trailing statements are unreachable.
            if _is_bool_lit(then_exit, True) and _is_bool_lit(else_exit, True):
                merged_pend = _merge_pending_maps(state_env.state_order, cond_e, then_pend, else_pend)
                merged_locals = _merge_outer_locals(outer_local_keys, cur_locals, cond_e, then_locals, else_locals)
                if then_eff or else_eff:
                    cur_effects.append(IRIfAction(cond_e, then_eff, else_eff))
                return (
                    merged_pend,
                    cur_effects,
                    {k: v for k, v in merged_locals.items() if k in outer_local_keys and k not in block_declared},
                    IRLiteralExpr(True, IRType.bool()),
                )

            # `then` unconditionally returns, `else` always falls through (with or without explicit `else` block!).
            if _is_bool_lit(then_exit, True) and else_exit is None:
                else_after_exit: IRExpr | None = None
                if rest:
                    # Run trailing statements on the `else` path using OUTER lexical scope!
                    else_run_locals = dict(cur_locals)
                    for k in cur_locals:
                        if k in else_locals:
                            else_run_locals[k] = else_locals[k]
                    else_pend, else_eff, else_after_locals, else_after_exit = _lower_stmts(
                        rest, state_env, else_run_locals, cur_helpers, js_env, else_pend, else_eff
                    )
                    else_locals = else_after_locals
                merged_pend = _merge_pending_maps(state_env.state_order, cond_e, then_pend, else_pend)
                merged_locals = _merge_outer_locals(set(cur_locals.keys()), cur_locals, cond_e, then_locals, else_locals)
                if then_eff or else_eff:
                    cur_effects.append(IRIfAction(cond_e, then_eff, else_eff))
                final_exit = (
                    IRLiteralExpr(True, IRType.bool())
                    if _is_bool_lit(else_after_exit, True)
                    else (
                        _combine_exit_or(cond_e, else_after_exit)
                        if else_after_exit is not None
                        else cond_e
                    )
                )
                return (
                    merged_pend,
                    cur_effects,
                    {k: v for k, v in merged_locals.items() if k in outer_local_keys and k not in block_declared},
                    final_exit,
                )

            # `else` unconditionally returns, `then` always falls through.
            if _is_bool_lit(else_exit, True) and then_exit is None:
                then_after_exit: IRExpr | None = None
                if rest:
                    then_run_locals = dict(cur_locals)
                    for k in cur_locals:
                        if k in then_locals:
                            then_run_locals[k] = then_locals[k]
                    then_pend, then_eff, then_after_locals, then_after_exit = _lower_stmts(
                        rest, state_env, then_run_locals, cur_helpers, js_env, then_pend, then_eff
                    )
                    then_locals = then_after_locals
                merged_pend = _merge_pending_maps(state_env.state_order, cond_e, then_pend, else_pend)
                merged_locals = _merge_outer_locals(set(cur_locals.keys()), cur_locals, cond_e, then_locals, else_locals)
                if then_eff or else_eff:
                    cur_effects.append(IRIfAction(cond_e, then_eff, else_eff))
                not_cond = _negate_bool(cond_e)
                final_exit = (
                    IRLiteralExpr(True, IRType.bool())
                    if _is_bool_lit(then_after_exit, True)
                    else (
                        _combine_exit_or(not_cond, then_after_exit)
                        if then_after_exit is not None
                        else not_cond
                    )
                )
                return (
                    merged_pend,
                    cur_effects,
                    {k: v for k, v in merged_locals.items() if k in outer_local_keys and k not in block_declared},
                    final_exit,
                )

            # Merge branch results (always preserving identical updates on both branches!).
            # Use `set(cur_locals.keys())` so mutations to locals declared earlier in THIS
            # block (like `let delta = 1; if (flag) { delta = 5; }`) merge properly, while
            # branch-local shadowing decls (`let delta = 99;`) stay excluded by `_export_outer_locals()`.
            cur_pending = _merge_pending_maps(state_env.state_order, cond_e, then_pend, else_pend)
            cur_locals = _merge_outer_locals(
                set(cur_locals.keys()), cur_locals, cond_e, then_locals, else_locals
            )
            if then_eff or else_eff:
                cur_effects.append(IRIfAction(cond_e, then_eff, else_eff))

            # Handle partial / nested conditional early returns.
            if then_exit is not None or else_exit is not None:
                if then_exit is not None and else_exit is not None:
                    combined_exit: IRExpr = IRTernaryExpr(cond_e, then_exit, else_exit)
                elif then_exit is not None:
                    combined_exit = (
                        cond_e if _is_bool_lit(then_exit, True) else _combine_exit_and(cond_e, then_exit)
                    )
                else:
                    assert else_exit is not None
                    not_c = _negate_bool(cond_e)
                    combined_exit = (
                        not_c if _is_bool_lit(else_exit, True) else _combine_exit_and(not_c, else_exit)
                    )
                if rest:
                    after_pend, after_eff, after_locals, rest_exit = _lower_stmts(
                        rest, state_env, cur_locals, cur_helpers, js_env, cur_pending, []
                    )
                    cur_pending = _merge_pending_maps(
                        state_env.state_order, combined_exit, cur_pending, after_pend
                    )
                    cur_locals = _merge_outer_locals(
                        set(cur_locals.keys()), cur_locals, combined_exit, cur_locals, after_locals
                    )
                    if after_eff:
                        cur_effects.append(IRIfAction(_negate_bool(combined_exit), after_eff, []))
                    final_exit = (
                        _combine_exit_or(combined_exit, rest_exit)
                        if rest_exit is not None
                        else combined_exit
                    )
                    return cur_pending, cur_effects, _export_outer_locals(), final_exit
                return cur_pending, cur_effects, _export_outer_locals(), combined_exit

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
                    # Lexical helper shadows outer setters/callbacks/helpers when declared locally.
                    if callee_name in cur_helpers and callee_name in block_declared:
                        scoped = cur_helpers[callee_name]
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
                        helper = scoped.func
                        h_locals = dict(scoped.captured_locals)
                        h_pat_map = dict(helper.param_patterns) if helper.param_patterns else {}
                        for p_i, p_nm in enumerate(helper.params):
                            if p_i < len(expr.args):
                                ae, at = _eval_js_with_env(
                                    expr.args[p_i], state_env, cur_locals, js_env
                                )
                                _record_snapshot_reads(ae, state_env)
                                if p_i in h_pat_map:
                                    bs, ok = bind_destructuring_pattern(
                                        h_pat_map[p_i],
                                        ae,
                                        at,
                                        js_env.struct_registry,
                                        js_env.diag,
                                        expr.span,
                                    )
                                    if ok:
                                        for b_nm, b_ir, b_t, _, _ in bs:
                                            h_locals[b_nm] = (b_ir, b_t)
                                else:
                                    h_locals[p_nm] = (ae, at)
                        h_body = (
                            helper.body
                            if isinstance(helper.body, list)
                            else [JSExprStmt(helper.body, helper.span)]
                        )
                        prev_ev = state_env.event_param_names
                        state_env.event_param_names = set(scoped.captured_event_params) - set(helper.params)
                        state_env.call_stack.add(callee_name)
                        try:
                            cur_pending, cur_effects, _, _ = _lower_stmts(
                                h_body, state_env, h_locals, scoped.captured_helpers, js_env, cur_pending, cur_effects
                            )
                        finally:
                            state_env.call_stack.discard(callee_name)
                            state_env.event_param_names = prev_ev
                        continue

                    # React useState setter call (unless shadowed by local var).
                    if callee_name in state_env.setter_to_state and callee_name not in cur_locals:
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
                                expected_type=s_type,
                            )
                            if upd is not None:
                                cur_pending[target_state] = upd[0]
                                state_env.last_summary.written_states.add(target_state)
                            else:
                                cur_effects.append(
                                    IRUnsupportedAction(
                                        f"{callee_name}(...)",
                                        "unsupported functional updater",
                                        reported=True,
                                    )
                                )
                        else:
                            val_e, _ = _eval_js_with_env(
                                arg0, state_env, cur_locals, js_env, expected_type=s_type
                            )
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
                                _record_snapshot_reads(val_e, state_env)
                                cur_pending[target_state] = val_e
                                state_env.last_summary.written_states.add(target_state)
                        continue

                    # Component callback prop invocation (unless shadowed by local var).
                    if callee_name in state_env.callback_names and callee_name not in cur_locals:
                        lowered_args: list[IRExpr] = []
                        bad = False
                        for a in expr.args:
                            ae, _ = _eval_js_with_env(a, state_env, cur_locals, js_env)
                            if contains_unsupported(ae):
                                bad = True
                                break
                            _record_snapshot_reads(ae, state_env)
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

                    # Lexical component-local / module-local / enclosing-block helper call.
                    if callee_name in cur_helpers and callee_name not in cur_locals:
                        scoped = cur_helpers[callee_name]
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
                        helper = scoped.func
                        h_locals = dict(scoped.captured_locals)
                        h_pat_map = dict(helper.param_patterns) if helper.param_patterns else {}
                        for p_i, p_nm in enumerate(helper.params):
                            if p_i < len(expr.args):
                                ae, at = _eval_js_with_env(
                                    expr.args[p_i], state_env, cur_locals, js_env
                                )
                                _record_snapshot_reads(ae, state_env)
                                if p_i in h_pat_map:
                                    bs, ok = bind_destructuring_pattern(
                                        h_pat_map[p_i],
                                        ae,
                                        at,
                                        js_env.struct_registry,
                                        js_env.diag,
                                        expr.span,
                                    )
                                    if ok:
                                        for b_nm, b_ir, b_t, _, _ in bs:
                                            h_locals[b_nm] = (b_ir, b_t)
                                else:
                                    h_locals[p_nm] = (ae, at)
                        h_body = (
                            helper.body
                            if isinstance(helper.body, list)
                            else [JSExprStmt(helper.body, helper.span)]
                        )
                        prev_ev = state_env.event_param_names
                        state_env.event_param_names = set(scoped.captured_event_params) - set(helper.params)
                        state_env.call_stack.add(callee_name)
                        try:
                            # Helper `return` exits ONLY the helper, never the caller handler.
                            cur_pending, cur_effects, _, _ = _lower_stmts(
                                h_body, state_env, h_locals, scoped.captured_helpers, js_env, cur_pending, cur_effects
                            )
                        finally:
                            state_env.call_stack.discard(callee_name)
                            state_env.event_param_names = prev_ev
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
                        _record_snapshot_reads(ae, state_env)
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
                    _record_snapshot_reads(rhs_e, state_env)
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

    return cur_pending, cur_effects, _export_outer_locals(), None


def _flush_pending_states(
    state_env: HandlerStateEnv,
    final_pending: dict[str, IRExpr],
    effects: list[IRAction],
) -> list[IRAction]:
    """Emit side effects (observing render-time snapshot) + ordered state updates.

    - Snapshots child `in` props into private scratch states before the first parent
      callback when referenced by subsequent callbacks or post-callback state writes.
    - Uses reverse-dependency topological order for acyclic state updates.
    - Allocates private scratch snapshot states when cyclic cross-state dependencies exist.
    """
    final_effects = list(effects)
    dirty = [
        s
        for s in state_env.state_order
        if not _ir_expr_equal(final_pending[s], state_env.snapshot[s])
    ]
    pending_mut = dict(final_pending)
    prop_snap_prefix: list[IRAction] = []

    if _actions_have_callback(final_effects):
        props_needed: set[str] = set()
        _collect_props_in_actions(final_effects, props_needed, seen_cb=False)
        for s in dirty:
            _collect_prop_refs(pending_mut[s], props_needed)
        snap_map: dict[str, IRExpr] = {}
        for p_nm in sorted(props_needed):
            binding = state_env.prop_bindings.get(p_nm)
            if binding is None:
                continue
            p_ir, p_t = binding
            if p_t.kind == "unknown":
                continue
            sc_name = state_env.alloc_scratch(f"snap_prop_{p_nm}", p_t, p_ir)
            prop_snap_prefix.append(IRSetStateAction(sc_name, p_ir))
            snap_map[p_nm] = IRVarRefExpr("state", sc_name)
        if snap_map:
            final_effects, _ = _substitute_props_in_actions(
                final_effects, snap_map, seen_cb=False
            )
            for s in dirty:
                for p_nm, s_ref in snap_map.items():
                    pending_mut[s] = _substitute_prop_ref(pending_mut[s], p_nm, s_ref)

    actions: list[IRAction] = [*prop_snap_prefix, *final_effects]
    if not dirty:
        return actions

    dirty_set = set(dirty)
    deps: dict[str, set[str]] = {}
    for s in dirty:
        refs: set[str] = set()
        _collect_state_refs(pending_mut[s], refs)
        deps[s] = (refs & dirty_set) - {s}

    emitted: list[str] = []
    remaining = list(dirty)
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

    actions.extend(scratch_prefix)
    for s in emitted:
        actions.append(IRSetStateAction(s, pending_mut[s]))
    return actions


def _build_top_scoped_helpers(
    raw_helpers: dict[str, JSFuncDecl | JSArrowFunc],
) -> dict[str, _ScopedHelper]:
    """Build mutually visible lexical helper closures capturing component scope only."""
    scoped: dict[str, _ScopedHelper] = {}
    for name, fn in raw_helpers.items():
        scoped[name] = _ScopedHelper(
            func=fn,
            captured_locals={},
            captured_helpers=scoped,
            captured_event_params=frozenset(),
        )
    return scoped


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
    state_env.last_summary.span = getattr(handler_expr, "span", None)

    if isinstance(handler_expr, JSIdent):
        if handler_expr.name in state_env.helpers:
            handler_expr = state_env.helpers[handler_expr.name]
        elif handler_expr.name in state_env.callback_names:
            state_env.last_summary.multi_callback_paths = []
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
        ev_pat_map = dict(handler_expr.param_patterns) if handler_expr.param_patterns else {}
        for p_idx, p in enumerate(params):
            if p_idx in ev_pat_map:
                bs, ok = bind_destructuring_pattern(
                    ev_pat_map[p_idx],
                    IRVarRefExpr("event", p),
                    IRType.unknown(),
                    js_env.struct_registry,
                    js_env.diag,
                    handler_expr.span,
                )
                if ok:
                    for b_nm, b_ir, b_t, _, _ in bs:
                        local_exprs[b_nm] = (b_ir, b_t)
            else:
                local_exprs[p] = (IRVarRefExpr("event", p), IRType.unknown())

    top_helpers = _build_top_scoped_helpers(state_env.helpers)
    final_pending, effects, _, _ = _lower_stmts(
        stmts, state_env, local_exprs, top_helpers, js_env, state_env.pending, []
    )
    state_env.last_summary.multi_callback_paths = [
        p for p in _collect_callback_paths(effects) if len(p) >= 2
    ]
    return params, _flush_pending_states(state_env, final_pending, effects)
