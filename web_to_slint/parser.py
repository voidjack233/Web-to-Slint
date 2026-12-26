from __future__ import annotations

from pathlib import Path

from bs4 import BeautifulSoup, Comment, NavigableString, Tag

from .css import (
    CSSPropertyDef,
    CascadeRank,
    INHERITED_PROPERTIES,
    IRStyleNode,
    MediaRule,
    _expand_single_declaration,
    apply_box_sizing,
    build_ir_style_node,
    collapse_uniform_shorthands,
    compute_media_styles,
    compute_ranked_entries,
    compute_ranked_media_entries,
    compute_ranked_media_state_entries,
    compute_ranked_state_entries,
    compute_raw_styles,
    compute_state_styles,
    expand_shorthands,
    extract_root_vars,
    load_all_styles_with_media,
    normalize_length_values,
    parse_css_with_media,
    parse_px,
    resolve_and_expand_ranked,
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
from .css.color import is_transparent_color, normalize_css_colors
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


def _protected_style_keys(
    responsive_styles: list[tuple[str, dict[str, str]]],
    state_styles: dict[str, dict[str, str]],
    responsive_state_styles: list[tuple[str, str, dict[str, str]]],
    conditional_styles: list[tuple] | None = None,
    dynamic_styles: dict | None = None,
) -> set[str]:
    prot: set[str] = set()
    for _, rs in responsive_styles:
        prot.update(rs.keys())
    for sd in state_styles.values():
        prot.update(sd.keys())
    for _, _, rsd in responsive_state_styles:
        prot.update(rsd.keys())
    if conditional_styles:
        for _, cs in conditional_styles:
            prot.update(cs.keys())
    if dynamic_styles:
        prot.update(dynamic_styles.keys())
    return prot


def _resolve_node_styles_ranked(
    defaults: dict[str, str],
    entries: list[tuple[CascadeRank, int, str, str]],
    inherited_styles: dict[str, str],
    inherited_vars: dict[str, str],
    root_font_size: float,
    parent_font_size: float,
    diagnostics: list[Diagnostic],
    tag_name: str,
    parent_styles: dict[str, str] | None = None,
) -> tuple[dict[str, str], dict[str, str], float, dict[str, CascadeRank], dict[str, str]]:
    """Resolve var(), expand shorthands in cascade order, merge defaults & inheritance.

    Returns (final_styles, next_inherited_styles, current_font_size_px, base_ranks, node_vars).
    """
    var_warnings: list[str] = []
    own_ranked, node_vars = resolve_and_expand_ranked(
        entries, inherited_vars, warnings=var_warnings
    )
    for msg in var_warnings:
        diagnostics.append(Diagnostic(level="warning", message=msg, tag=tag_name))

    expanded_own = {k: v for k, (_, v) in own_ranked.items()}
    base_ranks: dict[str, CascadeRank] = {k: r for k, (r, _) in own_ranked.items()}

    # Build authored inherited map with inherit/initial handling.
    merged_inherited: dict[str, str] = dict(inherited_styles)
    for prop, val in expanded_own.items():
        if prop in INHERITED_PROPERTIES:
            low = val.strip().lower()
            if low == "initial":
                merged_inherited.pop(prop, None)
            elif low == "inherit":
                continue
            else:
                merged_inherited[prop] = val

    # Expand defaults using the exact same single-declaration expander.
    expanded_defaults: dict[str, str] = {}
    for dp, dv in defaults.items():
        d_exp, d_clr = _expand_single_declaration(dp, dv)
        for ck in d_clr:
            expanded_defaults.pop(ck, None)
        expanded_defaults.update(d_exp)

    combined: dict[str, str] = dict(expanded_defaults)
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
            combined.pop("row-gap", None)
            combined.pop("column-gap", None)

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
    parent_color = (parent_styles or {}).get("color") or inherited_styles.get("color")
    final_styles = normalize_css_colors(final_styles, current_color=parent_color)

    # Fallback for background-clip: text + color: transparent so headlines remain visible.
    clip_val = (
        final_styles.get("background-clip")
        or final_styles.get("-webkit-background-clip")
        or ""
    ).strip().lower()
    if clip_val == "text" and "color" in final_styles and is_transparent_color(final_styles["color"]):
        bg_val = final_styles.get("background", "")
        stop_color: str | None = None
        if bg_val.startswith("@linear-gradient(") or bg_val.startswith("@radial-gradient("):
            inner = bg_val[bg_val.index("(") + 1 : -1]
            parts = [p.strip() for p in inner.split(",")]
            for part in parts[1:]:
                tok = part.split()[0].strip() if part.split() else ""
                if tok and not is_transparent_color(tok):
                    stop_color = tok
                    break
        if stop_color:
            final_styles["color"] = stop_color
            final_styles.pop("background", None)
            final_styles.pop("background-image", None)
            diagnostics.append(
                Diagnostic(
                    level="info",
                    message=(
                        f"background-clip: text with transparent color on <{tag_name}> "
                        f"approximated using solid gradient stop {stop_color}"
                    ),
                    tag=tag_name,
                )
            )
        else:
            final_styles.pop("color", None)
            diagnostics.append(
                Diagnostic(
                    level="info",
                    message=(
                        f"background-clip: text with transparent color on <{tag_name}> "
                        "dropped transparent color to keep text visible"
                    ),
                    tag=tag_name,
                )
            )

    # Propagate resolved inherited values (for relative lengths like font-size in em).
    next_inherited = dict(merged_inherited)
    for prop in INHERITED_PROPERTIES:
        if prop in next_inherited and prop in final_styles:
            next_inherited[prop] = final_styles[prop]

    return final_styles, next_inherited, current_fs, base_ranks, node_vars


def _resolve_media_styles_ranked(
    media_entries: list[tuple[str, CascadeRank, int, str, str]],
    base_vars: dict[str, str],
    base_ranks: dict[str, CascadeRank],
    root_font_size: float,
    current_font_size: float,
    parent_font_size: float,
    diagnostics: list[Diagnostic],
    tag_name: str,
    base_styles: dict[str, str] | None = None,
    state_ranks: dict[str, dict[str, CascadeRank]] | None = None,
    state_guards: dict[tuple[str, str], list] | None = None,
) -> list[tuple[str, dict[str, str]]]:
    """Resolve @media entries with shorthand-aware cascade, base-rank gating & overlap sorting."""
    if not media_entries:
        return []
    cond_order: list[str] = []
    by_cond: dict[str, list[tuple[CascadeRank, int, str, str]]] = {}
    for cond, rank, sub_idx, prop, val in media_entries:
        if cond not in by_cond:
            cond_order.append(cond)
            by_cond[cond] = []
        by_cond[cond].append((rank, sub_idx, prop, val))

    # Flatten surviving (rank, cond_idx, cond, prop, val) across all conditions so
    # overlapping @media conditions are emitted in ascending Cascade Level 5 rank order.
    surviving: list[tuple[CascadeRank, int, str, str, str]] = []
    for cond_idx, cond in enumerate(cond_order):
        var_warnings: list[str] = []
        ranked_m, _ = resolve_and_expand_ranked(
            by_cond[cond], base_vars, warnings=var_warnings
        )
        for msg in var_warnings:
            diagnostics.append(Diagnostic(level="warning", message=msg, tag=tag_name))
        if not ranked_m:
            continue
        raw_vals = {k: v for k, (_, v) in ranked_m.items()}
        normalized = normalize_length_values(
            raw_vals,
            root_font_size=root_font_size,
            current_font_size=current_font_size,
            parent_font_size=parent_font_size,
        )
        final_media = apply_box_sizing(normalized, base_styles=base_styles)
        final_media = normalize_css_colors(
            final_media,
            current_color=(base_styles or {}).get("color"),
        )
        for prop, val in final_media.items():
            m_rank = ranked_m[prop][0] if prop in ranked_m else None
            b_rank = base_ranks.get(prop)
            if m_rank is not None and b_rank is not None and m_rank[:5] < b_rank[:5]:
                continue
            if m_rank is not None and state_ranks and state_guards is not None:
                for sk in ("hover", "focus", "group-hover"):
                    sr = state_ranks.get(sk, {}).get(prop)
                    if sr is not None and m_rank[:5] > sr[:5]:
                        guards = state_guards.setdefault((sk, prop), [])
                        if cond not in guards:
                            guards.append(cond)
            sort_rank = m_rank if m_rank is not None else (0, 0, 1, 0, (0, 0, 0), 0)
            surviving.append((sort_rank, cond_idx, cond, prop, val))

    surviving.sort(key=lambda item: (item[0], item[1]))
    resolved_list: list[tuple[str, dict[str, str]]] = []
    for _, _, cond, prop, val in surviving:
        if resolved_list and resolved_list[-1][0] == cond:
            resolved_list[-1][1][prop] = val
        else:
            resolved_list.append((cond, {prop: val}))
    return resolved_list


def _resolve_state_styles_ranked_with_ranks(
    state_entries: dict[str, list[tuple[CascadeRank, int, str, str]]],
    base_vars: dict[str, str],
    base_ranks: dict[str, CascadeRank],
    root_font_size: float,
    current_font_size: float,
    parent_font_size: float,
    diagnostics: list[Diagnostic],
    tag_name: str,
    base_styles: dict[str, str] | None = None,
) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, CascadeRank]]]:
    """Resolve interactive state styles merging state-local --* vars before var() substitution."""
    resolved_states: dict[str, dict[str, str]] = {}
    state_ranks: dict[str, dict[str, CascadeRank]] = {}
    for state_key, entries in state_entries.items():
        var_warnings: list[str] = []
        ranked_s, _ = resolve_and_expand_ranked(
            entries, base_vars, warnings=var_warnings
        )
        for msg in var_warnings:
            diagnostics.append(Diagnostic(level="warning", message=msg, tag=tag_name))
        if not ranked_s:
            continue
        is_interactive = state_key in ("hover", "focus", "group-hover")
        filtered_vals: dict[str, str] = {}
        sr_map: dict[str, CascadeRank] = {}
        for prop, (s_rank, val) in ranked_s.items():
            if is_interactive:
                b_rank = base_ranks.get(prop)
                if b_rank is not None and s_rank < b_rank:
                    continue
            filtered_vals[prop] = val
            sr_map[prop] = s_rank
        if not filtered_vals:
            continue
        normalized = normalize_length_values(
            filtered_vals,
            root_font_size=root_font_size,
            current_font_size=current_font_size,
            parent_font_size=parent_font_size,
        )
        if normalized:
            normalized = normalize_css_colors(
                normalized, current_color=(base_styles or {}).get("color")
            )
            normalized = collapse_uniform_shorthands(normalized)
            resolved_states[state_key] = normalized
            state_ranks[state_key] = sr_map
    return resolved_states, state_ranks


