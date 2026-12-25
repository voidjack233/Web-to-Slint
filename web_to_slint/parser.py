from __future__ import annotations

from pathlib import Path

from bs4 import BeautifulSoup, Comment, NavigableString, Tag

from .css import (
    INHERITED_PROPERTIES,
    IRStyleNode,
    MediaRule,
    apply_box_sizing,
    build_ir_style_node,
    compute_media_styles,
    compute_raw_styles,
    compute_state_styles,
    expand_shorthands,
    extract_root_vars,
    load_all_styles_with_media,
    normalize_length_values,
    parse_css_with_media,
    parse_px,
    resolve_var_references,
)
from .ir import (
    ConversionStrategy,
    Diagnostic,
    IRConditionalNode,
    IRDocument,
    IRNode,
    IRRepeatNode,
)
from .registry import Registry, strategy_for_role

_SHORTHAND_LONGHANDS: dict[str, tuple[str, ...]] = {
    "padding": ("padding-top", "padding-right", "padding-bottom", "padding-left"),
    "border-radius": (
        "border-top-left-radius",
        "border-top-right-radius",
        "border-bottom-right-radius",
        "border-bottom-left-radius",
    ),
    "gap": ("row-gap", "column-gap"),
}

_MIXED_CONTENT_ROLES = frozenset({"container", "link", "list_item", "table_cell"})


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
    parent_styles: dict[str, str] | None = None,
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

    # Apply defaults first, then element's own authored styles, then inherited values.
    expanded_own = expand_shorthands(resolved_own)
    expanded_defaults = expand_shorthands(defaults)

    combined: dict[str, str] = dict(expanded_defaults)
    # Any authored shorthand (1-value or multi-value, e.g. padding: 0 or padding: 12px 0)
    # overrides both the default shorthand and all default longhands.
    for shorthand, longhands in _SHORTHAND_LONGHANDS.items():
        if shorthand in resolved_own:
            combined.pop(shorthand, None)
            for lh in longhands:
                combined.pop(lh, None)

    for prop, val in expanded_own.items():
        low = val.strip().lower()
        if low == "inherit":
            if prop in inherited_styles:
                combined[prop] = inherited_styles[prop]
            elif parent_styles and prop in parent_styles:
                combined[prop] = parent_styles[prop]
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

    # Drop synthetic default gap on unstyled lists (list-style: none) and collapsed tables
    # when the author did not explicitly declare gap/row-gap/column-gap.
    if (
        "gap" not in expanded_own
        and "row-gap" not in expanded_own
        and "column-gap" not in expanded_own
    ):
        list_style = (combined.get("list-style-type") or combined.get("list-style") or "").strip().lower()
        if (
            (tag_name in ("ul", "ol") and ("none" in list_style.split() or list_style == "none"))
            or (tag_name == "table" and combined.get("border-collapse", "").strip().lower() == "collapse")
        ):
            combined.pop("gap", None)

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
    base_styles: dict[str, str] | None = None,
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
        final_media = apply_box_sizing(normalized, base_styles=base_styles)
        if final_media:
            resolved_list.append((condition, final_media))
    return resolved_list


