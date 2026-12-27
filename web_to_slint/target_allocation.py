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


@dataclass(frozen=True)
class CollectionFields:
    value: str
    count: str | None = None
    empty: str | None = None


@dataclass(frozen=True)
class CollectionDependencies:
    state: tuple[str, ...]
    derived: tuple[str, ...]


@dataclass
class TargetPlan:
    semantic: IRDocument
    slint: IRDocument
    collections: list[IRCollectionDerivation]
    sources: frozenset[str]
    collection_fields: dict[str, CollectionFields]
    collection_dependencies: dict[str, CollectionDependencies]
    state_owners: dict[str, Literal["rust", "slint"]]
    hosted_state: list[IRStateDecl]
    snapshot: IRStruct
    snapshot_property: str
    attachment_callback: str
    scalar_fields: dict[str, str]
    events: list[EventPort]

    @property
    def collection(self) -> IRCollectionDerivation:
        return self.collections[0]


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


def state_writes(actions):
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

    collections = ir.collection_derivations
    if not collections:
        fail("slint-rust requires a materialized collection operation in the exported root")
    states = {s.name: s for s in ir.state}
    schemas = {s.name: s for s in ir.structs}
    sources = frozenset(c.source.name for c in collections
                        if isinstance(c.source, IRVarRefExpr) and c.source.scope == "state")

    def supported(t, seen=frozenset()):
        if t.kind in SCALARS:
            return True
        return (
            t.kind == "struct" and t.struct_name in schemas and t.struct_name not in seen
            and all(supported(f.field_type, seen | {t.struct_name}) for f in schemas[t.struct_name].fields)
        )

    known = {c.name: c.value_type for c in collections}
    if len(known) != len(collections):
        fail("duplicate materialized collection declaration")
    dependencies = {}
    criteria = set()
    for collection in collections:
        location = collection.span
        source = collection.source
        if isinstance(source, IRVarRefExpr):
            if source.scope == "state":
                if source.name not in states or not collection.exclusively_owned:
                    fail(f"collection '{source.name}' must be freshly initialized and exclusively owned", location)
                if states[source.name].value_type != collection.source_type:
                    fail(f"collection source '{source.name}' has an incompatible state type", location)
            if source.scope == "derived" and known.get(source.name) != collection.source_type:
                fail(f"collection '{source.name}' must be a materialized list of type '{collection.source_type}'", location)

        for stage in collection.stages:
            value_type = stage.output_type
            payload = value_type.element_type if value_type.kind in ("list", "nullable") else value_type
            if not supported(stage.input_type) or not supported(payload):
                fail("Rust collections require dense bool, int, string, or supported structured values", location)
        reads = set()
        for ref in walk((source, collection.stages)):
            if not isinstance(ref, IRVarRefExpr) or ref.scope in ("local", "const"):
                continue
            if ref == source:
                reads.add((ref.scope, ref.name))
                continue
            if ref.scope == "state" and ref.name in states and states[ref.name].value_type.kind in SCALARS:
                criteria.add(ref.name)
                reads.add((ref.scope, ref.name))
                continue
            if ref.scope == "derived" and ref.name in known and known[ref.name].kind in SCALARS | {"struct"}:
                reads.add((ref.scope, ref.name))
                continue
            fail(f"collection stage capture '{ref.name}' must be scalar state or a scalar or structured scan", location)
        if collection.dependencies is not None:
            deps = set()
            for dependency in collection.dependencies:
                if isinstance(dependency, IRLiteralExpr) and dependency.value_type.kind in SCALARS:
                    continue
                if isinstance(dependency, IRVarRefExpr) and not dependency.field_path:
                    if dependency.scope == "state" and dependency.name in states:
                        if states[dependency.name].value_type.kind in SCALARS:
                            criteria.add(dependency.name)
                        elif dependency.name not in sources:
                            fail("collection useMemo cannot depend on an unrelated collection", location)
                        deps.add((dependency.scope, dependency.name))
                        continue
                    if dependency.scope == "derived" and dependency.name in known:
                        deps.add((dependency.scope, dependency.name))
                        continue
                fail("collection useMemo dependencies must be source collections, earlier results, or scalar state or literals", location)
            if missing := reads - deps:
                fail("collection useMemo dependency array omits " + ", ".join(sorted(name for _, name in missing)), location)
            reads.update(deps)
        dependencies[collection.name] = CollectionDependencies(
            tuple(name for name in states if ("state", name) in reads),
            tuple(name for name in known if ("derived", name) in reads),
        )

    # Source order already respects JavaScript's temporal dead zone. Validate
    # the graph separately so target lowering always receives a checked DAG.
    by_name = {c.name: c for c in collections}
    ordered = []
    visiting = []
    visited = set()

    def visit(name):
        if name in visited:
            return
        if name in visiting:
            trail = visiting[visiting.index(name):] + [name]
            fail("circular collection dependency: " + " -> ".join(trail), by_name[name].span)
        visiting.append(name)
        for upstream in dependencies[name].derived:
            visit(upstream)
        visiting.pop()
        visited.add(name)
        ordered.append(by_name[name])

    for collection in collections:
        visit(collection.name)

    owned = sources | criteria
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
                if ref.name in known:
                    return True
                seen.add(ref.name)
                if reads_hosted(bindings.get(ref.name), seen):
                    return True
        return False

    change_sources = [IRVarRefExpr("derived", change.property_name) for change in ir.property_changes]
    if state_writes(lifecycle) & owned or reads_hosted((lifecycle, change_sources), set()):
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
            writes = state_writes(actions)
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
    occupied |= {d.name for d in ir.derived} | set(known)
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
    collection_fields = {}
    model_index = scan_index = 0
    output_fields = []
    for collection in collections:
        if collection.value_type.kind == "list":
            model_index += 1
            suffix = "" if model_index == 1 else f"-{model_index}"
            fields_for_result = CollectionFields("rows" + suffix, "count" + suffix, "empty" + suffix)
            output_fields.extend((
                IRStructField(fields_for_result.value, collection.value_type),
                IRStructField(fields_for_result.count, IRType.int()),
                IRStructField(fields_for_result.empty, IRType.bool()),
            ))
        else:
            scan_index += 1
            fields_for_result = CollectionFields(f"scan-{scan_index}")
            output_fields.append(IRStructField(fields_for_result.value, collection.value_type))
        collection_fields[collection.name] = fields_for_result
    snapshot = IRStruct(snapshot_name, [
        IRStructField("ready", IRType.bool()), *output_fields,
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

    def counted_model(value):
        if isinstance(value, IRCallExpr) and value.callee == "len" and len(value.args) == 1:
            ref = value.args[0]
            if isinstance(ref, IRVarRefExpr) and ref.scope == "derived" and not ref.field_path:
                output = collection_fields.get(ref.name)
                if output is not None and output.count is not None:
                    return output
        return None

    def rewrite(value: Any):
        if isinstance(value, IRRepeatNode):
            iterable = value.iterable
            if not (isinstance(iterable, IRVarRefExpr) and iterable.scope == "derived"
                    and not iterable.field_path and iterable.name in known and known[iterable.name].kind == "list"):
                iterable = rewrite(iterable)
            return replace(
                value, iterable=iterable, template=rewrite(value.template),
                key_expr=rewrite(value.key_expr), filter_condition=rewrite(value.filter_condition),
            )
        if isinstance(value, IRBinaryExpr) and value.op in {"==", "!="}:
            zero = IRLiteralExpr(0, IRType.int())
            output = counted_model(value.left) if value.right == zero else (
                counted_model(value.right) if value.left == zero else None
            )
            if output is not None:
                empty = IRFieldAccessExpr(snapshot_ref, output.empty)
                return empty if value.op == "==" else IRUnaryExpr("!", empty)
        if output := counted_model(value):
            return IRFieldAccessExpr(snapshot_ref, output.count)
        if isinstance(value, IRVarRefExpr):
            if value.scope == "state" and value.name in scalar_fields:
                return IRVarRefExpr("prop", snapshot_property, (scalar_fields[value.name], *value.field_path))
            if value.scope == "state" and value.name in sources | hosted_scratch:
                fail(f"Rust state '{value.name}' escapes its owning transaction or projection")
            if value.scope == "derived" and value.name in known and known[value.name].kind == "list":
                fail("materialized collection may only feed a repeater, its length, or another collection operation")
            return value
        if isinstance(value, list):
            if id(value) in replacements:
                return replacements[id(value)]
            return [rewrite(item) for item in value]
        if isinstance(value, (IRSetStateAction, IRSetFieldAction, IRCollectionMutateAction)):
            if state_writes(value) & (owned | hosted_scratch):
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
                                 IRStructLiteralExpr(snapshot_name, {
                                     "ready": ready,
                                     **{f.empty: IRLiteralExpr(True, IRType.bool())
                                        for f in collection_fields.values() if f.empty is not None},
                                 }))],
        derived=[*derived, *(IRDerivedDecl(
            name, t, IRFieldAccessExpr(snapshot_ref, collection_fields[name].value),
        ) for name, t in known.items())],
        callbacks=[
            *ir.callbacks, IRCallbackDecl(attachment_callback, [], IRType.bool()),
            *(IRCallbackDecl(e.name, [t for _, t in e.arguments]) for e in events),
        ],
    )
    return TargetPlan(
        ir, slint, ordered, sources, collection_fields, dependencies,
        {name: "rust" if name in hosted else "slint" for name in states},
        [s for s in ir.state if s.name in hosted], snapshot, snapshot_property, attachment_callback, scalar_fields, events,
    )
