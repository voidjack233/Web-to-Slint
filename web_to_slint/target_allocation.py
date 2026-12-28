"""Allocate typed application transactions before either target emits code."""

from __future__ import annotations

from dataclasses import dataclass, field, fields, is_dataclass, replace
from typing import Any, Literal

from .ir import (
    COLLECTION_ACCUMULATOR, COLLECTION_INDEX, COLLECTION_ITEM,
    Diagnostic, IRAction, IRBinaryExpr, IRCallExpr, IRCollectionDerivation, IRCollectionExpr,
    IRCollectionMutateAction, IRCollectionStage, IRComponentInstance, IRConditionalNode, IRDerivedDecl, IRDocument,
    IREmitCallbackAction, IRExpr, IRCallbackDecl, IRCallbackHandler, IRFieldAccessExpr, IRHostedEffectDecl,
    IRForOfAction, IRIfAction, IRIndexExpr, IRJsonParseExpr, IRLetValueExpr, IRListConcatExpr, IRLiteralExpr, IRLocalCollectionAction, IRNode, IRPropDecl,
    IRReducerDecl, IRRepeatNode, IRSetFieldAction, IRSetLocalAction, IRSetStateAction, IRStateDecl,
    IRStorageAction, IRStruct, IRStructField, IRStructLiteralExpr, IRTernaryExpr, IRTimerCancelAction,
    IRTimerScheduleAction, IRTryCatchAction, IRType, IRUnaryExpr, IRVarRefExpr, SourceSpan,
)
from .capabilities import BUILTIN_CAPABILITIES, CAPABILITY_SPECS, CapabilityAnalysis, analyze_capabilities
from .css.values import _LENGTH_PROPERTIES
from .javascript.function_lowerer import reachable_functions


class TargetError(ValueError):
    """A required operation cannot be represented by the selected targets."""

    def __init__(self, diagnostics: list[Diagnostic]):
        self.diagnostics = diagnostics
        super().__init__("\n".join(
            f"{d.source}:{d.line}:{d.column}: {d.message}" if d.source else d.message
            for d in diagnostics
        ))


@dataclass(frozen=True)
class RowCapture:
    name: str
    collection: str
    index: str
    revision: str


@dataclass
class EventPort:
    name: str
    arguments: list[tuple[IRVarRefExpr, IRType]]
    actions: list[IRAction]
    span: SourceSpan | None = None
    call_args: list[IRExpr] | None = None
    rows: tuple[RowCapture, ...] = ()
    ui_updates: dict[str, IRExpr] = field(default_factory=dict)


@dataclass(frozen=True)
class CollectionFields:
    value: str
    count: str | None = None
    empty: str | None = None


@dataclass(frozen=True)
class CollectionDependencies:
    state: tuple[str, ...]
    derived: tuple[str, ...]
    state_paths: tuple[tuple[str, tuple[str, ...]], ...] = ()


@dataclass(frozen=True)
class HostedDerived:
    name: str
    value_type: IRType
    expression: IRExpr
    dependencies: CollectionDependencies
    span: SourceSpan | None = None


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
    reducers: list[IRReducerDecl] = field(default_factory=list)
    hosted_effects: list[IRHostedEffectDecl] = field(default_factory=list)
    hosted_derived: list[HostedDerived] = field(default_factory=list)
    derived_fields: dict[str, str] = field(default_factory=dict)
    tracked_state_fields: dict[str, tuple[tuple[str, ...], ...]] = field(default_factory=dict)
    capabilities: CapabilityAnalysis = field(default_factory=CapabilityAnalysis)
    model_rows: dict[str, IRStruct] = field(default_factory=dict)
    evaluation_order: tuple[str, ...] = ()
    float_collections: frozenset[str] = frozenset()
    model_state_projections: frozenset[str] = frozenset()
    ui_fields: dict[str, str] = field(default_factory=dict)

    @property
    def collection(self) -> IRCollectionDerivation:
        return self.collections[0]


SCALARS = {"bool", "int", "float", "string"}
_DICTIONARIES = {"record", "map", "set"}
_DICTIONARY_READS = {
    "record.get", "record.require", "record.has", "record.in",
    "map.get", "map.has", "map.size", "set.has", "set.size",
}

_RUST_NUMERIC_BUILTINS = frozenset({
    "int64.from_int", "int64.to_string", "int64.to_float", "int64.to_int",
    "math.trunc", "math.pow", "math.sqrt", "math.sign",
    "math.is_nan", "math.is_finite", "math.is_integer", "math.is_safe_integer",
    "bool.from_float",
    "num.to_radix_string", "num.from_string", "set.from", "set.size", "set.has",
    "set.no_match", "set.has_json_number", "set.has_json_boolean", "set.has_json_string",
    "regex.fixed_test", "regex.replace_run", "regex.replace_edges",
    "map.from", "map.get", "map.has", "map.size",
    "record.from", "record.get", "record.require", "record.has", "record.in", "object.has_field",
})

_RUST_ENV_BUILTIN_PREFIXES = ("env.", "date.", "num.")
_RUST_EXTRA_STRING_BUILTINS = frozenset({"str.slice", "str.pad_start", "str.pad_end", "str.split", "list.join", "str.locale_decimal_numeric", "str.locale_decimal_lexical"})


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


def _resolve_field_path_type(base_type: IRType, path: tuple[str, ...], schemas: dict[str, IRStruct]) -> IRType | None:
    cur = base_type
    for field_name in path:
        if cur.kind == "nullable" and field_name == "value" and cur.element_type is not None:
            cur = cur.element_type
            continue
        if cur.kind != "struct" or cur.struct_name not in schemas:
            return None
        match = next((f.field_type for f in schemas[cur.struct_name].fields if f.name == field_name), None)
        if match is None:
            return None
        cur = match
    return cur


def _needs_rust_eval(
    expr,
    fn_map: dict[str, Any],
    rust_derived: set[str],
    seen_fns: set[str],
    int64_states: frozenset[str] = frozenset(),
    numeric=None,
) -> bool:
    for item in walk(expr):
        if numeric is not None and numeric(item):
            return True
        if isinstance(item, (IRCollectionExpr, IRListConcatExpr, IRJsonParseExpr, IRLetValueExpr, IRTryCatchAction, IRForOfAction, IRLocalCollectionAction, IRSetLocalAction, IRStorageAction, IRTimerScheduleAction, IRTimerCancelAction)):
            return True
        if isinstance(item, IRBinaryExpr) and item.op == "**":
            return True
        if isinstance(item, IRVarRefExpr) and item.scope == "state" and item.name in int64_states:
            return True
        if isinstance(item, IRCallExpr):
            if (
                item.callee in ("str.trim", "str.utf16_len", "str.replace_all")
                or item.callee in _RUST_NUMERIC_BUILTINS
                or item.callee in _RUST_EXTRA_STRING_BUILTINS
                or item.callee in BUILTIN_CAPABILITIES
                or item.callee.startswith(_RUST_ENV_BUILTIN_PREFIXES)
            ):
                return True
            if item.callee in fn_map and item.callee not in seen_fns:
                seen_fns.add(item.callee)
                if _needs_rust_eval(fn_map[item.callee].body, fn_map, rust_derived, seen_fns, int64_states, numeric):
                    return True
        if isinstance(item, IRVarRefExpr) and item.scope == "derived" and item.name in rust_derived:
            return True
    return False


def _replace_refs(value: Any, mapping: dict[tuple[str, str, tuple[str, ...]], IRExpr]) -> Any:
    if isinstance(value, IRVarRefExpr):
        key = (value.scope, value.name, value.field_path)
        if key in mapping:
            return mapping[key]
        base = (value.scope, value.name, ())
        if base in mapping and isinstance(mapping[base], IRVarRefExpr):
            repl = mapping[base]
            return IRVarRefExpr(repl.scope, repl.name, (*repl.field_path, *value.field_path))
        return value
    if isinstance(value, list):
        return [_replace_refs(item, mapping) for item in value]
    if isinstance(value, tuple):
        return tuple(_replace_refs(item, mapping) for item in value)
    if isinstance(value, dict):
        return {k: _replace_refs(v, mapping) for k, v in value.items()}
    if is_dataclass(value) and not isinstance(value, (IRType, Diagnostic, SourceSpan)):
        return replace(value, **{f.name: _replace_refs(getattr(value, f.name), mapping) for f in fields(value)})
    return value


