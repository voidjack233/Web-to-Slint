"""Conservative proof that a direct function call only reads literal data."""

from __future__ import annotations

from .module_scope import Function
from .script_ast import (
    JSArrayLiteral, JSArrowFunc, JSBinaryExpr, JSCallExpr, JSIdent, JSIfStmt, JSLiteral,
    JSMemberExpr, JSNewExpr, JSObjectLiteral, JSReturnStmt, JSTemplateLiteral, JSTernaryExpr,
    JSAssignExpr, JSDestructVarDecl, JSExpr, JSExprStmt, JSForOfStmt, JSFuncDecl,
    JSLetExpr, JSSpreadElement, JSStmt, JSSwitchStmt, JSTryStmt, JSUpdateExpr,
    JSUnaryExpr, JSVarDecl, pattern_names, static_member_key,
)

_READ_METHODS = frozenset({
    "trim", "toLowerCase", "toUpperCase", "includes", "startsWith", "endsWith",
    "indexOf", "lastIndexOf", "some", "every",
})


def literal_data(value) -> bool:
    if isinstance(value, JSLiteral):
        return True
    if isinstance(value, JSArrayLiteral):
        return all(literal_data(item) for item in value.elements)
    if isinstance(value, JSObjectLiteral):
        return all(key is not None and literal_data(expr) for key, expr in value.entries)
    return False


def scalar_reader(fn: Function, known_bindings: set[str] | None = None) -> bool:
    """Verify all paths without assuming a particular argument or capture value."""
    known = known_bindings or set()
    return not fn.variadic and not fn.param_defaults and not fn.param_patterns and _reader_body(fn, known, known)


def _reader_body(fn: Function, scalars: set[str], bound: set[str]) -> bool:
    scalars = scalars - set(fn.params)
    bound = bound | set(fn.params)
    if not isinstance(fn.body, list):
        return _scalar(fn.body, scalars, bound)
    return _statements(fn.body, scalars, bound)


def _statements(stmts, scalars: set[str], bound: set[str]) -> bool:
    for stmt in stmts:
        if isinstance(stmt, JSVarDecl) and stmt.init is not None and _readonly(stmt.init, scalars, bound):
            if _scalar(stmt.init, scalars, bound):
                scalars.add(stmt.name)
            else:
                scalars.discard(stmt.name)
            bound.add(stmt.name)
        elif isinstance(stmt, JSIfStmt) and _readonly(stmt.test, scalars, bound):
            if not (_statements(stmt.consequent, set(scalars), set(bound)) and _statements(stmt.alternate, set(scalars), set(bound))):
                return False
        elif isinstance(stmt, JSReturnStmt) and (stmt.value is None or _scalar(stmt.value, scalars, bound)):
            pass
        else:
            return False
    return True


def _readonly(expr, scalars: set[str], bound: set[str]) -> bool:
    if isinstance(expr, JSIdent):
        return expr.name in bound
    if isinstance(expr, JSLiteral):
        return True
    if isinstance(expr, JSMemberExpr):
        return _readonly(expr.obj, scalars, bound) and (expr.index_expr is None or _readonly(expr.index_expr, scalars, bound))
    return _scalar(expr, scalars, bound)


def _scalar(expr, scalars: set[str], bound: set[str]) -> bool:
    if isinstance(expr, JSLiteral):
        return True
    if isinstance(expr, JSIdent):
        return expr.name in scalars
    if isinstance(expr, JSUnaryExpr):
        return expr.op in ("!", "+", "-", "typeof", "void") and _readonly(expr.arg, scalars, bound)
    if isinstance(expr, JSBinaryExpr):
        if expr.op in ("&&", "||", "??"):
            return _scalar(expr.left, scalars, bound) and _scalar(expr.right, scalars, bound)
        return expr.op in ("+", "-", "*", "/", "%", "==", "===", "!=", "!==", "<", "<=", ">", ">=") and (
            _readonly(expr.left, scalars, bound) and _readonly(expr.right, scalars, bound)
        )
    if isinstance(expr, JSTernaryExpr):
        return _readonly(expr.test, scalars, bound) and _scalar(expr.consequent, scalars, bound) and _scalar(expr.alternate, scalars, bound)
    if isinstance(expr, JSTemplateLiteral):
        return all(isinstance(p, str) or _readonly(p, scalars, bound) for p in expr.parts)
    if isinstance(expr, JSCallExpr) and isinstance(expr.callee, JSMemberExpr):
        method = static_member_key(expr.callee)
        if method not in _READ_METHODS or not _readonly(expr.callee.obj, scalars, bound):
            return False
        if method in ("some", "every"):
            return len(expr.args) == 1 and isinstance(expr.args[0], JSArrowFunc) and _reader_body(expr.args[0], scalars, bound)
        return all(_readonly(arg, scalars, bound) for arg in expr.args)
    return False


def free_identifiers(fn: Function, global_names: frozenset[str] = frozenset()) -> list[str]:
    """Return free identifier names referenced inside a function."""
    free: list[str] = []
    seen: set[str] = set()
    pat_map = dict(fn.param_patterns)
    bound: set[str] = set(global_names)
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
        elif isinstance(expr, (JSCallExpr, JSNewExpr)):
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
            visit_expr(expr.left, local_bound)
            visit_expr(expr.right, local_bound)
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
            for _, default in expr.param_defaults:
                visit_expr(default, inner)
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
            elif isinstance(st, JSTryStmt):
                visit_stmts(st.try_body, cur)
                if st.catch_body is not None:
                    catch_bound = cur | ({st.catch_param} if st.catch_param else set())
                    visit_stmts(st.catch_body, catch_bound)
                if st.finally_body is not None:
                    visit_stmts(st.finally_body, cur)
            elif isinstance(st, JSFuncDecl):
                inner = set(cur) | {st.name}
                fp = dict(st.param_patterns)
                for i, p in enumerate(st.params):
                    if i in fp:
                        inner.update(pattern_names(fp[i]))
                    elif p:
                        inner.add(p)
                for _, default in st.param_defaults:
                    visit_expr(default, inner)
                visit_stmts(st.body, inner)

    for _, default in fn.param_defaults:
        visit_expr(default, bound)
    if isinstance(fn.body, list):
        visit_stmts(fn.body, bound)
    else:
        visit_expr(fn.body, bound)
    return free
