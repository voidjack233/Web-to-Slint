from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

from .css import media_condition_to_slint, parse_px
from .ir import ConversionStrategy, Diagnostic, IRDocument, IRNode
from .registry import Registry, parse_attr_mapping

PropertyKind = Literal["raw", "string", "image", "string_list"]

_HOISTED_PROPS = frozenset(
    {
        "horizontal-stretch",
        "vertical-stretch",
        "row",
        "col",
        "rowspan",
        "colspan",
    }
)

_ZERO_VALUES = frozenset({"0", "0px", "0rem", "0em", "0%", ""})

# Conservative surface-property classification for properties valid on Rectangle
# (rather than a definitive Slint property specification for every component).
RECTANGLE_ONLY_PROPS = frozenset(
    {
        "background",
        "border-width",
        "border-color",
        "border-radius",
        "border-top-left-radius",
        "border-top-right-radius",
        "border-bottom-right-radius",
        "border-bottom-left-radius",
        "drop-shadow-offset-x",
        "drop-shadow-offset-y",
        "drop-shadow-blur",
        "drop-shadow-color",
        "clip",
    }
)

_WRAPPER_BOX_PROPS = frozenset(
    {
        "x",
        "y",
        "z",
        "width",
        "height",
        "min-width",
        "min-height",
        "max-width",
        "max-height",
        "preferred-width",
        "preferred-height",
        "opacity",
        "visible",
        "horizontal-stretch",
        "vertical-stretch",
        "col",
        "row",
        "colspan",
        "rowspan",
    }
)

_PADDING_PROPS = frozenset(
    {
        "padding",
        "padding-top",
        "padding-right",
        "padding-bottom",
        "padding-left",
    }
)

_STD_WIDGET_ELEMENTS = frozenset(
    {
        "LineEdit",
        "Button",
        "ComboBox",
        "ProgressIndicator",
        "CheckBox",
        "Slider",
        "SpinBox",
        "TextEdit",
    }
)

_WINDOW_SIZING_PROPS = frozenset(
    {
        "width",
        "height",
        "min-width",
        "min-height",
        "max-width",
        "max-height",
        "preferred-width",
        "preferred-height",
    }
)

_LENGTH_LIKE_SLINT_PROPS = frozenset(
    {
        "width",
        "height",
        "min-width",
        "min-height",
        "max-width",
        "max-height",
        "preferred-width",
        "preferred-height",
        "x",
        "y",
        "z",
    }
)

_VERTICAL_LENGTH_PROPS = frozenset(
    {"height", "min-height", "max-height", "preferred-height", "y"}
)

_STRETCH_PROPS = frozenset({"horizontal-stretch", "vertical-stretch"})


@dataclass
class SlintProperty:
    name: str
    value: str | list[str]
    kind: PropertyKind = "raw"


@dataclass
class SlintHandler:
    name: str
    body: str


@dataclass
class SlintComment:
    text: str


@dataclass
class SlintNode:
    element: str
    properties: list[SlintProperty] = field(default_factory=list)
    handlers: list[SlintHandler] = field(default_factory=list)
    children: list[SlintNode | SlintComment] = field(default_factory=list)
    inline: bool = False
    condition: str | None = None


@dataclass
class SlintDocument:
    title: str
    component_name: str = "App"
    imports: list[str] = field(default_factory=list)
    callbacks: list[str] = field(default_factory=list)
    properties: list[SlintProperty] = field(default_factory=list)
    handlers: list[SlintHandler] = field(default_factory=list)
    children: list[SlintNode | SlintComment] = field(default_factory=list)
    diagnostics: list[Diagnostic] = field(default_factory=list)


@dataclass
class _ConvertContext:
    imports: set[str]
    callbacks: set[str]
    diagnostics: list[Diagnostic]
    warned_media: set[str] = field(default_factory=set)


@dataclass
class _GridTrack:
    kind: Literal["fr", "px", "minmax", "auto"]
    value: str
    min_value: str | None = None
    max_value: str | None = None


@dataclass
class _GridPlacement:
    col: int
    row: int
    colspan: int = 1
    rowspan: int = 1


