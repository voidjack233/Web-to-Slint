from __future__ import annotations

import re

from .color import is_transparent_color, replace_color_functions
from .math import evaluate_css_math

INHERITED_PROPERTIES: frozenset[str] = frozenset(
    {
        "color",
        "font-size",
        "font-weight",
        "font-family",
        "font-style",
        "letter-spacing",
        "text-align",
        "white-space",
        "visibility",
        "list-style",
        "list-style-type",
        "scrollbar-color",
    }
)

_LENGTH_PROPERTIES: frozenset[str] = frozenset(
    {
        "width",
        "height",
        "min-width",
        "min-height",
        "max-width",
        "max-height",
        "padding",
        "padding-top",
        "padding-right",
        "padding-bottom",
        "padding-left",
        "margin",
        "margin-top",
        "margin-right",
        "margin-bottom",
        "margin-left",
        "gap",
        "row-gap",
        "column-gap",
        "border-width",
        "border-top-width",
        "border-right-width",
        "border-bottom-width",
        "border-left-width",
        "border-radius",
        "border-top-left-radius",
        "border-top-right-radius",
        "border-bottom-right-radius",
        "border-bottom-left-radius",
        "drop-shadow-offset-x",
        "drop-shadow-offset-y",
        "drop-shadow-blur",
        "font-size",
        "letter-spacing",
        "top",
        "right",
        "bottom",
        "left",
        "flex-basis",
    }
)

_VERTICAL_AXIS_PROPS: frozenset[str] = frozenset(
    {
        "height",
        "min-height",
        "max-height",
        "top",
        "bottom",
        "margin-top",
        "margin-bottom",
        "padding-top",
        "padding-bottom",
    }
)

_BORDER_STYLES: frozenset[str] = frozenset(
    {
        "none",
        "solid",
        "dashed",
        "dotted",
        "double",
        "groove",
        "ridge",
        "inset",
        "outset",
        "hidden",
    }
)

_GRADIENT_DIRECTIONS: dict[str, str] = {
    "to top": "0deg",
    "to right": "90deg",
    "to bottom": "180deg",
    "to left": "270deg",
    "to top right": "45deg",
    "to right top": "45deg",
    "to bottom right": "135deg",
    "to right bottom": "135deg",
    "to bottom left": "225deg",
    "to left bottom": "225deg",
    "to top left": "315deg",
    "to left top": "315deg",
}

_NUMBER_RE = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)"
_SINGLE_LEN_RE = re.compile(rf"^({_NUMBER_RE})(px|rem|em|pt|vw|vh|%)?$")


_BORDER_SIDES = ("top", "right", "bottom", "left")

_SHORTHAND_LONGHANDS_MAP: dict[str, tuple[str, ...]] = {
    "padding": ("padding-top", "padding-right", "padding-bottom", "padding-left"),
    "padding-inline": ("padding-left", "padding-right"),
    "padding-block": ("padding-top", "padding-bottom"),
    "margin": ("margin-top", "margin-right", "margin-bottom", "margin-left"),
    "margin-inline": ("margin-left", "margin-right"),
    "margin-block": ("margin-top", "margin-bottom"),
    "inset": ("top", "right", "bottom", "left"),
    "inset-inline": ("left", "right"),
    "inset-block": ("top", "bottom"),
    "gap": ("row-gap", "column-gap"),
    "grid-gap": ("row-gap", "column-gap"),
    "border-radius": (
        "border-top-left-radius",
        "border-top-right-radius",
        "border-bottom-right-radius",
        "border-bottom-left-radius",
    ),
    "border-width": (
        "border-top-width",
        "border-right-width",
        "border-bottom-width",
        "border-left-width",
    ),
    "border-color": (
        "border-top-color",
        "border-right-color",
        "border-bottom-color",
        "border-left-color",
    ),
    "border-style": (
        "border-top-style",
        "border-right-style",
        "border-bottom-style",
        "border-left-style",
    ),
    "border": (
        "border-width",
        "border-color",
        "border-style",
        "border-top-width",
        "border-right-width",
        "border-bottom-width",
        "border-left-width",
        "border-top-color",
        "border-right-color",
        "border-bottom-color",
        "border-left-color",
        "border-top-style",
        "border-right-style",
        "border-bottom-style",
        "border-left-style",
    ),
    "border-top": ("border-top-width", "border-top-color", "border-top-style"),
    "border-right": ("border-right-width", "border-right-color", "border-right-style"),
    "border-bottom": ("border-bottom-width", "border-bottom-color", "border-bottom-style"),
    "border-left": ("border-left-width", "border-left-color", "border-left-style"),
    "border-inline": (
        "border-left-width",
        "border-right-width",
        "border-left-color",
        "border-right-color",
        "border-left-style",
        "border-right-style",
    ),
    "border-block": (
        "border-top-width",
        "border-bottom-width",
        "border-top-color",
        "border-bottom-color",
        "border-top-style",
        "border-bottom-style",
    ),
    "flex": ("flex-grow", "flex-shrink", "flex-basis"),
    "flex-flow": ("flex-direction", "flex-wrap"),
    "background": ("background", "background-color", "background-image"),
    "box-shadow": (
        "box-shadow",
        "drop-shadow-offset-x",
        "drop-shadow-offset-y",
        "drop-shadow-blur",
        "drop-shadow-color",
    ),
}


_CSS_HEX_ESC_RE = re.compile(r"\\([0-9a-fA-F]{1,6})[ \t\n\r\f]?|\\(.)")


def _unescape_css(text: str) -> str:
    if "\\" not in text:
        return text

    def _repl(m: re.Match[str]) -> str:
        if m.group(1) is not None:
            cp = int(m.group(1), 16)
            return chr(cp) if 0 < cp <= 0x10FFFF else "\ufffd"
        return m.group(2)

    return _CSS_HEX_ESC_RE.sub(_repl, text)


def _split_top_level(text: str, sep: str) -> list[str]:
    """Split text on sep only at parenthesis/bracket depth 0."""
    parts: list[str] = []
    depth = 0
    start = 0
    quote: str | None = None
    for idx, ch in enumerate(text):
        if quote:
            if ch == quote and (idx == 0 or text[idx - 1] != "\\"):
                quote = None
            continue
        if ch in ('"', "'"):
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch == sep and depth == 0:
            parts.append(text[start:idx])
            start = idx + 1
    parts.append(text[start:])
    return parts



