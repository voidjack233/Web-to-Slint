from __future__ import annotations

import re
from dataclasses import fields, is_dataclass, replace
from pathlib import Path
from typing import Any, Callable

from ..assets import format_slint_asset_path, is_remote_url, resolve_web_asset
from ..ir import (
    ConversionStrategy,
    Diagnostic,
    IRAction,
    IRBinaryExpr,
    IRCallExpr,
    IRSetStateAction,
    IRCallbackDecl,
    IRCallbackHandler,
    IRChild,
    IRComponent,
    IRComponentInstance,
    IRConditionalNode,
    IRConstDecl,
    IRDerivedDecl,
    IRDocument,
    IRExpr,
    IRFunctionDecl,
    IRHostedEffectDecl,
    IRLiteralExpr,
    IRNode,
    IRPropDecl,
    IRPropertyChange,
    IRReducerDecl,
    IRRepeatNode,
    IRSlotNode,
    IRStateDecl,
    IRStructLiteralExpr,
    IRTemplateExpr,
    IRTernaryExpr,
    IRType,
    IRUnaryExpr,
    IRUnsupportedExpr,
    IRVarRefExpr,
)
from ..ir import IRAssetExpr
from ..javascript.expression_lowerer import (
    JSLoweringEnv,
    contains_unsupported,
    lower_js_condition,
    lower_js_expr,
    to_bool_expr,
)
from ..javascript.function_lowerer import FunctionCompiler, reachable_functions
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
    JSObjectPattern,
    JSReturnStmt,
    JSSpreadElement,
    JSStmt,
    JSTemplateLiteral,
    JSTernaryExpr,
    JSUnaryExpr,
    JSVarDecl,
    SourceSpan,
    static_member_key,
)
from ..javascript.struct_types import (
    StructRegistry,
    coerce_value,
    field_expr,
    has_value,
    bind_destructuring_pattern,
    expr_may_yield_float,
    promote_ir_int_literals_to_float,
    promote_ir_struct_field_literals_to_float,
    rewrite_ir_struct_field_to_float,
)
from ..javascript.type_infer import unify_types
from ..parser import apply_css_to_ir, resolve_dynamic_classes_on_ir
from ..registry import Registry, strategy_for_role
from .collection_analysis import analyze_component_collection_ownership
from .reducer_model import desugar_reducers, resolve_reducer_hook
from .react_ast import (
    ReactAppModel,
    ReactChild,
    ReactComponentDef,
    ReactElementNode,
    ReactExpr,
    ReactExprChild,
    ReactFragmentNode,
    ReactPropParam,
    ReactReducerHook,
    ReactStateHook,
    ReactTextNode,
)
from .effect_model import lower_effects
from .collection_derivation import collection_candidate, lower_collection
from .memo_model import lower_memo, memo_issues, statement_names
from .react_types import ReactTypes, infer_react_types, prop_reference, state_initializer
from .state_model import HandlerBatchSummary, HandlerStateEnv, ReducerBinding, lower_react_event_handler

_UNITLESS_CSS_PROPS = frozenset(
    {
        "opacity",
        "z-index",
        "font-weight",
        "line-height",
        "flex-grow",
        "flex-shrink",
        "order",
        "flex",
    }
)

_REACT_EVENT_MAP = {
    "onClick": "click",
    "onSubmit": "submit",
}

_CAMEL_RE = re.compile(r"([A-Z])")
_HTML_ATTR_MAP = {
    "htmlFor": "for",
    "tabIndex": "tabindex",
    "readOnly": "readonly",
    "autoFocus": "autofocus",
    "maxLength": "maxlength",
    "minLength": "minlength",
    "colSpan": "colspan",
    "rowSpan": "rowspan",
}


def _camel_to_kebab(name: str) -> str:
    if name.startswith("Webkit") or name.startswith("Moz") or name.startswith("ms"):
        name = "-" + name
    return _CAMEL_RE.sub(r"-\1", name).lower()


def _strategy_for_tag(tag: str, registry: Registry) -> tuple[str | None, ConversionStrategy]:
    spec = registry.get_element(tag.lower())
    if spec is None:
        return None, ConversionStrategy.UNKNOWN
    role = spec.get("role")
    return role, strategy_for_role(role)


def _extract_classname_parts(
    expr: ReactExpr,
    eval_expr: Any,
    diag_fn: Any,
) -> tuple[list[str], list[tuple[IRExpr, list[str]]]]:
    """Split a JSX className expression into static base classes and dynamic toggles."""
    if isinstance(expr, JSLiteral) and expr.kind == "string":
        return str(expr.value or "").split(), []
    if isinstance(expr, JSTernaryExpr):
        cond_ir, _ = eval_expr(expr.test, is_condition=True)
        if contains_unsupported(cond_ir):
            diag_fn("warning", "unsupported dynamic className condition", expr.span)
            return [], []
        t_static, t_dyn = _extract_classname_parts(expr.consequent, eval_expr, diag_fn)
        f_static, f_dyn = _extract_classname_parts(expr.alternate, eval_expr, diag_fn)
        dyn: list[tuple[IRExpr, list[str]]] = []
        common = [c for c in t_static if c in f_static]
        t_only = [c for c in t_static if c not in common]
        f_only = [c for c in f_static if c not in common]
        if t_only:
            dyn.append((cond_ir, t_only))
        if f_only:
            dyn.append((IRUnaryExpr("!", cond_ir), f_only))
        for dc, dcls in t_dyn:
            dyn.append((IRBinaryExpr("&&", cond_ir, dc), dcls))
        for dc, dcls in f_dyn:
            dyn.append((IRBinaryExpr("&&", IRUnaryExpr("!", cond_ir), dc), dcls))
        return common, dyn
    if isinstance(expr, JSTemplateLiteral):
        static_cls: list[str] = []
        dyn_cls: list[tuple[IRExpr, list[str]]] = []
        for part in expr.parts:
            if isinstance(part, str):
                static_cls.extend(part.split())
            else:
                ps, pd = _extract_classname_parts(part, eval_expr, diag_fn)
                static_cls.extend(ps)
                dyn_cls.extend(pd)
        return static_cls, dyn_cls
    if isinstance(expr, JSBinaryExpr) and expr.op == "&&":
        cond_ir, _ = eval_expr(expr.left, is_condition=True)
        if not contains_unsupported(cond_ir):
            rs, rd = _extract_classname_parts(expr.right, eval_expr, diag_fn)
            out_dyn: list[tuple[IRExpr, list[str]]] = []
            if rs:
                out_dyn.append((cond_ir, rs))
            for dc, dcls in rd:
                out_dyn.append((IRBinaryExpr("&&", cond_ir, dc), dcls))
            return [], out_dyn
    if isinstance(expr, JSCallExpr) and isinstance(expr.callee, JSMemberExpr) and expr.callee.prop == "join":
        arr = expr.callee.obj
        if isinstance(arr, JSCallExpr) and isinstance(arr.callee, JSMemberExpr) and arr.callee.prop == "filter":
            arr = arr.callee.obj
        if isinstance(arr, JSArrayLiteral):
            static_all: list[str] = []
            dyn_all: list[tuple[IRExpr, list[str]]] = []
            for el in arr.elements:
                es, ed = _extract_classname_parts(el, eval_expr, diag_fn)
                static_all.extend(es)
                dyn_all.extend(ed)
            return static_all, dyn_all
    if isinstance(expr, JSLiteral) and expr.kind in ("null", "undefined", "bool"):
        return [], []
    diag_fn("warning", "unsupported dynamic className expression", getattr(expr, "span", None))
    return [], []


def _format_style_literal(prop_kebab: str, expr: JSExpr) -> str | None:
    if isinstance(expr, JSLiteral):
        if expr.kind == "string":
            return str(expr.value)
        if expr.kind in ("int", "float"):
            num = expr.value
            num_s = str(int(num)) if isinstance(num, int) or float(num).is_integer() else f"{float(num):g}"
            return num_s if prop_kebab in _UNITLESS_CSS_PROPS else f"{num_s}px"
    return None


def _is_direct_setter_handler(
    handler: ReactExpr | None,
    target_state: str,
    setter_to_state: dict[str, str],
) -> tuple[bool, bool]:
    """Return (is_direct_passthrough, has_extra_side_effects) for controlled input detection."""
    if not isinstance(handler, JSArrowFunc):
        return False, True
    stmts = (
        handler.body
        if isinstance(handler.body, list)
        else [JSExprStmt(handler.body, handler.span)]
    )
    ev_param = handler.params[0] if handler.params else None
    matched_set = False
    extra = False
    for st in stmts:
        if not isinstance(st, JSExprStmt) or not isinstance(st.expr, JSCallExpr):
            extra = True
            continue
        call = st.expr
        if (
            isinstance(call.callee, JSIdent)
            and setter_to_state.get(call.callee.name) == target_state
            and len(call.args) == 1
        ):
            a0 = call.args[0]
            if (
                ev_param
                and isinstance(a0, JSMemberExpr)
                and not a0.computed
                and a0.prop in ("value", "checked")
                and isinstance(a0.obj, JSMemberExpr)
                and not a0.obj.computed
                and a0.obj.prop == "target"
                and isinstance(a0.obj.obj, JSIdent)
                and a0.obj.obj.name == ev_param
            ):
                matched_set = True
                continue
            extra = True
        else:
            extra = True
    return matched_set and not extra, extra


def _discover_props(comp: ReactComponentDef) -> ReactComponentDef:
    """Normalize flat props-object reads and destructuring into the component interface."""
    obj_name = comp.props_object_name
    if not obj_name:
        return comp
    params = {p.name: p for p in comp.params}
    local_stmts = []

    def param(name: str, local: str, default, span, *, from_object: bool) -> ReactPropParam:
        callback = comp.callback_type_hints.get(name)
        return ReactPropParam(
            name=name, local_name=local, default_expr=default, type_hint=comp.props_type_hints.get(name),
            callback_param_types=callback[0] if callback else None,
            callback_return_type=callback[1] if callback else None,
            is_children=name == "children", span=span, from_object=from_object,
        )

    for stmt in comp.local_stmts:
        if (
            isinstance(stmt, JSDestructVarDecl) and isinstance(stmt.pattern, JSObjectPattern)
            and isinstance(stmt.init, JSIdent) and stmt.init.name == obj_name
            and stmt.kind == "const" and stmt.pattern.rest_name is None
            and all(entry.nested is None and entry.key not in params for entry in stmt.pattern.entries)
        ):
            for entry in stmt.pattern.entries:
                params[entry.key] = param(entry.key, entry.local_name, entry.default, stmt.span, from_object=False)
        else:
            local_stmts.append(stmt)

    def visit(value) -> None:
        if isinstance(value, JSMemberExpr) and isinstance(value.obj, JSIdent) and value.obj.name == obj_name:
            name = static_member_key(value)
            if name is not None and name not in params:
                params[name] = param(name, name, None, value.span, from_object=True)
        for child in _nested_values(value):
            visit(child)

    for value in (comp.state_hooks, local_stmts, comp.helpers, comp.returns, comp.effect_calls):
        visit(value)
    return replace(comp, params=list(params.values()), local_stmts=local_stmts)


def _collect_referenced_structs(t: IRType, out: set[str], reg: StructRegistry) -> None:
    if t.kind in ("list", "nullable") and t.element_type is not None:
        _collect_referenced_structs(t.element_type, out, reg)
    elif t.kind == "struct" and t.struct_name and t.struct_name not in out:
        out.add(t.struct_name)
        st = reg.get(t.struct_name)
        if st is not None:
            for f in st.fields:
                _collect_referenced_structs(f.field_type, out, reg)


def _nested_values(value):
    if isinstance(value, dict):
        return value.values()
    if isinstance(value, (list, tuple)):
        return value
    if is_dataclass(value):
        return (getattr(value, f.name) for f in fields(value))
    return ()


def _reads_render_binding(expr: IRExpr, memos=()) -> bool:
    if isinstance(expr, IRVarRefExpr):
        return expr.scope in ("prop", "state") or expr.scope == "derived" and expr.name in memos
    return any(_reads_render_binding(child, memos) for child in _nested_values(expr))


def _presence_prop(callback: str) -> str:
    return f"#connected-{callback}"


def _find_used_structs(value, out: set[str], reg: StructRegistry) -> None:
    if isinstance(value, IRType):
        _collect_referenced_structs(value, out, reg)
    else:
        if isinstance(value, IRStructLiteralExpr) and value.struct_name:
            _collect_referenced_structs(IRType.struct_ref(value.struct_name), out, reg)
        for child in _nested_values(value):
            _find_used_structs(child, out, reg)


def _inline_derived(value, bindings: dict[str, tuple[IRExpr, IRType]]):
    if isinstance(value, IRVarRefExpr) and value.scope == "derived" and value.name in bindings:
        expr = bindings[value.name][0]
        for field in value.field_path:
            expr = field_expr(expr, field)
        return expr
    if isinstance(value, list):
        return [_inline_derived(item, bindings) for item in value]
    if isinstance(value, dict):
        return {key: _inline_derived(item, bindings) for key, item in value.items()}
    if is_dataclass(value) and not isinstance(value, IRType):
        return replace(value, **{f.name: _inline_derived(getattr(value, f.name), bindings) for f in fields(value)})
    return value


