from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Union

from ..ir import (
    IRExpr,
    IRListLiteralExpr,
    IRType,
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
    JSObjectPattern,
    JSReturnStmt,
    JSSpreadElement,
    JSStmt,
    JSTemplateLiteral,
    JSTernaryExpr,
    JSUnaryExpr,
    JSVarDecl,
    SourceSpan,
    normalize_handler_statements,
    pattern_names,
    static_member_key,
)
from ..javascript.struct_types import StructRegistry
from .react_ast import (
    ReactAppModel,
    ReactChild,
    ReactComponentDef,
    ReactElementNode,
    ReactExpr,
    ReactExprChild,
    ReactFragmentNode,
)

# ---------------------------------------------------------------------------
# Atomic Collection Plan Representation (queued immutable React updates)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ColAppendOp:
    items: list[IRExpr]
    span: SourceSpan | None = None


@dataclass(frozen=True)
class ColPrependOp:
    items: list[IRExpr]
    span: SourceSpan | None = None


@dataclass(frozen=True)
class ColPrependAppendOp:
    before: list[IRExpr]
    after: list[IRExpr]
    span: SourceSpan | None = None


@dataclass(frozen=True)
class ColRemoveAtOp:
    index: IRExpr
    is_float_index: bool = False
    span: SourceSpan | None = None


@dataclass(frozen=True)
class ColInsertAtOp:
    index: IRExpr
    items: list[IRExpr]
    is_float_index: bool = False
    span: SourceSpan | None = None


@dataclass(frozen=True)
class ColReplaceAtOp:
    index: IRExpr
    item_expr: IRExpr
    item_param: str | None = None
    elem_type: IRType | None = None
    is_float_index: bool = False
    span: SourceSpan | None = None


@dataclass(frozen=True)
class ColUpdateFieldsAtOp:
    index: IRExpr
    field_updates: list[tuple[str, IRExpr]]
    item_param: str
    elem_type: IRType
    is_float_index: bool = False
    span: SourceSpan | None = None


@dataclass(frozen=True)
class ColBranchOp:
    condition: IRExpr
    then_plan: CollectionPlan
    else_plan: CollectionPlan


ColOp = Union[
    ColAppendOp,
    ColPrependOp,
    ColPrependAppendOp,
    ColRemoveAtOp,
    ColInsertAtOp,
    ColReplaceAtOp,
    ColUpdateFieldsAtOp,
    ColBranchOp,
]


@dataclass(frozen=True)
class CollectionPlan:
    """Symbolic queue of native mutations representing React collection updates."""

    base: Literal["snapshot", "empty", "literal"] = "snapshot"
    ops: tuple[ColOp, ...] = ()
    literal: IRListLiteralExpr | None = None

    @property
    def is_noop(self) -> bool:
        return self.base == "snapshot" and not self.ops


def plans_equal(a: CollectionPlan, b: CollectionPlan) -> bool:
    return a == b


# ---------------------------------------------------------------------------
# Conservative Symbol-Keyed Ownership & Alias Analysis
# ---------------------------------------------------------------------------


def type_contains_list(
    t: IRType,
    reg: StructRegistry | None,
    seen: set[str] | None = None,
) -> bool:
    """Return True if `t` is a list or a struct containing any nested list field."""
    if t.kind == "list":
        return True
    if t.kind == "nullable" and t.element_type is not None:
        return type_contains_list(t.element_type, reg, seen)
    if t.kind == "struct" and t.struct_name and reg is not None:
        visited = seen if seen is not None else set()
        if t.struct_name in visited:
            return False
        visited.add(t.struct_name)
        st = reg.get(t.struct_name)
        if st is None:
            return False
        return any(type_contains_list(f.field_type, reg, visited) for f in st.fields)
    return False


