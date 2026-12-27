from __future__ import annotations

import re

from ..css import media_condition_to_slint, parse_px
from ..ir import Diagnostic, IRExpr, IRNode, IRTernaryExpr, IRVarRefExpr
from ..registry import Registry, parse_attr_mapping
from .ast import (
    RECTANGLE_ONLY_PROPS,
    SlintComment,
    SlintHandler,
    SlintNode,
    SlintProperty,
    _LENGTH_LIKE_SLINT_PROPS,
    _PADDING_PROPS,
    _STD_WIDGET_ELEMENTS,
    _STRETCH_PROPS,
    _ZERO_VALUES,
    _build_ternary,
    _get_prop_value,
    _set_or_replace_prop,
    _wrap_preserving_hoisted,
)
from .context import ConverterProtocol, _ConvertContext, _is_percent
from .expressions import lower_expr, lower_expr_as_string
from .sizing import (
    _default_fallback_for_slint_prop,
    _is_intrinsic_keyword,
    _is_nonzero_length,
    _reconcile_dimension_constraints,
    _resolve_percent_for_length,
)


_DROP_SHADOW_PROPS = frozenset(
    {
        "drop-shadow-offset-x",
        "drop-shadow-offset-y",
        "drop-shadow-blur",
        "drop-shadow-color",
    }
)
_RADIUS_PROPS = frozenset(
    {
        "border-radius",
        "border-top-left-radius",
        "border-top-right-radius",
        "border-bottom-right-radius",
        "border-bottom-left-radius",
    }
)


def _is_dynamic_slint_val(val: object) -> bool:
    return isinstance(val, str) and any(
        tok in val for tok in ("?", "root.", "self.", "parent.", ".has-hover")
    )


def has_effective_surface(paint_props: list[SlintProperty]) -> bool:
    """Return True only when paint_props actually paints a visible Rectangle surface.

    Zero/no-op reset properties from CSS preflight (e.g. border-width: 0px,
    border-radius: 0px, background: transparent, clip: false) do not count as
    an effective surface on their own.
    """
    for p in paint_props:
        if p.name in _DROP_SHADOW_PROPS:
            return True
        val = str(p.value).strip() if isinstance(p.value, str) else ""
        low = val.lower()
        if p.name == "background":
            if low and low not in ("transparent", "none"):
                return True
        elif p.name == "border-width":
            if _is_dynamic_slint_val(val) or _is_nonzero_length(val):
                return True
        elif p.name in _RADIUS_PROPS:
            if _is_dynamic_slint_val(val) or _is_nonzero_length(val):
                return True
        elif p.name == "clip":
            if low == "true" or _is_dynamic_slint_val(val):
                return True
    return False


def strip_noop_surface_props(paint_props: list[SlintProperty]) -> list[SlintProperty]:
    """Remove no-op Rectangle surface reset props when no effective surface exists."""
    if has_effective_surface(paint_props):
        return paint_props
    out: list[SlintProperty] = []
    for p in paint_props:
        if p.name in RECTANGLE_ONLY_PROPS:
            continue
        out.append(p)
    return out


def _merge_text_wrap_props(
    props: list[SlintProperty], text_props: list[SlintProperty]
) -> tuple[list[SlintProperty], list[SlintProperty]]:
    """Remove redundant default wrap: no-wrap and duplicate wrap bindings on Text."""
    css_wrap = next((p for p in text_props if p.name == "wrap"), None)
    if css_wrap is None:
        return props, text_props

    # Omit CSS-originated default wrap: no-wrap (Text defaults to no-wrap in Slint)
    # and clear any element-default wrap: word-wrap that it overrides.
    if css_wrap.value == "no-wrap":
        props = [p for p in props if p.name != "wrap"]
        text_props = [p for p in text_props if p.name != "wrap"]
    elif css_wrap.value == "word-wrap" and any(
        p.name == "wrap" and p.value == "word-wrap" for p in props
    ):
        text_props = [p for p in text_props if p.name != "wrap"]
    return props, text_props


_LEADING_DOT_NUM_RE = re.compile(r"(?<![0-9A-Za-z_])([+-]?)\.(\d+)")


def _normalize_leading_dot(val: str) -> str:
    """Slint requires leading zero before decimal point (e.g. .25 -> 0.25)."""
    if "." not in val or val.startswith(('"', "'")):
        return val
    return _LEADING_DOT_NUM_RE.sub(r"\g<1>0.\2", val)


def _apply_text_transform(text: str, transform: str | None) -> str:
    if not transform:
        return text
    low = transform.strip().lower()
    if low == "uppercase":
        return text.upper()
    if low == "lowercase":
        return text.lower()
    if low == "capitalize":
        return text.title()
    return text


def _extract_primary_font(raw_family: str) -> str:
    first = raw_family.split(",", 1)[0].strip()
    if len(first) >= 2 and first[0] == first[-1] and first[0] in ('"', "'"):
        first = first[1:-1]
    return first


