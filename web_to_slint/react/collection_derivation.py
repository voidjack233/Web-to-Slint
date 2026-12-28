"""Recognize typed materialized collection operations in the shared React frontend."""

from dataclasses import dataclass, fields, is_dataclass, replace

from ..ir import (
    COLLECTION_ACCUMULATOR as ACCUMULATOR, COLLECTION_INDEX as INDEX, COLLECTION_ITEM as ITEM,
    IRBinaryExpr, IRCallExpr, IRCollectionDerivation, IRCollectionExpr, IRCollectionOrder,
    IRCollectionStage, IRListConcatExpr, IRLiteralExpr, IRReturnAction, IRTernaryExpr, IRType,
    IRUnaryExpr, IRVarRefExpr,
)
from ..javascript.expression_lowerer import _json_guard_scopes, builtin_callback_arity, contains_unsupported, lower_js_expr, to_bool_expr
from ..javascript.script_ast import (
    JSArrayLiteral, JSArrowFunc, JSCallExpr, JSExpr, JSIdent, JSMemberExpr, JSReturnStmt, JSSpreadElement,
)
from ..javascript.struct_types import coerce_value, field_expr
from ..javascript.type_infer import unify_types

_LIST_OPERATIONS = {"filter", "map", "sort", "toSorted", "slice"}
_SCANS = {"find", "findIndex", "some", "every", "reduce"}
_DEFAULT_KEYS = {"string", "int", "float", "bool"}
_RIGHT = "#collection-right"
_STAGE_COUNTER = 0


def _next_stage_name(base):
    global _STAGE_COUNTER
    _STAGE_COUNTER += 1
    return f"{base}-{_STAGE_COUNTER}"


@dataclass
class CollectionCandidate:
    source: JSExpr
    calls: list[JSCallExpr]
    memo: JSCallExpr | None


def _method(expr):
    if (isinstance(expr, JSCallExpr) and not expr.optional
            and isinstance(expr.callee, JSMemberExpr) and not expr.callee.optional and not expr.callee.computed):
        return expr.callee.prop
    return None


def collection_candidate(stmt, memos, *, extended=False):
    """Keep standalone recognition scoped to its existing filter().map() diagnostic."""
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
    if not extended:
        if _method(expr) == "map" and _method(expr.callee.obj) == "filter":
            return CollectionCandidate(expr.callee.obj.callee.obj, [expr.callee.obj, expr], memo)
        return None
    calls = []
    while _method(expr) in _LIST_OPERATIONS | _SCANS:
        calls.append(expr)
        expr = expr.callee.obj
    return CollectionCandidate(expr, calls[::-1], memo) if calls else None


def _scoped(env, bindings):
    return replace(env, local_exprs={
        **env.local_exprs,
        **{name: (IRVarRefExpr("local", name), t) for name, t in bindings},
    })


def _rename_stage_refs(value, mapping):
    if isinstance(value, IRVarRefExpr) and value.scope == "local" and value.name in mapping:
        return replace(value, name=mapping[value.name])
    if isinstance(value, list):
        return [_rename_stage_refs(item, mapping) for item in value]
    if isinstance(value, tuple):
        return tuple(_rename_stage_refs(item, mapping) for item in value)
    if isinstance(value, dict):
        return {k: _rename_stage_refs(v, mapping) for k, v in value.items()}
    if is_dataclass(value) and not isinstance(value, IRType):
        return replace(value, **{f.name: _rename_stage_refs(getattr(value, f.name), mapping) for f in fields(value)})
    return value


def _callback(call, env, bindings, row_guards=()):
    fn = env.pure_functions.lookup(call.args[0], env)
    arity = builtin_callback_arity(call.args[0], env) if fn is None else len(fn[1].params)
    if arity is None or (fn is not None and fn[1].variadic) or arity > len(bindings):
        return None
    # Give nested stages distinct placeholder names so FunctionCompiler never
    # conflates an inner callback's element/index with an enclosing stage's.
    fresh_bindings = [(_next_stage_name(name), t) for name, t in bindings]
    back_map = {fresh: orig for (fresh, _), (orig, _) in zip(fresh_bindings, bindings)}
    scoped = _scoped(env, fresh_bindings)
    args = [JSIdent(name, call.span) for name, _ in fresh_bindings[:arity]]
    invoke = JSCallExpr(call.args[0], args, call.span)
    result = lower_js_expr(invoke, scoped) if fn is None else env.pure_functions.call(invoke, scoped, None, row_guards=row_guards)
    if result is None or contains_unsupported(result[0]):
        return None
    return _rename_stage_refs(result[0], back_map), result[1]