def _resolve_state_styles_ranked(
    state_entries: dict[str, list[tuple[CascadeRank, int, str, str]]],
    base_vars: dict[str, str],
    base_ranks: dict[str, CascadeRank],
    root_font_size: float,
    current_font_size: float,
    parent_font_size: float,
    diagnostics: list[Diagnostic],
    tag_name: str,
    base_styles: dict[str, str] | None = None,
) -> dict[str, dict[str, str]]:
    resolved, _ = _resolve_state_styles_ranked_with_ranks(
        state_entries,
        base_vars,
        base_ranks,
        root_font_size,
        current_font_size,
        parent_font_size,
        diagnostics,
        tag_name,
        base_styles=base_styles,
    )
    return resolved


def _resolve_media_state_styles_ranked(
    media_state_entries: list[tuple[str, str, CascadeRank, int, str, str]],
    base_vars: dict[str, str],
    base_ranks: dict[str, CascadeRank],
    root_font_size: float,
    current_font_size: float,
    parent_font_size: float,
    diagnostics: list[Diagnostic],
    tag_name: str,
    base_styles: dict[str, str] | None = None,
) -> list[tuple[str, str, dict[str, str]]]:
    if not media_state_entries:
        return []
    grouped: dict[tuple[str, str], list[tuple[CascadeRank, int, str, str]]] = {}
    order: list[tuple[str, str]] = []
    for cond, state_key, rank, sub_idx, prop, val in media_state_entries:
        key = (cond, state_key)
        if key not in grouped:
            order.append(key)
            grouped[key] = []
        grouped[key].append((rank, sub_idx, prop, val))
    out: list[tuple[str, str, dict[str, str]]] = []
    for cond, state_key in order:
        resolved = _resolve_state_styles_ranked(
            {state_key: grouped[(cond, state_key)]},
            base_vars=base_vars,
            base_ranks=base_ranks,
            root_font_size=root_font_size,
            current_font_size=current_font_size,
            parent_font_size=parent_font_size,
            diagnostics=diagnostics,
            tag_name=tag_name,
            base_styles=base_styles,
        )
        if state_key in resolved:
            out.append((cond, state_key, resolved[state_key]))
    return out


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
    parent_color = (parent_styles or {}).get("color") or inherited_styles.get("color")
    final_styles = normalize_css_colors(final_styles, current_color=parent_color)

    # Fallback for background-clip: text + color: transparent so headlines remain visible.
    clip_val = (
        final_styles.get("background-clip")
        or final_styles.get("-webkit-background-clip")
        or ""
    ).strip().lower()
    if clip_val == "text" and "color" in final_styles and is_transparent_color(final_styles["color"]):
        bg_val = final_styles.get("background", "")
        stop_color: str | None = None
        if bg_val.startswith("@linear-gradient(") or bg_val.startswith("@radial-gradient("):
            inner = bg_val[bg_val.index("(") + 1 : -1]
            parts = [p.strip() for p in inner.split(",")]
            for part in parts[1:]:
                tok = part.split()[0].strip() if part.split() else ""
                if tok and not is_transparent_color(tok):
                    stop_color = tok
                    break
        if stop_color:
            final_styles["color"] = stop_color
            final_styles.pop("background", None)
            final_styles.pop("background-image", None)
            diagnostics.append(
                Diagnostic(
                    level="info",
                    message=(
                        f"background-clip: text with transparent color on <{tag_name}> "
                        f"approximated using solid gradient stop {stop_color}"
                    ),
                    tag=tag_name,
                )
            )
        else:
            final_styles.pop("color", None)
            diagnostics.append(
                Diagnostic(
                    level="info",
                    message=(
                        f"background-clip: text with transparent color on <{tag_name}> "
                        "dropped transparent color to keep text visible"
                    ),
                    tag=tag_name,
                )
            )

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
        final_media = normalize_css_colors(
            final_media,
            current_color=(base_styles or {}).get("color"),
        )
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
            normalized = normalize_css_colors(normalized)
            resolved_states[state_key] = normalized
    return resolved_states