@dataclass
class CollectionOwnershipReport:
    """Tracks which collection-bearing React states are proven safe to mutate in-place."""

    exclusively_owned: set[str] = field(default_factory=set)
    non_owned_reasons: dict[str, str] = field(default_factory=dict)
    nested_list_states: set[str] = field(default_factory=set)

    def is_owned(self, state_name: str) -> bool:
        return state_name in self.exclusively_owned

    def reason_for(self, state_name: str) -> str:
        return self.non_owned_reasons.get(
            state_name,
            f"collection state '{state_name}' is not proven exclusively owned (aliasing or external reference possible)",
        )


def _fresh_list_or_struct_init(
    expr: JSExpr,
    target_type: IRType | None = None,
    struct_registry: StructRegistry | None = None,
) -> bool:
    """True only when `useState(init)` creates a brand-new unaliased collection."""
    if isinstance(expr, JSArrayLiteral):
        elem_t = target_type.element_type if target_type is not None and target_type.kind == "list" else None
        elem_has_list = elem_t is not None and type_contains_list(elem_t, struct_registry)
        for el in expr.elements:
            if isinstance(el, JSSpreadElement):
                return False
            if isinstance(el, (JSArrayLiteral, JSObjectLiteral)):
                if not _fresh_list_or_struct_init(el, elem_t, struct_registry):
                    return False
            elif elem_has_list:
                # Element type contains a list — identifier/member/call elements may alias!
                return False
        return True
    if isinstance(expr, JSObjectLiteral):
        st_def = (
            struct_registry.get(target_type.struct_name)
            if target_type is not None
            and target_type.kind == "struct"
            and target_type.struct_name
            and struct_registry is not None
            else None
        )
        fld_map = {f.name: f.field_type for f in st_def.fields} if st_def is not None else {}
        for k, v in expr.entries:
            if k is None or isinstance(v, JSSpreadElement):
                return False
            ft = fld_map.get(k)
            if isinstance(v, (JSArrayLiteral, JSObjectLiteral)):
                if not _fresh_list_or_struct_init(v, ft, struct_registry):
                    return False
            elif ft is not None and type_contains_list(ft, struct_registry):
                # List-bearing field initialized from an existing reference may alias!
                return False
            elif ft is None and not isinstance(v, JSLiteral):
                # Unknown field type initialized from non-literal could hold an aliased list.
                return False
        return True
    return False


def _expr_is_pure_scalar_read(expr: JSExpr, target_names: set[str]) -> bool:
    """Return True if `expr` only reads `.length` or scalar fields, never escaping the handle."""
    if isinstance(expr, JSMemberExpr) and not expr.computed:
        if expr.prop == "length" and isinstance(expr.obj, JSIdent) and expr.obj.name in target_names:
            return True
    return False


