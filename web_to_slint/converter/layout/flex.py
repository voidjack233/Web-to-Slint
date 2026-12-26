from __future__ import annotations

import re

from ...css import parse_px
from ...ir import Diagnostic, IRChild, IRConditionalNode, IRNode, IRRepeatNode
from ..ast import (
    SlintComment,
    SlintNode,
    SlintProperty,
    _NON_STRETCH_VERTICAL_LEAVES,
    _build_ternary,
    _get_prop_value,
    _set_or_replace_prop,
    _wrap_preserving_hoisted,
)
from ..context import ConverterProtocol, _ConvertContext
from ..sizing import (
    _is_intrinsic_keyword,
    _is_percent,
    _reconcile_dimension_constraints,
    _sanitize_layout_child_sizing,
)
from ..styles import collect_css_props, translate_responsive


def _infer_wrap_columns(children: list[IRNode]) -> int | None:
    for child in children:
        basis = child.styles.get("flex-basis") or child.styles.get("width") or ""
        m = re.match(r"^(\d+(?:\.\d+)?)%$", basis.strip())
        if m:
            pct = float(m.group(1))
            if 0 < pct <= 100:
                return max(1, int(round(100.0 / pct)))
    return None


def _map_cross_align_value(
    raw: str,
    allow_auto: bool,
    prop_name: str,
    tag_name: str,
    ctx: _ConvertContext,
) -> str | None:
    low = raw.strip().lower()
    if low == "stretch":
        return "stretch"
    if low in ("flex-start", "start"):
        return "start"
    if low in ("flex-end", "end"):
        return "end"
    if low == "center":
        return "center"
    if low == "auto" and allow_auto:
        return "auto"
    if low == "baseline":
        ctx.diagnostics.append(
            Diagnostic(
                level="info",
                message=f"{prop_name}: baseline approximated as start on <{tag_name}>",
                tag=tag_name,
            )
        )
        return "start"
    return None


def _map_flex_wrap_value(raw: str | None) -> str | None:
    if not raw:
        return None
    low = raw.strip().lower()
    if low == "nowrap":
        return "no-wrap"
    if low == "wrap":
        return "wrap"
    if low == "wrap-reverse":
        return "wrap-reverse"
    return None


def _unwrap_single_text(node: SlintNode) -> SlintNode | None:
    if node.element == "Text":
        return node
    if node.element in ("Rectangle", "HorizontalLayout", "VerticalLayout"):
        slint_kids = [c for c in node.children if isinstance(c, SlintNode)]
        if len(slint_kids) == 1:
            return _unwrap_single_text(slint_kids[0])
    return None


def _apply_wrap_to_flex_column_text(node: IRNode, slint_node: SlintNode) -> None:
    """Allow direct (or trivially wrapped) non-nowrap Text children of a flexible column to wrap."""
    if slint_node.element not in ("VerticalLayout", "FlexboxLayout"):
        return
    if _get_prop_value(slint_node, "min-width") is None:
        _set_or_replace_prop(slint_node, SlintProperty("min-width", "0px", "raw"))
    ir_kids = [c for c in node.children if isinstance(c, IRNode)]
    slint_kids = [c for c in slint_node.children if isinstance(c, SlintNode)]
    text_children_ir = [
        c for c in ir_kids if c.role == "text" or c.role == "text_node"
    ]
    text_targets: list[SlintNode] = []
    for s_child in slint_kids:
        t = _unwrap_single_text(s_child)
        if t is not None:
            text_targets.append(t)
    # Clamp centered max-width wrappers so Text wraps inside narrow viewports.
    for s_child in slint_kids:
        mw = _get_prop_value(s_child, "max-width")
        if (
            mw is not None
            and isinstance(mw, str)
            and _get_prop_value(s_child, "width") is None
            and parse_px(mw) is not None
        ):
            t_inner = _unwrap_single_text(s_child)
            if t_inner is not None or s_child.element == "Rectangle":
                s_child.properties = [p for p in s_child.properties if p.name != "max-width"]
                s_child.properties.append(
                    SlintProperty("width", f"min(parent.width, {mw})", "raw")
                )
    for ir_child, s_child in zip(text_children_ir, text_targets):
        ws = ir_child.styles.get("white-space", "").strip().lower()
        if ws in ("nowrap", "pre"):
            continue
        if _get_prop_value(s_child, "wrap") is None:
            _set_or_replace_prop(s_child, SlintProperty("wrap", "word-wrap", "raw"))


