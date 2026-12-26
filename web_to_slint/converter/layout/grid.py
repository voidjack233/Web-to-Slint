from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from ...css import media_condition_to_slint, parse_px
from ...ir import Diagnostic, IRChild, IRNode, IRRepeatNode
from ..ast import (
    SlintComment,
    SlintNode,
    SlintProperty,
    SlintSlot,
    _LENGTH_LIKE_SLINT_PROPS,
    _build_ternary,
    _get_prop_value,
    _set_or_replace_prop,
)
from ..context import ConverterProtocol, _ConvertContext, _is_percent
from ..expressions import resolve_static_iterable
from ..sizing import (
    _is_definite_length,
    _reconcile_dimension_constraints,
    _resolve_percent_for_length,
    _sanitize_layout_child_sizing,
    _split_top_level_commas,
    _split_top_level_spaces,
)


@dataclass
class _GridTrack:
    kind: Literal["fr", "px", "percent", "minmax", "auto", "min-content", "max-content"]
    value: str
    min_value: str | None = None
    max_value: str | None = None


@dataclass
class _GridPlacement:
    col: int
    row: int
    colspan: int = 1
    rowspan: int = 1


def _parse_fr_number(tok: str | None) -> float | None:
    if not tok:
        return None
    s = tok.strip()
    if not s.lower().endswith("fr"):
        return None
    num_str = s[:-2].strip()
    if not num_str:
        return 1.0
    try:
        val = float(num_str)
    except ValueError:
        return None
    return val if val >= 0.0 else None


def _format_stretch(val: float) -> str:
    if val <= 0.0:
        return "0"
    if abs(val - round(val)) < 1e-6:
        return str(int(round(val)))
    return f"{val:.6f}".rstrip("0").rstrip(".")


def _normalize_track_bound(tok: str) -> str:
    s = tok.strip()
    if s == "0":
        return "0px"
    return s


def _parse_single_track(token: str) -> _GridTrack:
    tok = token.strip()
    low = tok.lower()
    fr_num = _parse_fr_number(tok)
    if fr_num is not None:
        return _GridTrack(kind="fr", value=_format_stretch(fr_num))
    if low.startswith("minmax(") and low.endswith(")"):
        inner = tok[7:-1]
        parts = _split_top_level_commas(inner)
        if len(parts) == 2:
            return _GridTrack(
                kind="minmax",
                value=tok,
                min_value=_normalize_track_bound(parts[0]),
                max_value=_normalize_track_bound(parts[1]),
            )
    if low.startswith("fit-content(") and low.endswith(")"):
        bound = _normalize_track_bound(tok[12:-1])
        return _GridTrack(
            kind="minmax",
            value=tok,
            min_value="min-content",
            max_value=bound,
        )
    if low == "min-content":
        return _GridTrack(kind="min-content", value="min-content")
    if low == "max-content":
        return _GridTrack(kind="max-content", value="max-content")
    if low == "auto":
        return _GridTrack(kind="auto", value="auto")
    if _is_percent(tok):
        return _GridTrack(kind="percent", value=tok)
    if parse_px(tok) is not None:
        return _GridTrack(kind="px", value=_normalize_track_bound(tok))
    return _GridTrack(kind="auto", value=tok)