def translate_responsive(
    node: IRNode, ctx: _ConvertContext
) -> list[tuple[str, dict[str, str]]]:
    translated: list[tuple[str, dict[str, str]]] = []
    for raw_cond, styles in node.responsive_styles:
        slint_cond = media_condition_to_slint(raw_cond)
        if slint_cond is None:
            if raw_cond not in ctx.warned_media:
                ctx.warned_media.add(raw_cond)
                ctx.diagnostics.append(
                    Diagnostic(
                        level="warning",
                        message=f"unsupported @media condition '{raw_cond}'",
                        tag=node.tag,
                    )
                )
            continue
        translated.append((slint_cond, styles))
    for cond_expr, styles in node.conditional_styles:
        cond_str, _ = lower_expr(cond_expr, ctx, top_level=not isinstance(cond_expr, IRTernaryExpr))
        translated.append((cond_str, styles))
    return translated


def collect_css_props(
    registry: Registry,
    styles: dict[str, str],
    target: str,
    responsive: list[tuple[str, dict[str, str]]] | None = None,
    ctx: _ConvertContext | None = None,
    tag_name: str | None = None,
) -> list[SlintProperty]:
    props: list[SlintProperty] = []
    emitted_slint_names: set[str] = set()

    def _map_value(rule: dict, raw_val: str) -> str | None:
        if "values" in rule:
            return rule["values"].get(raw_val)
        return raw_val

    def _is_invalid_length_keyword(slint_name: str, val: str) -> bool:
        if slint_name not in _LENGTH_LIKE_SLINT_PROPS:
            return False
        low = val.strip().lower()
        if low == "auto" or _is_intrinsic_keyword(low):
            return True
        if slint_name in ("max-width", "max-height", "min-width", "min-height") and low == "none":
            return True
        return False

    def _handle_intrinsic_sizing(
        slint_name: str, raw_val: str, target_props: list[SlintProperty]
    ) -> None:
        low = raw_val.strip().lower()
        is_h = slint_name in ("width", "min-width", "max-width", "preferred-width")
        size_p = "width" if is_h else "height"
        max_p = "max-width" if is_h else "max-height"
        pref_p = "preferred-width" if is_h else "preferred-height"
        stretch_p = "horizontal-stretch" if is_h else "vertical-stretch"
        if slint_name not in (size_p, pref_p):
            if ctx is not None:
                ctx.diagnostics.append(
                    Diagnostic(
                        level="info",
                        message=(
                            f"intrinsic keyword '{raw_val}' on {slint_name} has no direct "
                            f"Slint equivalent on <{tag_name or 'element'}>"
                        ),
                        tag=tag_name,
                    )
                )
            return
        if low == "min-content":
            if is_h:
                if pref_p not in emitted_slint_names:
                    target_props.append(SlintProperty(pref_p, "0px", "raw"))
                    emitted_slint_names.add(pref_p)
                if stretch_p not in emitted_slint_names:
                    target_props.append(SlintProperty(stretch_p, "0", "raw"))
                    emitted_slint_names.add(stretch_p)
        elif low == "max-content":
            if is_h:
                if stretch_p not in emitted_slint_names:
                    target_props.append(SlintProperty(stretch_p, "0", "raw"))
                    emitted_slint_names.add(stretch_p)
                if ctx is not None:
                    ctx.diagnostics.append(
                        Diagnostic(
                            level="info",
                            message=(
                                f"max-content on {slint_name} approximated with "
                                f"{stretch_p}: 0 on <{tag_name or 'element'}>"
                            ),
                            tag=tag_name,
                        )
                    )
        elif low == "fit-content":
            if is_h and stretch_p not in emitted_slint_names:
                target_props.append(SlintProperty(stretch_p, "0", "raw"))
                emitted_slint_names.add(stretch_p)
        elif low.startswith("fit-content(") and low.endswith(")"):
            bound = raw_val.strip()[12:-1].strip()
            if bound == "0":
                bound = "0px"
            if parse_px(bound) is not None:
                if max_p not in emitted_slint_names:
                    target_props.append(SlintProperty(max_p, bound, "raw"))
                    emitted_slint_names.add(max_p)
            elif _is_percent(bound):
                if pref_p not in emitted_slint_names:
                    target_props.append(SlintProperty(pref_p, bound, "raw"))
                    emitted_slint_names.add(pref_p)
                if ctx is not None:
                    ctx.diagnostics.append(
                        Diagnostic(
                            level="info",
                            message=(
                                f"percentage bound in {raw_val} approximated as {pref_p} "
                                f"on <{tag_name or 'element'}> (Slint rejects % on {max_p})"
                            ),
                            tag=tag_name,
                        )
                    )
            if is_h and stretch_p not in emitted_slint_names:
                target_props.append(SlintProperty(stretch_p, "0", "raw"))
                emitted_slint_names.add(stretch_p)

    resp_list = responsive or []
    if styles.get("position") == "sticky":
        # Sticky is rendered in normal flow. Its insets are scroll thresholds,
        # not coordinates for the element assigned a position by its layout.
        insets = {"top", "right", "bottom", "left"}
        styles = {k: v for k, v in styles.items() if k not in insets}
        resp_list = [(cond, {k: v for k, v in rs.items() if k not in insets}) for cond, rs in resp_list]

    for prop, val in styles.items():
        rule = registry.get_css(prop)
        if not rule or rule["target"] != target:
            continue
        mapped = _map_value(rule, val)
        if mapped is None:
            continue
        slint_name = rule["slint"]
        if _is_invalid_length_keyword(slint_name, mapped):
            if _is_intrinsic_keyword(mapped):
                _handle_intrinsic_sizing(slint_name, mapped, props)
            continue
        if (
            slint_name == "height"
            and ctx is not None
            and not ctx.parent_definite_height
            and _is_percent(mapped)
            and mapped.strip() != "100%"
            and not any(prop in rstyles for _, rstyles in resp_list)
        ):
            ctx.diagnostics.append(
                Diagnostic(
                    level="info",
                    message=(
                        f"percentage height '{mapped}' inside indefinite-height parent "
                        f"on <{tag_name or 'element'}> treated as auto"
                    ),
                    tag=tag_name,
                )
            )
            continue
        overrides: list[tuple[str, str]] = []
        for cond, rstyles in resp_list:
            if prop in rstyles:
                rmapped = _map_value(rule, rstyles[prop])
                if rmapped is not None and not _is_invalid_length_keyword(
                    slint_name, rmapped
                ):
                    overrides.append((cond, rmapped))

        if (
            slint_name in ("min-width", "max-width", "min-height", "max-height")
            and _is_percent(mapped)
            and not overrides
        ):
            if mapped.strip() != "100%" and ctx is not None:
                ctx.diagnostics.append(
                    Diagnostic(
                        level="info",
                        message=(
                            f"percentage {slint_name} '{mapped}' has no direct Slint "
                            f"equivalent on <{tag_name or 'element'}>"
                        ),
                        tag=tag_name,
                    )
                )
            continue
        if overrides and slint_name in _LENGTH_LIKE_SLINT_PROPS:
            all_vals = [mapped, *(v for _, v in overrides)]
            has_pct = any(_is_percent(v) for v in all_vals)
            has_non_pct = any(not _is_percent(v) for v in all_vals)
            if has_pct and has_non_pct:
                mapped = _resolve_percent_for_length(mapped, slint_name)
                overrides = [
                    (c, _resolve_percent_for_length(v, slint_name))
                    for c, v in overrides
                ]

        final_val = _build_ternary(mapped, overrides) if overrides else mapped
        if isinstance(final_val, str) and slint_name != "font-family":
            final_val = _normalize_leading_dot(final_val)
        props.append(SlintProperty(slint_name, final_val, "raw"))
        emitted_slint_names.add(slint_name)

    # Handle responsive-only CSS properties that have no base declaration.
    if resp_list:
        seen_extra: set[str] = set()
        for _, rstyles in resp_list:
            for prop in rstyles:
                if prop in styles or prop in seen_extra:
                    continue
                rule = registry.get_css(prop)
                if not rule or rule["target"] != target:
                    continue
                slint_name = rule["slint"]
                if slint_name in emitted_slint_names:
                    continue
                seen_extra.add(prop)
                overrides = []
                for cond, rs in resp_list:
                    if prop in rs:
                        rmapped = _map_value(rule, rs[prop])
                        if rmapped is not None and not _is_invalid_length_keyword(
                            slint_name, rmapped
                        ):
                            overrides.append((cond, rmapped))
                if not overrides:
                    continue
                # Never fabricate a 0px fallback for responsive-only width/height.
                if slint_name in ("width", "height"):
                    if all(v.strip() == "100%" for _, v in overrides):
                        stretch_name = (
                            "horizontal-stretch"
                            if slint_name == "width"
                            else "vertical-stretch"
                        )
                        if stretch_name not in emitted_slint_names:
                            stretch_expr = _build_ternary(
                                "0", [(c, "1") for c, _ in overrides]
                            )
                            props.append(
                                SlintProperty(stretch_name, stretch_expr, "raw")
                            )
                            emitted_slint_names.add(stretch_name)
                    elif ctx is not None:
                        ctx.diagnostics.append(
                            Diagnostic(
                                level="info",
                                message=(
                                    f"skipped responsive-only {slint_name} without base value "
                                    f"on <{tag_name or 'element'}>"
                                ),
                                tag=tag_name,
                            )
                        )
                    continue
                if slint_name in _LENGTH_LIKE_SLINT_PROPS:
                    overrides = [
                        (c, _resolve_percent_for_length(v, slint_name))
                        if _is_percent(v)
                        else (c, v)
                        for c, v in overrides
                    ]
                fallback = _default_fallback_for_slint_prop(slint_name)
                props.append(
                    SlintProperty(
                        slint_name, _build_ternary(fallback, overrides), "raw"
                    )
                )
                emitted_slint_names.add(slint_name)

    return props