def _has_wrapping_flex_descendant(node: IRNode) -> bool:
    for child in node.children:
        if isinstance(child, IRConditionalNode):
            for sub in (*child.then_children, *child.else_children):
                if isinstance(sub, IRNode) and _has_wrapping_flex_descendant(sub):
                    return True
            continue
        if isinstance(child, IRRepeatNode):
            if isinstance(child.template, IRNode) and _has_wrapping_flex_descendant(
                child.template
            ):
                return True
            continue
        if not isinstance(child, IRNode):
            continue
        if child.styles.get("flex-wrap", "").strip().lower() in ("wrap", "wrap-reverse"):
            return True
        if any(
            rs.get("flex-wrap", "").strip().lower() in ("wrap", "wrap-reverse")
            for _, rs in child.responsive_styles
        ):
            return True
        if _has_wrapping_flex_descendant(child):
            return True
    return False


def _margin_auto_clear_conditions(
    child_resp: list[tuple[str, dict[str, str]]],
    margin_prop: str,
) -> list[str]:
    return [
        cond
        for cond, rs in child_resp
        if margin_prop in rs and rs[margin_prop].strip().lower() != "auto"
    ]


def apply_flex_child_props(
    converter: ConverterProtocol,
    child: IRNode,
    child_nodes: list[SlintNode | SlintComment],
    is_row: bool,
    container_align: str | None,
    ctx: _ConvertContext,
    child_resp: list[tuple[str, dict[str, str]]] | None = None,
    container_dir_flips: list[tuple[str, str]] | None = None,
    container_align_overrides: list[tuple[str, str]] | None = None,
) -> tuple[list[SlintNode | SlintComment], bool, list[str]]:
    """Apply native flex-child props. Returns (nodes, has_base_grow, resp_grow_conds)."""
    if len(child_nodes) != 1 or not isinstance(child_nodes[0], SlintNode):
        return child_nodes, False, []

    out = child_nodes[0]
    styles = child.styles
    c_resp = child_resp if child_resp is not None else translate_responsive(child, ctx)

    stretch_prop = "horizontal-stretch" if is_row else "vertical-stretch"
    basis_prop = "preferred-width" if is_row else "preferred-height"
    size_prop = "width" if is_row else "height"
    min_prop = "min-width" if is_row else "min-height"
    cross_size_prop = "height" if is_row else "width"
    cross_stretch_prop = "vertical-stretch" if is_row else "horizontal-stretch"

    # 1. Native layout-order (static or responsive).
    base_order = "0"
    if "order" in styles:
        try:
            base_order = str(int(styles["order"].strip()))
        except ValueError:
            base_order = "0"
    order_overrides: list[tuple[str, str]] = []
    for cond, rstyles in c_resp:
        if "order" in rstyles:
            try:
                order_overrides.append((cond, str(int(rstyles["order"].strip()))))
            except ValueError:
                pass
    if base_order != "0" or order_overrides:
        order_expr = (
            _build_ternary(base_order, order_overrides)
            if order_overrides
            else base_order
        )
        _set_or_replace_prop(out, SlintProperty("layout-order", order_expr, "raw"))

    # 2. Flex grow -> *-stretch (tracks unconditional vs conditional growth).
    base_grow_val = "0"
    has_base_grow = False
    grow = styles.get("flex-grow")
    if grow is not None:
        try:
            if float(grow) > 0:
                base_grow_val = grow
                has_base_grow = True
        except ValueError:
            pass

    resp_grows: list[tuple[str, str]] = []
    resp_grow_conds: list[str] = []
    for cond, rstyles in c_resp:
        if "flex-grow" in rstyles:
            rg = rstyles["flex-grow"]
            try:
                if float(rg) > 0:
                    resp_grow_conds.append(cond)
                resp_grows.append((cond, rg))
            except ValueError:
                pass

    if has_base_grow or resp_grows:
        stretch_expr = (
            _build_ternary(base_grow_val, resp_grows)
            if resp_grows
            else base_grow_val
        )
        _set_or_replace_prop(out, SlintProperty(stretch_prop, stretch_expr, "raw"))
        inner_scroll: SlintNode | None = (
            out
            if out.element == "WebScrollView"
            else next(
                (
                    c
                    for c in out.children
                    if isinstance(c, SlintNode) and c.element == "WebScrollView"
                ),
                None,
            )
        )
        if inner_scroll is not None:
            intrinsic_prop = "preferred-width" if is_row else "preferred-height"
            intrinsic_val = "self.natural-width" if is_row else "self.natural-height"
            inner_scroll.properties = [
                p
                for p in inner_scroll.properties
                if not (p.name == intrinsic_prop and p.value == intrinsic_val)
                and not (
                    inner_scroll is not out
                    and p.name == stretch_prop
                    and p.value == "0"
                )
            ]
        if is_row and has_base_grow:
            _apply_wrap_to_flex_column_text(child, out)

    # Inline-flex child shrinks to fit along main axis unless it grows or has explicit size.
    if (
        child.styles.get("display") == "inline-flex"
        and not has_base_grow
        and not resp_grows
        and _get_prop_value(out, stretch_prop) is None
        and _get_prop_value(out, size_prop) is None
    ):
        _set_or_replace_prop(out, SlintProperty(stretch_prop, "0", "raw"))

    # 3. Flex basis -> preferred-* (static length), width/min-width (%), or intrinsic keywords.
    basis = styles.get("flex-basis")
    if basis and basis not in ("auto", "0", "0px"):
        basis_low = basis.strip().lower()
        if basis_low == "min-content":
            _set_or_replace_prop(out, SlintProperty(basis_prop, "0px", "raw"))
        elif basis_low in ("max-content", "fit-content"):
            pass
        elif basis_low.startswith("fit-content(") and basis_low.endswith(")"):
            bound = basis.strip()[12:-1].strip()
            if parse_px(bound) is not None:
                max_axis = "max-width" if is_row else "max-height"
                if _get_prop_value(out, max_axis) is None:
                    _set_or_replace_prop(out, SlintProperty(max_axis, bound, "raw"))
        elif _is_percent(basis):
            pct_prop = min_prop if has_base_grow else size_prop
            _set_or_replace_prop(out, SlintProperty(pct_prop, basis, "raw"))
        else:
            _set_or_replace_prop(out, SlintProperty(basis_prop, basis, "raw"))

    # 4. Flex shrink (Slint FlexboxLayout shrinks uniformly to min-* / fixed size).
    shrink = styles.get("flex-shrink")
    if shrink is not None:
        if shrink == "0":
            pref_val = _get_prop_value(out, basis_prop)
            if (
                pref_val is not None
                and _get_prop_value(out, min_prop) is None
                and _get_prop_value(out, size_prop) is None
                and not _is_percent(pref_val)
                and "preferred-" not in pref_val
                and "natural-" not in pref_val
            ):
                _set_or_replace_prop(out, SlintProperty(min_prop, pref_val, "raw"))
        elif shrink != "1":
            ctx.diagnostics.append(
                Diagnostic(
                    level="info",
                    message=f"flex-shrink ({shrink}) approximated as uniform shrinking on <{child.tag}>",
                    tag=child.tag,
                )
            )

    # 5. Native cross-axis-self-alignment (no synthetic wrapper layouts).
    base_self_align = "auto"
    has_base_self_align = False
    if "align-self" in styles:
        mapped_sa = _map_cross_align_value(
            styles["align-self"], True, "align-self", child.tag, ctx
        )
        if mapped_sa is not None:
            base_self_align = mapped_sa
            has_base_self_align = True

    self_align_overrides: list[tuple[str, str]] = []
    for cond, rstyles in c_resp:
        if "align-self" in rstyles:
            mapped_rsa = _map_cross_align_value(
                rstyles["align-self"], True, "align-self", child.tag, ctx
            )
            if mapped_rsa is not None:
                self_align_overrides.append((cond, mapped_rsa))

    # Handle width: 100% (in column) / height: 100% (in row) cross-axis overrides,
    # including when a container flips direction across @media.
    dir_flips = container_dir_flips or []
    align_overrides = container_align_overrides or []

    def _is_non_stretch_align_under(cond: str) -> bool:
        eff = container_align or "stretch"
        for ac, av in align_overrides:
            if ac == cond:
                eff = av
        return eff.strip().lower() != "stretch"

    def _is_row_under(cond: str) -> bool:
        eff_row = is_row
        for dc, fd in dir_flips:
            if dc == cond:
                eff_row = fd in ("row", "row-reverse")
        return eff_row

    if not has_base_self_align:
        for cond, rstyles in c_resp:
            if any(c == cond for c, _ in self_align_overrides):
                continue
            target_is_row = _is_row_under(cond)
            cross_dim = "height" if target_is_row else "width"
            if rstyles.get(cross_dim, "").strip() == "100%" and _is_non_stretch_align_under(cond):
                self_align_overrides.append((cond, "stretch"))
                # Remove spurious *-stretch fabricated from responsive-only cross-axis width/height: 100%.
                spurious_stretch = "vertical-stretch" if target_is_row else "horizontal-stretch"
                expected_expr = _build_ternary("0", [(cond, "1")])
                if _get_prop_value(out, spurious_stretch) == expected_expr:
                    out.properties = [
                        p for p in out.properties if p.name != spurious_stretch
                    ]
        # Base cross-axis width/height: 100% when container cross-axis alignment is non-stretch.
        if (
            styles.get(cross_size_prop, "").strip() == "100%"
            and (container_align or "stretch").strip().lower() != "stretch"
        ):
            base_self_align = "stretch"
            has_base_self_align = True
            if _get_prop_value(out, cross_stretch_prop) == "1":
                out.properties = [
                    p for p in out.properties if p.name != cross_stretch_prop
                ]

    if has_base_self_align or self_align_overrides:
        sa_expr = (
            _build_ternary(base_self_align, self_align_overrides)
            if self_align_overrides
            else base_self_align
        )
        _set_or_replace_prop(
            out, SlintProperty("cross-axis-self-alignment", sa_expr, "raw")
        )

    return [out], has_base_grow, resp_grow_conds


