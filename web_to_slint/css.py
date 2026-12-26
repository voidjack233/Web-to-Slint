from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from bs4 import BeautifulSoup, Tag

from .css_color import is_transparent_color, parse_css_color, replace_color_functions
from .css_math import evaluate_css_math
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


class CSSRule(tuple):
    """Tuple-compatible (selector, declarations) rule carrying cascade metadata."""

    layer_index: int | None
    important: frozenset[str]

    def __new__(
        cls,
        selector: str,
        declarations: dict[str, str],
        layer_index: int | None = None,
        important: frozenset[str] = frozenset(),
    ) -> CSSRule:
        inst = super().__new__(cls, (selector, declarations))
        inst.layer_index = layer_index
        inst.important = frozenset(important) if important else frozenset()
        return inst

    @property
    def selector(self) -> str:
        return self[0]

    @property
    def declarations(self) -> dict[str, str]:
        return self[1]


@dataclass(frozen=True)
class CSSPropertyDef:
    """Registered CSS @property metadata."""

    name: str
    initial_value: str | None = None
    inherits: bool = True


@dataclass(frozen=True)
class MediaRule:
    condition: str
    selector: str
    declarations: dict[str, str]
    layer_index: int | None = None
    important: frozenset[str] = frozenset()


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
_IMPORTANT_RE = re.compile(r"\s*!\s*important\s*$", flags=re.IGNORECASE)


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


def parse_declarations_with_important(block: str) -> tuple[dict[str, str], frozenset[str]]:
    """Parse declarations, stripping trailing !important and returning important keys."""
    styles: dict[str, str] = {}
    important: set[str] = set()
    for item in _split_top_level(block, ";"):
        if ":" in item:
            prop, val = item.split(":", 1)
            key = prop.strip()
            if not key or key.startswith("@"):
                continue
            if not key.startswith("--"):
                key = key.lower()
            raw_val = val.strip()
            is_imp = False
            if _IMPORTANT_RE.search(raw_val):
                raw_val = _IMPORTANT_RE.sub("", raw_val).strip()
                is_imp = True
            # Within one block, a later normal declaration cannot override an earlier !important one.
            if key in important and not is_imp:
                continue
            styles[key] = raw_val
            if is_imp:
                important.add(key)
    return styles, frozenset(important)


def parse_declarations(block: str) -> dict[str, str]:
    styles, _ = parse_declarations_with_important(block)
    return styles


def _iter_items(css_text: str) -> list[tuple[str, str, str]]:
    """Return top-level items as ('stmt', prelude, '') or ('block', prelude, body)."""
    items: list[tuple[str, str, str]] = []
    n = len(css_text)
    i = 0
    prelude_start = 0
    quote: str | None = None
    while i < n:
        ch = css_text[i]
        if quote:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
            i += 1
        elif ch == ";":
            prelude = css_text[prelude_start:i].strip()
            if prelude.startswith("@"):
                items.append(("stmt", prelude, ""))
                prelude_start = i + 1
            i += 1
        elif ch == "{":
            prelude = css_text[prelude_start:i].strip()
            depth = 1
            j = i + 1
            q2: str | None = None
            while j < n and depth > 0:
                c = css_text[j]
                if q2:
                    if c == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if c == q2:
                        q2 = None
                elif c in ('"', "'"):
                    q2 = c
                elif c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                j += 1
            body = css_text[i + 1 : j - 1] if depth == 0 else css_text[i + 1 :]
            if prelude:
                items.append(("block", prelude, body))
            prelude_start = j
            i = j
        else:
            i += 1
    return items


def _iter_blocks(css_text: str) -> list[tuple[str, str]]:
    """Return top-level (prelude, body) pairs with balanced braces."""
    return [(prelude, body) for kind, prelude, body in _iter_items(css_text) if kind == "block"]