def collect_attr_props(
    node: IRNode, attr_map: dict[str, str]
) -> list[SlintProperty]:
    props: list[SlintProperty] = []
    for html_attr, spec in attr_map.items():
        raw_val = node.attributes.get(html_attr)
        if raw_val is None:
            continue
        kind, slint_prop = parse_attr_mapping(spec)
        if kind == "str":
            props.append(SlintProperty(slint_prop, raw_val, "string"))
        elif kind == "image":
            props.append(SlintProperty(slint_prop, raw_val, "image"))
        else:
            props.append(SlintProperty(slint_prop, raw_val, "raw"))
    return props


def emit_style_diagnostics( node: IRNode, ctx: _ConvertContext) -> None:
    styles = node.styles
    if "line-height" in styles:
        ctx.diagnostics.append(
            Diagnostic(
                level="info",
                message=f"line-height ({styles['line-height']}) has no direct Slint equivalent on <{node.tag}>",
                tag=node.tag,
            )
        )
    bstyle = styles.get("border-style", "")
    if bstyle in ("dashed", "dotted", "double"):
        ctx.diagnostics.append(
            Diagnostic(
                level="info",
                message=f"border-style '{bstyle}' approximated as solid border on <{node.tag}>",
                tag=node.tag,
            )
        )
    for side in ("top", "right", "bottom", "left"):
        sstyle = styles.get(f"border-{side}-style", "")
        if sstyle in ("dashed", "dotted", "double"):
            ctx.diagnostics.append(
                Diagnostic(
                    level="info",
                    message=f"border-{side}-style '{sstyle}' approximated as solid divider on <{node.tag}>",
                    tag=node.tag,
                )
            )
    if "box-shadow" in styles:
        raw_shadow = styles["box-shadow"].lower()
        if "inset" in raw_shadow:
            ctx.diagnostics.append(
                Diagnostic(
                    level="info",
                    message=f"inset box-shadow is not natively supported in Slint on <{node.tag}>",
                    tag=node.tag,
                )
            )
        else:
            ctx.diagnostics.append(
                Diagnostic(
                    level="info",
                    message=f"multiple box-shadows approximated using first shadow on <{node.tag}>",
                    tag=node.tag,
                )
            )
    if styles.get("pointer-events", "").strip().lower() == "none":
        ctx.diagnostics.append(
            Diagnostic(
                level="info",
                message=f"pointer-events: none has no direct Slint equivalent on <{node.tag}>",
                tag=node.tag,
            )
        )
    if "backdrop-filter" in styles or "-webkit-backdrop-filter" in styles:
        ctx.diagnostics.append(
            Diagnostic(
                level="info",
                message=f"backdrop-filter is not natively supported in Slint on <{node.tag}>",
                tag=node.tag,
            )
        )
    filt = styles.get("filter", "").lower()
    if "blur(" in filt:
        ctx.diagnostics.append(
            Diagnostic(
                level="info",
                message=f"filter: blur() approximated as soft radial gradient fade on <{node.tag}>",
                tag=node.tag,
            )
        )
    if "scale" in styles and styles["scale"].strip().lower() not in ("none", "1", "1 1"):
        ctx.diagnostics.append(
            Diagnostic(
                level="info",
                message=f"CSS scale transform on <{node.tag}> has no direct Slint equivalent",
                tag=node.tag,
            )
        )
    if "transition" in styles or "transition-property" in styles:
        ctx.diagnostics.append(
            Diagnostic(
                level="info",
                message=f"CSS transitions on <{node.tag}> are ignored (static state used)",
                tag=node.tag,
            )
        )
    if "animation" in styles or "animation-name" in styles:
        if styles.get("animation-name", "").strip().lower() != "none":
            ctx.diagnostics.append(
                Diagnostic(
                    level="info",
                    message=f"CSS animation on <{node.tag}> is not natively translated",
                    tag=node.tag,
                )
            )
    bg_img = styles.get("background-image", "").strip()
    if bg_img and bg_img.lower() != "none":
        ctx.diagnostics.append(
            Diagnostic(
                level="info",
                message=f"CSS background-image pattern on <{node.tag}> is not natively supported in Slint",
                tag=node.tag,
            )
        )