def _resolve_single_var(
    value: str,
    custom_vars: dict[str, str],
    warnings: list[str] | None = None,
    _depth: int = 0,
    _seen: frozenset[str] = frozenset(),
) -> str:
    if "var(" not in value or _depth > 16:
        return value

    out: list[str] = []
    i = 0
    n = len(value)
    while i < n:
        idx = value.find("var(", i)
        if idx == -1:
            out.append(value[i:])
            break
        out.append(value[i:idx])
        depth = 1
        j = idx + 4
        while j < n and depth > 0:
            if value[j] == "(":
                depth += 1
            elif value[j] == ")":
                depth -= 1
            j += 1
        if depth != 0:
            out.append(value[idx:])
            break
        inner = value[idx + 4 : j - 1].strip()
        parts = _split_top_level(inner, ",")
        var_name = parts[0].strip()
        has_fallback = len(parts) > 1
        fallback = ",".join(parts[1:]).strip() if has_fallback else None

        raw_def = custom_vars.get(var_name)
        is_unset = (
            raw_def is None
            or raw_def.strip().lower() == "initial"
            or var_name in _seen
        )

        if not is_unset and raw_def is not None:
            resolved = _resolve_single_var(
                raw_def,
                custom_vars,
                warnings=warnings,
                _depth=_depth + 1,
                _seen=_seen | {var_name},
            )
            out.append(resolved)
        elif has_fallback and fallback is not None:
            resolved = _resolve_single_var(
                fallback,
                custom_vars,
                warnings=warnings,
                _depth=_depth + 1,
                _seen=_seen,
            )
            out.append(resolved)
        else:
            if warnings is not None and raw_def is None:
                warnings.append(f"unresolved CSS custom property '{var_name}'")
            out.append(value[idx:j])
        i = j

    return "".join(out)


def resolve_var_references(
    styles: dict[str, str],
    custom_vars: dict[str, str],
    warnings: list[str] | None = None,
) -> dict[str, str]:
    resolved: dict[str, str] = {}
    for prop, val in styles.items():
        if prop.startswith("--"):
            continue
        if "var(" in val:
            resolved[prop] = _resolve_single_var(val, custom_vars, warnings=warnings)
        else:
            resolved[prop] = val
    return resolved


def _parse_border_shorthand(val: str) -> tuple[str | None, str | None, str | None]:
    """Parse a CSS border shorthand in flexible token order -> (width, style, color)."""
    tokens = _split_spaces_respecting_parens(val)
    width: str | None = None
    style: str | None = None
    color: str | None = None
    for tok in tokens:
        low = tok.lower()
        if low in _BORDER_STYLES:
            style = low
        elif width is None and re.match(rf"^{_NUMBER_RE}(?:px|rem|em|pt)?$", low):
            width = "0px" if low == "0" else tok
        else:
            color = tok
    return width, style, color


def _split_spaces_respecting_parens(text: str) -> list[str]:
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


def _expand_box_four(parts: list[str]) -> tuple[str, str, str, str] | None:
    if len(parts) == 1:
        return parts[0], parts[0], parts[0], parts[0]
    if len(parts) == 2:
        return parts[0], parts[1], parts[0], parts[1]
    if len(parts) == 3:
        return parts[0], parts[1], parts[2], parts[1]
    if len(parts) == 4:
        return parts[0], parts[1], parts[2], parts[3]
    return None


_IN_COLORSPACE_RE = re.compile(
    r"\s+in\s+(?:srgb|srgb-linear|display-p3|a98-rgb|prophoto-rgb|rec2020|lab|oklab|xyz|xyz-d50|xyz-d65|hsl|hwb|lch|oklch)(?:\s+(?:shorter|longer|increasing|decreasing)\s+hue)?\s*$",
    flags=re.IGNORECASE,
)


def _translate_gradient(value: str) -> str | None:
    """Translate CSS linear-gradient / radial-gradient to Slint syntax."""
    stripped = value.strip()
    is_linear = stripped.startswith("linear-gradient(") and stripped.endswith(")")
    is_radial = stripped.startswith("radial-gradient(") and stripped.endswith(")")
    if not (is_linear or is_radial):
        return None

    inner = stripped[stripped.index("(") + 1 : -1].strip()
    args = [a.strip() for a in _split_top_level(inner, ",") if a.strip()]
    if not args:
        return None

    if is_radial:
        first_clean = _IN_COLORSPACE_RE.sub("", args[0]).strip()
        first_low = first_clean.lower()
        if any(k in first_low for k in ("circle", "ellipse", "at ", "closest", "farthest")) or (
            first_clean != args[0]
        ):
            stops_raw = args[1:]
        else:
            stops_raw = args
        stops = _normalize_gradient_stops(stops_raw)
        if not stops:
            return None
        return f"@radial-gradient(circle, {', '.join(stops)})"

    angle = "180deg"
    first_clean = _IN_COLORSPACE_RE.sub("", args[0]).strip()
    first_low = first_clean.lower()
    if first_low in _GRADIENT_DIRECTIONS:
        angle = _GRADIENT_DIRECTIONS[first_low]
        stops_raw = args[1:]
    elif re.match(rf"^{_NUMBER_RE}(?:deg|rad|turn|grad)$", first_low):
        angle = first_clean
        stops_raw = args[1:]
    elif first_clean != args[0] and not first_clean:
        stops_raw = args[1:]
    else:
        stops_raw = args

    stops = _normalize_gradient_stops(stops_raw)
    if not stops:
        return None
    return f"@linear-gradient({angle}, {', '.join(stops)})"


def _normalize_gradient_stops(stops_raw: list[str]) -> list[str]:
    if not stops_raw:
        return []
    parsed: list[tuple[str, str | None]] = []
    for raw in stops_raw:
        tokens = _split_spaces_respecting_parens(raw)
        if not tokens:
            continue
        color_tok = replace_color_functions(tokens[0])
        if len(tokens) >= 2:
            parsed.append((color_tok, tokens[1]))
        else:
            parsed.append((color_tok, None))
    if not parsed:
        return []
    count = len(parsed)
    stops: list[str] = []
    for i, (color, pos) in enumerate(parsed):
        if pos is None:
            pct = 0 if count == 1 else (i * 100) / (count - 1)
            pos = f"{int(pct)}%" if pct == int(pct) else f"{pct:.1f}%"
        elif re.search(r"(?:px|rem|em|pt|vw|vh)$", pos.strip(), flags=re.IGNORECASE):
            # Slint gradients require percentage/unitless stop positions, not CSS lengths.
            return []
        stops.append(f"{color} {pos}")
    return stops


