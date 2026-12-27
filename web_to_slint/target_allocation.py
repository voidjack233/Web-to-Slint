"""Allocate typed application transactions before either target emits code."""

from __future__ import annotations

from dataclasses import dataclass, fields, is_dataclass, replace
from typing import Any, Literal

from .ir import (
    Diagnostic, IRAction, IRBinaryExpr, IRCallExpr, IRCollectionDerivation,
    IRCollectionMutateAction, IRComponentInstance, IRDerivedDecl, IRDocument,
    IREmitCallbackAction, IRCallbackDecl, IRFieldAccessExpr, IRIfAction,
    IRIndexExpr, IRLiteralExpr, IRNode, IRPropDecl, IRRepeatNode, IRSetFieldAction,
    IRSetStateAction, IRStateDecl, IRStruct, IRStructField, IRStructLiteralExpr, IRType, IRUnaryExpr, IRVarRefExpr, SourceSpan,
)
from .javascript.function_lowerer import reachable_functions


class TargetError(ValueError):
    """A required operation cannot be represented by the selected targets."""

    def __init__(self, diagnostics: list[Diagnostic]):
        self.diagnostics = diagnostics
        super().__init__("\n".join(
            f"{d.source}:{d.line}:{d.column}: {d.message}" if d.source else d.message
            for d in diagnostics
        ))


@dataclass
class EventPort:
    name: str
    arguments: list[tuple[IRVarRefExpr, IRType]]
    actions: list[IRAction]
    span: SourceSpan | None = None


@dataclass
class TargetPlan:
    semantic: IRDocument
    slint: IRDocument
    collection: IRCollectionDerivation
    state_owners: dict[str, Literal["rust", "slint"]]
    hosted_state: list[IRStateDecl]
    snapshot: IRStruct
    snapshot_property: str
    attachment_callback: str
    scalar_fields: dict[str, str]
    events: list[EventPort]


SCALARS = {"bool", "int", "string"}


def walk(value):
    yield value
    if isinstance(value, dict):
        children = value.values()
    elif isinstance(value, (list, tuple)):
        children = value
    elif is_dataclass(value) and not isinstance(value, (IRType, Diagnostic)):
        children = (getattr(value, f.name) for f in fields(value))
    else:
        return
    for child in children:
        yield from walk(child)


def _target_state(target):
    while isinstance(target, (IRFieldAccessExpr, IRIndexExpr)):
        target = target.target
    return target.name if isinstance(target, IRVarRefExpr) and target.scope == "state" else None


def _writes(actions):
    return {
        item.state_name if isinstance(item, IRSetStateAction) else _target_state(item.target)
        for item in walk(actions)
        if isinstance(item, (IRSetStateAction, IRSetFieldAction, IRCollectionMutateAction))
    }