def build_side_borders( styles: dict[str, str]) -> list[SlintNode]:
    dividers: list[SlintNode] = []
    for side in ("top", "right", "bottom", "left"):
        width = styles.get(f"border-{side}-width")
        if not width or not _is_nonzero_length(width):
            continue
        color = styles.get(f"border-{side}-color") or styles.get("border-color") or "#e5e7eb"
        if side == "top":
            props = [
                SlintProperty("y", "0px", "raw"),
                SlintProperty("width", "100%", "raw"),
                SlintProperty("height", width, "raw"),
                SlintProperty("background", color, "raw"),
            ]
        elif side == "bottom":
            props = [
                SlintProperty("y", f"parent.height - {width}", "raw"),
                SlintProperty("width", "100%", "raw"),
                SlintProperty("height", width, "raw"),
                SlintProperty("background", color, "raw"),
            ]
        elif side == "left":
            props = [
                SlintProperty("x", "0px", "raw"),
                SlintProperty("width", width, "raw"),
                SlintProperty("height", "100%", "raw"),
                SlintProperty("background", color, "raw"),
            ]
        else:
            props = [
                SlintProperty("x", f"parent.width - {width}", "raw"),
                SlintProperty("width", width, "raw"),
                SlintProperty("height", "100%", "raw"),
                SlintProperty("background", color, "raw"),
            ]
        dividers.append(SlintNode(element="Rectangle", properties=props, inline=True))
    return dividers


