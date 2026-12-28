"""Lower typed collection stages in JavaScript evaluation order."""

from ..ir import (
    COLLECTION_ACCUMULATOR, COLLECTION_INDEX, COLLECTION_ITEM, IRType, IRVarRefExpr,
)
from . import ast as r


def _dirty_expr(lowerer, slot, dependencies, change_flags):
    dirty = r.Method(slot, "is_none")
    if dependencies.state_paths:
        seen_flags = set()
        for state_name, path in dependencies.state_paths:
            state_field = lowerer.states[state_name]
            tracked = lowerer.plan.tracked_state_fields.get(state_name, ())
            if path and path[:1] in tracked:
                flag = lowerer.tracked_flag(state_name, path[0])
            else:
                flag = state_field
            if flag not in seen_flags:
                seen_flags.add(flag)
                dirty = r.Binary(dirty, "||", r.Field(r.Name("changes"), flag))
    else:
        for name in dependencies.state:
            dirty = r.Binary(dirty, "||", r.Field(r.Name("changes"), lowerer.states[name]))
    for name in dependencies.derived:
        dirty = r.Binary(dirty, "||", change_flags[name])
    return dirty


def lower_collections(lowerer, scope):
    """Refresh caches in dependency order and return a patch of changed results."""
    statements = []
    results = []
    change_flags = {}
    def emit_collection(i, collection):
        lowerer.collection_span = collection.span
        slot = r.Field(r.Name("self"), f"collection_{i}")
        changed = r.Name(f"changed_{i}")
        change_flags[collection.name] = changed
        dependencies = lowerer.plan.collection_dependencies[collection.name]
        dirty = _dirty_expr(lowerer, slot, dependencies, change_flags)

        steps, result = _lower_chain(lowerer, scope, collection)
        store = r.Assign(slot, r.Call("Some", (r.Call("Rc::new", (result,)),)))
        if collection.value_type.kind == "float":
            lowerer.uses_js_same_value = True
            unequal = r.Method(
                r.Method(slot, "as_deref"), "map_or",
                (r.Literal(True), r.Closure(("prev",), (r.Return(r.Unary("!", r.Call("js_same_value_f64", (r.Unary("*", r.Name("prev")), result)))),))),
            )
            steps.extend((r.Assign(changed, unequal), r.If(changed, (store,))))
        elif lowerer._type_contains_float(collection.value_type):
            unequal = r.Method(r.Method(slot, "as_deref"), "map_or", (
                r.Literal(True), r.Closure(("prev",), (
                    r.Return(lowerer._cache_unequal(r.Name("prev"), result, collection.value_type)),
                )),
            ))
            steps.extend((r.Assign(changed, unequal), r.If(changed, (store,))))
        elif collection.value_type.kind in ("bool", "int", "string") or collection.name in lowerer.plan.float_collections:
            # Scalar consumers and projections of float collections observe value equality.
            unequal = r.Binary(r.Method(slot, "as_deref"), "!=", r.Call("Some", (r.Unary("&", result),)))
            steps.extend((r.Assign(changed, unequal), r.If(changed, (store,))))
        else:
            steps.extend((store, r.Assign(changed, r.Literal(True))))
        if collection.name in lowerer.plan.model_rows:
            revision = r.Field(r.Name("self"), lowerer.model_revision(collection.name))
            increment = r.Method(revision, "checked_add", (r.Literal(1),))
            steps.append(r.If(changed, (
                r.Assign(revision, r.Try(r.Method(increment, "ok_or", (r.Literal("model revision limit reached"),)))),
            )))
        statements.extend((r.Let(changed.path, r.Literal(False), mutable=True), r.If(dirty, tuple(steps))))

        cached = r.Method(r.Method(slot, "as_deref"), "expect", (r.Literal("collection cache was initialized"),))
        scope.values["derived", collection.name] = (r.Unary("*", cached), collection.value_type)
        field = lowerer.plan.collection_fields[collection.name].value.replace("-", "_")
        results.append((field, r.Choose(changed, r.Method(slot, "clone"), r.Name("None"))))

    def emit_derived(j, item):
        lowerer.collection_span = item.span
        slot = r.Field(r.Name("self"), f"derived_{j}")
        changed = r.Name(f"d_changed_{j}")
        change_flags[item.name] = changed
        dirty = _dirty_expr(lowerer, slot, item.dependencies, change_flags)
        value = lowerer.value(item.expression, scope, item.value_type)
        local = lowerer.new_local()
        store = r.Assign(slot, r.Call("Some", (r.Call("Rc::new", (r.Name(local),)),)))
        steps = [r.Let(local, value, lowerer.ty(item.value_type))]
        if item.value_type.kind == "float":
            lowerer.uses_js_same_value = True
            unequal = r.Method(
                r.Method(slot, "as_deref"), "map_or",
                (r.Literal(True), r.Closure(("prev",), (r.Return(r.Unary("!", r.Call("js_same_value_f64", (r.Unary("*", r.Name("prev")), r.Name(local))))),))),
            )
            steps.extend((r.Assign(changed, unequal), r.If(changed, (store,))))
        elif lowerer._type_contains_float(item.value_type):
            unequal = r.Method(r.Method(slot, "as_deref"), "map_or", (
                r.Literal(True), r.Closure(("prev",), (
                    r.Return(lowerer._cache_unequal(r.Name("prev"), r.Name(local), item.value_type)),
                )),
            ))
            steps.extend((r.Assign(changed, unequal), r.If(changed, (store,))))
        elif item.value_type.kind in ("bool", "int", "string"):
            unequal = r.Binary(r.Method(slot, "as_deref"), "!=", r.Call("Some", (r.Unary("&", r.Name(local)),)))
            steps.extend((r.Assign(changed, unequal), r.If(changed, (store,))))
        else:
            steps.extend((store, r.Assign(changed, r.Literal(True))))
        statements.extend((r.Let(changed.path, r.Literal(False), mutable=True), r.If(dirty, tuple(steps))))

        cached = r.Method(r.Method(slot, "as_deref"), "expect", (r.Literal("derived cache was initialized"),))
        scope.values["derived", item.name] = (r.Unary("*", cached), item.value_type)
        if projection := lowerer.plan.derived_fields.get(item.name):
            field = projection.replace("-", "_")
            results.append((field, r.Choose(changed, r.Method(slot, "clone"), r.Name("None"))))

    calculations = {
        **{c.name: (emit_collection, i, c) for i, c in enumerate(lowerer.plan.collections)},
        **{d.name: (emit_derived, i, d) for i, d in enumerate(lowerer.plan.hosted_derived)},
    }
    for name in lowerer.plan.evaluation_order:
        emit, index, item = calculations[name]
        emit(index, item)

    lowerer.collection_span = None
    return tuple(statements), tuple(results)


