from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Literal


@dataclass(frozen=True)
class SourceSpan:
    """1-based source location for diagnostics."""

    file: str
    line: int
    column: int

    def format(self) -> str:
        return f"{self.file}:{self.line}:{self.column}"


class ConversionStrategy(Enum):
    DIRECT = "direct"
    COMPOSITE = "composite"
    IGNORE = "ignore"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"


@dataclass
class Diagnostic:
    level: Literal["warning", "info"]
    message: str
    tag: str | None = None
    source: str | None = None
    line: int | None = None
    column: int | None = None


IRTypeKind = Literal[
    "int",
    "int64",
    "float",
    "date",
    "json",
    "set",
    "map",
    "record",
    "string",
    "bool",
    "color",
    "length",
    "image",
    "list",
    "struct",
    "nullable",
    "null",
    "undefined",
    "void",
    "unknown",
]


@dataclass(frozen=True)
class IRType:
    """Framework-agnostic static type descriptor for reactive IR values."""

    kind: IRTypeKind
    element_type: IRType | None = None
    struct_name: str | None = None
    absence: frozenset[str] = frozenset()
    optional_property: bool = field(default=False, compare=False, repr=False)

    def __str__(self) -> str:
        if self.kind == "struct":
            return self.struct_name or "unresolved struct"
        if self.kind == "list":
            return f"[{self.element_type}]"
        if self.kind == "nullable":
            return " | ".join([str(self.element_type), *sorted(self.absence)])
        return self.kind

    @classmethod
    def nullable(cls, value_type: IRType, *absence: str) -> IRType:
        tags = frozenset(absence)
        if value_type.kind == "nullable" and value_type.element_type is not None:
            tags |= value_type.absence
            value_type = value_type.element_type
        return cls("nullable", element_type=value_type, absence=tags)

    @classmethod
    def int(cls) -> IRType:
        return cls("int")

    @classmethod
    def int64(cls) -> IRType:
        return cls("int64")

    @classmethod
    def float(cls) -> IRType:
        return cls("float")

    @classmethod
    def date(cls) -> IRType:
        return cls("date")

    @classmethod
    def string(cls) -> IRType:
        return cls("string")

    @classmethod
    def bool(cls) -> IRType:
        return cls("bool")

    @classmethod
    def color(cls) -> IRType:
        return cls("color")

    @classmethod
    def length(cls) -> IRType:
        return cls("length")

    @classmethod
    def image(cls) -> IRType:
        return cls("image")

    @classmethod
    def list_of(cls, element_type: IRType) -> IRType:
        return cls("list", element_type=element_type)

    @classmethod
    def struct_ref(cls, name: str) -> IRType:
        return cls("struct", struct_name=name)

    @classmethod
    def void(cls) -> IRType:
        return cls("void")

    @classmethod
    def unknown(cls) -> IRType:
        return cls("unknown")


@dataclass
class IRStructField:
    name: str
    field_type: IRType
    default_value: IRExpr | None = None


@dataclass
class IRStruct:
    name: str
    fields: list[IRStructField] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Typed Expression AST (framework-agnostic)
# ---------------------------------------------------------------------------

IRVarScope = Literal[
    "state", "prop", "derived", "const", "local", "loop_item", "loop_index", "event"
]
IRUnaryOp = Literal["!", "-"]
IRBinaryOp = Literal[
    "+", "-", "*", "/", "%", "==", "!=", "<", "<=", ">", ">=", "&&", "||"
]


@dataclass
class IRLiteralExpr:
    value: int | float | str | bool | None
    value_type: IRType


@dataclass
class IRAssetExpr:
    path: str


@dataclass
class IRStructLiteralExpr:
    struct_name: str
    fields: dict[str, IRExpr] = field(default_factory=dict)
    presence: dict[str, IRExpr] = field(default_factory=dict)


@dataclass
class IRLetValueExpr:
    """Evaluate a Rust-owned expression once and bind it in the result."""

    name: str
    value_type: IRType
    value: IRExpr
    result: IRExpr


@dataclass
class IRListLiteralExpr:
    items: list[IRExpr] = field(default_factory=list)
    element_type: IRType | None = None