def _seed_property_vars(
    base_vars: dict[str, str],
    property_defs: dict[str, CSSPropertyDef] | None,
) -> dict[str, str]:
    if not property_defs:
        return base_vars
    out = dict(base_vars)
    for name, pdef in property_defs.items():
        if pdef.initial_value is not None and pdef.initial_value.strip().lower() != "initial":
            out.setdefault(name, pdef.initial_value)
    return out


def _child_vars_for_property_defs(
    node_vars: dict[str, str],
    property_defs: dict[str, CSSPropertyDef] | None,
) -> dict[str, str]:
    if not property_defs:
        return node_vars
    child_vars = dict(node_vars)
    for name, pdef in property_defs.items():
        if not pdef.inherits:
            if pdef.initial_value is not None and pdef.initial_value.strip().lower() != "initial":
                child_vars[name] = pdef.initial_value
            else:
                child_vars.pop(name, None)
    return child_vars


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
    property_defs: dict[str, CSSPropertyDef] | None = None,
) -> IRNode:
    spec = registry.get_element(tag.name)
    role = spec["role"] if spec else None
    strategy = strategy_for_role(role)
    defaults = spec.get("defaults", {}) if spec else {}

    raw_entries = compute_ranked_entries(tag, rules)
    styles, next_inherited, current_fs, base_ranks, node_vars = _resolve_node_styles_ranked(
        defaults=defaults,
        entries=raw_entries,
        inherited_styles=inherited_styles,
        inherited_vars=inherited_vars,
        root_font_size=root_font_size,
        parent_font_size=parent_font_size,
        diagnostics=diagnostics,
        tag_name=tag.name,
        parent_styles=parent_styles,
    )

    state_entries = compute_ranked_state_entries(tag, rules)
    state_styles, state_ranks = _resolve_state_styles_ranked_with_ranks(
        state_entries=state_entries,
        base_vars=node_vars,
        base_ranks=base_ranks,
        root_font_size=root_font_size,
        current_font_size=current_fs,
        parent_font_size=parent_font_size,
        diagnostics=diagnostics,
        tag_name=tag.name,
        base_styles=styles,
    )

    state_guards: dict[tuple[str, str], list] = {}
    media_entries = compute_ranked_media_entries(tag, media_rules)
    responsive_styles = _resolve_media_styles_ranked(
        media_entries=media_entries,
        base_vars=node_vars,
        base_ranks=base_ranks,
        root_font_size=root_font_size,
        current_font_size=current_fs,
        parent_font_size=parent_font_size,
        diagnostics=diagnostics,
        tag_name=tag.name,
        base_styles=styles,
        state_ranks=state_ranks,
        state_guards=state_guards,
    )

    media_state_entries = compute_ranked_media_state_entries(tag, media_rules)
    responsive_state_styles = _resolve_media_state_styles_ranked(
        media_state_entries=media_state_entries,
        base_vars=node_vars,
        base_ranks=base_ranks,
        root_font_size=root_font_size,
        current_font_size=current_fs,
        parent_font_size=parent_font_size,
        diagnostics=diagnostics,
        tag_name=tag.name,
        base_styles=styles,
    )

    prot = _protected_style_keys(responsive_styles, state_styles, responsive_state_styles)
    styles = collapse_uniform_shorthands(styles, protected_keys=prot)

    preserve_ws = bool(spec and spec.get("preserve_whitespace", False))
    raw_text = tag.get_text()
    text = raw_text if preserve_ws else " ".join(raw_text.split())

    has_tag_children = any(isinstance(c, Tag) for c in tag.children)
    emit_text_children = role == "container" or (
        has_tag_children and (role in _MIXED_CONTENT_ROLES or role == "text")
    )

    child_vars = _child_vars_for_property_defs(node_vars, property_defs)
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
                    child_vars,
                    root_font_size,
                    current_fs,
                    diagnostics,
                    parent_styles=styles,
                    property_defs=property_defs,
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
                text_node_resp = [
                    (
                        cond,
                        {
                            k: v
                            for k, v in rstyles.items()
                            if k in INHERITED_PROPERTIES or k == "text-transform"
                        },
                    )
                    for cond, rstyles in responsive_styles
                    if any(k in INHERITED_PROPERTIES or k == "text-transform" for k in rstyles)
                ]
                children.append(
                    IRNode(
                        tag="#text",
                        role="text_node",
                        strategy=ConversionStrategy.DIRECT,
                        attributes={},
                        styles=text_node_styles,
                        text=chunk,
                        children=[],
                        responsive_styles=text_node_resp,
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
        responsive_state_styles=responsive_state_styles,
        state_guards=state_guards,
    )


def parse_html(
    html: str,
    base_dir: Path | None = None,
    registry: Registry | None = None,
    *,
    assume_hover: bool = True,
    extra_css_texts: list[str] | None = None,
) -> IRDocument:
    reg = registry or Registry()
    soup = BeautifulSoup(html, "html.parser")

    css_warnings: list[str] = []
    css_infos: list[str] = []
    property_defs: dict[str, CSSPropertyDef] = {}
    rules, media_rules = load_all_styles_with_media(
        soup,
        base_dir,
        warnings=css_warnings,
        assume_hover=assume_hover,
        info_messages=css_infos,
        property_defs=property_defs,
        extra_css_texts=extra_css_texts,
    )
    diagnostics = [
        Diagnostic(level="warning", message=msg, tag=None) for msg in css_warnings
    ]
    diagnostics.extend(
        Diagnostic(level="info", message=msg, tag=None) for msg in css_infos
    )

    root_vars = _seed_property_vars(extract_root_vars(rules), property_defs)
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
            property_defs=property_defs,
        )
    else:
        body_spec = reg.get_element("body") or {}
        body_defaults = body_spec.get("defaults", {})
        synthetic_body = Tag(name="body")
        body_raw = compute_raw_styles(synthetic_body, rules)
        body_styles, body_inherited, body_fs = _resolve_node_styles(
            defaults=body_defaults,
            raw_own=body_raw,
            inherited_styles=root_inherited,
            custom_vars=root_vars,
            root_font_size=root_font_size,
            parent_font_size=root_font_size,
            diagnostics=diagnostics,
            tag_name="body",
        )
        root = IRNode(
            tag="body",
            role="container",
            strategy=ConversionStrategy.COMPOSITE,
            attributes={},
            styles=body_styles,
            text="",
            children=[
                _build_node(
                    child,
                    rules,
                    media_rules,
                    reg,
                    body_inherited,
                    root_vars,
                    root_font_size,
                    body_fs,
                    diagnostics,
                    parent_styles=body_styles,
                    property_defs=property_defs,
                )
                for child in soup.children
                if isinstance(child, Tag)
            ],
        )

    for prop, val in html_window_constraints.items():
        root.styles.setdefault(prop, val)

    return IRDocument(
        title=title,
        root=root,
        diagnostics=diagnostics,
        web_root=base_dir.resolve() if base_dir is not None else None,
    )


