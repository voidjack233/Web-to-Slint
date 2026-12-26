"""Desugar React ``useReducer()`` hooks into queued functional state updates."""

from __future__ import annotations

import itertools
from dataclasses import fields, is_dataclass, replace
from pathlib import Path
from typing import Any, Callable

from ..ir import IRType
from ..javascript.module_scope import Function, resolve_binding
from ..javascript.script_ast import (
    JSArrayLiteral,
    JSArrayPattern,
    JSArrowFunc,
    JSAssignExpr,
    JSBinaryExpr,
    JSBreakStmt,
    JSCallExpr,
    JSDestructVarDecl,
    JSExpr,
    JSExprStmt,
    JSForOfStmt,
    JSFuncDecl,
    JSIdent,
    JSIfStmt,
    JSLetExpr,
    JSLiteral,
    JSMemberExpr,
    JSObjectLiteral,
    JSObjectPattern,
    JSReturnStmt,
    JSSpreadElement,
    JSStmt,
    JSSwitchCase,
    JSSwitchStmt,
    JSTemplateLiteral,
    JSTernaryExpr,
    JSUnaryExpr,
    JSUnsupportedExpr,
    JSUnsupportedStmt,
    JSUpdateExpr,
    JSVarDecl,
    SourceSpan,
    pattern_names,
)
from .react_ast import ReactAppModel, ReactComponentDef, ReactReducerHook, ReactStateHook

_UNDEFINED = object()
_GLOBALS = frozenset(
    {"Math", "Number", "String", "Boolean", "undefined", "NaN", "Infinity", "Array", "Object"}
)
_COUNTER = itertools.count(1)