def _parse_grid_tracks(
    template: str,
    child_count: int,
    diagnostics: list[Diagnostic],
    tag_name: str,
) -> list[_GridTrack]:
    stripped = template.strip()
    low = stripped.lower()
    if not stripped or low == "none":
        return []
    if "subgrid" in low:
        diagnostics.append(
            Diagnostic(
                level="info",
                message="grid subgrid is not natively supported; using implicit tracks",
                tag=tag_name,
            )
        )
        return []

    tracks: list[_GridTrack] = []
    for tok in _split_top_level_spaces(stripped):
        if tok.startswith("[") and tok.endswith("]"):
            continue
        m = re.match(r"^repeat\(\s*([^,]+)\s*,\s*(.+)\s*\)$", tok, flags=re.IGNORECASE)
        if m:
            count_raw = m.group(1).strip().lower()
            inner_tracks = [
                _parse_single_track(t)
                for t in _split_top_level_spaces(m.group(2))
                if not (t.startswith("[") and t.endswith("]"))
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


def _track_fr_weight(track: _GridTrack) -> float:
    if track.kind == "fr":
        try:
            return max(0.0, float(track.value))
        except ValueError:
            return 0.0
    if track.kind == "minmax":
        fr_v = _parse_fr_number(track.max_value)
        if fr_v is not None:
            return fr_v
    return 0.0


def _compute_track_cell_props(
    tracks: list[_GridTrack],
    track_index: int,
    axis: Literal["h", "v"],
    auto_tracks: list[_GridTrack] | None = None,
    has_definite_axis_size: bool = False,
) -> dict[str, str]:
    extras = auto_tracks or []
    if track_index < len(tracks):
        track = tracks[track_index]
    elif extras:
        track = extras[(track_index - len(tracks)) % len(extras)]
    else:
        return {}

    all_tracks = [*tracks, *extras]
    max_fr = max((_track_fr_weight(t) for t in all_tracks), default=0.0)
    has_any_fr = max_fr > 0.0

    if axis == "h":
        size_p, min_p, max_p, pref_p, stretch_p = (
            "width",
            "min-width",
            "max-width",
            "preferred-width",
            "horizontal-stretch",
        )
    else:
        size_p, min_p, max_p, pref_p, stretch_p = (
            "height",
            "min-height",
            "max-height",
            "preferred-height",
            "vertical-stretch",
        )

    allow_zero_pref = (axis == "h") or has_definite_axis_size
    out: dict[str, str] = {}

    if track.kind == "fr":
        fr_val = _track_fr_weight(track)
        out[stretch_p] = _format_stretch(fr_val / max_fr) if max_fr > 0.0 else "1"
        if allow_zero_pref:
            out[min_p] = "0px"
            out[pref_p] = "0px"
    elif track.kind == "px":
        out[size_p] = track.value
        out[stretch_p] = "0"
    elif track.kind == "percent":
        out[size_p] = track.value
        out[stretch_p] = "0"
    elif track.kind == "minmax":
        min_v = track.min_value or ""
        max_v = track.max_value or ""
        max_fr_v = _parse_fr_number(max_v)
        min_is_px = parse_px(min_v) is not None
        min_is_pct = _is_percent(min_v)
        max_is_px = parse_px(max_v) is not None
        max_is_pct = _is_percent(max_v)

        if max_fr_v is not None:
            out[stretch_p] = _format_stretch(max_fr_v / max_fr) if max_fr > 0.0 else "1"
            if min_is_px:
                out[min_p] = min_v
                if axis == "h" or has_definite_axis_size:
                    out[pref_p] = min_v
            elif min_is_pct:
                out[pref_p] = min_v
            elif min_v.lower() in ("auto", "min-content") and allow_zero_pref:
                out[pref_p] = "0px"
        elif max_is_px or max_is_pct:
            if min_is_px:
                out[min_p] = min_v
            if max_is_px:
                out[max_p] = max_v
                if min_v.lower() == "min-content" and axis == "h":
                    out[pref_p] = "0px"
                else:
                    out[pref_p] = max_v
            else:
                out[pref_p] = max_v
            out[stretch_p] = "0" if has_any_fr else "1"
        else:
            if min_is_px:
                out[min_p] = min_v
            elif min_is_pct:
                out[pref_p] = min_v
            out[stretch_p] = "0" if has_any_fr else "1"
    elif track.kind == "auto":
        if has_any_fr:
            out[stretch_p] = "0"
    elif track.kind == "min-content":
        out[stretch_p] = "0"
        if axis == "h":
            out[pref_p] = "0px"
    elif track.kind == "max-content":
        out[stretch_p] = "0"

    return out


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
    row_count: int = 0,
    auto_flow: str = "row",
    child_style_overrides: dict[int, dict[str, str]] | None = None,
) -> list[_GridPlacement]:
    """Place grid items following CSS Grid §8.5 multi-pass ordering.

    Pass 1: definite row AND definite column
    Pass 2: definite row only (auto column)
    Pass 3: definite column only (auto row)
    Pass 4: auto-placed items (row/column cursor, or (0, 0) in dense mode)
    """
    cols = max(1, col_count)
    rows = max(1, row_count) if row_count > 0 else 0
    flow_low = auto_flow.strip().lower()
    is_col_flow = "column" in flow_low
    is_dense = "dense" in flow_low
    occupied: set[tuple[int, int]] = set()
    cursor_row = 0
    cursor_col = 0
    placements: list[_GridPlacement | None] = [None] * len(children)

    def _fits(r0: int, c0: int, rspan: int, cspan: int) -> bool:
        return not any(
            (r0 + dr, c0 + dc) in occupied
            for dr in range(rspan)
            for dc in range(cspan)
        )

    def _mark(r0: int, c0: int, rspan: int, cspan: int) -> None:
        for dr in range(rspan):
            for dc in range(cspan):
                occupied.add((r0 + dr, c0 + dc))

    parsed_specs: list[tuple[int, int | None, int, int | None, int]] = []
    for idx, child in enumerate(children):
        cs = child.styles
        if child_style_overrides and idx in child_style_overrides:
            cs = {**cs, **child_style_overrides[idx]}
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
            rows,
        )
        if not is_col_flow or col_count > 0:
            colspan = min(colspan, cols)
        if is_col_flow and rows > 0:
            rowspan = min(rowspan, rows)
        parsed_specs.append((idx, col_start, colspan, row_start, rowspan))

    # Pass 1: definite row AND definite column.
    for idx, col_start, colspan, row_start, rowspan in parsed_specs:
        if col_start is not None and row_start is not None:
            r, c = row_start, col_start
            _mark(r, c, rowspan, colspan)
            placements[idx] = _GridPlacement(col=c, row=r, colspan=colspan, rowspan=rowspan)

    # Pass 2: definite row only.
    for idx, col_start, colspan, row_start, rowspan in parsed_specs:
        if placements[idx] is not None:
            continue
        if row_start is not None and col_start is None:
            r = row_start
            c = 0
            while not _fits(r, c, rowspan, colspan):
                c += 1
            _mark(r, c, rowspan, colspan)
            placements[idx] = _GridPlacement(col=c, row=r, colspan=colspan, rowspan=rowspan)

    # Pass 3: definite column only.
    for idx, col_start, colspan, row_start, rowspan in parsed_specs:
        if placements[idx] is not None:
            continue
        if col_start is not None and row_start is None:
            r = 0 if is_dense else cursor_row
            c = col_start
            while not _fits(r, c, rowspan, colspan):
                r += 1
            _mark(r, c, rowspan, colspan)
            placements[idx] = _GridPlacement(col=c, row=r, colspan=colspan, rowspan=rowspan)

    # Pass 4: auto-placed items.
    for idx, col_start, colspan, row_start, rowspan in parsed_specs:
        if placements[idx] is not None:
            continue
        if is_col_flow:
            max_rows = rows if rows > 0 else max(1, len(children))
            r, c = (0, 0) if is_dense else (cursor_row, cursor_col)
            while True:
                if r + rowspan > max_rows:
                    c += 1
                    r = 0
                if _fits(r, c, rowspan, colspan):
                    break
                r += 1
            if not is_dense:
                cursor_row = r + rowspan
                cursor_col = c
                if cursor_row >= max_rows:
                    cursor_col += 1
                    cursor_row = 0
        else:
            r, c = (0, 0) if is_dense else (cursor_row, cursor_col)
            while True:
                if c + colspan > cols:
                    r += 1
                    c = 0
                if _fits(r, c, rowspan, colspan):
                    break
                c += 1
            if not is_dense:
                cursor_row = r
                cursor_col = c + colspan
                if cursor_col >= cols:
                    cursor_row += 1
                    cursor_col = 0
        _mark(r, c, rowspan, colspan)
        placements[idx] = _GridPlacement(col=c, row=r, colspan=colspan, rowspan=rowspan)

    return [p for p in placements if p is not None]