def _escape_literal(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _collect_options(node: IRNode) -> list[str]:
    options: list[str] = []
    for child in node.children:
        if child.tag == "option":
            options.append(child.text)
        else:
            options.extend(_collect_options(child))
    return options


def _is_nonzero_length(val: str | None) -> bool:
    if val is None:
        return False
    low = val.strip().lower()
    return low not in _ZERO_VALUES and low != "auto" and low != "none"


def _set_or_replace_prop(node: SlintNode, prop: SlintProperty) -> None:
    for idx, existing in enumerate(node.properties):
        if existing.name == prop.name:
            node.properties[idx] = prop
            return
    node.properties.append(prop)


def _get_prop_value(node: SlintNode, name: str) -> str | None:
    for prop in node.properties:
        if prop.name == name and isinstance(prop.value, str):
            return prop.value
    return None


def _pop_hoisted(node: SlintNode) -> tuple[list[SlintProperty], str | None]:
    kept: list[SlintProperty] = []
    hoisted: list[SlintProperty] = []
    for prop in node.properties:
        if prop.name in _HOISTED_PROPS:
            hoisted.append(prop)
        else:
            kept.append(prop)
    node.properties = kept
    cond = node.condition
    node.condition = None
    return hoisted, cond


def _wrap_preserving_hoisted(outer: SlintNode, inner: SlintNode) -> SlintNode:
    hoisted, cond = _pop_hoisted(inner)
    for prop in hoisted:
        _set_or_replace_prop(outer, prop)
    if cond is not None:
        outer.condition = cond
    outer.children.append(inner)
    return outer


def _build_ternary(base_val: str, overrides: list[tuple[str, str]]) -> str:
    # Later @media overrides win in CSS cascade order, so wrap them outermost.
    expr = base_val
    for cond, val in overrides:
        if val != expr:
            expr = f"{cond} ? {val} : {expr}"
    return expr


def _is_percent(val: str) -> bool:
    return bool(re.match(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)%$", val.strip()))


def _resolve_percent_for_length(val: str, slint_prop: str) -> str:
    stripped = val.strip()
    m = re.match(r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+))%$", stripped)
    if not m:
        return stripped
    num = float(m.group(1))
    axis = "parent.height" if slint_prop in _VERTICAL_LENGTH_PROPS else "parent.width"
    if num == 100:
        return axis
    return f"{axis} * {num / 100.0:g}"


def _reconcile_dimension_constraints(node: SlintNode) -> None:
    """Avoid conflicting fixed width/height alongside min/max/stretch constraints."""
    names = {p.name for p in node.properties}
    h_stretch = _get_prop_value(node, "horizontal-stretch")
    v_stretch = _get_prop_value(node, "vertical-stretch")

    has_h_conflict = (
        "width" in names
        and (
            "min-width" in names
            or "max-width" in names
            or (h_stretch is not None and h_stretch not in ("0", "0.0"))
        )
    )
    if has_h_conflict:
        new_props: list[SlintProperty] = []
        has_pref_w = "preferred-width" in names
        for prop in node.properties:
            if prop.name == "width":
                if not has_pref_w:
                    new_props.append(
                        SlintProperty("preferred-width", prop.value, prop.kind)
                    )
            else:
                new_props.append(prop)
        node.properties = new_props

    has_v_conflict = (
        "height" in names
        and (
            "min-height" in names
            or "max-height" in names
            or (v_stretch is not None and v_stretch not in ("0", "0.0"))
        )
    )
    if has_v_conflict:
        new_props = []
        has_pref_h = "preferred-height" in names
        for prop in node.properties:
            if prop.name == "height":
                if not has_pref_h:
                    new_props.append(
                        SlintProperty("preferred-height", prop.value, prop.kind)
                    )
            else:
                new_props.append(prop)
        node.properties = new_props


def _sanitize_layout_child_sizing(child_node: SlintNode, layout_type: str) -> None:
    """Remove circular 100%/parent.* width/height directly inside Slint layouts."""
    if layout_type not in ("VerticalLayout", "HorizontalLayout", "GridLayout"):
        return

    updated: list[SlintProperty] = []
    dropped_w = False
    dropped_h = False

    for prop in child_node.properties:
        if not isinstance(prop.value, str):
            updated.append(prop)
            continue
        val = prop.value.strip()
        if prop.name == "width" and (
            val == "100%" or val == "parent.width"
        ):
            dropped_w = True
            continue
        if prop.name == "height" and (
            val == "100%" or val == "parent.height"
        ):
            dropped_h = True
            continue
        updated.append(prop)

    child_node.properties = updated
    if dropped_w and layout_type == "HorizontalLayout":
        if _get_prop_value(child_node, "horizontal-stretch") is None:
            child_node.properties.append(
                SlintProperty("horizontal-stretch", "1", "raw")
            )
    if dropped_h and layout_type == "VerticalLayout":
        if _get_prop_value(child_node, "vertical-stretch") is None:
            child_node.properties.append(
                SlintProperty("vertical-stretch", "1", "raw")
            )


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


def _default_fallback_for_slint_prop(slint_prop: str) -> str:
    if slint_prop in ("background", "border-color", "drop-shadow-color"):
        return "transparent"
    if slint_prop == "color":
        return "#000000"
    if slint_prop == "opacity":
        return "1.0"
    if slint_prop == "font-weight":
        return "400"
    if slint_prop == "font-italic":
        return "false"
    if slint_prop == "visible":
        return "true"
    if slint_prop == "alignment":
        return "start"
    if slint_prop == "horizontal-alignment":
        return "left"
    if slint_prop == "vertical-alignment":
        return "top"
    if slint_prop == "horizontal-stretch" or slint_prop == "vertical-stretch":
        return "0"
    return "0px"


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


def _split_top_level_spaces(text: str) -> list[str]:
    tokens: list[str] = []
    cur: list[str] = []
    depth = 0
    for ch in text.strip():
        if ch == "(":
            depth += 1
            cur.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            cur.append(ch)
        elif ch.isspace() and depth == 0:
            if cur:
                tokens.append("".join(cur))
                cur = []
        else:
            cur.append(ch)
    if cur:
        tokens.append("".join(cur))
    return tokens


def _parse_single_track(token: str) -> _GridTrack:
    tok = token.strip()
    low = tok.lower()
    if low.endswith("fr"):
        val = tok[:-2].strip() or "1"
        return _GridTrack(kind="fr", value=val)
    if low.startswith("minmax(") and low.endswith(")"):
        inner = tok[7:-1]
        parts = [p.strip() for p in inner.split(",", 1)]
        if len(parts) == 2:
            return _GridTrack(
                kind="minmax", value=tok, min_value=parts[0], max_value=parts[1]
            )
    if low == "auto":
        return _GridTrack(kind="auto", value="auto")
    if parse_px(tok) is not None or low.endswith("%"):
        return _GridTrack(kind="px", value=tok)
    return _GridTrack(kind="auto", value=tok)


def _parse_grid_tracks(
    template: str,
    child_count: int,
    diagnostics: list[Diagnostic],
    tag_name: str,
) -> list[_GridTrack]:
    tracks: list[_GridTrack] = []
    for tok in _split_top_level_spaces(template):
        m = re.match(r"^repeat\(\s*([^,]+)\s*,\s*(.+)\s*\)$", tok, flags=re.IGNORECASE)
        if m:
            count_raw = m.group(1).strip().lower()
            inner_tracks = [
                _parse_single_track(t) for t in _split_top_level_spaces(m.group(2))
            ]
            if count_raw.isdigit():
                tracks.extend(inner_tracks * int(count_raw))
            elif count_raw in ("auto-fit", "auto-fill"):
                diagnostics.append(
                    Diagnostic(
                        level="info",
                        message=f"grid repeat({count_raw}) approximated with fixed column count",
                        tag=tag_name,
                    )
                )
                inferred = max(1, min(4, child_count or 1))
                if inner_tracks:
                    for _ in range(inferred):
                        tracks.append(inner_tracks[0])
            else:
                tracks.extend(inner_tracks)
        else:
            tracks.append(_parse_single_track(tok))
    return tracks


def _parse_span_spec(
    shorthand: str | None,
    start_prop: str | None,
    end_prop: str | None,
    track_count: int,
) -> tuple[int | None, int]:
    """Return (0-based start index or None for auto, span >= 1)."""
    s_raw = start_prop.strip() if start_prop else None
    e_raw = end_prop.strip() if end_prop else None
    if shorthand:
        parts = [p.strip() for p in shorthand.split("/", 1)]
        s_raw = parts[0] if parts[0] else s_raw
        if len(parts) == 2 and parts[1]:
            e_raw = parts[1]

    start: int | None = None
    span = 1

    if s_raw:
        if s_raw.lower().startswith("span"):
            m = re.search(r"(\d+)", s_raw)
            if m:
                span = max(1, int(m.group(1)))
        elif re.match(r"^-?\d+$", s_raw):
            num = int(s_raw)
            if num > 0:
                start = num - 1
            elif num < 0 and track_count > 0:
                start = max(0, track_count + 1 + num)

    if e_raw:
        if e_raw.lower().startswith("span"):
            m = re.search(r"(\d+)", e_raw)
            if m:
                span = max(1, int(m.group(1)))
        elif re.match(r"^-?\d+$", e_raw):
            end_num = int(e_raw)
            if end_num == -1 and track_count > 0:
                s_idx = start if start is not None else 0
                span = max(1, track_count - s_idx)
            elif end_num > 0:
                end_idx = end_num - 1
                if start is not None:
                    span = max(1, end_idx - start)
                else:
                    start = max(0, end_idx - 1)
            elif end_num < 0 and track_count > 0:
                end_idx = track_count + 1 + end_num
                s_idx = start if start is not None else 0
                span = max(1, end_idx - s_idx)

    return start, span


def _compute_grid_placements(
    children: list[IRNode],
    col_count: int,
) -> list[_GridPlacement]:
    cols = max(1, col_count)
    occupied: set[tuple[int, int]] = set()
    cursor_row = 0
    cursor_col = 0
    placements: list[_GridPlacement] = []

    for child in children:
        cs = child.styles
        col_start, colspan = _parse_span_spec(
            cs.get("grid-column"),
            cs.get("grid-column-start"),
            cs.get("grid-column-end"),
            cols,
        )
        row_start, rowspan = _parse_span_spec(
            cs.get("grid-row"),
            cs.get("grid-row-start"),
            cs.get("grid-row-end"),
            0,
        )
        colspan = min(colspan, cols)

        if col_start is not None and row_start is not None:
            r, c = row_start, col_start
        elif col_start is not None:
            r = cursor_row
            c = col_start
            while any(
                (r + dr, c + dc) in occupied
                for dr in range(rowspan)
                for dc in range(colspan)
            ):
                r += 1
        elif row_start is not None:
            r = row_start
            c = 0
            while c + colspan <= cols and any(
                (r + dr, c + dc) in occupied
                for dr in range(rowspan)
                for dc in range(colspan)
            ):
                c += 1
        else:
            r, c = cursor_row, cursor_col
            while True:
                if c + colspan > cols:
                    r += 1
                    c = 0
                if not any(
                    (r + dr, c + dc) in occupied
                    for dr in range(rowspan)
                    for dc in range(colspan)
                ):
                    break
                c += 1
            cursor_row = r
            cursor_col = c + colspan
            if cursor_col >= cols:
                cursor_row += 1
                cursor_col = 0

        for dr in range(rowspan):
            for dc in range(colspan):
                occupied.add((r + dr, c + dc))

        placements.append(
            _GridPlacement(col=c, row=r, colspan=colspan, rowspan=rowspan)
        )

    return placements


def _infer_wrap_columns(children: list[IRNode]) -> int | None:
    for child in children:
        basis = child.styles.get("flex-basis") or child.styles.get("width") or ""
        m = re.match(r"^(\d+(?:\.\d+)?)%$", basis.strip())
        if m:
            pct = float(m.group(1))
            if 0 < pct <= 100:
                return max(1, int(round(100.0 / pct)))
    return None


def _extract_primary_font(raw_family: str) -> str:
    first = raw_family.split(",", 1)[0].strip()
    if len(first) >= 2 and first[0] == first[-1] and first[0] in ('"', "'"):
        first = first[1:-1]
    return first


class SlintConverter:
    def __init__(self, registry: Registry | None = None):
        self.registry = registry or Registry()

    def _translate_responsive(
        self, node: IRNode, ctx: _ConvertContext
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
        return translated

    def _collect_css_props(
        self,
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
            if low == "auto":
                return True
            if slint_name in ("max-width", "max-height") and low == "none":
                return True
            return False

        resp_list = responsive or []

        for prop, val in styles.items():
            rule = self.registry.get_css(prop)
            if not rule or rule["target"] != target:
                continue
            mapped = _map_value(rule, val)
            if mapped is None:
                continue
            slint_name = rule["slint"]
            if _is_invalid_length_keyword(slint_name, mapped):
                continue
            overrides: list[tuple[str, str]] = []
            for cond, rstyles in resp_list:
                if prop in rstyles:
                    rmapped = _map_value(rule, rstyles[prop])
                    if rmapped is not None and not _is_invalid_length_keyword(
                        slint_name, rmapped
                    ):
                        overrides.append((cond, rmapped))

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
            props.append(SlintProperty(slint_name, final_val, "raw"))
            emitted_slint_names.add(slint_name)

        # Handle responsive-only CSS properties that have no base declaration.
        if resp_list:
            seen_extra: set[str] = set()
            for _, rstyles in resp_list:
                for prop in rstyles:
                    if prop in styles or prop in seen_extra:
                        continue
                    rule = self.registry.get_css(prop)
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

    def _collect_attr_props(
        self, node: IRNode, attr_map: dict[str, str]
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

    def _emit_style_diagnostics(self, node: IRNode, ctx: _ConvertContext) -> None:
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

    def _build_side_borders(self, styles: dict[str, str]) -> list[SlintNode]:
        dividers: list[SlintNode] = []
        for side in ("top", "right", "bottom", "left"):
            width = styles.get(f"border-{side}-width")
            if not width or not _is_nonzero_length(width):
                continue
            color = styles.get(f"border-{side}-color", "#e5e7eb")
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

    def _apply_margin_wrapper(
        self, node: IRNode, out_nodes: list[SlintNode | SlintComment]
    ) -> list[SlintNode | SlintComment]:
        if len(out_nodes) != 1 or not isinstance(out_nodes[0], SlintNode):
            return out_nodes
        inner = out_nodes[0]
        styles = node.styles
        ml = styles.get("margin-left")
        mr = styles.get("margin-right")
        mt = styles.get("margin-top")
        mb = styles.get("margin-bottom")

        # Horizontal centering via margin: 0 auto.
        if ml == "auto" and mr == "auto":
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
            inner = _wrap_preserving_hoisted(wrapper, inner)

        return [inner]

    def _apply_relative_offset(
        self, node: IRNode, out_nodes: list[SlintNode | SlintComment]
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
            _set_or_replace_prop(inner, SlintProperty("x", str(left), "raw"))
        elif _is_nonzero_length(right):
            _set_or_replace_prop(inner, SlintProperty("x", f"-{right}", "raw"))
        if _is_nonzero_length(top):
            _set_or_replace_prop(inner, SlintProperty("y", str(top), "raw"))
        elif _is_nonzero_length(bottom):
            _set_or_replace_prop(inner, SlintProperty("y", f"-{bottom}", "raw"))

        wrapper = SlintNode(element="Rectangle")
        return [_wrap_preserving_hoisted(wrapper, inner)]

    def _convert_positioned_overlay(
        self, node: IRNode, ctx: _ConvertContext
    ) -> list[SlintNode | SlintComment]:
        styles = node.styles
        pos = styles.get("position", "")
        if pos == "fixed":
            ctx.diagnostics.append(
                Diagnostic(
                    level="info",
                    message=f"position: fixed on <{node.tag}> approximated as absolute relative to parent container",
                    tag=node.tag,
                )
            )
        rendered = self._convert_node(node, ctx, _positioned=True)
        if not rendered or not isinstance(rendered[0], SlintNode):
            return rendered

        target = rendered[0]
        # Remove raw x/y from CSS mapping before applying full top/right/bottom/left math.
        target.properties = [p for p in target.properties if p.name not in ("x", "y")]

        left = None if styles.get("left") == "auto" else styles.get("left")
        right = None if styles.get("right") == "auto" else styles.get("right")
        top = None if styles.get("top") == "auto" else styles.get("top")
        bottom = None if styles.get("bottom") == "auto" else styles.get("bottom")

        if left is not None and right is not None:
            _set_or_replace_prop(target, SlintProperty("x", left, "raw"))
            if _get_prop_value(target, "width") is None:
                _set_or_replace_prop(
                    target,
                    SlintProperty("width", f"parent.width - {left} - {right}", "raw"),
                )
        elif left is not None:
            _set_or_replace_prop(target, SlintProperty("x", left, "raw"))
        elif right is not None:
            _set_or_replace_prop(
                target,
                SlintProperty("x", f"parent.width - self.width - {right}", "raw"),
            )

        if top is not None and bottom is not None:
            _set_or_replace_prop(target, SlintProperty("y", top, "raw"))
            if _get_prop_value(target, "height") is None:
                _set_or_replace_prop(
                    target,
                    SlintProperty("height", f"parent.height - {top} - {bottom}", "raw"),
                )
        elif top is not None:
            _set_or_replace_prop(target, SlintProperty("y", top, "raw"))
        elif bottom is not None:
            _set_or_replace_prop(
                target,
                SlintProperty("y", f"parent.height - self.height - {bottom}", "raw"),
            )

        return rendered

    def _apply_flex_child_props(
        self,
        child: IRNode,
        child_nodes: list[SlintNode | SlintComment],
        is_row: bool,
        container_align: str | None,
        ctx: _ConvertContext,
    ) -> list[SlintNode | SlintComment]:
        if len(child_nodes) != 1 or not isinstance(child_nodes[0], SlintNode):
            return child_nodes

        out = child_nodes[0]
        styles = child.styles

        stretch_prop = "horizontal-stretch" if is_row else "vertical-stretch"
        basis_prop = "preferred-width" if is_row else "preferred-height"

        grow = styles.get("flex-grow")
        if grow is not None:
            try:
                if float(grow) > 0:
                    _set_or_replace_prop(out, SlintProperty(stretch_prop, grow, "raw"))
            except ValueError:
                pass

        shrink = styles.get("flex-shrink")
        if shrink is not None and shrink not in ("0", "1"):
            ctx.diagnostics.append(
                Diagnostic(
                    level="info",
                    message=f"flex-shrink ({shrink}) has no direct Slint equivalent on <{child.tag}>",
                    tag=child.tag,
                )
            )

        basis = styles.get("flex-basis")
        if basis and basis not in ("auto", "0", "0px"):
            _set_or_replace_prop(out, SlintProperty(basis_prop, basis, "raw"))

        align = styles.get("align-self") or container_align
        if align:
            low = align.strip().lower()
            align_map = {
                "center": "center",
                "flex-start": "start",
                "start": "start",
                "flex-end": "end",
                "end": "end",
            }
            slint_align = align_map.get(low)
            if slint_align:
                if out.element == "Text" and is_row:
                    text_align_map = {
                        "center": "center",
                        "start": "top",
                        "end": "bottom",
                    }
                    _set_or_replace_prop(
                        out,
                        SlintProperty("vertical-alignment", text_align_map[slint_align], "raw"),
                    )
                elif low != "stretch":
                    cross_layout = "VerticalLayout" if is_row else "HorizontalLayout"
                    wrapper = SlintNode(
                        element=cross_layout,
                        properties=[SlintProperty("alignment", slint_align, "raw")],
                    )
                    out = _wrap_preserving_hoisted(wrapper, out)

        return [out]

    def _convert_children(
        self, node: IRNode, ctx: _ConvertContext
    ) -> list[SlintNode | SlintComment]:
        result: list[SlintNode | SlintComment] = []
        for child in node.children:
            result.extend(self._convert_node(child, ctx))
        return result

    def _convert_grid_container(
        self,
        node: IRNode,
        flow_children: list[IRNode],
        layout_props: list[SlintProperty],
        responsive: list[tuple[str, dict[str, str]]],
        ctx: _ConvertContext,
    ) -> SlintNode:
        styles = node.styles
        col_template = styles.get("grid-template-columns", "")
        row_template = styles.get("grid-template-rows", "")
        col_tracks = (
            _parse_grid_tracks(col_template, len(flow_children), ctx.diagnostics, node.tag)
            if col_template
            else []
        )
        row_tracks = (
            _parse_grid_tracks(row_template, len(flow_children), ctx.diagnostics, node.tag)
            if row_template
            else []
        )

        has_child_placement = any(
            any(
                k in c.styles
                for k in (
                    "grid-column",
                    "grid-row",
                    "grid-column-start",
                    "grid-column-end",
                    "grid-row-start",
                    "grid-row-end",
                )
            )
            for c in flow_children
        )
        responsive_grids = [
            (
                cond,
                _parse_grid_tracks(
                    rs["grid-template-columns"], len(flow_children), ctx.diagnostics, node.tag
                ),
            )
            for cond, rs in responsive
            if "grid-template-columns" in rs
        ]

        # Keep plain GridLayout when no templates, placements, or responsive grids are used.
        if not col_tracks and not row_tracks and not has_child_placement and not responsive_grids:
            return SlintNode(
                element="GridLayout",
                properties=layout_props,
                children=[
                    item
                    for child in flow_children
                    for item in self._convert_node(child, ctx)
                ],
            )

        base_col_count = len(col_tracks) if col_tracks else max(1, len(flow_children))
        base_placements = _compute_grid_placements(flow_children, base_col_count)
        resp_placements = [
            (cond, _compute_grid_placements(flow_children, len(tracks) or 1))
            for cond, tracks in responsive_grids
        ]

        grid_children: list[SlintNode | SlintComment] = []
        for idx, child in enumerate(flow_children):
            rendered = self._convert_node(child, ctx)
            if not rendered:
                continue
            if len(rendered) == 1 and isinstance(rendered[0], SlintNode):
                cell = rendered[0]
                bp = base_placements[idx]
                row_overrides = [
                    (cond, str(pl[idx].row)) for cond, pl in resp_placements
                ]
                col_overrides = [
                    (cond, str(pl[idx].col)) for cond, pl in resp_placements
                ]
                colspan_overrides = [
                    (cond, str(pl[idx].colspan)) for cond, pl in resp_placements
                ]

                _set_or_replace_prop(
                    cell,
                    SlintProperty("row", _build_ternary(str(bp.row), row_overrides), "raw"),
                )
                _set_or_replace_prop(
                    cell,
                    SlintProperty("col", _build_ternary(str(bp.col), col_overrides), "raw"),
                )
                if bp.colspan > 1 or any(val != "1" for _, val in colspan_overrides):
                    _set_or_replace_prop(
                        cell,
                        SlintProperty(
                            "colspan",
                            _build_ternary(str(bp.colspan), colspan_overrides),
                            "raw",
                        ),
                    )
                if bp.rowspan > 1:
                    _set_or_replace_prop(
                        cell, SlintProperty("rowspan", str(bp.rowspan), "raw")
                    )

                # Apply column track sizing on single-column cells.
                if bp.colspan == 1 and bp.col < len(col_tracks):
                    track = col_tracks[bp.col]
                    if track.kind == "fr" and _get_prop_value(cell, "horizontal-stretch") is None:
                        _set_or_replace_prop(
                            cell, SlintProperty("horizontal-stretch", track.value, "raw")
                        )
                    elif track.kind == "px" and _get_prop_value(cell, "width") is None:
                        _set_or_replace_prop(cell, SlintProperty("width", track.value, "raw"))
                    elif track.kind == "minmax":
                        if track.min_value and _get_prop_value(cell, "min-width") is None:
                            _set_or_replace_prop(
                                cell, SlintProperty("min-width", track.min_value, "raw")
                            )
                        if track.max_value and track.max_value.lower().endswith("fr"):
                            stretch = track.max_value[:-2].strip() or "1"
                            if _get_prop_value(cell, "horizontal-stretch") is None:
                                _set_or_replace_prop(
                                    cell,
                                    SlintProperty("horizontal-stretch", stretch, "raw"),
                                )

                # Apply row track sizing on single-row cells.
                if bp.rowspan == 1 and bp.row < len(row_tracks):
                    rtrack = row_tracks[bp.row]
                    if rtrack.kind == "fr" and _get_prop_value(cell, "vertical-stretch") is None:
                        _set_or_replace_prop(
                            cell, SlintProperty("vertical-stretch", rtrack.value, "raw")
                        )
                    elif rtrack.kind == "px" and _get_prop_value(cell, "height") is None:
                        _set_or_replace_prop(
                            cell, SlintProperty("height", rtrack.value, "raw")
                        )
                    elif rtrack.kind == "minmax":
                        if rtrack.min_value and _get_prop_value(cell, "min-height") is None:
                            _set_or_replace_prop(
                                cell, SlintProperty("min-height", rtrack.min_value, "raw")
                            )

                grid_children.append(cell)
            else:
                grid_children.extend(rendered)

        for item in grid_children:
            if isinstance(item, SlintNode):
                _sanitize_layout_child_sizing(item, "GridLayout")
                _reconcile_dimension_constraints(item)

        return SlintNode(
            element="GridLayout",
            properties=layout_props,
            children=grid_children,
        )

    def _convert_container(
        self,
        node: IRNode,
        ctx: _ConvertContext,
        skip_paint: bool = False,
        responsive: list[tuple[str, dict[str, str]]] | None = None,
    ) -> list[SlintNode | SlintComment]:
        styles = node.styles
        resp = responsive if responsive is not None else self._translate_responsive(node, ctx)

        # Overflow handling (shorthand + per-axis).
        overflow = styles.get("overflow", "")
        overflow_x = styles.get("overflow-x", overflow)
        overflow_y = styles.get("overflow-y", overflow)
        is_scrollable = overflow_x in ("scroll", "auto") or overflow_y in ("scroll", "auto")

        paint_props = (
            []
            if skip_paint
            else self._collect_css_props(
                styles, "paint", responsive=resp, ctx=ctx, tag_name=node.tag
            )
        )
        if not skip_paint and not is_scrollable and (
            overflow == "hidden" or overflow_x == "hidden" or overflow_y == "hidden"
        ):
            paint_props.append(SlintProperty("clip", "true", "raw"))

        # Separate positioned overlay children (absolute / fixed).
        flow_children: list[IRNode] = []
        overlay_children: list[IRNode] = []
        for child in node.children:
            pos = child.styles.get("position", "")
            if pos in ("absolute", "fixed"):
                overlay_children.append(child)
            else:
                if pos == "sticky":
                    ctx.diagnostics.append(
                        Diagnostic(
                            level="info",
                            message=f"position: sticky on <{child.tag}> rendered in normal flow",
                            tag=child.tag,
                        )
                    )
                flow_children.append(child)

        # Justify-content space-evenly approximation.
        if styles.get("justify-content") == "space-evenly":
            ctx.diagnostics.append(
                Diagnostic(
                    level="info",
                    message=f"justify-content: space-evenly approximated as space-around on <{node.tag}>",
                    tag=node.tag,
                )
            )

        # Layout props + gap axis fallback.
        layout_props = self._collect_css_props(styles, "layout", responsive=resp)
        if styles.get("justify-content") == "space-evenly":
            layout_props.append(SlintProperty("alignment", "space-around", "raw"))

        direction = styles.get("flex-direction", "column")
        is_grid = styles.get("display") == "grid"
        is_row = direction in ("row", "row-reverse") and not is_grid
        is_reverse = direction in ("row-reverse", "column-reverse")

        has_spacing = any(p.name == "spacing" for p in layout_props)
        if not has_spacing and not is_grid:
            axis_gap = styles.get("column-gap" if is_row else "row-gap")
            if axis_gap:
                layout_props.append(SlintProperty("spacing", axis_gap, "raw"))

        # Detect responsive flex-direction flip between row and column.
        dir_flips = [
            (cond, rs["flex-direction"])
            for cond, rs in resp
            if "flex-direction" in rs and rs["flex-direction"] != direction
        ]
        cross_axis_flip = (
            not is_grid
            and any(
                (fd in ("row", "row-reverse")) != is_row for _, fd in dir_flips
            )
        )

        # Stable sort by flex order if any child specifies order.
        if any("order" in c.styles for c in flow_children):
            def _order_key(child: IRNode) -> int:
                try:
                    return int(child.styles.get("order", "0"))
                except ValueError:
                    return 0
            flow_children = sorted(flow_children, key=_order_key)

        if is_reverse:
            flow_children = list(reversed(flow_children))

        flex_wrap = styles.get("flex-wrap", "")
        is_wrap = flex_wrap in ("wrap", "wrap-reverse") and not is_grid

        if is_grid:
            layout_node = self._convert_grid_container(
                node, flow_children, layout_props, resp, ctx
            )
        elif cross_axis_flip:
            # Lower flipping row<->column container to a single GridLayout with reactive row/col.
            grid_children: list[SlintNode | SlintComment] = []
            for idx, child in enumerate(flow_children):
                rendered = self._convert_node(child, ctx)
                if not rendered:
                    continue
                if len(rendered) == 1 and isinstance(rendered[0], SlintNode):
                    cell = rendered[0]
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
                    grid_children.append(cell)
                else:
                    grid_children.extend(rendered)
            layout_node = SlintNode(
                element="GridLayout",
                properties=layout_props,
                children=grid_children,
            )
        elif is_wrap:
            ctx.diagnostics.append(
                Diagnostic(
                    level="info",
                    message=f"flex-wrap: {flex_wrap} has no native Slint equivalent on <{node.tag}>",
                    tag=node.tag,
                )
            )
            wrap_cols = _infer_wrap_columns(flow_children)
            if wrap_cols and wrap_cols >= 1:
                placements = _compute_grid_placements(flow_children, wrap_cols)
                wrapped_children: list[SlintNode | SlintComment] = []
                for idx, child in enumerate(flow_children):
                    rendered = self._convert_node(child, ctx)
                    if len(rendered) == 1 and isinstance(rendered[0], SlintNode):
                        bp = placements[idx]
                        _set_or_replace_prop(
                            rendered[0], SlintProperty("row", str(bp.row), "raw")
                        )
                        _set_or_replace_prop(
                            rendered[0], SlintProperty("col", str(bp.col), "raw")
                        )
                    wrapped_children.extend(rendered)
                layout_node = SlintNode(
                    element="GridLayout",
                    properties=layout_props,
                    children=wrapped_children,
                )
            else:
                layout_node = SlintNode(
                    element="HorizontalLayout",
                    properties=layout_props,
                    children=[
                        item
                        for child in flow_children
                        for item in self._convert_node(child, ctx)
                    ],
                )
        else:
            layout_type = "HorizontalLayout" if is_row else "VerticalLayout"
            container_align = styles.get("align-items")
            built_children: list[SlintNode | SlintComment] = []
            for child in flow_children:
                rendered = self._convert_node(child, ctx)
                if not rendered:
                    continue
                rendered = self._apply_flex_child_props(
                    child, rendered, is_row, container_align, ctx
                )
                if is_row:
                    ml_auto = child.styles.get("margin-left") == "auto"
                    mr_auto = child.styles.get("margin-right") == "auto"
                    if ml_auto and not mr_auto:
                        built_children.append(
                            SlintNode(
                                element="Rectangle",
                                properties=[
                                    SlintProperty("horizontal-stretch", "1", "raw")
                                ],
                                inline=True,
                            )
                        )
                    built_children.extend(rendered)
                    if mr_auto and not ml_auto:
                        built_children.append(
                            SlintNode(
                                element="Rectangle",
                                properties=[
                                    SlintProperty("horizontal-stretch", "1", "raw")
                                ],
                                inline=True,
                            )
                        )
                else:
                    built_children.extend(rendered)

            layout_node = SlintNode(
                element=layout_type,
                properties=layout_props,
                children=built_children,
            )

        for child_item in layout_node.children:
            if isinstance(child_item, SlintNode):
                _sanitize_layout_child_sizing(child_item, layout_node.element)
                _reconcile_dimension_constraints(child_item)

        # Build positioned overlay nodes and per-side border dividers.
        overlay_nodes: list[SlintNode | SlintComment] = []
        for ochild in overlay_children:
            overlay_nodes.extend(self._convert_positioned_overlay(ochild, ctx))
        side_dividers = [] if skip_paint else self._build_side_borders(styles)

        only_stretch_paint = bool(paint_props) and all(
            p.name in _STRETCH_PROPS for p in paint_props
        )

        if is_scrollable:
            ctx.imports.add("ScrollView")
            scroll_props: list[SlintProperty] = []
            if overflow_x == "hidden" and overflow_y in ("scroll", "auto"):
                scroll_props.append(
                    SlintProperty("content-width", "self.visible-width", "raw")
                )
                ctx.diagnostics.append(
                    Diagnostic(
                        level="info",
                        message=f"overflow-x: hidden with overflow-y: {overflow_y} approximated on <{node.tag}>",
                        tag=node.tag,
                    )
                )
            elif overflow_y == "hidden" and overflow_x in ("scroll", "auto"):
                scroll_props.append(
                    SlintProperty("content-height", "self.visible-height", "raw")
                )
                ctx.diagnostics.append(
                    Diagnostic(
                        level="info",
                        message=f"overflow-y: hidden with overflow-x: {overflow_x} approximated on <{node.tag}>",
                        tag=node.tag,
                    )
                )
            scroll_node = SlintNode(
                element="ScrollView",
                properties=scroll_props,
                children=[layout_node],
            )
            if only_stretch_paint and not side_dividers and not overlay_nodes:
                for p in paint_props:
                    _set_or_replace_prop(scroll_node, p)
                return [scroll_node]
            if paint_props or side_dividers or overlay_nodes:
                return [
                    SlintNode(
                        element="Rectangle",
                        properties=paint_props,
                        children=[scroll_node, *side_dividers, *overlay_nodes],
                    )
                ]
            return [scroll_node]

        if only_stretch_paint and not side_dividers and not overlay_nodes:
            for p in paint_props:
                _set_or_replace_prop(layout_node, p)
            return [layout_node]

        if paint_props or side_dividers or overlay_nodes:
            return [
                SlintNode(
                    element="Rectangle",
                    properties=paint_props,
                    children=[layout_node, *side_dividers, *overlay_nodes],
                )
            ]

        return [layout_node]

    def _filter_widget_paint_props(
        self,
        paint_props: list[SlintProperty],
        element_name: str,
        node: IRNode,
        ctx: _ConvertContext,
    ) -> list[SlintProperty]:
        kept: list[SlintProperty] = []
        omitted: list[str] = []
        for prop in paint_props:
            if prop.name in RECTANGLE_ONLY_PROPS:
                omitted.append(prop.name)
            else:
                kept.append(prop)
        if omitted:
            ctx.diagnostics.append(
                Diagnostic(
                    level="info",
                    message=(
                        f"omitted unsupported surface properties ({', '.join(omitted)}) "
                        f"on {element_name} (<{node.tag}>)"
                    ),
                    tag=node.tag,
                )
            )
        return kept

    def _partition_surface_props(
        self, paint_props: list[SlintProperty]
    ) -> tuple[list[SlintProperty], list[SlintProperty]]:
        wrapper_props: list[SlintProperty] = []
        remaining_props: list[SlintProperty] = []
        for prop in paint_props:
            if prop.name in RECTANGLE_ONLY_PROPS or prop.name in _WRAPPER_BOX_PROPS:
                wrapper_props.append(prop)
            else:
                remaining_props.append(prop)
        return wrapper_props, remaining_props

    def _convert_simple_element(
        self,
        node: IRNode,
        spec: dict,
        ctx: _ConvertContext,
        responsive: list[tuple[str, dict[str, str]]] | None = None,
    ) -> list[SlintNode]:
        if "import" in spec:
            ctx.imports.add(spec["import"])

        element = spec["slint"]
        role = spec["role"]
        resp = responsive if responsive is not None else self._translate_responsive(node, ctx)
        paint_props = self._collect_css_props(
            node.styles, "paint", responsive=resp, ctx=ctx, tag_name=node.tag
        )
        has_surface = any(p.name in RECTANGLE_ONLY_PROPS for p in paint_props)

        if role == "text" and has_surface:
            wrapper_props, remaining_paint = self._partition_surface_props(paint_props)
            if not node.text:
                return [SlintNode(element="Rectangle", properties=wrapper_props)]

            text_props: list[SlintProperty] = []
            if "text_prop" in spec:
                raw_text = _apply_text_transform(
                    node.text, node.styles.get("text-transform")
                )
                text_val = f'"{raw_text}"' if spec.get("quote") else raw_text
                text_props.append(SlintProperty(spec["text_prop"], text_val, "string"))
            for k, v in spec.get("props", {}).items():
                text_props.append(SlintProperty(k, v, "raw"))
            text_props.extend(self._collect_attr_props(node, spec.get("attr_map", {})))
            text_props.extend(remaining_paint)
            if "font-family" in node.styles:
                primary_font = _extract_primary_font(node.styles["font-family"])
                if primary_font:
                    text_props.append(
                        SlintProperty("font-family", primary_font, "string")
                    )
            text_css = self._collect_css_props(
                node.styles, "text", responsive=resp, ctx=ctx, tag_name=node.tag
            )
            text_props, text_css = _merge_text_wrap_props(text_props, text_css)
            text_props.extend(text_css)

            inner_node = SlintNode(element=element, properties=text_props)
            deco = node.styles.get("text-decoration", "").strip().lower()
            if deco in ("underline", "line-through"):
                color = node.styles.get("color", "#000000")
                deco_wrapper = "VerticalLayout" if deco == "underline" else "Rectangle"
                line_node = SlintNode(
                    element="Rectangle",
                    properties=[
                        SlintProperty("height", "1px", "raw"),
                        SlintProperty("background", color, "raw"),
                    ],
                    inline=True,
                )
                inner_node = SlintNode(
                    element=deco_wrapper, children=[inner_node, line_node]
                )

            padding_props = [
                p
                for p in self._collect_css_props(node.styles, "layout", responsive=resp)
                if p.name in _PADDING_PROPS
            ]
            if padding_props:
                inner_content: SlintNode = SlintNode(
                    element="HorizontalLayout",
                    properties=padding_props,
                    children=[inner_node],
                )
            else:
                inner_content = inner_node

            return [
                SlintNode(
                    element="Rectangle",
                    properties=wrapper_props,
                    children=[inner_content],
                )
            ]

        if element == "Image" and has_surface:
            wrapper_props, remaining_paint = self._partition_surface_props(paint_props)
            if not any(p.name == "clip" for p in wrapper_props):
                wrapper_props.append(SlintProperty("clip", "true", "raw"))

            img_props: list[SlintProperty] = []
            for k, v in spec.get("props", {}).items():
                img_props.append(SlintProperty(k, v, "raw"))
            img_props.extend(self._collect_attr_props(node, spec.get("attr_map", {})))
            img_props.extend(remaining_paint)

            image_node = SlintNode(element="Image", properties=img_props)
            return [
                SlintNode(
                    element="Rectangle",
                    properties=wrapper_props,
                    children=[image_node],
                )
            ]

        if element in _STD_WIDGET_ELEMENTS:
            paint_props = self._filter_widget_paint_props(
                paint_props, element, node, ctx
            )

        props: list[SlintProperty] = []

        if "text_prop" in spec:
            raw_text = _apply_text_transform(
                node.text, node.styles.get("text-transform")
            )
            text_val = f'"{raw_text}"' if spec.get("quote") else raw_text
            props.append(SlintProperty(spec["text_prop"], text_val, "string"))

        for k, v in spec.get("props", {}).items():
            props.append(SlintProperty(k, v, "raw"))

        props.extend(self._collect_attr_props(node, spec.get("attr_map", {})))
        props.extend(paint_props)

        if role == "text":
            if "font-family" in node.styles:
                primary_font = _extract_primary_font(node.styles["font-family"])
                if primary_font:
                    props.append(SlintProperty("font-family", primary_font, "string"))
            text_css = self._collect_css_props(
                node.styles, "text", responsive=resp, ctx=ctx, tag_name=node.tag
            )
            props, text_css = _merge_text_wrap_props(props, text_css)
            props.extend(text_css)

        text_node = SlintNode(element=element, properties=props)

        # Support text-decoration: underline / line-through on text elements.
        deco = node.styles.get("text-decoration", "").strip().lower()
        if role == "text" and deco in ("underline", "line-through"):
            color = node.styles.get("color", "#000000")
            wrapper = "VerticalLayout" if deco == "underline" else "Rectangle"
            line_node = SlintNode(
                element="Rectangle",
                properties=[
                    SlintProperty("height", "1px", "raw"),
                    SlintProperty("background", color, "raw"),
                ],
                inline=True,
            )
            return [SlintNode(element=wrapper, children=[text_node, line_node])]

        return [text_node]

    def _convert_link(
        self,
        node: IRNode,
        ctx: _ConvertContext,
        responsive: list[tuple[str, dict[str, str]]] | None = None,
    ) -> list[SlintNode]:
        ctx.callbacks.add("callback open-link(string);")
        resp = responsive if responsive is not None else self._translate_responsive(node, ctx)
        escaped_href = _escape_literal(node.attributes.get("href", ""))
        link_text = _apply_text_transform(node.text, node.styles.get("text-transform"))
        text_node = SlintNode(
            element="Text",
            properties=[
                SlintProperty("text", link_text, "string"),
                *self._collect_css_props(node.styles, "text", responsive=resp),
            ],
        )
        paint_props = self._collect_css_props(node.styles, "paint", responsive=resp)
        if any(p.name in RECTANGLE_ONLY_PROPS for p in paint_props):
            wrapper_props, remaining_paint = self._partition_surface_props(paint_props)
            padding_props = [
                p
                for p in self._collect_css_props(node.styles, "layout", responsive=resp)
                if p.name in _PADDING_PROPS
            ]
            touch_children: list[SlintNode | SlintComment] = (
                [
                    SlintNode(
                        element="HorizontalLayout",
                        properties=padding_props,
                        children=[text_node],
                    )
                ]
                if padding_props
                else [text_node]
            )
            touch_node = SlintNode(
                element="TouchArea",
                properties=[
                    SlintProperty("mouse-cursor", "pointer", "raw"),
                    *remaining_paint,
                ],
                handlers=[
                    SlintHandler(
                        name="clicked",
                        body=f'root.open-link("{escaped_href}");',
                    )
                ],
                children=touch_children,
            )
            return [
                SlintNode(
                    element="Rectangle",
                    properties=wrapper_props,
                    children=[touch_node],
                )
            ]

        return [
            SlintNode(
                element="TouchArea",
                properties=[
                    SlintProperty("mouse-cursor", "pointer", "raw"),
                    *paint_props,
                ],
                handlers=[
                    SlintHandler(
                        name="clicked",
                        body=f'root.open-link("{escaped_href}");',
                    )
                ],
                children=[text_node],
            )
        ]

    def _convert_decorated(
        self,
        node: IRNode,
        spec: dict,
        responsive: list[tuple[str, dict[str, str]]] | None = None,
    ) -> list[SlintNode]:
        text_val = _apply_text_transform(node.text, node.styles.get("text-transform"))
        text_node = SlintNode(
            element="Text",
            properties=[
                SlintProperty("text", text_val, "string"),
                *self._collect_css_props(node.styles, "text", responsive=responsive),
            ],
        )
        style = spec["style"]
        if style == "highlight":
            bg = node.styles.get("background", "#fef08a")
            return [
                SlintNode(
                    element="Rectangle",
                    properties=[SlintProperty("background", bg, "raw")],
                    children=[text_node],
                )
            ]

        color = node.styles.get("color", "#000000")
        wrapper = "VerticalLayout" if style == "underline" else "Rectangle"
        line_node = SlintNode(
            element="Rectangle",
            properties=[
                SlintProperty("height", "1px", "raw"),
                SlintProperty("background", color, "raw"),
            ],
            inline=True,
        )
        return [SlintNode(element=wrapper, children=[text_node, line_node])]

    def _convert_list(
        self,
        node: IRNode,
        spec: dict,
        ctx: _ConvertContext,
        responsive: list[tuple[str, dict[str, str]]] | None = None,
    ) -> list[SlintNode]:
        ordered = spec.get("ordered", False)
        layout_props = self._collect_css_props(
            node.styles, "layout", responsive=responsive
        )
        items: list[SlintNode | SlintComment] = []
        idx = 1
        for child in node.children:
            if child.tag != "li":
                continue
            marker = f"{idx}." if ordered else "•"
            idx += 1
            marker_node = SlintNode(
                element="Text",
                properties=[SlintProperty("text", marker, "string")],
                inline=True,
            )
            if child.children:
                body = self._convert_children(child, ctx)
            else:
                body = [
                    SlintNode(
                        element="Text",
                        properties=[SlintProperty("text", child.text, "string")],
                        inline=True,
                    )
                ]
            items.append(
                SlintNode(
                    element="HorizontalLayout",
                    properties=[SlintProperty("spacing", "6px", "raw")],
                    children=[marker_node, *body],
                )
            )
        return [
            SlintNode(
                element="VerticalLayout",
                properties=layout_props,
                children=items,
            )
        ]

    def _convert_select(
        self,
        node: IRNode,
        ctx: _ConvertContext,
        responsive: list[tuple[str, dict[str, str]]] | None = None,
    ) -> list[SlintNode]:
        ctx.imports.add("ComboBox")
        resp = responsive if responsive is not None else self._translate_responsive(node, ctx)
        paint_props = self._filter_widget_paint_props(
            self._collect_css_props(node.styles, "paint", responsive=resp),
            "ComboBox",
            node,
            ctx,
        )
        options = _collect_options(node)
        return [
            SlintNode(
                element="ComboBox",
                properties=[
                    SlintProperty("model", options, "string_list"),
                    *paint_props,
                ],
            )
        ]

    def _convert_fieldset(self, node: IRNode, ctx: _ConvertContext) -> list[SlintNode]:
        ctx.imports.add("GroupBox")
        title = ""
        for child in node.children:
            if child.tag == "legend":
                title = child.text
                break
        return [
            SlintNode(
                element="GroupBox",
                properties=[SlintProperty("title", title, "string")],
                children=[
                    SlintNode(
                        element="VerticalLayout",
                        children=self._convert_children(node, ctx),
                    )
                ],
            )
        ]

    def _convert_table(
        self,
        node: IRNode,
        ctx: _ConvertContext,
        responsive: list[tuple[str, dict[str, str]]] | None = None,
    ) -> list[SlintNode]:
        return [
            SlintNode(
                element="GridLayout",
                properties=self._collect_css_props(
                    node.styles, "layout", responsive=responsive
                ),
                children=self._convert_children(node, ctx),
            )
        ]

    def _convert_table_row(self, node: IRNode, ctx: _ConvertContext) -> list[SlintNode]:
        return [
            SlintNode(
                element="Row",
                children=self._convert_children(node, ctx),
            )
        ]

    def _convert_table_cell(
        self,
        node: IRNode,
        ctx: _ConvertContext,
        responsive: list[tuple[str, dict[str, str]]] | None = None,
    ) -> list[SlintNode]:
        props = self._collect_css_props(node.styles, "paint", responsive=responsive)
        colspan = node.attributes.get("colspan")
        if colspan:
            props.append(SlintProperty("colspan", colspan, "raw"))
        rowspan = node.attributes.get("rowspan")
        if rowspan:
            props.append(SlintProperty("rowspan", rowspan, "raw"))

        if node.children:
            body = self._convert_children(node, ctx)
        else:
            body = [
                SlintNode(
                    element="Text",
                    properties=[
                        SlintProperty("text", node.text, "string"),
                        *self._collect_css_props(
                            node.styles, "text", responsive=responsive
                        ),
                    ],
                )
            ]
        return [SlintNode(element="Rectangle", properties=props, children=body)]

    def _convert_node(
        self,
        node: IRNode,
        ctx: _ConvertContext,
        _positioned: bool = False,
    ) -> list[SlintNode | SlintComment]:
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

        resp = self._translate_responsive(node, ctx)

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

        self._emit_style_diagnostics(node, ctx)

        role = node.role
        out: list[SlintNode | SlintComment] = []
        if role == "container":
            out = self._convert_container(node, ctx, responsive=resp)
        elif role == "text":
            out = self._convert_simple_element(
                node,
                {**spec, "slint": "Text", "text_prop": "text"},
                ctx,
                responsive=resp,
            )
        elif role == "decorated":
            out = self._convert_decorated(node, spec, responsive=resp)
        elif role == "link":
            out = self._convert_link(node, ctx, responsive=resp)
        elif role == "list":
            out = self._convert_list(node, spec, ctx, responsive=resp)
        elif role == "list_item":
            return []
        elif role == "select":
            out = self._convert_select(node, ctx, responsive=resp)
        elif role == "fieldset":
            out = self._convert_fieldset(node, ctx)
        elif role == "table":
            out = self._convert_table(node, ctx, responsive=resp)
        elif role == "table_group":
            return self._convert_children(node, ctx)
        elif role == "table_row":
            out = self._convert_table_row(node, ctx)
        elif role == "table_cell":
            out = self._convert_table_cell(node, ctx, responsive=resp)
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
            out = self._convert_simple_element(node, input_spec, ctx, responsive=resp)
        elif role in ("widget", "media", "void"):
            out = self._convert_simple_element(node, spec, ctx, responsive=resp)

        if not out:
            return []

        if not _positioned:
            if node.styles.get("position") == "relative":
                out = self._apply_relative_offset(node, out)
            out = self._apply_margin_wrapper(node, out)

        if isinstance(out[0], SlintNode):
            _reconcile_dimension_constraints(out[0])

        if condition and isinstance(out[0], SlintNode):
            out[0].condition = condition

        return out

    def convert(self, ir_doc: IRDocument) -> SlintDocument:
        ctx = _ConvertContext(
            imports={"Palette"},
            callbacks=set(),
            diagnostics=list(ir_doc.diagnostics),
        )
        root_resp = self._translate_responsive(ir_doc.root, ctx)
        body_children = self._convert_container(
            ir_doc.root, ctx, skip_paint=True, responsive=root_resp
        )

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

        raw_window_props = self._collect_css_props(
            ir_doc.root.styles, "paint", responsive=window_resp, ctx=ctx, tag_name="body"
        )
        window_props = [
            p
            for p in raw_window_props
            if not (
                p.name in ("width", "height")
                and isinstance(p.value, str)
                and (p.value == "auto" or _is_percent(p.value))
            )
        ]
        window_handlers = [
            SlintHandler(
                name="init",
                body="Palette.color-scheme = ColorScheme.light;",
            )
        ]

        return SlintDocument(
            title=ir_doc.title,
            component_name="App",
            imports=sorted(ctx.imports),
            callbacks=sorted(ctx.callbacks),
            properties=window_props,
            handlers=window_handlers,
            children=body_children,
            diagnostics=ctx.diagnostics,
        )
