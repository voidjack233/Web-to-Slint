from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from .memo_model import snapshot_memo_reads
from ..ir import (
    IRAction,
    IRBinaryExpr,
    IRCallExpr,
    IRCollectionExpr,
    IRCollectionMutateAction,
    IREmitCallbackAction,
    IRExpr,
    IRFieldAccessExpr,
    IRIfAction,
    IRIndexExpr,
    IRLetAction,
    IRListConcatExpr,
    IRListLiteralExpr,
    IRLiteralExpr,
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
from ..javascript.expression_lowerer import (
    JSLoweringEnv,
    contains_unsupported,
    lower_js_condition,
    lower_js_expr,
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
    JSTernaryExpr,
    JSUnsupportedExpr,
    JSUnsupportedStmt,
    JSUpdateExpr,
    JSVarDecl,
    SourceSpan,
    normalize_handler_statements,
    static_member_key,
)
from ..javascript.struct_types import bind_destructuring_pattern, coerce_value, types_compatible
from .collection_analysis import (
    ColAppendOp,
    ColBranchOp,
    ColInsertAtOp,
    CollectionOwnershipReport,
    CollectionPlan,
    ColOp,
    ColPrependAppendOp,
    ColPrependOp,
    ColRemoveAtOp,
    ColReplaceAtOp,
    ColUpdateFieldsAtOp,
    plans_equal,
)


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
    if isinstance(expr, IRListConcatExpr):
        return IRListConcatExpr(
            [(_substitute_state_ref(it, old_name, new_expr), is_sp) for it, is_sp in expr.parts],
            expr.element_type,
        )
    if isinstance(expr, IRCollectionExpr):
        from dataclasses import replace as _replace
        stages = tuple(
            _replace(
                st,
                expression=_substitute_state_ref(st.expression, old_name, new_expr) if st.expression is not None else None,
                initial=_substitute_state_ref(st.initial, old_name, new_expr) if st.initial is not None else None,
                order=_replace(st.order, descending=_substitute_state_ref(st.order.descending, old_name, new_expr))
                if st.order is not None else None,
            )
            for st in expr.stages
        )
        return IRCollectionExpr(_substitute_state_ref(expr.source, old_name, new_expr), expr.source_type, expr.fresh_source, stages)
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
    elif isinstance(expr, IRListConcatExpr):
        for it, _ in expr.parts:
            _collect_state_refs(it, out)
    elif isinstance(expr, IRCollectionExpr):
        _collect_state_refs(expr.source, out)
        for st in expr.stages:
            if st.expression is not None:
                _collect_state_refs(st.expression, out)
            if st.initial is not None:
                _collect_state_refs(st.initial, out)
            if st.order is not None:
                _collect_state_refs(st.order.descending, out)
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
    if isinstance(expr, IRListConcatExpr):
        return IRListConcatExpr(
            [(_substitute_prop_ref(it, prop_name, new_expr), is_sp) for it, is_sp in expr.parts],
            expr.element_type,
        )
    if isinstance(expr, IRCollectionExpr):
        from dataclasses import replace as _replace
        stages = tuple(
            _replace(
                st,
                expression=_substitute_prop_ref(st.expression, prop_name, new_expr) if st.expression is not None else None,
                initial=_substitute_prop_ref(st.initial, prop_name, new_expr) if st.initial is not None else None,
                order=_replace(st.order, descending=_substitute_prop_ref(st.order.descending, prop_name, new_expr))
                if st.order is not None else None,
            )
            for st in expr.stages
        )
        return IRCollectionExpr(_substitute_prop_ref(expr.source, prop_name, new_expr), expr.source_type, expr.fresh_source, stages)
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
    elif isinstance(expr, IRListConcatExpr):
        for it, _ in expr.parts:
            _collect_prop_refs(it, out)
    elif isinstance(expr, IRCollectionExpr):
        _collect_prop_refs(expr.source, out)
        for st in expr.stages:
            if st.expression is not None:
                _collect_prop_refs(st.expression, out)
            if st.initial is not None:
                _collect_prop_refs(st.initial, out)
            if st.order is not None:
                _collect_prop_refs(st.order.descending, out)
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
    prev_render = js_env.render_bindings
    try:
        js_env.render_bindings = {
            **{name: (ref, state_env.state_types[name]) for name, ref in state_env.snapshot.items()},
            **state_env.prop_bindings,
            **state_env.derived_bindings,
        }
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

        if is_condition:
            return lower_js_condition(expr, js_env)
        return lower_js_expr(expr, js_env, expected_type=expected_type)
    finally:
        js_env.local_exprs = prev_locals
        js_env.active_event_param = prev_ev
        js_env.render_bindings = prev_render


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


@dataclass(frozen=True)
class ReducerBinding:
    state_name: str
    reducer_name: str
    fn: JSArrowFunc | JSFuncDecl
    owner_file: str | None
    is_local: bool
    span: SourceSpan | None = None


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
    reducers: dict[str, ReducerBinding] = field(default_factory=dict)
    reducer_states: frozenset[str] = frozenset()
    memo_types: dict[str, IRType] = field(default_factory=dict)
    callback_types: dict[str, tuple[IRType, ...]] = field(default_factory=dict)
    callback_aliases: dict[str, str] = field(default_factory=dict)
    snapshot_props: dict[str, tuple[IRExpr, IRType]] = field(default_factory=dict)
    optional_callback_props: dict[str, str] = field(default_factory=dict)
    props_object_name: str | None = None
    event_param_names: set[str] = field(default_factory=set)
    extra_locals: dict[str, tuple[IRExpr, IRType]] = field(default_factory=dict)
    snapshot: dict[str, IRExpr] = field(default_factory=dict)
    pending: dict[str, IRExpr] = field(default_factory=dict)
    pending_cols: dict[str, CollectionPlan] = field(default_factory=dict)
    side_effects: list[IRAction] = field(default_factory=list)
    call_stack: set[str] = field(default_factory=set)
    last_summary: HandlerBatchSummary = field(default_factory=HandlerBatchSummary)
    ownership: CollectionOwnershipReport | None = None
    tainted_states: set[str] = field(default_factory=set)
    tainted_collection_states: set[str] = field(default_factory=set)
    functional_updates: set[str] = field(default_factory=set)
    local_counter: int = 0

    def init_snapshot(self) -> None:
        self.snapshot = {s: IRVarRefExpr("state", s) for s in self.state_order}
        self.pending = dict(self.snapshot)
        self.pending_cols = {
            s: CollectionPlan(base="snapshot", ops=())
            for s in self.state_order
            if self.state_types.get(s, IRType.unknown()).kind == "list"
            and s not in self.reducer_states
        }
        self.last_summary = HandlerBatchSummary()
        self.tainted_states = set()
        self.tainted_collection_states = set()
        self.functional_updates = set()
        self.local_counter = 0

    def next_local(self, prefix: str) -> str:
        self.local_counter += 1
        return f"{prefix}_{self.local_counter}"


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


def _merge_pending_cols(
    state_order: list[str],
    cond_e: IRExpr,
    then_cols: dict[str, CollectionPlan],
    else_cols: dict[str, CollectionPlan],
) -> dict[str, CollectionPlan]:
    merged: dict[str, CollectionPlan] = {}
    for s_name in state_order:
        if s_name not in then_cols and s_name not in else_cols:
            continue
        t_plan = then_cols.get(s_name, CollectionPlan())
        e_plan = else_cols.get(s_name, CollectionPlan())
        if plans_equal(t_plan, e_plan):
            merged[s_name] = t_plan
        elif t_plan.base == e_plan.base and t_plan.literal == e_plan.literal:
            # Factor common prefix so sequential + conditional updates don't duplicate prefix ops.
            prefix_len = 0
            limit = min(len(t_plan.ops), len(e_plan.ops))
            while prefix_len < limit and t_plan.ops[prefix_len] == e_plan.ops[prefix_len]:
                prefix_len += 1
            common = t_plan.ops[:prefix_len]
            t_rem = CollectionPlan(base="snapshot", ops=t_plan.ops[prefix_len:])
            e_rem = CollectionPlan(base="snapshot", ops=e_plan.ops[prefix_len:])
            merged[s_name] = CollectionPlan(
                base=t_plan.base,
                ops=common + (ColBranchOp(cond_e, t_rem, e_rem),),
                literal=t_plan.literal,
            )
        else:
            merged[s_name] = CollectionPlan(
                base="snapshot",
                ops=(ColBranchOp(cond_e, t_plan, e_plan),),
            )
    return merged


def _plan_collect_state_refs(plan: CollectionPlan, out: set[str]) -> None:
    if plan.literal is not None:
        _collect_state_refs(plan.literal, out)
    for op in plan.ops:
        if isinstance(op, (ColAppendOp, ColPrependOp)):
            for it in op.items:
                _collect_state_refs(it, out)
        elif isinstance(op, ColPrependAppendOp):
            for it in op.before:
                _collect_state_refs(it, out)
            for it in op.after:
                _collect_state_refs(it, out)
        elif isinstance(op, ColRemoveAtOp):
            _collect_state_refs(op.index, out)
        elif isinstance(op, ColInsertAtOp):
            _collect_state_refs(op.index, out)
            for it in op.items:
                _collect_state_refs(it, out)
        elif isinstance(op, ColReplaceAtOp):
            _collect_state_refs(op.index, out)
            _collect_state_refs(op.item_expr, out)
        elif isinstance(op, ColUpdateFieldsAtOp):
            _collect_state_refs(op.index, out)
            for _, v in op.field_updates:
                _collect_state_refs(v, out)
        elif isinstance(op, ColBranchOp):
            _collect_state_refs(op.condition, out)
            _plan_collect_state_refs(op.then_plan, out)
            _plan_collect_state_refs(op.else_plan, out)


def _plan_collect_prop_refs(plan: CollectionPlan, out: set[str]) -> None:
    if plan.literal is not None:
        _collect_prop_refs(plan.literal, out)
    for op in plan.ops:
        if isinstance(op, (ColAppendOp, ColPrependOp)):
            for it in op.items:
                _collect_prop_refs(it, out)
        elif isinstance(op, ColPrependAppendOp):
            for it in op.before:
                _collect_prop_refs(it, out)
            for it in op.after:
                _collect_prop_refs(it, out)
        elif isinstance(op, ColRemoveAtOp):
            _collect_prop_refs(op.index, out)
        elif isinstance(op, ColInsertAtOp):
            _collect_prop_refs(op.index, out)
            for it in op.items:
                _collect_prop_refs(it, out)
        elif isinstance(op, ColReplaceAtOp):
            _collect_prop_refs(op.index, out)
            _collect_prop_refs(op.item_expr, out)
        elif isinstance(op, ColUpdateFieldsAtOp):
            _collect_prop_refs(op.index, out)
            for _, v in op.field_updates:
                _collect_prop_refs(v, out)
        elif isinstance(op, ColBranchOp):
            _collect_prop_refs(op.condition, out)
            _plan_collect_prop_refs(op.then_plan, out)
            _plan_collect_prop_refs(op.else_plan, out)


def _plan_map_exprs(plan: CollectionPlan, fn: Callable[[IRExpr], IRExpr]) -> CollectionPlan:
    new_lit = (
        IRListLiteralExpr([fn(it) for it in plan.literal.items], plan.literal.element_type)
        if plan.literal is not None
        else None
    )
    new_ops: list[ColOp] = []
    for op in plan.ops:
        if isinstance(op, ColAppendOp):
            new_ops.append(ColAppendOp([fn(it) for it in op.items], op.span))
        elif isinstance(op, ColPrependOp):
            new_ops.append(ColPrependOp([fn(it) for it in op.items], op.span))
        elif isinstance(op, ColPrependAppendOp):
            new_ops.append(
                ColPrependAppendOp(
                    [fn(it) for it in op.before],
                    [fn(it) for it in op.after],
                    op.span,
                )
            )
        elif isinstance(op, ColRemoveAtOp):
            new_ops.append(ColRemoveAtOp(fn(op.index), op.is_float_index, op.span))
        elif isinstance(op, ColInsertAtOp):
            new_ops.append(ColInsertAtOp(fn(op.index), [fn(it) for it in op.items], op.is_float_index, op.span))
        elif isinstance(op, ColReplaceAtOp):
            new_ops.append(
                ColReplaceAtOp(fn(op.index), fn(op.item_expr), op.item_param, op.elem_type, op.is_float_index, op.span)
            )
        elif isinstance(op, ColUpdateFieldsAtOp):
            new_ops.append(
                ColUpdateFieldsAtOp(
                    fn(op.index),
                    [(k, fn(v)) for k, v in op.field_updates],
                    op.item_param,
                    op.elem_type,
                    op.is_float_index,
                    op.span,
                )
            )
        elif isinstance(op, ColBranchOp):
            new_ops.append(
                ColBranchOp(
                    fn(op.condition),
                    _plan_map_exprs(op.then_plan, fn),
                    _plan_map_exprs(op.else_plan, fn),
                )
            )
    return CollectionPlan(base=plan.base, ops=tuple(new_ops), literal=new_lit)


def _hoist_self_snapshot_reads(
    expr: IRExpr,
    state_name: str,
    elem_type: IRType,
    struct_reg: Any,
    snaps: list[IRAction],
    snap_cache: dict[str, IRVarRefExpr],
    counter: list[int],
) -> IRExpr:
    """Hoist render-time reads of `state_name` (e.g. `tasks.length`, `tasks[0].title`) into `let` locals."""
    if isinstance(expr, IRCallExpr) and expr.callee == "len" and len(expr.args) == 1:
        arg0 = expr.args[0]
        if isinstance(arg0, IRVarRefExpr) and arg0.scope == "state" and arg0.name == state_name and not arg0.field_path:
            key = f"len:{state_name}"
            if key not in snap_cache:
                counter[0] += 1
                nm = f"__col_snap_{counter[0]}"
                snaps.append(IRLetAction(nm, IRType.int(), expr))
                snap_cache[key] = IRVarRefExpr("local", nm)
            return snap_cache[key]
    if isinstance(expr, IRFieldAccessExpr):
        cur: IRExpr = expr
        flds: list[str] = []
        while isinstance(cur, IRFieldAccessExpr):
            flds.append(cur.field)
            cur = cur.target
        if (
            isinstance(cur, IRIndexExpr)
            and isinstance(cur.target, IRVarRefExpr)
            and cur.target.scope == "state"
            and cur.target.name == state_name
            and not cur.target.field_path
        ):
            flds.reverse()
            idx_e = _hoist_self_snapshot_reads(cur.index, state_name, elem_type, struct_reg, snaps, snap_cache, counter)
            ft = elem_type
            for fld in flds:
                if ft.kind == "struct" and ft.struct_name and struct_reg is not None:
                    nf = struct_reg.field_type(ft.struct_name, fld)
                    ft = nf if nf is not None else IRType.unknown()
                else:
                    ft = IRType.unknown()
            rebuilt: IRExpr = IRIndexExpr(cur.target, idx_e)
            for fld in flds:
                rebuilt = IRFieldAccessExpr(rebuilt, fld)
            counter[0] += 1
            nm = f"__col_snap_{counter[0]}"
            snaps.append(IRLetAction(nm, ft, rebuilt))
            return IRVarRefExpr("local", nm)
        return IRFieldAccessExpr(
            _hoist_self_snapshot_reads(expr.target, state_name, elem_type, struct_reg, snaps, snap_cache, counter),
            expr.field,
        )
    if isinstance(expr, IRCallExpr):
        return IRCallExpr(
            expr.callee,
            [_hoist_self_snapshot_reads(a, state_name, elem_type, struct_reg, snaps, snap_cache, counter) for a in expr.args],
        )
    if isinstance(expr, IRUnaryExpr):
        return IRUnaryExpr(
            expr.op,
            _hoist_self_snapshot_reads(expr.operand, state_name, elem_type, struct_reg, snaps, snap_cache, counter),
        )
    if isinstance(expr, IRBinaryExpr):
        return IRBinaryExpr(
            expr.op,
            _hoist_self_snapshot_reads(expr.left, state_name, elem_type, struct_reg, snaps, snap_cache, counter),
            _hoist_self_snapshot_reads(expr.right, state_name, elem_type, struct_reg, snaps, snap_cache, counter),
        )
    if isinstance(expr, IRTernaryExpr):
        return IRTernaryExpr(
            _hoist_self_snapshot_reads(expr.condition, state_name, elem_type, struct_reg, snaps, snap_cache, counter),
            _hoist_self_snapshot_reads(expr.when_true, state_name, elem_type, struct_reg, snaps, snap_cache, counter),
            _hoist_self_snapshot_reads(expr.when_false, state_name, elem_type, struct_reg, snaps, snap_cache, counter),
        )
    if isinstance(expr, IRTemplateExpr):
        return IRTemplateExpr(
            [
                p if isinstance(p, str) else _hoist_self_snapshot_reads(p, state_name, elem_type, struct_reg, snaps, snap_cache, counter)
                for p in expr.parts
            ]
        )
    if isinstance(expr, IRIndexExpr):
        if (
            isinstance(expr.target, IRVarRefExpr)
            and expr.target.scope == "state"
            and expr.target.name == state_name
            and not expr.target.field_path
        ):
            idx_e = _hoist_self_snapshot_reads(expr.index, state_name, elem_type, struct_reg, snaps, snap_cache, counter)
            counter[0] += 1
            nm = f"__col_snap_{counter[0]}"
            snaps.append(IRLetAction(nm, elem_type, IRIndexExpr(expr.target, idx_e)))
            return IRVarRefExpr("local", nm)
        return IRIndexExpr(
            _hoist_self_snapshot_reads(expr.target, state_name, elem_type, struct_reg, snaps, snap_cache, counter),
            _hoist_self_snapshot_reads(expr.index, state_name, elem_type, struct_reg, snaps, snap_cache, counter),
        )
    if isinstance(expr, IRListLiteralExpr):
        return IRListLiteralExpr(
            [_hoist_self_snapshot_reads(it, state_name, elem_type, struct_reg, snaps, snap_cache, counter) for it in expr.items],
            expr.element_type,
        )
    if isinstance(expr, IRStructLiteralExpr):
        return IRStructLiteralExpr(
            expr.struct_name,
            {k: _hoist_self_snapshot_reads(v, state_name, elem_type, struct_reg, snaps, snap_cache, counter) for k, v in expr.fields.items()},
        )
    return expr


def _expr_refs_sentinel_or_state(expr: IRExpr, state_name: str) -> bool:
    refs: set[str] = set()
    _collect_state_refs(expr, refs)
    return "__updater_prev_sentinel__" in refs or state_name in refs


def _snap_items_if_needed(
    items: list[IRExpr],
    state_name: str,
    target: IRExpr,
    elem_t: IRType,
    out: list[IRAction],
    counter: list[int],
    *,
    force_check: bool = False,
) -> list[IRExpr]:
    need_snap = (len(items) > 1 or force_check) and any(
        _expr_refs_sentinel_or_state(it, state_name) for it in items
    )
    resolved: list[IRExpr] = []
    for it in items:
        it_live = _substitute_state_ref(it, "__updater_prev_sentinel__", target)
        if need_snap and not isinstance(it_live, IRLiteralExpr):
            counter[0] += 1
            nm = f"__col_item_{counter[0]}"
            out.append(IRLetAction(nm, elem_t, it_live))
            resolved.append(IRVarRefExpr("local", nm))
        else:
            resolved.append(it_live)
    return resolved


def _emit_index_guard_and_int(
    idx_live: IRExpr,
    is_float_index: bool,
    target: IRExpr,
    prefix: str,
    out: list[IRAction],
    counter: list[int],
) -> tuple[IRVarRefExpr, IRExpr]:
    counter[0] += 1
    len_expr = IRCallExpr("len", [target])
    if is_float_index:
        raw_nm = f"{prefix}_raw_{counter[0]}"
        int_nm = f"{prefix}_{counter[0]}"
        raw_ref = IRVarRefExpr("local", raw_nm)
        int_ref = IRVarRefExpr("local", int_nm)
        out.append(IRLetAction(raw_nm, IRType.float(), idx_live))
        out.append(IRLetAction(int_nm, IRType.int(), IRCallExpr("math.floor", [raw_ref])))
        cond: IRExpr = IRBinaryExpr(
            "&&",
            IRBinaryExpr("==", int_ref, raw_ref),
            IRBinaryExpr(
                "&&",
                IRBinaryExpr(">=", int_ref, IRLiteralExpr(0, IRType.int())),
                IRBinaryExpr("<", int_ref, len_expr),
            ),
        )
        return int_ref, cond
    idx_nm = f"{prefix}_{counter[0]}"
    idx_ref = IRVarRefExpr("local", idx_nm)
    out.append(IRLetAction(idx_nm, IRType.int(), idx_live))
    cond = IRBinaryExpr(
        "&&",
        IRBinaryExpr(">=", idx_ref, IRLiteralExpr(0, IRType.int())),
        IRBinaryExpr("<", idx_ref, len_expr),
    )
    return idx_ref, cond


def _emit_collection_plan(
    state_name: str,
    elem_t: IRType,
    plan: CollectionPlan,
    counter: list[int],
) -> list[IRAction]:
    """Emit native Slint actions for a CollectionPlan (with live `prev` sentinel resolved)."""
    target = IRVarRefExpr("state", state_name)
    out: list[IRAction] = []
    if plan.base == "empty":
        out.append(IRSetStateAction(state_name, IRListLiteralExpr([], elem_t)))
    elif plan.base == "literal" and plan.literal is not None:
        out.append(IRSetStateAction(state_name, _substitute_state_ref(plan.literal, "__updater_prev_sentinel__", target)))

    for op in plan.ops:
        if isinstance(op, ColAppendOp):
            for it_live in _snap_items_if_needed(op.items, state_name, target, elem_t, out, counter):
                out.append(IRCollectionMutateAction(target, "push", value=it_live))
        elif isinstance(op, ColPrependOp):
            for k, it_live in enumerate(_snap_items_if_needed(op.items, state_name, target, elem_t, out, counter)):
                out.append(
                    IRCollectionMutateAction(
                        target, "insert", index=IRLiteralExpr(k, IRType.int()), value=it_live
                    )
                )
        elif isinstance(op, ColPrependAppendOp):
            combined = _snap_items_if_needed(
                list(op.before) + list(op.after),
                state_name,
                target,
                elem_t,
                out,
                counter,
                force_check=True,
            )
            before_live = combined[: len(op.before)]
            after_live = combined[len(op.before) :]
            for k, it_live in enumerate(before_live):
                out.append(
                    IRCollectionMutateAction(
                        target, "insert", index=IRLiteralExpr(k, IRType.int()), value=it_live
                    )
                )
            for it_live in after_live:
                out.append(IRCollectionMutateAction(target, "push", value=it_live))
        elif isinstance(op, ColRemoveAtOp):
            idx_live = _substitute_state_ref(op.index, "__updater_prev_sentinel__", target)
            idx_ref, cond = _emit_index_guard_and_int(
                idx_live, op.is_float_index, target, "__rem_idx", out, counter
            )
            out.append(
                IRIfAction(
                    cond,
                    [IRCollectionMutateAction(target, "remove", index=idx_ref)],
                    [],
                )
            )
        elif isinstance(op, ColInsertAtOp):
            idx_live = _substitute_state_ref(op.index, "__updater_prev_sentinel__", target)
            items_live = _snap_items_if_needed(op.items, state_name, target, elem_t, out, counter)
            counter[0] += 1
            if op.is_float_index:
                raw_nm = f"__ins_raw_{counter[0]}"
                raw_ref = IRVarRefExpr("local", raw_nm)
                out.append(IRLetAction(raw_nm, IRType.float(), idx_live))
                trunc_idx: IRExpr = IRTernaryExpr(
                    IRBinaryExpr("<", raw_ref, IRLiteralExpr(0.0, IRType.float())),
                    IRCallExpr("math.ceil", [raw_ref]),
                    IRCallExpr("math.floor", [raw_ref]),
                )
            else:
                trunc_idx = idx_live
            idx_nm = f"__ins_idx_{counter[0]}"
            idx_ref = IRVarRefExpr("local", idx_nm)
            clamped = IRCallExpr(
                "math.min",
                [
                    IRCallExpr("math.max", [trunc_idx, IRLiteralExpr(0, IRType.int())]),
                    IRCallExpr("len", [target]),
                ],
            )
            out.append(IRLetAction(idx_nm, IRType.int(), clamped))
            for j, it_live in enumerate(items_live):
                ins_i: IRExpr = idx_ref if j == 0 else IRBinaryExpr("+", idx_ref, IRLiteralExpr(j, IRType.int()))
                out.append(IRCollectionMutateAction(target, "insert", index=ins_i, value=it_live))
        elif isinstance(op, ColReplaceAtOp):
            idx_live = _substitute_state_ref(op.index, "__updater_prev_sentinel__", target)
            item_live = _substitute_state_ref(op.item_expr, "__updater_prev_sentinel__", target)
            idx_ref, cond = _emit_index_guard_and_int(
                idx_live, op.is_float_index, target, "__upd_idx", out, counter
            )
            then_acts: list[IRAction] = []
            if op.item_param and op.elem_type is not None:
                then_acts.append(IRLetAction(op.item_param, op.elem_type, IRIndexExpr(target, idx_ref)))
            then_acts.append(IRSetFieldAction(IRIndexExpr(target, idx_ref), item_live))
            out.append(IRIfAction(cond, then_acts, []))
        elif isinstance(op, ColUpdateFieldsAtOp):
            idx_live = _substitute_state_ref(op.index, "__updater_prev_sentinel__", target)
            idx_ref, cond = _emit_index_guard_and_int(
                idx_live, op.is_float_index, target, "__upd_idx", out, counter
            )
            then_acts = [IRLetAction(op.item_param, op.elem_type, IRIndexExpr(target, idx_ref))]
            for fk, fv in op.field_updates:
                fv_live = _substitute_state_ref(fv, "__updater_prev_sentinel__", target)
                then_acts.append(IRSetFieldAction(IRFieldAccessExpr(IRIndexExpr(target, idx_ref), fk), fv_live))
            out.append(IRIfAction(cond, then_acts, []))
        elif isinstance(op, ColBranchOp):
            cond_live = _substitute_state_ref(op.condition, "__updater_prev_sentinel__", target)
            then_a = _emit_collection_plan(state_name, elem_t, op.then_plan, counter)
            else_a = _emit_collection_plan(state_name, elem_t, op.else_plan, counter)
            if then_a or else_a:
                out.append(IRIfAction(cond_live, then_a, else_a))
    return out


def _extract_single_return_expr(fn: JSArrowFunc) -> tuple[list[JSStmt], JSExpr | None]:
    if not isinstance(fn.body, list):
        return [], fn.body
    decls: list[JSStmt] = []
    for st in fn.body:
        if isinstance(st, (JSVarDecl, JSDestructVarDecl)):
            decls.append(st)
        elif isinstance(st, JSReturnStmt) and st.value is not None:
            return decls, st.value
        else:
            return decls, None
    return decls, None


def _is_zero_js_lit(expr: JSExpr) -> bool:
    return isinstance(expr, JSLiteral) and expr.kind in ("int", "float") and expr.value == 0


def _match_index_cmp_rhs(
    expr: JSExpr,
    idx_param: str,
    want_eq: bool,
) -> JSExpr | None:
    if not isinstance(expr, JSBinaryExpr):
        return None
    ops = ("===", "==") if want_eq else ("!==", "!=")
    if expr.op not in ops:
        return None
    if isinstance(expr.left, JSIdent) and expr.left.name == idx_param:
        return expr.right
    if isinstance(expr.right, JSIdent) and expr.right.name == idx_param:
        return expr.left
    return None


def _is_slice_call_on(expr: JSExpr, base_name: str) -> tuple[JSExpr, JSExpr | None] | None:
    if (
        isinstance(expr, JSCallExpr)
        and isinstance(expr.callee, JSMemberExpr)
        and not expr.callee.computed
        and expr.callee.prop == "slice"
        and isinstance(expr.callee.obj, JSIdent)
        and expr.callee.obj.name == base_name
        and len(expr.args) >= 1
    ):
        start_a = expr.args[0]
        end_a = expr.args[1] if len(expr.args) >= 2 else None
        return start_a, end_a
    return None


def _expr_eq_structural(a: JSExpr, b: JSExpr) -> bool:
    if type(a) is not type(b):
        return False
    if isinstance(a, JSIdent) and isinstance(b, JSIdent):
        return a.name == b.name
    if isinstance(a, JSLiteral) and isinstance(b, JSLiteral):
        return a.kind == b.kind and a.value == b.value
    if isinstance(a, JSMemberExpr) and isinstance(b, JSMemberExpr):
        return (
            a.computed == b.computed
            and a.prop == b.prop
            and _expr_eq_structural(a.obj, b.obj)
            and (
                (a.index_expr is None and b.index_expr is None)
                or (
                    a.index_expr is not None
                    and b.index_expr is not None
                    and _expr_eq_structural(a.index_expr, b.index_expr)
                )
            )
        )
    if isinstance(a, JSBinaryExpr) and isinstance(b, JSBinaryExpr):
        return a.op == b.op and _expr_eq_structural(a.left, b.left) and _expr_eq_structural(a.right, b.right)
    return False


def _try_match_collection_plan_update(
    target_state: str,
    s_type: IRType,
    arg0: JSExpr,
    cur_plan: CollectionPlan,
    state_env: HandlerStateEnv,
    cur_locals: dict[str, tuple[IRExpr, IRType]],
    js_env: JSLoweringEnv,
    span: SourceSpan,
    *,
    setter_name: str,
) -> tuple[CollectionPlan | None, bool]:
    """Try to lower a React list-state setter call to a CollectionPlan."""
    elem_t = s_type.element_type or IRType.unknown()
    if elem_t.kind == "unknown":
        js_env.diag(
            "warning",
            f"cannot lower collection update on untyped list state '{target_state}'",
            span,
        )
        return None, True

    is_functional = isinstance(arg0, JSArrowFunc)
    upd_locals = dict(cur_locals)
    sentinel_ref = IRVarRefExpr("state", "__updater_prev_sentinel__")

    if is_functional:
        assert isinstance(arg0, JSArrowFunc)
        base_name = arg0.params[0] if arg0.params else None
        if not base_name:
            js_env.diag(
                "warning",
                f"functional updater for '{target_state}' must accept the previous array parameter",
                span,
            )
            return None, True
        decls, ret_expr = _extract_single_return_expr(arg0)
        if ret_expr is None:
            js_env.diag(
                "warning",
                f"unsupported control flow inside functional collection updater for '{target_state}'",
                span,
            )
            return None, True
        upd_locals[base_name] = (sentinel_ref, s_type)
        for d in decls:
            if isinstance(d, JSVarDecl) and d.init is not None:
                ve, vt = _eval_js_with_env(d.init, state_env, upd_locals, js_env)
                if contains_unsupported(ve):
                    return None, True
                _record_snapshot_reads(ve, state_env)
                upd_locals[d.name] = (ve, vt)
            elif isinstance(d, JSDestructVarDecl):
                se, st = _eval_js_with_env(d.init, state_env, upd_locals, js_env)
                if contains_unsupported(se):
                    return None, True
                _record_snapshot_reads(se, state_env)
                bs, ok = bind_destructuring_pattern(
                    d.pattern, se, st, js_env.struct_registry, js_env.diag, d.span
                )
                if not ok:
                    return None, True
                for b_nm, b_ir, b_t, _, _ in bs:
                    upd_locals[b_nm] = (b_ir, b_t)
        base_plan = cur_plan
        target_ident = base_name
    else:
        ret_expr = arg0
        # Non-functional replacement discards any earlier queued ops on target_state!
        base_plan = CollectionPlan(base="snapshot", ops=())
        target_ident = target_state

    # 1. Fresh empty array `[]` -> always safe (creates a brand-new Slint model).
    if isinstance(ret_expr, JSArrayLiteral) and not ret_expr.elements:
        return CollectionPlan(base="empty", ops=()), True

    # 2. Fresh literal array `[a, b]` with NO spread of existing runtime model -> always safe.
    if isinstance(ret_expr, JSArrayLiteral) and not any(
        isinstance(el, JSSpreadElement) for el in ret_expr.elements
    ):
        items_ir: list[IRExpr] = []
        for el in ret_expr.elements:
            e_ir, e_t = _eval_js_with_env(el, state_env, upd_locals, js_env, expected_type=elem_t)
            if contains_unsupported(e_ir):
                return None, True
            if not types_compatible(e_t, elem_t):
                js_env.diag(
                    "warning",
                    f"array element type '{e_t.kind}' is incompatible with expected '{elem_t.kind}'",
                    getattr(el, "span", span),
                )
                return None, True
            _record_snapshot_reads(e_ir, state_env)
            items_ir.append(e_ir)
        return (
            CollectionPlan(base="literal", ops=(), literal=IRListLiteralExpr(items_ir, elem_t)),
            True,
        )

    # All remaining idioms lower to in-place native model mutations -> REQUIRE exclusive ownership!
    if state_env.ownership is None or not state_env.ownership.is_owned(target_state):
        reason = (
            state_env.ownership.reason_for(target_state)
            if state_env.ownership is not None
            else f"collection state '{target_state}' ownership could not be verified"
        )
        js_env.diag(
            "warning",
            f"refusing to lower immutable update in '{setter_name}()' to native mutation: {reason}",
            span,
        )
        return None, True

    def _require_no_raw_self(ir_e: IRExpr) -> bool:
        if isinstance(ir_e, IRVarRefExpr) and ir_e.scope == "state" and ir_e.name == target_state and not ir_e.field_path:
            js_env.diag(
                "warning",
                f"cannot capture or embed raw collection handle '{target_state}' inside an in-place update (Slint model handles are not independent snapshots)",
                span,
            )
            return False
        return True

    def _lower_elem(el_expr: JSExpr, local_map: dict[str, tuple[IRExpr, IRType]]) -> IRExpr | None:
        e_ir, e_t = _eval_js_with_env(el_expr, state_env, local_map, js_env, expected_type=elem_t)
        if contains_unsupported(e_ir):
            return None
        if not types_compatible(e_t, elem_t):
            js_env.diag(
                "warning",
                f"array element type '{e_t.kind}' is incompatible with expected '{elem_t.kind}'",
                getattr(el_expr, "span", span),
            )
            return None
        if not _require_no_raw_self(e_ir):
            return None
        _record_snapshot_reads(e_ir, state_env)
        return e_ir

    def _lower_idx(idx_expr: JSExpr, local_map: dict[str, tuple[IRExpr, IRType]]) -> tuple[IRExpr, bool] | None:
        i_ir, i_t = _eval_js_with_env(idx_expr, state_env, local_map, js_env)
        if contains_unsupported(i_ir) or i_t.kind not in ("int", "float"):
            js_env.diag("warning", "collection update index must be a numeric expression", getattr(idx_expr, "span", span))
            return None
        if isinstance(i_ir, IRLiteralExpr) and isinstance(i_ir.value, (int, float)):
            if isinstance(i_ir.value, float) and not i_ir.value.is_integer():
                js_env.diag(
                    "warning",
                    "fractional array index is not supported in React collection updates",
                    getattr(idx_expr, "span", span),
                )
                return None
            if i_ir.value < 0:
                js_env.diag("warning", "negative array index is not supported in React collection updates", getattr(idx_expr, "span", span))
                return None
            if isinstance(i_ir.value, float):
                i_ir = IRLiteralExpr(int(i_ir.value), IRType.int())
                i_t = IRType.int()
        _record_snapshot_reads(i_ir, state_env)
        return i_ir, (i_t.kind == "float")

    # 3. Array spread idioms: append/prepend and slice remove/replace/insert.
    if isinstance(ret_expr, JSArrayLiteral):
        spread_indices = [i for i, el in enumerate(ret_expr.elements) if isinstance(el, JSSpreadElement)]
        if len(spread_indices) == 1:
            sp_i = spread_indices[0]
            sp_el = ret_expr.elements[sp_i]
            assert isinstance(sp_el, JSSpreadElement)
            if isinstance(sp_el.argument, JSIdent) and sp_el.argument.name == target_ident:
                before_ir: list[IRExpr] = []
                after_ir: list[IRExpr] = []
                for el in ret_expr.elements[:sp_i]:
                    ev = _lower_elem(el, upd_locals)
                    if ev is None:
                        return None, True
                    before_ir.append(ev)
                for el in ret_expr.elements[sp_i + 1 :]:
                    ev = _lower_elem(el, upd_locals)
                    if ev is None:
                        return None, True
                    after_ir.append(ev)
                new_ops = list(base_plan.ops)
                if before_ir and after_ir:
                    new_ops.append(ColPrependAppendOp(before_ir, after_ir, span))
                elif before_ir:
                    new_ops.append(ColPrependOp(before_ir, span))
                elif after_ir:
                    new_ops.append(ColAppendOp(after_ir, span))
                return CollectionPlan(base=base_plan.base, ops=tuple(new_ops), literal=base_plan.literal), True

        if len(spread_indices) == 2 and spread_indices[0] == 0 and spread_indices[1] == len(ret_expr.elements) - 1:
            sp0 = ret_expr.elements[0]
            sp1 = ret_expr.elements[-1]
            assert isinstance(sp0, JSSpreadElement) and isinstance(sp1, JSSpreadElement)
            sl0 = _is_slice_call_on(sp0.argument, target_ident)
            sl1 = _is_slice_call_on(sp1.argument, target_ident)
            if sl0 is not None and sl1 is not None and _is_zero_js_lit(sl0[0]) and sl0[1] is not None and sl1[1] is None:
                idx_expr = sl0[1]
                second_start = sl1[0]
                is_remove_or_replace = (
                    isinstance(second_start, JSBinaryExpr)
                    and second_start.op == "+"
                    and (
                        (
                            isinstance(second_start.right, JSLiteral)
                            and second_start.right.kind == "int"
                            and second_start.right.value == 1
                            and _expr_eq_structural(second_start.left, idx_expr)
                        )
                        or (
                            isinstance(second_start.left, JSLiteral)
                            and second_start.left.kind == "int"
                            and second_start.left.value == 1
                            and _expr_eq_structural(second_start.right, idx_expr)
                        )
                    )
                )
                is_insert = _expr_eq_structural(second_start, idx_expr)
                mid = ret_expr.elements[1:-1]
                if is_remove_or_replace or is_insert:
                    idx_res = _lower_idx(idx_expr, upd_locals)
                    if idx_res is None:
                        return None, True
                    idx_ir, idx_is_float = idx_res
                    mid_ir: list[IRExpr] = []
                    for el in mid:
                        if isinstance(el, JSSpreadElement):
                            js_env.diag("warning", "spread inside slice replacement is not supported", span)
                            return None, True
                        ev = _lower_elem(el, upd_locals)
                        if ev is None:
                            return None, True
                        mid_ir.append(ev)
                    new_ops = list(base_plan.ops)
                    if is_remove_or_replace and not mid_ir:
                        new_ops.append(ColRemoveAtOp(idx_ir, is_float_index=idx_is_float, span=span))
                    elif is_remove_or_replace and len(mid_ir) == 1:
                        new_ops.append(ColReplaceAtOp(idx_ir, mid_ir[0], is_float_index=idx_is_float, span=span))
                    elif is_insert and mid_ir:
                        new_ops.append(ColInsertAtOp(idx_ir, mid_ir, is_float_index=idx_is_float, span=span))
                    else:
                        new_ops.append(ColRemoveAtOp(idx_ir, is_float_index=idx_is_float, span=span))
                        new_ops.append(ColInsertAtOp(idx_ir, mid_ir, is_float_index=idx_is_float, span=span))
                    return CollectionPlan(base=base_plan.base, ops=tuple(new_ops), literal=base_plan.literal), True

        js_env.diag(
            "warning",
            f"unsupported array spread pattern in '{setter_name}()' (supported: append/prepend and slice-based single-index remove/replace/insert)",
            span,
        )
        return None, True

    # 4. `base.concat(item1, ...)` -> append items.
    if (
        isinstance(ret_expr, JSCallExpr)
        and isinstance(ret_expr.callee, JSMemberExpr)
        and not ret_expr.callee.computed
        and ret_expr.callee.prop == "concat"
        and isinstance(ret_expr.callee.obj, JSIdent)
        and ret_expr.callee.obj.name == target_ident
    ):
        app_items: list[IRExpr] = []
        for a in ret_expr.args:
            if isinstance(a, JSArrayLiteral) and not any(isinstance(el, JSSpreadElement) for el in a.elements):
                for el in a.elements:
                    ev = _lower_elem(el, upd_locals)
                    if ev is None:
                        return None, True
                    app_items.append(ev)
            else:
                ev = _lower_elem(a, upd_locals)
                if ev is None:
                    return None, True
                app_items.append(ev)
        new_ops = list(base_plan.ops)
        if app_items:
            new_ops.append(ColAppendOp(app_items, span))
        return CollectionPlan(base=base_plan.base, ops=tuple(new_ops), literal=base_plan.literal), True

    # 5. `base.filter((_, i) => i !== idx)` -> single-index removal ONLY.
    if (
        isinstance(ret_expr, JSCallExpr)
        and isinstance(ret_expr.callee, JSMemberExpr)
        and not ret_expr.callee.computed
        and ret_expr.callee.prop == "filter"
        and isinstance(ret_expr.callee.obj, JSIdent)
        and ret_expr.callee.obj.name == target_ident
        and ret_expr.args
        and isinstance(ret_expr.args[0], JSArrowFunc)
    ):
        cb = ret_expr.args[0]
        if len(cb.params) >= 2:
            idx_p = cb.params[1]
            _, cb_ret = _extract_single_return_expr(cb)
            if cb_ret is not None:
                rem_idx_expr = _match_index_cmp_rhs(cb_ret, idx_p, want_eq=False)
                if rem_idx_expr is not None:
                    idx_res = _lower_idx(rem_idx_expr, upd_locals)
                    if idx_res is None:
                        return None, True
                    idx_ir, idx_is_float = idx_res
                    new_ops = list(base_plan.ops) + [ColRemoveAtOp(idx_ir, is_float_index=idx_is_float, span=span)]
                    return CollectionPlan(base=base_plan.base, ops=tuple(new_ops), literal=base_plan.literal), True
        js_env.diag(
            "warning",
            "arbitrary runtime '.filter()' predicate in state update is not supported in native Slint; use single-index removal '(_, i) => i !== idx' or filtered JSX rendering",
            span,
        )
        return None, True

    # 6. `base.map((item, i) => i === idx ? upd : item)` -> single-index field update / replace ONLY.
    if (
        isinstance(ret_expr, JSCallExpr)
        and isinstance(ret_expr.callee, JSMemberExpr)
        and not ret_expr.callee.computed
        and ret_expr.callee.prop == "map"
        and isinstance(ret_expr.callee.obj, JSIdent)
        and ret_expr.callee.obj.name == target_ident
        and ret_expr.args
        and isinstance(ret_expr.args[0], JSArrowFunc)
    ):
        cb = ret_expr.args[0]
        if len(cb.params) >= 2:
            item_p = cb.params[0]
            idx_p = cb.params[1]
            match_idx_expr: JSExpr | None = None
            upd_expr: JSExpr | None = None
            if not isinstance(cb.body, list) and isinstance(cb.body, JSTernaryExpr):
                eq_rhs = _match_index_cmp_rhs(cb.body.test, idx_p, want_eq=True)
                neq_rhs = _match_index_cmp_rhs(cb.body.test, idx_p, want_eq=False)
                if (
                    eq_rhs is not None
                    and isinstance(cb.body.alternate, JSIdent)
                    and cb.body.alternate.name == item_p
                ):
                    match_idx_expr = eq_rhs
                    upd_expr = cb.body.consequent
                elif (
                    neq_rhs is not None
                    and isinstance(cb.body.consequent, JSIdent)
                    and cb.body.consequent.name == item_p
                ):
                    match_idx_expr = neq_rhs
                    upd_expr = cb.body.alternate
            elif isinstance(cb.body, list) and len(cb.body) == 2:
                st0, st1 = cb.body[0], cb.body[1]
                if (
                    isinstance(st0, JSIfStmt)
                    and not st0.alternate
                    and len(st0.consequent) == 1
                    and isinstance(st0.consequent[0], JSReturnStmt)
                    and st0.consequent[0].value is not None
                    and isinstance(st1, JSReturnStmt)
                    and isinstance(st1.value, JSIdent)
                    and st1.value.name == item_p
                ):
                    eq_rhs = _match_index_cmp_rhs(st0.test, idx_p, want_eq=True)
                    if eq_rhs is not None:
                        match_idx_expr = eq_rhs
                        upd_expr = st0.consequent[0].value

            if match_idx_expr is not None and upd_expr is not None:
                idx_res = _lower_idx(match_idx_expr, upd_locals)
                if idx_res is None:
                    return None, True
                idx_ir, idx_is_float = idx_res
                item_local_name = state_env.next_local(f"__cur_{item_p}")
                item_local_ref = IRVarRefExpr("local", item_local_name)
                m_locals = dict(upd_locals)
                cb_pats = dict(cb.param_patterns) if cb.param_patterns else {}
                if 0 in cb_pats:
                    bs, ok = bind_destructuring_pattern(
                        cb_pats[0], item_local_ref, elem_t, js_env.struct_registry, js_env.diag, cb.span
                    )
                    if not ok:
                        return None, True
                    for b_nm, b_ir, b_t, _, _ in bs:
                        m_locals[b_nm] = (b_ir, b_t)
                else:
                    m_locals[item_p] = (item_local_ref, elem_t)

                if (
                    isinstance(upd_expr, JSObjectLiteral)
                    and elem_t.kind == "struct"
                    and elem_t.struct_name
                    and js_env.struct_registry is not None
                    and upd_expr.entries
                    and upd_expr.entries[0][0] is None
                    and isinstance(upd_expr.entries[0][1], JSSpreadElement)
                    and isinstance(upd_expr.entries[0][1].argument, JSIdent)
                    and upd_expr.entries[0][1].argument.name == item_p
                    and all(k is not None for k, _ in upd_expr.entries[1:])
                ):
                    st_def = js_env.struct_registry.get(elem_t.struct_name)
                    if st_def is not None:
                        fld_map = {f.name: f.field_type for f in st_def.fields}
                        seen_fields: dict[str, IRExpr] = {}
                        for fk, fv in upd_expr.entries[1:]:
                            assert fk is not None
                            if fk not in fld_map:
                                js_env.diag(
                                    "warning",
                                    f"unknown property '{fk}' in update for struct '{st_def.name}'",
                                    getattr(fv, "span", span),
                                )
                                return None, True
                            fe, ft = _eval_js_with_env(fv, state_env, m_locals, js_env, expected_type=fld_map[fk])
                            if contains_unsupported(fe):
                                return None, True
                            if not types_compatible(ft, fld_map[fk]):
                                js_env.diag(
                                    "warning",
                                    f"field '{fk}' type '{ft.kind}' is incompatible with '{fld_map[fk].kind}' on struct '{st_def.name}'",
                                    getattr(fv, "span", span),
                                )
                                return None, True
                            _record_snapshot_reads(fe, state_env)
                            seen_fields[fk] = fe
                        new_ops = list(base_plan.ops) + [
                            ColUpdateFieldsAtOp(idx_ir, list(seen_fields.items()), item_local_name, elem_t, is_float_index=idx_is_float, span=span)
                        ]
                        return CollectionPlan(base=base_plan.base, ops=tuple(new_ops), literal=base_plan.literal), True

                new_item_ir = _lower_elem(upd_expr, m_locals)
                if new_item_ir is None:
                    return None, True
                new_ops = list(base_plan.ops) + [
                    ColReplaceAtOp(idx_ir, new_item_ir, item_param=item_local_name, elem_type=elem_t, is_float_index=idx_is_float, span=span)
                ]
                return CollectionPlan(base=base_plan.base, ops=tuple(new_ops), literal=base_plan.literal), True

        js_env.diag(
            "warning",
            "arbitrary runtime '.map()' transform in state update is not supported in native Slint; use single-index update '(item, i) => i === idx ? next : item'",
            span,
        )
        return None, True

    return None, False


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
    pending_cols: dict[str, CollectionPlan] | None = None,
) -> tuple[dict[str, IRExpr], list[IRAction], dict[str, tuple[IRExpr, IRType]], IRExpr | None, dict[str, CollectionPlan]]:
    """Lower handler statements returning (pending, effects, outer_locals, exit_cond, pending_cols).

    `exit_cond`:
      - None: never returns on any path
      - IRLiteralExpr(True, bool): unconditionally returns on all paths
      - other IRExpr: returns when condition holds (partial early return)
    """
    stmts = normalize_handler_statements(stmts)
    cur_pending = dict(pending)
    cur_cols = dict(pending_cols) if pending_cols is not None else {}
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
            return cur_pending, cur_effects, _export_outer_locals(), IRLiteralExpr(True, IRType.bool()), cur_cols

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

            then_pend, then_eff, then_locals, then_exit, then_cols = _lower_stmts(
                st.consequent, state_env, cur_locals, cur_helpers, js_env, cur_pending, [], cur_cols
            )
            else_pend, else_eff, else_locals, else_exit, else_cols = _lower_stmts(
                st.alternate, state_env, cur_locals, cur_helpers, js_env, cur_pending, [], cur_cols
            )
            rest = stmts[idx:]

            # Both branches unconditionally return: trailing statements are unreachable.
            if _is_bool_lit(then_exit, True) and _is_bool_lit(else_exit, True):
                merged_pend = _merge_pending_maps(state_env.state_order, cond_e, then_pend, else_pend)
                merged_cols = _merge_pending_cols(state_env.state_order, cond_e, then_cols, else_cols)
                merged_locals = _merge_outer_locals(outer_local_keys, cur_locals, cond_e, then_locals, else_locals)
                if then_eff or else_eff:
                    cur_effects.append(IRIfAction(cond_e, then_eff, else_eff))
                return (
                    merged_pend,
                    cur_effects,
                    {k: v for k, v in merged_locals.items() if k in outer_local_keys and k not in block_declared},
                    IRLiteralExpr(True, IRType.bool()),
                    merged_cols,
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
                    else_pend, else_eff, else_after_locals, else_after_exit, else_cols = _lower_stmts(
                        rest, state_env, else_run_locals, cur_helpers, js_env, else_pend, else_eff, else_cols
                    )
                    else_locals = else_after_locals
                merged_pend = _merge_pending_maps(state_env.state_order, cond_e, then_pend, else_pend)
                merged_cols = _merge_pending_cols(state_env.state_order, cond_e, then_cols, else_cols)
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
                    merged_cols,
                )

            # `else` unconditionally returns, `then` always falls through.
            if _is_bool_lit(else_exit, True) and then_exit is None:
                then_after_exit: IRExpr | None = None
                if rest:
                    then_run_locals = dict(cur_locals)
                    for k in cur_locals:
                        if k in then_locals:
                            then_run_locals[k] = then_locals[k]
                    then_pend, then_eff, then_after_locals, then_after_exit, then_cols = _lower_stmts(
                        rest, state_env, then_run_locals, cur_helpers, js_env, then_pend, then_eff, then_cols
                    )
                    then_locals = then_after_locals
                merged_pend = _merge_pending_maps(state_env.state_order, cond_e, then_pend, else_pend)
                merged_cols = _merge_pending_cols(state_env.state_order, cond_e, then_cols, else_cols)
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
                    merged_cols,
                )

            # Merge branch results (always preserving identical updates on both branches!).
            cur_pending = _merge_pending_maps(state_env.state_order, cond_e, then_pend, else_pend)
            cur_cols = _merge_pending_cols(state_env.state_order, cond_e, then_cols, else_cols)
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
                    after_pend, after_eff, after_locals, rest_exit, after_cols = _lower_stmts(
                        rest, state_env, cur_locals, cur_helpers, js_env, cur_pending, [], cur_cols
                    )
                    cur_pending = _merge_pending_maps(
                        state_env.state_order, combined_exit, cur_pending, after_pend
                    )
                    cur_cols = _merge_pending_cols(
                        state_env.state_order, combined_exit, cur_cols, after_cols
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
                    return cur_pending, cur_effects, _export_outer_locals(), final_exit, cur_cols
                return cur_pending, cur_effects, _export_outer_locals(), combined_exit, cur_cols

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
                        if helper.param_defaults or helper.variadic:
                            js_env.diag("warning", f"effect helper '{callee_name}()' has unsupported default or rest parameters", expr.span)
                            cur_effects.append(IRUnsupportedAction(callee_name, "unsupported effect-helper parameters", reported=True))
                            continue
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
                            cur_pending, cur_effects, _, _, cur_cols = _lower_stmts(
                                h_body, state_env, h_locals, scoped.captured_helpers, js_env, cur_pending, cur_effects, cur_cols
                            )
                        finally:
                            state_env.call_stack.discard(callee_name)
                            state_env.event_param_names = prev_ev
                        continue

                    # Rust-owned useReducer dispatch call (unless shadowed by local var).
                    if callee_name in state_env.reducers and callee_name not in cur_locals:
                        r_bind = state_env.reducers[callee_name]
                        target_state = r_bind.state_name
                        s_type = state_env.state_types[target_state]
                        if len(expr.args) != 1:
                            js_env.diag(
                                "warning",
                                f"useReducer dispatch '{callee_name}' must be called directly with one action",
                                expr.span,
                            )
                            state_env.tainted_states.add(target_state)
                            cur_effects.append(
                                IRUnsupportedAction(f"{callee_name}(...)", "invalid dispatch arity", reported=True)
                            )
                            continue
                        if js_env.pure_functions is None:
                            state_env.tainted_states.add(target_state)
                            continue
                        prev_locals = dict(js_env.local_exprs)
                        prev_ev = js_env.active_event_param
                        prev_render = js_env.render_bindings
                        try:
                            js_env.render_bindings = {
                                **{name: (ref, state_env.state_types[name]) for name, ref in state_env.snapshot.items()},
                                **state_env.prop_bindings,
                                **state_env.derived_bindings,
                            }
                            js_env.local_exprs = dict(cur_locals)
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
                            closure_frame = (
                                js_env.pure_functions._render_frame(js_env) if r_bind.is_local else None
                            )
                            next_ir, next_t = js_env.pure_functions.call_reducer(
                                r_bind.reducer_name,
                                r_bind.fn,
                                r_bind.owner_file,
                                cur_pending[target_state],
                                s_type,
                                expr.args[0],
                                js_env,
                                expr.span,
                                closure=closure_frame,
                                expected=s_type,
                            )
                        finally:
                            js_env.local_exprs = prev_locals
                            js_env.active_event_param = prev_ev
                            js_env.render_bindings = prev_render
                        if contains_unsupported(next_ir):
                            state_env.tainted_states.add(target_state)
                            cur_effects.append(
                                IRUnsupportedAction(f"{callee_name}(...)", "unsupported reducer dispatch", reported=True)
                            )
                        else:
                            converted = coerce_value(next_ir, next_t, s_type, js_env.struct_registry)
                            if converted is None:
                                js_env.diag(
                                    "warning",
                                    f"reducer '{r_bind.reducer_name}' returned incompatible type '{next_t}' for state '{target_state}' ('{s_type}')",
                                    expr.span,
                                )
                                state_env.tainted_states.add(target_state)
                                cur_effects.append(
                                    IRUnsupportedAction(f"{callee_name}(...)", "incompatible reducer return type", reported=True)
                                )
                            else:
                                cur_pending[target_state] = converted
                                state_env.last_summary.written_states.add(target_state)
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
                        if s_type.kind == "list":
                            cur_plan = cur_cols.get(target_state, CollectionPlan())
                            new_plan, handled = _try_match_collection_plan_update(
                                target_state,
                                s_type,
                                arg0,
                                cur_plan,
                                state_env,
                                cur_locals,
                                js_env,
                                expr.span,
                                setter_name=callee_name,
                            )
                            if handled:
                                if new_plan is not None:
                                    cur_cols[target_state] = new_plan
                                    state_env.last_summary.written_states.add(target_state)
                                else:
                                    state_env.tainted_states.add(target_state)
                                    state_env.tainted_collection_states.add(target_state)
                                    cur_effects.append(
                                        IRUnsupportedAction(
                                            f"{callee_name}(...)",
                                            "unsupported collection state update",
                                            reported=True,
                                        )
                                    )
                                continue
                        if isinstance(arg0, JSArrowFunc):
                            state_env.functional_updates.add(target_state)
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
                                upd_e, upd_t = upd
                                converted = coerce_value(upd_e, upd_t, s_type, js_env.struct_registry)
                                if converted is None:
                                    js_env.diag(
                                        "warning",
                                        f"functional updater result type '{upd_t.kind}' is incompatible with state '{target_state}' ('{s_type.kind}')",
                                        expr.span,
                                    )
                                    state_env.tainted_states.add(target_state)
                                    cur_effects.append(
                                        IRUnsupportedAction(
                                            f"{callee_name}(...)",
                                            "incompatible updater return type",
                                            reported=True,
                                        )
                                    )
                                else:
                                    cur_pending[target_state] = converted
                                    state_env.last_summary.written_states.add(target_state)
                            else:
                                state_env.tainted_states.add(target_state)
                                cur_effects.append(
                                    IRUnsupportedAction(
                                        f"{callee_name}(...)",
                                        "unsupported functional updater",
                                        reported=True,
                                    )
                                )
                        else:
                            val_e, val_t = _eval_js_with_env(
                                arg0, state_env, cur_locals, js_env, expected_type=s_type
                            )
                            if contains_unsupported(val_e):
                                state_env.tainted_states.add(target_state)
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
                            elif (converted := coerce_value(val_e, val_t, s_type, js_env.struct_registry)) is None:
                                state_env.tainted_states.add(target_state)
                                js_env.diag(
                                    "warning",
                                    f"value of type '{val_t.kind}' is incompatible with state '{target_state}' ('{s_type.kind}')",
                                    expr.span,
                                )
                                cur_effects.append(
                                    IRUnsupportedAction(
                                        f"{callee_name}(...)",
                                        "incompatible state update type",
                                        reported=True,
                                    )
                                )
                            else:
                                _record_snapshot_reads(val_e, state_env)
                                cur_pending[target_state] = converted
                                state_env.last_summary.written_states.add(target_state)
                        continue

                    cb_name = state_env.callback_aliases.get(callee_name)
                    if cb_name is not None and callee_name not in cur_locals:
                        cur_effects.append(_lower_callback_call(expr, cb_name, state_env, cur_locals, js_env))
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
                        if helper.param_defaults or helper.variadic:
                            js_env.diag("warning", f"effect helper '{callee_name}()' has unsupported default or rest parameters", expr.span)
                            cur_effects.append(IRUnsupportedAction(callee_name, "unsupported effect-helper parameters", reported=True))
                            continue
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
                            cur_pending, cur_effects, _, _, cur_cols = _lower_stmts(
                                h_body, state_env, h_locals, scoped.captured_helpers, js_env, cur_pending, cur_effects, cur_cols
                            )
                        finally:
                            state_env.call_stack.discard(callee_name)
                            state_env.event_param_names = prev_ev
                        continue

                # props.onSomething(...) callback invocation.
                if (
                    state_env.props_object_name
                    and isinstance(expr.callee, JSMemberExpr)
                    and isinstance(expr.callee.obj, JSIdent)
                    and expr.callee.obj.name == state_env.props_object_name
                    and (key := static_member_key(expr.callee)) in state_env.callback_names
                ):
                    cur_effects.append(_lower_callback_call(expr, key, state_env, cur_locals, js_env))
                    continue

                if (
                    js_env.pure_functions is not None
                    and not (isinstance(expr.callee, JSIdent) and expr.callee.name in cur_locals)
                    and js_env.pure_functions.lookup(expr.callee, js_env) is not None
                ):
                    val, t = _eval_js_with_env(expr, state_env, cur_locals, js_env)
                    if contains_unsupported(val):
                        cur_effects.append(IRUnsupportedAction("call", "unsupported pure function call", reported=True))
                    elif js_env.struct_registry is not None and js_env.struct_registry.is_resolved(t):
                        _record_snapshot_reads(val, state_env)
                        cur_effects.append(IRLetAction(state_env.next_local("unused_result"), t, val))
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

    return cur_pending, cur_effects, _export_outer_locals(), None, cur_cols


def _lower_callback_call(
    expr: JSCallExpr, name: str, state_env: HandlerStateEnv,
    local_exprs: dict[str, tuple[IRExpr, IRType]], js_env: JSLoweringEnv,
) -> IRAction:
    def unsupported(message: str) -> IRUnsupportedAction:
        js_env.diag("warning", message, expr.span)
        return IRUnsupportedAction(f"{name}(...)", message, reported=True)

    params = state_env.callback_types.get(name)
    if params is None:
        return unsupported(f"cannot invoke callback '{name}' with unresolved signature")
    if len(expr.args) > len(params) or any("undefined" not in t.absence for t in params[len(expr.args):]):
        return unsupported(f"callback '{name}' expects {len(params)} arguments, got {len(expr.args)}")
    args = []
    for i, t in enumerate(params):
        arg = expr.args[i] if i < len(expr.args) else JSLiteral(None, "undefined", expr.span)
        val, actual = _eval_js_with_env(arg, state_env, local_exprs, js_env, expected_type=t)
        coerced = coerce_value(val, actual, t, js_env.struct_registry)
        if coerced is None or contains_unsupported(val):
            return unsupported(f"incompatible or unresolved argument {i + 1} passed to callback '{name}'")
        _record_snapshot_reads(coerced, state_env)
        args.append(coerced)
    emission = IREmitCallbackAction(name, args)
    presence = state_env.optional_callback_props.get(name)
    if expr.optional and presence is not None:
        return IRIfAction(IRVarRefExpr("prop", presence), [emission], [])
    return emission


def _flush_pending_states(
    state_env: HandlerStateEnv,
    final_pending: dict[str, IRExpr],
    effects: list[IRAction],
    final_cols: dict[str, CollectionPlan] | None = None,
    struct_registry: Any = None,
) -> list[IRAction]:
    """Emit side effects (observing render-time snapshot) + ordered scalar & collection updates.

    - Snapshots child `in` props into private scratch states before the first parent
      callback when referenced by subsequent callbacks or post-callback state writes.
    - Hoists render-time scalar reads of mutated collection states into `let` locals
      BEFORE emitting any mutation on that collection.
    - Uses reverse-dependency topological order for acyclic mixed scalar/collection updates.
    - Allocates private scratch snapshot states when cyclic cross-state dependencies exist.
    """
    final_effects = list(effects)
    col_map = dict(final_cols) if final_cols is not None else {}
    dirty_scalars = (
        []
        if state_env.tainted_collection_states
        else [
            s
            for s in state_env.state_order
            if s not in state_env.tainted_states
            and (
                state_env.state_types.get(s, IRType.unknown()).kind != "list"
                or s in state_env.reducer_states
            )
            and not _ir_expr_equal(final_pending[s], state_env.snapshot[s])
        ]
    )
    dirty_cols = [
        s
        for s in state_env.state_order
        if s not in state_env.tainted_states
        and state_env.state_types.get(s, IRType.unknown()).kind == "list"
        and s not in state_env.reducer_states
        and not col_map.get(s, CollectionPlan()).is_noop
    ]
    dirty = [s for s in state_env.state_order if s in dirty_scalars or s in dirty_cols]
    dirty_col_set = set(dirty_cols)
    pending_mut = dict(final_pending)
    col_mut = {s: col_map[s] for s in dirty_cols}
    prop_snap_prefix: list[IRAction] = []

    if _actions_have_callback(final_effects):
        props_needed: set[str] = set()
        _collect_props_in_actions(final_effects, props_needed, seen_cb=False)
        for s in dirty_scalars:
            _collect_prop_refs(pending_mut[s], props_needed)
        for s in dirty_cols:
            _plan_collect_prop_refs(col_mut[s], props_needed)
        snap_map: dict[str, IRExpr] = {}
        for p_nm in sorted(props_needed):
            binding = state_env.snapshot_props.get(p_nm)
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
            for s in dirty_scalars:
                for p_nm, s_ref in snap_map.items():
                    pending_mut[s] = _substitute_prop_ref(pending_mut[s], p_nm, s_ref)
            for s in dirty_cols:
                for p_nm, s_ref in snap_map.items():
                    col_mut[s] = _plan_map_exprs(col_mut[s], lambda e, _p=p_nm, _r=s_ref: _substitute_prop_ref(e, _p, _r))

    actions: list[IRAction] = [*prop_snap_prefix, *final_effects]
    if not dirty:
        return actions

    # Hoist render-time scalar reads of each dirty collection (e.g. `tasks.length`, `tasks[0].title`)
    # into `let` locals emitted BEFORE any mutation of that collection!
    col_snap_prefix: list[IRAction] = []
    col_snap_counter = [0]
    for c_name in dirty_cols:
        c_t = state_env.state_types[c_name]
        elem_t = c_t.element_type or IRType.unknown()
        snap_cache: dict[str, IRVarRefExpr] = {}
        col_mut[c_name] = _plan_map_exprs(
            col_mut[c_name],
            lambda e, _cn=c_name, _et=elem_t, _sc=snap_cache: _hoist_self_snapshot_reads(
                e, _cn, _et, struct_registry, col_snap_prefix, _sc, col_snap_counter
            ),
        )

    dirty_set = set(dirty)
    deps: dict[str, set[str]] = {}
    for s in dirty:
        refs: set[str] = set()
        if s in dirty_col_set:
            _plan_collect_state_refs(col_mut[s], refs)
        else:
            _collect_state_refs(pending_mut[s], refs)
        deps[s] = (refs & dirty_set) - {s}

    emitted: list[str] = []
    remaining = list(dirty)
    scratch_prefix: list[IRAction] = []

    while remaining:
        ready = next(
            (s for s in remaining if all(s not in deps[other] for other in remaining if other != s)),
            None,
        )
        if ready is not None:
            emitted.append(ready)
            remaining.remove(ready)
        else:
            # Break cycle: prefer snapshotting a scalar state first (Slint models cannot be cloned as snapshots).
            victim = next((s for s in remaining if s not in dirty_col_set), remaining[0])
            if victim in dirty_col_set:
                c_t = state_env.state_types[victim]
                elem_t = c_t.element_type or IRType.unknown()
                snap_cache = {}
                for other in remaining:
                    if other != victim:
                        if other in dirty_col_set:
                            col_mut[other] = _plan_map_exprs(
                                col_mut[other],
                                lambda e, _cn=victim, _et=elem_t, _sc=snap_cache: _hoist_self_snapshot_reads(
                                    e, _cn, _et, struct_registry, col_snap_prefix, _sc, col_snap_counter
                                ),
                            )
                        else:
                            pending_mut[other] = _hoist_self_snapshot_reads(
                                pending_mut[other], victim, elem_t, struct_registry, col_snap_prefix, snap_cache, col_snap_counter
                            )
                        deps[other].discard(victim)
                emitted.append(victim)
                remaining.remove(victim)
            else:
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
                        if other in dirty_col_set:
                            col_mut[other] = _plan_map_exprs(
                                col_mut[other],
                                lambda e, _v=victim, _r=snap_ref: _substitute_state_ref(e, _v, _r),
                            )
                        else:
                            pending_mut[other] = _substitute_state_ref(
                                pending_mut[other], victim, snap_ref
                            )
                        deps[other].discard(victim)
                emitted.append(victim)
                remaining.remove(victim)

    actions.extend(col_snap_prefix)
    actions.extend(scratch_prefix)
    emit_counter = [0]
    for s in emitted:
        if s in dirty_col_set:
            c_t = state_env.state_types[s]
            elem_t = c_t.element_type or IRType.unknown()
            actions.extend(_emit_collection_plan(s, elem_t, col_mut[s], emit_counter))
        else:
            actions.append(IRSetStateAction(s, pending_mut[s], functional=s in state_env.functional_updates))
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
    loop_locals: dict[str, tuple[IRExpr, IRType]] | None = None,
    callback_params: tuple[IRType, ...] | None = None,
) -> tuple[list[str], list[IRAction]]:
    """Lower a React event handler (inline arrow/fn or helper reference) into (params, actions)."""
    state_env.init_snapshot()
    state_env.extra_locals = dict(event_param_override or {})
    state_env.event_param_names = set()
    state_env.last_summary.span = getattr(handler_expr, "span", None)

    if isinstance(handler_expr, JSIdent):
        if handler_expr.name in state_env.helpers:
            handler_expr = state_env.helpers[handler_expr.name]
        elif handler_expr.name in state_env.reducers:
            js_env.diag(
                "warning",
                f"useReducer dispatch '{handler_expr.name}' must be called directly with one action",
                handler_expr.span,
            )
            return [], [IRUnsupportedAction(handler_expr.name, "bare dispatch used as event handler", reported=True)]
        elif handler_expr.name in state_env.callback_aliases:
            name = state_env.callback_aliases[handler_expr.name]
            call = JSCallExpr(handler_expr, [], handler_expr.span)
            return [], [_lower_callback_call(call, name, state_env, {}, js_env)]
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

    if handler_expr.param_defaults or handler_expr.variadic:
        js_env.diag("warning", "default and rest parameters in effect handlers are unsupported", handler_expr.span)
        return [], [IRUnsupportedAction("handler", "unsupported effect-handler parameters", reported=True)]

    state_env.event_param_names = set(params) if callback_params is None else set()
    local_exprs: dict[str, tuple[IRExpr, IRType]] = dict(loop_locals or {})
    if event_param_override is None:
        ev_pat_map = dict(handler_expr.param_patterns)
        for p_idx, p in enumerate(params):
            receive_type = callback_params[p_idx] if callback_params is not None else IRType.unknown()
            ref: IRExpr = IRVarRefExpr("event", p)
            if p_idx < len(handler_expr.param_types) and callback_params is not None:
                wanted = handler_expr.param_types[p_idx]
                if js_env.struct_registry is not None and js_env.struct_registry.is_resolved(wanted):
                    coerced = coerce_value(ref, receive_type, wanted, js_env.struct_registry)
                    if coerced is not None:
                        ref, receive_type = coerced, wanted
            if p_idx in ev_pat_map:
                bs, ok = bind_destructuring_pattern(
                    ev_pat_map[p_idx], ref, receive_type, js_env.struct_registry,
                    js_env.diag, handler_expr.span,
                )
                if ok:
                    for b_nm, b_ir, b_t, _, _ in bs:
                        local_exprs[b_nm] = (b_ir, b_t)
            else:
                local_exprs[p] = (ref, receive_type)

    top_helpers = _build_top_scoped_helpers(state_env.helpers)
    final_pending, effects, _, _, final_cols = _lower_stmts(
        stmts, state_env, local_exprs, top_helpers, js_env, state_env.pending, [], state_env.pending_cols
    )
    state_env.last_summary.multi_callback_paths = [
        p for p in _collect_callback_paths(effects) if len(p) >= 2
    ]
    actions = _flush_pending_states(
        state_env,
        final_pending,
        effects,
        final_cols=final_cols,
        struct_registry=js_env.struct_registry,
    )
    return params, snapshot_memo_reads(actions, state_env.memo_types, state_env.next_local)
