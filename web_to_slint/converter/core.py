from __future__ import annotations

from dataclasses import replace

from ..ir import (
    ConversionStrategy,
    Diagnostic,
    IRChild,
    IRComponent,
    IRComponentInstance,
    IRConditionalNode,
    IRDocument,
    IRFunctionDecl,
    IRNode,
    IRRepeatNode,
    IRSlotNode,
    IRType,
    IRVarRefExpr,
)
from ..registry import Registry
from .actions import format_action_body, lower_actions
from .ast import (
    RECTANGLE_ONLY_PROPS,
    SlintComment,
    SlintComponent,
    SlintDocument,
    SlintFunction,
    SlintHandler,
    SlintNode,
    SlintProperty,
    SlintPropertyDecl,
    SlintSlot,
    SlintStruct,
    SlintStructField,
    _STRETCH_PROPS,
    _WINDOW_SIZING_PROPS,
    _WRAPPER_BOX_PROPS,
    _build_ternary,
    _get_prop_value,
    _set_or_replace_prop,
    _subtree_references_root_size,
)
from .context import (
    DEFAULT_MIN_WINDOW_HEIGHT,
    DEFAULT_MIN_WINDOW_WIDTH,
    DEFAULT_PREFERRED_WINDOW_HEIGHT,
    DEFAULT_PREFERRED_WINDOW_WIDTH,
    WindowConstraints,
    _ConvertContext,
    _UnsetType,
    _format_window_dim,
    _is_percent,
)
from .expressions import ir_type_to_slint, resolve_static_iterable
from .helpers import _HELPER_COMPONENTS
from .layout import (
    _has_wrapping_flex_descendant,
    _map_cross_align_value,
    _map_flex_wrap_value,
    apply_flex_main_axis_alignment,
    build_flex_or_box_layout,
    build_wrapping_grid_fallback,
    convert_grid_container,
    convert_grid_with_non_ir_children,
    convert_table,
    convert_table_cell,
    convert_table_row,
    wrap_scrollable_container,
)
from .optimizer import (
    _collect_referenced_node_props,
    _eliminate_redundant_properties_in_tree,
    _eliminate_redundant_props_for_element,
)
from .reactive import (
    attach_generic_events,
    build_scope_declarations,
    collect_exported_structs,
    convert_component_instance,
    convert_conditional_node,
    convert_repeat_node,
)
from .sizing import (
    _is_definite_length,
    _is_intrinsic_keyword,
    _reconcile_dimension_constraints,
    _sanitize_layout_child_sizing,
)
from .styles import (
    apply_dynamic_attributes,
    apply_dynamic_styles,
    apply_margin_wrapper,
    apply_relative_offset,
    build_side_borders,
    collect_css_props,
    convert_positioned_overlay,
    emit_style_diagnostics,
    position_overlay,
    has_effective_surface,
    strip_noop_surface_props,
    translate_responsive,
)
from .symbols import _ComponentScope, _DocSymbols
from .viewport import anchor_component_overlays, connect_viewport_inputs, take_fixed_overlays
from .widgets import (
    convert_decorated,
    convert_fieldset,
    convert_link,
    convert_list,
    convert_select,
    convert_simple_element,
    convert_svg,
    convert_text_node,
)
from ..css import INHERITED_PROPERTIES, parse_px


