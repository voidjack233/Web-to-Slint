"""Lower passive React state effects to an ordered native property-change handler."""

from __future__ import annotations

import re
from dataclasses import dataclass, fields, is_dataclass, replace

from ..ir import (
    IRAction, IRBinaryExpr, IRDerivedDecl, IREmitCallbackAction, IRExpr,
    IRIfAction, IRIndexExpr, IRLetAction, IRLiteralExpr, IRPropertyChange,
    IRSetStateAction, IRStateDecl, IRStructLiteralExpr,
    IRType, IRTernaryExpr, IRUnsupportedAction,
    IRUnsupportedExpr, IRVarRefExpr,
)
from ..javascript.expression_lowerer import (
    JSLoweringEnv, contains_unsupported, lower_js_expr,
)
from ..javascript.function_lowerer import reachable_functions
from ..javascript.function_reads import free_identifiers
from ..javascript.script_ast import (
    JSArrayLiteral, JSArrowFunc, JSBinaryExpr, JSCallExpr, JSDestructVarDecl, JSExprStmt, JSFuncDecl,
    JSIdent, JSIfStmt, JSLiteral, JSMemberExpr, JSReturnStmt, JSSpreadElement,
    JSUnaryExpr, JSUnsupportedExpr, JSUnsupportedStmt, JSVarDecl, static_member_key,
)
from ..javascript.struct_types import field_expr
from .collection_analysis import type_contains_list
from .memo_model import statement_names
from .react_ast import ReactComponentDef
from .state_model import HandlerStateEnv, lower_react_event_handler


_BROWSER = frozenset({"window", "document", "localStorage", "sessionStorage", "navigator", "indexedDB"})
_ASYNC = frozenset({
    "fetch", "Promise", "setTimeout", "setInterval", "clearTimeout", "clearInterval",
    "requestAnimationFrame", "cancelAnimationFrame", "queueMicrotask", "await",
})


def _walk(value, *, nested_functions=True):
    yield value
    if not nested_functions and isinstance(value, (JSArrowFunc, JSFuncDecl)):
        return
    if isinstance(value, dict):
        children = value.values()
    elif isinstance(value, (tuple, list)):
        children = value
    elif is_dataclass(value) and not isinstance(value, IRType):
        children = (getattr(value, f.name) for f in fields(value))
    else:
        return
    for child in children:
        yield from _walk(child, nested_functions=nested_functions)


def _empty_cleanup(value) -> bool:
    return isinstance(value, JSArrowFunc) and isinstance(value.body, list) and not value.body


def _undefined(value) -> bool:
    return (
        value is None
        or isinstance(value, JSLiteral) and value.kind == "undefined"
        or isinstance(value, JSUnaryExpr) and value.op == "void" and isinstance(value.arg, JSLiteral)
    )


def _environment_operations(value) -> set[str]:
    names = set()
    for node in _walk(value):
        if isinstance(node, JSIdent):
            names.add(node.name)
        elif isinstance(node, JSMemberExpr) and static_member_key(node) in _ASYNC:
            names.add(static_member_key(node))
        elif isinstance(node, (JSUnsupportedStmt, JSUnsupportedExpr)):
            # The parser keeps source text for unlowerable statements such as try/catch.
            names.update(re.findall(r"[A-Za-z_$][\w$]*", node.source))
    return names


