from __future__ import annotations

from ..ir import (
    Diagnostic,
    IRAction,
    IRCallbackDecl,
    IRCallbackHandler,
    IRChild,
    IRComponentInstance,
    IRConditionalNode,
    IRConstDecl,
    IRDerivedDecl,
    IRDocument,
    IRExpr,
    IRFieldAccessExpr,
    IRIndexExpr,
    IRNode,
    IRPropDecl,
    IRRepeatNode,
    IRStateDecl,
    IRType,
    IRVarRefExpr,
)
from .actions import format_action_body, lower_actions
from .ast import (
    SlintComment,
    SlintHandler,
    SlintNode,
    SlintProperty,
    SlintPropertyDecl,
    SlintSlot,
    _wrap_preserving_hoisted,
)
from .context import ConverterProtocol, _ConvertContext
from .expressions import (
    ir_type_to_slint,
    lower_assign_target,
    lower_expr,
    lower_expr_as_string,
)
from .styles import _is_two_way_bindable, collect_css_props
from .symbols import _ComponentScope, _DocSymbols, _to_kebab_ident


def apply_condition_to_items(
    items: list[SlintNode | SlintComment | SlintSlot],
    cond_str: str,
    parent_layout: str,
) -> list[SlintNode | SlintComment | SlintSlot]:
    out: list[SlintNode | SlintComment | SlintSlot] = []
    for item in items:
        if not isinstance(item, SlintNode):
            out.append(item)
            continue
        if item.for_loop is not None:
            wrapper_el = (
                parent_layout
                if parent_layout in ("VerticalLayout", "HorizontalLayout", "FlexboxLayout")
                else "VerticalLayout"
            )
            out.append(
                SlintNode(
                    element=wrapper_el,
                    condition=cond_str,
                    children=[item],
                )
            )
        elif item.condition:
            item.condition = f"({cond_str}) && ({item.condition})"
            out.append(item)
        else:
            item.condition = cond_str
            out.append(item)
    return out


def convert_conditional_node(
    converter: ConverterProtocol,
    child: IRConditionalNode,
    ctx: _ConvertContext,
    parent_layout: str = "VerticalLayout",
) -> list[SlintNode | SlintComment | SlintSlot]:
    cond_s, _ = lower_expr(child.condition, ctx)
    out: list[SlintNode | SlintComment | SlintSlot] = []
    then_nodes: list[SlintNode | SlintComment | SlintSlot] = []
    for sub in child.then_children:
        then_nodes.extend(
            converter._convert_child(sub, ctx, parent_layout=parent_layout)
        )
    out.extend(apply_condition_to_items(then_nodes, cond_s, parent_layout))
    if child.else_children:
        else_nodes: list[SlintNode | SlintComment | SlintSlot] = []
        for sub in child.else_children:
            else_nodes.extend(
                converter._convert_child(sub, ctx, parent_layout=parent_layout)
            )
        out.extend(
            apply_condition_to_items(else_nodes, f"!({cond_s})", parent_layout)
        )
    return out


def _is_writable_collection_expr(
    expr: IRExpr, scope: _ComponentScope | None
) -> bool:
    if isinstance(expr, IRVarRefExpr):
        if expr.scope == "state":
            return True
        if expr.scope == "loop_item":
            return scope is not None and scope.is_loop_item_writable(expr.name)
        return False
    if isinstance(expr, (IRFieldAccessExpr, IRIndexExpr)):
        return _is_writable_collection_expr(expr.target, scope)
    return False