def apply_margin_wrapper(
    registry: Registry,
    node: IRNode, out_nodes: list[SlintNode | SlintComment]
) -> list[SlintNode | SlintComment]:
    if len(out_nodes) != 1 or not isinstance(out_nodes[0], SlintNode):
        return out_nodes
    inner = out_nodes[0]
    styles = node.styles
    ml = styles.get("margin-left")
    mr = styles.get("margin-right")

    # Horizontal centering via margin: 0 auto.
    if ml == "auto" and mr == "auto":
        display_low = styles.get("display", "").strip().lower()
        if (
            not display_low.startswith("inline")
            and _get_prop_value(inner, "width") is None
        ):
            max_w = _get_prop_value(inner, "max-width")
            if max_w is not None and parse_px(max_w) is not None:
                inner.properties = [p for p in inner.properties if p.name != "max-width"]
                _set_or_replace_prop(
                    inner,
                    SlintProperty("width", f"min(parent.width, {max_w})", "raw"),
                )
        wrapper = SlintNode(
            element="HorizontalLayout",
            properties=[SlintProperty("alignment", "center", "raw")],
        )
        inner = _wrap_preserving_hoisted(wrapper, inner)

    pad_props: list[SlintProperty] = []
    for css_side, slint_pad in (
        ("margin-top", "padding-top"),
        ("margin-right", "padding-right"),
        ("margin-bottom", "padding-bottom"),
        ("margin-left", "padding-left"),
    ):
        val = styles.get(css_side)
        if _is_nonzero_length(val):
            pad_props.append(SlintProperty(slint_pad, str(val), "raw"))

    if pad_props:
        wrapper = SlintNode(element="VerticalLayout", properties=pad_props)
        # Prevent a margin wrapper around a fixed-size element from stealing flex space.
        if _get_prop_value(inner, "width") is not None and _get_prop_value(inner, "horizontal-stretch") is None:
            _set_or_replace_prop(wrapper, SlintProperty("horizontal-stretch", "0", "raw"))
        if _get_prop_value(inner, "height") is not None and _get_prop_value(inner, "vertical-stretch") is None:
            _set_or_replace_prop(wrapper, SlintProperty("vertical-stretch", "0", "raw"))
        inner = _wrap_preserving_hoisted(wrapper, inner)

    return [inner]


def apply_relative_offset(
    registry: Registry,
    node: IRNode, out_nodes: list[SlintNode | SlintComment]
) -> list[SlintNode | SlintComment]:
    if len(out_nodes) != 1 or not isinstance(out_nodes[0], SlintNode):
        return out_nodes
    styles = node.styles
    top = styles.get("top")
    left = styles.get("left")
    right = styles.get("right")
    bottom = styles.get("bottom")
    if not any(_is_nonzero_length(v) for v in (top, left, right, bottom)):
        return out_nodes

    inner = out_nodes[0]
    # Remove raw top/left that _collect_css_props may have attached directly.
    inner.properties = [p for p in inner.properties if p.name not in ("x", "y")]
    if _is_nonzero_length(left):
        _set_or_replace_prop(inner, SlintProperty("x", _resolve_percent_for_length(left, "x"), "raw"))
    elif _is_nonzero_length(right):
        _set_or_replace_prop(inner, SlintProperty("x", _negate_inset(right, "x"), "raw"))
    if _is_nonzero_length(top):
        _set_or_replace_prop(inner, SlintProperty("y", _resolve_percent_for_length(top, "y"), "raw"))
    elif _is_nonzero_length(bottom):
        _set_or_replace_prop(inner, SlintProperty("y", _negate_inset(bottom, "y"), "raw"))

    wrapper = SlintNode(element="Rectangle")
    return [_wrap_preserving_hoisted(wrapper, inner)]


_BLUR_FUNC_RE = re.compile(r"blur\(\s*([^)]+)\s*\)", flags=re.IGNORECASE)


