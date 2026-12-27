"""Lower typed collection stages in JavaScript evaluation order."""

from ..ir import (
    COLLECTION_ACCUMULATOR, COLLECTION_INDEX, COLLECTION_ITEM, IRType, IRVarRefExpr,
)
from . import ast as r


def lower_collections(lowerer, scope):
    """Refresh caches in dependency order and return a patch of changed results."""
    statements = []
    results = []
    change_flags = {}
    for i, collection in enumerate(lowerer.plan.collections):
        lowerer.collection_span = collection.span
        slot = r.Field(r.Name("self"), f"collection_{i}")
        changed = r.Name(f"changed_{i}")
        change_flags[collection.name] = changed
        dependencies = lowerer.plan.collection_dependencies[collection.name]
        dirty = r.Method(slot, "is_none")
        for name in dependencies.state:
            dirty = r.Binary(dirty, "||", r.Field(r.Name("changes"), lowerer.states[name]))
        for name in dependencies.derived:
            dirty = r.Binary(dirty, "||", change_flags[name])

        steps, result = _lower_chain(lowerer, scope, collection)
        store = r.Assign(slot, r.Call("Some", (r.Call("Rc::new", (result,)),)))
        if collection.value_type.kind in ("bool", "int", "string"):
            # Scalar consumers observe value equality, even after a list revision.
            unequal = r.Binary(r.Method(slot, "as_deref"), "!=", r.Call("Some", (r.Unary("&", result),)))
            steps.extend((r.Assign(changed, unequal), r.If(changed, (store,))))
        else:
            steps.extend((store, r.Assign(changed, r.Literal(True))))
        statements.extend((r.Let(changed.path, r.Literal(False), mutable=True), r.If(dirty, tuple(steps))))

        cached = r.Method(r.Method(slot, "as_deref"), "expect", (r.Literal("collection cache was initialized"),))
        scope.values["derived", collection.name] = (r.Unary("*", cached), collection.value_type)
        field = lowerer.plan.collection_fields[collection.name].value.replace("-", "_")
        results.append((field, r.Choose(changed, r.Method(slot, "clone"), r.Name("None"))))
    lowerer.collection_span = None
    return tuple(statements), tuple(results)


def _lower_chain(lowerer, scope, collection):
    steps = []
    if isinstance(collection.source, IRVarRefExpr):
        receiver, _ = lowerer.place(collection.source, scope)
        shared = True
        if lowerer._owned_source(collection.source):
            receiver = r.Method(receiver, "as_ref")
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
                steps.append(_sort(lowerer, scope, stage.order, stage.input_type, output))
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
        if order.key_type.kind != "string":
            key = r.Method(key, "to_string")
        return r.Evaluate(r.Method(rows, "sort_by_cached_key", (
            r.Closure(("row",), (
                r.Return(r.Method(r.Method(key, "encode_utf16"), "collect::<Vec<u16>>")),
            )),
        )))

    def key(name):
        value, t = r.Unary("*", r.Name(name)), element
        for field in order.path:
            value, t = lowerer.member(value, t, field)
        return value

    left, right = key("left"), key("right")
    if order.key_type.kind == "string":
        compare = r.Method(r.Method(left, "encode_utf16"), "cmp", (r.Method(right, "encode_utf16"),))
    else:
        compare = r.Method(left, "cmp", (r.Unary("&", right),))
    descending = lowerer.value(order.descending, scope, IRType.bool())
    order_value = r.Name("ordering")
    sorter = r.Closure(("left", "right"), (
        r.Let("ordering", compare),
        r.Return(r.Choose(r.Name("descending"), r.Method(order_value, "reverse"), order_value)),
    ))
    # Empty and singleton arrays never call a comparator.
    return r.If(r.Binary(r.Method(rows, "len"), ">", r.Literal(1)), (
        r.Let("descending", descending),
        r.Evaluate(r.Method(rows, "sort_by", (sorter,))),
    ))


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
        initial, matched = r.Name("None"), r.Call("Some", (r.Method(row, "clone"),))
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
