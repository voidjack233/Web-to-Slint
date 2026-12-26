from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from bs4 import BeautifulSoup

from .values import _split_top_level, _unescape_css

_IMPORTANT_RE = re.compile(r"\s*!\s*important\s*$", flags=re.IGNORECASE)

class CSSRule(tuple):
    """Tuple-compatible (selector, declarations) rule carrying cascade metadata."""

    layer_index: int | None
    important: frozenset[str]
    source_order: int | None

    def __new__(
        cls,
        selector: str,
        declarations: dict[str, str],
        layer_index: int | None = None,
        important: frozenset[str] = frozenset(),
        source_order: int | None = None,
    ) -> CSSRule:
        inst = super().__new__(cls, (selector, declarations))
        inst.layer_index = layer_index
        inst.important = frozenset(important) if important else frozenset()
        inst.source_order = source_order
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
    source_order: int | None = None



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
    order_counter: list[int],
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
            src_ord = order_counter[0]
            order_counter[0] += 1
            if mcond:
                media_rules.append(
                    MediaRule(mcond, sel, decls, layer_index=l_idx, important=imp, source_order=src_ord)
                )
            else:
                rules.append(
                    CSSRule(sel, decls, layer_index=l_idx, important=imp, source_order=src_ord)
                )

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
                order_counter,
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
                    order_counter,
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
                order_counter,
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
                order_counter,
            )


def parse_css_with_media(
    css_text: str,
    *,
    assume_hover: bool = True,
    info_messages: list[str] | None = None,
    property_defs: dict[str, CSSPropertyDef] | None = None,
    layer_order: dict[str, int] | None = None,
    order_counter: list[int] | None = None,
) -> tuple[list[tuple[str, dict[str, str]]], list[MediaRule]]:
    cleaned = re.sub(r"/\*.*?\*/", "", css_text, flags=re.DOTALL)
    rules: list[tuple[str, dict[str, str]]] = []
    media_rules: list[MediaRule] = []
    layers = layer_order if layer_order is not None else {}
    hover_diag_emitted = [False]
    counter = order_counter if order_counter is not None else [0]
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
        counter,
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
    order_counter = [0]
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
                        order_counter=order_counter,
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
                order_counter=order_counter,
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
                order_counter=order_counter,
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


