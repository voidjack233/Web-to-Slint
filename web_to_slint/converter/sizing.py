from __future__ import annotations

import re

from ..css import parse_px
from .ast import (
    SlintNode,
    SlintProperty,
    _LENGTH_LIKE_SLINT_PROPS,
    _VERTICAL_LENGTH_PROPS,
    _ZERO_VALUES,
    _get_prop_value,
)
from .context import _is_percent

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

def _is_nonzero_length(val: str | None) -> bool:
    if val is None:
        return False
    low = val.strip().lower()
    return low not in _ZERO_VALUES and low != "auto" and low != "none"

def _resolve_percent_for_length(val: str, slint_prop: str, basis: str | None = None) -> str:
    stripped = val.strip()
    m = re.match(r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+))%$", stripped)
    if not m:
        return stripped
    num = float(m.group(1))
    axis = basis or ("parent.height" if slint_prop in _VERTICAL_LENGTH_PROPS else "parent.width")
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