class _ReducerError(Exception):
    def __init__(self, message: str, span: SourceSpan | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.span = span


def _fresh(name: str) -> str:
    return f"__r{next(_COUNTER)}_{name}"


def _span_key(span: SourceSpan | None) -> tuple[str, int, int] | None:
    if span is None:
        return None
    return (span.file, span.line, span.column)


def _truthy(value: Any) -> bool:
    if value is _UNDEFINED or value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0 and value == value
    if isinstance(value, str):
        return len(value) > 0
    return bool(value)


def _strict_eq(a: Any, b: Any) -> bool:
    if a is _UNDEFINED or b is _UNDEFINED:
        return a is b
    if a is None or b is None:
        return a is b
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    return type(a) is type(b) and a == b


def _loose_eq(a: Any, b: Any) -> bool:
    if (a is None or a is _UNDEFINED) and (b is None or b is _UNDEFINED):
        return True
    if a is None or a is _UNDEFINED or b is None or b is _UNDEFINED:
        return False
    return a == b


def _static(expr: JSExpr) -> tuple[bool, Any]:
    if isinstance(expr, JSLiteral):
        if expr.kind == "undefined":
            return True, _UNDEFINED
        if expr.kind in ("int", "float", "string", "bool", "null"):
            return True, expr.value
        return False, None
    if isinstance(expr, JSIdent) and expr.name == "undefined":
        return True, _UNDEFINED
    if isinstance(expr, JSUnaryExpr) and expr.op == "!":
        ok, val = _static(expr.arg)
        return (True, not _truthy(val)) if ok else (False, None)
    if isinstance(expr, JSBinaryExpr):
        if expr.op == "&&":
            ok, lv = _static(expr.left)
            if not ok:
                return False, None
            if not _truthy(lv):
                return True, lv
            return _static(expr.right)
        if expr.op == "||":
            ok, lv = _static(expr.left)
            if not ok:
                return False, None
            if _truthy(lv):
                return True, lv
            return _static(expr.right)
        if expr.op in ("===", "!==", "==", "!="):
            lok, lv = _static(expr.left)
            rok, rv = _static(expr.right)
            if not (lok and rok):
                return False, None
            if expr.op == "===":
                return True, _strict_eq(lv, rv)
            if expr.op == "!==":
                return True, not _strict_eq(lv, rv)
            if expr.op == "==":
                return True, _loose_eq(lv, rv)
            return True, not _loose_eq(lv, rv)
    if isinstance(expr, JSTernaryExpr):
        ok, tv = _static(expr.test)
        if ok:
            return _static(expr.consequent if _truthy(tv) else expr.alternate)
    return False, None


def _is_flat_object_pattern(pat: JSArrayPattern | JSObjectPattern) -> bool:
    if not isinstance(pat, JSObjectPattern) or pat.rest_name is not None:
        return False
    return all(e.default is None and e.nested is None for e in pat.entries)


def _rename_pattern(
    pat: JSArrayPattern | JSObjectPattern,
    mapping: dict[str, str],
) -> JSArrayPattern | JSObjectPattern:
    if isinstance(pat, JSArrayPattern):
        elems: list[str | JSArrayPattern | JSObjectPattern | None] = []
        for el in pat.elements:
            if isinstance(el, str):
                elems.append(mapping.get(el, el))
            elif el is not None:
                elems.append(_rename_pattern(el, mapping))
            else:
                elems.append(None)
        rest = mapping.get(pat.rest_name, pat.rest_name) if pat.rest_name else None
        return replace(pat, elements=elems, rest_name=rest)
    new_entries = [
        replace(
            e,
            local_name=mapping.get(e.local_name, e.local_name) if e.nested is None else e.local_name,
            nested=_rename_pattern(e.nested, mapping) if e.nested is not None else None,
        )
        for e in pat.entries
    ]
    rest = mapping.get(pat.rest_name, pat.rest_name) if pat.rest_name else None
    return replace(pat, entries=new_entries, rest_name=rest)


def _free_idents(fn: Function) -> list[str]:
    """Return free identifier names referenced inside a reducer function."""
    free: list[str] = []
    seen: set[str] = set()
    pat_map = dict(fn.param_patterns)
    bound: set[str] = set(_GLOBALS)
    for i, p in enumerate(fn.params):
        if i in pat_map:
            bound.update(pattern_names(pat_map[i]))
        elif p:
            bound.add(p)

    def record(name: str, local_bound: set[str]) -> None:
        if name not in local_bound and name not in seen:
            seen.add(name)
            free.append(name)

    def visit_expr(expr: JSExpr, local_bound: set[str]) -> None:
        if isinstance(expr, JSIdent):
            record(expr.name, local_bound)
        elif isinstance(expr, JSMemberExpr):
            visit_expr(expr.obj, local_bound)
            if expr.computed and expr.index_expr is not None:
                visit_expr(expr.index_expr, local_bound)
        elif isinstance(expr, JSSpreadElement):
            visit_expr(expr.argument, local_bound)
        elif isinstance(expr, JSObjectLiteral):
            for _, v in expr.entries:
                visit_expr(v, local_bound)
        elif isinstance(expr, JSArrayLiteral):
            for el in expr.elements:
                visit_expr(el, local_bound)
        elif isinstance(expr, JSCallExpr):
            visit_expr(expr.callee, local_bound)
            for a in expr.args:
                visit_expr(a, local_bound)
        elif isinstance(expr, JSUnaryExpr):
            visit_expr(expr.arg, local_bound)
        elif isinstance(expr, JSUpdateExpr):
            visit_expr(expr.arg, local_bound)
        elif isinstance(expr, JSBinaryExpr):
            visit_expr(expr.left, local_bound)
            visit_expr(expr.right, local_bound)
        elif isinstance(expr, JSAssignExpr):
            visit_expr(expr.target, local_bound)
            visit_expr(expr.value, local_bound)
        elif isinstance(expr, JSTernaryExpr):
            visit_expr(expr.test, local_bound)
            visit_expr(expr.consequent, local_bound)
            visit_expr(expr.alternate, local_bound)
        elif isinstance(expr, JSLetExpr):
            visit_expr(expr.value, local_bound)
            visit_expr(expr.body, local_bound | {expr.name})
        elif isinstance(expr, JSTemplateLiteral):
            for part in expr.parts:
                if not isinstance(part, str):
                    visit_expr(part, local_bound)
        elif isinstance(expr, JSArrowFunc):
            inner = set(local_bound)
            ap = dict(expr.param_patterns)
            for i, p in enumerate(expr.params):
                if i in ap:
                    inner.update(pattern_names(ap[i]))
                elif p:
                    inner.add(p)
            if isinstance(expr.body, list):
                visit_stmts(expr.body, inner)
            else:
                visit_expr(expr.body, inner)

    def visit_stmts(stmts: list[JSStmt], local_bound: set[str]) -> None:
        cur = set(local_bound)
        for st in stmts:
            if isinstance(st, JSVarDecl):
                if st.init is not None:
                    visit_expr(st.init, cur)
                cur.add(st.name)
            elif isinstance(st, JSDestructVarDecl):
                visit_expr(st.init, cur)
                cur.update(pattern_names(st.pattern))
            elif isinstance(st, JSReturnStmt):
                if st.value is not None:
                    visit_expr(st.value, cur)
            elif isinstance(st, JSExprStmt):
                visit_expr(st.expr, cur)
            elif isinstance(st, JSIfStmt):
                visit_expr(st.test, cur)
                visit_stmts(st.consequent, cur)
                visit_stmts(st.alternate, cur)
            elif isinstance(st, JSSwitchStmt):
                visit_expr(st.discriminant, cur)
                for case in st.cases:
                    if case.test is not None:
                        visit_expr(case.test, cur)
                    visit_stmts(case.body, cur)
            elif isinstance(st, JSForOfStmt):
                visit_expr(st.iterable, cur)
                visit_stmts(st.body, cur | {st.var_name})
            elif isinstance(st, JSFuncDecl):
                inner = set(cur) | {st.name}
                fp = dict(st.param_patterns)
                for i, p in enumerate(st.params):
                    if i in fp:
                        inner.update(pattern_names(fp[i]))
                    elif p:
                        inner.add(p)
                visit_stmts(st.body, inner)

    if isinstance(fn.body, list):
        visit_stmts(fn.body, bound)
    else:
        visit_expr(fn.body, bound)
    return free


def _has_nested_break(stmts: list[JSStmt]) -> bool:
    for st in stmts:
        if isinstance(st, JSIfStmt):
            if _contains_break_in_nested(st.consequent) or _contains_break_in_nested(st.alternate):
                return True
        elif isinstance(st, JSForOfStmt):
            if _contains_break_in_nested(st.body):
                return True
    return False


def _contains_break_in_nested(stmts: list[JSStmt]) -> bool:
    for st in stmts:
        if isinstance(st, JSBreakStmt):
            return True
        if isinstance(st, JSIfStmt):
            if _contains_break_in_nested(st.consequent) or _contains_break_in_nested(st.alternate):
                return True
        elif isinstance(st, JSForOfStmt):
            if _contains_break_in_nested(st.body):
                return True
    return False


def _specialize(fn: Function, action_expr: JSExpr, call_span: SourceSpan) -> JSArrowFunc:
    """Specialize a 2-param reducer function for a single ``action_expr``."""
    pat_map = dict(fn.param_patterns)
    action_pat: JSObjectPattern | None = None
    if 1 in pat_map:
        raw_pat = pat_map[1]
        if not _is_flat_object_pattern(raw_pat):
            raise _ReducerError("unsupported action parameter pattern", call_span)
        assert isinstance(raw_pat, JSObjectPattern)
        action_pat = raw_pat

    # 1. Capture avoidance: give every reducer binder a fresh name.
    def _alpha_expr(
        expr: JSExpr,
        ren: dict[str, str],
        action_map: dict[str, JSExpr],
        action_ident: str | None,
        action_whole: JSExpr | None,
    ) -> JSExpr:
        # Handle member access on the unshadowed action parameter object.
        if (
            action_ident is not None
            and isinstance(expr, JSMemberExpr)
            and not expr.computed
            and isinstance(expr.obj, JSIdent)
            and expr.obj.name == action_ident
            and expr.obj.name not in ren
        ):
            if action_whole is not None:
                return JSMemberExpr(
                    action_whole,
                    expr.prop,
                    False,
                    expr.span,
                    optional=expr.optional,
                    chain_boundary=expr.chain_boundary,
                )
            return action_map.get(expr.prop, JSLiteral(None, "undefined", expr.span))

        if isinstance(expr, JSIdent):
            if expr.name in ren:
                return JSIdent(ren[expr.name], expr.span)
            if action_ident is not None and expr.name == action_ident:
                if action_whole is not None:
                    return action_whole
                raise _ReducerError("action object is used as a value", expr.span)
            return expr
        if isinstance(expr, JSMemberExpr):
            return replace(
                expr,
                obj=_alpha_expr(expr.obj, ren, action_map, action_ident, action_whole),
                index_expr=(
                    _alpha_expr(expr.index_expr, ren, action_map, action_ident, action_whole)
                    if expr.computed and expr.index_expr is not None
                    else expr.index_expr
                ),
            )
        if isinstance(expr, JSSpreadElement):
            return replace(expr, argument=_alpha_expr(expr.argument, ren, action_map, action_ident, action_whole))
        if isinstance(expr, JSObjectLiteral):
            return replace(
                expr,
                entries=[(k, _alpha_expr(v, ren, action_map, action_ident, action_whole)) for k, v in expr.entries],
            )
        if isinstance(expr, JSArrayLiteral):
            return replace(
                expr,
                elements=[_alpha_expr(el, ren, action_map, action_ident, action_whole) for el in expr.elements],
            )
        if isinstance(expr, JSCallExpr):
            return replace(
                expr,
                callee=_alpha_expr(expr.callee, ren, action_map, action_ident, action_whole),
                args=[_alpha_expr(a, ren, action_map, action_ident, action_whole) for a in expr.args],
            )
        if isinstance(expr, JSUnaryExpr):
            return replace(expr, arg=_alpha_expr(expr.arg, ren, action_map, action_ident, action_whole))
        if isinstance(expr, JSUpdateExpr):
            return replace(expr, arg=_alpha_expr(expr.arg, ren, action_map, action_ident, action_whole))
        if isinstance(expr, JSBinaryExpr):
            return replace(
                expr,
                left=_alpha_expr(expr.left, ren, action_map, action_ident, action_whole),
                right=_alpha_expr(expr.right, ren, action_map, action_ident, action_whole),
            )
        if isinstance(expr, JSAssignExpr):
            return replace(
                expr,
                target=_alpha_expr(expr.target, ren, action_map, action_ident, action_whole),
                value=_alpha_expr(expr.value, ren, action_map, action_ident, action_whole),
            )
        if isinstance(expr, JSTernaryExpr):
            return replace(
                expr,
                test=_alpha_expr(expr.test, ren, action_map, action_ident, action_whole),
                consequent=_alpha_expr(expr.consequent, ren, action_map, action_ident, action_whole),
                alternate=_alpha_expr(expr.alternate, ren, action_map, action_ident, action_whole),
            )
        if isinstance(expr, JSLetExpr):
            new_val = _alpha_expr(expr.value, ren, action_map, action_ident, action_whole)
            fresh = _fresh(expr.name)
            inner_ren = dict(ren)
            inner_ren[expr.name] = fresh
            return replace(
                expr,
                name=fresh,
                value=new_val,
                body=_alpha_expr(expr.body, inner_ren, action_map, action_ident, action_whole),
            )
        if isinstance(expr, JSTemplateLiteral):
            return replace(
                expr,
                parts=[
                    p if isinstance(p, str) else _alpha_expr(p, ren, action_map, action_ident, action_whole)
                    for p in expr.parts
                ],
            )
        if isinstance(expr, JSArrowFunc):
            inner_ren = dict(ren)
            ap = dict(expr.param_patterns)
            new_params: list[str] = []
            new_pats: list[tuple[int, JSArrayPattern | JSObjectPattern]] = []
            for i, p in enumerate(expr.params):
                if i in ap:
                    local_map = {nm: _fresh(nm) for nm in pattern_names(ap[i])}
                    inner_ren.update(local_map)
                    new_pats.append((i, _rename_pattern(ap[i], local_map)))
                    new_params.append(p)
                else:
                    fp = _fresh(p) if p else p
                    if p:
                        inner_ren[p] = fp
                    new_params.append(fp)
            if isinstance(expr.body, list):
                new_body: JSExpr | list[JSStmt] = _alpha_stmts(
                    expr.body, inner_ren, action_map, action_ident, action_whole
                )[0]
            else:
                new_body = _alpha_expr(expr.body, inner_ren, action_map, action_ident, action_whole)
            return replace(expr, params=new_params, param_patterns=tuple(new_pats), body=new_body)
        return expr

    def _alpha_stmts(
        stmts: list[JSStmt],
        ren: dict[str, str],
        action_map: dict[str, JSExpr],
        action_ident: str | None,
        action_whole: JSExpr | None,
    ) -> tuple[list[JSStmt], dict[str, str]]:
        cur = dict(ren)
        out: list[JSStmt] = []
        for st in stmts:
            if isinstance(st, JSVarDecl):
                new_init = (
                    _alpha_expr(st.init, cur, action_map, action_ident, action_whole)
                    if st.init is not None
                    else None
                )
                fn_name = _fresh(st.name)
                cur[st.name] = fn_name
                out.append(replace(st, name=fn_name, init=new_init))
            elif isinstance(st, JSDestructVarDecl):
                new_init = _alpha_expr(st.init, cur, action_map, action_ident, action_whole)
                local_map = {nm: _fresh(nm) for nm in pattern_names(st.pattern)}
                new_pat = _rename_pattern(st.pattern, local_map)
                cur.update(local_map)
                out.append(replace(st, pattern=new_pat, init=new_init))
            elif isinstance(st, JSReturnStmt):
                new_val = (
                    _alpha_expr(st.value, cur, action_map, action_ident, action_whole)
                    if st.value is not None
                    else None
                )
                out.append(replace(st, value=new_val))
            elif isinstance(st, JSIfStmt):
                new_test = _alpha_expr(st.test, cur, action_map, action_ident, action_whole)
                new_cons, _ = _alpha_stmts(st.consequent, cur, action_map, action_ident, action_whole)
                new_alt, _ = _alpha_stmts(st.alternate, cur, action_map, action_ident, action_whole)
                out.append(replace(st, test=new_test, consequent=new_cons, alternate=new_alt))
            elif isinstance(st, JSSwitchStmt):
                new_disc = _alpha_expr(st.discriminant, cur, action_map, action_ident, action_whole)
                new_cases: list[JSSwitchCase] = []
                for case in st.cases:
                    new_ct = (
                        _alpha_expr(case.test, cur, action_map, action_ident, action_whole)
                        if case.test is not None
                        else None
                    )
                    new_cb, _ = _alpha_stmts(case.body, cur, action_map, action_ident, action_whole)
                    new_cases.append(JSSwitchCase(new_ct, new_cb))
                out.append(replace(st, discriminant=new_disc, cases=new_cases))
            elif isinstance(st, JSExprStmt):
                out.append(replace(st, expr=_alpha_expr(st.expr, cur, action_map, action_ident, action_whole)))
            else:
                out.append(st)
        return out, cur

    # 2. Action binding.
    obj_entries: dict[str, JSExpr] | None = None
    action_whole: JSExpr | None = None
    if isinstance(action_expr, JSObjectLiteral):
        entries: dict[str, JSExpr] = {}
        for k, v in action_expr.entries:
            if k is None or isinstance(v, JSSpreadElement):
                raise _ReducerError("unsupported action expression", action_expr.span)
            entries[k] = v
        obj_entries = entries
    elif isinstance(action_expr, (JSLiteral, JSIdent)) or (
        isinstance(action_expr, JSMemberExpr) and not action_expr.computed
    ):
        action_whole = action_expr
    else:
        raise _ReducerError("unsupported action expression", action_expr.span)

    # State parameter renaming.
    ren: dict[str, str] = {}
    state_param_name: str
    state_patterns: tuple[tuple[int, JSArrayPattern | JSObjectPattern], ...] = ()
    if 0 in pat_map:
        s_pat = pat_map[0]
        local_map = {nm: _fresh(nm) for nm in pattern_names(s_pat)}
        ren.update(local_map)
        state_patterns = ((0, _rename_pattern(s_pat, local_map)),)
        state_param_name = _fresh("state")
    else:
        orig_state = fn.params[0] if fn.params[0] else "state"
        state_param_name = _fresh(orig_state)
        if fn.params[0]:
            ren[fn.params[0]] = state_param_name

    # Action parameter binding: either destructured object pattern or identifier.
    action_ident: str | None = None
    action_map: dict[str, JSExpr] = {}
    prefix_stmts: list[JSStmt] = []
    if action_pat is not None:
        # Flat object pattern on param 1: substitute each local directly so literal
        # discriminants fold cleanly inside `if`/`switch`.
        for entry in action_pat.entries:
            if obj_entries is not None:
                bound_expr = obj_entries.get(entry.key, JSLiteral(None, "undefined", call_span))
            else:
                assert action_whole is not None
                bound_expr = JSMemberExpr(action_whole, entry.key, False, call_span)
            # Mark via a fresh synthetic ident substituted by `_alpha_*`.
            synth = _fresh(entry.local_name)
            ren[entry.local_name] = synth
            # Record replacement in a dedicated pass after alpha-renaming.
            prefix_stmts.append(JSVarDecl("const", synth, bound_expr, call_span))
    else:
        action_ident = fn.params[1] if fn.params[1] else None
        if obj_entries is not None:
            action_map = obj_entries

    def _subst_expr(expr: JSExpr, subs: dict[str, JSExpr]) -> JSExpr:
        if isinstance(expr, JSIdent) and expr.name in subs:
            return subs[expr.name]
        if isinstance(expr, JSMemberExpr):
            return replace(
                expr,
                obj=_subst_expr(expr.obj, subs),
                index_expr=_subst_expr(expr.index_expr, subs) if expr.computed and expr.index_expr else expr.index_expr,
            )
        if isinstance(expr, JSSpreadElement):
            return replace(expr, argument=_subst_expr(expr.argument, subs))
        if isinstance(expr, JSObjectLiteral):
            return replace(expr, entries=[(k, _subst_expr(v, subs)) for k, v in expr.entries])
        if isinstance(expr, JSArrayLiteral):
            return replace(expr, elements=[_subst_expr(el, subs) for el in expr.elements])
        if isinstance(expr, JSCallExpr):
            return replace(expr, callee=_subst_expr(expr.callee, subs), args=[_subst_expr(a, subs) for a in expr.args])
        if isinstance(expr, JSUnaryExpr):
            return replace(expr, arg=_subst_expr(expr.arg, subs))
        if isinstance(expr, JSUpdateExpr):
            return replace(expr, arg=_subst_expr(expr.arg, subs))
        if isinstance(expr, JSBinaryExpr):
            return replace(expr, left=_subst_expr(expr.left, subs), right=_subst_expr(expr.right, subs))
        if isinstance(expr, JSAssignExpr):
            return replace(expr, target=_subst_expr(expr.target, subs), value=_subst_expr(expr.value, subs))
        if isinstance(expr, JSTernaryExpr):
            return replace(
                expr,
                test=_subst_expr(expr.test, subs),
                consequent=_subst_expr(expr.consequent, subs),
                alternate=_subst_expr(expr.alternate, subs),
            )
        if isinstance(expr, JSLetExpr):
            return replace(expr, value=_subst_expr(expr.value, subs), body=_subst_expr(expr.body, subs))
        if isinstance(expr, JSTemplateLiteral):
            return replace(
                expr,
                parts=[p if isinstance(p, str) else _subst_expr(p, subs) for p in expr.parts],
            )
        if isinstance(expr, JSArrowFunc):
            if isinstance(expr.body, list):
                return replace(expr, body=_subst_stmts(expr.body, subs))
            return replace(expr, body=_subst_expr(expr.body, subs))
        return expr

    def _subst_stmts(stmts: list[JSStmt], subs: dict[str, JSExpr]) -> list[JSStmt]:
        out: list[JSStmt] = []
        for st in stmts:
            if isinstance(st, JSVarDecl):
                out.append(replace(st, init=_subst_expr(st.init, subs) if st.init is not None else None))
            elif isinstance(st, JSDestructVarDecl):
                out.append(replace(st, init=_subst_expr(st.init, subs)))
            elif isinstance(st, JSReturnStmt):
                out.append(replace(st, value=_subst_expr(st.value, subs) if st.value is not None else None))
            elif isinstance(st, JSIfStmt):
                out.append(
                    replace(
                        st,
                        test=_subst_expr(st.test, subs),
                        consequent=_subst_stmts(st.consequent, subs),
                        alternate=_subst_stmts(st.alternate, subs),
                    )
                )
            elif isinstance(st, JSSwitchStmt):
                out.append(
                    replace(
                        st,
                        discriminant=_subst_expr(st.discriminant, subs),
                        cases=[
                            JSSwitchCase(
                                _subst_expr(c.test, subs) if c.test is not None else None,
                                _subst_stmts(c.body, subs),
                            )
                            for c in st.cases
                        ],
                    )
                )
            elif isinstance(st, JSExprStmt):
                out.append(replace(st, expr=_subst_expr(st.expr, subs)))
            else:
                out.append(st)
        return out

    # 3. Statement compilation.
    def _gather_case_stmts(cases: list[JSSwitchCase], start_idx: int) -> list[JSStmt]:
        gathered: list[JSStmt] = []
        for case in cases[start_idx:]:
            done = False
            for st in case.body:
                if _has_nested_break([st]):
                    raise _ReducerError("nested break inside switch case is unsupported", call_span)
                if isinstance(st, JSBreakStmt):
                    done = True
                    break
                gathered.append(st)
                if isinstance(st, JSReturnStmt):
                    done = True
                    break
            if done:
                break
        return gathered

    def _compile(stmts: list[JSStmt]) -> JSExpr:
        if not stmts:
            raise _ReducerError("reducer path does not return a state", call_span)
        st, rest = stmts[0], stmts[1:]
        if isinstance(st, JSVarDecl):
            if st.init is None:
                raise _ReducerError("uninitialized local variable in reducer", st.span)
            return JSLetExpr(st.name, st.init, _compile(rest), st.span)
        if isinstance(st, JSDestructVarDecl):
            if not _is_flat_object_pattern(st.pattern):
                raise _ReducerError("unsupported destructuring pattern in reducer", st.span)
            assert isinstance(st.pattern, JSObjectPattern)
            tmp = _fresh("tmp")
            body = _compile(rest)
            for entry in reversed(st.pattern.entries):
                body = JSLetExpr(
                    entry.local_name,
                    JSMemberExpr(JSIdent(tmp, st.span), entry.key, False, st.span),
                    body,
                    st.span,
                )
            return JSLetExpr(tmp, st.init, body, st.span)
        if isinstance(st, JSReturnStmt):
            if st.value is None:
                raise _ReducerError("reducer return must have a value", st.span)
            return st.value
        if isinstance(st, JSIfStmt):
            ok, tv = _static(st.test)
            if ok:
                taken = st.consequent if _truthy(tv) else st.alternate
                return _compile(taken + rest)
            return JSTernaryExpr(
                st.test,
                _compile(st.consequent + rest),
                _compile(st.alternate + rest),
                st.span,
            )
        if isinstance(st, JSSwitchStmt):
            disc_ok, disc_val = _static(st.discriminant)
            case_vals: list[tuple[bool, Any]] = [
                _static(c.test) if c.test is not None else (True, None) for c in st.cases
            ]
            if disc_ok and all(ok for ok, _ in case_vals):
                match_idx: int | None = None
                default_idx: int | None = None
                for idx, case in enumerate(st.cases):
                    if case.test is None:
                        if default_idx is None:
                            default_idx = idx
                    elif _strict_eq(disc_val, case_vals[idx][1]):
                        match_idx = idx
                        break
                chosen = match_idx if match_idx is not None else default_idx
                if chosen is None:
                    return _compile(rest)
                return _compile(_gather_case_stmts(st.cases, chosen) + rest)

            # Dynamic discriminant or non-static case test: emit ternary chain.
            default_idx = next((i for i, c in enumerate(st.cases) if c.test is None), None)
            fallback = (
                _compile(_gather_case_stmts(st.cases, default_idx) + rest)
                if default_idx is not None
                else _compile(rest)
            )
            for idx in range(len(st.cases) - 1, -1, -1):
                case = st.cases[idx]
                if case.test is None:
                    continue
                branch_expr = _compile(_gather_case_stmts(st.cases, idx) + rest)
                cond = JSBinaryExpr("===", st.discriminant, case.test, st.span)
                fallback = JSTernaryExpr(cond, branch_expr, fallback, st.span)
            return fallback
        if isinstance(st, JSBreakStmt):
            raise _ReducerError("unexpected break statement in reducer", st.span)
        if isinstance(st, JSUnsupportedStmt):
            raise _ReducerError(f"reducer path for this action is unsupported: {st.reason}", st.span)
        raise _ReducerError("reducer must be a pure function of state and action", st.span)

    if isinstance(fn.body, list):
        alpha_body, _ = _alpha_stmts(fn.body, ren, action_map, action_ident, action_whole)
        if prefix_stmts:
            subs = {st.name: st.init for st in prefix_stmts if isinstance(st, JSVarDecl) and st.init is not None}
            alpha_body = _subst_stmts(alpha_body, subs)
        result_expr = _compile(alpha_body)
    else:
        alpha_expr = _alpha_expr(fn.body, ren, action_map, action_ident, action_whole)
        if prefix_stmts:
            subs = {st.name: st.init for st in prefix_stmts if isinstance(st, JSVarDecl) and st.init is not None}
            alpha_expr = _subst_expr(alpha_expr, subs)
        result_expr = alpha_expr

    return JSArrowFunc(
        params=[state_param_name],
        body=result_expr,
        span=call_span,
        param_patterns=state_patterns,
    )


def _resolve_reducer(
    hook: ReactReducerHook,
    comp: ReactComponentDef,
    model: ReactAppModel,
) -> tuple[str, Function, str | None] | None:
    """Return ``(display_name, fn, owner_file)`` or ``None`` if unresolvable."""
    comp_file = comp.span.file if comp.span is not None else None
    if isinstance(hook.reducer, JSArrowFunc):
        return hook.state_name, hook.reducer, comp_file
    if isinstance(hook.reducer, JSIdent):
        name = hook.reducer.name
        if name in comp.helpers:
            return name, comp.helpers[name], comp_file
        if comp_file is not None and comp_file in model.function_modules:
            target = resolve_binding(model.function_modules, comp_file, name)
            if target is not None:
                owner, sym = target
                fn = model.function_modules[owner].functions.get(sym)
                if fn is not None:
                    return name, fn, owner
        fn = model.module_functions.get(name)
        if fn is not None:
            return name, fn, fn.span.file if fn.span is not None else comp_file
    return None


def _rewrite_dispatch_refs(
    value: Any,
    dispatch_name: str,
    setter_name: str,
    reducer_name: str,
    fn: Function,
    warn: Callable[[str, SourceSpan | None], None],
    warned_spans: set[tuple[str, int, int] | None],
) -> Any:
    """Reflectively rewrite ``dispatch_name(action)`` calls to functional state updates."""

    def emit_once(msg: str, span: SourceSpan | None) -> None:
        key = (msg, _span_key(span))  # type: ignore[assignment]
        if key not in warned_spans:
            warned_spans.add(key)  # type: ignore[arg-type]
            warn(msg, span)

    def _fn_shadows(f: JSArrowFunc | JSFuncDecl) -> bool:
        if dispatch_name in f.params:
            return True
        for _, pat in f.param_patterns:
            if dispatch_name in pattern_names(pat):
                return True
        return False

    def _rewrite_stmt_list(stmts: list[JSStmt]) -> list[JSStmt]:
        out: list[JSStmt] = []
        shadowed = False
        for st in stmts:
            if shadowed:
                out.append(st)
                continue
            if isinstance(st, JSVarDecl):
                new_init = walk(st.init) if st.init is not None else None
                out.append(replace(st, init=new_init))
                if st.name == dispatch_name:
                    shadowed = True
            elif isinstance(st, JSDestructVarDecl):
                new_init = walk(st.init)
                out.append(replace(st, init=new_init))
                if dispatch_name in pattern_names(st.pattern):
                    shadowed = True
            elif isinstance(st, JSFuncDecl):
                if st.name == dispatch_name:
                    shadowed = True
                    out.append(st)
                elif _fn_shadows(st):
                    out.append(st)
                else:
                    out.append(replace(st, body=_rewrite_stmt_list(st.body)))
            else:
                out.append(walk(st))
        return out

    def walk(node: Any) -> Any:
        if isinstance(node, (IRType, SourceSpan, Path)) or node is None:
            return node
        if isinstance(node, list):
            if node and all(
                isinstance(
                    item,
                    (
                        JSVarDecl,
                        JSDestructVarDecl,
                        JSFuncDecl,
                        JSExprStmt,
                        JSIfStmt,
                        JSSwitchStmt,
                        JSBreakStmt,
                        JSReturnStmt,
                        JSForOfStmt,
                        JSUnsupportedStmt,
                    ),
                )
                for item in node
            ):
                return _rewrite_stmt_list(node)
            return [walk(item) for item in node]
        if isinstance(node, tuple):
            return tuple(walk(item) for item in node)
        if isinstance(node, dict):
            return {k: walk(v) for k, v in node.items()}
        if isinstance(node, (JSArrowFunc, JSFuncDecl)):
            if _fn_shadows(node):
                return node
            if isinstance(node.body, list):
                return replace(node, body=_rewrite_stmt_list(node.body))
            return replace(node, body=walk(node.body))
        if isinstance(node, JSCallExpr):
            if isinstance(node.callee, JSIdent) and node.callee.name == dispatch_name:
                if len(node.args) != 1:
                    msg = f"useReducer dispatch '{dispatch_name}' must be called directly with one action"
                    emit_once(msg, node.span)
                    return JSCallExpr(
                        JSIdent(setter_name, node.callee.span),
                        [JSUnsupportedExpr(f"{dispatch_name}(...)", msg, node.span)],
                        node.span,
                    )
                try:
                    updater = _specialize(fn, node.args[0], node.span)
                except _ReducerError as exc:
                    msg = f"could not specialize reducer '{reducer_name}' for dispatch: {exc.message}"
                    emit_once(msg, exc.span or node.span)
                    return JSCallExpr(
                        JSIdent(setter_name, node.callee.span),
                        [JSUnsupportedExpr(f"{dispatch_name}(...)", exc.message, node.span)],
                        node.span,
                    )
                return JSCallExpr(JSIdent(setter_name, node.callee.span), [updater], node.span)
            return replace(node, callee=walk(node.callee), args=[walk(a) for a in node.args])
        if isinstance(node, JSIdent) and node.name == dispatch_name:
            emit_once(
                f"useReducer dispatch '{dispatch_name}' must be called directly with one action",
                node.span,
            )
            return node
        if is_dataclass(node):
            updates = {}
            for f in fields(node):
                cur = getattr(node, f.name)
                new = walk(cur)
                if new is not cur:
                    updates[f.name] = new
            return replace(node, **updates) if updates else node
        return node

    return walk(value)


def desugar_reducers(
    model: ReactAppModel,
    diag: Callable[[str, SourceSpan | None], None],
) -> ReactAppModel:
    """Desugar ``useReducer`` hooks across all components before type inference."""
    if not any(comp.reducer_hooks for comp in model.components.values()):
        return model

    new_components: dict[str, ReactComponentDef] = {}
    for comp_name, comp in model.components.items():
        if not comp.reducer_hooks:
            new_components[comp_name] = comp
            continue

        comp_file = comp.span.file if comp.span is not None else None
        state_hooks = list(comp.state_hooks)
        unsupported_hooks = list(comp.unsupported_hooks)
        helpers = dict(comp.helpers)
        local_stmts = list(comp.local_stmts)
        returns = list(comp.returns)

        for hook in comp.reducer_hooks:
            resolved = _resolve_reducer(hook, comp, model)
            if resolved is None:
                diag(
                    f"could not resolve reducer for useReducer '{hook.state_name}' in '{comp.name}'",
                    hook.span,
                )
                unsupported_hooks.append(("useReducer", hook.span))
                continue

            reducer_name, fn, owner_file = resolved
            pat_map = dict(fn.param_patterns)
            if (
                len(fn.params) != 2
                or fn.variadic
                or (1 in pat_map and not _is_flat_object_pattern(pat_map[1]))
            ):
                diag(
                    f"could not resolve reducer for useReducer '{hook.state_name}' in '{comp.name}'",
                    hook.span,
                )
                unsupported_hooks.append(("useReducer", hook.span))
                continue

            if comp_file is not None and owner_file is not None and owner_file != comp_file:
                free = _free_idents(fn)
                if free:
                    diag(
                        f"imported reducer '{reducer_name}' references module bindings '{free[0]}'; define it in the component module",
                        hook.span,
                    )
                    unsupported_hooks.append(("useReducer", hook.span))
                    continue

            type_hint: IRType | None = None
            if fn.return_type is not None and fn.return_type.kind != "unknown":
                type_hint = fn.return_type
            elif fn.param_types and fn.param_types[0].kind != "unknown":
                type_hint = fn.param_types[0]

            setter_name = f"__reducer_set_{hook.state_name}"
            state_hooks.append(
                ReactStateHook(
                    state_name=hook.state_name,
                    setter_name=setter_name,
                    initial_expr=hook.initial_expr,
                    type_hint=type_hint,
                    span=hook.span,
                )
            )

            warned: set[tuple[str, int, int] | None] = set()
            helpers = _rewrite_dispatch_refs(
                helpers, hook.dispatch_name, setter_name, reducer_name, fn, diag, warned
            )
            local_stmts = _rewrite_dispatch_refs(
                local_stmts, hook.dispatch_name, setter_name, reducer_name, fn, diag, warned
            )
            returns = _rewrite_dispatch_refs(
                returns, hook.dispatch_name, setter_name, reducer_name, fn, diag, warned
            )

        state_hooks.sort(key=lambda h: (h.span.line, h.span.column) if h.span is not None else (0, 0))
        new_components[comp_name] = replace(
            comp,
            state_hooks=state_hooks,
            reducer_hooks=[],
            unsupported_hooks=unsupported_hooks,
            helpers=helpers,
            local_stmts=local_stmts,
            returns=returns,
        )

    return replace(model, components=new_components)