def effect_body(call, setters, helpers, diag):
    """Return an event-lowering-compatible setup body for effects with no teardown."""
    if not call.args:
        diag("useEffect(): missing setup function", call.span)
        return None
    fn = call.args[0]
    if isinstance(fn, JSIdent) and fn.name in helpers:
        fn = helpers[fn.name]
        if isinstance(fn, JSArrowFunc) and (fn.span.line, fn.span.column) > (call.span.line, call.span.column):
            diag("useEffect(): setup is read before its render declaration", call.span)
            return None
    setup = fn.body if isinstance(fn, (JSArrowFunc, JSFuncDecl)) else fn
    operations = _environment_operations([setup, *call.args[1:]])
    invalid = False
    if browser := sorted(operations & _BROWSER):
        diag("useEffect(): unsupported browser API " + ", ".join(browser), call.span)
        invalid = True
    if operations & _ASYNC or isinstance(fn, JSUnsupportedExpr) and "async" in fn.reason:
        diag("useEffect(): asynchronous operations or timers are unsupported", call.span)
        invalid = True

    if not isinstance(fn, (JSArrowFunc, JSFuncDecl)) or fn.params or fn.variadic:
        if not invalid:
            diag("useEffect(): setup must be a statically resolved synchronous zero-parameter function", call.span)
        return None

    def setter_call(value):
        return isinstance(value, JSCallExpr) and isinstance(value.callee, JSIdent) and value.callee.name in setters

    def result(value):
        if _undefined(value) or _empty_cleanup(value):
            return []
        if isinstance(value, JSUnaryExpr) and value.op == "void":
            return [JSExprStmt(value.arg, value.arg.span)]
        if isinstance(value, JSBinaryExpr) and value.op == ",":
            tail = result(value.right)
            if tail is not None:
                return [JSExprStmt(value.left, value.left.span), *tail]
        if setter_call(value):
            return [JSExprStmt(value, value.span)]
        return None

    cleanup = False

    def setup_block(stmts):
        nonlocal cleanup
        body = []
        for stmt in stmts:
            if isinstance(stmt, JSReturnStmt):
                prefix = result(stmt.value)
                if prefix is None:
                    cleanup = True
                else:
                    body.extend(prefix)
                    body.append(replace(stmt, value=None))
            elif isinstance(stmt, JSIfStmt):
                body.append(replace(stmt, consequent=setup_block(stmt.consequent), alternate=setup_block(stmt.alternate)))
            else:
                for nested in _walk(stmt, nested_functions=False):
                    if isinstance(nested, JSReturnStmt) and not _undefined(nested.value):
                        cleanup = True
                body.append(stmt)
        return body

    if isinstance(fn.body, list):
        body = setup_block(fn.body)
    else:
        body = result(fn.body)
        cleanup = body is None
    if any(isinstance(node, JSCallExpr) and setter_call(node) and (
        node.optional or len(node.args) != 1 or isinstance(node.args[0], JSSpreadElement)
    ) for node in _walk(body)):
        diag("useEffect(): state setters require one unconditional call argument", call.span)
        invalid = True
    if any(isinstance(node, JSExprStmt) and isinstance(node.expr, JSIdent) for node in _walk(body)):
        diag("useEffect(): a bare identifier in setup cannot be proven safe to discard", call.span)
        invalid = True
    if cleanup:
        diag("useEffect(): returned cleanup or other setup result is unsupported", call.span)
    return body if not (invalid or cleanup) else None


@dataclass
class _Effect:
    call: JSCallExpr
    body: list
    inputs: list[tuple[IRExpr, IRType]]
    reads: set[str]
    writes: set[str]


def _state_sources(values, aliases: dict[str, IRExpr]) -> set[str]:
    states = set()
    expanded = set()
    pending = [values]
    while pending:
        for value in _walk(pending.pop()):
            if not isinstance(value, IRVarRefExpr):
                continue
            if value.scope == "state":
                states.add(value.name)
            elif value.scope == "derived" and value.name in aliases and value.name not in expanded:
                expanded.add(value.name)
                pending.append(aliases[value.name])
    return states


def _feedback_cycles(effects: list[_Effect]) -> set[int]:
    edges = [
        {target for target, other in enumerate(effects) if effect.writes & other.reads}
        for effect in effects
    ]
    rejected = set()
    for index, neighbors in enumerate(edges):
        seen = set()
        pending = list(neighbors)
        while pending:
            neighbor = pending.pop()
            if neighbor not in seen:
                seen.add(neighbor)
                pending.extend(edges[neighbor] - seen)
        if index in seen:
            rejected.add(index)
    return rejected