def _is_zero_or_transparent_shadow(shadow: str) -> bool:
    tokens = _split_spaces_respecting_parens(shadow.strip())
    if not tokens:
        return True
    lengths: list[str] = []
    colors: list[str] = []
    for tok in tokens:
        low = tok.lower()
        if low == "inset":
            continue
        if re.match(rf"^{_NUMBER_RE}(?:px|rem|em|pt)?$", low):
            lengths.append(low)
        else:
            colors.append(replace_color_functions(tok))
    if colors and all(is_transparent_color(c) for c in colors):
        return True
    if lengths and all(parse_px("0px" if l == "0" else l) == 0.0 for l in lengths):
        return True
    return False


def _parse_filter_drop_shadow(val: str) -> dict[str, str] | None:
    """Extract first non-zero drop-shadow(...) from CSS filter property."""
    idx = 0
    low = val.lower()
    while True:
        pos = low.find("drop-shadow(", idx)
        if pos == -1:
            return None
        depth = 1
        j = pos + len("drop-shadow(")
        while j < len(val) and depth > 0:
            if val[j] == "(":
                depth += 1
            elif val[j] == ")":
                depth -= 1
            j += 1
        if depth != 0:
            return None
        inner = val[pos + len("drop-shadow(") : j - 1].strip()
        if not _is_zero_or_transparent_shadow(inner):
            return _parse_box_shadow(inner)
        idx = j


def _parse_box_shadow(val: str) -> dict[str, str] | None:
    """Parse first non-zero/non-transparent outer box-shadow into Slint drop-shadow-*."""
    val = replace_color_functions(val)
    low = val.strip().lower()
    if not low or low == "none":
        return None
    shadows = [
        s.strip()
        for s in _split_top_level(val, ",")
        if s.strip() and not _is_zero_or_transparent_shadow(s)
    ]
    if not shadows:
        return None
    first = shadows[0]
    tokens = _split_spaces_respecting_parens(first)
    if any(t.lower() == "inset" for t in tokens):
        return None
    lengths: list[str] = []
    color: str | None = None
    for tok in tokens:
        if re.match(rf"^{_NUMBER_RE}(?:px|rem|em|pt)?$", tok.lower()):
            lengths.append("0px" if tok == "0" else tok)
        else:
            color = tok
    if len(lengths) < 2:
        return None
    result: dict[str, str] = {
        "drop-shadow-offset-x": lengths[0],
        "drop-shadow-offset-y": lengths[1],
        "drop-shadow-blur": lengths[2] if len(lengths) >= 3 else "0px",
    }
    if color:
        result["drop-shadow-color"] = replace_color_functions(color)
    return result