def parse_file(
    html_path: str | Path,
    registry: Registry | None = None,
    *,
    assume_hover: bool = True,
    extra_css_texts: list[str] | None = None,
) -> IRDocument:
    path = Path(html_path).resolve()
    return parse_html(
        path.read_text(encoding="utf-8"),
        base_dir=path.parent,
        registry=registry,
        assume_hover=assume_hover,
        extra_css_texts=extra_css_texts,
    )


def _sync_text_node_inheritance(
    child: IRNode,
    parent_styles: dict[str, str] | None,
    inherited_styles: dict[str, str],
    parent_responsive: list[tuple[str, dict[str, str]]] | None,
) -> None:
    """Propagate inherited CSS properties (and responsive overrides) onto a #text leaf."""
    merged: dict[str, str] = {}
    if inherited_styles:
        for k, v in inherited_styles.items():
            if k in INHERITED_PROPERTIES or k == "text-transform":
                merged[k] = v
    if parent_styles:
        for k, v in parent_styles.items():
            if k in INHERITED_PROPERTIES or k == "text-transform":
                merged[k] = v
    child.styles = merged
    resp_out: list[tuple[str, dict[str, str]]] = []
    if parent_responsive:
        for cond, rstyles in parent_responsive:
            r_inh = {
                k: v
                for k, v in rstyles.items()
                if k in INHERITED_PROPERTIES or k == "text-transform"
            }
            if r_inh:
                resp_out.append((cond, r_inh))
    child.responsive_styles = resp_out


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
    property_defs: dict[str, CSSPropertyDef] | None = None,
    parent_responsive: list[tuple[str, dict[str, str]]] | None = None,
) -> None:
    for child in children:
        if isinstance(child, IRNode):
            if child.role == "text_node":
                _sync_text_node_inheritance(
                    child, parent_styles, inherited_styles, parent_responsive
                )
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
                property_defs=property_defs,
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
                property_defs=property_defs,
                parent_responsive=parent_responsive,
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
                property_defs=property_defs,
                parent_responsive=parent_responsive,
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
                property_defs=property_defs,
                parent_responsive=parent_responsive,
            )
        elif hasattr(child, "children") and child.__class__.__name__ == "IRComponentInstance":
            _style_ir_children(
                child.children,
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
                property_defs=property_defs,
                parent_responsive=parent_responsive,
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
    property_defs: dict[str, CSSPropertyDef] | None = None,
) -> None:
    node = style_node.node
    spec = registry.get_element(node.tag)
    defaults = spec.get("defaults", {}) if spec else {}

    raw_entries = compute_ranked_entries(style_node, rules)
    styles, next_inherited, current_fs, base_ranks, node_vars = _resolve_node_styles_ranked(
        defaults=defaults,
        entries=raw_entries,
        inherited_styles=inherited_styles,
        inherited_vars=inherited_vars,
        root_font_size=root_font_size,
        parent_font_size=parent_font_size,
        diagnostics=diagnostics,
        tag_name=node.tag,
        parent_styles=parent_styles,
    )

    state_entries = compute_ranked_state_entries(style_node, rules)
    node.state_styles, state_ranks = _resolve_state_styles_ranked_with_ranks(
        state_entries=state_entries,
        base_vars=node_vars,
        base_ranks=base_ranks,
        root_font_size=root_font_size,
        current_font_size=current_fs,
        parent_font_size=parent_font_size,
        diagnostics=diagnostics,
        tag_name=node.tag,
        base_styles=styles,
    )

    state_guards: dict[tuple[str, str], list] = {}
    media_entries = compute_ranked_media_entries(style_node, media_rules)
    node.responsive_styles = _resolve_media_styles_ranked(
        media_entries=media_entries,
        base_vars=node_vars,
        base_ranks=base_ranks,
        root_font_size=root_font_size,
        current_font_size=current_fs,
        parent_font_size=parent_font_size,
        diagnostics=diagnostics,
        tag_name=node.tag,
        base_styles=styles,
        state_ranks=state_ranks,
        state_guards=state_guards,
    )

    media_state_entries = compute_ranked_media_state_entries(style_node, media_rules)
    node.responsive_state_styles = _resolve_media_state_styles_ranked(
        media_state_entries=media_state_entries,
        base_vars=node_vars,
        base_ranks=base_ranks,
        root_font_size=root_font_size,
        current_font_size=current_fs,
        parent_font_size=parent_font_size,
        diagnostics=diagnostics,
        tag_name=node.tag,
        base_styles=styles,
    )

    if node.dynamic_classes:
        conditional: list[tuple] = []
        for cond_expr, extra_cls in node.dynamic_classes:
            if not extra_cls:
                continue
            alt_style_node = style_node.with_extra_classes(extra_cls)
            alt_entries = compute_ranked_entries(alt_style_node, rules)
            alt_styles, _, _, alt_ranks, _ = _resolve_node_styles_ranked(
                defaults=defaults,
                entries=alt_entries,
                inherited_styles=inherited_styles,
                inherited_vars=inherited_vars,
                root_font_size=root_font_size,
                parent_font_size=parent_font_size,
                diagnostics=diagnostics,
                tag_name=node.tag,
                parent_styles=parent_styles,
            )
            diff = {k: v for k, v in alt_styles.items() if styles.get(k) != v}
            if diff:
                conditional.append((cond_expr, diff))
                for prop_k in diff:
                    alt_r = alt_ranks.get(prop_k)
                    h_r = state_ranks.get("hover", {}).get(prop_k)
                    if alt_r is not None and h_r is not None and alt_r > h_r:
                        guards = state_guards.setdefault(("hover", prop_k), [])
                        if cond_expr not in guards:
                            guards.append(cond_expr)
        node.conditional_styles = conditional
    node.state_guards = state_guards

    prot = _protected_style_keys(
        node.responsive_styles,
        node.state_styles,
        node.responsive_state_styles,
        node.conditional_styles,
        node.dynamic_styles,
    )
    node.styles = collapse_uniform_shorthands(styles, protected_keys=prot)

    child_vars = _child_vars_for_property_defs(node_vars, property_defs)
    _style_ir_children(
        node.children,
        style_children_map,
        rules,
        media_rules,
        registry,
        next_inherited,
        child_vars,
        root_font_size,
        current_fs,
        diagnostics,
        parent_styles=styles,
        property_defs=property_defs,
        parent_responsive=node.responsive_styles,
    )


