from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from bs4 import BeautifulSoup, Tag

from .ir import (
    IRBinaryExpr,
    IRComponentInstance,
    IRConditionalNode,
    IRNode,
    IRRepeatNode,
    IRUnaryExpr,
)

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


@dataclass(frozen=True)
class MediaRule:
    condition: str
    selector: str
    declarations: dict[str, str]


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


def parse_declarations(block: str) -> dict[str, str]:
    styles: dict[str, str] = {}
    for item in _split_top_level(block, ";"):
        if ":" in item:
            prop, val = item.split(":", 1)
            key = prop.strip()
            if not key.startswith("--"):
                key = key.lower()
            styles[key] = val.strip()
    return styles


def _iter_blocks(css_text: str) -> list[tuple[str, str]]:
    """Return top-level (prelude, body) pairs with balanced braces."""
    blocks: list[tuple[str, str]] = []
    n = len(css_text)
    i = 0
    prelude_start = 0
    while i < n:
        ch = css_text[i]
        if ch == ";":
            # Skip standalone at-rule statements like @import ...;
            prelude = css_text[prelude_start:i].strip()
            if prelude.startswith("@"):
                prelude_start = i + 1
            i += 1
        elif ch == "{":
            prelude = css_text[prelude_start:i].strip()
            depth = 1
            j = i + 1
            quote: str | None = None
            while j < n and depth > 0:
                c = css_text[j]
                if quote:
                    if c == quote and css_text[j - 1] != "\\":
                        quote = None
                elif c in ('"', "'"):
                    quote = c
                elif c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                j += 1
            body = css_text[i + 1 : j - 1] if depth == 0 else css_text[i + 1 :]
            if prelude:
                blocks.append((prelude, body))
            prelude_start = j
            i = j
        else:
            i += 1
    return blocks


def parse_css_with_media(
    css_text: str,
) -> tuple[list[tuple[str, dict[str, str]]], list[MediaRule]]:
    cleaned = re.sub(r"/\*.*?\*/", "", css_text, flags=re.DOTALL)
    rules: list[tuple[str, dict[str, str]]] = []
    media_rules: list[MediaRule] = []

    for prelude, body in _iter_blocks(cleaned):
        if prelude.startswith("@media"):
            condition = prelude[len("@media") :].strip()
            for inner_prelude, inner_body in _iter_blocks(body):
                if inner_prelude.startswith("@"):
                    continue
                decls = parse_declarations(inner_body)
                for sel in _split_top_level(inner_prelude, ","):
                    s = sel.strip()
                    if s:
                        media_rules.append(MediaRule(condition, s, decls))
        elif prelude.startswith("@"):
            continue
        else:
            decls = parse_declarations(body)
            for sel in _split_top_level(prelude, ","):
                s = sel.strip()
                if s:
                    rules.append((s, decls))

    return rules, media_rules


def parse_css(css_text: str) -> list[tuple[str, dict[str, str]]]:
    rules, _ = parse_css_with_media(css_text)
    return rules


def load_all_styles_with_media(
    soup: BeautifulSoup,
    base_dir: Path | None,
    warnings: list[str] | None = None,
) -> tuple[list[tuple[str, dict[str, str]]], list[MediaRule]]:
    rules: list[tuple[str, dict[str, str]]] = []
    media_rules: list[MediaRule] = []
    for tag in soup.find_all(["link", "style"]):
        if tag.name == "link" and "stylesheet" in (tag.get("rel") or []):
            href = tag.get("href")
            if base_dir is not None and href and not href.startswith(("http://", "https://", "//", "data:")):
                href_str = str(href).strip()
                base_resolved = base_dir.resolve()
                if href_str.startswith("/"):
                    css_path = (base_resolved / href_str.lstrip("/")).resolve()
                else:
                    css_path = (base_resolved / href_str).resolve()
                try:
                    css_path.relative_to(base_resolved)
                    in_root = True
                except ValueError:
                    in_root = False
                if not in_root:
                    msg = f"CSS path escapes application root: {href_str}"
                    if warnings is not None:
                        warnings.append(msg)
                    else:
                        print(f"Warning: {msg}")
                elif css_path.exists() and css_path.is_file():
                    r, m = parse_css_with_media(css_path.read_text(encoding="utf-8"))
                    rules.extend(r)
                    media_rules.extend(m)
                else:
                    msg = f"CSS file not found: {css_path}"
                    if warnings is not None:
                        warnings.append(msg)
                    else:
                        print(f"Warning: {msg}")
        elif tag.name == "style" and tag.string:
            r, m = parse_css_with_media(tag.string)
            rules.extend(r)
            media_rules.extend(m)
    return rules, media_rules