def _soften_blurred_ambient_bg(node: IRNode, target: SlintNode) -> None:
    """Replace sharp blurred ambient decorative backgrounds with a soft edge-fading radial gradient."""
    if node.text.strip() or node.children:
        return
    filt = node.styles.get("filter", "")
    m_blur = _BLUR_FUNC_RE.search(filt)
    if not m_blur:
        return
    blur_px = parse_px(m_blur.group(1).strip())
    if blur_px is None or blur_px < 16.0:
        return
    bg_val = _get_prop_value(target, "background")
    if not bg_val or not isinstance(bg_val, str):
        return

    from ..css import _split_spaces_respecting_parens, _split_top_level
    from ..css.color import parse_css_color, rgba_to_hex

    raw_colors: list[str] = []
    if bg_val.startswith("@linear-gradient(") or bg_val.startswith("@radial-gradient("):
        inner = bg_val[bg_val.index("(") + 1 : -1]
        parts = [p.strip() for p in _split_top_level(inner, ",") if p.strip()]
        for part in parts[1:]:
            toks = _split_spaces_respecting_parens(part)
            if toks:
                raw_colors.append(toks[0])
    else:
        raw_colors.append(bg_val.strip())

    parsed_rgbas = [c for c in (parse_css_color(rc) for rc in raw_colors) if c is not None and c[3] > 1e-4]
    if not parsed_rgbas:
        return

    scale = max(0.28, min(0.60, 20.0 / blur_px))
    c0 = parsed_rgbas[0]
    c1 = parsed_rgbas[1] if len(parsed_rgbas) >= 2 else c0
    c0_soft = rgba_to_hex((c0[0], c0[1], c0[2], c0[3] * scale))
    c1_soft = rgba_to_hex((c1[0], c1[1], c1[2], c1[3] * scale * 0.65))
    fade = f"@radial-gradient(circle, {c0_soft} 0%, {c1_soft} 38%, #00000000 72%)"
    _set_or_replace_prop(target, SlintProperty("background", fade, "raw"))


def _negate_inset(value: str, axis: str) -> str:
    resolved = _resolve_percent_for_length(value, axis)
    return f"-{resolved}" if parse_px(resolved) is not None else f"-({resolved})"


def convert_positioned_overlay(
    converter: ConverterProtocol,
    node: IRNode, ctx: _ConvertContext
) -> list[SlintNode | SlintComment]:
    rendered = converter._convert_node(node, ctx, _positioned=True)
    if node.styles.get("position") == "fixed":
        ctx.diagnostics.append(Diagnostic(
            level="info", message=f"position: fixed on <{node.tag}> uses the component's viewport overlay layer",
            tag=node.tag,
        ))
    if rendered and isinstance(rendered[0], SlintNode):
        position_overlay(rendered[0], node.styles)
        _soften_blurred_ambient_bg(node, rendered[0])
    return rendered


def position_overlay(target: SlintNode, styles: dict[str, str]) -> None:
    """Resolve CSS insets against the overlay's containing block."""
    target.fixed_overlay = styles.get("position") == "fixed"
    # The outer component passes the window dimensions through to fixed overlays.
    width_basis = "root.width" if target.fixed_overlay else "parent.width"
    height_basis = "root.height" if target.fixed_overlay else "parent.height"
    target.properties = [p for p in target.properties if p.name not in ("x", "y")]

    def inset(name: str, axis: str, basis: str) -> str | None:
        value = styles.get(name)
        if value is None or value == "auto":
            return None
        return _resolve_percent_for_length(value, axis, basis)

    left = inset("left", "x", width_basis)
    right = inset("right", "x", width_basis)
    top = inset("top", "y", height_basis)
    bottom = inset("bottom", "y", height_basis)
    has_both_x = left is not None and right is not None
    has_both_y = top is not None and bottom is not None

    from ..css import _split_spaces_respecting_parens
    from ..css.math import evaluate_css_math

    def _eval_translate_pct(tok: str) -> float | None:
        t = tok.strip()
        if not t:
            return None
        if t.endswith("%"):
            try:
                return float(t[:-1])
            except ValueError:
                return None
        if "%" in t:
            # Evaluate nested calc(calc(1 / 2 * 100%) * -1) by treating 100% as 100px.
            folded = evaluate_css_math(t.replace("%", "px"))
            if folded and folded.endswith("px"):
                try:
                    return float(folded[:-2])
                except ValueError:
                    return None
        return None

    translate_raw = styles.get("translate", "").strip()
    translate_toks = (
        _split_spaces_respecting_parens(translate_raw)
        if translate_raw and translate_raw.lower() != "none"
        else []
    )
    tx_pct = _eval_translate_pct(translate_toks[0]) if len(translate_toks) >= 1 else None
    ty_pct = _eval_translate_pct(translate_toks[1]) if len(translate_toks) >= 2 else None

    for axis, dimension, start, end, basis, translate in (
        ("x", "width", left, right, width_basis, tx_pct),
        ("y", "height", top, bottom, height_basis, ty_pct),
    ):
        if start is not None:
            coordinate = start
            if start == f"{basis} * 0.5" and translate is not None and abs(translate + 50) < 0.01:
                coordinate = f"({basis} - self.{dimension}) / 2"
            elif translate:
                coordinate = f"{start} + self.{dimension} * {translate / 100:g}"
        elif end is not None:
            coordinate = f"{basis} - self.{dimension} - {end}"
            if translate:
                coordinate += f" + self.{dimension} * {translate / 100:g}"
        else:
            continue
        _set_or_replace_prop(target, SlintProperty(axis, coordinate, "raw"))
        if start is not None and end is not None and _get_prop_value(target, dimension) is None:
            _set_or_replace_prop(
                target, SlintProperty(dimension, f"{basis} - {start} - {end}", "raw"),
            )

    if "z-index" in styles and _get_prop_value(target, "z") is None:
        _set_or_replace_prop(target, SlintProperty("z", styles["z-index"], "raw"))

    # CSS shrink-to-fit for absolutely positioned elements without explicit dimensions
    # or opposing edge insets (prevents Slint Rectangle from defaulting to 100% of parent).
    if (
        not has_both_x
        and _get_prop_value(target, "width") is None
        and target.element != "Text"
    ):
        _set_or_replace_prop(
            target, SlintProperty("width", "self.preferred-width", "raw")
        )
    if (
        not has_both_y
        and _get_prop_value(target, "height") is None
        and target.element != "Text"
    ):
        _set_or_replace_prop(
            target, SlintProperty("height", "self.preferred-height", "raw")
        )