def _build_and_expr(terms: list) -> object:
    from .ir import IRBinaryExpr

    expr = terms[0]
    for term in terms[1:]:
        expr = IRBinaryExpr("&&", expr, term)
    return expr


def resolve_dynamic_classes_on_ir(
    ir_doc: IRDocument,
    soup: BeautifulSoup | None = None,
    base_dir: Path | None = None,
    registry: Registry | None = None,
    extra_css_text: str | None = None,
    *,
    assume_hover: bool = True,
) -> IRDocument:
    """Re-resolve IRNode styles and conditional_styles with exact CSS cascade for dynamic_classes."""
    reg = registry or Registry()
    rules: list[tuple[str, dict[str, str]]] = []
    media_rules: list[MediaRule] = []
    property_defs: dict[str, CSSPropertyDef] = {}
    if soup is not None:
        r, m = load_all_styles_with_media(
            soup,
            base_dir,
            warnings=[],
            assume_hover=assume_hover,
            property_defs=property_defs,
        )
        rules.extend(r)
        media_rules.extend(m)
    if extra_css_text:
        r, m = parse_css_with_media(
            extra_css_text,
            assume_hover=assume_hover,
            property_defs=property_defs,
        )
        rules.extend(r)
        media_rules.extend(m)

    if not rules:
        return ir_doc

    from .ir import IRUnaryExpr

    root_vars = _seed_property_vars(extract_root_vars(rules), property_defs)
    root_font_size = 16.0
    if "font-size" in root_vars:
        parsed_fs = parse_px(root_vars["font-size"], 16.0, 16.0)
        if parsed_fs is not None:
            root_font_size = parsed_fs

    style_root = build_ir_style_node(ir_doc.root)
    style_map: dict[int, IRStyleNode] = {}
    _index_ir_style_tree(style_root, style_map)

    def _clone_with_ancestor_override(
        target_s: IRStyleNode,
        ancestor_node: IRNode,
        added: tuple[str, ...],
        removed: tuple[str, ...],
    ) -> IRStyleNode:
        """Clone ancestor chain of target_s so descendant selectors see ancestor class overrides."""
        chain: list[IRStyleNode] = []
        cur: IRStyleNode | None = target_s
        while cur is not None:
            chain.append(cur)
            cur = cur.parent_element if isinstance(cur.parent_element, IRStyleNode) else None
        chain.reverse()
        prev_clone: IRStyleNode | None = None
        for orig in chain:
            if orig.node is ancestor_node:
                c = orig.with_class_overrides(added=added, removed=removed)
            else:
                c = orig.with_class_overrides(added=(), removed=())
            c._parent = prev_clone
            prev_clone = c
        assert prev_clone is not None
        return prev_clone

    def _walk(
        s_node: IRStyleNode,
        inherited_styles: dict[str, str],
        inherited_vars: dict[str, str],
        parent_fs: float,
        parent_styles: dict[str, str] | None,
        ancestor_toggles: list[tuple[IRNode, object, list[str]]] | None = None,
    ) -> None:
        node = s_node.node
        spec = reg.get_element(node.tag)
        defaults = spec.get("defaults", {}) if spec else {}
        anc_toggles = ancestor_toggles or []

        # Compute base vars/font size with existing styles first.
        cur_entries = compute_ranked_entries(s_node, rules)
        cur_styles, next_inherited, current_fs, _, node_vars = _resolve_node_styles_ranked(
            defaults=defaults,
            entries=cur_entries,
            inherited_styles=inherited_styles,
            inherited_vars=inherited_vars,
            root_font_size=root_font_size,
            parent_font_size=parent_fs,
            diagnostics=[],
            tag_name=node.tag,
            parent_styles=parent_styles,
        )

        if node.dynamic_classes:
            # Deduplicate toggled classes preserving declaration order.
            toggled_entries: list[tuple[object, list[str]]] = [
                (cond, list(cls_list))
                for cond, cls_list in node.dynamic_classes
                if cls_list
            ]
            all_toggled = {c for _, cl in toggled_entries for c in cl}
            base_s_node = s_node.with_class_overrides(added=(), removed=all_toggled)
            base_entries = compute_ranked_entries(base_s_node, rules)
            base_styles, base_next_inherited, base_fs, base_ranks_dyn, base_vars_dyn = _resolve_node_styles_ranked(
                defaults=defaults,
                entries=base_entries,
                inherited_styles=inherited_styles,
                inherited_vars=inherited_vars,
                root_font_size=root_font_size,
                parent_font_size=parent_fs,
                diagnostics=ir_doc.diagnostics,
                tag_name=node.tag,
                parent_styles=parent_styles,
            )
            # Recompute state_styles on base (untoggled) classes so hover rank checks stay accurate.
            base_state_entries = compute_ranked_state_entries(base_s_node, rules)
            base_states, base_state_ranks = _resolve_state_styles_ranked_with_ranks(
                state_entries=base_state_entries,
                base_vars=base_vars_dyn,
                base_ranks=base_ranks_dyn,
                root_font_size=root_font_size,
                current_font_size=base_fs,
                parent_font_size=parent_fs,
                diagnostics=[],
                tag_name=node.tag,
                base_styles=base_styles,
            )
            node.state_styles = base_states

            # Evaluate each single toggle diff first to check for property overlap & hover guards.
            per_toggle_diffs: list[dict[str, str]] = []
            for cond_expr_t, cls_list in toggled_entries:
                alt_node = base_s_node.with_class_overrides(added=cls_list)
                alt_entries = compute_ranked_entries(alt_node, rules)
                alt_styles, _, _, alt_ranks, _ = _resolve_node_styles_ranked(
                    defaults=defaults,
                    entries=alt_entries,
                    inherited_styles=inherited_styles,
                    inherited_vars=inherited_vars,
                    root_font_size=root_font_size,
                    parent_font_size=parent_fs,
                    diagnostics=[],
                    tag_name=node.tag,
                    parent_styles=parent_styles,
                )
                diff = {
                    k: v
                    for k, v in alt_styles.items()
                    if base_styles.get(k) != v
                }
                for prop_k in diff:
                    alt_r = alt_ranks.get(prop_k)
                    h_r = base_state_ranks.get("hover", {}).get(prop_k)
                    if alt_r is not None and h_r is not None and alt_r > h_r:
                        guards = node.state_guards.setdefault(("hover", prop_k), [])
                        if cond_expr_t not in guards:
                            guards.append(cond_expr_t)
                per_toggle_diffs.append(diff)

            # Check whether any property is touched by >1 dynamic class entry.
            prop_counts: dict[str, int] = {}
            for d in per_toggle_diffs:
                for k in d:
                    prop_counts[k] = prop_counts.get(k, 0) + 1
            overlapping_props = {k for k, cnt in prop_counts.items() if cnt > 1}

            # Also check if any compound selector references >= 2 toggled classes.
            has_combo_selector = False
            if len(toggled_entries) >= 2:
                for sel, _ in rules:
                    hits = sum(
                        1
                        for _, cls_list in toggled_entries
                        if any(f".{c}" in sel for c in cls_list)
                    )
                    if hits >= 2:
                        has_combo_selector = True
                        break

            cur_styles = base_styles
            next_inherited = base_next_inherited
            current_fs = base_fs

            # Evaluate each affected property independently using only the subset of toggled
            # classes that can actually influence that property (keeping `display: none` checks
            # minimal while preserving exact specificity & cascade for overlapping properties).
            all_props_touched = sorted({k for d in per_toggle_diffs for k in d})
            new_cond_styles: list[tuple] = []
            warned_cap = False
            from itertools import combinations

            for prop_name in all_props_touched:
                rel_idxs = [
                    i
                    for i, d in enumerate(per_toggle_diffs)
                    if prop_name in d
                ]
                # Also include toggled classes participating in any compound selector affecting prop_name.
                for sel, decls in rules:
                    exp_decls = expand_shorthands(decls)
                    if prop_name not in exp_decls:
                        continue
                    hits = [
                        i
                        for i, (_, cls_list) in enumerate(toggled_entries)
                        if any(f".{c}" in sel for c in cls_list)
                    ]
                    if len(hits) >= 2:
                        for h in hits:
                            if h not in rel_idxs:
                                rel_idxs.append(h)
                rel_idxs.sort()

                if len(rel_idxs) == 1:
                    i0 = rel_idxs[0]
                    new_cond_styles.append(
                        (toggled_entries[i0][0], {prop_name: per_toggle_diffs[i0][prop_name]})
                    )
                elif len(rel_idxs) <= 3:
                    n_r = len(rel_idxs)
                    for size in range(1, n_r + 1):
                        for combo in combinations(rel_idxs, size):
                            added = [c for idx in combo for c in toggled_entries[idx][1]]
                            alt_node = base_s_node.with_class_overrides(added=added)
                            alt_entries = compute_ranked_entries(alt_node, rules)
                            alt_styles, _, _, _, _ = _resolve_node_styles_ranked(
                                defaults=defaults,
                                entries=alt_entries,
                                inherited_styles=inherited_styles,
                                inherited_vars=inherited_vars,
                                root_font_size=root_font_size,
                                parent_font_size=parent_fs,
                                diagnostics=[],
                                tag_name=node.tag,
                                parent_styles=parent_styles,
                            )
                            val = alt_styles.get(prop_name)
                            if val is not None and val != base_styles.get(prop_name):
                                terms = [
                                    toggled_entries[i][0]
                                    if i in combo
                                    else IRUnaryExpr("!", toggled_entries[i][0])
                                    for i in rel_idxs
                                ]
                                new_cond_styles.append((_build_and_expr(terms), {prop_name: val}))
                else:
                    if not warned_cap:
                        warned_cap = True
                        ir_doc.diagnostics.append(
                            Diagnostic(
                                level="warning",
                                message=(
                                    f"element <{node.tag}> has {len(rel_idxs)} overlapping "
                                    "dynamic classes; exact CSS cascade matrix capped at 3 classes, "
                                    "applying independent overrides in declaration order"
                                ),
                                tag=node.tag,
                            )
                        )
                    for i0 in rel_idxs:
                        if prop_name in per_toggle_diffs[i0]:
                            new_cond_styles.append(
                                (toggled_entries[i0][0], {prop_name: per_toggle_diffs[i0][prop_name]})
                            )

            # Preserve any non-class conditional styles (e.g. from style.display toggling).
            existing_non_class = list(node.conditional_styles)
            node.conditional_styles = [*new_cond_styles, *existing_non_class]
            prot = _protected_style_keys(
                node.responsive_styles,
                node.state_styles,
                node.responsive_state_styles,
                node.conditional_styles,
                node.dynamic_styles,
            )
            node.styles = collapse_uniform_shorthands(base_styles, protected_keys=prot)
            cur_styles = node.styles

        # Handle descendant selectors driven by an ancestor's toggled class (e.g., `.nav-link.active .nav-dot`).
        if anc_toggles and not node.dynamic_classes:
            desc_conds: list[tuple] = []
            updated_base = cur_styles
            for anc_node, anc_cond, anc_cls_list in anc_toggles:
                off_s = _clone_with_ancestor_override(s_node, anc_node, added=(), removed=tuple(anc_cls_list))
                on_s = _clone_with_ancestor_override(s_node, anc_node, added=tuple(anc_cls_list), removed=())
                off_raw = compute_raw_styles(off_s, rules)
                on_raw = compute_raw_styles(on_s, rules)
                if off_raw == on_raw:
                    continue
                off_vars = dict(inherited_vars)
                for pk, pv in off_raw.items():
                    if pk.startswith("--"):
                        off_vars[pk] = pv
                on_vars = dict(inherited_vars)
                for pk, pv in on_raw.items():
                    if pk.startswith("--"):
                        on_vars[pk] = pv
                off_styles, _, _ = _resolve_node_styles(
                    defaults=defaults,
                    raw_own=off_raw,
                    inherited_styles=inherited_styles,
                    custom_vars=off_vars,
                    root_font_size=root_font_size,
                    parent_font_size=parent_fs,
                    diagnostics=[],
                    tag_name=node.tag,
                    parent_styles=parent_styles,
                )
                on_styles, _, _ = _resolve_node_styles(
                    defaults=defaults,
                    raw_own=on_raw,
                    inherited_styles=inherited_styles,
                    custom_vars=on_vars,
                    root_font_size=root_font_size,
                    parent_font_size=parent_fs,
                    diagnostics=[],
                    tag_name=node.tag,
                    parent_styles=parent_styles,
                )
                diff = {k: v for k, v in on_styles.items() if off_styles.get(k) != v}
                if diff:
                    updated_base = off_styles
                    desc_conds.append((anc_cond, diff))
            if desc_conds:
                node.styles = updated_base
                cur_styles = updated_base
                node.conditional_styles = [*desc_conds, *list(node.conditional_styles)]

        next_anc = list(anc_toggles)
        if node.dynamic_classes:
            for d_cond, d_cls in node.dynamic_classes:
                if d_cls:
                    next_anc.append((node, d_cond, list(d_cls)))

        child_vars = _child_vars_for_property_defs(node_vars, property_defs)
        for child_s in s_node.child_elements:
            if isinstance(child_s, IRStyleNode):
                _walk(child_s, next_inherited, child_vars, current_fs, cur_styles, next_anc)

    _walk(style_root, {}, dict(root_vars), root_font_size, None)
    for comp in ir_doc.components:
        comp_style_root = build_ir_style_node(comp.root)
        _walk(comp_style_root, {}, dict(root_vars), root_font_size, None)
    return ir_doc


def apply_css_to_ir(
    ir_doc: IRDocument,
    css_text: str,
    registry: Registry | None = None,
    *,
    assume_hover: bool = True,
) -> IRDocument:
    """Resolve CSS rules onto an IRDocument (and its components) using IRStyleNode."""
    reg = registry or Registry()
    css_infos: list[str] = []
    property_defs: dict[str, CSSPropertyDef] = {}
    rules, media_rules = parse_css_with_media(
        css_text,
        assume_hover=assume_hover,
        info_messages=css_infos,
        property_defs=property_defs,
    )
    for msg in css_infos:
        ir_doc.diagnostics.append(Diagnostic(level="info", message=msg, tag=None))
    root_vars = _seed_property_vars(extract_root_vars(rules), property_defs)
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
            property_defs=property_defs,
        )
    return ir_doc