def _collect_escaped_states(
    expr: ReactExpr,
    tracked: set[str],
    aliases: dict[str, set[str]],
    *,
    allow_root_self: str | None = None,
) -> set[str]:
    """Collect tracked state names whose collection handle may escape via `expr`."""
    out: set[str] = set()

    def _from_ident(name: str) -> set[str]:
        res: set[str] = set()
        if name in tracked:
            res.add(name)
        if name in aliases:
            res.update(aliases[name])
        return res

    def _walk(e: object, *, is_self_update_root: bool = False) -> None:
        if isinstance(e, JSIdent):
            hits = _from_ident(e.name)
            if is_self_update_root and allow_root_self and allow_root_self in hits:
                hits = hits - {allow_root_self}
            out.update(hits)
            return
        if isinstance(e, JSSpreadElement):
            _walk(e.argument, is_self_update_root=is_self_update_root)
            return
        if isinstance(e, JSArrayLiteral):
            # Only top-level `setItems([...items, x])` / `setItems([...items.slice(...), ...])`
            # may reference `allow_root_self` without escaping it into another collection.
            for el in e.elements:
                if is_self_update_root and isinstance(el, JSSpreadElement):
                    _walk(el.argument, is_self_update_root=True)
                else:
                    _walk(el, is_self_update_root=False)
            return
        if isinstance(e, JSObjectLiteral):
            for k, v in e.entries:
                if k is None and isinstance(v, JSSpreadElement):
                    # Shallow spread copies nested list references verbatim!
                    _walk(v.argument, is_self_update_root=False)
                else:
                    _walk(v, is_self_update_root=False)
            return
        if isinstance(e, JSMemberExpr):
            if not e.computed and e.prop == "length":
                # Scalar length read does not escape the collection handle.
                return
            if e.computed:
                # Indexing may escape a nested list or struct handle if the result is used as a value.
                _walk(e.obj, is_self_update_root=False)
                if e.index_expr is not None:
                    _walk(e.index_expr, is_self_update_root=False)
                return
            _walk(e.obj, is_self_update_root=False)
            return
        if isinstance(e, JSTernaryExpr):
            _walk(e.consequent, is_self_update_root=is_self_update_root)
            _walk(e.alternate, is_self_update_root=is_self_update_root)
            return
        if isinstance(e, JSBinaryExpr):
            if e.op in ("||", "&&"):
                _walk(e.left, is_self_update_root=False)
                _walk(e.right, is_self_update_root=False)
            return
        if isinstance(e, JSCallExpr):
            if isinstance(e.callee, JSMemberExpr) and not e.callee.computed:
                if e.callee.prop in ("map", "filter", "some", "every", "findIndex", "includes", "indexOf", "join"):
                    if not (is_self_update_root and e.callee.prop in ("map", "filter")):
                        return
                    for a in e.args:
                        if isinstance(a, JSArrowFunc):
                            continue
                        _walk(a, is_self_update_root=False)
                    return
                if e.callee.prop in ("slice", "concat", "find", "at"):
                    if is_self_update_root and e.callee.prop in ("slice", "concat"):
                        _walk(e.callee.obj, is_self_update_root=True)
                        for a in e.args:
                            _walk(a, is_self_update_root=False)
                        return
                    _walk(e.callee.obj, is_self_update_root=False)
                    for a in e.args:
                        _walk(a, is_self_update_root=False)
                    return
            for a in e.args:
                _walk(a, is_self_update_root=False)
            return

    _walk(expr, is_self_update_root=allow_root_self is not None)
    return out


def _collect_handle_aliases(
    expr: JSExpr,
    tracked: set[str],
    aliases: dict[str, set[str]],
    nested_list_states: set[str],
) -> set[str]:
    """Return tracked states directly aliased (or shallow-spread-aliased) by `expr`."""
    if isinstance(expr, JSIdent):
        res: set[str] = set()
        if expr.name in tracked:
            res.add(expr.name)
        if expr.name in aliases:
            res.update(aliases[expr.name])
        return res
    if isinstance(expr, JSObjectLiteral):
        res = set()
        for k, v in expr.entries:
            if k is None and isinstance(v, JSSpreadElement):
                # Shallow object spread shares nested collection fields!
                for st_nm in _collect_handle_aliases(v.argument, tracked, aliases, nested_list_states):
                    if st_nm in nested_list_states:
                        res.add(st_nm)
            else:
                res.update(_collect_handle_aliases(v, tracked, aliases, nested_list_states))
        return res
    if isinstance(expr, JSArrayLiteral):
        res = set()
        for el in expr.elements:
            if isinstance(el, JSSpreadElement):
                res.update(_collect_handle_aliases(el.argument, tracked, aliases, nested_list_states))
            else:
                res.update(_collect_handle_aliases(el, tracked, aliases, nested_list_states))
        return res
    if isinstance(expr, JSTernaryExpr):
        return (
            _collect_handle_aliases(expr.consequent, tracked, aliases, nested_list_states)
            | _collect_handle_aliases(expr.alternate, tracked, aliases, nested_list_states)
        )
    if isinstance(expr, JSMemberExpr) and not expr.computed and expr.prop != "length":
        return _collect_handle_aliases(expr.obj, tracked, aliases, nested_list_states)
    if isinstance(expr, JSMemberExpr) and expr.computed:
        base_hits = _collect_handle_aliases(expr.obj, tracked, aliases, nested_list_states)
        return {h for h in base_hits if h in nested_list_states}
    return set()


