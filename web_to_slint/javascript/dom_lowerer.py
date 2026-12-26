from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup

from ..css import (
    IRStyleNode,
    _specificity,
    build_ir_style_node,
    parse_px,
)
from ..ir import (
    IRConstDecl,
    IRDocument,
    IRExpr,
    IRListLiteralExpr,
    IRLiteralExpr,
    IRNode,
    IRSetStateAction,
    IRStateDecl,
    IRStructLiteralExpr,
    IRType,
    IRUnaryExpr,
    IRVarRefExpr,
)
from ..parser import resolve_dynamic_classes_on_ir
from ..registry import Registry
from .action_lowerer import lower_js_stmts
from .expression_lowerer import (
    JSLoweringEnv,
    contains_unsupported,
    is_static_truthy,
    lower_js_expr,
    try_eval_static,
)
from .function_lowerer import FunctionCompiler, reachable_functions
from .module_graph import LoadedModule, ModuleGraph, build_module_graph, function_scopes
from .script_ast import (
    JSArrayLiteral,
    JSArrowFunc,
    JSAssignExpr,
    JSBinaryExpr,
    JSCallExpr,
    JSDestructVarDecl,
    JSExportDecl,
    JSExpr,
    JSExprStmt,
    JSForOfStmt,
    JSFuncDecl,
    JSIdent,
    JSIfStmt,
    JSImportDecl,
    JSLiteral,
    JSMemberExpr,
    JSObjectLiteral,
    JSStmt,
    JSTernaryExpr,
    JSVarDecl,
    SourceSpan,
)
from .struct_types import (
    StructRegistry,
    bind_destructuring_pattern,
    expr_may_yield_float,
    promote_ir_int_literals_to_float,
    promote_ir_struct_field_literals_to_float,
    rewrite_ir_struct_field_to_float,
)
from .type_infer import infer_expr_type, unify_types

_UNSUPPORTED_SELECTOR_RE = re.compile(r"\[[^\]]+\]|[:]{2}|[+~]|:(?:not|has|is|where)\(")
_SUPPORTED_EVENTS = frozenset({"click", "input", "change"})


def _index_dom_nodes(
    style_node: IRStyleNode,
    out: list[IRStyleNode],
    by_id: dict[int, IRStyleNode],
) -> None:
    out.append(style_node)
    by_id[id(style_node.node)] = style_node
    for child in style_node.child_elements:
        if isinstance(child, IRStyleNode):
            _index_dom_nodes(child, out, by_id)


def _is_strict_descendant(candidate: IRStyleNode, ancestor: IRNode) -> bool:
    cur = candidate.parent_element
    while cur is not None:
        if isinstance(cur, IRStyleNode) and cur.node is ancestor:
            return True
        cur = cur.parent_element
    return False


def _node_label(node: IRNode, ordinals: dict[int, int] | None = None) -> str:
    if "id" in node.attributes and node.attributes["id"]:
        return f"id_{node.attributes['id']}"
    if ordinals is not None and id(node) in ordinals:
        return f"{node.tag}_{ordinals[id(node)]}"
    return f"{node.tag}_1"


