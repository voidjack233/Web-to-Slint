"""Recognize a materialized collection before Slint's expression capability checks."""

from dataclasses import replace

from ..ir import IRCollectionDerivation, IRCollectionStage, IRVarRefExpr
from ..javascript.expression_lowerer import contains_unsupported, lower_js_expr
from ..javascript.script_ast import (
    JSArrayLiteral, JSArrowFunc, JSCallExpr, JSIdent, JSMemberExpr, JSReturnStmt,
)


def _method(expr, name):
    return (
        isinstance(expr, JSCallExpr) and not expr.optional
        and isinstance(expr.callee, JSMemberExpr) and not expr.callee.optional
        and not expr.callee.computed and expr.callee.prop == name
    )


def collection_candidate(stmt, memos):
    """Return the two calls and optional outer memo for a supported declaration shape."""
    expr = getattr(stmt, "init", None)
    memo = None
    if isinstance(expr, JSCallExpr) and expr.span in memos and expr.args:
        memo = expr
        calculation = memo.args[0]
        if not isinstance(calculation, JSArrowFunc) or calculation.params:
            return None
        expr = calculation.body
        if isinstance(expr, list):
            if len(expr) != 1 or not isinstance(expr[0], JSReturnStmt):
                return None
            expr = expr[0].value
    if _method(expr, "map") and _method(expr.callee.obj, "filter"):
        return expr.callee.obj, expr, memo
    return None


def lower_collection(name, candidate, env, issue):
    filter_call, map_call, memo = candidate
    span = map_call.span

    def fail(message):
        env.diag("warning", "filter().map(): " + message, span)
        return None

    source, source_type = lower_js_expr(filter_call.callee.obj, env)
    if issue:
        return fail(issue)
    if not (
        isinstance(source, IRVarRefExpr) and source.scope == "state" and not source.field_path
        and source_type.kind == "list" and source_type.element_type.kind == "struct"
    ):
        return fail("requires a root useState collection of structured rows")

    element = source_type.element_type
    compiler = env.pure_functions
    placeholder = "#collection-item"
    scoped = replace(
        env, strict_pure=True,
        local_exprs={**env.local_exprs, placeholder: (IRVarRefExpr("local", placeholder), element)},
    )

    def stage(call):
        if len(call.args) != 1:
            return None
        callback = compiler.lookup(call.args[0], scoped)
        if callback is None:
            return None
        _, fn, _ = callback
        # Index and original-array arguments need distinct stage semantics.
        if len(fn.params) > 1 or fn.variadic:
            return None
        value, value_type = compiler.call(
            JSCallExpr(call.args[0], [JSIdent(placeholder, span)][:len(fn.params)], span),
            scoped, None,
        )
        if contains_unsupported(value):
            return None
        return IRCollectionStage(element, value_type, placeholder, value)

    predicate, projection = stage(filter_call), stage(map_call)
    if predicate is None or predicate.output_type.kind != "bool":
        return fail("filter needs a pure boolean function with at most one row parameter")
    if projection is None or projection.output_type.kind != "struct":
        return fail("map needs a pure structured projection with at most one row parameter")

    dependencies = None
    if memo and len(memo.args) != 1:
        if len(memo.args) != 2 or not isinstance(memo.args[1], JSArrayLiteral):
            return fail("collection useMemo dependencies must be an inline array")
        dependencies = []
        for dependency in memo.args[1].elements:
            value, _ = lower_js_expr(dependency, env)
            if contains_unsupported(value):
                return fail("unresolved collection useMemo dependency")
            dependencies.append(value)
    return IRCollectionDerivation(name, source, predicate, projection, dependencies, span)
