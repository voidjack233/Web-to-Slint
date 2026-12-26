from __future__ import annotations

from ..ir import (
    Diagnostic,
    IRAction,
    IRCollectionMutateAction,
    IREmitCallbackAction,
    IRIfAction,
    IRLetAction,
    IRReturnAction,
    IRSetFieldAction,
    IRSetStateAction,
    IRType,
    IRUnsupportedAction,
)
from .context import _ConvertContext
from .expressions import ir_type_to_slint, lower_assign_target, lower_expr, lower_expr_as_string
from .symbols import _to_kebab_ident


def lower_actions(
    actions: list[IRAction],
    ctx: _ConvertContext,
    *,
    event_params: dict[str, tuple[str, IRType]] | None = None,
) -> list[str]:
    scope = ctx.scope
    prev_params = scope.event_params if scope is not None else {}
    if scope is not None:
        scope.push_local_scope()
        if event_params is not None:
            scope.event_params = event_params
    stmts: list[str] = []
    try:
        for action in actions:
            if isinstance(action, IRSetStateAction):
                resolved = (
                    scope.resolve_member("state", action.state_name)
                    if scope is not None
                    else None
                )
                if resolved is None:
                    ctx.diagnostics.append(
                        Diagnostic(
                            level="warning",
                            message=f"unknown state target '{action.state_name}' in set-state action",
                        )
                    )
                    stmts.append(f"// Unknown state target: {action.state_name}")
                    continue
                mapped_name, target_type = resolved
                if target_type.kind == "string":
                    val_s = lower_expr_as_string(action.value, ctx)
                else:
                    val_s, _ = lower_expr(action.value, ctx)
                stmts.append(f"root.{mapped_name} = {val_s};")
                ctx.mutated_properties.add(mapped_name)
            elif isinstance(action, IRLetAction):
                # Evaluate initializer before declaring so shadowing reads outer bindings.
                if action.value_type.kind == "string":
                    val_s = lower_expr_as_string(action.value, ctx)
                    inferred_t = IRType.string()
                else:
                    val_s, val_t = lower_expr(action.value, ctx)
                    inferred_t = (
                        action.value_type
                        if action.value_type.kind != "unknown"
                        else val_t
                    )
                mapped_local = (
                    scope.declare_local(action.name, inferred_t)
                    if scope is not None
                    else _to_kebab_ident(action.name, "local")
                )
                annotation = f": {ir_type_to_slint(inferred_t, ctx)}" if action.explicit_type else ""
                stmts.append(f"let {mapped_local}{annotation} = {val_s};")
            elif isinstance(action, IRReturnAction):
                val_s, _ = lower_expr(action.value, ctx)
                stmts.append(f"return {val_s};")
            elif isinstance(action, IRSetFieldAction):
                resolved_target = lower_assign_target(
                    action.target, ctx, action.field_path
                )
                if resolved_target is None:
                    stmts.append("// Invalid assignment target")
                    continue
                target_s, target_t, mutated_root = resolved_target
                if target_t.kind == "string":
                    val_s = lower_expr_as_string(action.value, ctx)
                else:
                    val_s, _ = lower_expr(action.value, ctx)
                stmts.append(f"{target_s} = {val_s};")
                if mutated_root:
                    ctx.mutated_properties.add(mutated_root)
            elif isinstance(action, IRCollectionMutateAction):
                resolved_target = lower_assign_target(
                    action.target, ctx, for_collection_mutate=True
                )
                if resolved_target is None:
                    stmts.append("// Invalid collection mutation target")
                    continue
                target_s, target_t, mutated_root = resolved_target
                if target_t.kind != "list":
                    ctx.diagnostics.append(
                        Diagnostic(
                            level="warning",
                            message=(
                                f"cannot perform '{action.op}' on non-list target "
                                f"of type '{target_t.kind}'"
                            ),
                        )
                    )
                    stmts.append(f"// Invalid collection mutation: {action.op}")
                    continue
                elem_t = target_t.element_type or IRType.unknown()
                if action.op in ("push", "insert") and elem_t.kind == "float":
                    ctx.diagnostics.append(
                        Diagnostic(
                            level="warning",
                            message=(
                                "Slint 1.19.1 upstream Rust-codegen limitation: "
                                "'.push()'/'.insert()' on a '[float]' model emits uncast "
                                "f64/i32 arguments in i-slint-compiler Rust output (E0308); "
                                "use '[int]' or a '[Struct]' containing float fields for Rust compilation"
                            ),
                        )
                    )
                if action.op == "push":
                    if action.value is None:
                        ctx.diagnostics.append(
                            Diagnostic(
                                level="warning",
                                message="collection 'push' action requires a value",
                            )
                        )
                        stmts.append("// Invalid collection mutation: push")
                        continue
                    val_s = (
                        lower_expr_as_string(action.value, ctx)
                        if elem_t.kind == "string"
                        else lower_expr(action.value, ctx)[0]
                    )
                    stmts.append(f"{target_s}.push({val_s});")
                elif action.op == "insert":
                    if action.index is None or action.value is None:
                        ctx.diagnostics.append(
                            Diagnostic(
                                level="warning",
                                message="collection 'insert' action requires both index and value",
                            )
                        )
                        stmts.append("// Invalid collection mutation: insert")
                        continue
                    idx_s, _ = lower_expr(action.index, ctx)
                    val_s = (
                        lower_expr_as_string(action.value, ctx)
                        if elem_t.kind == "string"
                        else lower_expr(action.value, ctx)[0]
                    )
                    stmts.append(f"{target_s}.insert({idx_s}, {val_s});")
                elif action.op == "remove":
                    if action.index is None:
                        ctx.diagnostics.append(
                            Diagnostic(
                                level="warning",
                                message="collection 'remove' action requires an index",
                            )
                        )
                        stmts.append("// Invalid collection mutation: remove")
                        continue
                    idx_s, _ = lower_expr(action.index, ctx)
                    stmts.append(f"{target_s}.remove({idx_s});")
                else:
                    ctx.diagnostics.append(
                        Diagnostic(
                            level="warning",
                            message=f"unsupported collection mutation op '{action.op}'",
                        )
                    )
                    stmts.append(f"// Unsupported collection mutation: {action.op}")
                    continue
                if mutated_root:
                    ctx.mutated_properties.add(mutated_root)
            elif isinstance(action, IREmitCallbackAction):
                resolved = (
                    scope.resolve_member("callback", action.callback_name)
                    if scope is not None
                    else None
                )
                if resolved is not None:
                    cb_name = resolved[0]
                elif action.callback_name == "open-link":
                    ctx.callbacks.add("callback open-link(string);")
                    cb_name = "open-link"
                else:
                    ctx.diagnostics.append(
                        Diagnostic(
                            level="warning",
                            message=f"unknown callback '{action.callback_name}' in emit-callback action",
                        )
                    )
                    stmts.append(f"// Unknown callback: {action.callback_name}")
                    continue
                arg_strs = [lower_expr(a, ctx)[0] for a in action.args]
                stmts.append(f"root.{cb_name}({', '.join(arg_strs)});")
            elif isinstance(action, IRIfAction):
                cond_s, _ = lower_expr(action.condition, ctx)
                then_stmts = lower_actions(action.then_actions, ctx)
                else_stmts = lower_actions(action.else_actions, ctx)
                block = [f"if ({cond_s}) {{"]
                block.extend(f"    {s}" for s in then_stmts)
                if else_stmts:
                    block.append("} else {")
                    block.extend(f"    {s}" for s in else_stmts)
                block.append("}")
                stmts.append("\n".join(block))
            elif isinstance(action, IRUnsupportedAction):
                if not action.reported:
                    ctx.diagnostics.append(
                        Diagnostic(
                            level="warning",
                            message=f"unsupported action: {action.reason} ({action.source})",
                        )
                    )
                stmts.append(f"// Unsupported action: {action.reason}")
    finally:
        if scope is not None:
            scope.pop_local_scope()
            scope.event_params = prev_params
    return stmts


def format_action_body( stmts: list[str]) -> str:
    if len(stmts) == 1 and "\n" not in stmts[0]:
        return stmts[0]
    return "\n".join(stmts)
