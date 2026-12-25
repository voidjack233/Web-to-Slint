from __future__ import annotations

import re

from ..css import media_condition_to_slint, parse_px
from ..ir import Diagnostic, IRNode, IRVarRefExpr
from ..registry import Registry, parse_attr_mapping
from .ast import (
    RECTANGLE_ONLY_PROPS,
    SlintComment,
    SlintHandler,
    SlintNode,
    SlintProperty,
    _LENGTH_LIKE_SLINT_PROPS,
    _PADDING_PROPS,
    _STD_WIDGET_ELEMENTS,
    _STRETCH_PROPS,
    _ZERO_VALUES,
    _build_ternary,
    _get_prop_value,
    _set_or_replace_prop,
    _wrap_preserving_hoisted,
)
from .context import ConverterProtocol, _ConvertContext, _is_percent
from .expressions import lower_expr, lower_expr_as_string
from .sizing import (
    _default_fallback_for_slint_prop,
    _is_intrinsic_keyword,
    _is_nonzero_length,
    _reconcile_dimension_constraints,
    _resolve_percent_for_length,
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


def _extract_primary_font(raw_family: str) -> str:
    first = raw_family.split(",", 1)[0].strip()
    if len(first) >= 2 and first[0] == first[-1] and first[0] in ('"', "'"):
        first = first[1:-1]
    return first


def translate_responsive(
    node: IRNode, ctx: _ConvertContext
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
        cond_str, _ = lower_expr(cond_expr, ctx)
        translated.append((cond_str, styles))
    return translated


def collect_css_props(
    registry: Registry,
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
        rule = registry.get_css(prop)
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
                rule = registry.get_css(prop)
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


def collect_attr_props(
    node: IRNode, attr_map: dict[str, str]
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


def emit_style_diagnostics( node: IRNode, ctx: _ConvertContext) -> None:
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


def build_side_borders( styles: dict[str, str]) -> list[SlintNode]:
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


def apply_margin_wrapper(
    registry: Registry,
    node: IRNode, out_nodes: list[SlintNode | SlintComment]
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


def apply_relative_offset(
    registry: Registry,
    node: IRNode, out_nodes: list[SlintNode | SlintComment]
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


def convert_positioned_overlay(
    converter: ConverterProtocol,
    node: IRNode, ctx: _ConvertContext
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
    rendered = converter._convert_node(node, ctx, _positioned=True)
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


def _find_inner_text_node(node: SlintNode) -> SlintNode | None:
    if node.element == "Text":
        return node
    for child in node.children:
        if isinstance(child, SlintNode):
            if child.element == "Text":
                return child
            if child.element in ("HorizontalLayout", "VerticalLayout"):
                found = _find_inner_text_node(child)
                if found is not None:
                    return found
    return None


def apply_dynamic_styles(
    node: IRNode, target: SlintNode, ctx: _ConvertContext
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
    text_only_props = frozenset({"color", "font-size"})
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
        val_s, _ = lower_expr(expr, ctx)
        dest = target
        if slint_prop in text_only_props and target.element != "Text":
            inner_text = _find_inner_text_node(target)
            if inner_text is not None:
                dest = inner_text
        if slint_prop in RECTANGLE_ONLY_PROPS and dest.element != "Rectangle":
            if (
                dest.element in _STD_WIDGET_ELEMENTS
                or dest.element == "Text"
                or dest.element == "Image"
            ):
                ctx.diagnostics.append(
                    Diagnostic(
                        level="warning",
                        message=(
                            f"dynamic surface style '{css_prop}' cannot be placed directly "
                            f"on {dest.element} (<{node.tag}>)"
                        ),
                        tag=node.tag,
                    )
                )
                continue
        _set_or_replace_prop(dest, SlintProperty(slint_prop, val_s, "raw"))


def _find_inner_element(node: SlintNode, element_name: str) -> SlintNode | None:
    if node.element == element_name:
        return node
    for child in node.children:
        if isinstance(child, SlintNode):
            found = _find_inner_element(child, element_name)
            if found is not None:
                return found
    return None


def apply_dynamic_attributes(
    node: IRNode, target: SlintNode, ctx: _ConvertContext
) -> None:
    if not node.dynamic_attributes:
        return
    el = target.element
    for attr, expr in node.dynamic_attributes.items():
        low = attr.strip().lower()
        if low == "value":
            if el in ("LineEdit", "WebTextInput", "TextEdit"):
                if (
                    isinstance(expr, IRVarRefExpr)
                    and expr.scope == "state"
                    and not expr.field_path
                ):
                    val_s, _ = lower_expr(expr, ctx)
                    _set_or_replace_prop(target, SlintProperty("text", val_s, "two_way"))
                else:
                    val_s = lower_expr_as_string(expr, ctx)
                    _set_or_replace_prop(target, SlintProperty("text", val_s, "raw"))
            elif el in ("ProgressIndicator", "WebProgress"):
                val_s, _ = lower_expr(expr, ctx)
                _set_or_replace_prop(target, SlintProperty("progress", val_s, "raw"))
            elif el in ("Slider", "SpinBox"):
                val_s, _ = lower_expr(expr, ctx)
                _set_or_replace_prop(target, SlintProperty("value", val_s, "raw"))
            elif el == "ComboBox":
                if (
                    isinstance(expr, IRVarRefExpr)
                    and expr.scope == "state"
                    and not expr.field_path
                ):
                    val_s, _ = lower_expr(expr, ctx)
                    _set_or_replace_prop(
                        target, SlintProperty("current-value", val_s, "two_way")
                    )
                else:
                    val_s = lower_expr_as_string(expr, ctx)
                    _set_or_replace_prop(
                        target, SlintProperty("current-value", val_s, "raw")
                    )
            elif el == "WebSelect":
                # Value sync is handled via selected(val) callback without modifying WebSelect helper.
                continue
            else:
                ctx.diagnostics.append(
                    Diagnostic(
                        level="info",
                        message=f"dynamic attribute 'value' ignored on {el} (<{node.tag}>)",
                        tag=node.tag,
                    )
                )
        elif low == "value_one_way":
            if el in ("LineEdit", "WebTextInput", "TextEdit"):
                val_s = lower_expr_as_string(expr, ctx)
                _set_or_replace_prop(target, SlintProperty("text", val_s, "raw"))
                if node.attributes.get("readonly", "").lower() in ("true", "1", "readonly"):
                    _set_or_replace_prop(target, SlintProperty("read-only", "true", "raw"))
            elif el == "ComboBox":
                val_s = lower_expr_as_string(expr, ctx)
                _set_or_replace_prop(target, SlintProperty("current-value", val_s, "raw"))
            elif el == "WebSelect":
                continue
        elif low == "checked_one_way" and el == "CheckBox":
            val_s, _ = lower_expr(expr, ctx)
            _set_or_replace_prop(target, SlintProperty("checked", val_s, "raw"))
            if "change" not in node.events and "input" not in node.events:
                target.handlers.append(
                    SlintHandler(name="toggled", body=f"self.checked = {val_s};")
                )
        elif low == "selected_index" and el in ("WebSelect", "ComboBox"):
            if (
                isinstance(expr, IRVarRefExpr)
                and expr.scope == "state"
                and not expr.field_path
            ):
                val_s, _ = lower_expr(expr, ctx)
                _set_or_replace_prop(
                    target, SlintProperty("current-index", val_s, "two_way")
                )
            else:
                val_s, _ = lower_expr(expr, ctx)
                _set_or_replace_prop(
                    target, SlintProperty("current-index", val_s, "raw")
                )
        elif low == "placeholder" and el in ("LineEdit", "WebTextInput"):
            val_s = lower_expr_as_string(expr, ctx)
            _set_or_replace_prop(
                target, SlintProperty("placeholder-text", val_s, "raw")
            )
        elif low == "disabled" and (el in _STD_WIDGET_ELEMENTS or el == "TouchArea"):
            val_s, _ = lower_expr(expr, ctx, top_level=False)
            _set_or_replace_prop(target, SlintProperty("enabled", f"!{val_s}", "raw"))
        elif low == "disabled" and el == "WebButton":
            val_s, _ = lower_expr(expr, ctx, top_level=False)
            _set_or_replace_prop(
                target, SlintProperty("opacity", f"{val_s} ? 0.5 : 1", "raw")
            )
        elif low == "checked" and el == "CheckBox":
            if (
                isinstance(expr, IRVarRefExpr)
                and expr.scope == "state"
                and not expr.field_path
            ):
                val_s, _ = lower_expr(expr, ctx)
                _set_or_replace_prop(target, SlintProperty("checked", val_s, "two_way"))
            else:
                val_s, _ = lower_expr(expr, ctx)
                _set_or_replace_prop(target, SlintProperty("checked", val_s, "raw"))
        elif low == "src" and el == "Image":
            val_s, _ = lower_expr(expr, ctx)
            _set_or_replace_prop(target, SlintProperty("source", val_s, "raw"))
        elif low == "src" and el == "Rectangle":
            inner_img = _find_inner_element(target, "Image")
            if inner_img is not None:
                val_s, _ = lower_expr(expr, ctx)
                _set_or_replace_prop(inner_img, SlintProperty("source", val_s, "raw"))
            else:
                ctx.diagnostics.append(
                    Diagnostic(
                        level="info",
                        message=f"unsupported dynamic attribute '{attr}' on <{node.tag}>",
                        tag=node.tag,
                    )
                )
        elif low == "readonly" and el in ("LineEdit", "WebTextInput", "TextEdit"):
            val_s, _ = lower_expr(expr, ctx)
            _set_or_replace_prop(target, SlintProperty("read-only", val_s, "raw"))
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