def _split_declarations_and_nested(body: str) -> tuple[str, list[tuple[str, str]]]:
    """Split a rule body into direct declaration text and nested (prelude, body) blocks."""
    decl_parts: list[str] = []
    nested_blocks: list[tuple[str, str]] = []
    n = len(body)
    i = 0
    start = 0
    paren_depth = 0
    quote: str | None = None
    while i < n:
        ch = body[i]
        if quote:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
            i += 1
        elif ch == "(":
            paren_depth += 1
            i += 1
        elif ch == ")":
            paren_depth = max(0, paren_depth - 1)
            i += 1
        elif paren_depth == 0 and ch == ";":
            seg = body[start:i].strip()
            if seg and not seg.startswith("@"):
                decl_parts.append(seg)
            start = i + 1
            i += 1
        elif paren_depth == 0 and ch == "{":
            prelude = body[start:i].strip()
            depth = 1
            j = i + 1
            q2: str | None = None
            while j < n and depth > 0:
                c = body[j]
                if q2:
                    if c == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if c == q2:
                        q2 = None
                elif c in ('"', "'"):
                    q2 = c
                elif c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                j += 1
            nested_body = body[i + 1 : j - 1] if depth == 0 else body[i + 1 :]
            if prelude:
                nested_blocks.append((prelude, nested_body))
            start = j
            i = j
        else:
            i += 1
    trailing = body[start:].strip()
    if trailing and ":" in trailing and not trailing.startswith("@"):
        decl_parts.append(trailing)
    return "; ".join(decl_parts), nested_blocks


def _eval_supports_feature(feature: str) -> bool:
    feat = feature.strip()
    if feat.startswith("(") and feat.endswith(")"):
        feat = feat[1:-1].strip()
    low = feat.lower()
    if low.startswith("selector("):
        return False
    if ":" not in feat:
        return False
    prop, val = feat.split(":", 1)
    prop_low = prop.strip().lower()
    val_low = val.strip().lower()
    if prop_low.startswith(("-webkit-", "-moz-", "-ms-", "-o-")):
        return False
    if prop_low in ("margin-trim", "field-sizing"):
        return False
    if re.search(r"\b(?:rgb|rgba|hsl|hsla|oklch|oklab|lab|lch|color)\(\s*from\s+", val_low):
        return False
    if any(k in val_low for k in ("-webkit-", "-moz-", "-ms-", "-o-")):
        return False
    return True


def _eval_supports(condition: str) -> bool:
    """Statically evaluate a CSS @supports condition for our target engine."""
    s = condition.strip()
    if not s:
        return False

    # Tokenize into '(', ')', 'and', 'or', 'not', or feature expressions.
    tokens: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch.isspace():
            i += 1
            continue
        if ch in ("(", ")"):
            tokens.append(ch)
            i += 1
            continue
        # Word or declaration feature.
        start = i
        while i < n and not s[i].isspace() and s[i] not in ("(", ")"):
            i += 1
        word = s[start:i]
        low = word.lower()
        if low in ("and", "or", "not"):
            tokens.append(low)
        else:
            # Consume up to matching ')' or end.
            tokens.append(word)

    pos = 0

    def _peek() -> str | None:
        return tokens[pos] if pos < len(tokens) else None

    def _consume_group() -> str:
        nonlocal pos
        assert tokens[pos] == "("
        pos += 1
        parts: list[str] = []
        depth = 1
        while pos < len(tokens) and depth > 0:
            t = tokens[pos]
            pos += 1
            if t == "(":
                depth += 1
                parts.append(t)
            elif t == ")":
                depth -= 1
                if depth > 0:
                    parts.append(t)
            else:
                parts.append(t)
        return " ".join(parts)

    def _parse_or() -> bool:
        val = _parse_and()
        while _peek() == "or":
            nonlocal pos
            pos += 1
            rhs = _parse_and()
            val = val or rhs
        return val

    def _parse_and() -> bool:
        val = _parse_not()
        while _peek() == "and":
            nonlocal pos
            pos += 1
            rhs = _parse_not()
            val = val and rhs
        return val

    def _parse_not() -> bool:
        nonlocal pos
        if _peek() == "not":
            pos += 1
            return not _parse_not()
        return _parse_atom()

    def _parse_atom() -> bool:
        nonlocal pos
        tok = _peek()
        if tok == "(":
            # Look ahead to distinguish declaration '(prop: val)' vs boolean group '((...) or (...))'.
            start_pos = pos
            depth = 0
            k = pos
            has_bool_op = False
            first_colon_at_depth1 = False
            while k < len(tokens):
                tk = tokens[k]
                if tk == "(":
                    depth += 1
                elif tk == ")":
                    depth -= 1
                    if depth == 0:
                        break
                elif depth == 1:
                    if tk in ("and", "or", "not"):
                        has_bool_op = True
                    elif ":" in tk:
                        first_colon_at_depth1 = True
                k += 1
            if has_bool_op or not first_colon_at_depth1:
                # Boolean grouping or nested parenthesized expression.
                pos += 1
                inner_tok = _peek()
                if inner_tok == "(" or inner_tok == "not":
                    res = _parse_or()
                    if _peek() == ")":
                        pos += 1
                    return res
                pos = start_pos
            raw_group = _consume_group()
            return _eval_supports_feature(raw_group)
        if tok is None:
            return False
        pos += 1
        return _eval_supports_feature(tok)

    try:
        return _parse_or()
    except Exception:
        return False