def _lower_chain(lowerer, scope, collection):
    steps = []
    if isinstance(collection.source, IRVarRefExpr) and not collection.source.field_path:
        receiver, _ = lowerer.place(collection.source, scope)
        shared = True
        if lowerer._owned_source(collection.source):
            receiver = r.Method(receiver, "as_ref")
    elif isinstance(collection.source, IRVarRefExpr):
        receiver, _ = lowerer.place(collection.source, scope)
        shared = True
    else:
        receiver = r.Name(lowerer.new_local())
        steps.append(r.Let(receiver.path, lowerer.value(collection.source, scope, collection.source_type)))
        shared = False

    # Copy identity isn't exposed between stages. A later sort still copies a
    # borrowed input, and a terminal slice still produces its own result.
    stages = tuple(stage for i, stage in enumerate(collection.stages)
                   if stage.operation != "slice" or i == len(collection.stages) - 1)
    borrowed_rows = False
    for index, stage in enumerate(stages):
        output = r.Name(lowerer.new_local())
        if stage.operation in ("sort", "toSorted", "slice"):
            value = r.Method(receiver, "clone") if shared else receiver
            steps.append(r.Let(output.path, value, mutable=stage.order is not None))
            if stage.order is not None:
                steps.extend(_sort(lowerer, scope, stage.order, stage.input_type, output))
            borrowed_rows = False
        else:
            next_op = stages[index + 1].operation if index + 1 < len(stages) else None
            borrow_output = stage.operation == "filter" and next_op in {
                "filter", "map", "find", "findIndex", "some", "every", "reduce",
            }
            steps.extend(_scan(lowerer, scope, stage, receiver, output, borrowed_rows, borrow_output))
            borrowed_rows = borrow_output
        receiver, shared = output, False
    return steps, receiver