@dataclass
class IRVarRefExpr:
    scope: IRVarScope
    name: str
    field_path: tuple[str, ...] = ()


@dataclass
class IRIndexExpr:
    target: IRExpr
    index: IRExpr


@dataclass
class IRFieldAccessExpr:
    target: IRExpr
    field: str


@dataclass
class IRUnaryExpr:
    op: IRUnaryOp
    operand: IRExpr


@dataclass
class IRBinaryExpr:
    op: IRBinaryOp
    left: IRExpr
    right: IRExpr


@dataclass
class IRTernaryExpr:
    condition: IRExpr
    when_true: IRExpr
    when_false: IRExpr


@dataclass
class IRTemplateExpr:
    parts: list[str | IRExpr] = field(default_factory=list)


@dataclass
class IRCallExpr:
    callee: str
    args: list[IRExpr] = field(default_factory=list)


@dataclass
class IRCollectionExpr:
    """An inline materialized list or scan expression inside a function or reducer."""

    source: IRExpr
    source_type: IRType
    fresh_source: bool
    stages: tuple[IRCollectionStage, ...]

    @property
    def value_type(self) -> IRType:
        return self.stages[-1].output_type


@dataclass
class IRListConcatExpr:
    """Concatenation of spread lists and single elements."""

    parts: list[tuple[IRExpr, bool]]
    element_type: IRType


@dataclass
class IRJsonParseExpr:
    """Typed JSON.parse(text) expression with an explicit resolved target type."""

    text: IRExpr
    value_type: IRType


@dataclass
class IRUnsupportedExpr:
    source: str
    reason: str
    fallback_type: IRType = field(default_factory=IRType.unknown)
    reported: bool = False


IRExpr = (
    IRLiteralExpr
    | IRAssetExpr
    | IRStructLiteralExpr
    | IRLetValueExpr
    | IRListLiteralExpr
    | IRListConcatExpr
    | IRCollectionExpr
    | IRVarRefExpr
    | IRIndexExpr
    | IRFieldAccessExpr
    | IRUnaryExpr
    | IRBinaryExpr
    | IRTernaryExpr
    | IRTemplateExpr
    | IRCallExpr
    | IRJsonParseExpr
    | IRUnsupportedExpr
)

IRAssignTarget = IRVarRefExpr | IRFieldAccessExpr | IRIndexExpr


# ---------------------------------------------------------------------------
# Imperative Actions (event handlers, init hooks)
# ---------------------------------------------------------------------------


@dataclass
class IRSetStateAction:
    state_name: str
    value: IRExpr
    functional: bool = field(default=False, compare=False, repr=False)


@dataclass
class IRLetAction:
    name: str
    value_type: IRType
    value: IRExpr
    explicit_type: bool = False


@dataclass
class IRReturnAction:
    value: IRExpr


@dataclass
class IRSetFieldAction:
    target: IRAssignTarget
    value: IRExpr
    field_path: tuple[str, ...] = ()


@dataclass
class IRCollectionMutateAction:
    target: IRAssignTarget
    op: Literal["push", "insert", "remove"]
    index: IRExpr | None = None
    value: IRExpr | None = None


@dataclass
class IREmitCallbackAction:
    callback_name: str
    args: list[IRExpr] = field(default_factory=list)


@dataclass
class IRIfAction:
    condition: IRExpr
    then_actions: list[IRAction] = field(default_factory=list)
    else_actions: list[IRAction] = field(default_factory=list)


@dataclass
class IRForOfAction:
    """Iterate a typed, immutable array in source order inside Rust logic."""

    name: str
    iterable: IRExpr
    iterable_type: IRType
    body: list[IRAction]


@dataclass
class IRLocalCollectionAction:
    """Mutation of a fresh non-escaping Map, Set, or Record local."""

    name: str
    operation: str
    args: list[IRExpr]
    path: tuple[str, ...] = ()
    compound: str | None = None


@dataclass
class IRSetLocalAction:
    """Reassign a mutable local binding inside a Rust-owned function, handler, or effect."""

    name: str
    value: IRExpr


@dataclass
class IRTryCatchAction:
    """Fallible block with catch recovery (Rust backend only)."""

    try_actions: list[IRAction] = field(default_factory=list)
    catch_actions: list[IRAction] = field(default_factory=list)