def _child_prop_is_read_only_view(
    comp: ReactComponentDef,
    prop_name: str,
    model: ReactAppModel,
    visited: set[tuple[str, str]],
) -> bool:
    """Return True only when `comp` never copies, stores, mutates, or escapes `prop_name`."""
    key = (comp.name, prop_name)
    if key in visited:
        return True
    visited.add(key)

    # Check if prop_name is referenced via `props.propName` or destructured local name.
    local_alias = prop_name
    for pp in comp.params:
        if pp.name == prop_name:
            local_alias = pp.local_name
            break

    props_obj = comp.props_object_name
    tracked: set[str] = {local_alias}
    aliases: dict[str, set[str]] = {}
    setter_names = {h.setter_name for h in comp.state_hooks}
    cb_names = {pp.name for pp in comp.params if pp.name.startswith("on") and len(pp.name) > 2 and pp.name[2].isupper()}
    cb_names.update(comp.callback_type_hints.keys())

    def _is_prop_expr(e: object) -> bool:
        if isinstance(e, JSIdent) and e.name in tracked:
            return True
        if isinstance(e, JSIdent) and e.name in aliases:
            return True
        if (
            props_obj
            and isinstance(e, JSMemberExpr)
            and not e.computed
            and isinstance(e.obj, JSIdent)
            and e.obj.name == props_obj
            and e.prop == prop_name
        ):
            return True
        return False

    def _expr_references_prop_handle(e: object) -> bool:
        if _is_prop_expr(e):
            return True
        if isinstance(e, JSMemberExpr):
            if not e.computed and e.prop == "length":
                return False
            if _expr_references_prop_handle(e.obj):
                return True
            if e.computed and e.index_expr is not None:
                return _expr_references_prop_handle(e.index_expr)
            return False
        if isinstance(e, JSSpreadElement):
            return _expr_references_prop_handle(e.argument)
        if isinstance(e, JSArrayLiteral):
            return any(_expr_references_prop_handle(el) for el in e.elements)
        if isinstance(e, JSObjectLiteral):
            return any(_expr_references_prop_handle(v) for _, v in e.entries)
        if isinstance(e, JSTernaryExpr):
            return _expr_references_prop_handle(e.consequent) or _expr_references_prop_handle(e.alternate)
        if isinstance(e, JSBinaryExpr) and e.op in ("||", "&&"):
            return _expr_references_prop_handle(e.left) or _expr_references_prop_handle(e.right)
        if isinstance(e, JSCallExpr):
            if isinstance(e.callee, JSMemberExpr) and not e.callee.computed:
                if e.callee.prop in ("map", "filter", "some", "every", "findIndex", "includes", "indexOf", "join"):
                    return False
                if e.callee.prop in ("slice", "concat", "find", "at"):
                    return _expr_references_prop_handle(e.callee.obj) or any(_expr_references_prop_handle(a) for a in e.args)
            return any(_expr_references_prop_handle(a) for a in e.args)
        return False

    # 1. Must NOT seed any useState hook.
    for h in comp.state_hooks:
        if _expr_references_prop_handle(h.initial_expr):
            return False

    # 2. Check local declarations (track read-only aliases like `const visible = items.filter(...)`).
    for st in comp.local_stmts:
        if isinstance(st, JSVarDecl) and st.init is not None:
            if _is_prop_expr(st.init):
                aliases[st.name] = {local_alias}
            elif isinstance(st.init, JSCallExpr) and isinstance(st.init.callee, JSMemberExpr) and st.init.callee.prop == "filter":
                if _is_prop_expr(st.init.callee.obj):
                    aliases[st.name] = {local_alias}
            elif _expr_references_prop_handle(st.init):
                return False
        elif isinstance(st, JSDestructVarDecl):
            if (
                props_obj
                and isinstance(st.init, JSIdent)
                and st.init.name == props_obj
                and isinstance(st.pattern, JSObjectPattern)
            ):
                for pe in st.pattern.entries:
                    if pe.key == prop_name:
                        aliases[pe.local_name] = {local_alias}
                        if pe.nested is not None:
                            return False
                if st.pattern.rest_name is not None:
                    aliases[st.pattern.rest_name] = {local_alias}
            elif _expr_references_prop_handle(st.init):
                return False

    # 3. Walk event handlers & helpers — prop handle must not escape to setters, callbacks, or calls.
    def _scan_stmt(st: JSStmt) -> bool:
        if isinstance(st, JSVarDecl) and st.init is not None:
            if _expr_references_prop_handle(st.init):
                return False
            return True
        if isinstance(st, JSDestructVarDecl):
            return not _expr_references_prop_handle(st.init)
        if isinstance(st, JSExprStmt):
            e = st.expr
            if isinstance(e, JSCallExpr):
                if isinstance(e.callee, JSIdent) and (e.callee.name in setter_names or e.callee.name in cb_names):
                    if any(_expr_references_prop_handle(a) for a in e.args):
                        return False
                elif any(_expr_references_prop_handle(a) for a in e.args):
                    return False
                if isinstance(e.callee, JSMemberExpr) and e.callee.prop in ("push", "pop", "shift", "unshift", "splice"):
                    if _expr_references_prop_handle(e.callee.obj):
                        return False
                for a in e.args:
                    if isinstance(a, JSArrowFunc):
                        body = a.body if isinstance(a.body, list) else [JSExprStmt(a.body, a.span)]
                        if not all(_scan_stmt(bs) for bs in body):
                            return False
            elif isinstance(e, JSAssignExpr):
                if _expr_references_prop_handle(e.left) or _expr_references_prop_handle(e.right):
                    return False
            return True
        if isinstance(st, JSIfStmt):
            return all(_scan_stmt(bs) for bs in st.consequent) and all(_scan_stmt(bs) for bs in st.alternate)
        if isinstance(st, JSReturnStmt) and st.value is not None:
            return not _expr_references_prop_handle(st.value)
        if isinstance(st, JSFuncDecl):
            return all(_scan_stmt(bs) for bs in st.body)
        return True

    for fn in comp.helpers.values():
        body = fn.body if isinstance(fn.body, list) else [JSExprStmt(fn.body, fn.span)]
        if not all(_scan_stmt(s) for s in body):
            return False

    # 4. Walk JSX tree: allow read-only display / .map() / .filter().map() and recursive read-only child forwarding.
    def _scan_expr(e: ReactExpr) -> bool:
        if isinstance(e, (ReactElementNode, ReactFragmentNode)):
            return _scan_child(e)
        if isinstance(e, JSArrowFunc):
            body = e.body if isinstance(e.body, list) else [JSExprStmt(e.body, e.span)]
            return all(_scan_stmt(s) for s in body)
        if isinstance(e, JSCallExpr):
            if isinstance(e.callee, JSMemberExpr) and not e.callee.computed and e.callee.prop in ("map", "filter"):
                if e.args and isinstance(e.args[0], JSArrowFunc):
                    b = e.args[0].body
                    if not isinstance(b, list):
                        return _scan_expr(b)
                    return all(
                        (s.value is None or _scan_expr(s.value)) if isinstance(s, JSReturnStmt) else _scan_stmt(s)
                        for s in b
                    )
            return all(_scan_expr(a) for a in e.args)
        if isinstance(e, JSTernaryExpr):
            return _scan_expr(e.consequent) and _scan_expr(e.alternate)
        if isinstance(e, JSBinaryExpr):
            return _scan_expr(e.left) and _scan_expr(e.right)
        return True

    def _scan_child(ch: ReactChild) -> bool:
        if isinstance(ch, ReactFragmentNode):
            return all(_scan_child(c) for c in ch.children)
        if isinstance(ch, ReactExprChild):
            return _scan_expr(ch.expr)
        if isinstance(ch, ReactElementNode):
            for pk, pv in ch.props.items():
                if ch.is_component and _expr_references_prop_handle(pv):
                    target = model.components.get(ch.tag)
                    if target is None:
                        return False
                    if not _child_prop_is_read_only_view(target, pk, model, visited):
                        return False
                elif isinstance(pv, JSArrowFunc) or pk.startswith("on"):
                    if not _scan_expr(pv):
                        return False
                elif not _scan_expr(pv):
                    return False
            return all(_scan_child(c) for c in ch.children)
        return True

    for rb in comp.returns:
        if rb.value is not None and not _scan_child(rb.value):
            return False
    return True