def convert_repeat_node(
    converter: ConverterProtocol,
    child: IRRepeatNode,
    ctx: _ConvertContext,
    parent_layout: str = "VerticalLayout",
    parent_spacing: str | None = None,
    parent_spacing_prop: str | None = None,
) -> list[SlintNode | SlintComment | SlintSlot]:
    iter_s, iter_t = lower_expr(child.iterable, ctx)
    item_t = (
        iter_t.element_type
        if iter_t.kind == "list" and iter_t.element_type is not None
        else IRType.unknown()
    )
    if child.key_expr is not None:
        ctx.diagnostics.append(
            Diagnostic(
                level="info",
                message="repeater key expression is informational only; Slint repeaters use positional identity",
            )
        )
    if ctx.scope is not None:
        mapped_item, mapped_idx = ctx.scope.push_loop(
            child.item_name,
            item_t,
            child.index_name,
            writable=_is_writable_collection_expr(child.iterable, ctx.scope),
        )
    else:
        mapped_item = _to_kebab_ident(child.item_name, "item")
        mapped_idx = (
            _to_kebab_ident(child.index_name, "idx") if child.index_name else None
        )
    filter_cond_s: str | None = None
    try:
        if child.filter_condition is not None:
            filter_cond_s, _ = lower_expr(child.filter_condition, ctx)
        rendered = converter._convert_child(
            child.template, ctx, parent_layout=parent_layout
        )
    finally:
        if ctx.scope is not None:
            ctx.scope.pop_loop()
    if filter_cond_s is not None:
        ctx.diagnostics.append(
            Diagnostic(
                level="info",
                message=(
                    "filtered repeater uses conditional visibility inside positional "
                    "Slint repeater; loop indices reflect the source model"
                ),
            )
        )
        wrapper_el = (
            "HorizontalLayout" if parent_layout == "HorizontalLayout" else "VerticalLayout"
        )
        if parent_spacing:
            pad_prop = parent_spacing_prop or (
                "padding-right" if wrapper_el == "HorizontalLayout" else "padding-bottom"
            )
            inner_cond = SlintNode(
                element=wrapper_el,
                condition=filter_cond_s,
                properties=[SlintProperty(pad_prop, parent_spacing, "raw")],
                children=rendered,
            )
            return [
                SlintNode(
                    element=wrapper_el,
                    for_loop=(mapped_item, mapped_idx, iter_s),
                    children=[inner_cond],
                )
            ]
        cond_items = apply_condition_to_items(rendered, filter_cond_s, wrapper_el)
        return [
            SlintNode(
                element=wrapper_el,
                for_loop=(mapped_item, mapped_idx, iter_s),
                children=cond_items,
            )
        ]
    if (
        len(rendered) == 1
        and isinstance(rendered[0], SlintNode)
        and rendered[0].for_loop is None
        and rendered[0].condition is None
    ):
        rendered[0].for_loop = (mapped_item, mapped_idx, iter_s)
        rendered[0].inline = False
        return rendered
    wrapper_el = (
        parent_layout
        if parent_layout in ("VerticalLayout", "HorizontalLayout", "FlexboxLayout")
        else "VerticalLayout"
    )
    return [
        SlintNode(
            element=wrapper_el,
            for_loop=(mapped_item, mapped_idx, iter_s),
            children=rendered,
        )
    ]