def _extract_hover_feature(condition: str) -> tuple[bool | None, str | None]:
    """Detect (hover: hover|none) in a media condition.

    Returns (hover_required, remaining_condition):
      hover_required: True for (hover: hover), False for (hover: none), None if absent.
      remaining_condition: remaining media query string without the hover clause (or None).
    """
    parts = [p.strip() for p in re.split(r"\band\b", condition.strip(), flags=re.IGNORECASE)]
    hover_req: bool | None = None
    kept: list[str] = []
    for part in parts:
        m = re.match(r"^\(\s*hover\s*:\s*(hover|none)\s*\)$", part, flags=re.IGNORECASE)
        if m:
            hover_req = m.group(1).lower() == "hover"
        elif part:
            kept.append(part)
    if hover_req is None:
        return None, condition.strip()
    return hover_req, (" and ".join(kept) if kept else None)


def _expand_nested_selectors(parent_selectors: list[str], child_prelude: str) -> list[str]:
    expanded: list[str] = []
    for child_sel in _split_top_level(child_prelude, ","):
        cs = child_sel.strip()
        if not cs:
            continue
        if not parent_selectors:
            expanded.append(cs)
        elif "&" in cs:
            for ps in parent_selectors:
                expanded.append(cs.replace("&", ps))
        else:
            for ps in parent_selectors:
                expanded.append(f"{ps} {cs}")
    return expanded


def _combine_media_conditions(outer: str | None, inner: str) -> str:
    if not outer:
        return inner.strip()
    return f"{outer.strip()} and {inner.strip()}"


def extract_property_defs(css_text: str) -> dict[str, CSSPropertyDef]:
    """Extract @property definitions from CSS text."""
    cleaned = re.sub(r"/\*.*?\*/", "", css_text, flags=re.DOTALL)
    defs: dict[str, CSSPropertyDef] = {}
    for kind, prelude, body in _iter_items(cleaned):
        if kind == "block" and prelude.startswith("@property"):
            name = prelude[len("@property") :].strip()
            if not name.startswith("--"):
                continue
            decls = parse_declarations(body)
            inherits_raw = decls.get("inherits", "true").strip().lower()
            inherits = inherits_raw != "false"
            initial_val = decls.get("initial-value")
            if initial_val is not None:
                initial_val = initial_val.strip()
            defs[name] = CSSPropertyDef(
                name=name,
                initial_value=initial_val,
                inherits=inherits,
            )
    return defs