def analyze_component_collection_ownership(
    comp: ReactComponentDef,
    state_types: dict[str, IRType],
    setter_to_state: dict[str, str],
    prop_names: set[str],
    callback_names: set[str],
    model: ReactAppModel,
    struct_registry: StructRegistry | None,
) -> CollectionOwnershipReport:
    """Conservatively prove exclusive ownership per collection-bearing state symbol."""
    report = CollectionOwnershipReport()
    candidates: set[str] = set()
    for hook in comp.state_hooks:
        s_name = hook.state_name
        s_t = state_types.get(s_name)
        if s_t is None or not type_contains_list(s_t, struct_registry):
            continue
        if s_t.kind == "struct" or (
            s_t.kind == "list"
            and s_t.element_type is not None
            and type_contains_list(s_t.element_type, struct_registry)
        ):
            report.nested_list_states.add(s_name)
        if _fresh_list_or_struct_init(hook.initial_expr, s_t, struct_registry):
            candidates.add(s_name)
        else:
            report.non_owned_reasons[s_name] = (
                f"collection state '{s_name}' is initialized from an existing reference rather than a fresh literal"
            )

    def _revoke(s_name: str, reason: str) -> None:
        if s_name in candidates:
            candidates.discard(s_name)
            report.non_owned_reasons[s_name] = reason

    # Track local aliases inside component body (e.g. `const copy = items;`).
    body_aliases: dict[str, set[str]] = {}
    for st in comp.local_stmts:
        if isinstance(st, JSVarDecl) and st.init is not None:
            hits = _collect_handle_aliases(st.init, set(candidates) | set(report.non_owned_reasons), body_aliases, report.nested_list_states)
            if hits:
                # Derived filtered view `const visible = items.filter(...)` is read-only unless it escapes.
                body_aliases[st.name] = hits
        elif isinstance(st, JSDestructVarDecl):
            hits = _collect_handle_aliases(st.init, set(candidates) | set(report.non_owned_reasons), body_aliases, report.nested_list_states)
            if hits:
                for s_nm in hits:
                    _revoke(s_nm, f"collection state '{s_nm}' may be aliased through destructuring in component body")

    def _parameters(fn):
        bound = set(fn.params)
        for _, pattern in fn.param_patterns:
            bound.update(pattern_names(pattern))
        return bound

    def _scan_handler_stmts(
        stmts: list[JSStmt], local_aliases: dict[str, set[str]], shadowed: set[str],
    ) -> dict[str, set[str]]:
        tracked = candidates - shadowed
        cur_aliases = {k: set(v) for k, v in local_aliases.items() if k not in shadowed}
        for st in normalize_handler_statements(stmts):
            if isinstance(st, JSVarDecl) and st.init is not None:
                if isinstance(st.init, JSArrowFunc):
                    b = st.init.body if isinstance(st.init.body, list) else [JSExprStmt(st.init.body, st.init.span)]
                    _scan_handler_stmts(b, cur_aliases, shadowed | _parameters(st.init))
                    continue
                hits = _collect_handle_aliases(st.init, tracked, cur_aliases, report.nested_list_states)
                if hits:
                    cur_aliases[st.name] = hits
                continue
            if isinstance(st, JSDestructVarDecl):
                hits = _collect_handle_aliases(st.init, tracked, cur_aliases, report.nested_list_states)
                for s_nm in hits:
                    _revoke(s_nm, f"collection state '{s_nm}' may be aliased through destructuring")
                continue
            if isinstance(st, JSIfStmt):
                then_a = _scan_handler_stmts(st.consequent, cur_aliases, shadowed)
                else_a = _scan_handler_stmts(st.alternate, cur_aliases, shadowed)
                for k, v in then_a.items():
                    cur_aliases.setdefault(k, set()).update(v)
                for k, v in else_a.items():
                    cur_aliases.setdefault(k, set()).update(v)
                continue
            if isinstance(st, JSFuncDecl):
                _scan_handler_stmts(st.body, cur_aliases, shadowed | _parameters(st))
                continue
            if isinstance(st, JSExprStmt):
                e = st.expr
                if isinstance(e, JSAssignExpr):
                    if isinstance(e.left, JSIdent):
                        hits = _collect_handle_aliases(e.right, tracked, cur_aliases, report.nested_list_states)
                        if hits:
                            cur_aliases.setdefault(e.left.name, set()).update(hits)
                    else:
                        esc = _collect_escaped_states(e.right, tracked, cur_aliases)
                        for s_nm in esc:
                            _revoke(s_nm, f"collection state '{s_nm}' may be aliased via assignment")
                    continue
                if isinstance(e, JSCallExpr):
                    if isinstance(e.callee, JSIdent):
                        cname = e.callee.name
                        if cname in setter_to_state and cname not in shadowed:
                            target_s = setter_to_state[cname]
                            for a in e.args:
                                if isinstance(a, JSArrowFunc):
                                    # Functional updater may reference its own `prev` param, NOT other states' handles.
                                    bound = _parameters(a)
                                    updater_aliases = {key: value for key, value in cur_aliases.items() if key not in bound}
                                    a_body = a.body if isinstance(a.body, list) else [JSReturnStmt(a.body, a.span)]
                                    for bst in a_body:
                                        if isinstance(bst, JSReturnStmt) and bst.value is not None:
                                            esc = _collect_escaped_states(
                                                bst.value,
                                                tracked - bound,
                                                updater_aliases,
                                                allow_root_self=None,
                                            )
                                            for s_nm in esc:
                                                if s_nm != target_s:
                                                    _revoke(
                                                        s_nm,
                                                        f"collection state '{s_nm}' is copied or aliased into state '{target_s}'",
                                                    )
                                    continue
                                esc = _collect_escaped_states(
                                    a, tracked, cur_aliases, allow_root_self=target_s
                                )
                                for s_nm in esc:
                                    _revoke(
                                        s_nm,
                                        f"collection state '{s_nm}' is copied or aliased into state '{target_s}'",
                                    )
                        elif cname in callback_names:
                            for a in e.args:
                                for s_nm in _collect_escaped_states(a, tracked, cur_aliases):
                                    _revoke(
                                        s_nm,
                                        f"collection state '{s_nm}' escapes through callback '{cname}()'",
                                    )
                        elif cname in comp.helpers:
                            for a in e.args:
                                for s_nm in _collect_escaped_states(a, tracked, cur_aliases):
                                    _revoke(
                                        s_nm,
                                        f"collection state '{s_nm}' is passed into helper '{cname}()' (alias analysis refuses in-place lowering)",
                                    )
                        else:
                            for a in e.args:
                                for s_nm in _collect_escaped_states(a, tracked, cur_aliases):
                                    _revoke(
                                        s_nm,
                                        f"collection state '{s_nm}' escapes into call '{cname}()'",
                                    )
                    elif isinstance(e.callee, JSMemberExpr):
                        # props.onCb(items)
                        if (
                            comp.props_object_name
                            and isinstance(e.callee.obj, JSIdent)
                            and e.callee.obj.name == comp.props_object_name
                            and static_member_key(e.callee) in callback_names
                        ):
                            for a in e.args:
                                for s_nm in _collect_escaped_states(a, tracked, cur_aliases):
                                    _revoke(
                                        s_nm,
                                        f"collection state '{s_nm}' escapes through callback '{e.callee.prop}()'",
                                    )
                        else:
                            for a in e.args:
                                for s_nm in _collect_escaped_states(a, tracked, cur_aliases):
                                    _revoke(
                                        s_nm,
                                        f"collection state '{s_nm}' escapes into method call '.{e.callee.prop}()'",
                                    )
        return cur_aliases

    for fn in comp.helpers.values():
        b = fn.body if isinstance(fn.body, list) else [JSExprStmt(fn.body, fn.span)]
        _scan_handler_stmts(b, body_aliases, _parameters(fn))

    def _scan_jsx_expr(e: ReactExpr, cur_aliases: dict[str, set[str]]) -> None:
        if isinstance(e, (ReactElementNode, ReactFragmentNode)):
            _scan_jsx_child(e, cur_aliases)
        elif isinstance(e, JSArrowFunc):
            b = e.body if isinstance(e.body, list) else [JSExprStmt(e.body, e.span)]
            _scan_handler_stmts(b, cur_aliases, _parameters(e))
        elif isinstance(e, JSCallExpr):
            if isinstance(e.callee, JSMemberExpr) and not e.callee.computed and e.callee.prop in ("map", "filter"):
                if e.args and isinstance(e.args[0], JSArrowFunc):
                    b = e.args[0].body
                    if not isinstance(b, list):
                        _scan_jsx_expr(b, cur_aliases)
                    else:
                        for s in b:
                            if isinstance(s, JSReturnStmt) and s.value is not None:
                                _scan_jsx_expr(s.value, cur_aliases)
            else:
                for a in e.args:
                    _scan_jsx_expr(a, cur_aliases)
        elif isinstance(e, JSTernaryExpr):
            _scan_jsx_expr(e.consequent, cur_aliases)
            _scan_jsx_expr(e.alternate, cur_aliases)
        elif isinstance(e, JSBinaryExpr):
            _scan_jsx_expr(e.left, cur_aliases)
            _scan_jsx_expr(e.right, cur_aliases)

    def _scan_jsx_child(ch: ReactChild, cur_aliases: dict[str, set[str]]) -> None:
        if isinstance(ch, ReactFragmentNode):
            for c in ch.children:
                _scan_jsx_child(c, cur_aliases)
        elif isinstance(ch, ReactExprChild):
            _scan_jsx_expr(ch.expr, cur_aliases)
        elif isinstance(ch, ReactElementNode):
            for pk, pv in ch.props.items():
                if ch.is_component:
                    esc = _collect_escaped_states(pv, candidates, cur_aliases)
                    if esc:
                        target = model.components.get(ch.tag)
                        for s_nm in esc:
                            if target is None:
                                _revoke(
                                    s_nm,
                                    f"collection state '{s_nm}' escapes via prop '{pk}' to unknown component '<{ch.tag}>'",
                                )
                            elif not _child_prop_is_read_only_view(target, pk, model, set()):
                                _revoke(
                                    s_nm,
                                    f"collection state '{s_nm}' escapes via prop '{pk}' to component '<{ch.tag}>' (not proven read-only)",
                                )
                    elif isinstance(pv, JSArrowFunc) or pk.startswith("on"):
                        _scan_jsx_expr(pv, cur_aliases)
                elif isinstance(pv, JSArrowFunc) or pk.startswith("on"):
                    _scan_jsx_expr(pv, cur_aliases)
                else:
                    _scan_jsx_expr(pv, cur_aliases)
            for c in ch.children:
                _scan_jsx_child(c, cur_aliases)

    for rb in comp.returns:
        if rb.value is not None:
            _scan_jsx_child(rb.value, body_aliases)

    # Also ensure component body doesn't pass raw `state` handles into unknown calls or nested objects that escape.
    for st in comp.local_stmts:
        if isinstance(st, JSVarDecl) and isinstance(st.init, JSObjectLiteral):
            # If a derived object wraps a nested list state, track it as alias (already done above).
            pass

    report.exclusively_owned = candidates
    return report
