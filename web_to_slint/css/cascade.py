from __future__ import annotations

from bs4 import Tag

from .parser import MediaRule, parse_declarations_with_important
from .selectors import (
    StyleNode,
    _as_style_node,
    _match_group_hover_selector,
    _specificity,
)
from .values import (
    INHERITED_PROPERTIES,
    _SHORTHAND_LONGHANDS_MAP,
    _expand_single_declaration,
    _resolve_single_var,
    expand_shorthands,
)

def _cascade_rank(
    is_important: bool,
    is_inline: bool,
    layer_index: int | None,
    spec: tuple[int, int, int],
    order: int,
) -> tuple[int, int, int, int, tuple[int, int, int], int]:
    """Return CSS Cascade Level 5 sort key (higher tuple wins).

    Precedence (low -> high):
      1. normal layered       (0, 0, 0,  layer_idx, spec, order)
      2. normal unlayered     (0, 0, 1,  0,         spec, order)
      3. normal inline        (0, 1, 0,  0,         (0,0,0), order)
      4. !important unlayered (1, 0, 0,  0,         spec, order)
      5. !important layered   (1, 0, 1, -layer_idx, spec, order)
      6. !important inline    (1, 1, 0,  0,         (0,0,0), order)
    """
    if not is_important:
        if is_inline:
            return (0, 1, 0, 0, (0, 0, 0), order)
        if layer_index is not None:
            return (0, 0, 0, layer_index, spec, order)
        return (0, 0, 1, 0, spec, order)
    if is_inline:
        return (1, 1, 0, 0, (0, 0, 0), order)
    if layer_index is not None:
        return (1, 0, 1, -layer_index, spec, order)
    return (1, 0, 0, 0, spec, order)


CascadeRank = tuple[int, int, int, int, tuple[int, int, int], int]


_STATE_PSEUDO_SUFFIXES: tuple[tuple[str, str], ...] = (
    ("::-webkit-progress-value", "progress-value"),
    ("::-webkit-progress-bar", "progress-bar"),
    ("::-moz-progress-bar", "progress-value"),
    ("::-webkit-scrollbar-thumb:hover", "scrollbar-thumb-hover"),
    ("::-webkit-scrollbar-thumb:active", "scrollbar-thumb-active"),
    ("::-webkit-scrollbar-thumb", "scrollbar-thumb"),
    ("::-webkit-scrollbar-track", "scrollbar-track"),
    ("::-webkit-scrollbar", "scrollbar"),
    (":hover", "hover"),
    (":focus", "focus"),
)



def extract_root_vars(rules: list[tuple[str, dict[str, str]]]) -> dict[str, str]:
    """Collect custom properties declared in :root, :host, or html rules respecting cascade."""
    best: dict[str, tuple[tuple[int, int, int, int, tuple[int, int, int], int], str]] = {}
    for index, rule in enumerate(rules):
        selector, decls = rule[0], rule[1]
        sel_s = selector.strip()
        if sel_s not in (":root", ":host", "html"):
            continue
        spec = (0, 0, 1) if sel_s == "html" else (0, 1, 0)
        layer_idx = getattr(rule, "layer_index", None)
        imp = getattr(rule, "important", frozenset())
        for prop, val in decls.items():
            if not prop.startswith("--"):
                continue
            src_ord = getattr(rule, "source_order", None)
            order = src_ord if src_ord is not None else index
            rank = _cascade_rank(prop in imp, False, layer_idx, spec, order)
            prev = best.get(prop)
            if prev is None or rank >= prev[0]:
                best[prop] = (rank, val)
    return {k: v for k, (_, v) in best.items()}



