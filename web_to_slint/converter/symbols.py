from __future__ import annotations

import re

from ..ir import IRComponent, IRDocument, IRExpr, IRStruct, IRType

_SLINT_KEYWORDS: frozenset[str] = frozenset(
    {
        "in",
        "out",
        "in-out",
        "private",
        "property",
        "callback",
        "function",
        "component",
        "export",
        "import",
        "from",
        "inherits",
        "struct",
        "enum",
        "global",
        "if",
        "else",
        "for",
        "return",
        "let",
        "true",
        "false",
        "root",
        "self",
        "parent",
        "animate",
        "states",
        "transitions",
        "pure",
        "public",
        "protected",
        "changed",
        "init",
        "menu",
        "as",
        "children",
        "debug",
        "easing",
        "length",
        "int",
        "float",
        "string",
        "bool",
        "color",
        "brush",
        "image",
        "angle",
        "duration",
        "percent",
        "physical-length",
        "relative-font-size",
    }
)

_WINDOW_BUILTIN_PROPS: frozenset[str] = frozenset(
    {
        "title",
        "width",
        "height",
        "x",
        "y",
        "z",
        "min-width",
        "min-height",
        "max-width",
        "max-height",
        "preferred-width",
        "preferred-height",
        "background",
        "opacity",
        "visible",
        "icon",
        "no-frame",
        "always-on-top",
        "full-screen",
        "minimized",
        "maximized",
        "default-font-family",
        "default-font-size",
        "default-font-weight",
        "resize-border-width",
        "open-link",
        "cache-rendering-hint",
    }
)

_COMPONENT_BUILTIN_PROPS: frozenset[str] = frozenset(
    {
        "width",
        "height",
        "x",
        "y",
        "z",
        "min-width",
        "min-height",
        "max-width",
        "max-height",
        "preferred-width",
        "preferred-height",
        "opacity",
        "visible",
        "background",
        "border-width",
        "border-color",
        "border-radius",
        "clip",
        "horizontal-stretch",
        "vertical-stretch",
        "row",
        "col",
        "rowspan",
        "colspan",
        "cross-axis-self-alignment",
        "layout-order",
        "cache-rendering-hint",
        "drop-shadow-offset-x",
        "drop-shadow-offset-y",
        "drop-shadow-blur",
        "drop-shadow-color",
    }
)

_SLINT_BUILTIN_TYPES: frozenset[str] = frozenset(
    {
        "app",
        "window",
        "rectangle",
        "text",
        "image",
        "toucharea",
        "focusscope",
        "flickable",
        "path",
        "verticallayout",
        "horizontallayout",
        "gridlayout",
        "flexboxlayout",
        "row",
        "button",
        "lineedit",
        "textedit",
        "combobox",
        "checkbox",
        "slider",
        "spinbox",
        "progressindicator",
        "groupbox",
        "scrollview",
        "popupwindow",
        "timer",
        "palette",
        "colorscheme",
        "scrollbarpolicy",
        "inputtype",
        "math",
        "webbutton",
        "webtextinput",
        "webselect",
        "webprogress",
        "webscrollview",
    }
)


def _norm_ident_key(name: str) -> str:
    return name.replace("_", "-").lower()


def _to_kebab_ident(raw: str, fallback: str = "item") -> str:
    s = raw.strip()
    if not s:
        return fallback
    # Split camelCase / PascalCase / acronyms and separators into lowercase kebab-case.
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1-\2", s)
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1-\2", s)
    s = re.sub(r"[^a-zA-Z0-9]+", "-", s).strip("-").lower()
    if not s:
        return fallback
    if not s[0].isalpha():
        s = f"{fallback}-{s}"
    return s


def _to_pascal_ident(raw: str, fallback: str = "Item") -> str:
    parts = [p for p in re.split(r"[^a-zA-Z0-9]+", raw.strip()) if p]
    if not parts:
        return fallback
    out = "".join(p[:1].upper() + p[1:] for p in parts)
    if not out[0].isalpha():
        out = f"{fallback}{out}"
    return out