def build_wrapping_grid_fallback(
    converter: ConverterProtocol,
    node: IRNode,
    flow_children: list[IRChild],
    layout_props: list[SlintProperty],
    styles: dict[str, str],
    is_row: bool,
    dir_flips: list[tuple[str, str]],
    ctx: _ConvertContext,
) -> SlintNode:
    container_align = styles.get("align-items")
    slint_align = (
        _map_cross_align_value(
            container_align, False, "align-items", node.tag, ctx
        )
        if container_align
        else None
    )
    grid_children: list[SlintNode | SlintComment] = []
    rendered_cells: list[tuple[IRNode, SlintNode]] = []
    for idx, child in enumerate(flow_children):
        if not isinstance(child, IRNode):
            grid_children.extend(
                converter._convert_child(child, ctx, parent_layout="GridLayout")
            )
            continue
        rendered = converter._convert_node(child, ctx)
        if not rendered:
            continue
        if len(rendered) == 1 and isinstance(rendered[0], SlintNode):
            cell = rendered[0]
            if slint_align and is_row:
                wrapper = SlintNode(
                    element="VerticalLayout",
                    properties=[SlintProperty("alignment", slint_align, "raw")],
                )
                cell = _wrap_preserving_hoisted(wrapper, cell)
            base_r = "0" if is_row else str(idx)
            base_c = str(idx) if is_row else "0"
            r_over = [
                (cond, "0" if fd in ("row", "row-reverse") else str(idx))
                for cond, fd in dir_flips
            ]
            c_over = [
                (cond, str(idx) if fd in ("row", "row-reverse") else "0")
                for cond, fd in dir_flips
            ]
            _set_or_replace_prop(
                cell,
                SlintProperty("row", _build_ternary(base_r, r_over), "raw"),
            )
            _set_or_replace_prop(
                cell,
                SlintProperty("col", _build_ternary(base_c, c_over), "raw"),
            )
            rendered_cells.append((child, cell))
            grid_children.append(cell)
        else:
            grid_children.extend(rendered)

    if is_row and len(rendered_cells) >= 2:
        col_flip_conds = [
            cond for cond, fd in dir_flips if fd not in ("row", "row-reverse")
        ]
        for i in range(1, len(rendered_cells)):
            child_ir, cell_node = rendered_cells[i]
            if child_ir.styles.get("margin-left") == "auto":
                prev_cell = rendered_cells[i - 1][1]
                if _get_prop_value(prev_cell, "horizontal-stretch") is None:
                    stretch_expr = (
                        _build_ternary("1", [(c, "0") for c in col_flip_conds])
                        if col_flip_conds
                        else "1"
                    )
                    _set_or_replace_prop(
                        prev_cell,
                        SlintProperty("horizontal-stretch", stretch_expr, "raw"),
                    )
                if _get_prop_value(cell_node, "horizontal-stretch") is None:
                    _set_or_replace_prop(
                        cell_node,
                        SlintProperty("horizontal-stretch", "0", "raw"),
                    )

    layout_node = SlintNode(
        element="GridLayout",
        properties=layout_props,
        children=grid_children,
    )
    return layout_node