def _expand_single_declaration(prop: str, val: str) -> tuple[dict[str, str], tuple[str, ...]]:
    """Expand a single CSS declaration into canonical longhands and keys to reset.

    Returns (expanded_longhands, cleared_keys).
    """
    out: dict[str, str] = {}
    cleared: list[str] = []
    raw_val = val.strip()
    low_val = raw_val.lower()

    if prop == "background-color":
        return {"background": raw_val}, ()
    if prop == "background-image":
        if low_val == "none":
            return {"background-image": "none"}, ("background-image",)
        grad = _translate_gradient(raw_val)
        if grad:
            return {"background": grad}, ("background-image",)
        return {"background-image": raw_val}, ()
    if prop == "background":
        if low_val == "none":
            return {"background": "transparent"}, ("background-image",)
        grad = _translate_gradient(raw_val)
        if grad:
            return {"background": grad}, ("background-image",)
        return {"background": raw_val}, ("background-image",)

    if prop in ("padding", "margin", "inset"):
        parts = _split_spaces_respecting_parens(raw_val)
        sides = _expand_box_four(parts)
        if sides:
            top, right, bottom, left = sides
            if prop == "inset":
                return {"top": top, "right": right, "bottom": bottom, "left": left}, ()
            return {
                f"{prop}-top": top,
                f"{prop}-right": right,
                f"{prop}-bottom": bottom,
                f"{prop}-left": left,
            }, ()
        return {prop: raw_val}, ()

    for logical, a, b in (
        ("padding-inline", "padding-left", "padding-right"),
        ("padding-block", "padding-top", "padding-bottom"),
        ("margin-inline", "margin-left", "margin-right"),
        ("margin-block", "margin-top", "margin-bottom"),
        ("inset-inline", "left", "right"),
        ("inset-block", "top", "bottom"),
    ):
        if prop == logical:
            parts = _split_spaces_respecting_parens(raw_val)
            if len(parts) == 1:
                return {a: parts[0], b: parts[0]}, ()
            if len(parts) >= 2:
                return {a: parts[0], b: parts[1]}, ()
            return {}, ()

    _logical_single = {
        "padding-inline-start": "padding-left",
        "padding-inline-end": "padding-right",
        "padding-block-start": "padding-top",
        "padding-block-end": "padding-bottom",
        "margin-inline-start": "margin-left",
        "margin-inline-end": "margin-right",
        "margin-block-start": "margin-top",
        "margin-block-end": "margin-bottom",
    }
    if prop in _logical_single:
        return {_logical_single[prop]: raw_val}, ()

    if prop in ("border-inline", "border-block"):
        sa, sb = ("left", "right") if prop == "border-inline" else ("top", "bottom")
        out_a, cl_a = _expand_single_declaration(f"border-{sa}", raw_val)
        out_b, cl_b = _expand_single_declaration(f"border-{sb}", raw_val)
        return {**out_a, **out_b}, (*cl_a, *cl_b)
    if prop in ("border-inline-width", "border-block-width"):
        sa, sb = ("left", "right") if "inline" in prop else ("top", "bottom")
        return {f"border-{sa}-width": raw_val, f"border-{sb}-width": raw_val}, ()
    if prop in ("border-inline-color", "border-block-color"):
        sa, sb = ("left", "right") if "inline" in prop else ("top", "bottom")
        return {f"border-{sa}-color": raw_val, f"border-{sb}-color": raw_val}, ()

    if prop == "border-width":
        parts = _split_spaces_respecting_parens(raw_val)
        sides = _expand_box_four(parts)
        if sides:
            t, r, b, l = sides
            return {
                "border-top-width": "0px" if t == "0" else t,
                "border-right-width": "0px" if r == "0" else r,
                "border-bottom-width": "0px" if b == "0" else b,
                "border-left-width": "0px" if l == "0" else l,
            }, ("border-width",)
        return {prop: raw_val}, ()
    if prop == "border-color":
        parts = _split_spaces_respecting_parens(raw_val)
        sides = _expand_box_four(parts)
        if sides:
            t, r, b, l = sides
            return {
                "border-top-color": t,
                "border-right-color": r,
                "border-bottom-color": b,
                "border-left-color": l,
            }, ("border-color",)
        return {prop: raw_val}, ()
    if prop == "border-style":
        parts = _split_spaces_respecting_parens(raw_val)
        sides = _expand_box_four(parts)
        if sides:
            t, r, b, l = sides
            return {
                "border-top-style": t,
                "border-right-style": r,
                "border-bottom-style": b,
                "border-left-style": l,
            }, ("border-style",)
        return {prop: raw_val}, ()

    if prop == "border":
        if low_val in ("none", "0"):
            for s in _BORDER_SIDES:
                out[f"border-{s}-width"] = "0px"
                out[f"border-{s}-style"] = "none"
                cleared.append(f"border-{s}-color")
            cleared.extend(("border-width", "border-color", "border-style"))
            return out, tuple(cleared)
        width, style, color = _parse_border_shorthand(raw_val)
        if style == "none":
            for s in _BORDER_SIDES:
                out[f"border-{s}-width"] = "0px"
                out[f"border-{s}-style"] = "none"
                cleared.append(f"border-{s}-color")
            cleared.extend(("border-width", "border-color", "border-style"))
            return out, tuple(cleared)
        if width is not None:
            w_norm = "0px" if width == "0" else width
            for s in _BORDER_SIDES:
                out[f"border-{s}-width"] = w_norm
            cleared.append("border-width")
        if color is not None:
            for s in _BORDER_SIDES:
                out[f"border-{s}-color"] = color
            cleared.append("border-color")
        if style is not None:
            for s in _BORDER_SIDES:
                out[f"border-{s}-style"] = style
            cleared.append("border-style")
        return out, tuple(cleared)

    for s in _BORDER_SIDES:
        if prop == f"border-{s}":
            if low_val in ("none", "0"):
                return {
                    f"border-{s}-width": "0px",
                    f"border-{s}-style": "none",
                }, (f"border-{s}-color",)
            width, style, color = _parse_border_shorthand(raw_val)
            if style == "none":
                return {
                    f"border-{s}-width": "0px",
                    f"border-{s}-style": "none",
                }, (f"border-{s}-color",)
            if width is not None:
                out[f"border-{s}-width"] = "0px" if width == "0" else width
            if color is not None:
                out[f"border-{s}-color"] = color
            if style is not None:
                out[f"border-{s}-style"] = style
            return out, ()

    if prop == "border-radius":
        parts = _split_spaces_respecting_parens(raw_val)
        corners = _expand_box_four(parts)
        if corners:
            tl, tr, br, bl = corners
            return {
                "border-top-left-radius": tl,
                "border-top-right-radius": tr,
                "border-bottom-right-radius": br,
                "border-bottom-left-radius": bl,
            }, ("border-radius",)
        return {prop: raw_val}, ()

    if prop in ("gap", "grid-gap"):
        parts = _split_spaces_respecting_parens(raw_val)
        if len(parts) == 1:
            return {"row-gap": parts[0], "column-gap": parts[0]}, ("gap",)
        if len(parts) >= 2:
            return {"row-gap": parts[0], "column-gap": parts[1]}, ("gap",)
        return {prop: raw_val}, ()
    if prop == "grid-row-gap":
        return {"row-gap": raw_val}, ()
    if prop == "grid-column-gap":
        return {"column-gap": raw_val}, ()

    if prop == "flex-flow":
        for tok in _split_spaces_respecting_parens(raw_val):
            low_tok = tok.lower()
            if low_tok in ("row", "row-reverse", "column", "column-reverse"):
                out["flex-direction"] = low_tok
            elif low_tok in ("nowrap", "wrap", "wrap-reverse"):
                out["flex-wrap"] = low_tok
        return out, ()

    if prop == "flex":
        if low_val == "none":
            return {"flex-grow": "0", "flex-shrink": "0", "flex-basis": "auto"}, ()
        if low_val == "auto":
            return {"flex-grow": "1", "flex-shrink": "1", "flex-basis": "auto"}, ()
        if low_val == "initial":
            return {"flex-grow": "0", "flex-shrink": "1", "flex-basis": "auto"}, ()
        parts = _split_spaces_respecting_parens(raw_val)
        if len(parts) == 1:
            if re.match(rf"^{_NUMBER_RE}$", parts[0]):
                return {"flex-grow": parts[0], "flex-shrink": "1", "flex-basis": "0px"}, ()
            return {"flex-grow": "1", "flex-shrink": "1", "flex-basis": parts[0]}, ()
        if len(parts) == 2:
            if re.match(rf"^{_NUMBER_RE}$", parts[1]):
                return {"flex-grow": parts[0], "flex-shrink": parts[1], "flex-basis": "0px"}, ()
            return {"flex-grow": parts[0], "flex-shrink": "1", "flex-basis": parts[1]}, ()
        if len(parts) >= 3:
            return {"flex-grow": parts[0], "flex-shrink": parts[1], "flex-basis": parts[2]}, ()
        return {}, ()

    if prop == "box-shadow":
        norm_shadow = replace_color_functions(raw_val)
        shadow_clear = (
            "box-shadow",
            "drop-shadow-offset-x",
            "drop-shadow-offset-y",
            "drop-shadow-blur",
            "drop-shadow-color",
        )
        if low_val == "none":
            return {}, shadow_clear
        shadow_props = _parse_box_shadow(norm_shadow)
        non_zero_shadows = [
            s.strip()
            for s in _split_top_level(norm_shadow, ",")
            if s.strip() and not _is_zero_or_transparent_shadow(s)
        ]
        if shadow_props:
            res = dict(shadow_props)
            if len(non_zero_shadows) > 1:
                res["box-shadow"] = norm_shadow
            return res, shadow_clear
        if not non_zero_shadows:
            return {}, shadow_clear
        return {"box-shadow": norm_shadow}, shadow_clear

    if prop == "filter":
        norm_filter = replace_color_functions(raw_val)
        out["filter"] = norm_filter
        f_shadow = _parse_filter_drop_shadow(norm_filter)
        if f_shadow:
            out.update(f_shadow)
        return out, ()

    if prop == "font-weight":
        if low_val == "bold":
            return {"font-weight": "700"}, ()
        if low_val == "normal":
            return {"font-weight": "400"}, ()

    return {prop: raw_val}, ()