@dataclass
class IRStorageAction:
    """Post-commit persistent storage write (setItem / removeItem / clear)."""

    op: Literal["set", "remove", "clear"]
    key: IRExpr | None = None
    value: IRExpr | None = None


@dataclass
class IRTimerScheduleAction:
    """Schedule a one-shot timer in a Rust-hosted useEffect slot."""

    slot: int
    delay_ms: IRExpr
    actions: list[IRAction] = field(default_factory=list)


@dataclass
class IRTimerCancelAction:
    """Cancel an active one-shot timer in a Rust-hosted useEffect slot."""

    slot: int


@dataclass
class IRUnsupportedAction:
    source: str
    reason: str
    reported: bool = False


IRAction = (
    IRSetStateAction
    | IRLetAction
    | IRLocalCollectionAction
    | IRSetLocalAction
    | IRReturnAction
    | IRSetFieldAction
    | IRCollectionMutateAction
    | IREmitCallbackAction
    | IRIfAction
    | IRForOfAction
    | IRTryCatchAction
    | IRStorageAction
    | IRTimerScheduleAction
    | IRTimerCancelAction
    | IRUnsupportedAction
)


@dataclass
class IRFunctionDecl:
    name: str
    params: list[tuple[str, IRType]]
    return_type: IRType
    body: list[IRAction]


@dataclass
class IRCallbackHandler:
    """Event handler on a component instance with optional bound callback parameters."""

    params: list[str] = field(default_factory=list)
    actions: list[IRAction] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Component-level Declarations
# ---------------------------------------------------------------------------


@dataclass
class IRStateDecl:
    name: str
    value_type: IRType
    initial_value: IRExpr
    visibility: Literal["in-out", "private", "out"] = "in-out"
    collection_owned: bool = False


@dataclass
class IRPropDecl:
    name: str
    value_type: IRType
    default_value: IRExpr | None = None
    visibility: Literal["in", "in-out", "out"] = "in"


@dataclass
class IRDerivedDecl:
    name: str
    value_type: IRType
    expression: IRExpr
    visibility: Literal["private", "out"] = "private"


COLLECTION_ITEM = "#collection-item"
COLLECTION_INDEX = "#collection-index"
COLLECTION_ACCUMULATOR = "#collection-accumulator"


@dataclass
class IRCollectionOrder:
    """A proven total order. An absent path uses JavaScript's default string keys."""

    path: tuple[str, ...] | None
    key_type: IRType
    descending: IRExpr
    collation: Literal["decimal-lexical", "decimal-numeric"] | None = None


@dataclass
class IRCollectionStage:
    operation: Literal["filter", "map", "sort", "toSorted", "slice", "find", "findIndex", "some", "every", "reduce"]
    input_type: IRType
    output_type: IRType
    expression: IRExpr | None = None
    initial: IRExpr | None = None
    order: IRCollectionOrder | None = None


@dataclass
class IRCollectionDerivation:
    """A materialized list or scan result, before target allocation."""

    name: str
    source: IRExpr
    source_type: IRType
    fresh_source: bool
    stages: tuple[IRCollectionStage, ...]
    dependencies: list[IRExpr] | None
    span: SourceSpan
    exclusively_owned: bool = False

    @property
    def value_type(self) -> IRType:
        return self.stages[-1].output_type


@dataclass
class IRCallbackDecl:
    name: str
    param_types: list[IRType] = field(default_factory=list)
    return_type: IRType | None = None


@dataclass
class IRConstDecl:
    name: str
    value_type: IRType
    value: IRExpr


# ---------------------------------------------------------------------------
# UI Tree Nodes (static + reactive control flow & composition)
# ---------------------------------------------------------------------------


@dataclass
class IRConditionalNode:
    condition: IRExpr
    then_children: list[IRChild] = field(default_factory=list)
    else_children: list[IRChild] = field(default_factory=list)


@dataclass
class IRRepeatNode:
    iterable: IRExpr
    item_name: str
    template: IRChild
    index_name: str | None = None
    key_expr: IRExpr | None = None
    filter_condition: IRExpr | None = None