def convert_component_instance(
    converter: ConverterProtocol,
    child: IRComponentInstance,
    ctx: _ConvertContext,
    parent_layout: str = "VerticalLayout",
) -> list[SlintNode | SlintComment | SlintSlot]:
    symbols = ctx.symbols
    if not symbols or child.component_name not in symbols.component_names:
        ctx.diagnostics.append(
            Diagnostic(
                level="warning",
                message=f"unknown component '{child.component_name}'",
            )
        )
        return [SlintComment(f"Unknown component: {child.component_name}")]
    slint_name = symbols.component_names[child.component_name]
    target_scope = symbols.component_scopes[child.component_name]
    props: list[SlintProperty] = []
    if child.styles:
        props.extend(
            collect_css_props(
                converter.registry,
                child.styles,
                "paint",
                ctx=ctx,
                tag_name=child.component_name,
            )
        )
    for prop_raw, expr in child.prop_bindings.items():
        resolved = target_scope.resolve_member("prop", prop_raw)
        if resolved is None:
            ctx.diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=(
                        f"unknown property '{prop_raw}' on component "
                        f"'{child.component_name}'"
                    ),
                )
            )
            continue
        mapped_p, p_type = resolved
        if p_type.kind == "string":
            val_s = lower_expr_as_string(expr, ctx)
        else:
            val_s, _ = lower_expr(expr, ctx)
        props.append(SlintProperty(mapped_p, val_s, "raw"))
    handlers: list[SlintHandler] = []
    comp_def = symbols.component_defs.get(child.component_name)
    cb_decls_map: dict[str, IRCallbackDecl] = (
        {cb.name: cb for cb in comp_def.callbacks} if comp_def is not None else {}
    )
    for ev_raw, handler_spec in child.event_handlers.items():
        resolved_cb = target_scope.resolve_member("callback", ev_raw)
        if resolved_cb is None:
            ctx.diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=(
                        f"unknown callback '{ev_raw}' on component "
                        f"'{child.component_name}'"
                    ),
                )
            )
            continue
        cb_name = resolved_cb[0]
        if isinstance(handler_spec, IRCallbackHandler):
            cb_decl = cb_decls_map.get(ev_raw)
            param_types = cb_decl.param_types if cb_decl is not None else []
            ev_params: dict[str, tuple[str, IRType]] = {}
            slint_params: list[str] = []
            for idx, raw_p in enumerate(handler_spec.params):
                p_ident = _to_kebab_ident(raw_p, f"arg-{idx}")
                if p_ident in slint_params:
                    p_ident = f"{p_ident}-{idx}"
                p_type = param_types[idx] if idx < len(param_types) else IRType.unknown()
                ev_params[raw_p] = (p_ident, p_type)
                slint_params.append(p_ident)
            stmts = lower_actions(handler_spec.actions, ctx, event_params=ev_params)
            if stmts:
                sig_name = (
                    f"{cb_name}({', '.join(slint_params)})"
                    if slint_params
                    else cb_name
                )
                handlers.append(
                    SlintHandler(name=sig_name, body=format_action_body(stmts))
                )
        else:
            stmts = lower_actions(handler_spec, ctx)
            if stmts:
                handlers.append(
                    SlintHandler(name=cb_name, body=format_action_body(stmts))
                )
    slot_children: list[SlintNode | SlintComment | SlintSlot] = []
    for sub in child.children:
        slot_children.extend(
            converter._convert_child(sub, ctx, parent_layout=parent_layout)
        )
    return [
        SlintNode(
            element=slint_name,
            properties=props,
            handlers=handlers,
            children=slot_children,
        )
    ]


