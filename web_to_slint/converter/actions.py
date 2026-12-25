from __future__ import annotations

from ..ir import (
    Diagnostic,
    IRAction,
    IREmitCallbackAction,
    IRIfAction,
    IRSetStateAction,
    IRType,
    IRUnsupportedAction,
)
from .context import _ConvertContext
from .expressions import lower_expr, lower_expr_as_string


def lower_actions(
    actions: list[IRAction],
    ctx: _ConvertContext,
    *,
    event_params: dict[str, tuple[str, IRType]] | None = None,
) -> list[str]:
    scope = ctx.scope
    prev_params = scope.event_params if scope is not None else {}
    if scope is not None and event_params is not None:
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
            scope.event_params = prev_params
    return stmts


def format_action_body( stmts: list[str]) -> str:
    if len(stmts) == 1 and "\n" not in stmts[0]:
        return stmts[0]
    return "\n".join(stmts)
