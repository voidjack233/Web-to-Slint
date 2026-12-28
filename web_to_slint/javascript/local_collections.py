"""Syntactic ownership checks for local dictionary mutation."""

from dataclasses import fields, is_dataclass

from .script_ast import (
    JSArrowFunc, JSAssignExpr, JSBinaryExpr, JSCallExpr, JSDestructVarDecl, JSExprStmt, JSForOfStmt, JSFuncDecl, JSIdent, JSIfStmt, JSLiteral,
    JSMemberExpr, JSReturnStmt, JSTernaryExpr, JSUnaryExpr, JSUpdateExpr, JSVarDecl, SourceSpan, pattern_names, static_member_key,
)


def nodes(value):
    """Visit source nodes, including nodes in statement sequences."""
    if isinstance(value, (list, tuple, dict)):
        for item in value.values() if isinstance(value, dict) else value:
            yield from nodes(item)
    elif is_dataclass(value) and not isinstance(value, SourceSpan):
        yield value
        for f in fields(value):
            yield from nodes(getattr(value, f.name))


def record_target(member):
    path = []
    while isinstance(member, JSMemberExpr) and not member.optional:
        if isinstance(member.obj, JSIdent):
            key = member.index_expr if member.computed else JSLiteral(member.prop, "string", member.span)
            if key is not None:
                return member.obj.name, key, tuple(reversed(path))
        name = static_member_key(member)
        if name is None:
            return None
        path.append(name)
        member = member.obj
    return None


def mutation_root(expr):
    if isinstance(expr, JSCallExpr) and isinstance(expr.callee, JSMemberExpr) and not expr.optional:
        receiver = expr.callee.obj
        if isinstance(receiver, JSIdent) and static_member_key(expr.callee) in ("set", "add", "delete", "clear", "splice", "push"):
            return receiver.name
    if isinstance(expr, (JSAssignExpr, JSUpdateExpr, JSUnaryExpr)):
        if isinstance(expr, JSUnaryExpr) and expr.op != "delete":
            return None
        target = record_target(expr.left if isinstance(expr, JSAssignExpr) else expr.arg)
        return target[0] if target is not None else None
    return None


def writes_in(expr):
    if isinstance(expr, JSBinaryExpr) and expr.op == ",":
        yield from writes_in(expr.left)
        yield from writes_in(expr.right)
    else:
        yield expr


def escapes(name, statements, *, record_struct=False):
    """Only direct local reads and supported receiver operations may observe the handle."""
    def visit(node, ancestors=(), nested=False, returning=False, discarded=False):
        parent, _ = ancestors[0] if ancestors else (None, False)
        grandparent, grandparent_discarded = ancestors[1] if len(ancestors) > 1 else (None, False)
        returning = returning or isinstance(node, JSReturnStmt) and not nested
        if isinstance(node, JSIdent) and node.name == name:
            if returning and not nested:
                return False
            if isinstance(parent, JSMemberExpr) and parent.obj is node:
                if not record_struct:
                    return False
                # For a structured record, extracting an entire row can retain an
                # alias to a later field mutation. Direct field reads don't escape.
                return not (
                    isinstance(grandparent, JSMemberExpr) and grandparent.obj is parent
                    or isinstance(grandparent, JSAssignExpr) and grandparent.left is parent
                    or isinstance(grandparent, JSIfStmt) and grandparent.test is parent
                    or isinstance(grandparent, JSBinaryExpr) and grandparent.op in ("&&", "||")
                    and grandparent.left is parent and grandparent_discarded
                    or isinstance(grandparent, JSUnaryExpr) and grandparent.op in ("!", "delete")
                )
            return True
        if isinstance(node, JSForOfStmt):
            lineage = ((node, discarded), *ancestors[:1])
            if visit(node.iterable, lineage, nested, returning):
                return True
            return (node.var_name != name or node.binding_kind not in ("const", "let")) and visit(
                node.body, lineage, nested, returning,
            )
        if isinstance(node, (list, tuple)):
            if any(
                isinstance(child, JSVarDecl) and child.kind in ("const", "let") and child.name == name
                or isinstance(child, JSDestructVarDecl) and child.kind in ("const", "let")
                and name in pattern_names(child.pattern)
                or isinstance(child, JSFuncDecl) and child.name == name
                for child in node
            ):
                return False
            return any(visit(child, ancestors, nested, returning, discarded) for child in node)
        if isinstance(node, (JSFuncDecl, JSArrowFunc)):
            if name in node.params or any(name in pattern_names(p) for _, p in node.param_patterns):
                return False
            nested = True
        if is_dataclass(node) and not isinstance(node, SourceSpan):
            lineage = ((node, discarded), *ancestors[:1])
            for f in fields(node):
                discard_child = (
                    isinstance(node, JSExprStmt) and f.name == "expr"
                    or isinstance(node, JSBinaryExpr) and node.op == "," and (f.name == "left" or discarded)
                    or discarded and isinstance(node, JSBinaryExpr) and node.op in ("&&", "||")
                    or discarded and isinstance(node, JSTernaryExpr) and f.name in ("consequent", "alternate")
                )
                if visit(getattr(node, f.name), lineage, nested, returning, discard_child):
                    return True
        return False

    return visit(statements)