def collapse_uniform_shorthands(
    styles: dict[str, str],
    protected_keys: set[str] | None = None,
) -> dict[str, str]:
    """Collapse uniform longhands back into Slint-friendly shorthands safely.

    Never collapses a longhand group if any individual longhand is in protected_keys
    (e.g. referenced by @media, :hover, dynamic class, or JS dynamic style).
    """
    prot = protected_keys or set()
    out = dict(styles)

    # padding
    pad_keys = ("padding-top", "padding-right", "padding-bottom", "padding-left")
    if all(k in out for k in pad_keys) and not any(k in prot for k in pad_keys):
        vals = {out[k] for k in pad_keys}
        if len(vals) == 1:
            v = next(iter(vals))
            for k in pad_keys:
                out.pop(k, None)
            out["padding"] = v

    # border-radius
    rad_keys = (
        "border-top-left-radius",
        "border-top-right-radius",
        "border-bottom-right-radius",
        "border-bottom-left-radius",
    )
    if all(k in out for k in rad_keys) and not any(k in prot for k in rad_keys):
        vals = {out[k] for k in rad_keys}
        if len(vals) == 1:
            v = next(iter(vals))
            for k in rad_keys:
                out.pop(k, None)
            out["border-radius"] = v

    # gap
    gap_keys = ("row-gap", "column-gap")
    if all(k in out for k in gap_keys) and not any(k in prot for k in gap_keys):
        if out["row-gap"] == out["column-gap"]:
            v = out["row-gap"]
            out.pop("row-gap", None)
            out.pop("column-gap", None)
            out["gap"] = v

    # border-width
    bw_keys = tuple(f"border-{s}-width" for s in _BORDER_SIDES)
    if any(k in out for k in bw_keys) and not any(k in prot for k in bw_keys):
        side_w = {k: out.get(k) for k in bw_keys}
        present_vals = {v for v in side_w.values() if v is not None}
        if len(side_w) == 4 and all(v is not None for v in side_w.values()) and len(present_vals) == 1:
            v = next(iter(present_vals))
            for k in bw_keys:
                out.pop(k, None)
            out["border-width"] = v
        elif "border-width" not in out:
            # Drop 0px side widths when other sides are non-zero so build_side_borders()
            # emits only the non-zero side dividers (e.g. Tailwind border-t).
            nonzero = [k for k, v in side_w.items() if v is not None and v not in ("0", "0px")]
            if nonzero:
                for k, v in side_w.items():
                    if v in ("0", "0px"):
                        out.pop(k, None)
            elif present_vals and all(v in ("0", "0px") for v in present_vals):
                for k in bw_keys:
                    out.pop(k, None)
                out["border-width"] = "0px"

    # border-color
    bc_keys = tuple(f"border-{s}-color" for s in _BORDER_SIDES)
    if all(k in out for k in bc_keys) and not any(k in prot for k in bc_keys):
        vals = {out[k] for k in bc_keys}
        if len(vals) == 1:
            v = next(iter(vals))
            for k in bc_keys:
                out.pop(k, None)
            out["border-color"] = v

    # border-style
    bs_keys = tuple(f"border-{s}-style" for s in _BORDER_SIDES)
    if all(k in out for k in bs_keys) and not any(k in prot for k in bs_keys):
        vals = {out[k] for k in bs_keys}
        if len(vals) == 1:
            v = next(iter(vals))
            for k in bs_keys:
                out.pop(k, None)
            if v not in ("solid", "none"):
                out["border-style"] = v
    else:
        for k in bs_keys:
            if k in out and k not in prot and out[k] == "solid":
                out.pop(k, None)

    return out