def _find_inner_text_node(node: SlintNode) -> SlintNode | None:
    if node.element == "Text":
        return node
    for child in node.children:
        if isinstance(child, SlintNode):
            if child.element == "Text":
                return child
            if child.element in ("HorizontalLayout", "VerticalLayout"):
                found = _find_inner_text_node(child)
                if found is not None:
                    return found
    return None


def apply_dynamic_styles(
    node: IRNode, target: SlintNode, ctx: _ConvertContext
) -> None:
    if not node.dynamic_styles:
        return
    prop_map = {
        "color": "color",
        "background": "background",
        "background-color": "background",
        "opacity": "opacity",
        "width": "width",
        "height": "height",
        "min-width": "min-width",
        "min-height": "min-height",
        "max-width": "max-width",
        "max-height": "max-height",
        "font-size": "font-size",
        "border-color": "border-color",
        "border-width": "border-width",
        "border-radius": "border-radius",
        "visible": "visible",
    }
    text_only_props = frozenset({"color", "font-size"})
    for css_prop, expr in node.dynamic_styles.items():
        slint_prop = prop_map.get(css_prop.strip().lower())
        if slint_prop is None:
            ctx.diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=f"unsupported dynamic style '{css_prop}' on <{node.tag}>",
                    tag=node.tag,
                )
            )
            continue
        val_s, _ = lower_expr(expr, ctx)
        dest = target
        if slint_prop in text_only_props and target.element != "Text":
            inner_text = _find_inner_text_node(target)
            if inner_text is not None:
                dest = inner_text
        if slint_prop in RECTANGLE_ONLY_PROPS and dest.element != "Rectangle":
            if (
                dest.element in _STD_WIDGET_ELEMENTS
                or dest.element == "Text"
                or dest.element == "Image"
            ):
                ctx.diagnostics.append(
                    Diagnostic(
                        level="warning",
                        message=(
                            f"dynamic surface style '{css_prop}' cannot be placed directly "
                            f"on {dest.element} (<{node.tag}>)"
                        ),
                        tag=node.tag,
                    )
                )
                continue
        _set_or_replace_prop(dest, SlintProperty(slint_prop, val_s, "raw"))


def _find_inner_element(node: SlintNode, element_name: str) -> SlintNode | None:
    if node.element == element_name:
        return node
    for child in node.children:
        if isinstance(child, SlintNode):
            found = _find_inner_element(child, element_name)
            if found is not None:
                return found
    return None


def _is_two_way_bindable(expr: IRExpr, ctx: _ConvertContext) -> bool:
    """Return True when `expr` can be safely used with Slint `<=>` two-way binding."""
    if not isinstance(expr, IRVarRefExpr):
        return False
    if expr.scope == "state":
        return True
    if expr.scope == "loop_item" and ctx.scope is not None:
        if ctx.scope.resolve_const_loop_item(expr.name) is not None:
            return False
        return ctx.scope.resolve_loop_item(expr.name) is not None
    if expr.scope == "prop" and ctx.scope is not None:
        return ctx.scope.is_writable_prop(expr.name)
    return False