def _rename_structs(value, aliases: dict[str, str]):
    if isinstance(value, list):
        return [_rename_structs(item, aliases) for item in value]
    if isinstance(value, tuple):
        return tuple(_rename_structs(item, aliases) for item in value)
    if isinstance(value, dict):
        return {key: _rename_structs(item, aliases) for key, item in value.items()}
    if is_dataclass(value):
        changes = {f.name: _rename_structs(getattr(value, f.name), aliases) for f in fields(value)}
        if isinstance(value, (IRType, IRStructLiteralExpr)) and value.struct_name in aliases:
            changes["struct_name"] = aliases[value.struct_name]
        return replace(value, **changes)
    return value


def _promote_float_react_states(
    comp: ReactComponentDef,
    state_decls: list[IRStateDecl],
    state_types: dict[str, IRType],
    setter_to_state: dict[str, str],
    struct_registry: StructRegistry,
    *,
    prop_decls: list[IRPropDecl] | None = None,
    const_decls: list[IRConstDecl] | None = None,
    external_structs: set[str] | None = None,
) -> None:
    """Promote `int` scalar states, list elements, and struct fields to `float` on fractional/division updates."""
    float_states: set[str] = {nm for nm, t in state_types.items() if t.kind == "float"}
    float_list_states: set[str] = {
        nm
        for nm, t in state_types.items()
        if t.kind == "list" and t.element_type is not None and t.element_type.kind == "float"
    }
    promoted_struct_fields: set[tuple[str, str]] = set()
    setter_updates: list[tuple[str, JSExpr]] = []
    local_float_vars: set[str] = set()

    def _collect_from_stmt(st: JSStmt) -> None:
        if isinstance(st, JSExprStmt):
            _collect_from_expr(st.expr)
        elif isinstance(st, JSIfStmt):
            _collect_from_expr(st.test)
            for s in st.consequent:
                _collect_from_stmt(s)
            for s in st.alternate:
                _collect_from_stmt(s)
        elif isinstance(st, JSVarDecl) and st.init is not None:
            if expr_may_yield_float(st.init, float_states | local_float_vars, promoted_struct_fields):
                local_float_vars.add(st.name)
            _collect_from_expr(st.init)
        elif isinstance(st, JSReturnStmt) and st.value is not None:
            _collect_from_expr(st.value)
        elif isinstance(st, JSFuncDecl):
            for s in st.body:
                _collect_from_stmt(s)

    def _collect_from_expr(e: Any) -> None:
        if e is None:
            return
        if isinstance(e, JSCallExpr):
            if isinstance(e.callee, JSIdent) and e.callee.name in setter_to_state and e.args:
                setter_updates.append((setter_to_state[e.callee.name], e.args[0]))
            for a in e.args:
                _collect_from_expr(a)
        elif isinstance(e, JSArrowFunc):
            if isinstance(e.body, list):
                for s in e.body:
                    _collect_from_stmt(s)
            else:
                _collect_from_expr(e.body)
        elif isinstance(e, (ReactElementNode, ReactFragmentNode)):
            _collect_from_child(e)
        elif isinstance(e, JSTernaryExpr):
            _collect_from_expr(e.test)
            _collect_from_expr(e.consequent)
            _collect_from_expr(e.alternate)
        elif isinstance(e, JSBinaryExpr):
            _collect_from_expr(e.left)
            _collect_from_expr(e.right)
        elif isinstance(e, JSAssignExpr):
            _collect_from_expr(e.right)
        elif isinstance(e, JSMemberExpr):
            _collect_from_expr(e.obj)

    def _collect_from_child(ch: ReactChild) -> None:
        if isinstance(ch, ReactFragmentNode):
            for c in ch.children:
                _collect_from_child(c)
        elif isinstance(ch, ReactExprChild):
            _collect_from_expr(ch.expr)
        elif isinstance(ch, ReactElementNode):
            for pv in ch.props.values():
                _collect_from_expr(pv)
            for c in ch.children:
                _collect_from_child(c)

    for fn in comp.helpers.values():
        if isinstance(fn.body, list):
            for s in fn.body:
                _collect_from_stmt(s)
        else:
            _collect_from_expr(fn.body)
    for rb in comp.returns:
        if rb.value is not None:
            _collect_from_child(rb.value)

    if not setter_updates:
        return

    decl_idx = {d.name: i for i, d in enumerate(state_decls)}

    def _unwrap_updater_expr(arg0: JSExpr) -> tuple[JSExpr | None, str | None]:
        if not isinstance(arg0, JSArrowFunc):
            return arg0, None
        param = arg0.params[0] if arg0.params else None
        if not isinstance(arg0.body, list):
            return arg0.body, param
        for s in arg0.body:
            if isinstance(s, JSReturnStmt) and s.value is not None:
                return s.value, param
        return None, param

    def _is_struct_shared(st_name: str, owner_state: str) -> bool:
        if external_structs and st_name in external_structs:
            return True
        for pd in prop_decls or ():
            refs: set[str] = set()
            _collect_referenced_structs(pd.value_type, refs, struct_registry)
            if st_name in refs:
                return True
        for cd in const_decls or ():
            refs = set()
            _collect_referenced_structs(cd.value_type, refs, struct_registry)
            if st_name in refs:
                return True
        for other_nm, other_t in state_types.items():
            if other_nm == owner_state:
                continue
            refs = set()
            _collect_referenced_structs(other_t, refs, struct_registry)
            if st_name in refs:
                return True
        return False

    def _check_struct_obj(owner_state: str, obj: JSObjectLiteral, st_name: str, local_floats: set[str]) -> bool:
        st_def = struct_registry.get(st_name)
        if st_def is None:
            return False
        int_fields = {f.name for f in st_def.fields if f.field_type.kind == "int"}
        did = False
        cur_st_name = st_name
        for k, v in obj.entries:
            if k is not None and k in int_fields and expr_may_yield_float(v, local_floats, promoted_struct_fields):
                if _is_struct_shared(cur_st_name, owner_state):
                    forked = struct_registry.fork_with_promoted_field(cur_st_name, k, f"{owner_state}Item")
                    if forked is not None:
                        di = decl_idx[owner_state]
                        decl = state_decls[di]
                        old_st_t = state_types[owner_state]
                        new_st_t = (
                            IRType.list_of(IRType.struct_ref(forked))
                            if old_st_t.kind == "list"
                            else IRType.struct_ref(forked)
                        )
                        new_init = rewrite_ir_struct_field_to_float(decl.initial_value, cur_st_name, forked, k)
                        state_types[owner_state] = new_st_t
                        state_decls[di] = IRStateDecl(decl.name, new_st_t, new_init, visibility=decl.visibility)
                        promoted_struct_fields.add((forked, k))
                        cur_st_name = forked
                        did = True
                elif struct_registry.promote_field_to_float(cur_st_name, k):
                    promoted_struct_fields.add((cur_st_name, k))
                    di = decl_idx[owner_state]
                    decl = state_decls[di]
                    new_init = promote_ir_struct_field_literals_to_float(decl.initial_value, cur_st_name, k)
                    if new_init is not decl.initial_value:
                        state_decls[di] = IRStateDecl(decl.name, decl.value_type, new_init, visibility=decl.visibility)
                    did = True
        return did

    # Seed already-float struct fields so expressions reading them propagate promotion.
    for s_t in state_types.values():
        sn = (
            s_t.struct_name
            if s_t.kind == "struct"
            else (s_t.element_type.struct_name if s_t.kind == "list" and s_t.element_type and s_t.element_type.kind == "struct" else None)
        )
        if sn:
            sd = struct_registry.get(sn)
            if sd:
                for f in sd.fields:
                    if f.field_type.kind == "float":
                        promoted_struct_fields.add((sn, f.name))

    changed = True
    while changed:
        changed = False
        for s_name, arg0 in setter_updates:
            s_t = state_types.get(s_name)
            if s_t is None:
                continue
            body_e, param = _unwrap_updater_expr(arg0)
            if body_e is None:
                continue
            local_floats = set(float_states) | set(local_float_vars)
            if param and s_name in float_states:
                local_floats.add(param)
            if s_t.kind == "int":
                if expr_may_yield_float(body_e, local_floats, promoted_struct_fields):
                    state_types[s_name] = IRType.float()
                    float_states.add(s_name)
                    di = decl_idx[s_name]
                    decl = state_decls[di]
                    state_decls[di] = IRStateDecl(
                        decl.name,
                        IRType.float(),
                        promote_ir_int_literals_to_float(decl.initial_value),
                        visibility=decl.visibility,
                    )
                    changed = True
            elif s_t.kind == "struct" and s_t.struct_name:
                if isinstance(body_e, JSObjectLiteral):
                    if _check_struct_obj(s_name, body_e, s_t.struct_name, local_floats):
                        changed = True
            elif s_t.kind == "list" and s_t.element_type is not None:
                et = s_t.element_type
                elems_to_check: list[JSExpr] = []
                if isinstance(body_e, JSArrayLiteral):
                    for el in body_e.elements:
                        if not isinstance(el, JSSpreadElement):
                            elems_to_check.append(el)
                elif (
                    isinstance(body_e, JSCallExpr)
                    and isinstance(body_e.callee, JSMemberExpr)
                    and not body_e.callee.computed
                    and body_e.callee.prop == "concat"
                ):
                    for a in body_e.args:
                        if isinstance(a, JSArrayLiteral):
                            elems_to_check.extend(el for el in a.elements if not isinstance(el, JSSpreadElement))
                        else:
                            elems_to_check.append(a)
                elif (
                    isinstance(body_e, JSCallExpr)
                    and isinstance(body_e.callee, JSMemberExpr)
                    and not body_e.callee.computed
                    and body_e.callee.prop == "map"
                    and body_e.args
                    and isinstance(body_e.args[0], JSArrowFunc)
                ):
                    mcb = body_e.args[0]
                    mb, _ = _unwrap_updater_expr(mcb)
                    if isinstance(mb, JSTernaryExpr):
                        elems_to_check.extend([mb.consequent, mb.alternate])
                if et.kind == "int":
                    if any(expr_may_yield_float(el, local_floats | float_list_states, promoted_struct_fields) for el in elems_to_check):
                        new_lt = IRType.list_of(IRType.float())
                        state_types[s_name] = new_lt
                        float_list_states.add(s_name)
                        di = decl_idx[s_name]
                        decl = state_decls[di]
                        state_decls[di] = IRStateDecl(
                            decl.name,
                            new_lt,
                            promote_ir_int_literals_to_float(decl.initial_value),
                            visibility=decl.visibility,
                        )
                        changed = True
                elif et.kind == "struct" and et.struct_name:
                    for el in elems_to_check:
                        if isinstance(el, JSObjectLiteral):
                            cur_et = state_types[s_name].element_type
                            cur_sn = cur_et.struct_name if cur_et and cur_et.kind == "struct" else et.struct_name
                            if cur_sn and _check_struct_obj(s_name, el, cur_sn, local_floats):
                                changed = True