def compute_styles(
    tag: Tag | StyleNode, rules: list[tuple[str, dict[str, str]]]
) -> dict[str, str]:
    node = _as_style_node(tag)
    best: dict[str, tuple[tuple[int, int, int, int, tuple[int, int, int], int], str]] = {}
    for index, rule in enumerate(rules):
        selector, decls = rule[0], rule[1]
        spec = _specificity(node, selector)
        if spec is None:
            continue
        layer_idx = getattr(rule, "layer_index", None)
        imp = getattr(rule, "important", frozenset())
        expanded = expand_shorthands(decls)
        imp_expanded = _expand_important_keys(decls, imp)
        for prop, val in expanded.items():
            rank = _cascade_rank(prop in imp_expanded, False, layer_idx, spec, index)
            prev = best.get(prop)
            if prev is None or rank >= prev[0]:
                best[prop] = (rank, val)

    if node.inline_style:
        inline_decls, inline_imp = parse_declarations_with_important(node.inline_style)
        expanded = expand_shorthands(inline_decls)
        imp_expanded = _expand_important_keys(inline_decls, inline_imp)
        order = len(rules)
        for prop, val in expanded.items():
            rank = _cascade_rank(prop in imp_expanded, True, None, (0, 0, 0), order)
            prev = best.get(prop)
            if prev is None or rank >= prev[0]:
                best[prop] = (rank, val)

    return {k: v for k, (_, v) in best.items()}


def _expand_important_keys(decls: dict[str, str], important: frozenset[str]) -> frozenset[str]:
    if not important:
        return frozenset()
    out = set(important)
    for key in important:
        for lh in _SHORTHAND_LONGHANDS_MAP.get(key, ()):
            out.add(lh)
        if key.startswith("border-"):
            parts = key.split("-")
            if len(parts) == 2 and parts[1] in ("top", "right", "bottom", "left"):
                out.add(f"{key}-width")
                out.add(f"{key}-color")
                out.add(f"{key}-style")
    return frozenset(out)


def compute_ranked_entries(
    tag: Tag | StyleNode, rules: list[tuple[str, dict[str, str]]]
) -> list[tuple[CascadeRank, int, str, str]]:
    """Collect all matched CSS declarations with Cascade Level 5 ranks & within-rule order."""
    node = _as_style_node(tag)
    entries: list[tuple[CascadeRank, int, str, str]] = []
    max_order = len(rules) - 1
    for index, rule in enumerate(rules):
        selector, decls = rule[0], rule[1]
        src_ord = getattr(rule, "source_order", None)
        order = src_ord if src_ord is not None else index
        if order > max_order:
            max_order = order
        spec = _specificity(node, selector)
        if spec is None:
            continue
        layer_idx = getattr(rule, "layer_index", None)
        imp = getattr(rule, "important", frozenset())
        for sub_idx, (prop, val) in enumerate(decls.items()):
            rank = _cascade_rank(prop in imp, False, layer_idx, spec, order)
            entries.append((rank, sub_idx, prop, val))

    if node.inline_style:
        inline_decls, inline_imp = parse_declarations_with_important(node.inline_style)
        order = max_order + 1
        for sub_idx, (prop, val) in enumerate(inline_decls.items()):
            rank = _cascade_rank(prop in inline_imp, True, None, (0, 0, 0), order)
            entries.append((rank, sub_idx, prop, val))
    return entries