def attach_generic_events(
    node: IRNode,
    nodes: list[SlintNode | SlintComment],
    ctx: _ConvertContext,
) -> list[SlintNode | SlintComment]:
    if not node.events or not nodes or not isinstance(nodes[0], SlintNode):
        return nodes
    target = nodes[0]
    el = target.element
    # Guard WebButton click handlers when a dynamic `disabled` attribute is present.
    disabled_guard: str | None = None
    if el == "WebButton" and "disabled" in node.dynamic_attributes:
        dis_s, _ = lower_expr(node.dynamic_attributes["disabled"], ctx, top_level=False)
        disabled_guard = f"!{dis_s}"
    for ev_name, actions in node.events.items():
        ev_low = ev_name.strip().lower()
        if ev_low == "click":
            stmts = lower_actions(actions, ctx)
            if not stmts:
                continue
            if disabled_guard is not None:
                stmts = [
                    "\n".join(
                        [
                            f"if ({disabled_guard}) {{",
                            *[f"    {s}" for s in stmts],
                            "}",
                        ]
                    )
                ]
            body = format_action_body(stmts)
            if el in ("Button", "WebButton", "TouchArea"):
                target.handlers = [
                    h for h in target.handlers if h.name != "clicked"
                ]
                target.handlers.append(SlintHandler(name="clicked", body=body))
            elif el == "Rectangle":
                existing_ta = next(
                    (
                        c
                        for c in target.children
                        if isinstance(c, SlintNode) and c.element == "TouchArea"
                    ),
                    None,
                )
                if node.role == "link" and existing_ta is not None:
                    existing_ta.handlers = [
                        h for h in existing_ta.handlers if h.name != "clicked"
                    ]
                    existing_ta.handlers.append(SlintHandler(name="clicked", body=body))
                else:
                    ta = SlintNode(
                        element="TouchArea",
                        properties=[SlintProperty("mouse-cursor", "pointer", "raw")],
                        handlers=[SlintHandler(name="clicked", body=body)],
                    )
                    target.children.append(ta)
            else:
                wrapper = SlintNode(
                    element="TouchArea",
                    properties=[SlintProperty("mouse-cursor", "pointer", "raw")],
                    handlers=[SlintHandler(name="clicked", body=body)],
                )
                nodes[0] = _wrap_preserving_hoisted(wrapper, target)
                target = nodes[0]
                el = target.element
        elif ev_low in ("input", "change"):
            one_way_val = node.dynamic_attributes.get("value_one_way")
            one_way_chk = node.dynamic_attributes.get("checked_one_way")
            if el in ("LineEdit", "TextEdit"):
                stmts = lower_actions(
                    actions, ctx, event_params={"value": ("text", IRType.string())}
                )
                if one_way_val is not None:
                    snap_s = lower_expr_as_string(one_way_val, ctx)
                    stmts.append(f"self.text = {snap_s};")
                if stmts:
                    target.handlers.append(
                        SlintHandler(
                            name="edited(text)", body=format_action_body(stmts)
                        )
                    )
            elif el == "WebTextInput":
                if one_way_val is not None:
                    stmts = lower_actions(
                        actions, ctx, event_params={"value": ("text", IRType.string())}
                    )
                    snap_s = lower_expr_as_string(one_way_val, ctx)
                    stmts.append(f"self.text = {snap_s};")
                    if stmts:
                        target.handlers.append(
                            SlintHandler(
                                name="edited(text)", body=format_action_body(stmts)
                            )
                        )
                elif node.attributes.get("data-w2s-react") == "1":
                    stmts = lower_actions(
                        actions, ctx, event_params={"value": ("text", IRType.string())}
                    )
                    if stmts:
                        target.handlers.append(
                            SlintHandler(
                                name="edited(text)", body=format_action_body(stmts)
                            )
                        )
                else:
                    stmts = lower_actions(
                        actions,
                        ctx,
                        event_params={"value": ("self.text", IRType.string())},
                    )
                    if stmts:
                        target.handlers.append(
                            SlintHandler(
                                name="changed text",
                                body=format_action_body(stmts),
                            )
                        )
            elif el == "CheckBox":
                stmts = lower_actions(
                    actions,
                    ctx,
                    event_params={"checked": ("self.checked", IRType.bool())},
                )
                if one_way_chk is not None:
                    snap_s, _ = lower_expr(one_way_chk, ctx)
                    stmts.append(f"self.checked = {snap_s};")
                if stmts:
                    target.handlers.append(
                        SlintHandler(
                            name="toggled", body=format_action_body(stmts)
                        )
                    )
            elif el in ("ComboBox", "WebSelect"):
                sync_prefix: list[str] = []
                val_attr = node.dynamic_attributes.get("value")
                if (
                    el == "WebSelect"
                    and val_attr is not None
                    and _is_two_way_bindable(val_attr, ctx)
                ):
                    resolved_target = lower_assign_target(val_attr, ctx)  # type: ignore[arg-type]
                    if resolved_target is not None:
                        target_s, _, mutated_root = resolved_target
                        sync_prefix.append(f"{target_s} = val;")
                        if mutated_root:
                            ctx.mutated_properties.add(mutated_root)
                stmts = [
                    *sync_prefix,
                    *lower_actions(
                        actions, ctx, event_params={"value": ("val", IRType.string())}
                    ),
                ]
                if stmts:
                    target.handlers = [
                        h for h in target.handlers if h.name != "selected(val)"
                    ]
                    target.handlers.append(
                        SlintHandler(
                            name="selected(val)",
                            body=format_action_body(stmts),
                        )
                    )
            else:
                ctx.diagnostics.append(
                    Diagnostic(
                        level="warning",
                        message=f"unsupported event '{ev_name}' on {el} (<{node.tag}>)",
                        tag=node.tag,
                    )
                )
        elif ev_low == "submit" and node.tag == "form":
            # Form submit is propagated to descendant submit buttons and text inputs.
            continue
        else:
            ctx.diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=f"unsupported event '{ev_name}' on <{node.tag}>",
                    tag=node.tag,
                )
            )
    return nodes