def expand_shorthands(styles: dict[str, str]) -> dict[str, str]:
    """Expand CSS shorthands that don't map 1-to-1 to Slint properties."""
    expanded = dict(styles)

    if "background-color" in expanded:
        expanded.setdefault("background", expanded.pop("background-color"))

    if "background-image" in expanded:
        grad = _translate_gradient(expanded["background-image"])
        if grad:
            expanded.pop("background-image")
            expanded["background"] = grad

    if "background" in expanded:
        grad = _translate_gradient(expanded["background"])
        if grad:
            expanded["background"] = grad

    # CSS logical shorthands (LTR default).
    if "padding-inline" in expanded:
        parts = _split_spaces_respecting_parens(expanded.pop("padding-inline"))
        if len(parts) == 1:
            expanded.setdefault("padding-left", parts[0])
            expanded.setdefault("padding-right", parts[0])
        elif len(parts) >= 2:
            expanded.setdefault("padding-left", parts[0])
            expanded.setdefault("padding-right", parts[1])
    if "padding-inline-start" in expanded:
        expanded.setdefault("padding-left", expanded.pop("padding-inline-start"))
    if "padding-inline-end" in expanded:
        expanded.setdefault("padding-right", expanded.pop("padding-inline-end"))
    if "padding-block" in expanded:
        parts = _split_spaces_respecting_parens(expanded.pop("padding-block"))
        if len(parts) == 1:
            expanded.setdefault("padding-top", parts[0])
            expanded.setdefault("padding-bottom", parts[0])
        elif len(parts) >= 2:
            expanded.setdefault("padding-top", parts[0])
            expanded.setdefault("padding-bottom", parts[1])
    if "padding-block-start" in expanded:
        expanded.setdefault("padding-top", expanded.pop("padding-block-start"))
    if "padding-block-end" in expanded:
        expanded.setdefault("padding-bottom", expanded.pop("padding-block-end"))

    if "margin-inline" in expanded:
        parts = _split_spaces_respecting_parens(expanded.pop("margin-inline"))
        if len(parts) == 1:
            expanded.setdefault("margin-left", parts[0])
            expanded.setdefault("margin-right", parts[0])
        elif len(parts) >= 2:
            expanded.setdefault("margin-left", parts[0])
            expanded.setdefault("margin-right", parts[1])
    if "margin-inline-start" in expanded:
        expanded.setdefault("margin-left", expanded.pop("margin-inline-start"))
    if "margin-inline-end" in expanded:
        expanded.setdefault("margin-right", expanded.pop("margin-inline-end"))
    if "margin-block" in expanded:
        parts = _split_spaces_respecting_parens(expanded.pop("margin-block"))
        if len(parts) == 1:
            expanded.setdefault("margin-top", parts[0])
            expanded.setdefault("margin-bottom", parts[0])
        elif len(parts) >= 2:
            expanded.setdefault("margin-top", parts[0])
            expanded.setdefault("margin-bottom", parts[1])
    if "margin-block-start" in expanded:
        expanded.setdefault("margin-top", expanded.pop("margin-block-start"))
    if "margin-block-end" in expanded:
        expanded.setdefault("margin-bottom", expanded.pop("margin-block-end"))

    if "inset" in expanded:
        parts = _split_spaces_respecting_parens(expanded.pop("inset"))
        sides = _expand_box_four(parts)
        if sides:
            top, right, bottom, left = sides
            expanded.setdefault("top", top)
            expanded.setdefault("right", right)
            expanded.setdefault("bottom", bottom)
            expanded.setdefault("left", left)
    if "inset-inline" in expanded:
        parts = _split_spaces_respecting_parens(expanded.pop("inset-inline"))
        if len(parts) == 1:
            expanded.setdefault("left", parts[0])
            expanded.setdefault("right", parts[0])
        elif len(parts) >= 2:
            expanded.setdefault("left", parts[0])
            expanded.setdefault("right", parts[1])
    if "inset-block" in expanded:
        parts = _split_spaces_respecting_parens(expanded.pop("inset-block"))
        if len(parts) == 1:
            expanded.setdefault("top", parts[0])
            expanded.setdefault("bottom", parts[0])
        elif len(parts) >= 2:
            expanded.setdefault("top", parts[0])
            expanded.setdefault("bottom", parts[1])

    for axis_key, side_a, side_b in (
        ("border-inline", "border-left", "border-right"),
        ("border-block", "border-top", "border-bottom"),
    ):
        if axis_key in expanded:
            bval = expanded.pop(axis_key)
            expanded.setdefault(side_a, bval)
            expanded.setdefault(side_b, bval)
        if f"{axis_key}-width" in expanded:
            wval = expanded.pop(f"{axis_key}-width")
            expanded.setdefault(f"{side_a}-width", wval)
            expanded.setdefault(f"{side_b}-width", wval)
        if f"{axis_key}-color" in expanded:
            cval = expanded.pop(f"{axis_key}-color")
            expanded.setdefault(f"{side_a}-color", cval)
            expanded.setdefault(f"{side_b}-color", cval)

    if "border" in expanded:
        val = expanded.pop("border").strip()
        if val.lower() in ("none", "0"):
            expanded["border-width"] = "0px"
        else:
            width, style, color = _parse_border_shorthand(val)
            if style == "none":
                expanded["border-width"] = "0px"
            else:
                if width is not None:
                    expanded.setdefault("border-width", width)
                if color is not None:
                    expanded.setdefault("border-color", color)
                if style is not None and style not in ("solid", "none"):
                    expanded.setdefault("border-style", style)

    for side in ("top", "right", "bottom", "left"):
        key = f"border-{side}"
        if key in expanded:
            val = expanded.pop(key).strip()
            if val.lower() in ("none", "0"):
                expanded[f"border-{side}-width"] = "0px"
            else:
                width, style, color = _parse_border_shorthand(val)
                if style == "none":
                    expanded[f"border-{side}-width"] = "0px"
                else:
                    if width is not None:
                        expanded.setdefault(f"border-{side}-width", width)
                    if color is not None:
                        expanded.setdefault(f"border-{side}-color", color)
                    if style is not None and style not in ("solid", "none"):
                        expanded.setdefault(f"border-{side}-style", style)

    if "padding" in expanded:
        parts = _split_spaces_respecting_parens(expanded["padding"])
        if len(parts) == 2:
            expanded.pop("padding")
            expanded.setdefault("padding-top", parts[0])
            expanded.setdefault("padding-bottom", parts[0])
            expanded.setdefault("padding-left", parts[1])
            expanded.setdefault("padding-right", parts[1])
        elif len(parts) == 3:
            expanded.pop("padding")
            expanded.setdefault("padding-top", parts[0])
            expanded.setdefault("padding-right", parts[1])
            expanded.setdefault("padding-bottom", parts[2])
            expanded.setdefault("padding-left", parts[1])
        elif len(parts) == 4:
            expanded.pop("padding")
            expanded.setdefault("padding-top", parts[0])
            expanded.setdefault("padding-right", parts[1])
            expanded.setdefault("padding-bottom", parts[2])
            expanded.setdefault("padding-left", parts[3])

    if "margin" in expanded:
        parts = _split_spaces_respecting_parens(expanded.pop("margin"))
        sides = _expand_box_four(parts)
        if sides:
            top, right, bottom, left = sides
            expanded.setdefault("margin-top", top)
            expanded.setdefault("margin-right", right)
            expanded.setdefault("margin-bottom", bottom)
            expanded.setdefault("margin-left", left)

    if "grid-gap" in expanded:
        expanded.setdefault("gap", expanded.pop("grid-gap"))
    if "grid-row-gap" in expanded:
        expanded.setdefault("row-gap", expanded.pop("grid-row-gap"))
    if "grid-column-gap" in expanded:
        expanded.setdefault("column-gap", expanded.pop("grid-column-gap"))

    if "gap" in expanded:
        parts = _split_spaces_respecting_parens(expanded["gap"])
        if len(parts) == 2:
            expanded.pop("gap")
            expanded.setdefault("row-gap", parts[0])
            expanded.setdefault("column-gap", parts[1])

    if "border-radius" in expanded:
        parts = _split_spaces_respecting_parens(expanded["border-radius"])
        if len(parts) in (2, 3, 4):
            expanded.pop("border-radius")
            corners = _expand_box_four(parts)
            if corners:
                tl, tr, br, bl = corners
                expanded.setdefault("border-top-left-radius", tl)
                expanded.setdefault("border-top-right-radius", tr)
                expanded.setdefault("border-bottom-right-radius", br)
                expanded.setdefault("border-bottom-left-radius", bl)

    if "flex-flow" in expanded:
        flow_val = expanded.pop("flex-flow").strip()
        for tok in _split_spaces_respecting_parens(flow_val):
            low_tok = tok.lower()
            if low_tok in ("row", "row-reverse", "column", "column-reverse"):
                expanded.setdefault("flex-direction", low_tok)
            elif low_tok in ("nowrap", "wrap", "wrap-reverse"):
                expanded.setdefault("flex-wrap", low_tok)

    if "flex" in expanded:
        val = expanded.pop("flex").strip()
        low = val.lower()
        if low == "none":
            expanded.setdefault("flex-grow", "0")
            expanded.setdefault("flex-shrink", "0")
            expanded.setdefault("flex-basis", "auto")
        elif low == "auto":
            expanded.setdefault("flex-grow", "1")
            expanded.setdefault("flex-shrink", "1")
            expanded.setdefault("flex-basis", "auto")
        elif low == "initial":
            expanded.setdefault("flex-grow", "0")
            expanded.setdefault("flex-shrink", "1")
            expanded.setdefault("flex-basis", "auto")
        else:
            parts = _split_spaces_respecting_parens(val)
            if len(parts) == 1:
                if re.match(rf"^{_NUMBER_RE}$", parts[0]):
                    expanded.setdefault("flex-grow", parts[0])
                    expanded.setdefault("flex-shrink", "1")
                    expanded.setdefault("flex-basis", "0px")
                else:
                    expanded.setdefault("flex-grow", "1")
                    expanded.setdefault("flex-shrink", "1")
                    expanded.setdefault("flex-basis", parts[0])
            elif len(parts) == 2:
                expanded.setdefault("flex-grow", parts[0])
                if re.match(rf"^{_NUMBER_RE}$", parts[1]):
                    expanded.setdefault("flex-shrink", parts[1])
                    expanded.setdefault("flex-basis", "0px")
                else:
                    expanded.setdefault("flex-shrink", "1")
                    expanded.setdefault("flex-basis", parts[1])
            elif len(parts) >= 3:
                expanded.setdefault("flex-grow", parts[0])
                expanded.setdefault("flex-shrink", parts[1])
                expanded.setdefault("flex-basis", parts[2])

    if "box-shadow" in expanded:
        raw_shadow = expanded["box-shadow"]
        shadow_props = _parse_box_shadow(raw_shadow)
        non_zero_shadows = [
            s.strip()
            for s in _split_top_level(raw_shadow, ",")
            if s.strip() and not _is_zero_or_transparent_shadow(s)
        ]
        if shadow_props:
            if len(non_zero_shadows) <= 1:
                expanded.pop("box-shadow")
            for k, v in shadow_props.items():
                expanded.setdefault(k, v)
        elif not non_zero_shadows or raw_shadow.strip().lower() == "none":
            expanded.pop("box-shadow")

    if "filter" in expanded:
        f_shadow = _parse_filter_drop_shadow(expanded["filter"])
        if f_shadow:
            for k, v in f_shadow.items():
                expanded.setdefault(k, v)

    if expanded.get("font-weight") == "bold":
        expanded["font-weight"] = "700"
    elif expanded.get("font-weight") == "normal":
        expanded["font-weight"] = "400"

    return expanded


