from __future__ import annotations

from pathlib import Path

from bs4 import BeautifulSoup, Tag

from .css import compute_styles, expand_shorthands, load_all_styles
from .ir import ConversionStrategy, Diagnostic, IRDocument, IRNode
from .registry import Registry, strategy_for_role


def _normalize_attributes(tag: Tag) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for key, val in tag.attrs.items():
        if val is None:
            continue
        if isinstance(val, (list, tuple)):
            attrs[key] = " ".join(str(item) for item in val)
        else:
            attrs[key] = str(val)
    return attrs


def _build_node(
    tag: Tag,
    rules: list[tuple[str, dict[str, str]]],
    registry: Registry,
) -> IRNode:
    spec = registry.get_element(tag.name)
    role = spec["role"] if spec else None
    strategy = strategy_for_role(role)

    defaults = expand_shorthands(spec.get("defaults", {})) if spec else {}
    styles = {**defaults, **compute_styles(tag, rules)}

    preserve_ws = bool(spec and spec.get("preserve_whitespace", False))
    raw_text = tag.get_text()
    text = raw_text if preserve_ws else " ".join(raw_text.split())

    children = [
        _build_node(child, rules, registry)
        for child in tag.children
        if isinstance(child, Tag)
    ]

    return IRNode(
        tag=tag.name,
        role=role,
        strategy=strategy,
        attributes=_normalize_attributes(tag),
        styles=styles,
        text=text,
        children=children,
    )


def parse_html(
    html: str,
    base_dir: Path | None = None,
    registry: Registry | None = None,
) -> IRDocument:
    reg = registry or Registry()
    soup = BeautifulSoup(html, "html.parser")

    css_warnings: list[str] = []
    rules = load_all_styles(soup, base_dir, warnings=css_warnings)
    diagnostics = [
        Diagnostic(level="warning", message=msg, tag=None) for msg in css_warnings
    ]

    title = " ".join(soup.title.get_text().split()) if soup.title else "App"

    if soup.body is not None:
        root = _build_node(soup.body, rules, reg)
    else:
        body_spec = reg.get_element("body") or {}
        body_defaults = expand_shorthands(body_spec.get("defaults", {}))
        root = IRNode(
            tag="body",
            role="container",
            strategy=ConversionStrategy.COMPOSITE,
            attributes={},
            styles=body_defaults,
            text="",
            children=[
                _build_node(child, rules, reg)
                for child in soup.children
                if isinstance(child, Tag)
            ],
        )

    return IRDocument(title=title, root=root, diagnostics=diagnostics)


def parse_file(
    html_path: str | Path,
    registry: Registry | None = None,
) -> IRDocument:
    path = Path(html_path).resolve()
    return parse_html(
        path.read_text(encoding="utf-8"),
        base_dir=path.parent,
        registry=registry,
    )