def resolve_and_expand_ranked(
    entries: list[tuple[CascadeRank, int, str, str]],
    inherited_vars: dict[str, str],
    warnings: list[str] | None = None,
) -> tuple[dict[str, tuple[CascadeRank, str]], dict[str, str]]:
    """Resolve var() and expand shorthands in exact cascade-rank order.

    Returns (longhand_ranked_map, node_vars).
    Invalid var() substitutions (IACVT) become 'inherit'/'initial' so they
    override lower-ranked values cleanly instead of leaking literal 'var(...)'.
    """
    sorted_entries = sorted(entries, key=lambda e: (e[0], e[1]))
    node_vars = dict(inherited_vars)
    non_custom: list[tuple[CascadeRank, int, str, str]] = []
    for rank, sub_idx, prop, raw_val in sorted_entries:
        if prop.startswith("--"):
            node_vars[prop] = raw_val
        else:
            non_custom.append((rank, sub_idx, prop, raw_val))

    resolved_ranked: dict[str, tuple[tuple[CascadeRank, int], str]] = {}
    for rank, sub_idx, prop, raw_val in non_custom:
        order_key = (rank, sub_idx)
        val = (
            _resolve_single_var(raw_val, node_vars, warnings=warnings)
            if "var(" in raw_val
            else raw_val
        )
        if "var(" in val:
            # Invalid at computed-value time (IACVT): reset affected longhands to unset.
            targets = _SHORTHAND_LONGHANDS_MAP.get(prop, (prop,))
            for lh in targets:
                prev = resolved_ranked.get(lh)
                if prev is None or order_key >= prev[0]:
                    reset_kw = "inherit" if lh in INHERITED_PROPERTIES else "initial"
                    resolved_ranked[lh] = (order_key, reset_kw)
            continue

        expanded, cleared = _expand_single_declaration(prop, val)
        for ck in cleared:
            prev_c = resolved_ranked.get(ck)
            if prev_c is not None and order_key >= prev_c[0]:
                del resolved_ranked[ck]
        for lh, lh_val in expanded.items():
            prev = resolved_ranked.get(lh)
            if prev is None or order_key >= prev[0]:
                resolved_ranked[lh] = (order_key, lh_val)

    return {k: (ok[0], v) for k, (ok, v) in resolved_ranked.items()}, node_vars


def compute_raw_styles(
    tag: Tag | StyleNode, rules: list[tuple[str, dict[str, str]]]
) -> dict[str, str]:
    """Compute matched CSS declarations (including custom properties) respecting Cascade Level 5."""
    node = _as_style_node(tag)
    best: dict[str, tuple[tuple[int, int, int, int, tuple[int, int, int], int], str]] = {}
    for index, rule in enumerate(rules):
        selector, decls = rule[0], rule[1]
        spec = _specificity(node, selector)
        if spec is None:
            continue
        layer_idx = getattr(rule, "layer_index", None)
        imp = getattr(rule, "important", frozenset())
        for prop, val in decls.items():
            rank = _cascade_rank(prop in imp, False, layer_idx, spec, index)
            prev = best.get(prop)
            if prev is None or rank >= prev[0]:
                best[prop] = (rank, val)

    if node.inline_style:
        inline_decls, inline_imp = parse_declarations_with_important(node.inline_style)
        order = len(rules)
        for prop, val in inline_decls.items():
            rank = _cascade_rank(prop in inline_imp, True, None, (0, 0, 0), order)
            prev = best.get(prop)
            if prev is None or rank >= prev[0]:
                best[prop] = (rank, val)

    # Drop lower-ranked longhands overridden by a higher-ranked !important shorthand.
    for shorthand, longhands in _SHORTHAND_LONGHANDS_MAP.items():
        if shorthand in best and best[shorthand][0][0] == 1:
            sh_rank = best[shorthand][0]
            for lh in longhands:
                if lh in best and best[lh][0] < sh_rank:
                    del best[lh]

    return {k: v for k, (_, v) in best.items()}