def apply_dynamic_attributes(
    node: IRNode, target: SlintNode, ctx: _ConvertContext
) -> None:
    if not node.dynamic_attributes:
        return
    el = target.element
    for attr, expr in node.dynamic_attributes.items():
        low = attr.strip().lower()
        if low == "value":
            if el in ("LineEdit", "WebTextInput", "TextEdit"):
                if _is_two_way_bindable(expr, ctx):
                    val_s, _ = lower_expr(expr, ctx)
                    _set_or_replace_prop(target, SlintProperty("text", val_s, "two_way"))
                else:
                    val_s = lower_expr_as_string(expr, ctx)
                    _set_or_replace_prop(target, SlintProperty("text", val_s, "raw"))
            elif el in ("ProgressIndicator", "WebProgress"):
                val_s, _ = lower_expr(expr, ctx)
                _set_or_replace_prop(target, SlintProperty("progress", val_s, "raw"))
            elif el in ("Slider", "SpinBox"):
                if _is_two_way_bindable(expr, ctx):
                    val_s, _ = lower_expr(expr, ctx)
                    _set_or_replace_prop(target, SlintProperty("value", val_s, "two_way"))
                else:
                    val_s, _ = lower_expr(expr, ctx)
                    _set_or_replace_prop(target, SlintProperty("value", val_s, "raw"))
            elif el == "ComboBox":
                if _is_two_way_bindable(expr, ctx):
                    val_s, _ = lower_expr(expr, ctx)
                    _set_or_replace_prop(
                        target, SlintProperty("current-value", val_s, "two_way")
                    )
                else:
                    val_s = lower_expr_as_string(expr, ctx)
                    _set_or_replace_prop(
                        target, SlintProperty("current-value", val_s, "raw")
                    )
            elif el == "WebSelect":
                # Value sync is handled via selected(val) callback without modifying WebSelect helper.
                continue
            else:
                ctx.diagnostics.append(
                    Diagnostic(
                        level="info",
                        message=f"dynamic attribute 'value' ignored on {el} (<{node.tag}>)",
                        tag=node.tag,
                    )
                )
        elif low == "value_one_way":
            if el in ("LineEdit", "WebTextInput", "TextEdit"):
                val_s = lower_expr_as_string(expr, ctx)
                _set_or_replace_prop(target, SlintProperty("text", val_s, "raw"))
                if node.attributes.get("readonly", "").lower() in ("true", "1", "readonly"):
                    _set_or_replace_prop(target, SlintProperty("read-only", "true", "raw"))
            elif el == "ComboBox":
                val_s = lower_expr_as_string(expr, ctx)
                _set_or_replace_prop(target, SlintProperty("current-value", val_s, "raw"))
            elif el == "WebSelect":
                continue
        elif low == "checked_one_way" and el == "CheckBox":
            val_s, _ = lower_expr(expr, ctx)
            _set_or_replace_prop(target, SlintProperty("checked", val_s, "raw"))
            if "change" not in node.events and "input" not in node.events:
                target.handlers.append(
                    SlintHandler(name="toggled", body=f"self.checked = {val_s};")
                )
        elif low == "selected_index" and el in ("WebSelect", "ComboBox"):
            if _is_two_way_bindable(expr, ctx):
                val_s, _ = lower_expr(expr, ctx)
                _set_or_replace_prop(
                    target, SlintProperty("current-index", val_s, "two_way")
                )
            else:
                val_s, _ = lower_expr(expr, ctx)
                _set_or_replace_prop(
                    target, SlintProperty("current-index", val_s, "raw")
                )
        elif low == "placeholder" and el in ("LineEdit", "WebTextInput"):
            val_s = lower_expr_as_string(expr, ctx)
            _set_or_replace_prop(
                target, SlintProperty("placeholder-text", val_s, "raw")
            )
        elif low == "disabled" and (el in _STD_WIDGET_ELEMENTS or el == "TouchArea"):
            val_s, _ = lower_expr(expr, ctx, top_level=False)
            _set_or_replace_prop(target, SlintProperty("enabled", f"!{val_s}", "raw"))
        elif low == "disabled" and el == "WebButton":
            val_s, _ = lower_expr(expr, ctx, top_level=False)
            _set_or_replace_prop(
                target, SlintProperty("opacity", f"{val_s} ? 0.5 : 1", "raw")
            )
        elif low == "checked" and el == "CheckBox":
            if _is_two_way_bindable(expr, ctx):
                val_s, _ = lower_expr(expr, ctx)
                _set_or_replace_prop(target, SlintProperty("checked", val_s, "two_way"))
            else:
                val_s, _ = lower_expr(expr, ctx)
                _set_or_replace_prop(target, SlintProperty("checked", val_s, "raw"))
        elif low == "src" and el == "Image":
            val_s, _ = lower_expr(expr, ctx)
            _set_or_replace_prop(target, SlintProperty("source", val_s, "raw"))
        elif low == "src" and el == "Rectangle":
            inner_img = _find_inner_element(target, "Image")
            if inner_img is not None:
                val_s, _ = lower_expr(expr, ctx)
                _set_or_replace_prop(inner_img, SlintProperty("source", val_s, "raw"))
            else:
                ctx.diagnostics.append(
                    Diagnostic(
                        level="info",
                        message=f"unsupported dynamic attribute '{attr}' on <{node.tag}>",
                        tag=node.tag,
                    )
                )
        elif low == "readonly" and el in ("LineEdit", "WebTextInput", "TextEdit"):
            val_s, _ = lower_expr(expr, ctx)
            _set_or_replace_prop(target, SlintProperty("read-only", val_s, "raw"))
        elif low == "href" and node.role == "link":
            continue
        else:
            ctx.diagnostics.append(
                Diagnostic(
                    level="info",
                    message=f"unsupported dynamic attribute '{attr}' on <{node.tag}>",
                    tag=node.tag,
                )
            )