class SlintConverter:
    def __init__(
        self,
        registry: Registry | None = None,
        window_constraints: WindowConstraints | None = None,
    ):
        self.registry = registry or Registry()
        self.window_constraints = window_constraints

    def _convert_children(
        self, node: IRNode, ctx: _ConvertContext, parent_layout: str = "VerticalLayout"
    ) -> list[SlintNode | SlintComment | SlintSlot]:
        result: list[SlintNode | SlintComment | SlintSlot] = []
        for child in node.children:
            result.extend(self._convert_child(child, ctx, parent_layout=parent_layout))
        return result

    def _convert_child(
        self,
        child: IRChild,
        ctx: _ConvertContext,
        parent_layout: str = "VerticalLayout",
        parent_spacing: str | None = None,
        parent_spacing_prop: str | None = None,
    ) -> list[SlintNode | SlintComment | SlintSlot]:
        if isinstance(child, IRNode):
            if child.styles.get("position") in ("fixed", "absolute"):
                return convert_positioned_overlay(self, child, ctx)
            return self._convert_node(child, ctx)
        if isinstance(child, IRSlotNode):
            return [SlintSlot()]
        if isinstance(child, IRConditionalNode):
            return convert_conditional_node(
                self, child, ctx, parent_layout=parent_layout
            )
        if isinstance(child, IRRepeatNode):
            return convert_repeat_node(
                self,
                child,
                ctx,
                parent_layout=parent_layout,
                parent_spacing=parent_spacing,
                parent_spacing_prop=parent_spacing_prop,
            )
        if isinstance(child, IRComponentInstance):
            rendered = convert_component_instance(self, child, ctx, parent_layout=parent_layout)
            styles = self._placement_styles(child, ctx)
            if styles.get("position") in ("absolute", "fixed") and rendered and isinstance(rendered[0], SlintNode):
                position_overlay(rendered[0], styles)
            return rendered
        return []

    @staticmethod
    def _placement_styles(child: IRChild, ctx: _ConvertContext) -> dict[str, str]:
        if isinstance(child, IRComponentInstance):
            definition = ctx.symbols.component_defs.get(child.component_name) if ctx.symbols else None
            return {**(definition.root.styles if definition else {}), **child.styles}
        return child.styles if isinstance(child, IRNode) else {}

    def _partition_positioned(
        self, child: IRChild, ctx: _ConvertContext,
    ) -> tuple[list[IRChild], list[IRChild]]:
        if isinstance(child, IRConditionalNode):
            flow, overlays = [], []
            for then, branch in ((True, child.then_children), (False, child.else_children)):
                for item in branch:
                    normal, positioned = self._partition_positioned(item, ctx)
                    for source, target in ((normal, flow), (positioned, overlays)):
                        for sub in source:
                            target.append(IRConditionalNode(
                                condition=child.condition,
                                then_children=[sub] if then else [],
                                else_children=[] if then else [sub],
                            ))
            return (flow, overlays) if overlays else ([child], [])
        if isinstance(child, IRRepeatNode):
            flow, overlays = self._partition_positioned(child.template, ctx)
            if overlays and not flow:
                return [], [child]
        if self._placement_styles(child, ctx).get("position") in ("absolute", "fixed"):
            return [], [child]
        return [child], []

    def _convert_container(
        self,
        node: IRNode,
        ctx: _ConvertContext,
        skip_paint: bool = False,
        responsive: list[tuple[str, dict[str, str]]] | None = None,
        attach_events: bool = True,
    ) -> list[SlintNode | SlintComment]:
        prev_form_submit = ctx.active_form_submit
        if node.tag == "form" and node.events.get("submit"):
            ctx.active_form_submit = node.events["submit"]
        try:
            return self._convert_container_impl(
                node,
                ctx,
                skip_paint=skip_paint,
                responsive=responsive,
                attach_events=attach_events,
            )
        finally:
            ctx.active_form_submit = prev_form_submit

    def _convert_container_impl(
        self,
        node: IRNode,
        ctx: _ConvertContext,
        skip_paint: bool = False,
        responsive: list[tuple[str, dict[str, str]]] | None = None,
        attach_events: bool = True,
    ) -> list[SlintNode | SlintComment]:
        styles = node.styles
        resp = responsive if responsive is not None else translate_responsive(node, ctx)

        # Overflow handling (shorthand + per-axis).
        overflow = styles.get("overflow", "")
        overflow_x = styles.get("overflow-x", overflow)
        overflow_y = styles.get("overflow-y", overflow)
        is_scrollable = overflow_x in ("scroll", "auto") or overflow_y in ("scroll", "auto")

        paint_props = (
            []
            if skip_paint
            else collect_css_props(self.registry, 
                styles, "paint", responsive=resp, ctx=ctx, tag_name=node.tag
            )
        )
        if not skip_paint and not is_scrollable and (
            overflow == "hidden" or overflow_x == "hidden" or overflow_y == "hidden"
        ):
            paint_props.append(SlintProperty("clip", "true", "raw"))

        # Positioned children do not participate in flow, including conditional
        # JSX branches and instances whose component root defines the position.
        flow_children: list[IRChild] = []
        overlay_children: list[IRChild] = []
        max_flow_z = 0
        for child in node.children:
            flow, overlays = self._partition_positioned(child, ctx)
            flow_children.extend(flow)
            overlay_children.extend(overlays)
            for item in flow:
                if isinstance(item, IRNode):
                    try:
                        max_flow_z = max(max_flow_z, int(float(item.styles.get("z-index", "0"))))
                    except ValueError:
                        pass

        # Fallback for directly constructed IR containers carrying text without children.
        if not node.children and (node.text or node.dynamic_text is not None):
            inh_keys = INHERITED_PROPERTIES | {"text-transform"}
            text_node_styles = {k: v for k, v in styles.items() if k in inh_keys}
            text_node_resp = [
                (cond, {k: v for k, v in rstyles.items() if k in inh_keys})
                for cond, rstyles in node.responsive_styles
                if any(k in inh_keys for k in rstyles)
            ]
            flow_children.append(
                IRNode(
                    tag="#text",
                    role="text_node",
                    strategy=ConversionStrategy.DIRECT,
                    attributes={},
                    styles=text_node_styles,
                    text=node.text,
                    children=[],
                    responsive_styles=text_node_resp,
                    dynamic_text=node.dynamic_text,
                )
            )

        # Propagate definite/indefinite parent dimension context to descendants.
        prev_def_w = ctx.parent_definite_width
        prev_def_h = ctx.parent_definite_height
        display = styles.get("display", "")
        if skip_paint:
            child_def_w = True
            child_def_h = prev_def_h or _is_definite_length(styles.get("height"), False)
        else:
            child_def_w = _is_definite_length(styles.get("width"), prev_def_w) or (
                prev_def_w and display != "inline-flex"
            )
            child_def_h = _is_definite_length(styles.get("height"), prev_def_h)
        ctx.parent_definite_width = child_def_w
        ctx.parent_definite_height = child_def_h

        # Handle align-items: baseline approximation (not in Slint CrossAxisAlignment).
        layout_props = collect_css_props(self.registry, styles, "layout", responsive=resp)
        if styles.get("align-items", "").strip().lower() == "baseline":
            ctx.diagnostics.append(
                Diagnostic(
                    level="info",
                    message=f"align-items: baseline approximated as start on <{node.tag}>",
                    tag=node.tag,
                )
            )
            if not any(p.name == "cross-axis-alignment" for p in layout_props):
                layout_props.append(
                    SlintProperty("cross-axis-alignment", "start", "raw")
                )
        is_flex = display in ("flex", "inline-flex") or any(
            rs.get("display") in ("flex", "inline-flex") for _, rs in resp
        )
        default_dir = "row" if display in ("flex", "inline-flex") else "column"
        direction = styles.get("flex-direction", default_dir)
        is_grid = display == "grid"
        is_row = direction in ("row", "row-reverse") and not is_grid
        is_reverse = direction in ("row-reverse", "column-reverse")

        # Detect responsive flex-direction changes and flex-wrap usage.
        dir_flips = [
            (cond, rs["flex-direction"])
            for cond, rs in resp
            if "flex-direction" in rs and rs["flex-direction"] != direction
        ]
        flex_wrap = styles.get("flex-wrap", "nowrap").strip().lower()
        wrap_overrides: list[tuple[str, str]] = []
        for cond, rs in resp:
            if "flex-wrap" in rs:
                mapped_rw = _map_flex_wrap_value(rs["flex-wrap"])
                if mapped_rw is not None:
                    wrap_overrides.append((cond, mapped_rw))

        has_wrap = flex_wrap in ("wrap", "wrap-reverse") or any(
            val in ("wrap", "wrap-reverse") for _, val in wrap_overrides
        )
        has_align_content = "align-content" in styles or any(
            "align-content" in rs for _, rs in resp
        )
        has_distinct_gaps = (
            "row-gap" in styles
            and "column-gap" in styles
            and styles["row-gap"] != styles["column-gap"]
        ) or any("row-gap" in rs or "column-gap" in rs for _, rs in resp)

        cross_axis_flip = not is_grid and any(
            (fd in ("row", "row-reverse")) != is_row for _, fd in dir_flips
        )
        # Slint 1.19.1 limitation: a column FlexboxLayout does not propagate its width
        # to a wrapping child FlexboxLayout when computing vertical LayoutInfo, causing
        # wrapped rows to overflow/overlap following siblings. Use GridLayout for a
        # direction-flipping container when a descendant wraps.
        grid_fallback_for_wrapping = (
            cross_axis_flip and _has_wrapping_flex_descendant(node)
        )

        has_dynamic_grid_repeater = False
        if is_grid:
            expanded_grid_children: list[IRChild] = []
            for fc in flow_children:
                if isinstance(fc, IRRepeatNode):
                    static_iter = resolve_static_iterable(fc.iterable, ctx)
                    if static_iter is None:
                        has_dynamic_grid_repeater = True
                        break
                    items_list, _ = static_iter
                    # Keep the original repeaters for unrolling below.
                    expanded_grid_children.append(fc)
                else:
                    expanded_grid_children.append(fc)
            if has_dynamic_grid_repeater:
                ctx.diagnostics.append(
                    Diagnostic(
                        level="info",
                        message=(
                            f"dynamic repeater inside CSS grid <{node.tag}> "
                            "approximated with wrapping FlexboxLayout"
                        ),
                        tag=node.tag,
                    )
                )
                is_grid = False
                is_flex = True
                is_row = True
                flex_wrap = "wrap"
                has_wrap = True

        use_flexbox = not is_grid and not grid_fallback_for_wrapping and is_flex and (
            has_wrap
            or is_reverse
            or bool(dir_flips)
            or has_align_content
            or has_distinct_gaps
        )

        # Normalize layout properties to those supported by the target Slint layout.
        if is_grid or grid_fallback_for_wrapping:
            layout_props = [
                p
                for p in layout_props
                if p.name
                not in ("alignment", "cross-axis-alignment", "cross-axis-line-alignment")
            ]
            if is_grid:
                for unsupported_prop in (
                    "justify-content",
                    "align-items",
                    "align-content",
                    "justify-items",
                    "place-items",
                    "grid-template-areas",
                ):
                    if unsupported_prop in styles:
                        ctx.diagnostics.append(
                            Diagnostic(
                                level="info",
                                message=(
                                    f"{unsupported_prop} on CSS Grid container <{node.tag}> "
                                    "has no direct Slint GridLayout equivalent"
                                ),
                                tag=node.tag,
                            )
                        )
            if grid_fallback_for_wrapping:
                ctx.diagnostics.append(
                    Diagnostic(
                        level="info",
                        message=(
                            f"responsive flex-direction container <{node.tag}> with wrapping "
                            "descendant lowered to GridLayout (Slint 1.19.1 column FlexboxLayout "
                            "height-for-width limitation)"
                        ),
                        tag=node.tag,
                    )
                )
        elif use_flexbox:
            mapped_base_wrap = _map_flex_wrap_value(flex_wrap) or "no-wrap"
            wrap_expr = (
                _build_ternary(mapped_base_wrap, wrap_overrides)
                if wrap_overrides
                else mapped_base_wrap
            )
            dir_expr = _build_ternary(direction, dir_flips) if dir_flips else direction
            layout_props.append(SlintProperty("flex-direction", dir_expr, "raw"))
            layout_props.append(SlintProperty("flex-wrap", wrap_expr, "raw"))
            if has_align_content and not has_wrap:
                ctx.diagnostics.append(
                    Diagnostic(
                        level="info",
                        message=f"align-content on non-wrapping container <{node.tag}> has no effect unless items wrap",
                        tag=node.tag,
                    )
                )
        else:
            has_spacing = any(p.name == "spacing" for p in layout_props)
            if not has_spacing:
                axis_gap = styles.get("column-gap" if is_row else "row-gap")
                if axis_gap:
                    layout_props.append(SlintProperty("spacing", axis_gap, "raw"))
            layout_props = [
                p
                for p in layout_props
                if p.name
                not in ("spacing-horizontal", "spacing-vertical", "cross-axis-line-alignment")
            ]

        align_overrides = [
            (cond, rs["align-items"])
            for cond, rs in resp
            if "align-items" in rs
        ]
        has_main_spacer = False
        has_base_growing_child = False
        resp_growing_conds: list[str] = []


        if is_grid:
            has_grid_non_ir = any(not isinstance(fc, IRNode) for fc in flow_children)
            if has_grid_non_ir:
                layout_node = convert_grid_with_non_ir_children(
                    self, node, flow_children, layout_props, ctx
                )
            else:
                layout_node = convert_grid_container(
                    self, node, flow_children, layout_props, resp, ctx
                )
        elif grid_fallback_for_wrapping:
            layout_node = build_wrapping_grid_fallback(
                self, node, flow_children, layout_props, styles, is_row, dir_flips, ctx
            )
        else:
            layout_type = (
                "FlexboxLayout"
                if use_flexbox
                else ("HorizontalLayout" if is_row else "VerticalLayout")
            )
            container_align = styles.get("align-items")
            (
                layout_node,
                has_main_spacer,
                has_base_growing_child,
                resp_growing_conds,
            ) = build_flex_or_box_layout(
                self,
                flow_children,
                layout_props,
                layout_type,
                is_row,
                container_align,
                dir_flips,
                align_overrides,
                ctx,
            )

        ctx.parent_definite_width = prev_def_w
        ctx.parent_definite_height = prev_def_h

        for child_item in layout_node.children:
            if isinstance(child_item, SlintNode):
                if (
                    layout_node.element == "VerticalLayout"
                    and child_item.element == "Text"
                    and not any(p.name == "width" for p in child_item.properties)
                ):
                    mw_prop = next((p for p in child_item.properties if p.name == "max-width"), None)
                    if mw_prop is not None and isinstance(mw_prop.value, str) and parse_px(mw_prop.value) is not None:
                        if not any(p.name == "preferred-width" for p in child_item.properties):
                            child_item.properties.append(SlintProperty("preferred-width", mw_prop.value, "raw"))
                        if not any(p.name == "min-width" for p in child_item.properties):
                            child_item.properties.append(SlintProperty("min-width", "0px", "raw"))
                        if not any(p.name == "wrap" for p in child_item.properties):
                            child_item.properties.append(SlintProperty("wrap", "word-wrap", "raw"))
                _sanitize_layout_child_sizing(child_item, layout_node.element)
                _reconcile_dimension_constraints(child_item)

        apply_flex_main_axis_alignment(
            layout_node,
            is_row,
            has_main_spacer,
            has_base_growing_child,
            resp_growing_conds,
            has_wrap,
            is_scrollable,
            styles,
        )

        # Build positioned overlay nodes partitioned behind/in-front-of flow layout.
        before_overlays: list[SlintNode | SlintComment] = []
        after_overlays: list[SlintNode | SlintComment] = []
        for child in overlay_children:
            for item in self._convert_child(child, ctx):
                z_val = 0
                if isinstance(item, SlintNode):
                    try:
                        z_val = int(float(_get_prop_value(item, "z") or "0"))
                    except ValueError:
                        pass
                # Auto/zero overlays paint above ordinary flow, but below
                # flow siblings with a positive explicit z-index.
                go_before = z_val < 0 or (z_val == 0 and max_flow_z > 0)
                (before_overlays if go_before else after_overlays).append(item)
        overlay_nodes: list[SlintNode | SlintComment] = [*before_overlays, *after_overlays]
        side_dividers = [] if skip_paint else build_side_borders(styles)

        only_stretch_paint = bool(paint_props) and all(
            p.name in _STRETCH_PROPS for p in paint_props
        )
        only_box_paint = bool(paint_props) and all(
            p.name in _WRAPPER_BOX_PROPS for p in paint_props
        )

        gh_bg = node.state_styles.get("group-hover", {}).get("background")
        if not skip_paint and ctx.group_hover_ta_id and gh_bg:
            base_bg = "transparent"
            bg_idx: int | None = None
            for i_p, p_item in enumerate(paint_props):
                if p_item.name == "background":
                    base_bg = str(p_item.value)
                    bg_idx = i_p
                    break
            gh_bg_expr = f"{ctx.group_hover_ta_id}.has-hover ? {gh_bg} : {base_bg}"
            if bg_idx is not None:
                paint_props[bg_idx] = SlintProperty("background", gh_bg_expr, "raw")
            else:
                paint_props.insert(0, SlintProperty("background", gh_bg_expr, "raw"))

        if is_scrollable:
            return wrap_scrollable_container(
                node,
                layout_node,
                paint_props,
                side_dividers,
                overlay_nodes,
                overflow_x,
                overflow_y,
                is_row,
                only_stretch_paint,
                only_box_paint,
                ctx,
            )

        needs_dyn_surface = any(
            k.strip().lower()
            in ("background", "background-color", "border-color", "border-width", "border-radius")
            for k in node.dynamic_styles
        )
        if not needs_dyn_surface and not side_dividers and not (ctx.group_hover_ta_id and gh_bg):
            if not has_effective_surface(paint_props):
                paint_props = strip_noop_surface_props(paint_props)
                only_stretch_paint = bool(paint_props) and all(
                    p.name in _STRETCH_PROPS for p in paint_props
                )
                only_box_paint = bool(paint_props) and all(
                    p.name in _WRAPPER_BOX_PROPS for p in paint_props
                )
        if only_stretch_paint and not side_dividers and not overlay_nodes and not needs_dyn_surface:
            for p in paint_props:
                _set_or_replace_prop(layout_node, p)
            result_container: list[SlintNode | SlintComment] = [layout_node]
        elif paint_props or side_dividers or overlay_nodes or needs_dyn_surface:
            result_container = [
                SlintNode(
                    element="Rectangle",
                    properties=paint_props,
                    children=[*before_overlays, layout_node, *side_dividers, *after_overlays],
                )
            ]
        else:
            result_container = [layout_node]

        if node.dynamic_styles and isinstance(result_container[0], SlintNode):
            apply_dynamic_styles(node, result_container[0], ctx)
        if node.events and attach_events and isinstance(result_container[0], SlintNode):
            result_container = attach_generic_events(node, result_container, ctx)
        return result_container

    def _convert_node(
        self,
        node: IRNode,
        ctx: _ConvertContext,
        _positioned: bool = False,
    ) -> list[SlintNode | SlintComment]:
        if node.role == "text_node":
            return convert_text_node(self, node, ctx)
        if node.styles.get("position") == "sticky":
            ctx.diagnostics.append(Diagnostic(
                level="info", message=f"position: sticky on <{node.tag}> rendered in normal flow", tag=node.tag,
            ))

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

        if node.tag == "svg":
            svg_nodes = convert_svg(node, ctx, responsive=translate_responsive(node, ctx))
            if svg_nodes is not None:
                return svg_nodes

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

        resp = translate_responsive(node, ctx)

        # Handle display: none (unconditional or conditional across @media).
        base_display = node.styles.get("display", "")
        condition: str | None = None
        if base_display == "none":
            shown_conds = [
                cond for cond, rs in resp if "display" in rs and rs["display"] != "none"
            ]
            if not shown_conds:
                return []
            condition = " || ".join(shown_conds)
        else:
            hidden_conds = [cond for cond, rs in resp if rs.get("display") == "none"]
            if hidden_conds:
                condition = f"!({' || '.join(hidden_conds)})"

        emit_style_diagnostics(node, ctx)

        role = node.role
        out: list[SlintNode | SlintComment] = []
        if role == "container":
            out = self._convert_container(node, ctx, responsive=resp)
        elif role == "text":
            out = convert_simple_element(self, 
                node,
                {**spec, "slint": "Text", "text_prop": "text"},
                ctx,
                responsive=resp,
            )
        elif role == "decorated":
            out = convert_decorated(self, node, spec, responsive=resp, ctx=ctx)
        elif role == "link":
            out = convert_link(self, node, ctx, responsive=resp)
        elif role == "list":
            out = convert_list(self, node, spec, ctx, responsive=resp)
        elif role == "list_item":
            out = self._convert_container(node, ctx, responsive=resp)
        elif role == "select":
            out = convert_select(self, node, ctx, responsive=resp)
        elif role == "fieldset":
            out = convert_fieldset(self, node, ctx)
        elif role == "table":
            out = convert_table(self, node, ctx, responsive=resp)
        elif role == "table_group":
            return self._convert_children(node, ctx)
        elif role == "table_row":
            out = convert_table_row(self, node, ctx)
        elif role == "table_cell":
            out = convert_table_cell(self, node, ctx, responsive=resp)
        elif role == "input":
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
            out = convert_simple_element(self, node, input_spec, ctx, responsive=resp)
        elif role in ("widget", "media", "void"):
            out = convert_simple_element(self, node, spec, ctx, responsive=resp)

        if not out:
            return []

        # Ensure widget/input elements receive dynamic attributes, styles, and events.
        if (
            node.role not in ("container", "table_group")
            and isinstance(out[0], SlintNode)
        ):
            target_for_attrs = out[0]
            # If wrapped in Rectangle for surface/rich button, prefer inner widget only if no direct attrs.
            if node.dynamic_attributes:
                apply_dynamic_attributes(node, target_for_attrs, ctx)
            if (
                target_for_attrs.element == "WebSelect"
                and "value" in node.dynamic_attributes
                and not any(ev.strip().lower() == "change" for ev in node.events)
            ):
                val_attr = node.dynamic_attributes["value"]
                if (
                    isinstance(val_attr, IRVarRefExpr)
                    and val_attr.scope == "state"
                    and not val_attr.field_path
                    and ctx.scope is not None
                ):
                    resolved_val = ctx.scope.resolve_member("state", val_attr.name)
                    if resolved_val is not None:
                        target_for_attrs.handlers.append(
                            SlintHandler(
                                name="selected(val)",
                                body=f"root.{resolved_val[0]} = val;",
                            )
                        )
                        ctx.mutated_properties.add(resolved_val[0])
            if node.dynamic_styles:
                apply_dynamic_styles(node, target_for_attrs, ctx)
            if node.events and not (
                node.tag == "button"
                and node.children
                and any(
                    not isinstance(c, IRNode) or c.role != "text_node"
                    for c in node.children
                )
            ):
                out = attach_generic_events(node, out, ctx)

            if ctx.active_form_submit and isinstance(out[0], SlintNode):
                target_el = out[0].element
                btn_type = (node.attributes.get("type") or "").strip().lower()
                is_submit_btn = (
                    (node.tag == "button" and btn_type not in ("button", "reset"))
                    or (node.tag == "input" and btn_type == "submit")
                )
                if is_submit_btn:
                    sub_stmts = lower_actions(ctx.active_form_submit, ctx)
                    if sub_stmts:
                        sub_body = format_action_body(sub_stmts)
                        click_target: SlintNode | None = None
                        if target_el in ("Button", "WebButton", "TouchArea"):
                            click_target = out[0]
                        elif target_el == "Rectangle":
                            click_target = next(
                                (
                                    c
                                    for c in out[0].children
                                    if isinstance(c, SlintNode) and c.element == "TouchArea"
                                ),
                                None,
                            )
                            if click_target is None:
                                click_target = SlintNode(
                                    element="TouchArea",
                                    properties=[SlintProperty("mouse-cursor", "pointer", "raw")],
                                )
                                out[0].children.append(click_target)
                        if click_target is not None:
                            existing = next(
                                (h for h in click_target.handlers if h.name == "clicked"),
                                None,
                            )
                            if existing is not None:
                                existing.body = f"{existing.body}\n{sub_body}"
                            else:
                                click_target.handlers.append(
                                    SlintHandler(name="clicked", body=sub_body)
                                )
                elif target_el in ("LineEdit", "WebTextInput") and node.tag == "input":
                    sub_stmts = lower_actions(ctx.active_form_submit, ctx)
                    if sub_stmts:
                        sub_body = format_action_body(sub_stmts)
                        existing_acc = next(
                            (
                                h
                                for h in out[0].handlers
                                if h.name in ("accepted", "accepted(text)")
                            ),
                            None,
                        )
                        if existing_acc is not None:
                            existing_acc.body = f"{existing_acc.body}\n{sub_body}"
                        else:
                            acc_name = "accepted(text)"
                            out[0].handlers.append(
                                SlintHandler(name=acc_name, body=sub_body)
                            )

        if not _positioned:
            if node.styles.get("position") == "relative":
                out = apply_relative_offset(self.registry, node, out)
            out = apply_margin_wrapper(self.registry, node, out)

        if isinstance(out[0], SlintNode):
            _reconcile_dimension_constraints(out[0])

        if condition and isinstance(out[0], SlintNode):
            out[0].condition = condition

        return out

    def _convert_component(
        self,
        ir_comp: IRComponent,
        symbols: _DocSymbols,
        shared_imports: set[str],
        shared_helpers: set[str],
        diagnostics: list[Diagnostic],
        *,
        web_root: object | None = None,
        public_dir: object | None = None,
        base_url: str = "/",
    ) -> SlintComponent:
        scope = symbols.component_scopes[ir_comp.name]
        slint_name = symbols.component_names[ir_comp.name]
        comp_ctx = _ConvertContext(
            imports=shared_imports,
            callbacks=set(),
            diagnostics=diagnostics,
            helpers=shared_helpers,
            symbols=symbols,
            scope=scope,
            parent_definite_width=True,
            parent_definite_height=_is_definite_length(
                ir_comp.root.styles.get("height"), False
            ),
            web_root=web_root,
            public_dir=public_dir,
            base_url=base_url,
        )
        prop_decls, cb_lines = build_scope_declarations(
            scope,
            ir_comp.props,
            ir_comp.state,
            ir_comp.derived,
            ir_comp.constants,
            ir_comp.callbacks,
            comp_ctx,
        )
        root = ir_comp.root
        positioned = root.styles.get("position") in ("absolute", "fixed")
        if positioned:
            # The instance owns placement. Its definition only supplies the content and paint.
            insets = {"top", "right", "bottom", "left"}
            root = replace(
                root,
                styles={name: val for name, val in root.styles.items() if name not in insets},
                responsive_styles=[
                    (cond, {name: val for name, val in styles.items() if name not in insets})
                    for cond, styles in root.responsive_styles
                ],
            )
        comp_children = self._convert_node(root, comp_ctx, _positioned=positioned)
        comp_callbacks = sorted(set(cb_lines) | comp_ctx.callbacks)
        comp_handlers: list[SlintHandler] = []
        if ir_comp.init_actions:
            init_stmts = lower_actions(ir_comp.init_actions, comp_ctx)
            if init_stmts:
                comp_handlers.append(
                    SlintHandler(name="init", body=format_action_body(init_stmts))
                )

        comp_handlers.extend(_convert_property_changes(ir_comp.property_changes, comp_ctx))

        inherits: str | None = None
        comp_props: list[SlintProperty] = []
        if (
            len(comp_children) == 1
            and isinstance(comp_children[0], SlintNode)
            and comp_children[0].element == "Rectangle"
            and comp_children[0].condition is None
            and comp_children[0].for_loop is None
            and comp_children[0].node_id is None
        ):
            root_rect = comp_children[0]
            inherits = "Rectangle"
            comp_props = root_rect.properties
            comp_handlers.extend(root_rect.handlers)
            comp_children = root_rect.children

        fixed_overlays = take_fixed_overlays(comp_children)
        anchor_component_overlays(fixed_overlays, comp_props)
        comp_children.extend(fixed_overlays)
        if ir_comp.deferred_init_actions:
            comp_children.append(_convert_deferred_init(ir_comp.deferred_init_actions, comp_ctx))
        protected = _collect_referenced_node_props(comp_children, comp_handlers)
        comp_props = _eliminate_redundant_props_for_element(
            inherits or "Rectangle", comp_props, parent_element=None
        )
        comp_children = _eliminate_redundant_properties_in_tree(
            comp_children,
            parent_element=inherits or "Rectangle",
            protected_by_id=protected,
        )
        return SlintComponent(
            name=slint_name,
            inherits=inherits,
            exported=ir_comp.exported,
            property_decls=prop_decls,
            functions=_convert_functions(ir_comp.functions, comp_ctx),
            callbacks=comp_callbacks,
            properties=comp_props,
            handlers=comp_handlers,
            children=comp_children,
        )

    def convert(
        self,
        ir_doc: IRDocument,
        window_constraints: WindowConstraints | None = None,
    ) -> SlintDocument:
        wc = (
            window_constraints
            if window_constraints is not None
            else (self.window_constraints or WindowConstraints())
        )
        has_reactive = bool(
            ir_doc.structs
            or ir_doc.components
            or ir_doc.state
            or ir_doc.props
            or ir_doc.derived
            or ir_doc.callbacks
            or ir_doc.constants
            or ir_doc.init_actions
            or ir_doc.deferred_init_actions
            or ir_doc.property_changes
            or ir_doc.functions
        )
        symbols = _DocSymbols()
        for ir_struct in ir_doc.structs:
            symbols.register_struct(ir_struct)
        for ir_comp in ir_doc.components:
            symbols.register_component(ir_comp)

        app_scope = _ComponentScope(is_window=True, component_name="App")
        if has_reactive:
            for p in ir_doc.props:
                app_scope.register("prop", p.name, p.value_type, "prop")
            for s in ir_doc.state:
                app_scope.register("state", s.name, s.value_type, "state")
            for d in ir_doc.derived:
                app_scope.register("derived", d.name, d.value_type, "derived")
            for c in ir_doc.constants:
                app_scope.register("const", c.name, c.value_type, "const", const_value=c.value)
            for cb in ir_doc.callbacks:
                app_scope.register("callback", cb.name, IRType.void(), "cb")
            for fn in ir_doc.functions:
                app_scope.register("function", fn.name, fn.return_type, "fn")

        root_height = ir_doc.root.styles.get("height")
        ctx = _ConvertContext(
            imports={"Palette"},
            callbacks=set(),
            diagnostics=list(ir_doc.diagnostics),
            parent_definite_width=True,
            parent_definite_height=_is_definite_length(root_height, False),
            symbols=symbols,
            scope=app_scope,
            web_root=ir_doc.web_root,
            public_dir=ir_doc.public_dir,
            base_url=ir_doc.base_url,
        )

        # Build struct definitions (auto-exporting any transitively reachable from exported APIs).
        exported_struct_names = (
            collect_exported_structs(ir_doc, symbols) if has_reactive else set()
        )
        slint_structs: list[SlintStruct] = []
        for ir_struct in ir_doc.structs:
            s_name = symbols.struct_names[ir_struct.name]
            fmap = symbols.struct_fields[ir_struct.name]
            s_fields = [
                SlintStructField(
                    name=fmap[f.name],
                    slint_type=ir_type_to_slint(f.field_type, ctx),
                )
                for f in ir_struct.fields
            ]
            slint_structs.append(
                SlintStruct(
                    name=s_name,
                    fields=s_fields,
                    exported=ir_struct.name in exported_struct_names,
                )
            )

        # Convert reusable user components before root App.
        slint_components: list[SlintComponent] = []
        for ir_comp in ir_doc.components:
            slint_components.append(
                self._convert_component(
                    ir_comp,
                    symbols,
                    ctx.imports,
                    ctx.helpers,
                    ctx.diagnostics,
                    web_root=ctx.web_root,
                    public_dir=ctx.public_dir,
                    base_url=ctx.base_url,
                )
            )

        app_prop_decls: list[SlintPropertyDecl] = []
        app_cb_lines: list[str] = []
        if has_reactive:
            app_prop_decls, app_cb_lines = build_scope_declarations(
                app_scope,
                ir_doc.props,
                ir_doc.state,
                ir_doc.derived,
                ir_doc.constants,
                ir_doc.callbacks,
                ctx,
            )
            ctx.callbacks.update(app_cb_lines)

        root_resp = translate_responsive(ir_doc.root, ctx)
        body_children = self._convert_container(
            ir_doc.root, ctx, skip_paint=True, responsive=root_resp
        )
        fixed_overlays = take_fixed_overlays(body_children)
        connect_viewport_inputs(slint_components, [*body_children, *fixed_overlays], symbols)
        # When descendants react to root.width/root.height (e.g. @media or vw/vh),
        # decouple the root body layout from Window's intrinsic layoutinfo to break
        # Slint binding loops and keep the window interactively resizable.
        # Wrap scrollable responsive documents in a viewport WebScrollView so mobile
        # viewports (e.g. 390x844) scroll smoothly instead of clipping off-screen.
        is_decoupled_responsive_root = False
        if (
            len(body_children) == 1
            and isinstance(body_children[0], SlintNode)
            and _subtree_references_root_size(body_children)
        ):
            is_decoupled_responsive_root = True
            root_body = body_children[0]
            body_ov = ir_doc.root.styles.get("overflow", "").strip().lower()
            body_ov_y = ir_doc.root.styles.get("overflow-y", body_ov).strip().lower()
            has_full_vh_child = any(
                isinstance(ch, IRNode)
                and (
                    ch.styles.get("min-height", "").replace(" ", "") in ("root.height*1", "100vh")
                    or ch.styles.get("height", "").replace(" ", "") in ("root.height*1", "100vh")
                )
                for ch in ir_doc.root.children
            )
            should_wrap_viewport = (
                body_ov_y != "hidden"
                and root_body.element != "WebScrollView"
                and (body_ov_y in ("auto", "scroll") or has_full_vh_child)
            )
            if should_wrap_viewport:
                ctx.helpers.add("WebScrollView")
                body_children = [
                    SlintNode(
                        element="WebScrollView",
                        properties=[
                            SlintProperty("x", "0px", "raw"),
                            SlintProperty("y", "0px", "raw"),
                            SlintProperty("width", "100%", "raw"),
                            SlintProperty("height", "100%", "raw"),
                            SlintProperty(
                                "horizontal-scrollbar-policy",
                                "ScrollBarPolicy.always-off",
                                "raw",
                            ),
                            SlintProperty(
                                "vertical-scrollbar-policy",
                                "ScrollBarPolicy.as-needed",
                                "raw",
                            ),
                            SlintProperty("horizontal-scrolling-enabled", "false", "raw"),
                            SlintProperty("content-width", "self.visible-width", "raw"),
                        ],
                        children=[root_body],
                    )
                ]
            else:
                _set_or_replace_prop(root_body, SlintProperty("x", "0px", "raw"))
                _set_or_replace_prop(root_body, SlintProperty("y", "0px", "raw"))
                _set_or_replace_prop(root_body, SlintProperty("width", "100%", "raw"))
                _set_or_replace_prop(root_body, SlintProperty("height", "100%", "raw"))

        body_children.extend(fixed_overlays)

        # Window dimensions are responsive inputs; never emit self-referencing bindings.
        window_resp: list[tuple[str, dict[str, str]]] = []
        skipped_root_sizing = False
        for cond, rstyles in root_resp:
            filtered = {
                k: v for k, v in rstyles.items() if k not in _WINDOW_SIZING_PROPS
            }
            if len(filtered) != len(rstyles):
                skipped_root_sizing = True
            if filtered:
                window_resp.append((cond, filtered))
        if skipped_root_sizing:
            ctx.diagnostics.append(
                Diagnostic(
                    level="info",
                    message=(
                        "ignored responsive sizing rules on Window (<body>); "
                        "window dimensions act as responsive inputs"
                    ),
                    tag="body",
                )
            )

        raw_window_props = collect_css_props(self.registry, 
            ir_doc.root.styles, "paint", responsive=window_resp, ctx=ctx, tag_name="body"
        )
        # Map root CSS width/height to preferred-width/preferred-height so Slint Window
        # opens at the authored initial size while staying interactively resizable.
        existing_window_names = {p.name for p in raw_window_props}
        css_constraints: dict[str, str] = {}
        window_props: list[SlintProperty] = []
        for p in raw_window_props:
            if p.name in RECTANGLE_ONLY_PROPS and p.name != "background":
                continue
            val_str = str(p.value) if isinstance(p.value, str) else ""
            if p.name in _WINDOW_SIZING_PROPS and isinstance(p.value, str):
                if (
                    val_str == "auto"
                    or _is_intrinsic_keyword(val_str)
                    or _is_percent(val_str)
                    or "root.width" in val_str
                    or "root.height" in val_str
                ):
                    continue
            if p.name in ("min-width", "min-height", "max-width", "max-height"):
                css_constraints[p.name] = val_str
                continue
            if p.name == "width":
                if "preferred-width" not in existing_window_names:
                    window_props.append(
                        SlintProperty("preferred-width", p.value, p.kind)
                    )
                    existing_window_names.add("preferred-width")
            elif p.name == "height":
                if "preferred-height" not in existing_window_names:
                    window_props.append(
                        SlintProperty("preferred-height", p.value, p.kind)
                    )
                    existing_window_names.add("preferred-height")
            else:
                window_props.append(p)

        # Apply window constraints in priority order:
        #   1. Explicit developer configuration (WindowConstraints)
        #   2. Applicable root-level CSS constraints (<body>)
        #   3. Translator defaults (320px x 240px when use_defaults=True; max-* unrestricted)
        constraint_specs = (
            ("min-width", wc.min_width, DEFAULT_MIN_WINDOW_WIDTH if wc.use_defaults else None),
            ("min-height", wc.min_height, DEFAULT_MIN_WINDOW_HEIGHT if wc.use_defaults else None),
            ("max-width", wc.max_width, None),
            ("max-height", wc.max_height, None),
        )
        resolved_constraints: dict[str, str] = {}
        from_default: set[str] = set()
        for prop_name, explicit_val, default_val in constraint_specs:
            if not isinstance(explicit_val, _UnsetType):
                if explicit_val is not None:
                    resolved_constraints[prop_name] = _format_window_dim(explicit_val)
            elif prop_name in css_constraints:
                resolved_constraints[prop_name] = css_constraints[prop_name]
            elif default_val is not None:
                resolved_constraints[prop_name] = default_val
                from_default.add(prop_name)

        for min_k, max_k in (("min-width", "max-width"), ("min-height", "max-height")):
            if min_k in resolved_constraints and max_k in resolved_constraints:
                min_px = parse_px(resolved_constraints[min_k])
                max_px = parse_px(resolved_constraints[max_k])
                if min_px is not None and max_px is not None and min_px > max_px:
                    if min_k in from_default:
                        dropped_val = resolved_constraints.pop(min_k)
                        ctx.diagnostics.append(
                            Diagnostic(
                                level="info",
                                message=(
                                    f"omitted default window {min_k} ({dropped_val}) because "
                                    f"it exceeds {max_k} ({resolved_constraints[max_k]})"
                                ),
                                tag="body",
                            )
                        )
                    else:
                        ctx.diagnostics.append(
                            Diagnostic(
                                level="warning",
                                message=(
                                    f"window {min_k} ({resolved_constraints[min_k]}) exceeds "
                                    f"{max_k} ({resolved_constraints[max_k]})"
                                ),
                                tag="body",
                            )
                        )

        for prop_name in ("min-width", "min-height", "max-width", "max-height"):
            if prop_name in resolved_constraints:
                window_props.append(
                    SlintProperty(prop_name, resolved_constraints[prop_name], "raw")
                )

        # Resolve preferred-width / preferred-height independently of min/max constraints:
        #   1. Explicit developer configuration (WindowConstraints.preferred_width / preferred_height)
        #   2. Authored root CSS width/height on <body> (already mapped into window_props)
        #   3. Desktop fallback (1280x800) ONLY for decoupled responsive documents when use_defaults=True
        #      (compact/intrinsic-sizing apps remain unconstrained and size to content).
        pref_specs = (
            ("preferred-width", wc.preferred_width, DEFAULT_PREFERRED_WINDOW_WIDTH, "min-width", "max-width"),
            ("preferred-height", wc.preferred_height, DEFAULT_PREFERRED_WINDOW_HEIGHT, "min-height", "max-height"),
        )
        for pref_name, explicit_pref, default_pref, min_k, max_k in pref_specs:
            if not isinstance(explicit_pref, _UnsetType):
                window_props = [p for p in window_props if p.name != pref_name]
                if explicit_pref is not None:
                    window_props.append(
                        SlintProperty(pref_name, _format_window_dim(explicit_pref), "raw")
                    )
            elif (
                pref_name not in existing_window_names
                and is_decoupled_responsive_root
                and wc.use_defaults
            ):
                fallback_px = parse_px(default_pref)
                if fallback_px is not None:
                    min_px = parse_px(resolved_constraints[min_k]) if min_k in resolved_constraints else None
                    max_px = parse_px(resolved_constraints[max_k]) if max_k in resolved_constraints else None
                    if max_px is not None and fallback_px > max_px:
                        fallback_px = max_px
                    if min_px is not None and fallback_px < min_px:
                        fallback_px = min_px
                    val_str = f"{int(fallback_px)}px" if float(fallback_px).is_integer() else f"{fallback_px:g}px"
                else:
                    val_str = default_pref
                window_props.insert(0, SlintProperty(pref_name, val_str, "raw"))
        init_body_stmts = ["Palette.color-scheme = ColorScheme.light;"]
        if has_reactive and ir_doc.init_actions:
            init_body_stmts.extend(lower_actions(ir_doc.init_actions, ctx))
        window_handlers = [
            SlintHandler(
                name="init",
                body=format_action_body(init_body_stmts),
            )
        ]

        window_handlers.extend(_convert_property_changes(ir_doc.property_changes, ctx))
        if ir_doc.deferred_init_actions:
            body_children.append(_convert_deferred_init(ir_doc.deferred_init_actions, ctx))
        protected_app_refs = _collect_referenced_node_props(body_children, window_handlers)
        functions = _convert_functions(ir_doc.functions, ctx)
        grouped_diagnostics = _group_diagnostics(ctx.diagnostics)
        return SlintDocument(
            title=ir_doc.title,
            component_name="App",
            imports=sorted(ctx.imports),
            callbacks=sorted(ctx.callbacks),
            properties=_eliminate_redundant_props_for_element(
                "Window", window_props, parent_element=None
            ),
            handlers=window_handlers,
            children=_eliminate_redundant_properties_in_tree(
                body_children,
                parent_element="Window",
                protected_by_id=protected_app_refs,
            ),
            diagnostics=grouped_diagnostics,
            helper_components=[_HELPER_COMPONENTS[name] for name in sorted(ctx.helpers)],
            structs=slint_structs,
            components=slint_components,
            property_decls=app_prop_decls,
            functions=functions,
        )



