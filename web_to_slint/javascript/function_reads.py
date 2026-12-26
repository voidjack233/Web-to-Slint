"""Conservative proof that a direct function call only reads literal data."""

from __future__ import annotations

from .module_scope import Function
from .script_ast import (
    JSArrayLiteral, JSArrowFunc, JSBinaryExpr, JSCallExpr, JSIdent, JSIfStmt, JSLiteral,
    JSMemberExpr, JSObjectLiteral, JSReturnStmt, JSTemplateLiteral, JSTernaryExpr,
    JSUnaryExpr, JSVarDecl, static_member_key,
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
