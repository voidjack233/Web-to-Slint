from __future__ import annotations

from pathlib import Path

from bs4 import BeautifulSoup, Tag

from .css import (
    INHERITED_PROPERTIES,
    MediaRule,
    apply_box_sizing,
    compute_media_styles,
    compute_raw_styles,
    expand_shorthands,
    extract_root_vars,
    load_all_styles_with_media,
    normalize_length_values,
    parse_px,
    resolve_var_references,
)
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


def _resolve_node_styles(
    defaults: dict[str, str],
    raw_own: dict[str, str],
    inherited_styles: dict[str, str],
    custom_vars: dict[str, str],
    root_font_size: float,
    parent_font_size: float,
    diagnostics: list[Diagnostic],
    tag_name: str,
) -> tuple[dict[str, str], dict[str, str], float]:
    """Return (final_styles, next_inherited_styles, current_font_size_px)."""
    var_warnings: list[str] = []
    resolved_own = resolve_var_references(raw_own, custom_vars, warnings=var_warnings)
    for msg in var_warnings:
        diagnostics.append(Diagnostic(level="warning", message=msg, tag=tag_name))

    # Build authored inherited map with inherit/initial handling.
    merged_inherited: dict[str, str] = dict(inherited_styles)
    for prop, val in resolved_own.items():
        if prop in INHERITED_PROPERTIES:
            low = val.strip().lower()
            if low == "initial":
                merged_inherited.pop(prop, None)
            elif low == "inherit":
                continue
            else:
                merged_inherited[prop] = val

    # Apply defaults first, then inherited values for inherited props not overridden
    # directly by the element, then element's own authored styles.
    # For defaults, own declarations win; for inherited props, authored ancestor values
    # beat nothing and yield to element's own authored values.
    expanded_own = expand_shorthands(resolved_own)
    expanded_defaults = expand_shorthands(defaults)

    combined: dict[str, str] = dict(expanded_defaults)
    for prop, val in expanded_own.items():
        low = val.strip().lower()
        if low == "inherit":
            if prop in inherited_styles:
                combined[prop] = inherited_styles[prop]
            else:
                combined.pop(prop, None)
        elif low == "initial":
            if prop in expanded_defaults:
                combined[prop] = expanded_defaults[prop]
            else:
                combined.pop(prop, None)
        else:
            combined[prop] = val

    # Inherit properties not explicitly set on this element (and not defaulted by element).
    for prop, val in inherited_styles.items():
        if prop in INHERITED_PROPERTIES and prop not in expanded_own and prop not in expanded_defaults:
            combined[prop] = val

    # Compute current font size in px for em units.
    current_fs = parent_font_size
    if "font-size" in combined:
        parsed_fs = parse_px(
            combined["font-size"],
            root_font_size=root_font_size,
            ref_font_size=parent_font_size,
        )
        if parsed_fs is not None:
            current_fs = parsed_fs

    normalized = normalize_length_values(
        combined,
        root_font_size=root_font_size,
        current_font_size=current_fs,
        parent_font_size=parent_font_size,
    )
    final_styles = apply_box_sizing(normalized)

    # Propagate resolved inherited values (for relative lengths like font-size in em).
    next_inherited = dict(merged_inherited)
    for prop in INHERITED_PROPERTIES:
        if prop in next_inherited and prop in final_styles:
            next_inherited[prop] = final_styles[prop]

    return final_styles, next_inherited, current_fs


def _resolve_media_styles(
    raw_media: list[tuple[str, dict[str, str]]],
    base_vars: dict[str, str],
    root_font_size: float,
    current_font_size: float,
    parent_font_size: float,
    diagnostics: list[Diagnostic],
    tag_name: str,
) -> list[tuple[str, dict[str, str]]]:
    resolved_list: list[tuple[str, dict[str, str]]] = []
    for condition, decls in raw_media:
        cond_vars = dict(base_vars)
        for prop, val in decls.items():
            if prop.startswith("--"):
                cond_vars[prop] = val
        var_warnings: list[str] = []
        resolved = resolve_var_references(decls, cond_vars, warnings=var_warnings)
        for msg in var_warnings:
            diagnostics.append(Diagnostic(level="warning", message=msg, tag=tag_name))
        expanded = expand_shorthands(resolved)
        normalized = normalize_length_values(
            expanded,
            root_font_size=root_font_size,
            current_font_size=current_font_size,
            parent_font_size=parent_font_size,
        )
        if normalized:
            resolved_list.append((condition, normalized))
    return resolved_list