def load_all_styles(
    soup: BeautifulSoup,
    base_dir: Path | None,
    warnings: list[str] | None = None,
) -> list[tuple[str, dict[str, str]]]:
    rules, _ = load_all_styles_with_media(soup, base_dir, warnings=warnings)
    return rules


def extract_root_vars(rules: list[tuple[str, dict[str, str]]]) -> dict[str, str]:
    """Collect custom properties declared in :root or html rules."""
    custom_vars: dict[str, str] = {}
    for selector, decls in rules:
        if selector.strip() in (":root", "html"):
            for prop, val in decls.items():
                if prop.startswith("--"):
                    custom_vars[prop] = val
    return custom_vars


def _resolve_single_var(
    value: str,
    custom_vars: dict[str, str],
    warnings: list[str] | None = None,
    _depth: int = 0,
    _seen: frozenset[str] = frozenset(),
) -> str:
    if "var(" not in value or _depth > 8:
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
        fallback = ",".join(parts[1:]).strip() if len(parts) > 1 else None

        if var_name in custom_vars and var_name not in _seen:
            resolved = _resolve_single_var(
                custom_vars[var_name],
                custom_vars,
                warnings=warnings,
                _depth=_depth + 1,
                _seen=_seen | {var_name},
            )
            out.append(resolved)
        elif fallback is not None:
            resolved = _resolve_single_var(
                fallback,
                custom_vars,
                warnings=warnings,
                _depth=_depth + 1,
                _seen=_seen,
            )
            out.append(resolved)
        else:
            if warnings is not None:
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
        first_low = args[0].lower()
        if any(k in first_low for k in ("circle", "ellipse", "at ", "closest", "farthest")):
            stops_raw = args[1:]
        else:
            stops_raw = args
        stops = _normalize_gradient_stops(stops_raw)
        if not stops:
            return None
        return f"@radial-gradient(circle, {', '.join(stops)})"

    angle = "180deg"
    first_low = args[0].lower()
    if first_low in _GRADIENT_DIRECTIONS:
        angle = _GRADIENT_DIRECTIONS[first_low]
        stops_raw = args[1:]
    elif re.match(rf"^{_NUMBER_RE}(?:deg|rad|turn|grad)$", first_low):
        angle = args[0]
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
        if len(tokens) >= 2:
            parsed.append((tokens[0], tokens[1]))
        else:
            parsed.append((tokens[0], None))
    if not parsed:
        return []
    count = len(parsed)
    stops: list[str] = []
    for i, (color, pos) in enumerate(parsed):
        if pos is None:
            pct = 0 if count == 1 else (i * 100) / (count - 1)
            pos = f"{int(pct)}%" if pct == int(pct) else f"{pct:.1f}%"
        stops.append(f"{color} {pos}")
    return stops


