"""Validate React memo calculations and lower them using native pure functions."""

from __future__ import annotations

from dataclasses import fields, is_dataclass, replace

from ..ir import (
    COLLECTION_ACCUMULATOR, COLLECTION_INDEX, COLLECTION_ITEM, IRCallExpr, IRCollectionExpr,
    IRFieldAccessExpr, IRForOfAction, IRIfAction, IRIndexExpr, IRLetAction, IRLetValueExpr, IRLiteralExpr, IRLocalCollectionAction, IRSetLocalAction, IRTryCatchAction,
    IRStructLiteralExpr, IRTernaryExpr, IRType, IRUnsupportedExpr, IRVarRefExpr,
)
from ..javascript.expression_lowerer import JSLoweringEnv, contains_unsupported, lower_js_expr
from ..javascript.function_lowerer import reachable_functions
from ..javascript.function_reads import free_identifiers
from ..javascript.script_ast import (
    JSArrayLiteral, JSArrowFunc, JSAssignExpr, JSCallExpr, JSDestructVarDecl, JSFuncDecl, JSIdent,
    JSMemberExpr, JSReturnStmt, JSUpdateExpr, JSVarDecl,
    pattern_names, static_member_key,
)
from ..javascript.struct_types import coerce_value, field_expr
from .react_ast import ReactComponentDef


def _children(value):
    if isinstance(value, dict):
        return value.values()
    if isinstance(value, (list, tuple)):
        return value
    if is_dataclass(value):
        return (getattr(value, f.name) for f in fields(value))
    return ()


def memo_call_key(callee):
    if isinstance(callee, JSIdent):
        return callee.name, None
    if isinstance(callee, JSMemberExpr) and isinstance(callee.obj, JSIdent):
        key = static_member_key(callee)
        if key is not None:
            return callee.obj.name, key
    return None


def memo_calls(value, symbols):
    if not symbols:
        return
    if isinstance(value, (JSArrowFunc, JSFuncDecl)):
        shadowed = set(value.params)
        for _, pattern in value.param_patterns:
            shadowed.update(pattern_names(pattern))
        if isinstance(value.body, list):
            for stmt in value.body:
                shadowed.update(statement_names(stmt))
        symbols = {key for key in symbols if key[0] not in shadowed}
    if isinstance(value, JSCallExpr) and memo_call_key(value.callee) in symbols:
        yield value
    for child in _children(value):
        yield from memo_calls(child, symbols)


def contains_return(stmt):
    if isinstance(stmt, (JSArrowFunc, JSFuncDecl)):
        return False
    return isinstance(stmt, JSReturnStmt) or any(contains_return(c) for c in _children(stmt))


def statement_names(stmt):
    if isinstance(stmt, (JSVarDecl, JSFuncDecl)):
        return {stmt.name}
    if isinstance(stmt, JSDestructVarDecl):
        return pattern_names(stmt.pattern)
    return set()


def memo_issues(comp: ReactComponentDef, collection_initializers=()):
    """Validate memo calls and selected materialized collection declarations."""
    checked_spans = set(comp.memo_calls) | set(collection_initializers)
    if not checked_spans:
        return {}
    declarations = dict(comp.helpers)
    positions = {name: fn.span for name, fn in comp.helpers.items() if isinstance(fn, JSArrowFunc)}
    for stmt in comp.local_stmts:
        if isinstance(stmt, (JSVarDecl, JSDestructVarDecl)) and stmt.init is not None:
            for name in statement_names(stmt):
                declarations[name] = JSArrowFunc([], stmt.init, stmt.span)
                positions[name] = stmt.span
    for hook in comp.state_hooks:
        declarations[hook.state_name] = JSArrowFunc([], hook.initial_expr, hook.span)
        positions[hook.state_name] = hook.span
    edges = {name: set(free_identifiers(fn)) & declarations.keys() for name, fn in declarations.items()}

    def reachable(name):
        seen = set()
        pending = list(edges[name])
        while pending:
            ref = pending.pop()
            if ref not in seen:
                seen.add(ref)
                pending.extend(edges[ref] - seen)
        return seen

    def render_writes(value):
        if isinstance(value, (JSArrowFunc, JSFuncDecl)):
            return
        if isinstance(value, (JSAssignExpr, JSUpdateExpr)):
            target = value.left if isinstance(value, JSAssignExpr) else value.arg
            while isinstance(target, JSMemberExpr):
                target = target.obj
            if isinstance(target, JSIdent):
                yield target.name
        for child in _children(value):
            yield from render_writes(child)

    writes = set(render_writes(comp.local_stmts))
    issues = {}
    for stmt in comp.local_stmts:
        call = getattr(stmt, "init", None)
        if call is None or call.span not in checked_spans:
            continue
        names = statement_names(stmt)
        refs = set().union(*(reachable(name) for name in names))
        if names & refs:
            issues[call.span] = "circular dependency involving " + ", ".join(sorted(names & refs))
            continue
        forward = sorted(
            name for name in refs if positions.get(name) is not None and
            (positions[name].line, positions[name].column) > (stmt.span.line, stmt.span.column)
        )
        if forward:
            issues[call.span] = f"forward capture of '{forward[0]}' before its render declaration"
            continue
        mutable = sorted(writes & (names | refs))
        if mutable:
            if call.span in comp.memo_calls:
                issues[call.span] = f"render-time mutation of '{mutable[0]}' makes memoization observable"
            else:
                issues[call.span] = f"render-time mutation of '{mutable[0]}' prevents collection materialization"
    return issues