def _fmt_px(num: float) -> str:
    if abs(num - round(num)) < 1e-6:
        return f"{int(round(num))}px"
    return f"{num:.2f}".rstrip("0").rstrip(".") + "px"


def parse_px(
    value: str,
    root_font_size: float = 16.0,
    ref_font_size: float = 16.0,
) -> float | None:
    """Convert a CSS length string to numeric px when static."""
    m = _SINGLE_LEN_RE.match(value.strip())
    if not m:
        return None
    num = float(m.group(1))
    unit = m.group(2)
    if unit is None:
        return 0.0 if num == 0 else None
    if unit == "px":
        return num
    if unit == "rem":
        return num * root_font_size
    if unit == "em":
        return num * ref_font_size
    if unit == "pt":
        return num * (4.0 / 3.0)
    return None


def _normalize_single_length(
    prop: str,
    value: str,
    root_font_size: float,
    current_font_size: float,
    parent_font_size: float,
) -> str:
    stripped = value.strip()
    if not stripped or stripped in ("auto", "none", "inherit", "initial"):
        return stripped
    is_radius_prop = prop == "border-radius" or (prop.startswith("border-") and prop.endswith("-radius"))
    if is_radius_prop and stripped == "50%":
        return "min(self.width, self.height) / 2"

    ref_fs = parent_font_size if prop == "font-size" else current_font_size
    percent_axis = "parent.height" if prop in _VERTICAL_AXIS_PROPS else "parent.width"

    if stripped.lower().startswith("fit-content(") and stripped.endswith(")"):
        inner = stripped[12:-1].strip()
        norm_inner = _normalize_single_length(
            prop, inner, root_font_size, current_font_size, parent_font_size
        )
        return f"fit-content({norm_inner})"

    math_res = evaluate_css_math(
        stripped,
        root_font_size=root_font_size,
        ref_font_size=ref_fs,
        percent_axis=percent_axis,
    )
    if math_res is not None:
        if is_radius_prop:
            parsed_r = parse_px(math_res, root_font_size, ref_fs)
            if parsed_r is not None and parsed_r >= 9999.0:
                return "min(self.width, self.height) / 2"
        return math_res

    m = _SINGLE_LEN_RE.match(stripped)
    if not m:
        return stripped
    num = float(m.group(1))
    unit = m.group(2)
    if is_radius_prop and unit == "px" and num >= 9999.0:
        return "min(self.width, self.height) / 2"
    if unit is None:
        return "0px" if num == 0 else stripped
    if unit == "px":
        return stripped
    if unit == "rem":
        return _fmt_px(num * root_font_size)
    if unit == "em":
        return _fmt_px(num * ref_fs)
    if unit == "pt":
        return _fmt_px(num * (4.0 / 3.0))
    if unit == "vw":
        factor = num / 100.0
        return f"root.width * {factor:g}"
    if unit == "vh":
        factor = num / 100.0
        return f"root.height * {factor:g}"
    return stripped


def _normalize_calc_term(
    term: str,
    prop: str,
    root_font_size: float,
    ref_fs: float,
) -> str:
    m = _SINGLE_LEN_RE.match(term)
    if not m:
        return term
    num = float(m.group(1))
    unit = m.group(2)
    if unit == "%":
        axis = "parent.height" if prop in _VERTICAL_AXIS_PROPS else "parent.width"
        if num == 100:
            return axis
        return f"{axis} * {num / 100.0:g}"
    return _normalize_single_length(prop, term, root_font_size, ref_fs, ref_fs)


_GRID_TRACK_LEN_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])([+-]?(?:\d+(?:\.\d*)?|\.\d+))(rem|em|pt)\b",
    flags=re.IGNORECASE,
)

_GRID_TEMPLATE_PROPERTIES = {
    "grid-template-columns",
    "grid-template-rows",
    "grid-auto-rows",
    "grid-auto-columns",
}