def _parse_box_shadow(val: str) -> dict[str, str] | None:
    """Parse first outer box-shadow into Slint drop-shadow-* properties."""
    low = val.strip().lower()
    if not low or low == "none":
        return None
    shadows = [s.strip() for s in _split_top_level(val, ",") if s.strip()]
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
        result["drop-shadow-color"] = color
    return result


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
        parts = expanded["padding"].split()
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
        parts = expanded.pop("margin").split()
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
        parts = expanded["gap"].split()
        if len(parts) == 2:
            expanded.pop("gap")
            expanded.setdefault("row-gap", parts[0])
            expanded.setdefault("column-gap", parts[1])

    if "border-radius" in expanded:
        parts = expanded["border-radius"].split()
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
        if shadow_props:
            has_multi = len(_split_top_level(raw_shadow, ",")) > 1
            if not has_multi:
                expanded.pop("box-shadow")
            for k, v in shadow_props.items():
                expanded.setdefault(k, v)
        elif raw_shadow.strip().lower() == "none":
            expanded.pop("box-shadow")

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
    if prop == "border-radius" and stripped == "50%":
        return "min(self.width, self.height) / 2"

    ref_fs = parent_font_size if prop == "font-size" else current_font_size

    if stripped.lower().startswith("fit-content(") and stripped.endswith(")"):
        inner = stripped[12:-1].strip()
        norm_inner = _normalize_single_length(
            prop, inner, root_font_size, current_font_size, parent_font_size
        )
        return f"fit-content({norm_inner})"

    if stripped.startswith("calc(") and stripped.endswith(")"):
        inner = stripped[5:-1].strip()
        m = re.match(r"^(.+?)\s+([+-])\s+(.+)$", inner)
        if m:
            lhs = _normalize_calc_term(m.group(1).strip(), prop, root_font_size, ref_fs)
            rhs = _normalize_calc_term(m.group(3).strip(), prop, root_font_size, ref_fs)
            return f"{lhs} {m.group(2)} {rhs}"
        return _normalize_calc_term(inner, prop, root_font_size, ref_fs)

    m = _SINGLE_LEN_RE.match(stripped)
    if not m:
        return stripped
    num = float(m.group(1))
    unit = m.group(2)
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


def media_condition_to_slint(condition: str, root_font_size: float = 16.0) -> str | None:
    """Convert a CSS @media condition into a reactive Slint boolean expression."""
    parts = [p.strip() for p in re.split(r"\band\b", condition.strip(), flags=re.IGNORECASE)]
    exprs: list[str] = []
    for part in parts:
        low = part.lower().strip()
        if not low or low in ("screen", "all", "only screen", "only all"):
            continue
        if low.startswith("(") and low.endswith(")"):
            inner = low[1:-1].strip()
            if ":" not in inner:
                return None
            feat, raw_val = inner.split(":", 1)
            feat = feat.strip()
            raw_val = raw_val.strip()
            if feat in ("max-width", "min-width", "max-height", "min-height"):
                prop = "root.width" if "width" in feat else "root.height"
                op = "<=" if feat.startswith("max-") else ">="
                norm_val = _normalize_single_length(
                    feat.split("-")[1], raw_val, root_font_size, root_font_size, root_font_size
                )
                if not re.match(rf"^{_NUMBER_RE}px$", norm_val):
                    return None
                exprs.append(f"{prop} {op} {norm_val}")
            elif feat == "prefers-color-scheme":
                if raw_val == "dark":
                    exprs.append("Palette.color-scheme == ColorScheme.dark")
                elif raw_val == "light":
                    exprs.append("Palette.color-scheme == ColorScheme.light")
                else:
                    return None
            else:
                return None
        else:
            return None

    if not exprs:
        return None
    return " && ".join(exprs)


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