def collect_exported_structs(
    ir_doc: IRDocument,
    symbols: _DocSymbols,
) -> set[str]:
    """Collect struct names transitively reachable from exported component interfaces."""
    exported: set[str] = set()
    queue: list[IRType] = []

    # Root App component is always exported.
    for p in ir_doc.props:
        queue.append(p.value_type)
    for s in ir_doc.state:
        if s.visibility in ("in-out", "out"):
            queue.append(s.value_type)
    for d in ir_doc.derived:
        if d.visibility == "out":
            queue.append(d.value_type)
    for cb in ir_doc.callbacks:
        queue.extend(cb.param_types)
        if cb.return_type is not None:
            queue.append(cb.return_type)

    for comp in ir_doc.components:
        if not comp.exported:
            continue
        for p in comp.props:
            queue.append(p.value_type)
        for s in comp.state:
            if s.visibility in ("in-out", "out"):
                queue.append(s.value_type)
        for d in comp.derived:
            if d.visibility == "out":
                queue.append(d.value_type)
        for cb in comp.callbacks:
            queue.extend(cb.param_types)
            if cb.return_type is not None:
                queue.append(cb.return_type)

    while queue:
        t = queue.pop()
        if t.kind in ("list", "nullable") and t.element_type is not None:
            queue.append(t.element_type)
        elif t.kind == "struct" and t.struct_name and t.struct_name not in exported:
            exported.add(t.struct_name)
            s_def = symbols.struct_defs.get(t.struct_name)
            if s_def is not None:
                for f in s_def.fields:
                    queue.append(f.field_type)
    return exported


def build_scope_declarations(
    scope: _ComponentScope,
    props: list[IRPropDecl],
    state: list[IRStateDecl],
    derived: list[IRDerivedDecl],
    constants: list[IRConstDecl],
    callbacks: list[IRCallbackDecl],
    ctx: _ConvertContext,
) -> tuple[list[SlintPropertyDecl], list[str]]:
    decls: list[SlintPropertyDecl] = []
    cb_lines: list[str] = []

    for p in props:
        mapped = scope.resolve_member("prop", p.name)
        name = mapped[0] if mapped else scope.register("prop", p.name, p.value_type, "prop")
        if p.visibility == "in-out":
            scope.mark_writable_prop(p.name)
        s_type = ir_type_to_slint(p.value_type, ctx)
        default_v = (
            lower_expr(p.default_value, ctx)[0]
            if p.default_value is not None
            else None
        )
        if p.value_type.kind == "list" and p.visibility == "in-out" and default_v is None:
            default_v = "[]"
        decls.append(SlintPropertyDecl(p.visibility, s_type, name, default_v))

    for s in state:
        mapped = scope.resolve_member("state", s.name)
        name = mapped[0] if mapped else scope.register("state", s.name, s.value_type, "state")
        s_type = ir_type_to_slint(s.value_type, ctx)
        init_v = lower_expr(s.initial_value, ctx)[0]
        if s.value_type.kind == "list" and not init_v:
            init_v = "[]"
        decls.append(SlintPropertyDecl(s.visibility, s_type, name, init_v))

    for d in derived:
        mapped = scope.resolve_member("derived", d.name)
        name = mapped[0] if mapped else scope.register("derived", d.name, d.value_type, "derived")
        s_type = ir_type_to_slint(d.value_type, ctx)
        expr_v = (
            lower_expr_as_string(d.expression, ctx)
            if d.value_type.kind == "string"
            else lower_expr(d.expression, ctx)[0]
        )
        decls.append(SlintPropertyDecl(d.visibility, s_type, name, expr_v))

    for c in constants:
        mapped = scope.resolve_member("const", c.name)
        name = (
            mapped[0]
            if mapped
            else scope.register("const", c.name, c.value_type, "const", const_value=c.value)
        )
        s_type = ir_type_to_slint(c.value_type, ctx)
        val_v = lower_expr(c.value, ctx)[0]
        decls.append(SlintPropertyDecl("private", s_type, name, val_v))

    for cb in callbacks:
        mapped = scope.resolve_member("callback", cb.name)
        cb_name = mapped[0] if mapped else scope.register("callback", cb.name, IRType.void(), "cb")
        has_return = cb.return_type is not None and cb.return_type.kind != "void"
        if cb.param_types or has_return:
            param_s = ", ".join(ir_type_to_slint(pt, ctx) for pt in cb.param_types)
            sig = f"callback {cb_name}({param_s})"
        else:
            sig = f"callback {cb_name}"
        if has_return:
            sig = f"{sig} -> {ir_type_to_slint(cb.return_type, ctx)}"
        cb_lines.append(f"{sig};")

    return decls, cb_lines
