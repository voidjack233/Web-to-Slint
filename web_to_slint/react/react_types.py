"""Resolve types at React boundaries before constructing reactive declarations."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, fields, is_dataclass, replace
from typing import Callable

from ..ir import IRExpr, IRType, IRVarRefExpr
from ..javascript.expression_lowerer import JSLoweringEnv, contains_unsupported, lower_js_expr
from ..javascript.function_lowerer import FunctionCompiler
from ..javascript.script_ast import (
    JSArrayLiteral, JSArrowFunc, JSBinaryExpr, JSCallExpr, JSDestructVarDecl, JSFuncDecl,
    JSIdent, JSIfStmt, JSLiteral, JSMemberExpr, JSReturnStmt, JSSpreadElement,
    JSVarDecl, SourceSpan, static_member_key,
)
from ..javascript.struct_types import StructRegistry, bind_destructuring_pattern
from ..javascript.type_infer import unify_types
from .effect_model import effect_body
from .memo_model import lower_memo
from .react_ast import ReactAppModel, ReactComponentDef, ReactElementNode, ReactPropParam

Key = tuple[str, str]
Handler = JSArrowFunc | JSFuncDecl
Binding = tuple[IRExpr, IRType]


@dataclass
class Signature:
    params: tuple[IRType, ...]
    result: IRType | None = None


@dataclass
class ReactTypes:
    props: dict[Key, IRType] = field(default_factory=dict)
    callbacks: dict[Key, Signature] = field(default_factory=dict)
    states: dict[Key, IRType] = field(default_factory=dict)
    optional_callbacks: set[Key] = field(default_factory=set)
    required_callbacks: set[Key] = field(default_factory=set)


def prop_reference(expr, comp: ReactComponentDef, params: list[ReactPropParam]) -> str | None:
    if isinstance(expr, JSIdent):
        return next((p.name for p in params if not p.from_object and p.local_name == expr.name), None)
    if (
        isinstance(expr, JSMemberExpr)
        and isinstance(expr.obj, JSIdent) and expr.obj.name == comp.props_object_name
    ):
        return static_member_key(expr)
    return None


def _join_evidence(a: IRType, b: IRType, reg: StructRegistry, *, partial: bool) -> IRType:
    if a == b or a.kind == "unknown" or b.kind == "unknown":
        return b if a.kind == "unknown" else a
    if a.kind in ("null", "undefined") and b.kind in ("null", "undefined"):
        return IRType.nullable(IRType.unknown(), a.kind, b.kind)
    if a.kind == b.kind == "struct" and partial:
        left, right = reg.get(a.struct_name), reg.get(b.struct_name)
        if left is not None and right is not None:
            x = {f.name: f.field_type for f in left.fields}
            y = {f.name: f.field_type for f in right.fields}
            merged = {
                name: _join_evidence(x.get(name, IRType("undefined")), y.get(name, IRType("undefined")),
                                     reg, partial=True)
                for name in x.keys() | y.keys()
            }
            if all(t.kind != "unknown" for t in merged.values()):
                return IRType.struct_ref(reg.register_inferred(left.name, {k: merged[k] for k in sorted(merged)}))
    return unify_types(a, b, registry=reg)


def _merge_evidence(types: list[IRType], reg: StructRegistry, *, partial: bool = False) -> tuple[IRType, bool]:
    merged = IRType.unknown()
    for t in types:
        merged = _join_evidence(merged, t, reg, partial=partial)
        if merged.kind == "unknown" and t.kind != "unknown":
            return merged, False
    return merged, True


class _TypePass:
    def __init__(self, model, params, registry, constants, previous, declared_callbacks):
        self.model: ReactAppModel = model
        self.params: dict[str, list[ReactPropParam]] = params
        self.reg: StructRegistry = registry
        self.constants: dict[str, Binding] = constants
        self.previous: ReactTypes = previous
        self.declared_callbacks: dict[Key, Signature] = declared_callbacks
        self.prop_inputs: dict[Key, list[IRType]] = defaultdict(list)
        self.prop_defaults: dict[Key, IRType] = {}
        self.calls: dict[Key, list[tuple[IRType, ...]]] = defaultdict(list)
        self.connections: dict[Key, list[tuple[IRType, ...]]] = defaultdict(list)
        self.present_handlers: set[Key] = set()
        self.optional_calls: set[Key] = set()
        self.required_calls: set[Key] = set()
        self.forwarded: dict[Key, set[Key]] = defaultdict(set)
        self.initializers: dict[Key, IRType] = {}
        self.updates: dict[Key, list[IRType]] = defaultdict(list)
        self.state_hints: dict[Key, IRType] = {}
        self.active_helpers: set[str] = set()

    def typeof(self, expr, env: JSLoweringEnv, hint: str = "Object", expected: IRType | None = None) -> IRType:
        if expr is None or isinstance(expr, (ReactElementNode, JSArrowFunc)):
            return IRType.unknown()
        if isinstance(expr, JSArrayLiteral) and not expr.elements and expected is None:
            return IRType.list_of(IRType.unknown())
        node, t = lower_js_expr(expr, env, expected_type=expected, struct_hint=hint)
        if not contains_unsupported(node):
            return t
        return IRType.unknown()

    def state_update(self, expr, env: JSLoweringEnv, name: str) -> IRType:
        if isinstance(expr, JSArrayLiteral):
            # Element evidence from immutable append/prepend forms is useful even
            # before we know the type of the spread state. Ownership is checked later.
            items = [el for el in expr.elements if not isinstance(el, JSSpreadElement)]
            if items:
                return self.typeof(JSArrayLiteral(items, expr.span), env, f"{name}Item")
        return self.typeof(expr, env, name)

    def bind(self, pattern, value: Binding, env: JSLoweringEnv) -> None:
        bindings, ok = bind_destructuring_pattern(pattern, *value, self.reg, lambda *_: None, None)
        if ok:
            env.local_exprs.update({name: (expr, t) for name, expr, t, _, _ in bindings})

    def run_component(self, comp: ReactComponentDef) -> None:
        env = JSLoweringEnv(
            local_exprs=dict(self.constants), struct_registry=self.reg,
            pure_functions=FunctionCompiler(self.model.function_modules, self.reg, comp.helpers),
            module_id=comp.span.file if comp.span else self.model.entry_module,
        )
        for p in self.params[comp.name]:
            key = (comp.name, p.name)
            if p.is_children or key in self.previous.callbacks:
                continue
            if p.default_expr is not None:
                self.prop_defaults[key] = self.typeof(p.default_expr, env, p.name)
            t = self.previous.props.get(key, p.type_hint or self.prop_defaults.get(key, IRType.unknown()))
            if not self.reg.is_resolved(t):
                t = IRType.unknown()
            ref = IRVarRefExpr("prop", p.name)
            if not p.from_object:
                env.local_exprs[p.local_name] = (ref, t)
            if comp.props_object_name:
                env.object_bindings[(comp.props_object_name, p.name)] = (ref, t)
        all_hooks = sorted(
            comp.state_hooks,
            key=lambda h: _position(h.span),
        )
        hooks = iter(all_hooks)
        hook = next(hooks, None)
        # The separate AST lists retain source locations. Visit initializers and local
        # declarations in render order so useState can refer to earlier derived values.
        for stmt in [*comp.local_stmts, None]:
            while hook is not None and (stmt is None or _position(hook.span) <= _position(stmt.span)):
                key = comp.name, hook.state_name
                hint = hook.type_hint
                if hint is not None and self.reg.is_resolved(hint):
                    self.state_hints[key] = hint
                t = self.typeof(
                    hook.initial_expr, env, hook.state_name, hint if hint and self.reg.is_resolved(hint) else None,
                )
                self.initializers[key] = t
                default_state_t = hint or t
                state_t = self.previous.states.get(key, default_state_t)
                env.local_exprs[hook.state_name] = (IRVarRefExpr("state", hook.state_name), state_t)
                hook = next(hooks, None)
            if stmt is not None:
                call = getattr(stmt, "init", None)
                if isinstance(call, JSCallExpr) and call.span in comp.memo_calls:
                    value = lower_memo(call, comp.memo_calls[call.span], env)
                    if isinstance(stmt, JSVarDecl):
                        env.local_exprs[stmt.name] = (IRVarRefExpr("local", stmt.name), value[1])
                    elif not contains_unsupported(value[0]):
                        self.bind(stmt.pattern, value, env)
                else:
                    self.visit(stmt, comp, env)
        for fn in comp.helpers.values():
            self.handler(fn, (), comp, env)
        for call in comp.effect_calls:
            if len(call.args) == 2 and isinstance(call.args[1], JSArrayLiteral):
                body = effect_body(call, {h.setter_name for h in comp.state_hooks}, comp.helpers, lambda *_: None)
                if body is not None:
                    self.handler(JSArrowFunc([], body, call.span), (), comp, env)
        for branch in comp.returns:
            self.visit(branch.condition, comp, env)
            self.visit(branch.value, comp, env)

    def root_inputs(self) -> None:
        root = self.model.root_tree
        if not isinstance(root, ReactElementNode) or root.tag != self.model.root_component:
            return
        env = JSLoweringEnv(
            local_exprs=dict(self.constants), struct_registry=self.reg,
            pure_functions=FunctionCompiler(self.model.function_modules, self.reg),
            module_id=self.model.entry_module,
        )
        for p in self.params.get(root.tag, ()):
            if p.is_children:
                continue
            value = root.props.get(p.name)
            if value is not None and not isinstance(value, JSArrowFunc):
                self.prop_inputs[(root.tag, p.name)].append(self.typeof(value, env, p.name))

    def handler(self, fn: Handler, expected: tuple[IRType, ...], comp, env) -> tuple[IRType, ...]:
        scoped = replace(env, local_exprs=dict(env.local_exprs))
        patterns = dict(fn.param_patterns)
        for i, name in enumerate(fn.params):
            t = expected[i] if i < len(expected) else IRType.unknown()
            if t.kind == "unknown" and i < len(fn.param_types):
                t = fn.param_types[i]
            ref = IRVarRefExpr("event", name)
            scoped.local_exprs[name] = (ref, t)
            if i in patterns:
                self.bind(patterns[i], (ref, t), scoped)
        self.visit(fn.body, comp, scoped)
        return tuple(scoped.local_exprs[name][1] for name in fn.params)

    def constrain_argument(self, arg, expected: IRType, env: JSLoweringEnv) -> None:
        if isinstance(arg, JSBinaryExpr) and arg.op == "??" and self.reg.is_resolved(expected):
            fallback = self.typeof(arg.right, env)
            if fallback == expected or (fallback.kind == "int" and expected.kind == "float"):
                self.constrain_argument(arg.left, IRType.nullable(expected, "null", "undefined"), env)
        if isinstance(arg, JSIdent) and arg.name in env.local_exprs and self.reg.is_resolved(expected):
            ref, actual = env.local_exprs[arg.name]
            if isinstance(ref, IRVarRefExpr) and ref.scope == "event" and actual.kind == "unknown":
                env.local_exprs[arg.name] = (ref, expected)

    def jsx(self, node: ReactElementNode, comp, env) -> None:
        if node.is_component and node.tag in self.params:
            for p in self.params[node.tag]:
                if p.is_children:
                    continue
                key = node.tag, p.name
                value = node.props.get(p.name)
                fn = self.handler_value(value, comp)
                forward = prop_reference(value, comp, self.params[comp.name])
                source = (comp.name, forward) if forward is not None else None
                setter = next((h for h in comp.state_hooks if isinstance(value, JSIdent) and h.setter_name == value.name), None)
                if fn is not None or setter is not None or key in self.previous.callbacks or source in self.previous.callbacks:
                    expected = self.previous.callbacks.get(key, Signature(())).params
                    if fn is not None:
                        self.present_handlers.add(key)
                        observed = self.handler(fn, expected, comp, env)
                        self.connections[key].append(tuple(
                            fn.param_types[i] if i < len(fn.param_types) and self.reg.is_resolved(fn.param_types[i])
                            else observed[i]
                            for i in range(len(fn.params))
                        ))
                    elif setter is not None:
                        self.present_handlers.add(key)
                        state = env.local_exprs[setter.state_name][1]
                        self.connections[key].append((state,))
                        if expected:
                            self.updates[(comp.name, setter.state_name)].append(expected[0])
                    elif source is not None:
                        self.forwarded[key].add(source)
                        self.connections[key].append(self.previous.callbacks.get(source, Signature(())).params)
                        self.connections[source].append(expected)
                    continue
                if value is None:
                    if p.default_expr is None:
                        self.prop_inputs[key].append(IRType("undefined"))
                else:
                    self.prop_inputs[key].append(self.typeof(value, env, p.name))
                    self.visit(value, comp, env)
        else:
            for name, value in node.props.items():
                fn = self.handler_value(value, comp)
                if name == "onChange" and fn is not None:
                    input_type = node.props.get("type")
                    checked = isinstance(input_type, JSLiteral) and input_type.value == "checkbox"
                    target = self.reg.register_inferred("EventTarget", {"checked": IRType.bool()} if checked else {"value": IRType.string()})
                    event = self.reg.register_inferred("ChangeEvent", {"target": IRType.struct_ref(target)})
                    self.handler(fn, (IRType.struct_ref(event),), comp, env)
                else:
                    self.visit(value, comp, env)
        self.visit(node.children, comp, env)

    def handler_value(self, value, comp) -> Handler | None:
        if isinstance(value, JSArrowFunc):
            return value
        if isinstance(value, JSIdent):
            return comp.helpers.get(value.name) or self.model.module_functions.get(value.name)
        return None

    def visit_call(self, expr: JSCallExpr, comp, env) -> None:
        callee = expr.callee
        prop = prop_reference(callee, comp, self.params[comp.name])
        if isinstance(callee, JSIdent):
            local = env.local_exprs.get(callee.name)
            if local is not None and (not isinstance(local[0], IRVarRefExpr) or local[0].scope != "prop"):
                prop = None
        if prop is not None:
            key = comp.name, prop
            for arg, expected in zip(expr.args, self.previous.callbacks.get(key, Signature(())).params):
                self.constrain_argument(arg, expected, env)
            self.calls[key].append(tuple(self.typeof(a, env, f"{prop}Arg{i + 1}") for i, a in enumerate(expr.args)))
            if expr.optional:
                self.optional_calls.add(key)
            else:
                self.required_calls.add(key)
        if isinstance(callee, JSIdent):
            setter = next((h for h in comp.state_hooks if h.setter_name == callee.name), None)
            if setter is not None and expr.args:
                arg = expr.args[0]
                state_key = comp.name, setter.state_name
                if isinstance(arg, JSArrowFunc):
                    scoped = replace(env, local_exprs=dict(env.local_exprs))
                    if arg.params:
                        scoped.local_exprs[arg.params[0]] = env.local_exprs[setter.state_name]
                    returns = [s.value for s in arg.body if isinstance(s, JSReturnStmt)] if isinstance(arg.body, list) else [arg.body]
                    self.updates[state_key].extend(self.state_update(v, scoped, setter.state_name) for v in returns)
                else:
                    self.constrain_argument(arg, env.local_exprs[setter.state_name][1], env)
                    self.updates[state_key].append(self.state_update(arg, env, setter.state_name))
            fn = self.handler_value(callee, comp)
            if fn is not None and callee.name not in self.active_helpers:
                self.active_helpers.add(callee.name)
                try:
                    self.handler(fn, tuple(self.typeof(a, env) for a in expr.args), comp, env)
                finally:
                    self.active_helpers.remove(callee.name)
        if isinstance(callee, JSMemberExpr) and callee.prop in ("map", "filter") and expr.args and isinstance(expr.args[0], JSArrowFunc):
            t = self.typeof(callee.obj, env)
            if t.kind == "list" and t.element_type is not None:
                self.handler(expr.args[0], (t.element_type, IRType.int(), t), comp, env)
                return
        self.visit(expr.args, comp, env)

    def visit(self, node, comp, env) -> None:
        if isinstance(node, ReactElementNode):
            self.jsx(node, comp, env)
        elif isinstance(node, list):
            for item in node:
                self.visit(item, comp, env)
        elif isinstance(node, JSVarDecl):
            self.visit(node.init, comp, env)
            t = self.typeof(node.init, env, node.name)
            env.local_exprs[node.name] = (IRVarRefExpr("local", node.name), t)
        elif isinstance(node, JSDestructVarDecl):
            self.visit(node.init, comp, env)
            value = lower_js_expr(node.init, env)
            if not contains_unsupported(value[0]):
                self.bind(node.pattern, value, env)
        elif isinstance(node, (JSArrowFunc, JSFuncDecl)):
            self.handler(node, (), comp, env)
        elif isinstance(node, JSCallExpr):
            self.visit_call(node, comp, env)
        elif isinstance(node, JSIfStmt):
            self.visit(node.test, comp, env)
            for branch in (node.consequent, node.alternate):
                self.visit(branch, comp, replace(env, local_exprs=dict(env.local_exprs)))
        elif is_dataclass(node) and not isinstance(node, (SourceSpan, IRType, JSIdent, JSLiteral)):
            for f in fields(node):
                self.visit(getattr(node, f.name), comp, env)
        elif isinstance(node, tuple):
            for item in node:
                self.visit(item, comp, env)

    def resolve(self, warn: Callable[[str, Key], None]) -> ReactTypes:
        result = ReactTypes(
            optional_callbacks=set(self.optional_calls), required_callbacks=set(self.required_calls)
        )
        for keys in (result.optional_callbacks, result.required_callbacks):
            pending = list(keys)
            while pending:
                for source in self.forwarded[pending.pop()] - keys:
                    keys.add(source)
                    pending.append(source)
        # Forwarded handlers see the argument values from descendant invocations.
        invocations = defaultdict(list, {key: list(calls) for key, calls in self.calls.items()})
        work = [(key, args) for key, calls in invocations.items() for args in calls]
        visited = set(work)
        while work:
            key, args = work.pop()
            declared = self.declared_callbacks.get(key)
            forwarded_args = declared.params if declared is not None else args
            for source in self.forwarded[key]:
                edge = source, forwarded_args
                if edge not in visited:
                    visited.add(edge)
                    invocations[source].append(forwarded_args)
                    work.append(edge)
        for comp, params in self.params.items():
            for p in params:
                if p.is_children:
                    continue
                key = comp, p.name
                calls = invocations[key]
                handlers = self.connections[key]
                declared = self.declared_callbacks.get(key)
                if declared is not None:
                    # Resolve individual unsupported/unavailable annotations using concrete calls.
                    args = []
                    for i, t in enumerate(declared.params):
                        if not self.reg.is_resolved(t) and t.kind != "void":
                            t = self.infer_param(i, calls, handlers, key, warn)
                        args.append(t)
                    result.callbacks[key] = Signature(tuple(args), declared.result)
                elif calls or handlers or key in self.present_handlers:
                    arity = max(map(len, (*calls, *handlers)), default=0)
                    result.callbacks[key] = Signature(tuple(
                        self.infer_param(i, calls, handlers, key, warn) for i in range(arity)
                    ))
                else:
                    actual = self.prop_inputs[key]
                    default = self.prop_defaults.get(key)
                    if p.type_hint is not None and self.reg.is_resolved(p.type_hint):
                        t = p.type_hint
                        if (
                            default is not None and t.kind == "nullable"
                            and not self.model.components[comp].props_object_name
                            and t.absence == {"undefined"} and t.element_type is not None
                            and all(a.kind not in ("undefined", "nullable", "unknown") for a in actual)
                        ):
                            t = t.element_type
                        if t.kind == "float" and default is not None and default.kind == "int":
                            t = default
                    else:
                        t, ok = _merge_evidence(actual + ([default] if default is not None else []), self.reg)
                        if not ok:
                            warn(f"incompatible types supplied for prop '{p.name}' on '<{comp}>'", key)
                    if p.default_expr is not None and t.kind == "nullable":
                        t = IRType.nullable(t, "undefined")
                    result.props[key] = t
        for key, initializer in self.initializers.items():
            hint = self.state_hints.get(key)
            candidates = [initializer, *self.updates[key]]
            if hint is not None and not (hint.kind == "float" and initializer.kind == "int"):
                result.states[key] = hint
                continue
            if initializer.kind == "list" and not self.reg.is_resolved(initializer):
                candidates = [t for t in candidates if t.kind == "list" and self.reg.is_resolved(t)]
                t, ok = _merge_evidence(candidates, self.reg)
                if ok and self.reg.is_resolved(t):
                    result.states[key] = t
                    continue
            if initializer.kind != "list":
                t, ok = _merge_evidence(candidates, self.reg)
                if ok and (t.kind != "list" or initializer.kind == "list"):
                    result.states[key] = t
                    continue
            result.states[key] = initializer
        return result



    def infer_param(self, index, calls, handlers, key, warn) -> IRType:
        actual = [args[index] if index < len(args) else IRType("undefined") for args in calls]
        expected = [args[index] for args in handlers if index < len(args)]
        actual_t, ok = _merge_evidence(actual, self.reg, partial=True)
        handler_t, handler_ok = _merge_evidence(expected, self.reg)
        if not ok or not handler_ok:
            warn(f"incompatible types for callback '{key[1]}' parameter {index + 1} on '<{key[0]}>'", key)
            return IRType.unknown()
        if not self.reg.is_resolved(actual_t):
            if actual_t.kind in ("null", "undefined") and self.reg.is_resolved(handler_t):
                return IRType.nullable(handler_t, actual_t.kind)
            return handler_t if self.reg.is_resolved(handler_t) else actual_t
        # Use concrete invocation payloads. Handler declarations are checked directionally
        # when connected and may consume fewer arguments.
        return actual_t


def _position(span: SourceSpan | None) -> tuple[int, int]:
    return (span.line, span.column) if span else (0, 0)


def infer_react_types(
    model: ReactAppModel,
    params: dict[str, list[ReactPropParam]],
    registry: StructRegistry,
    constants: dict[str, Binding],
    warn: Callable[[str, Key], None],
) -> ReactTypes:
    declared = {
        (name, p.name): Signature(tuple(p.callback_param_types), p.callback_return_type)
        for name, props in params.items() for p in props if p.callback_param_types is not None
    }
    current = ReactTypes(callbacks=declared)
    seen: list[ReactTypes] = []
    while True:
        analysis = _TypePass(model, params, registry, constants, current, declared)
        analysis.root_inputs()
        for comp in model.components.values():
            analysis.run_component(comp)
        resolved = analysis.resolve(lambda *_: None)
        if resolved == current:
            return analysis.resolve(warn)
        if resolved in seen or len(seen) > 2 * (len(model.components) + sum(len(p) for p in params.values())):
            warn("reactive type inference did not converge", (model.root_component or "", ""))
            return analysis.resolve(warn)
        seen.append(current)
        current = resolved
