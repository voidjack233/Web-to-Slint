from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

from .css import media_condition_to_slint, parse_px
from .ir import (
    ConversionStrategy,
    Diagnostic,
    IRAction,
    IRAssetExpr,
    IRBinaryExpr,
    IRCallExpr,
    IRCallbackDecl,
    IRChild,
    IRComponent,
    IRComponentInstance,
    IRConditionalNode,
    IRConstDecl,
    IRDerivedDecl,
    IRDocument,
    IREmitCallbackAction,
    IRExpr,
    IRIfAction,
    IRIndexExpr,
    IRListLiteralExpr,
    IRLiteralExpr,
    IRNode,
    IRPropDecl,
    IRRepeatNode,
    IRSetStateAction,
    IRSlotNode,
    IRStateDecl,
    IRStruct,
    IRStructLiteralExpr,
    IRTemplateExpr,
    IRTernaryExpr,
    IRType,
    IRUnaryExpr,
    IRUnsupportedAction,
    IRUnsupportedExpr,
    IRVarRefExpr,
)
from .registry import Registry, parse_attr_mapping

PropertyKind = Literal["raw", "string", "image", "string_list"]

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

_COMMON_DEFAULT_PROPS: dict[str, frozenset[str]] = {
    "opacity": frozenset({"1"}),
    "visible": frozenset({"true"}),
    "cache-rendering-hint": frozenset({"false"}),
}

_DROP_SHADOW_SHAPE_PROPS = frozenset({"background", "border-color", "border-width"})

_CORNER_RADIUS_PROPS = frozenset(
    {
        "border-top-left-radius",
        "border-top-right-radius",
        "border-bottom-right-radius",
        "border-bottom-left-radius",
    }
)

_RECT_DEFAULT_PROPS: dict[str, frozenset[str]] = {
    **_COMMON_DEFAULT_PROPS,
    "background": frozenset({"transparent"}),
    "border-width": frozenset({"0px"}),
    "border-color": frozenset({"transparent"}),
    "border-radius": frozenset({"0px"}),
    "clip": frozenset({"false"}),
}

# Strictly Slint-guaranteed builtin defaults (never style-computed Text.color /
# Window.background, and never std-widgets.slint controls).
_NATIVE_ELEMENT_DEFAULTS: dict[str, dict[str, frozenset[str]]] = {
    "Rectangle": _RECT_DEFAULT_PROPS,
    "Text": {
        **_COMMON_DEFAULT_PROPS,
        "text": frozenset({""}),
        "font-family": frozenset({""}),
        "font-italic": frozenset({"false"}),
        "horizontal-alignment": frozenset({"start", "TextHorizontalAlignment.start"}),
        "vertical-alignment": frozenset({"top", "TextVerticalAlignment.top"}),
        "wrap": frozenset({"no-wrap", "TextWrap.no-wrap"}),
        "overflow": frozenset({"clip", "TextOverflow.clip"}),
        "letter-spacing": frozenset({"0px"}),
    },
    "TouchArea": {
        **_COMMON_DEFAULT_PROPS,
        "enabled": frozenset({"true"}),
        "mouse-cursor": frozenset({"default", "MouseCursor.default"}),
    },
    "VerticalLayout": {
        **_COMMON_DEFAULT_PROPS,
        "spacing": frozenset({"0px"}),
        "alignment": frozenset({"stretch", "LayoutAlignment.stretch"}),
        "cross-axis-alignment": frozenset({"stretch", "CrossAxisAlignment.stretch"}),
    },
    "HorizontalLayout": {
        **_COMMON_DEFAULT_PROPS,
        "spacing": frozenset({"0px"}),
        "alignment": frozenset({"stretch", "LayoutAlignment.stretch"}),
        "cross-axis-alignment": frozenset({"stretch", "CrossAxisAlignment.stretch"}),
    },
    "FlexboxLayout": {
        **_COMMON_DEFAULT_PROPS,
        "spacing": frozenset({"0px"}),
        "spacing-horizontal": frozenset({"0px"}),
        "spacing-vertical": frozenset({"0px"}),
        "alignment": frozenset({"start", "LayoutAlignment.start"}),
        "flex-direction": frozenset({"row", "FlexboxLayoutDirection.row"}),
        "flex-wrap": frozenset({"wrap", "FlexboxLayoutWrap.wrap"}),
        "cross-axis-line-alignment": frozenset({"stretch", "LayoutAlignment.stretch"}),
        "cross-axis-alignment": frozenset({"stretch", "CrossAxisAlignment.stretch"}),
    },
    "GridLayout": {
        **_COMMON_DEFAULT_PROPS,
        "spacing": frozenset({"0px"}),
        "spacing-horizontal": frozenset({"0px"}),
        "spacing-vertical": frozenset({"0px"}),
    },
    "Window": {
        **_COMMON_DEFAULT_PROPS,
        "full-screen": frozenset({"false"}),
        "always-on-top": frozenset({"false"}),
        "minimized": frozenset({"false"}),
        "maximized": frozenset({"false"}),
        "no-frame": frozenset({"false"}),
    },
}

# Exact effective literal defaults for custom components in _HELPER_COMPONENTS
# (declared property defaults + unoverridden inherited base defaults).
_CUSTOM_COMPONENT_DEFAULTS: dict[str, dict[str, frozenset[str]]] = {
    "WebButton": {
        **{k: v for k, v in _RECT_DEFAULT_PROPS.items() if k != "background"},
        "text": frozenset({""}),
        "text-color": frozenset({"#0f172a"}),
        "font-size": frozenset({"14px"}),
        "font-weight": frozenset({"400"}),
        "font-family": frozenset({""}),
        "normal-background": frozenset({"transparent"}),
        "pad-top": frozenset({"0px"}),
        "pad-right": frozenset({"0px"}),
        "pad-bottom": frozenset({"0px"}),
        "pad-left": frozenset({"0px"}),
    },
    "WebTextInput": {
        **{
            k: v
            for k, v in _RECT_DEFAULT_PROPS.items()
            if k not in ("background", "border-color", "clip")
        },
        "text": frozenset({""}),
        "placeholder-text": frozenset({""}),
        "text-color": frozenset({"#0f172a"}),
        "placeholder-color": frozenset({"#94a3b8"}),
        "font-size": frozenset({"14px"}),
        "font-weight": frozenset({"400"}),
        "font-family": frozenset({""}),
        "input-type": frozenset({"text", "InputType.text"}),
        "normal-background": frozenset({"#ffffff"}),
        "normal-border-color": frozenset({"transparent"}),
        "pad-top": frozenset({"0px"}),
        "pad-right": frozenset({"0px"}),
        "pad-bottom": frozenset({"0px"}),
        "pad-left": frozenset({"0px"}),
        "clip": frozenset({"true"}),
    },
    "WebSelect": {
        **_RECT_DEFAULT_PROPS,
        "current-index": frozenset({"0"}),
        "text-color": frozenset({"#0f172a"}),
        "font-size": frozenset({"14px"}),
        "font-weight": frozenset({"400"}),
        "font-family": frozenset({""}),
        "pad-top": frozenset({"0px"}),
        "pad-right": frozenset({"10px"}),
        "pad-bottom": frozenset({"0px"}),
        "pad-left": frozenset({"10px"}),
    },
    "WebProgress": {
        **{k: v for k, v in _RECT_DEFAULT_PROPS.items() if k != "clip"},
        "progress": frozenset({"0"}),
        "fill-color": frozenset({"#2563eb"}),
        "clip": frozenset({"true"}),
    },
    "WebScrollView": {
        **_COMMON_DEFAULT_PROPS,
        "enabled": frozenset({"true"}),
        "vertical-scrollbar-policy": frozenset(
            {"as-needed", "ScrollBarPolicy.as-needed"}
        ),
        "horizontal-scrollbar-policy": frozenset(
            {"as-needed", "ScrollBarPolicy.as-needed"}
        ),
        "vertical-scrolling-enabled": frozenset({"true"}),
        "horizontal-scrolling-enabled": frozenset({"true"}),
        "scrollbar-size": frozenset({"6px"}),
        "scrollbar-margin": frozenset({"2px"}),
        "scrollbar-min-thumb": frozenset({"24px"}),
        "scrollbar-track-color": frozenset({"#94a3b826"}),
        "scrollbar-thumb-color": frozenset({"#94a3b899"}),
        "scrollbar-thumb-hover-color": frozenset({"#64748bcc"}),
        "scrollbar-thumb-active-color": frozenset({"#64748b"}),
        "content-x": frozenset({"0px"}),
        "content-y": frozenset({"0px"}),
        "min-width": frozenset({"0px"}),
        "min-height": frozenset({"0px"}),
        "horizontal-stretch": frozenset({"1"}),
        "vertical-stretch": frozenset({"1"}),
    },
}

_FILL_PARENT_ELEMENTS = frozenset({"Rectangle", "TouchArea"})
_POSITIONING_PARENTS = frozenset({"Window", "Rectangle", "TouchArea", "PopupWindow"})
_NUMERIC_LITERAL_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(px|rem|em|pt|%|ms|s|deg)?$")
_HEX_COLOR_RE = re.compile(r"^#([0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_ENUM_OR_BOOL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*(?:\.[A-Za-z_][A-Za-z0-9_-]*)?$")


def _normalize_literal_for_default(raw_value: str) -> str | None:
    stripped = raw_value.strip()
    if stripped in ("true", "false", "transparent"):
        return stripped
    hex_m = _HEX_COLOR_RE.match(stripped)
    if hex_m:
        h = hex_m.group(1).lower()
        if len(h) == 3:
            h = "".join(ch * 2 for ch in h)
        elif len(h) == 4:
            h = "".join(ch * 2 for ch in h)
        if len(h) == 8 and h.endswith("ff"):
            h = h[:6]
        if h == "00000000":
            return "transparent"
        return f"#{h}"
    num_m = _NUMERIC_LITERAL_RE.match(stripped)
    if num_m:
        unit = num_m.group(1) or ""
        num_str = stripped[: len(stripped) - len(unit)] if unit else stripped
        num = float(num_str)
        if num == 0.0:
            # Zero matches both unitless 0 and 0px/0rem/0em in Slint.
            return "0" if not unit else f"0{unit}"
        norm_num = f"{int(num)}" if num.is_integer() else f"{num:g}"
        return f"{norm_num}{unit}"
    if _ENUM_OR_BOOL_RE.match(stripped):
        return stripped
    return None


def _matches_default_literal(prop: SlintProperty, defaults: frozenset[str]) -> bool:
    if prop.kind == "image":
        return False
    if prop.kind == "string":
        return isinstance(prop.value, str) and prop.value in defaults
    if prop.kind == "string_list":
        return False
    if not isinstance(prop.value, str):
        return False
    norm = _normalize_literal_for_default(prop.value)
    if norm is None:
        return False
    if norm in defaults:
        return True
    # Treat literal unitless 0 as matching 0px and vice versa (Slint allows `0` for lengths).
    if norm == "0" and "0px" in defaults:
        return True
    if norm == "0px" and "0" in defaults:
        return True
    return False


def _is_redundant_fill_parent(
    element: str,
    parent_element: str | None,
    prop: SlintProperty,
    prop_names: set[str],
) -> bool:
    if element not in _FILL_PARENT_ELEMENTS or parent_element not in _POSITIONING_PARENTS:
        return False
    if prop.kind != "raw" or not isinstance(prop.value, str):
        return False
    val = prop.value.strip()
    if prop.name == "width":
        if val not in ("100%", "parent.width"):
            return False
        return not (
            {"min-width", "max-width", "preferred-width", "horizontal-stretch"} & prop_names
        )
    if prop.name == "height":
        if val not in ("100%", "parent.height"):
            return False
        return not (
            {"min-height", "max-height", "preferred-height", "vertical-stretch"} & prop_names
        )
    return False


_DYNAMIC_PROP_MARKERS = ("root.", "self.", "parent.", "?", "\\{", "Math.", "min(", "max(", "abs(")


def _is_dynamic_prop_value(prop: SlintProperty) -> bool:
    if prop.kind != "raw" or not isinstance(prop.value, str):
        return False
    val = prop.value
    return any(marker in val for marker in _DYNAMIC_PROP_MARKERS)


_NODE_PROP_REF_RE = re.compile(r"\b([a-zA-Z][a-zA-Z0-9_-]*)\.([a-zA-Z][a-zA-Z0-9_-]*)\b")


def _collect_referenced_node_props(
    nodes: list[SlintNode | SlintComment | SlintSlot],
    extra_handlers: list[SlintHandler] | None = None,
) -> dict[str, set[str]]:
    refs: dict[str, set[str]] = {}

    def _scan(text: str) -> None:
        for node_id, prop_name in _NODE_PROP_REF_RE.findall(text):
            if node_id in ("root", "self", "parent", "Palette", "ColorScheme", "Math", "ScrollBarPolicy", "InputType", "PointerEventButton", "PointerEventKind"):
                continue
            norm_id = node_id.replace("_", "-")
            norm_prop = prop_name.replace("_", "-")
            refs.setdefault(norm_id, set()).add(norm_prop)

    def _walk(items: list[SlintNode | SlintComment | SlintSlot]) -> None:
        for item in items:
            if not isinstance(item, SlintNode):
                continue
            if item.condition:
                _scan(item.condition)
            if item.for_loop:
                _scan(item.for_loop[2])
            for prop in item.properties:
                if prop.kind == "raw" and isinstance(prop.value, str):
                    _scan(prop.value)
            for handler in item.handlers:
                _scan(handler.body)
            if item.children:
                _walk(item.children)

    for handler in extra_handlers or ():
        _scan(handler.body)
    _walk(nodes)
    return refs


def _eliminate_redundant_props_for_element(
    element: str,
    properties: list[SlintProperty],
    parent_element: str | None,
    protected_props: set[str] | None = None,
) -> list[SlintProperty]:
    defaults = _CUSTOM_COMPONENT_DEFAULTS.get(element) or _NATIVE_ELEMENT_DEFAULTS.get(
        element
    )
    if not defaults and element not in _FILL_PARENT_ELEMENTS:
        return properties

    prop_names = {p.name for p in properties}
    has_drop_shadow = any(n.startswith("drop-shadow-") for n in prop_names)
    has_corner_radius = bool(_CORNER_RADIUS_PROPS & prop_names)

    redundant_indices: set[int] = set()
    redundant_names: set[str] = set()

    for idx, prop in enumerate(properties):
        if protected_props and prop.name.replace("_", "-") in protected_props:
            continue
        if _is_dynamic_prop_value(prop):
            continue
        if has_drop_shadow and prop.name in _DROP_SHADOW_SHAPE_PROPS:
            continue
        if element == "Rectangle" and prop.name == "border-radius" and has_corner_radius:
            continue
        if (
            element in ("GridLayout", "FlexboxLayout")
            and prop.name in ("spacing-horizontal", "spacing-vertical")
            and "spacing" in prop_names
        ):
            continue
        if parent_element in ("FlexboxLayout", "HorizontalLayout", "VerticalLayout"):
            if prop.name == "cross-axis-self-alignment" and _matches_default_literal(
                prop, frozenset({"auto", "CrossAxisAlignment.auto"})
            ):
                redundant_indices.add(idx)
                redundant_names.add(prop.name)
                continue
            if prop.name == "layout-order" and _matches_default_literal(
                prop, frozenset({"0"})
            ):
                redundant_indices.add(idx)
                redundant_names.add(prop.name)
                continue
        if element == "WebSelect" and prop.name == "model" and prop.kind == "string_list":
            if prop.value == []:
                redundant_indices.add(idx)
                redundant_names.add(prop.name)
            continue

        is_redundant = False
        if defaults and prop.name in defaults:
            is_redundant = _matches_default_literal(prop, defaults[prop.name])
        if not is_redundant:
            is_redundant = _is_redundant_fill_parent(
                element, parent_element, prop, prop_names
            )
        if is_redundant:
            redundant_indices.add(idx)
            redundant_names.add(prop.name)

    if not redundant_indices:
        return properties

    # Preserve width/height as a pair when the sibling dimension is non-redundant
    # (e.g. side-border divider `width: 100%; height: 1px;`).
    kept: list[SlintProperty] = []
    for idx, prop in enumerate(properties):
        if idx in redundant_indices:
            if prop.name == "width" and "height" in prop_names and "height" not in redundant_names:
                kept.append(prop)
                continue
            if prop.name == "height" and "width" in prop_names and "width" not in redundant_names:
                kept.append(prop)
                continue
            continue
        kept.append(prop)
    return kept


def _eliminate_redundant_properties_in_tree(
    nodes: list[SlintNode | SlintComment | SlintSlot],
    parent_element: str | None,
    protected_by_id: dict[str, set[str]] | None = None,
) -> list[SlintNode | SlintComment | SlintSlot]:
    protected_map = (
        protected_by_id
        if protected_by_id is not None
        else _collect_referenced_node_props(nodes)
    )
    for item in nodes:
        if not isinstance(item, SlintNode):
            continue
        item_protected = (
            protected_map.get(item.node_id.replace("_", "-"))
            if item.node_id
            else None
        )
        item.properties = _eliminate_redundant_props_for_element(
            item.element,
            item.properties,
            parent_element=parent_element,
            protected_props=item_protected,
        )
        if item.children:
            _eliminate_redundant_properties_in_tree(
                item.children,
                parent_element=item.element,
                protected_by_id=protected_map,
            )
    return nodes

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

_HELPER_COMPONENTS: dict[str, str] = {
    "WebButton": """component WebButton inherits Rectangle {
    in property <string> text;
    in property <color> text-color: #0f172a;
    in property <length> font-size: 14px;
    in property <int> font-weight: 400;
    in property <string> font-family: "";
    in property <brush> normal-background: transparent;
    in property <brush> hover-background: root.normal-background;
    in property <length> pad-top: 0px;
    in property <length> pad-right: 0px;
    in property <length> pad-bottom: 0px;
    in property <length> pad-left: 0px;
    callback clicked;

    background: ta.has-hover ? root.hover-background : root.normal-background;

    HorizontalLayout {
        alignment: center;
        padding-top: root.pad-top;
        padding-right: root.pad-right;
        padding-bottom: root.pad-bottom;
        padding-left: root.pad-left;
        Text {
            text: root.text;
            color: root.text-color;
            font-size: root.font-size;
            font-weight: root.font-weight;
            font-family: root.font-family;
            horizontal-alignment: center;
            vertical-alignment: center;
        }
    }

    ta := TouchArea {
        mouse-cursor: pointer;
        clicked => { root.clicked(); }
    }
}""",
    "WebTextInput": """component WebTextInput inherits Rectangle {
    in-out property <string> text;
    in property <string> placeholder-text;
    in property <color> text-color: #0f172a;
    in property <color> placeholder-color: #94a3b8;
    in property <length> font-size: 14px;
    in property <int> font-weight: 400;
    in property <string> font-family: "";
    in property <InputType> input-type: InputType.text;
    in property <brush> normal-background: #ffffff;
    in property <brush> focus-background: root.normal-background;
    in property <brush> normal-border-color: transparent;
    in property <brush> focus-border-color: root.normal-border-color;
    in property <length> pad-top: 0px;
    in property <length> pad-right: 0px;
    in property <length> pad-bottom: 0px;
    in property <length> pad-left: 0px;

    clip: true;
    background: ti.has-focus ? root.focus-background : root.normal-background;
    border-color: ti.has-focus ? root.focus-border-color : root.normal-border-color;

    HorizontalLayout {
        padding-top: root.pad-top;
        padding-right: root.pad-right;
        padding-bottom: root.pad-bottom;
        padding-left: root.pad-left;
        Rectangle {
            clip: true;
            horizontal-stretch: 1;
            preferred-height: ti.preferred-height;
            if root.text == "" : Text {
                width: 100%;
                height: 100%;
                text: root.placeholder-text;
                color: root.placeholder-color;
                font-size: root.font-size;
                font-weight: root.font-weight;
                font-family: root.font-family;
                vertical-alignment: center;
            }
            ti := TextInput {
                width: 100%;
                height: 100%;
                text <=> root.text;
                color: root.text-color;
                font-size: root.font-size;
                font-weight: root.font-weight;
                font-family: root.font-family;
                input-type: root.input-type;
                vertical-alignment: center;
            }
        }
    }
}""",
    "WebSelect": """component WebSelect inherits Rectangle {
    in property <[string]> model: [];
    in-out property <int> current-index: 0;
    in property <color> text-color: #0f172a;
    in property <length> font-size: 14px;
    in property <int> font-weight: 400;
    in property <string> font-family: "";
    in property <length> pad-top: 0px;
    in property <length> pad-right: 10px;
    in property <length> pad-bottom: 0px;
    in property <length> pad-left: 10px;
    callback selected(string);

    HorizontalLayout {
        spacing: 8px;
        padding-top: root.pad-top;
        padding-right: root.pad-right;
        padding-bottom: root.pad-bottom;
        padding-left: root.pad-left;
        Text {
            horizontal-stretch: 1;
            text: root.model[root.current-index];
            color: root.text-color;
            font-size: root.font-size;
            font-weight: root.font-weight;
            font-family: root.font-family;
            vertical-alignment: center;
        }
        Text {
            horizontal-stretch: 0;
            text: "▾";
            color: root.text-color;
            font-size: root.font-size;
            vertical-alignment: center;
        }
    }

    ta := TouchArea {
        mouse-cursor: pointer;
        clicked => { popup.show(); }
    }

    popup := PopupWindow {
        x: 0px;
        y: root.height + 4px;
        width: root.width;
        Rectangle {
            background: #ffffff;
            border-width: 1px;
            border-color: #e2e8f0;
            border-radius: root.border-radius;
            drop-shadow-offset-y: 4px;
            drop-shadow-blur: 12px;
            drop-shadow-color: #0f172a1a;
            VerticalLayout {
                padding: 4px;
                spacing: 2px;
                for item[idx] in root.model : Rectangle {
                    height: 30px;
                    border-radius: 6px;
                    background: item-ta.has-hover ? #f1f5f9 : (idx == root.current-index ? #eff6ff : transparent);
                    HorizontalLayout {
                        padding-left: 8px;
                        padding-right: 8px;
                        Text {
                            text: item;
                            color: root.text-color;
                            font-size: root.font-size;
                            font-weight: idx == root.current-index ? 600 : root.font-weight;
                            font-family: root.font-family;
                            vertical-alignment: center;
                        }
                    }
                    item-ta := TouchArea {
                        mouse-cursor: pointer;
                        clicked => {
                            root.current-index = idx;
                            root.selected(item);
                            popup.close();
                        }
                    }
                }
            }
        }
    }
}""",
    "WebProgress": """component WebProgress inherits Rectangle {
    in property <float> progress: 0;
    in property <brush> fill-color: #2563eb;
    clip: true;

    Rectangle {
        x: 0px;
        y: 0px;
        width: parent.width * max(0.0, min(1.0, root.progress));
        height: parent.height;
        background: root.fill-color;
        border-radius: root.border-radius;
    }
}""",
    "WebScrollView": """component WebScrollView {
    in property <bool> enabled: true;
    in property <ScrollBarPolicy> vertical-scrollbar-policy: ScrollBarPolicy.as-needed;
    in property <ScrollBarPolicy> horizontal-scrollbar-policy: ScrollBarPolicy.as-needed;
    in property <bool> vertical-scrolling-enabled: true;
    in property <bool> horizontal-scrolling-enabled: true;
    in property <length> scrollbar-size: 6px;
    in property <length> scrollbar-margin: 2px;
    in property <length> scrollbar-min-thumb: 24px;
    in property <length> scrollbar-radius: root.scrollbar-size / 2;
    in property <brush> scrollbar-track-color: #94a3b826;
    in property <brush> scrollbar-thumb-color: #94a3b899;
    in property <brush> scrollbar-thumb-hover-color: #64748bcc;
    in property <brush> scrollbar-thumb-active-color: #64748b;
    out property <length> visible-width <=> viewport.width;
    out property <length> visible-height <=> viewport.height;
    out property <length> natural-width: content-box.preferred-width;
    out property <length> natural-height: content-box.preferred-height;
    in-out property <length> content-width: max(viewport.width, content-box.preferred-width);
    in-out property <length> content-height: max(viewport.height, content-box.preferred-height);
    in-out property <length> content-x: 0px;
    in-out property <length> content-y: 0px;
    callback scrolled;

    min-width: 0px;
    min-height: 0px;
    horizontal-stretch: 1;
    vertical-stretch: 1;

    private property <length> v-max: max(0px, root.content-height - viewport.height);
    private property <length> h-max: max(0px, root.content-width - viewport.width);
    private property <bool> has-v-overflow: root.v-max > 1px;
    private property <bool> has-h-overflow: root.h-max > 1px;
    private property <bool> can-scroll-v: root.vertical-scrolling-enabled && root.has-v-overflow;
    private property <bool> can-scroll-h: root.horizontal-scrolling-enabled && root.has-h-overflow;
    private property <bool> show-v-bar:
        (root.vertical-scrollbar-policy == ScrollBarPolicy.always-on)
        || (root.vertical-scrollbar-policy == ScrollBarPolicy.as-needed && root.has-v-overflow);
    private property <bool> show-h-bar:
        (root.horizontal-scrollbar-policy == ScrollBarPolicy.always-on)
        || (root.horizontal-scrollbar-policy == ScrollBarPolicy.as-needed && root.has-h-overflow);
    private property <length> bar-end-gap: root.scrollbar-size + 2 * root.scrollbar-margin;
    private property <length> v-track: max(0px, root.height - (root.show-h-bar ? root.bar-end-gap : 2 * root.scrollbar-margin));
    private property <length> h-track: max(0px, root.width - (root.show-v-bar ? root.bar-end-gap : 2 * root.scrollbar-margin));
    private property <length> v-thumb: !root.has-v-overflow
        ? root.v-track
        : max(min(root.scrollbar-min-thumb, root.v-track), root.v-track * (viewport.height / max(1px, root.content-height)));
    private property <length> h-thumb: !root.has-h-overflow
        ? root.h-track
        : max(min(root.scrollbar-min-thumb, root.h-track), root.h-track * (viewport.width / max(1px, root.content-width)));
    private property <length> v-travel: max(0px, root.v-track - root.v-thumb);
    private property <length> h-travel: max(0px, root.h-track - root.h-thumb);

    changed v-max => {
        root.content-y = max(-root.v-max, min(0px, root.content-y));
    }
    changed h-max => {
        root.content-x = max(-root.h-max, min(0px, root.content-x));
    }

    wheel-ta := TouchArea {
        enabled: root.enabled && (root.can-scroll-v || root.can-scroll-h);
        scroll-event(event) => {
            if (root.can-scroll-v && event.delta-y != 0px) {
                let next-y = max(-root.v-max, min(0px, root.content-y + event.delta-y));
                let next-x = (root.can-scroll-h && event.delta-x != 0px)
                    ? max(-root.h-max, min(0px, root.content-x + event.delta-x))
                    : root.content-x;
                if (next-y != root.content-y || next-x != root.content-x) {
                    root.content-y = next-y;
                    root.content-x = next-x;
                    root.scrolled();
                    return accept;
                }
            }
            if (root.can-scroll-h && event.delta-x != 0px) {
                let next-x = max(-root.h-max, min(0px, root.content-x + event.delta-x));
                if (next-x != root.content-x) {
                    root.content-x = next-x;
                    root.scrolled();
                    return accept;
                }
            }
            return reject;
        }

        viewport := Rectangle {
            clip: true;

            content-box := Rectangle {
                x: root.content-x;
                y: root.content-y;
                width: root.content-width;
                height: root.content-height;
                @children
            }
        }
    }

    if root.show-v-bar : Rectangle {
        x: root.width - self.width - root.scrollbar-margin;
        y: root.scrollbar-margin;
        width: root.scrollbar-size;
        height: root.v-track;
        border-radius: root.scrollbar-radius;
        background: (v-ta.has-hover || v-ta.pressed || root.vertical-scrollbar-policy == ScrollBarPolicy.always-on)
            ? root.scrollbar-track-color
            : transparent;

        Rectangle {
            visible: root.has-v-overflow;
            x: 0px;
            y: root.has-v-overflow ? root.v-travel * max(0.0, min(1.0, -root.content-y / root.v-max)) : 0px;
            width: parent.width;
            height: root.v-thumb;
            border-radius: root.scrollbar-radius;
            background: v-ta.pressed ? root.scrollbar-thumb-active-color : (v-ta.has-hover ? root.scrollbar-thumb-hover-color : root.scrollbar-thumb-color);
        }

        v-ta := TouchArea {
            enabled: root.enabled && root.has-v-overflow;
            property <length> press-content-y: 0px;
            property <length> press-mouse-y: 0px;
            pointer-event(event) => {
                if (event.button == PointerEventButton.left && event.kind == PointerEventKind.down) {
                    self.press-content-y = root.content-y;
                    self.press-mouse-y = self.mouse-y;
                }
            }
            moved => {
                if (self.enabled && self.pressed && root.v-travel > 0px) {
                    let next-y = -max(
                        0px,
                        min(
                            root.v-max,
                            -self.press-content-y + (self.mouse-y - self.press-mouse-y) * (root.v-max / root.v-travel)
                        )
                    );
                    if (next-y != root.content-y) {
                        root.content-y = next-y;
                        root.scrolled();
                    }
                }
            }
            scroll-event(event) => {
                if (event.delta-y != 0px) {
                    let next-y = max(-root.v-max, min(0px, root.content-y + event.delta-y));
                    if (next-y != root.content-y) {
                        root.content-y = next-y;
                        root.scrolled();
                        return accept;
                    }
                }
                return reject;
            }
        }
    }

    if root.show-h-bar : Rectangle {
        x: root.scrollbar-margin;
        y: root.height - self.height - root.scrollbar-margin;
        width: root.h-track;
        height: root.scrollbar-size;
        border-radius: root.scrollbar-radius;
        background: (h-ta.has-hover || h-ta.pressed || root.horizontal-scrollbar-policy == ScrollBarPolicy.always-on)
            ? root.scrollbar-track-color
            : transparent;

        Rectangle {
            visible: root.has-h-overflow;
            x: root.has-h-overflow ? root.h-travel * max(0.0, min(1.0, -root.content-x / root.h-max)) : 0px;
            y: 0px;
            width: root.h-thumb;
            height: parent.height;
            border-radius: root.scrollbar-radius;
            background: h-ta.pressed ? root.scrollbar-thumb-active-color : (h-ta.has-hover ? root.scrollbar-thumb-hover-color : root.scrollbar-thumb-color);
        }

        h-ta := TouchArea {
            enabled: root.enabled && root.has-h-overflow;
            property <length> press-content-x: 0px;
            property <length> press-mouse-x: 0px;
            pointer-event(event) => {
                if (event.button == PointerEventButton.left && event.kind == PointerEventKind.down) {
                    self.press-content-x = root.content-x;
                    self.press-mouse-x = self.mouse-x;
                }
            }
            moved => {
                if (self.enabled && self.pressed && root.h-travel > 0px) {
                    let next-x = -max(
                        0px,
                        min(
                            root.h-max,
                            -self.press-content-x + (self.mouse-x - self.press-mouse-x) * (root.h-max / root.h-travel)
                        )
                    );
                    if (next-x != root.content-x) {
                        root.content-x = next-x;
                        root.scrolled();
                    }
                }
            }
            scroll-event(event) => {
                if (event.delta-x != 0px) {
                    let next-x = max(-root.h-max, min(0px, root.content-x + event.delta-x));
                    if (next-x != root.content-x) {
                        root.content-x = next-x;
                        root.scrolled();
                        return accept;
                    }
                }
                return reject;
            }
        }
    }
}""",
}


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