def build_flex_or_box_layout(
    converter: ConverterProtocol,
    flow_children: list[IRChild],
    layout_props: list[SlintProperty],
    layout_type: str,
    is_row: bool,
    container_align: str | None,
    dir_flips: list[tuple[str, str]],
    align_overrides: list[tuple[str, str]],
    ctx: _ConvertContext,
) -> tuple[SlintNode, bool, bool, list[str]]:
    has_main_spacer = False
    has_base_growing_child = False
    resp_growing_conds: list[str] = []
    built_children: list[SlintNode | SlintComment] = []

    # Detect 2-child margin-left/top: auto push -> alignment: space-between
    # (with responsive fallback to start when the auto margin is cleared).
    has_explicit_alignment = any(
        p.name == "alignment" for p in layout_props
    )
    auto_margin_prop = "margin-left" if is_row else "margin-top"
    use_space_between_for_auto = False
    auto_space_between_expr: str | None = None
    if (
        not has_explicit_alignment
        and len(flow_children) == 2
        and isinstance(flow_children[0], IRNode)
        and isinstance(flow_children[1], IRNode)
        and flow_children[1].styles.get(auto_margin_prop) == "auto"
        and flow_children[0].styles.get("margin-right" if is_row else "margin-bottom") != "auto"
        and flow_children[1].styles.get("margin-right" if is_row else "margin-bottom") != "auto"
        and not any(
            (g := c.styles.get("flex-grow")) is not None
            and g not in ("0", "0.0")
            for c in flow_children
            if isinstance(c, IRNode)
        )
    ):
        child1_resp = translate_responsive(flow_children[1], ctx)
        clear_conds = _margin_auto_clear_conditions(child1_resp, auto_margin_prop)
        use_space_between_for_auto = True
        auto_space_between_expr = (
            _build_ternary("space-between", [(c, "start") for c in clear_conds])
            if clear_conds
            else "space-between"
        )

    has_filtered_repeater = any(
        isinstance(c, IRRepeatNode) and c.filter_condition is not None
        for c in flow_children
    )
    filtered_spacing: str | None = None
    all_filtered_repeaters = bool(flow_children) and all(
        isinstance(c, IRRepeatNode) and c.filter_condition is not None
        for c in flow_children
    )
    if has_filtered_repeater:
        spacing_prop = next((p for p in layout_props if p.name == "spacing"), None)
        if spacing_prop is not None and isinstance(spacing_prop.value, str):
            sp_val = spacing_prop.value.strip()
            if sp_val and sp_val not in ("0px", "0", "0.0px") and "?" not in sp_val:
                filtered_spacing = sp_val
                if layout_type == "FlexboxLayout":
                    ctx.diagnostics.append(
                        Diagnostic(
                            level="info",
                            message=(
                                "filtered repeater spacing inside FlexboxLayout is "
                                "approximated using a directional box wrapper"
                            ),
                        )
                    )
                layout_props = [p for p in layout_props if p.name != "spacing"]
                if all_filtered_repeaters:
                    ctx.diagnostics.append(
                        Diagnostic(
                            level="info",
                            message=(
                                "standalone filtered repeater includes one spacing unit of "
                                "trailing padding after the last visible item (0px when empty)"
                            ),
                        )
                    )

    pad_before = "padding-left" if is_row else "padding-top"
    pad_after = "padding-right" if is_row else "padding-bottom"
    wrap_el = "HorizontalLayout" if is_row else "VerticalLayout"
    seen_preceding_item = False

    def _wrap_with_leading_gap(
        nodes: list[SlintNode | SlintComment | SlintSlot],
        gap_val: str,
        *,
        is_conditional: bool = False,
    ) -> list[SlintNode | SlintComment | SlintSlot]:
        if is_conditional:
            out_c: list[SlintNode | SlintComment | SlintSlot] = []
            for n in nodes:
                if isinstance(n, SlintNode) and n.condition is not None:
                    cond_s = n.condition
                    n.condition = None
                    out_c.append(
                        SlintNode(
                            element=wrap_el,
                            condition=cond_s,
                            properties=[SlintProperty(pad_before, gap_val, "raw")],
                            children=[n],
                        )
                    )
                else:
                    out_c.append(n)
            return out_c
        return [
            SlintNode(
                element=wrap_el,
                properties=[SlintProperty(pad_before, gap_val, "raw")],
                children=nodes,
            )
        ]

    for idx, child in enumerate(flow_children):
        if not isinstance(child, IRNode):
            is_filt_rep = (
                isinstance(child, IRRepeatNode) and child.filter_condition is not None
            )
            if is_filt_rep and filtered_spacing is not None:
                use_prop = pad_before if seen_preceding_item else pad_after
                rendered_rep = converter._convert_child(
                    child,
                    ctx,
                    parent_layout=layout_type,
                    parent_spacing=filtered_spacing,
                    parent_spacing_prop=use_prop,
                )
                built_children.extend(rendered_rep)
            else:
                rendered_other = converter._convert_child(
                    child, ctx, parent_layout=layout_type
                )
                if filtered_spacing is not None and seen_preceding_item:
                    built_children.extend(
                        _wrap_with_leading_gap(
                            rendered_other,
                            filtered_spacing,
                            is_conditional=(child.__class__.__name__ == "IRConditionalNode"),
                        )
                    )
                else:
                    built_children.extend(rendered_other)
                seen_preceding_item = True
            continue
        rendered = converter._convert_node(child, ctx)
        if not rendered:
            continue
        child_resp = translate_responsive(child, ctx)
        rendered, child_base_grow, child_resp_grows = apply_flex_child_props(converter, 
            child,
            rendered,
            is_row,
            container_align,
            ctx,
            child_resp=child_resp,
            container_dir_flips=dir_flips,
            container_align_overrides=align_overrides,
        )
        if child_base_grow:
            has_base_growing_child = True
        for gc in child_resp_grows:
            if gc not in resp_growing_conds:
                resp_growing_conds.append(gc)

        if filtered_spacing is not None:
            if seen_preceding_item:
                rendered = _wrap_with_leading_gap(rendered, filtered_spacing)
            seen_preceding_item = True

        if use_space_between_for_auto and idx == 1:
            built_children.extend(rendered)
            continue

        if is_row:
            ml_auto = child.styles.get("margin-left") == "auto"
            mr_auto = child.styles.get("margin-right") == "auto"
            if ml_auto and not mr_auto:
                clear_conds = _margin_auto_clear_conditions(
                    child_resp, "margin-left"
                )
                spacer = SlintNode(
                    element="Rectangle",
                    properties=[SlintProperty("horizontal-stretch", "1", "raw")],
                    inline=True,
                    condition=(
                        f"!({' || '.join(clear_conds)})" if clear_conds else None
                    ),
                )
                has_main_spacer = True
                built_children.append(spacer)
            built_children.extend(rendered)
            if mr_auto and not ml_auto:
                clear_conds = _margin_auto_clear_conditions(
                    child_resp, "margin-right"
                )
                spacer = SlintNode(
                    element="Rectangle",
                    properties=[SlintProperty("horizontal-stretch", "1", "raw")],
                    inline=True,
                    condition=(
                        f"!({' || '.join(clear_conds)})" if clear_conds else None
                    ),
                )
                has_main_spacer = True
                built_children.append(spacer)
        else:
            mt_auto = child.styles.get("margin-top") == "auto"
            mb_auto = child.styles.get("margin-bottom") == "auto"
            if mt_auto and not mb_auto:
                clear_conds = _margin_auto_clear_conditions(
                    child_resp, "margin-top"
                )
                spacer = SlintNode(
                    element="Rectangle",
                    properties=[SlintProperty("vertical-stretch", "1", "raw")],
                    inline=True,
                    condition=(
                        f"!({' || '.join(clear_conds)})" if clear_conds else None
                    ),
                )
                has_main_spacer = True
                built_children.append(spacer)
            built_children.extend(rendered)
            if mb_auto and not mt_auto:
                clear_conds = _margin_auto_clear_conditions(
                    child_resp, "margin-bottom"
                )
                spacer = SlintNode(
                    element="Rectangle",
                    properties=[SlintProperty("vertical-stretch", "1", "raw")],
                    inline=True,
                    condition=(
                        f"!({' || '.join(clear_conds)})" if clear_conds else None
                    ),
                )
                has_main_spacer = True
                built_children.append(spacer)

    if use_space_between_for_auto and auto_space_between_expr is not None:
        layout_props.append(
            SlintProperty("alignment", auto_space_between_expr, "raw")
        )

    layout_node = SlintNode(
        element=layout_type,
        properties=layout_props,
        children=built_children,
    )
    return layout_node, has_main_spacer, has_base_growing_child, resp_growing_conds