def _path(value, suffix=()):
    if isinstance(value, IRVarRefExpr):
        return value.scope, value.name, value.field_path + suffix
    if isinstance(value, IRFieldAccessExpr):
        return _path(value.target, (value.field,) + suffix)
    if isinstance(value, IRCallExpr) and value.callee == "len":
        return _path(value.args[0], ("length",) + suffix)
    return None


def _stable_dependency(expr):
    if isinstance(expr, JSIdent):
        return True
    return (
        isinstance(expr, JSMemberExpr) and not expr.optional
        and static_member_key(expr) is not None and _stable_dependency(expr.obj)
    )


def _uncovered_reads(expr, dependencies, stable_values, aliases, compiler):
    """Follow native arguments and local aliases to the render property paths they read."""
    functions = {fn.name: fn for fn in compiler.declarations}
    missing = set()

    def in_render(value, bindings):
        path = _path(value)
        if path is not None and path[:2] in bindings:
            arg, outer = bindings[path[:2]]
            expr = in_render(arg, outer)
            for field in path[2]:
                expr = field_expr(expr, field)
            return expr
        if isinstance(value, IRCallExpr):
            return replace(value, args=[in_render(a, bindings) for a in value.args])
        return value

    def scan(value, bindings, suffix=()):
        if stable_values and in_render(value, bindings) in stable_values:
            return
        path = _path(value, suffix)
        if path is not None:
            scope, name, fields = path
            if scope == "const":
                return
            if (scope, name) in bindings:
                arg, outer = bindings[scope, name]
                scan(arg, outer, fields)
                return
            if any(scope == ds and name == dn and fields[:len(df)] == df for ds, dn, df in dependencies):
                return
            if scope == "derived" and name in aliases:
                scan(aliases[name], {}, fields)
                return
            missing.add(".".join((name, *fields)))
        elif isinstance(value, IRFieldAccessExpr):
            scan(value.target, bindings, (value.field,) + suffix)
        elif isinstance(value, IRStructLiteralExpr) and suffix:
            if suffix[0] in value.fields:
                scan(value.fields[suffix[0]], bindings, suffix[1:])
        elif isinstance(value, IRTernaryExpr):
            scan(value.condition, bindings)
            scan(value.when_true, bindings, suffix)
            scan(value.when_false, bindings, suffix)
        elif isinstance(value, IRLetValueExpr):
            scan(value.value, bindings)
            locals = {**bindings, ("local", value.name): (value.value, bindings)}
            scan(value.result, locals, suffix)
        elif isinstance(value, IRCollectionExpr):
            scan(value.source, bindings)
            local = bind_iteration(bindings, COLLECTION_ITEM, COLLECTION_INDEX, COLLECTION_ACCUMULATOR)
            for stage in value.stages:
                scan(stage.initial, bindings)
                scan(stage.expression, local)
                if stage.order is not None:
                    scan(stage.order.descending, bindings)
        elif isinstance(value, IRCallExpr) and value.callee in functions:
            fn = functions[value.callee]
            actions(fn.body, {("event", p): (a, bindings) for (p, _), a in zip(fn.params, value.args)}, suffix)
        else:
            for child in _children(value):
                scan(child, bindings)

    def bind_iteration(bindings, *names):
        # The iterable is already scanned. Its iteration variables aren't render captures.
        placeholder = IRLiteralExpr(0, IRType.int()), {}
        return {**bindings, **{("local", name): placeholder for name in names}}

    def actions(body, bindings, suffix):
        for action in body:
            if isinstance(action, IRLetAction):
                bindings = {**bindings, ("local", action.name): (action.value, bindings)}
            elif isinstance(action, IRIfAction):
                scan(action.condition, bindings)
                actions(action.then_actions, bindings, suffix)
                actions(action.else_actions, bindings, suffix)
            elif isinstance(action, IRForOfAction):
                scan(action.iterable, bindings)
                actions(action.body, bind_iteration(bindings, action.name), suffix)
            elif isinstance(action, IRTryCatchAction):
                actions(action.try_actions, bindings, suffix)
                actions(action.catch_actions, bindings, suffix)
            elif isinstance(action, IRSetLocalAction):
                scan(action.value, bindings)
            elif isinstance(action, IRLocalCollectionAction):
                scan(action.args, bindings)
            else:
                scan(action.value, bindings, suffix)

    scan(expr, {})
    return sorted(missing)


