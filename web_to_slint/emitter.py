from __future__ import annotations

from .converter import (
    SlintComment,
    SlintComponent,
    SlintDocument,
    SlintHandler,
    SlintNode,
    SlintProperty,
    SlintPropertyDecl,
    SlintSlot,
    SlintStruct,
)
from .converter.ast import SlintFunction

INDENT = "    "


def _escape_string(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _format_property(prop: SlintProperty) -> str:
    if prop.kind == "two_way":
        return f"{prop.name} <=> {prop.value};"
    if prop.kind == "string":
        return f'{prop.name}: "{_escape_string(str(prop.value))}";'
    if prop.kind == "image":
        return f'{prop.name}: @image-url("{_escape_string(str(prop.value))}");'
    if prop.kind == "string_list":
        assert isinstance(prop.value, list)
        items = ", ".join(f'"{_escape_string(str(v))}"' for v in prop.value)
        return f"{prop.name}: [{items}];"
    return f"{prop.name}: {prop.value};"


def _format_property_decl(decl: SlintPropertyDecl) -> str:
    if decl.default_value is not None:
        return f"{decl.visibility} property <{decl.slint_type}> {decl.name}: {decl.default_value};"
    return f"{decl.visibility} property <{decl.slint_type}> {decl.name};"


def _format_handler(handler: SlintHandler, level: int = 1) -> list[str]:
    pad = INDENT * level
    if "\n" not in handler.body and not handler.body.lstrip().startswith("//"):
        return [f"{pad}{handler.name} => {{ {handler.body} }}"]
    inner_pad = INDENT * (level + 1)
    lines = [f"{pad}{handler.name} => {{"]
    for raw_line in handler.body.splitlines():
        lines.append(f"{inner_pad}{raw_line}" if raw_line else "")
    lines.append(f"{pad}}}")
    return lines


def _emit_struct(s: SlintStruct) -> list[str]:
    prefix = "export struct" if s.exported else "struct"
    lines = [f"{prefix} {s.name} {{"]
    for f in s.fields:
        lines.append(f"{INDENT}{f.name}: {f.slint_type},")
    lines.append("}")
    return lines


def _emit_item(item: SlintNode | SlintComment | SlintSlot, level: int) -> list[str]:
    pad = INDENT * level
    if isinstance(item, SlintComment):
        return [f"{pad}// {item.text}"]
    if isinstance(item, SlintSlot):
        return [f"{pad}@children"]

    prefixes: list[str] = []
    if item.for_loop is not None:
        item_name, idx_name, iter_expr = item.for_loop
        if idx_name is not None:
            prefixes.append(f"for {item_name}[{idx_name}] in {iter_expr} : ")
        else:
            prefixes.append(f"for {item_name} in {iter_expr} : ")
    if item.condition:
        prefixes.append(f"if {item.condition} : ")
    prefix = "".join(prefixes)
    elem_head = f"{item.node_id} := {item.element}" if item.node_id else item.element

    if item.inline and not item.handlers and not item.children and item.for_loop is None:
        if item.properties:
            props = " ".join(_format_property(p) for p in item.properties)
            return [f"{pad}{prefix}{elem_head} {{ {props} }}"]
        return [f"{pad}{prefix}{elem_head} {{}}"]

    inner_pad = INDENT * (level + 1)
    lines = [f"{pad}{prefix}{elem_head} {{"]
    for prop in item.properties:
        lines.append(f"{inner_pad}{_format_property(prop)}")
    for handler in item.handlers:
        lines.extend(_format_handler(handler, level + 1))
    for child in item.children:
        lines.extend(_emit_item(child, level + 1))
    lines.append(f"{pad}}}")
    return lines


def _emit_function(fn: SlintFunction) -> list[str]:
    params = ", ".join(f"{name}: {t}" for name, t in fn.params)
    lines = [f"{INDENT}pure function {fn.name}({params}) -> {fn.return_type} {{"]
    lines.extend(f"{INDENT * 2}{line}" for line in fn.body.splitlines())
    lines.append(f"{INDENT}}}")
    return lines


def _emit_component(comp: SlintComponent) -> list[str]:
    export_kw = "export " if comp.exported else ""
    inherit_clause = f" inherits {comp.inherits}" if comp.inherits else ""
    lines = [f"{export_kw}component {comp.name}{inherit_clause} {{"]
    for decl in comp.property_decls:
        lines.append(f"{INDENT}{_format_property_decl(decl)}")
    for cb in sorted(set(comp.callbacks)):
        lines.append(f"{INDENT}{cb}")
    for fn in comp.functions:
        lines.extend(_emit_function(fn))
    for prop in comp.properties:
        lines.append(f"{INDENT}{_format_property(prop)}")
    for handler in comp.handlers:
        lines.extend(_format_handler(handler, 1))
    if (comp.property_decls or comp.callbacks or comp.functions or comp.properties or comp.handlers) and comp.children:
        lines.append("")
    for child in comp.children:
        lines.extend(_emit_item(child, level=1))
    lines.append("}")
    return lines


def emit_slint(doc: SlintDocument) -> str:
    output: list[str] = []
    unique_imports = sorted(set(doc.imports))
    if unique_imports:
        output.append(
            f'import {{ {", ".join(unique_imports)} }} from "std-widgets.slint";'
        )
        output.append("")

    for struct_def in doc.structs:
        output.extend(_emit_struct(struct_def))
        output.append("")

    for comp_src in doc.helper_components:
        output.append(comp_src.rstrip())
        output.append("")

    for comp in doc.components:
        output.extend(_emit_component(comp))
        output.append("")

    output.append(f"export component {doc.component_name} inherits Window {{")
    output.append(f'{INDENT}title: "{_escape_string(doc.title)}";')
    for decl in doc.property_decls:
        output.append(f"{INDENT}{_format_property_decl(decl)}")
    for prop in doc.properties:
        output.append(f"{INDENT}{_format_property(prop)}")
    for handler in doc.handlers:
        output.extend(_format_handler(handler, 1))
    for cb in sorted(set(doc.callbacks)):
        output.append(f"{INDENT}{cb}")
    for fn in doc.functions:
        output.extend(_emit_function(fn))
    output.append("")
    for child in doc.children:
        output.extend(_emit_item(child, level=1))
    output.append("}")
    return "\n".join(output) + "\n"