def apply_flex_main_axis_alignment(
    layout_node: SlintNode,
    is_row: bool,
    has_main_spacer: bool,
    has_base_growing_child: bool,
    resp_growing_conds: list[str],
    has_wrap: bool,
    is_scrollable: bool,
    styles: dict[str, str],
) -> None:
    # Align main axis for CSS flex-start / flex-grow semantics:
    # - FlexboxLayout defaults to `start`; emit `stretch` only when items grow
    #   (or `cond ? stretch : start` when growth is conditional, avoiding Taffy's
    #   all-zero-stretch fallback).
    # - HorizontalLayout / VerticalLayout default to `stretch`; emit `start` when
    #   no item grows (or `cond ? stretch : start` for conditional growth).
    if (
        layout_node.element in ("HorizontalLayout", "VerticalLayout", "FlexboxLayout")
        and layout_node.children
    ):
        has_explicit_alignment = any(
            p.name == "alignment" for p in layout_node.properties
        )
        main_stretch = "horizontal-stretch" if is_row else "vertical-stretch"
        child_nodes = [c for c in layout_node.children if isinstance(c, SlintNode)]
        has_static_grow = (
            has_main_spacer
            or has_base_growing_child
            or any(
                (sv := _get_prop_value(c, main_stretch)) is not None
                and "?" not in sv
                and sv not in ("0", "0.0")
                for c in child_nodes
            )
        )
        if not resp_growing_conds:
            # Pick up conditional growth generated from responsive-only width/height: 100%.
            for c in child_nodes:
                sv = _get_prop_value(c, main_stretch)
                if sv and "?" in sv and ": 0" in sv:
                    m = re.match(r"^(.+?)\s*\?", sv)
                    if m and m.group(1).strip() not in resp_growing_conds:
                        resp_growing_conds.append(m.group(1).strip())

        def _pin_non_growing() -> None:
            for c in child_nodes:
                if _get_prop_value(c, main_stretch) is None and c.element != "Text":
                    _set_or_replace_prop(
                        c, SlintProperty(main_stretch, "0", "raw")
                    )

        if layout_node.element == "FlexboxLayout":
            if has_static_grow:
                _set_or_replace_prop(
                    layout_node, SlintProperty("alignment", "stretch", "raw")
                )
                _pin_non_growing()
            elif not has_explicit_alignment and resp_growing_conds:
                cond_expr = " || ".join(resp_growing_conds)
                _set_or_replace_prop(
                    layout_node,
                    SlintProperty("alignment", f"{cond_expr} ? stretch : start", "raw"),
                )
                _pin_non_growing()
        elif not has_explicit_alignment:
            if has_static_grow:
                _pin_non_growing()
            elif resp_growing_conds:
                cond_expr = " || ".join(resp_growing_conds)
                _set_or_replace_prop(
                    layout_node,
                    SlintProperty("alignment", f"{cond_expr} ? stretch : start", "raw"),
                )
                _pin_non_growing()
            elif layout_node.element == "HorizontalLayout":
                layout_node.properties.append(
                    SlintProperty("alignment", "start", "raw")
                )
            else:
                has_stretchable_child = any(
                    c.element not in _NON_STRETCH_VERTICAL_LEAVES
                    for c in child_nodes
                )
                has_v_constraint = is_scrollable or any(
                    k in styles
                    for k in ("height", "min-height", "max-height", "vertical-stretch")
                )
                if has_stretchable_child or has_v_constraint:
                    layout_node.properties.append(
                        SlintProperty("alignment", "start", "raw")
                    )