def compute_state_styles(
    tag: Tag | StyleNode, rules: list[tuple[str, dict[str, str]]]
) -> dict[str, dict[str, str]]:
    """Compute matched declarations for interactive (:hover/:focus/group-hover) and pseudo-elements."""
    node = _as_style_node(tag)
    # Compute base cascade rank per expanded property so :hover/:focus cannot
    # override higher-priority base rules (e.g. .nav-link.active or !important).
    base_rank: dict[str, tuple[int, int, int, int, tuple[int, int, int], int]] = {}
    for index, rule in enumerate(rules):
        selector, decls = rule[0], rule[1]
        spec = _specificity(node, selector)
        if spec is None:
            continue
        layer_idx = getattr(rule, "layer_index", None)
        imp = getattr(rule, "important", frozenset())
        imp_exp = _expand_important_keys(decls, imp)
        for prop in expand_shorthands(decls):
            rank = _cascade_rank(prop in imp_exp, False, layer_idx, spec, index)
            prev = base_rank.get(prop)
            if prev is None or rank >= prev:
                base_rank[prop] = rank
    if node.inline_style:
        inline_decls, inline_imp = parse_declarations_with_important(node.inline_style)
        imp_exp = _expand_important_keys(inline_decls, inline_imp)
        order = len(rules)
        for prop in expand_shorthands(inline_decls):
            rank = _cascade_rank(prop in imp_exp, True, None, (0, 0, 0), order)
            prev = base_rank.get(prop)
            if prev is None or rank >= prev:
                base_rank[prop] = rank

    grouped: dict[
        str,
        list[tuple[tuple[int, int, int], int, int | None, frozenset[str], dict[str, str]]],
    ] = {}
    for index, rule in enumerate(rules):
        selector, decls = rule[0], rule[1]
        layer_idx = getattr(rule, "layer_index", None)
        imp = getattr(rule, "important", frozenset())
        stripped = selector.strip()
        gh = _match_group_hover_selector(node, stripped)
        if gh is not None:
            eff_spec, _ = gh
            grouped.setdefault("group-hover", []).append((eff_spec, index, layer_idx, imp, decls))
            continue
        for suffix, state_key in _STATE_PSEUDO_SUFFIXES:
            if stripped.endswith(suffix):
                base_sel = stripped[: -len(suffix)].strip()
                if not base_sel:
                    break
                spec = _specificity(node, base_sel)
                if spec is not None:
                    eff_spec = (
                        (spec[0], spec[1] + 1, spec[2])
                        if state_key in ("hover", "focus")
                        else spec
                    )
                    grouped.setdefault(state_key, []).append((eff_spec, index, layer_idx, imp, decls))
                break

    result: dict[str, dict[str, str]] = {}
    for state_key, matches in grouped.items():
        if state_key in ("hover", "focus", "group-hover"):
            best_state: dict[str, tuple[tuple[int, int, int, int, tuple[int, int, int], int], str]] = {}
            for eff_spec, index, layer_idx, imp, d in matches:
                imp_exp = _expand_important_keys(d, imp)
                for prop, val in expand_shorthands(d).items():
                    rank = _cascade_rank(prop in imp_exp, False, layer_idx, eff_spec, index)
                    base_r = base_rank.get(prop)
                    if base_r is not None and rank < base_r:
                        continue
                    prev = best_state.get(prop)
                    if prev is None or rank >= prev[0]:
                        best_state[prop] = (rank, val)
            if best_state:
                result[state_key] = {k: v for k, (_, v) in best_state.items()}
        else:
            matches.sort(key=lambda x: (_cascade_rank(False, False, x[2], x[0], x[1])))
            decls_out: dict[str, str] = {}
            for _, _, _, _, d in matches:
                decls_out.update(d)
            if decls_out:
                result[state_key] = decls_out
    return result


def compute_ranked_state_entries(
    tag: Tag | StyleNode, rules: list[tuple[str, dict[str, str]]]
) -> dict[str, list[tuple[CascadeRank, int, str, str]]]:
    """Collect matched state-pseudo declarations with Cascade Level 5 ranks."""
    node = _as_style_node(tag)
    grouped: dict[str, list[tuple[CascadeRank, int, str, str]]] = {}
    for index, rule in enumerate(rules):
        selector, decls = rule[0], rule[1]
        src_ord = getattr(rule, "source_order", None)
        order = src_ord if src_ord is not None else index
        layer_idx = getattr(rule, "layer_index", None)
        imp = getattr(rule, "important", frozenset())
        stripped = selector.strip()
        gh = _match_group_hover_selector(node, stripped)
        if gh is not None:
            eff_spec, _ = gh
            for sub_idx, (prop, val) in enumerate(decls.items()):
                rank = _cascade_rank(prop in imp, False, layer_idx, eff_spec, order)
                grouped.setdefault("group-hover", []).append((rank, sub_idx, prop, val))
            continue
        for suffix, state_key in _STATE_PSEUDO_SUFFIXES:
            if stripped.endswith(suffix):
                base_sel = stripped[: -len(suffix)].strip()
                if not base_sel:
                    break
                spec = _specificity(node, base_sel)
                if spec is not None:
                    eff_spec = (
                        (spec[0], spec[1] + 1, spec[2])
                        if state_key in ("hover", "focus")
                        else spec
                    )
                    for sub_idx, (prop, val) in enumerate(decls.items()):
                        rank = _cascade_rank(prop in imp, False, layer_idx, eff_spec, order)
                        grouped.setdefault(state_key, []).append((rank, sub_idx, prop, val))
                break
    return grouped