@dataclass
class IRComponentInstance:
    component_name: str
    prop_bindings: dict[str, IRExpr] = field(default_factory=dict)
    event_handlers: dict[str, list[IRAction] | IRCallbackHandler] = field(
        default_factory=dict
    )
    children: list[IRChild] = field(default_factory=list)
    styles: dict[str, str] = field(default_factory=dict)


@dataclass
class IRSlotNode:
    """Placeholder representing child slot content passed to a component."""


@dataclass
class IRNode:
    tag: str
    role: str | None
    strategy: ConversionStrategy
    attributes: dict[str, str] = field(default_factory=dict)
    styles: dict[str, str] = field(default_factory=dict)
    text: str = ""
    children: list[IRChild] = field(default_factory=list)
    responsive_styles: list[tuple[str, dict[str, str]]] = field(default_factory=list)
    state_styles: dict[str, dict[str, str]] = field(default_factory=dict)
    responsive_state_styles: list[tuple[str, str, dict[str, str]]] = field(default_factory=list)
    state_guards: dict[tuple[str, str], list[str | IRExpr]] = field(default_factory=dict)
    dynamic_text: IRExpr | None = None
    dynamic_attributes: dict[str, IRExpr] = field(default_factory=dict)
    dynamic_classes: list[tuple[IRExpr, list[str]]] = field(default_factory=list)
    dynamic_styles: dict[str, IRExpr] = field(default_factory=dict)
    conditional_styles: list[tuple[IRExpr, dict[str, str]]] = field(default_factory=list)
    events: dict[str, list[IRAction]] = field(default_factory=dict)
    source_span: SourceSpan | None = None


IRChild = (
    IRNode | IRConditionalNode | IRRepeatNode | IRComponentInstance | IRSlotNode
)


@dataclass
class IRPropertyChange:
    property_name: str
    actions: list[IRAction] = field(default_factory=list)


@dataclass
class IRComponent:
    name: str
    root: IRNode
    props: list[IRPropDecl] = field(default_factory=list)
    state: list[IRStateDecl] = field(default_factory=list)
    derived: list[IRDerivedDecl] = field(default_factory=list)
    callbacks: list[IRCallbackDecl] = field(default_factory=list)
    constants: list[IRConstDecl] = field(default_factory=list)
    init_actions: list[IRAction] = field(default_factory=list)
    exported: bool = False
    functions: list[IRFunctionDecl] = field(default_factory=list)
    property_changes: list[IRPropertyChange] = field(default_factory=list)
    deferred_init_actions: list[IRAction] = field(default_factory=list)


@dataclass
class IRReducerDecl:
    """Declares that a root state slot is owned by a Rust-translated reducer."""

    state_name: str
    span: SourceSpan | None = None


@dataclass
class IRHostedEffectDecl:
    """A root useEffect executed post-commit by the Rust Driver."""

    name: str
    dependencies: list[tuple[IRExpr, IRType]] = field(default_factory=list)
    setup: list[IRAction] = field(default_factory=list)
    cleanup: list[IRAction] = field(default_factory=list)
    timer_slots: int = 0
    span: SourceSpan | None = None


@dataclass
class IRDocument:
    title: str
    root: IRNode
    diagnostics: list[Diagnostic] = field(default_factory=list)
    structs: list[IRStruct] = field(default_factory=list)
    components: list[IRComponent] = field(default_factory=list)
    state: list[IRStateDecl] = field(default_factory=list)
    props: list[IRPropDecl] = field(default_factory=list)
    derived: list[IRDerivedDecl] = field(default_factory=list)
    callbacks: list[IRCallbackDecl] = field(default_factory=list)
    constants: list[IRConstDecl] = field(default_factory=list)
    init_actions: list[IRAction] = field(default_factory=list)
    web_root: object | None = None
    public_dir: object | None = None
    base_url: str = "/"
    functions: list[IRFunctionDecl] = field(default_factory=list)
    property_changes: list[IRPropertyChange] = field(default_factory=list)
    deferred_init_actions: list[IRAction] = field(default_factory=list)
    collection_derivations: list[IRCollectionDerivation] = field(default_factory=list)
    reducers: list[IRReducerDecl] = field(default_factory=list)
    hosted_effects: list[IRHostedEffectDecl] = field(default_factory=list)
    source_span: SourceSpan | None = None