def _match_nth(expr: str, index_1based: int) -> bool:
    s = expr.strip().lower().replace(" ", "")
    if s == "odd":
        return index_1based % 2 == 1
    if s == "even":
        return index_1based % 2 == 0
    if re.match(r"^[+-]?\d+$", s):
        return index_1based == int(s)
    m = re.match(r"^([+-]?\d*)n([+-]\d+)?$", s)
    if not m:
        return False
    a_raw = m.group(1)
    if a_raw in ("", "+"):
        a = 1
    elif a_raw == "-":
        a = -1
    else:
        a = int(a_raw)
    b = int(m.group(2)) if m.group(2) else 0
    if a == 0:
        return index_1based == b
    diff = index_1based - b
    return diff % a == 0 and (diff // a) >= 0


class StyleNode(Protocol):
    """Framework-agnostic element interface for CSS selector matching."""

    @property
    def tag_name(self) -> str: ...

    @property
    def element_id(self) -> str | None: ...

    @property
    def classes(self) -> tuple[str, ...]: ...

    @property
    def inline_style(self) -> str | None: ...

    @property
    def parent_element(self) -> StyleNode | None: ...

    @property
    def child_elements(self) -> tuple[StyleNode, ...]: ...

    @property
    def has_non_empty_content(self) -> bool: ...

    @property
    def node_identity(self) -> int: ...


class Bs4StyleNode:
    """StyleNode adapter backed by a BeautifulSoup Tag."""

    __slots__ = ("_tag",)

    def __init__(self, tag: Tag) -> None:
        self._tag = tag

    @property
    def tag_name(self) -> str:
        return self._tag.name or ""

    @property
    def element_id(self) -> str | None:
        val = self._tag.get("id")
        if val is None:
            return None
        return str(val)

    @property
    def classes(self) -> tuple[str, ...]:
        val = self._tag.get("class")
        if not val:
            return ()
        if isinstance(val, (list, tuple)):
            return tuple(str(c) for c in val)
        return tuple(str(val).split())

    @property
    def inline_style(self) -> str | None:
        val = self._tag.get("style")
        return str(val) if val else None

    @property
    def parent_element(self) -> StyleNode | None:
        parent = self._tag.parent
        return Bs4StyleNode(parent) if isinstance(parent, Tag) else None

    @property
    def child_elements(self) -> tuple[StyleNode, ...]:
        return tuple(Bs4StyleNode(c) for c in self._tag.children if isinstance(c, Tag))

    @property
    def has_non_empty_content(self) -> bool:
        return any(
            isinstance(c, Tag) or (isinstance(c, str) and c.strip())
            for c in self._tag.children
        )

    @property
    def node_identity(self) -> int:
        return id(self._tag)


class IRStyleNode:
    """StyleNode adapter backed by an IRNode (with optional overlaid/removed classes)."""

    __slots__ = ("node", "_parent", "_children", "_extra_classes", "_removed_classes")

    def __init__(
        self,
        node: IRNode,
        parent: IRStyleNode | None = None,
        children: tuple[IRStyleNode, ...] = (),
        extra_classes: tuple[str, ...] = (),
        removed_classes: frozenset[str] = frozenset(),
    ) -> None:
        self.node = node
        self._parent = parent
        self._children = children
        self._extra_classes = extra_classes
        self._removed_classes = removed_classes

    @property
    def tag_name(self) -> str:
        return self.node.tag

    @property
    def element_id(self) -> str | None:
        val = self.node.attributes.get("id")
        return val if val is not None else None

    @property
    def classes(self) -> tuple[str, ...]:
        base = self.node.attributes.get("class", "")
        base_tokens = tuple(base.split()) if base else ()
        if not self._extra_classes and not self._removed_classes:
            return base_tokens
        merged: list[str] = []
        seen: set[str] = set()
        for cls in base_tokens:
            if cls and cls not in self._removed_classes and cls not in seen:
                merged.append(cls)
                seen.add(cls)
        for cls in self._extra_classes:
            if cls and cls not in seen:
                merged.append(cls)
                seen.add(cls)
        return tuple(merged)

    @property
    def inline_style(self) -> str | None:
        val = self.node.attributes.get("style")
        return val if val else None

    @property
    def parent_element(self) -> StyleNode | None:
        return self._parent

    @property
    def child_elements(self) -> tuple[StyleNode, ...]:
        return self._children

    @property
    def has_non_empty_content(self) -> bool:
        return (
            bool(self.node.children)
            or bool(self.node.text.strip())
            or (self.node.dynamic_text is not None)
        )

    @property
    def node_identity(self) -> int:
        return id(self.node)

    def with_extra_classes(self, extra: list[str] | tuple[str, ...]) -> IRStyleNode:
        return IRStyleNode(
            self.node,
            parent=self._parent,
            children=self._children,
            extra_classes=self._extra_classes + tuple(extra),
            removed_classes=self._removed_classes,
        )

    def with_class_overrides(
        self,
        added: list[str] | tuple[str, ...] = (),
        removed: set[str] | frozenset[str] | list[str] | tuple[str, ...] = (),
    ) -> IRStyleNode:
        rem = frozenset(removed) | self._removed_classes
        kept_extra = tuple(c for c in self._extra_classes if c not in rem)
        return IRStyleNode(
            self.node,
            parent=self._parent,
            children=self._children,
            extra_classes=kept_extra + tuple(added),
            removed_classes=rem,
        )


def _collect_ir_child_style_nodes(
    children: list, parent_style: IRStyleNode
) -> list[IRStyleNode]:
    collected: list[IRStyleNode] = []
    for child in children:
        if isinstance(child, IRNode):
            if child.role == "text_node":
                continue
            collected.append(build_ir_style_node(child, parent=parent_style))
        elif isinstance(child, IRConditionalNode):
            collected.extend(
                _collect_ir_child_style_nodes(child.then_children, parent_style)
            )
            collected.extend(
                _collect_ir_child_style_nodes(child.else_children, parent_style)
            )
        elif isinstance(child, IRRepeatNode):
            collected.extend(
                _collect_ir_child_style_nodes([child.template], parent_style)
            )
        elif isinstance(child, IRComponentInstance):
            collected.extend(
                _collect_ir_child_style_nodes(child.children, parent_style)
            )
    return collected


def build_ir_style_node(
    node: IRNode, parent: IRStyleNode | None = None
) -> IRStyleNode:
    """Build an IRStyleNode tree mirroring an IRNode subtree."""
    style_node = IRStyleNode(node, parent=parent)
    child_nodes = _collect_ir_child_style_nodes(node.children, style_node)
    style_node._children = tuple(child_nodes)
    return style_node


def _as_style_node(tag: Tag | StyleNode) -> StyleNode:
    if isinstance(tag, Tag):
        return Bs4StyleNode(tag)
    return tag


def _match_structural_pseudo(tag: Tag | StyleNode, pseudo: str) -> bool:
    node = _as_style_node(tag)
    parent = node.parent_element
    if parent is None:
        return False
    siblings = parent.child_elements
    idx = next(
        (i for i, s in enumerate(siblings) if s.node_identity == node.node_identity),
        None,
    )
    if idx is None:
        return False

    low = pseudo.strip().lower()
    if low == "first-child":
        return idx == 0
    if low == "last-child":
        return idx == len(siblings) - 1
    if low == "only-child":
        return len(siblings) == 1
    if low == "first-of-type":
        same = [c for c in siblings if c.tag_name == node.tag_name]
        return bool(same) and same[0].node_identity == node.node_identity
    if low == "last-of-type":
        same = [c for c in siblings if c.tag_name == node.tag_name]
        return bool(same) and same[-1].node_identity == node.node_identity
    if low == "empty":
        return not node.has_non_empty_content
    if low.startswith("nth-child(") and low.endswith(")"):
        return _match_nth(low[10:-1], idx + 1)
    return False


def _match_compound(tag: Tag | StyleNode, part: str) -> tuple[int, int, int] | None:
    """Match a compound selector like 'div.card#main:last-child' -> (ids, classes, tags) or None."""
    node = _as_style_node(tag)
    if not node.tag_name:
        return None

    if part == ":root":
        return (0, 1, 0) if node.tag_name == "html" else None

    if "::" in part:
        return None

    # Split off any :pseudo-class segments (supporting parens like :nth-child(2n+1)).
    base_chars: list[str] = []
    pseudos: list[str] = []
    i = 0
    n = len(part)
    while i < n:
        if part[i] == ":":
            j = i + 1
            depth = 0
            while j < n:
                if part[j] == "(":
                    depth += 1
                elif part[j] == ")":
                    depth = max(0, depth - 1)
                elif part[j] == ":" and depth == 0:
                    break
                j += 1
            pseudos.append(part[i + 1 : j])
            i = j
        else:
            base_chars.append(part[i])
            i += 1

    base = "".join(base_chars)
    ids = 0
    classes = 0
    tags = 0

    if base:
        tokens = re.findall(r"([#.]?[a-zA-Z0-9_-]+|\*)", base)
        if not tokens or "".join(tokens) != base:
            return None
        node_classes = node.classes
        for tok in tokens:
            if tok == "*":
                continue
            elif tok.startswith("#"):
                if node.element_id != tok[1:]:
                    return None
                ids += 1
            elif tok.startswith("."):
                if tok[1:] not in node_classes:
                    return None
                classes += 1
            else:
                if node.tag_name != tok:
                    return None
                tags += 1
    elif not pseudos:
        return None

    for pseudo in pseudos:
        if not _match_structural_pseudo(node, pseudo):
            return None
        classes += 1

    return (ids, classes, tags)


def _tokenize_selector_chain(selector: str) -> list[tuple[str, str]]:
    """Parse selector into [(combinator, compound), ...] where combinator is '' | ' ' | '>'."""
    s = selector.strip()
    if not s:
        return []
    # Normalize spaces around '>' outside parens.
    tokens: list[tuple[str, str]] = []
    comb = ""
    cur: list[str] = []
    depth = 0
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "(":
            depth += 1
            cur.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            cur.append(ch)
        elif depth == 0 and ch == ">":
            if cur:
                tokens.append((comb, "".join(cur)))
                cur = []
            comb = ">"
        elif depth == 0 and ch.isspace():
            if cur:
                tokens.append((comb, "".join(cur)))
                cur = []
                comb = " "
        else:
            cur.append(ch)
        i += 1
    if cur:
        tokens.append((comb, "".join(cur)))
    return tokens


def _specificity(tag: Tag | StyleNode, selector: str) -> tuple[int, int, int] | None:
    """Match simple, compound, descendant, child ('>'), and structural pseudo selectors."""
    node = _as_style_node(tag)
    chain = _tokenize_selector_chain(selector)
    if not chain:
        return None

    last_spec = _match_compound(node, chain[-1][1])
    if last_spec is None:
        return None

    tot_id, tot_cls, tot_tag = last_spec
    current = node.parent_element
    next_comb = chain[-1][0]

    for comb, part in reversed(chain[:-1]):
        matched_spec: tuple[int, int, int] | None = None
        if next_comb == ">":
            if current is not None:
                matched_spec = _match_compound(current, part)
                current = current.parent_element
        else:
            while current is not None:
                s = _match_compound(current, part)
                if s is not None:
                    matched_spec = s
                    current = current.parent_element
                    break
                current = current.parent_element
        if matched_spec is None:
            return None
        tot_id += matched_spec[0]
        tot_cls += matched_spec[1]
        tot_tag += matched_spec[2]
        next_comb = comb

    return (tot_id, tot_cls, tot_tag)


def compute_styles(
    tag: Tag | StyleNode, rules: list[tuple[str, dict[str, str]]]
) -> dict[str, str]:
    node = _as_style_node(tag)
    matched: list[tuple[tuple[int, int, int], int, dict[str, str]]] = []
    for index, (selector, decls) in enumerate(rules):
        spec = _specificity(node, selector)
        if spec is not None:
            matched.append((spec, index, decls))

    matched.sort(key=lambda x: (x[0], x[1]))

    final_styles: dict[str, str] = {}
    for _, _, decls in matched:
        final_styles.update(decls)

    if node.inline_style:
        final_styles.update(parse_declarations(node.inline_style))

    return expand_shorthands(final_styles)


def compute_raw_styles(
    tag: Tag | StyleNode, rules: list[tuple[str, dict[str, str]]]
) -> dict[str, str]:
    """Compute matched CSS declarations (including custom properties) before expansion."""
    node = _as_style_node(tag)
    matched: list[tuple[tuple[int, int, int], int, dict[str, str]]] = []
    for index, (selector, decls) in enumerate(rules):
        spec = _specificity(node, selector)
        if spec is not None:
            matched.append((spec, index, decls))

    matched.sort(key=lambda x: (x[0], x[1]))

    final_styles: dict[str, str] = {}
    for _, _, decls in matched:
        final_styles.update(decls)

    if node.inline_style:
        final_styles.update(parse_declarations(node.inline_style))

    return final_styles


def compute_state_styles(
    tag: Tag | StyleNode, rules: list[tuple[str, dict[str, str]]]
) -> dict[str, dict[str, str]]:
    """Compute matched raw declarations for interactive (:hover/:focus) and progress pseudo-elements."""
    node = _as_style_node(tag)
    # Compute base cascade rank per expanded property so :hover/:focus cannot
    # override higher-specificity or later equal-specificity base rules (e.g. .nav-link.active).
    base_rank: dict[str, tuple[tuple[int, int, int], int]] = {}
    for index, (selector, decls) in enumerate(rules):
        spec = _specificity(node, selector)
        if spec is None:
            continue
        rank = (spec, index)
        for prop in expand_shorthands(decls):
            prev = base_rank.get(prop)
            if prev is None or rank >= prev:
                base_rank[prop] = rank
    if node.inline_style:
        inline_rank = ((1000, 0, 0), len(rules))
        for prop in expand_shorthands(parse_declarations(node.inline_style)):
            base_rank[prop] = inline_rank

    grouped: dict[str, list[tuple[tuple[int, int, int], int, dict[str, str]]]] = {}
    for index, (selector, decls) in enumerate(rules):
        stripped = selector.strip()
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
                    grouped.setdefault(state_key, []).append((eff_spec, index, decls))
                break

    result: dict[str, dict[str, str]] = {}
    for state_key, matches in grouped.items():
        matches.sort(key=lambda x: (x[0], x[1]))
        decls_out: dict[str, str] = {}
        for eff_spec, index, d in matches:
            rank = (eff_spec, index)
            if state_key in ("hover", "focus"):
                for prop, val in expand_shorthands(d).items():
                    prev = base_rank.get(prop)
                    if prev is None or rank >= prev:
                        decls_out[prop] = val
            else:
                decls_out.update(d)
        if decls_out:
            result[state_key] = decls_out
    return result


def compute_media_styles(
    tag: Tag | StyleNode, media_rules: list[MediaRule]
) -> list[tuple[str, dict[str, str]]]:
    """Return ordered (condition, raw_declarations) pairs matching tag."""
    if not media_rules:
        return []
    node = _as_style_node(tag)
    cond_order: list[str] = []
    grouped: dict[str, list[tuple[tuple[int, int, int], int, dict[str, str]]]] = {}
    for index, mrule in enumerate(media_rules):
        spec = _specificity(node, mrule.selector)
        if spec is not None:
            if mrule.condition not in grouped:
                cond_order.append(mrule.condition)
                grouped[mrule.condition] = []
            grouped[mrule.condition].append((spec, index, mrule.declarations))

    result: list[tuple[str, dict[str, str]]] = []
    for cond in cond_order:
        matches = grouped[cond]
        matches.sort(key=lambda x: (x[0], x[1]))
        decls: dict[str, str] = {}
        for _, _, d in matches:
            decls.update(d)
        result.append((cond, decls))
    return result
