from __future__ import annotations

from ...ir import IRNode
from ..ast import (
    SlintComment,
    SlintNode,
    SlintProperty,
    _PADDING_PROPS,
    _ZERO_VALUES,
    _get_prop_value,
    _set_or_replace_prop,
)
from ..context import ConverterProtocol, _ConvertContext
from ..expressions import lower_expr_as_string
from ..styles import (
    _apply_text_transform,
    _extract_primary_font,
    _merge_text_wrap_props,
    build_side_borders,
    collect_css_props,
)


def convert_table(
    converter: ConverterProtocol,
    node: IRNode,
    ctx: _ConvertContext,
    responsive: list[tuple[str, dict[str, str]]] | None = None,
) -> list[SlintNode]:
    layout_props = collect_css_props(converter.registry, 
        node.styles, "layout", responsive=responsive
    )
    if node.styles.get("border-collapse", "").strip().lower() == "collapse":
        layout_props = [
            p
            for p in layout_props
            if p.name not in ("spacing", "spacing-horizontal", "spacing-vertical")
        ]
    children = converter._convert_children(node, ctx)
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


def convert_table_row(converter: ConverterProtocol,  node: IRNode, ctx: _ConvertContext) -> list[SlintNode]:
    return [
        SlintNode(
            element="Row",
            children=converter._convert_children(node, ctx),
        )
    ]


def convert_table_cell(
    converter: ConverterProtocol,
    node: IRNode,
    ctx: _ConvertContext,
    responsive: list[tuple[str, dict[str, str]]] | None = None,
) -> list[SlintNode]:
    props = collect_css_props(converter.registry, node.styles, "paint", responsive=responsive)
    colspan = node.attributes.get("colspan")
    if colspan:
        props.append(SlintProperty("colspan", colspan, "raw"))
    rowspan = node.attributes.get("rowspan")
    if rowspan:
        props.append(SlintProperty("rowspan", rowspan, "raw"))

    padding_props = [
        p
        for p in collect_css_props(converter.registry, node.styles, "layout", responsive=responsive)
        if p.name in _PADDING_PROPS
        and not (isinstance(p.value, str) and p.value.strip() in _ZERO_VALUES)
    ]
    side_borders = build_side_borders(node.styles)

    text_align = node.styles.get("text-align", "").strip().lower()
    h_align = (
        "end"
        if text_align == "right"
        else "center"
        if text_align == "center"
        else "start"
    )

    if node.children and node.dynamic_text is None:
        raw_body = converter._convert_children(node, ctx)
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
        if node.dynamic_text is not None:
            text_props: list[SlintProperty] = [
                SlintProperty("text", lower_expr_as_string(node.dynamic_text, ctx), "raw")
            ]
            if node.styles.get("white-space", "").strip().lower() not in ("nowrap", "pre"):
                text_props.append(SlintProperty("wrap", "word-wrap", "raw"))
        else:
            raw_text = _apply_text_transform(
                node.text, node.styles.get("text-transform")
            )
            text_props = [SlintProperty("text", raw_text, "string")]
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
        text_css = collect_css_props(converter.registry, 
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