def _filter_guards(expr, env, element, prior):
    if element.kind != "json" or not isinstance(expr, JSArrowFunc) or not expr.params or expr.param_patterns:
        return prior
    body = expr.body
    if isinstance(body, list):
        if len(body) != 1 or not isinstance(body[0], JSReturnStmt) or body[0].value is None:
            return prior
        body = body[0].value
    name = expr.params[0]
    probe = _scoped(env, [(name, element)])
    probe = replace(probe, json_narrowing={(name, *path): t for path, t in prior})
    yes, _ = _json_guard_scopes(body, probe)
    return tuple(sorted((path[1:], t) for path, t in yes.json_narrowing.items() if path[0] == name))


def _ordering(call, env, item_type):
    if not call.args:
        if item_type.kind in _DEFAULT_KEYS:
            return IRCollectionOrder(None, item_type, IRLiteralExpr(False, IRType.bool()))
        return None
    if len(call.args) != 1:
        return None
    bindings = [(ITEM, item_type), (_RIGHT, item_type)]
    result = _callback(call, _scoped(env, bindings), bindings)
    if result is None or not isinstance(result[0], IRCallExpr):
        return None
    invocation = result[0]
    fn = next((fn for fn in env.pure_functions.declarations if fn.name == invocation.callee), None)
    if fn is None or len(fn.params) < 2 or len(fn.body) != 1 or not isinstance(fn.body[0], IRReturnAction):
        return None
    left_param, right_param = [name for name, _ in fn.params[:2]]
    if invocation.args[:2] != [IRVarRefExpr("local", ITEM), IRVarRefExpr("local", _RIGHT)]:
        return None
    captures = {name: arg for (name, _), arg in zip(fn.params[2:], invocation.args[2:])}

    def match_fields(left, right):
        if (isinstance(left, IRVarRefExpr) and isinstance(right, IRVarRefExpr)
                and left.scope == right.scope == "event" and left.field_path == right.field_path
                and {left.name, right.name} == {left_param, right_param}):
            return left.field_path, left.name == right_param
        return None

    def literal(value, wanted):
        return (isinstance(value, IRLiteralExpr) and value.value_type.kind == "int" and value.value == wanted
                or wanted == -1 and isinstance(value, IRUnaryExpr) and value.op == "-"
                and literal(value.operand, 1))

    def capture(expr):
        if isinstance(expr, IRVarRefExpr):
            arg = captures[expr.name]
            for field in expr.field_path:
                arg = field_expr(arg, field)
            return arg
        if isinstance(expr, list):
            return [capture(item) for item in expr]
        if is_dataclass(expr) and not isinstance(expr, (IRType, IRLiteralExpr)):
            return replace(expr, **{f.name: capture(getattr(expr, f.name)) for f in fields(expr)})
        return expr

    def order(value):
        if isinstance(value, IRCallExpr) and value.callee in ("str.locale_decimal_numeric", "str.locale_decimal_lexical"):
            relation = match_fields(*value.args)
            if relation is not None:
                return *relation, value.callee.replace("str.locale_decimal_", "decimal-")
        if isinstance(value, IRBinaryExpr) and value.op == "-":
            relation = match_fields(value.left, value.right)
            if relation is not None:
                return *relation, "numeric"
        if not isinstance(value, IRTernaryExpr):
            return None
        # A pair of opposite relational tests must agree on equality and the sign.
        test, other = value.condition, value.when_false
        if (isinstance(test, IRBinaryExpr) and test.op in ("<", ">")
                and isinstance(other, IRTernaryExpr) and isinstance(other.condition, IRBinaryExpr)):
            first = match_fields(test.left, test.right)
            second = match_fields(other.condition.left, other.condition.right)
            if (first is not None and second is not None and first[0] == second[0]
                    and other.condition.op in ("<", ">")
                    and (first[1] ^ (test.op == ">")) != (second[1] ^ (other.condition.op == ">"))
                    and literal(other.when_false, 0)):
                desc = first[1] ^ (test.op == ">")
                if literal(value.when_true, -1) and literal(other.when_true, 1):
                    return first[0], desc, "relational"
                if literal(value.when_true, 1) and literal(other.when_true, -1):
                    return first[0], not desc, "relational"
        first, second = order(value.when_true), order(value.when_false)
        if first and second and first[0] == second[0] and first[2] == second[2]:
            # Captured direction can change between revisions, but never by row pair.
            try:
                condition = capture(value.condition)
            except KeyError:
                return None
            def direction(flag):
                return IRLiteralExpr(flag, IRType.bool()) if isinstance(flag, bool) else flag
            return first[0], IRTernaryExpr(condition, direction(first[1]), direction(second[1])), first[2]
        return None

    normalized = order(fn.body[0].value)
    if normalized is None:
        return None
    path, descending, kind = normalized
    key = item_type
    for field in path:
        schema = env.struct_registry.get(key.struct_name) if key.kind == "struct" else None
        key = next((f.field_type for f in schema.fields if f.name == field), None) if schema else None
        if key is None:
            return None
    allowed = {"string"} if kind.startswith("decimal-") else (
        {"int", "float"} if kind == "numeric" else {"int", "float", "string"}
    )
    if key.kind not in allowed:
        return None
    if isinstance(descending, bool):
        descending = IRLiteralExpr(descending, IRType.bool())
    return IRCollectionOrder(path, key, descending, kind if kind.startswith("decimal-") else None)


