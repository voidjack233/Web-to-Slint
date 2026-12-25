from __future__ import annotations

from ...ir import Diagnostic, IRNode
from ..ast import (
    SlintComment,
    SlintNode,
    SlintProperty,
    _STRETCH_PROPS,
    _WRAPPER_BOX_PROPS,
    _get_prop_value,
    _set_or_replace_prop,
)
from ..context import _ConvertContext
from ..sizing import _split_top_level_spaces


def wrap_scrollable_container(
    node: IRNode,
    layout_node: SlintNode,
    paint_props: list[SlintProperty],
    side_dividers: list[SlintNode],
    overlay_nodes: list[SlintNode | SlintComment],
    overflow_x: str,
    overflow_y: str,
    is_row: bool,
    only_stretch_paint: bool,
    only_box_paint: bool,
    ctx: _ConvertContext,
) -> list[SlintNode | SlintComment]:
    styles = node.styles
    ctx.helpers.add("WebScrollView")

    def _policy_for_axis(mode: str) -> str:
        if mode == "scroll":
            return "ScrollBarPolicy.always-on"
        if mode == "auto":
            return "ScrollBarPolicy.as-needed"
        return "ScrollBarPolicy.always-off"

    scroll_node = SlintNode(
        element="WebScrollView",
        properties=[
            SlintProperty(
                "horizontal-scrollbar-policy",
                _policy_for_axis(overflow_x),
                "raw",
            ),
            SlintProperty(
                "vertical-scrollbar-policy",
                _policy_for_axis(overflow_y),
                "raw",
            ),
        ],
        children=[layout_node],
    )
    if overflow_x not in ("scroll", "auto"):
        scroll_node.properties.append(
            SlintProperty("horizontal-scrolling-enabled", "false", "raw")
        )
    if overflow_y not in ("scroll", "auto"):
        scroll_node.properties.append(
            SlintProperty("vertical-scrolling-enabled", "false", "raw")
        )

    # CSS-derived scrollbar styling (standard scrollbar-width/color + webkit pseudo-elements).
    sb_width = styles.get("scrollbar-width", "").strip().lower()
    if sb_width == "none":
        _set_or_replace_prop(
            scroll_node,
            SlintProperty(
                "horizontal-scrollbar-policy",
                "ScrollBarPolicy.always-off",
                "raw",
            ),
        )
        _set_or_replace_prop(
            scroll_node,
            SlintProperty(
                "vertical-scrollbar-policy",
                "ScrollBarPolicy.always-off",
                "raw",
            ),
        )
    elif sb_width == "thin":
        _set_or_replace_prop(
            scroll_node, SlintProperty("scrollbar-size", "6px", "raw")
        )

    sb_color = styles.get("scrollbar-color", "").strip()
    if sb_color and sb_color.lower() != "auto":
        parts = _split_top_level_spaces(sb_color)
        if len(parts) >= 2:
            thumb_col, track_col = parts[0], parts[1]
            _set_or_replace_prop(
                scroll_node,
                SlintProperty("scrollbar-thumb-color", thumb_col, "raw"),
            )
            _set_or_replace_prop(
                scroll_node,
                SlintProperty("scrollbar-thumb-hover-color", thumb_col, "raw"),
            )
            _set_or_replace_prop(
                scroll_node,
                SlintProperty("scrollbar-thumb-active-color", thumb_col, "raw"),
            )
            _set_or_replace_prop(
                scroll_node,
                SlintProperty("scrollbar-track-color", track_col, "raw"),
            )

    wk_bar = node.state_styles.get("scrollbar", {})
    wk_size = wk_bar.get("width") or wk_bar.get("height")
    if wk_size and wk_size not in ("auto", "none"):
        _set_or_replace_prop(
            scroll_node, SlintProperty("scrollbar-size", wk_size, "raw")
        )
    wk_track = node.state_styles.get("scrollbar-track", {})
    if "background" in wk_track:
        _set_or_replace_prop(
            scroll_node,
            SlintProperty("scrollbar-track-color", wk_track["background"], "raw"),
        )
    wk_thumb = node.state_styles.get("scrollbar-thumb", {})
    if "background" in wk_thumb:
        _set_or_replace_prop(
            scroll_node,
            SlintProperty("scrollbar-thumb-color", wk_thumb["background"], "raw"),
        )
        _set_or_replace_prop(
            scroll_node,
            SlintProperty(
                "scrollbar-thumb-hover-color", wk_thumb["background"], "raw"
            ),
        )
        _set_or_replace_prop(
            scroll_node,
            SlintProperty(
                "scrollbar-thumb-active-color", wk_thumb["background"], "raw"
            ),
        )
    if "border-radius" in wk_thumb:
        _set_or_replace_prop(
            scroll_node,
            SlintProperty("scrollbar-radius", wk_thumb["border-radius"], "raw"),
        )
    wk_thumb_hover = node.state_styles.get("scrollbar-thumb-hover", {})
    if "background" in wk_thumb_hover:
        _set_or_replace_prop(
            scroll_node,
            SlintProperty(
                "scrollbar-thumb-hover-color", wk_thumb_hover["background"], "raw"
            ),
        )
    wk_thumb_active = node.state_styles.get("scrollbar-thumb-active", {})
    if "background" in wk_thumb_active:
        _set_or_replace_prop(
            scroll_node,
            SlintProperty(
                "scrollbar-thumb-active-color",
                wk_thumb_active["background"],
                "raw",
            ),
        )

    if overflow_x == "hidden" and overflow_y in ("scroll", "auto"):
        scroll_node.properties.append(
            SlintProperty("content-width", "self.visible-width", "raw")
        )
        ctx.diagnostics.append(
            Diagnostic(
                level="info",
                message=f"overflow-x: hidden with overflow-y: {overflow_y} approximated on <{node.tag}>",
                tag=node.tag,
            )
        )
    elif overflow_y in ("scroll", "auto") and overflow_x not in ("scroll", "auto"):
        scroll_node.properties.append(
            SlintProperty("content-width", "self.visible-width", "raw")
        )
    elif overflow_y == "hidden" and overflow_x in ("scroll", "auto"):
        scroll_node.properties.append(
            SlintProperty("content-height", "self.visible-height", "raw")
        )
        ctx.diagnostics.append(
            Diagnostic(
                level="info",
                message=f"overflow-y: hidden with overflow-x: {overflow_x} approximated on <{node.tag}>",
                tag=node.tag,
            )
        )
    elif overflow_x in ("scroll", "auto") and overflow_y not in ("scroll", "auto"):
        scroll_node.properties.append(
            SlintProperty("content-height", "self.visible-height", "raw")
        )

    def _apply_intrinsic_scroll_sizing(
        target_box: SlintNode, inner_scroll: SlintNode
    ) -> None:
        if (
            _get_prop_value(target_box, "height") is None
            and _get_prop_value(target_box, "preferred-height") is None
            and _get_prop_value(target_box, "vertical-stretch") is None
        ):
            max_h = _get_prop_value(target_box, "max-height")
            if max_h is not None:
                bound_h = f"({max_h})" if "?" in max_h else max_h
                _set_or_replace_prop(
                    inner_scroll,
                    SlintProperty(
                        "preferred-height",
                        f"min(self.natural-height, {bound_h})",
                        "raw",
                    ),
                )
                if inner_scroll is not target_box:
                    _set_or_replace_prop(
                        inner_scroll,
                        SlintProperty("max-height", max_h, "raw"),
                    )
            else:
                _set_or_replace_prop(
                    inner_scroll,
                    SlintProperty(
                        "preferred-height", "self.natural-height", "raw"
                    ),
                )
            _set_or_replace_prop(
                target_box, SlintProperty("vertical-stretch", "0", "raw")
            )
            if inner_scroll is not target_box:
                _set_or_replace_prop(
                    inner_scroll,
                    SlintProperty("vertical-stretch", "0", "raw"),
                )

        if (
            overflow_x in ("scroll", "auto")
            and _get_prop_value(target_box, "width") is None
            and _get_prop_value(target_box, "preferred-width") is None
            and _get_prop_value(target_box, "horizontal-stretch") is None
        ):
            max_w = _get_prop_value(target_box, "max-width")
            if max_w is not None:
                bound_w = f"({max_w})" if "?" in max_w else max_w
                _set_or_replace_prop(
                    inner_scroll,
                    SlintProperty(
                        "preferred-width",
                        f"min(self.natural-width, {bound_w})",
                        "raw",
                    ),
                )
                if inner_scroll is not target_box:
                    _set_or_replace_prop(
                        inner_scroll,
                        SlintProperty("max-width", max_w, "raw"),
                    )
                _set_or_replace_prop(
                    target_box,
                    SlintProperty("horizontal-stretch", "0", "raw"),
                )
                if inner_scroll is not target_box:
                    _set_or_replace_prop(
                        inner_scroll,
                        SlintProperty("horizontal-stretch", "0", "raw"),
                    )

        # Propagate inner WebScrollView preferred size onto an outer painted Rectangle
        # so parent layouts respect intrinsic/max-height constraints.
        if inner_scroll is not target_box:
            inner_pref_h = _get_prop_value(inner_scroll, "preferred-height")
            inner_pref_w = _get_prop_value(inner_scroll, "preferred-width")
            if inner_pref_h is not None or inner_pref_w is not None:
                if not inner_scroll.node_id:
                    inner_scroll.node_id = ctx.next_id("scroll")
                if inner_pref_h is not None and _get_prop_value(target_box, "preferred-height") is None:
                    _set_or_replace_prop(
                        target_box,
                        SlintProperty(
                            "preferred-height",
                            f"{inner_scroll.node_id}.preferred-height",
                            "raw",
                        ),
                    )
                if inner_pref_w is not None and _get_prop_value(target_box, "preferred-width") is None:
                    _set_or_replace_prop(
                        target_box,
                        SlintProperty(
                            "preferred-width",
                            f"{inner_scroll.node_id}.preferred-width",
                            "raw",
                        ),
                    )

    if (only_stretch_paint or only_box_paint) and not side_dividers and not overlay_nodes:
        for p in paint_props:
            _set_or_replace_prop(scroll_node, p)
        _apply_intrinsic_scroll_sizing(scroll_node, scroll_node)
        return [scroll_node]
    if paint_props or side_dividers or overlay_nodes:
        outer_rect = SlintNode(
            element="Rectangle",
            properties=paint_props,
            children=[scroll_node, *side_dividers, *overlay_nodes],
        )
        _apply_intrinsic_scroll_sizing(outer_rect, scroll_node)
        return [outer_rect]
    _apply_intrinsic_scroll_sizing(scroll_node, scroll_node)
    return [scroll_node]
