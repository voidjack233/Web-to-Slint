from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from ..ir import Diagnostic

PropertyKind = Literal["raw", "string", "image", "string_list", "two_way"]

_HOISTED_PROPS = frozenset(
    {
        "horizontal-stretch",
        "vertical-stretch",
        "row",
        "col",
        "rowspan",
        "colspan",
        "cross-axis-self-alignment",
        "layout-order",
    }
)

_ZERO_VALUES = frozenset({"0", "0px", "0rem", "0em", "0%", ""})

# Conservative surface-property classification for properties valid on Rectangle
# (rather than a definitive Slint property specification for every component).
RECTANGLE_ONLY_PROPS = frozenset(
    {
        "background",
        "border-width",
        "border-color",
        "border-radius",
        "border-top-left-radius",
        "border-top-right-radius",
        "border-bottom-right-radius",
        "border-bottom-left-radius",
        "drop-shadow-offset-x",
        "drop-shadow-offset-y",
        "drop-shadow-blur",
        "drop-shadow-color",
        "clip",
    }
)

_WRAPPER_BOX_PROPS = frozenset(
    {
        "x",
        "y",
        "z",
        "width",
        "height",
        "min-width",
        "min-height",
        "max-width",
        "max-height",
        "preferred-width",
        "preferred-height",
        "opacity",
        "visible",
        "horizontal-stretch",
        "vertical-stretch",
        "col",
        "row",
        "colspan",
        "rowspan",
    }
)

_PADDING_PROPS = frozenset(
    {
        "padding",
        "padding-top",
        "padding-right",
        "padding-bottom",
        "padding-left",
    }
)

_STD_WIDGET_ELEMENTS = frozenset(
    {
        "LineEdit",
        "Button",
        "ComboBox",
        "ProgressIndicator",
        "CheckBox",
        "Slider",
        "SpinBox",
        "TextEdit",
    }
)

_WINDOW_SIZING_PROPS = frozenset(
    {
        "width",
        "height",
        "min-width",
        "min-height",
        "max-width",
        "max-height",
        "preferred-width",
        "preferred-height",
    }
)

_LENGTH_LIKE_SLINT_PROPS = frozenset(
    {
        "width",
        "height",
        "min-width",
        "min-height",
        "max-width",
        "max-height",
        "preferred-width",
        "preferred-height",
        "x",
        "y",
        "z",
    }
)

_VERTICAL_LENGTH_PROPS = frozenset(
    {"height", "min-height", "max-height", "preferred-height", "y"}
)

_STRETCH_PROPS = frozenset({"horizontal-stretch", "vertical-stretch"})

_WIDGET_STYLE_TRIGGER_PROPS = frozenset(
    {
        "background",
        "border-width",
        "border-color",
        "border-radius",
        "border-top-left-radius",
        "border-top-right-radius",
        "border-bottom-right-radius",
        "border-bottom-left-radius",
        "drop-shadow-offset-x",
        "drop-shadow-offset-y",
        "drop-shadow-blur",
        "drop-shadow-color",
        "padding",
        "padding-top",
        "padding-right",
        "padding-bottom",
        "padding-left",
        "accent-color",
    }
)

_NON_STRETCH_VERTICAL_LEAVES = frozenset(
    {
        "Text",
        "LineEdit",
        "Button",
        "ComboBox",
        "CheckBox",
        "Slider",
        "SpinBox",
        "ProgressIndicator",
    }
)

@dataclass
class SlintProperty:
    name: str
    value: str | list[str]
    kind: PropertyKind = "raw"


@dataclass
class SlintHandler:
    name: str
    body: str


@dataclass
class SlintComment:
    text: str


@dataclass
class SlintSlot:
    """Marker AST node emitted as @children inside a component definition."""


@dataclass
class SlintStructField:
    name: str
    slint_type: str


@dataclass
class SlintStruct:
    name: str
    fields: list[SlintStructField] = field(default_factory=list)
    exported: bool = False


@dataclass
class SlintPropertyDecl:
    visibility: Literal["in", "out", "in-out", "private"]
    slint_type: str
    name: str
    default_value: str | None = None