def lower_collection_stages(
    source_expr,
    calls,
    env,
    *,
    label,
    span,
    allow_expr_source=False,
    reducer_states=frozenset(),
    fresh_override=None,
):
    """Lower a pipeline of collection method calls into typed IR stages."""
    env = replace(env, collection_target=True)

    def fail(message, location=span):
        env.diag("warning", f"{label}: {message}", location)
        return None

    fresh = isinstance(source_expr, JSArrayLiteral)
    if fresh and len(source_expr.elements) == 1 and isinstance(source_expr.elements[0], JSSpreadElement):
        source_expr = source_expr.elements[0].argument
    source, t = lower_js_expr(source_expr, env)
    if isinstance(source, IRListConcatExpr):
        fresh = True
    if fresh_override is not None:
        fresh = fresh_override
    if contains_unsupported(source) or t.kind != "list" or t.element_type is None:
        return fail("requires a typed list source")
    if not allow_expr_source:
        is_valid_root = (
            (
                isinstance(source, IRVarRefExpr)
                and source.scope in ("state", "derived")
                and (not source.field_path or (source.scope == "state" and source.name in reducer_states))
            )
            or isinstance(source_expr, JSArrayLiteral)
            or isinstance(source, IRListConcatExpr)
        )
        if not is_valid_root:
            return fail("requires a typed root useState collection, earlier materialized list, or dense array literal")

    source_type = t
    allowed_types = _DEFAULT_KEYS | {"struct", "nullable"} | ({"list"} if allow_expr_source else set())
    stages = []
    owned_temp = fresh
    row_guards = ()
    for call in calls:
        op = call.callee.prop
        if t.kind != "list":
            return fail(f".{op}() cannot follow a scalar scan", call.span)
        element = t.element_type
        expression = initial = ordering = None
        if op in ("sort", "toSorted"):
            if op == "sort" and not owned_temp:
                return fail("shared in-place .sort() is unsupported; use .toSorted() or sort a fresh array", call.span)
            ordering = _ordering(call, env, element)
            if ordering is None:
                return fail(f".{op}() needs a provable numeric or string key order; default ordering is only supported for primitive rows", call.span)
        elif op == "slice":
            if call.args:
                return fail("only argument-free .slice() is supported as a fresh copy", call.span)
        else:
            expected_args = 2 if op == "reduce" else 1
            if len(call.args) != expected_args:
                return fail(f".{op}() requires " + ("a pure reducer and an explicit initializer" if op == "reduce" else "one pure callback"), call.span)
            bindings = [(ITEM, element), (INDEX, IRType.int())]
            if op == "reduce":
                initial, accumulator_type = lower_js_expr(call.args[1], env)
                if contains_unsupported(initial) or accumulator_type.kind not in allowed_types:
                    return fail(".reduce() needs a typed primitive or structured initializer", call.span)
                bindings.insert(0, (ACCUMULATOR, accumulator_type))
            result = _callback(call, env, bindings, row_guards if op != "reduce" else ())
            if result is None:
                return fail(f".{op}() needs a pure callback; the original array argument is unsupported", call.span)
            expression, result_type = result
            if op == "map":
                if result_type.kind not in allowed_types:
                    return fail(".map() requires a structured or primitive projection", call.span)
                t = IRType.list_of(result_type)
                row_guards = ()
            elif op == "reduce":
                registry = env.struct_registry
                if registry.shape(result_type) != registry.shape(accumulator_type):
                    promoted = unify_types(accumulator_type, result_type, registry=registry)
                    converted = coerce_value(initial, accumulator_type, promoted, registry)
                    if converted is None:
                        return fail(".reduce() must preserve its initializer's accumulator type", call.span)
                    initial, accumulator_type = converted, promoted
                    result = _callback(call, env, [(ACCUMULATOR, promoted), *bindings[1:]])
                    if result is None:
                        return fail(".reduce() cannot use its promoted accumulator type", call.span)
                    expression, result_type = result
                    expression = coerce_value(expression, result_type, promoted, registry)
                    if expression is None:
                        return fail(".reduce() must preserve its promoted accumulator type", call.span)
                t = accumulator_type
            else:
                if result_type.kind not in _DEFAULT_KEYS | {"nullable", "null", "undefined"}:
                    return fail(f".{op}() requires a pure scalar predicate", call.span)
                expression, _ = to_bool_expr(expression, result_type, env, call.span)
                if op == "filter":
                    row_guards = _filter_guards(call.args[0], env, element, row_guards)
                t = {
                    "filter": t, "find": IRType.nullable(element, "undefined"),
                    "findIndex": IRType.int(), "some": IRType.bool(), "every": IRType.bool(),
                }[op]
        stages.append(IRCollectionStage(op, element, t, expression, initial, ordering))
        owned_temp = t.kind == "list"
    return source, source_type, fresh, tuple(stages), t