def allocate_targets(ir: IRDocument) -> TargetPlan:
    problems = [d for d in ir.diagnostics if d.level == "warning"]
    if problems:
        raise TargetError(problems)
    span = ir.collection_derivations[0].span if ir.collection_derivations else ir.source_span

    def fail(message, location=None):
        location = location or span
        raise TargetError([Diagnostic(
            "warning", message, source=location.file if location else None,
            line=location.line if location else None, column=location.column if location else None,
        )])

    if len(ir.collection_derivations) != 1:
        fail("slint-rust requires exactly one materialized filter().map() in the exported root")
    collection = ir.collection_derivations[0]
    source = collection.source.name
    if not collection.exclusively_owned:
        fail(f"collection '{source}' must be freshly initialized and exclusively owned")
    states = {s.name: s for s in ir.state}
    schemas = {s.name: s for s in ir.structs}
    result_type = IRType.list_of(collection.projection.output_type)

    def supported(t, seen=frozenset()):
        if t.kind in SCALARS:
            return True
        return (
            t.kind == "struct" and t.struct_name in schemas and t.struct_name not in seen
            and all(supported(f.field_type, seen | {t.struct_name}) for f in schemas[t.struct_name].fields)
        )

    if not all(supported(t) for t in (collection.predicate.input_type, collection.projection.output_type)):
        fail("Rust collection rows require dense structs with bool, int, string, or nested struct fields")

    captures = set()
    for ref in walk((collection.predicate, collection.projection)):
        if not isinstance(ref, IRVarRefExpr) or ref.scope == "local":
            continue
        if ref.scope != "state" or ref.field_path or ref.name not in states or states[ref.name].value_type.kind not in SCALARS:
            fail(f"collection stage capture '{ref.name}' must be an owned scalar useState value")
        captures.add(ref.name)

    criteria = set(captures)
    if collection.dependencies is not None:
        deps = set()
        for dependency in collection.dependencies:
            if isinstance(dependency, IRLiteralExpr) and dependency.value_type.kind in SCALARS:
                continue
            if not (
                isinstance(dependency, IRVarRefExpr) and dependency.scope == "state"
                and not dependency.field_path and dependency.name in states
                and (dependency.name == source or states[dependency.name].value_type.kind in SCALARS)
            ):
                fail("collection useMemo dependencies must be the owned source, scalar state, or scalar literals")
            deps.add(dependency.name)
        if missing := ({source} | captures) - deps:
            fail("collection useMemo dependency array omits " + ", ".join(sorted(missing)))
        criteria.update(deps - {source})

    owned = {source} | criteria
    for name in states:
        if name not in owned:
            continue
        if any(isinstance(item, IRVarRefExpr) and item.scope != "const" for item in walk(states[name].initial_value)):
            fail(f"Rust state '{name}' requires a closed initializer")
    lifecycle = (ir.init_actions, ir.deferred_init_actions, ir.property_changes)
    bindings = {d.name: d.expression for d in ir.derived}

    def reads_hosted(values, seen):
        for ref in walk(values):
            if not isinstance(ref, IRVarRefExpr):
                continue
            if ref.scope == "state" and ref.name in owned:
                return True
            if ref.scope == "derived" and ref.name not in seen:
                if ref.name == collection.name:
                    return True
                seen.add(ref.name)
                if reads_hosted(bindings.get(ref.name), seen):
                    return True
        return False

    change_sources = [IRVarRefExpr("derived", change.property_name) for change in ir.property_changes]
    if _writes(lifecycle) & owned or reads_hosted((lifecycle, change_sources), set()):
        fail("effects or initialization that access Rust-owned state require hosted lifecycle scheduling")

    # Compiler-created scratch states travel with the transaction that uses them.
    # Source-visible state unrelated to the collection stays in Slint.
    events: list[EventPort] = []
    event_nodes: list[tuple[dict, str, EventPort]] = []
    event_maps = [
        (node, node.events if isinstance(node, IRNode) else node.event_handlers)
        for node in walk(ir.root) if isinstance(node, (IRNode, IRComponentInstance))
    ]
    hosted_scratch = set()
    for node, handlers in event_maps:
        location = node.source_span if isinstance(node, IRNode) else None
        for event, actions in handlers.items():
            actions = actions if isinstance(actions, list) else actions.actions
            writes = _writes(actions)
            if not writes & owned:
                continue
            scratch = {name for name in writes - owned if name in states and states[name].visibility == "private"}
            if writes - owned - scratch:
                fail("one handler cannot mix Rust state writes and independent Slint state writes", location)
            hosted_scratch.update(scratch)
            if not isinstance(node, IRNode) or event not in {"click", "input", "change"}:
                fail(f"Rust transaction from '{event}' needs a supported native event signature", location)
            arguments = {}
            for item in walk(actions):
                if isinstance(item, IREmitCallbackAction):
                    fail("a Rust transaction cannot interleave an external callback with state updates", location)
                if not isinstance(item, IRVarRefExpr):
                    continue
                if item.scope == "state" and item.name not in owned | scratch:
                    fail(f"Rust transaction reads independent Slint state '{item.name}'", location)
                if item.scope in {"derived", "prop", "loop_item", "loop_index"}:
                    fail(f"Rust transaction cannot capture {item.scope} value '{item.name}'", location)
                if item.scope == "event":
                    signatures = {"input": {"value": IRType.string()}, "change": {"checked": IRType.bool()}, "click": {}}
                    if item.name not in signatures[event] or item.field_path:
                        fail(f"unsupported native event parameter '{item.name}'", location)
                    arguments[item.name] = (item, signatures[event][item.name])
            port = EventPort(f"w2s-dispatch-{len(events) + 1}", list(arguments.values()), actions, location)
            events.append(port)
            event_nodes.append((handlers, event, port))

    # Use the existing Slint symbol allocator for final spelling. Generated source
    # names are kept distinct from source declarations even before normalization.
    occupied = set(states) | set(schemas) | {p.name for p in ir.props} | {c.name for c in ir.callbacks}
    occupied |= {d.name for d in ir.derived} | {collection.name}
    occupied |= {f.name for f in ir.functions} | {c.name for c in ir.constants}

    def fresh(name):
        while name in occupied:
            name += "-generated"
        occupied.add(name)
        return name

    snapshot_name = fresh("W2sSnapshot")
    snapshot_property = fresh("w2s-snapshot")
    attachment_callback = fresh("w2s-bridge-attached")
    scalar_fields = {s.name: f"value-{i}" for i, s in enumerate(ir.state) if s.name in criteria}
    snapshot = IRStruct(snapshot_name, [
        IRStructField("ready", IRType.bool()), IRStructField("rows", result_type),
        IRStructField("count", IRType.int()), IRStructField("empty", IRType.bool()),
        *(IRStructField(field, states[name].value_type) for name, field in scalar_fields.items()),
    ])
    ready = IRLiteralExpr(False, IRType.bool())
    snapshot_ref = IRVarRefExpr("prop", snapshot_property)
    replacements = {}
    for handlers, event, port in event_nodes:
        port.name = fresh(port.name)
        replacements[id(handlers[event])] = [
            IRIfAction(IRFieldAccessExpr(snapshot_ref, "ready"), [
                IREmitCallbackAction(port.name, [arg for arg, _ in port.arguments]),
            ])
        ]

    def is_count(value):
        return (
            isinstance(value, IRCallExpr) and value.callee == "len"
            and value.args == [IRVarRefExpr("derived", collection.name)]
        )

    def rewrite(value: Any):
        if isinstance(value, IRRepeatNode):
            iterable = value.iterable
            if iterable != IRVarRefExpr("derived", collection.name):
                iterable = rewrite(iterable)
            return replace(
                value, iterable=iterable, template=rewrite(value.template),
                key_expr=rewrite(value.key_expr), filter_condition=rewrite(value.filter_condition),
            )
        if isinstance(value, IRBinaryExpr) and value.op in {"==", "!="} and (
            (is_count(value.left) and value.right == IRLiteralExpr(0, IRType.int()))
            or (is_count(value.right) and value.left == IRLiteralExpr(0, IRType.int()))
        ):
            empty = IRFieldAccessExpr(snapshot_ref, "empty")
            return empty if value.op == "==" else IRUnaryExpr("!", empty)
        if is_count(value):
            return IRFieldAccessExpr(snapshot_ref, "count")
        if isinstance(value, IRVarRefExpr):
            if value.scope == "state" and value.name in scalar_fields:
                return IRVarRefExpr("prop", snapshot_property, (scalar_fields[value.name], *value.field_path))
            if value.scope == "state" and value.name in {source} | hosted_scratch:
                fail(f"Rust state '{value.name}' escapes its owning transaction or projection")
            if value.scope == "derived" and value.name == collection.name:
                fail("materialized collection may only feed a repeater or its length in this slice")
            return value
        if isinstance(value, list):
            if id(value) in replacements:
                return replacements[id(value)]
            return [rewrite(item) for item in value]
        if isinstance(value, (IRSetStateAction, IRSetFieldAction, IRCollectionMutateAction)):
            if _writes(value) & (owned | hosted_scratch):
                fail("Rust-owned state is written outside its owning transaction")
        if isinstance(value, dict):
            return {key: rewrite(item) for key, item in value.items()}
        if is_dataclass(value) and not isinstance(value, IRType):
            return replace(value, **{f.name: rewrite(getattr(value, f.name)) for f in fields(value)})
        return value

    hosted = owned | hosted_scratch
    props = rewrite(ir.props)
    state = rewrite([s for s in ir.state if s.name not in hosted])
    derived = rewrite(ir.derived)
    root = rewrite(ir.root)
    # Drop pure functions reachable only from Rust. The original declarations stay in
    # the semantic document and are emitted by the Rust generator when needed.
    functions = rewrite(reachable_functions(ir.functions, (props, state, derived, root, lifecycle)))
    slint = replace(
        ir, root=root, state=state, functions=functions, collection_derivations=[],
        structs=[*ir.structs, snapshot],
        props=[*props, IRPropDecl(snapshot_property, IRType.struct_ref(snapshot_name),
                                 IRStructLiteralExpr(snapshot_name, {"ready": ready, "empty": IRLiteralExpr(True, IRType.bool())}))],
        derived=[*derived, IRDerivedDecl(collection.name, result_type, IRFieldAccessExpr(snapshot_ref, "rows"))],
        callbacks=[
            *ir.callbacks, IRCallbackDecl(attachment_callback, [], IRType.bool()),
            *(IRCallbackDecl(e.name, [t for _, t in e.arguments]) for e in events),
        ],
    )
    return TargetPlan(
        ir, slint, collection, {name: "rust" if name in hosted else "slint" for name in states},
        [s for s in ir.state if s.name in hosted], snapshot, snapshot_property, attachment_callback, scalar_fields, events,
    )