class _ComponentScope:
    """Tracks collision-safe Slint identifiers and types for one component."""

    def __init__(self, *, is_window: bool, component_name: str) -> None:
        self.component_name = component_name
        self.is_window = is_window
        builtins = _WINDOW_BUILTIN_PROPS | _COMPONENT_BUILTIN_PROPS if is_window else _COMPONENT_BUILTIN_PROPS
        self._reserved: set[str] = {
            _norm_ident_key(k) for k in (_SLINT_KEYWORDS | builtins)
        }
        self._used: set[str] = set(self._reserved)
        self.member_names: dict[tuple[str, str], str] = {}
        self.member_types: dict[tuple[str, str], IRType] = {}
        self.const_values: dict[str, IRExpr] = {}
        self._loop_stack: list[tuple[str, str, IRType, str | None, str | None, bool]] = []
        self._const_loop_bindings: list[tuple[str, IRExpr, IRType, str | None, int | None]] = []
        self._local_scopes: list[dict[str, tuple[str, IRType]]] = []
        self._local_allocated: list[list[str]] = []
        self.writable_props: set[str] = set()
        self.event_params: dict[str, tuple[str, IRType]] = {}

    def _alloc(self, raw_name: str, collision_prefix: str) -> str:
        base = _to_kebab_ident(raw_name, fallback=collision_prefix)
        if _norm_ident_key(base) in self._reserved:
            base = f"{collision_prefix}-{base}"
        candidate = base
        suffix = 2
        while _norm_ident_key(candidate) in self._used:
            candidate = f"{base}-{suffix}"
            suffix += 1
        self._used.add(_norm_ident_key(candidate))
        return candidate

    def register(
        self,
        scope: str,
        raw_name: str,
        value_type: IRType,
        collision_prefix: str,
        *,
        const_value: IRExpr | None = None,
    ) -> str:
        key = (scope, raw_name)
        if key in self.member_names:
            return self.member_names[key]
        mapped = self._alloc(raw_name, collision_prefix)
        self.member_names[key] = mapped
        self.member_types[key] = value_type
        if scope == "const" and const_value is not None:
            self.const_values[raw_name] = const_value
        return mapped

    def resolve_member(self, scope: str, raw_name: str) -> tuple[str, IRType] | None:
        key = (scope, raw_name)
        if key in self.member_names:
            return self.member_names[key], self.member_types[key]
        return None

    def push_loop(
        self,
        item_raw: str,
        item_type: IRType,
        index_raw: str | None,
        *,
        writable: bool = True,
    ) -> tuple[str, str | None]:
        mapped_item = self._alloc(item_raw, "item")
        mapped_index = self._alloc(index_raw, "idx") if index_raw else None
        self._loop_stack.append(
            (item_raw, mapped_item, item_type, index_raw, mapped_index, writable)
        )
        return mapped_item, mapped_index

    def pop_loop(self) -> None:
        if self._loop_stack:
            _, mapped_item, _, _, mapped_index, _ = self._loop_stack.pop()
            self._used.discard(_norm_ident_key(mapped_item))
            if mapped_index:
                self._used.discard(_norm_ident_key(mapped_index))

    def push_const_loop(
        self,
        item_raw: str,
        item_expr: IRExpr,
        item_type: IRType,
        index_raw: str | None,
        index_val: int | None,
    ) -> None:
        self._const_loop_bindings.append(
            (item_raw, item_expr, item_type, index_raw, index_val)
        )

    def pop_const_loop(self) -> None:
        if self._const_loop_bindings:
            self._const_loop_bindings.pop()

    def resolve_const_loop_item(self, raw_name: str) -> tuple[IRExpr, IRType] | None:
        for item_raw, item_expr, item_type, _, _ in reversed(self._const_loop_bindings):
            if item_raw == raw_name:
                return item_expr, item_type
        return None

    def resolve_const_loop_index(self, raw_name: str) -> int | None:
        for _, _, _, idx_raw, idx_val in reversed(self._const_loop_bindings):
            if idx_raw == raw_name and idx_val is not None:
                return idx_val
        return None

    def resolve_loop_item(self, raw_name: str) -> tuple[str, IRType] | None:
        for item_raw, mapped_item, item_type, _, _, _ in reversed(self._loop_stack):
            if item_raw == raw_name:
                return mapped_item, item_type
        return None

    def is_loop_item_writable(self, raw_name: str) -> bool:
        for item_raw, _, _, _, _, writable in reversed(self._loop_stack):
            if item_raw == raw_name:
                return writable
        return False

    def resolve_loop_index(self, raw_name: str) -> str | None:
        for _, _, _, idx_raw, mapped_idx, _ in reversed(self._loop_stack):
            if idx_raw == raw_name and mapped_idx is not None:
                return mapped_idx
        return None

    def mark_writable_prop(self, raw_name: str) -> None:
        self.writable_props.add(raw_name)

    def is_writable_prop(self, raw_name: str) -> bool:
        return raw_name in self.writable_props

    def push_local_scope(self) -> None:
        self._local_scopes.append({})
        self._local_allocated.append([])

    def pop_local_scope(self) -> None:
        if self._local_scopes:
            self._local_scopes.pop()
        if self._local_allocated:
            for mapped in self._local_allocated.pop():
                norm = _norm_ident_key(mapped)
                if norm not in self._reserved:
                    self._used.discard(norm)

    def declare_local(self, raw_name: str, value_type: IRType) -> str:
        if not self._local_scopes:
            self.push_local_scope()
        mapped = self._alloc(raw_name, "local")
        self._local_allocated[-1].append(mapped)
        self._local_scopes[-1][raw_name] = (mapped, value_type)
        return mapped

    def resolve_local(self, raw_name: str) -> tuple[str, IRType] | None:
        for local_map in reversed(self._local_scopes):
            if raw_name in local_map:
                return local_map[raw_name]
        return None


