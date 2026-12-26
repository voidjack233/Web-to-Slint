from __future__ import annotations

import re
from typing import Protocol

from bs4 import Tag

from ..ir import (
    IRBinaryExpr,
    IRComponentInstance,
    IRConditionalNode,
    IRNode,
    IRRepeatNode,
    IRUnaryExpr,
)
from .values import _split_top_level, _unescape_css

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