def _resolve_state_styles(
    raw_states: dict[str, dict[str, str]],
    base_vars: dict[str, str],
    root_font_size: float,
    current_font_size: float,
    parent_font_size: float,
    diagnostics: list[Diagnostic],
    tag_name: str,
) -> dict[str, dict[str, str]]:
    resolved_states: dict[str, dict[str, str]] = {}
    for state_key, decls in raw_states.items():
        var_warnings: list[str] = []
        resolved = resolve_var_references(decls, base_vars, warnings=var_warnings)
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
            resolved_states[state_key] = normalized
    return resolved_states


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
    parent_styles: dict[str, str] | None = None,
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
        parent_styles=parent_styles,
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
        base_styles=styles,
    )

    raw_states = compute_state_styles(tag, rules)
    state_styles = _resolve_state_styles(
        raw_states=raw_states,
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

    has_tag_children = any(isinstance(c, Tag) for c in tag.children)
    emit_text_children = role == "container" or (
        has_tag_children and (role in _MIXED_CONTENT_ROLES or role == "text")
    )

    children: list[IRNode] = []
    for child in tag.children:
        if isinstance(child, Tag):
            children.append(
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
                    parent_styles=styles,
                )
            )
        elif (
            emit_text_children
            and isinstance(child, NavigableString)
            and not isinstance(child, Comment)
        ):
            raw_chunk = str(child)
            chunk = raw_chunk if preserve_ws else " ".join(raw_chunk.split())
            if chunk:
                # Inherit text styling from the enclosing element for direct text nodes.
                text_node_styles = {
                    k: v
                    for k, v in styles.items()
                    if k in INHERITED_PROPERTIES or k == "text-transform"
                }
                children.append(
                    IRNode(
                        tag="#text",
                        role="text_node",
                        strategy=ConversionStrategy.DIRECT,
                        attributes={},
                        styles=text_node_styles,
                        text=chunk,
                        children=[],
                    )
                )

    return IRNode(
        tag=tag.name,
        role=role,
        strategy=strategy,
        attributes=_normalize_attributes(tag),
        styles=styles,
        text=text,
        children=children,
        responsive_styles=responsive_styles,
        state_styles=state_styles,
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
    html_window_constraints: dict[str, str] = {}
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
        html_norm = normalize_length_values(
            expand_shorthands(html_resolved),
            root_font_size=root_font_size,
            current_font_size=root_font_size,
            parent_font_size=root_font_size,
        )
        for prop in ("min-width", "min-height", "max-width", "max-height"):
            if prop in html_norm:
                html_window_constraints[prop] = html_norm[prop]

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

    for prop, val in html_window_constraints.items():
        root.styles.setdefault(prop, val)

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


def _style_ir_children(
    children: list,
    style_children_map: dict[int, IRStyleNode],
    rules: list[tuple[str, dict[str, str]]],
    media_rules: list[MediaRule],
    registry: Registry,
    inherited_styles: dict[str, str],
    inherited_vars: dict[str, str],
    root_font_size: float,
    parent_font_size: float,
    diagnostics: list[Diagnostic],
    parent_styles: dict[str, str] | None = None,
) -> None:
    for child in children:
        if isinstance(child, IRNode):
            if child.role == "text_node":
                continue
            s_node = style_children_map.get(id(child))
            if s_node is None:
                continue
            _style_ir_subtree(
                s_node,
                style_children_map,
                rules,
                media_rules,
                registry,
                inherited_styles,
                inherited_vars,
                root_font_size,
                parent_font_size,
                diagnostics,
                parent_styles=parent_styles,
            )
        elif isinstance(child, IRConditionalNode):
            _style_ir_children(
                child.then_children,
                style_children_map,
                rules,
                media_rules,
                registry,
                inherited_styles,
                inherited_vars,
                root_font_size,
                parent_font_size,
                diagnostics,
                parent_styles=parent_styles,
            )
            _style_ir_children(
                child.else_children,
                style_children_map,
                rules,
                media_rules,
                registry,
                inherited_styles,
                inherited_vars,
                root_font_size,
                parent_font_size,
                diagnostics,
                parent_styles=parent_styles,
            )
        elif isinstance(child, IRRepeatNode):
            _style_ir_children(
                [child.template],
                style_children_map,
                rules,
                media_rules,
                registry,
                inherited_styles,
                inherited_vars,
                root_font_size,
                parent_font_size,
                diagnostics,
                parent_styles=parent_styles,
            )


def _index_ir_style_tree(
    style_node: IRStyleNode, out: dict[int, IRStyleNode]
) -> None:
    out[id(style_node.node)] = style_node
    for child_s in style_node.child_elements:
        if isinstance(child_s, IRStyleNode):
            _index_ir_style_tree(child_s, out)


def _style_ir_subtree(
    style_node: IRStyleNode,
    style_children_map: dict[int, IRStyleNode],
    rules: list[tuple[str, dict[str, str]]],
    media_rules: list[MediaRule],
    registry: Registry,
    inherited_styles: dict[str, str],
    inherited_vars: dict[str, str],
    root_font_size: float,
    parent_font_size: float,
    diagnostics: list[Diagnostic],
    parent_styles: dict[str, str] | None = None,
) -> None:
    node = style_node.node
    spec = registry.get_element(node.tag)
    defaults = spec.get("defaults", {}) if spec else {}

    raw_own = compute_raw_styles(style_node, rules)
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
        tag_name=node.tag,
        parent_styles=parent_styles,
    )
    node.styles = styles

    raw_media = compute_media_styles(style_node, media_rules)
    node.responsive_styles = _resolve_media_styles(
        raw_media=raw_media,
        base_vars=node_vars,
        root_font_size=root_font_size,
        current_font_size=current_fs,
        parent_font_size=parent_font_size,
        diagnostics=diagnostics,
        tag_name=node.tag,
        base_styles=styles,
    )

    raw_states = compute_state_styles(style_node, rules)
    node.state_styles = _resolve_state_styles(
        raw_states=raw_states,
        base_vars=node_vars,
        root_font_size=root_font_size,
        current_font_size=current_fs,
        parent_font_size=parent_font_size,
        diagnostics=diagnostics,
        tag_name=node.tag,
    )

    if node.dynamic_classes:
        conditional: list[tuple] = []
        for cond_expr, extra_cls in node.dynamic_classes:
            if not extra_cls:
                continue
            alt_style_node = style_node.with_extra_classes(extra_cls)
            alt_raw = compute_raw_styles(alt_style_node, rules)
            alt_vars = dict(inherited_vars)
            for prop, val in alt_raw.items():
                if prop.startswith("--"):
                    alt_vars[prop] = val
            alt_styles, _, _ = _resolve_node_styles(
                defaults=defaults,
                raw_own=alt_raw,
                inherited_styles=inherited_styles,
                custom_vars=alt_vars,
                root_font_size=root_font_size,
                parent_font_size=parent_font_size,
                diagnostics=diagnostics,
                tag_name=node.tag,
                parent_styles=parent_styles,
            )
            diff = {k: v for k, v in alt_styles.items() if styles.get(k) != v}
            if diff:
                conditional.append((cond_expr, diff))
        node.conditional_styles = conditional

    _style_ir_children(
        node.children,
        style_children_map,
        rules,
        media_rules,
        registry,
        next_inherited,
        node_vars,
        root_font_size,
        current_fs,
        diagnostics,
        parent_styles=styles,
    )


def apply_css_to_ir(
    ir_doc: IRDocument,
    css_text: str,
    registry: Registry | None = None,
) -> IRDocument:
    """Resolve CSS rules onto an IRDocument (and its components) using IRStyleNode."""
    reg = registry or Registry()
    rules, media_rules = parse_css_with_media(css_text)
    root_vars = extract_root_vars(rules)
    root_font_size = 16.0
    if "font-size" in root_vars:
        parsed_fs = parse_px(root_vars["font-size"], 16.0, 16.0)
        if parsed_fs is not None:
            root_font_size = parsed_fs

    roots: list[IRNode] = [ir_doc.root]
    roots.extend(comp.root for comp in ir_doc.components)

    for root_node in roots:
        style_root = build_ir_style_node(root_node)
        style_map: dict[int, IRStyleNode] = {}
        _index_ir_style_tree(style_root, style_map)
        _style_ir_subtree(
            style_root,
            style_map,
            rules,
            media_rules,
            reg,
            inherited_styles={},
            inherited_vars=dict(root_vars),
            root_font_size=root_font_size,
            parent_font_size=root_font_size,
            diagnostics=ir_doc.diagnostics,
        )
    return ir_doc