@dataclass
class SlintNode:
    element: str
    properties: list[SlintProperty] = field(default_factory=list)
    handlers: list[SlintHandler] = field(default_factory=list)
    children: list[SlintNode | SlintComment | SlintSlot] = field(default_factory=list)
    inline: bool = False
    condition: str | None = None
    node_id: str | None = None
    for_loop: tuple[str, str | None, str] | None = None
    fixed_overlay: bool = False


@dataclass
class SlintFunction:
    name: str
    params: list[tuple[str, str]]
    return_type: str
    body: str


@dataclass
class SlintComponent:
    name: str
    inherits: str | None = None
    exported: bool = False
    property_decls: list[SlintPropertyDecl] = field(default_factory=list)
    callbacks: list[str] = field(default_factory=list)
    properties: list[SlintProperty] = field(default_factory=list)
    handlers: list[SlintHandler] = field(default_factory=list)
    children: list[SlintNode | SlintComment | SlintSlot] = field(default_factory=list)
    functions: list[SlintFunction] = field(default_factory=list)


@dataclass
class SlintDocument:
    title: str
    component_name: str = "App"
    imports: list[str] = field(default_factory=list)
    helper_components: list[str] = field(default_factory=list)
    callbacks: list[str] = field(default_factory=list)
    properties: list[SlintProperty] = field(default_factory=list)
    handlers: list[SlintHandler] = field(default_factory=list)
    children: list[SlintNode | SlintComment | SlintSlot] = field(default_factory=list)
    diagnostics: list[Diagnostic] = field(default_factory=list)
    structs: list[SlintStruct] = field(default_factory=list)
    components: list[SlintComponent] = field(default_factory=list)
    property_decls: list[SlintPropertyDecl] = field(default_factory=list)
    functions: list[SlintFunction] = field(default_factory=list)

def _escape_literal(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")

def _set_or_replace_prop(node: SlintNode, prop: SlintProperty) -> None:
    for idx, existing in enumerate(node.properties):
        if existing.name == prop.name:
            node.properties[idx] = prop
            return
    node.properties.append(prop)


def _get_prop_value(node: SlintNode, name: str) -> str | None:
    for prop in node.properties:
        if prop.name == name and isinstance(prop.value, str):
            return prop.value
    return None


def _pop_hoisted(node: SlintNode) -> tuple[list[SlintProperty], str | None]:
    kept: list[SlintProperty] = []
    hoisted: list[SlintProperty] = []
    for prop in node.properties:
        if prop.name in _HOISTED_PROPS:
            hoisted.append(prop)
        else:
            kept.append(prop)
    node.properties = kept
    cond = node.condition
    node.condition = None
    return hoisted, cond


def _wrap_preserving_hoisted(outer: SlintNode, inner: SlintNode) -> SlintNode:
    hoisted, cond = _pop_hoisted(inner)
    for prop in hoisted:
        _set_or_replace_prop(outer, prop)
    if cond is not None:
        outer.condition = cond
    outer.children.append(inner)
    return outer


def _build_ternary(base_val: str, overrides: list[tuple[str, str]]) -> str:
    # Later @media overrides win in CSS cascade order, so wrap them outermost.
    expr = base_val
    for cond, val in overrides:
        if val != expr:
            expr = f"{cond} ? {val} : {expr}"
    return expr

def _subtree_references_root_size(
    nodes: list[SlintNode | SlintComment | SlintSlot],
) -> bool:
    for item in nodes:
        if not isinstance(item, SlintNode):
            continue
        if item.condition and ("root.width" in item.condition or "root.height" in item.condition):
            return True
        if item.for_loop and ("root.width" in item.for_loop[2] or "root.height" in item.for_loop[2]):
            return True
        for prop in item.properties:
            if isinstance(prop.value, str) and (
                "root.width" in prop.value or "root.height" in prop.value
            ):
                return True
        if _subtree_references_root_size(item.children):
            return True
    return False

def _partition_surface_props(
    paint_props: list[SlintProperty],
) -> tuple[list[SlintProperty], list[SlintProperty]]:
    wrapper_props: list[SlintProperty] = []
    remaining_props: list[SlintProperty] = []
    for prop in paint_props:
        if prop.name in RECTANGLE_ONLY_PROPS or prop.name in _WRAPPER_BOX_PROPS:
            wrapper_props.append(prop)
        else:
            remaining_props.append(prop)
    return wrapper_props, remaining_props