def _sort(lowerer, scope, order, element, rows):
    if order.path is None:
        key = r.Name("row")
        if order.key_type.kind == "float":
            lowerer.uses_js_float_to_string = True
            key = r.Call("js_float_to_string", (r.Unary("*", key),))
        elif order.key_type.kind != "string":
            key = r.Method(key, "to_string")
        return (r.Evaluate(r.Method(rows, "sort_by_cached_key", (
            r.Closure(("row",), (
                r.Return(r.Method(r.Method(key, "encode_utf16"), "collect::<Vec<u16>>")),
            )),
        ))),)

    def key(name):
        value, t = r.Unary("*", r.Name(name)), element
        for field in order.path:
            value, t = lowerer.member(value, t, field)
        return value

    left, right = key("left"), key("right")
    if order.collation is not None:
        lowerer.uses_decimal_locale = True
        compare = r.Call("decimal_collation", (
            r.Method(left, "as_str"), r.Method(right, "as_str"),
            r.Literal(order.collation == "decimal-numeric"),
        ))
    elif order.key_type.kind == "string":
        compare = r.Method(r.Method(left, "encode_utf16"), "cmp", (r.Method(right, "encode_utf16"),))
    elif order.key_type.kind == "float":
        compare = r.Method(r.Method(left, "partial_cmp", (r.Unary("&", right),)), "expect",
                           (r.Literal("numeric sort keys were validated"),))
    else:
        compare = r.Method(left, "cmp", (r.Unary("&", right),))
    descending = lowerer.value(order.descending, scope, IRType.bool())
    order_value = r.Name("ordering")
    sorter = r.Closure(("left", "right"), (
        r.Let("ordering", compare),
        r.Return(r.Choose(r.Name("descending"), r.Method(order_value, "reverse"), order_value)),
    ))
    # Empty and singleton arrays never call a comparator.
    validation = ()
    if order.collation is not None:
        invalid = r.Closure(("row",), (r.Return(r.Unary(
            "!", r.Call("is_decimal_collation_key", (r.Method(key("row"), "as_str"),)),
        )),))
        validation = (r.If(r.Method(r.Method(rows, "iter"), "any", (invalid,)), (
            r.Return(r.Call("Err", (r.Literal("localeCompare() supports ASCII decimal strings up to 128 digits"),))),
        )),)
    if order.key_type.kind == "float":
        is_nan = r.Closure(("row",), (r.Return(r.Method(key("row"), "is_nan")),))
        validation = (r.If(r.Method(r.Method(rows, "iter"), "any", (is_nan,)), (
            r.Return(r.Call("Err", (r.Literal("numeric collection sort cannot order NaN keys"),))),
        )),)
    return (r.If(r.Binary(r.Method(rows, "len"), ">", r.Literal(1)), (
        r.Let("descending", descending), *validation,
        r.Evaluate(r.Method(rows, "sort_by", (sorter,))),
    )),)


def _scan(lowerer, scope, stage, receiver, output, borrowed_rows, borrow_output):
    op = stage.operation
    row = r.Unary("**" if borrowed_rows else "*", r.Name("row"))
    index = r.Call("count_as_int", (r.Name("_index"),))
    stage_scope = type(scope)(dict(scope.values))
    stage_scope.values["local", COLLECTION_ITEM] = (row, stage.input_type)
    stage_scope.values["local", COLLECTION_INDEX] = (index, IRType.int())
    iterable = r.Method(r.Method(receiver, "iter"), "enumerate")
    if op == "reduce":
        initial = lowerer.value(stage.initial, scope, stage.output_type)
        stage_scope.values["local", COLLECTION_ACCUMULATOR] = (output, stage.output_type)
        value = lowerer.value(stage.expression, stage_scope, stage.output_type)
        return (
            r.Let(output.path, initial, lowerer.ty(stage.output_type), mutable=True),
            r.For("(_index, row)", iterable, (r.Assign(output, value),)),
        )
    if op in ("filter", "map"):
        if op == "filter":
            condition = lowerer.value(stage.expression, stage_scope, IRType.bool())
            item = r.Unary("&", row) if borrow_output else r.Method(row, "clone")
            push = r.Evaluate(r.Method(output, "push", (item,)))
            body = (r.If(condition, (push,)),)
        else:
            value = lowerer.value(stage.expression, stage_scope, stage.output_type.element_type)
            body = (r.Evaluate(r.Method(output, "push", (value,))),)
        return r.Let(output.path, r.Call("Vec::new"), mutable=True), r.For("(_index, row)", iterable, body)

    predicate = lowerer.value(stage.expression, stage_scope, IRType.bool())
    if op == "find":
        matched = r.Method(row, "clone")
        if stage.output_type.absence == {"null", "undefined"}:
            initial = r.Name("Nullable::Undefined")
            if stage.input_type.absence == {"null"}:
                matched = r.Method(matched, "map_or", (r.Name("Nullable::Null"), r.Name("Nullable::Value")))
        else:
            initial = r.Name("None")
            if stage.input_type.kind != "nullable":
                matched = r.Call("Some", (matched,))
    elif op == "findIndex":
        initial, matched = r.Literal(-1), index
    elif op == "some":
        initial, matched = r.Literal(False), r.Literal(True)
    elif op == "every":
        initial, matched = r.Literal(True), r.Literal(False)
        predicate = r.Unary("!", predicate)
    else:
        lowerer.fail(f"unrecognized scan '{op}'")
    return (
        r.Let(output.path, initial, lowerer.ty(stage.output_type), mutable=True),
        r.For("(_index, row)", iterable, (r.If(predicate, (r.Assign(output, matched), r.Break())),)),
    )