def _parse_css_recursive(
    css_text: str,
    rules: list[tuple[str, dict[str, str]]],
    media_rules: list[MediaRule],
    layer_order: dict[str, int],
    layer_stack: tuple[str, ...],
    media_condition: str | None,
    parent_selectors: list[str],
    property_defs: dict[str, CSSPropertyDef] | None,
    assume_hover: bool,
    info_messages: list[str] | None,
    hover_diag_emitted: list[bool],
) -> None:
    def _register_layer(full_name: str) -> int:
        if full_name not in layer_order:
            layer_order[full_name] = len(layer_order)
        return layer_order[full_name]

    def _current_layer_index() -> int | None:
        if not layer_stack:
            return None
        return _register_layer(".".join(layer_stack))

    def _emit_rule(selectors: list[str], decls: dict[str, str], imp: frozenset[str], mcond: str | None) -> None:
        if not decls:
            return
        l_idx = _current_layer_index()
        for sel in selectors:
            if not sel:
                continue
            if mcond:
                media_rules.append(MediaRule(mcond, sel, decls, layer_index=l_idx, important=imp))
            else:
                rules.append(CSSRule(sel, decls, layer_index=l_idx, important=imp))

    if parent_selectors:
        decl_text, nested_blocks = _split_declarations_and_nested(css_text)
        if decl_text:
            decls, imp = parse_declarations_with_important(decl_text)
            _emit_rule(parent_selectors, decls, imp, media_condition)
        items = [("block", p, b) for p, b in nested_blocks]
    else:
        items = _iter_items(css_text)

    for kind, prelude, body in items:
        if kind == "stmt":
            if prelude.startswith("@layer"):
                names_raw = prelude[len("@layer") :].strip()
                for part in _split_top_level(names_raw, ","):
                    nm = part.strip()
                    if nm:
                        full = ".".join((*layer_stack, nm)) if layer_stack else nm
                        _register_layer(full)
            continue

        low = prelude.lower()
        if low.startswith("@layer"):
            layer_name = prelude[len("@layer") :].strip()
            if layer_name:
                parts = tuple(p.strip() for p in layer_name.split(".") if p.strip())
                new_stack = (*layer_stack, *parts)
                _register_layer(".".join(new_stack))
            else:
                anon = f"__anon_{len(layer_order)}"
                new_stack = (*layer_stack, anon)
                _register_layer(".".join(new_stack))
            _parse_css_recursive(
                body,
                rules,
                media_rules,
                layer_order,
                new_stack,
                media_condition,
                parent_selectors,
                property_defs,
                assume_hover,
                info_messages,
                hover_diag_emitted,
            )
        elif low.startswith("@property"):
            if property_defs is not None:
                prop_name = prelude[len("@property") :].strip()
                if prop_name.startswith("--"):
                    decls = parse_declarations(body)
                    inherits_raw = decls.get("inherits", "true").strip().lower()
                    initial_val = decls.get("initial-value")
                    property_defs[prop_name] = CSSPropertyDef(
                        name=prop_name,
                        initial_value=initial_val.strip() if initial_val is not None else None,
                        inherits=inherits_raw != "false",
                    )
        elif low.startswith("@supports"):
            cond = prelude[len("@supports") :].strip()
            if _eval_supports(cond):
                _parse_css_recursive(
                    body,
                    rules,
                    media_rules,
                    layer_order,
                    layer_stack,
                    media_condition,
                    parent_selectors,
                    property_defs,
                    assume_hover,
                    info_messages,
                    hover_diag_emitted,
                )
        elif low.startswith("@media"):
            raw_cond = prelude[len("@media") :].strip()
            hover_req, rem_cond = _extract_hover_feature(raw_cond)
            if hover_req is not None:
                if info_messages is not None and not hover_diag_emitted[0]:
                    hover_diag_emitted[0] = True
                    if assume_hover:
                        info_messages.append(
                            "@media (hover: hover) assumed true for desktop target (use --no-hover to disable)"
                        )
                    else:
                        info_messages.append(
                            "@media (hover: hover) skipped (--no-hover)"
                        )
                if hover_req != assume_hover:
                    continue
                next_cond = _combine_media_conditions(media_condition, rem_cond) if rem_cond else media_condition
            else:
                next_cond = _combine_media_conditions(media_condition, raw_cond)
            _parse_css_recursive(
                body,
                rules,
                media_rules,
                layer_order,
                layer_stack,
                next_cond,
                parent_selectors,
                property_defs,
                assume_hover,
                info_messages,
                hover_diag_emitted,
            )
        elif prelude.startswith("@"):
            continue
        else:
            selectors = _expand_nested_selectors(parent_selectors, prelude)
            if not selectors:
                continue
            _parse_css_recursive(
                body,
                rules,
                media_rules,
                layer_order,
                layer_stack,
                media_condition,
                selectors,
                property_defs,
                assume_hover,
                info_messages,
                hover_diag_emitted,
            )


