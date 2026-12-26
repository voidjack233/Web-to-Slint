from __future__ import annotations

import re

from ..ir import Diagnostic, IRNode
from ..registry import Registry
from .actions import format_action_body, lower_actions
from .ast import (
    RECTANGLE_ONLY_PROPS,
    SlintComment,
    SlintHandler,
    SlintNode,
    SlintProperty,
    SlintSlot,
    _PADDING_PROPS,
    _STD_WIDGET_ELEMENTS,
    _WIDGET_STYLE_TRIGGER_PROPS,
    _ZERO_VALUES,
    _escape_literal,
    _partition_surface_props,
)
from .context import ConverterProtocol, _ConvertContext
from .expressions import lower_expr_as_string
from .styles import (
    _apply_text_transform,
    _extract_primary_font,
    _merge_text_wrap_props,
    collect_attr_props,
    collect_css_props,
    translate_responsive,
)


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


def filter_widget_paint_props(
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


def has_widget_styling(node: IRNode) -> bool:
    if any(k in _WIDGET_STYLE_TRIGGER_PROPS for k in node.styles):
        return True
    if any(k in node.state_styles for k in ("hover", "focus", "progress-bar", "progress-value")):
        return True
    for _, cond_styles in node.conditional_styles:
        if any(k in _WIDGET_STYLE_TRIGGER_PROPS for k in cond_styles):
            return True
    for _, resp_styles in node.responsive_styles:
        if any(k in _WIDGET_STYLE_TRIGGER_PROPS for k in resp_styles):
            return True
    return False


def extract_widget_padding_props(
    registry: Registry,
    node: IRNode,
    resp: list[tuple[str, dict[str, str]]],
) -> list[SlintProperty]:
    raw_pads = [
        p
        for p in collect_css_props(registry, node.styles, "layout", responsive=resp)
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


def extract_widget_text_props(
    registry: Registry,
    node: IRNode,
    resp: list[tuple[str, dict[str, str]]],
    ctx: _ConvertContext,
) -> list[SlintProperty]:
    out: list[SlintProperty] = []
    if "font-family" in node.styles:
        primary_font = _extract_primary_font(node.styles["font-family"])
        if primary_font:
            out.append(SlintProperty("font-family", primary_font, "string"))
    for p in collect_css_props(registry, 
        node.styles, "text", responsive=resp, ctx=ctx, tag_name=node.tag
    ):
        if p.name == "color":
            out.append(SlintProperty("text-color", p.value, p.kind))
        elif p.name in ("font-size", "font-weight"):
            out.append(p)
    return out


def normalize_progress_value( node: IRNode) -> str:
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


def convert_text_node(
    converter: ConverterProtocol,
    node: IRNode,
    ctx: _ConvertContext,
) -> list[SlintNode]:
    resp = translate_responsive(node, ctx)
    if node.dynamic_text is not None:
        props: list[SlintProperty] = [
            SlintProperty("text", lower_expr_as_string(node.dynamic_text, ctx), "raw")
        ]
    else:
        raw_text = _apply_text_transform(node.text, node.styles.get("text-transform"))
        props = [SlintProperty("text", raw_text, "string")]
    if "font-family" in node.styles:
        primary_font = _extract_primary_font(node.styles["font-family"])
        if primary_font:
            props.append(SlintProperty("font-family", primary_font, "string"))
    text_css = collect_css_props(
        converter.registry,
        node.styles,
        "text",
        responsive=resp,
        ctx=ctx,
        tag_name=node.tag,
    )
    props, text_css = _merge_text_wrap_props(props, text_css)
    props.extend(text_css)
    return [SlintNode(element="Text", properties=props)]


def convert_styled_button(
    converter: ConverterProtocol,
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
                "text", lower_expr_as_string(node.dynamic_text, ctx), "raw"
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

    props.extend(extract_widget_padding_props(converter.registry, node, resp))
    props.extend(extract_widget_text_props(converter.registry, node, resp, ctx))
    return [SlintNode(element="WebButton", properties=props)]


def convert_styled_text_input(
    converter: ConverterProtocol,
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
    props.extend(collect_attr_props(node, spec.get("attr_map", {})))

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

    props.extend(extract_widget_padding_props(converter.registry, node, resp))
    props.extend(extract_widget_text_props(converter.registry, node, resp, ctx))
    return [SlintNode(element="WebTextInput", properties=props)]


def convert_styled_select(
    converter: ConverterProtocol,
    node: IRNode,
    ctx: _ConvertContext,
    resp: list[tuple[str, dict[str, str]]],
    paint_props: list[SlintProperty],
) -> list[SlintNode]:
    ctx.helpers.add("WebSelect")
    options = _collect_options(node)
    props: list[SlintProperty] = [SlintProperty("model", options, "string_list")]
    props.extend(paint_props)
    props.extend(extract_widget_padding_props(converter.registry, node, resp))
    props.extend(extract_widget_text_props(converter.registry, node, resp, ctx))
    return [SlintNode(element="WebSelect", properties=props)]


def convert_styled_progress(
    node: IRNode,
    ctx: _ConvertContext,
    resp: list[tuple[str, dict[str, str]]],
    paint_props: list[SlintProperty],
) -> list[SlintNode]:
    ctx.helpers.add("WebProgress")
    props: list[SlintProperty] = [
        SlintProperty("progress", normalize_progress_value(node), "raw")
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


def convert_simple_element(
    converter: ConverterProtocol,
    node: IRNode,
    spec: dict,
    ctx: _ConvertContext,
    responsive: list[tuple[str, dict[str, str]]] | None = None,
) -> list[SlintNode]:
    element = spec["slint"]
    role = spec["role"]
    resp = responsive if responsive is not None else translate_responsive(node, ctx)
    paint_props = collect_css_props(converter.registry, 
        node.styles, "paint", responsive=resp, ctx=ctx, tag_name=node.tag
    )

    # Rich <button> containing element children lowers to Rectangle + inner layout + TouchArea.
    if (
        node.tag == "button"
        and node.children
        and any(not isinstance(c, IRNode) or c.role != "text_node" for c in node.children)
    ):
        inner_children = converter._convert_children(
            node, ctx, parent_layout="HorizontalLayout"
        )
        padding_props = [
            p
            for p in collect_css_props(converter.registry, node.styles, "layout", responsive=resp)
            if p.name in _PADDING_PROPS
            and not (isinstance(p.value, str) and p.value.strip() in _ZERO_VALUES)
        ]
        spacing_props = [
            p
            for p in collect_css_props(converter.registry, node.styles, "layout", responsive=resp)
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
        wrapper_props, _ = _partition_surface_props(paint_props)
        rect_children: list[SlintNode | SlintComment | SlintSlot] = [inner_layout]
        if node.events.get("click"):
            stmts = lower_actions(node.events["click"], ctx)
            if stmts:
                rect_children.append(
                    SlintNode(
                        element="TouchArea",
                        properties=[SlintProperty("mouse-cursor", "pointer", "raw")],
                        handlers=[
                            SlintHandler(
                                name="clicked",
                                body=format_action_body(stmts),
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
    if has_widget_styling(node):
        if element == "Button":
            return convert_styled_button(converter, node, spec, ctx, resp, paint_props)
        if element == "LineEdit":
            return convert_styled_text_input(converter, node, spec, ctx, resp, paint_props)
        if element == "ProgressIndicator":
            return convert_styled_progress(node, ctx, resp, paint_props)

    if "import" in spec:
        ctx.imports.add(spec["import"])

    _dyn_surface_keys = frozenset(
        {"background", "background-color", "border-color", "border-width", "border-radius"}
    )
    has_surface = any(p.name in RECTANGLE_ONLY_PROPS for p in paint_props) or (
        role == "text" and any(k.strip().lower() in _dyn_surface_keys for k in node.dynamic_styles)
    )

    if role == "text" and node.children and node.dynamic_text is None:
        inner_children = converter._convert_children(node, ctx)
        padding_props = [
            p
            for p in collect_css_props(converter.registry, node.styles, "layout", responsive=resp)
            if p.name in _PADDING_PROPS
            and not (isinstance(p.value, str) and p.value.strip() in _ZERO_VALUES)
        ]
        ta_raw = node.styles.get("text-align", "").strip().lower()
        row_align = "center" if ta_raw == "center" else ("end" if ta_raw == "right" else "start")
        should_wrap = "max-width" in node.styles or len(inner_children) > 3
        if should_wrap:
            row_props: list[SlintProperty] = [
                SlintProperty("flex-direction", "row", "raw"),
                SlintProperty("flex-wrap", "wrap", "raw"),
                SlintProperty("alignment", row_align, "raw"),
                SlintProperty("cross-axis-alignment", "center", "raw"),
                *padding_props,
            ]
            row_node = SlintNode(
                element="FlexboxLayout",
                properties=row_props,
                children=inner_children,
            )
        else:
            row_node = SlintNode(
                element="HorizontalLayout",
                properties=[
                    SlintProperty("alignment", row_align, "raw"),
                    SlintProperty("cross-axis-alignment", "center", "raw"),
                    *padding_props,
                ],
                children=inner_children,
            )
        if has_surface:
            wrapper_props, _ = _partition_surface_props(paint_props)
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
        wrapper_props, remaining_paint = _partition_surface_props(paint_props)
        if not node.text and node.dynamic_text is None:
            return [SlintNode(element="Rectangle", properties=wrapper_props)]

        text_props: list[SlintProperty] = []
        if node.dynamic_text is not None and "text_prop" in spec:
            text_props.append(
                SlintProperty(
                    spec["text_prop"],
                    lower_expr_as_string(node.dynamic_text, ctx),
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
        text_props.extend(collect_attr_props(node, spec.get("attr_map", {})))
        text_props.extend(remaining_paint)
        if "font-family" in node.styles:
            primary_font = _extract_primary_font(node.styles["font-family"])
            if primary_font:
                text_props = [p for p in text_props if p.name != "font-family"]
                text_props.append(
                    SlintProperty("font-family", primary_font, "string")
                )
        text_css = collect_css_props(converter.registry, 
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
            for p in collect_css_props(converter.registry, node.styles, "layout", responsive=resp)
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
        wrapper_props, remaining_paint = _partition_surface_props(paint_props)
        if not any(p.name == "clip" for p in wrapper_props):
            wrapper_props.append(SlintProperty("clip", "true", "raw"))

        img_props: list[SlintProperty] = []
        for k, v in spec.get("props", {}).items():
            img_props.append(SlintProperty(k, v, "raw"))
        img_props.extend(collect_attr_props(node, spec.get("attr_map", {})))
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
        rotate_val = node.styles.get("rotate", "").strip()
        if rotate_val and rotate_val.lower() != "none":
            m_rot = re.match(r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:deg|rad|grad|turn))$", rotate_val, flags=re.IGNORECASE)
            if m_rot:
                img_props.append(SlintProperty("transform-rotation", m_rot.group(1), "raw"))
        if node.state_styles.get("hover", {}).get("rotate"):
            ctx.diagnostics.append(
                Diagnostic(
                    level="info",
                    message=f"hover rotate transform on <{node.tag}> is not animated (static rotation used)",
                    tag=node.tag,
                )
            )
        return [
            SlintNode(
                element="Rectangle",
                properties=wrapper_props,
                children=[image_node],
            )
        ]

    if element in _STD_WIDGET_ELEMENTS:
        paint_props = filter_widget_paint_props(
            paint_props, element, node, ctx
        )

    props: list[SlintProperty] = []

    if node.dynamic_text is not None and "text_prop" in spec:
        props.append(
            SlintProperty(
                spec["text_prop"],
                lower_expr_as_string(node.dynamic_text, ctx),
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
            SlintProperty("progress", normalize_progress_value(node), "raw")
        )
        rest_attr_map = {
            k: v for k, v in spec.get("attr_map", {}).items() if k != "value"
        }
        props.extend(collect_attr_props(node, rest_attr_map))
    else:
        props.extend(collect_attr_props(node, spec.get("attr_map", {})))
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
        rotate_val = node.styles.get("rotate", "").strip()
        if rotate_val and rotate_val.lower() != "none":
            m_rot = re.match(r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:deg|rad|grad|turn))$", rotate_val, flags=re.IGNORECASE)
            if m_rot:
                props.append(SlintProperty("transform-rotation", m_rot.group(1), "raw"))
        if node.state_styles.get("hover", {}).get("rotate"):
            ctx.diagnostics.append(
                Diagnostic(
                    level="info",
                    message=f"hover rotate transform on <{node.tag}> is not animated (static rotation used)",
                    tag=node.tag,
                )
            )
    props.extend(paint_props)

    if role == "text":
        if "font-family" in node.styles:
            primary_font = _extract_primary_font(node.styles["font-family"])
            if primary_font:
                props = [p for p in props if p.name != "font-family"]
                props.append(SlintProperty("font-family", primary_font, "string"))
        text_css = collect_css_props(converter.registry, 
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
        gh_color = node.state_styles.get("group-hover", {}).get("color")
        if ctx.group_hover_ta_id and gh_color:
            base_c = node.styles.get("color", "#0f172a")
            gh_expr = f"{ctx.group_hover_ta_id}.has-hover ? {gh_color} : {base_c}"
            replaced_c = False
            for i_p, p_item in enumerate(props):
                if p_item.name == "color":
                    props[i_p] = SlintProperty("color", gh_expr, "raw")
                    replaced_c = True
                    break
            if not replaced_c:
                props.append(SlintProperty("color", gh_expr, "raw"))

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
            for p in collect_css_props(converter.registry, node.styles, "layout", responsive=resp)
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


def apply_hover_color(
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
            apply_hover_color(item.children, ta_id, hover_color, base_color)


def _has_group_hover_descendant(node: IRNode) -> bool:
    for child in node.children:
        if isinstance(child, IRNode):
            if "group-hover" in child.state_styles or _has_group_hover_descendant(child):
                return True
    return False


def convert_link(
    converter: ConverterProtocol,
    node: IRNode,
    ctx: _ConvertContext,
    responsive: list[tuple[str, dict[str, str]]] | None = None,
) -> list[SlintNode]:
    ctx.callbacks.add("callback open-link(string);")
    resp = responsive if responsive is not None else translate_responsive(node, ctx)
    if "href" in node.dynamic_attributes:
        href_arg = lower_expr_as_string(node.dynamic_attributes["href"], ctx)
    else:
        escaped_href = _escape_literal(node.attributes.get("href", ""))
        href_arg = f'"{escaped_href}"'
    paint_props = collect_css_props(converter.registry, node.styles, "paint", responsive=resp)
    hover_styles = node.state_styles.get("hover", {})
    hover_bg = hover_styles.get("background")
    hover_border = hover_styles.get("border-color")
    hover_color = hover_styles.get("color")
    base_color = node.styles.get("color", "#0f172a")
    needs_group_hover = _has_group_hover_descendant(node)
    ta_id = (
        ctx.next_id("link-ta")
        if (hover_bg or hover_border or hover_color or needs_group_hover)
        else None
    )

    _dyn_surface_keys = frozenset(
        {"background", "background-color", "border-color", "border-width", "border-radius"}
    )
    has_surface = (
        any(p.name in RECTANGLE_ONLY_PROPS for p in paint_props)
        or bool(hover_bg)
        or bool(hover_border)
        or any(k.strip().lower() in _dyn_surface_keys for k in node.dynamic_styles)
    )

    # Build interior content: either nested flex/container children or a text leaf.
    if node.children:
        prev_gh = ctx.group_hover_ta_id
        if ta_id and needs_group_hover:
            ctx.group_hover_ta_id = ta_id
        try:
            content_nodes = converter._convert_container(
                node, ctx, skip_paint=True, responsive=resp, attach_events=False
            )
        finally:
            ctx.group_hover_ta_id = prev_gh
        if ta_id and hover_color:
            apply_hover_color(content_nodes, ta_id, hover_color, base_color)
    else:
        if node.dynamic_text is not None:
            text_props: list[SlintProperty] = [
                SlintProperty(
                    "text",
                    lower_expr_as_string(node.dynamic_text, ctx),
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
                text_props = [p for p in text_props if p.name != "font-family"]
                text_props.append(
                    SlintProperty("font-family", primary_font, "string")
                )
        text_css = collect_css_props(converter.registry, node.styles, "text", responsive=resp)
        text_props, text_css = _merge_text_wrap_props(text_props, text_css)
        text_props.extend(text_css)
        text_node = SlintNode(element="Text", properties=text_props)
        if ta_id and hover_color:
            apply_hover_color([text_node], ta_id, hover_color, base_color)

        padding_props = [
            p
            for p in collect_css_props(converter.registry, node.styles, "layout", responsive=resp)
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
        wrapper_props, remaining_paint = _partition_surface_props(paint_props)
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
        if ta_id and hover_border:
            base_bd = "transparent"
            bd_idx: int | None = None
            for i, p in enumerate(wrapper_props):
                if p.name == "border-color":
                    base_bd = str(p.value)
                    bd_idx = i
                    break
            hover_bd_expr = f"{ta_id}.has-hover ? {hover_border} : {base_bd}"
            if bd_idx is not None:
                wrapper_props[bd_idx] = SlintProperty("border-color", hover_bd_expr, "raw")
            else:
                wrapper_props.append(SlintProperty("border-color", hover_bd_expr, "raw"))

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


def convert_decorated(
    converter: ConverterProtocol,
    node: IRNode,
    spec: dict,
    responsive: list[tuple[str, dict[str, str]]] | None = None,
    ctx: _ConvertContext | None = None,
) -> list[SlintNode]:
    if node.dynamic_text is not None and ctx is not None:
        text_prop = SlintProperty("text", lower_expr_as_string(node.dynamic_text, ctx), "raw")
    else:
        text_val = _apply_text_transform(node.text, node.styles.get("text-transform"))
        text_prop = SlintProperty("text", text_val, "string")
    text_node = SlintNode(
        element="Text",
        properties=[
            text_prop,
            *collect_css_props(converter.registry, node.styles, "text", responsive=responsive),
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


def convert_list(
    converter: ConverterProtocol,
    node: IRNode,
    spec: dict,
    ctx: _ConvertContext,
    responsive: list[tuple[str, dict[str, str]]] | None = None,
) -> list[SlintNode]:
    list_style = (
        node.styles.get("list-style") or node.styles.get("list-style-type") or ""
    ).strip().lower()
    if list_style == "none" or list_style.startswith("none "):
        return converter._convert_container(node, ctx, responsive=responsive)

    ordered = spec.get("ordered", False)
    layout_props = collect_css_props(converter.registry, 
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
                        lower_expr_as_string(first_t.dynamic_text, ctx),
                        "raw",
                    )
                else:
                    text_prop = SlintProperty("text", first_t.text, "string")
            elif child.dynamic_text is not None:
                text_prop = SlintProperty(
                    "text",
                    lower_expr_as_string(child.dynamic_text, ctx),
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
            body = converter._convert_children(child, ctx)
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


def convert_select(
    converter: ConverterProtocol,
    node: IRNode,
    ctx: _ConvertContext,
    responsive: list[tuple[str, dict[str, str]]] | None = None,
) -> list[SlintNode]:
    resp = responsive if responsive is not None else translate_responsive(node, ctx)
    raw_paint = collect_css_props(converter.registry, node.styles, "paint", responsive=resp)
    if has_widget_styling(node):
        return convert_styled_select(converter, node, ctx, resp, raw_paint)

    ctx.imports.add("ComboBox")
    paint_props = filter_widget_paint_props(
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


def _resolve_static_use_href(node: IRNode, ctx: _ConvertContext) -> str | None:
    """Resolve dynamic <use href={`/icons.svg#${item.iconId}`}> inside unrolled const loops."""
    from ..ir import IRLiteralExpr, IRTemplateExpr, IRVarRefExpr

    def _eval_static_str(expr: object) -> str | None:
        if isinstance(expr, IRLiteralExpr):
            return "" if expr.value is None else str(expr.value)
        if isinstance(expr, IRVarRefExpr) and expr.scope == "loop_item" and ctx.scope is not None:
            loop_entry = ctx.scope.resolve_const_loop_item(expr.name)
            if loop_entry is None:
                return None
            cur_expr, _ = loop_entry
            for f in expr.field_path:
                fields = getattr(cur_expr, "fields", None)
                if not isinstance(fields, dict) or f not in fields:
                    return None
                cur_expr = fields[f]
            if isinstance(cur_expr, IRLiteralExpr) and cur_expr.value is not None:
                return str(cur_expr.value)
            return None
        if isinstance(expr, IRTemplateExpr):
            parts: list[str] = []
            for p in expr.parts:
                if isinstance(p, str):
                    parts.append(p)
                else:
                    sv = _eval_static_str(p)
                    if sv is None:
                        return None
                    parts.append(sv)
            return "".join(parts)
        return None

    for child in node.children:
        if not isinstance(child, IRNode) or child.tag.lower() != "use":
            continue
        for key in ("href", "xlink:href"):
            if key in child.dynamic_attributes:
                return _eval_static_str(child.dynamic_attributes[key])
    return None


def convert_svg(
    node: IRNode,
    ctx: _ConvertContext,
    responsive: list[tuple[str, dict[str, str]]] | None = None,
) -> list[SlintNode | SlintComment] | None:
    """Lower inline <svg> or local <use href="...#id"> sprite into native Slint Path node(s)."""
    from pathlib import Path
    from ..svg import extract_svg_paths_from_ir

    use_href_override = _resolve_static_use_href(node, ctx)
    web_root = ctx.web_root if isinstance(ctx.web_root, Path) else None
    public_dir = ctx.public_dir if isinstance(ctx.public_dir, Path) else None

    specs = extract_svg_paths_from_ir(
        node,
        web_root=web_root,
        public_dir=public_dir,
        base_url=ctx.base_url or "/",
        diagnostics=ctx.diagnostics,
        use_href_override=use_href_override,
    )
    if not specs:
        return None

    w_val = node.styles.get("width")
    h_val = node.styles.get("height")
    if not w_val and "width" in node.attributes and re.match(r"^\d+(?:\.\d+)?$", node.attributes["width"].strip()):
        w_val = f"{node.attributes['width'].strip()}px"
    if not h_val and "height" in node.attributes and re.match(r"^\d+(?:\.\d+)?$", node.attributes["height"].strip()):
        h_val = f"{node.attributes['height'].strip()}px"
    if not w_val:
        w_val = f"{specs[0].viewbox_width:g}px"
    if not h_val:
        h_val = f"{specs[0].viewbox_height:g}px"

    gh_color = node.state_styles.get("group-hover", {}).get("color")

    def _build_path_node(spec_item, fill_parent: bool) -> SlintNode:
        p_props: list[SlintProperty] = []
        if fill_parent:
            p_props.append(SlintProperty("width", "100%", "raw"))
            p_props.append(SlintProperty("height", "100%", "raw"))
        else:
            p_props.append(SlintProperty("width", w_val, "raw"))
            p_props.append(SlintProperty("height", h_val, "raw"))
        if spec_item.viewbox_x != 0:
            p_props.append(SlintProperty("viewbox-x", f"{spec_item.viewbox_x:g}", "raw"))
        if spec_item.viewbox_y != 0:
            p_props.append(SlintProperty("viewbox-y", f"{spec_item.viewbox_y:g}", "raw"))
        p_props.append(SlintProperty("viewbox-width", f"{spec_item.viewbox_width:g}", "raw"))
        p_props.append(SlintProperty("viewbox-height", f"{spec_item.viewbox_height:g}", "raw"))
        p_props.append(SlintProperty("commands", spec_item.commands, "string"))
        if spec_item.fill:
            fill_expr = (
                f"{ctx.group_hover_ta_id}.has-hover ? {gh_color} : {spec_item.fill}"
                if (spec_item.fill_uses_current_color and ctx.group_hover_ta_id and gh_color)
                else spec_item.fill
            )
            p_props.append(SlintProperty("fill", fill_expr, "raw"))
        if spec_item.fill_rule == "evenodd":
            p_props.append(SlintProperty("fill-rule", "evenodd", "raw"))
        if spec_item.stroke:
            stroke_expr = (
                f"{ctx.group_hover_ta_id}.has-hover ? {gh_color} : {spec_item.stroke}"
                if (spec_item.stroke_uses_current_color and ctx.group_hover_ta_id and gh_color)
                else spec_item.stroke
            )
            p_props.append(SlintProperty("stroke", stroke_expr, "raw"))
        if spec_item.stroke_width:
            p_props.append(SlintProperty("stroke-width", spec_item.stroke_width, "raw"))
        return SlintNode(element="Path", properties=p_props)

    if len(specs) == 1:
        return [_build_path_node(specs[0], fill_parent=False)]

    return [
        SlintNode(
            element="Rectangle",
            properties=[
                SlintProperty("width", w_val, "raw"),
                SlintProperty("height", h_val, "raw"),
            ],
            children=[_build_path_node(s, fill_parent=True) for s in specs],
        )
    ]


def convert_fieldset(converter: ConverterProtocol,  node: IRNode, ctx: _ConvertContext) -> list[SlintNode]:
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
                    children=converter._convert_children(node, ctx),
                )
            ],
        )
    ]