def lower_collection_expr(source_expr, calls, env, *, expected_type=None):
    """Lower an inline collection pipeline expression into an IRCollectionExpr."""
    del expected_type
    span = calls[-1].span
    lowered = lower_collection_stages(
        source_expr, calls, env, label="collection expression", span=span, allow_expr_source=True,
    )
    if lowered is None:
        return None
    source, source_type, fresh, stages, out_type = lowered
    return IRCollectionExpr(source, source_type, fresh, stages), out_type


def lower_collection(name, candidate, env, issue, *, reducer_states=frozenset()):
    span = candidate.calls[-1].span
    if issue:
        env.diag("warning", f"collection '{name}': {issue}", span)
        return None
    lowered = lower_collection_stages(
        candidate.source, candidate.calls, env,
        label=f"collection '{name}'", span=span,
        allow_expr_source=False, reducer_states=reducer_states,
    )
    if lowered is None:
        return None
    source, source_type, fresh, stages, _ = lowered

    dependencies = None
    if candidate.memo and len(candidate.memo.args) != 1:
        if len(candidate.memo.args) != 2 or not isinstance(candidate.memo.args[1], JSArrayLiteral):
            env.diag("warning", f"collection '{name}': collection useMemo dependencies must be an inline array", span)
            return None
        dependencies = []
        for dependency in candidate.memo.args[1].elements:
            value, _ = lower_js_expr(dependency, env)
            if contains_unsupported(value):
                env.diag("warning", f"collection '{name}': unresolved collection useMemo dependency", dependency.span)
                return None
            dependencies.append(value)
    return IRCollectionDerivation(name, source, source_type, fresh, stages, dependencies, span)