_HOSTED_UNSUPPORTED_BROWSER = frozenset({"document", "sessionStorage", "navigator", "indexedDB"})
_HOSTED_UNSUPPORTED_ASYNC = frozenset({
    "fetch", "Promise", "setInterval", "clearInterval",
    "requestAnimationFrame", "cancelAnimationFrame", "queueMicrotask", "await",
})
def lower_effects(
    comp: ReactComponentDef, env: JSLoweringEnv, state_env: HandlerStateEnv,
    states: list[IRStateDecl], derived: list[IRDerivedDecl], init: list[IRAction],
    deferred_init: list[IRAction], diag,
) -> list[IRPropertyChange]:
    if not comp.effect_calls:
        return []

    scope_positions = {
        name: (stmt.span.line, stmt.span.column)
        for stmt in comp.local_stmts if isinstance(stmt, (JSVarDecl, JSDestructVarDecl))
        for name in statement_names(stmt)
    }
    scope_positions.update({
        hook.state_name: (hook.span.line, hook.span.column) for hook in comp.state_hooks if hook.span is not None
    })
    aliases = {d.name: d.expression for d in derived}
    effects = []
    defaults = {"int": 0, "bool": False, "string": ""}
    registry = env.struct_registry
    assert registry is not None

    # Probe each setup independently so an unsupported setup emits no partial writes.
    # Its body is then lowered again with all accepted effects in one queued update.
    setup_env = replace(env, strict_pure=True)
    for call in comp.effect_calls:
        def warn(message, span=call.span):
            diag(message, span)

        body = effect_body(call, state_env.setter_to_state, comp.helpers, diag)
        if body is None:
            continue
        if len(call.args) != 2 or not isinstance(call.args[1], JSArrayLiteral):
            warn("useEffect(): requires an explicit inline dependency array; effects on every render are unsupported")
            continue
        inputs = []
        deps = call.args[1].elements
        invalid = False
        for expr in deps:
            references = free_identifiers(JSArrowFunc([], expr, expr.span))
            if any(
                scope_positions.get(name, (0, 0)) > (call.span.line, call.span.column)
                for name in references
            ):
                warn("useEffect(): a dependency is read before its render declaration", expr.span)
                invalid = True
                continue
            if isinstance(expr, JSSpreadElement):
                warn("useEffect(): dependency array spreads are unsupported", expr.span)
                invalid = True
                continue
            value, t = lower_js_expr(expr, setup_env)
            if contains_unsupported(value):
                warn("useEffect(): could not lower the dependency value", expr.span)
                invalid = True
            elif t.kind == "nullable" and t.element_type is not None and t.element_type.kind in defaults:
                tag = field_expr(value, "tag")
                payload_type = t.element_type
                present = IRBinaryExpr("==", tag, IRLiteralExpr(2, IRType.int()))
                payload = IRTernaryExpr(
                    present, field_expr(value, "value"), IRLiteralExpr(defaults[payload_type.kind], payload_type),
                )
                inputs.extend(((tag, IRType.int()), (payload, payload_type)))
            elif t.kind in defaults or t.kind in ("null", "undefined") and isinstance(value, IRLiteralExpr):
                if not isinstance(value, IRLiteralExpr):
                    inputs.append((value, t))
            else:
                warn("useEffect(): dependency must have native scalar equality (int, bool, string, or nullable scalar)", expr.span)
                invalid = True
        if invalid or not body:
            continue
        first_diagnostic = len(env.diagnostics)
        probe = replace(state_env, alloc_scratch=lambda name, *_: f"#effect-probe-{name}")
        _, actions = lower_react_event_handler(
            JSArrowFunc([], body, call.span), probe, replace(setup_env, seen_diagnostics=set()),
        )
        nodes = list(_walk(actions))
        writes = set(probe.last_summary.written_states)
        if any(isinstance(node, (IRUnsupportedAction, IRUnsupportedExpr)) for node in nodes) or (
            len(env.diagnostics) > first_diagnostic or probe.tainted_states
        ):
            warn("useEffect(): setup could not be lowered without discarding behavior")
            continue
        expressions = [actions, *(value for value, _ in inputs)]
        if env.pure_functions is not None:
            expressions.extend(reachable_functions(env.pure_functions.declarations, expressions))
        if any(isinstance(node, IRIndexExpr) for node in _walk(expressions)):
            warn("useEffect(): runtime model indexing cannot preserve JavaScript's out-of-bounds undefined result")
            continue
        if any(isinstance(node, IREmitCallbackAction) for node in nodes):
            warn("useEffect(): external callback effects have no guaranteed commit ordering")
            continue
        if any(type_contains_list(state_env.state_types[name], registry) for name in writes):
            warn("useEffect(): setup must update local scalar or structured state without model mutations")
            continue
        if writes:
            effects.append(_Effect(call, body, inputs, _state_sources(inputs, aliases), writes))

    cycles = _feedback_cycles(effects)
    for index in sorted(cycles):
        diag("useEffect(): feedback cycle between effect dependencies and state updates", effects[index].call.span)
    effects = [effect for index, effect in enumerate(effects) if index not in cycles]
    if not effects:
        return []

    ready_name = "#effect-ready"
    previous_name = "#effect-previous"
    inputs_name = "#effect-inputs"
    current_local = "#effect-current"
    previous_local = "#effect-before"
    bool_t = IRType.bool()
    input_types = {"ready": bool_t}
    input_values = {"ready": IRVarRefExpr("state", ready_name)}
    offsets = []
    for effect in effects:
        names = []
        for expr, t in effect.inputs:
            field = f"dependency-{len(input_types)}"
            input_types[field] = t
            input_values[field] = expr
            names.append(field)
        offsets.append(names)
    watch = IRVarRefExpr("derived", inputs_name)
    before = IRVarRefExpr("local", previous_local)
    current = IRVarRefExpr("local", current_local)

    body = []
    guards = {}
    write_guards: dict[str, list[str]] = {}
    for index, (effect, names) in enumerate(zip(effects, offsets)):
        span = effect.call.span
        guard_name = f"#effect-run-{index}"
        helper_name = f"#effect-setup-{index}"
        check: IRExpr = IRLiteralExpr(False, bool_t)
        for field in names:
            unequal = IRBinaryExpr("!=", field_expr(before, field), field_expr(current, field))
            check = unequal if isinstance(check, IRLiteralExpr) else IRBinaryExpr("||", check, unequal)
        for target in effect.writes:
            write_guards.setdefault(target, []).append(guard_name)
        body.append(JSVarDecl("const", helper_name, JSArrowFunc([], effect.body, span), span))
        body.append(JSIfStmt(JSIdent(guard_name, span), [
            JSExprStmt(JSCallExpr(JSIdent(helper_name, span), [], span), span),
        ], [], span))
        guards[guard_name] = check, bool_t

    # Separate guard evaluation from state writes. The existing event lowering
    # resolves queued functional updates and render-time reads in declaration order.
    span = effects[0].call.span
    guard_actions = [
        IRLetAction(name, t, expr, explicit_type=True) for name, (expr, t) in guards.items()
    ]
    locals_ = {name: (IRVarRefExpr("local", name), t) for name, (_, t) in guards.items()}
    _, actions = lower_react_event_handler(JSArrowFunc([], body, span), state_env, setup_env, loop_locals=locals_)
    if any(isinstance(node, (IRUnsupportedAction, IRUnsupportedExpr)) for node in _walk(actions)):
        diag("useEffect(): could not lower the ordered batch of state updates", span)
        return []

    # Capture the initial render before any component's passive queue commits
    # writes. Preparing pure values in init keeps mount-only closures stable
    # even if another instance changes their props before the timer triggers.
    has_dependencies = any(offsets)
    if has_dependencies:
        schema = registry.register_inferred("ReactEffectInputs", input_types)
        inputs_t = IRType.struct_ref(schema)
        initial_inputs = IRStructLiteralExpr(schema, {
            name: IRLiteralExpr(defaults[t.kind], t) for name, t in input_types.items()
        })
        states.extend([
            IRStateDecl(ready_name, bool_t, IRLiteralExpr(False, bool_t), visibility="private"),
            IRStateDecl(previous_name, inputs_t, initial_inputs, visibility="private"),
        ])
        derived.append(IRDerivedDecl(inputs_name, inputs_t, IRStructLiteralExpr(schema, input_values), visibility="private"))
        init.append(IRSetStateAction(previous_name, watch))
    init.extend(IRLetAction(name, bool_t, IRLiteralExpr(True, bool_t), explicit_type=True) for name in guards)

    for action in actions:
        if isinstance(action, IRSetStateAction) and action.state_name in write_guards:
            name = action.state_name
            staged = f"#effect-mount-{name}"
            t = state_env.state_types[name]
            states.append(IRStateDecl(staged, t, IRVarRefExpr("state", name), visibility="private"))
            init.append(IRSetStateAction(staged, action.value))
            deferred_init.append(IRSetStateAction(name, IRVarRefExpr("state", staged)))
        else:
            init.append(action)

    if not has_dependencies:
        return []
    deferred_init.append(IRSetStateAction(ready_name, IRLiteralExpr(True, bool_t)))

    updates = []
    for action in actions:
        if isinstance(action, IRSetStateAction) and action.state_name in write_guards:
            active = [
                IRVarRefExpr("local", name) for name in write_guards[action.state_name]
                if not isinstance(guards[name][0], IRLiteralExpr)
            ]
            if not active:
                continue
            condition = active[0]
            for part in active[1:]:
                condition = IRBinaryExpr("||", condition, part)
            updates.append(IRIfAction(condition, [action], []))
        else:
            updates.append(action)
    return [IRPropertyChange(inputs_name, [
        IRLetAction(current_local, inputs_t, watch, explicit_type=True),
        IRIfAction(field_expr(current, "ready"), [
            IRLetAction(previous_local, inputs_t, IRVarRefExpr("state", previous_name), explicit_type=True),
            IRSetStateAction(previous_name, current),
            *guard_actions, *updates,
        ], []),
    ])]
