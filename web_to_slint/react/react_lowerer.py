from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..assets import format_slint_asset_path, is_remote_url, resolve_web_asset
from ..ir import (
    ConversionStrategy,
    Diagnostic,
    IRBinaryExpr,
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
    IRListLiteralExpr,
    IRLiteralExpr,
    IRNode,
    IRPropDecl,
    IRRepeatNode,
    IRSlotNode,
    IRStateDecl,
    IRStruct,
    IRStructField,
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
    JSVarDecl,
    SourceSpan,
)
from ..javascript.struct_types import (
    StructRegistry,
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
from .react_ast import (
    ReactAppModel,
    ReactChild,
    ReactComponentDef,
    ReactElementNode,
    ReactExpr,
    ReactExprChild,
    ReactFragmentNode,
    ReactPropParam,
    ReactTextNode,
)
from .state_model import HandlerBatchSummary, HandlerStateEnv, lower_react_event_handler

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


def _infer_constant_expr(
    expr: JSExpr,
    asset_bindings: dict[str, Path],
    output_dir: Path | None,
    struct_registry: StructRegistry,
    struct_hint_name: str,
) -> tuple[IRExpr, IRType] | None:
    if isinstance(expr, JSLiteral):
        if expr.kind == "int":
            return IRLiteralExpr(int(expr.value or 0), IRType.int()), IRType.int()
        if expr.kind == "float":
            return IRLiteralExpr(float(expr.value or 0.0), IRType.float()), IRType.float()
        if expr.kind == "string":
            return IRLiteralExpr(str(expr.value or ""), IRType.string()), IRType.string()
        if expr.kind == "bool":
            return IRLiteralExpr(bool(expr.value), IRType.bool()), IRType.bool()
        if expr.kind in ("null", "undefined"):
            return IRLiteralExpr(None, IRType.unknown()), IRType.unknown()
    if isinstance(expr, JSUnaryExpr) and expr.op in ("-", "+") and isinstance(expr.arg, JSLiteral):
        if expr.arg.kind == "int":
            val = int(expr.arg.value or 0)
            return IRLiteralExpr(-val if expr.op == "-" else val, IRType.int()), IRType.int()
        if expr.arg.kind == "float":
            val_f = float(expr.arg.value or 0.0)
            return IRLiteralExpr(-val_f if expr.op == "-" else val_f, IRType.float()), IRType.float()
    if isinstance(expr, JSIdent) and expr.name in asset_bindings:
        fmt = format_slint_asset_path(asset_bindings[expr.name], output_dir)
        return IRAssetExpr(fmt), IRType.image()
    if isinstance(expr, JSObjectLiteral):
        fields_expr: dict[str, IRExpr] = {}
        fields_type: dict[str, IRType] = {}
        for k, v in expr.entries:
            if k is None or isinstance(v, JSSpreadElement):
                return None
            sub = _infer_constant_expr(v, asset_bindings, output_dir, struct_registry, f"{struct_hint_name}_{k}")
            if sub is None:
                return None
            fields_expr[k] = sub[0]
            fields_type[k] = sub[1]
        s_name = _register_struct(struct_hint_name, fields_type, struct_registry)
        return IRStructLiteralExpr(s_name, fields_expr), IRType.struct_ref(s_name)
    if isinstance(expr, JSArrayLiteral):
        if any(isinstance(el, JSSpreadElement) for el in expr.elements):
            return None
        if not expr.elements:
            return IRListLiteralExpr([], IRType.unknown()), IRType.list_of(IRType.unknown())
        if all(isinstance(el, JSObjectLiteral) for el in expr.elements):
            all_keys: list[str] = []
            merged_types: dict[str, IRType] = {}
            rows: list[dict[str, IRExpr]] = []
            key_set_ref: set[str] | None = None
            for el in expr.elements:
                assert isinstance(el, JSObjectLiteral)
                row_map: dict[str, IRExpr] = {}
                for k, v in el.entries:
                    if k is None or isinstance(v, JSSpreadElement):
                        return None
                    sub = _infer_constant_expr(v, asset_bindings, output_dir, struct_registry, f"{struct_hint_name}_{k}")
                    if sub is None:
                        return None
                    row_map[k] = sub[0]
                    if k not in merged_types:
                        all_keys.append(k)
                        merged_types[k] = sub[1]
                    else:
                        merged_types[k] = unify_types(merged_types[k], sub[1])
                if key_set_ref is None:
                    key_set_ref = set(row_map.keys())
                elif set(row_map.keys()) != key_set_ref:
                    return None
                rows.append(row_map)
            s_name = _register_struct(struct_hint_name, {k: merged_types[k] for k in all_keys}, struct_registry)
            items = [IRStructLiteralExpr(s_name, r) for r in rows]
            return IRListLiteralExpr(items, IRType.struct_ref(s_name)), IRType.list_of(IRType.struct_ref(s_name))
        items_out: list[IRExpr] = []
        elem_t: IRType | None = None
        for el in expr.elements:
            sub = _infer_constant_expr(el, asset_bindings, output_dir, struct_registry, f"{struct_hint_name}Item")
            if sub is None:
                return None
            items_out.append(sub[0])
            elem_t = sub[1] if elem_t is None else unify_types(elem_t, sub[1])
        et = elem_t or IRType.unknown()
        return IRListLiteralExpr(items_out, et), IRType.list_of(et)
    return None


def _register_struct(
    hint: str,
    field_types: dict[str, IRType],
    struct_registry: StructRegistry,
) -> str:
    return struct_registry.register_inferred(hint, field_types)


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


def _infer_prop_types_from_calls(
    model: ReactAppModel,
    struct_registry: StructRegistry,
    output_dir: Path | None,
    registry: Registry,
) -> dict[str, dict[str, IRType]]:
    """Collect coarse prop type hints from parent JSX call sites (before lowering)."""
    call_prop_types: dict[str, dict[str, IRType]] = {}

    def _guess_expr(e: ReactExpr) -> IRType:
        if isinstance(e, JSLiteral):
            return {
                "int": IRType.int(),
                "float": IRType.float(),
                "string": IRType.string(),
                "bool": IRType.bool(),
            }.get(e.kind, IRType.unknown())
        if isinstance(e, JSIdent) and e.name in model.asset_bindings:
            return IRType.image()
        if isinstance(e, JSIdent) and e.name in model.module_constants:
            c_res = _infer_constant_expr(
                model.module_constants[e.name][0],
                model.asset_bindings,
                output_dir,
                struct_registry,
                e.name,
            )
            if c_res is not None:
                return c_res[1]
        if isinstance(e, JSArrowFunc):
            return IRType.void()
        return IRType.unknown()

    def _visit(child: ReactChild | None, local_state_types: dict[str, IRType]) -> None:
        if isinstance(child, ReactFragmentNode):
            for c in child.children:
                _visit(c, local_state_types)
        elif isinstance(child, ReactElementNode):
            if child.is_component and child.tag in model.components:
                bucket = call_prop_types.setdefault(child.tag, {})
                for pk, pv in child.props.items():
                    if pk == "children":
                        continue
                    if isinstance(pv, JSIdent) and pv.name in local_state_types:
                        t = local_state_types[pv.name]
                    else:
                        t = _guess_expr(pv)
                    if t.kind != "unknown":
                        bucket[pk] = unify_types(bucket[pk], t) if pk in bucket else t
            for c in child.children:
                _visit(c, local_state_types)
            for pv in child.props.values():
                if isinstance(pv, (ReactElementNode, ReactFragmentNode)):
                    _visit(pv, local_state_types)
        elif isinstance(child, ReactExprChild):
            e = child.expr
            if isinstance(e, JSTernaryExpr):
                if isinstance(e.consequent, (ReactElementNode, ReactFragmentNode)):
                    _visit(e.consequent, local_state_types)
                if isinstance(e.alternate, (ReactElementNode, ReactFragmentNode)):
                    _visit(e.alternate, local_state_types)
            elif isinstance(e, JSBinaryExpr) and isinstance(e.right, (ReactElementNode, ReactFragmentNode)):
                _visit(e.right, local_state_types)
            elif isinstance(e, JSCallExpr) and isinstance(e.callee, JSMemberExpr) and e.callee.prop == "map":
                if e.args and isinstance(e.args[0], JSArrowFunc):
                    b = e.args[0].body
                    if isinstance(b, (ReactElementNode, ReactFragmentNode)):
                        _visit(b, local_state_types)

    for comp in model.components.values():
        st_types: dict[str, IRType] = {}
        for h in comp.state_hooks:
            t = h.type_hint or _guess_expr(h.initial_expr)
            if isinstance(h.initial_expr, JSLiteral) and h.initial_expr.kind == "int":
                t = IRType.int()
            st_types[h.state_name] = t
        for ret in comp.returns:
            _visit(ret.value, st_types)
    return call_prop_types


def _collect_props_object_params(comp: ReactComponentDef) -> list[ReactPropParam]:
    """Infer ReactPropParam entries when a component uses a single `props` parameter."""
    obj_name = comp.props_object_name
    if not obj_name or comp.params:
        return list(comp.params)
    seen: list[str] = []

    def _rec_expr(e: Any) -> None:
        if isinstance(e, JSMemberExpr) and not e.computed:
            if isinstance(e.obj, JSIdent) and e.obj.name == obj_name:
                if e.prop not in seen:
                    seen.append(e.prop)
                return
            _rec_expr(e.obj)
        elif isinstance(e, JSCallExpr):
            _rec_expr(e.callee)
            for a in e.args:
                _rec_expr(a)
        elif isinstance(e, JSBinaryExpr):
            _rec_expr(e.left)
            _rec_expr(e.right)
        elif isinstance(e, JSUnaryExpr):
            _rec_expr(e.arg)
        elif isinstance(e, JSTernaryExpr):
            _rec_expr(e.test)
            _rec_expr(e.consequent)
            _rec_expr(e.alternate)
        elif isinstance(e, JSTemplateLiteral):
            for p in e.parts:
                if not isinstance(p, str):
                    _rec_expr(p)
        elif isinstance(e, JSArrayLiteral):
            for el in e.elements:
                _rec_expr(el)
        elif isinstance(e, JSObjectLiteral):
            for _, v in e.entries:
                _rec_expr(v)
        elif isinstance(e, JSArrowFunc):
            if isinstance(e.body, list):
                for st in e.body:
                    _rec_stmt(st)
            else:
                _rec_expr(e.body)
        elif isinstance(e, ReactElementNode):
            for pv in e.props.values():
                _rec_expr(pv)
            if e.key_expr is not None:
                _rec_expr(e.key_expr)
            for ch in e.children:
                _rec_child(ch)
        elif isinstance(e, ReactFragmentNode):
            for ch in e.children:
                _rec_child(ch)

    def _rec_child(ch: ReactChild | None) -> None:
        if isinstance(ch, ReactExprChild):
            _rec_expr(ch.expr)
        elif isinstance(ch, (ReactElementNode, ReactFragmentNode)):
            _rec_expr(ch)

    def _rec_stmt(st: Any) -> None:
        for attr in ("init", "expr", "test", "value"):
            if hasattr(st, attr):
                v = getattr(st, attr)
                if v is not None:
                    _rec_expr(v)
        for attr in ("consequent", "alternate", "body"):
            if hasattr(st, attr):
                v = getattr(st, attr)
                if isinstance(v, list):
                    for sub in v:
                        _rec_stmt(sub)

    for h in comp.state_hooks:
        _rec_expr(h.initial_expr)
    for st in comp.local_stmts:
        _rec_stmt(st)
    for fn in comp.helpers.values():
        _rec_stmt(fn)
    for ret in comp.returns:
        if ret.condition is not None:
            _rec_expr(ret.condition)
        _rec_child(ret.value)

    return [
        ReactPropParam(
            name=p_nm,
            local_name=p_nm,
            type_hint=comp.props_type_hints.get(p_nm),
            callback_param_types=comp.callback_type_hints[p_nm][0]
            if p_nm in comp.callback_type_hints
            else None,
            callback_return_type=comp.callback_type_hints[p_nm][1]
            if p_nm in comp.callback_type_hints
            else None,
            is_children=(p_nm == "children"),
            span=comp.span,
        )
        for p_nm in seen
    ]


def _collect_referenced_structs(t: IRType, out: set[str], reg: StructRegistry) -> None:
    if t.kind == "list" and t.element_type is not None:
        _collect_referenced_structs(t.element_type, out, reg)
    elif t.kind == "struct" and t.struct_name and t.struct_name not in out:
        out.add(t.struct_name)
        st = reg.get(t.struct_name)
        if st is not None:
            for f in st.fields:
                _collect_referenced_structs(f.field_type, out, reg)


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
        output_dir: Path | None,
        struct_registry: StructRegistry,
        const_decls: dict[str, tuple[IRConstDecl, IRExpr, IRType]],
        inferred_call_props: dict[str, dict[str, IRType]],
        diagnostics: list[Diagnostic],
    ):
        self.model = model
        self.registry = registry
        self.output_dir = output_dir
        self.struct_registry = struct_registry
        self.const_decls = const_decls
        self.inferred_call_props = inferred_call_props
        self.diagnostics = diagnostics
        self.seen_diags: set[tuple[str, str | None, int | None, int | None, str]] = set()
        self.comp_callback_info: dict[str, dict[str, tuple[list[IRType], IRType | None]]] = {}
        self.comp_multi_cb_paths: dict[str, list[tuple[list[str], SourceSpan | None]]] = {}
        self.observed_prop_types: dict[str, dict[str, IRType]] = {}
        self.defaulted_props: dict[str, set[str]] = {}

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

    def _infer_state_type(
        self,
        init_expr: JSExpr,
        hint: IRType | None,
        state_name: str = "State",
    ) -> tuple[IRExpr, IRType]:
        if hint is not None:
            self.struct_registry.materialize_type(hint)
        if isinstance(init_expr, JSLiteral):
            if init_expr.kind == "int":
                return IRLiteralExpr(int(init_expr.value or 0), IRType.int()), IRType.int()
            if init_expr.kind == "float":
                return IRLiteralExpr(float(init_expr.value or 0.0), IRType.float()), IRType.float()
            if init_expr.kind == "string":
                return IRLiteralExpr(str(init_expr.value or ""), IRType.string()), IRType.string()
            if init_expr.kind == "bool":
                return IRLiteralExpr(bool(init_expr.value), IRType.bool()), IRType.bool()
            if init_expr.kind in ("null", "undefined") and hint is not None:
                return IRLiteralExpr(None, hint), hint
        # Typed empty array literal: e.g. `useState<TodoItem[]>([])`
        if isinstance(init_expr, JSArrayLiteral) and not init_expr.elements:
            if (
                hint is not None
                and hint.kind == "list"
                and hint.element_type is not None
                and hint.element_type.kind != "unknown"
            ):
                return IRListLiteralExpr([], hint.element_type), hint
            return IRListLiteralExpr([], IRType.unknown()), IRType.list_of(IRType.unknown())
        # Match scalar `useState<number>(0)`: keep pure-integer `useState<number[]>([int...])` as
        # `[int]` initially so `_promote_float_react_states` promotes to `[float]` only when
        # fractional/division updates occur (TSX/bundle parity and Slint 1.19.1 Rust safety).
        if (
            isinstance(init_expr, JSArrayLiteral)
            and init_expr.elements
            and hint is not None
            and hint.kind == "list"
            and hint.element_type is not None
            and hint.element_type.kind == "float"
            and all(isinstance(el, JSLiteral) and el.kind == "int" for el in init_expr.elements)
        ):
            int_items = [
                IRLiteralExpr(int(el.value or 0), IRType.int())
                for el in init_expr.elements
                if isinstance(el, JSLiteral)
            ]
            return IRListLiteralExpr(int_items, IRType.int()), IRType.list_of(IRType.int())
        # Structured state with explicit TS hint or spread expressions uses shared lower_js_expr.
        if isinstance(init_expr, (JSObjectLiteral, JSArrayLiteral)) and (
            hint is not None
            or (
                isinstance(init_expr, JSObjectLiteral)
                and any(k is None or isinstance(v, JSSpreadElement) for k, v in init_expr.entries)
            )
            or (
                isinstance(init_expr, JSArrayLiteral)
                and any(isinstance(el, JSSpreadElement) for el in init_expr.elements)
            )
        ):
            tmp_env = JSLoweringEnv(
                const_vars={k: t for k, (_, _, t) in self.const_decls.items()},
                diagnostics=self.diagnostics,
                seen_diagnostics=self.seen_diags,
                struct_registry=self.struct_registry,
            )
            for k, (_, _, t) in self.const_decls.items():
                tmp_env.local_exprs[k] = (IRVarRefExpr("const", k), t)
            for a_nm, a_path in self.model.asset_bindings.items():
                fmt_a = format_slint_asset_path(a_path, self.output_dir)
                tmp_env.local_exprs[a_nm] = (IRAssetExpr(fmt_a), IRType.image())
            val_ir, val_t = lower_js_expr(
                init_expr, tmp_env, expected_type=hint, struct_hint=state_name
            )
            if not contains_unsupported(val_ir) and val_t.kind != "unknown":
                return val_ir, val_t
            t = hint or IRType.unknown()
            return IRUnsupportedExpr(str(init_expr)[:60], "unsupported useState initializer", t, reported=True), t
        res = _infer_constant_expr(
            init_expr, self.model.asset_bindings, self.output_dir, self.struct_registry, state_name
        )
        if res is not None:
            if hint is not None and res[1].kind == "int" and hint.kind == "float":
                return res[0], IRType.int()
            return res
        t = hint or IRType.unknown()
        return IRUnsupportedExpr(str(init_expr)[:60], "unsupported useState initializer", t, reported=True), t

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
        for h_name, h_span in comp.unsupported_hooks:
            self.diag(
                "warning",
                f"unsupported React hook '{h_name}()' in component '{comp.name}'",
                h_span,
            )

        state_decls: list[IRStateDecl] = []
        state_order: list[str] = []
        state_types: dict[str, IRType] = {}
        setter_to_state: dict[str, str] = {}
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
        callback_names: set[str] = set()
        cb_sigs: dict[str, tuple[list[IRType], IRType | None]] = {}
        local_to_prop_name: dict[str, str] = {}
        call_hints = self.inferred_call_props.get(comp.name, {})
        effective_params = _collect_props_object_params(comp)

        for pp in effective_params:
            if pp.is_children:
                continue
            is_cb = (
                pp.callback_param_types is not None
                or pp.name in comp.callback_type_hints
                or (pp.name.startswith("on") and len(pp.name) > 2 and pp.name[2].isupper())
            )
            if is_cb:
                p_types = pp.callback_param_types or (
                    comp.callback_type_hints[pp.name][0] if pp.name in comp.callback_type_hints else []
                )
                r_type = pp.callback_return_type or (
                    comp.callback_type_hints[pp.name][1] if pp.name in comp.callback_type_hints else None
                )
                callback_decls.append(IRCallbackDecl(pp.name, list(p_types), r_type))
                callback_names.add(pp.name)
                cb_sigs[pp.name] = (list(p_types), r_type)
                local_to_prop_name[pp.local_name] = pp.name
            else:
                def_ir: IRExpr | None = None
                def_t = IRType.unknown()
                if pp.default_expr is not None:
                    res = _infer_constant_expr(
                        pp.default_expr,
                        self.model.asset_bindings,
                        self.output_dir,
                        self.struct_registry,
                        pp.name,
                    )
                    if res is not None:
                        def_ir, def_t = res
                p_type = pp.type_hint or call_hints.get(pp.name) or def_t
                if pp.type_hint and pp.type_hint.kind == "float" and def_t.kind == "int":
                    p_type = IRType.int()
                if p_type.kind == "unknown":
                    p_type = IRType.string()
                    self.defaulted_props.setdefault(comp.name, set()).add(pp.name)
                    self.diag(
                        "info",
                        f"prop '{pp.name}' on component '{comp.name}' defaulted to string type",
                        pp.span,
                    )
                prop_decls.append(IRPropDecl(pp.name, p_type, def_ir, visibility="in"))
                prop_bindings[pp.local_name] = (IRVarRefExpr("prop", pp.name), p_type)
                if pp.local_name != pp.name:
                    prop_bindings[pp.name] = (IRVarRefExpr("prop", pp.name), p_type)

        self.comp_callback_info[comp.name] = cb_sigs

        # First pass for state hooks (preserving declaration order); retry untyped `useState([])`
        # after scalar states are registered so setter payloads referencing e.g. `nextId`/`draft` infer cleanly.
        deferred_empty_hooks: list[int] = []
        for h_idx, hook in enumerate(comp.state_hooks):
            init_ir, s_type = self._infer_state_type(
                hook.initial_expr, hook.type_hint, state_name=hook.state_name
            )
            if (
                s_type.kind == "list"
                and (s_type.element_type is None or s_type.element_type.kind == "unknown")
                and isinstance(hook.initial_expr, JSArrayLiteral)
                and not hook.initial_expr.elements
                and hook.type_hint is None
            ):
                deferred_empty_hooks.append(h_idx)
            elif s_type.kind == "unknown" or (
                s_type.kind == "list"
                and (s_type.element_type is None or s_type.element_type.kind == "unknown")
            ):
                self.diag(
                    "warning",
                    f"could not infer Slint type for useState '{hook.state_name}' in '{comp.name}'",
                    hook.span,
                )
            state_decls.append(IRStateDecl(hook.state_name, s_type, init_ir, visibility="in-out"))
            state_order.append(hook.state_name)
            state_types[hook.state_name] = s_type
            setter_to_state[hook.setter_name] = hook.state_name

        for h_idx in deferred_empty_hooks:
            hook = comp.state_hooks[h_idx]
            inferred_list_t = _infer_empty_state_array_type(
                comp,
                hook.state_name,
                hook.setter_name,
                state_types,
                prop_bindings,
                self.const_decls,
                self.struct_registry,
            )
            if inferred_list_t is not None and inferred_list_t.element_type is not None:
                state_decls[h_idx] = IRStateDecl(
                    hook.state_name,
                    inferred_list_t,
                    IRListLiteralExpr([], inferred_list_t.element_type),
                    visibility="in-out",
                )
                state_types[hook.state_name] = inferred_list_t
            else:
                self.diag(
                    "warning",
                    f"could not infer Slint type for useState '{hook.state_name}' in '{comp.name}'",
                    hook.span,
                )

        # Numeric promotion pre-scan (int -> float) so TSX and stripped production bundles
        # agree on fractional/division updates without altering pure-integer counters or shared schemas.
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
            const_vars={k: t for k, (_, _, t) in self.const_decls.items()},
            diagnostics=self.diagnostics,
            seen_diagnostics=self.seen_diags,
            struct_registry=self.struct_registry,
        )
        for k, (_, _, t) in self.const_decls.items():
            js_env.local_exprs[k] = (IRVarRefExpr("const", k), t)
        for a_nm, a_path in self.model.asset_bindings.items():
            fmt_a = format_slint_asset_path(a_path, self.output_dir)
            js_env.local_exprs[a_nm] = (IRAssetExpr(fmt_a), IRType.image())
        for p_nm, (p_e, p_t) in prop_bindings.items():
            js_env.local_exprs[p_nm] = (p_e, p_t)
        for s_nm, s_t in state_types.items():
            js_env.local_exprs[s_nm] = (IRVarRefExpr("state", s_nm), s_t)

        # Lower pure local const declarations to IRDerivedDecl (and track derived `.filter()` views).
        derived_decls: list[IRDerivedDecl] = []
        derived_bindings: dict[str, tuple[IRExpr, IRType]] = {}
        local_jsx_vars: dict[str, ReactChild] = {}
        filtered_list_vars: dict[str, tuple[IRExpr, IRType, str, dict[int, Any], JSExpr, SourceSpan | None]] = {}
        for st in comp.local_stmts:
            if isinstance(st, JSDestructVarDecl):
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
                    derived_decls.append(IRDerivedDecl(b_nm, b_t, b_ir, visibility="private"))
                    derived_bindings[b_nm] = (IRVarRefExpr("derived", b_nm), b_t)
                    js_env.local_exprs[b_nm] = (IRVarRefExpr("derived", b_nm), b_t)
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
                if contains_unsupported(val_ir) or val_t.kind == "unknown":
                    self.diag(
                        "warning",
                        f"unsupported local declaration '{st.name}' in component '{comp.name}'",
                        st.span,
                    )
                    continue
                derived_decls.append(IRDerivedDecl(st.name, val_t, val_ir, visibility="private"))
                derived_bindings[st.name] = (IRVarRefExpr("derived", st.name), val_t)
                js_env.local_exprs[st.name] = (IRVarRefExpr("derived", st.name), val_t)
            else:
                self.diag(
                    "warning",
                    f"unsupported statement in component '{comp.name}' body",
                    getattr(st, "span", comp.span),
                )

        # Combined helpers (component-local override module-local).
        helpers: dict[str, JSFuncDecl | JSArrowFunc] = dict(self.model.module_functions)
        helpers.update(comp.helpers)

        ownership_report = analyze_component_collection_ownership(
            comp=comp,
            state_types=state_types,
            setter_to_state=setter_to_state,
            prop_names={p.name for p in prop_decls},
            callback_names=callback_names,
            model=self.model,
            struct_registry=self.struct_registry,
        )

        state_env = HandlerStateEnv(
            state_order=state_order,
            state_types=state_types,
            setter_to_state=setter_to_state,
            callback_names=callback_names,
            prop_bindings=prop_bindings,
            derived_bindings=derived_bindings,
            helpers=helpers,
            alloc_scratch=_alloc_scratch,
            props_object_name=comp.props_object_name,
            ownership=ownership_report,
        )

        # Determine component-local constants referenced directly.
        used_consts = [d for d, _, _ in self.const_decls.values()]

        def _make_eval(extra_loop: dict[str, tuple[IRExpr, IRType]]):
            def _resolve_struct_member(
                expr: ReactExpr,
            ) -> tuple[IRExpr, IRType] | None:
                if not isinstance(expr, JSMemberExpr) or expr.computed:
                    return None
                base_res = _resolve_struct_member(expr.obj)
                if base_res is None:
                    if isinstance(expr.obj, JSIdent):
                        if expr.obj.name in extra_loop:
                            base_res = extra_loop[expr.obj.name]
                        elif expr.obj.name in prop_bindings:
                            base_res = prop_bindings[expr.obj.name]
                        elif expr.obj.name in state_types:
                            base_res = (IRVarRefExpr("state", expr.obj.name), state_types[expr.obj.name])
                        elif expr.obj.name in self.const_decls:
                            base_res = (IRVarRefExpr("const", expr.obj.name), self.const_decls[expr.obj.name][2])
                if base_res is None:
                    return None
                base_ir, base_t = base_res
                if (
                    isinstance(base_ir, IRVarRefExpr)
                    and base_t.kind == "struct"
                    and base_t.struct_name
                ):
                    st_def = self.struct_registry.get(base_t.struct_name)
                    if st_def is not None:
                        for fld in st_def.fields:
                            if fld.name == expr.prop:
                                return (
                                    IRVarRefExpr(base_ir.scope, base_ir.name, base_ir.field_path + (expr.prop,)),
                                    fld.field_type,
                                )
                return None

            def _eval(expr: ReactExpr, *, is_condition: bool = False) -> tuple[IRExpr, IRType]:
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
                if isinstance(expr, JSIdent) and expr.name in self.model.asset_bindings:
                    fmt = format_slint_asset_path(
                        self.model.asset_bindings[expr.name], self.output_dir
                    )
                    return IRAssetExpr(fmt), IRType.image()
                s_mem = _resolve_struct_member(expr)
                if s_mem is not None:
                    return s_mem
                if isinstance(expr, JSTemplateLiteral):
                    parts_ir: list[str | IRExpr] = []
                    for part in expr.parts:
                        if isinstance(part, str):
                            parts_ir.append(part)
                        else:
                            pir, _ = _eval(part)
                            parts_ir.append(pir)
                    return IRTemplateExpr(parts_ir), IRType.string()
                prev = dict(js_env.local_exprs)
                try:
                    js_env.local_exprs.update(extra_loop)
                    if is_condition:
                        return lower_js_condition(expr, js_env)  # type: ignore[arg-type]
                    return lower_js_expr(expr, js_env)  # type: ignore[arg-type]
                finally:
                    js_env.local_exprs = prev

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
            if isinstance(expr, JSIdent) and expr.name == "children":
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
                            IRBinaryExpr("!=", lhs_ir, zero_lit),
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
            val_ir, _ = ev(expr)
            if contains_unsupported(val_ir):
                self.diag("warning", "unsupported JSX expression", span)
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
                prop_b: dict[str, IRExpr] = {}
                ev_handlers: dict[str, list | IRCallbackHandler] = {}
                cb_summaries: dict[str, HandlerBatchSummary] = {}
                target_cb_info = self.comp_callback_info.get(node.tag, {})
                for pk, pv in node.props.items():
                    if isinstance(pv, JSArrowFunc) or (
                        pk.startswith("on") and len(pk) > 2 and pk[2].isupper()
                    ):
                        params, actions = lower_react_event_handler(
                            pv, state_env, js_env, loop_locals=extra_loop  # type: ignore[arg-type]
                        )
                        cb_summaries[pk] = state_env.last_summary
                        if state_env.last_summary.multi_callback_paths:
                            for p_seq in state_env.last_summary.multi_callback_paths:
                                self.comp_multi_cb_paths.setdefault(comp.name, []).append(
                                    (p_seq, state_env.last_summary.span)
                                )
                        if params:
                            ev_handlers[pk] = IRCallbackHandler(params=params, actions=actions)
                        else:
                            ev_handlers[pk] = actions
                    else:
                        if pk == "style" and isinstance(pv, JSObjectLiteral):
                            continue
                        p_ir, p_t = ev(pv)
                        if not contains_unsupported(p_ir):
                            prop_b[pk] = p_ir
                            if p_t.kind != "unknown":
                                self.observed_prop_types.setdefault(node.tag, {})[pk] = p_t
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
                val_ir, _ = ev(val_expr)
                is_direct_state = (
                    isinstance(val_ir, IRVarRefExpr)
                    and val_ir.scope == "state"
                    and not val_ir.field_path
                )
                if not has_onchange:
                    if not contains_unsupported(val_ir):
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
                    if not contains_unsupported(val_ir):
                        dyn_attrs["value_one_way"] = val_ir

            if is_controlled_checkbox and has_checked_prop:
                chk_ir, _ = ev(node.props["checked"])
                is_direct_state = (
                    isinstance(chk_ir, IRVarRefExpr)
                    and chk_ir.scope == "state"
                    and not chk_ir.field_path
                )
                if not has_onchange:
                    if not contains_unsupported(chk_ir):
                        dyn_attrs["checked_one_way"] = chk_ir
                elif is_direct_state:
                    direct_ok, _ = _is_direct_setter_handler(
                        node.props.get("onChange"), chk_ir.name, setter_to_state
                    )
                    if direct_ok:
                        dyn_attrs["checked"] = chk_ir
                    else:
                        dyn_attrs["checked_one_way"] = chk_ir
                elif not contains_unsupported(chk_ir):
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
                        attrs["src"] = format_slint_asset_path(
                            self.model.asset_bindings[pv.name], self.output_dir
                        )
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
                                attrs["src"] = format_slint_asset_path(resolved_img, self.output_dir)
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
                    attrs[attr_name] = format_slint_asset_path(
                        self.model.asset_bindings[pv.name], self.output_dir
                    )
                else:
                    d_ir, _ = ev(pv)
                    if not contains_unsupported(d_ir):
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
                then_c = _lower_child(br.value, {}) if br.value is not None else []
                acc = [IRConditionalNode(c_ir, then_c, acc)]
            root_children = acc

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

        return prop_decls, all_state, derived_decls, callback_decls, used_consts, root_node


