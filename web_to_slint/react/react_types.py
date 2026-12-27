"""Resolve types at React boundaries before constructing reactive declarations."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, fields, is_dataclass, replace
from typing import Callable

from ..ir import IRExpr, IRLiteralExpr, IRType, IRUnsupportedExpr, IRVarRefExpr
from ..javascript.expression_lowerer import JSLoweringEnv, contains_unsupported, lower_js_expr
from ..javascript.function_lowerer import FunctionCompiler
from ..javascript.script_ast import (
    JSArrayLiteral, JSArrowFunc, JSBinaryExpr, JSCallExpr, JSDestructVarDecl, JSFuncDecl,
    JSIdent, JSIfStmt, JSLiteral, JSMemberExpr, JSObjectLiteral, JSReturnStmt, JSSpreadElement,
    JSVarDecl, SourceSpan, static_member_key,
)
from ..javascript.struct_types import StructRegistry, bind_destructuring_pattern, narrow_ts_number_hint
from ..javascript.type_infer import unify_types
from .effect_model import effect_body
from .memo_model import lower_memo
from .react_ast import ReactAppModel, ReactComponentDef, ReactElementNode, ReactPropParam, ReactReducerHook, ReactStateHook
from .reducer_model import resolve_reducer_hook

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


def state_initializer(hook: ReactStateHook, env: JSLoweringEnv):
    expr = hook.initial_expr
    if env.collection_target and env.pure_functions is not None and env.pure_functions.lookup(expr, env):
        return JSCallExpr(expr, [], expr.span)
    return expr


class _TypePass:
    def __init__(self, model, params, registry, constants, previous, declared_callbacks, *, collection_target=False):
        self.model: ReactAppModel = model
        self.params: dict[str, list[ReactPropParam]] = params
        self.reg: StructRegistry = registry
        self.constants: dict[str, Binding] = constants
        self.previous: ReactTypes = previous
        self.declared_callbacks: dict[Key, Signature] = declared_callbacks
        self.collection_target: bool = collection_target
        self.prop_inputs: dict[Key, list[IRType]] = defaultdict(list)
        self.prop_defaults: dict[Key, IRType] = {}
        self.calls: dict[Key, list[tuple[IRType, ...]]] = defaultdict(list)
        self.connections: dict[Key, list[tuple[IRType, ...]]] = defaultdict(list)
        self.present_handlers: set[Key] = set()
        self.optional_calls: set[Key] = set()
        self.required_calls: set[Key] = set()
        self.forwarded: dict[Key, set[Key]] = defaultdict(set)
        self.initializers: dict[Key, IRType] = {}
        self.raw_initializers: dict[Key, IRType] = {}
        self.updates: dict[Key, list[IRType]] = defaultdict(list)
        self.state_hints: dict[Key, IRType] = {}
        self.active_helpers: set[str] = set()

    def typeof(self, expr, env: JSLoweringEnv, hint: str = "Object", expected: IRType | None = None) -> IRType:
        if expr is None or isinstance(expr, (ReactElementNode, JSArrowFunc)):
            return IRType.unknown()
        if isinstance(expr, JSArrayLiteral) and not expr.elements and expected is None:
            return IRType.list_of(IRType.unknown())
        silent_env = replace(env, diagnostics=[], seen_diagnostics=set()) if self.collection_target else env
        node, t = lower_js_expr(expr, silent_env, expected_type=expected, struct_hint=hint)
        if not contains_unsupported(node):
            return t
        if self.collection_target and isinstance(expr, JSCallExpr) and isinstance(expr.callee, JSMemberExpr):
            if static_member_key(expr.callee) == "concat":
                receiver = self.typeof(expr.callee.obj, silent_env, hint)
                if receiver.kind == "list" and receiver.element_type == IRType.unknown():
                    arguments = [self.typeof(arg, silent_env, hint) for arg in expr.args]
                    elem, compatible = _merge_evidence(
                        [t.element_type or IRType.unknown() if t.kind == "list" else t for t in arguments],
                        self.reg,
                    )
                    if compatible and all(t.kind != "unknown" for t in arguments) and self.reg.is_resolved(elem):
                        return IRType.list_of(elem)
        if self.collection_target and isinstance(expr, JSObjectLiteral) and expected is None:
            field_types: dict[str, IRType] = {}
            for k, v in expr.entries:
                if k is None or isinstance(v, JSSpreadElement):
                    return IRType.unknown()
                ft = self.typeof(v, silent_env, f"{hint}_{k}")
                if ft.kind == "unknown":
                    return IRType.unknown()
                field_types[k] = ft
            if field_types:
                return IRType.struct_ref(self.reg.register_inferred(hint, field_types))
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
            collection_target=self.collection_target,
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
            [*comp.state_hooks, *(comp.reducer_hooks if self.collection_target else ())],
            key=lambda h: _position(h.span),
        )
        hooks = iter(all_hooks)
        hook = next(hooks, None)
        # The separate AST lists retain source locations. Visit initializers and local
        # declarations in render order so useState can refer to earlier derived values.
        for stmt in [*comp.local_stmts, None]:
            while hook is not None and (stmt is None or _position(hook.span) <= _position(stmt.span)):
                key = comp.name, hook.state_name
                hint = None
                if isinstance(hook, ReactStateHook):
                    hint = hook.type_hint
                else:
                    resolved = resolve_reducer_hook(hook, comp, self.model)
                    if resolved is not None:
                        _, r_fn, _ = resolved
                        if r_fn.return_type is not None and r_fn.return_type.kind != "unknown":
                            hint = r_fn.return_type
                        elif r_fn.param_types and r_fn.param_types[0].kind != "unknown":
                            hint = r_fn.param_types[0]
                if hint is not None and self.reg.is_resolved(hint):
                    self.state_hints[key] = hint
                initial_expr = state_initializer(hook, env) if isinstance(hook, ReactStateHook) else hook.initial_expr
                t = self.typeof(initial_expr, env, hook.state_name, hint if hint and self.reg.is_resolved(hint) else None)
                if self.collection_target:
                    if isinstance(hook, ReactReducerHook) and t.kind == "unknown" and isinstance(hook.initial_expr, JSCallExpr):
                        t = self._probe_lazy_init(hook.initial_expr, hook.state_name, env)
                        self.raw_initializers[key] = t
                    elif hint is not None and self.reg.is_resolved(hint):
                        raw_t = self.typeof(initial_expr, env, hook.state_name, None)
                        if isinstance(hook, ReactReducerHook) and raw_t.kind == "unknown" and isinstance(hook.initial_expr, JSCallExpr):
                            raw_t = self._probe_lazy_init(hook.initial_expr, hook.state_name, env)
                        if raw_t.kind != "unknown":
                            self.raw_initializers[key] = raw_t
                            t = narrow_ts_number_hint(hint, raw_t, self.reg)
                self.initializers[key] = t
                default_state_t = t if (self.collection_target and t.kind != "unknown") else (hint or t)
                state_t = self.previous.states.get(key, default_state_t)
                env.local_exprs[hook.state_name] = (IRVarRefExpr("state", hook.state_name), state_t)
                hook = next(hooks, None)
            if stmt is not None:
                call = getattr(stmt, "init", None)
                if isinstance(call, JSCallExpr) and call.span in comp.memo_calls:
                    value = lower_memo(call, comp.memo_calls[call.span], env)
                    if isinstance(stmt, JSVarDecl):
                        memo_t = value[1]
                        needs_memo_probe = self.collection_target and memo_t.kind == "unknown" and (
                            any(not self.reg.is_resolved(t) for (c_name, _), t in self.initializers.items() if c_name == comp.name)
                            or any(
                                c_name != comp.name and not p.is_children
                                and (p.type_hint is None or not self.reg.is_resolved(p.type_hint))
                                and p.callback_param_types is None
                                for c_name, ps in self.params.items() for p in ps
                            )
                        )
                        if needs_memo_probe and call.args and isinstance(call.args[0], JSArrowFunc):
                            memo_body = call.args[0].body
                            if isinstance(memo_body, list):
                                memo_body = memo_body[0].value if len(memo_body) == 1 and isinstance(memo_body[0], JSReturnStmt) else None
                            if memo_body is not None:
                                memo_t = self.typeof(memo_body, env, stmt.name)
                        env.local_exprs[stmt.name] = (IRVarRefExpr("local", stmt.name), memo_t)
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
                reducer = (
                    next((h for h in comp.reducer_hooks if isinstance(value, JSIdent) and h.dispatch_name == value.name), None)
                    if self.collection_target else None
                )
                if fn is not None or setter is not None or reducer is not None or key in self.previous.callbacks or source in self.previous.callbacks:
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
                    elif reducer is not None:
                        self.present_handlers.add(key)
                        if expected:
                            self.connections[key].append((expected[0],))
                        else:
                            self.connections[key].append((IRType.unknown(),))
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
                    if self.collection_target and isinstance(arg.body, list) and len(arg.params) <= 1:
                        call_args = [JSIdent(setter.state_name, arg.span)] if arg.params else []
                        inferred = self.typeof(JSCallExpr(arg, call_args, arg.span), env, setter.state_name)
                        self.updates[state_key].append(inferred)
                    returns = [s.value for s in arg.body if isinstance(s, JSReturnStmt)] if isinstance(arg.body, list) else [arg.body]
                    self.updates[state_key].extend(self.state_update(v, scoped, setter.state_name) for v in returns)
                else:
                    self.constrain_argument(arg, env.local_exprs[setter.state_name][1], env)
                    self.updates[state_key].append(self.state_update(arg, env, setter.state_name))
            reducer = (
                next((h for h in comp.reducer_hooks if h.dispatch_name == callee.name), None)
                if self.collection_target else None
            )
            if reducer is not None and expr.args:
                state_key = comp.name, reducer.state_name
                resolved = resolve_reducer_hook(reducer, comp, self.model)
                if resolved is not None and (self.collection_target or state_key not in self.state_hints):
                    name, r_fn, owner_file = resolved
                    self._probe_reducer_updates(state_key, reducer.state_name, name, r_fn, owner_file, expr.args[0], comp, env)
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
        # Forward actual invocations in the dual target so annotations cannot
        # hide integer payloads behind a Slint float signature.
        invocations = defaultdict(list, {key: list(calls) for key, calls in self.calls.items()})
        work = [(key, args) for key, calls in invocations.items() for args in calls]
        visited = set(work)
        while work:
            key, args = work.pop()
            declared = self.declared_callbacks.get(key)
            forwarded_args = declared.params if declared is not None and not self.collection_target else args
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
                        elif self.collection_target and calls and all(
                            i < len(call) and (self.reg.is_resolved(call[i]) or call[i].kind in ("null", "undefined"))
                            for call in calls
                        ):
                            actual, ok = _merge_evidence([call[i] for call in calls], self.reg)
                            if ok:
                                t = narrow_ts_number_hint(t, actual, self.reg)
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
                        if self.collection_target:
                            concrete, ok = _merge_evidence(actual + ([default] if default is not None else []), self.reg)
                            if ok:
                                t = narrow_ts_number_hint(t, concrete, self.reg)
                        elif t.kind == "float" and default is not None and default.kind == "int":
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
                if self.collection_target:
                    init_ev = (
                        [self.raw_initializers[key]]
                        if key in self.raw_initializers
                        else ([initializer] if initializer != hint else [])
                    )
                    concrete, ok = _merge_evidence(
                        init_ev + list(self.updates[key]), self.reg
                    )
                    if ok and concrete.kind != "unknown":
                        narrowed = narrow_ts_number_hint(hint, concrete, self.reg)
                        if narrowed != hint:
                            result.states[key] = narrowed
                            continue
                result.states[key] = hint
                continue
            if initializer.kind == "list" and not self.reg.is_resolved(initializer):
                candidates = [t for t in candidates if t.kind == "list" and self.reg.is_resolved(t)]
                t, ok = _merge_evidence(candidates, self.reg)
                if ok and self.reg.is_resolved(t):
                    result.states[key] = t
                    continue
            if initializer.kind != "list" or self.collection_target:
                t, ok = _merge_evidence(candidates, self.reg)
                if ok and (t.kind != "list" or initializer.kind == "list"):
                    result.states[key] = t
                    continue
            result.states[key] = initializer
        return result

    def _probe_lazy_init(self, call: JSCallExpr, state_name: str, env: JSLoweringEnv, _depth: int = 0) -> IRType:
        """Probe a lazy useReducer initializer return shape when fields start null/undefined."""
        if _depth > 4:
            return IRType.unknown()
        silent = replace(env, diagnostics=[], seen_diagnostics=set())
        target = silent.pure_functions.lookup(call.callee, silent) if silent.pure_functions else None
        if target is None:
            return IRType.unknown()
        _, fn, _ = target
        owner_file = fn.span.file if fn.span and fn.span.file in self.model.function_modules else env.module_id
        i_env = replace(silent, local_exprs=dict(silent.local_exprs), module_id=owner_file)
        for p_name, arg in zip(fn.params, call.args):
            at = self.typeof(arg, env, p_name)
            if at.kind != "unknown":
                i_env.local_exprs[p_name] = (IRVarRefExpr("event", p_name), at)
        def _probe_ret(v: JSExpr) -> IRType:
            vt = self.typeof(v, i_env, state_name)
            if vt.kind == "unknown" and isinstance(v, JSCallExpr):
                vt = self._probe_lazy_init(v, state_name, i_env, _depth + 1)
            return vt
        if isinstance(fn.body, list):
            rets = [st.value for st in fn.body if isinstance(st, JSReturnStmt) and st.value is not None]
            if not rets:
                return IRType.unknown()
            ev = [t for t in (_probe_ret(v) for v in rets) if t.kind != "unknown"]
            if not ev:
                return IRType.unknown()
            merged, ok = _merge_evidence(ev, self.reg)
            return merged if ok else IRType.unknown()
        return _probe_ret(fn.body)

    def _probe_reducer_updates(self, state_key, state_name, name, fn, owner_file, action_expr, comp, env):
        """Extract return evidence before imposing the current state schema."""
        from ..javascript.script_ast import JSSwitchStmt

        state_ref = IRVarRefExpr("state", state_name)
        state_type = self.previous.states.get(state_key, self.initializers.get(state_key, IRType.unknown()))
        compiler = env.pure_functions
        if compiler is not None and self.reg.is_resolved(state_type):
            probe = replace(env, diagnostics=[], seen_diagnostics=set())
            local = isinstance(fn, JSArrowFunc) or comp.helpers.get(name) is fn
            value, t = compiler.call_reducer(
                name, fn, owner_file, state_ref, state_type, action_expr, probe, action_expr.span,
                closure=compiler._render_frame(probe) if local else None,
            )
            if not contains_unsupported(value):
                self.updates[state_key].append(t)
                return

        # A partially resolved initial shape (for example a null field)
        # can still provide known fields for an update that resolves the rest.
        comp_file = comp.span.file if comp.span else self.model.entry_module
        r_env = replace(
            env,
            local_exprs=dict(env.local_exprs),
            module_id=owner_file or comp_file,
            diagnostics=[],
            seen_diagnostics=set(),
        )
        if fn.params:
            r_env.local_exprs[fn.params[0]] = (state_ref, state_type)
        if len(fn.params) >= 2 and fn.params[1]:
            r_env.local_exprs.pop(fn.params[1], None)
        if isinstance(action_expr, JSObjectLiteral) and len(fn.params) >= 2 and fn.params[1]:
            r_env.virtual_objects = set(r_env.virtual_objects) | {fn.params[1]}
            r_env.object_bindings = {bk: bv for bk, bv in r_env.object_bindings.items() if bk[0] != fn.params[1]}
            for k, v in action_expr.entries:
                if k is None or isinstance(v, JSSpreadElement):
                    continue
                vt = self.typeof(v, env, f"Action_{k}")
                if vt.kind != "unknown":
                    if isinstance(v, JSLiteral) and v.kind in ("int", "float", "string", "bool"):
                        r_env.object_bindings[(fn.params[1], k)] = (IRLiteralExpr(v.value, vt), vt)
                    elif vt.kind in ("null", "undefined"):
                        r_env.object_bindings[(fn.params[1], k)] = (IRLiteralExpr(None, vt), vt)
                    else:
                        r_env.object_bindings[(fn.params[1], k)] = (IRVarRefExpr("event", f"a_{k}"), vt)
                else:
                    r_env.object_bindings[(fn.params[1], k)] = (
                        IRUnsupportedExpr(k, "unresolved action field", vt, reported=True), vt,
                    )
        elif len(fn.params) >= 2 and fn.params[1]:
            at = self.typeof(action_expr, env, "Action")
            if at.kind != "unknown":
                r_env.local_exprs[fn.params[1]] = (IRVarRefExpr("event", "a"), at)

        def collect_returns(stmts, cur_env):
            from ..javascript.expression_lowerer import _is_static_scalar, _static_strict_eq, is_static_truthy, try_eval_static
            from .reducer_model import gather_switch_case_stmts

            for idx, st in enumerate(stmts):
                if isinstance(st, JSReturnStmt) and st.value is not None:
                    if not (isinstance(st.value, JSIdent) and fn.params and st.value.name == fn.params[0]):
                        rt = self.typeof(st.value, cur_env, state_name)
                        if rt.kind != "unknown":
                            self.updates[state_key].append(rt)
                    return True
                elif isinstance(st, JSIfStmt):
                    known, test = try_eval_static(st.test, cur_env)
                    if known:
                        if collect_returns(st.consequent if is_static_truthy(test) else st.alternate, cur_env):
                            return True
                    else:
                        yes = collect_returns(st.consequent, cur_env)
                        no = collect_returns(st.alternate, cur_env)
                        if yes and no:
                            return True
                elif isinstance(st, JSSwitchStmt):
                    disc_ok, disc_val = try_eval_static(st.discriminant, cur_env)
                    case_statics = [
                        try_eval_static(c.test, cur_env) if c.test is not None else (True, None)
                        for c in st.cases
                    ]
                    if (
                        disc_ok
                        and _is_static_scalar(disc_val)
                        and all(ok and (c.test is None or _is_static_scalar(v)) for c, (ok, v) in zip(st.cases, case_statics))
                    ):
                        match_idx = None
                        default_idx = None
                        for c_i, c in enumerate(st.cases):
                            if c.test is None:
                                if default_idx is None:
                                    default_idx = c_i
                            elif _static_strict_eq(disc_val, case_statics[c_i][1]):
                                match_idx = c_i
                                break
                        chosen = match_idx if match_idx is not None else default_idx
                        if chosen is not None:
                            try:
                                return collect_returns(gather_switch_case_stmts(st.cases, chosen) + stmts[idx + 1:], cur_env)
                            except Exception:
                                pass
                        return False
                    for c in st.cases:
                        collect_returns(c.body, cur_env)
                elif isinstance(st, JSVarDecl) and st.init is not None:
                    vt = self.typeof(st.init, cur_env, st.name)
                    if vt.kind != "unknown":
                        cur_env = replace(cur_env, local_exprs={**cur_env.local_exprs, st.name: (IRVarRefExpr("local", st.name), vt)})
            return False

        if isinstance(fn.body, list):
            collect_returns(fn.body, r_env)
        else:
            rt = self.typeof(fn.body, r_env, state_name)
            if rt.kind != "unknown":
                self.updates[state_key].append(rt)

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
    *,
    collection_target: bool = False,
) -> ReactTypes:
    declared = {
        (name, p.name): Signature(tuple(p.callback_param_types), p.callback_return_type)
        for name, props in params.items() for p in props if p.callback_param_types is not None
    }
    current = ReactTypes(callbacks=declared)
    seen: list[ReactTypes] = []
    while True:
        analysis = _TypePass(model, params, registry, constants, current, declared, collection_target=collection_target)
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