def _infer_empty_state_array_type(
    comp: ReactComponentDef,
    state_name: str,
    setter_name: str,
    state_types: dict[str, IRType],
    prop_bindings: dict[str, tuple[IRExpr, IRType]],
    const_decls: dict[str, tuple[IRConstDecl, IRExpr, IRType]],
    struct_registry: StructRegistry,
) -> IRType | None:
    """Infer element type for untyped `useState([])` from setter call sites in `comp`."""
    observed: list[JSExpr] = []
    known_types: dict[str, IRType] = {}
    for k, (_, _, t) in const_decls.items():
        known_types[k] = t
    for k, (_, t) in prop_bindings.items():
        known_types[k] = t
    known_types.update(state_types)

    def _collect_setter_items(arg: JSExpr) -> None:
        base_nm = state_name
        body_e: JSExpr = arg
        if isinstance(arg, JSArrowFunc):
            if arg.params:
                base_nm = arg.params[0]
            if isinstance(arg.body, list):
                ret_e: JSExpr | None = None
                for st in arg.body:
                    if hasattr(st, "value") and st.__class__.__name__ == "JSReturnStmt":
                        ret_e = st.value
                        break
                if ret_e is None:
                    return
                body_e = ret_e
            else:
                body_e = arg.body
        if isinstance(body_e, JSArrayLiteral):
            for el in body_e.elements:
                if isinstance(el, JSSpreadElement):
                    continue
                observed.append(el)
        elif (
            isinstance(body_e, JSCallExpr)
            and isinstance(body_e.callee, JSMemberExpr)
            and not body_e.callee.computed
            and body_e.callee.prop == "concat"
            and isinstance(body_e.callee.obj, JSIdent)
            and body_e.callee.obj.name == base_nm
        ):
            for a in body_e.args:
                if isinstance(a, JSArrayLiteral):
                    for el in a.elements:
                        if not isinstance(el, JSSpreadElement):
                            observed.append(el)
                else:
                    observed.append(a)
        elif (
            isinstance(body_e, JSCallExpr)
            and isinstance(body_e.callee, JSMemberExpr)
            and not body_e.callee.computed
            and body_e.callee.prop == "map"
            and body_e.args
            and isinstance(body_e.args[0], JSArrowFunc)
        ):
            cb = body_e.args[0]
            if not isinstance(cb.body, list) and isinstance(cb.body, JSTernaryExpr):
                for br in (cb.body.consequent, cb.body.alternate):
                    if isinstance(br, JSObjectLiteral) and all(k is not None for k, _ in br.entries):
                        observed.append(br)

    def _walk_expr(e: Any) -> None:
        if e is None:
            return
        if isinstance(e, JSCallExpr):
            if isinstance(e.callee, JSIdent) and e.callee.name == setter_name and e.args:
                _collect_setter_items(e.args[0])
            for a in e.args:
                _walk_expr(a)
        elif isinstance(e, JSArrowFunc):
            if isinstance(e.body, list):
                for s in e.body:
                    _walk_stmt(s)
            else:
                _walk_expr(e.body)
        elif isinstance(e, (ReactElementNode, ReactFragmentNode)):
            _walk_child(e)
        elif isinstance(e, JSTernaryExpr):
            _walk_expr(e.test)
            _walk_expr(e.consequent)
            _walk_expr(e.alternate)
        elif isinstance(e, JSBinaryExpr):
            _walk_expr(e.left)
            _walk_expr(e.right)
        elif isinstance(e, JSMemberExpr):
            _walk_expr(e.obj)

    def _walk_stmt(s: Any) -> None:
        if isinstance(s, JSExprStmt):
            _walk_expr(s.expr)
        elif isinstance(s, JSVarDecl):
            _walk_expr(s.init)
        elif isinstance(s, JSFuncDecl):
            for bs in s.body:
                _walk_stmt(bs)
        elif hasattr(s, "consequent"):
            for bs in s.consequent:
                _walk_stmt(bs)
            for bs in getattr(s, "alternate", []):
                _walk_stmt(bs)

    def _walk_child(ch: ReactChild) -> None:
        if isinstance(ch, ReactFragmentNode):
            for c in ch.children:
                _walk_child(c)
        elif isinstance(ch, ReactExprChild):
            _walk_expr(ch.expr)
        elif isinstance(ch, ReactElementNode):
            for pv in ch.props.values():
                _walk_expr(pv)
            for c in ch.children:
                _walk_child(c)

    for fn in comp.helpers.values():
        _walk_expr(fn)
    for rb in comp.returns:
        if rb.value is not None:
            _walk_child(rb.value)

    if not observed:
        return None
    from ..javascript.type_infer import infer_expr_type

    if all(isinstance(o, JSObjectLiteral) for o in observed):
        key_ref: set[str] | None = None
        all_keys: list[str] = []
        merged: dict[str, IRType] = {}
        for obj in observed:
            assert isinstance(obj, JSObjectLiteral)
            row: dict[str, IRType] = {}
            for k, v in obj.entries:
                if k is None:
                    return None
                vt = infer_expr_type(v, known_types)
                if vt.kind == "unknown":
                    return None
                row[k] = vt
            if not row:
                return None
            if key_ref is None:
                key_ref = set(row.keys())
                all_keys = list(row.keys())
            elif set(row.keys()) != key_ref:
                return None
            for k, vt in row.items():
                merged[k] = vt if k not in merged else unify_types(merged[k], vt)
                if merged[k].kind == "unknown":
                    return None
        s_nm = struct_registry.register_inferred(f"{state_name}Item", {k: merged[k] for k in all_keys})
        return IRType.list_of(IRType.struct_ref(s_nm))

    elem_t: IRType | None = None
    for o in observed:
        ct = infer_expr_type(o, known_types)
        if ct.kind == "unknown":
            return None
        elem_t = ct if elem_t is None else unify_types(elem_t, ct)
        if elem_t.kind == "unknown":
            return None
    return IRType.list_of(elem_t) if elem_t is not None else None


def _expr_uses_ident(expr: Any, name: str) -> bool:
    if isinstance(expr, JSIdent):
        return expr.name == name
    if isinstance(expr, JSMemberExpr):
        return _expr_uses_ident(expr.obj, name) or (expr.index_expr is not None and _expr_uses_ident(expr.index_expr, name))
    if isinstance(expr, JSCallExpr):
        return _expr_uses_ident(expr.callee, name) or any(_expr_uses_ident(a, name) for a in expr.args)
    if isinstance(expr, JSBinaryExpr):
        return _expr_uses_ident(expr.left, name) or _expr_uses_ident(expr.right, name)
    if isinstance(expr, JSUnaryExpr):
        return _expr_uses_ident(expr.arg, name)
    if isinstance(expr, JSTernaryExpr):
        return _expr_uses_ident(expr.test, name) or _expr_uses_ident(expr.consequent, name) or _expr_uses_ident(expr.alternate, name)
    if isinstance(expr, JSTemplateLiteral):
        return any(not isinstance(p, str) and _expr_uses_ident(p, name) for p in expr.parts)
    if isinstance(expr, JSObjectLiteral):
        return any(_expr_uses_ident(v, name) for _, v in expr.entries)
    if isinstance(expr, JSArrayLiteral):
        return any(_expr_uses_ident(el, name) for el in expr.elements)
    if isinstance(expr, JSSpreadElement):
        return _expr_uses_ident(expr.argument, name)
    if isinstance(expr, JSArrowFunc):
        if name in expr.params:
            return False
        if isinstance(expr.body, list):
            return any(_expr_uses_ident(s, name) for s in expr.body)
        return _expr_uses_ident(expr.body, name)
    if isinstance(expr, JSExprStmt):
        return _expr_uses_ident(expr.expr, name)
    if isinstance(expr, ReactElementNode):
        return (
            any(_expr_uses_ident(v, name) for v in expr.props.values())
            or (expr.key_expr is not None and _expr_uses_ident(expr.key_expr, name))
            or any(_expr_uses_ident(c, name) for c in expr.children)
        )
    if isinstance(expr, ReactFragmentNode):
        return any(_expr_uses_ident(c, name) for c in expr.children)
    if isinstance(expr, ReactExprChild):
        return _expr_uses_ident(expr.expr, name)
    return False