def lower_react_app_to_ir(
    model: ReactAppModel,
    *,
    registry: Registry | None = None,
    output_dir: Path | None = None,
    extra_css: list[str | Path] | None = None,
    assume_hover: bool = True,
    base_url: str = "/",
) -> IRDocument:
    """Lower a shared ReactAppModel into a framework-agnostic Reactive IRDocument."""
    reg = registry or Registry()
    diagnostics = list(model.diagnostics)
    struct_registry = StructRegistry()
    for s_name, s_fields in model.type_aliases.items():
        struct_registry.add_named_schema(s_name, s_fields)
    const_decls: dict[str, tuple[IRConstDecl, IRExpr, IRType]] = {}

    for c_name, (c_expr, c_span) in model.module_constants.items():
        inferred = _infer_constant_expr(
            c_expr, model.asset_bindings, output_dir, struct_registry, c_name
        )
        if inferred is None:
            continue
        ir_e, ir_t = inferred
        if ir_t.kind == "unknown":
            continue
        const_decls[c_name] = (IRConstDecl(c_name, ir_t, ir_e), ir_e, ir_t)

    inferred_call_props = _infer_prop_types_from_calls(model, struct_registry, output_dir, reg)
    lowerer = _ComponentLowerer(
        model=model,
        registry=reg,
        output_dir=output_dir,
        struct_registry=struct_registry,
        const_decls=const_decls,
        inferred_call_props=inferred_call_props,
        diagnostics=diagnostics,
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
                exported=c_def.exported,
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

    # Second pass for child components whose untyped props were defaulted to string before
    # their parent's call-site expressions (e.g. from stripped bundle `useState([])`) were lowered.
    refined_names: set[str] = set()
    for c_name, def_set in lowerer.defaulted_props.items():
        obs = lowerer.observed_prop_types.get(c_name, {})
        for pk, p_t in obs.items():
            if pk in def_set and p_t.kind != "string" and p_t.kind != "unknown":
                lowerer.inferred_call_props.setdefault(c_name, {})[pk] = p_t
                refined_names.add(c_name)
    if refined_names:
        # Clear stale diagnostics from the first pass of refined components, then re-lower them.
        diagnostics[:] = [
            d for d in diagnostics
            if not (d.source and any(c_def.span and d.source == c_def.span.file and d.level == "warning" for cn, c_def in model.components.items() if cn in refined_names))
            and not any(f"on component '{cn}' defaulted to string type" in d.message for cn in refined_names)
        ]
        lowerer.seen_diags = {(d.level, d.source, d.line, d.column, d.message) for d in diagnostics}
        # Re-lower root cleanly only if we want zero stale warnings across all components; here
        # re-lowering refined children updates their IRComponent props & body.
        for idx_c, ir_c in enumerate(ir_components):
            if ir_c.name in refined_names:
                c_def = model.components[ir_c.name]
                p_d, s_d, d_d, cb_d, co_d, c_root = lowerer.lower_component(c_def, is_root=False)
                ir_components[idx_c] = IRComponent(
                    name=ir_c.name,
                    root=c_root,
                    props=p_d,
                    state=s_d,
                    derived=d_d,
                    callbacks=cb_d,
                    constants=co_d,
                    exported=c_def.exported,
                )

    ir_doc = IRDocument(
        title=model.title,
        root=r_root,
        diagnostics=diagnostics,
        structs=struct_registry.all_structs(),
        components=ir_components,
        state=r_s,
        props=r_p,
        derived=r_d,
        callbacks=r_cb,
        constants=r_co,
        web_root=model.web_root,
        public_dir=model.public_dir,
        base_url=base_url,
    )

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