def parse_css_with_media(
    css_text: str,
    *,
    assume_hover: bool = True,
    info_messages: list[str] | None = None,
    property_defs: dict[str, CSSPropertyDef] | None = None,
    layer_order: dict[str, int] | None = None,
) -> tuple[list[tuple[str, dict[str, str]]], list[MediaRule]]:
    cleaned = re.sub(r"/\*.*?\*/", "", css_text, flags=re.DOTALL)
    rules: list[tuple[str, dict[str, str]]] = []
    media_rules: list[MediaRule] = []
    layers = layer_order if layer_order is not None else {}
    hover_diag_emitted = [False]
    _parse_css_recursive(
        cleaned,
        rules,
        media_rules,
        layers,
        (),
        None,
        [],
        property_defs,
        assume_hover,
        info_messages,
        hover_diag_emitted,
    )
    return rules, media_rules


def parse_css(
    css_text: str,
    *,
    assume_hover: bool = True,
) -> list[tuple[str, dict[str, str]]]:
    rules, _ = parse_css_with_media(css_text, assume_hover=assume_hover)
    return rules


def load_all_styles_with_media(
    soup: BeautifulSoup,
    base_dir: Path | None,
    warnings: list[str] | None = None,
    *,
    assume_hover: bool = True,
    info_messages: list[str] | None = None,
    property_defs: dict[str, CSSPropertyDef] | None = None,
    extra_css_texts: list[str] | None = None,
) -> tuple[list[tuple[str, dict[str, str]]], list[MediaRule]]:
    rules: list[tuple[str, dict[str, str]]] = []
    media_rules: list[MediaRule] = []
    layer_order: dict[str, int] = {}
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
                    r, m = parse_css_with_media(
                        css_path.read_text(encoding="utf-8"),
                        assume_hover=assume_hover,
                        info_messages=info_messages,
                        property_defs=property_defs,
                        layer_order=layer_order,
                    )
                    rules.extend(r)
                    media_rules.extend(m)
                else:
                    msg = f"CSS file not found: {css_path}"
                    if warnings is not None:
                        warnings.append(msg)
                    else:
                        print(f"Warning: {msg}")
        elif tag.name == "style" and tag.string:
            r, m = parse_css_with_media(
                tag.string,
                assume_hover=assume_hover,
                info_messages=info_messages,
                property_defs=property_defs,
                layer_order=layer_order,
            )
            rules.extend(r)
            media_rules.extend(m)
    if extra_css_texts:
        for css_text in extra_css_texts:
            r, m = parse_css_with_media(
                css_text,
                assume_hover=assume_hover,
                info_messages=info_messages,
                property_defs=property_defs,
                layer_order=layer_order,
            )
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
            rank = _cascade_rank(prop in imp, False, layer_idx, spec, index)
            prev = best.get(prop)
            if prev is None or rank >= prev[0]:
                best[prop] = (rank, val)
    return {k: v for k, (_, v) in best.items()}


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
    """Match a compound selector (supporting escapes, :is, :where, :not, :root, :host) -> (ids, classes, tags) or None."""
    node = _as_style_node(tag)
    if not node.tag_name:
        return None

    if part == ":root":
        return (0, 1, 0) if node.tag_name == "html" else None
    if part == ":host":
        return (0, 1, 0) if (node.tag_name == "html" or node.parent_element is None) else None

    if "::" in part:
        return None

    # Split off any :pseudo-class segments (respecting backslash escapes and parens).
    base_chars: list[str] = []
    pseudos: list[str] = []
    i = 0
    n = len(part)
    while i < n:
        ch = part[i]
        if ch == "\\" and i + 1 < n:
            base_chars.append(ch)
            base_chars.append(part[i + 1])
            i += 2
            continue
        if ch == ":":
            j = i + 1
            depth = 0
            while j < n:
                cj = part[j]
                if cj == "\\" and j + 1 < n:
                    j += 2
                    continue
                if cj == "(":
                    depth += 1
                elif cj == ")":
                    depth = max(0, depth - 1)
                elif cj == ":" and depth == 0:
                    break
                j += 1
            pseudos.append(part[i + 1 : j])
            i = j
        else:
            base_chars.append(ch)
            i += 1

    base = "".join(base_chars)
    ids = 0
    classes = 0
    tags = 0

    if base:
        tokens: list[str] = []
        bi = 0
        bn = len(base)
        while bi < bn:
            bc = base[bi]
            if bc == "*":
                tokens.append("*")
                bi += 1
                continue
            prefix = ""
            if bc in ("#", "."):
                prefix = bc
                bi += 1
            start = bi
            while bi < bn:
                c2 = base[bi]
                if c2 == "\\" and bi + 1 < bn:
                    bi += 2
                    # Include hex escape digits.
                    hex_end = bi
                    if re.match(r"[0-9a-fA-F]", base[bi - 1]):
                        while hex_end < bn and hex_end - (bi - 1) < 6 and re.match(r"[0-9a-fA-F]", base[hex_end]):
                            hex_end += 1
                        if hex_end < bn and base[hex_end] in " \t\n\r\f":
                            hex_end += 1
                        bi = hex_end
                    continue
                if c2 in ("#", ".", "*", "[", "]"):
                    break
                bi += 1
            ident = base[start:bi]
            if not ident:
                return None
            tokens.append(prefix + _unescape_css(ident))
        if not tokens:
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
        low_p = pseudo.strip().lower()
        if low_p == "root":
            if node.tag_name != "html":
                return None
            classes += 1
        elif low_p == "host":
            if node.tag_name != "html" and node.parent_element is not None:
                return None
            classes += 1
        elif low_p.startswith("where(") and pseudo.strip().endswith(")"):
            inner = pseudo.strip()[6:-1]
            if not any(_specificity(node, s.strip()) is not None for s in _split_top_level(inner, ",") if s.strip()):
                return None
            # :where() contributes (0, 0, 0) specificity.
        elif low_p.startswith("is(") and pseudo.strip().endswith(")"):
            inner = pseudo.strip()[3:-1]
            arg_sels = [s.strip() for s in _split_top_level(inner, ",") if s.strip()]
            matched_any = False
            max_arg: tuple[int, int, int] = (0, 0, 0)
            for s in arg_sels:
                sub_spec = _specificity(node, s)
                if sub_spec is not None:
                    matched_any = True
                # Per CSS Selectors Level 4 §4.2, :is() takes the max specificity
                # of its entire argument list, not only the matching selector(s).
                arg_spec = _static_selector_specificity(s)
                if arg_spec > max_arg:
                    max_arg = arg_spec
            if not matched_any:
                return None
            ids += max_arg[0]
            classes += max_arg[1]
            tags += max_arg[2]
        elif low_p.startswith("not(") and pseudo.strip().endswith(")"):
            inner = pseudo.strip()[4:-1]
            max_arg: tuple[int, int, int] = (0, 0, 0)
            for s in _split_top_level(inner, ","):
                s = s.strip()
                if not s:
                    continue
                if _specificity(node, s) is not None:
                    return None
                arg_spec = _static_selector_specificity(s)
                if arg_spec > max_arg:
                    max_arg = arg_spec
            ids += max_arg[0]
            classes += max_arg[1]
            tags += max_arg[2]
        else:
            if not _match_structural_pseudo(node, pseudo):
                return None
            classes += 1

    return (ids, classes, tags)


