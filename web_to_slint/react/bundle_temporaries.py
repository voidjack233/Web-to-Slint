"""Recognize local aliases introduced when a bundler inlines a pure expression."""

from dataclasses import fields, is_dataclass, replace

from ..javascript.script_ast import (
    JSArrowFunc, JSAssignExpr, JSBinaryExpr, JSCallExpr, JSDestructVarDecl, JSFuncDecl,
    JSIdent, JSLetExpr, JSMemberExpr, JSStmt, JSTernaryExpr, JSUnaryExpr, JSUpdateExpr, JSVarDecl, pattern_names,
)


def _descendants(value, path=()):
    if is_dataclass(value):
        yield value, path
        for f in fields(value):
            yield from _descendants(getattr(value, f.name), (*path, (value, f.name)))
    elif isinstance(value, (tuple, list)):
        for item in value:
            yield from _descendants(item, path)


def _eager_child(parent, field: str) -> bool:
    return (
        isinstance(parent, JSBinaryExpr) and field == "left"
        or isinstance(parent, JSTernaryExpr) and field == "test"
        or isinstance(parent, JSMemberExpr) and field == "obj"
        or isinstance(parent, JSCallExpr) and field == "callee"
        or isinstance(parent, JSUnaryExpr) and field == "arg"
    )


def fold_inlined_temporaries(stmts: list[JSStmt]) -> list[JSStmt]:
    """Fold a single eager assignment of an identifier into a compiler temporary.

    Inlining can turn `check(value)` into `(temp=value).field || temp.other`.
    Only eliminate the temporary when all its reads are dominated by the
    assignment within one expression and the source identifier is read-only.
    """
    candidates = [s for s in stmts if isinstance(s, JSVarDecl) and s.init is None]
    if not candidates:
        return stmts
    nodes = list(_descendants(stmts))
    locals_ = {s.name for s in stmts if isinstance(s, JSVarDecl)}
    for stmt in stmts:
        if isinstance(stmt, JSDestructVarDecl):
            locals_.update(pattern_names(stmt.pattern))
    replacements = {}
    wrappers = {}
    dropped = set()
    for declaration in candidates:
        name = declaration.name
        if any(
            isinstance(n, JSVarDecl) and n is not declaration and n.name == name
            or isinstance(n, (JSArrowFunc, JSFuncDecl)) and name in n.params
            for n, _ in nodes
        ):
            continue
        users = [(n, path) for n, path in nodes if isinstance(n, JSIdent) and n.name == name]
        if not users:
            continue
        _, write_path = users[0]
        assignment, field = write_path[-1]
        if not (isinstance(assignment, JSAssignExpr) and assignment.op == "=" and field == "left"):
            continue
        source = assignment.right
        if any(isinstance(n, JSIdent) and n.name == name for n, _ in _descendants(source)):
            continue
        if isinstance(source, JSIdent) and source.name in locals_ and any(
            isinstance(n, JSAssignExpr) and isinstance(n.left, JSIdent) and n.left.name == source.name
            or isinstance(n, JSUpdateExpr) and isinstance(n.arg, JSIdent) and n.arg.name == source.name
            for n, _ in nodes
        ):
            continue
        paths = [path for _, path in users[1:]]
        if any(path[-1][1] == "left" and isinstance(path[-1][0], JSAssignExpr)
               or isinstance(path[-1][0], JSUpdateExpr) for path in paths):
            continue
        for i in range(len(write_path) - 1, -1, -1):
            parent, _ = write_path[i]
            if all(len(path) > i and path[i][0] is parent for path in paths):
                break
        else:
            continue
        eager = write_path[i:-1]
        if not all(_eager_child(parent, field) for parent, field in eager):
            continue
        if any(any(isinstance(parent, (JSArrowFunc, JSFuncDecl)) for parent, _ in path[i:]) for path in paths):
            continue
        if isinstance(source, JSIdent) and source.name in locals_:
            replacements[id(assignment)] = source
            replacements.update({id(n): replace(source, span=n.span) for n, _ in users[1:]})
        elif isinstance(write_path[i][0], (JSBinaryExpr, JSTernaryExpr, JSMemberExpr, JSUnaryExpr)):
            replacements[id(assignment)] = JSIdent(name, assignment.span)
            wrappers.setdefault(id(write_path[i][0]), []).append((name, source))
        else:
            continue
        dropped.add(id(declaration))

    def rewrite(node):
        if id(node) in replacements:
            return replacements[id(node)]
        if isinstance(node, list):
            return [rewrite(n) for n in node if id(n) not in dropped]
        if isinstance(node, tuple):
            return tuple(rewrite(n) for n in node)
        if is_dataclass(node):
            value = replace(node, **{f.name: rewrite(getattr(node, f.name)) for f in fields(node)})
            for name, source in reversed(wrappers.get(id(node), ())):
                value = JSLetExpr(name, rewrite(source), value, value.span)
            return value
        return node

    return rewrite(stmts) if dropped else stmts