class _ComponentLowerer:
    def __init__(
        self,
        model: ReactAppModel,
        registry: Registry,
        asset_path: Callable[[Path], str],
        struct_registry: StructRegistry,
        const_decls: dict[str, tuple[IRConstDecl, IRExpr, IRType]],
        types: ReactTypes,
        params: dict[str, list[ReactPropParam]],
        diagnostics: list[Diagnostic],
        materialize_collections: bool,
    ):
        self.model = model
        self.registry = registry
        self.asset_path = asset_path
        self.struct_registry = struct_registry
        self.const_decls = const_decls
        self.types = types
        self.params = params
        self.component_inits: dict[str, list[IRAction]] = {}
        self.component_changes: dict[str, list[IRPropertyChange]] = {}
        self.component_deferred_inits: dict[str, list[IRAction]] = {}
        self.component_functions: dict[str, list[IRFunctionDecl]] = {}
        self.diagnostics = diagnostics
        self.materialize_collections = materialize_collections
        self.collection_derivations = []
        self.reducer_decls: list[IRReducerDecl] = []
        self.hosted_effects: list[IRHostedEffectDecl] = []
        self.seen_diags: set[tuple[str, str | None, int | None, int | None, str]] = set()
        self.comp_multi_cb_paths: dict[str, list[tuple[list[str], SourceSpan | None]]] = {}

    def diag(
        self,
        level: str,
        message: str,
        span: SourceSpan | None = None,
        tag: str | None = None,
    ) -> None:
        norm = "warning" if level != "info" else "info"
        src = span.file if span else None
        ln = span.line if span else None
        col = span.column if span else None
        key = (norm, src, ln, col, message)
        if key in self.seen_diags:
            return
        self.seen_diags.add(key)
        self.diagnostics.append(
            Diagnostic(level=norm, message=message, tag=tag, source=src, line=ln, column=col)
        )

    def lower_component(
        self,
        comp: ReactComponentDef,
        *,
        is_root: bool = False,
    ) -> tuple[
        list[IRPropDecl],
        list[IRStateDecl],
        list[IRDerivedDecl],
        list[IRCallbackDecl],
        list[IRConstDecl],
        IRNode,
    ]:
        if self.materialize_collections:
            # Mutation planning can consume array elements without lowering the
            # literal itself. Reject holes before either path can erase them.
            def reject_sparse(value):
                if isinstance(value, JSArrayLiteral) and value.sparse:
                    self.diag("warning", "sparse arrays are unsupported by the Rust collection target", value.span)
                for child in _nested_values(value):
                    reject_sparse(child)

            reject_sparse((comp.state_hooks, comp.local_stmts, comp.helpers, comp.returns, comp.effect_calls))

        for h_name, h_span in comp.unsupported_hooks:
            if h_name == "useEffect-location":
                self.diag("warning", "useEffect(): requires an unconditional top-level effect statement", h_span)
                continue
            self.diag(
                "warning",
                (
                    "useMemo(): requires an unconditional render-local declaration"
                    if h_name == "useMemo"
                    else f"unsupported React hook '{h_name}()' in component '{comp.name}'"
                ),
                h_span,
            )

        candidates = {
            stmt.init.span: candidate for stmt in comp.local_stmts if isinstance(stmt, JSVarDecl)
            if (candidate := collection_candidate(stmt, comp.memo_calls, extended=self.materialize_collections))
            is not None
        }
        invalid_memos = memo_issues(comp, candidates if self.materialize_collections and is_root else ())
        for span, issue in invalid_memos.items():
            label = "useMemo()" if span in comp.memo_calls else "materialized collection"
            self.diag("warning", f"{label}: {issue}", span)

        def memo_value(stmt, env, aliases):
            call = getattr(stmt, "init", None)
            if isinstance(call, JSCallExpr) and call.span in comp.memo_calls:
                return lower_memo(call, comp.memo_calls[call.span], env, aliases=aliases,
                                  issue=invalid_memos.get(call.span))
            return None

        state_decls: list[IRStateDecl] = []
        state_order: list[str] = []
        state_types: dict[str, IRType] = {}
        setter_to_state: dict[str, str] = {}
        reducer_bindings: dict[str, ReducerBinding] = {}
        reducer_states: set[str] = set()
        scratch_decls: list[IRStateDecl] = []
        scratch_counter = 0

        def _alloc_scratch(base: str, vtype: IRType, init_e: IRExpr) -> str:
            nonlocal scratch_counter
            scratch_counter += 1
            nm = f"__{base}_{scratch_counter}"
            while nm in state_types:
                scratch_counter += 1
                nm = f"__{base}_{scratch_counter}"
            decl = IRStateDecl(nm, vtype, init_e, visibility="private")
            scratch_decls.append(decl)
            state_types[nm] = vtype
            return nm

        # Classify props vs callbacks vs children slot BEFORE untyped empty-array inference
        # so setter expressions referencing props (e.g. `setTasks([...tasks, { text: label }])`) infer cleanly.
        prop_decls: list[IRPropDecl] = []
        callback_decls: list[IRCallbackDecl] = []
        prop_bindings: dict[str, tuple[IRExpr, IRType]] = {}
        snapshot_props: dict[str, tuple[IRExpr, IRType]] = {}
        callback_names: set[str] = set()
        callback_aliases: dict[str, str] = {}
        callback_types: dict[str, tuple[IRType, ...]] = {}
        optional_callback_props: dict[str, str] = {}
        effective_params = self.params[comp.name]
        compiler = FunctionCompiler(self.model.function_modules, self.struct_registry, comp.helpers)
        module_id = comp.span.file if comp.span is not None else self.model.entry_module
        init_env = JSLoweringEnv(
            const_vars={k: t for k, (_, _, t) in self.const_decls.items()},
            diagnostics=self.diagnostics,
            seen_diagnostics=self.seen_diags,
            struct_registry=self.struct_registry,
            pure_functions=compiler,
            module_id=module_id,
            collection_target=self.materialize_collections,
        )
        for name, path in self.model.asset_bindings.items():
            init_env.local_exprs[name] = (IRAssetExpr(self.asset_path(path)), IRType.image())
        root = self.model.root_tree
        root_props = root.props if is_root and isinstance(root, ReactElementNode) and root.tag == comp.name else {}
        entry_env = replace(
            init_env, local_exprs=dict(init_env.local_exprs), module_id=self.model.entry_module,
            render_bindings={}, strict_pure=True,
        )
        if root_props and isinstance(root, ReactElementNode) and (root.spread_props or root.children):
            self.diag("warning", "root JSX prop spread and child slots are unsupported", root.span)

        for pp in effective_params:
            if pp.is_children:
                continue
            key = comp.name, pp.name
            sig = self.types.callbacks.get(key)
            if sig is not None:
                callback_names.add(pp.name)
                if not pp.from_object:
                    callback_aliases[pp.local_name] = pp.name
                if any(not self.struct_registry.is_resolved(t) for t in sig.params) or (
                    sig.result is not None and not self.struct_registry.is_resolved(sig.result)
                ):
                    self.diag("warning", f"unresolved type in callback '{pp.name}' on '<{comp.name}>'", pp.span)
                    continue
                callback_types[pp.name] = sig.params
                callback_decls.append(IRCallbackDecl(pp.name, list(sig.params), sig.result))
                if pp.name in root_props:
                    self.diag("warning", f"JS callback '{pp.name}' passed to the React root requires a native connection", pp.span)
                if key in self.types.optional_callbacks:
                    presence = _presence_prop(pp.name)
                    optional_callback_props[pp.name] = presence
                    prop_decls.append(IRPropDecl(presence, IRType.bool(), visibility="in"))
                    snapshot_props[presence] = (IRVarRefExpr("prop", presence), IRType.bool())
                continue
            p_type = self.types.props.get(key, IRType.unknown())
            if not self.struct_registry.is_resolved(p_type):
                self.diag("warning", f"could not infer Slint type for prop '{pp.name}' on '<{comp.name}>'", pp.span)
                continue
            def_ir = None
            ref = IRVarRefExpr("prop", pp.name)
            binding: tuple[IRExpr, IRType] = (ref, p_type)
            if pp.default_expr is not None:
                default_type = p_type.element_type if p_type.kind == "nullable" else p_type
                val, actual = lower_js_expr(pp.default_expr, init_env, expected_type=default_type, struct_hint=pp.name)
                if p_type.kind == "nullable" and default_type is not None:
                    remaining = p_type.absence - {"undefined"}
                    if actual.kind == "undefined" or "undefined" in actual.absence:
                        remaining |= {"undefined"}
                    consumer_type = IRType.nullable(default_type, *remaining) if remaining else default_type
                    defaulted = coerce_value(val, actual, consumer_type, self.struct_registry)
                    if defaulted is not None and not contains_unsupported(val):
                        supplied = ref if remaining else field_expr(ref, "value")
                        defined = IRBinaryExpr("!=", field_expr(ref, "tag"), IRLiteralExpr(0, IRType.int()))
                        binding = (IRTernaryExpr(defined, supplied, defaulted), consumer_type)
                else:
                    defaulted = coerce_value(val, actual, p_type, self.struct_registry)
                    if defaulted is not None and not contains_unsupported(val):
                        def_ir = defaulted
                if defaulted is None or contains_unsupported(val):
                    self.diag("warning", f"incompatible default for prop '{pp.name}' on '<{comp.name}>'", pp.span)
            if pp.name in root_props:
                val, actual = lower_js_expr(root_props[pp.name], entry_env, expected_type=p_type, struct_hint=pp.name)
                entry_value = coerce_value(val, actual, p_type, self.struct_registry)
                if entry_value is not None and not contains_unsupported(val):
                    def_ir = entry_value
                else:
                    self.diag("warning", f"incompatible binding for root prop '{pp.name}' of type '{p_type}'", pp.span)
            prop_decls.append(IRPropDecl(pp.name, p_type, def_ir, visibility="in"))
            snapshot_props[pp.name] = (ref, p_type)
            if comp.props_object_name:
                init_env.object_bindings[(comp.props_object_name, pp.name)] = (ref, p_type)
            if not pp.from_object:
                prop_bindings[pp.local_name] = binding
                init_env.local_exprs[pp.local_name] = binding

        init_actions: list[IRAction] = []
        init_stmts = iter(comp.local_stmts)
        stmt = next(init_stmts, None)
        init_memo_env = replace(init_env, diagnostics=[], seen_diagnostics=set())

        # First pass for state and reducer hooks (preserving declaration order); retry untyped `useState([])`
        # after scalar states are registered so setter payloads referencing e.g. `nextId`/`draft` infer cleanly.
        ordered_hooks = sorted(
            [*comp.state_hooks, *(comp.reducer_hooks if (self.materialize_collections and is_root) else ())],
            key=lambda h: (h.span.line, h.span.column) if h.span is not None else (0, 0),
        )
        for hook in ordered_hooks:
            while stmt is not None and hook.span is not None and stmt.span is not None and (
                stmt.span.line, stmt.span.column
            ) < (hook.span.line, hook.span.column):
                if self.materialize_collections and isinstance(stmt, JSVarDecl) and stmt.init is not None and stmt.init.span in candidates:
                    # A hosted result is published after construction. It cannot
                    # initialize native state during the initial render.
                    stmt = next(init_stmts, None)
                    continue
                if isinstance(stmt, JSVarDecl) and stmt.init is not None and not isinstance(stmt.init, (ReactElementNode, ReactFragmentNode)):
                    val, t = memo_value(stmt, init_memo_env, {}) or lower_js_expr(stmt.init, init_env, struct_hint=stmt.name)
                    if not contains_unsupported(val) and self.struct_registry.is_resolved(t):
                        init_env.local_exprs[stmt.name] = (val, t)
                elif isinstance(stmt, JSDestructVarDecl):
                    val, t = memo_value(stmt, init_memo_env, {}) or lower_js_expr(stmt.init, init_env)
                    if not contains_unsupported(val):
                        bindings, ok = bind_destructuring_pattern(
                            stmt.pattern, val, t, self.struct_registry, self.diag, stmt.span
                        )
                        if ok:
                            init_env.local_exprs.update({n: (e, bt) for n, e, bt, _, _ in bindings})
                stmt = next(init_stmts, None)

            if isinstance(hook, ReactReducerHook):
                resolved = resolve_reducer_hook(hook, comp, self.model)
                if resolved is None:
                    self.diag("warning", f"could not resolve reducer for useReducer '{hook.state_name}' in '{comp.name}'", hook.span)
                    continue
                reducer_name, r_fn, owner_file = resolved
                if r_fn.variadic or not (1 <= len(r_fn.params) <= 2):
                    self.diag("warning", f"could not resolve reducer for useReducer '{hook.state_name}' in '{comp.name}'", hook.span)
                    continue
                r_hint = None
                if r_fn.return_type is not None and r_fn.return_type.kind != "unknown":
                    r_hint = r_fn.return_type
                elif r_fn.param_types and r_fn.param_types[0].kind != "unknown":
                    r_hint = r_fn.param_types[0]
                hint = self.types.states.get((comp.name, hook.state_name), r_hint)
                init_ir, s_type = lower_js_expr(hook.initial_expr, init_env, expected_type=hint, struct_hint=hook.state_name)
                if hint is not None and self.struct_registry.is_resolved(hint):
                    converted = coerce_value(init_ir, s_type, hint, self.struct_registry)
                    if converted is not None:
                        init_ir, s_type = converted, hint
                    else:
                        self.diag("warning", f"incompatible initializer for useReducer '{hook.state_name}' in '{comp.name}'", hook.span)
                        continue
                if contains_unsupported(init_ir) or not self.struct_registry.is_resolved(s_type):
                    self.diag("warning", f"could not infer type for useReducer '{hook.state_name}' in '{comp.name}'", hook.span)
                    continue
                state_decls.append(IRStateDecl(hook.state_name, s_type, init_ir, visibility="in-out"))
                state_order.append(hook.state_name)
                state_types[hook.state_name] = s_type
                reducer_states.add(hook.state_name)
                self.reducer_decls.append(IRReducerDecl(hook.state_name, hook.span))
                is_local = isinstance(hook.reducer, JSArrowFunc) or (
                    isinstance(hook.reducer, JSIdent) and hook.reducer.name in comp.helpers
                )
                reducer_bindings[hook.dispatch_name] = ReducerBinding(
                    state_name=hook.state_name,
                    reducer_name=reducer_name,
                    fn=r_fn,
                    owner_file=owner_file,
                    is_local=is_local,
                    span=hook.span,
                )
                init_env.local_exprs[hook.state_name] = (IRVarRefExpr("state", hook.state_name), s_type)
                continue

            hint = self.types.states.get((comp.name, hook.state_name), hook.type_hint)
            empty = isinstance(hook.initial_expr, JSArrayLiteral) and not hook.initial_expr.elements
            if empty and (hint is None or not self.struct_registry.is_resolved(hint)):
                hint = _infer_empty_state_array_type(
                    comp, hook.state_name, hook.setter_name, state_types, prop_bindings,
                    self.const_decls, self.struct_registry,
                )
            if (
                not self.materialize_collections
                and hint == IRType.list_of(IRType.float()) and isinstance(hook.initial_expr, JSArrayLiteral)
                and hook.initial_expr.elements
                and all(isinstance(el, JSLiteral) and el.kind == "int" for el in hook.initial_expr.elements)
            ):
                # Preserve integer model codegen until the numeric update pre-scan
                # finds actual evidence that fractional elements are needed.
                hint = IRType.list_of(IRType.int())
            init_ir, s_type = lower_js_expr(state_initializer(hook, init_env), init_env, expected_type=hint, struct_hint=hook.state_name)
            if hint is not None and self.struct_registry.is_resolved(hint):
                converted = coerce_value(init_ir, s_type, hint, self.struct_registry)
                if converted is not None:
                    init_ir, s_type = converted, hint
                else:
                    self.diag("warning", f"incompatible initializer for useState '{hook.state_name}' in '{comp.name}'", hook.span)
                    continue
            if contains_unsupported(init_ir) or not self.struct_registry.is_resolved(s_type):
                self.diag("warning", f"could not infer Slint type for useState '{hook.state_name}' in '{comp.name}'", hook.span)
                continue
            state_decls.append(IRStateDecl(hook.state_name, s_type, init_ir, visibility="in-out"))
            state_order.append(hook.state_name)
            state_types[hook.state_name] = s_type
            setter_to_state[hook.setter_name] = hook.state_name
            ref = IRVarRefExpr("state", hook.state_name)
            init_env.local_exprs[hook.state_name] = (ref, s_type)
            if _reads_render_binding(init_ir):
                # Keep the binding available while descendants initialize, then freeze it
                # by assigning once. Later parent prop changes must not reset useState.
                init_actions.append(IRSetStateAction(hook.state_name, init_ir))

        self.component_inits[comp.name] = init_actions

        if not self.materialize_collections:
            # Standalone Slint retains its existing numeric compatibility behavior.
            ext_structs = set(getattr(self, "external_structs", ()))
            _promote_float_react_states(
                comp,
                state_decls,
                state_types,
                setter_to_state,
                self.struct_registry,
                prop_decls=prop_decls,
                const_decls=[d for d, _, _ in self.const_decls.values()],
                external_structs=ext_structs,
            )

        # Build shared JSLoweringEnv for pure expressions & derived values.
        js_env = JSLoweringEnv(
            state_vars=dict(state_types),
            object_bindings=dict(init_env.object_bindings),
            const_vars={k: t for k, (_, _, t) in self.const_decls.items()},
            diagnostics=self.diagnostics,
            seen_diagnostics=self.seen_diags,
            struct_registry=self.struct_registry,
            pure_functions=compiler,
            module_id=module_id,
            collection_target=self.materialize_collections,
        )
        for k, (_, _, t) in self.const_decls.items():
            js_env.local_exprs[k] = (IRVarRefExpr("const", k), t)
        for a_nm, a_path in self.model.asset_bindings.items():
            fmt_a = self.asset_path(a_path)
            js_env.local_exprs[a_nm] = (IRAssetExpr(fmt_a), IRType.image())
        for p_nm, (p_e, p_t) in prop_bindings.items():
            js_env.local_exprs[p_nm] = (p_e, p_t)
        for s_nm, s_t in state_types.items():
            js_env.local_exprs[s_nm] = (IRVarRefExpr("state", s_nm), s_t)

        # Lower pure local const declarations to IRDerivedDecl (and track derived `.filter()` views).
        derived_decls: list[IRDerivedDecl] = []
        derived_bindings: dict[str, tuple[IRExpr, IRType]] = {}
        memo_types: dict[str, IRType] = {}
        memo_aliases: dict[str, IRExpr] = {}
        local_jsx_vars: dict[str, ReactChild] = {}
        filtered_list_vars: dict[str, tuple[IRExpr, IRType, str, dict[int, Any], JSExpr, SourceSpan | None]] = {}
        collections = []
        def add_derived(name, t, expr, *, memo=False):
            ref = IRVarRefExpr("derived", name)
            derived_decls.append(IRDerivedDecl(name, t, expr, visibility="private"))
            memo_aliases[name] = expr
            if memo:
                memo_types[name] = t
                derived_bindings[name] = (ref, t)
            else:
                expanded = _inline_derived(expr, derived_bindings)
                derived_bindings[name] = (
                    expanded if _reads_render_binding(expanded, memo_types) else ref, t,
                )
            js_env.local_exprs[name] = (ref, t)

        for st in comp.local_stmts:
            candidate = (
                candidates.get(st.init.span) if isinstance(st, JSVarDecl) and st.init is not None else None
            )
            if candidate is not None:
                if self.materialize_collections and is_root:
                    collection = lower_collection(
                        st.name, candidate, js_env, invalid_memos.get(st.init.span),
                        reducer_states=frozenset(reducer_states),
                    )
                    if collection is not None:
                        collections.append(collection)
                        t = collection.value_type
                        binding = (IRVarRefExpr("derived", st.name), t)
                        js_env.local_exprs[st.name] = binding
                        if t.kind != "list":
                            derived_bindings[st.name] = binding
                        continue
                else:
                    message = (
                        "materialized filter().map() requires the slint-rust target"
                        if not self.materialize_collections
                        else "materialized filter().map() is supported only in the exported root"
                    )
                    self.diag("warning", message, st.span)
                js_env.unsupported_locals.add(st.name)
                continue
            memo = memo_value(st, js_env, memo_aliases)
            if memo is not None:
                value, t = memo
                if contains_unsupported(value):
                    js_env.unsupported_locals.update(statement_names(st))
                    continue
                if isinstance(st, JSDestructVarDecl):
                    # Multiple destructured names must share one native memo property.
                    name = f"#memo-{st.span.line}-{st.span.column}"
                    ref = IRVarRefExpr("derived", name)
                    bs, ok = bind_destructuring_pattern(st.pattern, ref, t, self.struct_registry, self.diag, st.span)
                    if not ok:
                        self.diag("warning", "useMemo(): result cannot be destructured", st.span)
                        js_env.unsupported_locals.update(statement_names(st))
                        continue
                    add_derived(name, t, value, memo=True)
                    for b_name, b_expr, b_type, _, _ in bs:
                        add_derived(b_name, b_type, b_expr)
                else:
                    add_derived(st.name, t, value, memo=True)
            elif isinstance(st, JSDestructVarDecl):
                src_ir, src_t = lower_js_expr(st.init, js_env)
                if contains_unsupported(src_ir):
                    self.diag(
                        "warning",
                        f"unsupported destructuring declaration in component '{comp.name}'",
                        st.span,
                    )
                    continue
                bs, ok = bind_destructuring_pattern(
                    st.pattern,
                    src_ir,
                    src_t,
                    self.struct_registry,
                    self.diag,
                    st.span,
                )
                if not ok:
                    continue
                for b_nm, b_ir, b_t, _, _ in bs:
                    add_derived(b_nm, b_t, b_ir)
            elif isinstance(st, JSVarDecl) and st.init is not None:
                if isinstance(st.init, (ReactElementNode, ReactFragmentNode)):
                    local_jsx_vars[st.name] = st.init
                    continue
                if (
                    isinstance(st.init, JSCallExpr)
                    and isinstance(st.init.callee, JSMemberExpr)
                    and not st.init.callee.computed
                    and st.init.callee.prop == "filter"
                    and st.init.args
                    and isinstance(st.init.args[0], JSArrowFunc)
                ):
                    src_ir, src_t = lower_js_expr(st.init.callee.obj, js_env)
                    f_cb = st.init.args[0]
                    if not contains_unsupported(src_ir) and src_t.kind == "list":
                        pred_e: JSExpr | None = None
                        if not isinstance(f_cb.body, list):
                            pred_e = f_cb.body
                        else:
                            for bs in f_cb.body:
                                if hasattr(bs, "value") and bs.__class__.__name__ == "JSReturnStmt":
                                    pred_e = bs.value
                                    break
                        if pred_e is not None:
                            f_item = f_cb.params[0] if f_cb.params else "item"
                            f_pats = dict(f_cb.param_patterns) if f_cb.param_patterns else {}
                            filtered_list_vars[st.name] = (src_ir, src_t, f_item, f_pats, pred_e, st.span)
                            continue
                val_ir, val_t = lower_js_expr(st.init, js_env, struct_hint=st.name)
                if contains_unsupported(val_ir) or not self.struct_registry.is_resolved(val_t):
                    self.diag(
                        "warning",
                        f"unsupported local declaration '{st.name}' in component '{comp.name}'",
                        st.span,
                    )
                    continue
                add_derived(st.name, val_t, val_ir)
            else:
                self.diag(
                    "warning",
                    f"unsupported statement in component '{comp.name}' body",
                    getattr(st, "span", comp.span),
                )

        # Combined helpers (component-local override module-local).
        helpers: dict[str, JSFuncDecl | JSArrowFunc] = dict(comp.helpers)

        ownership_report = analyze_component_collection_ownership(
            comp=comp,
            state_types=state_types,
            setter_to_state=setter_to_state,
            prop_names={p.name for p in prop_decls},
            callback_names=callback_names,
            model=self.model,
            struct_registry=self.struct_registry,
        )
        hosted_states = set(reducer_states)
        if self.materialize_collections and is_root:
            for state in state_decls:
                if state.value_type.kind == "list":
                    state.collection_owned = ownership_report.is_owned(state.name)

        def collect_state_reads(item):
            if isinstance(item, IRVarRefExpr) and item.scope == "state":
                hosted_states.add(item.name)
            for child in _nested_values(item):
                collect_state_reads(child)

        for collection in collections:
            if isinstance(collection.source, IRVarRefExpr) and collection.source.scope == "state":
                collection.exclusively_owned = ownership_report.is_owned(collection.source.name)
            self.collection_derivations.append(collection)
            collect_state_reads(collection)

        state_env = HandlerStateEnv(
            state_order=state_order,
            state_types=state_types,
            setter_to_state=setter_to_state,
            callback_names=callback_names,
            callback_types=callback_types,
            callback_aliases=callback_aliases,
            optional_callback_props=optional_callback_props,
            prop_bindings=prop_bindings,
            snapshot_props=snapshot_props,
            derived_bindings=derived_bindings,
            memo_types=memo_types,
            helpers=helpers,
            alloc_scratch=_alloc_scratch,
            reducers=reducer_bindings,
            reducer_states=frozenset(reducer_states),
            props_object_name=comp.props_object_name,
            ownership=ownership_report,
        )

        # Determine component-local constants referenced directly.
        used_consts = [d for d, _, _ in self.const_decls.values()]

        def _make_eval(extra_loop: dict[str, tuple[IRExpr, IRType]]):
            def _eval(expr: ReactExpr, *, is_condition: bool = False, expected_type: IRType | None = None) -> tuple[IRExpr, IRType]:
                if (
                    isinstance(expr, JSMemberExpr)
                    and not expr.computed
                    and expr.prop == "length"
                    and isinstance(expr.obj, JSIdent)
                    and expr.obj.name in filtered_list_vars
                ):
                    self.diag(
                        "warning",
                        f"runtime '.filter().length' on '{expr.obj.name}' cannot be computed natively in Slint expressions (use the source array '.length' or maintain a separate count state)",
                        expr.span,
                    )
                    return IRUnsupportedExpr(f"{expr.obj.name}.length", "filtered length unsupported", IRType.int(), reported=True), IRType.int()
                if (
                    isinstance(expr, JSMemberExpr)
                    and not expr.computed
                    and expr.prop == "length"
                    and isinstance(expr.obj, JSCallExpr)
                    and isinstance(expr.obj.callee, JSMemberExpr)
                    and not expr.obj.callee.computed
                    and expr.obj.callee.prop == "filter"
                ):
                    self.diag(
                        "warning",
                        "runtime '.filter().length' cannot be computed natively in Slint expressions (use the source array '.length' or maintain a separate count state)",
                        expr.span,
                    )
                    return IRUnsupportedExpr(".filter().length", "filtered length unsupported", IRType.int(), reported=True), IRType.int()
                if isinstance(expr, JSIdent) and expr.name in reducer_bindings and expr.name not in extra_loop:
                    self.diag("warning", f"useReducer dispatch '{expr.name}' must be called directly with one action", expr.span)
                    return IRUnsupportedExpr(expr.name, "bare dispatch used as value", IRType.unknown(), reported=True), IRType.unknown()
                if isinstance(expr, JSIdent) and expr.name in self.model.asset_bindings:
                    fmt = self.asset_path(self.model.asset_bindings[expr.name])
                    return IRAssetExpr(fmt), IRType.image()
                prev = dict(js_env.local_exprs)
                previous_render = js_env.render_bindings
                try:
                    js_env.render_bindings = prev
                    js_env.local_exprs.update(extra_loop)
                    if is_condition:
                        return lower_js_condition(expr, js_env)  # type: ignore[arg-type]
                    return lower_js_expr(expr, js_env, expected_type=expected_type)  # type: ignore[arg-type]
                finally:
                    js_env.local_exprs = prev
                    js_env.render_bindings = previous_render

            return _eval

        def _lower_children_list(
            children: list[ReactChild],
            extra_loop: dict[str, tuple[IRExpr, IRType]],
        ) -> list[IRChild]:
            out: list[IRChild] = []
            for ch in children:
                out.extend(_lower_child(ch, extra_loop))
            return out

        def _lower_jsx_expr_child(
            expr: ReactExpr,
            span: SourceSpan | None,
            extra_loop: dict[str, tuple[IRExpr, IRType]],
        ) -> list[IRChild]:
            ev = _make_eval(extra_loop)
            if isinstance(expr, (ReactElementNode, ReactFragmentNode)):
                return _lower_child(expr, extra_loop)
            if isinstance(expr, JSLiteral):
                if expr.kind in ("null", "undefined", "bool"):
                    return []
                if expr.kind == "string":
                    txt = str(expr.value or "")
                    return [IRNode(tag="#text", role="text_node", strategy=ConversionStrategy.DIRECT, text=txt)] if txt else []
                if expr.kind in ("int", "float"):
                    num_s = str(int(expr.value or 0)) if expr.kind == "int" else f"{float(expr.value or 0.0):g}"
                    return [IRNode(tag="#text", role="text_node", strategy=ConversionStrategy.DIRECT, text=num_s)]

            # `{children}` slot reference inside a component.
            if prop_reference(expr, comp, effective_params) == "children" or (
                isinstance(expr, JSIdent) and expr.name == "children"
            ):
                return [IRSlotNode()]
            if isinstance(expr, JSIdent) and expr.name in local_jsx_vars:
                return _lower_child(local_jsx_vars[expr.name], extra_loop)

            # `{cond && <El />}` — preserve React numeric-zero & empty-string semantics!
            if isinstance(expr, JSBinaryExpr) and expr.op == "&&":
                lhs_ir, lhs_t = ev(expr.left, is_condition=False)
                if contains_unsupported(lhs_ir):
                    self.diag("warning", "unsupported condition in JSX '&&' expression", span)
                    return []
                then_nodes = _lower_jsx_expr_child(expr.right, span, extra_loop)
                if lhs_t.kind == "bool":
                    return [IRConditionalNode(lhs_ir, then_nodes, [])]
                if lhs_t.kind == "string":
                    return [
                        IRConditionalNode(
                            IRBinaryExpr("!=", lhs_ir, IRLiteralExpr("", IRType.string())),
                            then_nodes,
                            [],
                        )
                    ]
                if self.materialize_collections and lhs_t.kind == "float":
                    return [IRConditionalNode(
                        IRCallExpr("bool.from_float", [lhs_ir]), then_nodes,
                        [IRNode("#text", "text_node", ConversionStrategy.DIRECT, dynamic_text=lhs_ir)],
                    )]
                if lhs_t.kind in ("int", "float"):
                    zero_lit = IRLiteralExpr(0 if lhs_t.kind == "int" else 0.0, lhs_t)
                    zero_txt = IRNode(
                        tag="#text",
                        role="text_node",
                        strategy=ConversionStrategy.DIRECT,
                        text="0",
                    )
                    self.diag(
                        "info",
                        "JSX logical '&&' on numeric value renders '0' when falsy (matching React)",
                        span,
                    )
                    return [
                        IRConditionalNode(
                            IRBinaryExpr("!=", lhs_ir, zero_lit),
                            then_nodes,
                            [zero_txt],
                        )
                    ]
                if self.materialize_collections and lhs_t.kind == "nullable" and lhs_t.element_type.kind in (
                    "bool", "string", "int", "struct", "list",
                ):
                    truth, _ = to_bool_expr(lhs_ir, lhs_t, js_env, expr.left.span)
                    # Only a present numeric zero renders anything on the falsy path.
                    otherwise = []
                    if lhs_t.element_type.kind == "int":
                        zero = IRNode("#text", "text_node", ConversionStrategy.DIRECT, text="0")
                        otherwise.append(IRConditionalNode(has_value(lhs_ir), [zero], []))
                    return [IRConditionalNode(truth, then_nodes, otherwise)]
                self.diag(
                    "warning",
                    f"ambiguous truthiness for JSX '&&' operand of type '{lhs_t.kind}'; not lowered",
                    span,
                )
                return []

            # `{a || b}` — preserve React typed fallback semantics.
            if isinstance(expr, JSBinaryExpr) and expr.op == "||":
                lhs_ir, lhs_t = ev(expr.left, is_condition=False)
                if contains_unsupported(lhs_ir):
                    self.diag("warning", "unsupported operand in JSX '||' expression", span)
                    return []
                else_nodes = _lower_jsx_expr_child(expr.right, span, extra_loop)
                if lhs_t.kind == "bool":
                    return [IRConditionalNode(IRUnaryExpr("!", lhs_ir), else_nodes, [])]
                if lhs_t.kind == "string":
                    return [
                        IRConditionalNode(
                            IRBinaryExpr("!=", lhs_ir, IRLiteralExpr("", IRType.string())),
                            [
                                IRNode(
                                    tag="#text",
                                    role="text_node",
                                    strategy=ConversionStrategy.DIRECT,
                                    dynamic_text=lhs_ir,
                                )
                            ],
                            else_nodes,
                        )
                    ]
                if lhs_t.kind in ("int", "float"):
                    zero_lit = IRLiteralExpr(0 if lhs_t.kind == "int" else 0.0, lhs_t)
                    return [
                        IRConditionalNode(
                            IRCallExpr("bool.from_float", [lhs_ir])
                            if self.materialize_collections and lhs_t.kind == "float"
                            else IRBinaryExpr("!=", lhs_ir, zero_lit),
                            [
                                IRNode(
                                    tag="#text",
                                    role="text_node",
                                    strategy=ConversionStrategy.DIRECT,
                                    dynamic_text=lhs_ir,
                                )
                            ],
                            else_nodes,
                        )
                    ]
                if self.materialize_collections and lhs_t.kind == "nullable" and lhs_t.element_type.kind in (
                    "bool", "string", "int",
                ):
                    truth, _ = to_bool_expr(lhs_ir, lhs_t, js_env, expr.left.span)
                    shown = []
                    if lhs_t.element_type.kind != "bool":
                        shown.append(IRNode("#text", "text_node", ConversionStrategy.DIRECT,
                                            dynamic_text=field_expr(lhs_ir, "value")))
                    return [IRConditionalNode(truth, shown, else_nodes)]
                self.diag(
                    "warning",
                    f"ambiguous truthiness for JSX '||' operand of type '{lhs_t.kind}'; not lowered",
                    span,
                )
                return []

            # `{cond ? <A /> : <B />}`
            if isinstance(expr, JSTernaryExpr):
                has_jsx_branch = isinstance(
                    expr.consequent, (ReactElementNode, ReactFragmentNode)
                ) or isinstance(expr.alternate, (ReactElementNode, ReactFragmentNode)) or (
                    isinstance(expr.consequent, JSLiteral) and expr.consequent.kind in ("null", "undefined", "bool")
                ) or (
                    isinstance(expr.alternate, JSLiteral) and expr.alternate.kind in ("null", "undefined", "bool")
                )
                if has_jsx_branch:
                    cond_ir, _ = ev(expr.test, is_condition=True)
                    if contains_unsupported(cond_ir):
                        self.diag("warning", "unsupported ternary condition in JSX", span)
                        return []
                    then_nodes = _lower_jsx_expr_child(expr.consequent, span, extra_loop)
                    else_nodes = _lower_jsx_expr_child(expr.alternate, span, extra_loop)
                    return [IRConditionalNode(cond_ir, then_nodes, else_nodes)]

            # `{items.map(...)}`, `{items.filter(pred).map(...)}`, `{visible.map(...)}`,
            # and conditional `{items.map((t, i) => cond ? <El /> : null)}`.
            if (
                isinstance(expr, JSCallExpr)
                and isinstance(expr.callee, JSMemberExpr)
                and not expr.callee.computed
                and expr.callee.prop == "map"
                and expr.args
                and isinstance(expr.args[0], JSArrowFunc)
            ):
                map_target = expr.callee.obj
                filter_spec: tuple[str, dict[int, Any], JSExpr, SourceSpan | None] | None = None
                if isinstance(map_target, JSIdent) and map_target.name in filtered_list_vars:
                    iter_ir, iter_t, f_item, f_pats, f_pred, f_span = filtered_list_vars[map_target.name]
                    filter_spec = (f_item, f_pats, f_pred, f_span)
                elif (
                    isinstance(map_target, JSCallExpr)
                    and isinstance(map_target.callee, JSMemberExpr)
                    and not map_target.callee.computed
                    and map_target.callee.prop == "filter"
                    and map_target.args
                    and isinstance(map_target.args[0], JSArrowFunc)
                ):
                    iter_ir, iter_t = ev(map_target.callee.obj)
                    f_cb = map_target.args[0]
                    pred_e: JSExpr | None = None
                    if not isinstance(f_cb.body, list):
                        pred_e = f_cb.body
                    else:
                        for bs in f_cb.body:
                            if hasattr(bs, "value") and bs.__class__.__name__ == "JSReturnStmt":
                                pred_e = bs.value
                                break
                    if pred_e is None:
                        self.diag("warning", "unsupported control flow in JSX '.filter()' predicate", f_cb.span)
                        return []
                    f_item = f_cb.params[0] if f_cb.params else "item"
                    f_pats = dict(f_cb.param_patterns) if f_cb.param_patterns else {}
                    filter_spec = (f_item, f_pats, pred_e, f_cb.span)
                else:
                    iter_ir, iter_t = ev(map_target)

                if contains_unsupported(iter_ir) or iter_t.kind != "list":
                    self.diag(
                        "warning",
                        "unsupported .map() iterable in JSX (requires a typed list)",
                        span,
                    )
                    return []
                cb = expr.args[0]
                item_nm = cb.params[0] if cb.params else "item"
                idx_nm = cb.params[1] if len(cb.params) > 1 else None
                elem_t = iter_t.element_type or IRType.unknown()
                next_loop = dict(extra_loop)
                cb_pats = dict(cb.param_patterns) if cb.param_patterns else {}
                if 0 in cb_pats:
                    bs, ok = bind_destructuring_pattern(
                        cb_pats[0],
                        IRVarRefExpr("loop_item", item_nm),
                        elem_t,
                        self.struct_registry,
                        self.diag,
                        cb.span,
                    )
                    if not ok:
                        return []
                    for b_nm, b_ir, b_t, _, _ in bs:
                        next_loop[b_nm] = (b_ir, b_t)
                else:
                    next_loop[item_nm] = (IRVarRefExpr("loop_item", item_nm), elem_t)
                if idx_nm:
                    next_loop[idx_nm] = (IRVarRefExpr("loop_index", idx_nm), IRType.int())
                body_expr: ReactExpr | None = None
                if isinstance(cb.body, list):
                    for st in cb.body:
                        if hasattr(st, "value") and st.__class__.__name__ == "JSReturnStmt":
                            body_expr = st.value
                            break
                else:
                    body_expr = cb.body
                if body_expr is None:
                    return []

                filter_cond_ir: IRExpr | None = None
                if filter_spec is not None:
                    f_item, f_pats, f_pred, f_span = filter_spec
                    f_loop = dict(extra_loop)
                    if 0 in f_pats:
                        fbs, fok = bind_destructuring_pattern(
                            f_pats[0],
                            IRVarRefExpr("loop_item", item_nm),
                            elem_t,
                            self.struct_registry,
                            self.diag,
                            f_span or cb.span,
                        )
                        if not fok:
                            return []
                        for b_nm, b_ir, b_t, _, _ in fbs:
                            f_loop[b_nm] = (b_ir, b_t)
                    else:
                        f_loop[f_item] = (IRVarRefExpr("loop_item", item_nm), elem_t)
                    f_ev = _make_eval(f_loop)
                    fc_ir, _ = f_ev(f_pred, is_condition=True)
                    if contains_unsupported(fc_ir):
                        self.diag("warning", "unsupported predicate in JSX '.filter().map()'", f_span or span)
                        return []
                    filter_cond_ir = fc_ir
                    if idx_nm and _expr_uses_ident(body_expr, idx_nm):
                        self.diag(
                            "warning",
                            f"loop index '{idx_nm}' in '.filter().map()' reflects the source model index in Slint's conditional repeater, not the filtered position",
                            cb.span,
                        )

                # Hoist conditional `cond ? <El /> : null`, `cond ? null : <El />`, `cond && <El />`
                # directly to `IRRepeatNode.filter_condition` so spacing collapses cleanly!
                if filter_cond_ir is None:
                    def _is_nullish_lit(e: ReactExpr) -> bool:
                        return isinstance(e, JSLiteral) and e.kind in ("null", "undefined", "bool") and e.value in (None, False)

                    if isinstance(body_expr, JSTernaryExpr):
                        if _is_nullish_lit(body_expr.alternate):
                            c_ev = _make_eval(next_loop)
                            fc_ir, _ = c_ev(body_expr.test, is_condition=True)
                            if not contains_unsupported(fc_ir):
                                filter_cond_ir = fc_ir
                                body_expr = body_expr.consequent
                        elif _is_nullish_lit(body_expr.consequent):
                            c_ev = _make_eval(next_loop)
                            fc_ir, _ = c_ev(body_expr.test, is_condition=True)
                            if not contains_unsupported(fc_ir):
                                filter_cond_ir = IRUnaryExpr("!", fc_ir)
                                body_expr = body_expr.alternate
                    elif isinstance(body_expr, JSBinaryExpr) and body_expr.op == "&&":
                        c_ev = _make_eval(next_loop)
                        lhs_ir, lhs_t = c_ev(body_expr.left, is_condition=False)
                        if not contains_unsupported(lhs_ir) and lhs_t.kind == "bool":
                            filter_cond_ir = lhs_ir
                            body_expr = body_expr.right

                key_ir: IRExpr | None = None
                if isinstance(body_expr, ReactElementNode) and body_expr.key_expr is not None:
                    k_ev = _make_eval(next_loop)
                    k_cand, _ = k_ev(body_expr.key_expr)
                    if not contains_unsupported(k_cand):
                        key_ir = k_cand

                rendered = _lower_jsx_expr_child(body_expr, span, next_loop)
                if not rendered:
                    return []
                tmpl: IRChild = (
                    rendered[0]
                    if len(rendered) == 1
                    else IRNode(
                        tag="div",
                        role="container",
                        strategy=ConversionStrategy.COMPOSITE,
                        children=rendered,
                    )
                )
                return [
                    IRRepeatNode(
                        iter_ir,
                        item_nm,
                        tmpl,
                        index_name=idx_nm,
                        key_expr=key_ir,
                        filter_condition=filter_cond_ir,
                    )
                ]

            # Scalar dynamic expression `{count}`, `{item.name}`, `` {`Hi ${name}`} ``
            val_ir, val_t = ev(expr)
            if val_t.kind in ("null", "undefined", "bool"):
                return []
            if contains_unsupported(val_ir):
                self.diag("warning", "unsupported JSX expression", span)
                return []
            if val_t.kind == "nullable" and val_t.element_type is not None:
                if val_t.element_type.kind == "bool":
                    return []
                if val_t.element_type.kind in ("int", "float", "string"):
                    val_ir = IRTernaryExpr(
                        has_value(val_ir), IRCallExpr("str", [field_expr(val_ir, "value")]),
                        IRLiteralExpr("", IRType.string()),
                    )
                    val_t = IRType.string()
            if val_t.kind not in ("int", "float", "string"):
                self.diag("warning", f"cannot render structured or unresolved '{val_t.kind}' as a JSX child", span)
                return []
            return [
                IRNode(
                    tag="#text",
                    role="text_node",
                    strategy=ConversionStrategy.DIRECT,
                    dynamic_text=val_ir,
                )
            ]

        def _lower_child(
            node: ReactChild,
            extra_loop: dict[str, tuple[IRExpr, IRType]],
        ) -> list[IRChild]:
            if isinstance(node, ReactTextNode):
                return [
                    IRNode(
                        tag="#text",
                        role="text_node",
                        strategy=ConversionStrategy.DIRECT,
                        text=node.text,
                    )
                ]
            if isinstance(node, ReactFragmentNode):
                return _lower_children_list(node.children, extra_loop)
            if isinstance(node, ReactExprChild):
                return _lower_jsx_expr_child(node.expr, node.span, extra_loop)

            # ReactElementNode
            if node.is_component:
                if node.tag not in self.model.components:
                    self.diag(
                        "warning",
                        f"unknown React component <{node.tag}>",
                        node.span,
                    )
                    return []
                ev = _make_eval(extra_loop)
                if node.spread_props:
                    self.diag("warning", f"JSX prop spread on '<{node.tag}>' is unsupported", node.span)
                prop_b: dict[str, IRExpr] = {}
                ev_handlers: dict[str, list | IRCallbackHandler] = {}
                cb_summaries: dict[str, HandlerBatchSummary] = {}
                for pk, pv in node.props.items():
                    if pk == "children":
                        continue
                    key = node.tag, pk
                    sig = self.types.callbacks.get(key)
                    if sig is not None:
                        if any(not self.struct_registry.is_resolved(t) for t in sig.params) or (
                            sig.result is not None and not self.struct_registry.is_resolved(sig.result)
                        ):
                            continue
                        if sig.result is not None:
                            self.diag("warning", f"returning a value from connected handler '{pk}' on '<{node.tag}>' is unsupported", node.span)
                            continue
                        forward = prop_reference(pv, comp, effective_params)
                        handler = helpers.get(pv.name, pv) if isinstance(pv, JSIdent) else pv
                        if forward in callback_names and forward is not None:
                            count = min(len(sig.params), len(callback_types.get(forward, ())))
                            params = [f"argument{i + 1}" for i in range(count)]
                            args = [JSIdent(p, node.span or comp.span) for p in params]
                            handler = JSArrowFunc(params, JSCallExpr(pv, args, node.span or comp.span), node.span or comp.span)
                        elif isinstance(pv, JSIdent) and pv.name in setter_to_state:
                            arg = JSIdent("value", pv.span)
                            handler = JSArrowFunc(["value"], JSCallExpr(pv, [arg], pv.span), pv.span)
                        elif isinstance(pv, JSIdent) and pv.name in reducer_bindings:
                            arg = JSIdent("action", pv.span)
                            handler = JSArrowFunc(["action"], JSCallExpr(pv, [arg], pv.span), pv.span)
                        if isinstance(handler, (JSArrowFunc, JSFuncDecl)):
                            if len(handler.params) > len(sig.params):
                                self.diag("warning", f"handler for '{pk}' on '<{node.tag}>' requires {len(handler.params)} arguments, callback provides {len(sig.params)}", handler.span)
                                continue
                            incompatible = next((
                                i for i, (actual, wanted) in enumerate(zip(sig.params, handler.param_types))
                                if self.struct_registry.is_resolved(wanted)
                                and coerce_value(IRVarRefExpr("event", handler.params[i]), actual, wanted, self.struct_registry) is None
                            ), None)
                            if incompatible is not None:
                                self.diag("warning", f"incompatible handler parameter {incompatible + 1} for callback '{pk}' on '<{node.tag}>'", handler.span)
                                continue
                        elif isinstance(pv, JSLiteral) and pv.kind in ("null", "undefined"):
                            continue
                        params, actions = lower_react_event_handler(
                            handler, state_env, js_env, loop_locals=extra_loop,
                            callback_params=sig.params,
                        )
                        cb_summaries[pk] = state_env.last_summary
                        for p_seq in state_env.last_summary.multi_callback_paths:
                            self.comp_multi_cb_paths.setdefault(comp.name, []).append((p_seq, state_env.last_summary.span))
                        ev_handlers[pk] = IRCallbackHandler(params=params, actions=actions) if params else actions
                        if key in self.types.optional_callbacks:
                            upstream = optional_callback_props.get(forward or "")
                            prop_b[_presence_prop(pk)] = (
                                IRVarRefExpr("prop", upstream) if upstream is not None
                                else IRLiteralExpr(True, IRType.bool())
                            )
                    else:
                        p_type = self.types.props.get(key)
                        if p_type is None:
                            self.diag("warning", f"unknown prop '{pk}' on '<{node.tag}>'", node.span)
                            continue
                        if not self.struct_registry.is_resolved(p_type):
                            continue
                        p_ir, p_t = ev(pv, expected_type=p_type)
                        if not contains_unsupported(p_ir):
                            converted = coerce_value(p_ir, p_t, p_type, self.struct_registry)
                            if converted is None:
                                self.diag("warning", f"incompatible prop '{pk}' on '<{node.tag}>': expected '{p_type}', got '{p_t}'", node.span)
                            else:
                                prop_b[pk] = converted
                for p in self.params[node.tag]:
                    key = node.tag, p.name
                    supplied = node.props.get(p.name)
                    if key in self.types.required_callbacks and (
                        supplied is None or isinstance(supplied, JSLiteral) and supplied.kind in ("null", "undefined")
                    ):
                        self.diag("warning", f"missing handler for invoked callback '{p.name}' on '<{node.tag}>'", node.span)
                    t = self.types.props.get(key)
                    if p.name not in node.props and not p.is_children and p.default_expr is None and t is not None and (
                        self.struct_registry.is_resolved(t) and "undefined" not in t.absence
                    ):
                        self.diag("warning", f"missing required prop '{p.name}' on '<{node.tag}>'", node.span)
                # Diagnose unsupported cross-component batching when a child handler invokes
                # multiple parent callbacks in one event and a later (or repeated) callback
                # reads a render-time snapshot of a parent state mutated by an earlier one.
                reported_batch: set[str] = set()
                for cb_path, cb_span in self.comp_multi_cb_paths.get(node.tag, []):
                    earlier_written: set[str] = set()
                    for cb_nm in cb_path:
                        p_sum = cb_summaries.get(cb_nm)
                        if p_sum is None:
                            continue
                        overlap = (p_sum.snapshot_read_states & earlier_written) - reported_batch
                        for s_nm in sorted(overlap):
                            reported_batch.add(s_nm)
                            self.diag(
                                "warning",
                                (
                                    f"multiple parent callback invocations in one event on '<{node.tag}>' "
                                    f"depend on parent render-time snapshot state '{s_nm}'; "
                                    "cross-component React batching is not supported "
                                    "(use functional state updaters or a single batched callback)"
                                ),
                                cb_span or node.span,
                            )
                        earlier_written.update(p_sum.written_states)
                slot_children = _lower_children_list(node.children, extra_loop)
                return [
                    IRComponentInstance(
                        component_name=node.tag,
                        prop_bindings=prop_b,
                        event_handlers=ev_handlers,
                        children=slot_children,
                    )
                ]

            # Intrinsic HTML element.
            tag = node.tag.lower()
            role, strategy = _strategy_for_tag(tag, self.registry)
            attrs: dict[str, str] = {}
            dyn_attrs: dict[str, IRExpr] = {}
            dyn_classes: list[tuple[IRExpr, list[str]]] = []
            dyn_styles: dict[str, IRExpr] = {}
            events: dict[str, list] = {}
            ev = _make_eval(extra_loop)

            def lower_attribute(value: ReactExpr, name: str) -> IRExpr | None:
                expr, t = ev(value)
                if contains_unsupported(expr):
                    return None
                if t.kind in ("struct", "list", "nullable", "null", "undefined", "unknown"):
                    self.diag("warning", f"cannot bind '{t}' to native attribute '{name}' on <{tag}>",
                              getattr(value, "span", node.span))
                    return None
                return expr

            # Controlled input inspection.
            has_value_prop = "value" in node.props
            has_checked_prop = "checked" in node.props
            has_onchange = "onChange" in node.props
            input_type_prop = node.props.get("type")
            input_type_str = (
                str(input_type_prop.value).lower()
                if isinstance(input_type_prop, JSLiteral) and input_type_prop.kind == "string"
                else "text"
            )
            is_controlled_text = tag in ("input", "textarea") and input_type_str not in (
                "checkbox",
                "radio",
                "hidden",
                "submit",
                "button",
            )
            is_controlled_checkbox = tag == "input" and input_type_str == "checkbox"

            if is_controlled_text and has_value_prop:
                attrs["data-w2s-react"] = "1"
                val_expr = node.props["value"]
                val_ir = lower_attribute(val_expr, "value")
                is_direct_state = (
                    isinstance(val_ir, IRVarRefExpr)
                    and val_ir.scope == "state"
                    and not val_ir.field_path
                    and val_ir.name not in hosted_states
                )
                if not has_onchange:
                    if val_ir is not None:
                        dyn_attrs["value_one_way"] = val_ir
                    attrs["readonly"] = "true"
                    if "readOnly" not in node.props:
                        self.diag(
                            "info",
                            f"controlled <{tag}> with value and no onChange treated as read-only",
                            node.span,
                        )
                elif is_direct_state:
                    direct_ok, _ = _is_direct_setter_handler(
                        node.props.get("onChange"), val_ir.name, setter_to_state
                    )
                    if direct_ok:
                        dyn_attrs["value"] = val_ir
                    else:
                        dyn_attrs["value_one_way"] = val_ir
                else:
                    if val_ir is not None:
                        dyn_attrs["value_one_way"] = val_ir

            if is_controlled_checkbox and has_checked_prop:
                chk_ir = lower_attribute(node.props["checked"], "checked")
                is_direct_state = (
                    isinstance(chk_ir, IRVarRefExpr)
                    and chk_ir.scope == "state"
                    and not chk_ir.field_path
                    and chk_ir.name not in hosted_states
                )
                if not has_onchange:
                    if chk_ir is not None:
                        dyn_attrs["checked_one_way"] = chk_ir
                elif is_direct_state:
                    direct_ok, _ = _is_direct_setter_handler(
                        node.props.get("onChange"), chk_ir.name, setter_to_state
                    )
                    if direct_ok:
                        dyn_attrs["checked"] = chk_ir
                    else:
                        dyn_attrs["checked_one_way"] = chk_ir
                elif chk_ir is not None:
                    dyn_attrs["checked_one_way"] = chk_ir

            static_style_pairs: list[str] = []
            for pk, pv in node.props.items():
                if pk == "className" or pk == "class":
                    s_cls, d_cls = _extract_classname_parts(pv, ev, self.diag)
                    if s_cls:
                        existing = attrs.get("class", "").split()
                        attrs["class"] = " ".join(existing + s_cls)
                    dyn_classes.extend(d_cls)
                    continue
                if pk == "style" and isinstance(pv, JSObjectLiteral):
                    for sk, sv in pv.entries:
                        if sk is None or isinstance(sv, JSSpreadElement):
                            self.diag("warning", "spread syntax inside inline JSX style object is not supported", node.span)
                            continue
                        css_prop = _camel_to_kebab(sk)
                        lit_val = _format_style_literal(css_prop, sv)
                        if lit_val is not None:
                            static_style_pairs.append(f"{css_prop}: {lit_val}")
                        else:
                            d_ir, _ = ev(sv)
                            if not contains_unsupported(d_ir):
                                dyn_styles[css_prop] = d_ir
                            else:
                                self.diag("warning", f"unsupported dynamic style '{css_prop}'", node.span)
                    continue
                if pk == "value" and is_controlled_text:
                    continue
                if pk == "checked" and is_controlled_checkbox:
                    continue
                if pk == "onChange":
                    if is_controlled_text and "value" in dyn_attrs:
                        # Direct pass-through uses two-way binding (`text <=> root.s`); no redundant handler.
                        continue
                    if is_controlled_checkbox and "checked" in dyn_attrs:
                        continue
                    ev_key = "input" if is_controlled_text else "change"
                    _, acts = lower_react_event_handler(
                        pv,  # type: ignore[arg-type]
                        state_env,
                        js_env,
                        loop_locals=extra_loop,
                    )
                    if state_env.last_summary.multi_callback_paths:
                        for p_seq in state_env.last_summary.multi_callback_paths:
                            self.comp_multi_cb_paths.setdefault(comp.name, []).append(
                                (p_seq, state_env.last_summary.span)
                            )
                    if acts:
                        events[ev_key] = acts
                    continue
                if pk in _REACT_EVENT_MAP:
                    ev_key = _REACT_EVENT_MAP[pk]
                    _, acts = lower_react_event_handler(
                        pv,  # type: ignore[arg-type]
                        state_env,
                        js_env,
                        loop_locals=extra_loop,
                    )
                    if state_env.last_summary.multi_callback_paths:
                        for p_seq in state_env.last_summary.multi_callback_paths:
                            self.comp_multi_cb_paths.setdefault(comp.name, []).append(
                                (p_seq, state_env.last_summary.span)
                            )
                    if acts:
                        events[ev_key] = acts
                    continue
                if pk.startswith("on") and len(pk) > 2 and pk[2].isupper():
                    self.diag("warning", f"unsupported React event '{pk}' on <{tag}>", node.span)
                    continue

                attr_name = _HTML_ATTR_MAP.get(pk, pk.lower())
                if attr_name == "src" and tag == "img":
                    if isinstance(pv, JSIdent) and pv.name in self.model.asset_bindings:
                        attrs["src"] = self.asset_path(self.model.asset_bindings[pv.name])
                    elif isinstance(pv, JSLiteral) and pv.kind == "string":
                        raw_src = str(pv.value or "")
                        if is_remote_url(raw_src):
                            attrs["src"] = raw_src
                        elif self.model.web_root is not None:
                            resolved_img, err = resolve_web_asset(
                                raw_src,
                                web_root=self.model.web_root,
                                public_dir=self.model.public_dir,
                            )
                            if resolved_img is not None:
                                attrs["src"] = self.asset_path(resolved_img)
                            elif err and err != "remote":
                                self.diag("warning", err, node.span, tag=tag)
                        else:
                            attrs["src"] = raw_src
                    else:
                        d_ir, _ = ev(pv)
                        if not contains_unsupported(d_ir):
                            dyn_attrs["src"] = d_ir
                    continue

                if isinstance(pv, JSLiteral):
                    if pv.kind == "bool":
                        if pv.value:
                            attrs[attr_name] = attr_name
                    elif pv.kind == "string":
                        attrs[attr_name] = str(pv.value or "")
                    elif pv.kind in ("int", "float"):
                        attrs[attr_name] = str(int(pv.value or 0)) if pv.kind == "int" else f"{float(pv.value or 0.0):g}"
                elif isinstance(pv, JSIdent) and pv.name in self.model.asset_bindings:
                    attrs[attr_name] = self.asset_path(self.model.asset_bindings[pv.name])
                else:
                    d_ir = lower_attribute(pv, attr_name)
                    if d_ir is not None:
                        dyn_attrs[attr_name] = d_ir

            if static_style_pairs:
                attrs["style"] = "; ".join(static_style_pairs)

            # Lower children and fold simple single text leaf into IRNode.text / dynamic_text.
            lowered_kids = _lower_children_list(node.children, extra_loop)
            text_val = ""
            dyn_text_val: IRExpr | None = None
            final_children: list[IRChild] = lowered_kids
            if len(lowered_kids) == 1 and isinstance(lowered_kids[0], IRNode) and lowered_kids[0].role == "text_node":
                if role != "container":
                    leaf = lowered_kids[0]
                    if leaf.dynamic_text is not None:
                        dyn_text_val = leaf.dynamic_text
                    else:
                        text_val = leaf.text
                    final_children = []
            elif lowered_kids and all(
                isinstance(k, IRNode) and k.role == "text_node" for k in lowered_kids
            ):
                # Merge consecutive text & expression leaves into a single template expression or string!
                parts: list[str | IRExpr] = []
                any_dyn = False
                for k in lowered_kids:
                    assert isinstance(k, IRNode)
                    if k.dynamic_text is not None:
                        parts.append(k.dynamic_text)
                        any_dyn = True
                    elif k.text:
                        parts.append(k.text)
                if role == "container":
                    final_children = [
                        IRNode(
                            tag="#text",
                            role="text_node",
                            strategy=ConversionStrategy.DIRECT,
                            text="" if any_dyn else "".join(str(p) for p in parts),
                            dynamic_text=IRTemplateExpr(parts) if any_dyn else None,
                        )
                    ]
                else:
                    if any_dyn:
                        dyn_text_val = IRTemplateExpr(parts)
                    else:
                        text_val = "".join(str(p) for p in parts)
                    final_children = []

            return [
                IRNode(
                    tag=tag,
                    role=role,
                    strategy=strategy,
                    attributes=attrs,
                    text=text_val,
                    children=final_children,
                    dynamic_text=dyn_text_val,
                    dynamic_attributes=dyn_attrs,
                    dynamic_classes=dyn_classes,
                    dynamic_styles=dyn_styles,
                    events=events,
                    source_span=node.span if self.materialize_collections else None,
                )
            ]

        # Build component root from return branches (supports early `if (cond) return <A />;`).
        root_children: list[IRChild] = []
        fallback_branch = next((r for r in comp.returns if r.condition is None), None)
        guarded_branches = [r for r in comp.returns if r.condition is not None]

        if not guarded_branches and fallback_branch is not None and fallback_branch.value is not None:
            root_children = _lower_child(fallback_branch.value, {})
        elif guarded_branches:
            # Nest guarded returns right-to-left: if (c1) r1 else (if (c2) r2 else fallback)
            acc: list[IRChild] = (
                _lower_child(fallback_branch.value, {})
                if fallback_branch is not None and fallback_branch.value is not None
                else []
            )
            ev0 = _make_eval({})
            for br in reversed(guarded_branches):
                assert br.condition is not None
                c_ir, _ = ev0(br.condition, is_condition=True)
                if contains_unsupported(c_ir):
                    self.diag("warning", f"unsupported conditional return in '{comp.name}'", br.span)
                    continue
                then_c = _lower_child(br.value, {}) if br.value is not None else []
                acc = [IRConditionalNode(c_ir, then_c, acc)]
            root_children = acc

        deferred_init: list[IRAction] = []
        changes = lower_effects(
            comp, js_env, state_env, state_decls, derived_decls, init_actions, deferred_init,
            lambda message, span: self.diag("warning", message, span),
            hosted_out=self.hosted_effects if (is_root and self.materialize_collections) else None,
        )
        self.component_changes[comp.name] = changes
        self.component_deferred_inits[comp.name] = deferred_init
        all_state = state_decls + scratch_decls
        if is_root:
            root_node = IRNode(
                tag="body",
                role="container",
                strategy=ConversionStrategy.COMPOSITE,
                children=root_children,
            )
        elif len(root_children) == 1 and isinstance(root_children[0], IRNode):
            root_node = root_children[0]
        else:
            if len(root_children) > 1:
                self.diag(
                    "info",
                    f"fragment root of component '{comp.name}' wrapped in a neutral container",
                    comp.span,
                )
            root_node = IRNode(
                tag="div",
                role="container",
                strategy=ConversionStrategy.COMPOSITE,
                children=root_children,
            )

        self.component_functions[comp.name] = reachable_functions(
            compiler.declarations, (
                prop_decls, all_state, derived_decls, used_consts, init_actions, deferred_init,
                changes, root_node, collections, self.hosted_effects if is_root else (),
            ),
        )
        return prop_decls, all_state, derived_decls, callback_decls, used_consts, root_node


