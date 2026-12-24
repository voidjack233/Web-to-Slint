from __future__ import annotations

from .converter import (
    SlintComment,
    SlintDocument,
    SlintHandler,
    SlintNode,
    SlintProperty,
)

INDENT = "    "


def _escape_string(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _format_property(prop: SlintProperty) -> str:
    if prop.kind == "string":
        return f'{prop.name}: "{_escape_string(str(prop.value))}";'
    if prop.kind == "image":
        return f'{prop.name}: @image-url("{_escape_string(str(prop.value))}");'
    if prop.kind == "string_list":
        assert isinstance(prop.value, list)
        items = ", ".join(f'"{_escape_string(str(v))}"' for v in prop.value)
        return f"{prop.name}: [{items}];"
    return f"{prop.name}: {prop.value};"


def _format_handler(handler: SlintHandler) -> str:
    return f"{handler.name} => {{ {handler.body} }}"


def _emit_item(item: SlintNode | SlintComment, level: int) -> list[str]:
    pad = INDENT * level
    if isinstance(item, SlintComment):
        return [f"{pad}// {item.text}"]

    prefix = f"if {item.condition} : " if item.condition else ""
    elem_head = f"{item.node_id} := {item.element}" if item.node_id else item.element

    if item.inline and not item.handlers and not item.children:
        if item.properties:
            props = " ".join(_format_property(p) for p in item.properties)
            return [f"{pad}{prefix}{elem_head} {{ {props} }}"]
        return [f"{pad}{prefix}{elem_head} {{}}"]

    inner_pad = INDENT * (level + 1)
    lines = [f"{pad}{prefix}{elem_head} {{"]
    for prop in item.properties:
        lines.append(f"{inner_pad}{_format_property(prop)}")
    for handler in item.handlers:
        lines.append(f"{inner_pad}{_format_handler(handler)}")
    for child in item.children:
        lines.extend(_emit_item(child, level + 1))
    lines.append(f"{pad}}}")
    return lines


def emit_slint(doc: SlintDocument) -> str:
    output: list[str] = []
    unique_imports = sorted(set(doc.imports))
    if unique_imports:
        output.append(
            f'import {{ {", ".join(unique_imports)} }} from "std-widgets.slint";'
        )
        output.append("")

    for comp_src in doc.helper_components:
        output.append(comp_src.rstrip())
        output.append("")

    output.append(f"export component {doc.component_name} inherits Window {{")
    output.append(f'{INDENT}title: "{_escape_string(doc.title)}";')
    for prop in doc.properties:
        output.append(f"{INDENT}{_format_property(prop)}")
    for handler in doc.handlers:
        output.append(f"{INDENT}{_format_handler(handler)}")
    for cb in sorted(set(doc.callbacks)):
        output.append(f"{INDENT}{cb}")
    output.append("")
    for child in doc.children:
        output.extend(_emit_item(child, level=1))
    output.append("}")
    return "\n".join(output) + "\n"
