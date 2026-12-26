from __future__ import annotations

import re

from .ast import SlintComment, SlintHandler, SlintNode, SlintProperty, SlintSlot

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
        "read-only": frozenset({"false"}),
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


def _is_dynamic_prop_value(
    prop: SlintProperty,
    active_loop_vars: frozenset[str] = frozenset(),
) -> bool:
    if prop.kind == "two_way":
        return True
    if prop.kind != "raw" or not isinstance(prop.value, str):
        return False
    val = prop.value
    if "[" in val:
        return True
    if any(marker in val for marker in _DYNAMIC_PROP_MARKERS):
        return True
    if active_loop_vars:
        for lv in active_loop_vars:
            if re.search(rf"(?<![a-zA-Z0-9_-]){re.escape(lv)}(?![a-zA-Z0-9_-])", val):
                return True
    return False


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
    active_loop_vars: frozenset[str] = frozenset(),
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
        if _is_dynamic_prop_value(prop, active_loop_vars):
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
    active_loop_vars: frozenset[str] = frozenset(),
) -> list[SlintNode | SlintComment | SlintSlot]:
    protected_map = (
        protected_by_id
        if protected_by_id is not None
        else _collect_referenced_node_props(nodes)
    )
    for item in nodes:
        if not isinstance(item, SlintNode):
            continue
        next_loop_vars = active_loop_vars
        if item.for_loop is not None:
            added = {item.for_loop[0]}
            if item.for_loop[1]:
                added.add(item.for_loop[1])
            next_loop_vars = active_loop_vars | added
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
            active_loop_vars=next_loop_vars,
        )
        if item.children:
            _eliminate_redundant_properties_in_tree(
                item.children,
                parent_element=item.element,
                protected_by_id=protected_map,
                active_loop_vars=next_loop_vars,
            )
    return nodes