# ---------------------------------------------------------------------------
# Collision-safe Slint identifier mapping & lexical scopes
# ---------------------------------------------------------------------------

_SLINT_KEYWORDS: frozenset[str] = frozenset(
    {
        "in",
        "out",
        "in-out",
        "private",
        "property",
        "callback",
        "function",
        "component",
        "export",
        "import",
        "from",
        "inherits",
        "struct",
        "enum",
        "global",
        "if",
        "else",
        "for",
        "return",
        "let",
        "true",
        "false",
        "root",
        "self",
        "parent",
        "animate",
        "states",
        "transitions",
        "pure",
        "public",
        "protected",
        "changed",
        "init",
        "menu",
        "as",
        "children",
        "debug",
        "easing",
        "length",
        "int",
        "float",
        "string",
        "bool",
        "color",
        "brush",
        "image",
        "angle",
        "duration",
        "percent",
        "physical-length",
        "relative-font-size",
    }
)

_WINDOW_BUILTIN_PROPS: frozenset[str] = frozenset(
    {
        "title",
        "width",
        "height",
        "x",
        "y",
        "z",
        "min-width",
        "min-height",
        "max-width",
        "max-height",
        "preferred-width",
        "preferred-height",
        "background",
        "opacity",
        "visible",
        "icon",
        "no-frame",
        "always-on-top",
        "full-screen",
        "minimized",
        "maximized",
        "default-font-family",
        "default-font-size",
        "default-font-weight",
        "resize-border-width",
        "open-link",
        "cache-rendering-hint",
    }
)

_COMPONENT_BUILTIN_PROPS: frozenset[str] = frozenset(
    {
        "width",
        "height",
        "x",
        "y",
        "z",
        "min-width",
        "min-height",
        "max-width",
        "max-height",
        "preferred-width",
        "preferred-height",
        "opacity",
        "visible",
        "background",
        "border-width",
        "border-color",
        "border-radius",
        "clip",
        "horizontal-stretch",
        "vertical-stretch",
        "row",
        "col",
        "rowspan",
        "colspan",
        "cross-axis-self-alignment",
        "layout-order",
        "cache-rendering-hint",
        "drop-shadow-offset-x",
        "drop-shadow-offset-y",
        "drop-shadow-blur",
        "drop-shadow-color",
    }
)

_SLINT_BUILTIN_TYPES: frozenset[str] = frozenset(
    {
        "app",
        "window",
        "rectangle",
        "text",
        "image",
        "toucharea",
        "focusscope",
        "flickable",
        "path",
        "verticallayout",
        "horizontallayout",
        "gridlayout",
        "flexboxlayout",
        "row",
        "button",
        "lineedit",
        "textedit",
        "combobox",
        "checkbox",
        "slider",
        "spinbox",
        "progressindicator",
        "groupbox",
        "scrollview",
        "popupwindow",
        "timer",
        "palette",
        "colorscheme",
        "scrollbarpolicy",
        "inputtype",
        "math",
        "webbutton",
        "webtextinput",
        "webselect",
        "webprogress",
        "webscrollview",
    }
)


def _norm_ident_key(name: str) -> str:
    return name.replace("_", "-").lower()


def _to_kebab_ident(raw: str, fallback: str = "item") -> str:
    s = raw.strip()
    if not s:
        return fallback
    # Split camelCase / PascalCase / acronyms and separators into lowercase kebab-case.
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1-\2", s)
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1-\2", s)
    s = re.sub(r"[^a-zA-Z0-9]+", "-", s).strip("-").lower()
    if not s:
        return fallback
    if not s[0].isalpha():
        s = f"{fallback}-{s}"
    return s


def _to_pascal_ident(raw: str, fallback: str = "Item") -> str:
    parts = [p for p in re.split(r"[^a-zA-Z0-9]+", raw.strip()) if p]
    if not parts:
        return fallback
    out = "".join(p[:1].upper() + p[1:] for p in parts)
    if not out[0].isalpha():
        out = f"{fallback}{out}"
    return out


class _ComponentScope:
    """Tracks collision-safe Slint identifiers and types for one component."""

    def __init__(self, *, is_window: bool, component_name: str) -> None:
        self.component_name = component_name
        self.is_window = is_window
        builtins = _WINDOW_BUILTIN_PROPS if is_window else _COMPONENT_BUILTIN_PROPS
        self._reserved: set[str] = {
            _norm_ident_key(k) for k in (_SLINT_KEYWORDS | builtins)
        }
        self._used: set[str] = set(self._reserved)
        self.member_names: dict[tuple[str, str], str] = {}
        self.member_types: dict[tuple[str, str], IRType] = {}
        self.const_values: dict[str, IRExpr] = {}
        self._loop_stack: list[tuple[str, str, IRType, str | None, str | None]] = []
        self._const_loop_bindings: list[tuple[str, IRExpr, IRType, str | None, int | None]] = []
        self.event_params: dict[str, tuple[str, IRType]] = {}

    def _alloc(self, raw_name: str, collision_prefix: str) -> str:
        base = _to_kebab_ident(raw_name, fallback=collision_prefix)
        if _norm_ident_key(base) in self._reserved:
            base = f"{collision_prefix}-{base}"
        candidate = base
        suffix = 2
        while _norm_ident_key(candidate) in self._used:
            candidate = f"{base}-{suffix}"
            suffix += 1
        self._used.add(_norm_ident_key(candidate))
        return candidate

    def register(
        self,
        scope: str,
        raw_name: str,
        value_type: IRType,
        collision_prefix: str,
        *,
        const_value: IRExpr | None = None,
    ) -> str:
        key = (scope, raw_name)
        if key in self.member_names:
            return self.member_names[key]
        mapped = self._alloc(raw_name, collision_prefix)
        self.member_names[key] = mapped
        self.member_types[key] = value_type
        if scope == "const" and const_value is not None:
            self.const_values[raw_name] = const_value
        return mapped

    def resolve_member(self, scope: str, raw_name: str) -> tuple[str, IRType] | None:
        key = (scope, raw_name)
        if key in self.member_names:
            return self.member_names[key], self.member_types[key]
        return None

    def push_loop(
        self, item_raw: str, item_type: IRType, index_raw: str | None
    ) -> tuple[str, str | None]:
        mapped_item = self._alloc(item_raw, "item")
        mapped_index = self._alloc(index_raw, "idx") if index_raw else None
        self._loop_stack.append(
            (item_raw, mapped_item, item_type, index_raw, mapped_index)
        )
        return mapped_item, mapped_index

    def pop_loop(self) -> None:
        if self._loop_stack:
            _, mapped_item, _, _, mapped_index = self._loop_stack.pop()
            self._used.discard(_norm_ident_key(mapped_item))
            if mapped_index:
                self._used.discard(_norm_ident_key(mapped_index))

    def push_const_loop(
        self,
        item_raw: str,
        item_expr: IRExpr,
        item_type: IRType,
        index_raw: str | None,
        index_val: int | None,
    ) -> None:
        self._const_loop_bindings.append(
            (item_raw, item_expr, item_type, index_raw, index_val)
        )

    def pop_const_loop(self) -> None:
        if self._const_loop_bindings:
            self._const_loop_bindings.pop()

    def resolve_const_loop_item(self, raw_name: str) -> tuple[IRExpr, IRType] | None:
        for item_raw, item_expr, item_type, _, _ in reversed(self._const_loop_bindings):
            if item_raw == raw_name:
                return item_expr, item_type
        return None

    def resolve_const_loop_index(self, raw_name: str) -> int | None:
        for _, _, _, idx_raw, idx_val in reversed(self._const_loop_bindings):
            if idx_raw == raw_name and idx_val is not None:
                return idx_val
        return None

    def resolve_loop_item(self, raw_name: str) -> tuple[str, IRType] | None:
        for item_raw, mapped_item, item_type, _, _ in reversed(self._loop_stack):
            if item_raw == raw_name:
                return mapped_item, item_type
        return None

    def resolve_loop_index(self, raw_name: str) -> str | None:
        for _, _, _, idx_raw, mapped_idx in reversed(self._loop_stack):
            if idx_raw == raw_name and mapped_idx is not None:
                return mapped_idx
        return None


class _DocSymbols:
    """Document-level registry for struct names, field names, and component names."""

    def __init__(self) -> None:
        self._used_types: set[str] = set(_SLINT_BUILTIN_TYPES)
        self.struct_names: dict[str, str] = {}
        self.struct_defs: dict[str, IRStruct] = {}
        self.struct_fields: dict[str, dict[str, str]] = {}
        self.struct_field_types: dict[str, dict[str, IRType]] = {}
        self.component_names: dict[str, str] = {}
        self.component_defs: dict[str, IRComponent] = {}
        self.component_scopes: dict[str, _ComponentScope] = {}

    def _alloc_type(self, raw_name: str, fallback: str) -> str:
        base = _to_pascal_ident(raw_name, fallback=fallback)
        candidate = base
        suffix = 2
        while candidate.lower() in self._used_types:
            candidate = f"{base}{suffix}"
            suffix += 1
        self._used_types.add(candidate.lower())
        return candidate

    def register_struct(self, ir_struct: IRStruct) -> str:
        if ir_struct.name in self.struct_names:
            return self.struct_names[ir_struct.name]
        slint_name = self._alloc_type(ir_struct.name, "WebStruct")
        self.struct_names[ir_struct.name] = slint_name
        self.struct_defs[ir_struct.name] = ir_struct
        used_fields: set[str] = {_norm_ident_key(k) for k in _SLINT_KEYWORDS}
        field_map: dict[str, str] = {}
        field_types: dict[str, IRType] = {}
        for f in ir_struct.fields:
            base = _to_kebab_ident(f.name, fallback="field")
            if _norm_ident_key(base) in used_fields and base in {
                k for k in _SLINT_KEYWORDS
            }:
                base = f"field-{base}"
            cand = base
            idx = 2
            while _norm_ident_key(cand) in used_fields:
                cand = f"{base}-{idx}"
                idx += 1
            used_fields.add(_norm_ident_key(cand))
            field_map[f.name] = cand
            field_types[f.name] = f.field_type
        self.struct_fields[ir_struct.name] = field_map
        self.struct_field_types[ir_struct.name] = field_types
        return slint_name

    def register_component(self, ir_comp: IRComponent) -> str:
        if ir_comp.name in self.component_names:
            return self.component_names[ir_comp.name]
        slint_name = self._alloc_type(ir_comp.name, "WebComponent")
        self.component_names[ir_comp.name] = slint_name
        self.component_defs[ir_comp.name] = ir_comp
        scope = _ComponentScope(is_window=False, component_name=slint_name)
        for p in ir_comp.props:
            scope.register("prop", p.name, p.value_type, "prop")
        for s in ir_comp.state:
            scope.register("state", s.name, s.value_type, "state")
        for d in ir_comp.derived:
            scope.register("derived", d.name, d.value_type, "derived")
        for c in ir_comp.constants:
            scope.register("const", c.name, c.value_type, "const", const_value=c.value)
        for cb in ir_comp.callbacks:
            scope.register("callback", cb.name, IRType.void(), "cb")
        self.component_scopes[ir_comp.name] = scope
        return slint_name


DEFAULT_MIN_WINDOW_WIDTH = "320px"
DEFAULT_MIN_WINDOW_HEIGHT = "240px"


class _UnsetType:
    def __repr__(self) -> str:
        return "UNSET"


UNSET = _UnsetType()


@dataclass(frozen=True)
class WindowConstraints:
    """Native Slint Window size constraints.

    Priority order:
      1. Explicit field values (pass a px string/number to override, or None to disable)
      2. Applicable root-level CSS constraints on <body> (min-/max-width/height)
      3. Translator defaults (min-width: 320px, min-height: 240px; max-* unrestricted)

    Use `WindowConstraints(use_defaults=False)` to keep CSS <body> constraints without
    default minimums, or `WindowConstraints.unconstrained()` to disable all constraints.
    """

    min_width: str | int | float | None | _UnsetType = UNSET
    min_height: str | int | float | None | _UnsetType = UNSET
    max_width: str | int | float | None | _UnsetType = UNSET
    max_height: str | int | float | None | _UnsetType = UNSET
    use_defaults: bool = True

    @classmethod
    def unconstrained(cls) -> WindowConstraints:
        return cls(
            min_width=None,
            min_height=None,
            max_width=None,
            max_height=None,
            use_defaults=False,
        )


def _format_window_dim(val: str | int | float) -> str:
    if isinstance(val, bool):
        raise ValueError(f"invalid window constraint value: {val!r}")
    if isinstance(val, (int, float)):
        if val < 0:
            raise ValueError(f"window constraint cannot be negative: {val}")
        return f"{int(val)}px" if float(val).is_integer() else f"{val:g}px"
    s = val.strip()
    if not s:
        raise ValueError("window constraint string cannot be empty")
    low = s.lower()
    if low in ("auto", "none", "min-content", "max-content") or low.startswith("fit-content"):
        raise ValueError(f"unsupported window constraint value: {val!r}")
    if _is_percent(s):
        raise ValueError(f"percentage window constraint is not supported: {val!r}")
    if re.match(r"^\d+(?:\.\d+)?$", s):
        return f"{s}px"
    return s


def _is_intrinsic_keyword(val: str) -> bool:
    low = val.strip().lower()
    return low in ("min-content", "max-content", "fit-content") or (
        low.startswith("fit-content(") and low.endswith(")")
    )


def _is_definite_length(val: str | None, parent_definite: bool) -> bool:
    if not val:
        return False
    low = val.strip().lower()
    if (
        not low
        or low in ("auto", "none", "initial", "inherit")
        or _is_intrinsic_keyword(low)
    ):
        return False
    if _is_percent(low):
        return parent_definite
    if "root.width" in low or "root.height" in low:
        return True
    if parse_px(low) is not None:
        return True
    if "parent.width" in low or "parent.height" in low:
        return parent_definite
    return False


@dataclass
class _ConvertContext:
    imports: set[str]
    callbacks: set[str]
    diagnostics: list[Diagnostic]
    helpers: set[str] = field(default_factory=set)
    warned_media: set[str] = field(default_factory=set)
    id_counter: int = 0
    in_grid_cell: bool = False
    parent_definite_width: bool = True
    parent_definite_height: bool = False
    symbols: _DocSymbols | None = None
    scope: _ComponentScope | None = None
    mutated_properties: set[str] = field(default_factory=set)

    def next_id(self, prefix: str) -> str:
        self.id_counter += 1
        return f"{prefix}-{self.id_counter}"


@dataclass
class _GridTrack:
    kind: Literal["fr", "px", "percent", "minmax", "auto", "min-content", "max-content"]
    value: str
    min_value: str | None = None
    max_value: str | None = None


@dataclass
class _GridPlacement:
    col: int
    row: int
    colspan: int = 1
    rowspan: int = 1