class _DocSymbols:
    """Document-level registry for struct names, field names, and component names."""

    def __init__(self) -> None:
        self._used_types: set[str] = set(_SLINT_BUILTIN_TYPES)
        self.struct_names: dict[str, str] = {}
        self.struct_defs: dict[str, IRStruct] = {}
        self.struct_fields: dict[str, dict[str, str]] = {}
        self.struct_field_types: dict[str, dict[str, IRType]] = {}
        self.component_names: dict[str, str] = {}
        self.component_defs: dict[str, IRComponent] = {}
        self.component_scopes: dict[str, _ComponentScope] = {}

    def _alloc_type(self, raw_name: str, fallback: str) -> str:
        base = _to_pascal_ident(raw_name, fallback=fallback)
        candidate = base
        suffix = 2
        while candidate.lower() in self._used_types:
            candidate = f"{base}{suffix}"
            suffix += 1
        self._used_types.add(candidate.lower())
        return candidate

    def register_struct(self, ir_struct: IRStruct) -> str:
        if ir_struct.name in self.struct_names:
            return self.struct_names[ir_struct.name]
        slint_name = self._alloc_type(ir_struct.name, "WebStruct")
        self.struct_names[ir_struct.name] = slint_name
        self.struct_defs[ir_struct.name] = ir_struct
        used_fields: set[str] = {_norm_ident_key(k) for k in _SLINT_KEYWORDS}
        field_map: dict[str, str] = {}
        field_types: dict[str, IRType] = {}
        for f in ir_struct.fields:
            base = _to_kebab_ident(f.name, fallback="field")
            if _norm_ident_key(base) in used_fields and base in {
                k for k in _SLINT_KEYWORDS
            }:
                base = f"field-{base}"
            cand = base
            idx = 2
            while _norm_ident_key(cand) in used_fields:
                cand = f"{base}-{idx}"
                idx += 1
            used_fields.add(_norm_ident_key(cand))
            field_map[f.name] = cand
            field_types[f.name] = f.field_type
        self.struct_fields[ir_struct.name] = field_map
        self.struct_field_types[ir_struct.name] = field_types
        return slint_name

    def register_component(self, ir_comp: IRComponent) -> str:
        if ir_comp.name in self.component_names:
            return self.component_names[ir_comp.name]
        slint_name = self._alloc_type(ir_comp.name, "WebComponent")
        self.component_names[ir_comp.name] = slint_name
        self.component_defs[ir_comp.name] = ir_comp
        scope = _ComponentScope(is_window=False, component_name=slint_name)
        for p in ir_comp.props:
            scope.register("prop", p.name, p.value_type, "prop")
            if p.visibility == "in-out":
                scope.mark_writable_prop(p.name)
        for s in ir_comp.state:
            scope.register("state", s.name, s.value_type, "state")
        for d in ir_comp.derived:
            scope.register("derived", d.name, d.value_type, "derived")
        for c in ir_comp.constants:
            scope.register("const", c.name, c.value_type, "const", const_value=c.value)
        for cb in ir_comp.callbacks:
            scope.register("callback", cb.name, IRType.void(), "cb")
        for fn in ir_comp.functions:
            scope.register("function", fn.name, fn.return_type, "fn")
        self.component_scopes[ir_comp.name] = scope
        return slint_name


def register_document_symbols(ir_doc: IRDocument) -> tuple[_DocSymbols, _ComponentScope]:
    symbols = _DocSymbols()
    for ir_struct in ir_doc.structs:
        symbols.register_struct(ir_struct)
    for ir_comp in ir_doc.components:
        symbols.register_component(ir_comp)

    scope = _ComponentScope(is_window=True, component_name="App")
    for prop in ir_doc.props:
        scope.register("prop", prop.name, prop.value_type, "prop")
    for state in ir_doc.state:
        scope.register("state", state.name, state.value_type, "state")
    for derived in ir_doc.derived:
        scope.register("derived", derived.name, derived.value_type, "derived")
    for const in ir_doc.constants:
        scope.register("const", const.name, const.value_type, "const", const_value=const.value)
    for callback in ir_doc.callbacks:
        scope.register("callback", callback.name, IRType.void(), "cb")
    for function in ir_doc.functions:
        scope.register("function", function.name, function.return_type, "fn")
    return symbols, scope