def _normalize_grid_track_lengths(
    value: str,
    root_font_size: float,
    current_font_size: float,
) -> str:
    def _repl(match: re.Match[str]) -> str:
        num = float(match.group(1))
        unit = match.group(2).lower()
        if unit == "rem":
            return _fmt_px(num * root_font_size)
        if unit == "em":
            return _fmt_px(num * current_font_size)
        if unit == "pt":
            return _fmt_px(num * (4.0 / 3.0))
        return match.group(0)

    return _GRID_TRACK_LEN_RE.sub(_repl, value)


def normalize_length_values(
    styles: dict[str, str],
    root_font_size: float = 16.0,
    current_font_size: float = 16.0,
    parent_font_size: float = 16.0,
) -> dict[str, str]:
    result: dict[str, str] = {}
    for prop, val in styles.items():
        if prop in _LENGTH_PROPERTIES:
            result[prop] = _normalize_single_length(
                prop, val, root_font_size, current_font_size, parent_font_size
            )
        elif prop in _GRID_TEMPLATE_PROPERTIES:
            result[prop] = _normalize_grid_track_lengths(
                val, root_font_size, current_font_size
            )
        else:
            result[prop] = val
    return result


def apply_box_sizing(
    styles: dict[str, str],
    base_styles: dict[str, str] | None = None,
) -> dict[str, str]:
    """Convert explicit content-box px box dimensions to Slint border-box equivalents."""
    effective_box = styles.get("box-sizing") or (
        base_styles.get("box-sizing") if base_styles else None
    )
    if effective_box != "content-box":
        return styles

    out = dict(styles)
    lookup = {**(base_styles or {}), **out}

    def _side_px(name: str, fallback: str) -> float:
        raw = lookup.get(name, lookup.get(fallback, "0px"))
        parsed = parse_px(raw)
        return parsed if parsed is not None else 0.0

    pad_l = _side_px("padding-left", "padding")
    pad_r = _side_px("padding-right", "padding")
    pad_t = _side_px("padding-top", "padding")
    pad_b = _side_px("padding-bottom", "padding")
    b_l = _side_px("border-left-width", "border-width")
    b_r = _side_px("border-right-width", "border-width")
    b_t = _side_px("border-top-width", "border-width")
    b_b = _side_px("border-bottom-width", "border-width")
    extra_h = pad_l + pad_r + b_l + b_r
    extra_v = pad_t + pad_b + b_t + b_b

    for prop in ("width", "min-width", "max-width"):
        if prop in out and extra_h:
            w = parse_px(out[prop])
            if w is not None:
                out[prop] = _fmt_px(w + extra_h)

    for prop in ("height", "min-height", "max-height"):
        if prop in out and extra_v:
            h = parse_px(out[prop])
            if h is not None:
                out[prop] = _fmt_px(h + extra_v)

    return out


_MQ4_RANGE_SINGLE_RE = re.compile(
    rf"^(width|height)\s*(>=|<=|>|<|=)\s*(.+)$", flags=re.IGNORECASE
)
_MQ4_RANGE_DOUBLE_RE = re.compile(
    rf"^(.+?)\s*(<=|<|>=|>)\s*(width|height)\s*(<=|<|>=|>)\s*(.+)$",
    flags=re.IGNORECASE,
)
_MQ4_RANGE_REV_RE = re.compile(
    rf"^(.+?)\s*(>=|<=|>|<|=)\s*(width|height)$", flags=re.IGNORECASE
)
_FLIP_OP = {">=": "<=", "<=": ">=", ">": "<", "<": ">", "=": "=="}


def media_condition_to_slint(condition: str, root_font_size: float = 16.0) -> str | None:
    """Convert a CSS @media condition (incl. MQ4 range syntax) into a Slint boolean expression."""
    parts = [p.strip() for p in re.split(r"\band\b", condition.strip(), flags=re.IGNORECASE)]
    exprs: list[str] = []

    def _norm_len(axis: str, raw_val: str) -> str | None:
        norm_val = _normalize_single_length(
            axis, raw_val.strip(), root_font_size, root_font_size, root_font_size
        )
        if re.match(rf"^{_NUMBER_RE}px$", norm_val):
            return norm_val
        return None

    for part in parts:
        low = part.lower().strip()
        if not low or low in ("screen", "all", "only screen", "only all"):
            continue
        if low.startswith("(") and low.endswith(")"):
            inner = low[1:-1].strip()
            if ":" in inner:
                feat, raw_val = inner.split(":", 1)
                feat = feat.strip()
                raw_val = raw_val.strip()
                if feat in ("max-width", "min-width", "max-height", "min-height"):
                    axis = "width" if "width" in feat else "height"
                    op = "<=" if feat.startswith("max-") else ">="
                    norm_val = _norm_len(axis, raw_val)
                    if norm_val is None:
                        return None
                    exprs.append(f"root.{axis} {op} {norm_val}")
                elif feat == "prefers-color-scheme":
                    if raw_val == "dark":
                        exprs.append("Palette.color-scheme == ColorScheme.dark")
                    elif raw_val == "light":
                        exprs.append("Palette.color-scheme == ColorScheme.light")
                    else:
                        return None
                else:
                    return None
                continue
            # MQ4 double-sided range: (40rem <= width < 64rem)
            m_dbl = _MQ4_RANGE_DOUBLE_RE.match(inner)
            if m_dbl:
                lhs_raw, op1, axis, op2, rhs_raw = m_dbl.groups()
                lhs_val = _norm_len(axis, lhs_raw)
                rhs_val = _norm_len(axis, rhs_raw)
                if lhs_val is None or rhs_val is None:
                    return None
                exprs.append(f"root.{axis} {_FLIP_OP[op1]} {lhs_val}")
                exprs.append(f"root.{axis} {op2} {rhs_val}")
                continue
            # MQ4 single range: (width >= 40rem) or (width>=40rem)
            m_sgl = _MQ4_RANGE_SINGLE_RE.match(inner)
            if m_sgl:
                axis, op, raw_val = m_sgl.groups()
                norm_val = _norm_len(axis, raw_val)
                if norm_val is None:
                    return None
                slint_op = "==" if op == "=" else op
                exprs.append(f"root.{axis} {slint_op} {norm_val}")
                continue
            # MQ4 reversed single range: (40rem <= width)
            m_rev = _MQ4_RANGE_REV_RE.match(inner)
            if m_rev:
                raw_val, op, axis = m_rev.groups()
                norm_val = _norm_len(axis, raw_val)
                if norm_val is None:
                    return None
                exprs.append(f"root.{axis} {_FLIP_OP[op]} {norm_val}")
                continue
            return None
        else:
            return None

    if not exprs:
        return None
    return " && ".join(exprs)