def _build_node(
    tag: Tag,
    rules: list[tuple[str, dict[str, str]]],
    media_rules: list[MediaRule],
    registry: Registry,
    inherited_styles: dict[str, str],
    inherited_vars: dict[str, str],
    root_font_size: float,
    parent_font_size: float,
    diagnostics: list[Diagnostic],
) -> IRNode:
    spec = registry.get_element(tag.name)
    role = spec["role"] if spec else None
    strategy = strategy_for_role(role)
    defaults = spec.get("defaults", {}) if spec else {}

    raw_own = compute_raw_styles(tag, rules)
    node_vars = dict(inherited_vars)
    for prop, val in raw_own.items():
        if prop.startswith("--"):
            node_vars[prop] = val

    styles, next_inherited, current_fs = _resolve_node_styles(
        defaults=defaults,
        raw_own=raw_own,
        inherited_styles=inherited_styles,
        custom_vars=node_vars,
        root_font_size=root_font_size,
        parent_font_size=parent_font_size,
        diagnostics=diagnostics,
        tag_name=tag.name,
    )

    raw_media = compute_media_styles(tag, media_rules)
    responsive_styles = _resolve_media_styles(
        raw_media=raw_media,
        base_vars=node_vars,
        root_font_size=root_font_size,
        current_font_size=current_fs,
        parent_font_size=parent_font_size,
        diagnostics=diagnostics,
        tag_name=tag.name,
    )

    preserve_ws = bool(spec and spec.get("preserve_whitespace", False))
    raw_text = tag.get_text()
    text = raw_text if preserve_ws else " ".join(raw_text.split())

    children = [
        _build_node(
            child,
            rules,
            media_rules,
            registry,
            next_inherited,
            node_vars,
            root_font_size,
            current_fs,
            diagnostics,
        )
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
        responsive_styles=responsive_styles,
    )


def parse_html(
    html: str,
    base_dir: Path | None = None,
    registry: Registry | None = None,
) -> IRDocument:
    reg = registry or Registry()
    soup = BeautifulSoup(html, "html.parser")

    css_warnings: list[str] = []
    rules, media_rules = load_all_styles_with_media(soup, base_dir, warnings=css_warnings)
    diagnostics = [
        Diagnostic(level="warning", message=msg, tag=None) for msg in css_warnings
    ]

    root_vars = extract_root_vars(rules)
    root_font_size = 16.0
    root_inherited: dict[str, str] = {}
    if soup.html is not None:
        html_raw = compute_raw_styles(soup.html, rules)
        for prop, val in html_raw.items():
            if prop.startswith("--"):
                root_vars[prop] = val
        html_resolved = resolve_var_references(html_raw, root_vars)
        if "font-size" in html_resolved:
            parsed_fs = parse_px(html_resolved["font-size"], 16.0, 16.0)
            if parsed_fs is not None:
                root_font_size = parsed_fs
        for prop in INHERITED_PROPERTIES:
            if prop in html_resolved:
                root_inherited[prop] = html_resolved[prop]

    title = " ".join(soup.title.get_text().split()) if soup.title else "App"

    if soup.body is not None:
        root = _build_node(
            soup.body,
            rules,
            media_rules,
            reg,
            root_inherited,
            root_vars,
            root_font_size,
            root_font_size,
            diagnostics,
        )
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
                _build_node(
                    child,
                    rules,
                    media_rules,
                    reg,
                    root_inherited,
                    root_vars,
                    root_font_size,
                    root_font_size,
                    diagnostics,
                )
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