def allocate_targets(
    ir: IRDocument, *, allow_float: bool = True, frontend_numeric: bool = False,
) -> TargetPlan:
    active_scalars = SCALARS if allow_float else (SCALARS - {"float"})
    problems = [d for d in ir.diagnostics if d.level == "warning"]
    if problems:
        raise TargetError(problems)
    collections = list(ir.collection_derivations)
    reducers = ir.reducers
    span = (
        collections[0].span if collections
        else (reducers[0].span if reducers else ir.source_span)
    )

    def fail(message, location=None):
        location = location or span
        raise TargetError([Diagnostic(
            "warning", message, source=location.file if location else None,
            line=location.line if location else None, column=location.column if location else None,
        )])

    states = {s.name: s for s in ir.state}
    schemas = {s.name: s for s in ir.structs}
    reducer_states = frozenset(r.state_name for r in reducers)
    sources = frozenset(
        c.source.name for c in collections
        if isinstance(c.source, IRVarRefExpr) and c.source.scope == "state" and c.source.name not in reducer_states
    )

    def contains_kind(t, target_kind: str, seen=frozenset()):
        if t.kind == target_kind:
            return True
        if t.kind in ("list", "nullable") and t.element_type is not None:
            return contains_kind(t.element_type, target_kind, seen)
        if t.kind == "struct" and t.struct_name in schemas and t.struct_name not in seen:
            return any(contains_kind(f.field_type, target_kind, seen | {t.struct_name}) for f in schemas[t.struct_name].fields)
        return False

    def contains_int64(t):
        return contains_kind(t, "int64")

    def contains_date(t):
        return contains_kind(t, "date")

    def contains_rust_only(t):
        return contains_int64(t) or contains_date(t)

    def contains_float(t):
        return contains_kind(t, "float")

    if frontend_numeric:
        sources |= {
            s.name for s in ir.state
            if s.name not in reducer_states and s.collection_owned
            and s.value_type.kind == "list" and contains_float(s.value_type)
        }

    fn_map = {fn.name: fn for fn in ir.functions}
    const_by_name = {c.name: c for c in ir.constants}
    derived_by_name = {d.name: d for d in ir.derived}
    typed_refs = {
        **{("state", name): decl.value_type for name, decl in states.items()},
        **{("derived", name): decl.value_type for name, decl in derived_by_name.items()},
        **{("derived", c.name): c.value_type for c in collections},
        **{("const", name): decl.value_type for name, decl in const_by_name.items()},
    }
    float_collections: set[str] = set()

    def numeric(item, seen=frozenset()):
        if isinstance(item, IRLiteralExpr):
            return item.value_type.kind == "float"
        if isinstance(item, IRBinaryExpr):
            return item.op in ("/", "**")
        if isinstance(item, IRCallExpr):
            if item.callee in fn_map and item.callee not in seen:
                fn = fn_map[item.callee]
                return (
                    contains_float(fn.return_type) or any(contains_float(t) for _, t in fn.params)
                    or any(numeric(sub, seen | {item.callee}) for sub in walk(fn.body))
                )
            return item.callee in _RUST_NUMERIC_BUILTINS or item.callee in {"math.floor", "math.ceil", "math.round"}
        if isinstance(item, (IRFieldAccessExpr, IRVarRefExpr)):
            path = ()
            while isinstance(item, IRFieldAccessExpr):
                path = (item.field, *path)
                item = item.target
            if isinstance(item, IRVarRefExpr):
                t = typed_refs.get((item.scope, item.name))
                t = _resolve_field_path_type(t, (*item.field_path, *path), schemas) if t is not None else None
                if t is not None and contains_float(t):
                    return True
                if item.scope == "derived" and item.name in float_collections:
                    return True
                key = (item.scope, item.name)
                if key not in seen and item.scope == "const" and item.name in const_by_name:
                    return any(numeric(sub, seen | {key}) for sub in walk(const_by_name[item.name].value))
                if key not in seen and item.scope == "derived" and item.name in derived_by_name:
                    return any(numeric(sub, seen | {key}) for sub in walk(derived_by_name[item.name].expression))
        return False

    def has_numeric(value):
        return frontend_numeric and any(numeric(item) for item in walk(value))

    if frontend_numeric:
        # Output schemas can lose their floats (for example, map to IDs).
        # Preserve the model boundary throughout the dependent collection chain.
        remaining = list(collections)
        while remaining:
            affected = [
                c for c in remaining
                if contains_float(c.source_type)
                or any(contains_float(stage.input_type) or contains_float(stage.output_type) for stage in c.stages)
                or has_numeric((c.source, c.stages, c.dependencies))
            ]
            if not affected:
                break
            float_collections.update(c.name for c in affected)
            remaining = [c for c in remaining if c.name not in float_collections]

    def terminal_ui_writes(actions, candidates, observed=frozenset(), rust_written=frozenset()):
        def staged_scalar(value):
            if isinstance(value, IRLiteralExpr):
                return True
            if isinstance(value, IRVarRefExpr):
                return value.scope in ("local", "event") or value.scope == "state" and value.name not in rust_written
            if isinstance(value, IRUnaryExpr) and value.op == "!":
                return staged_scalar(value.operand)
            if isinstance(value, IRTernaryExpr):
                return all(map(staged_scalar, (value.condition, value.when_true, value.when_false)))
            return False

        end = len(actions)
        updates = {}
        while end:
            action = actions[end - 1]
            if (not isinstance(action, IRSetStateAction)
                    or action.state_name not in candidates or action.state_name in observed):
                break
            state = states[action.state_name]
            t = state.value_type
            if (t.kind not in {"bool", "int", "string"} or not staged_scalar(action.value)
                    or (action.functional and not isinstance(action.value, IRLiteralExpr))
                    or not isinstance(state.initial_value, IRLiteralExpr)):
                break
            updates.setdefault(action.state_name, action.value)
            end -= 1
        return end, updates

    def required_state_writes(handler, known_rust):
        writes = state_writes(handler)
        app_writes = writes & (reducer_states | known_rust)
        if app_writes:
            actions = handler.actions if isinstance(handler, IRCallbackHandler) else handler
            _, terminal = terminal_ui_writes(actions, writes - app_writes, rust_written=app_writes)
            return writes - terminal.keys()
        return writes

    numeric_states = {
        name for name, decl in states.items()
        if frontend_numeric and (contains_float(decl.value_type) or has_numeric(decl.initial_value))
    }
    if frontend_numeric:
        for node in walk(ir.root):
            if isinstance(node, (IRNode, IRComponentInstance)):
                handlers = node.events if isinstance(node, IRNode) else node.event_handlers
                for handler in handlers.values():
                    if has_numeric(handler):
                        numeric_states.update(required_state_writes(handler, numeric_states))
    ui_fields: dict[str, IRDerivedDecl] = {}
    model_aliases: dict[tuple[str, tuple[str, ...]], str] = {}
    wrapped_models: set[str] = set()
    repeat_number = 0

    def repeat_model(iterable):
        if not isinstance(iterable, IRVarRefExpr):
            return iterable
        base = typed_refs.get((iterable.scope, iterable.name))
        t = _resolve_field_path_type(base, iterable.field_path, schemas) if base is not None else None
        if t is None or t.kind != "list" or not contains_float(t):
            return iterable
        if iterable.scope == "state":
            key = (iterable.name, iterable.field_path)
            if key not in model_aliases:
                name = f"w2s-model-{len(model_aliases) + 1}"
                while ("derived", name) in typed_refs or name in states:
                    name += "-generated"
                model_aliases[key] = name
                typed_refs["derived", name] = t
                collections.append(IRCollectionDerivation(
                    name, iterable, t, False, (IRCollectionStage("slice", t.element_type, t),),
                    None, span,
                ))
                float_collections.add(name)
            return IRVarRefExpr("derived", model_aliases[key])
        return iterable


    def inactive_value(t):
        if t.kind == "struct" and t.struct_name in schemas:
            return IRStructLiteralExpr(t.struct_name, {
                f.name: inactive_value(f.field_type) for f in schemas[t.struct_name].fields
            })
        if t.kind == "nullable":
            return IRStructLiteralExpr("", {"tag": IRLiteralExpr(int("undefined" not in t.absence), IRType.int())})
        defaults = {"bool": False, "int": 0, "float": 0.0, "string": ""}
        if t.kind not in defaults:
            fail(f"conditional floating-point UI projection has unsupported result type '{t}'")
        return IRLiteralExpr(defaults[t.kind], t)

    def project_ui(expr, t, active, *, text=False):
        numeric_projection = has_numeric(expr)
        lookup_projection = any(isinstance(item, IRCallExpr) and item.callee in _DICTIONARY_READS for item in walk(expr))
        if not numeric_projection and not lookup_projection:
            return expr
        # A binding with loop or component-local inputs needs a distinct runtime
        # invocation for each instance, so it cannot be a root snapshot field.
        if any(isinstance(ref, IRVarRefExpr) and ref.scope not in {"state", "derived", "const"}
               and not (ref.scope == "local" and ref.name in {COLLECTION_ITEM, COLLECTION_INDEX, COLLECTION_ACCUMULATOR})
               for ref in walk((expr, active))):
            if lookup_projection:
                fail("dictionary UI lookups require root state or closed inputs")
            fail("floating-point UI computations require root state or closed inputs")
        if text:
            expr = IRCallExpr("str", [expr])
        if active is not None:
            expr = IRTernaryExpr(active, expr, inactive_value(t))
        prefix = "lookup" if lookup_projection else "numeric"
        name = f"w2s-{prefix}-{len(ui_fields) + 1}"
        while ("derived", name) in typed_refs or name in states:
            name += "-generated"
        typed_refs["derived", name] = t
        ui_fields[name] = IRDerivedDecl(name, t, expr)
        derived_by_name[name] = ui_fields[name]
        return IRVarRefExpr("derived", name)

    def project_style(key, expr, active):
        if not has_numeric(expr):
            return expr
        if key in _LENGTH_PROPERTIES:
            length = project_ui(expr, IRType.float(), active)
            return IRBinaryExpr("*", length, IRLiteralExpr("1px", IRType.length()))
        if key == "opacity":
            return project_ui(expr, IRType.float(), active)
        if key == "visible":
            return project_ui(expr, IRType.bool(), active)
        fail(f"floating-point UI projection is unsupported for style '{key}'")

    def project_attribute(node, key, expr, active):
        if not has_numeric(expr):
            return expr
        if key in ("checked", "checked_one_way", "disabled", "readonly"):
            return project_ui(expr, IRType.bool(), active)
        if key == "selected_index":
            return project_ui(expr, IRType.int(), active)
        if key == "value" and node.tag == "progress":
            return project_ui(expr, IRType.float(), active)
        if key == "src":
            fail("floating-point UI projection cannot produce a native image source")
        return project_ui(expr, IRType.string(), active, text=True)

    def when_active(active, condition):
        return condition if active is None else IRBinaryExpr("&&", active, condition)

    def reads_float_row(value, row_bindings):
        if isinstance(value, (IRVarRefExpr, IRFieldAccessExpr)):
            path = ()
            while isinstance(value, IRFieldAccessExpr):
                path = (value.field, *path)
                value = value.target
            if isinstance(value, IRVarRefExpr) and value.scope == "loop_item" and value.name in row_bindings:
                field = _resolve_field_path_type(row_bindings[value.name], (*value.field_path, *path), schemas)
                return field is not None and contains_float(field)
        if isinstance(value, dict):
            return any(reads_float_row(item, row_bindings) for item in value.values())
        if isinstance(value, (list, tuple)):
            return any(reads_float_row(item, row_bindings) for item in value)
        if is_dataclass(value) and not isinstance(value, (IRType, Diagnostic, SourceSpan)):
            return any(reads_float_row(getattr(value, f.name), row_bindings) for f in fields(value))
        return False

    def lower_ui(node, active=None, row_bindings=None):
        nonlocal repeat_number
        row_bindings = row_bindings or {}
        if isinstance(node, IRNode) and row_bindings:
            conditions = (node.dynamic_classes, node.conditional_styles)
            values = (node.dynamic_text, node.dynamic_styles, node.dynamic_attributes)
            if reads_float_row(conditions, row_bindings) or any(
                reads_float_row(item, row_bindings) for item in walk(values)
                if isinstance(item, (IRBinaryExpr, IRUnaryExpr, IRTernaryExpr, IRIndexExpr))
                or isinstance(item, IRCallExpr) and item.callee not in ("str", "len")
            ):
                fail("floating-point row calculations require a Rust collection projection", node.source_span)
        if isinstance(node, (IRNode, IRComponentInstance)) and row_bindings:
            handlers = node.events if isinstance(node, IRNode) else node.event_handlers
            for handler in handlers.values():
                if any(isinstance(ref, IRVarRefExpr) and ref.scope in ("loop_item", "loop_index")
                       and ref.name in row_bindings for ref in walk(handler)):
                    numeric_states.update(required_state_writes(handler, numeric_states))
        if isinstance(node, IRNode):
            return replace(
                node, children=[lower_ui(child, active, row_bindings) for child in node.children],
                dynamic_text=project_ui(node.dynamic_text, IRType.string(), active, text=True),
                dynamic_classes=[(project_ui(test, IRType.bool(), active), names) for test, names in node.dynamic_classes],
                conditional_styles=[(project_ui(test, IRType.bool(), active), rules) for test, rules in node.conditional_styles],
                dynamic_styles={
                    key: project_style(key, value, active)
                    for key, value in node.dynamic_styles.items()
                },
                dynamic_attributes={
                    key: project_attribute(node, key, value, active)
                    for key, value in node.dynamic_attributes.items()
                },
            )
        if isinstance(node, IRConditionalNode):
            if reads_float_row(node.condition, row_bindings):
                fail("floating-point row conditions require a Rust collection projection")
            condition = project_ui(node.condition, IRType.bool(), active)
            then = when_active(active, condition)
            otherwise = when_active(active, IRUnaryExpr("!", condition))
            return replace(node, condition=condition,
                           then_children=[lower_ui(child, then, row_bindings) for child in node.then_children],
                           else_children=[lower_ui(child, otherwise, row_bindings) for child in node.else_children])
        if isinstance(node, IRRepeatNode):
            if has_numeric((node.filter_condition, node.key_expr)):
                fail("floating-point repeater predicates and keys require a Rust collection projection")
            iterable = repeat_model(node.iterable)
            wrapped = (
                isinstance(iterable, IRVarRefExpr) and iterable.scope == "derived"
                and not iterable.field_path and iterable.name in float_collections
                and typed_refs["derived", iterable.name].kind == "list"
            )
            index_name = node.index_name
            inner = {k: v for k, v in row_bindings.items() if k not in (node.item_name, index_name)}
            if wrapped:
                wrapped_models.add(iterable.name)
                repeat_number += 1
                index_name = index_name or f"#w2s-index-{repeat_number}"
                inner[node.item_name] = typed_refs["derived", iterable.name].element_type
                inner[index_name] = IRType.int()
            if reads_float_row((node.filter_condition, node.key_expr), inner):
                fail("floating-point repeater predicates and keys require a Rust collection projection")
            rows_present = IRBinaryExpr(">", IRCallExpr("len", [iterable]), IRLiteralExpr(0, IRType.int()))
            nonempty = when_active(active, rows_present)
            condition = project_ui(node.filter_condition, IRType.bool(), nonempty)
            row_active = when_active(nonempty, condition) if condition is not None else nonempty
            return replace(node, iterable=iterable, template=lower_ui(node.template, row_active, inner),
                           filter_condition=condition, index_name=index_name)
        if isinstance(node, IRComponentInstance):
            props = {p.name: p.value_type for comp in ir.components if comp.name == node.component_name for p in comp.props}
            return replace(node, children=[lower_ui(child, active, row_bindings) for child in node.children],
                           prop_bindings={key: project_ui(value, props[key], active) if key in props else value
                                          for key, value in node.prop_bindings.items()})
        return node

    def resolve_repeat_indices(value, indices):
        nonlocal repeat_number
        if isinstance(value, IRVarRefExpr) and value.scope == "loop_index":
            return replace(value, name=indices[value.name]) if value.name in indices else value
        if isinstance(value, IRRepeatNode):
            iterable = resolve_repeat_indices(value.iterable, indices)
            index = value.index_name
            scoped = {k: v for k, v in indices.items() if k not in (value.item_name, index)}
            if (index is not None and isinstance(iterable, IRVarRefExpr)
                    and iterable.scope == "derived" and iterable.name in wrapped_models):
                repeat_number += 1
                scoped[index] = f"#w2s-index-{repeat_number}"
                index = scoped[index]
            return replace(value, iterable=iterable, index_name=index,
                           template=resolve_repeat_indices(value.template, scoped),
                           key_expr=resolve_repeat_indices(value.key_expr, scoped),
                           filter_condition=resolve_repeat_indices(value.filter_condition, scoped))
        if isinstance(value, dict):
            return {k: resolve_repeat_indices(v, indices) for k, v in value.items()}
        if isinstance(value, list):
            return [resolve_repeat_indices(v, indices) for v in value]
        if isinstance(value, tuple):
            return tuple(resolve_repeat_indices(v, indices) for v in value)
        if is_dataclass(value) and not isinstance(value, (Diagnostic, IRType, SourceSpan)):
            return replace(value, **{f.name: resolve_repeat_indices(getattr(value, f.name), indices) for f in fields(value)})
        return value

    if frontend_numeric:
        root = lower_ui(ir.root)
        if wrapped_models:
            root = resolve_repeat_indices(root, {})
        ir = replace(ir, root=root, derived=[*ir.derived, *ui_fields.values()], collection_derivations=collections)
    def has_env_or_rust_builtin(value, seen_fns=frozenset()):
        for item in walk(value):
            if isinstance(item, (IRJsonParseExpr, IRLetValueExpr, IRTryCatchAction, IRForOfAction, IRLocalCollectionAction, IRSetLocalAction, IRStorageAction, IRTimerScheduleAction, IRTimerCancelAction)):
                return True
            if isinstance(item, IRCallExpr):
                if (
                    item.callee in BUILTIN_CAPABILITIES
                    or item.callee in _RUST_EXTRA_STRING_BUILTINS
                    or item.callee.startswith(_RUST_ENV_BUILTIN_PREFIXES)
                ):
                    return True
                if item.callee in fn_map and item.callee not in seen_fns:
                    if has_env_or_rust_builtin(fn_map[item.callee].body, seen_fns | {item.callee}):
                        return True
        return False

    env_states: set[str] = set()
    if frontend_numeric:
        for name, decl in states.items():
            if contains_date(decl.value_type) or has_env_or_rust_builtin(decl.initial_value):
                env_states.add(name)
        for node in walk(ir.root):
            if isinstance(node, (IRNode, IRComponentInstance)):
                handlers = node.events if isinstance(node, IRNode) else node.event_handlers
                for handler in handlers.values():
                    if has_env_or_rust_builtin(handler):
                        env_states.update(required_state_writes(handler, numeric_states | env_states))
    hosted_effects = list(ir.hosted_effects)
    for eff in hosted_effects:
        env_states.update(state_writes((eff.setup, eff.cleanup)))
        for ref in walk((eff.dependencies, eff.setup, eff.cleanup)):
            if isinstance(ref, IRVarRefExpr) and ref.scope == "state" and ref.name in states:
                env_states.add(ref.name)

    domain_states = reducer_states | numeric_states | env_states
    if (
        not collections and not reducers and not numeric_states and not env_states
        and not hosted_effects and not has_numeric(ir.derived)
        and not (frontend_numeric and has_env_or_rust_builtin(ir.derived))
    ):
        fail("slint-rust requires a materialized collection operation, useReducer, hosted effect, environment API, or hosted numeric computation in the exported root")

    def supported(t, seen=frozenset()):
        if t.kind in active_scalars:
            return True
        if t.kind in ("list", "nullable") and t.element_type is not None:
            return supported(t.element_type, seen)
        return (
            t.kind == "struct" and t.struct_name in schemas and t.struct_name not in seen
            and bool(schemas[t.struct_name].fields)
            and all(supported(f.field_type, seen | {t.struct_name}) for f in schemas[t.struct_name].fields)
        )

    def rust_supported(t, seen=frozenset()):
        if t.kind in active_scalars or t.kind in ("int64", "date"):
            return True
        if t.kind in ("list", "nullable") and t.element_type is not None:
            return rust_supported(t.element_type, seen)
        return (
            t.kind == "struct" and t.struct_name in schemas and t.struct_name not in seen
            and bool(schemas[t.struct_name].fields)
            and all(rust_supported(f.field_type, seen | {t.struct_name}) for f in schemas[t.struct_name].fields)
        )

    def reject_int64_boundary(t, context_desc: str, location=None):
        for kind in ("record", "map", "set"):
            if contains_kind(t, kind):
                fail(f"Rust-local {kind.title()} cannot be exposed directly to Slint ({context_desc})", location)
        if contains_kind(t, "null"):
            fail(f"null-only type cannot be exposed directly to Slint ({context_desc}); add a nullable payload type", location)
        if contains_int64(t):
            fail(f"internal int64 type cannot be exposed directly to Slint ({context_desc}); convert explicitly in Rust", location)
        if contains_date(t):
            fail(f"JavaScript Date type cannot be exposed directly to Slint ({context_desc}); format or convert explicitly in Rust", location)

    for r_decl in reducers:
        if r_decl.state_name not in states:
            fail(f"reducer state '{r_decl.state_name}' is missing", r_decl.span)
        if not rust_supported(states[r_decl.state_name].value_type):
            fail(f"Rust reducer state '{r_decl.state_name}' uses unsupported type '{states[r_decl.state_name].value_type}'", r_decl.span)

    int64_states = frozenset(name for name in domain_states if contains_rust_only(states[name].value_type))
    int64_consts = frozenset(c.name for c in ir.constants if contains_rust_only(c.value_type))
    for st in ir.state:
        if st.name not in domain_states:
            reject_int64_boundary(st.value_type, f"Slint state '{st.name}'")
    for prop in ir.props:
        reject_int64_boundary(prop.value_type, f"prop '{prop.name}'")
    for cb in ir.callbacks:
        for pt in cb.param_types:
            reject_int64_boundary(pt, f"callback '{cb.name}' parameter")
        if cb.return_type is not None:
            reject_int64_boundary(cb.return_type, f"callback '{cb.name}' return")
    for comp in ir.components:
        for prop in comp.props:
            reject_int64_boundary(prop.value_type, f"component '{comp.name}' prop '{prop.name}'")
        for st in comp.state:
            reject_int64_boundary(st.value_type, f"component '{comp.name}' state '{st.name}'")
        for dv in comp.derived:
            reject_int64_boundary(dv.value_type, f"component '{comp.name}' derived '{dv.name}'")
        for cst in comp.constants:
            reject_int64_boundary(cst.value_type, f"component '{comp.name}' constant '{cst.name}'")
        for fn in comp.functions:
            for _, pt in fn.params:
                reject_int64_boundary(pt, f"component '{comp.name}' function '{fn.name}' parameter")
            reject_int64_boundary(fn.return_type, f"component '{comp.name}' function '{fn.name}' return")
        for cb in comp.callbacks:
            for pt in cb.param_types:
                reject_int64_boundary(pt, f"component '{comp.name}' callback '{cb.name}' parameter")
            if cb.return_type is not None:
                reject_int64_boundary(cb.return_type, f"component '{comp.name}' callback '{cb.name}' return")

    known = {c.name: c.value_type for c in collections}
    if len(known) != len(collections):
        fail("duplicate materialized collection declaration")
    dependencies: dict[str, CollectionDependencies] = {}
    criteria = set()
    tracked_fields: dict[str, set[tuple[str, ...]]] = {name: set() for name in domain_states}

    def collect_reads_in(items, location, *, allow_source=None):
        reads: set[tuple[str, str]] = set()
        read_paths: set[tuple[str, tuple[str, ...]]] = set()
        seen_fns: set[str] = set()

        def _valid_struct_field(state_name: str, field_name: str) -> bool:
            st_t = states[state_name].value_type
            if st_t.kind != "struct" or st_t.struct_name not in schemas:
                return False
            return any(f.name == field_name for f in schemas[st_t.struct_name].fields)

        def param_field_uses(fn_body, param_name):
            uses: set[tuple[str, ...]] = set()

            def _walk(node):
                if isinstance(node, IRFieldAccessExpr):
                    chain = []
                    cur = node
                    while isinstance(cur, IRFieldAccessExpr):
                        chain.append(cur.field)
                        cur = cur.target
                    if isinstance(cur, IRVarRefExpr) and cur.scope == "event" and cur.name == param_name:
                        full_path = (*cur.field_path, *reversed(chain))
                        uses.add(full_path[:1])
                        return
                    _walk(cur)
                    return
                if isinstance(node, IRVarRefExpr) and node.scope == "event" and node.name == param_name:
                    uses.add(node.field_path[:1])
                    return
                if isinstance(node, dict):
                    for ch in node.values():
                        _walk(ch)
                elif isinstance(node, (list, tuple)):
                    for ch in node:
                        _walk(ch)
                elif is_dataclass(node) and not isinstance(node, (IRType, Diagnostic, SourceSpan)):
                    for f in fields(node):
                        _walk(getattr(node, f.name))

            _walk(fn_body)
            return uses

        def _record_state_uses(target_state: str, uses: set[tuple[str, ...]]) -> None:
            reads.add(("state", target_state))
            if states[target_state].value_type.kind != "struct":
                read_paths.add((target_state, ()))
                return
            for use_path in uses:
                if use_path and _valid_struct_field(target_state, use_path[0]):
                    prefix = use_path[:1]
                    read_paths.add((target_state, prefix))
                    tracked_fields[target_state].add(prefix)
                else:
                    read_paths.add((target_state, ()))

        def visit_value(val, param_map=None):
            if isinstance(val, IRCallExpr) and val.callee in fn_map:
                fn = fn_map[val.callee]
                sub_map = {}
                for (pname, _), arg in zip(fn.params, val.args):
                    if isinstance(arg, IRVarRefExpr) and arg.scope == "state" and arg.name in domain_states and not arg.field_path:
                        uses = param_field_uses(fn.body, pname)
                        if uses:
                            sub_map[pname] = arg.name
                            _record_state_uses(arg.name, uses)
                            continue
                    if isinstance(arg, IRVarRefExpr) and arg.scope == "event" and param_map and arg.name in param_map:
                        target_state = param_map[arg.name]
                        if arg.field_path:
                            _record_state_uses(target_state, {arg.field_path[:1]})
                            continue
                        sub_map[pname] = target_state
                        uses = param_field_uses(fn.body, pname)
                        if uses:
                            _record_state_uses(target_state, uses)
                        continue
                    visit_value(arg, param_map)
                visit_key = (val.callee, tuple(sorted(sub_map.items())))
                if visit_key not in seen_fns:
                    seen_fns.add(visit_key)
                    visit_value(fn.body, sub_map)
                return
            if isinstance(val, IRVarRefExpr):
                ref = val
                if ref.scope in ("local", "const", "event"):
                    return
                if allow_source is not None and ref == allow_source:
                    reads.add((ref.scope, ref.name))
                    if ref.scope == "state":
                        if ref.name in domain_states and ref.field_path and _valid_struct_field(ref.name, ref.field_path[0]):
                            prefix = ref.field_path[:1]
                            read_paths.add((ref.name, prefix))
                            tracked_fields[ref.name].add(prefix)
                        else:
                            read_paths.add((ref.name, ()))
                    return
                if ref.scope == "state" and ref.name in domain_states:
                    reads.add((ref.scope, ref.name))
                    if ref.field_path and _valid_struct_field(ref.name, ref.field_path[0]):
                        prefix = ref.field_path[:1]
                        read_paths.add((ref.name, prefix))
                        tracked_fields[ref.name].add(prefix)
                    else:
                        read_paths.add((ref.name, ()))
                    return
                if ref.scope == "state" and ref.name in states and states[ref.name].value_type.kind in SCALARS:
                    criteria.add(ref.name)
                    reads.add((ref.scope, ref.name))
                    read_paths.add((ref.name, ()))
                    return
                if ref.scope == "derived" and ref.name in known and (
                    known[ref.name].kind in SCALARS | {"struct", "nullable"}
                    or allow_source is None
                ):
                    reads.add((ref.scope, ref.name))
                    return
                fail(f"collection stage capture '{ref.name}' must be scalar state, reducer state, or a scalar or structured scan", location)
            if isinstance(val, dict):
                for child in val.values():
                    visit_value(child, param_map)
            elif isinstance(val, (list, tuple)):
                for child in val:
                    visit_value(child, param_map)
            elif is_dataclass(val) and not isinstance(val, (IRType, Diagnostic, SourceSpan)):
                for f in fields(val):
                    visit_value(getattr(val, f.name), param_map)

        visit_value(items)
        return reads, read_paths

    # Identify derived declarations that require Rust evaluation (e.g. inline
    # collection pipelines, exact JS trim, UTF-16 length, or reading derived lists).
    hosted_derived: list[HostedDerived] = []
    hosted_derived_names: set[str] = set()
    derived_by_name.update((d.name, d) for d in ir.derived)
    hosting = set()
    pending = set()

    def host_derived(d):
        if d.name in hosted_derived_names:
            return
        if d.name in hosting:
            fail(f"circular Rust derived dependency involving '{d.name}'")
        hosting.add(d.name)
        if frontend_numeric:
            for ref in walk(d.expression):
                if isinstance(ref, IRVarRefExpr) and ref.scope == "derived" and ref.name in derived_by_name:
                    host_derived(derived_by_name[ref.name])
        t = d.value_type
        native_dictionary = t.kind in _DICTIONARIES and t.element_type is not None and supported(t.element_type)
        if not native_dictionary and not supported(t):
            fail(f"Rust derived value '{d.name}' uses unsupported type '{t}'")
        reads, read_paths = collect_reads_in(d.expression, span)
        deps_obj = CollectionDependencies(
            tuple(name for name in states if ("state", name) in reads),
            tuple(name for name in known if ("derived", name) in reads),
            tuple(sorted(read_paths)),
        )
        hosted_derived.append(HostedDerived(d.name, d.value_type, d.expression, deps_obj, span))
        hosted_derived_names.add(d.name)
        known[d.name] = d.value_type
        hosting.remove(d.name)

    for collection in collections:
        location = collection.span
        source = collection.source
        if isinstance(source, IRVarRefExpr):
            if source.scope == "state":
                if source.name in reducer_states or collection.name in model_aliases.values():
                    resolved_t = _resolve_field_path_type(states[source.name].value_type, source.field_path, schemas)
                    if resolved_t is None or resolved_t != collection.source_type:
                        fail(f"collection source '{source.name}' has an incompatible state type", location)
                else:
                    if source.name not in states or not collection.exclusively_owned:
                        fail(f"collection '{source.name}' must be freshly initialized and exclusively owned", location)
                    if states[source.name].value_type != collection.source_type:
                        fail(f"collection source '{source.name}' has an incompatible state type", location)
            if source.scope == "derived" and known.get(source.name) != collection.source_type:
                fail(f"collection '{source.name}' must be a materialized list of type '{collection.source_type}'", location)

        for stage in collection.stages:
            value_type = stage.output_type
            payload = value_type.element_type if value_type.kind in ("list", "nullable") else value_type
            reject_int64_boundary(stage.input_type, f"collection '{collection.name}' input", location)
            reject_int64_boundary(payload, f"collection '{collection.name}' output", location)
            if not supported(stage.input_type) or not supported(payload):
                fail("Rust collections require dense bool, int, float, string, or supported structured values", location)
        if frontend_numeric:
            for ref in walk((collection.stages, collection.dependencies)):
                if isinstance(ref, IRVarRefExpr) and ref.scope == "derived" and ref.name in derived_by_name:
                    host_derived(derived_by_name[ref.name])
        reads, read_paths = collect_reads_in((source, collection.stages), location, allow_source=source)
        if collection.dependencies is not None:
            deps: set[tuple[str, str]] = set()
            dep_paths: set[tuple[str, tuple[str, ...]]] = set()
            for dependency in collection.dependencies:
                if isinstance(dependency, IRLiteralExpr) and dependency.value_type.kind in active_scalars:
                    continue
                if isinstance(dependency, IRVarRefExpr):
                    if dependency.scope == "state" and dependency.name in states:
                        if dependency.name in reducer_states:
                            deps.add((dependency.scope, dependency.name))
                            if dependency.field_path and states[dependency.name].value_type.kind == "struct":
                                st_t = states[dependency.name].value_type
                                valid_f = st_t.struct_name in schemas and any(
                                    f.name == dependency.field_path[0] for f in schemas[st_t.struct_name].fields
                                )
                                if valid_f:
                                    dep_paths.add((dependency.name, dependency.field_path))
                                    tracked_fields[dependency.name].add(dependency.field_path[:1])
                                else:
                                    dep_paths.add((dependency.name, ()))
                            else:
                                dep_paths.add((dependency.name, ()))
                            continue
                        if not dependency.field_path:
                            if states[dependency.name].value_type.kind in active_scalars:
                                criteria.add(dependency.name)
                            elif dependency.name not in sources:
                                fail("collection useMemo cannot depend on an unrelated collection", location)
                            deps.add((dependency.scope, dependency.name))
                            dep_paths.add((dependency.name, ()))
                            continue
                    if not dependency.field_path and dependency.scope == "derived" and dependency.name in known:
                        deps.add((dependency.scope, dependency.name))
                        continue
                fail("collection useMemo dependencies must be source collections, earlier results, or scalar or reducer state or literals", location)
            missing_names = set()
            for scope, name in reads:
                if scope == "derived":
                    if (scope, name) not in deps:
                        missing_names.add(name)
                elif scope == "state":
                    needed_for_state = [p for n, p in read_paths if n == name]
                    if not needed_for_state:
                        if (scope, name) not in deps:
                            missing_names.add(name)
                    else:
                        covered = [p for n, p in dep_paths if n == name]
                        for rp in needed_for_state:
                            if not any(rp[:len(cp)] == cp for cp in covered):
                                missing_names.add(".".join([name, *rp]) if rp else name)
            if missing_names:
                fail("collection useMemo dependency array omits " + ", ".join(sorted(missing_names)), location)
            reads.update(deps)
            read_paths.update(dep_paths)
        dependencies[collection.name] = CollectionDependencies(
            tuple(name for name in states if ("state", name) in reads),
            tuple(name for name in known if ("derived", name) in reads),
            tuple(sorted(read_paths)),
        )

    for d in ir.derived:
        if d.value_type.kind in _DICTIONARIES:
            host_derived(d)
            continue
        reject_int64_boundary(d.value_type, f"derived value '{d.name}'")
        if _needs_rust_eval(d.expression, fn_map, set(known), set(), int64_states,
                           numeric if frontend_numeric else None):
            host_derived(d)

    for eff in hosted_effects:
        for item in walk((eff.dependencies, eff.setup, eff.cleanup)):
            if (isinstance(item, IRVarRefExpr) and item.scope == "derived"
                    and item.name in derived_by_name and item.name not in hosted_derived_names):
                host_derived(derived_by_name[item.name])

    if frontend_numeric:
        hosted_changed = True
        while hosted_changed:
            hosted_changed = False
            rust_written = sources | criteria | domain_states
            to_host: set[str] = set()
            for node in walk(ir.root):
                if not isinstance(node, (IRNode, IRComponentInstance)):
                    continue
                handlers = node.events if isinstance(node, IRNode) else node.event_handlers
                for raw_handler in handlers.values():
                    actions = raw_handler.actions if isinstance(raw_handler, IRCallbackHandler) else raw_handler
                    if state_writes(actions) & rust_written or has_numeric(actions):
                        for item in walk(actions):
                            if (isinstance(item, IRVarRefExpr) and item.scope == "derived"
                                    and item.name in derived_by_name and item.name not in hosted_derived_names):
                                to_host.add(item.name)
            for d in ir.derived:
                if d.name not in hosted_derived_names and (
                    d.name in to_host
                    or _needs_rust_eval(d.expression, fn_map, set(known), set(), int64_states, numeric)
                ):
                    host_derived(d)
                    hosted_changed = True

    by_name = {c.name: c for c in collections}
    scheduled = {**dependencies, **{d.name: d.dependencies for d in hosted_derived}}
    evaluation_order = []
    visiting = []
    visited = set()

    def visit(name):
        if name in visited:
            return
        if name in visiting:
            trail = visiting[visiting.index(name):] + [name]
            fail("circular collection dependency: " + " -> ".join(trail), by_name[name].span if name in by_name else span)
        visiting.append(name)
        for upstream in scheduled[name].derived:
            visit(upstream)
        visiting.pop()
        visited.add(name)
        evaluation_order.append(name)

    for name in scheduled:
        visit(name)
    ordered = [by_name[name] for name in evaluation_order if name in by_name]

    owned = sources | criteria | domain_states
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
    # Source-visible state unrelated to the collection or reducer stays in Slint.
    component_callbacks = {
        (comp.name, cb.name): cb.param_types
        for comp in ir.components for cb in comp.callbacks
    }
    events: list[EventPort] = []
    event_nodes: list[tuple[dict, str, EventPort, bool]] = []
    hosted_scratch = set()
    coordinated_state: set[str] = set()
    lifecycle_state = {
        ref.name for ref in walk((lifecycle, change_sources))
        if isinstance(ref, IRVarRefExpr) and ref.scope == "state"
    } | state_writes(lifecycle)

    def _infer_iterable_elem_type(iterable: IRExpr, loop_env: dict[str, tuple[IRType, bool]]) -> tuple[IRType, bool] | None:
        if isinstance(iterable, IRVarRefExpr):
            if iterable.scope == "state" and iterable.name in states:
                t = _resolve_field_path_type(states[iterable.name].value_type, iterable.field_path, schemas)
                if t is not None and t.kind == "list":
                    return t.element_type, iterable.name in owned
            if iterable.scope == "derived" and iterable.name in known:
                t = _resolve_field_path_type(known[iterable.name], iterable.field_path, schemas)
                if t is not None and t.kind == "list":
                    return t.element_type, True
            if iterable.scope == "derived" and iterable.name in derived_by_name:
                t = _resolve_field_path_type(derived_by_name[iterable.name].value_type, iterable.field_path, schemas)
                if t is not None and t.kind == "list":
                    return t.element_type, reads_hosted(derived_by_name[iterable.name].expression, set())
            if iterable.scope == "loop_item" and iterable.name in loop_env:
                base_t, is_rust = loop_env[iterable.name]
                t = _resolve_field_path_type(base_t, iterable.field_path, schemas)
                if t is not None and t.kind == "list":
                    return t.element_type, is_rust
        return None

    def _expr_reads_hosted_float(
        expr: Any,
        loop_env: dict[str, tuple[IRType, bool]],
        tainted_slint_states: frozenset[str] = frozenset(),
        seen: frozenset[str] = frozenset(),
    ) -> bool:
        def _visit(node: Any, field_suffix: tuple[str, ...] = ()) -> bool:
            if isinstance(node, IRFieldAccessExpr):
                return _visit(node.target, (node.field, *field_suffix))
            if isinstance(node, IRVarRefExpr):
                full_path = (*node.field_path, *field_suffix)
                if node.scope == "state" and (node.name in owned or node.name in tainted_slint_states):
                    t = _resolve_field_path_type(states[node.name].value_type, full_path, schemas)
                    return t is not None and contains_float(t)
                if node.scope == "derived" and node.name in known:
                    t = _resolve_field_path_type(known[node.name], full_path, schemas)
                    return t is not None and contains_float(t)
                if node.scope == "derived" and node.name in derived_by_name and node.name not in seen:
                    d_decl = derived_by_name[node.name]
                    t = _resolve_field_path_type(d_decl.value_type, full_path, schemas)
                    if t is not None and contains_float(t):
                        return _expr_reads_hosted_float(d_decl.expression, {}, tainted_slint_states, seen | {node.name})
                    return False
                if node.scope == "loop_item" and node.name in loop_env:
                    base_t, is_rust = loop_env[node.name]
                    if is_rust:
                        t = _resolve_field_path_type(base_t, full_path, schemas)
                        return t is not None and contains_float(t)
                    return False
                if node.scope == "const" and node.name in const_by_name and node.name not in seen:
                    return _expr_reads_hosted_float(const_by_name[node.name].value, {}, tainted_slint_states, seen | {node.name})
                return False
            if isinstance(node, dict):
                return any(_visit(ch) for ch in node.values())
            if isinstance(node, (list, tuple)):
                return any(_visit(ch) for ch in node)
            if is_dataclass(node) and not isinstance(node, (IRType, Diagnostic, SourceSpan)):
                return any(_visit(getattr(node, f.name)) for f in fields(node))
            return False

        return _visit(expr)

    # Fixed-point taint pass for Slint-owned float states assigned from Rust f64 projections.
    tainted_slint_states: set[str] = set()
    _taint_changed = True
    while _taint_changed:
        _taint_changed = False
        frozen_taint = frozenset(tainted_slint_states)
        for st in ir.state:
            if st.name not in owned and st.name not in tainted_slint_states and contains_float(st.value_type):
                if _expr_reads_hosted_float(st.initial_value, {}, frozen_taint):
                    tainted_slint_states.add(st.name)
                    _taint_changed = True

        def _scan_slint_writes(node: Any, loop_env: dict[str, tuple[IRType, bool]]) -> None:
            nonlocal _taint_changed
            if isinstance(node, IRRepeatNode):
                info = _infer_iterable_elem_type(node.iterable, loop_env)
                inner_env = dict(loop_env)
                if info is not None:
                    inner_env[node.item_name] = info
                if node.index_name:
                    inner_env[node.index_name] = (IRType.int(), False)
                _scan_slint_writes(node.template, inner_env)
                return
            if isinstance(node, (IRNode, IRComponentInstance)):
                handlers = node.events if isinstance(node, IRNode) else node.event_handlers
                for raw_handler in handlers.values():
                    actions = raw_handler.actions if isinstance(raw_handler, IRCallbackHandler) else raw_handler
                    if state_writes(actions) & owned:
                        continue
                    for act in walk(actions):
                        if isinstance(act, IRSetStateAction):
                            target_nm = act.state_name
                        elif isinstance(act, IRSetFieldAction):
                            target_nm = _target_state(act.target)
                        else:
                            continue
                        if (
                            target_nm is not None
                            and target_nm in states
                            and target_nm not in owned
                            and target_nm not in tainted_slint_states
                            and contains_float(states[target_nm].value_type)
                            and _expr_reads_hosted_float(act.value, loop_env, frozenset(tainted_slint_states))
                        ):
                            tainted_slint_states.add(target_nm)
                            _taint_changed = True
            if isinstance(node, dict):
                for ch in node.values():
                    _scan_slint_writes(ch, loop_env)
            elif isinstance(node, (list, tuple)):
                for ch in node:
                    _scan_slint_writes(ch, loop_env)
            elif is_dataclass(node) and not isinstance(node, (IRType, Diagnostic, SourceSpan)):
                for f in fields(node):
                    _scan_slint_writes(getattr(node, f.name), loop_env)

        _scan_slint_writes(ir.root, {})
    tainted_slint_frozen = frozenset(tainted_slint_states)

    def _collect_event_sites(node: Any, loop_env: dict[str, tuple[IRType, bool]], row_env):
        if isinstance(node, IRRepeatNode):
            info = _infer_iterable_elem_type(node.iterable, loop_env)
            inner_env = dict(loop_env)
            if info is not None:
                inner_env[node.item_name] = info
            if node.index_name:
                inner_env[node.index_name] = (IRType.int(), False)
            inner_rows = {k: v for k, v in row_env.items() if k not in (node.item_name, node.index_name)}
            if (isinstance(node.iterable, IRVarRefExpr) and node.iterable.scope == "derived"
                    and node.iterable.name in wrapped_models):
                row = (node.iterable.name, node.item_name, node.index_name)
                inner_rows[node.item_name] = row
                inner_rows[node.index_name] = row
            _collect_event_sites(node.template, inner_env, inner_rows)
            return
        if isinstance(node, (IRNode, IRComponentInstance)):
            handlers = node.events if isinstance(node, IRNode) else node.event_handlers
            location = node.source_span if isinstance(node, IRNode) else None
            for event, raw_handler in handlers.items():
                is_cb_handler = isinstance(raw_handler, IRCallbackHandler)
                actions = raw_handler.actions if is_cb_handler else raw_handler
                writes = state_writes(actions)
                if not writes & owned:
                    if has_numeric(actions) or any(
                        isinstance(ref, IRVarRefExpr) and ref.scope in ("loop_item", "loop_index")
                        and ref.name in row_env for ref in walk(actions)
                    ):
                        fail("floating-point action requires Rust-owned state", location)
                    continue
                scratch = {name for name in writes - owned if name in states and states[name].visibility == "private"}
                independent = writes - owned - scratch
                ui_updates = {}
                if independent:
                    # Slint keeps these values in its snapshot. Rust carries only a
                    # terminal patch, so reentrant events publish it at commit.
                    end, ui_updates = terminal_ui_writes(actions, independent, lifecycle_state, owned | scratch) if frontend_numeric else (
                        len(actions), {},
                    )
                    if set(ui_updates) != independent or state_writes(actions[:end]) & independent:
                        fail("one handler cannot mix Rust state writes and independent Slint state writes "
                             "except for terminal scalar UI updates with no lifecycle observer", location)
                    coordinated_state.update(ui_updates)
                    actions = actions[:end]
                hosted_scratch.update(scratch)
                if isinstance(node, IRNode) and event not in {"click", "input", "change", "submit"}:
                    fail(f"Rust transaction from '{event}' needs a supported native event signature", location)
                arguments: dict[tuple[str, str, tuple[str, ...]], tuple[IRVarRefExpr, IRType, IRExpr]] = {}
                ref_rewrites: dict[tuple[str, str, tuple[str, ...]], IRExpr] = {}
                captures: dict[tuple[str, str, str], RowCapture] = {}

                def capture_row(row):
                    if row not in captures:
                        collection, item_name, index_name = row
                        index_key = ("loop_index", index_name, ())
                        index = IRVarRefExpr("event", f"cap_index_{len(arguments)}")
                        revision = IRVarRefExpr("event", f"cap_revision_{len(arguments)}")
                        arguments[index_key] = (index, IRType.int(), IRVarRefExpr("loop_index", index_name))
                        arguments["row_revision", item_name, ()] = (
                            revision, IRType.int(), IRVarRefExpr("loop_item", item_name, ("#w2s-revision",)),
                        )
                        ref_rewrites[index_key] = index
                        local = IRVarRefExpr("local", f"captured_row_{len(captures)}")
                        ref_rewrites["loop_item", item_name, ()] = local
                        captures[row] = RowCapture(local.name, collection, index.name, revision.name)
                cb_param_types = (
                    component_callbacks.get((node.component_name, event), [])
                    if isinstance(node, IRComponentInstance) else []
                )
                cb_param_map = (
                    {nm: cb_param_types[i] for i, nm in enumerate(raw_handler.params) if i < len(cb_param_types)}
                    if is_cb_handler else {}
                )
                for item in walk((actions, ui_updates)):
                    if isinstance(item, IREmitCallbackAction):
                        fail("a Rust transaction cannot interleave an external callback with state updates", location)
                    if not isinstance(item, IRVarRefExpr):
                        continue
                    if item.scope == "state" and item.name not in owned | scratch:
                        if item.name not in states:
                            fail(f"Rust transaction reads unresolved state '{item.name}'", location)
                        if not supported(states[item.name].value_type):
                            fail(f"Rust transaction reads independent Slint state '{item.name}'", location)
                        if item.name in tainted_slint_frozen and contains_float(states[item.name].value_type):
                            fail(
                                f"Rust transaction cannot read Slint state '{item.name}' tainted by a lossy f32 projection of Rust f64 state",
                                location,
                            )
                        key = ("state", item.name, ())
                        if key not in arguments:
                            cap_name = f"cap_state_{len(arguments)}"
                            cap_ref = IRVarRefExpr("event", cap_name)
                            arguments[key] = (cap_ref, states[item.name].value_type, IRVarRefExpr("state", item.name))
                            ref_rewrites[key] = cap_ref
                        continue
                    if item.scope in ("loop_item", "loop_index") and item.name in row_env:
                        capture_row(row_env[item.name])
                        continue
                    if item.scope == "loop_item":
                        entry = loop_env.get(item.name)
                        if entry is None:
                            fail(f"Rust transaction cannot capture loop_item value '{item.name}'", location)
                        elem_t, is_rust_backed = entry
                        field_t = _resolve_field_path_type(elem_t, item.field_path, schemas) if item.field_path else elem_t
                        if field_t is None or not supported(field_t):
                            fail(f"Rust transaction cannot capture loop_item value '{item.name}'", location)
                        if is_rust_backed and contains_float(field_t):
                            fail(
                                f"Rust transaction cannot capture lossy Slint f32 projection of loop item '{item.name}' into authoritative Rust f64 state; pass an identifier or index instead",
                                location,
                            )
                        key = ("loop_item", item.name, item.field_path)
                        if key not in arguments:
                            cap_name = f"cap_item_{len(arguments)}"
                            cap_ref = IRVarRefExpr("event", cap_name)
                            arguments[key] = (cap_ref, field_t, item)
                            ref_rewrites[key] = cap_ref
                        continue
                    if item.scope == "loop_index":
                        key = ("loop_index", item.name, ())
                        if key not in arguments:
                            cap_name = f"cap_index_{len(arguments)}"
                            cap_ref = IRVarRefExpr("event", cap_name)
                            arguments[key] = (cap_ref, IRType.int(), item)
                            ref_rewrites[key] = cap_ref
                        continue
                    if frontend_numeric and item.scope == "derived" and (
                        item.name in hosted_derived_names or item.name in known and known[item.name].kind != "list"
                    ):
                        continue
                    if item.scope in {"derived", "prop"}:
                        fail(f"Rust transaction cannot capture {item.scope} value '{item.name}'", location)
                    if item.scope == "event":
                        if isinstance(node, IRNode):
                            signatures = {
                                "input": {"value": IRType.string()},
                                "change": {"checked": IRType.bool()},
                                "click": {},
                                "submit": {"value": IRType.string()},
                            }
                            if item.name not in signatures[event] or item.field_path:
                                fail(f"unsupported native event parameter '{item.name}'", location)
                            ev_t = signatures[event][item.name]
                            key = ("event", item.name, ())
                            arguments[key] = (item, ev_t, item)
                        else:
                            ev_t = cb_param_map.get(item.name)
                            if ev_t is not None:
                                reject_int64_boundary(ev_t, f"component '{node.component_name}' callback '{event}' parameter '{item.name}'", location)
                            if ev_t is None or not supported(ev_t):
                                fail(f"unsupported callback event parameter '{item.name}'", location)
                            if frontend_numeric and contains_float(ev_t):
                                fail(
                                    f"Rust transaction cannot receive Slint f32 callback parameter '{item.name}' "
                                    f"from component '{node.component_name}'; pass a lossless integer, "
                                    "string, or identifier instead",
                                    location,
                                )
                            if contains_float(ev_t) and any(_expr_reads_hosted_float(v, loop_env, tainted_slint_frozen) for v in node.prop_bindings.values()):
                                fail(
                                    f"Rust transaction cannot receive lossy Slint f32 callback parameter '{item.name}' from component '{node.component_name}' fed by Rust f64 state",
                                    location,
                                )
                            key = ("event", item.name, ())
                            if key not in arguments:
                                base_ref = IRVarRefExpr("event", item.name)
                                arguments[key] = (base_ref, ev_t, base_ref)
                rewritten_actions = _replace_refs(actions, ref_rewrites) if ref_rewrites else actions
                port = EventPort(
                    f"w2s-dispatch-{len(events) + 1}",
                    [(ref, t) for ref, t, _ in arguments.values()],
                    rewritten_actions,
                    location,
                    call_args=[orig for _, _, orig in arguments.values()],
                    rows=tuple(captures.values()),
                    ui_updates=_replace_refs(ui_updates, ref_rewrites) if ref_rewrites else ui_updates,
                )
                events.append(port)
                event_nodes.append((handlers, event, port, is_cb_handler))
        if isinstance(node, dict):
            for child in node.values():
                _collect_event_sites(child, loop_env, row_env)
        elif isinstance(node, (list, tuple)):
            for child in node:
                _collect_event_sites(child, loop_env, row_env)
        elif is_dataclass(node) and not isinstance(node, (IRType, Diagnostic, SourceSpan)):
            for f in fields(node):
                _collect_event_sites(getattr(node, f.name), loop_env, row_env)

    def carries_presence(t, seen=frozenset()):
        if t.element_type is not None:
            return carries_presence(t.element_type, seen)
        if t.kind == "struct" and t.struct_name in schemas and t.struct_name not in seen:
            return any(
                f.field_type.optional_property or carries_presence(f.field_type, seen | {t.struct_name})
                for f in schemas[t.struct_name].fields
            )
        return False

    _collect_event_sites(ir.root, {}, {})
    for event in events:
        if any(carries_presence(t) for _, t in event.arguments):
            fail("a Slint callback argument cannot carry JavaScript own-property presence", event.span)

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
    published_states = [
        s for s in ir.state
        if (s.name in criteria or s.name in domain_states) and s.name not in sources and not contains_rust_only(s.value_type)
    ]
    scalar_fields = {s.name: f"value-{i}" for i, s in enumerate(published_states)}
    collection_fields = {}
    model_index = scan_index = 0
    output_fields = []
    model_rows = {}
    for collection in collections:
        if collection.value_type.kind == "list":
            model_index += 1
            suffix = "" if model_index == 1 else f"-{model_index}"
            fields_for_result = CollectionFields("rows" + suffix, "count" + suffix, "empty" + suffix)
            projected = collection.value_type
            if collection.name in wrapped_models:
                row = IRStruct(fresh("W2sProjectedRow"), [
                    IRStructField("payload", projected.element_type),
                    IRStructField("revision", IRType.int()),
                ])
                model_rows[collection.name] = row
                projected = IRType.list_of(IRType.struct_ref(row.name))
            output_fields.extend((
                IRStructField(fields_for_result.value, projected),
                IRStructField(fields_for_result.count, IRType.int()),
                IRStructField(fields_for_result.empty, IRType.bool()),
            ))
        else:
            scan_index += 1
            fields_for_result = CollectionFields(f"scan-{scan_index}")
            output_fields.append(IRStructField(fields_for_result.value, collection.value_type))
        collection_fields[collection.name] = fields_for_result
    derived_fields: dict[str, str] = {}
    for item in hosted_derived:
        if item.value_type.kind in _DICTIONARIES:
            continue
        field_name = f"derived-{len(derived_fields) + 1}"
        derived_fields[item.name] = field_name
        output_fields.append(IRStructField(field_name, item.value_type))
    coordinated_fields = {name: f"ui-value-{i}" for i, name in enumerate(n for n in states if n in coordinated_state)}
    snapshot = IRStruct(snapshot_name, [
        IRStructField("ready", IRType.bool()), *output_fields,
        *(IRStructField(field, states[name].value_type) for name, field in scalar_fields.items()),
        *(IRStructField(field, states[name].value_type) for name, field in coordinated_fields.items()),
    ])
    ready = IRLiteralExpr(False, IRType.bool())
    snapshot_ref = IRVarRefExpr("prop", snapshot_property)
    replacements: dict[int, Any] = {}
    for handlers, event, port, is_cb_handler in event_nodes:
        port.name = fresh(port.name)
        emit_args = port.call_args if port.call_args is not None else [arg for arg, _ in port.arguments]
        guarded = [
            IRIfAction(IRFieldAccessExpr(snapshot_ref, "ready"), [
                IREmitCallbackAction(port.name, emit_args),
            ])
        ]
        if is_cb_handler:
            orig_cb = handlers[event]
            replacements[id(orig_cb)] = IRCallbackHandler(params=list(orig_cb.params), actions=guarded)
        else:
            replacements[id(handlers[event])] = guarded

    def counted_model(value):
        if isinstance(value, IRCallExpr) and value.callee == "len" and len(value.args) == 1:
            ref = value.args[0]
            if isinstance(ref, IRVarRefExpr) and ref.scope == "derived" and not ref.field_path:
                output = collection_fields.get(ref.name)
                if output is not None and output.count is not None:
                    return output
        return None

    def rewrite(value: Any, wrapped=frozenset()):
        if isinstance(value, IRCallbackHandler) and id(value) in replacements:
            return rewrite(replacements[id(value)], wrapped)
        if isinstance(value, IRRepeatNode):
            iterable = value.iterable
            if not (isinstance(iterable, IRVarRefExpr) and iterable.scope == "derived"
                    and not iterable.field_path and iterable.name in collection_fields
                    and known[iterable.name].kind == "list"):
                iterable = rewrite(iterable, wrapped)
            row_scope = wrapped - {value.item_name}
            if isinstance(iterable, IRVarRefExpr) and iterable.scope == "derived" and iterable.name in model_rows:
                row_scope |= {value.item_name}
            return replace(
                value, iterable=iterable, template=rewrite(value.template, row_scope),
                key_expr=rewrite(value.key_expr, row_scope), filter_condition=rewrite(value.filter_condition, row_scope),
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
            if value.scope == "loop_item" and value.name in wrapped:
                path = ("revision",) if value.field_path == ("#w2s-revision",) else ("payload", *value.field_path)
                return IRVarRefExpr(value.scope, value.name, path)
            if value.scope == "state":
                projection = scalar_fields.get(value.name) or coordinated_fields.get(value.name)
                if projection is not None:
                    return IRVarRefExpr("prop", snapshot_property, (projection, *value.field_path))
            if value.scope == "state" and value.name in int64_states:
                fail(f"internal int64 state '{value.name}' cannot be exposed directly to Slint; convert explicitly in Rust")
            if value.scope == "const" and value.name in int64_consts:
                fail(f"internal int64 constant '{value.name}' cannot be exposed directly to Slint; convert explicitly in Rust")
            if value.scope == "state" and value.name in sources | hosted_scratch:
                fail(f"Rust state '{value.name}' escapes its owning transaction or projection")
            if value.scope == "derived" and value.name in hosted_derived_names and known[value.name].kind in _DICTIONARIES:
                fail("a Rust-owned dictionary requires a typed lookup projection before crossing into Slint")
            if value.scope == "derived" and value.name in collection_fields and known[value.name].kind == "list":
                fail("materialized collection may only feed a repeater, its length, or another collection operation")
            return value
        if isinstance(value, list):
            if id(value) in replacements:
                return rewrite(replacements[id(value)], wrapped)
            return [rewrite(item, wrapped) for item in value]
        if isinstance(value, IRSetStateAction) and value.state_name in coordinated_fields:
            return IRSetFieldAction(IRVarRefExpr("prop", snapshot_property, (coordinated_fields[value.state_name],)),
                                    rewrite(value.value, wrapped))
        if isinstance(value, (IRSetStateAction, IRSetFieldAction, IRCollectionMutateAction)):
            if state_writes(value) & (owned | hosted_scratch):
                fail("Rust-owned state is written outside its owning transaction")
        if isinstance(value, dict):
            return {key: rewrite(item, wrapped) for key, item in value.items()}
        if is_dataclass(value) and not isinstance(value, IRType):
            return replace(value, **{f.name: rewrite(getattr(value, f.name), wrapped) for f in fields(value)})
        return value

    hosted = owned | hosted_scratch
    props = rewrite(ir.props)
    state = rewrite([s for s in ir.state if s.name not in hosted | coordinated_state])
    derived = rewrite([d for d in ir.derived if d.name not in hosted_derived_names])
    root = rewrite(ir.root)
    # Drop pure functions reachable only from Rust. The original declarations stay in
    # the semantic document and are emitted by the Rust generator when needed.
    functions = rewrite(reachable_functions(ir.functions, (props, state, derived, root, lifecycle)))
    for fn in functions:
        for _, pt in fn.params:
            reject_int64_boundary(pt, f"Slint function '{fn.name}' parameter")
        reject_int64_boundary(fn.return_type, f"Slint function '{fn.name}' return")
    slint_structs = [s for s in ir.structs if not contains_rust_only(IRType.struct_ref(s.name))]
    slint_constants = [c for c in ir.constants if c.name not in int64_consts and not has_numeric(c.value) and not has_env_or_rust_builtin(c.value)]
    if frontend_numeric:
        for component in ir.components:
            scope_types = {
                **{("state", d.name): d.value_type for d in component.state},
                **{("derived", d.name): d.value_type for d in component.derived},
                **{("const", d.name): d.value_type for d in component.constants},
                **{("prop", d.name): d.value_type for d in component.props},
            }
            if any(contains_float(t) for t in scope_types.values()) or has_numeric(
                (component.root, component.state, component.derived, component.functions, component.constants)
            ):
                fail(f"floating-point logic inside component '{component.name}' requires a root Rust computation")
        if has_numeric((props, state, derived, functions, lifecycle)):
            fail("floating-point logic cannot execute on a Slint f32 projection")
    slint = replace(
        ir, root=root, state=state, functions=functions, collection_derivations=[], reducers=[], hosted_effects=[],
        structs=[*slint_structs, *model_rows.values(), snapshot],
        constants=slint_constants,
        props=[*props, IRPropDecl(snapshot_property, IRType.struct_ref(snapshot_name),
                                 IRStructLiteralExpr(snapshot_name, {
                                     "ready": ready,
                                     **{field: states[name].initial_value for name, field in coordinated_fields.items()},
                                     **{f.empty: IRLiteralExpr(True, IRType.bool())
                                        for f in collection_fields.values() if f.empty is not None},
                                 }), visibility="in-out" if coordinated_fields else "in")],
        derived=[
            *derived,
            *(IRDerivedDecl(name, states[name].value_type, IRFieldAccessExpr(snapshot_ref, field), visibility="out")
              for name, field in coordinated_fields.items()),
            *(IRDerivedDecl(name, IRType.list_of(IRType.struct_ref(model_rows[name].name)) if name in model_rows else known[name],
                            IRFieldAccessExpr(snapshot_ref, f.value))
              for name, f in collection_fields.items()),
            *(IRDerivedDecl(d.name, d.value_type, IRFieldAccessExpr(snapshot_ref, derived_fields[d.name]))
              for d in hosted_derived if d.name in derived_fields),
        ],
        callbacks=[
            *ir.callbacks, IRCallbackDecl(attachment_callback, [], IRType.bool()),
            *(IRCallbackDecl(e.name, [t for _, t in e.arguments]) for e in events),
        ],
    )
    hosted_state = [s for s in ir.state if s.name in hosted]
    capabilities = analyze_capabilities(
        ir, slint, hosted_state, reducers, ordered, hosted_derived, events,
        walk, state_writes, fail, hosted_effects=hosted_effects,
    )
    if coordinated_fields and (capabilities.uses_environment or hosted_effects):
        fail("coordinated Slint state writes require a transaction without hosted lifecycle or environment hooks")
    if capabilities.uses_environment:
        slint_constants = [
            c for c in slint.constants
            if not any(CAPABILITY_SPECS[cap].ambient for cap in capabilities.constants.get(c.name, ()))
        ]
        if len(slint_constants) != len(slint.constants):
            slint = replace(slint, constants=slint_constants)
    return TargetPlan(
        ir, slint, ordered, sources, collection_fields, dependencies,
        {name: "rust" if name in hosted else "slint" for name in states},
        hosted_state, snapshot, snapshot_property, attachment_callback,
        scalar_fields, events, reducers=reducers, hosted_effects=hosted_effects, hosted_derived=hosted_derived,
        derived_fields=derived_fields,
        tracked_state_fields={k: tuple(sorted(v)) for k, v in tracked_fields.items() if v},
        capabilities=capabilities, model_rows=model_rows, evaluation_order=tuple(evaluation_order),
        ui_fields=coordinated_fields,
        float_collections=frozenset(float_collections),
        model_state_projections=frozenset(
            state.name for state in published_states
            if frontend_numeric and contains_float(state.value_type) and contains_kind(state.value_type, "list")
        ),
    )