def _convert_deferred_init(actions, ctx: _ConvertContext) -> SlintNode:
    # Slint 1.19.1 registers change callbacks after init. A self-stopping
    # Timer schedules the first notification after the component is constructed.
    body = format_action_body(["self.running = false;", *lower_actions(actions, ctx)])
    return SlintNode(
        element="Timer",
        properties=[SlintProperty("interval", "0ms")],
        handlers=[SlintHandler("triggered", body)],
    )


def _convert_property_changes(changes, ctx: _ConvertContext) -> list[SlintHandler]:
    handlers = []
    for change in changes:
        property_ref = ctx.scope.resolve_member("derived", change.property_name) if ctx.scope else None
        if property_ref is not None:
            handlers.append(SlintHandler(
                name=f"changed {property_ref[0]}",
                body=format_action_body(lower_actions(change.actions, ctx)),
            ))
    return handlers


def _group_diagnostics(diagnostics: list[Diagnostic]) -> list[Diagnostic]:
    """Collapse identical non-line-located diagnostics into a single entry with count."""
    out: list[Diagnostic] = []
    index_by_key: dict[tuple[str, str, str | None, str | None], int] = {}
    counts: list[int] = []
    for diag in diagnostics:
        if diag.line is not None:
            out.append(diag)
            counts.append(1)
            continue
        key = (diag.level, diag.message, diag.tag, diag.source)
        prev_idx = index_by_key.get(key)
        if prev_idx is None:
            index_by_key[key] = len(out)
            out.append(diag)
            counts.append(1)
        else:
            counts[prev_idx] += 1
    result: list[Diagnostic] = []
    for diag, cnt in zip(out, counts):
        if cnt > 1:
            result.append(
                Diagnostic(
                    level=diag.level,
                    message=f"{diag.message} ({cnt} occurrences)",
                    tag=diag.tag,
                    source=diag.source,
                    line=diag.line,
                    column=diag.column,
                )
            )
        else:
            result.append(diag)
    return result


def _convert_functions(functions: list[IRFunctionDecl], ctx: _ConvertContext) -> list[SlintFunction]:
    assert ctx.scope is not None
    output = []
    for fn in functions:
        resolved = ctx.scope.resolve_member("function", fn.name)
        assert resolved is not None
        names = {raw: (f"argument-{i + 1}", t) for i, (raw, t) in enumerate(fn.params)}
        output.append(SlintFunction(
            name=resolved[0],
            params=[(name, ir_type_to_slint(t, ctx)) for name, t in names.values()],
            return_type=ir_type_to_slint(fn.return_type, ctx),
            body=format_action_body(lower_actions(fn.body, ctx, event_params=names)),
        ))
    return output
