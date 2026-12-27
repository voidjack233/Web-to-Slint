"""Static capability tracking and purity boundary enforcement."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Callable

from .ir import (
    IRCallExpr,
    IRCollectionDerivation,
    IRDocument,
    IRReducerDecl,
    IRStateDecl,
    IRVarRefExpr,
    SourceSpan,
)


class CapabilityOrigin(str, Enum):
    """Distinguishes ECMAScript language capabilities from browser APIs."""

    ECMASCRIPT = "ecmascript"
    BROWSER = "browser"


class Capability(str, Enum):
    """Capabilities recognized by the dual-target Slint + Rust compiler."""

    CLOCK = "clock"
    RANDOM = "random"
    JSON = "json"
    STORAGE_READ = "storage.read"
    STORAGE_WRITE = "storage.write"


@dataclass(frozen=True)
class CapabilitySpec:
    origin: CapabilityOrigin
    ambient: bool
    allowed_in_init: bool
    allowed_in_transaction: bool
    allowed_in_derived: bool
    post_commit_only: bool
    rust_dependencies: tuple[str, ...] = ()


CAPABILITY_SPECS: dict[Capability, CapabilitySpec] = {
    Capability.CLOCK: CapabilitySpec(
        origin=CapabilityOrigin.ECMASCRIPT,
        ambient=True,
        allowed_in_init=True,
        allowed_in_transaction=True,
        allowed_in_derived=False,
        post_commit_only=False,
    ),
    Capability.RANDOM: CapabilitySpec(
        origin=CapabilityOrigin.ECMASCRIPT,
        ambient=True,
        allowed_in_init=True,
        allowed_in_transaction=True,
        allowed_in_derived=False,
        post_commit_only=False,
    ),
    Capability.JSON: CapabilitySpec(
        origin=CapabilityOrigin.ECMASCRIPT,
        ambient=False,
        allowed_in_init=True,
        allowed_in_transaction=True,
        allowed_in_derived=True,
        post_commit_only=False,
        rust_dependencies=("serde", "serde_json"),
    ),
    Capability.STORAGE_READ: CapabilitySpec(
        origin=CapabilityOrigin.BROWSER,
        ambient=True,
        allowed_in_init=True,
        allowed_in_transaction=True,
        allowed_in_derived=False,
        post_commit_only=False,
    ),
    Capability.STORAGE_WRITE: CapabilitySpec(
        origin=CapabilityOrigin.BROWSER,
        ambient=True,
        allowed_in_init=False,
        allowed_in_transaction=False,
        allowed_in_derived=False,
        post_commit_only=True,
    ),
}


BUILTIN_CAPABILITIES: dict[str, frozenset[Capability]] = {
    "env.clock.now_ms_text": frozenset({Capability.CLOCK}),
    "env.random.next_token": frozenset({Capability.RANDOM}),
    "env.random.next_bounded": frozenset({Capability.RANDOM}),
    "env.storage.get": frozenset({Capability.STORAGE_READ}),
    "env.storage.set": frozenset({Capability.STORAGE_WRITE}),
    "env.storage.remove": frozenset({Capability.STORAGE_WRITE}),
    "env.storage.clear": frozenset({Capability.STORAGE_WRITE}),
    "env.json.stringify": frozenset({Capability.JSON}),
    "env.json.parse": frozenset({Capability.JSON}),
}


@dataclass(frozen=True)
class CapabilityAnalysis:
    """Transitive capability summary attached to a TargetPlan."""

    functions: dict[str, frozenset[Capability]] = None  # type: ignore[assignment]
    constants: dict[str, frozenset[Capability]] = None  # type: ignore[assignment]
    initializers: dict[str, frozenset[Capability]] = None  # type: ignore[assignment]
    reducers: dict[str, frozenset[Capability]] = None  # type: ignore[assignment]
    events: tuple[frozenset[Capability], ...] = ()
    collections: dict[str, frozenset[Capability]] = None  # type: ignore[assignment]
    hosted_derived: dict[str, frozenset[Capability]] = None  # type: ignore[assignment]
    slint_derived: dict[str, frozenset[Capability]] = None  # type: ignore[assignment]
    required: frozenset[Capability] = frozenset()
    rust_dependencies: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.functions is None:
            object.__setattr__(self, "functions", {})
        if self.constants is None:
            object.__setattr__(self, "constants", {})
        if self.initializers is None:
            object.__setattr__(self, "initializers", {})
        if self.reducers is None:
            object.__setattr__(self, "reducers", {})
        if self.collections is None:
            object.__setattr__(self, "collections", {})
        if self.hosted_derived is None:
            object.__setattr__(self, "hosted_derived", {})
        if self.slint_derived is None:
            object.__setattr__(self, "slint_derived", {})

    @property
    def uses_environment(self) -> bool:
        return any(CAPABILITY_SPECS[c].ambient for c in self.required)

    @property
    def init_uses_env(self) -> bool:
        return any(
            CAPABILITY_SPECS[c].ambient
            for caps in self.initializers.values()
            for c in caps
        )

    def function_uses_env(self, name: str) -> bool:
        return any(CAPABILITY_SPECS[c].ambient for c in self.functions.get(name, ()))

    def event_uses_env(self, index: int) -> bool:
        if index < 0 or index >= len(self.events):
            return False
        return any(CAPABILITY_SPECS[c].ambient for c in self.events[index])

    def manifest_entries(self) -> list[dict[str, str]]:
        return [
            {"name": cap.value, "origin": CAPABILITY_SPECS[cap].origin.value}
            for cap in sorted(self.required, key=lambda c: c.value)
        ]


def _format_cap(cap: Capability) -> str:
    return f"'{cap.value}' ({CAPABILITY_SPECS[cap].origin.value})"


def analyze_capabilities(
    semantic: IRDocument,
    slint_doc: IRDocument,
    hosted_state: list[IRStateDecl],
    reducers: list[IRReducerDecl],
    collections: list[IRCollectionDerivation],
    hosted_derived: list,
    events: list,
    walk_fn: Callable,
    state_writes_fn: Callable,
    fail_fn: Callable[[str, SourceSpan | None], None],
) -> CapabilityAnalysis:
    """Compute transitive capability sets and enforce purity boundaries."""
    fn_map = {fn.name: fn for fn in semantic.functions}
    const_map = {c.name: c.value for c in semantic.constants}

    fn_caps: dict[str, set[Capability]] = {name: set() for name in fn_map}
    fn_callees: dict[str, set[str]] = {name: set() for name in fn_map}
    fn_refs_const: dict[str, set[str]] = {name: set() for name in fn_map}
    for name, fn in fn_map.items():
        for node in walk_fn(fn.body):
            if isinstance(node, IRCallExpr):
                direct = BUILTIN_CAPABILITIES.get(node.callee)
                if direct:
                    fn_caps[name].update(direct)
                if node.callee in fn_map:
                    fn_callees[name].add(node.callee)
            elif isinstance(node, IRVarRefExpr) and node.scope == "const" and node.name in const_map:
                fn_refs_const[name].add(node.name)

    const_caps: dict[str, set[Capability]] = {name: set() for name in const_map}
    const_refs_fn: dict[str, set[str]] = {name: set() for name in const_map}
    const_refs_const: dict[str, set[str]] = {name: set() for name in const_map}
    for name, value in const_map.items():
        for node in walk_fn(value):
            if isinstance(node, IRCallExpr):
                direct = BUILTIN_CAPABILITIES.get(node.callee)
                if direct:
                    const_caps[name].update(direct)
                if node.callee in fn_map:
                    const_refs_fn[name].add(node.callee)
            elif isinstance(node, IRVarRefExpr) and node.scope == "const" and node.name in const_map:
                const_refs_const[name].add(node.name)

    # Fixed-point transitive closure across function and constant reference graphs.
    changed = True
    while changed:
        changed = False
        for name, callees in fn_callees.items():
            before = len(fn_caps[name])
            for callee in callees:
                fn_caps[name].update(fn_caps[callee])
            for ref in fn_refs_const[name]:
                fn_caps[name].update(const_caps[ref])
            if len(fn_caps[name]) > before:
                changed = True
        for name, refs in const_refs_fn.items():
            before = len(const_caps[name])
            for callee in refs:
                const_caps[name].update(fn_caps[callee])
            for ref in const_refs_const[name]:
                const_caps[name].update(const_caps[ref])
            if len(const_caps[name]) > before:
                changed = True

    frozen_fns = {name: frozenset(caps) for name, caps in fn_caps.items()}
    frozen_consts = {name: frozenset(caps) for name, caps in const_caps.items()}

    def expr_caps(value) -> frozenset[Capability]:
        found: set[Capability] = set()
        for node in walk_fn(value):
            if isinstance(node, IRCallExpr):
                direct = BUILTIN_CAPABILITIES.get(node.callee)
                if direct:
                    found.update(direct)
                if node.callee in frozen_fns:
                    found.update(frozen_fns[node.callee])
            elif isinstance(node, IRVarRefExpr) and node.scope == "const" and node.name in frozen_consts:
                found.update(frozen_consts[node.name])
        return frozenset(found)

    # Derived computations: collections, hosted derived, Slint derived.
    collection_caps: dict[str, frozenset[Capability]] = {}
    for col in collections:
        caps = expr_caps((col.source, col.stages))
        for cap in sorted(caps, key=lambda c: c.value):
            spec = CAPABILITY_SPECS[cap]
            if not spec.allowed_in_derived:
                fail_fn(
                    f"derived collection '{col.name}' cannot use capability {_format_cap(cap)}; "
                    "derived computations and useMemo must stay pure to preserve authored React dependency semantics",
                    col.span,
                )
        collection_caps[col.name] = caps

    hosted_derived_caps: dict[str, frozenset[Capability]] = {}
    for item in hosted_derived:
        caps = expr_caps(item.expression)
        for cap in sorted(caps, key=lambda c: c.value):
            spec = CAPABILITY_SPECS[cap]
            if not spec.allowed_in_derived:
                fail_fn(
                    f"derived value '{item.name}' cannot use capability {_format_cap(cap)}; "
                    "derived computations and useMemo must stay pure to preserve authored React dependency semantics",
                    item.span,
                )
        hosted_derived_caps[item.name] = caps

    slint_derived_caps: dict[str, frozenset[Capability]] = {}
    for derived in slint_doc.derived:
        caps = expr_caps(derived.expression)
        for cap in sorted(caps, key=lambda c: c.value):
            spec = CAPABILITY_SPECS[cap]
            if not spec.allowed_in_derived:
                fail_fn(
                    f"Slint derived value '{derived.name}' cannot use capability {_format_cap(cap)}; "
                    "derived computations and useMemo must stay pure to preserve authored React dependency semantics",
                    slint_doc.source_span,
                )
        slint_derived_caps[derived.name] = caps

    # Non-hosted Slint states, UI tree, and lifecycle must stay free of ambient capabilities.
    for state in slint_doc.state:
        caps = expr_caps(state.initial_value)
        for cap in sorted(caps, key=lambda c: c.value):
            if CAPABILITY_SPECS[cap].ambient:
                fail_fn(
                    f"Slint-owned state '{state.name}' initializer cannot use ambient capability {_format_cap(cap)}",
                    slint_doc.source_span,
                )

    for cap in sorted(
        expr_caps((
            slint_doc.root,
            slint_doc.components,
            slint_doc.props,
            slint_doc.init_actions,
            slint_doc.deferred_init_actions,
            slint_doc.property_changes,
        )),
        key=lambda c: c.value,
    ):
        if CAPABILITY_SPECS[cap].ambient:
            fail_fn(
                f"Slint UI expressions and lifecycle cannot use ambient capability {_format_cap(cap)}",
                slint_doc.source_span,
            )

    # Hosted state initializers.
    init_caps: dict[str, frozenset[Capability]] = {}
    for state in hosted_state:
        caps = expr_caps(state.initial_value)
        for cap in sorted(caps, key=lambda c: c.value):
            spec = CAPABILITY_SPECS[cap]
            if not spec.allowed_in_init:
                if spec.post_commit_only:
                    fail_fn(
                        f"state initializer '{state.name}' cannot use post-commit capability {_format_cap(cap)}; "
                        "persistence writes are separated from initialization and transactions",
                        semantic.source_span,
                    )
                fail_fn(
                    f"state initializer '{state.name}' cannot use capability {_format_cap(cap)}",
                    semantic.source_span,
                )
        init_caps[state.name] = caps

    # Hosted event transactions.
    event_caps_list: list[frozenset[Capability]] = []
    for port in events:
        caps = expr_caps(port.actions)
        for cap in sorted(caps, key=lambda c: c.value):
            spec = CAPABILITY_SPECS[cap]
            if not spec.allowed_in_transaction:
                if spec.post_commit_only:
                    fail_fn(
                        f"transaction '{port.name}' cannot use post-commit capability {_format_cap(cap)}; "
                        "persistence writes are post-commit side effects separated from transactional state changes",
                        port.span,
                    )
                fail_fn(
                    f"transaction '{port.name}' cannot use capability {_format_cap(cap)}",
                    port.span,
                )
        event_caps_list.append(caps)

    # Reducer summary: union of reducer state initializer and all events mutating that reducer state.
    reducer_caps: dict[str, frozenset[Capability]] = {}
    for r_decl in reducers:
        agg: set[Capability] = set(init_caps.get(r_decl.state_name, ()))
        for port, e_caps in zip(events, event_caps_list):
            if r_decl.state_name in state_writes_fn(port.actions):
                agg.update(e_caps)
        reducer_caps[r_decl.state_name] = frozenset(agg)

    required: set[Capability] = set()
    for group in (
        *init_caps.values(),
        *event_caps_list,
        *collection_caps.values(),
        *hosted_derived_caps.values(),
    ):
        required.update(group)

    deps: set[str] = set()
    for cap in required:
        deps.update(CAPABILITY_SPECS[cap].rust_dependencies)

    return CapabilityAnalysis(
        functions=frozen_fns,
        constants=frozen_consts,
        initializers=init_caps,
        reducers=reducer_caps,
        events=tuple(event_caps_list),
        collections=collection_caps,
        hosted_derived=hosted_derived_caps,
        slint_derived=slint_derived_caps,
        required=frozenset(required),
        rust_dependencies=tuple(sorted(deps)),
    )
