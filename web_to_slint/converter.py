from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from .ir import ConversionStrategy, Diagnostic, IRDocument, IRNode
from .registry import Registry, parse_attr_mapping

PropertyKind = Literal["raw", "string", "image", "string_list"]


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
class SlintNode:
    element: str
    properties: list[SlintProperty] = field(default_factory=list)
    handlers: list[SlintHandler] = field(default_factory=list)
    children: list[SlintNode | SlintComment] = field(default_factory=list)
    inline: bool = False


@dataclass
class SlintDocument:
    title: str
    component_name: str = "App"
    imports: list[str] = field(default_factory=list)
    callbacks: list[str] = field(default_factory=list)
    properties: list[SlintProperty] = field(default_factory=list)
    handlers: list[SlintHandler] = field(default_factory=list)
    children: list[SlintNode | SlintComment] = field(default_factory=list)
    diagnostics: list[Diagnostic] = field(default_factory=list)


@dataclass
class _ConvertContext:
    imports: set[str]
    callbacks: set[str]
    diagnostics: list[Diagnostic]


def _escape_literal(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _collect_options(node: IRNode) -> list[str]:
    options: list[str] = []
    for child in node.children:
        if child.tag == "option":
            options.append(child.text)
        else:
            options.extend(_collect_options(child))
    return options


class SlintConverter:
    def __init__(self, registry: Registry | None = None):
        self.registry = registry or Registry()

    def _collect_css_props(
        self, styles: dict[str, str], target: str
    ) -> list[SlintProperty]:
        props: list[SlintProperty] = []
        for prop, val in styles.items():
            rule = self.registry.get_css(prop)
            if not rule or rule["target"] != target:
                continue
            if "values" in rule:
                mapped = rule["values"].get(val)
                if not mapped:
                    continue
                val = mapped
            props.append(SlintProperty(rule["slint"], val, "raw"))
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

    def _convert_children(
        self, node: IRNode, ctx: _ConvertContext
    ) -> list[SlintNode | SlintComment]:
        result: list[SlintNode | SlintComment] = []
        for child in node.children:
            result.extend(self._convert_node(child, ctx))
        return result

    def _convert_container(
        self,
        node: IRNode,
        ctx: _ConvertContext,
        skip_paint: bool = False,
    ) -> list[SlintNode | SlintComment]:
        overflow = node.styles.get("overflow", "")
        is_scrollable = overflow in ("scroll", "auto")

        paint_props = [] if skip_paint else self._collect_css_props(node.styles, "paint")
        if overflow == "hidden" and not skip_paint:
            paint_props.append(SlintProperty("clip", "true", "raw"))

        if node.styles.get("display") == "grid":
            layout_type = "GridLayout"
        elif node.styles.get("flex-direction") == "row":
            layout_type = "HorizontalLayout"
        else:
            layout_type = "VerticalLayout"

        layout_node = SlintNode(
            element=layout_type,
            properties=self._collect_css_props(node.styles, "layout"),
            children=self._convert_children(node, ctx),
        )

        if is_scrollable:
            ctx.imports.add("ScrollView")
            scroll_node = SlintNode(element="ScrollView", children=[layout_node])
            if paint_props:
                return [
                    SlintNode(
                        element="Rectangle",
                        properties=paint_props,
                        children=[scroll_node],
                    )
                ]
            return [scroll_node]

        if paint_props:
            return [
                SlintNode(
                    element="Rectangle",
                    properties=paint_props,
                    children=[layout_node],
                )
            ]

        return [layout_node]

    def _convert_simple_element(
        self,
        node: IRNode,
        spec: dict,
        ctx: _ConvertContext,
    ) -> list[SlintNode]:
        if "import" in spec:
            ctx.imports.add(spec["import"])

        props: list[SlintProperty] = []

        if "text_prop" in spec:
            text_val = f'"{node.text}"' if spec.get("quote") else node.text
            props.append(SlintProperty(spec["text_prop"], text_val, "string"))

        for k, v in spec.get("props", {}).items():
            props.append(SlintProperty(k, v, "raw"))

        props.extend(self._collect_attr_props(node, spec.get("attr_map", {})))
        props.extend(self._collect_css_props(node.styles, "paint"))

        if spec["role"] == "text":
            props.extend(self._collect_css_props(node.styles, "text"))

        return [SlintNode(element=spec["slint"], properties=props)]

    def _convert_link(self, node: IRNode, ctx: _ConvertContext) -> list[SlintNode]:
        ctx.callbacks.add("callback open-link(string);")
        escaped_href = _escape_literal(node.attributes.get("href", ""))
        text_node = SlintNode(
            element="Text",
            properties=[
                SlintProperty("text", node.text, "string"),
                *self._collect_css_props(node.styles, "text"),
            ],
        )
        return [
            SlintNode(
                element="TouchArea",
                properties=[SlintProperty("mouse-cursor", "pointer", "raw")],
                handlers=[
                    SlintHandler(
                        name="clicked",
                        body=f'root.open-link("{escaped_href}");',
                    )
                ],
                children=[text_node],
            )
        ]

    def _convert_decorated(self, node: IRNode, spec: dict) -> list[SlintNode]:
        text_node = SlintNode(
            element="Text",
            properties=[
                SlintProperty("text", node.text, "string"),
                *self._collect_css_props(node.styles, "text"),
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
        self, node: IRNode, spec: dict, ctx: _ConvertContext
    ) -> list[SlintNode]:
        ordered = spec.get("ordered", False)
        layout_props = self._collect_css_props(node.styles, "layout")
        items: list[SlintNode | SlintComment] = []
        idx = 1
        for child in node.children:
            if child.tag != "li":
                continue
            marker = f"{idx}." if ordered else "•"
            idx += 1
            marker_node = SlintNode(
                element="Text",
                properties=[SlintProperty("text", marker, "string")],
                inline=True,
            )
            if child.children:
                body = self._convert_children(child, ctx)
            else:
                body = [
                    SlintNode(
                        element="Text",
                        properties=[SlintProperty("text", child.text, "string")],
                        inline=True,
                    )
                ]
            items.append(
                SlintNode(
                    element="HorizontalLayout",
                    properties=[SlintProperty("spacing", "6px", "raw")],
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

    def _convert_select(self, node: IRNode, ctx: _ConvertContext) -> list[SlintNode]:
        ctx.imports.add("ComboBox")
        options = _collect_options(node)
        return [
            SlintNode(
                element="ComboBox",
                properties=[SlintProperty("model", options, "string_list")],
            )
        ]

    def _convert_fieldset(self, node: IRNode, ctx: _ConvertContext) -> list[SlintNode]:
        ctx.imports.add("GroupBox")
        title = ""
        for child in node.children:
            if child.tag == "legend":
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

    def _convert_table(self, node: IRNode, ctx: _ConvertContext) -> list[SlintNode]:
        return [
            SlintNode(
                element="GridLayout",
                properties=self._collect_css_props(node.styles, "layout"),
                children=self._convert_children(node, ctx),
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
        self, node: IRNode, ctx: _ConvertContext
    ) -> list[SlintNode]:
        props = self._collect_css_props(node.styles, "paint")
        colspan = node.attributes.get("colspan")
        if colspan:
            props.append(SlintProperty("colspan", colspan, "raw"))
        rowspan = node.attributes.get("rowspan")
        if rowspan:
            props.append(SlintProperty("rowspan", rowspan, "raw"))

        if node.children:
            body = self._convert_children(node, ctx)
        else:
            body = [
                SlintNode(
                    element="Text",
                    properties=[
                        SlintProperty("text", node.text, "string"),
                        *self._collect_css_props(node.styles, "text"),
                    ],
                )
            ]
        return [SlintNode(element="Rectangle", properties=props, children=body)]

    def _convert_node(
        self, node: IRNode, ctx: _ConvertContext
    ) -> list[SlintNode | SlintComment]:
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

        role = node.role
        if role == "container":
            return self._convert_container(node, ctx)
        if role == "text":
            return self._convert_simple_element(
                node, {**spec, "slint": "Text", "text_prop": "text"}, ctx
            )
        if role == "decorated":
            return self._convert_decorated(node, spec)
        if role == "link":
            return self._convert_link(node, ctx)
        if role == "list":
            return self._convert_list(node, spec, ctx)
        if role == "list_item":
            return []
        if role == "select":
            return self._convert_select(node, ctx)
        if role == "fieldset":
            return self._convert_fieldset(node, ctx)
        if role == "table":
            return self._convert_table(node, ctx)
        if role == "table_group":
            return self._convert_children(node, ctx)
        if role == "table_row":
            return self._convert_table_row(node, ctx)
        if role == "table_cell":
            return self._convert_table_cell(node, ctx)
        if role == "input":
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
            return self._convert_simple_element(node, input_spec, ctx)
        if role in ("widget", "media", "void"):
            return self._convert_simple_element(node, spec, ctx)

        return []

    def convert(self, ir_doc: IRDocument) -> SlintDocument:
        ctx = _ConvertContext(
            imports={"Palette"},
            callbacks=set(),
            diagnostics=list(ir_doc.diagnostics),
        )
        body_children = self._convert_container(ir_doc.root, ctx, skip_paint=True)
        window_props = self._collect_css_props(ir_doc.root.styles, "paint")
        window_handlers = [
            SlintHandler(
                name="init",
                body="Palette.color-scheme = ColorScheme.light;",
            )
        ]

        return SlintDocument(
            title=ir_doc.title,
            component_name="App",
            imports=sorted(ctx.imports),
            callbacks=sorted(ctx.callbacks),
            properties=window_props,
            handlers=window_handlers,
            children=body_children,
            diagnostics=ctx.diagnostics,
        )