def _static_selector_specificity(selector: str) -> tuple[int, int, int]:
    """Compute CSS Selectors Level 4 specificity of a selector string without matching a node."""
    ids = 0
    cls = 0
    tags = 0
    for _, part in _tokenize_selector_chain(selector):
        i = 0
        n = len(part)
        while i < n:
            ch = part[i]
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "*":
                i += 1
                continue
            if ch == "#":
                ids += 1
                i += 1
                while i < n:
                    if part[i] == "\\" and i + 1 < n:
                        i += 2
                        continue
                    if part[i] in ("#", ".", ":", "[", "]", "*"):
                        break
                    i += 1
                continue
            if ch == ".":
                cls += 1
                i += 1
                while i < n:
                    if part[i] == "\\" and i + 1 < n:
                        i += 2
                        continue
                    if part[i] in ("#", ".", ":", "[", "]", "*"):
                        break
                    i += 1
                continue
            if ch == "[":
                cls += 1
                j = i + 1
                while j < n and part[j] != "]":
                    if part[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    j += 1
                i = j + 1
                continue
            if ch == ":":
                if part[i : i + 2] == "::":
                    tags += 1
                    i += 2
                    while i < n and (part[i].isalnum() or part[i] in ("-", "_")):
                        i += 1
                    continue
                j = i + 1
                depth = 0
                while j < n:
                    if part[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if part[j] == "(":
                        depth += 1
                    elif part[j] == ")":
                        depth = max(0, depth - 1)
                    elif part[j] == ":" and depth == 0:
                        break
                    j += 1
                pseudo = part[i + 1 : j].strip()
                low_p = pseudo.lower()
                if low_p.startswith("where(") and pseudo.endswith(")"):
                    pass
                elif (low_p.startswith("is(") or low_p.startswith("not(")) and pseudo.endswith(")"):
                    open_idx = pseudo.index("(")
                    inner = pseudo[open_idx + 1 : -1]
                    max_sub = (0, 0, 0)
                    for sub_s in _split_top_level(inner, ","):
                        sub_s = sub_s.strip()
                        if sub_s:
                            sp = _static_selector_specificity(sub_s)
                            if sp > max_sub:
                                max_sub = sp
                    ids += max_sub[0]
                    cls += max_sub[1]
                    tags += max_sub[2]
                else:
                    cls += 1
                i = j
                continue
            # Element type selector.
            tags += 1
            while i < n:
                if part[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if part[i] in ("#", ".", ":", "[", "]", "*"):
                    break
                i += 1
    return (ids, cls, tags)


def _tokenize_selector_chain(selector: str) -> list[tuple[str, str]]:
    """Parse selector into [(combinator, compound), ...] respecting escapes and parens."""
    s = selector.strip()
    if not s:
        return []
    tokens: list[tuple[str, str]] = []
    comb = ""
    cur: list[str] = []
    depth = 0
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "\\" and i + 1 < n:
            cur.append(ch)
            cur.append(s[i + 1])
            i += 2
            continue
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


_GROUP_HOVER_RE = re.compile(
    r"^:is\(\s*:where\(\s*([^)]+?)\s*\):hover\s+(.+?)\s*\)$"
)


def _match_group_hover_selector(
    node: StyleNode, selector: str
) -> tuple[tuple[int, int, int], str] | None:
    """Match Tailwind-style ':is(:where(.group):hover .target)' selectors."""
    m = _GROUP_HOVER_RE.match(selector.strip())
    if not m:
        return None
    anc_sel, target_sel = m.group(1).strip(), m.group(2).strip()
    target_spec = _specificity(node, target_sel)
    if target_spec is None:
        return None
    cur = node.parent_element
    while cur is not None:
        if _specificity(cur, anc_sel) is not None:
            return (target_spec[0], target_spec[1] + 1, target_spec[2]), anc_sel
        cur = cur.parent_element
    return None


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
    for index, rule in enumerate(rules):
        selector, decls = rule[0], rule[1]
        spec = _specificity(node, selector)
        if spec is None:
            continue
        layer_idx = getattr(rule, "layer_index", None)
        imp = getattr(rule, "important", frozenset())
        for sub_idx, (prop, val) in enumerate(decls.items()):
            rank = _cascade_rank(prop in imp, False, layer_idx, spec, index)
            entries.append((rank, sub_idx, prop, val))

    if node.inline_style:
        inline_decls, inline_imp = parse_declarations_with_important(node.inline_style)
        order = len(rules)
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
        layer_idx = getattr(rule, "layer_index", None)
        imp = getattr(rule, "important", frozenset())
        stripped = selector.strip()
        gh = _match_group_hover_selector(node, stripped)
        if gh is not None:
            eff_spec, _ = gh
            for sub_idx, (prop, val) in enumerate(decls.items()):
                rank = _cascade_rank(prop in imp, False, layer_idx, eff_spec, index)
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
                        rank = _cascade_rank(prop in imp, False, layer_idx, eff_spec, index)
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
        for sub_idx, (prop, val) in enumerate(mrule.declarations.items()):
            rank = _cascade_rank(prop in mrule.important, False, mrule.layer_index, spec, index)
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
        gh = _match_group_hover_selector(node, stripped)
        if gh is not None:
            eff_spec, _ = gh
            for sub_idx, (prop, val) in enumerate(mrule.declarations.items()):
                rank = _cascade_rank(prop in mrule.important, False, mrule.layer_index, eff_spec, index)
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
                        rank = _cascade_rank(prop in mrule.important, False, mrule.layer_index, eff_spec, index)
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