def compute_ranked_media_entries(
    tag: Tag | StyleNode, media_rules: list[MediaRule]
) -> list[tuple[str, CascadeRank, int, str, str]]:
    """Collect matched non-state @media declarations with Cascade Level 5 ranks."""
    if not media_rules:
        return []
    node = _as_style_node(tag)
    out: list[tuple[str, CascadeRank, int, str, str]] = []
    for index, mrule in enumerate(media_rules):
        spec = _specificity(node, mrule.selector)
        if spec is None:
            continue
        order = mrule.source_order if mrule.source_order is not None else index
        for sub_idx, (prop, val) in enumerate(mrule.declarations.items()):
            rank = _cascade_rank(prop in mrule.important, False, mrule.layer_index, spec, order)
            out.append((mrule.condition, rank, sub_idx, prop, val))
    return out


def compute_ranked_media_state_entries(
    tag: Tag | StyleNode, media_rules: list[MediaRule]
) -> list[tuple[str, str, CascadeRank, int, str, str]]:
    """Collect matched @media-scoped interactive state declarations (condition, state_key, ...)."""
    if not media_rules:
        return []
    node = _as_style_node(tag)
    out: list[tuple[str, str, CascadeRank, int, str, str]] = []
    for index, mrule in enumerate(media_rules):
        stripped = mrule.selector.strip()
        order = mrule.source_order if mrule.source_order is not None else index
        gh = _match_group_hover_selector(node, stripped)
        if gh is not None:
            eff_spec, _ = gh
            for sub_idx, (prop, val) in enumerate(mrule.declarations.items()):
                rank = _cascade_rank(prop in mrule.important, False, mrule.layer_index, eff_spec, order)
                out.append((mrule.condition, "group-hover", rank, sub_idx, prop, val))
            continue
        for suffix, state_key in _STATE_PSEUDO_SUFFIXES:
            if stripped.endswith(suffix):
                base_sel = stripped[: -len(suffix)].strip()
                if not base_sel:
                    break
                spec = _specificity(node, base_sel)
                if spec is not None:
                    eff_spec = (
                        (spec[0], spec[1] + 1, spec[2])
                        if state_key in ("hover", "focus")
                        else spec
                    )
                    for sub_idx, (prop, val) in enumerate(mrule.declarations.items()):
                        rank = _cascade_rank(prop in mrule.important, False, mrule.layer_index, eff_spec, order)
                        out.append((mrule.condition, state_key, rank, sub_idx, prop, val))
                break
    return out


def compute_media_styles(
    tag: Tag | StyleNode, media_rules: list[MediaRule]
) -> list[tuple[str, dict[str, str]]]:
    """Return ordered (condition, raw_declarations) pairs matching tag respecting Cascade Level 5."""
    if not media_rules:
        return []
    node = _as_style_node(tag)
    cond_order: list[str] = []
    grouped: dict[
        str,
        dict[str, tuple[tuple[int, int, int, int, tuple[int, int, int], int], str]],
    ] = {}
    for index, mrule in enumerate(media_rules):
        spec = _specificity(node, mrule.selector)
        if spec is None:
            continue
        if mrule.condition not in grouped:
            cond_order.append(mrule.condition)
            grouped[mrule.condition] = {}
        bucket = grouped[mrule.condition]
        imp = mrule.important
        layer_idx = mrule.layer_index
        for prop, val in mrule.declarations.items():
            rank = _cascade_rank(prop in imp, False, layer_idx, spec, index)
            prev = bucket.get(prop)
            if prev is None or rank >= prev[0]:
                bucket[prop] = (rank, val)

    return [
        (cond, {k: v for k, (_, v) in grouped[cond].items()})
        for cond in cond_order
    ]
