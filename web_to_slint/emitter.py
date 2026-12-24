from bs4 import BeautifulSoup, Tag

from .css import compute_styles, expand_shorthands
from .registry import Registry


class SlintEmitter:
    def __init__(self, rules: list[tuple[str, dict[str, str]]], registry: Registry):
        self.rules = rules
        self.registry = registry
        self.imports: set[str] = set()
        self.callbacks: set[str] = set()

    def _indent(self, level: int) -> str:
        return "    " * level

    def _escape(self, text: str, preserve_ws: bool = False) -> str:
        text = text.replace("\\", "\\\\").replace('"', '\\"')
        if preserve_ws:
            return text.replace("\n", "\\n")
        return " ".join(text.split())

    def _collect_css_props(
        self, styles: dict[str, str], target: str, level: int
    ) -> list[str]:
        pad = self._indent(level)
        lines = []
        for prop, val in styles.items():
            rule = self.registry.get_css(prop)
            if not rule or rule["target"] != target:
                continue
            if "values" in rule:
                val = rule["values"].get(val)
                if not val:
                    continue
            lines.append(f"{pad}{rule['slint']}: {val};")
        return lines

    def _collect_attr_props(
        self, tag: Tag, attr_map: dict[str, str], level: int
    ) -> list[str]:
        pad = self._indent(level)
        lines = []
        for html_attr, spec in attr_map.items():
            raw_val = tag.get(html_attr)
            if raw_val is None:
                continue
            kind, slint_prop = spec.split(":", 1)
            val = self._escape(str(raw_val))
            if kind == "str":
                lines.append(f'{pad}{slint_prop}: "{val}";')
            elif kind == "image":
                lines.append(f'{pad}{slint_prop}: @image-url("{val}");')
            else:
                lines.append(f"{pad}{slint_prop}: {val};")
        return lines

    def _emit_children(self, tag: Tag, level: int) -> list[str]:
        lines = []
        for child in tag.children:
            if isinstance(child, Tag):
                lines.extend(self.emit_node(child, level))
        return lines

    def _emit_container(
        self, tag: Tag, styles: dict[str, str], level: int, skip_paint: bool = False
    ) -> list[str]:
        pad = self._indent(level)
        overflow = styles.get("overflow", "")
        is_scrollable = overflow in ("scroll", "auto")

        paint_props = (
            [] if skip_paint else self._collect_css_props(styles, "paint", level + 1)
        )
        if overflow == "hidden" and not skip_paint:
            paint_props.append(f"{self._indent(level + 1)}clip: true;")

        layout_type = (
            "HorizontalLayout"
            if styles.get("flex-direction") == "row"
            else "VerticalLayout"
        )
        if styles.get("display") == "grid":
            layout_type = "GridLayout"

        def build_layout(lvl: int) -> list[str]:
            p = self._indent(lvl)
            layout_props = self._collect_css_props(styles, "layout", lvl + 1)
            return [
                f"{p}{layout_type} {{",
                *layout_props,
                *self._emit_children(tag, lvl + 1),
                f"{p}}}",
            ]

        if is_scrollable:
            self.imports.add("ScrollView")
            inner_lines = build_layout(level + (2 if paint_props else 1))
            if paint_props:
                inner = self._indent(level + 1)
                return [
                    f"{pad}Rectangle {{",
                    *paint_props,
                    f"{inner}ScrollView {{",
                    *inner_lines,
                    f"{inner}}}",
                    f"{pad}}}",
                ]
            return [f"{pad}ScrollView {{", *inner_lines, f"{pad}}}"]

        if paint_props:
            return [
                f"{pad}Rectangle {{",
                *paint_props,
                *build_layout(level + 1),
                f"{pad}}}",
            ]

        return build_layout(level)

    def _emit_simple_element(
        self, tag: Tag, spec: dict, styles: dict[str, str], level: int
    ) -> list[str]:
        if "import" in spec:
            self.imports.add(spec["import"])

        pad = self._indent(level)
        inner = self._indent(level + 1)
        props = []

        if "text_prop" in spec:
            text = self._escape(
                tag.get_text(), preserve_ws=spec.get("preserve_whitespace", False)
            )
            if spec.get("quote"):
                text = f'\\"{text}\\"'
            props.append(f'{inner}{spec["text_prop"]}: "{text}";')

        for k, v in spec.get("props", {}).items():
            props.append(f"{inner}{k}: {v};")

        props.extend(self._collect_attr_props(tag, spec.get("attr_map", {}), level + 1))
        props.extend(self._collect_css_props(styles, "paint", level + 1))

        if spec["role"] == "text":
            props.extend(self._collect_css_props(styles, "text", level + 1))

        return [f"{pad}{spec['slint']} {{", *props, f"{pad}}}"]

    def _emit_link(self, tag: Tag, styles: dict[str, str], level: int) -> list[str]:
        self.callbacks.add("callback open-link(string);")
        href = self._escape(tag.get("href") or "")
        text = self._escape(tag.get_text())
        pad = self._indent(level)
        inner = self._indent(level + 1)
        deep = self._indent(level + 2)
        text_props = self._collect_css_props(styles, "text", level + 2)
        return [
            f"{pad}TouchArea {{",
            f"{inner}mouse-cursor: pointer;",
            f'{inner}clicked => {{ root.open-link("{href}"); }}',
            f"{inner}Text {{",
            f'{deep}text: "{text}";',
            *text_props,
            f"{inner}}}",
            f"{pad}}}",
        ]

    def _emit_decorated(
        self, tag: Tag, spec: dict, styles: dict[str, str], level: int
    ) -> list[str]:
        pad = self._indent(level)
        inner = self._indent(level + 1)
        deep = self._indent(level + 2)
        text = self._escape(tag.get_text())
        color = styles.get("color", "#000000")
        text_props = self._collect_css_props(styles, "text", level + 2)
        style = spec["style"]

        if style == "highlight":
            bg = styles.get("background", "#fef08a")
            return [
                f"{pad}Rectangle {{",
                f"{inner}background: {bg};",
                f"{inner}Text {{",
                f'{deep}text: "{text}";',
                *text_props,
                f"{inner}}}",
                f"{pad}}}",
            ]

        wrapper = "VerticalLayout" if style == "underline" else "Rectangle"
        return [
            f"{pad}{wrapper} {{",
            f"{inner}Text {{",
            f'{deep}text: "{text}";',
            *text_props,
            f"{inner}}}",
            f"{inner}Rectangle {{ height: 1px; background: {color}; }}",
            f"{pad}}}",
        ]

    def _emit_list(
        self, tag: Tag, spec: dict, styles: dict[str, str], level: int
    ) -> list[str]:
        pad = self._indent(level)
        ordered = spec.get("ordered", False)
        layout_props = self._collect_css_props(styles, "layout", level + 1)
        items = []
        idx = 1
        for child in tag.children:
            if isinstance(child, Tag) and child.name == "li":
                marker = f"{idx}." if ordered else "•"
                idx += 1
                inner = self._indent(level + 1)
                deep = self._indent(level + 2)
                li_children = [c for c in child.children if isinstance(c, Tag)]
                if li_children:
                    body = self._emit_children(child, level + 2)
                else:
                    body = [
                        f'{deep}Text {{ text: "{self._escape(child.get_text())}"; }}'
                    ]
                items.extend(
                    [
                        f"{inner}HorizontalLayout {{",
                        f"{deep}spacing: 6px;",
                        f'{deep}Text {{ text: "{marker}"; }}',
                        *body,
                        f"{inner}}}",
                    ]
                )
        return [f"{pad}VerticalLayout {{", *layout_props, *items, f"{pad}}}"]

    def _emit_select(self, tag: Tag, styles: dict[str, str], level: int) -> list[str]:
        self.imports.add("ComboBox")
        pad = self._indent(level)
        inner = self._indent(level + 1)
        options = [
            f'"{self._escape(opt.get_text())}"' for opt in tag.find_all("option")
        ]
        return [
            f"{pad}ComboBox {{",
            f"{inner}model: [{', '.join(options)}];",
            f"{pad}}}",
        ]

    def _emit_fieldset(self, tag: Tag, level: int) -> list[str]:
        self.imports.add("GroupBox")
        pad = self._indent(level)
        inner = self._indent(level + 1)
        legend = tag.find("legend", recursive=False)
        title = self._escape(legend.get_text()) if legend else ""
        return [
            f"{pad}GroupBox {{",
            f'{inner}title: "{title}";',
            f"{inner}VerticalLayout {{",
            *self._emit_children(tag, level + 2),
            f"{inner}}}",
            f"{pad}}}",
        ]

    def _emit_table(self, tag: Tag, styles: dict[str, str], level: int) -> list[str]:
        pad = self._indent(level)
        layout_props = self._collect_css_props(styles, "layout", level + 1)
        return [
            f"{pad}GridLayout {{",
            *layout_props,
            *self._emit_children(tag, level + 1),
            f"{pad}}}",
        ]

    def _emit_table_row(self, tag: Tag, level: int) -> list[str]:
        pad = self._indent(level)
        return [f"{pad}Row {{", *self._emit_children(tag, level + 1), f"{pad}}}"]

    def _emit_table_cell(
        self, tag: Tag, styles: dict[str, str], level: int
    ) -> list[str]:
        pad = self._indent(level)
        inner = self._indent(level + 1)
        props = self._collect_css_props(styles, "paint", level + 1)
        if tag.get("colspan"):
            props.append(f"{inner}colspan: {tag['colspan']};")
        if tag.get("rowspan"):
            props.append(f"{inner}rowspan: {tag['rowspan']};")

        child_tags = [c for c in tag.children if isinstance(c, Tag)]
        if child_tags:
            body = self._emit_children(tag, level + 1)
        else:
            text_props = self._collect_css_props(styles, "text", level + 2)
            body = [
                f"{inner}Text {{",
                f'{self._indent(level + 2)}text: "{self._escape(tag.get_text())}";',
                *text_props,
                f"{inner}}}",
            ]
        return [f"{pad}Rectangle {{", *props, *body, f"{pad}}}"]

    def emit_node(self, tag: Tag, level: int) -> list[str]:
        spec = self.registry.get_element(tag.name)
        if not spec:
            print(f"Warning: unknown HTML tag <{tag.name}>")
            return [f"{self._indent(level)}// Unknown tag: <{tag.name}>"]

        role = spec["role"]
        if role == "ignore":
            return []

        if role == "unsupported":
            note = spec.get("note", "Not supported natively in Slint")
            print(f"Warning: unsupported tag <{tag.name}> - {note}")
            return [f"{self._indent(level)}// Unsupported <{tag.name}>: {note}"]

        defaults = expand_shorthands(spec.get("defaults", {}))
        styles = {**defaults, **compute_styles(tag, self.rules)}

        if role == "container":
            return self._emit_container(tag, styles, level)
        if role == "text":
            return self._emit_simple_element(
                tag, {**spec, "slint": "Text", "text_prop": "text"}, styles, level
            )
        if role == "decorated":
            return self._emit_decorated(tag, spec, styles, level)
        if role == "link":
            return self._emit_link(tag, styles, level)
        if role == "list":
            return self._emit_list(tag, spec, styles, level)
        if role == "select":
            return self._emit_select(tag, styles, level)
        if role == "fieldset":
            return self._emit_fieldset(tag, level)
        if role == "table":
            return self._emit_table(tag, styles, level)
        if role == "table_group":
            return self._emit_children(tag, level)
        if role == "table_row":
            return self._emit_table_row(tag, level)
        if role == "table_cell":
            return self._emit_table_cell(tag, styles, level)
        if role == "input":
            input_type = (tag.get("type") or "text").lower()
            input_spec = {**self.registry.get_input(input_type), "role": "input"}
            if input_spec.get("ignore"):
                return []
            if "note" in input_spec:
                print(f'Info: <input type="{input_type}"> - {input_spec["note"]}')
            return self._emit_simple_element(tag, input_spec, styles, level)
        if role in ("widget", "media", "void"):
            return self._emit_simple_element(tag, spec, styles, level)

        return []

    def emit_document(self, soup: BeautifulSoup) -> str:
        body = soup.body or soup
        body_styles = compute_styles(body, self.rules) if soup.body else {}
        title = self._escape(soup.title.get_text()) if soup.title else "App"

        body_lines = self._emit_container(body, body_styles, level=1, skip_paint=True)
        self.imports.add("Palette")

        output = []
        if self.imports:
            output.append(
                f'import {{ {", ".join(sorted(self.imports))} }} from "std-widgets.slint";'
            )
            output.append("")

        output.append("export component App inherits Window {")
        output.append(f'    title: "{title}";')
        output.extend(self._collect_css_props(body_styles, "paint", level=1))
        output.append("    init => { Palette.color-scheme = ColorScheme.light; }")
        for cb in sorted(self.callbacks):
            output.append(f"    {cb}")
        output.append("")
        output.extend(body_lines)
        output.append("}")
        return "\n".join(output) + "\n"