def convert_grid_container(
    converter: ConverterProtocol,
    node: IRNode,
    flow_children: list[IRNode],
    layout_props: list[SlintProperty],
    responsive: list[tuple[str, dict[str, str]]],
    ctx: _ConvertContext,
) -> SlintNode:
    styles = node.styles
    _PLACEMENT_KEYS = (
        "grid-column",
        "grid-row",
        "grid-column-start",
        "grid-column-end",
        "grid-row-start",
        "grid-row-end",
    )
    col_template = styles.get("grid-template-columns", "")
    row_template = styles.get("grid-template-rows", "")
    auto_col_template = styles.get("grid-auto-columns", "")
    auto_row_template = styles.get("grid-auto-rows", "")
    auto_flow = styles.get("grid-auto-flow", "row")
    has_definite_height = _is_definite_length(
        styles.get("height"), ctx.parent_definite_height
    )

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
    auto_col_tracks = (
        _parse_grid_tracks(
            auto_col_template, len(flow_children), ctx.diagnostics, node.tag
        )
        if auto_col_template
        else []
    )
    auto_row_tracks = (
        _parse_grid_tracks(
            auto_row_template, len(flow_children), ctx.diagnostics, node.tag
        )
        if auto_row_template
        else []
    )

    has_child_placement = any(
        any(k in c.styles for k in _PLACEMENT_KEYS) for c in flow_children
    )

    # Collect ordered unique responsive conditions affecting grid layout or child placement.
    _GRID_KEYS = (
        "grid-template-columns",
        "grid-template-rows",
        "grid-auto-columns",
        "grid-auto-rows",
        "grid-auto-flow",
        "height",
    )
    resp_cond_order: list[str] = []
    resp_container_styles: dict[str, dict[str, str]] = {}
    for cond, rs in responsive:
        if any(k in rs for k in _GRID_KEYS):
            if cond not in resp_container_styles:
                resp_cond_order.append(cond)
                resp_container_styles[cond] = {}
            resp_container_styles[cond].update(rs)

    resp_child_styles: dict[str, dict[int, dict[str, str]]] = {}
    for idx, child in enumerate(flow_children):
        for raw_cond, crs in child.responsive_styles:
            if not any(k in crs for k in _PLACEMENT_KEYS):
                continue
            slint_cond = media_condition_to_slint(raw_cond)
            if slint_cond is None:
                continue
            if slint_cond not in resp_child_styles:
                resp_child_styles[slint_cond] = {}
            if slint_cond not in resp_cond_order:
                resp_cond_order.append(slint_cond)
            resp_child_styles[slint_cond].setdefault(idx, {}).update(crs)

    # Keep plain GridLayout when no templates, auto tracks, placements, or responsive grids are used.
    if (
        not col_tracks
        and not row_tracks
        and not auto_col_tracks
        and not auto_row_tracks
        and not has_child_placement
        and not resp_cond_order
        and "column" not in auto_flow.lower()
    ):
        prev_in_grid = ctx.in_grid_cell
        ctx.in_grid_cell = True
        try:
            plain_children = [
                item
                for child in flow_children
                for item in converter._convert_node(child, ctx)
            ]
        finally:
            ctx.in_grid_cell = prev_in_grid
        return SlintNode(
            element="GridLayout",
            properties=layout_props,
            children=plain_children,
        )

    base_col_count = len(col_tracks) if col_tracks else (
        1
        if (resp_cond_order or (row_tracks and "column" in auto_flow.lower()))
        else max(1, len(flow_children))
    )
    base_placements = _compute_grid_placements(
        flow_children,
        base_col_count,
        row_count=len(row_tracks),
        auto_flow=auto_flow,
    )

    # Precompute per-breakpoint tracks & placements (inheriting earlier overrides).
    resp_states: list[
        tuple[
            str,
            list[_GridTrack],
            list[_GridTrack],
            list[_GridTrack],
            list[_GridTrack],
            bool,
            list[_GridPlacement],
        ]
    ] = []
    cur_col_tracks = col_tracks
    cur_row_tracks = row_tracks
    cur_auto_cols = auto_col_tracks
    cur_auto_rows = auto_row_tracks
    cur_auto_flow = auto_flow
    cur_def_h = has_definite_height
    cur_child_over: dict[int, dict[str, str]] = {}

    for cond in resp_cond_order:
        rs = resp_container_styles.get(cond, {})
        if "grid-template-columns" in rs:
            cur_col_tracks = _parse_grid_tracks(
                rs["grid-template-columns"], len(flow_children), ctx.diagnostics, node.tag
            )
        if "grid-template-rows" in rs:
            cur_row_tracks = _parse_grid_tracks(
                rs["grid-template-rows"], len(flow_children), ctx.diagnostics, node.tag
            )
        if "grid-auto-columns" in rs:
            cur_auto_cols = _parse_grid_tracks(
                rs["grid-auto-columns"], len(flow_children), ctx.diagnostics, node.tag
            )
        if "grid-auto-rows" in rs:
            cur_auto_rows = _parse_grid_tracks(
                rs["grid-auto-rows"], len(flow_children), ctx.diagnostics, node.tag
            )
        if "grid-auto-flow" in rs:
            cur_auto_flow = rs["grid-auto-flow"]
        if "height" in rs:
            cur_def_h = _is_definite_length(rs["height"], ctx.parent_definite_height)
        if cond in resp_child_styles:
            for c_idx, c_rs in resp_child_styles[cond].items():
                cur_child_over.setdefault(c_idx, {}).update(c_rs)

        r_col_count = len(cur_col_tracks) if cur_col_tracks else (
            1
            if cur_row_tracks and "column" in cur_auto_flow.lower()
            else max(1, len(flow_children))
        )
        r_placements = _compute_grid_placements(
            flow_children,
            r_col_count,
            row_count=len(cur_row_tracks),
            auto_flow=cur_auto_flow,
            child_style_overrides=cur_child_over,
        )
        resp_states.append(
            (
                cond,
                cur_col_tracks,
                cur_row_tracks,
                cur_auto_cols,
                cur_auto_rows,
                cur_def_h,
                r_placements,
            )
        )

    def _apply_axis_track_props(
        cell: SlintNode,
        axis: Literal["h", "v"],
        base_props: dict[str, str],
        resp_props_list: list[tuple[str, dict[str, str]]],
    ) -> None:
        if axis == "h":
            size_p, min_p, max_p, pref_p, stretch_p, root_max = (
                "width",
                "min-width",
                "max-width",
                "preferred-width",
                "horizontal-stretch",
                "root.width",
            )
        else:
            size_p, min_p, max_p, pref_p, stretch_p, root_max = (
                "height",
                "min-height",
                "max-height",
                "preferred-height",
                "vertical-stretch",
                "root.height",
            )

        all_dicts = [base_props, *(d for _, d in resp_props_list)]
        if not any(all_dicts):
            return

        has_size = any(size_p in d for d in all_dicts)
        has_other = any(
            any(k in d for k in (min_p, max_p, pref_p)) for d in all_dicts
        )
        cell_has_other = any(
            _get_prop_value(cell, k) is not None
            for k in (size_p, min_p, max_p, stretch_p)
        )

        # Avoid mixing fixed width/height with min/max/preferred across breakpoints.
        if _get_prop_value(cell, size_p) is not None:
            return
        if has_size and (has_other or cell_has_other):
            def _expand_fixed(d: dict[str, str]) -> dict[str, str]:
                out = dict(d)
                if size_p in out:
                    v = out.pop(size_p)
                    out.setdefault(min_p, v)
                    out.setdefault(max_p, v)
                    out.setdefault(pref_p, v)
                return out

            base_props = _expand_fixed(base_props)
            resp_props_list = [(c, _expand_fixed(d)) for c, d in resp_props_list]
            all_dicts = [base_props, *(d for _, d in resp_props_list)]

        defaults = {
            size_p: "0px",
            min_p: "0px",
            max_p: root_max,
            pref_p: "0px",
            stretch_p: "1",
        }
        for prop_name in (size_p, min_p, max_p, pref_p, stretch_p):
            if not any(prop_name in d for d in all_dicts):
                continue
            if _get_prop_value(cell, prop_name) is not None:
                continue
            if prop_name == size_p and (
                _get_prop_value(cell, min_p) is not None
                or _get_prop_value(cell, max_p) is not None
                or (
                    _get_prop_value(cell, stretch_p) not in (None, "0", "0.0")
                )
            ):
                continue
            # If only a responsive state specifies fixed size without a base size, skip fabricating 0px.
            if prop_name == size_p and size_p not in base_props:
                continue
            # If a track sets percent min/max on an axis that doesn't mix with px, keep types compatible.
            b_val = base_props.get(prop_name, defaults[prop_name])
            overrides = [
                (c, d.get(prop_name, defaults[prop_name]))
                for c, d in resp_props_list
            ]
            # Guard percent vs non-percent type compatibility in Slint ternaries.
            if prop_name in _LENGTH_LIKE_SLINT_PROPS and overrides:
                all_vals = [b_val, *(v for _, v in overrides)]
                if any(_is_percent(v) for v in all_vals) and any(
                    not _is_percent(v) for v in all_vals
                ):
                    b_val = _resolve_percent_for_length(b_val, prop_name)
                    overrides = [
                        (c, _resolve_percent_for_length(v, prop_name))
                        for c, v in overrides
                    ]
            final_val = _build_ternary(b_val, overrides) if overrides else b_val
            _set_or_replace_prop(cell, SlintProperty(prop_name, final_val, "raw"))

    grid_children: list[SlintNode | SlintComment] = []
    prev_in_grid = ctx.in_grid_cell
    for idx, child in enumerate(flow_children):
        ctx.in_grid_cell = True
        try:
            rendered = converter._convert_node(child, ctx)
        finally:
            ctx.in_grid_cell = prev_in_grid
        if not rendered:
            continue
        if len(rendered) == 1 and isinstance(rendered[0], SlintNode):
            cell = rendered[0]
            bp = base_placements[idx]
            row_overrides = [
                (cond, str(pl[idx].row)) for cond, *_, pl in resp_states
            ]
            col_overrides = [
                (cond, str(pl[idx].col)) for cond, *_, pl in resp_states
            ]
            colspan_overrides = [
                (cond, str(pl[idx].colspan)) for cond, *_, pl in resp_states
            ]
            rowspan_overrides = [
                (cond, str(pl[idx].rowspan)) for cond, *_, pl in resp_states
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
            if bp.rowspan > 1 or any(val != "1" for _, val in rowspan_overrides):
                _set_or_replace_prop(
                    cell,
                    SlintProperty(
                        "rowspan",
                        _build_ternary(str(bp.rowspan), rowspan_overrides),
                        "raw",
                    ),
                )

            # Column track sizing across base + @media overrides (single-column cells).
            base_col_props = (
                _compute_track_cell_props(
                    col_tracks, bp.col, "h", auto_tracks=auto_col_tracks
                )
                if bp.colspan == 1
                else {}
            )
            resp_col_props = [
                (
                    cond,
                    _compute_track_cell_props(
                        r_cols, pl[idx].col, "h", auto_tracks=r_acols
                    )
                    if pl[idx].colspan == 1
                    else {},
                )
                for cond, r_cols, _, r_acols, _, _, pl in resp_states
            ]
            _apply_axis_track_props(cell, "h", base_col_props, resp_col_props)

            # Row track sizing across base + @media overrides (single-row cells).
            base_row_props = (
                _compute_track_cell_props(
                    row_tracks,
                    bp.row,
                    "v",
                    auto_tracks=auto_row_tracks,
                    has_definite_axis_size=has_definite_height,
                )
                if bp.rowspan == 1
                else {}
            )
            resp_row_props = [
                (
                    cond,
                    _compute_track_cell_props(
                        r_rows,
                        pl[idx].row,
                        "v",
                        auto_tracks=r_arows,
                        has_definite_axis_size=r_def_h,
                    )
                    if pl[idx].rowspan == 1
                    else {},
                )
                for cond, _, r_rows, _, r_arows, r_def_h, pl in resp_states
            ]
            _apply_axis_track_props(cell, "v", base_row_props, resp_row_props)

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


def convert_grid_with_non_ir_children(
    converter: ConverterProtocol,
    node: IRNode,
    flow_children: list[IRChild],
    layout_props: list[SlintProperty],
    ctx: _ConvertContext,
) -> SlintNode:
    styles = node.styles
    grid_items: list[SlintNode | SlintComment | SlintSlot] = []
    for fc in flow_children:
        if isinstance(fc, IRRepeatNode):
            static_iter = resolve_static_iterable(fc.iterable, ctx)
            if static_iter is not None:
                items_list, item_t = static_iter
                for idx_val, item_expr in enumerate(items_list):
                    if ctx.scope is not None:
                        ctx.scope.push_const_loop(
                            fc.item_name,
                            item_expr,
                            item_t,
                            fc.index_name,
                            idx_val,
                        )
                    try:
                        grid_items.extend(
                            converter._convert_child(
                                fc.template, ctx, parent_layout="GridLayout"
                            )
                        )
                    finally:
                        if ctx.scope is not None:
                            ctx.scope.pop_const_loop()
                continue
        grid_items.extend(
            converter._convert_child(fc, ctx, parent_layout="GridLayout")
        )
    col_tracks = (
        _parse_grid_tracks(
            styles.get("grid-template-columns", ""),
            len(grid_items),
            ctx.diagnostics,
            node.tag,
        )
        if styles.get("grid-template-columns")
        else []
    )
    auto_flow_col = "column" in styles.get("grid-auto-flow", "").lower()
    num_cols = (
        max(1, len(col_tracks))
        if col_tracks
        else (max(1, len(grid_items)) if auto_flow_col else 1)
    )
    placed_grid: list[SlintNode | SlintComment | SlintSlot] = []
    for g_idx, g_item in enumerate(grid_items):
        if isinstance(g_item, SlintNode):
            _set_or_replace_prop(
                g_item, SlintProperty("row", str(g_idx // num_cols), "raw")
            )
            _set_or_replace_prop(
                g_item, SlintProperty("col", str(g_idx % num_cols), "raw")
            )
            if col_tracks:
                track_props = _compute_track_cell_props(
                    col_tracks, g_idx % num_cols, "h"
                )
                for tp_k, tp_v in track_props.items():
                    if _get_prop_value(g_item, tp_k) is None:
                        g_item.properties.append(
                            SlintProperty(tp_k, tp_v, "raw")
                        )
            elif num_cols == 1 and _get_prop_value(g_item, "width") is None:
                if _get_prop_value(g_item, "horizontal-stretch") is None:
                    g_item.properties.append(
                        SlintProperty("horizontal-stretch", "1", "raw")
                    )
                if _get_prop_value(g_item, "min-width") is None:
                    g_item.properties.append(
                        SlintProperty("min-width", "0px", "raw")
                    )
            _sanitize_layout_child_sizing(g_item, "GridLayout")
            _reconcile_dimension_constraints(g_item)
        placed_grid.append(g_item)
    layout_node = SlintNode(
        element="GridLayout",
        properties=layout_props,
        children=placed_grid,
    )
    return layout_node