def _sanitize_state_key(raw: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", raw.strip()).strip("_")
    return cleaned or "v"


def _find_select_initial_value(node: IRNode) -> str:
    first_opt: str | None = None

    def _walk(cur: IRNode) -> str | None:
        nonlocal first_opt
        for child in cur.children:
            if not isinstance(child, IRNode):
                continue
            if child.tag == "option":
                txt = child.text
                if first_opt is None:
                    first_opt = txt
                if "selected" in child.attributes:
                    return txt
            else:
                found = _walk(child)
                if found is not None:
                    return found
        return None

    selected = _walk(node)
    return selected if selected is not None else (first_opt or "")


class _DOMStateBinder:
    """Lazily allocates typed IRStateDecls for DOM properties read or mutated by JS."""

    def __init__(
        self,
        ir_doc: IRDocument,
        env: JSLoweringEnv,
        tag_ordinals: dict[int, int] | None = None,
    ) -> None:
        self.ir_doc = ir_doc
        self.env = env
        self._tag_ordinals = tag_ordinals or {}
        self._text_states: dict[int, str] = {}
        self._value_states: dict[int, str] = {}
        self._select_index_states: dict[int, str] = {}
        self._checked_states: dict[int, str] = {}
        self._disabled_states: dict[int, str] = {}
        self._class_states: dict[tuple[int, str], str] = {}
        self._style_states: dict[tuple[int, str], tuple[str, IRType]] = {}
        self._display_states: dict[int, str] = {}
        self._classname_assignments: dict[int, tuple[IRNode, list[tuple[set[str], IRSetStateAction]]]] = {}
        self._classname_marker_counter = 0
        self._used_names: set[str] = {s.name for s in ir_doc.state} | {
            c.name for c in ir_doc.constants
        }
        self._scratch_idx = 0

    def _alloc(self, base: str, vtype: IRType, initial: IRExpr) -> str:
        name = base
        suffix = 2
        while (
            name in self._used_names
            or name in self.env.state_vars
            or name in self.env.const_vars
        ):
            name = f"{base}_{suffix}"
            suffix += 1
        self._used_names.add(name)
        self.ir_doc.state.append(
            IRStateDecl(
                name=name,
                value_type=vtype,
                initial_value=initial,
                visibility="in-out",
            )
        )
        self.env.state_vars[name] = vtype
        return name

    def _default_scratch_expr(self, vtype: IRType) -> IRExpr:
        if vtype.kind == "int":
            return IRLiteralExpr(0, IRType.int())
        if vtype.kind == "float":
            return IRLiteralExpr(0.0, IRType.float())
        if vtype.kind == "bool":
            return IRLiteralExpr(False, IRType.bool())
        if vtype.kind == "list":
            return IRListLiteralExpr([], vtype.element_type or IRType.unknown())
        if vtype.kind == "struct" and vtype.struct_name and self.env.struct_registry is not None:
            st = self.env.struct_registry.get(vtype.struct_name)
            if st is not None:
                return IRStructLiteralExpr(
                    st.name,
                    {f.name: self._default_scratch_expr(f.field_type) for f in st.fields},
                )
        return IRLiteralExpr("", IRType.string())

    def alloc_scratch(self, hint: str, vtype: IRType, _expr: IRExpr) -> str:
        self._scratch_idx += 1
        default_val = self._default_scratch_expr(vtype)
        name = f"_tmp_{_sanitize_state_key(hint)}_{self._scratch_idx}"
        while name in self._used_names or name in self.env.state_vars:
            self._scratch_idx += 1
            name = f"_tmp_{_sanitize_state_key(hint)}_{self._scratch_idx}"
        self._used_names.add(name)
        self.ir_doc.state.append(
            IRStateDecl(
                name=name,
                value_type=vtype,
                initial_value=default_val,
                visibility="private",
            )
        )
        self.env.state_vars[name] = vtype
        return name

    def ensure_text_state(self, node: IRNode) -> str:
        nid = id(node)
        if nid in self._text_states:
            return self._text_states[nid]
        base = f"{_sanitize_state_key(_node_label(node, self._tag_ordinals))}_text"
        init_txt = node.text
        st = self._alloc(base, IRType.string(), IRLiteralExpr(init_txt, IRType.string()))
        node.dynamic_text = IRVarRefExpr("state", st)
        self._text_states[nid] = st
        return st

    def ensure_value_state(self, node: IRNode) -> str:
        nid = id(node)
        if nid in self._value_states:
            return self._value_states[nid]
        base = f"{_sanitize_state_key(_node_label(node, self._tag_ordinals))}_value"
        init_val = (
            _find_select_initial_value(node)
            if node.tag == "select"
            else node.attributes.get("value", "")
        )
        st = self._alloc(base, IRType.string(), IRLiteralExpr(init_val, IRType.string()))
        node.dynamic_attributes["value"] = IRVarRefExpr("state", st)
        self._value_states[nid] = st
        return st

    def ensure_select_index_state(self, node: IRNode) -> str:
        nid = id(node)
        if nid in self._select_index_states:
            return self._select_index_states[nid]
        base = f"{_sanitize_state_key(_node_label(node, self._tag_ordinals))}_selected_idx"
        st = self._alloc(base, IRType.int(), IRLiteralExpr(0, IRType.int()))
        node.dynamic_attributes["selected_index"] = IRVarRefExpr("state", st)
        self._select_index_states[nid] = st
        return st

    def ensure_checked_state(self, node: IRNode) -> str:
        nid = id(node)
        if nid in self._checked_states:
            return self._checked_states[nid]
        base = f"{_sanitize_state_key(_node_label(node, self._tag_ordinals))}_checked"
        init_chk = "checked" in node.attributes
        st = self._alloc(base, IRType.bool(), IRLiteralExpr(init_chk, IRType.bool()))
        node.dynamic_attributes["checked"] = IRVarRefExpr("state", st)
        self._checked_states[nid] = st
        return st

    def ensure_disabled_state(self, node: IRNode) -> str:
        nid = id(node)
        if nid in self._disabled_states:
            return self._disabled_states[nid]
        base = f"{_sanitize_state_key(_node_label(node, self._tag_ordinals))}_disabled"
        init_dis = "disabled" in node.attributes
        st = self._alloc(base, IRType.bool(), IRLiteralExpr(init_dis, IRType.bool()))
        node.dynamic_attributes["disabled"] = IRVarRefExpr("state", st)
        self._disabled_states[nid] = st
        return st

    def ensure_class_state(self, node: IRNode, cls_name: str) -> str:
        key = (id(node), cls_name)
        if key in self._class_states:
            return self._class_states[key]
        existing_classes = set(node.attributes.get("class", "").split())
        init_on = cls_name in existing_classes
        base = f"{_sanitize_state_key(_node_label(node, self._tag_ordinals))}_cls_{_sanitize_state_key(cls_name)}"
        st = self._alloc(base, IRType.bool(), IRLiteralExpr(init_on, IRType.bool()))
        node.dynamic_classes.append((IRVarRefExpr("state", st), [cls_name]))
        self._class_states[key] = st
        return st

    def record_classname_assignment(
        self, node: IRNode, target_classes: set[str], marker: IRSetStateAction
    ) -> None:
        nid = id(node)
        entry = self._classname_assignments.setdefault(nid, (node, []))
        entry[1].append((target_classes, marker))

    def finalize_classname_assignments(self, all_nodes: list[IRStyleNode]) -> None:
        from ..ir import IRIfAction

        replacements: dict[int, list[IRSetStateAction]] = {}
        for nid, (node, assigns) in self._classname_assignments.items():
            initial = set(node.attributes.get("class", "").split())
            all_sets = [initial, *(t_set for t_set, _ in assigns)]
            union_all: set[str] = set().union(*all_sets)
            inter_all: set[str] = set(all_sets[0]).intersection(*all_sets[1:])
            changing = union_all - inter_all
            for (c_nid, c_name) in list(self._class_states):
                if c_nid == nid:
                    changing.add(c_name)
            flag_map = {
                cls_name: self.ensure_class_state(node, cls_name)
                for cls_name in sorted(changing)
            }
            for target_classes, marker in assigns:
                replacements[id(marker)] = [
                    IRSetStateAction(
                        flag_map[cls_name],
                        IRLiteralExpr(cls_name in target_classes, IRType.bool()),
                    )
                    for cls_name in sorted(flag_map)
                ]

        if not replacements:
            return

        def _expand_actions(act_list: list[Any]) -> list[Any]:
            out: list[Any] = []
            for act in act_list:
                rep = replacements.get(id(act))
                if rep is not None:
                    out.extend(rep)
                elif isinstance(act, IRIfAction):
                    act.then_actions = _expand_actions(act.then_actions)
                    act.else_actions = _expand_actions(act.else_actions)
                    out.append(act)
                else:
                    out.append(act)
            return out

        self.ir_doc.init_actions = _expand_actions(self.ir_doc.init_actions)
        for s_node in all_nodes:
            if s_node.node.events:
                for ev_name in list(s_node.node.events):
                    s_node.node.events[ev_name] = _expand_actions(
                        s_node.node.events[ev_name]
                    )

    def ensure_display_state(self, node: IRNode) -> str:
        nid = id(node)
        if nid in self._display_states:
            return self._display_states[nid]
        init_hidden = node.styles.get("display", "").strip().lower() == "none"
        base = f"{_sanitize_state_key(_node_label(node, self._tag_ordinals))}_hidden"
        st = self._alloc(base, IRType.bool(), IRLiteralExpr(init_hidden, IRType.bool()))
        ref = IRVarRefExpr("state", st)
        if init_hidden:
            node.conditional_styles.append((IRUnaryExpr("!", ref), {"display": "block"}))
        else:
            node.conditional_styles.append((ref, {"display": "none"}))
        self._display_states[nid] = st
        return st

    def ensure_style_state(
        self, node: IRNode, css_prop: str
    ) -> tuple[str, IRType] | None:
        key = (id(node), css_prop)
        if key in self._style_states:
            return self._style_states[key]

        base = f"{_sanitize_state_key(_node_label(node, self._tag_ordinals))}_style_{_sanitize_state_key(css_prop)}"
        if css_prop in ("color", "background", "background-color", "border-color"):
            raw = (
                node.styles.get(css_prop)
                or node.styles.get("background")
                or ("#000000" if css_prop == "color" else "transparent")
            )
            st = self._alloc(base, IRType.color(), IRLiteralExpr(raw, IRType.color()))
            node.dynamic_styles[css_prop] = IRVarRefExpr("state", st)
            res = (st, IRType.color())
        elif css_prop in (
            "width",
            "height",
            "min-width",
            "max-width",
            "min-height",
            "max-height",
            "font-size",
            "border-width",
            "border-radius",
        ):
            raw = node.styles.get(css_prop, "0px")
            px = parse_px(raw)
            fmt = (
                f"{int(px)}px"
                if (px is not None and float(px).is_integer())
                else (f"{px:g}px" if px is not None else "0px")
            )
            st = self._alloc(base, IRType.length(), IRLiteralExpr(fmt, IRType.length()))
            node.dynamic_styles[css_prop] = IRVarRefExpr("state", st)
            res = (st, IRType.length())
        elif css_prop == "opacity":
            raw = node.styles.get("opacity", "1")
            try:
                num = float(raw)
            except ValueError:
                num = 1.0
            st = self._alloc(base, IRType.float(), IRLiteralExpr(num, IRType.float()))
            node.dynamic_styles["opacity"] = IRVarRefExpr("state", st)
            res = (st, IRType.float())
        elif css_prop == "visibility":
            init_vis = (
                node.styles.get("visibility", "visible").strip().lower() != "hidden"
            )
            st = self._alloc(base, IRType.bool(), IRLiteralExpr(init_vis, IRType.bool()))
            node.dynamic_styles["visible"] = IRVarRefExpr("state", st)
            res = (st, IRType.bool())
        else:
            return None

        self._style_states[key] = res
        return res


def _match_dom_call(
    expr: JSExpr,
    all_style_nodes: list[IRStyleNode],
    env: JSLoweringEnv,
    node_to_style: dict[int, IRStyleNode] | None = None,
) -> tuple[str, IRNode | list[IRNode]] | None:
    """Resolve document or element-scoped getElementById/querySelector/querySelectorAll."""
    # Support ternary DOM query: `table ? table.querySelector("tbody") : null`
    if isinstance(expr, JSTernaryExpr):
        t_ok, t_val = try_eval_static(expr.test, env)
        if t_ok:
            branch = expr.consequent if is_static_truthy(t_val) else expr.alternate
            if isinstance(branch, JSLiteral) and branch.kind in ("null", "undefined"):
                return ("failed", [])
            if isinstance(branch, JSArrayLiteral) and not branch.elements:
                return ("list", [])
            return _match_dom_call(branch, all_style_nodes, env, node_to_style)

    if not (
        isinstance(expr, JSCallExpr)
        and isinstance(expr.callee, JSMemberExpr)
        and not expr.callee.computed
    ):
        return None

    method = expr.callee.prop
    if method not in ("getElementById", "querySelector", "querySelectorAll"):
        return None

    recv = expr.callee.obj
    scope_node: IRNode | None = None
    is_document = isinstance(recv, JSIdent) and recv.name == "document"
    if not is_document:
        if method == "getElementById":
            return None
        if isinstance(recv, JSIdent) and recv.name in env.dom_refs:
            scope_node = env.dom_refs[recv.name]
        else:
            nested = _match_dom_call(recv, all_style_nodes, env, node_to_style)
            if nested is not None and nested[0] == "node" and isinstance(nested[1], IRNode):
                scope_node = nested[1]
            else:
                return None

    if len(expr.args) != 1 or not (
        isinstance(expr.args[0], JSLiteral) and expr.args[0].kind == "string"
    ):
        env.diag(
            "warning",
            f"{'document' if is_document else 'element'}.{method}() requires a static string selector literal",
            expr.span,
        )
        return ("failed", [])

    sel = str(expr.args[0].value).strip()
    if method == "getElementById":
        matches = [s.node for s in all_style_nodes if s.element_id == sel]
        if not matches:
            env.diag(
                "warning",
                f"document.getElementById('{sel}') matched no element",
                expr.span,
            )
            return ("failed", [])
        if len(matches) > 1:
            env.diag(
                "warning",
                f"duplicate id '{sel}' matched {len(matches)} elements; using first match",
                expr.span,
            )
        return ("node", matches[0])

    # querySelector / querySelectorAll
    if _UNSUPPORTED_SELECTOR_RE.search(sel):
        env.diag(
            "warning",
            f"unsupported selector syntax '{sel}' in {method}()",
            expr.span,
        )
        return ("failed", [])

    candidates = (
        [s for s in all_style_nodes if _is_strict_descendant(s, scope_node)]
        if scope_node is not None
        else all_style_nodes
    )
    matches = []
    sel_parts = [part.strip() for part in sel.split(",") if part.strip()]
    for s_node in candidates:
        if any(_specificity(s_node, part) is not None for part in sel_parts):
            matches.append(s_node.node)

    if not matches:
        env.diag(
            "warning",
            f"{'document' if is_document else '<' + scope_node.tag + '>'}.{method}('{sel}') matched no element",  # type: ignore[union-attr]
            expr.span,
        )
        return ("failed", [])
    if method == "querySelector":
        if len(matches) > 1:
            env.diag(
                "info",
                f"{'document' if is_document else '<' + scope_node.tag + '>'}.querySelector('{sel}') matched {len(matches)} elements; using first match",  # type: ignore[union-attr]
                expr.span,
            )
        return ("node", matches[0])
    return ("list", matches)


def _attach_listener(
    dom_node: IRNode,
    event_name: str,
    handler_expr: JSExpr,
    env: JSLoweringEnv,
    span: SourceSpan,
) -> None:
    if event_name not in _SUPPORTED_EVENTS:
        env.diag(
            "warning",
            f"unsupported event listener '{event_name}' on <{dom_node.tag}>",
            span,
            tag=dom_node.tag,
        )
        return

    # Auto-wire two-way value/checked binding on editable inputs so `e.target.value` and
    # `inputEl.value` stay synchronized with Slint controls.
    if event_name in ("input", "change"):
        tag = dom_node.tag.lower()
        if tag in ("input", "textarea", "select"):
            itype = (dom_node.attributes.get("type") or "text").lower()
            if itype == "checkbox" and env.ensure_dom_checked_state is not None:
                env.ensure_dom_checked_state(dom_node)
            elif env.ensure_dom_value_state is not None:
                env.ensure_dom_value_state(dom_node)

    fn: JSFuncDecl | JSArrowFunc | None = None
    if isinstance(handler_expr, JSArrowFunc):
        fn = handler_expr
    elif isinstance(handler_expr, JSIdent) and handler_expr.name in env.functions:
        fn = env.functions[handler_expr.name]
    else:
        env.diag(
            "warning",
            f"event listener for '{event_name}' must be a function or arrow function",
            span,
            tag=dom_node.tag,
        )
        return

    ev_param = fn.params[0] if fn.params else None
    fn_stmts = fn.body if isinstance(fn.body, list) else [JSExprStmt(fn.body, fn.span)]

    prev_param = env.active_event_param
    prev_target = env.active_event_target_node
    env.active_event_param = ev_param
    env.active_event_target_node = dom_node
    try:
        actions = lower_js_stmts(fn_stmts, env)
    finally:
        env.active_event_param = prev_param
        env.active_event_target_node = prev_target

    if actions:
        dom_node.events.setdefault(event_name, []).extend(actions)


def _process_top_level_stmt(
    stmt: JSStmt,
    current_mod: LoadedModule,
    graph: ModuleGraph,
    base_dir: Path | None,
    all_style_nodes: list[IRStyleNode],
    node_to_style: dict[int, IRStyleNode],
    ir_doc: IRDocument,
    binder: _DOMStateBinder,
    env: JSLoweringEnv,
    all_stmts: list[JSStmt] | None = None,
) -> None:
    if isinstance(stmt, JSImportDecl):
        from .module_graph import resolve_import_path

        dep_key = resolve_import_path(current_mod, stmt.source, base_dir)
        if dep_key is None or dep_key not in graph.modules:
            return
        dep_mod = graph.modules[dep_key]
        for dep_stmt in dep_mod.program.body:
            inner_decl = (
                dep_stmt.declaration
                if isinstance(dep_stmt, JSExportDecl)
                else dep_stmt
            )
            if isinstance(inner_decl, JSFuncDecl):
                env.functions.setdefault(inner_decl.name, inner_decl)
            elif (
                isinstance(inner_decl, JSVarDecl)
                and inner_decl.kind == "const"
                and inner_decl.init is not None
            ):
                if (
                    inner_decl.name not in env.const_vars
                    and inner_decl.name not in env.state_vars
                    and inner_decl.name not in env.static_values
                ):
                    _process_var_decl(
                        inner_decl, all_style_nodes, node_to_style, ir_doc, binder, env
                    )
        if stmt.default_local is not None and dep_mod.default_export is not None:
            dexp = dep_mod.default_export
            if isinstance(dexp, JSFuncDecl):
                env.functions[stmt.default_local] = dexp
            elif isinstance(dexp, JSVarDecl) and dexp.init is not None:
                _process_var_decl(
                    JSVarDecl(dexp.kind, stmt.default_local, dexp.init, stmt.span),
                    all_style_nodes,
                    node_to_style,
                    ir_doc,
                    binder,
                    env,
                )
        for orig, local in stmt.specifiers:
            if orig in dep_mod.exported_funcs:
                env.functions[local] = dep_mod.exported_funcs[orig]
            elif orig in dep_mod.exported_vars:
                vdecl = dep_mod.exported_vars[orig]
                _process_var_decl(
                    JSVarDecl(vdecl.kind, local, vdecl.init, stmt.span),
                    all_style_nodes,
                    node_to_style,
                    ir_doc,
                    binder,
                    env,
                )
            else:
                env.diag(
                    "warning",
                    f"module '{stmt.source}' does not export '{orig}'",
                    stmt.span,
                )
        return

    if isinstance(stmt, JSExportDecl):
        if stmt.declaration is not None and not isinstance(stmt.declaration, (JSExpr,)):
            _process_top_level_stmt(
                stmt.declaration,
                current_mod,
                graph,
                base_dir,
                all_style_nodes,
                node_to_style,
                ir_doc,
                binder,
                env,
            )
        return

    if isinstance(stmt, JSFuncDecl):
        env.functions[stmt.name] = stmt
        return

    if isinstance(stmt, JSVarDecl):
        _process_var_decl(stmt, all_style_nodes, node_to_style, ir_doc, binder, env, all_stmts=all_stmts)
        return

    if isinstance(stmt, JSDestructVarDecl):
        st_ok, st_val = try_eval_static(stmt.init, env)
        use_static = st_ok and isinstance(st_val, (dict, list)) and not (
            isinstance(stmt.init, JSIdent)
            and (stmt.init.name in env.state_vars or stmt.init.name in env.const_vars)
        )
        if use_static:
            src_ir: IRExpr = IRLiteralExpr(None, IRType.unknown())
            src_t = IRType.unknown()
        else:
            src_ir, src_t = lower_js_expr(stmt.init, env)
            if contains_unsupported(src_ir):
                return
        bindings, ok = bind_destructuring_pattern(
            stmt.pattern,
            src_ir,
            src_t,
            env.struct_registry,
            env.diag,
            stmt.span,
            static_source=st_val,
            has_static=use_static,
            eval_default_fn=lambda de: (
                (lambda r: (
                    r[0],
                    r[1],
                    IRLiteralExpr(r[1], IRType.string()) if r[0] and isinstance(r[1], str) else (
                        IRLiteralExpr(r[1], IRType.bool()) if r[0] and isinstance(r[1], bool) else (
                            IRLiteralExpr(r[1], IRType.int()) if r[0] and isinstance(r[1], int) else (
                                IRLiteralExpr(r[1], IRType.float()) if r[0] and isinstance(r[1], float) else None
                            )
                        )
                    ),
                    IRType.string() if r[0] and isinstance(r[1], str) else (
                        IRType.bool() if r[0] and isinstance(r[1], bool) else (
                            IRType.int() if r[0] and isinstance(r[1], int) else (
                                IRType.float() if r[0] and isinstance(r[1], float) else IRType.unknown()
                            )
                        )
                    ),
                ))(try_eval_static(de, env))
            ),
        )
        if not ok:
            return
        for b_nm, b_ir, b_t, b_sv, b_is_st in bindings:
            env.dom_refs.pop(b_nm, None)
            env.dom_list_refs.pop(b_nm, None)
            env.functions.pop(b_nm, None)
            if b_is_st:
                env.static_values[b_nm] = b_sv
                if b_t.kind != "unknown":
                    if stmt.kind == "const":
                        ir_doc.constants.append(IRConstDecl(b_nm, b_t, b_ir))
                        env.const_vars[b_nm] = b_t
                    else:
                        ir_doc.state.append(IRStateDecl(b_nm, b_t, b_ir, visibility="in-out"))
                        env.state_vars[b_nm] = b_t
            else:
                if stmt.kind == "const":
                    ir_doc.constants.append(IRConstDecl(b_nm, b_t, b_ir))
                    env.const_vars[b_nm] = b_t
                else:
                    ir_doc.state.append(IRStateDecl(b_nm, b_t, b_ir, visibility="in-out"))
                    env.state_vars[b_nm] = b_t
        return

    if isinstance(stmt, JSIfStmt):
        # Top-level DOM presence guard (e.g. `if (rangeSelect) { ... }`) or static test.
        st_ok, st_val = try_eval_static(stmt.test, env)
        if st_ok:
            branch = stmt.consequent if is_static_truthy(st_val) else stmt.alternate
            for inner in branch:
                _process_top_level_stmt(
                    inner,
                    current_mod,
                    graph,
                    base_dir,
                    all_style_nodes,
                    node_to_style,
                    ir_doc,
                    binder,
                    env,
                )
            return
        ir_doc.init_actions.extend(lower_js_stmts([stmt], env))
        return

    if isinstance(stmt, JSExprStmt):
        expr = stmt.expr
        # document.addEventListener("DOMContentLoaded", fn) / el.addEventListener(...)
        if (
            isinstance(expr, JSCallExpr)
            and isinstance(expr.callee, JSMemberExpr)
            and not expr.callee.computed
            and expr.callee.prop == "addEventListener"
            and len(expr.args) >= 2
            and isinstance(expr.args[0], JSLiteral)
            and expr.args[0].kind == "string"
        ):
            ev_name = str(expr.args[0].value)
            obj = expr.callee.obj
            if (
                isinstance(obj, JSIdent)
                and obj.name in ("document", "window")
                and ev_name == "DOMContentLoaded"
            ):
                cb = expr.args[1]
                if isinstance(cb, JSArrowFunc):
                    cb_stmts = (
                        cb.body
                        if isinstance(cb.body, list)
                        else [JSExprStmt(cb.body, cb.span)]
                    )
                elif isinstance(cb, JSIdent) and cb.name in env.functions:
                    fn_obj = env.functions[cb.name]
                    cb_stmts = fn_obj.body if isinstance(fn_obj.body, list) else []
                else:
                    cb_stmts = []
                for inner in cb_stmts:
                    if isinstance(inner, JSFuncDecl):
                        env.functions[inner.name] = inner
                    elif isinstance(inner, JSExportDecl) and isinstance(
                        inner.declaration, JSFuncDecl
                    ):
                        env.functions[inner.declaration.name] = inner.declaration
                for inner in cb_stmts:
                    if isinstance(inner, JSFuncDecl):
                        continue
                    _process_top_level_stmt(
                        inner,
                        current_mod,
                        graph,
                        base_dir,
                        all_style_nodes,
                        node_to_style,
                        ir_doc,
                        binder,
                        env,
                        all_stmts=cb_stmts,
                    )
                env.diag(
                    "info",
                    "unwrapped DOMContentLoaded listener into initialization actions",
                    expr.span,
                )
                return

            inline_dom = _match_dom_call(obj, all_style_nodes, env, node_to_style)
            if inline_dom is not None:
                if inline_dom[0] == "node" and isinstance(inline_dom[1], IRNode):
                    _attach_listener(inline_dom[1], ev_name, expr.args[1], env, expr.span)
                return

            if isinstance(obj, JSIdent) and obj.name in env.dom_refs:
                _attach_listener(
                    env.dom_refs[obj.name], ev_name, expr.args[1], env, expr.span
                )
                return

            env.diag(
                "warning",
                f"unresolved event listener target for '{ev_name}'",
                expr.span,
            )
            return

        # nodes.forEach((el, idx) => { ... })
        if (
            isinstance(expr, JSCallExpr)
            and isinstance(expr.callee, JSMemberExpr)
            and not expr.callee.computed
            and expr.callee.prop == "forEach"
            and len(expr.args) >= 1
            and isinstance(expr.args[0], JSArrowFunc)
        ):
            target_nodes: list[IRNode] | None = None
            if (
                isinstance(expr.callee.obj, JSIdent)
                and expr.callee.obj.name in env.dom_list_refs
            ):
                target_nodes = env.dom_list_refs[expr.callee.obj.name]
            else:
                inline_list = _match_dom_call(
                    expr.callee.obj, all_style_nodes, env, node_to_style
                )
                if inline_list is not None and inline_list[0] == "list":
                    target_nodes = inline_list[1]  # type: ignore[assignment]
            if target_nodes is not None:
                cb = expr.args[0]
                item_var = cb.params[0] if len(cb.params) >= 1 else None
                idx_var = cb.params[1] if len(cb.params) >= 2 else None
                cb_stmts = (
                    cb.body
                    if isinstance(cb.body, list)
                    else [JSExprStmt(cb.body, cb.span)]
                )
                if item_var:
                    prev_ref = env.dom_refs.get(item_var)
                    prev_idx_s = env.static_values.get(idx_var) if idx_var else None
                    prev_idx_l = env.local_exprs.get(idx_var) if idx_var else None
                    for i, dom_node in enumerate(target_nodes):
                        env.dom_refs[item_var] = dom_node
                        if idx_var:
                            env.static_values[idx_var] = i
                            env.local_exprs[idx_var] = (
                                IRLiteralExpr(i, IRType.int()),
                                IRType.int(),
                            )
                        for inner in cb_stmts:
                            _process_top_level_stmt(
                                inner,
                                current_mod,
                                graph,
                                base_dir,
                                all_style_nodes,
                                node_to_style,
                                ir_doc,
                                binder,
                                env,
                            )
                    if prev_ref is not None:
                        env.dom_refs[item_var] = prev_ref
                    else:
                        env.dom_refs.pop(item_var, None)
                    if idx_var:
                        if prev_idx_s is not None:
                            env.static_values[idx_var] = prev_idx_s
                        else:
                            env.static_values.pop(idx_var, None)
                        if prev_idx_l is not None:
                            env.local_exprs[idx_var] = prev_idx_l
                        else:
                            env.local_exprs.pop(idx_var, None)
                return

        ir_doc.init_actions.extend(lower_js_stmts([stmt], env))
        return

    if isinstance(stmt, JSForOfStmt):
        if isinstance(stmt.iterable, JSIdent) and stmt.iterable.name in env.dom_list_refs:
            target_nodes = env.dom_list_refs[stmt.iterable.name]
            clean_var = re.sub(r"^(?:const|let|var)\s+", "", stmt.var_name).strip()
            prev_ref = env.dom_refs.get(clean_var)
            for dom_node in target_nodes:
                env.dom_refs[clean_var] = dom_node
                for inner in stmt.body:
                    _process_top_level_stmt(
                        inner,
                        current_mod,
                        graph,
                        base_dir,
                        all_style_nodes,
                        node_to_style,
                        ir_doc,
                        binder,
                        env,
                        all_stmts=cb_stmts,
                    )
            if prev_ref is not None:
                env.dom_refs[clean_var] = prev_ref
            else:
                env.dom_refs.pop(clean_var, None)
            return
        env.diag(
            "warning",
            "for..of is only supported over static querySelectorAll() results",
            stmt.span,
        )
        return

    ir_doc.init_actions.extend(lower_js_stmts([stmt], env))


def _infer_empty_array_element_type(
    var_name: str,
    stmts: list[JSStmt],
    env: JSLoweringEnv,
) -> IRType | None:
    """Scan statements for push/unshift/splice/assignment into `var_name` to infer element type."""
    elem_t: IRType | None = None
    reg = env.struct_registry
    seen_struct_keys: set[str] | None = None
    struct_field_types: dict[str, IRType] = {}

    def _observe_expr(e: JSExpr) -> None:
        nonlocal elem_t, seen_struct_keys
        if isinstance(e, JSObjectLiteral) and reg is not None:
            row_types: dict[str, IRType] = {}
            for k, v in e.entries:
                if k is None:
                    return
                vt = infer_expr_type(v, env.var_types())
                if vt.kind == "unknown":
                    return
                row_types[k] = vt
            if not row_types:
                return
            cur_keys = set(row_types.keys())
            if seen_struct_keys is None:
                seen_struct_keys = cur_keys
                struct_field_types.update(row_types)
                s_nm = reg.register_inferred(f"{var_name}Item", row_types)
                cand_t = IRType.struct_ref(s_nm)
            elif cur_keys == seen_struct_keys:
                for k, vt in row_types.items():
                    struct_field_types[k] = unify_types(struct_field_types[k], vt)
                    if struct_field_types[k].kind == "unknown":
                        elem_t = IRType.unknown()
                        return
                return
            else:
                elem_t = IRType.unknown()
                return
        else:
            cand_t = infer_expr_type(e, env.var_types())
            if cand_t.kind == "unknown":
                return
        if elem_t is None:
            elem_t = cand_t
        else:
            elem_t = unify_types(elem_t, cand_t)

    def _walk_expr(e: JSExpr | None) -> None:
        if e is None:
            return
        if isinstance(e, JSCallExpr):
            if (
                isinstance(e.callee, JSMemberExpr)
                and not e.callee.computed
                and isinstance(e.callee.obj, JSIdent)
                and e.callee.obj.name == var_name
            ):
                if e.callee.prop in ("push", "unshift"):
                    for a in e.args:
                        _observe_expr(a)
                elif e.callee.prop == "splice" and len(e.args) >= 3:
                    for a in e.args[2:]:
                        _observe_expr(a)
            _walk_expr(e.callee)
            for a in e.args:
                _walk_expr(a)
        elif isinstance(e, JSArrowFunc):
            if isinstance(e.body, list):
                _walk_stmts(e.body)
            else:
                _walk_expr(e.body)
        elif isinstance(e, JSAssignExpr):
            if (
                isinstance(e.left, JSIdent)
                and e.left.name == var_name
                and isinstance(e.right, JSArrayLiteral)
                and e.right.elements
            ):
                for el in e.right.elements:
                    _observe_expr(el)
            _walk_expr(e.right)
        elif isinstance(e, JSObjectLiteral):
            for _, v in e.entries:
                _walk_expr(v)
        elif isinstance(e, JSArrayLiteral):
            for el in e.elements:
                _walk_expr(el)
        elif isinstance(e, JSTernaryExpr):
            _walk_expr(e.test)
            _walk_expr(e.consequent)
            _walk_expr(e.alternate)
        elif isinstance(e, JSMemberExpr):
            _walk_expr(e.obj)
            _walk_expr(e.index_expr)

    def _walk_stmts(s_list: list[JSStmt]) -> None:
        for s in s_list:
            if isinstance(s, JSExprStmt):
                _walk_expr(s.expr)
            elif isinstance(s, JSVarDecl):
                _walk_expr(s.init)
            elif isinstance(s, JSDestructVarDecl):
                _walk_expr(s.init)
            elif isinstance(s, JSIfStmt):
                _walk_expr(s.test)
                _walk_stmts(s.consequent)
                _walk_stmts(s.alternate)
            elif isinstance(s, JSFuncDecl):
                _walk_stmts(s.body)
            elif isinstance(s, JSForOfStmt):
                _walk_expr(s.iterable)
                _walk_stmts(s.body)

    _walk_stmts(stmts)
    if elem_t is not None and elem_t.kind != "unknown":
        return elem_t
    return None


def _prescan_float_promotions(
    all_stmts: list[JSStmt],
) -> tuple[set[str], dict[str, set[str]]]:
    """Identify `let` numeric variables, list elements, and struct fields updated with floats or `/`."""
    float_vars: set[str] = set()
    float_fields: dict[str, set[str]] = {}

    def _collect_stmts(stmts: list[JSStmt]) -> None:
        for st in stmts:
            if isinstance(st, JSVarDecl) and st.init is not None:
                if isinstance(st.init, JSArrowFunc):
                    b = st.init.body if isinstance(st.init.body, list) else [JSExprStmt(st.init.body, st.init.span)]
                    _collect_stmts(b)
                elif expr_may_yield_float(st.init, float_vars):
                    float_vars.add(st.name)
            elif isinstance(st, JSFuncDecl):
                _collect_stmts(st.body)
            elif isinstance(st, JSExportDecl) and isinstance(st.declaration, JSFuncDecl):
                _collect_stmts(st.declaration.body)
            elif isinstance(st, JSIfStmt):
                _collect_stmts(st.consequent)
                _collect_stmts(st.alternate)
            elif isinstance(st, JSForOfStmt):
                _collect_stmts(st.body)
            elif isinstance(st, JSExprStmt):
                e = st.expr
                if isinstance(e, JSAssignExpr):
                    is_div = e.op == "/=" or expr_may_yield_float(e.right, float_vars)
                    if is_div:
                        if isinstance(e.left, JSIdent):
                            float_vars.add(e.left.name)
                        elif isinstance(e.left, JSMemberExpr):
                            if e.left.computed and isinstance(e.left.obj, JSIdent):
                                float_vars.add(e.left.obj.name)
                            elif not e.left.computed:
                                root = e.left.obj
                                while isinstance(root, JSMemberExpr):
                                    root = root.obj
                                if isinstance(root, JSIdent):
                                    float_fields.setdefault(root.name, set()).add(e.left.prop)
                elif isinstance(e, JSCallExpr):
                    if isinstance(e.callee, JSMemberExpr) and not e.callee.computed:
                        if e.callee.prop in ("push", "unshift", "splice") and isinstance(e.callee.obj, JSIdent):
                            items = e.args[2:] if e.callee.prop == "splice" else e.args
                            for it in items:
                                if expr_may_yield_float(it, float_vars):
                                    float_vars.add(e.callee.obj.name)
                                elif isinstance(it, JSObjectLiteral):
                                    for k, v in it.entries:
                                        if k is not None and expr_may_yield_float(v, float_vars):
                                            float_fields.setdefault(e.callee.obj.name, set()).add(k)
                    for a in e.args:
                        if isinstance(a, JSArrowFunc):
                            b = a.body if isinstance(a.body, list) else [JSExprStmt(a.body, a.span)]
                            _collect_stmts(b)

    _collect_stmts(all_stmts)
    return float_vars, float_fields


def _process_var_decl(
    stmt: JSVarDecl,
    all_style_nodes: list[IRStyleNode],
    node_to_style: dict[int, IRStyleNode],
    ir_doc: IRDocument,
    binder: _DOMStateBinder,
    env: JSLoweringEnv,
    all_stmts: list[JSStmt] | None = None,
) -> None:
    if stmt.init is None:
        env.diag(
            "warning",
            f"uninitialized variable '{stmt.name}' has no inferred Slint type",
            stmt.span,
        )
        return

    # Static DOM queries (including ternary guards and element-scoped queries)
    dom_match = _match_dom_call(stmt.init, all_style_nodes, env, node_to_style)
    if dom_match is not None:
        kind, payload = dom_match
        env.dom_refs.pop(stmt.name, None)
        env.dom_list_refs.pop(stmt.name, None)
        env.functions.pop(stmt.name, None)
        if kind == "node" and isinstance(payload, IRNode):
            env.dom_refs[stmt.name] = payload
        elif kind == "list" and isinstance(payload, list):
            env.dom_list_refs[stmt.name] = payload
        else:
            env.static_values[stmt.name] = None
        return

    # DOM element / collection aliases
    if isinstance(stmt.init, JSIdent) and stmt.init.name in env.dom_refs:
        target_node = env.dom_refs[stmt.init.name]
        env.dom_list_refs.pop(stmt.name, None)
        env.functions.pop(stmt.name, None)
        env.dom_refs[stmt.name] = target_node
        return
    if isinstance(stmt.init, JSIdent) and stmt.init.name in env.dom_list_refs:
        target_list = env.dom_list_refs[stmt.init.name]
        env.dom_refs.pop(stmt.name, None)
        env.functions.pop(stmt.name, None)
        env.dom_list_refs[stmt.name] = target_list
        return

    # Arrow function assigned to variable: const inc = () => { ... }
    if isinstance(stmt.init, JSArrowFunc):
        env.dom_refs.pop(stmt.name, None)
        env.dom_list_refs.pop(stmt.name, None)
        env.functions[stmt.name] = stmt.init
        return

    # Clear shadowed DOM/function bindings before storing non-DOM values.
    env.dom_refs.pop(stmt.name, None)
    env.dom_list_refs.pop(stmt.name, None)
    env.functions.pop(stmt.name, None)

    # Static object / array literal dictionaries (e.g., const NAV_META = {...}; const RANGE_DATA = {...};)
    # Mutable (let/var) or non-static literals fall through to typed IR structs/lists.
    if isinstance(stmt.init, (JSObjectLiteral, JSArrayLiteral)):
        if stmt.kind == "const":
            st_ok, st_val = try_eval_static(stmt.init, env)
            if st_ok:
                env.static_values[stmt.name] = st_val
                return
        if (
            stmt.kind != "const"
            and isinstance(stmt.init, JSArrayLiteral)
            and not stmt.init.elements
            and all_stmts
        ):
            inferred_el = _infer_empty_array_element_type(stmt.name, all_stmts, env)
            if inferred_el is not None:
                list_t = IRType.list_of(inferred_el)
                ir_doc.state.append(
                    IRStateDecl(
                        name=stmt.name,
                        value_type=list_t,
                        initial_value=IRListLiteralExpr([], inferred_el),
                        visibility="in-out",
                    )
                )
                env.state_vars[stmt.name] = list_t
                return
        val_ir, val_t = lower_js_expr(stmt.init, env, struct_hint=stmt.name)
        if contains_unsupported(val_ir) or val_t.kind == "unknown":
            env.unsupported_locals.add(stmt.name)
            return
        if stmt.kind == "const":
            ir_doc.constants.append(IRConstDecl(name=stmt.name, value_type=val_t, value=val_ir))
            env.const_vars[stmt.name] = val_t
        else:
            if all_stmts:
                fv, ff = _prescan_float_promotions(all_stmts)
                if val_t.kind == "list" and val_t.element_type is not None:
                    if val_t.element_type.kind == "int" and stmt.name in fv:
                        val_t = IRType.list_of(IRType.float())
                        val_ir = promote_ir_int_literals_to_float(val_ir)
                    elif (
                        val_t.element_type.kind == "struct"
                        and val_t.element_type.struct_name
                        and stmt.name in ff
                        and env.struct_registry is not None
                    ):
                        def _js_struct_shared(sn: str) -> bool:
                            for sd in ir_doc.state:
                                et = sd.value_type.element_type if sd.value_type.kind == "list" else sd.value_type
                                if et is not None and et.kind == "struct" and et.struct_name == sn:
                                    return True
                            for cd in ir_doc.constants:
                                et = cd.value_type.element_type if cd.value_type.kind == "list" else cd.value_type
                                if et is not None and et.kind == "struct" and et.struct_name == sn:
                                    return True
                            return False
                        cur_sn = val_t.element_type.struct_name
                        for fk in ff[stmt.name]:
                            if _js_struct_shared(cur_sn):
                                forked = env.struct_registry.fork_with_promoted_field(cur_sn, fk, f"{stmt.name}Item")
                                if forked is not None:
                                    val_ir = rewrite_ir_struct_field_to_float(val_ir, cur_sn, forked, fk)
                                    val_t = IRType.list_of(IRType.struct_ref(forked))
                                    cur_sn = forked
                            elif env.struct_registry.promote_field_to_float(cur_sn, fk):
                                val_ir = promote_ir_struct_field_literals_to_float(val_ir, cur_sn, fk)
                elif (
                    val_t.kind == "struct"
                    and val_t.struct_name
                    and stmt.name in ff
                    and env.struct_registry is not None
                ):
                    cur_sn = val_t.struct_name
                    shared_names = {
                        (d.value_type.element_type.struct_name if d.value_type.kind == "list" and d.value_type.element_type else d.value_type.struct_name)
                        for d in (*ir_doc.state, *ir_doc.constants)
                    }
                    for fk in ff[stmt.name]:
                        if cur_sn in shared_names:
                            forked = env.struct_registry.fork_with_promoted_field(cur_sn, fk, f"{stmt.name}Item")
                            if forked is not None:
                                val_ir = rewrite_ir_struct_field_to_float(val_ir, cur_sn, forked, fk)
                                val_t = IRType.struct_ref(forked)
                                cur_sn = forked
                        elif env.struct_registry.promote_field_to_float(cur_sn, fk):
                            val_ir = promote_ir_struct_field_literals_to_float(val_ir, cur_sn, fk)
            ir_doc.state.append(
                IRStateDecl(
                    name=stmt.name,
                    value_type=val_t,
                    initial_value=val_ir,
                    visibility="in-out",
                )
            )
            env.state_vars[stmt.name] = val_t
        return

    # Normal scalar variable -> IRConstDecl (for const) or IRStateDecl (for let/var)
    inferred_t = infer_expr_type(stmt.init, env.var_types())
    if inferred_t.kind == "unknown":
        st_ok, st_val = try_eval_static(stmt.init, env)
        if st_ok and st_val is not None:
            env.static_values[stmt.name] = st_val
            if isinstance(st_val, bool):
                inferred_t = IRType.bool()
            elif isinstance(st_val, int):
                inferred_t = IRType.int()
            elif isinstance(st_val, float):
                inferred_t = IRType.float()
            elif isinstance(st_val, str):
                inferred_t = IRType.string()
            else:
                return
        else:
            env.diag(
                "warning",
                f"could not infer Slint type for variable '{stmt.name}'",
                stmt.span,
            )
            env.unsupported_locals.add(stmt.name)
            return

    if isinstance(stmt.init, JSLiteral):
        init_ir, _ = lower_js_expr(stmt.init, env)
        if stmt.kind == "const":
            ir_doc.constants.append(
                IRConstDecl(name=stmt.name, value_type=inferred_t, value=init_ir)
            )
            env.const_vars[stmt.name] = inferred_t
        else:
            if inferred_t.kind == "int" and all_stmts:
                fv, _ = _prescan_float_promotions(all_stmts)
                if stmt.name in fv:
                    inferred_t = IRType.float()
                    init_ir = promote_ir_int_literals_to_float(init_ir)
            ir_doc.state.append(
                IRStateDecl(
                    name=stmt.name,
                    value_type=inferred_t,
                    initial_value=init_ir,
                    visibility="in-out",
                )
            )
            env.state_vars[stmt.name] = inferred_t
        return

    val_ir, val_t = lower_js_expr(stmt.init, env)
    if contains_unsupported(val_ir):
        env.unsupported_locals.add(stmt.name)
        return
    if val_t.kind != "unknown":
        inferred_t = val_t

    if stmt.kind == "const":
        ir_doc.constants.append(
            IRConstDecl(name=stmt.name, value_type=inferred_t, value=val_ir)
        )
        env.const_vars[stmt.name] = inferred_t
    else:
        default_init: IRExpr
        if inferred_t.kind == "int":
            default_init = IRLiteralExpr(0, IRType.int())
        elif inferred_t.kind == "float":
            default_init = IRLiteralExpr(0.0, IRType.float())
        elif inferred_t.kind == "bool":
            default_init = IRLiteralExpr(False, IRType.bool())
        else:
            default_init = IRLiteralExpr("", IRType.string())
        ir_doc.state.append(
            IRStateDecl(
                name=stmt.name,
                value_type=inferred_t,
                initial_value=default_init,
                visibility="in-out",
            )
        )
        env.state_vars[stmt.name] = inferred_t
        ir_doc.init_actions.append(IRSetStateAction(stmt.name, val_ir))


def _prescan_text_mutations(
    graph: ModuleGraph,
    base_dir: Path | None,
    all_style_nodes: list[IRStyleNode],
    node_to_style: dict[int, IRStyleNode],
) -> set[int]:
    """Resolve DOM identities whose `.textContent` is mutated through aliases or helpers."""
    from .module_graph import resolve_import_path

    mutated: set[int] = set()
    scan_env = JSLoweringEnv()

    def _resolve_node(expr: JSExpr) -> IRNode | None:
        if isinstance(expr, JSIdent):
            return scan_env.dom_refs.get(expr.name)
        if (
            isinstance(expr, JSMemberExpr)
            and not expr.computed
            and expr.prop in ("target", "currentTarget")
            and isinstance(expr.obj, JSIdent)
            and scan_env.active_event_param is not None
            and expr.obj.name == scan_env.active_event_param
        ):
            return scan_env.active_event_target_node
        matched = _match_dom_call(expr, all_style_nodes, scan_env, node_to_style)
        if matched is not None and matched[0] == "node" and isinstance(matched[1], IRNode):
            return matched[1]
        return None

    def _resolve_list(expr: JSExpr) -> list[IRNode] | None:
        if isinstance(expr, JSIdent):
            return scan_env.dom_list_refs.get(expr.name)
        matched = _match_dom_call(expr, all_style_nodes, scan_env, node_to_style)
        if matched is not None and matched[0] == "list" and isinstance(matched[1], list):
            return matched[1]
        return None

    def _fn_stmts(fn: JSFuncDecl | JSArrowFunc) -> list[JSStmt]:
        return fn.body if isinstance(fn.body, list) else [JSExprStmt(fn.body, fn.span)]

    def _scan_var_decl(name: str, init: JSExpr | None) -> None:
        if isinstance(init, JSArrowFunc):
            scan_env.dom_refs.pop(name, None)
            scan_env.dom_list_refs.pop(name, None)
            scan_env.functions[name] = init
            return
        resolved_node = _resolve_node(init) if init is not None else None
        resolved_list = (
            _resolve_list(init) if init is not None and resolved_node is None else None
        )
        scan_env.dom_refs.pop(name, None)
        scan_env.dom_list_refs.pop(name, None)
        scan_env.functions.pop(name, None)
        if resolved_node is not None:
            scan_env.dom_refs[name] = resolved_node
        elif resolved_list is not None:
            scan_env.dom_list_refs[name] = resolved_list

    def _scan_call_with_bindings(
        fn: JSFuncDecl | JSArrowFunc,
        current_mod: LoadedModule,
        *,
        param_nodes: dict[str, IRNode] | None = None,
        param_lists: dict[str, list[IRNode]] | None = None,
        event_target: IRNode | None = None,
        is_event_listener: bool = False,
        call_name: str | None = None,
    ) -> None:
        saved_dom = dict(scan_env.dom_refs)
        saved_lists = dict(scan_env.dom_list_refs)
        saved_funcs = dict(scan_env.functions)
        saved_ev_param = scan_env.active_event_param
        saved_ev_target = scan_env.active_event_target_node
        if call_name is not None:
            scan_env.call_stack.add(call_name)
        try:
            for p_name in fn.params:
                scan_env.dom_refs.pop(p_name, None)
                scan_env.dom_list_refs.pop(p_name, None)
                scan_env.functions.pop(p_name, None)
            if param_nodes:
                scan_env.dom_refs.update(param_nodes)
            if param_lists:
                scan_env.dom_list_refs.update(param_lists)
            if is_event_listener:
                scan_env.active_event_param = fn.params[0] if fn.params else None
                scan_env.active_event_target_node = event_target
            _scan_block(_fn_stmts(fn), current_mod, isolate_scope=False)
        finally:
            if call_name is not None:
                scan_env.call_stack.discard(call_name)
            scan_env.dom_refs = saved_dom
            scan_env.dom_list_refs = saved_lists
            scan_env.functions = saved_funcs
            scan_env.active_event_param = saved_ev_param
            scan_env.active_event_target_node = saved_ev_target

    def _scan_block(
        stmts: list[JSStmt], current_mod: LoadedModule, *, isolate_scope: bool = False
    ) -> None:
        saved_dom = dict(scan_env.dom_refs) if isolate_scope else None
        saved_lists = dict(scan_env.dom_list_refs) if isolate_scope else None
        saved_funcs = dict(scan_env.functions) if isolate_scope else None
        try:
            # Hoist function declarations so forward calls resolve within the block.
            for s in stmts:
                if isinstance(s, JSFuncDecl):
                    scan_env.functions[s.name] = s
                elif isinstance(s, JSExportDecl) and isinstance(
                    s.declaration, JSFuncDecl
                ):
                    scan_env.functions[s.declaration.name] = s.declaration

            for s in stmts:
                if isinstance(s, JSImportDecl):
                    dep_key = resolve_import_path(current_mod, s.source, base_dir)
                    if dep_key is None or dep_key not in graph.modules:
                        continue
                    dep_mod = graph.modules[dep_key]
                    for dep_stmt in dep_mod.program.body:
                        inner_decl = (
                            dep_stmt.declaration
                            if isinstance(dep_stmt, JSExportDecl)
                            else dep_stmt
                        )
                        if isinstance(inner_decl, JSFuncDecl):
                            scan_env.functions.setdefault(inner_decl.name, inner_decl)
                        elif (
                            isinstance(inner_decl, JSVarDecl)
                            and inner_decl.kind == "const"
                            and inner_decl.init is not None
                            and inner_decl.name not in scan_env.dom_refs
                            and inner_decl.name not in scan_env.dom_list_refs
                            and inner_decl.name not in scan_env.functions
                        ):
                            _scan_var_decl(inner_decl.name, inner_decl.init)
                    if s.default_local is not None and dep_mod.default_export is not None:
                        dexp = dep_mod.default_export
                        if isinstance(dexp, JSFuncDecl):
                            scan_env.functions[s.default_local] = dexp
                        elif isinstance(dexp, JSVarDecl):
                            _scan_var_decl(s.default_local, dexp.init)
                    for orig, local in s.specifiers:
                        if orig in dep_mod.exported_funcs:
                            scan_env.functions[local] = dep_mod.exported_funcs[orig]
                        elif orig in dep_mod.exported_vars:
                            _scan_var_decl(local, dep_mod.exported_vars[orig].init)
                elif isinstance(s, JSExportDecl):
                    if s.declaration is not None and not isinstance(
                        s.declaration, JSExpr
                    ):
                        _scan_block([s.declaration], current_mod, isolate_scope=False)
                elif isinstance(s, JSFuncDecl):
                    # Scanned when invoked or attached as a listener.
                    continue
                elif isinstance(s, JSVarDecl):
                    _scan_var_decl(s.name, s.init)
                elif isinstance(s, JSIfStmt):
                    _scan_block(s.consequent, current_mod, isolate_scope=True)
                    _scan_block(s.alternate, current_mod, isolate_scope=True)
                elif isinstance(s, JSForOfStmt):
                    target_nodes = _resolve_list(s.iterable)
                    if target_nodes is not None:
                        clean_var = re.sub(
                            r"^(?:const|let|var)\s+", "", s.var_name
                        ).strip()
                        for node in target_nodes:
                            saved_d = dict(scan_env.dom_refs)
                            saved_l = dict(scan_env.dom_list_refs)
                            saved_f = dict(scan_env.functions)
                            try:
                                scan_env.dom_list_refs.pop(clean_var, None)
                                scan_env.functions.pop(clean_var, None)
                                scan_env.dom_refs[clean_var] = node
                                _scan_block(s.body, current_mod, isolate_scope=False)
                            finally:
                                scan_env.dom_refs = saved_d
                                scan_env.dom_list_refs = saved_l
                                scan_env.functions = saved_f
                elif isinstance(s, JSExprStmt):
                    e = s.expr
                    if isinstance(e, JSAssignExpr):
                        if (
                            isinstance(e.left, JSMemberExpr)
                            and not e.left.computed
                            and e.left.prop == "textContent"
                        ):
                            target = _resolve_node(e.left.obj)
                            if target is not None:
                                mutated.add(id(target))
                        elif isinstance(e.left, JSIdent) and e.op == "=":
                            _scan_var_decl(e.left.name, e.right)
                    elif isinstance(e, JSCallExpr):
                        callee = e.callee
                        # addEventListener
                        if (
                            isinstance(callee, JSMemberExpr)
                            and not callee.computed
                            and callee.prop == "addEventListener"
                            and len(e.args) >= 2
                            and isinstance(e.args[0], JSLiteral)
                            and e.args[0].kind == "string"
                        ):
                            ev_name = str(e.args[0].value)
                            cb_arg = e.args[1]
                            cb_fn: JSFuncDecl | JSArrowFunc | None = None
                            if isinstance(cb_arg, JSArrowFunc):
                                cb_fn = cb_arg
                            elif (
                                isinstance(cb_arg, JSIdent)
                                and cb_arg.name in scan_env.functions
                            ):
                                cb_fn = scan_env.functions[cb_arg.name]
                            if (
                                isinstance(callee.obj, JSIdent)
                                and callee.obj.name in ("document", "window")
                                and ev_name == "DOMContentLoaded"
                            ):
                                if cb_fn is not None:
                                    _scan_block(
                                        _fn_stmts(cb_fn),
                                        current_mod,
                                        isolate_scope=False,
                                    )
                                continue
                            if cb_fn is not None:
                                target_node = _resolve_node(callee.obj)
                                _scan_call_with_bindings(
                                    cb_fn,
                                    current_mod,
                                    event_target=target_node,
                                    is_event_listener=True,
                                )
                            continue

                        # collection.forEach(cb)
                        if (
                            isinstance(callee, JSMemberExpr)
                            and not callee.computed
                            and callee.prop == "forEach"
                            and len(e.args) >= 1
                        ):
                            nodes = _resolve_list(callee.obj)
                            cb_arg = e.args[0]
                            cb_fn = None
                            if isinstance(cb_arg, JSArrowFunc):
                                cb_fn = cb_arg
                            elif (
                                isinstance(cb_arg, JSIdent)
                                and cb_arg.name in scan_env.functions
                            ):
                                cb_fn = scan_env.functions[cb_arg.name]
                            if nodes is not None and cb_fn is not None:
                                item_param = (
                                    cb_fn.params[0] if cb_fn.params else None
                                )
                                for node in nodes:
                                    _scan_call_with_bindings(
                                        cb_fn,
                                        current_mod,
                                        param_nodes=(
                                            {item_param: node} if item_param else None
                                        ),
                                    )
                                continue

                        # Direct helper call: resolve args in caller scope before binding params.
                        if (
                            isinstance(callee, JSIdent)
                            and callee.name in scan_env.functions
                            and callee.name not in scan_env.call_stack
                        ):
                            fn = scan_env.functions[callee.name]
                            p_nodes: dict[str, IRNode] = {}
                            p_lists: dict[str, list[IRNode]] = {}
                            for p_name, arg_expr in zip(fn.params, e.args):
                                node_arg = _resolve_node(arg_expr)
                                if node_arg is not None:
                                    p_nodes[p_name] = node_arg
                                else:
                                    list_arg = _resolve_list(arg_expr)
                                    if list_arg is not None:
                                        p_lists[p_name] = list_arg
                            _scan_call_with_bindings(
                                fn,
                                current_mod,
                                param_nodes=p_nodes,
                                param_lists=p_lists,
                                call_name=callee.name,
                            )
                            continue

                        # Any other call with arrow function callbacks
                        for arg in e.args:
                            if isinstance(arg, JSArrowFunc):
                                _scan_call_with_bindings(arg, current_mod)
        finally:
            if isolate_scope:
                scan_env.dom_refs = saved_dom  # type: ignore[assignment]
                scan_env.dom_list_refs = saved_lists  # type: ignore[assignment]
                scan_env.functions = saved_funcs  # type: ignore[assignment]

    for entry_mod in graph.entry_scripts:
        _scan_block(entry_mod.program.body, entry_mod, isolate_scope=False)
    return mutated


def lower_javascript_into_ir(
    ir_doc: IRDocument,
    html: str,
    *,
    base_dir: Path | None = None,
    registry: Registry | None = None,
) -> IRDocument:
    """Parse and lower vanilla JavaScript in HTML/local ES modules into reactive IR."""
    graph = build_module_graph(html, base_dir=base_dir)
    ir_doc.diagnostics.extend(graph.diagnostics)
    if not graph.entry_scripts:
        return ir_doc

    style_root = build_ir_style_node(ir_doc.root)
    all_style_nodes: list[IRStyleNode] = []
    node_to_style: dict[int, IRStyleNode] = {}
    _index_dom_nodes(style_root, all_style_nodes, node_to_style)
    tag_counts: dict[str, int] = {}
    tag_ordinals: dict[int, int] = {}
    for s_node in all_style_nodes:
        t = s_node.node.tag
        tag_counts[t] = tag_counts.get(t, 0) + 1
        tag_ordinals[id(s_node.node)] = tag_counts[t]

    env = JSLoweringEnv(
        diagnostics=ir_doc.diagnostics,
        struct_registry=StructRegistry(),
    )
    assert env.struct_registry is not None
    compiler = FunctionCompiler(function_scopes(graph, base_dir), env.struct_registry)
    env.pure_functions = compiler
    env.legacy_inline_functions = True
    # Seed seen_diagnostics with any diagnostics already present from module loading.
    for d in ir_doc.diagnostics:
        env.seen_diagnostics.add((d.level, d.source, d.line, d.column, d.message))
    env.mutated_text_nodes = _prescan_text_mutations(
        graph, base_dir, all_style_nodes, node_to_style
    )

    binder = _DOMStateBinder(ir_doc, env, tag_ordinals=tag_ordinals)
    env.ensure_dom_text_state = binder.ensure_text_state
    env.ensure_dom_value_state = binder.ensure_value_state
    env.ensure_dom_checked_state = binder.ensure_checked_state
    env.ensure_dom_disabled_state = binder.ensure_disabled_state
    env.ensure_dom_class_state = binder.ensure_class_state
    env.ensure_dom_style_state = binder.ensure_style_state
    env.ensure_dom_display_state = binder.ensure_display_state
    env.ensure_select_index_state = binder.ensure_select_index_state
    env.record_classname_assignment = binder.record_classname_assignment
    env.alloc_scratch_state = binder.alloc_scratch

    def _resolve_inline(expr: JSExpr) -> IRNode | None:
        m = _match_dom_call(expr, all_style_nodes, env, node_to_style)
        if m is not None and m[0] == "node" and isinstance(m[1], IRNode):
            return m[1]
        return None

    def _resolve_inline_list(expr: JSExpr) -> list[IRNode] | None:
        m = _match_dom_call(expr, all_style_nodes, env, node_to_style)
        if m is not None and m[0] == "list" and isinstance(m[1], list):
            return m[1]
        return None

    env.resolve_inline_dom = _resolve_inline
    env.resolve_inline_dom_list = _resolve_inline_list

    for st in ir_doc.state:
        env.state_vars[st.name] = st.value_type
    for c in ir_doc.constants:
        env.const_vars[c.name] = c.value_type

    all_entry_stmts: list[JSStmt] = []
    for entry_mod in graph.entry_scripts:
        all_entry_stmts.extend(entry_mod.program.body)
    for entry_mod in graph.entry_scripts:
        env.module_id = entry_mod.key
        for stmt in entry_mod.program.body:
            if isinstance(stmt, JSFuncDecl):
                env.functions[stmt.name] = stmt
            elif isinstance(stmt, JSExportDecl) and isinstance(
                stmt.declaration, JSFuncDecl
            ):
                env.functions[stmt.declaration.name] = stmt.declaration
        for stmt in entry_mod.program.body:
            if isinstance(stmt, JSFuncDecl):
                continue
            _process_top_level_stmt(
                stmt,
                entry_mod,
                graph,
                base_dir,
                all_style_nodes,
                node_to_style,
                ir_doc,
                binder,
                env,
                all_stmts=all_entry_stmts,
            )

    ir_doc.functions.extend(reachable_functions(compiler.declarations, ir_doc))
    # Register any materialized structured types created during JS lowering.
    if env.struct_registry is not None:
        existing_struct_names = {s.name for s in ir_doc.structs}
        for s_def in env.struct_registry.all_structs():
            if s_def.name not in existing_struct_names:
                ir_doc.structs.append(s_def)
                existing_struct_names.add(s_def.name)

    # Finalize deferred className assignments once all class changes on each node are known.
    binder.finalize_classname_assignments(all_style_nodes)

    # Re-resolve CSS cascade & specificity for any nodes with JS-driven classList/className changes.
    has_dynamic_classes = any(s.node.dynamic_classes for s in all_style_nodes)
    if has_dynamic_classes:
        soup = BeautifulSoup(html, "html.parser")
        resolve_dynamic_classes_on_ir(
            ir_doc, soup=soup, base_dir=base_dir, registry=registry
        )
    return ir_doc
