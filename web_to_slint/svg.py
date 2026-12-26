"""Pure-stdlib inline SVG and local SVG sprite (<use href="...#id">) parser.

Extracts vector primitives into Slint Path specifications while strictly validating
local asset containment via resolve_web_asset(). Unsupported SVG features emit
explicit diagnostics instead of being silently ignored.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

from .assets import resolve_web_asset
from .css_color import is_transparent_color, replace_color_functions
from .ir import Diagnostic, IRNode

_SVG_NS_RE = re.compile(r"^\{[^}]*\}")
_UNSUPPORTED_SVG_TAGS = frozenset(
    {
        "filter",
        "mask",
        "text",
        "tspan",
        "lineargradient",
        "radialgradient",
        "pattern",
        "image",
        "foreignobject",
        "animate",
        "animatetransform",
        "set",
    }
)
_VIEWBOX_RE = re.compile(r"[,\s]+")
_SVG_ATTR_ALIASES: dict[str, str] = {
    "strokewidth": "stroke-width",
    "strokelinecap": "stroke-linecap",
    "strokelinejoin": "stroke-linejoin",
    "strokeopacity": "stroke-opacity",
    "strokedasharray": "stroke-dasharray",
    "strokedashoffset": "stroke-dashoffset",
    "strokemiterlimit": "stroke-miterlimit",
    "fillrule": "fill-rule",
    "fillopacity": "fill-opacity",
    "cliprule": "clip-rule",
    "clippath": "clip-path",
}


def _normalize_svg_attrs(raw_attrs: dict[str, str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in raw_attrs.items():
        lk = k.lower()
        out[_SVG_ATTR_ALIASES.get(lk, lk)] = v
    return out


@dataclass(frozen=True)
class SVGPathSpec:
    """Single vector path primitive ready for Slint `Path` emission."""

    commands: str
    fill: str | None = None
    stroke: str | None = None
    stroke_width: str | None = None
    fill_rule: str | None = None
    viewbox_x: float = 0.0
    viewbox_y: float = 0.0
    viewbox_width: float = 24.0
    viewbox_height: float = 24.0
    fill_uses_current_color: bool = False
    stroke_uses_current_color: bool = False


def _local_tag(tag: str) -> str:
    return _SVG_NS_RE.sub("", tag).strip().lower()


def _parse_viewbox(raw: str | None) -> tuple[float, float, float, float] | None:
    if not raw:
        return None
    parts = [p for p in _VIEWBOX_RE.split(raw.strip()) if p]
    if len(parts) != 4:
        return None
    try:
        x, y, w, h = (float(p) for p in parts)
    except ValueError:
        return None
    if w <= 0 or h <= 0:
        return None
    return x, y, w, h


def _parse_float(raw: str | None, default: float = 0.0) -> float:
    if raw is None:
        return default
    s = re.sub(r"(?:px|pt|em|rem)$", "", raw.strip(), flags=re.IGNORECASE)
    try:
        return float(s)
    except ValueError:
        return default


def _normalize_paint(raw: str | None, current_color: str | None) -> tuple[str | None, bool]:
    if raw is None:
        return None, False
    s = raw.strip()
    if not s or s.lower() == "none":
        return None, False
    if s.lower() == "currentcolor":
        return (current_color or "#0f172a"), True
    if is_transparent_color(s):
        return None, False
    return replace_color_functions(s, current_color=current_color), False


def _fmt_num(val: float) -> str:
    if abs(val - round(val)) < 1e-6:
        return str(int(round(val)))
    return f"{val:.3f}".rstrip("0").rstrip(".")


def _shape_to_path(tag: str, attrs: dict[str, str]) -> str | None:
    if tag == "path":
        d = (attrs.get("d") or "").strip()
        return d if d else None
    if tag == "rect":
        x = _parse_float(attrs.get("x"), 0.0)
        y = _parse_float(attrs.get("y"), 0.0)
        w = _parse_float(attrs.get("width"), 0.0)
        h = _parse_float(attrs.get("height"), 0.0)
        if w <= 0 or h <= 0:
            return None
        return (
            f"M{_fmt_num(x)} {_fmt_num(y)}"
            f"h{_fmt_num(w)}v{_fmt_num(h)}h{_fmt_num(-w)}z"
        )
    if tag == "circle":
        cx = _parse_float(attrs.get("cx"), 0.0)
        cy = _parse_float(attrs.get("cy"), 0.0)
        r = _parse_float(attrs.get("r"), 0.0)
        if r <= 0:
            return None
        return (
            f"M{_fmt_num(cx - r)} {_fmt_num(cy)}"
            f"A{_fmt_num(r)} {_fmt_num(r)} 0 1 0 {_fmt_num(cx + r)} {_fmt_num(cy)}"
            f"A{_fmt_num(r)} {_fmt_num(r)} 0 1 0 {_fmt_num(cx - r)} {_fmt_num(cy)}Z"
        )
    if tag == "line":
        x1 = _parse_float(attrs.get("x1"), 0.0)
        y1 = _parse_float(attrs.get("y1"), 0.0)
        x2 = _parse_float(attrs.get("x2"), 0.0)
        y2 = _parse_float(attrs.get("y2"), 0.0)
        return f"M{_fmt_num(x1)} {_fmt_num(y1)}L{_fmt_num(x2)} {_fmt_num(y2)}"
    if tag in ("polyline", "polygon"):
        raw_pts = (attrs.get("points") or "").strip()
        nums = [float(v) for v in _VIEWBOX_RE.split(raw_pts) if v]
        if len(nums) < 4 or len(nums) % 2 != 0:
            return None
        cmds = [f"M{_fmt_num(nums[0])} {_fmt_num(nums[1])}"]
        for idx in range(2, len(nums), 2):
            cmds.append(f"L{_fmt_num(nums[idx])} {_fmt_num(nums[idx + 1])}")
        if tag == "polygon":
            cmds.append("Z")
        return " ".join(cmds)
    return None


def _get_href(attrs: dict[str, str]) -> str | None:
    for key in ("href", "xlink:href", "{http://www.w3.org/1999/xlink}href"):
        val = attrs.get(key)
        if val:
            return val.strip()
    return None


def _extract_from_xml_element(
    elem: ET.Element,
    viewbox: tuple[float, float, float, float],
    inherited_fill: str | None,
    inherited_stroke: str | None,
    inherited_stroke_width: str | None,
    current_color: str | None,
    out: list[SVGPathSpec],
    diagnostics: list[Diagnostic] | None,
    source_label: str,
) -> None:
    tag = _local_tag(elem.tag)
    if tag in ("defs", "title", "desc", "metadata"):
        return
    if tag in _UNSUPPORTED_SVG_TAGS:
        if diagnostics is not None:
            diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=f"unsupported SVG element <{tag}> in {source_label}",
                    tag="svg",
                )
            )
        return

    attrs = _normalize_svg_attrs(elem.attrib)
    fill_raw = attrs.get("fill", inherited_fill)
    stroke_raw = attrs.get("stroke", inherited_stroke)
    sw_raw = attrs.get("stroke-width", inherited_stroke_width)

    if tag in ("svg", "symbol", "g"):
        for child in elem:
            _extract_from_xml_element(
                child,
                viewbox,
                fill_raw,
                stroke_raw,
                sw_raw,
                current_color,
                out,
                diagnostics,
                source_label,
            )
        return

    cmds = _shape_to_path(tag, attrs)
    if not cmds:
        return

    fill, fill_cc = _normalize_paint(fill_raw, current_color)
    stroke, stroke_cc = _normalize_paint(stroke_raw, current_color)
    # If neither fill nor stroke is specified, default SVG fill is currentColor/black.
    if fill_raw is None and stroke_raw is None:
        fill = current_color or "#000000"
        fill_cc = True
    sw: str | None = None
    if stroke:
        if sw_raw:
            sw_num = _parse_float(sw_raw, 1.0)
            sw = f"{_fmt_num(sw_num)}px"
        else:
            sw = "1px"
    fill_rule_raw = (attrs.get("fill-rule") or "").strip().lower()
    fill_rule = fill_rule_raw if fill_rule_raw in ("evenodd", "nonzero") else None

    out.append(
        SVGPathSpec(
            commands=cmds,
            fill=fill,
            stroke=stroke,
            stroke_width=sw,
            fill_rule=fill_rule,
            viewbox_x=viewbox[0],
            viewbox_y=viewbox[1],
            viewbox_width=viewbox[2],
            viewbox_height=viewbox[3],
            fill_uses_current_color=fill_cc,
            stroke_uses_current_color=stroke_cc,
        )
    )


def _extract_from_sprite(
    href: str,
    web_root: Path | None,
    public_dir: Path | None,
    base_url: str,
    current_color: str | None,
    inherited_fill: str | None,
    inherited_stroke: str | None,
    inherited_stroke_width: str | None,
    diagnostics: list[Diagnostic] | None,
) -> list[SVGPathSpec] | None:
    if "#" not in href:
        if diagnostics is not None:
            diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=f"SVG <use> href '{href}' missing #symbol-id fragment",
                    tag="svg",
                )
            )
        return None
    file_part, symbol_id = href.split("#", 1)
    symbol_id = symbol_id.strip()
    if not file_part or not symbol_id:
        return None
    if web_root is None:
        if diagnostics is not None:
            diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=f"cannot resolve SVG sprite '{href}' without web_root",
                    tag="svg",
                )
            )
        return None

    resolved, err = resolve_web_asset(
        file_part,
        web_root=web_root,
        public_dir=public_dir,
        base_url=base_url,
    )
    if resolved is None:
        if diagnostics is not None and err:
            diagnostics.append(
                Diagnostic(level="warning", message=f"SVG sprite {err}", tag="svg")
            )
        return None

    try:
        tree = ET.fromstring(resolved.read_text(encoding="utf-8"))
    except (OSError, ET.ParseError) as exc:
        if diagnostics is not None:
            diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=f"failed to parse SVG sprite '{file_part}': {exc}",
                    tag="svg",
                )
            )
        return None

    target_sym: ET.Element | None = None
    for el in tree.iter():
        if el.attrib.get("id") == symbol_id:
            target_sym = el
            break
    if target_sym is None:
        if diagnostics is not None:
            diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=f"SVG symbol '#{symbol_id}' not found in '{file_part}'",
                    tag="svg",
                )
            )
        return None

    vb = (
        _parse_viewbox(target_sym.attrib.get("viewBox") or target_sym.attrib.get("viewbox"))
        or _parse_viewbox(tree.attrib.get("viewBox") or tree.attrib.get("viewbox"))
        or (0.0, 0.0, 24.0, 24.0)
    )
    paths: list[SVGPathSpec] = []
    _extract_from_xml_element(
        target_sym,
        vb,
        inherited_fill,
        inherited_stroke,
        inherited_stroke_width,
        current_color,
        paths,
        diagnostics,
        f"{file_part}#{symbol_id}",
    )
    return paths if paths else None


def _extract_from_ir_children(
    node: IRNode,
    viewbox: tuple[float, float, float, float],
    inherited_fill: str | None,
    inherited_stroke: str | None,
    inherited_stroke_width: str | None,
    current_color: str | None,
    web_root: Path | None,
    public_dir: Path | None,
    base_url: str,
    use_href_override: str | None,
    out: list[SVGPathSpec],
    diagnostics: list[Diagnostic] | None,
) -> None:
    for child in node.children:
        if not isinstance(child, IRNode):
            continue
        tag = child.tag.lower()
        if tag in ("defs", "title", "desc", "metadata"):
            continue
        if tag in _UNSUPPORTED_SVG_TAGS:
            if diagnostics is not None:
                diagnostics.append(
                    Diagnostic(
                        level="warning",
                        message=f"unsupported SVG element <{tag}> in inline <svg>",
                        tag="svg",
                    )
                )
            continue

        attrs = _normalize_svg_attrs(child.attributes)
        fill_raw = attrs.get("fill", inherited_fill)
        stroke_raw = attrs.get("stroke", inherited_stroke)
        sw_raw = attrs.get("stroke-width", inherited_stroke_width)

        if tag == "g":
            _extract_from_ir_children(
                child,
                viewbox,
                fill_raw,
                stroke_raw,
                sw_raw,
                current_color,
                web_root,
                public_dir,
                base_url,
                use_href_override,
                out,
                diagnostics,
            )
            continue

        if tag == "use":
            href = use_href_override or _get_href(attrs)
            if not href:
                continue
            sprite_paths = _extract_from_sprite(
                href,
                web_root=web_root,
                public_dir=public_dir,
                base_url=base_url,
                current_color=current_color,
                inherited_fill=fill_raw,
                inherited_stroke=stroke_raw,
                inherited_stroke_width=sw_raw,
                diagnostics=diagnostics,
            )
            if sprite_paths:
                out.extend(sprite_paths)
            continue

        cmds = _shape_to_path(tag, attrs)
        if not cmds:
            continue
        fill, fill_cc = _normalize_paint(fill_raw, current_color)
        stroke, stroke_cc = _normalize_paint(stroke_raw, current_color)
        if fill_raw is None and stroke_raw is None:
            fill = current_color or "#000000"
            fill_cc = True
        sw: str | None = None
        if stroke:
            if sw_raw:
                sw_num = _parse_float(sw_raw, 1.0)
                sw = f"{_fmt_num(sw_num)}px"
            else:
                sw = "1px"
        fill_rule_raw = (attrs.get("fill-rule") or "").strip().lower()
        fill_rule = fill_rule_raw if fill_rule_raw in ("evenodd", "nonzero") else None
        out.append(
            SVGPathSpec(
                commands=cmds,
                fill=fill,
                stroke=stroke,
                stroke_width=sw,
                fill_rule=fill_rule,
                viewbox_x=viewbox[0],
                viewbox_y=viewbox[1],
                viewbox_width=viewbox[2],
                viewbox_height=viewbox[3],
                fill_uses_current_color=fill_cc,
                stroke_uses_current_color=stroke_cc,
            )
        )


def extract_svg_paths_from_ir(
    svg_node: IRNode,
    *,
    web_root: Path | None = None,
    public_dir: Path | None = None,
    base_url: str = "/",
    diagnostics: list[Diagnostic] | None = None,
    use_href_override: str | None = None,
) -> list[SVGPathSpec] | None:
    """Extract Slint Path specs from an IR <svg> node (inline shapes or <use> sprite)."""
    attrs = _normalize_svg_attrs(svg_node.attributes)
    vb = _parse_viewbox(attrs.get("viewbox"))
    if vb is None:
        w = _parse_float(attrs.get("width"), 24.0)
        h = _parse_float(attrs.get("height"), 24.0)
        vb = (0.0, 0.0, w if w > 0 else 24.0, h if h > 0 else 24.0)

    current_color = svg_node.styles.get("color")
    if current_color:
        current_color = replace_color_functions(current_color)
    inherited_fill = attrs.get("fill") or svg_node.styles.get("fill")
    inherited_stroke = attrs.get("stroke") or svg_node.styles.get("stroke")
    inherited_sw = attrs.get("stroke-width") or svg_node.styles.get("stroke-width")

    paths: list[SVGPathSpec] = []
    _extract_from_ir_children(
        svg_node,
        vb,
        inherited_fill,
        inherited_stroke,
        inherited_sw,
        current_color,
        web_root,
        public_dir,
        base_url,
        use_href_override,
        paths,
        diagnostics,
    )
    return paths if paths else None