def lower_react_app_to_ir(
    model: ReactAppModel,
    *,
    registry: Registry | None = None,
    output_dir: Path | None = None,
    extra_css: list[str | Path] | None = None,
    assume_hover: bool = True,
    base_url: str = "/",
    materialize_collections: bool = False,
    asset_path: Callable[[Path], str] | None = None,
) -> IRDocument:
    """Lower a shared ReactAppModel into a framework-agnostic Reactive IRDocument."""
    reg = registry or Registry()
    diagnostics = list(model.diagnostics)
    if asset_path is None:
        def asset_path(path):
            return format_slint_asset_path(path, output_dir)

    def _diag(message: str, span: SourceSpan | None) -> None:
        diagnostics.append(
            Diagnostic(
                "warning",
                message,
                source=span.file if span else None,
                line=span.line if span else None,
                column=span.column if span else None,
            )
        )

    skip_reducer_desugar = {model.root_component} if (materialize_collections and model.root_component) else frozenset()
    model = desugar_reducers(model, _diag, skip_components=skip_reducer_desugar)
    struct_registry = StructRegistry(share_equivalent_models=True, rust_collections=materialize_collections)
    for s_name, s_fields in model.type_aliases.items():
        struct_registry.add_named_schema(s_name, s_fields)
    const_decls: dict[str, tuple[IRConstDecl, IRExpr, IRType]] = {}

    const_env = JSLoweringEnv(struct_registry=struct_registry, collection_target=materialize_collections)
    for k, path in model.asset_bindings.items():
        const_env.local_exprs[k] = (IRAssetExpr(asset_path(path)), IRType.image())
    for c_name, (c_expr, _) in model.module_constants.items():
        if isinstance(c_expr, (ReactElementNode, ReactFragmentNode)):
            continue
        ir_e, ir_t = lower_js_expr(c_expr, const_env, struct_hint=c_name)
        if not contains_unsupported(ir_e) and struct_registry.is_resolved(ir_t):
            const_decls[c_name] = (IRConstDecl(c_name, ir_t, ir_e), ir_e, ir_t)
            const_env.local_exprs[c_name] = (IRVarRefExpr("const", c_name), ir_t)

    model = replace(model, components={name: _discover_props(comp) for name, comp in model.components.items()})
    params = {name: comp.params for name, comp in model.components.items()}

    def warn(message: str, key: tuple[str, str]) -> None:
        name, prop = key
        comp = model.components.get(name)
        span = next((p.span for p in params.get(name, ()) if p.name == prop), comp.span if comp else None)
        diagnostics.append(Diagnostic("warning", message, source=span.file if span else None,
                                      line=span.line if span else None, column=span.column if span else None))

    bindings = {k: (IRVarRefExpr("const", k), t) for k, (_, _, t) in const_decls.items()}
    bindings.update({k: (IRAssetExpr(asset_path(v)), IRType.image()) for k, v in model.asset_bindings.items()})
    types = infer_react_types(model, params, struct_registry, bindings, warn, collection_target=materialize_collections)
    lowerer = _ComponentLowerer(
        model=model,
        registry=reg,
        asset_path=asset_path,
        struct_registry=struct_registry,
        const_decls=const_decls,
        types=types,
        params=params,
        diagnostics=diagnostics,
        materialize_collections=materialize_collections,
    )

    ir_components: list[IRComponent] = []
    used_structs: set[str] = set()
    lowerer.external_structs = used_structs  # type: ignore[attr-defined]
    # Lower non-root components first so their callback signatures are registered for parent call sites.
    for name, c_def in model.components.items():
        if name == model.root_component:
            continue
        p_d, s_d, d_d, cb_d, co_d, c_root = lowerer.lower_component(c_def, is_root=False)
        for decl in (*p_d, *s_d, *d_d, *co_d):
            _collect_referenced_structs(decl.value_type, used_structs, struct_registry)
        ir_components.append(
            IRComponent(
                name=name,
                root=c_root,
                props=p_d,
                state=s_d,
                derived=d_d,
                callbacks=cb_d,
                constants=co_d,
                init_actions=lowerer.component_inits[name],
                property_changes=lowerer.component_changes[name],
                deferred_init_actions=lowerer.component_deferred_inits[name],
                exported=c_def.exported,
                functions=lowerer.component_functions[name],
            )
        )

    if model.root_component and model.root_component in model.components:
        r_p, r_s, r_d, r_cb, r_co, r_root = lowerer.lower_component(
            model.components[model.root_component], is_root=True
        )
    else:
        r_p, r_s, r_d, r_cb, r_co = [], [], [], [], []
        r_root = IRNode(
            tag="body",
            role="container",
            strategy=ConversionStrategy.COMPOSITE,
        )
        if not model.root_component:
            diagnostics.append(
                Diagnostic(level="warning", message="no React root component found to lower")
            )

    ir_doc = IRDocument(
        title=model.title,
        root=r_root,
        diagnostics=diagnostics,
        init_actions=lowerer.component_inits.get(model.root_component or "", []),
        property_changes=lowerer.component_changes.get(model.root_component or "", []),
        deferred_init_actions=lowerer.component_deferred_inits.get(model.root_component or "", []),
        functions=lowerer.component_functions.get(model.root_component or "", []),
        components=ir_components,
        state=r_s,
        props=r_p,
        derived=r_d,
        callbacks=r_cb,
        constants=r_co,
        web_root=model.web_root,
        public_dir=model.public_dir,
        base_url=base_url,
        collection_derivations=lowerer.collection_derivations,
        reducers=lowerer.reducer_decls,
        hosted_effects=lowerer.hosted_effects,
        source_span=model.components[model.root_component].span if model.root_component in model.components else None,
    )

    for value in (ir_doc.root, ir_doc.components, ir_doc.props, ir_doc.state, ir_doc.derived,
                  ir_doc.callbacks, ir_doc.constants, ir_doc.init_actions, ir_doc.functions, ir_doc.property_changes, ir_doc.deferred_init_actions,
                  ir_doc.collection_derivations, ir_doc.hosted_effects):
        _find_used_structs(value, used_structs, struct_registry)
    ir_doc.structs = [st for st in struct_registry.all_structs() if st.name in used_structs]
    shapes: dict[tuple, str] = {}
    aliases: dict[str, str] = {}
    for st in ir_doc.structs:
        canonical = shapes.setdefault(struct_registry.shape(IRType.struct_ref(st.name)), st.name)
        if canonical != st.name:
            aliases[st.name] = canonical
    if aliases:
        ir_doc.structs = [st for st in ir_doc.structs if st.name not in aliases]
        ir_doc = _rename_structs(ir_doc, aliases)

    # Combine CSS from HTML links, inline <style>, JS/TS CSS imports, explicit --css,
    # and auto-discovered compiled Tailwind CSS when @import "tailwindcss" is present.
    from ..vite import discover_compiled_tailwind_css, has_tailwind_import

    css_chunks: list[str] = list(model.inline_css)
    for css_path in model.css_files:
        try:
            css_chunks.append(css_path.read_text(encoding="utf-8"))
        except OSError as exc:
            ir_doc.diagnostics.append(
                Diagnostic(level="warning", message=f"failed to read CSS file {css_path}: {exc}")
            )

    if extra_css:
        for raw_p in extra_css:
            ep = Path(raw_p).resolve()
            if ep.is_file():
                try:
                    css_chunks.append(ep.read_text(encoding="utf-8"))
                    ir_doc.diagnostics.append(
                        Diagnostic(
                            level="info",
                            message=f"using explicit stylesheet override: {ep}",
                            source=str(ep),
                        )
                    )
                except OSError as exc:
                    ir_doc.diagnostics.append(
                        Diagnostic(level="warning", message=f"failed to read --css file {ep}: {exc}")
                    )
            else:
                ir_doc.diagnostics.append(
                    Diagnostic(level="warning", message=f"--css file not found: {ep}")
                )
    elif any(has_tailwind_import(chunk) for chunk in css_chunks):
        discovered, disc_diags = discover_compiled_tailwind_css(
            model.web_root,
            source_files=list(model.css_files),
            base_url=base_url,
        )
        ir_doc.diagnostics.extend(disc_diags)
        for dp in discovered:
            try:
                css_chunks.append(dp.read_text(encoding="utf-8"))
            except OSError as exc:
                ir_doc.diagnostics.append(
                    Diagnostic(
                        level="warning",
                        message=f"failed to read compiled Tailwind stylesheet {dp}: {exc}",
                    )
                )

    combined_css = "\n".join(css_chunks)
    if combined_css.strip():
        apply_css_to_ir(ir_doc, combined_css, registry=reg, assume_hover=assume_hover)

        def _clear_cond_styles(n: Any) -> None:
            if hasattr(n, "conditional_styles"):
                n.conditional_styles = []
            for ch in getattr(n, "children", []):
                _clear_cond_styles(ch)
            if isinstance(n, IRConditionalNode):
                for ch in n.then_children:
                    _clear_cond_styles(ch)
                for ch in n.else_children:
                    _clear_cond_styles(ch)
            if isinstance(n, IRRepeatNode):
                _clear_cond_styles(n.template)

        _clear_cond_styles(ir_doc.root)
        for comp in ir_doc.components:
            _clear_cond_styles(comp.root)
        resolve_dynamic_classes_on_ir(
            ir_doc,
            extra_css_text=combined_css,
            registry=reg,
            assume_hover=assume_hover,
        )

    return ir_doc