def _has_runtime_index(value):
    return isinstance(value, IRIndexExpr) or any(_has_runtime_index(child) for child in _children(value))


def _contains_model(t, registry):
    if t.kind == "list":
        return True
    if t.kind == "nullable" and t.element_type is not None:
        return _contains_model(t.element_type, registry)
    schema = registry.get(t.struct_name) if t.kind == "struct" else None
    return schema is not None and any(_contains_model(f.field_type, registry) for f in schema.fields)


def lower_memo(call: JSCallExpr, hint: IRType | None, env: JSLoweringEnv, *,
               aliases=None, issue=None):
    """Lower a statically known, pure calculation. Inference omits dependency validation."""
    compiler = env.pure_functions
    registry = env.struct_registry
    assert compiler is not None and registry is not None
    scoped = replace(
        env, strict_pure=True, render_bindings=None, const_vars={},
        local_exprs={
            name: binding for name, binding in env.local_exprs.items()
            if not (isinstance(binding[0], IRVarRefExpr) and binding[0].scope == "const")
        },
    )

    def fail(message, span=call.span):
        env.diag("warning", f"useMemo(): {message}", span)
        t = IRType.unknown()
        return IRUnsupportedExpr("useMemo()", message, t, reported=True), t

    if issue:
        return fail(issue)
    if not 1 <= len(call.args) <= 2:
        return fail("requires a calculation and an optional dependency array")
    calculation = call.args[0]
    # Resolve component helpers in their render frame. The compiler always
    # checks the body and all transitive calls in a strict pure context.
    result = compiler.call(
        JSCallExpr(calculation, [], call.span), replace(scoped, strict_pure=False), hint,
    )
    if result is None:
        return fail("calculation must be a statically resolved pure function", calculation.span)
    value, t = result
    if contains_unsupported(value):
        return fail("calculation could not be lowered as a pure derived value", calculation.span)
    if hint is not None and registry.is_resolved(hint):
        coerced = coerce_value(value, t, hint, registry)
        if coerced is None:
            return fail(f"result type '{t}' is incompatible with '{hint}'")
        value, t = coerced, hint
    if not registry.is_resolved(t):
        return fail(f"unresolved result type '{t}'")
    if _contains_model(t, registry):
        return fail("model-valued results require collection identity and snapshot support")
    if aliases is not None and (
        _has_runtime_index(value) or _has_runtime_index(reachable_functions(compiler.declarations, value))
    ):
        return fail("runtime model indexing cannot preserve JavaScript's out-of-bounds undefined result")

    dependencies = None
    stable_values = []
    if aliases is not None and len(call.args) == 2:
        dep_array = call.args[1]
        if isinstance(dep_array, JSArrayLiteral):
            dependencies = set()
            for dep in dep_array.elements:
                dep_value, _ = lower_js_expr(dep, scoped)
                path = _path(dep_value)
                if path is not None:
                    dependencies.add(path)
                elif not contains_unsupported(dep_value) and _stable_dependency(dep):
                    stable_values.append(dep_value)
                elif not isinstance(dep_value, IRLiteralExpr):
                    return fail("dependency must be a resolved pure literal or stable value path", dep.span)
        else:
            dep_value, dep_type = lower_js_expr(dep_array, scoped)
            if contains_unsupported(dep_value) or dep_type.kind not in ("null", "undefined"):
                return fail("dependency argument must be an inline array, null, or undefined", dep_array.span)

    if dependencies is not None:
        missing = _uncovered_reads(value, dependencies, stable_values, aliases, compiler)
        if missing:
            return fail("dependency array does not cover reactive capture(s) " + ", ".join(missing))
    return value, t


def snapshot_memo_reads(actions, memo_types, allocate):
    """Capture memo values used by a handler before an effect changes their bindings."""
    prefix = []
    snapshots = {}

    def rewrite(value):
        if isinstance(value, IRVarRefExpr) and value.scope == "derived" and value.name in memo_types:
            if value.name not in snapshots:
                local = allocate("memo_snapshot")
                t = memo_types[value.name]
                prefix.append(IRLetAction(local, t, IRVarRefExpr("derived", value.name), explicit_type=True))
                snapshots[value.name] = local
            return IRVarRefExpr("local", snapshots[value.name], value.field_path)
        if isinstance(value, list):
            return [rewrite(child) for child in value]
        if isinstance(value, dict):
            return {k: rewrite(child) for k, child in value.items()}
        if is_dataclass(value) and not isinstance(value, IRType):
            return replace(value, **{f.name: rewrite(getattr(value, f.name)) for f in fields(value)})
        return value

    if not memo_types:
        return actions
    rewritten = rewrite(actions)
    return [*prefix, *rewritten]