def _escape_literal(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _collect_options(node: IRNode) -> list[str]:
    options: list[str] = []
    for child in node.children:
        if not isinstance(child, IRNode):
            continue
        if child.tag == "option":
            options.append(child.text)
        else:
            options.extend(_collect_options(child))
    return options


def _is_nonzero_length(val: str | None) -> bool:
    if val is None:
        return False
    low = val.strip().lower()
    return low not in _ZERO_VALUES and low != "auto" and low != "none"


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


def _is_percent(val: str) -> bool:
    return bool(re.match(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)%$", val.strip()))


def _resolve_percent_for_length(val: str, slint_prop: str) -> str:
    stripped = val.strip()
    m = re.match(r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+))%$", stripped)
    if not m:
        return stripped
    num = float(m.group(1))
    axis = "parent.height" if slint_prop in _VERTICAL_LENGTH_PROPS else "parent.width"
    if num == 100:
        return axis
    return f"{axis} * {num / 100.0:g}"


def _reconcile_dimension_constraints(node: SlintNode) -> None:
    """Avoid conflicting fixed width/height alongside min/max/stretch constraints."""
    names = {p.name for p in node.properties}
    h_stretch = _get_prop_value(node, "horizontal-stretch")
    v_stretch = _get_prop_value(node, "vertical-stretch")

    has_h_conflict = (
        "width" in names
        and (
            "min-width" in names
            or "max-width" in names
            or (h_stretch is not None and h_stretch not in ("0", "0.0"))
        )
    )
    if has_h_conflict:
        new_props: list[SlintProperty] = []
        has_pref_w = "preferred-width" in names
        for prop in node.properties:
            if prop.name == "width":
                if not has_pref_w:
                    new_props.append(
                        SlintProperty("preferred-width", prop.value, prop.kind)
                    )
            else:
                new_props.append(prop)
        node.properties = new_props

    has_v_conflict = (
        "height" in names
        and (
            "min-height" in names
            or "max-height" in names
            or (v_stretch is not None and v_stretch not in ("0", "0.0"))
        )
    )
    if has_v_conflict:
        new_props = []
        has_pref_h = "preferred-height" in names
        for prop in node.properties:
            if prop.name == "height":
                if not has_pref_h:
                    new_props.append(
                        SlintProperty("preferred-height", prop.value, prop.kind)
                    )
            else:
                new_props.append(prop)
        node.properties = new_props


def _sanitize_layout_child_sizing(child_node: SlintNode, layout_type: str) -> None:
    """Remove circular 100%/parent.* width/height directly inside Slint layouts."""
    if layout_type not in ("VerticalLayout", "HorizontalLayout", "GridLayout", "FlexboxLayout"):
        return

    updated: list[SlintProperty] = []
    dropped_w = False
    dropped_h = False

    for prop in child_node.properties:
        if not isinstance(prop.value, str):
            updated.append(prop)
            continue
        val = prop.value.strip()
        if prop.name == "width" and (
            val == "100%" or val == "parent.width"
        ):
            dropped_w = True
            continue
        if prop.name == "height" and (
            val == "100%" or val == "parent.height"
        ):
            dropped_h = True
            continue
        updated.append(prop)

    child_node.properties = updated
    if dropped_w and layout_type == "HorizontalLayout":
        if _get_prop_value(child_node, "horizontal-stretch") is None:
            child_node.properties.append(
                SlintProperty("horizontal-stretch", "1", "raw")
            )
    if dropped_h and layout_type == "VerticalLayout":
        if _get_prop_value(child_node, "vertical-stretch") is None:
            child_node.properties.append(
                SlintProperty("vertical-stretch", "1", "raw")
            )


def _merge_text_wrap_props(
    props: list[SlintProperty], text_props: list[SlintProperty]
) -> tuple[list[SlintProperty], list[SlintProperty]]:
    """Remove redundant default wrap: no-wrap and duplicate wrap bindings on Text."""
    css_wrap = next((p for p in text_props if p.name == "wrap"), None)
    if css_wrap is None:
        return props, text_props

    # Omit CSS-originated default wrap: no-wrap (Text defaults to no-wrap in Slint)
    # and clear any element-default wrap: word-wrap that it overrides.
    if css_wrap.value == "no-wrap":
        props = [p for p in props if p.name != "wrap"]
        text_props = [p for p in text_props if p.name != "wrap"]
    elif css_wrap.value == "word-wrap" and any(
        p.name == "wrap" and p.value == "word-wrap" for p in props
    ):
        text_props = [p for p in text_props if p.name != "wrap"]
    return props, text_props


def _default_fallback_for_slint_prop(slint_prop: str) -> str:
    if slint_prop in ("background", "border-color", "drop-shadow-color"):
        return "transparent"
    if slint_prop == "color":
        return "#000000"
    if slint_prop == "opacity":
        return "1.0"
    if slint_prop == "font-weight":
        return "400"
    if slint_prop == "font-italic":
        return "false"
    if slint_prop == "visible":
        return "true"
    if slint_prop == "alignment":
        return "start"
    if slint_prop == "cross-axis-alignment":
        return "stretch"
    if slint_prop == "cross-axis-line-alignment":
        return "stretch"
    if slint_prop == "cross-axis-self-alignment":
        return "auto"
    if slint_prop == "flex-direction":
        return "row"
    if slint_prop == "flex-wrap":
        return "no-wrap"
    if slint_prop == "layout-order":
        return "0"
    if slint_prop == "horizontal-alignment":
        return "left"
    if slint_prop == "vertical-alignment":
        return "top"
    if slint_prop == "horizontal-stretch" or slint_prop == "vertical-stretch":
        return "0"
    return "0px"


def _apply_text_transform(text: str, transform: str | None) -> str:
    if not transform:
        return text
    low = transform.strip().lower()
    if low == "uppercase":
        return text.upper()
    if low == "lowercase":
        return text.lower()
    if low == "capitalize":
        return text.title()
    return text


def _split_top_level_spaces(text: str) -> list[str]:
    tokens: list[str] = []
    cur: list[str] = []
    depth = 0
    for ch in text.strip():
        if ch == "(":
            depth += 1
            cur.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            cur.append(ch)
        elif ch.isspace() and depth == 0:
            if cur:
                tokens.append("".join(cur))
                cur = []
        else:
            cur.append(ch)
    if cur:
        tokens.append("".join(cur))
    return tokens


def _split_top_level_commas(text: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    depth = 0
    for ch in text:
        if ch == "(":
            depth += 1
            cur.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            cur.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if cur or parts:
        parts.append("".join(cur).strip())
    return parts


def _parse_fr_number(tok: str | None) -> float | None:
    if not tok:
        return None
    s = tok.strip()
    if not s.lower().endswith("fr"):
        return None
    num_str = s[:-2].strip()
    if not num_str:
        return 1.0
    try:
        val = float(num_str)
    except ValueError:
        return None
    return val if val >= 0.0 else None


def _format_stretch(val: float) -> str:
    if val <= 0.0:
        return "0"
    if abs(val - round(val)) < 1e-6:
        return str(int(round(val)))
    return f"{val:.6f}".rstrip("0").rstrip(".")


def _normalize_track_bound(tok: str) -> str:
    s = tok.strip()
    if s == "0":
        return "0px"
    return s


def _parse_single_track(token: str) -> _GridTrack:
    tok = token.strip()
    low = tok.lower()
    fr_num = _parse_fr_number(tok)
    if fr_num is not None:
        return _GridTrack(kind="fr", value=_format_stretch(fr_num))
    if low.startswith("minmax(") and low.endswith(")"):
        inner = tok[7:-1]
        parts = _split_top_level_commas(inner)
        if len(parts) == 2:
            return _GridTrack(
                kind="minmax",
                value=tok,
                min_value=_normalize_track_bound(parts[0]),
                max_value=_normalize_track_bound(parts[1]),
            )
    if low.startswith("fit-content(") and low.endswith(")"):
        bound = _normalize_track_bound(tok[12:-1])
        return _GridTrack(
            kind="minmax",
            value=tok,
            min_value="min-content",
            max_value=bound,
        )
    if low == "min-content":
        return _GridTrack(kind="min-content", value="min-content")
    if low == "max-content":
        return _GridTrack(kind="max-content", value="max-content")
    if low == "auto":
        return _GridTrack(kind="auto", value="auto")
    if _is_percent(tok):
        return _GridTrack(kind="percent", value=tok)
    if parse_px(tok) is not None:
        return _GridTrack(kind="px", value=_normalize_track_bound(tok))
    return _GridTrack(kind="auto", value=tok)


def _parse_grid_tracks(
    template: str,
    child_count: int,
    diagnostics: list[Diagnostic],
    tag_name: str,
) -> list[_GridTrack]:
    stripped = template.strip()
    low = stripped.lower()
    if not stripped or low == "none":
        return []
    if "subgrid" in low:
        diagnostics.append(
            Diagnostic(
                level="info",
                message="grid subgrid is not natively supported; using implicit tracks",
                tag=tag_name,
            )
        )
        return []

    tracks: list[_GridTrack] = []
    for tok in _split_top_level_spaces(stripped):
        if tok.startswith("[") and tok.endswith("]"):
            continue
        m = re.match(r"^repeat\(\s*([^,]+)\s*,\s*(.+)\s*\)$", tok, flags=re.IGNORECASE)
        if m:
            count_raw = m.group(1).strip().lower()
            inner_tracks = [
                _parse_single_track(t)
                for t in _split_top_level_spaces(m.group(2))
                if not (t.startswith("[") and t.endswith("]"))
            ]
            if count_raw.isdigit():
                tracks.extend(inner_tracks * int(count_raw))
            elif count_raw in ("auto-fit", "auto-fill"):
                diagnostics.append(
                    Diagnostic(
                        level="info",
                        message=f"grid repeat({count_raw}) approximated with fixed column count",
                        tag=tag_name,
                    )
                )
                inferred = max(1, min(4, child_count or 1))
                if inner_tracks:
                    for _ in range(inferred):
                        tracks.append(inner_tracks[0])
            else:
                tracks.extend(inner_tracks)
        else:
            tracks.append(_parse_single_track(tok))
    return tracks


def _track_fr_weight(track: _GridTrack) -> float:
    if track.kind == "fr":
        try:
            return max(0.0, float(track.value))
        except ValueError:
            return 0.0
    if track.kind == "minmax":
        fr_v = _parse_fr_number(track.max_value)
        if fr_v is not None:
            return fr_v
    return 0.0


def _compute_track_cell_props(
    tracks: list[_GridTrack],
    track_index: int,
    axis: Literal["h", "v"],
    auto_tracks: list[_GridTrack] | None = None,
    has_definite_axis_size: bool = False,
) -> dict[str, str]:
    extras = auto_tracks or []
    if track_index < len(tracks):
        track = tracks[track_index]
    elif extras:
        track = extras[(track_index - len(tracks)) % len(extras)]
    else:
        return {}

    all_tracks = [*tracks, *extras]
    max_fr = max((_track_fr_weight(t) for t in all_tracks), default=0.0)
    has_any_fr = max_fr > 0.0

    if axis == "h":
        size_p, min_p, max_p, pref_p, stretch_p = (
            "width",
            "min-width",
            "max-width",
            "preferred-width",
            "horizontal-stretch",
        )
    else:
        size_p, min_p, max_p, pref_p, stretch_p = (
            "height",
            "min-height",
            "max-height",
            "preferred-height",
            "vertical-stretch",
        )

    allow_zero_pref = (axis == "h") or has_definite_axis_size
    out: dict[str, str] = {}

    if track.kind == "fr":
        fr_val = _track_fr_weight(track)
        out[stretch_p] = _format_stretch(fr_val / max_fr) if max_fr > 0.0 else "1"
        if allow_zero_pref:
            out[min_p] = "0px"
            out[pref_p] = "0px"
    elif track.kind == "px":
        out[size_p] = track.value
        out[stretch_p] = "0"
    elif track.kind == "percent":
        out[size_p] = track.value
        out[stretch_p] = "0"
    elif track.kind == "minmax":
        min_v = track.min_value or ""
        max_v = track.max_value or ""
        max_fr_v = _parse_fr_number(max_v)
        min_is_px = parse_px(min_v) is not None
        min_is_pct = _is_percent(min_v)
        max_is_px = parse_px(max_v) is not None
        max_is_pct = _is_percent(max_v)

        if max_fr_v is not None:
            out[stretch_p] = _format_stretch(max_fr_v / max_fr) if max_fr > 0.0 else "1"
            if min_is_px:
                out[min_p] = min_v
                if axis == "h" or has_definite_axis_size:
                    out[pref_p] = min_v
            elif min_is_pct:
                out[pref_p] = min_v
            elif min_v.lower() in ("auto", "min-content") and allow_zero_pref:
                out[pref_p] = "0px"
        elif max_is_px or max_is_pct:
            if min_is_px:
                out[min_p] = min_v
            if max_is_px:
                out[max_p] = max_v
                if min_v.lower() == "min-content" and axis == "h":
                    out[pref_p] = "0px"
                else:
                    out[pref_p] = max_v
            else:
                out[pref_p] = max_v
            out[stretch_p] = "0" if has_any_fr else "1"
        else:
            if min_is_px:
                out[min_p] = min_v
            elif min_is_pct:
                out[pref_p] = min_v
            out[stretch_p] = "0" if has_any_fr else "1"
    elif track.kind == "auto":
        if has_any_fr:
            out[stretch_p] = "0"
    elif track.kind == "min-content":
        out[stretch_p] = "0"
        if axis == "h":
            out[pref_p] = "0px"
    elif track.kind == "max-content":
        out[stretch_p] = "0"

    return out


def _parse_span_spec(
    shorthand: str | None,
    start_prop: str | None,
    end_prop: str | None,
    track_count: int,
) -> tuple[int | None, int]:
    """Return (0-based start index or None for auto, span >= 1)."""
    s_raw = start_prop.strip() if start_prop else None
    e_raw = end_prop.strip() if end_prop else None
    if shorthand:
        parts = [p.strip() for p in shorthand.split("/", 1)]
        s_raw = parts[0] if parts[0] else s_raw
        if len(parts) == 2 and parts[1]:
            e_raw = parts[1]

    start: int | None = None
    span = 1

    if s_raw:
        if s_raw.lower().startswith("span"):
            m = re.search(r"(\d+)", s_raw)
            if m:
                span = max(1, int(m.group(1)))
        elif re.match(r"^-?\d+$", s_raw):
            num = int(s_raw)
            if num > 0:
                start = num - 1
            elif num < 0 and track_count > 0:
                start = max(0, track_count + 1 + num)

    if e_raw:
        if e_raw.lower().startswith("span"):
            m = re.search(r"(\d+)", e_raw)
            if m:
                span = max(1, int(m.group(1)))
        elif re.match(r"^-?\d+$", e_raw):
            end_num = int(e_raw)
            if end_num == -1 and track_count > 0:
                s_idx = start if start is not None else 0
                span = max(1, track_count - s_idx)
            elif end_num > 0:
                end_idx = end_num - 1
                if start is not None:
                    span = max(1, end_idx - start)
                else:
                    start = max(0, end_idx - 1)
            elif end_num < 0 and track_count > 0:
                end_idx = track_count + 1 + end_num
                s_idx = start if start is not None else 0
                span = max(1, end_idx - s_idx)

    return start, span


def _compute_grid_placements(
    children: list[IRNode],
    col_count: int,
    row_count: int = 0,
    auto_flow: str = "row",
    child_style_overrides: dict[int, dict[str, str]] | None = None,
) -> list[_GridPlacement]:
    """Place grid items following CSS Grid §8.5 multi-pass ordering.

    Pass 1: definite row AND definite column
    Pass 2: definite row only (auto column)
    Pass 3: definite column only (auto row)
    Pass 4: auto-placed items (row/column cursor, or (0, 0) in dense mode)
    """
    cols = max(1, col_count)
    rows = max(1, row_count) if row_count > 0 else 0
    flow_low = auto_flow.strip().lower()
    is_col_flow = "column" in flow_low
    is_dense = "dense" in flow_low
    occupied: set[tuple[int, int]] = set()
    cursor_row = 0
    cursor_col = 0
    placements: list[_GridPlacement | None] = [None] * len(children)

    def _fits(r0: int, c0: int, rspan: int, cspan: int) -> bool:
        return not any(
            (r0 + dr, c0 + dc) in occupied
            for dr in range(rspan)
            for dc in range(cspan)
        )

    def _mark(r0: int, c0: int, rspan: int, cspan: int) -> None:
        for dr in range(rspan):
            for dc in range(cspan):
                occupied.add((r0 + dr, c0 + dc))

    parsed_specs: list[tuple[int, int | None, int, int | None, int]] = []
    for idx, child in enumerate(children):
        cs = child.styles
        if child_style_overrides and idx in child_style_overrides:
            cs = {**cs, **child_style_overrides[idx]}
        col_start, colspan = _parse_span_spec(
            cs.get("grid-column"),
            cs.get("grid-column-start"),
            cs.get("grid-column-end"),
            cols,
        )
        row_start, rowspan = _parse_span_spec(
            cs.get("grid-row"),
            cs.get("grid-row-start"),
            cs.get("grid-row-end"),
            rows,
        )
        if not is_col_flow or col_count > 0:
            colspan = min(colspan, cols)
        if is_col_flow and rows > 0:
            rowspan = min(rowspan, rows)
        parsed_specs.append((idx, col_start, colspan, row_start, rowspan))

    # Pass 1: definite row AND definite column.
    for idx, col_start, colspan, row_start, rowspan in parsed_specs:
        if col_start is not None and row_start is not None:
            r, c = row_start, col_start
            _mark(r, c, rowspan, colspan)
            placements[idx] = _GridPlacement(col=c, row=r, colspan=colspan, rowspan=rowspan)

    # Pass 2: definite row only.
    for idx, col_start, colspan, row_start, rowspan in parsed_specs:
        if placements[idx] is not None:
            continue
        if row_start is not None and col_start is None:
            r = row_start
            c = 0
            while not _fits(r, c, rowspan, colspan):
                c += 1
            _mark(r, c, rowspan, colspan)
            placements[idx] = _GridPlacement(col=c, row=r, colspan=colspan, rowspan=rowspan)

    # Pass 3: definite column only.
    for idx, col_start, colspan, row_start, rowspan in parsed_specs:
        if placements[idx] is not None:
            continue
        if col_start is not None and row_start is None:
            r = 0 if is_dense else cursor_row
            c = col_start
            while not _fits(r, c, rowspan, colspan):
                r += 1
            _mark(r, c, rowspan, colspan)
            placements[idx] = _GridPlacement(col=c, row=r, colspan=colspan, rowspan=rowspan)

    # Pass 4: auto-placed items.
    for idx, col_start, colspan, row_start, rowspan in parsed_specs:
        if placements[idx] is not None:
            continue
        if is_col_flow:
            max_rows = rows if rows > 0 else max(1, len(children))
            r, c = (0, 0) if is_dense else (cursor_row, cursor_col)
            while True:
                if r + rowspan > max_rows:
                    c += 1
                    r = 0
                if _fits(r, c, rowspan, colspan):
                    break
                r += 1
            if not is_dense:
                cursor_row = r + rowspan
                cursor_col = c
                if cursor_row >= max_rows:
                    cursor_col += 1
                    cursor_row = 0
        else:
            r, c = (0, 0) if is_dense else (cursor_row, cursor_col)
            while True:
                if c + colspan > cols:
                    r += 1
                    c = 0
                if _fits(r, c, rowspan, colspan):
                    break
                c += 1
            if not is_dense:
                cursor_row = r
                cursor_col = c + colspan
                if cursor_col >= cols:
                    cursor_row += 1
                    cursor_col = 0
        _mark(r, c, rowspan, colspan)
        placements[idx] = _GridPlacement(col=c, row=r, colspan=colspan, rowspan=rowspan)

    return [p for p in placements if p is not None]


def _infer_wrap_columns(children: list[IRNode]) -> int | None:
    for child in children:
        basis = child.styles.get("flex-basis") or child.styles.get("width") or ""
        m = re.match(r"^(\d+(?:\.\d+)?)%$", basis.strip())
        if m:
            pct = float(m.group(1))
            if 0 < pct <= 100:
                return max(1, int(round(100.0 / pct)))
    return None


def _extract_primary_font(raw_family: str) -> str:
    first = raw_family.split(",", 1)[0].strip()
    if len(first) >= 2 and first[0] == first[-1] and first[0] in ('"', "'"):
        first = first[1:-1]
    return first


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


def _map_cross_align_value(
    raw: str,
    allow_auto: bool,
    prop_name: str,
    tag_name: str,
    ctx: _ConvertContext,
) -> str | None:
    low = raw.strip().lower()
    if low == "stretch":
        return "stretch"
    if low in ("flex-start", "start"):
        return "start"
    if low in ("flex-end", "end"):
        return "end"
    if low == "center":
        return "center"
    if low == "auto" and allow_auto:
        return "auto"
    if low == "baseline":
        ctx.diagnostics.append(
            Diagnostic(
                level="info",
                message=f"{prop_name}: baseline approximated as start on <{tag_name}>",
                tag=tag_name,
            )
        )
        return "start"
    return None


def _map_flex_wrap_value(raw: str | None) -> str | None:
    if not raw:
        return None
    low = raw.strip().lower()
    if low == "nowrap":
        return "no-wrap"
    if low == "wrap":
        return "wrap"
    if low == "wrap-reverse":
        return "wrap-reverse"
    return None


def _apply_wrap_to_flex_column_text(node: IRNode, slint_node: SlintNode) -> None:
    """Allow direct non-nowrap Text children of a flexible column to wrap cleanly."""
    if slint_node.element not in ("VerticalLayout", "FlexboxLayout"):
        return
    if _get_prop_value(slint_node, "min-width") is None:
        _set_or_replace_prop(slint_node, SlintProperty("min-width", "0px", "raw"))
    text_children_ir = [
        c
        for c in node.children
        if isinstance(c, IRNode) and (c.role == "text" or c.role == "text_node")
    ]
    text_children_slint = [
        c
        for c in slint_node.children
        if isinstance(c, SlintNode) and c.element == "Text"
    ]
    for ir_child, s_child in zip(text_children_ir, text_children_slint):
        ws = ir_child.styles.get("white-space", "").strip().lower()
        if ws in ("nowrap", "pre"):
            continue
        if _get_prop_value(s_child, "wrap") is None:
            _set_or_replace_prop(s_child, SlintProperty("wrap", "word-wrap", "raw"))


def _has_wrapping_flex_descendant(node: IRNode) -> bool:
    for child in node.children:
        if isinstance(child, IRConditionalNode):
            for sub in (*child.then_children, *child.else_children):
                if isinstance(sub, IRNode) and _has_wrapping_flex_descendant(sub):
                    return True
            continue
        if isinstance(child, IRRepeatNode):
            if isinstance(child.template, IRNode) and _has_wrapping_flex_descendant(
                child.template
            ):
                return True
            continue
        if not isinstance(child, IRNode):
            continue
        if child.styles.get("flex-wrap", "").strip().lower() in ("wrap", "wrap-reverse"):
            return True
        if any(
            rs.get("flex-wrap", "").strip().lower() in ("wrap", "wrap-reverse")
            for _, rs in child.responsive_styles
        ):
            return True
        if _has_wrapping_flex_descendant(child):
            return True
    return False


def _margin_auto_clear_conditions(
    child_resp: list[tuple[str, dict[str, str]]],
    margin_prop: str,
) -> list[str]:
    return [
        cond
        for cond, rs in child_resp
        if margin_prop in rs and rs[margin_prop].strip().lower() != "auto"
    ]


class SlintConverter:
    def __init__(
        self,
        registry: Registry | None = None,
        window_constraints: WindowConstraints | None = None,
    ):
        self.registry = registry or Registry()
        self.window_constraints = window_constraints

    def _ir_type_to_slint(self, ir_type: IRType, ctx: _ConvertContext) -> str:
        if ir_type.kind in ("int", "float", "string", "bool", "color", "length", "image"):
            return ir_type.kind
        if ir_type.kind == "list":
            elem = (
                self._ir_type_to_slint(ir_type.element_type, ctx)
                if ir_type.element_type is not None
                else "string"
            )
            return f"[{elem}]"
        if ir_type.kind == "struct":
            if ctx.symbols and ir_type.struct_name in ctx.symbols.struct_names:
                return ctx.symbols.struct_names[ir_type.struct_name]
            ctx.diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=f"unknown struct type '{ir_type.struct_name}'; falling back to string",
                )
            )
            return "string"
        if ir_type.kind == "unknown":
            ctx.diagnostics.append(
                Diagnostic(
                    level="warning",
                    message="unknown IR type encountered; falling back to string",
                )
            )
        return "string"

    def _default_literal_for_type(self, ir_type: IRType) -> str:
        if ir_type.kind == "int":
            return "0"
        if ir_type.kind == "float":
            return "0.0"
        if ir_type.kind == "bool":
            return "false"
        if ir_type.kind == "color":
            return "#000000"
        if ir_type.kind == "length":
            return "0px"
        if ir_type.kind == "list":
            return "[]"
        if ir_type.kind == "struct":
            return "{}"
        return '""'

    def _resolve_field_path(
        self,
        base_expr: str,
        base_type: IRType,
        field_path: tuple[str, ...],
        ctx: _ConvertContext,
    ) -> tuple[str, IRType]:
        cur_expr = base_expr
        cur_type = base_type
        for field_name in field_path:
            if cur_type.kind == "struct" and ctx.symbols and cur_type.struct_name:
                fmap = ctx.symbols.struct_fields.get(cur_type.struct_name, {})
                ftypes = ctx.symbols.struct_field_types.get(cur_type.struct_name, {})
                if field_name in fmap:
                    cur_expr = f"{cur_expr}.{fmap[field_name]}"
                    cur_type = ftypes.get(field_name, IRType.unknown())
                    continue
                ctx.diagnostics.append(
                    Diagnostic(
                        level="warning",
                        message=f"unknown field '{field_name}' on struct '{cur_type.struct_name}'",
                    )
                )
            cur_expr = f"{cur_expr}.{_to_kebab_ident(field_name, 'field')}"
            cur_type = IRType.unknown()
        return cur_expr, cur_type

    def _coerce_to_slint_string(
        self, expr_str: str, expr_type: IRType
    ) -> str:
        if expr_type.kind == "string":
            return expr_str
        return f'"\\{{{expr_str}}}"'

    def _lower_expr_as_string(self, expr: IRExpr, ctx: _ConvertContext) -> str:
        if isinstance(expr, IRLiteralExpr) and expr.value_type.kind == "string":
            return f'"{_escape_literal(str(expr.value or ""))}"'
        val, vtype = self._lower_expr(expr, ctx)
        return self._coerce_to_slint_string(val, vtype)

    def _lower_template_part(self, expr: IRExpr, ctx: _ConvertContext) -> str:
        val, vtype = self._lower_expr(expr, ctx)
        if vtype.kind == "string" and val.startswith('"') and val.endswith('"') and "\\{" not in val:
            return val[1:-1]
        return f"\\{{{val}}}"

    def _lower_expr(
        self, expr: IRExpr, ctx: _ConvertContext, *, top_level: bool = True
    ) -> tuple[str, IRType]:
        if isinstance(expr, IRLiteralExpr):
            vt = expr.value_type
            if expr.value is None:
                if vt.kind not in ("void", "unknown"):
                    ctx.diagnostics.append(
                        Diagnostic(
                            level="warning",
                            message=f"null literal used for typed value '{vt.kind}'; using default fallback",
                        )
                    )
                return self._default_literal_for_type(vt), vt
            if vt.kind == "bool":
                return ("true" if expr.value else "false"), vt
            if vt.kind == "int":
                return str(int(expr.value)), vt
            if vt.kind == "float":
                num = float(expr.value)
                return f"{num:g}", vt
            if vt.kind == "string":
                return f'"{_escape_literal(str(expr.value))}"', vt
            if vt.kind in ("color", "length"):
                return str(expr.value), vt
            return f'"{_escape_literal(str(expr.value))}"', IRType.string()

        if isinstance(expr, IRAssetExpr):
            return f'@image-url("{_escape_literal(expr.path)}")', IRType.image()

        if isinstance(expr, IRStructLiteralExpr):
            s_type = IRType.struct_ref(expr.struct_name)
            fmap = (
                ctx.symbols.struct_fields.get(expr.struct_name, {})
                if ctx.symbols
                else {}
            )
            parts: list[str] = []
            for k, v in expr.fields.items():
                mapped_k = fmap.get(k, _to_kebab_ident(k, "field"))
                v_str, _ = self._lower_expr(v, ctx)
                parts.append(f"{mapped_k}: {v_str}")
            return "{ " + ", ".join(parts) + " }", s_type

        if isinstance(expr, IRListLiteralExpr):
            items_out: list[str] = []
            elem_type = expr.element_type
            for item in expr.items:
                item_str, item_t = self._lower_expr(item, ctx)
                items_out.append(item_str)
                if elem_type is None:
                    elem_type = item_t
            return "[" + ", ".join(items_out) + "]", IRType.list_of(
                elem_type or IRType.unknown()
            )

        if isinstance(expr, IRVarRefExpr):
            scope = ctx.scope
            if scope is not None:
                if expr.scope == "event":
                    ev = scope.event_params.get(expr.name)
                    if ev is not None:
                        return self._resolve_field_path(
                            ev[0], ev[1], expr.field_path, ctx
                        )
                elif expr.scope == "loop_item":
                    const_item = scope.resolve_const_loop_item(expr.name)
                    if const_item is not None:
                        c_expr, c_type = const_item
                        if expr.field_path and isinstance(c_expr, IRStructLiteralExpr):
                            cur_e: IRExpr = c_expr
                            cur_t = c_type
                            matched_all = True
                            for f_name in expr.field_path:
                                if (
                                    isinstance(cur_e, IRStructLiteralExpr)
                                    and f_name in cur_e.fields
                                ):
                                    cur_e = cur_e.fields[f_name]
                                    if ctx.symbols and cur_t.struct_name:
                                        cur_t = ctx.symbols.struct_field_types.get(
                                            cur_t.struct_name, {}
                                        ).get(f_name, IRType.unknown())
                                else:
                                    matched_all = False
                                    break
                            if matched_all:
                                return self._lower_expr(cur_e, ctx)
                        base_s, base_t = self._lower_expr(c_expr, ctx)
                        return self._resolve_field_path(
                            base_s, base_t, expr.field_path, ctx
                        )
                    loop_item = scope.resolve_loop_item(expr.name)
                    if loop_item is not None:
                        return self._resolve_field_path(
                            loop_item[0], loop_item[1], expr.field_path, ctx
                        )
                elif expr.scope == "loop_index":
                    const_idx = scope.resolve_const_loop_index(expr.name)
                    if const_idx is not None:
                        return str(const_idx), IRType.int()
                    loop_idx = scope.resolve_loop_index(expr.name)
                    if loop_idx is not None:
                        return loop_idx, IRType.int()
                else:
                    resolved = scope.resolve_member(expr.scope, expr.name)
                    if resolved is not None:
                        return self._resolve_field_path(
                            f"root.{resolved[0]}", resolved[1], expr.field_path, ctx
                        )
            ctx.diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=f"unresolved {expr.scope} reference '{expr.name}'",
                )
            )
            return '""', IRType.unknown()

        if isinstance(expr, IRIndexExpr):
            target_s, target_t = self._lower_expr(expr.target, ctx, top_level=False)
            idx_s, _ = self._lower_expr(expr.index, ctx)
            elem_t = (
                target_t.element_type
                if target_t.kind == "list" and target_t.element_type is not None
                else IRType.unknown()
            )
            return f"{target_s}[{idx_s}]", elem_t

        if isinstance(expr, IRUnaryExpr):
            op_s, op_t = self._lower_expr(expr.operand, ctx, top_level=False)
            res_t = IRType.bool() if expr.op == "!" else op_t
            return f"{expr.op}{op_s}", res_t

        if isinstance(expr, IRBinaryExpr):
            left_s, left_t = self._lower_expr(expr.left, ctx, top_level=False)
            right_s, right_t = self._lower_expr(expr.right, ctx, top_level=False)
            op = expr.op
            if op == "%":
                res_t = (
                    IRType.float()
                    if (left_t.kind == "float" or right_t.kind == "float")
                    else IRType.int()
                )
                return f"Math.mod({left_s}, {right_s})", res_t
            if op == "+" and (left_t.kind == "string" or right_t.kind == "string"):
                if left_t.kind == "string" and right_t.kind == "string":
                    out_s = f"{left_s} + {right_s}"
                else:
                    l_part = self._lower_template_part(expr.left, ctx)
                    r_part = self._lower_template_part(expr.right, ctx)
                    out_s = f'"{l_part}{r_part}"'
                return (out_s if top_level else f"({out_s})"), IRType.string()
            if op in ("==", "!=", "<", "<=", ">", ">=", "&&", "||"):
                res_t = IRType.bool()
            elif op == "/" and (left_t.kind == "int" and right_t.kind == "int"):
                res_t = IRType.float()
            elif left_t.kind == "float" or right_t.kind == "float":
                res_t = IRType.float()
            elif left_t.kind == "length" or right_t.kind == "length":
                res_t = IRType.length()
            else:
                res_t = left_t if left_t.kind != "unknown" else right_t
            out_s = f"{left_s} {op} {right_s}"
            return (out_s if top_level else f"({out_s})"), res_t

        if isinstance(expr, IRTernaryExpr):
            cond_s, _ = self._lower_expr(expr.condition, ctx, top_level=False)
            t_s, t_t = self._lower_expr(expr.when_true, ctx, top_level=False)
            f_s, f_t = self._lower_expr(expr.when_false, ctx, top_level=False)
            res_t = t_t if t_t.kind != "unknown" else f_t
            out_s = f"{cond_s} ? {t_s} : {f_s}"
            return (out_s if top_level else f"({out_s})"), res_t

        if isinstance(expr, IRTemplateExpr):
            chunks: list[str] = []
            for part in expr.parts:
                if isinstance(part, str):
                    chunks.append(_escape_literal(part))
                else:
                    chunks.append(self._lower_template_part(part, ctx))
            return '"' + "".join(chunks) + '"', IRType.string()

        if isinstance(expr, IRCallExpr):
            callee = expr.callee.strip().lower()
            if callee == "len" and len(expr.args) == 1:
                arg_s, _ = self._lower_expr(expr.args[0], ctx, top_level=False)
                return f"{arg_s}.length", IRType.int()
            if callee == "str" and len(expr.args) == 1:
                return self._lower_expr_as_string(expr.args[0], ctx), IRType.string()
            if callee in ("math.min", "math.max", "min", "max") and len(expr.args) == 2:
                fn = "min" if "min" in callee else "max"
                a_s, a_t = self._lower_expr(expr.args[0], ctx)
                b_s, b_t = self._lower_expr(expr.args[1], ctx)
                res_t = IRType.float() if (a_t.kind == "float" or b_t.kind == "float") else a_t
                return f"{fn}({a_s}, {b_s})", res_t
            if callee in ("math.abs", "abs") and len(expr.args) == 1:
                a_s, a_t = self._lower_expr(expr.args[0], ctx)
                return f"abs({a_s})", a_t
            if callee in ("math.floor", "math.ceil", "math.round") and len(expr.args) == 1:
                fn_name = f"Math.{callee.split('.')[1]}"
                a_s, _ = self._lower_expr(expr.args[0], ctx)
                return f"{fn_name}({a_s})", IRType.int()
            ctx.diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=f"unsupported expression call '{expr.callee}'",
                )
            )
            return '""', IRType.unknown()

        if isinstance(expr, IRUnsupportedExpr):
            ctx.diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=f"unsupported expression: {expr.reason} ({expr.source})",
                )
            )
            return self._default_literal_for_type(expr.fallback_type), expr.fallback_type

        ctx.diagnostics.append(
            Diagnostic(
                level="warning",
                message=f"unrecognized expression node {type(expr).__name__}",
            )
        )
        return '""', IRType.unknown()

    def _lower_actions(
        self,
        actions: list[IRAction],
        ctx: _ConvertContext,
        *,
        event_params: dict[str, tuple[str, IRType]] | None = None,
    ) -> list[str]:
        scope = ctx.scope
        prev_params = scope.event_params if scope is not None else {}
        if scope is not None and event_params is not None:
            scope.event_params = event_params
        stmts: list[str] = []
        try:
            for action in actions:
                if isinstance(action, IRSetStateAction):
                    resolved = (
                        scope.resolve_member("state", action.state_name)
                        if scope is not None
                        else None
                    )
                    if resolved is None:
                        ctx.diagnostics.append(
                            Diagnostic(
                                level="warning",
                                message=f"unknown state target '{action.state_name}' in set-state action",
                            )
                        )
                        stmts.append(f"// Unknown state target: {action.state_name}")
                        continue
                    mapped_name, target_type = resolved
                    if target_type.kind == "string":
                        val_s = self._lower_expr_as_string(action.value, ctx)
                    else:
                        val_s, _ = self._lower_expr(action.value, ctx)
                    stmts.append(f"root.{mapped_name} = {val_s};")
                    ctx.mutated_properties.add(mapped_name)
                elif isinstance(action, IREmitCallbackAction):
                    resolved = (
                        scope.resolve_member("callback", action.callback_name)
                        if scope is not None
                        else None
                    )
                    if resolved is not None:
                        cb_name = resolved[0]
                    elif action.callback_name == "open-link":
                        ctx.callbacks.add("callback open-link(string);")
                        cb_name = "open-link"
                    else:
                        ctx.diagnostics.append(
                            Diagnostic(
                                level="warning",
                                message=f"unknown callback '{action.callback_name}' in emit-callback action",
                            )
                        )
                        stmts.append(f"// Unknown callback: {action.callback_name}")
                        continue
                    arg_strs = [self._lower_expr(a, ctx)[0] for a in action.args]
                    stmts.append(f"root.{cb_name}({', '.join(arg_strs)});")
                elif isinstance(action, IRIfAction):
                    cond_s, _ = self._lower_expr(action.condition, ctx)
                    then_stmts = self._lower_actions(action.then_actions, ctx)
                    else_stmts = self._lower_actions(action.else_actions, ctx)
                    block = [f"if ({cond_s}) {{"]
                    block.extend(f"    {s}" for s in then_stmts)
                    if else_stmts:
                        block.append("} else {")
                        block.extend(f"    {s}" for s in else_stmts)
                    block.append("}")
                    stmts.append("\n".join(block))
                elif isinstance(action, IRUnsupportedAction):
                    ctx.diagnostics.append(
                        Diagnostic(
                            level="warning",
                            message=f"unsupported action: {action.reason} ({action.source})",
                        )
                    )
                    stmts.append(f"// Unsupported action: {action.reason}")
        finally:
            if scope is not None:
                scope.event_params = prev_params
        return stmts

    def _format_action_body(self, stmts: list[str]) -> str:
        if len(stmts) == 1 and "\n" not in stmts[0]:
            return stmts[0]
        return "\n".join(stmts)

    def _resolve_static_iterable(
        self, expr: IRExpr, ctx: _ConvertContext
    ) -> tuple[list[IRExpr], IRType] | None:
        if isinstance(expr, IRListLiteralExpr):
            return expr.items, expr.element_type or IRType.unknown()
        if isinstance(expr, IRVarRefExpr) and expr.scope == "const" and ctx.scope:
            raw_const = ctx.scope.const_values.get(expr.name)
            if isinstance(raw_const, IRListLiteralExpr) and not expr.field_path:
                elem_t = ctx.scope.member_types.get(("const", expr.name))
                item_t = (
                    elem_t.element_type
                    if elem_t and elem_t.kind == "list" and elem_t.element_type
                    else (raw_const.element_type or IRType.unknown())
                )
                return raw_const.items, item_t
        return None

    def _translate_responsive(
        self, node: IRNode, ctx: _ConvertContext
    ) -> list[tuple[str, dict[str, str]]]:
        translated: list[tuple[str, dict[str, str]]] = []
        for raw_cond, styles in node.responsive_styles:
            slint_cond = media_condition_to_slint(raw_cond)
            if slint_cond is None:
                if raw_cond not in ctx.warned_media:
                    ctx.warned_media.add(raw_cond)
                    ctx.diagnostics.append(
                        Diagnostic(
                            level="warning",
                            message=f"unsupported @media condition '{raw_cond}'",
                            tag=node.tag,
                        )
                    )
                continue
            translated.append((slint_cond, styles))
        for cond_expr, styles in node.conditional_styles:
            cond_str, _ = self._lower_expr(cond_expr, ctx)
            translated.append((cond_str, styles))
        return translated

    def _collect_css_props(
        self,
        styles: dict[str, str],
        target: str,
        responsive: list[tuple[str, dict[str, str]]] | None = None,
        ctx: _ConvertContext | None = None,
        tag_name: str | None = None,
    ) -> list[SlintProperty]:
        props: list[SlintProperty] = []
        emitted_slint_names: set[str] = set()

        def _map_value(rule: dict, raw_val: str) -> str | None:
            if "values" in rule:
                return rule["values"].get(raw_val)
            return raw_val

        def _is_invalid_length_keyword(slint_name: str, val: str) -> bool:
            if slint_name not in _LENGTH_LIKE_SLINT_PROPS:
                return False
            low = val.strip().lower()
            if low == "auto" or _is_intrinsic_keyword(low):
                return True
            if slint_name in ("max-width", "max-height", "min-width", "min-height") and low == "none":
                return True
            return False

        def _handle_intrinsic_sizing(
            slint_name: str, raw_val: str, target_props: list[SlintProperty]
        ) -> None:
            low = raw_val.strip().lower()
            is_h = slint_name in ("width", "min-width", "max-width", "preferred-width")
            size_p = "width" if is_h else "height"
            max_p = "max-width" if is_h else "max-height"
            pref_p = "preferred-width" if is_h else "preferred-height"
            stretch_p = "horizontal-stretch" if is_h else "vertical-stretch"
            if slint_name not in (size_p, pref_p):
                if ctx is not None:
                    ctx.diagnostics.append(
                        Diagnostic(
                            level="info",
                            message=(
                                f"intrinsic keyword '{raw_val}' on {slint_name} has no direct "
                                f"Slint equivalent on <{tag_name or 'element'}>"
                            ),
                            tag=tag_name,
                        )
                    )
                return
            if low == "min-content":
                if is_h:
                    if pref_p not in emitted_slint_names:
                        target_props.append(SlintProperty(pref_p, "0px", "raw"))
                        emitted_slint_names.add(pref_p)
                    if stretch_p not in emitted_slint_names:
                        target_props.append(SlintProperty(stretch_p, "0", "raw"))
                        emitted_slint_names.add(stretch_p)
            elif low == "max-content":
                if is_h:
                    if stretch_p not in emitted_slint_names:
                        target_props.append(SlintProperty(stretch_p, "0", "raw"))
                        emitted_slint_names.add(stretch_p)
                    if ctx is not None:
                        ctx.diagnostics.append(
                            Diagnostic(
                                level="info",
                                message=(
                                    f"max-content on {slint_name} approximated with "
                                    f"{stretch_p}: 0 on <{tag_name or 'element'}>"
                                ),
                                tag=tag_name,
                            )
                        )
            elif low == "fit-content":
                if is_h and stretch_p not in emitted_slint_names:
                    target_props.append(SlintProperty(stretch_p, "0", "raw"))
                    emitted_slint_names.add(stretch_p)
            elif low.startswith("fit-content(") and low.endswith(")"):
                bound = raw_val.strip()[12:-1].strip()
                if bound == "0":
                    bound = "0px"
                if parse_px(bound) is not None:
                    if max_p not in emitted_slint_names:
                        target_props.append(SlintProperty(max_p, bound, "raw"))
                        emitted_slint_names.add(max_p)
                elif _is_percent(bound):
                    if pref_p not in emitted_slint_names:
                        target_props.append(SlintProperty(pref_p, bound, "raw"))
                        emitted_slint_names.add(pref_p)
                    if ctx is not None:
                        ctx.diagnostics.append(
                            Diagnostic(
                                level="info",
                                message=(
                                    f"percentage bound in {raw_val} approximated as {pref_p} "
                                    f"on <{tag_name or 'element'}> (Slint rejects % on {max_p})"
                                ),
                                tag=tag_name,
                            )
                        )
                if is_h and stretch_p not in emitted_slint_names:
                    target_props.append(SlintProperty(stretch_p, "0", "raw"))
                    emitted_slint_names.add(stretch_p)

        resp_list = responsive or []

        for prop, val in styles.items():
            rule = self.registry.get_css(prop)
            if not rule or rule["target"] != target:
                continue
            mapped = _map_value(rule, val)
            if mapped is None:
                continue
            slint_name = rule["slint"]
            if _is_invalid_length_keyword(slint_name, mapped):
                if _is_intrinsic_keyword(mapped):
                    _handle_intrinsic_sizing(slint_name, mapped, props)
                continue
            if (
                slint_name == "height"
                and ctx is not None
                and not ctx.parent_definite_height
                and _is_percent(mapped)
                and mapped.strip() != "100%"
                and not any(prop in rstyles for _, rstyles in resp_list)
            ):
                ctx.diagnostics.append(
                    Diagnostic(
                        level="info",
                        message=(
                            f"percentage height '{mapped}' inside indefinite-height parent "
                            f"on <{tag_name or 'element'}> treated as auto"
                        ),
                        tag=tag_name,
                    )
                )
                continue
            overrides: list[tuple[str, str]] = []
            for cond, rstyles in resp_list:
                if prop in rstyles:
                    rmapped = _map_value(rule, rstyles[prop])
                    if rmapped is not None and not _is_invalid_length_keyword(
                        slint_name, rmapped
                    ):
                        overrides.append((cond, rmapped))

            if overrides and slint_name in _LENGTH_LIKE_SLINT_PROPS:
                all_vals = [mapped, *(v for _, v in overrides)]
                has_pct = any(_is_percent(v) for v in all_vals)
                has_non_pct = any(not _is_percent(v) for v in all_vals)
                if has_pct and has_non_pct:
                    mapped = _resolve_percent_for_length(mapped, slint_name)
                    overrides = [
                        (c, _resolve_percent_for_length(v, slint_name))
                        for c, v in overrides
                    ]

            final_val = _build_ternary(mapped, overrides) if overrides else mapped
            props.append(SlintProperty(slint_name, final_val, "raw"))
            emitted_slint_names.add(slint_name)

        # Handle responsive-only CSS properties that have no base declaration.
        if resp_list:
            seen_extra: set[str] = set()
            for _, rstyles in resp_list:
                for prop in rstyles:
                    if prop in styles or prop in seen_extra:
                        continue
                    rule = self.registry.get_css(prop)
                    if not rule or rule["target"] != target:
                        continue
                    slint_name = rule["slint"]
                    if slint_name in emitted_slint_names:
                        continue
                    seen_extra.add(prop)
                    overrides = []
                    for cond, rs in resp_list:
                        if prop in rs:
                            rmapped = _map_value(rule, rs[prop])
                            if rmapped is not None and not _is_invalid_length_keyword(
                                slint_name, rmapped
                            ):
                                overrides.append((cond, rmapped))
                    if not overrides:
                        continue
                    # Never fabricate a 0px fallback for responsive-only width/height.
                    if slint_name in ("width", "height"):
                        if all(v.strip() == "100%" for _, v in overrides):
                            stretch_name = (
                                "horizontal-stretch"
                                if slint_name == "width"
                                else "vertical-stretch"
                            )
                            if stretch_name not in emitted_slint_names:
                                stretch_expr = _build_ternary(
                                    "0", [(c, "1") for c, _ in overrides]
                                )
                                props.append(
                                    SlintProperty(stretch_name, stretch_expr, "raw")
                                )
                                emitted_slint_names.add(stretch_name)
                        elif ctx is not None:
                            ctx.diagnostics.append(
                                Diagnostic(
                                    level="info",
                                    message=(
                                        f"skipped responsive-only {slint_name} without base value "
                                        f"on <{tag_name or 'element'}>"
                                    ),
                                    tag=tag_name,
                                )
                            )
                        continue
                    if slint_name in _LENGTH_LIKE_SLINT_PROPS:
                        overrides = [
                            (c, _resolve_percent_for_length(v, slint_name))
                            if _is_percent(v)
                            else (c, v)
                            for c, v in overrides
                        ]
                    fallback = _default_fallback_for_slint_prop(slint_name)
                    props.append(
                        SlintProperty(
                            slint_name, _build_ternary(fallback, overrides), "raw"
                        )
                    )
                    emitted_slint_names.add(slint_name)

        return props

    def _collect_attr_props(
        self, node: IRNode, attr_map: dict[str, str]
    ) -> list[SlintProperty]:
        props: list[SlintProperty] = []
        for html_attr, spec in attr_map.items():
            raw_val = node.attributes.get(html_attr)
            if raw_val is None:
                continue
            kind, slint_prop = parse_attr_mapping(spec)
            if kind == "str":
                props.append(SlintProperty(slint_prop, raw_val, "string"))
            elif kind == "image":
                props.append(SlintProperty(slint_prop, raw_val, "image"))
            else:
                props.append(SlintProperty(slint_prop, raw_val, "raw"))
        return props

    def _emit_style_diagnostics(self, node: IRNode, ctx: _ConvertContext) -> None:
        styles = node.styles
        if "line-height" in styles:
            ctx.diagnostics.append(
                Diagnostic(
                    level="info",
                    message=f"line-height ({styles['line-height']}) has no direct Slint equivalent on <{node.tag}>",
                    tag=node.tag,
                )
            )
        bstyle = styles.get("border-style", "")
        if bstyle in ("dashed", "dotted", "double"):
            ctx.diagnostics.append(
                Diagnostic(
                    level="info",
                    message=f"border-style '{bstyle}' approximated as solid border on <{node.tag}>",
                    tag=node.tag,
                )
            )
        for side in ("top", "right", "bottom", "left"):
            sstyle = styles.get(f"border-{side}-style", "")
            if sstyle in ("dashed", "dotted", "double"):
                ctx.diagnostics.append(
                    Diagnostic(
                        level="info",
                        message=f"border-{side}-style '{sstyle}' approximated as solid divider on <{node.tag}>",
                        tag=node.tag,
                    )
                )
        if "box-shadow" in styles:
            raw_shadow = styles["box-shadow"].lower()
            if "inset" in raw_shadow:
                ctx.diagnostics.append(
                    Diagnostic(
                        level="info",
                        message=f"inset box-shadow is not natively supported in Slint on <{node.tag}>",
                        tag=node.tag,
                    )
                )
            else:
                ctx.diagnostics.append(
                    Diagnostic(
                        level="info",
                        message=f"multiple box-shadows approximated using first shadow on <{node.tag}>",
                        tag=node.tag,
                    )
                )

    def _build_side_borders(self, styles: dict[str, str]) -> list[SlintNode]:
        dividers: list[SlintNode] = []
        for side in ("top", "right", "bottom", "left"):
            width = styles.get(f"border-{side}-width")
            if not width or not _is_nonzero_length(width):
                continue
            color = styles.get(f"border-{side}-color", "#e5e7eb")
            if side == "top":
                props = [
                    SlintProperty("y", "0px", "raw"),
                    SlintProperty("width", "100%", "raw"),
                    SlintProperty("height", width, "raw"),
                    SlintProperty("background", color, "raw"),
                ]
            elif side == "bottom":
                props = [
                    SlintProperty("y", f"parent.height - {width}", "raw"),
                    SlintProperty("width", "100%", "raw"),
                    SlintProperty("height", width, "raw"),
                    SlintProperty("background", color, "raw"),
                ]
            elif side == "left":
                props = [
                    SlintProperty("x", "0px", "raw"),
                    SlintProperty("width", width, "raw"),
                    SlintProperty("height", "100%", "raw"),
                    SlintProperty("background", color, "raw"),
                ]
            else:
                props = [
                    SlintProperty("x", f"parent.width - {width}", "raw"),
                    SlintProperty("width", width, "raw"),
                    SlintProperty("height", "100%", "raw"),
                    SlintProperty("background", color, "raw"),
                ]
            dividers.append(SlintNode(element="Rectangle", properties=props, inline=True))
        return dividers

    def _apply_margin_wrapper(
        self, node: IRNode, out_nodes: list[SlintNode | SlintComment]
    ) -> list[SlintNode | SlintComment]:
        if len(out_nodes) != 1 or not isinstance(out_nodes[0], SlintNode):
            return out_nodes
        inner = out_nodes[0]
        styles = node.styles
        ml = styles.get("margin-left")
        mr = styles.get("margin-right")

        # Horizontal centering via margin: 0 auto.
        if ml == "auto" and mr == "auto":
            wrapper = SlintNode(
                element="HorizontalLayout",
                properties=[SlintProperty("alignment", "center", "raw")],
            )
            inner = _wrap_preserving_hoisted(wrapper, inner)

        pad_props: list[SlintProperty] = []
        for css_side, slint_pad in (
            ("margin-top", "padding-top"),
            ("margin-right", "padding-right"),
            ("margin-bottom", "padding-bottom"),
            ("margin-left", "padding-left"),
        ):
            val = styles.get(css_side)
            if _is_nonzero_length(val):
                pad_props.append(SlintProperty(slint_pad, str(val), "raw"))

        if pad_props:
            wrapper = SlintNode(element="VerticalLayout", properties=pad_props)
            # Prevent a margin wrapper around a fixed-size element from stealing flex space.
            if _get_prop_value(inner, "width") is not None and _get_prop_value(inner, "horizontal-stretch") is None:
                _set_or_replace_prop(wrapper, SlintProperty("horizontal-stretch", "0", "raw"))
            if _get_prop_value(inner, "height") is not None and _get_prop_value(inner, "vertical-stretch") is None:
                _set_or_replace_prop(wrapper, SlintProperty("vertical-stretch", "0", "raw"))
            inner = _wrap_preserving_hoisted(wrapper, inner)

        return [inner]

    def _apply_relative_offset(
        self, node: IRNode, out_nodes: list[SlintNode | SlintComment]
    ) -> list[SlintNode | SlintComment]:
        if len(out_nodes) != 1 or not isinstance(out_nodes[0], SlintNode):
            return out_nodes
        styles = node.styles
        top = styles.get("top")
        left = styles.get("left")
        right = styles.get("right")
        bottom = styles.get("bottom")
        if not any(_is_nonzero_length(v) for v in (top, left, right, bottom)):
            return out_nodes

        inner = out_nodes[0]
        # Remove raw top/left that _collect_css_props may have attached directly.
        inner.properties = [p for p in inner.properties if p.name not in ("x", "y")]
        if _is_nonzero_length(left):
            _set_or_replace_prop(inner, SlintProperty("x", str(left), "raw"))
        elif _is_nonzero_length(right):
            _set_or_replace_prop(inner, SlintProperty("x", f"-{right}", "raw"))
        if _is_nonzero_length(top):
            _set_or_replace_prop(inner, SlintProperty("y", str(top), "raw"))
        elif _is_nonzero_length(bottom):
            _set_or_replace_prop(inner, SlintProperty("y", f"-{bottom}", "raw"))

        wrapper = SlintNode(element="Rectangle")
        return [_wrap_preserving_hoisted(wrapper, inner)]

    def _convert_positioned_overlay(
        self, node: IRNode, ctx: _ConvertContext
    ) -> list[SlintNode | SlintComment]:
        styles = node.styles
        pos = styles.get("position", "")
        if pos == "fixed":
            ctx.diagnostics.append(
                Diagnostic(
                    level="info",
                    message=f"position: fixed on <{node.tag}> approximated as absolute relative to parent container",
                    tag=node.tag,
                )
            )
        rendered = self._convert_node(node, ctx, _positioned=True)
        if not rendered or not isinstance(rendered[0], SlintNode):
            return rendered

        target = rendered[0]
        # Remove raw x/y from CSS mapping before applying full top/right/bottom/left math.
        target.properties = [p for p in target.properties if p.name not in ("x", "y")]

        left = None if styles.get("left") == "auto" else styles.get("left")
        right = None if styles.get("right") == "auto" else styles.get("right")
        top = None if styles.get("top") == "auto" else styles.get("top")
        bottom = None if styles.get("bottom") == "auto" else styles.get("bottom")

        has_both_x = left is not None and right is not None
        has_both_y = top is not None and bottom is not None

        if has_both_x:
            _set_or_replace_prop(target, SlintProperty("x", str(left), "raw"))
            if _get_prop_value(target, "width") is None:
                _set_or_replace_prop(
                    target,
                    SlintProperty("width", f"parent.width - {left} - {right}", "raw"),
                )
        elif left is not None:
            _set_or_replace_prop(target, SlintProperty("x", str(left), "raw"))
        elif right is not None:
            _set_or_replace_prop(
                target,
                SlintProperty("x", f"parent.width - self.width - {right}", "raw"),
            )

        if has_both_y:
            _set_or_replace_prop(target, SlintProperty("y", str(top), "raw"))
            if _get_prop_value(target, "height") is None:
                _set_or_replace_prop(
                    target,
                    SlintProperty("height", f"parent.height - {top} - {bottom}", "raw"),
                )
        elif top is not None:
            _set_or_replace_prop(target, SlintProperty("y", str(top), "raw"))
        elif bottom is not None:
            _set_or_replace_prop(
                target,
                SlintProperty("y", f"parent.height - self.height - {bottom}", "raw"),
            )

        # CSS shrink-to-fit for absolutely positioned elements without explicit dimensions
        # or opposing edge insets (prevents Slint Rectangle from defaulting to 100% of parent).
        if (
            not has_both_x
            and _get_prop_value(target, "width") is None
            and target.element != "Text"
        ):
            _set_or_replace_prop(
                target, SlintProperty("width", "self.preferred-width", "raw")
            )
        if (
            not has_both_y
            and _get_prop_value(target, "height") is None
            and target.element != "Text"
        ):
            _set_or_replace_prop(
                target, SlintProperty("height", "self.preferred-height", "raw")
            )

        return rendered

    def _apply_flex_child_props(
        self,
        child: IRNode,
        child_nodes: list[SlintNode | SlintComment],
        is_row: bool,
        container_align: str | None,
        ctx: _ConvertContext,
        child_resp: list[tuple[str, dict[str, str]]] | None = None,
        container_dir_flips: list[tuple[str, str]] | None = None,
        container_align_overrides: list[tuple[str, str]] | None = None,
    ) -> tuple[list[SlintNode | SlintComment], bool, list[str]]:
        """Apply native flex-child props. Returns (nodes, has_base_grow, resp_grow_conds)."""
        if len(child_nodes) != 1 or not isinstance(child_nodes[0], SlintNode):
            return child_nodes, False, []

        out = child_nodes[0]
        styles = child.styles
        c_resp = child_resp if child_resp is not None else self._translate_responsive(child, ctx)

        stretch_prop = "horizontal-stretch" if is_row else "vertical-stretch"
        basis_prop = "preferred-width" if is_row else "preferred-height"
        size_prop = "width" if is_row else "height"
        min_prop = "min-width" if is_row else "min-height"
        cross_size_prop = "height" if is_row else "width"
        cross_stretch_prop = "vertical-stretch" if is_row else "horizontal-stretch"

        # 1. Native layout-order (static or responsive).
        base_order = "0"
        if "order" in styles:
            try:
                base_order = str(int(styles["order"].strip()))
            except ValueError:
                base_order = "0"
        order_overrides: list[tuple[str, str]] = []
        for cond, rstyles in c_resp:
            if "order" in rstyles:
                try:
                    order_overrides.append((cond, str(int(rstyles["order"].strip()))))
                except ValueError:
                    pass
        if base_order != "0" or order_overrides:
            order_expr = (
                _build_ternary(base_order, order_overrides)
                if order_overrides
                else base_order
            )
            _set_or_replace_prop(out, SlintProperty("layout-order", order_expr, "raw"))

        # 2. Flex grow -> *-stretch (tracks unconditional vs conditional growth).
        base_grow_val = "0"
        has_base_grow = False
        grow = styles.get("flex-grow")
        if grow is not None:
            try:
                if float(grow) > 0:
                    base_grow_val = grow
                    has_base_grow = True
            except ValueError:
                pass

        resp_grows: list[tuple[str, str]] = []
        resp_grow_conds: list[str] = []
        for cond, rstyles in c_resp:
            if "flex-grow" in rstyles:
                rg = rstyles["flex-grow"]
                try:
                    if float(rg) > 0:
                        resp_grow_conds.append(cond)
                    resp_grows.append((cond, rg))
                except ValueError:
                    pass

        if has_base_grow or resp_grows:
            stretch_expr = (
                _build_ternary(base_grow_val, resp_grows)
                if resp_grows
                else base_grow_val
            )
            _set_or_replace_prop(out, SlintProperty(stretch_prop, stretch_expr, "raw"))
            inner_scroll: SlintNode | None = (
                out
                if out.element == "WebScrollView"
                else next(
                    (
                        c
                        for c in out.children
                        if isinstance(c, SlintNode) and c.element == "WebScrollView"
                    ),
                    None,
                )
            )
            if inner_scroll is not None:
                intrinsic_prop = "preferred-width" if is_row else "preferred-height"
                intrinsic_val = "self.natural-width" if is_row else "self.natural-height"
                inner_scroll.properties = [
                    p
                    for p in inner_scroll.properties
                    if not (p.name == intrinsic_prop and p.value == intrinsic_val)
                    and not (
                        inner_scroll is not out
                        and p.name == stretch_prop
                        and p.value == "0"
                    )
                ]
            if is_row and has_base_grow:
                _apply_wrap_to_flex_column_text(child, out)

        # Inline-flex child shrinks to fit along main axis unless it grows or has explicit size.
        if (
            child.styles.get("display") == "inline-flex"
            and not has_base_grow
            and not resp_grows
            and _get_prop_value(out, stretch_prop) is None
            and _get_prop_value(out, size_prop) is None
        ):
            _set_or_replace_prop(out, SlintProperty(stretch_prop, "0", "raw"))

        # 3. Flex basis -> preferred-* (static length), width/min-width (%), or intrinsic keywords.
        basis = styles.get("flex-basis")
        if basis and basis not in ("auto", "0", "0px"):
            basis_low = basis.strip().lower()
            if basis_low == "min-content":
                _set_or_replace_prop(out, SlintProperty(basis_prop, "0px", "raw"))
            elif basis_low in ("max-content", "fit-content"):
                pass
            elif basis_low.startswith("fit-content(") and basis_low.endswith(")"):
                bound = basis.strip()[12:-1].strip()
                if parse_px(bound) is not None:
                    max_axis = "max-width" if is_row else "max-height"
                    if _get_prop_value(out, max_axis) is None:
                        _set_or_replace_prop(out, SlintProperty(max_axis, bound, "raw"))
            elif _is_percent(basis):
                pct_prop = min_prop if has_base_grow else size_prop
                _set_or_replace_prop(out, SlintProperty(pct_prop, basis, "raw"))
            else:
                _set_or_replace_prop(out, SlintProperty(basis_prop, basis, "raw"))

        # 4. Flex shrink (Slint FlexboxLayout shrinks uniformly to min-* / fixed size).
        shrink = styles.get("flex-shrink")
        if shrink is not None:
            if shrink == "0":
                pref_val = _get_prop_value(out, basis_prop)
                if (
                    pref_val is not None
                    and _get_prop_value(out, min_prop) is None
                    and _get_prop_value(out, size_prop) is None
                    and not _is_percent(pref_val)
                    and "preferred-" not in pref_val
                    and "natural-" not in pref_val
                ):
                    _set_or_replace_prop(out, SlintProperty(min_prop, pref_val, "raw"))
            elif shrink != "1":
                ctx.diagnostics.append(
                    Diagnostic(
                        level="info",
                        message=f"flex-shrink ({shrink}) approximated as uniform shrinking on <{child.tag}>",
                        tag=child.tag,
                    )
                )

        # 5. Native cross-axis-self-alignment (no synthetic wrapper layouts).
        base_self_align = "auto"
        has_base_self_align = False
        if "align-self" in styles:
            mapped_sa = _map_cross_align_value(
                styles["align-self"], True, "align-self", child.tag, ctx
            )
            if mapped_sa is not None:
                base_self_align = mapped_sa
                has_base_self_align = True

        self_align_overrides: list[tuple[str, str]] = []
        for cond, rstyles in c_resp:
            if "align-self" in rstyles:
                mapped_rsa = _map_cross_align_value(
                    rstyles["align-self"], True, "align-self", child.tag, ctx
                )
                if mapped_rsa is not None:
                    self_align_overrides.append((cond, mapped_rsa))

        # Handle width: 100% (in column) / height: 100% (in row) cross-axis overrides,
        # including when a container flips direction across @media.
        dir_flips = container_dir_flips or []
        align_overrides = container_align_overrides or []

        def _is_non_stretch_align_under(cond: str) -> bool:
            eff = container_align or "stretch"
            for ac, av in align_overrides:
                if ac == cond:
                    eff = av
            return eff.strip().lower() != "stretch"

        def _is_row_under(cond: str) -> bool:
            eff_row = is_row
            for dc, fd in dir_flips:
                if dc == cond:
                    eff_row = fd in ("row", "row-reverse")
            return eff_row

        if not has_base_self_align:
            for cond, rstyles in c_resp:
                if any(c == cond for c, _ in self_align_overrides):
                    continue
                target_is_row = _is_row_under(cond)
                cross_dim = "height" if target_is_row else "width"
                if rstyles.get(cross_dim, "").strip() == "100%" and _is_non_stretch_align_under(cond):
                    self_align_overrides.append((cond, "stretch"))
                    # Remove spurious *-stretch fabricated from responsive-only cross-axis width/height: 100%.
                    spurious_stretch = "vertical-stretch" if target_is_row else "horizontal-stretch"
                    expected_expr = _build_ternary("0", [(cond, "1")])
                    if _get_prop_value(out, spurious_stretch) == expected_expr:
                        out.properties = [
                            p for p in out.properties if p.name != spurious_stretch
                        ]
            # Base cross-axis width/height: 100% when container cross-axis alignment is non-stretch.
            if (
                styles.get(cross_size_prop, "").strip() == "100%"
                and (container_align or "stretch").strip().lower() != "stretch"
            ):
                base_self_align = "stretch"
                has_base_self_align = True
                if _get_prop_value(out, cross_stretch_prop) == "1":
                    out.properties = [
                        p for p in out.properties if p.name != cross_stretch_prop
                    ]

        if has_base_self_align or self_align_overrides:
            sa_expr = (
                _build_ternary(base_self_align, self_align_overrides)
                if self_align_overrides
                else base_self_align
            )
            _set_or_replace_prop(
                out, SlintProperty("cross-axis-self-alignment", sa_expr, "raw")
            )

        return [out], has_base_grow, resp_grow_conds

    def _convert_children(
        self, node: IRNode, ctx: _ConvertContext, parent_layout: str = "VerticalLayout"
    ) -> list[SlintNode | SlintComment | SlintSlot]:
        result: list[SlintNode | SlintComment | SlintSlot] = []
        for child in node.children:
            result.extend(self._convert_child(child, ctx, parent_layout=parent_layout))
        return result

    def _apply_condition_to_items(
        self,
        items: list[SlintNode | SlintComment | SlintSlot],
        cond_str: str,
        parent_layout: str,
    ) -> list[SlintNode | SlintComment | SlintSlot]:
        out: list[SlintNode | SlintComment | SlintSlot] = []
        for item in items:
            if not isinstance(item, SlintNode):
                out.append(item)
                continue
            if item.for_loop is not None:
                wrapper_el = (
                    parent_layout
                    if parent_layout in ("VerticalLayout", "HorizontalLayout", "FlexboxLayout")
                    else "VerticalLayout"
                )
                out.append(
                    SlintNode(
                        element=wrapper_el,
                        condition=cond_str,
                        children=[item],
                    )
                )
            elif item.condition:
                item.condition = f"({cond_str}) && ({item.condition})"
                out.append(item)
            else:
                item.condition = cond_str
                out.append(item)
        return out

    def _convert_child(
        self,
        child: IRChild,
        ctx: _ConvertContext,
        parent_layout: str = "VerticalLayout",
    ) -> list[SlintNode | SlintComment | SlintSlot]:
        if isinstance(child, IRNode):
            return self._convert_node(child, ctx)
        if isinstance(child, IRSlotNode):
            return [SlintSlot()]
        if isinstance(child, IRConditionalNode):
            cond_s, _ = self._lower_expr(child.condition, ctx)
            out: list[SlintNode | SlintComment | SlintSlot] = []
            then_nodes: list[SlintNode | SlintComment | SlintSlot] = []
            for sub in child.then_children:
                then_nodes.extend(
                    self._convert_child(sub, ctx, parent_layout=parent_layout)
                )
            out.extend(self._apply_condition_to_items(then_nodes, cond_s, parent_layout))
            if child.else_children:
                else_nodes: list[SlintNode | SlintComment | SlintSlot] = []
                for sub in child.else_children:
                    else_nodes.extend(
                        self._convert_child(sub, ctx, parent_layout=parent_layout)
                    )
                out.extend(
                    self._apply_condition_to_items(
                        else_nodes, f"!({cond_s})", parent_layout
                    )
                )
            return out
        if isinstance(child, IRRepeatNode):
            iter_s, iter_t = self._lower_expr(child.iterable, ctx)
            item_t = (
                iter_t.element_type
                if iter_t.kind == "list" and iter_t.element_type is not None
                else IRType.unknown()
            )
            if ctx.scope is not None:
                mapped_item, mapped_idx = ctx.scope.push_loop(
                    child.item_name, item_t, child.index_name
                )
            else:
                mapped_item = _to_kebab_ident(child.item_name, "item")
                mapped_idx = (
                    _to_kebab_ident(child.index_name, "idx") if child.index_name else None
                )
            try:
                rendered = self._convert_child(
                    child.template, ctx, parent_layout=parent_layout
                )
            finally:
                if ctx.scope is not None:
                    ctx.scope.pop_loop()
            if (
                len(rendered) == 1
                and isinstance(rendered[0], SlintNode)
                and rendered[0].for_loop is None
                and rendered[0].condition is None
            ):
                rendered[0].for_loop = (mapped_item, mapped_idx, iter_s)
                rendered[0].inline = False
                return rendered
            wrapper_el = (
                parent_layout
                if parent_layout in ("VerticalLayout", "HorizontalLayout", "FlexboxLayout")
                else "VerticalLayout"
            )
            return [
                SlintNode(
                    element=wrapper_el,
                    for_loop=(mapped_item, mapped_idx, iter_s),
                    children=rendered,
                )
            ]
        if isinstance(child, IRComponentInstance):
            symbols = ctx.symbols
            if not symbols or child.component_name not in symbols.component_names:
                ctx.diagnostics.append(
                    Diagnostic(
                        level="warning",
                        message=f"unknown component '{child.component_name}'",
                    )
                )
                return [SlintComment(f"Unknown component: {child.component_name}")]
            slint_name = symbols.component_names[child.component_name]
            target_scope = symbols.component_scopes[child.component_name]
            props: list[SlintProperty] = []
            if child.styles:
                props.extend(
                    self._collect_css_props(
                        child.styles, "paint", ctx=ctx, tag_name=child.component_name
                    )
                )
            for prop_raw, expr in child.prop_bindings.items():
                resolved = target_scope.resolve_member("prop", prop_raw)
                if resolved is None:
                    ctx.diagnostics.append(
                        Diagnostic(
                            level="warning",
                            message=(
                                f"unknown property '{prop_raw}' on component "
                                f"'{child.component_name}'"
                            ),
                        )
                    )
                    continue
                mapped_p, p_type = resolved
                if p_type.kind == "string":
                    val_s = self._lower_expr_as_string(expr, ctx)
                else:
                    val_s, _ = self._lower_expr(expr, ctx)
                props.append(SlintProperty(mapped_p, val_s, "raw"))
            handlers: list[SlintHandler] = []
            for ev_raw, actions in child.event_handlers.items():
                resolved_cb = target_scope.resolve_member("callback", ev_raw)
                if resolved_cb is None:
                    ctx.diagnostics.append(
                        Diagnostic(
                            level="warning",
                            message=(
                                f"unknown callback '{ev_raw}' on component "
                                f"'{child.component_name}'"
                            ),
                        )
                    )
                    continue
                cb_name = resolved_cb[0]
                stmts = self._lower_actions(actions, ctx)
                if stmts:
                    handlers.append(
                        SlintHandler(name=cb_name, body=self._format_action_body(stmts))
                    )
            slot_children: list[SlintNode | SlintComment | SlintSlot] = []
            for sub in child.children:
                slot_children.extend(
                    self._convert_child(sub, ctx, parent_layout=parent_layout)
                )
            return [
                SlintNode(
                    element=slint_name,
                    properties=props,
                    handlers=handlers,
                    children=slot_children,
                )
            ]
        return []

    def _convert_grid_container(
        self,
        node: IRNode,
        flow_children: list[IRNode],
        layout_props: list[SlintProperty],
        responsive: list[tuple[str, dict[str, str]]],
        ctx: _ConvertContext,
    ) -> SlintNode:
        styles = node.styles
        _PLACEMENT_KEYS = (
            "grid-column",
            "grid-row",
            "grid-column-start",
            "grid-column-end",
            "grid-row-start",
            "grid-row-end",
        )
        col_template = styles.get("grid-template-columns", "")
        row_template = styles.get("grid-template-rows", "")
        auto_col_template = styles.get("grid-auto-columns", "")
        auto_row_template = styles.get("grid-auto-rows", "")
        auto_flow = styles.get("grid-auto-flow", "row")
        has_definite_height = _is_definite_length(
            styles.get("height"), ctx.parent_definite_height
        )

        col_tracks = (
            _parse_grid_tracks(col_template, len(flow_children), ctx.diagnostics, node.tag)
            if col_template
            else []
        )
        row_tracks = (
            _parse_grid_tracks(row_template, len(flow_children), ctx.diagnostics, node.tag)
            if row_template
            else []
        )
        auto_col_tracks = (
            _parse_grid_tracks(
                auto_col_template, len(flow_children), ctx.diagnostics, node.tag
            )
            if auto_col_template
            else []
        )
        auto_row_tracks = (
            _parse_grid_tracks(
                auto_row_template, len(flow_children), ctx.diagnostics, node.tag
            )
            if auto_row_template
            else []
        )

        has_child_placement = any(
            any(k in c.styles for k in _PLACEMENT_KEYS) for c in flow_children
        )

        # Collect ordered unique responsive conditions affecting grid layout or child placement.
        _GRID_KEYS = (
            "grid-template-columns",
            "grid-template-rows",
            "grid-auto-columns",
            "grid-auto-rows",
            "grid-auto-flow",
            "height",
        )
        resp_cond_order: list[str] = []
        resp_container_styles: dict[str, dict[str, str]] = {}
        for cond, rs in responsive:
            if any(k in rs for k in _GRID_KEYS):
                if cond not in resp_container_styles:
                    resp_cond_order.append(cond)
                    resp_container_styles[cond] = {}
                resp_container_styles[cond].update(rs)

        resp_child_styles: dict[str, dict[int, dict[str, str]]] = {}
        for idx, child in enumerate(flow_children):
            for raw_cond, crs in child.responsive_styles:
                if not any(k in crs for k in _PLACEMENT_KEYS):
                    continue
                slint_cond = media_condition_to_slint(raw_cond)
                if slint_cond is None:
                    continue
                if slint_cond not in resp_child_styles:
                    resp_child_styles[slint_cond] = {}
                if slint_cond not in resp_cond_order:
                    resp_cond_order.append(slint_cond)
                resp_child_styles[slint_cond].setdefault(idx, {}).update(crs)

        # Keep plain GridLayout when no templates, auto tracks, placements, or responsive grids are used.
        if (
            not col_tracks
            and not row_tracks
            and not auto_col_tracks
            and not auto_row_tracks
            and not has_child_placement
            and not resp_cond_order
            and "column" not in auto_flow.lower()
        ):
            prev_in_grid = ctx.in_grid_cell
            ctx.in_grid_cell = True
            try:
                plain_children = [
                    item
                    for child in flow_children
                    for item in self._convert_node(child, ctx)
                ]
            finally:
                ctx.in_grid_cell = prev_in_grid
            return SlintNode(
                element="GridLayout",
                properties=layout_props,
                children=plain_children,
            )

        base_col_count = len(col_tracks) if col_tracks else (
            1 if row_tracks and "column" in auto_flow.lower() else max(1, len(flow_children))
        )
        base_placements = _compute_grid_placements(
            flow_children,
            base_col_count,
            row_count=len(row_tracks),
            auto_flow=auto_flow,
        )

        # Precompute per-breakpoint tracks & placements (inheriting earlier overrides).
        resp_states: list[
            tuple[
                str,
                list[_GridTrack],
                list[_GridTrack],
                list[_GridTrack],
                list[_GridTrack],
                bool,
                list[_GridPlacement],
            ]
        ] = []
        cur_col_tracks = col_tracks
        cur_row_tracks = row_tracks
        cur_auto_cols = auto_col_tracks
        cur_auto_rows = auto_row_tracks
        cur_auto_flow = auto_flow
        cur_def_h = has_definite_height
        cur_child_over: dict[int, dict[str, str]] = {}

        for cond in resp_cond_order:
            rs = resp_container_styles.get(cond, {})
            if "grid-template-columns" in rs:
                cur_col_tracks = _parse_grid_tracks(
                    rs["grid-template-columns"], len(flow_children), ctx.diagnostics, node.tag
                )
            if "grid-template-rows" in rs:
                cur_row_tracks = _parse_grid_tracks(
                    rs["grid-template-rows"], len(flow_children), ctx.diagnostics, node.tag
                )
            if "grid-auto-columns" in rs:
                cur_auto_cols = _parse_grid_tracks(
                    rs["grid-auto-columns"], len(flow_children), ctx.diagnostics, node.tag
                )
            if "grid-auto-rows" in rs:
                cur_auto_rows = _parse_grid_tracks(
                    rs["grid-auto-rows"], len(flow_children), ctx.diagnostics, node.tag
                )
            if "grid-auto-flow" in rs:
                cur_auto_flow = rs["grid-auto-flow"]
            if "height" in rs:
                cur_def_h = _is_definite_length(rs["height"], ctx.parent_definite_height)
            if cond in resp_child_styles:
                for c_idx, c_rs in resp_child_styles[cond].items():
                    cur_child_over.setdefault(c_idx, {}).update(c_rs)

            r_col_count = len(cur_col_tracks) if cur_col_tracks else (
                1
                if cur_row_tracks and "column" in cur_auto_flow.lower()
                else max(1, len(flow_children))
            )
            r_placements = _compute_grid_placements(
                flow_children,
                r_col_count,
                row_count=len(cur_row_tracks),
                auto_flow=cur_auto_flow,
                child_style_overrides=cur_child_over,
            )
            resp_states.append(
                (
                    cond,
                    cur_col_tracks,
                    cur_row_tracks,
                    cur_auto_cols,
                    cur_auto_rows,
                    cur_def_h,
                    r_placements,
                )
            )

        def _apply_axis_track_props(
            cell: SlintNode,
            axis: Literal["h", "v"],
            base_props: dict[str, str],
            resp_props_list: list[tuple[str, dict[str, str]]],
        ) -> None:
            if axis == "h":
                size_p, min_p, max_p, pref_p, stretch_p, root_max = (
                    "width",
                    "min-width",
                    "max-width",
                    "preferred-width",
                    "horizontal-stretch",
                    "root.width",
                )
            else:
                size_p, min_p, max_p, pref_p, stretch_p, root_max = (
                    "height",
                    "min-height",
                    "max-height",
                    "preferred-height",
                    "vertical-stretch",
                    "root.height",
                )

            all_dicts = [base_props, *(d for _, d in resp_props_list)]
            if not any(all_dicts):
                return

            has_size = any(size_p in d for d in all_dicts)
            has_other = any(
                any(k in d for k in (min_p, max_p, pref_p)) for d in all_dicts
            )
            cell_has_other = any(
                _get_prop_value(cell, k) is not None
                for k in (size_p, min_p, max_p, stretch_p)
            )

            # Avoid mixing fixed width/height with min/max/preferred across breakpoints.
            if _get_prop_value(cell, size_p) is not None:
                return
            if has_size and (has_other or cell_has_other):
                def _expand_fixed(d: dict[str, str]) -> dict[str, str]:
                    out = dict(d)
                    if size_p in out:
                        v = out.pop(size_p)
                        out.setdefault(min_p, v)
                        out.setdefault(max_p, v)
                        out.setdefault(pref_p, v)
                    return out

                base_props = _expand_fixed(base_props)
                resp_props_list = [(c, _expand_fixed(d)) for c, d in resp_props_list]
                all_dicts = [base_props, *(d for _, d in resp_props_list)]

            defaults = {
                size_p: "0px",
                min_p: "0px",
                max_p: root_max,
                pref_p: "0px",
                stretch_p: "1",
            }
            for prop_name in (size_p, min_p, max_p, pref_p, stretch_p):
                if not any(prop_name in d for d in all_dicts):
                    continue
                if _get_prop_value(cell, prop_name) is not None:
                    continue
                if prop_name == size_p and (
                    _get_prop_value(cell, min_p) is not None
                    or _get_prop_value(cell, max_p) is not None
                    or (
                        _get_prop_value(cell, stretch_p) not in (None, "0", "0.0")
                    )
                ):
                    continue
                # If only a responsive state specifies fixed size without a base size, skip fabricating 0px.
                if prop_name == size_p and size_p not in base_props:
                    continue
                # If a track sets percent min/max on an axis that doesn't mix with px, keep types compatible.
                b_val = base_props.get(prop_name, defaults[prop_name])
                overrides = [
                    (c, d.get(prop_name, defaults[prop_name]))
                    for c, d in resp_props_list
                ]
                # Guard percent vs non-percent type compatibility in Slint ternaries.
                if prop_name in _LENGTH_LIKE_SLINT_PROPS and overrides:
                    all_vals = [b_val, *(v for _, v in overrides)]
                    if any(_is_percent(v) for v in all_vals) and any(
                        not _is_percent(v) for v in all_vals
                    ):
                        b_val = _resolve_percent_for_length(b_val, prop_name)
                        overrides = [
                            (c, _resolve_percent_for_length(v, prop_name))
                            for c, v in overrides
                        ]
                final_val = _build_ternary(b_val, overrides) if overrides else b_val
                _set_or_replace_prop(cell, SlintProperty(prop_name, final_val, "raw"))

        grid_children: list[SlintNode | SlintComment] = []
        prev_in_grid = ctx.in_grid_cell
        for idx, child in enumerate(flow_children):
            ctx.in_grid_cell = True
            try:
                rendered = self._convert_node(child, ctx)
            finally:
                ctx.in_grid_cell = prev_in_grid
            if not rendered:
                continue
            if len(rendered) == 1 and isinstance(rendered[0], SlintNode):
                cell = rendered[0]
                bp = base_placements[idx]
                row_overrides = [
                    (cond, str(pl[idx].row)) for cond, *_, pl in resp_states
                ]
                col_overrides = [
                    (cond, str(pl[idx].col)) for cond, *_, pl in resp_states
                ]
                colspan_overrides = [
                    (cond, str(pl[idx].colspan)) for cond, *_, pl in resp_states
                ]
                rowspan_overrides = [
                    (cond, str(pl[idx].rowspan)) for cond, *_, pl in resp_states
                ]

                _set_or_replace_prop(
                    cell,
                    SlintProperty("row", _build_ternary(str(bp.row), row_overrides), "raw"),
                )
                _set_or_replace_prop(
                    cell,
                    SlintProperty("col", _build_ternary(str(bp.col), col_overrides), "raw"),
                )
                if bp.colspan > 1 or any(val != "1" for _, val in colspan_overrides):
                    _set_or_replace_prop(
                        cell,
                        SlintProperty(
                            "colspan",
                            _build_ternary(str(bp.colspan), colspan_overrides),
                            "raw",
                        ),
                    )
                if bp.rowspan > 1 or any(val != "1" for _, val in rowspan_overrides):
                    _set_or_replace_prop(
                        cell,
                        SlintProperty(
                            "rowspan",
                            _build_ternary(str(bp.rowspan), rowspan_overrides),
                            "raw",
                        ),
                    )

                # Column track sizing across base + @media overrides (single-column cells).
                base_col_props = (
                    _compute_track_cell_props(
                        col_tracks, bp.col, "h", auto_tracks=auto_col_tracks
                    )
                    if bp.colspan == 1
                    else {}
                )
                resp_col_props = [
                    (
                        cond,
                        _compute_track_cell_props(
                            r_cols, pl[idx].col, "h", auto_tracks=r_acols
                        )
                        if pl[idx].colspan == 1
                        else {},
                    )
                    for cond, r_cols, _, r_acols, _, _, pl in resp_states
                ]
                _apply_axis_track_props(cell, "h", base_col_props, resp_col_props)

                # Row track sizing across base + @media overrides (single-row cells).
                base_row_props = (
                    _compute_track_cell_props(
                        row_tracks,
                        bp.row,
                        "v",
                        auto_tracks=auto_row_tracks,
                        has_definite_axis_size=has_definite_height,
                    )
                    if bp.rowspan == 1
                    else {}
                )
                resp_row_props = [
                    (
                        cond,
                        _compute_track_cell_props(
                            r_rows,
                            pl[idx].row,
                            "v",
                            auto_tracks=r_arows,
                            has_definite_axis_size=r_def_h,
                        )
                        if pl[idx].rowspan == 1
                        else {},
                    )
                    for cond, _, r_rows, _, r_arows, r_def_h, pl in resp_states
                ]
                _apply_axis_track_props(cell, "v", base_row_props, resp_row_props)

                grid_children.append(cell)
            else:
                grid_children.extend(rendered)

        for item in grid_children:
            if isinstance(item, SlintNode):
                _sanitize_layout_child_sizing(item, "GridLayout")
                _reconcile_dimension_constraints(item)

        return SlintNode(
            element="GridLayout",
            properties=layout_props,
            children=grid_children,
        )

    def _convert_container(
        self,
        node: IRNode,
        ctx: _ConvertContext,
        skip_paint: bool = False,
        responsive: list[tuple[str, dict[str, str]]] | None = None,
    ) -> list[SlintNode | SlintComment]:
        styles = node.styles
        resp = responsive if responsive is not None else self._translate_responsive(node, ctx)

        # Overflow handling (shorthand + per-axis).
        overflow = styles.get("overflow", "")
        overflow_x = styles.get("overflow-x", overflow)
        overflow_y = styles.get("overflow-y", overflow)
        is_scrollable = overflow_x in ("scroll", "auto") or overflow_y in ("scroll", "auto")

        paint_props = (
            []
            if skip_paint
            else self._collect_css_props(
                styles, "paint", responsive=resp, ctx=ctx, tag_name=node.tag
            )
        )
        if not skip_paint and not is_scrollable and (
            overflow == "hidden" or overflow_x == "hidden" or overflow_y == "hidden"
        ):
            paint_props.append(SlintProperty("clip", "true", "raw"))

        # Separate positioned overlay children (absolute / fixed).
        flow_children: list[IRChild] = []
        overlay_children: list[IRNode] = []
        for child in node.children:
            if isinstance(child, IRNode):
                pos = child.styles.get("position", "")
                if pos in ("absolute", "fixed"):
                    overlay_children.append(child)
                    continue
                if pos == "sticky":
                    ctx.diagnostics.append(
                        Diagnostic(
                            level="info",
                            message=f"position: sticky on <{child.tag}> rendered in normal flow",
                            tag=child.tag,
                        )
                    )
            flow_children.append(child)

        # Propagate definite/indefinite parent dimension context to descendants.
        prev_def_w = ctx.parent_definite_width
        prev_def_h = ctx.parent_definite_height
        display = styles.get("display", "")
        if skip_paint:
            child_def_w = True
            child_def_h = prev_def_h or _is_definite_length(styles.get("height"), False)
        else:
            child_def_w = _is_definite_length(styles.get("width"), prev_def_w) or (
                prev_def_w and display != "inline-flex"
            )
            child_def_h = _is_definite_length(styles.get("height"), prev_def_h)
        ctx.parent_definite_width = child_def_w
        ctx.parent_definite_height = child_def_h

        # Handle align-items: baseline approximation (not in Slint CrossAxisAlignment).
        layout_props = self._collect_css_props(styles, "layout", responsive=resp)
        if styles.get("align-items", "").strip().lower() == "baseline":
            ctx.diagnostics.append(
                Diagnostic(
                    level="info",
                    message=f"align-items: baseline approximated as start on <{node.tag}>",
                    tag=node.tag,
                )
            )
            if not any(p.name == "cross-axis-alignment" for p in layout_props):
                layout_props.append(
                    SlintProperty("cross-axis-alignment", "start", "raw")
                )
        is_flex = display in ("flex", "inline-flex") or any(
            rs.get("display") in ("flex", "inline-flex") for _, rs in resp
        )
        default_dir = "row" if display in ("flex", "inline-flex") else "column"
        direction = styles.get("flex-direction", default_dir)
        is_grid = display == "grid"
        is_row = direction in ("row", "row-reverse") and not is_grid
        is_reverse = direction in ("row-reverse", "column-reverse")

        # Detect responsive flex-direction changes and flex-wrap usage.
        dir_flips = [
            (cond, rs["flex-direction"])
            for cond, rs in resp
            if "flex-direction" in rs and rs["flex-direction"] != direction
        ]
        flex_wrap = styles.get("flex-wrap", "nowrap").strip().lower()
        wrap_overrides: list[tuple[str, str]] = []
        for cond, rs in resp:
            if "flex-wrap" in rs:
                mapped_rw = _map_flex_wrap_value(rs["flex-wrap"])
                if mapped_rw is not None:
                    wrap_overrides.append((cond, mapped_rw))

        has_wrap = flex_wrap in ("wrap", "wrap-reverse") or any(
            val in ("wrap", "wrap-reverse") for _, val in wrap_overrides
        )
        has_align_content = "align-content" in styles or any(
            "align-content" in rs for _, rs in resp
        )
        has_distinct_gaps = (
            "row-gap" in styles
            and "column-gap" in styles
            and styles["row-gap"] != styles["column-gap"]
        ) or any("row-gap" in rs or "column-gap" in rs for _, rs in resp)

        cross_axis_flip = not is_grid and any(
            (fd in ("row", "row-reverse")) != is_row for _, fd in dir_flips
        )
        # Slint 1.19.1 limitation: a column FlexboxLayout does not propagate its width
        # to a wrapping child FlexboxLayout when computing vertical LayoutInfo, causing
        # wrapped rows to overflow/overlap following siblings. Use GridLayout for a
        # direction-flipping container when a descendant wraps.
        grid_fallback_for_wrapping = (
            cross_axis_flip and _has_wrapping_flex_descendant(node)
        )

        has_dynamic_grid_repeater = False
        if is_grid:
            expanded_grid_children: list[IRChild] = []
            for fc in flow_children:
                if isinstance(fc, IRRepeatNode):
                    static_iter = self._resolve_static_iterable(fc.iterable, ctx)
                    if static_iter is None:
                        has_dynamic_grid_repeater = True
                        break
                    items_list, _ = static_iter
                    # Keep the original repeaters for unrolling below.
                    expanded_grid_children.append(fc)
                else:
                    expanded_grid_children.append(fc)
            if has_dynamic_grid_repeater:
                ctx.diagnostics.append(
                    Diagnostic(
                        level="info",
                        message=(
                            f"dynamic repeater inside CSS grid <{node.tag}> "
                            "approximated with wrapping FlexboxLayout"
                        ),
                        tag=node.tag,
                    )
                )
                is_grid = False
                is_flex = True
                is_row = True
                flex_wrap = "wrap"
                has_wrap = True

        use_flexbox = not is_grid and not grid_fallback_for_wrapping and is_flex and (
            has_wrap
            or is_reverse
            or bool(dir_flips)
            or has_align_content
            or has_distinct_gaps
        )

        # Normalize layout properties to those supported by the target Slint layout.
        if is_grid or grid_fallback_for_wrapping:
            layout_props = [
                p
                for p in layout_props
                if p.name
                not in ("alignment", "cross-axis-alignment", "cross-axis-line-alignment")
            ]
            if is_grid:
                for unsupported_prop in (
                    "justify-content",
                    "align-items",
                    "align-content",
                    "justify-items",
                    "place-items",
                    "grid-template-areas",
                ):
                    if unsupported_prop in styles:
                        ctx.diagnostics.append(
                            Diagnostic(
                                level="info",
                                message=(
                                    f"{unsupported_prop} on CSS Grid container <{node.tag}> "
                                    "has no direct Slint GridLayout equivalent"
                                ),
                                tag=node.tag,
                            )
                        )
            if grid_fallback_for_wrapping:
                ctx.diagnostics.append(
                    Diagnostic(
                        level="info",
                        message=(
                            f"responsive flex-direction container <{node.tag}> with wrapping "
                            "descendant lowered to GridLayout (Slint 1.19.1 column FlexboxLayout "
                            "height-for-width limitation)"
                        ),
                        tag=node.tag,
                    )
                )
        elif use_flexbox:
            mapped_base_wrap = _map_flex_wrap_value(flex_wrap) or "no-wrap"
            wrap_expr = (
                _build_ternary(mapped_base_wrap, wrap_overrides)
                if wrap_overrides
                else mapped_base_wrap
            )
            dir_expr = _build_ternary(direction, dir_flips) if dir_flips else direction
            layout_props.append(SlintProperty("flex-direction", dir_expr, "raw"))
            layout_props.append(SlintProperty("flex-wrap", wrap_expr, "raw"))
            if has_align_content and not has_wrap:
                ctx.diagnostics.append(
                    Diagnostic(
                        level="info",
                        message=f"align-content on non-wrapping container <{node.tag}> has no effect unless items wrap",
                        tag=node.tag,
                    )
                )
        else:
            has_spacing = any(p.name == "spacing" for p in layout_props)
            if not has_spacing:
                axis_gap = styles.get("column-gap" if is_row else "row-gap")
                if axis_gap:
                    layout_props.append(SlintProperty("spacing", axis_gap, "raw"))
            layout_props = [
                p
                for p in layout_props
                if p.name
                not in ("spacing-horizontal", "spacing-vertical", "cross-axis-line-alignment")
            ]

        align_overrides = [
            (cond, rs["align-items"])
            for cond, rs in resp
            if "align-items" in rs
        ]
        has_main_spacer = False
        has_base_growing_child = False
        resp_growing_conds: list[str] = []

        if is_grid:
            has_grid_non_ir = any(not isinstance(fc, IRNode) for fc in flow_children)
            if has_grid_non_ir:
                grid_items: list[SlintNode | SlintComment | SlintSlot] = []
                for fc in flow_children:
                    if isinstance(fc, IRRepeatNode):
                        static_iter = self._resolve_static_iterable(fc.iterable, ctx)
                        if static_iter is not None:
                            items_list, item_t = static_iter
                            for idx_val, item_expr in enumerate(items_list):
                                if ctx.scope is not None:
                                    ctx.scope.push_const_loop(
                                        fc.item_name,
                                        item_expr,
                                        item_t,
                                        fc.index_name,
                                        idx_val,
                                    )
                                try:
                                    grid_items.extend(
                                        self._convert_child(
                                            fc.template, ctx, parent_layout="GridLayout"
                                        )
                                    )
                                finally:
                                    if ctx.scope is not None:
                                        ctx.scope.pop_const_loop()
                            continue
                    grid_items.extend(
                        self._convert_child(fc, ctx, parent_layout="GridLayout")
                    )
                col_tracks = (
                    _parse_grid_tracks(
                        styles.get("grid-template-columns", ""),
                        len(grid_items),
                        ctx.diagnostics,
                        node.tag,
                    )
                    if styles.get("grid-template-columns")
                    else []
                )
                num_cols = max(1, len(col_tracks)) if col_tracks else max(1, len(grid_items))
                placed_grid: list[SlintNode | SlintComment | SlintSlot] = []
                for g_idx, g_item in enumerate(grid_items):
                    if isinstance(g_item, SlintNode):
                        _set_or_replace_prop(
                            g_item, SlintProperty("row", str(g_idx // num_cols), "raw")
                        )
                        _set_or_replace_prop(
                            g_item, SlintProperty("col", str(g_idx % num_cols), "raw")
                        )
                        if col_tracks:
                            track_props = _compute_track_cell_props(
                                col_tracks, g_idx % num_cols, "h"
                            )
                            for tp_k, tp_v in track_props.items():
                                if _get_prop_value(g_item, tp_k) is None:
                                    g_item.properties.append(
                                        SlintProperty(tp_k, tp_v, "raw")
                                    )
                        _sanitize_layout_child_sizing(g_item, "GridLayout")
                        _reconcile_dimension_constraints(g_item)
                    placed_grid.append(g_item)
                layout_node = SlintNode(
                    element="GridLayout",
                    properties=layout_props,
                    children=placed_grid,
                )
            else:
                layout_node = self._convert_grid_container(
                    node, flow_children, layout_props, resp, ctx
                )
        elif grid_fallback_for_wrapping:
            container_align = styles.get("align-items")
            slint_align = (
                _map_cross_align_value(
                    container_align, False, "align-items", node.tag, ctx
                )
                if container_align
                else None
            )
            grid_children: list[SlintNode | SlintComment] = []
            rendered_cells: list[tuple[IRNode, SlintNode]] = []
            for idx, child in enumerate(flow_children):
                if not isinstance(child, IRNode):
                    grid_children.extend(
                        self._convert_child(child, ctx, parent_layout="GridLayout")
                    )
                    continue
                rendered = self._convert_node(child, ctx)
                if not rendered:
                    continue
                if len(rendered) == 1 and isinstance(rendered[0], SlintNode):
                    cell = rendered[0]
                    if slint_align and is_row:
                        wrapper = SlintNode(
                            element="VerticalLayout",
                            properties=[SlintProperty("alignment", slint_align, "raw")],
                        )
                        cell = _wrap_preserving_hoisted(wrapper, cell)
                    base_r = "0" if is_row else str(idx)
                    base_c = str(idx) if is_row else "0"
                    r_over = [
                        (cond, "0" if fd in ("row", "row-reverse") else str(idx))
                        for cond, fd in dir_flips
                    ]
                    c_over = [
                        (cond, str(idx) if fd in ("row", "row-reverse") else "0")
                        for cond, fd in dir_flips
                    ]
                    _set_or_replace_prop(
                        cell,
                        SlintProperty("row", _build_ternary(base_r, r_over), "raw"),
                    )
                    _set_or_replace_prop(
                        cell,
                        SlintProperty("col", _build_ternary(base_c, c_over), "raw"),
                    )
                    rendered_cells.append((child, cell))
                    grid_children.append(cell)
                else:
                    grid_children.extend(rendered)

            if is_row and len(rendered_cells) >= 2:
                col_flip_conds = [
                    cond for cond, fd in dir_flips if fd not in ("row", "row-reverse")
                ]
                for i in range(1, len(rendered_cells)):
                    child_ir, cell_node = rendered_cells[i]
                    if child_ir.styles.get("margin-left") == "auto":
                        prev_cell = rendered_cells[i - 1][1]
                        if _get_prop_value(prev_cell, "horizontal-stretch") is None:
                            stretch_expr = (
                                _build_ternary("1", [(c, "0") for c in col_flip_conds])
                                if col_flip_conds
                                else "1"
                            )
                            _set_or_replace_prop(
                                prev_cell,
                                SlintProperty("horizontal-stretch", stretch_expr, "raw"),
                            )
                        if _get_prop_value(cell_node, "horizontal-stretch") is None:
                            _set_or_replace_prop(
                                cell_node,
                                SlintProperty("horizontal-stretch", "0", "raw"),
                            )

            layout_node = SlintNode(
                element="GridLayout",
                properties=layout_props,
                children=grid_children,
            )
        else:
            layout_type = (
                "FlexboxLayout"
                if use_flexbox
                else ("HorizontalLayout" if is_row else "VerticalLayout")
            )
            container_align = styles.get("align-items")
            built_children: list[SlintNode | SlintComment] = []

            # Detect 2-child margin-left/top: auto push -> alignment: space-between
            # (with responsive fallback to start when the auto margin is cleared).
            has_explicit_alignment = any(
                p.name == "alignment" for p in layout_props
            )
            auto_margin_prop = "margin-left" if is_row else "margin-top"
            use_space_between_for_auto = False
            auto_space_between_expr: str | None = None
            if (
                not has_explicit_alignment
                and len(flow_children) == 2
                and isinstance(flow_children[0], IRNode)
                and isinstance(flow_children[1], IRNode)
                and flow_children[1].styles.get(auto_margin_prop) == "auto"
                and flow_children[0].styles.get("margin-right" if is_row else "margin-bottom") != "auto"
                and flow_children[1].styles.get("margin-right" if is_row else "margin-bottom") != "auto"
                and not any(
                    (g := c.styles.get("flex-grow")) is not None
                    and g not in ("0", "0.0")
                    for c in flow_children
                    if isinstance(c, IRNode)
                )
            ):
                child1_resp = self._translate_responsive(flow_children[1], ctx)
                clear_conds = _margin_auto_clear_conditions(child1_resp, auto_margin_prop)
                use_space_between_for_auto = True
                auto_space_between_expr = (
                    _build_ternary("space-between", [(c, "start") for c in clear_conds])
                    if clear_conds
                    else "space-between"
                )

            for idx, child in enumerate(flow_children):
                if not isinstance(child, IRNode):
                    built_children.extend(
                        self._convert_child(child, ctx, parent_layout=layout_type)
                    )
                    continue
                rendered = self._convert_node(child, ctx)
                if not rendered:
                    continue
                child_resp = self._translate_responsive(child, ctx)
                rendered, child_base_grow, child_resp_grows = self._apply_flex_child_props(
                    child,
                    rendered,
                    is_row,
                    container_align,
                    ctx,
                    child_resp=child_resp,
                    container_dir_flips=dir_flips,
                    container_align_overrides=align_overrides,
                )
                if child_base_grow:
                    has_base_growing_child = True
                for gc in child_resp_grows:
                    if gc not in resp_growing_conds:
                        resp_growing_conds.append(gc)

                if use_space_between_for_auto and idx == 1:
                    built_children.extend(rendered)
                    continue

                if is_row:
                    ml_auto = child.styles.get("margin-left") == "auto"
                    mr_auto = child.styles.get("margin-right") == "auto"
                    if ml_auto and not mr_auto:
                        clear_conds = _margin_auto_clear_conditions(
                            child_resp, "margin-left"
                        )
                        spacer = SlintNode(
                            element="Rectangle",
                            properties=[SlintProperty("horizontal-stretch", "1", "raw")],
                            inline=True,
                            condition=(
                                f"!({' || '.join(clear_conds)})" if clear_conds else None
                            ),
                        )
                        has_main_spacer = True
                        built_children.append(spacer)
                    built_children.extend(rendered)
                    if mr_auto and not ml_auto:
                        clear_conds = _margin_auto_clear_conditions(
                            child_resp, "margin-right"
                        )
                        spacer = SlintNode(
                            element="Rectangle",
                            properties=[SlintProperty("horizontal-stretch", "1", "raw")],
                            inline=True,
                            condition=(
                                f"!({' || '.join(clear_conds)})" if clear_conds else None
                            ),
                        )
                        has_main_spacer = True
                        built_children.append(spacer)
                else:
                    mt_auto = child.styles.get("margin-top") == "auto"
                    mb_auto = child.styles.get("margin-bottom") == "auto"
                    if mt_auto and not mb_auto:
                        clear_conds = _margin_auto_clear_conditions(
                            child_resp, "margin-top"
                        )
                        spacer = SlintNode(
                            element="Rectangle",
                            properties=[SlintProperty("vertical-stretch", "1", "raw")],
                            inline=True,
                            condition=(
                                f"!({' || '.join(clear_conds)})" if clear_conds else None
                            ),
                        )
                        has_main_spacer = True
                        built_children.append(spacer)
                    built_children.extend(rendered)
                    if mb_auto and not mt_auto:
                        clear_conds = _margin_auto_clear_conditions(
                            child_resp, "margin-bottom"
                        )
                        spacer = SlintNode(
                            element="Rectangle",
                            properties=[SlintProperty("vertical-stretch", "1", "raw")],
                            inline=True,
                            condition=(
                                f"!({' || '.join(clear_conds)})" if clear_conds else None
                            ),
                        )
                        has_main_spacer = True
                        built_children.append(spacer)

            if use_space_between_for_auto and auto_space_between_expr is not None:
                layout_props.append(
                    SlintProperty("alignment", auto_space_between_expr, "raw")
                )

            layout_node = SlintNode(
                element=layout_type,
                properties=layout_props,
                children=built_children,
            )

        ctx.parent_definite_width = prev_def_w
        ctx.parent_definite_height = prev_def_h

        for child_item in layout_node.children:
            if isinstance(child_item, SlintNode):
                _sanitize_layout_child_sizing(child_item, layout_node.element)
                _reconcile_dimension_constraints(child_item)

        # Align main axis for CSS flex-start / flex-grow semantics:
        # - FlexboxLayout defaults to `start`; emit `stretch` only when items grow
        #   (or `cond ? stretch : start` when growth is conditional, avoiding Taffy's
        #   all-zero-stretch fallback).
        # - HorizontalLayout / VerticalLayout default to `stretch`; emit `start` when
        #   no item grows (or `cond ? stretch : start` for conditional growth).
        if (
            layout_node.element in ("HorizontalLayout", "VerticalLayout", "FlexboxLayout")
            and layout_node.children
        ):
            has_explicit_alignment = any(
                p.name == "alignment" for p in layout_node.properties
            )
            main_stretch = "horizontal-stretch" if is_row else "vertical-stretch"
            child_nodes = [c for c in layout_node.children if isinstance(c, SlintNode)]
            has_static_grow = (
                has_main_spacer
                or has_base_growing_child
                or any(
                    (sv := _get_prop_value(c, main_stretch)) is not None
                    and "?" not in sv
                    and sv not in ("0", "0.0")
                    for c in child_nodes
                )
            )
            if not resp_growing_conds:
                # Pick up conditional growth generated from responsive-only width/height: 100%.
                for c in child_nodes:
                    sv = _get_prop_value(c, main_stretch)
                    if sv and "?" in sv and ": 0" in sv:
                        m = re.match(r"^(.+?)\s*\?", sv)
                        if m and m.group(1).strip() not in resp_growing_conds:
                            resp_growing_conds.append(m.group(1).strip())

            def _pin_non_growing() -> None:
                for c in child_nodes:
                    if _get_prop_value(c, main_stretch) is None and c.element != "Text":
                        _set_or_replace_prop(
                            c, SlintProperty(main_stretch, "0", "raw")
                        )

            if layout_node.element == "FlexboxLayout":
                if has_static_grow:
                    _set_or_replace_prop(
                        layout_node, SlintProperty("alignment", "stretch", "raw")
                    )
                    _pin_non_growing()
                elif not has_explicit_alignment and resp_growing_conds:
                    cond_expr = " || ".join(resp_growing_conds)
                    _set_or_replace_prop(
                        layout_node,
                        SlintProperty("alignment", f"{cond_expr} ? stretch : start", "raw"),
                    )
                    _pin_non_growing()
            elif not has_explicit_alignment:
                if has_static_grow:
                    _pin_non_growing()
                elif resp_growing_conds:
                    cond_expr = " || ".join(resp_growing_conds)
                    _set_or_replace_prop(
                        layout_node,
                        SlintProperty("alignment", f"{cond_expr} ? stretch : start", "raw"),
                    )
                    _pin_non_growing()
                elif layout_node.element == "HorizontalLayout":
                    layout_node.properties.append(
                        SlintProperty("alignment", "start", "raw")
                    )
                else:
                    has_stretchable_child = any(
                        c.element not in _NON_STRETCH_VERTICAL_LEAVES
                        for c in child_nodes
                    )
                    has_v_constraint = is_scrollable or any(
                        k in styles
                        for k in ("height", "min-height", "max-height", "vertical-stretch")
                    )
                    if has_stretchable_child or has_v_constraint:
                        layout_node.properties.append(
                            SlintProperty("alignment", "start", "raw")
                        )

        # Build positioned overlay nodes and per-side border dividers.
        overlay_nodes: list[SlintNode | SlintComment] = []
        for ochild in overlay_children:
            overlay_nodes.extend(self._convert_positioned_overlay(ochild, ctx))
        side_dividers = [] if skip_paint else self._build_side_borders(styles)

        only_stretch_paint = bool(paint_props) and all(
            p.name in _STRETCH_PROPS for p in paint_props
        )
        only_box_paint = bool(paint_props) and all(
            p.name in _WRAPPER_BOX_PROPS for p in paint_props
        )

        if is_scrollable:
            ctx.helpers.add("WebScrollView")

            def _policy_for_axis(mode: str) -> str:
                if mode == "scroll":
                    return "ScrollBarPolicy.always-on"
                if mode == "auto":
                    return "ScrollBarPolicy.as-needed"
                return "ScrollBarPolicy.always-off"

            scroll_node = SlintNode(
                element="WebScrollView",
                properties=[
                    SlintProperty(
                        "horizontal-scrollbar-policy",
                        _policy_for_axis(overflow_x),
                        "raw",
                    ),
                    SlintProperty(
                        "vertical-scrollbar-policy",
                        _policy_for_axis(overflow_y),
                        "raw",
                    ),
                ],
                children=[layout_node],
            )
            if overflow_x not in ("scroll", "auto"):
                scroll_node.properties.append(
                    SlintProperty("horizontal-scrolling-enabled", "false", "raw")
                )
            if overflow_y not in ("scroll", "auto"):
                scroll_node.properties.append(
                    SlintProperty("vertical-scrolling-enabled", "false", "raw")
                )

            # CSS-derived scrollbar styling (standard scrollbar-width/color + webkit pseudo-elements).
            sb_width = styles.get("scrollbar-width", "").strip().lower()
            if sb_width == "none":
                _set_or_replace_prop(
                    scroll_node,
                    SlintProperty(
                        "horizontal-scrollbar-policy",
                        "ScrollBarPolicy.always-off",
                        "raw",
                    ),
                )
                _set_or_replace_prop(
                    scroll_node,
                    SlintProperty(
                        "vertical-scrollbar-policy",
                        "ScrollBarPolicy.always-off",
                        "raw",
                    ),
                )
            elif sb_width == "thin":
                _set_or_replace_prop(
                    scroll_node, SlintProperty("scrollbar-size", "6px", "raw")
                )

            sb_color = styles.get("scrollbar-color", "").strip()
            if sb_color and sb_color.lower() != "auto":
                parts = _split_top_level_spaces(sb_color)
                if len(parts) >= 2:
                    thumb_col, track_col = parts[0], parts[1]
                    _set_or_replace_prop(
                        scroll_node,
                        SlintProperty("scrollbar-thumb-color", thumb_col, "raw"),
                    )
                    _set_or_replace_prop(
                        scroll_node,
                        SlintProperty("scrollbar-thumb-hover-color", thumb_col, "raw"),
                    )
                    _set_or_replace_prop(
                        scroll_node,
                        SlintProperty("scrollbar-thumb-active-color", thumb_col, "raw"),
                    )
                    _set_or_replace_prop(
                        scroll_node,
                        SlintProperty("scrollbar-track-color", track_col, "raw"),
                    )

            wk_bar = node.state_styles.get("scrollbar", {})
            wk_size = wk_bar.get("width") or wk_bar.get("height")
            if wk_size and wk_size not in ("auto", "none"):
                _set_or_replace_prop(
                    scroll_node, SlintProperty("scrollbar-size", wk_size, "raw")
                )
            wk_track = node.state_styles.get("scrollbar-track", {})
            if "background" in wk_track:
                _set_or_replace_prop(
                    scroll_node,
                    SlintProperty("scrollbar-track-color", wk_track["background"], "raw"),
                )
            wk_thumb = node.state_styles.get("scrollbar-thumb", {})
            if "background" in wk_thumb:
                _set_or_replace_prop(
                    scroll_node,
                    SlintProperty("scrollbar-thumb-color", wk_thumb["background"], "raw"),
                )
                _set_or_replace_prop(
                    scroll_node,
                    SlintProperty(
                        "scrollbar-thumb-hover-color", wk_thumb["background"], "raw"
                    ),
                )
                _set_or_replace_prop(
                    scroll_node,
                    SlintProperty(
                        "scrollbar-thumb-active-color", wk_thumb["background"], "raw"
                    ),
                )
            if "border-radius" in wk_thumb:
                _set_or_replace_prop(
                    scroll_node,
                    SlintProperty("scrollbar-radius", wk_thumb["border-radius"], "raw"),
                )
            wk_thumb_hover = node.state_styles.get("scrollbar-thumb-hover", {})
            if "background" in wk_thumb_hover:
                _set_or_replace_prop(
                    scroll_node,
                    SlintProperty(
                        "scrollbar-thumb-hover-color", wk_thumb_hover["background"], "raw"
                    ),
                )
            wk_thumb_active = node.state_styles.get("scrollbar-thumb-active", {})
            if "background" in wk_thumb_active:
                _set_or_replace_prop(
                    scroll_node,
                    SlintProperty(
                        "scrollbar-thumb-active-color",
                        wk_thumb_active["background"],
                        "raw",
                    ),
                )

            if overflow_x == "hidden" and overflow_y in ("scroll", "auto"):
                scroll_node.properties.append(
                    SlintProperty("content-width", "self.visible-width", "raw")
                )
                ctx.diagnostics.append(
                    Diagnostic(
                        level="info",
                        message=f"overflow-x: hidden with overflow-y: {overflow_y} approximated on <{node.tag}>",
                        tag=node.tag,
                    )
                )
            elif overflow_y in ("scroll", "auto") and overflow_x not in ("scroll", "auto"):
                scroll_node.properties.append(
                    SlintProperty("content-width", "self.visible-width", "raw")
                )
            elif overflow_y == "hidden" and overflow_x in ("scroll", "auto"):
                scroll_node.properties.append(
                    SlintProperty("content-height", "self.visible-height", "raw")
                )
                ctx.diagnostics.append(
                    Diagnostic(
                        level="info",
                        message=f"overflow-y: hidden with overflow-x: {overflow_x} approximated on <{node.tag}>",
                        tag=node.tag,
                    )
                )
            elif overflow_x in ("scroll", "auto") and overflow_y not in ("scroll", "auto"):
                scroll_node.properties.append(
                    SlintProperty("content-height", "self.visible-height", "raw")
                )

            def _apply_intrinsic_scroll_sizing(
                target_box: SlintNode, inner_scroll: SlintNode
            ) -> None:
                if (
                    _get_prop_value(target_box, "height") is None
                    and _get_prop_value(target_box, "preferred-height") is None
                    and _get_prop_value(target_box, "vertical-stretch") is None
                ):
                    max_h = _get_prop_value(target_box, "max-height")
                    if max_h is not None:
                        bound_h = f"({max_h})" if "?" in max_h else max_h
                        _set_or_replace_prop(
                            inner_scroll,
                            SlintProperty(
                                "preferred-height",
                                f"min(self.natural-height, {bound_h})",
                                "raw",
                            ),
                        )
                        if inner_scroll is not target_box:
                            _set_or_replace_prop(
                                inner_scroll,
                                SlintProperty("max-height", max_h, "raw"),
                            )
                    else:
                        _set_or_replace_prop(
                            inner_scroll,
                            SlintProperty(
                                "preferred-height", "self.natural-height", "raw"
                            ),
                        )
                    _set_or_replace_prop(
                        target_box, SlintProperty("vertical-stretch", "0", "raw")
                    )
                    if inner_scroll is not target_box:
                        _set_or_replace_prop(
                            inner_scroll,
                            SlintProperty("vertical-stretch", "0", "raw"),
                        )

                if (
                    overflow_x in ("scroll", "auto")
                    and _get_prop_value(target_box, "width") is None
                    and _get_prop_value(target_box, "preferred-width") is None
                    and _get_prop_value(target_box, "horizontal-stretch") is None
                ):
                    max_w = _get_prop_value(target_box, "max-width")
                    if max_w is not None:
                        bound_w = f"({max_w})" if "?" in max_w else max_w
                        _set_or_replace_prop(
                            inner_scroll,
                            SlintProperty(
                                "preferred-width",
                                f"min(self.natural-width, {bound_w})",
                                "raw",
                            ),
                        )
                        if inner_scroll is not target_box:
                            _set_or_replace_prop(
                                inner_scroll,
                                SlintProperty("max-width", max_w, "raw"),
                            )
                        _set_or_replace_prop(
                            target_box,
                            SlintProperty("horizontal-stretch", "0", "raw"),
                        )
                        if inner_scroll is not target_box:
                            _set_or_replace_prop(
                                inner_scroll,
                                SlintProperty("horizontal-stretch", "0", "raw"),
                            )

                # Propagate inner WebScrollView preferred size onto an outer painted Rectangle
                # so parent layouts respect intrinsic/max-height constraints.
                if inner_scroll is not target_box:
                    inner_pref_h = _get_prop_value(inner_scroll, "preferred-height")
                    inner_pref_w = _get_prop_value(inner_scroll, "preferred-width")
                    if inner_pref_h is not None or inner_pref_w is not None:
                        if not inner_scroll.node_id:
                            inner_scroll.node_id = ctx.next_id("scroll")
                        if inner_pref_h is not None and _get_prop_value(target_box, "preferred-height") is None:
                            _set_or_replace_prop(
                                target_box,
                                SlintProperty(
                                    "preferred-height",
                                    f"{inner_scroll.node_id}.preferred-height",
                                    "raw",
                                ),
                            )
                        if inner_pref_w is not None and _get_prop_value(target_box, "preferred-width") is None:
                            _set_or_replace_prop(
                                target_box,
                                SlintProperty(
                                    "preferred-width",
                                    f"{inner_scroll.node_id}.preferred-width",
                                    "raw",
                                ),
                            )

            if (only_stretch_paint or only_box_paint) and not side_dividers and not overlay_nodes:
                for p in paint_props:
                    _set_or_replace_prop(scroll_node, p)
                _apply_intrinsic_scroll_sizing(scroll_node, scroll_node)
                return [scroll_node]
            if paint_props or side_dividers or overlay_nodes:
                outer_rect = SlintNode(
                    element="Rectangle",
                    properties=paint_props,
                    children=[scroll_node, *side_dividers, *overlay_nodes],
                )
                _apply_intrinsic_scroll_sizing(outer_rect, scroll_node)
                return [outer_rect]
            _apply_intrinsic_scroll_sizing(scroll_node, scroll_node)
            return [scroll_node]

        if only_stretch_paint and not side_dividers and not overlay_nodes:
            for p in paint_props:
                _set_or_replace_prop(layout_node, p)
            result_container: list[SlintNode | SlintComment] = [layout_node]
        elif paint_props or side_dividers or overlay_nodes:
            result_container = [
                SlintNode(
                    element="Rectangle",
                    properties=paint_props,
                    children=[layout_node, *side_dividers, *overlay_nodes],
                )
            ]
        else:
            result_container = [layout_node]

        if node.dynamic_styles and isinstance(result_container[0], SlintNode):
            self._apply_dynamic_styles(node, result_container[0], ctx)
        if node.events and isinstance(result_container[0], SlintNode):
            result_container = self._attach_generic_events(node, result_container, ctx)
        return result_container

    def _filter_widget_paint_props(
        self,
        paint_props: list[SlintProperty],
        element_name: str,
        node: IRNode,
        ctx: _ConvertContext,
    ) -> list[SlintProperty]:
        kept: list[SlintProperty] = []
        omitted: list[str] = []
        for prop in paint_props:
            if prop.name in RECTANGLE_ONLY_PROPS:
                omitted.append(prop.name)
            else:
                kept.append(prop)
        if omitted:
            ctx.diagnostics.append(
                Diagnostic(
                    level="info",
                    message=(
                        f"omitted unsupported surface properties ({', '.join(omitted)}) "
                        f"on {element_name} (<{node.tag}>)"
                    ),
                    tag=node.tag,
                )
            )
        return kept

    def _partition_surface_props(
        self, paint_props: list[SlintProperty]
    ) -> tuple[list[SlintProperty], list[SlintProperty]]:
        wrapper_props: list[SlintProperty] = []
        remaining_props: list[SlintProperty] = []
        for prop in paint_props:
            if prop.name in RECTANGLE_ONLY_PROPS or prop.name in _WRAPPER_BOX_PROPS:
                wrapper_props.append(prop)
            else:
                remaining_props.append(prop)
        return wrapper_props, remaining_props

    def _has_widget_styling(self, node: IRNode) -> bool:
        if any(k in _WIDGET_STYLE_TRIGGER_PROPS for k in node.styles):
            return True
        if any(k in node.state_styles for k in ("hover", "focus", "progress-bar", "progress-value")):
            return True
        return False

    def _extract_widget_padding_props(
        self,
        node: IRNode,
        resp: list[tuple[str, dict[str, str]]],
    ) -> list[SlintProperty]:
        raw_pads = [
            p
            for p in self._collect_css_props(node.styles, "layout", responsive=resp)
            if p.name in _PADDING_PROPS
        ]
        by_side: dict[str, SlintProperty] = {}
        for p in raw_pads:
            if p.name == "padding":
                for side in ("pad-top", "pad-right", "pad-bottom", "pad-left"):
                    by_side.setdefault(side, SlintProperty(side, p.value, p.kind))
            else:
                side = "pad-" + p.name[len("padding-") :]
                by_side[side] = SlintProperty(side, p.value, p.kind)
        ordered = ["pad-top", "pad-right", "pad-bottom", "pad-left"]
        return [by_side[k] for k in ordered if k in by_side]

    def _extract_widget_text_props(
        self,
        node: IRNode,
        resp: list[tuple[str, dict[str, str]]],
        ctx: _ConvertContext,
    ) -> list[SlintProperty]:
        out: list[SlintProperty] = []
        if "font-family" in node.styles:
            primary_font = _extract_primary_font(node.styles["font-family"])
            if primary_font:
                out.append(SlintProperty("font-family", primary_font, "string"))
        for p in self._collect_css_props(
            node.styles, "text", responsive=resp, ctx=ctx, tag_name=node.tag
        ):
            if p.name == "color":
                out.append(SlintProperty("text-color", p.value, p.kind))
            elif p.name in ("font-size", "font-weight"):
                out.append(p)
        return out

    def _normalize_progress_value(self, node: IRNode) -> str:
        raw_val = (node.attributes.get("value") or "0").strip()
        raw_max = (node.attributes.get("max") or "").strip()
        try:
            v = float(raw_val)
            m = float(raw_max) if raw_max else 1.0
            ratio = (v / m) if m > 0 else 0.0
            ratio = max(0.0, min(1.0, ratio))
            return f"{ratio:g}"
        except ValueError:
            return raw_val or "0"

    def _apply_dynamic_styles(
        self, node: IRNode, target: SlintNode, ctx: _ConvertContext
    ) -> None:
        if not node.dynamic_styles:
            return
        prop_map = {
            "color": "color",
            "background": "background",
            "background-color": "background",
            "opacity": "opacity",
            "width": "width",
            "height": "height",
            "min-width": "min-width",
            "min-height": "min-height",
            "max-width": "max-width",
            "max-height": "max-height",
            "font-size": "font-size",
            "border-color": "border-color",
            "border-width": "border-width",
            "border-radius": "border-radius",
            "visible": "visible",
        }
        for css_prop, expr in node.dynamic_styles.items():
            slint_prop = prop_map.get(css_prop.strip().lower())
            if slint_prop is None:
                ctx.diagnostics.append(
                    Diagnostic(
                        level="warning",
                        message=f"unsupported dynamic style '{css_prop}' on <{node.tag}>",
                        tag=node.tag,
                    )
                )
                continue
            val_s, _ = self._lower_expr(expr, ctx)
            dest = target
            if slint_prop in RECTANGLE_ONLY_PROPS and target.element != "Rectangle":
                if (
                    target.element in _STD_WIDGET_ELEMENTS
                    or target.element == "Text"
                    or target.element == "Image"
                ):
                    ctx.diagnostics.append(
                        Diagnostic(
                            level="warning",
                            message=(
                                f"dynamic surface style '{css_prop}' cannot be placed directly "
                                f"on {target.element} (<{node.tag}>)"
                            ),
                            tag=node.tag,
                        )
                    )
                    continue
            _set_or_replace_prop(dest, SlintProperty(slint_prop, val_s, "raw"))

    def _apply_dynamic_attributes(
        self, node: IRNode, target: SlintNode, ctx: _ConvertContext
    ) -> None:
        if not node.dynamic_attributes:
            return
        el = target.element
        for attr, expr in node.dynamic_attributes.items():
            low = attr.strip().lower()
            if low == "value":
                if el in ("LineEdit", "WebTextInput", "TextEdit"):
                    val_s = self._lower_expr_as_string(expr, ctx)
                    _set_or_replace_prop(target, SlintProperty("text", val_s, "raw"))
                elif el in ("ProgressIndicator", "WebProgress"):
                    val_s, _ = self._lower_expr(expr, ctx)
                    _set_or_replace_prop(target, SlintProperty("progress", val_s, "raw"))
                elif el in ("Slider", "SpinBox"):
                    val_s, _ = self._lower_expr(expr, ctx)
                    _set_or_replace_prop(target, SlintProperty("value", val_s, "raw"))
                else:
                    ctx.diagnostics.append(
                        Diagnostic(
                            level="info",
                            message=f"dynamic attribute 'value' ignored on {el} (<{node.tag}>)",
                            tag=node.tag,
                        )
                    )
            elif low == "placeholder" and el in ("LineEdit", "WebTextInput"):
                val_s = self._lower_expr_as_string(expr, ctx)
                _set_or_replace_prop(
                    target, SlintProperty("placeholder-text", val_s, "raw")
                )
            elif low == "disabled" and el in _STD_WIDGET_ELEMENTS:
                val_s, _ = self._lower_expr(expr, ctx, top_level=False)
                _set_or_replace_prop(target, SlintProperty("enabled", f"!{val_s}", "raw"))
            elif low == "checked" and el == "CheckBox":
                val_s, _ = self._lower_expr(expr, ctx)
                _set_or_replace_prop(target, SlintProperty("checked", val_s, "raw"))
            elif low == "src" and el == "Image":
                val_s, _ = self._lower_expr(expr, ctx)
                _set_or_replace_prop(target, SlintProperty("source", val_s, "raw"))
            elif low == "href" and node.role == "link":
                continue
            else:
                ctx.diagnostics.append(
                    Diagnostic(
                        level="info",
                        message=f"unsupported dynamic attribute '{attr}' on <{node.tag}>",
                        tag=node.tag,
                    )
                )

    def _attach_generic_events(
        self,
        node: IRNode,
        nodes: list[SlintNode | SlintComment],
        ctx: _ConvertContext,
    ) -> list[SlintNode | SlintComment]:
        if not node.events or not nodes or not isinstance(nodes[0], SlintNode):
            return nodes
        target = nodes[0]
        el = target.element
        for ev_name, actions in node.events.items():
            ev_low = ev_name.strip().lower()
            if ev_low == "click":
                stmts = self._lower_actions(actions, ctx)
                if not stmts:
                    continue
                body = self._format_action_body(stmts)
                if el in ("Button", "WebButton", "TouchArea"):
                    target.handlers = [
                        h for h in target.handlers if h.name != "clicked"
                    ]
                    target.handlers.append(SlintHandler(name="clicked", body=body))
                elif el == "Rectangle":
                    ta = SlintNode(
                        element="TouchArea",
                        properties=[SlintProperty("mouse-cursor", "pointer", "raw")],
                        handlers=[SlintHandler(name="clicked", body=body)],
                    )
                    target.children.append(ta)
                else:
                    wrapper = SlintNode(
                        element="TouchArea",
                        properties=[SlintProperty("mouse-cursor", "pointer", "raw")],
                        handlers=[SlintHandler(name="clicked", body=body)],
                    )
                    nodes[0] = _wrap_preserving_hoisted(wrapper, target)
                    target = nodes[0]
                    el = target.element
            elif ev_low in ("input", "change"):
                if el in ("LineEdit", "TextEdit"):
                    stmts = self._lower_actions(
                        actions, ctx, event_params={"value": ("text", IRType.string())}
                    )
                    if stmts:
                        target.handlers.append(
                            SlintHandler(
                                name="edited(text)", body=self._format_action_body(stmts)
                            )
                        )
                elif el == "WebTextInput":
                    stmts = self._lower_actions(
                        actions,
                        ctx,
                        event_params={"value": ("self.text", IRType.string())},
                    )
                    if stmts:
                        target.handlers.append(
                            SlintHandler(
                                name="changed text",
                                body=self._format_action_body(stmts),
                            )
                        )
                elif el == "CheckBox":
                    stmts = self._lower_actions(
                        actions,
                        ctx,
                        event_params={"checked": ("self.checked", IRType.bool())},
                    )
                    if stmts:
                        target.handlers.append(
                            SlintHandler(
                                name="toggled", body=self._format_action_body(stmts)
                            )
                        )
                elif el in ("ComboBox", "WebSelect"):
                    stmts = self._lower_actions(
                        actions, ctx, event_params={"value": ("val", IRType.string())}
                    )
                    if stmts:
                        target.handlers.append(
                            SlintHandler(
                                name="selected(val)",
                                body=self._format_action_body(stmts),
                            )
                        )
                else:
                    ctx.diagnostics.append(
                        Diagnostic(
                            level="warning",
                            message=f"unsupported event '{ev_name}' on {el} (<{node.tag}>)",
                            tag=node.tag,
                        )
                    )
            else:
                ctx.diagnostics.append(
                    Diagnostic(
                        level="warning",
                        message=f"unsupported event '{ev_name}' on <{node.tag}>",
                        tag=node.tag,
                    )
                )
        return nodes

    def _convert_text_node(
        self,
        node: IRNode,
        ctx: _ConvertContext,
    ) -> list[SlintNode]:
        if node.dynamic_text is not None:
            props: list[SlintProperty] = [
                SlintProperty("text", self._lower_expr_as_string(node.dynamic_text, ctx), "raw")
            ]
        else:
            raw_text = _apply_text_transform(node.text, node.styles.get("text-transform"))
            props = [SlintProperty("text", raw_text, "string")]
        if "font-family" in node.styles:
            primary_font = _extract_primary_font(node.styles["font-family"])
            if primary_font:
                props.append(SlintProperty("font-family", primary_font, "string"))
        text_css = self._collect_css_props(
            node.styles, "text", ctx=ctx, tag_name=node.tag
        )
        props, text_css = _merge_text_wrap_props(props, text_css)
        props.extend(text_css)
        return [SlintNode(element="Text", properties=props)]

    def _convert_styled_button(
        self,
        node: IRNode,
        spec: dict,
        ctx: _ConvertContext,
        resp: list[tuple[str, dict[str, str]]],
        paint_props: list[SlintProperty],
    ) -> list[SlintNode]:
        ctx.helpers.add("WebButton")
        props: list[SlintProperty] = []
        if node.dynamic_text is not None:
            props.append(
                SlintProperty(
                    "text", self._lower_expr_as_string(node.dynamic_text, ctx), "raw"
                )
            )
        else:
            raw_label = node.text or node.attributes.get("value", "")
            raw_label = _apply_text_transform(raw_label, node.styles.get("text-transform"))
            props.append(SlintProperty("text", raw_label, "string"))

        hover_bg = node.state_styles.get("hover", {}).get("background")
        for p in paint_props:
            if p.name == "background":
                props.append(SlintProperty("normal-background", p.value, p.kind))
            else:
                props.append(p)
        if hover_bg:
            props.append(SlintProperty("hover-background", hover_bg, "raw"))

        props.extend(self._extract_widget_padding_props(node, resp))
        props.extend(self._extract_widget_text_props(node, resp, ctx))
        return [SlintNode(element="WebButton", properties=props)]

    def _convert_styled_text_input(
        self,
        node: IRNode,
        spec: dict,
        ctx: _ConvertContext,
        resp: list[tuple[str, dict[str, str]]],
        paint_props: list[SlintProperty],
    ) -> list[SlintNode]:
        ctx.helpers.add("WebTextInput")
        props: list[SlintProperty] = []
        for k, v in spec.get("props", {}).items():
            if k == "input-type":
                props.append(SlintProperty(k, v, "raw"))
        props.extend(self._collect_attr_props(node, spec.get("attr_map", {})))

        focus_styles = node.state_styles.get("focus", {})
        focus_bg = focus_styles.get("background")
        focus_border = focus_styles.get("border-color")
        for p in paint_props:
            if p.name == "background":
                props.append(SlintProperty("normal-background", p.value, p.kind))
            elif p.name == "border-color":
                props.append(SlintProperty("normal-border-color", p.value, p.kind))
            else:
                props.append(p)
        if focus_bg:
            props.append(SlintProperty("focus-background", focus_bg, "raw"))
        if focus_border:
            props.append(SlintProperty("focus-border-color", focus_border, "raw"))

        props.extend(self._extract_widget_padding_props(node, resp))
        props.extend(self._extract_widget_text_props(node, resp, ctx))
        return [SlintNode(element="WebTextInput", properties=props)]

    def _convert_styled_select(
        self,
        node: IRNode,
        ctx: _ConvertContext,
        resp: list[tuple[str, dict[str, str]]],
        paint_props: list[SlintProperty],
    ) -> list[SlintNode]:
        ctx.helpers.add("WebSelect")
        options = _collect_options(node)
        props: list[SlintProperty] = [SlintProperty("model", options, "string_list")]
        props.extend(paint_props)
        props.extend(self._extract_widget_padding_props(node, resp))
        props.extend(self._extract_widget_text_props(node, resp, ctx))
        return [SlintNode(element="WebSelect", properties=props)]

    def _convert_styled_progress(
        self,
        node: IRNode,
        ctx: _ConvertContext,
        resp: list[tuple[str, dict[str, str]]],
        paint_props: list[SlintProperty],
    ) -> list[SlintNode]:
        ctx.helpers.add("WebProgress")
        props: list[SlintProperty] = [
            SlintProperty("progress", self._normalize_progress_value(node), "raw")
        ]
        fill_color = (
            node.state_styles.get("progress-value", {}).get("background")
            or node.styles.get("accent-color")
        )
        if fill_color:
            props.append(SlintProperty("fill-color", fill_color, "raw"))

        present = {p.name for p in paint_props}
        props.extend(paint_props)

        bar_styles = node.state_styles.get("progress-bar", {})
        if "background" not in present and "background" in bar_styles:
            props.append(SlintProperty("background", bar_styles["background"], "raw"))
        if "border-radius" not in present and "border-radius" in bar_styles:
            props.append(
                SlintProperty("border-radius", bar_styles["border-radius"], "raw")
            )
        return [SlintNode(element="WebProgress", properties=props)]

    def _convert_simple_element(
        self,
        node: IRNode,
        spec: dict,
        ctx: _ConvertContext,
        responsive: list[tuple[str, dict[str, str]]] | None = None,
    ) -> list[SlintNode]:
        element = spec["slint"]
        role = spec["role"]
        resp = responsive if responsive is not None else self._translate_responsive(node, ctx)
        paint_props = self._collect_css_props(
            node.styles, "paint", responsive=resp, ctx=ctx, tag_name=node.tag
        )

        # Rich <button> containing element children lowers to Rectangle + inner layout + TouchArea.
        if (
            node.tag == "button"
            and node.children
            and any(not isinstance(c, IRNode) or c.role != "text_node" for c in node.children)
        ):
            inner_children = self._convert_children(
                node, ctx, parent_layout="HorizontalLayout"
            )
            padding_props = [
                p
                for p in self._collect_css_props(node.styles, "layout", responsive=resp)
                if p.name in _PADDING_PROPS
                and not (isinstance(p.value, str) and p.value.strip() in _ZERO_VALUES)
            ]
            spacing_props = [
                p
                for p in self._collect_css_props(node.styles, "layout", responsive=resp)
                if p.name == "spacing"
            ]
            inner_layout = SlintNode(
                element="HorizontalLayout",
                properties=[
                    SlintProperty("alignment", "center", "raw"),
                    *spacing_props,
                    *padding_props,
                ],
                children=inner_children,
            )
            wrapper_props, _ = self._partition_surface_props(paint_props)
            rect_children: list[SlintNode | SlintComment | SlintSlot] = [inner_layout]
            if node.events.get("click"):
                stmts = self._lower_actions(node.events["click"], ctx)
                if stmts:
                    rect_children.append(
                        SlintNode(
                            element="TouchArea",
                            properties=[SlintProperty("mouse-cursor", "pointer", "raw")],
                            handlers=[
                                SlintHandler(
                                    name="clicked",
                                    body=self._format_action_body(stmts),
                                )
                            ],
                        )
                    )
            return [
                SlintNode(
                    element="Rectangle",
                    properties=wrapper_props,
                    children=rect_children,
                )
            ]

        # Styled native controls use reusable Rectangle-backed Slint components so CSS
        # surface properties (background, border, radius, padding, accent/focus/hover) survive.
        if self._has_widget_styling(node):
            if element == "Button":
                return self._convert_styled_button(node, spec, ctx, resp, paint_props)
            if element == "LineEdit":
                return self._convert_styled_text_input(node, spec, ctx, resp, paint_props)
            if element == "ProgressIndicator":
                return self._convert_styled_progress(node, ctx, resp, paint_props)

        if "import" in spec:
            ctx.imports.add(spec["import"])

        has_surface = any(p.name in RECTANGLE_ONLY_PROPS for p in paint_props)

        if role == "text" and node.children:
            inner_children = self._convert_children(node, ctx)
            padding_props = [
                p
                for p in self._collect_css_props(node.styles, "layout", responsive=resp)
                if p.name in _PADDING_PROPS
                and not (isinstance(p.value, str) and p.value.strip() in _ZERO_VALUES)
            ]
            row_node = SlintNode(
                element="HorizontalLayout",
                properties=[SlintProperty("alignment", "start", "raw"), *padding_props],
                children=inner_children,
            )
            if has_surface:
                wrapper_props, _ = self._partition_surface_props(paint_props)
                return [
                    SlintNode(
                        element="Rectangle",
                        properties=wrapper_props,
                        children=[row_node],
                    )
                ]
            if paint_props:
                row_node.properties.extend(paint_props)
            return [row_node]

        if role == "text" and has_surface:
            wrapper_props, remaining_paint = self._partition_surface_props(paint_props)
            if not node.text and node.dynamic_text is None:
                return [SlintNode(element="Rectangle", properties=wrapper_props)]

            text_props: list[SlintProperty] = []
            if node.dynamic_text is not None and "text_prop" in spec:
                text_props.append(
                    SlintProperty(
                        spec["text_prop"],
                        self._lower_expr_as_string(node.dynamic_text, ctx),
                        "raw",
                    )
                )
            elif "text_prop" in spec:
                raw_text = _apply_text_transform(
                    node.text, node.styles.get("text-transform")
                )
                text_val = f'"{raw_text}"' if spec.get("quote") else raw_text
                text_props.append(SlintProperty(spec["text_prop"], text_val, "string"))
            for k, v in spec.get("props", {}).items():
                text_props.append(SlintProperty(k, v, "raw"))
            text_props.extend(self._collect_attr_props(node, spec.get("attr_map", {})))
            text_props.extend(remaining_paint)
            if "font-family" in node.styles:
                primary_font = _extract_primary_font(node.styles["font-family"])
                if primary_font:
                    text_props.append(
                        SlintProperty("font-family", primary_font, "string")
                    )
            text_css = self._collect_css_props(
                node.styles, "text", responsive=resp, ctx=ctx, tag_name=node.tag
            )
            text_props, text_css = _merge_text_wrap_props(text_props, text_css)
            text_props.extend(text_css)

            inner_node = SlintNode(element=element, properties=text_props)
            deco = node.styles.get("text-decoration", "").strip().lower()
            if deco in ("underline", "line-through"):
                color = node.styles.get("color", "#000000")
                deco_wrapper = "VerticalLayout" if deco == "underline" else "Rectangle"
                line_node = SlintNode(
                    element="Rectangle",
                    properties=[
                        SlintProperty("height", "1px", "raw"),
                        SlintProperty("background", color, "raw"),
                    ],
                    inline=True,
                )
                inner_node = SlintNode(
                    element=deco_wrapper, children=[inner_node, line_node]
                )

            padding_props = [
                p
                for p in self._collect_css_props(node.styles, "layout", responsive=resp)
                if p.name in _PADDING_PROPS
            ]
            if padding_props:
                inner_content: SlintNode = SlintNode(
                    element="HorizontalLayout",
                    properties=padding_props,
                    children=[inner_node],
                )
            else:
                inner_content = inner_node

            return [
                SlintNode(
                    element="Rectangle",
                    properties=wrapper_props,
                    children=[inner_content],
                )
            ]

        if element == "Image" and has_surface:
            wrapper_props, remaining_paint = self._partition_surface_props(paint_props)
            if not any(p.name == "clip" for p in wrapper_props):
                wrapper_props.append(SlintProperty("clip", "true", "raw"))

            img_props: list[SlintProperty] = []
            for k, v in spec.get("props", {}).items():
                img_props.append(SlintProperty(k, v, "raw"))
            img_props.extend(self._collect_attr_props(node, spec.get("attr_map", {})))
            for attr_dim in ("width", "height"):
                if (
                    attr_dim not in node.styles
                    and not any(p.name == attr_dim for p in wrapper_props)
                    and attr_dim in node.attributes
                    and re.match(r"^\d+(?:\.\d+)?$", node.attributes[attr_dim].strip())
                ):
                    wrapper_props.append(
                        SlintProperty(attr_dim, f"{node.attributes[attr_dim].strip()}px", "raw")
                    )
            img_props.extend(remaining_paint)

            image_node = SlintNode(element="Image", properties=img_props)
            return [
                SlintNode(
                    element="Rectangle",
                    properties=wrapper_props,
                    children=[image_node],
                )
            ]

        if element in _STD_WIDGET_ELEMENTS:
            paint_props = self._filter_widget_paint_props(
                paint_props, element, node, ctx
            )

        props: list[SlintProperty] = []

        if node.dynamic_text is not None and "text_prop" in spec:
            props.append(
                SlintProperty(
                    spec["text_prop"],
                    self._lower_expr_as_string(node.dynamic_text, ctx),
                    "raw",
                )
            )
        elif "text_prop" in spec:
            raw_text = _apply_text_transform(
                node.text, node.styles.get("text-transform")
            )
            text_val = f'"{raw_text}"' if spec.get("quote") else raw_text
            props.append(SlintProperty(spec["text_prop"], text_val, "string"))

        for k, v in spec.get("props", {}).items():
            props.append(SlintProperty(k, v, "raw"))

        if element == "ProgressIndicator" and "max" in node.attributes:
            props.append(
                SlintProperty("progress", self._normalize_progress_value(node), "raw")
            )
            rest_attr_map = {
                k: v for k, v in spec.get("attr_map", {}).items() if k != "value"
            }
            props.extend(self._collect_attr_props(node, rest_attr_map))
        else:
            props.extend(self._collect_attr_props(node, spec.get("attr_map", {})))
        if element == "Image":
            for attr_dim in ("width", "height"):
                if (
                    attr_dim not in node.styles
                    and not any(p.name == attr_dim for p in paint_props)
                    and attr_dim in node.attributes
                    and re.match(r"^\d+(?:\.\d+)?$", node.attributes[attr_dim].strip())
                ):
                    props.append(
                        SlintProperty(attr_dim, f"{node.attributes[attr_dim].strip()}px", "raw")
                    )
        props.extend(paint_props)

        if role == "text":
            if "font-family" in node.styles:
                primary_font = _extract_primary_font(node.styles["font-family"])
                if primary_font:
                    props.append(SlintProperty("font-family", primary_font, "string"))
            text_css = self._collect_css_props(
                node.styles, "text", responsive=resp, ctx=ctx, tag_name=node.tag
            )
            if (
                ctx.in_grid_cell
                and not spec.get("preserve_whitespace")
                and node.styles.get("white-space", "").strip().lower() not in ("nowrap", "pre")
                and not any(p.name == "wrap" for p in props)
                and not any(p.name == "wrap" for p in text_css)
            ):
                raw_text_for_wrap = _apply_text_transform(
                    node.text, node.styles.get("text-transform")
                )
                if " " in raw_text_for_wrap:
                    insert_at = 1 if props and props[0].name == "text" else len(props)
                    props.insert(insert_at, SlintProperty("wrap", "word-wrap", "raw"))
            props, text_css = _merge_text_wrap_props(props, text_css)
            props.extend(text_css)

        text_node = SlintNode(element=element, properties=props)

        # Support text-decoration: underline / line-through on text elements.
        deco = node.styles.get("text-decoration", "").strip().lower()
        if role == "text" and deco in ("underline", "line-through"):
            color = node.styles.get("color", "#000000")
            wrapper = "VerticalLayout" if deco == "underline" else "Rectangle"
            line_node = SlintNode(
                element="Rectangle",
                properties=[
                    SlintProperty("height", "1px", "raw"),
                    SlintProperty("background", color, "raw"),
                ],
                inline=True,
            )
            text_node = SlintNode(element=wrapper, children=[text_node, line_node])

        # Preserve non-zero padding on surface-less text elements (e.g. section labels).
        if role == "text":
            padding_props = [
                p
                for p in self._collect_css_props(node.styles, "layout", responsive=resp)
                if p.name in _PADDING_PROPS
                and not (isinstance(p.value, str) and p.value.strip() in _ZERO_VALUES)
            ]
            if padding_props:
                return [
                    SlintNode(
                        element="HorizontalLayout",
                        properties=[
                            SlintProperty("alignment", "start", "raw"),
                            *padding_props,
                        ],
                        children=[text_node],
                    )
                ]

        return [text_node]

    def _apply_hover_color(
        self,
        nodes: list[SlintNode | SlintComment],
        ta_id: str,
        hover_color: str,
        base_color: str,
    ) -> None:
        """Bind hover text color on Text leaves inside a hovered link container."""
        expr = f"{ta_id}.has-hover ? {hover_color} : {base_color}"
        for item in nodes:
            if not isinstance(item, SlintNode):
                continue
            if item.element == "Text":
                replaced = False
                for i, prop in enumerate(item.properties):
                    if prop.name == "color":
                        item.properties[i] = SlintProperty("color", expr, "raw")
                        replaced = True
                        break
                if not replaced:
                    item.properties.append(SlintProperty("color", expr, "raw"))
            elif item.element in ("HorizontalLayout", "VerticalLayout", "GridLayout"):
                self._apply_hover_color(item.children, ta_id, hover_color, base_color)

    def _convert_link(
        self,
        node: IRNode,
        ctx: _ConvertContext,
        responsive: list[tuple[str, dict[str, str]]] | None = None,
    ) -> list[SlintNode]:
        ctx.callbacks.add("callback open-link(string);")
        resp = responsive if responsive is not None else self._translate_responsive(node, ctx)
        if "href" in node.dynamic_attributes:
            href_arg = self._lower_expr_as_string(node.dynamic_attributes["href"], ctx)
        else:
            escaped_href = _escape_literal(node.attributes.get("href", ""))
            href_arg = f'"{escaped_href}"'
        paint_props = self._collect_css_props(node.styles, "paint", responsive=resp)
        hover_styles = node.state_styles.get("hover", {})
        hover_bg = hover_styles.get("background")
        hover_color = hover_styles.get("color")
        base_color = node.styles.get("color", "#0f172a")
        ta_id = ctx.next_id("link-ta") if (hover_bg or hover_color) else None

        has_surface = any(p.name in RECTANGLE_ONLY_PROPS for p in paint_props) or bool(
            hover_bg
        )

        # Build interior content: either nested flex/container children or a text leaf.
        if node.children:
            content_nodes = self._convert_container(
                node, ctx, skip_paint=True, responsive=resp
            )
            if ta_id and hover_color:
                self._apply_hover_color(content_nodes, ta_id, hover_color, base_color)
        else:
            if node.dynamic_text is not None:
                text_props: list[SlintProperty] = [
                    SlintProperty(
                        "text",
                        self._lower_expr_as_string(node.dynamic_text, ctx),
                        "raw",
                    )
                ]
            else:
                link_text = _apply_text_transform(
                    node.text, node.styles.get("text-transform")
                )
                text_props = [SlintProperty("text", link_text, "string")]
            if "font-family" in node.styles:
                primary_font = _extract_primary_font(node.styles["font-family"])
                if primary_font:
                    text_props.append(
                        SlintProperty("font-family", primary_font, "string")
                    )
            text_css = self._collect_css_props(node.styles, "text", responsive=resp)
            text_props, text_css = _merge_text_wrap_props(text_props, text_css)
            text_props.extend(text_css)
            text_node = SlintNode(element="Text", properties=text_props)
            if ta_id and hover_color:
                self._apply_hover_color([text_node], ta_id, hover_color, base_color)

            padding_props = [
                p
                for p in self._collect_css_props(node.styles, "layout", responsive=resp)
                if p.name in _PADDING_PROPS
                and not (isinstance(p.value, str) and p.value.strip() in _ZERO_VALUES)
            ]
            content_nodes = [
                SlintNode(
                    element="HorizontalLayout",
                    properties=[
                        SlintProperty("alignment", "start", "raw"),
                        *padding_props,
                    ],
                    children=[text_node],
                )
            ]

        if has_surface:
            wrapper_props, remaining_paint = self._partition_surface_props(paint_props)
            if ta_id and hover_bg:
                base_bg = "transparent"
                bg_idx: int | None = None
                for i, p in enumerate(wrapper_props):
                    if p.name == "background":
                        base_bg = str(p.value)
                        bg_idx = i
                        break
                hover_expr = f"{ta_id}.has-hover ? {hover_bg} : {base_bg}"
                if bg_idx is not None:
                    wrapper_props[bg_idx] = SlintProperty("background", hover_expr, "raw")
                else:
                    wrapper_props.insert(0, SlintProperty("background", hover_expr, "raw"))

            touch_node = SlintNode(
                element="TouchArea",
                node_id=ta_id,
                properties=[
                    SlintProperty("mouse-cursor", "pointer", "raw"),
                    *remaining_paint,
                ],
                handlers=[
                    SlintHandler(
                        name="clicked",
                        body=f"root.open-link({href_arg});",
                    )
                ],
            )
            return [
                SlintNode(
                    element="Rectangle",
                    properties=wrapper_props,
                    children=[*content_nodes, touch_node],
                )
            ]

        return [
            SlintNode(
                element="TouchArea",
                node_id=ta_id,
                properties=[
                    SlintProperty("mouse-cursor", "pointer", "raw"),
                    *paint_props,
                ],
                handlers=[
                    SlintHandler(
                        name="clicked",
                        body=f"root.open-link({href_arg});",
                    )
                ],
                children=content_nodes,
            )
        ]

    def _convert_decorated(
        self,
        node: IRNode,
        spec: dict,
        responsive: list[tuple[str, dict[str, str]]] | None = None,
    ) -> list[SlintNode]:
        text_val = _apply_text_transform(node.text, node.styles.get("text-transform"))
        text_node = SlintNode(
            element="Text",
            properties=[
                SlintProperty("text", text_val, "string"),
                *self._collect_css_props(node.styles, "text", responsive=responsive),
            ],
        )
        style = spec["style"]
        if style == "highlight":
            bg = node.styles.get("background", "#fef08a")
            return [
                SlintNode(
                    element="Rectangle",
                    properties=[SlintProperty("background", bg, "raw")],
                    children=[text_node],
                )
            ]

        color = node.styles.get("color", "#000000")
        wrapper = "VerticalLayout" if style == "underline" else "Rectangle"
        line_node = SlintNode(
            element="Rectangle",
            properties=[
                SlintProperty("height", "1px", "raw"),
                SlintProperty("background", color, "raw"),
            ],
            inline=True,
        )
        return [SlintNode(element=wrapper, children=[text_node, line_node])]

    def _convert_list(
        self,
        node: IRNode,
        spec: dict,
        ctx: _ConvertContext,
        responsive: list[tuple[str, dict[str, str]]] | None = None,
    ) -> list[SlintNode]:
        list_style = (
            node.styles.get("list-style") or node.styles.get("list-style-type") or ""
        ).strip().lower()
        if list_style == "none" or list_style.startswith("none "):
            return self._convert_container(node, ctx, responsive=responsive)

        ordered = spec.get("ordered", False)
        layout_props = self._collect_css_props(
            node.styles, "layout", responsive=responsive
        )
        items: list[SlintNode | SlintComment] = []
        idx = 1
        for child in node.children:
            if not isinstance(child, IRNode) or child.tag != "li":
                continue
            marker = f"{idx}." if ordered else "•"
            idx += 1
            marker_node = SlintNode(
                element="Text",
                properties=[SlintProperty("text", marker, "string")],
                inline=True,
            )
            plain_text_only = (
                not child.children
                or (
                    len(child.children) == 1
                    and isinstance(child.children[0], IRNode)
                    and child.children[0].role == "text_node"
                )
            )
            if plain_text_only:
                if child.children and isinstance(child.children[0], IRNode):
                    first_t = child.children[0]
                    if first_t.dynamic_text is not None:
                        text_prop = SlintProperty(
                            "text",
                            self._lower_expr_as_string(first_t.dynamic_text, ctx),
                            "raw",
                        )
                    else:
                        text_prop = SlintProperty("text", first_t.text, "string")
                elif child.dynamic_text is not None:
                    text_prop = SlintProperty(
                        "text",
                        self._lower_expr_as_string(child.dynamic_text, ctx),
                        "raw",
                    )
                else:
                    text_prop = SlintProperty("text", child.text, "string")
                body: list[SlintNode | SlintComment | SlintSlot] = [
                    SlintNode(
                        element="Text",
                        properties=[text_prop],
                        inline=True,
                    )
                ]
            else:
                body = self._convert_children(child, ctx)
            items.append(
                SlintNode(
                    element="HorizontalLayout",
                    properties=[
                        SlintProperty("spacing", "6px", "raw"),
                        SlintProperty("alignment", "start", "raw"),
                    ],
                    children=[marker_node, *body],
                )
            )
        return [
            SlintNode(
                element="VerticalLayout",
                properties=layout_props,
                children=items,
            )
        ]

    def _convert_select(
        self,
        node: IRNode,
        ctx: _ConvertContext,
        responsive: list[tuple[str, dict[str, str]]] | None = None,
    ) -> list[SlintNode]:
        resp = responsive if responsive is not None else self._translate_responsive(node, ctx)
        raw_paint = self._collect_css_props(node.styles, "paint", responsive=resp)
        if self._has_widget_styling(node):
            return self._convert_styled_select(node, ctx, resp, raw_paint)

        ctx.imports.add("ComboBox")
        paint_props = self._filter_widget_paint_props(
            raw_paint,
            "ComboBox",
            node,
            ctx,
        )
        options = _collect_options(node)
        return [
            SlintNode(
                element="ComboBox",
                properties=[
                    SlintProperty("model", options, "string_list"),
                    *paint_props,
                ],
            )
        ]

    def _convert_fieldset(self, node: IRNode, ctx: _ConvertContext) -> list[SlintNode]:
        ctx.imports.add("GroupBox")
        title = ""
        for child in node.children:
            if isinstance(child, IRNode) and child.tag == "legend":
                title = child.text
                break
        return [
            SlintNode(
                element="GroupBox",
                properties=[SlintProperty("title", title, "string")],
                children=[
                    SlintNode(
                        element="VerticalLayout",
                        children=self._convert_children(node, ctx),
                    )
                ],
            )
        ]

    def _convert_table(
        self,
        node: IRNode,
        ctx: _ConvertContext,
        responsive: list[tuple[str, dict[str, str]]] | None = None,
    ) -> list[SlintNode]:
        layout_props = self._collect_css_props(
            node.styles, "layout", responsive=responsive
        )
        if node.styles.get("border-collapse", "").strip().lower() == "collapse":
            layout_props = [
                p
                for p in layout_props
                if p.name not in ("spacing", "spacing-horizontal", "spacing-vertical")
            ]
        children = self._convert_children(node, ctx)
        if node.styles.get("table-layout", "").strip().lower() == "fixed":
            for item in children:
                if isinstance(item, SlintNode) and item.element == "Row":
                    for cell in item.children:
                        if isinstance(cell, SlintNode) and cell.element == "Rectangle":
                            if (
                                _get_prop_value(cell, "width") is None
                                and _get_prop_value(cell, "min-width") is None
                            ):
                                _set_or_replace_prop(
                                    cell, SlintProperty("min-width", "0px", "raw")
                                )
                                _set_or_replace_prop(
                                    cell, SlintProperty("preferred-width", "0px", "raw")
                                )
                                if _get_prop_value(cell, "horizontal-stretch") is None:
                                    _set_or_replace_prop(
                                        cell,
                                        SlintProperty("horizontal-stretch", "1", "raw"),
                                    )
        return [
            SlintNode(
                element="GridLayout",
                properties=layout_props,
                children=children,
            )
        ]

    def _convert_table_row(self, node: IRNode, ctx: _ConvertContext) -> list[SlintNode]:
        return [
            SlintNode(
                element="Row",
                children=self._convert_children(node, ctx),
            )
        ]

    def _convert_table_cell(
        self,
        node: IRNode,
        ctx: _ConvertContext,
        responsive: list[tuple[str, dict[str, str]]] | None = None,
    ) -> list[SlintNode]:
        props = self._collect_css_props(node.styles, "paint", responsive=responsive)
        colspan = node.attributes.get("colspan")
        if colspan:
            props.append(SlintProperty("colspan", colspan, "raw"))
        rowspan = node.attributes.get("rowspan")
        if rowspan:
            props.append(SlintProperty("rowspan", rowspan, "raw"))

        padding_props = [
            p
            for p in self._collect_css_props(node.styles, "layout", responsive=responsive)
            if p.name in _PADDING_PROPS
            and not (isinstance(p.value, str) and p.value.strip() in _ZERO_VALUES)
        ]
        side_borders = self._build_side_borders(node.styles)

        text_align = node.styles.get("text-align", "").strip().lower()
        h_align = (
            "end"
            if text_align == "right"
            else "center"
            if text_align == "center"
            else "start"
        )

        if node.children:
            raw_body = self._convert_children(node, ctx)
            inner_body: list[SlintNode | SlintComment] = []
            # Keep inline badges/pills inside table cells shrink-to-fit and vertically centered.
            for child_node in raw_body:
                if isinstance(child_node, SlintNode) and child_node.element != "Text":
                    inner_body.append(
                        SlintNode(
                            element="VerticalLayout",
                            properties=[
                                SlintProperty("alignment", "center", "raw"),
                                SlintProperty("horizontal-stretch", "0", "raw"),
                            ],
                            children=[child_node],
                        )
                    )
                else:
                    if (
                        isinstance(child_node, SlintNode)
                        and not any(p.name == "horizontal-stretch" for p in child_node.properties)
                    ):
                        child_node.properties.append(
                            SlintProperty("horizontal-stretch", "0", "raw")
                        )
                    inner_body.append(child_node)
        else:
            raw_text = _apply_text_transform(
                node.text, node.styles.get("text-transform")
            )
            text_props: list[SlintProperty] = [SlintProperty("text", raw_text, "string")]
            if (
                node.styles.get("white-space", "").strip().lower() not in ("nowrap", "pre")
                and " " in raw_text
            ):
                text_props.append(SlintProperty("wrap", "word-wrap", "raw"))
            if "font-family" in node.styles:
                primary_font = _extract_primary_font(node.styles["font-family"])
                if primary_font:
                    text_props.append(
                        SlintProperty("font-family", primary_font, "string")
                    )
            text_css = self._collect_css_props(
                node.styles, "text", responsive=responsive
            )
            text_props, text_css = _merge_text_wrap_props(text_props, text_css)
            text_props.extend(text_css)
            text_props.append(SlintProperty("vertical-alignment", "center", "raw"))
            inner_body = [SlintNode(element="Text", properties=text_props)]

        cell_children: list[SlintNode | SlintComment]
        if padding_props or side_borders or len(inner_body) > 1 or text_align in ("right", "center"):
            layout_node = SlintNode(
                element="HorizontalLayout",
                properties=[
                    *padding_props,
                    SlintProperty("alignment", h_align, "raw"),
                ],
                children=inner_body,
            )
            cell_children = [layout_node, *side_borders]
        else:
            cell_children = inner_body

        return [SlintNode(element="Rectangle", properties=props, children=cell_children)]

    def _convert_node(
        self,
        node: IRNode,
        ctx: _ConvertContext,
        _positioned: bool = False,
    ) -> list[SlintNode | SlintComment]:
        if node.role == "text_node":
            return self._convert_text_node(node, ctx)

        spec = self.registry.get_element(node.tag)
        if node.strategy == ConversionStrategy.UNKNOWN or spec is None:
            ctx.diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=f"unknown HTML tag <{node.tag}>",
                    tag=node.tag,
                )
            )
            return [SlintComment(f"Unknown tag: <{node.tag}>")]

        if node.strategy == ConversionStrategy.IGNORE:
            return []

        if node.strategy == ConversionStrategy.UNSUPPORTED:
            note = spec.get("note", "Not supported natively in Slint")
            ctx.diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=f"unsupported tag <{node.tag}> - {note}",
                    tag=node.tag,
                )
            )
            return [SlintComment(f"Unsupported <{node.tag}>: {note}")]

        resp = self._translate_responsive(node, ctx)

        # Handle display: none (unconditional or conditional across @media).
        base_display = node.styles.get("display", "")
        condition: str | None = None
        if base_display == "none":
            shown_conds = [
                cond for cond, rs in resp if "display" in rs and rs["display"] != "none"
            ]
            if not shown_conds:
                return []
            condition = " || ".join(shown_conds)
        else:
            hidden_conds = [cond for cond, rs in resp if rs.get("display") == "none"]
            if hidden_conds:
                condition = f"!({' || '.join(hidden_conds)})"

        self._emit_style_diagnostics(node, ctx)

        role = node.role
        out: list[SlintNode | SlintComment] = []
        if role == "container":
            out = self._convert_container(node, ctx, responsive=resp)
        elif role == "text":
            out = self._convert_simple_element(
                node,
                {**spec, "slint": "Text", "text_prop": "text"},
                ctx,
                responsive=resp,
            )
        elif role == "decorated":
            out = self._convert_decorated(node, spec, responsive=resp)
        elif role == "link":
            out = self._convert_link(node, ctx, responsive=resp)
        elif role == "list":
            out = self._convert_list(node, spec, ctx, responsive=resp)
        elif role == "list_item":
            out = self._convert_container(node, ctx, responsive=resp)
        elif role == "select":
            out = self._convert_select(node, ctx, responsive=resp)
        elif role == "fieldset":
            out = self._convert_fieldset(node, ctx)
        elif role == "table":
            out = self._convert_table(node, ctx, responsive=resp)
        elif role == "table_group":
            return self._convert_children(node, ctx)
        elif role == "table_row":
            out = self._convert_table_row(node, ctx)
        elif role == "table_cell":
            out = self._convert_table_cell(node, ctx, responsive=resp)
        elif role == "input":
            input_type = (node.attributes.get("type") or "text").lower()
            input_spec = {**self.registry.get_input(input_type), "role": "input"}
            if input_spec.get("ignore"):
                return []
            if "note" in input_spec:
                ctx.diagnostics.append(
                    Diagnostic(
                        level="info",
                        message=f'<input type="{input_type}"> - {input_spec["note"]}',
                        tag=node.tag,
                    )
                )
            out = self._convert_simple_element(node, input_spec, ctx, responsive=resp)
        elif role in ("widget", "media", "void"):
            out = self._convert_simple_element(node, spec, ctx, responsive=resp)

        if not out:
            return []

        # Ensure widget/input elements receive dynamic attributes, styles, and events.
        if (
            node.role not in ("container", "table_group")
            and isinstance(out[0], SlintNode)
        ):
            target_for_attrs = out[0]
            # If wrapped in Rectangle for surface/rich button, prefer inner widget only if no direct attrs.
            if node.dynamic_attributes:
                self._apply_dynamic_attributes(node, target_for_attrs, ctx)
            if node.dynamic_styles:
                self._apply_dynamic_styles(node, target_for_attrs, ctx)
            if node.events and not (
                node.tag == "button"
                and node.children
                and any(
                    not isinstance(c, IRNode) or c.role != "text_node"
                    for c in node.children
                )
            ):
                out = self._attach_generic_events(node, out, ctx)

        if not _positioned:
            if node.styles.get("position") == "relative":
                out = self._apply_relative_offset(node, out)
            out = self._apply_margin_wrapper(node, out)

        if isinstance(out[0], SlintNode):
            _reconcile_dimension_constraints(out[0])

        if condition and isinstance(out[0], SlintNode):
            out[0].condition = condition

        return out

    def _collect_exported_structs(
        self,
        ir_doc: IRDocument,
        symbols: _DocSymbols,
    ) -> set[str]:
        """Collect struct names transitively reachable from exported component interfaces."""
        exported: set[str] = set()
        queue: list[IRType] = []

        # Root App component is always exported.
        for p in ir_doc.props:
            queue.append(p.value_type)
        for s in ir_doc.state:
            if s.visibility in ("in-out", "out"):
                queue.append(s.value_type)
        for d in ir_doc.derived:
            if d.visibility == "out":
                queue.append(d.value_type)
        for cb in ir_doc.callbacks:
            queue.extend(cb.param_types)
            if cb.return_type is not None:
                queue.append(cb.return_type)

        for comp in ir_doc.components:
            if not comp.exported:
                continue
            for p in comp.props:
                queue.append(p.value_type)
            for s in comp.state:
                if s.visibility in ("in-out", "out"):
                    queue.append(s.value_type)
            for d in comp.derived:
                if d.visibility == "out":
                    queue.append(d.value_type)
            for cb in comp.callbacks:
                queue.extend(cb.param_types)
                if cb.return_type is not None:
                    queue.append(cb.return_type)

        while queue:
            t = queue.pop()
            if t.kind == "list" and t.element_type is not None:
                queue.append(t.element_type)
            elif t.kind == "struct" and t.struct_name and t.struct_name not in exported:
                exported.add(t.struct_name)
                s_def = symbols.struct_defs.get(t.struct_name)
                if s_def is not None:
                    for f in s_def.fields:
                        queue.append(f.field_type)
        return exported

    def _build_scope_declarations(
        self,
        scope: _ComponentScope,
        props: list[IRPropDecl],
        state: list[IRStateDecl],
        derived: list[IRDerivedDecl],
        constants: list[IRConstDecl],
        callbacks: list[IRCallbackDecl],
        ctx: _ConvertContext,
    ) -> tuple[list[SlintPropertyDecl], list[str]]:
        decls: list[SlintPropertyDecl] = []
        cb_lines: list[str] = []

        for p in props:
            mapped = scope.resolve_member("prop", p.name)
            name = mapped[0] if mapped else scope.register("prop", p.name, p.value_type, "prop")
            s_type = self._ir_type_to_slint(p.value_type, ctx)
            default_v = (
                self._lower_expr(p.default_value, ctx)[0]
                if p.default_value is not None
                else None
            )
            decls.append(SlintPropertyDecl(p.visibility, s_type, name, default_v))

        for s in state:
            mapped = scope.resolve_member("state", s.name)
            name = mapped[0] if mapped else scope.register("state", s.name, s.value_type, "state")
            s_type = self._ir_type_to_slint(s.value_type, ctx)
            init_v = self._lower_expr(s.initial_value, ctx)[0]
            decls.append(SlintPropertyDecl(s.visibility, s_type, name, init_v))

        for d in derived:
            mapped = scope.resolve_member("derived", d.name)
            name = mapped[0] if mapped else scope.register("derived", d.name, d.value_type, "derived")
            s_type = self._ir_type_to_slint(d.value_type, ctx)
            expr_v = (
                self._lower_expr_as_string(d.expression, ctx)
                if d.value_type.kind == "string"
                else self._lower_expr(d.expression, ctx)[0]
            )
            decls.append(SlintPropertyDecl(d.visibility, s_type, name, expr_v))

        for c in constants:
            mapped = scope.resolve_member("const", c.name)
            name = (
                mapped[0]
                if mapped
                else scope.register("const", c.name, c.value_type, "const", const_value=c.value)
            )
            s_type = self._ir_type_to_slint(c.value_type, ctx)
            val_v = self._lower_expr(c.value, ctx)[0]
            decls.append(SlintPropertyDecl("private", s_type, name, val_v))

        for cb in callbacks:
            mapped = scope.resolve_member("callback", cb.name)
            cb_name = mapped[0] if mapped else scope.register("callback", cb.name, IRType.void(), "cb")
            if cb.param_types:
                param_s = ", ".join(self._ir_type_to_slint(pt, ctx) for pt in cb.param_types)
                sig = f"callback {cb_name}({param_s})"
            else:
                sig = f"callback {cb_name}"
            if cb.return_type is not None and cb.return_type.kind != "void":
                sig = f"{sig} -> {self._ir_type_to_slint(cb.return_type, ctx)}"
            cb_lines.append(f"{sig};")

        return decls, cb_lines

    def _convert_component(
        self,
        ir_comp: IRComponent,
        symbols: _DocSymbols,
        shared_imports: set[str],
        shared_helpers: set[str],
        diagnostics: list[Diagnostic],
    ) -> SlintComponent:
        scope = symbols.component_scopes[ir_comp.name]
        slint_name = symbols.component_names[ir_comp.name]
        comp_ctx = _ConvertContext(
            imports=shared_imports,
            callbacks=set(),
            diagnostics=diagnostics,
            helpers=shared_helpers,
            symbols=symbols,
            scope=scope,
            parent_definite_width=True,
            parent_definite_height=_is_definite_length(
                ir_comp.root.styles.get("height"), False
            ),
        )
        prop_decls, cb_lines = self._build_scope_declarations(
            scope,
            ir_comp.props,
            ir_comp.state,
            ir_comp.derived,
            ir_comp.constants,
            ir_comp.callbacks,
            comp_ctx,
        )
        comp_children = self._convert_node(ir_comp.root, comp_ctx)
        comp_callbacks = sorted(set(cb_lines) | comp_ctx.callbacks)
        comp_handlers: list[SlintHandler] = []
        if ir_comp.init_actions:
            init_stmts = self._lower_actions(ir_comp.init_actions, comp_ctx)
            if init_stmts:
                comp_handlers.append(
                    SlintHandler(name="init", body=self._format_action_body(init_stmts))
                )

        inherits: str | None = None
        comp_props: list[SlintProperty] = []
        if (
            len(comp_children) == 1
            and isinstance(comp_children[0], SlintNode)
            and comp_children[0].element == "Rectangle"
            and comp_children[0].condition is None
            and comp_children[0].for_loop is None
            and comp_children[0].node_id is None
        ):
            root_rect = comp_children[0]
            inherits = "Rectangle"
            comp_props = root_rect.properties
            comp_handlers.extend(root_rect.handlers)
            comp_children = root_rect.children

        protected = _collect_referenced_node_props(comp_children, comp_handlers)
        comp_props = _eliminate_redundant_props_for_element(
            inherits or "Rectangle", comp_props, parent_element=None
        )
        comp_children = _eliminate_redundant_properties_in_tree(
            comp_children,
            parent_element=inherits or "Rectangle",
            protected_by_id=protected,
        )
        return SlintComponent(
            name=slint_name,
            inherits=inherits,
            exported=ir_comp.exported,
            property_decls=prop_decls,
            callbacks=comp_callbacks,
            properties=comp_props,
            handlers=comp_handlers,
            children=comp_children,
        )

    def convert(
        self,
        ir_doc: IRDocument,
        window_constraints: WindowConstraints | None = None,
    ) -> SlintDocument:
        wc = (
            window_constraints
            if window_constraints is not None
            else (self.window_constraints or WindowConstraints())
        )
        has_reactive = bool(
            ir_doc.structs
            or ir_doc.components
            or ir_doc.state
            or ir_doc.props
            or ir_doc.derived
            or ir_doc.callbacks
            or ir_doc.constants
            or ir_doc.init_actions
        )
        symbols = _DocSymbols()
        for ir_struct in ir_doc.structs:
            symbols.register_struct(ir_struct)
        for ir_comp in ir_doc.components:
            symbols.register_component(ir_comp)

        app_scope = _ComponentScope(is_window=True, component_name="App")
        if has_reactive:
            for p in ir_doc.props:
                app_scope.register("prop", p.name, p.value_type, "prop")
            for s in ir_doc.state:
                app_scope.register("state", s.name, s.value_type, "state")
            for d in ir_doc.derived:
                app_scope.register("derived", d.name, d.value_type, "derived")
            for c in ir_doc.constants:
                app_scope.register("const", c.name, c.value_type, "const", const_value=c.value)
            for cb in ir_doc.callbacks:
                app_scope.register("callback", cb.name, IRType.void(), "cb")

        root_height = ir_doc.root.styles.get("height")
        ctx = _ConvertContext(
            imports={"Palette"},
            callbacks=set(),
            diagnostics=list(ir_doc.diagnostics),
            parent_definite_width=True,
            parent_definite_height=_is_definite_length(root_height, False),
            symbols=symbols,
            scope=app_scope,
        )

        # Build struct definitions (auto-exporting any transitively reachable from exported APIs).
        exported_struct_names = (
            self._collect_exported_structs(ir_doc, symbols) if has_reactive else set()
        )
        slint_structs: list[SlintStruct] = []
        for ir_struct in ir_doc.structs:
            s_name = symbols.struct_names[ir_struct.name]
            fmap = symbols.struct_fields[ir_struct.name]
            s_fields = [
                SlintStructField(
                    name=fmap[f.name],
                    slint_type=self._ir_type_to_slint(f.field_type, ctx),
                )
                for f in ir_struct.fields
            ]
            slint_structs.append(
                SlintStruct(
                    name=s_name,
                    fields=s_fields,
                    exported=ir_struct.name in exported_struct_names,
                )
            )

        # Convert reusable user components before root App.
        slint_components: list[SlintComponent] = []
        for ir_comp in ir_doc.components:
            slint_components.append(
                self._convert_component(
                    ir_comp,
                    symbols,
                    ctx.imports,
                    ctx.helpers,
                    ctx.diagnostics,
                )
            )

        app_prop_decls: list[SlintPropertyDecl] = []
        app_cb_lines: list[str] = []
        if has_reactive:
            app_prop_decls, app_cb_lines = self._build_scope_declarations(
                app_scope,
                ir_doc.props,
                ir_doc.state,
                ir_doc.derived,
                ir_doc.constants,
                ir_doc.callbacks,
                ctx,
            )
            ctx.callbacks.update(app_cb_lines)

        root_resp = self._translate_responsive(ir_doc.root, ctx)
        body_children = self._convert_container(
            ir_doc.root, ctx, skip_paint=True, responsive=root_resp
        )
        # When descendants react to root.width/root.height (e.g. @media or vw/vh),
        # decouple the root body layout from Window's intrinsic layoutinfo to break
        # Slint binding loops and keep the window interactively resizable.
        if (
            len(body_children) == 1
            and isinstance(body_children[0], SlintNode)
            and _subtree_references_root_size(body_children)
        ):
            root_body = body_children[0]
            _set_or_replace_prop(root_body, SlintProperty("x", "0px", "raw"))
            _set_or_replace_prop(root_body, SlintProperty("y", "0px", "raw"))
            _set_or_replace_prop(root_body, SlintProperty("width", "100%", "raw"))
            _set_or_replace_prop(root_body, SlintProperty("height", "100%", "raw"))

        # Window dimensions are responsive inputs; never emit self-referencing bindings.
        window_resp: list[tuple[str, dict[str, str]]] = []
        skipped_root_sizing = False
        for cond, rstyles in root_resp:
            filtered = {
                k: v for k, v in rstyles.items() if k not in _WINDOW_SIZING_PROPS
            }
            if len(filtered) != len(rstyles):
                skipped_root_sizing = True
            if filtered:
                window_resp.append((cond, filtered))
        if skipped_root_sizing:
            ctx.diagnostics.append(
                Diagnostic(
                    level="info",
                    message=(
                        "ignored responsive sizing rules on Window (<body>); "
                        "window dimensions act as responsive inputs"
                    ),
                    tag="body",
                )
            )

        raw_window_props = self._collect_css_props(
            ir_doc.root.styles, "paint", responsive=window_resp, ctx=ctx, tag_name="body"
        )
        # Map root CSS width/height to preferred-width/preferred-height so Slint Window
        # opens at the authored initial size while staying interactively resizable.
        existing_window_names = {p.name for p in raw_window_props}
        css_constraints: dict[str, str] = {}
        window_props: list[SlintProperty] = []
        for p in raw_window_props:
            val_str = str(p.value) if isinstance(p.value, str) else ""
            if p.name in _WINDOW_SIZING_PROPS and isinstance(p.value, str):
                if (
                    val_str == "auto"
                    or _is_intrinsic_keyword(val_str)
                    or _is_percent(val_str)
                    or "root.width" in val_str
                    or "root.height" in val_str
                ):
                    continue
            if p.name in ("min-width", "min-height", "max-width", "max-height"):
                css_constraints[p.name] = val_str
                continue
            if p.name == "width":
                if "preferred-width" not in existing_window_names:
                    window_props.append(
                        SlintProperty("preferred-width", p.value, p.kind)
                    )
                    existing_window_names.add("preferred-width")
            elif p.name == "height":
                if "preferred-height" not in existing_window_names:
                    window_props.append(
                        SlintProperty("preferred-height", p.value, p.kind)
                    )
                    existing_window_names.add("preferred-height")
            else:
                window_props.append(p)

        # Apply window constraints in priority order:
        #   1. Explicit developer configuration (WindowConstraints)
        #   2. Applicable root-level CSS constraints (<body>)
        #   3. Translator defaults (320px x 240px when use_defaults=True; max-* unrestricted)
        constraint_specs = (
            ("min-width", wc.min_width, DEFAULT_MIN_WINDOW_WIDTH if wc.use_defaults else None),
            ("min-height", wc.min_height, DEFAULT_MIN_WINDOW_HEIGHT if wc.use_defaults else None),
            ("max-width", wc.max_width, None),
            ("max-height", wc.max_height, None),
        )
        resolved_constraints: dict[str, str] = {}
        from_default: set[str] = set()
        for prop_name, explicit_val, default_val in constraint_specs:
            if not isinstance(explicit_val, _UnsetType):
                if explicit_val is not None:
                    resolved_constraints[prop_name] = _format_window_dim(explicit_val)
            elif prop_name in css_constraints:
                resolved_constraints[prop_name] = css_constraints[prop_name]
            elif default_val is not None:
                resolved_constraints[prop_name] = default_val
                from_default.add(prop_name)

        for min_k, max_k in (("min-width", "max-width"), ("min-height", "max-height")):
            if min_k in resolved_constraints and max_k in resolved_constraints:
                min_px = parse_px(resolved_constraints[min_k])
                max_px = parse_px(resolved_constraints[max_k])
                if min_px is not None and max_px is not None and min_px > max_px:
                    if min_k in from_default:
                        dropped_val = resolved_constraints.pop(min_k)
                        ctx.diagnostics.append(
                            Diagnostic(
                                level="info",
                                message=(
                                    f"omitted default window {min_k} ({dropped_val}) because "
                                    f"it exceeds {max_k} ({resolved_constraints[max_k]})"
                                ),
                                tag="body",
                            )
                        )
                    else:
                        ctx.diagnostics.append(
                            Diagnostic(
                                level="warning",
                                message=(
                                    f"window {min_k} ({resolved_constraints[min_k]}) exceeds "
                                    f"{max_k} ({resolved_constraints[max_k]})"
                                ),
                                tag="body",
                            )
                        )

        for prop_name in ("min-width", "min-height", "max-width", "max-height"):
            if prop_name in resolved_constraints:
                window_props.append(
                    SlintProperty(prop_name, resolved_constraints[prop_name], "raw")
                )
        init_body_stmts = ["Palette.color-scheme = ColorScheme.light;"]
        if has_reactive and ir_doc.init_actions:
            init_body_stmts.extend(self._lower_actions(ir_doc.init_actions, ctx))
        window_handlers = [
            SlintHandler(
                name="init",
                body=self._format_action_body(init_body_stmts),
            )
        ]

        protected_app_refs = _collect_referenced_node_props(body_children, window_handlers)
        return SlintDocument(
            title=ir_doc.title,
            component_name="App",
            imports=sorted(ctx.imports),
            callbacks=sorted(ctx.callbacks),
            properties=_eliminate_redundant_props_for_element(
                "Window", window_props, parent_element=None
            ),
            handlers=window_handlers,
            children=_eliminate_redundant_properties_in_tree(
                body_children,
                parent_element="Window",
                protected_by_id=protected_app_refs,
            ),
            diagnostics=ctx.diagnostics,
            helper_components=[_HELPER_COMPONENTS[name] for name in sorted(ctx.helpers)],
            structs=slint_structs,
            components=slint_components,
            property_decls=app_prop_decls,
        )
