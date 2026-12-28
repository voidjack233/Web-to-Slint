"""Lower statically resolved JS calls to specialized native pure functions."""

from __future__ import annotations

from dataclasses import dataclass, field, fields, is_dataclass, replace

from ..ir import (
    IRAction, IRBinaryExpr, IRCallExpr, IRCollectionExpr, IRExpr, IRIndexExpr, IRJsonParseExpr, IRForOfAction, IRFunctionDecl, IRIfAction,
    IRLetAction, IRLetValueExpr, IRListLiteralExpr, IRLocalCollectionAction, IRLiteralExpr, IRReturnAction, IRSetLocalAction,
    IRStructLiteralExpr, IRTernaryExpr, IRTryCatchAction, IRType, IRUnaryExpr, IRUnsupportedExpr, IRVarRefExpr,
)
from .expression_lowerer import (
    DATE_MUTATOR_BUILTINS, JSLoweringEnv, _is_static_scalar, _static_strict_eq, _ternary_scopes,
    contains_unsupported, is_static_truthy, js_property_path, lower_js_condition, lower_js_expr, try_eval_static,
)
from .local_collections import escapes, mutation_root, nodes, record_target, writes_in
from .module_scope import Function, ModuleScope, resolve_binding
from .function_reads import free_identifiers, scalar_reader
from .script_ast import (
    JS_UNDEFINED, JSArrayLiteral, JSArrayPattern, JSArrowFunc, JSAssignExpr, JSBinaryExpr, JSCallExpr,
    JSDestructVarDecl, JSExpr, JSExprStmt, JSForOfStmt, JSFuncDecl, JSIdent, JSIfStmt, JSLiteral, JSMemberExpr,
    JSNewExpr, JSObjectLiteral, JSObjectPattern, JSReturnStmt, JSSpreadElement, JSStmt, JSSwitchStmt,
    JSTernaryExpr, JSTryStmt, JSUnaryExpr, JSUpdateExpr, JSUnsupportedStmt, JSVarDecl, SourceSpan, pattern_names,
    static_member_key,
)
from .struct_types import StructRegistry, coerce_value, field_expr, narrow_ts_number_hint, nullable_value
from .type_infer import unify_types

Binding = tuple[IRExpr, IRType]
_NOT_STATIC = object()


def reachable_functions(declarations: list[IRFunctionDecl], roots) -> list[IRFunctionDecl]:
    if not declarations:
        return []
    by_name = {fn.name: fn for fn in declarations}
    seen: set[str] = set()

    def visit(value) -> None:
        if isinstance(value, IRCallExpr) and value.callee in by_name and value.callee not in seen:
            seen.add(value.callee)
            visit(by_name[value.callee].body)
        if isinstance(value, dict):
            for child in value.values():
                visit(child)
        elif isinstance(value, (list, tuple)):
            for child in value:
                visit(child)
        elif is_dataclass(value):
            for f in fields(value):
                visit(getattr(value, f.name))

    visit(roots)
    return [fn for fn in declarations if fn.name in seen]


class _UnsupportedFunction(Exception):
    pass


@dataclass
class FunctionFrame:
    env: JSLoweringEnv
    functions: dict[str, tuple[Function, FunctionFrame]] = field(default_factory=dict)


@dataclass
class _FunctionBody:
    bindings: dict[tuple[str, str], IRType] = field(default_factory=dict)
    returns: list[tuple[IRReturnAction, IRType]] = field(default_factory=list)
    mutable_locals: dict[str, IRType] = field(default_factory=dict)
    owned_collections: set[str] = field(default_factory=set)
    owned_record_rows: set[str] = field(default_factory=set)
    date_locals: dict[str, str] = field(default_factory=dict)
    aliased_dates: set[str] = field(default_factory=set)


def _static_ir(value: IRExpr) -> object:
    if isinstance(value, IRLiteralExpr):
        return JS_UNDEFINED if value.value_type.kind == "undefined" else value.value
    if isinstance(value, IRStructLiteralExpr):
        if value.struct_name == "":
            tag = value.fields.get("tag")
            if isinstance(tag, IRLiteralExpr):
                if tag.value == 0:
                    return JS_UNDEFINED
                if tag.value == 1:
                    return None
                if tag.value == 2:
                    return _static_ir(value.fields["value"])
            return _NOT_STATIC
        if any(not isinstance(flag, IRLiteralExpr) for flag in value.presence.values()):
            return _NOT_STATIC
        result = {
            key: _static_ir(expr) for key, expr in value.fields.items()
            if key not in value.presence or value.presence[key].value
        }
        return result if all(v is not _NOT_STATIC for v in result.values()) else _NOT_STATIC
    if isinstance(value, IRListLiteralExpr):
        result = [_static_ir(item) for item in value.items]
        return result if all(v is not _NOT_STATIC for v in result) else _NOT_STATIC
    return _NOT_STATIC


def _simple_argument(expr: JSExpr) -> bool:
    if isinstance(expr, (JSIdent, JSLiteral)):
        return True
    if isinstance(expr, JSBinaryExpr):
        return _simple_argument(expr.left) and _simple_argument(expr.right)
    if isinstance(expr, JSUnaryExpr):
        return expr.op in ("+", "-", "!") and _simple_argument(expr.arg)
    if isinstance(expr, JSCallExpr) and isinstance(expr.callee, JSMemberExpr):
        obj = expr.callee.obj
        return (
            isinstance(obj, JSIdent) and obj.name == "Math"
            and static_member_key(expr.callee) in ("min", "max", "abs", "floor", "ceil", "round")
            and all(_simple_argument(arg) for arg in expr.args)
        )
    return False


def _written_locals(node):
    if isinstance(node, (JSArrowFunc, JSFuncDecl)):
        return
    if isinstance(node, (JSAssignExpr, JSUpdateExpr)):
        target = node.left if isinstance(node, JSAssignExpr) else node.arg
        if isinstance(target, JSIdent):
            yield target.name
    if isinstance(node, (list, tuple)):
        for value in node:
            yield from _written_locals(value)
    elif is_dataclass(node) and not isinstance(node, (IRType, SourceSpan)):
        for f in fields(node):
            yield from _written_locals(getattr(node, f.name))


def _is_json_parse(expr):
    return (
        isinstance(expr, JSCallExpr) and isinstance(expr.callee, JSMemberExpr)
        and isinstance(expr.callee.obj, JSIdent) and expr.callee.obj.name == "JSON"
        and static_member_key(expr.callee) == "parse"
    )


def _inspects_presence(statements, name):
    for node in nodes(statements):
        if isinstance(node, JSSpreadElement) and isinstance(node.argument, JSIdent) and node.argument.name == name:
            return True
        if isinstance(node, JSCallExpr) and node.args and isinstance(node.callee, JSMemberExpr):
            receiver, key = node.callee.obj, static_member_key(node.callee)
            if isinstance(receiver, JSIdent) and (receiver.name, key) in (("Object", "hasOwn"), ("JSON", "stringify")):
                arg = node.args[0]
                if isinstance(arg, JSIdent) and arg.name == name:
                    return True
    return False


def _inspects_json(statements, name):
    inspected = False
    written = False

    def visit(node):
        nonlocal inspected, written
        candidate = None
        if isinstance(node, (JSAssignExpr, JSUpdateExpr)):
            path = js_property_path(node.left if isinstance(node, JSAssignExpr) else node.arg)
            written |= path is not None and path[0] == name
        if isinstance(node, JSUnaryExpr) and node.op == "typeof":
            candidate = node.arg
        elif isinstance(node, JSCallExpr) and isinstance(node.callee, JSMemberExpr):
            callee = node.callee
            if isinstance(callee.obj, JSIdent) and (
                (callee.obj.name, static_member_key(callee), len(node.args)) in (
                    ("Array", "isArray", 1), ("Object", "hasOwn", 2),
                )
            ):
                candidate = node.args[0]
        elif isinstance(node, JSBinaryExpr) and node.op == "in":
            candidate = node.right
        path = js_property_path(candidate)
        inspected |= path is not None and path[0] == name
        if isinstance(node, (list, tuple)):
            for item in node:
                visit(item)
        elif is_dataclass(node) and not isinstance(node, (SourceSpan, IRType)):
            for fld in fields(node):
                visit(getattr(node, fld.name))

    visit(statements)
    return inspected and not written


class FunctionCompiler:
    def __init__(
        self, modules: dict[str, ModuleScope], registry: StructRegistry,
        component_functions: dict[str, Function] | None = None,
    ) -> None:
        self.modules = modules
        self.registry = registry
        self.component_functions = component_functions or {}
        self.declarations: list[IRFunctionDecl] = []
        self.references: dict[tuple[str, str], IRType] = {}
        self.active_functions: set[int] = set()
        self.active_constants: set[tuple[str, str]] = set()
        self.specializations: dict[tuple, tuple[Binding, list[IRExpr]]] = {}
        self.serial = 0

    def _name(self, prefix: str) -> str:
        self.serial += 1
        return f"{prefix}-{self.serial}"

    @staticmethod
    def _fail(env: JSLoweringEnv, span: SourceSpan, message: str):
        env.diag("warning", message, span)
        raise _UnsupportedFunction(message)

    @staticmethod
    def _unsupported(name: str, reason: str) -> Binding:
        t = IRType.unknown()
        return IRUnsupportedExpr(name, reason, t, reported=True), t

    def _reference(self, expr: IRExpr, t: IRType) -> None:
        if isinstance(expr, IRVarRefExpr) and not expr.field_path:
            self.references.setdefault((expr.scope, expr.name), t)

    def _module_target(self, expr: JSExpr, env: JSLoweringEnv) -> tuple[str, str] | None:
        if env.module_id is None:
            return None
        if isinstance(expr, JSIdent) and expr.name not in env.unsupported_locals and (
            expr.name not in env.local_exprs
            or isinstance(env.local_exprs[expr.name][0], IRVarRefExpr)
            and env.local_exprs[expr.name][0].scope == "const"
        ):
            return resolve_binding(self.modules, env.module_id, expr.name)
        if isinstance(expr, JSMemberExpr) and isinstance(expr.obj, JSIdent) and expr.obj.name not in env.local_exprs:
            key = static_member_key(expr)
            if key is not None and not any(obj == expr.obj.name for obj, _ in env.object_bindings):
                return resolve_binding(self.modules, env.module_id, expr.obj.name, key)
        return None

    def shadows_builtin(self, name: str, env: JSLoweringEnv) -> bool:
        if name in env.local_exprs or name in env.unsupported_locals:
            return True
        if env.function_frame is not None and name in env.function_frame.functions:
            return True
        scope = self.modules.get(env.module_id or "")
        return scope is not None and (
            name in scope.imports or name in scope.functions or name in scope.constants or name in scope.mutable
        )

    def _module_env(self, caller: JSLoweringEnv, module_id: str) -> JSLoweringEnv:
        return JSLoweringEnv(
            struct_registry=self.registry, diagnostics=caller.diagnostics,
            seen_diagnostics=caller.seen_diagnostics, js_registry=caller.js_registry,
            pure_functions=self, module_id=module_id, strict_pure=True,
            collection_target=caller.collection_target, closed_action_structs=caller.closed_action_structs,
            inspect_presence=caller.inspect_presence,
        )

    def constant(self, expr: JSExpr, env: JSLoweringEnv, *, static: bool = False):
        key = self._module_target(expr, env)
        if key is None:
            return (False, None) if static else None
        owner, name = key
        scope = self.modules[owner]
        if name in scope.mutable:
            if static:
                return False, None
            env.diag("warning", f"mutable module binding '{name}' is unsupported in a pure function", expr.span)
            return self._unsupported(name, "mutable module binding")
        value = scope.constants.get(name)
        if value is None:
            return (False, None) if static else None
        if key in self.active_constants:
            if static:
                return False, None
            env.diag("warning", f"cyclic module constant '{name}' cannot be evaluated", expr.span)
            return self._unsupported(name, "cyclic module constant")
        self.active_constants.add(key)
        try:
            module_env = self._module_env(env, owner)
            if static:
                return try_eval_static(value, module_env)
            return lower_js_expr(value, module_env, struct_hint=name)
        finally:
            self.active_constants.remove(key)

    def _render_frame(self, env: JSLoweringEnv) -> FunctionFrame:
        values = env.render_bindings if env.render_bindings is not None else env.local_exprs
        captured = {name: value for name, value in values.items()
                    if not (isinstance(value[0], IRVarRefExpr) and value[0].scope == "const")}
        scoped = replace(self._module_env(env, env.module_id or ""), local_exprs=captured,
                         object_bindings=dict(env.object_bindings), unsupported_locals=set(env.unsupported_locals))
        frame = FunctionFrame(scoped)
        frame.functions.update({name: (fn, frame) for name, fn in self.component_functions.items()})
        scoped.function_frame = frame
        return frame

    def lookup(self, expr: JSExpr, env: JSLoweringEnv) -> tuple[str, Function, FunctionFrame | None] | None:
        if isinstance(expr, JSArrowFunc):
            return "inline", expr, env.function_frame or self._render_frame(env)
        if isinstance(expr, JSIdent) and expr.name not in env.local_exprs and expr.name not in env.unsupported_locals:
            name = expr.name
            if env.function_frame is not None:
                closure = env.function_frame.functions.get(name)
                if closure is not None:
                    return name, closure[0], closure[1]
            elif not env.strict_pure and name in self.component_functions:
                return name, self.component_functions[name], self._render_frame(env)
        key = self._module_target(expr, env)
        if key is not None:
            owner, name = key
            fn = self.modules[owner].functions.get(name)
            if fn is not None:
                return name, fn, None
        return None

    def call(self, expr: JSCallExpr, env: JSLoweringEnv, expected: IRType | None, *, row_guards=()) -> Binding | None:
        target = self.lookup(expr.callee, env)
        if target is None:
            return None
        name, fn, closure = target
        if (
            env.legacy_inline_functions and isinstance(expr.callee, JSIdent)
            and env.functions.get(expr.callee.name) is fn
            and scalar_reader(fn, set(env.const_vars) | set(env.static_values))
            and len(expr.args) == len(fn.params)
            and all(_simple_argument(arg) for arg in expr.args)
            and (not isinstance(fn.body, list) or len(fn.body) == 1 and isinstance(fn.body[0], JSReturnStmt))
        ):
            return None
        if id(fn) in self.active_functions:
            env.diag("warning", f"recursive call to '{name}()' is unsupported", expr.span)
            return self._unsupported(name, "recursive pure function")
        try:
            args = self._arguments(fn, expr, env)
            self.active_functions.add(id(fn))
            try:
                return self._lower_call(name, fn, closure, expr, env, expected, args, row_guards)
            finally:
                self.active_functions.remove(id(fn))
        except _UnsupportedFunction as exc:
            env.diag("warning", f"could not translate pure function '{name}()': {exc}", expr.span)
            return self._unsupported(name, str(exc))

    def _arguments(self, fn: Function, call: JSCallExpr, caller: JSLoweringEnv) -> list:
        if fn.variadic:
            self._fail(caller, fn.span, "variadic function parameters are unsupported")
        args = []
        for index, arg in enumerate(call.args):
            hint = fn.param_types[index] if index < len(fn.param_types) else None
            payload = hint.element_type if hint is not None and hint.kind == "nullable" else hint
            if payload is not None and not self.registry.is_resolved(payload):
                payload = None
            if payload is None and isinstance(arg, JSObjectLiteral) and not arg.entries:
                payload = IRType.struct_ref(self.registry.register_inferred("EmptyObject", {}))
            value, t = self._annotated_value(arg, caller, payload)
            if contains_unsupported(value):
                self._fail(caller, arg.span, f"argument {index + 1} cannot be evaluated as a pure value")
            known, static = try_eval_static(arg, caller)
            args.append((value, t, static if known else _static_ir(value)))
        return args

    def _lower_call(self, name, fn, closure, call, caller, expected, args, row_guards) -> Binding:
        for expr, t in [*caller.local_exprs.values(), *caller.object_bindings.values()]:
            self._reference(expr, t)

        module_id = fn.span.file if fn.span.file in self.modules else caller.module_id or ""
        env = self._module_env(caller, module_id)
        if caller.legacy_inline_functions and module_id == caller.module_id:
            for captured, t in caller.state_vars.items():
                ref = IRVarRefExpr("state", captured)
                env.local_exprs[captured] = (ref, t)
                self._reference(ref, t)
        captures = ()
        if closure is not None:
            env = replace(env, local_exprs=dict(closure.env.local_exprs),
                          object_bindings=dict(closure.env.object_bindings),
                          static_values=dict(closure.env.static_values),
                          unsupported_locals=set(closure.env.unsupported_locals))
            captures = (
                repr(sorted(env.local_exprs.items())), repr(sorted(env.object_bindings.items())),
                repr(sorted(env.static_values.items())), frozenset(env.unsupported_locals),
                tuple(sorted((key, id(f)) for key, (f, _) in closure.functions.items())),
            )
        frame = FunctionFrame(env, dict(closure.functions) if closure is not None else {})
        env.function_frame = frame
        key = (id(fn), captures, tuple((t, repr(static)) for _, t, static in args), expected, env.collection_target, row_guards, env.closed_action_structs, env.inspect_presence)
        cached = self.specializations.get(key)
        if cached is not None:
            result, captured_args = cached
            if isinstance(result[0], IRCallExpr):
                return IRCallExpr(result[0].callee, [
                    *(value for value, t, _ in args if t.kind not in ("null", "undefined")),
                    *captured_args,
                ]), result[1]
            return result

        body = _FunctionBody()
        params: list[tuple[str, IRType]] = []
        explicit_args: list[IRExpr] = []
        actions: list[IRAction] = []
        defaults = dict(fn.param_defaults)
        patterns = dict(fn.param_patterns)
        names = set(fn.params)
        for pattern in patterns.values():
            names.update(pattern_names(pattern))
        env.unsupported_locals.update(names)
        for param in names:
            env.local_exprs.pop(param, None)
            env.static_values.pop(param, None)

        for i in range(max(len(args), len(fn.params))):
            value, t, static = args[i] if i < len(args) else (
                IRLiteralExpr(None, IRType("undefined")), IRType("undefined"), JS_UNDEFINED
            )
            if t.kind not in ("null", "undefined"):
                if not self.registry.is_resolved(t):
                    self._fail(caller, call.span, f"unresolved type for function argument {i + 1}")
                param_id = self._name("parameter")
                params.append((param_id, t))
                explicit_args.append(value)
                ref = IRVarRefExpr("event", param_id)
                body.bindings[("event", param_id)] = t
                self.references[("event", param_id)] = t
                value = ref
            if i >= len(fn.params):
                continue
            if i in defaults:
                original = t
                value, t = self._default(value, t, defaults[i], env)
                if original.kind == "undefined" or "undefined" in original.absence:
                    static = _static_ir(value)
            hinted = fn.param_types[i] if i < len(fn.param_types) else None
            if hinted is not None and self.registry.is_resolved(hinted):
                if coerce_value(value, t, hinted, self.registry) is None:
                    self._fail(caller, call.span, f"argument {i + 1} has type '{t}', expected '{hinted}'")
            if i in patterns:
                self._bind_pattern(patterns[i], value, t, static, env, actions, body)
            else:
                self._bind(fn.params[i], value, t, static, env, actions, body, store=i in defaults)

        if row_guards and fn.params and 0 not in patterns and args and args[0][1].kind == "json":
            first = fn.params[0]
            env.json_narrowing.update({(first, *path): t for path, t in row_guards})

        hint = fn.return_type if fn.return_type is not None and self.registry.is_resolved(fn.return_type) else None
        context = hint or expected
        if isinstance(fn.body, list):
            statements, exited = self._block(fn.body, frame, body, context, nested=False)
            actions.extend(statements)
            if not exited:
                self._return(None, env, actions, body, context)
        else:
            self._return(fn.body, env, actions, body, context)

        if hint is None:
            return_type = self._return_type(body, expected, env, fn.span)
        elif env.collection_target and hint.kind in ("float", "struct", "nullable", "list", "record"):
            concrete = self._return_type(body, hint, env, fn.span)
            return_type = narrow_ts_number_hint(hint, concrete, self.registry)
        else:
            return_type = hint
        if fn.return_type == IRType.void() and return_type.kind != "undefined":
            self._fail(env, fn.span, f"function declared void returns '{return_type}'")
        if return_type.kind in ("null", "undefined"):
            result = (IRLiteralExpr(None, return_type), return_type)
            self.specializations[key] = (result, [])
            return result
        if not self.registry.is_resolved(return_type, allow_undefined_fields=env.inspect_presence):
            self._fail(env, fn.span, f"function has unresolved return type '{return_type}'")
        for action, t in body.returns:
            converted = coerce_value(action.value, t, return_type, self.registry)
            if converted is None:
                self._fail(env, fn.span, f"incompatible return type '{t}', expected '{return_type}'")
            action.value = converted

        result, captured_args = self._emit(name, params, explicit_args, actions, return_type, body, env, fn.span)
        self.specializations[key] = (result, captured_args)
        return result

    def call_reducer(
        self,
        name: str,
        fn: Function,
        owner_file: str | None,
        state_ir: IRExpr,
        state_t: IRType,
        action_expr: JSExpr,
        caller: JSLoweringEnv,
        span: SourceSpan,
        *,
        closure: FunctionFrame | None = None,
        expected: IRType | None = None,
    ) -> Binding:
        """Specialize a reducer call for a concrete action expression."""
        if id(fn) in self.active_functions:
            caller.diag("warning", f"recursive call to reducer '{name}()' is unsupported", span)
            return self._unsupported(name, "recursive reducer")
        if fn.variadic or not (1 <= len(fn.params) <= 2):
            caller.diag("warning", f"could not translate reducer '{name}()': reducer must accept (state, action)", span)
            return self._unsupported(name, "invalid reducer signature")
        try:
            self.active_functions.add(id(fn))
            try:
                return self._lower_reducer_call(
                    name, fn, owner_file, state_ir, state_t, action_expr, caller, span, closure, expected
                )
            finally:
                self.active_functions.remove(id(fn))
        except _UnsupportedFunction as exc:
            caller.diag("warning", f"could not translate reducer '{name}()': {exc}", span)
            return self._unsupported(name, str(exc))

    def _lower_reducer_call(
        self,
        name: str,
        fn: Function,
        owner_file: str | None,
        state_ir: IRExpr,
        state_t: IRType,
        action_expr: JSExpr,
        caller: JSLoweringEnv,
        span: SourceSpan,
        closure: FunctionFrame | None,
        expected: IRType | None,
    ) -> Binding:
        for expr, t in [*caller.local_exprs.values(), *caller.object_bindings.values()]:
            self._reference(expr, t)
        if not self.registry.is_resolved(state_t):
            self._fail(caller, span, f"unresolved reducer state type '{state_t}'")

        target_module = owner_file if owner_file in self.modules else (
            fn.span.file if fn.span and fn.span.file in self.modules else caller.module_id or ""
        )
        env = self._module_env(caller, target_module)
        captures = ()
        if closure is not None:
            env = replace(
                env,
                local_exprs=dict(closure.env.local_exprs),
                object_bindings=dict(closure.env.object_bindings),
                static_values=dict(closure.env.static_values),
                unsupported_locals=set(closure.env.unsupported_locals),
            )
            captures = (
                repr(sorted(env.local_exprs.items())),
                repr(sorted(env.object_bindings.items())),
                repr(sorted(env.static_values.items())),
                frozenset(env.unsupported_locals),
                tuple(sorted((k, id(f)) for k, (f, _) in closure.functions.items())),
            )
        frame = FunctionFrame(env, dict(closure.functions) if closure is not None else {})
        env.function_frame = frame

        # Evaluate action expression (object literal vs whole value) in caller's render-snapshot env.
        is_obj_action = isinstance(action_expr, JSObjectLiteral)
        action_fields: dict[str, tuple[IRExpr, IRType, object]] = {}
        whole_action: tuple[IRExpr, IRType, object] | None = None
        field_order: tuple[str, ...] = ()
        if is_obj_action:
            for k, v_expr in action_expr.entries:
                if k is None or isinstance(v_expr, JSSpreadElement):
                    self._fail(caller, action_expr.span, "unsupported action expression (spread or computed key)")
                if k in action_fields:
                    self._fail(caller, v_expr.span, "duplicate action fields are unsupported")
                literal_env = replace(caller, strict_pure=True) if caller.collection_target else caller
                val, vt = lower_js_expr(v_expr, literal_env, struct_hint=f"Action_{k}")
                if contains_unsupported(val):
                    self._fail(caller, v_expr.span, f"action field '{k}' cannot be evaluated as a pure value")
                known, st_val = try_eval_static(v_expr, caller)
                action_fields[k] = (val, vt, st_val if known else _static_ir(val))
                if env.collection_target and isinstance(v_expr, JSObjectLiteral):
                    env.closed_action_structs |= frozenset(
                        node.struct_name for node in nodes(val)
                        if isinstance(node, IRStructLiteralExpr) and node.struct_name
                    )
            sequence_sensitive = env.collection_target and any(
                isinstance(node, (IRCallExpr, IRCollectionExpr, IRJsonParseExpr, IRLetValueExpr,
                                  IRIndexExpr, IRBinaryExpr, IRUnaryExpr))
                for value, _, _ in action_fields.values() for node in nodes(value)
            )
            field_order = tuple(action_fields) if sequence_sensitive else tuple(sorted(action_fields))
            action_key = ("obj", tuple((k, action_fields[k][1], repr(action_fields[k][2])) for k in field_order))
        else:
            val, vt = lower_js_expr(action_expr, caller, struct_hint="Action")
            if contains_unsupported(val):
                self._fail(caller, action_expr.span, "unsupported action expression")
            known, st_val = try_eval_static(action_expr, caller)
            whole_action = (val, vt, st_val if known else _static_ir(val))
            action_key = ("val", vt, repr(whole_action[2]))

        key = (id(fn), "reducer", state_t, captures, action_key, expected, env.collection_target, env.closed_action_structs)
        cached = self.specializations.get(key)
        if cached is not None:
            result, captured_args = cached
            if isinstance(result[0], IRCallExpr):
                runtime_args = self._reducer_runtime_args(is_obj_action, action_fields, whole_action, field_order)
                return IRCallExpr(result[0].callee, [state_ir, *runtime_args, *captured_args]), result[1]
            return result

        body = _FunctionBody()
        params: list[tuple[str, IRType]] = []
        explicit_args: list[IRExpr] = []
        actions: list[IRAction] = []
        patterns = dict(fn.param_patterns)
        names = set(fn.params)
        for pattern in patterns.values():
            names.update(pattern_names(pattern))
        env.unsupported_locals.update(names)
        for param in names:
            env.local_exprs.pop(param, None)
            env.static_values.pop(param, None)

        # Param 0: state
        state_param_id = self._name("state")
        params.append((state_param_id, state_t))
        explicit_args.append(state_ir)
        state_ref = IRVarRefExpr("event", state_param_id)
        body.bindings[("event", state_param_id)] = state_t
        self.references[("event", state_param_id)] = state_t
        if 0 in patterns:
            self._bind_pattern(patterns[0], state_ref, state_t, _NOT_STATIC, env, actions, body)
        elif fn.params[0]:
            self._bind(fn.params[0], state_ref, state_t, _NOT_STATIC, env, actions, body, store=False)

        # Param 1: action
        if len(fn.params) >= 2:
            if is_obj_action:
                # Build bindings for each action field: static scalars/nullish inline so
                # switch/if discriminants fold; dynamic values become typed parameters.
                obj_bindings: dict[str, tuple[IRExpr, IRType]] = {}
                obj_statics: dict[str, object] = {}
                for k in field_order:
                    f_val, f_t, f_st = action_fields[k]
                    if f_t.kind in ("null", "undefined"):
                        obj_bindings[k] = (IRLiteralExpr(None, f_t), f_t)
                        obj_statics[k] = None if f_t.kind == "null" else JS_UNDEFINED
                    elif f_st is not _NOT_STATIC and isinstance(f_st, (bool, int, float, str)):
                        ir_lit = IRLiteralExpr(f_st, f_t)
                        obj_bindings[k] = (ir_lit, f_t)
                        obj_statics[k] = f_st
                    else:
                        if not self.registry.is_resolved(f_t, allow_null_fields=env.collection_target,
                                                         allow_undefined_fields=env.collection_target):
                            self._fail(caller, span, f"unresolved type for action field '{k}'")
                        p_id = self._name(f"action-{k}")
                        params.append((p_id, f_t))
                        explicit_args.append(f_val)
                        p_ref = IRVarRefExpr("event", p_id)
                        body.bindings[("event", p_id)] = f_t
                        self.references[("event", p_id)] = f_t
                        obj_bindings[k] = (p_ref, f_t)
                        obj_statics[k] = _NOT_STATIC
                if 1 in patterns:
                    pat = patterns[1]
                    if not isinstance(pat, JSObjectPattern):
                        self._fail(caller, span, "unsupported action parameter pattern")
                    self._bind_virtual_object_pattern(pat, obj_bindings, obj_statics, env, actions, body)
                elif fn.params[1]:
                    act_ident = fn.params[1]
                    env.virtual_objects.add(act_ident)
                    env.unsupported_locals.discard(act_ident)
                    for k, binding in obj_bindings.items():
                        env.object_bindings[(act_ident, k)] = binding
            else:
                assert whole_action is not None
                a_val, a_t, a_st = whole_action
                if a_t.kind not in ("null", "undefined"):
                    if not self.registry.is_resolved(a_t):
                        self._fail(caller, span, "unresolved type for action argument")
                    p_id = self._name("action")
                    params.append((p_id, a_t))
                    explicit_args.append(a_val)
                    a_ref: IRExpr = IRVarRefExpr("event", p_id)
                    body.bindings[("event", p_id)] = a_t
                    self.references[("event", p_id)] = a_t
                else:
                    a_ref = IRLiteralExpr(None, a_t)
                if 1 in patterns:
                    self._bind_pattern(patterns[1], a_ref, a_t, a_st, env, actions, body)
                elif fn.params[1]:
                    self._bind(fn.params[1], a_ref, a_t, a_st, env, actions, body, store=False)

        # With no authoritative state type the frontend is probing updates.
        # Let actual return expressions supply evidence before coercion.
        context = expected if env.collection_target else (expected or state_t)
        if isinstance(fn.body, list):
            statements, exited = self._block(fn.body, frame, body, context, nested=False)
            actions.extend(statements)
            if not exited:
                self._fail(env, span, "reducer path does not return a state")
        else:
            self._return(fn.body, env, actions, body, context)

        return_type = context if (expected is not None and self.registry.is_resolved(expected)) else self._return_type(body, context, env, fn.span)
        if not self.registry.is_resolved(return_type):
            self._fail(env, fn.span, f"reducer has unresolved return type '{return_type}'")
        for action, t in body.returns:
            converted = coerce_value(action.value, t, return_type, self.registry)
            if converted is None:
                self._fail(env, fn.span, f"incompatible reducer return type '{t}', expected '{return_type}'")
            action.value = converted

        result, captured_args = self._emit(name, params, explicit_args, actions, return_type, body, env, fn.span)
        self.specializations[key] = (result, captured_args)
        return result

    @staticmethod
    def _reducer_runtime_args(is_obj_action, action_fields, whole_action, field_order) -> list[IRExpr]:
        if is_obj_action:
            out: list[IRExpr] = []
            for k in field_order:
                f_val, f_t, f_st = action_fields[k]
                if f_t.kind in ("null", "undefined"):
                    continue
                if f_st is not _NOT_STATIC and isinstance(f_st, (bool, int, float, str)):
                    continue
                out.append(f_val)
            return out
        assert whole_action is not None
        a_val, a_t, _ = whole_action
        return [] if a_t.kind in ("null", "undefined") else [a_val]

    def _bind_virtual_object_pattern(self, pat: JSObjectPattern, obj_bindings, obj_statics, env, actions, body):
        if pat.rest_name is not None:
            self._fail(env, pat.span, "rest destructuring on action object is unsupported")
        for entry in pat.entries:
            sub, sub_t = obj_bindings.get(entry.key, (IRLiteralExpr(None, IRType("undefined")), IRType("undefined")))
            sub_st = obj_statics.get(entry.key, JS_UNDEFINED)
            if entry.default is not None:
                if sub_st is JS_UNDEFINED:
                    sub, sub_t = self._value(entry.default, env)
                elif sub_st is _NOT_STATIC:
                    sub, sub_t = self._default(sub, sub_t, entry.default, env)
                sub_st = _static_ir(sub)
            if entry.nested is not None:
                self._bind_pattern(entry.nested, sub, sub_t, sub_st, env, actions, body)
            else:
                self._bind(entry.local_name, sub, sub_t, sub_st, env, actions, body, store=False)

    def once(self, value: IRExpr, t: IRType, env: JSLoweringEnv, span: SourceSpan, continuation,
             *, force: bool = False) -> Binding:
        """Consume a reusable call's result once, including inside a reactive binding."""
        if not force and (not isinstance(value, IRCallExpr) or not value.callee.startswith("pure-")):
            return continuation(value)
        if not self.registry.is_resolved(t) or contains_unsupported(value):
            return continuation(value)
        for ref, ref_t in [*env.local_exprs.values(), *env.object_bindings.values()]:
            self._reference(ref, ref_t)
        name = self._name("operand")
        ref = IRVarRefExpr("event", name)
        self.references[("event", name)] = t
        result, result_t = continuation(ref)
        if contains_unsupported(result) or not self.registry.is_resolved(result_t):
            return result, result_t
        body = _FunctionBody(bindings={("event", name): t})
        try:
            return self._emit("value", [(name, t)], [value], [IRReturnAction(result)],
                              result_t, body, env, span)[0]
        except _UnsupportedFunction as exc:
            return self._unsupported("value", str(exc))

    def _emit(self, name, params, explicit_args, actions, return_type, body, env, span):
        captured_args: list[IRExpr] = []
        captures_by_ref: dict[tuple[str, str], str] = {}

        expression_locals = {node.name for node in nodes(actions) if isinstance(node, IRLetValueExpr)}

        def lift(value):
            if isinstance(value, IRVarRefExpr):
                binding = (value.scope, value.name)
                if binding in body.bindings or (value.scope == "local" and value.name in (
                    "#collection-item", "#collection-index", "#collection-accumulator", *expression_locals,
                )):
                    return value
                if binding not in self.references:
                    self._fail(env, span, f"unresolved capture '{value.name}'")
                if binding not in captures_by_ref:
                    target = self._name("capture")
                    captures_by_ref[binding] = target
                    params.append((target, self.references[binding]))
                    captured_args.append(IRVarRefExpr(value.scope, value.name))
                return IRVarRefExpr("event", captures_by_ref[binding], value.field_path)
            if isinstance(value, list):
                return [lift(item) for item in value]
            if isinstance(value, tuple):
                return tuple(lift(item) for item in value)
            if isinstance(value, dict):
                return {key: lift(item) for key, item in value.items()}
            if is_dataclass(value) and not isinstance(value, IRType):
                return replace(value, **{f.name: lift(getattr(value, f.name)) for f in fields(value)})
            return value

        native_name = self._name(f"pure-{name}")
        self.declarations.append(IRFunctionDecl(native_name, params, return_type, lift(actions)))
        return (IRCallExpr(native_name, [*explicit_args, *captured_args]), return_type), captured_args

    def _annotated_value(self, expr, env, hint) -> Binding:
        # A TS object annotation supplies context for absent values and empty
        # arrays. An independently resolved shape gives stronger numeric evidence.
        if env.collection_target and hint is not None and hint.kind == "struct" and isinstance(expr, JSObjectLiteral):
            probe = replace(env, diagnostics=[], seen_diagnostics=set())
            value, concrete = lower_js_expr(expr, probe)
            if (
                not contains_unsupported(value) and self.registry.is_resolved(concrete)
                and coerce_value(value, concrete, hint, self.registry) is not None
            ):
                return value, concrete
        return lower_js_expr(expr, env, expected_type=hint)

    def _value(self, expr, env, expected=None) -> Binding:
        value, t = lower_js_expr(expr, env, expected_type=expected)
        if contains_unsupported(value):
            self._fail(env, expr.span, "expression has unsupported effects, operations, or types")
        return value, t

    def _default(self, value, t, expr, env) -> Binding:
        if t.kind == "undefined":
            return self._value(expr, env)
        if t.kind != "nullable" or "undefined" not in t.absence:
            return value, t
        assert t.element_type is not None
        fallback, fallback_t = self._value(expr, env, t.element_type)
        remaining = t.absence - {"undefined"}
        supplied_t = IRType.nullable(t.element_type, *remaining) if remaining else t.element_type
        supplied = value if remaining else field_expr(value, "value")
        merged = unify_types(supplied_t, fallback_t, registry=self.registry)
        keep = coerce_value(supplied, supplied_t, merged, self.registry)
        replace_with = coerce_value(fallback, fallback_t, merged, self.registry)
        if keep is None or replace_with is None:
            self._fail(env, expr.span, f"default of type '{fallback_t}' is incompatible with '{supplied_t}'")
        is_undefined = IRBinaryExpr("==", field_expr(value, "tag"), IRLiteralExpr(0, IRType.int()))
        return IRTernaryExpr(is_undefined, replace_with, keep), merged

    def _bind(self, name, value, t, static, env, actions, body, *, store=True, allow_undefined_fields=False):
        if env.json_narrowing:
            env.json_narrowing = {path: t for path, t in env.json_narrowing.items() if path[0] != name}
        if env.narrowed_absences:
            env.narrowed_absences = {path: t for path, t in env.narrowed_absences.items() if path[0] != name}
        if static is _NOT_STATIC:
            static = _static_ir(value)
        if store and self.registry.is_resolved(t, allow_undefined_fields=allow_undefined_fields):
            local = self._name(f"local-{name}")
            actions.append(IRLetAction(local, t, value, explicit_type=True))
            value = IRVarRefExpr("local", local)
            body.bindings[("local", local)] = t
            self.references[("local", local)] = t
        env.local_exprs[name] = (value, t)
        env.unsupported_locals.discard(name)
        if static is not _NOT_STATIC:
            env.static_values[name] = static
        else:
            env.static_values.pop(name, None)
        if env.function_frame is not None:
            env.function_frame.functions.pop(name, None)

    def _bind_pattern(self, pattern, value, t, static, env, actions, body):
        if isinstance(pattern, JSObjectPattern):
            st = self.registry.get(t.struct_name) if t.kind == "struct" else None
            if st is None:
                self._fail(env, pattern.span, f"cannot destructure '{t}' as an object")
            fields_by_name = {f.name: f.field_type for f in st.fields}
            for entry in pattern.entries:
                sub_t = fields_by_name.get(entry.key, IRType("undefined"))
                sub = (field_expr(value, entry.key) if entry.key in fields_by_name
                       else IRLiteralExpr(None, sub_t))
                sub_static = static.get(entry.key, JS_UNDEFINED) if isinstance(static, dict) else _NOT_STATIC
                if entry.default is not None:
                    if sub_static is JS_UNDEFINED:
                        sub, sub_t = self._value(entry.default, env)
                    elif sub_static is _NOT_STATIC:
                        sub, sub_t = self._default(sub, sub_t, entry.default, env)
                    sub_static = _static_ir(sub)
                if entry.nested is not None:
                    self._bind_pattern(entry.nested, sub, sub_t, sub_static, env, actions, body)
                else:
                    self._bind(entry.local_name, sub, sub_t, sub_static, env, actions, body)
            if pattern.rest_name is not None:
                remaining = {name: ft for name, ft in fields_by_name.items()
                             if name not in {e.key for e in pattern.entries}}
                name = self.registry.register_inferred(f"{st.name}Rest", remaining)
                expr = IRStructLiteralExpr(name, {key: field_expr(value, key) for key in remaining})
                self._bind(pattern.rest_name, expr, IRType.struct_ref(name), _NOT_STATIC, env, actions, body)
            return

        if t.kind != "list" or t.element_type is None:
            self._fail(env, pattern.span, f"cannot destructure '{t}' as an array")
        from ..ir import IRIndexExpr

        defaults = dict(pattern.defaults)
        for index, element in enumerate(pattern.elements):
            if element is None:
                continue
            position = IRLiteralExpr(index, IRType.int())
            raw = IRIndexExpr(value, position)
            sub_t = IRType.nullable(t.element_type, "undefined")
            sub = IRTernaryExpr(
                IRBinaryExpr("<", position, IRCallExpr("len", [value])),
                raw if t.element_type.kind == "nullable" else nullable_value(raw),
                nullable_value(),
            )
            sub_static = _NOT_STATIC
            if isinstance(static, list):
                if index < len(static):
                    sub_t, sub, sub_static = t.element_type, raw, static[index]
                else:
                    sub_t, sub, sub_static = IRType("undefined"), IRLiteralExpr(None, IRType("undefined")), JS_UNDEFINED
            if index in defaults:
                sub, sub_t = self._default(sub, sub_t, defaults[index], env)
                if sub_static is JS_UNDEFINED:
                    sub_static = _static_ir(sub)
            if isinstance(element, str):
                self._bind(element, sub, sub_t, sub_static, env, actions, body)
            else:
                self._bind_pattern(element, sub, sub_t, sub_static, env, actions, body)
        if pattern.rest_name is not None:
            if not isinstance(static, list):
                self._fail(env, pattern.span, "runtime array rest requires a model slice, which Slint does not expose")
            remaining = [IRIndexExpr(value, IRLiteralExpr(i, IRType.int()))
                         for i in range(len(pattern.elements), len(static))]
            self._bind(pattern.rest_name, IRListLiteralExpr(remaining, t.element_type), t,
                       static[len(pattern.elements):], env, actions, body)

    def _return(self, value, env, actions, body, expected):
        if value is None:
            binding = IRLiteralExpr(None, IRType("undefined")), IRType("undefined")
        else:
            if expected is None and _is_json_parse(value) and not self.shadows_builtin("JSON", env):
                expected = env.json_return_hint
            payload = expected.element_type if expected is not None and expected.kind == "nullable" else expected
            hint = payload if payload is not None and self.registry.is_resolved(payload) else None
            binding = self._annotated_value(value, env, hint)
            if contains_unsupported(binding[0]):
                self._fail(env, value.span, "expression has unsupported effects, operations, or types")
        action = IRReturnAction(binding[0])
        actions.append(action)
        body.returns.append((action, binding[1]))

    def _return_type(self, body, expected, env, span):
        actual = IRType.unknown()
        for _, t in body.returns:
            previous = actual
            if {actual.kind, t.kind} == {"null", "undefined"}:
                actual = IRType.nullable(IRType.unknown(), "null", "undefined")
            else:
                actual = unify_types(actual, t, registry=self.registry, merge_missing=env.collection_target)
            if actual.kind == "unknown":
                self._fail(env, span, f"incompatible return types '{previous}' and '{t}'")
        if (
            not self.registry.is_resolved(actual) and expected is not None
            and expected.kind == "nullable" and self.registry.is_resolved(expected)
        ):
            return expected
        return actual

    def _mark_date_aliases(self, expr: JSExpr, body: _FunctionBody, *, direct_read: bool = False) -> None:
        """Conservatively mark local Date variables as aliased when passed, stored, or copied."""
        if not body.date_locals:
            return
        if isinstance(expr, JSIdent):
            if not direct_read and expr.name in body.date_locals:
                body.aliased_dates.add(expr.name)
            return
        if isinstance(expr, JSMemberExpr):
            # Calling a getter on d (e.g. d.getDate()) does not alias d.
            self._mark_date_aliases(expr.obj, body, direct_read=True)
            if expr.index_expr is not None:
                self._mark_date_aliases(expr.index_expr, body)
            return
        if isinstance(expr, JSCallExpr):
            if isinstance(expr.callee, JSMemberExpr):
                self._mark_date_aliases(expr.callee.obj, body, direct_read=True)
            else:
                self._mark_date_aliases(expr.callee, body)
            for a in expr.args:
                self._mark_date_aliases(a, body)
            return
        if isinstance(expr, JSObjectLiteral):
            for _, v in expr.entries:
                self._mark_date_aliases(v, body)
        elif isinstance(expr, JSArrayLiteral):
            for el in expr.elements:
                self._mark_date_aliases(el, body)
        elif isinstance(expr, JSBinaryExpr):
            self._mark_date_aliases(expr.left, body)
            self._mark_date_aliases(expr.right, body)
        elif isinstance(expr, JSTernaryExpr):
            self._mark_date_aliases(expr.test, body)
            self._mark_date_aliases(expr.consequent, body)
            self._mark_date_aliases(expr.alternate, body)
        elif isinstance(expr, JSUnaryExpr):
            self._mark_date_aliases(expr.arg, body)
        elif isinstance(expr, JSNewExpr):
            for a in expr.args:
                self._mark_date_aliases(a, body)
        elif isinstance(expr, JSSpreadElement):
            self._mark_date_aliases(expr.arg, body)

    def _infer_sibling_return_hint(self, stmts: list[JSStmt], env: JSLoweringEnv) -> IRType | None:
        """Infer a concrete return type from sibling return statements (enables JSON.parse in minified bundles)."""
        if not env.collection_target:
            return None
        for st in stmts:
            if isinstance(st, JSReturnStmt) and st.value is not None:
                # Skip JSON.parse itself to avoid circularity.
                if _is_json_parse(st.value):
                    continue
                probe = replace(env, diagnostics=[], seen_diagnostics=set())
                val, t = lower_js_expr(st.value, probe)
                if not contains_unsupported(val) and self.registry.is_resolved(t):
                    return t
        return None

    def _block(self, statements: list[JSStmt], frame: FunctionFrame, body: _FunctionBody,
               expected: IRType | None, *, nested: bool) -> tuple[list[IRAction], bool]:
        env = frame.env
        actions: list[IRAction] = []
        written = set(_written_locals(statements)) if env.collection_target else set()
        for name in written:
            if self._mutable_local(name, env, body) is not None:
                env.static_values.pop(name, None)
        for stmt in statements:
            if isinstance(stmt, JSFuncDecl):
                frame.functions[stmt.name] = (stmt, frame)
                env.local_exprs.pop(stmt.name, None)
                env.static_values.pop(stmt.name, None)
                env.unsupported_locals.discard(stmt.name)
            elif isinstance(stmt, (JSVarDecl, JSDestructVarDecl)):
                names = {stmt.name} if isinstance(stmt, JSVarDecl) else pattern_names(stmt.pattern)
                env.unsupported_locals.update(names)
                for name in names:
                    env.local_exprs.pop(name, None)
                    env.static_values.pop(name, None)
                    frame.functions.pop(name, None)

        for idx, stmt in enumerate(statements):
            rest = statements[idx + 1:]
            if isinstance(stmt, JSFuncDecl):
                continue
            if isinstance(stmt, JSReturnStmt):
                if env.collection_target and isinstance(stmt.value, JSBinaryExpr) and stmt.value.op == ",":
                    sequence = list(writes_in(stmt.value))
                    if all(self._is_mutation_statement(prefix, env) for prefix in sequence[:-1]):
                        expanded = [JSExprStmt(expr, expr.span) for expr in sequence[:-1]]
                        expanded.append(JSReturnStmt(sequence[-1], stmt.span))
                        sub_acts, sub_ret = self._block(expanded, frame, body, expected, nested=nested)
                        actions.extend(sub_acts)
                        return actions, sub_ret
                # Vite minifies `d.setUTCDate(...); return d.toISOString();` into `return d.setUTCDate(...), d.toISOString();`.
                if (
                    env.collection_target
                    and isinstance(stmt.value, JSBinaryExpr)
                    and stmt.value.op == ","
                    and isinstance(stmt.value.left, JSCallExpr)
                    and isinstance(stmt.value.left.callee, JSMemberExpr)
                    and isinstance(stmt.value.left.callee.obj, JSIdent)
                    and static_member_key(stmt.value.left.callee) in DATE_MUTATOR_BUILTINS
                ):
                    expanded = [
                        JSExprStmt(stmt.value.left, stmt.value.left.span),
                        JSReturnStmt(stmt.value.right, stmt.value.right.span),
                    ]
                    sub_acts, sub_ret = self._block(expanded, frame, body, expected, nested=nested)
                    actions.extend(sub_acts)
                    return actions, sub_ret
                if stmt.value is not None:
                    self._mark_date_aliases(stmt.value, body)
                self._return(stmt.value, env, actions, body, expected)
                return actions, True
            if isinstance(stmt, JSTryStmt):
                if not env.collection_target:
                    self._fail(env, stmt.span, "try/catch is unsupported in standalone Slint")
                if stmt.finally_body is not None:
                    self._fail(env, stmt.span, "try/finally is unsupported")
                if stmt.catch_body is None:
                    self._fail(env, stmt.span, "try without catch is unsupported")
                if stmt.catch_param is not None:
                    used_in_catch = free_identifiers(JSArrowFunc([], stmt.catch_body, stmt.span))
                    if stmt.catch_param in used_in_catch:
                        self._fail(
                            env,
                            stmt.span,
                            f"inspecting caught exception '{stmt.catch_param}' is unsupported; omit or ignore the catch binding",
                        )
                try_env = env
                if expected is None:
                    sibling_hint = (
                        self._infer_sibling_return_hint(stmt.catch_body, env)
                        or self._infer_sibling_return_hint(rest, env)
                        or env.json_return_hint
                    )
                    try_env = replace(env, json_return_hint=sibling_hint)
                try_actions, try_ret = self._branch(stmt.try_body, frame, try_env, body, expected)
                catch_actions, catch_ret = self._branch(stmt.catch_body, frame, env, body, expected)
                actions.append(IRTryCatchAction(try_actions, catch_actions))
                if try_ret and catch_ret:
                    return actions, True
                continue
            if isinstance(stmt, JSForOfStmt) and env.collection_target:
                if stmt.binding_kind not in ("const", "let"):
                    self._fail(env, stmt.span, "for…of requires a lexical identifier binding")
                iterable, iterable_t = self._value(stmt.iterable, env)
                if iterable_t.kind != "list" or not self.registry.is_resolved(iterable_t):
                    self._fail(env, stmt.span, "for…of requires a resolved array")
                item = self._name("for-item")
                row_t = iterable_t.element_type
                body.bindings["local", item] = row_t
                self.references["local", item] = row_t
                if stmt.binding_kind == "let":
                    body.mutable_locals[item] = row_t
                loop_env = replace(
                    env, local_exprs={**env.local_exprs, stmt.var_name: (IRVarRefExpr("local", item), row_t)},
                    static_values={k: v for k, v in env.static_values.items() if k != stmt.var_name},
                    unsupported_locals=env.unsupported_locals - {stmt.var_name},
                    json_narrowing={p: t for p, t in env.json_narrowing.items() if p[0] != stmt.var_name},
                    narrowed_absences={p: t for p, t in env.narrowed_absences.items() if p[0] != stmt.var_name},
                )
                loop_frame = FunctionFrame(loop_env, {k: v for k, v in frame.functions.items() if k != stmt.var_name})
                loop_actions, _ = self._branch(stmt.body, loop_frame, loop_env, body, expected)
                actions.append(IRForOfAction(item, iterable, iterable_t, loop_actions))
                continue
            if isinstance(stmt, JSSwitchStmt):
                from ..react.reducer_model import _ReducerError, gather_switch_case_stmts

                disc_ok, disc_val = try_eval_static(stmt.discriminant, env)
                case_statics = [
                    try_eval_static(c.test, env) if c.test is not None else (True, None)
                    for c in stmt.cases
                ]
                try:
                    if (
                        disc_ok
                        and _is_static_scalar(disc_val)
                        and all(ok and (c.test is None or _is_static_scalar(v)) for c, (ok, v) in zip(stmt.cases, case_statics))
                    ):
                        match_idx = None
                        default_idx = None
                        for c_i, case in enumerate(stmt.cases):
                            if case.test is None:
                                if default_idx is None:
                                    default_idx = c_i
                            elif _static_strict_eq(disc_val, case_statics[c_i][1]):
                                match_idx = c_i
                                break
                        chosen = match_idx if match_idx is not None else default_idx
                        seq = (gather_switch_case_stmts(stmt.cases, chosen) + rest) if chosen is not None else rest
                        branch, returns = self._branch(seq, frame, env, body, expected)
                        actions.extend(branch)
                        return actions, returns

                    disc_ir, disc_t = self._value(stmt.discriminant, env)
                    if disc_t.kind not in ("int", "string", "bool"):
                        self._fail(env, stmt.span, f"switch discriminant must be int, string, or bool, got '{disc_t}'")
                    disc_local = self._name("switch")
                    actions.append(IRLetAction(disc_local, disc_t, disc_ir, explicit_type=True))
                    body.bindings[("local", disc_local)] = disc_t
                    self.references[("local", disc_local)] = disc_t
                    disc_ref = IRVarRefExpr("local", disc_local)

                    default_idx = next((i for i, c in enumerate(stmt.cases) if c.test is None), None)
                    if default_idx is not None:
                        fallback, fallback_ret = self._branch(
                            gather_switch_case_stmts(stmt.cases, default_idx) + rest, frame, env, body, expected
                        )
                    else:
                        fallback, fallback_ret = self._branch(rest, frame, env, body, expected)
                    all_return = fallback_ret
                    chain = fallback
                    for c_i in range(len(stmt.cases) - 1, -1, -1):
                        case = stmt.cases[c_i]
                        if case.test is None:
                            continue
                        test_ir, test_t = self._value(case.test, env, disc_t)
                        if test_t != disc_t:
                            cond = IRLiteralExpr(False, IRType.bool())
                        else:
                            cond = IRBinaryExpr("==", disc_ref, test_ir)
                        branch_acts, branch_ret = self._branch(
                            gather_switch_case_stmts(stmt.cases, c_i) + rest, frame, env, body, expected
                        )
                        all_return = all_return and branch_ret
                        chain = [IRIfAction(cond, branch_acts, chain)]
                    actions.extend(chain)
                    return actions, all_return
                except _ReducerError as exc:
                    self._fail(env, exc.span or stmt.span, exc.message)
            if isinstance(stmt, JSIfStmt):
                known, static = try_eval_static(stmt.test, env)
                if known:
                    taken = stmt.consequent if is_static_truthy(static) else stmt.alternate
                    branch, returns = self._branch(taken, frame, env, body, expected)
                    actions.extend(branch)
                    if returns:
                        return actions, True
                    continue
                cond, ok = lower_js_condition(stmt.test, env)
                if not ok or contains_unsupported(cond):
                    self._fail(env, stmt.span, "unsupported condition in pure function")
                yes_env, no_env = _ternary_scopes(stmt.test, env)
                yes, yes_returns = self._branch(stmt.consequent, frame, yes_env, body, expected)
                no, no_returns = self._branch(stmt.alternate, frame, no_env, body, expected)
                actions.append(IRIfAction(cond, yes, no))
                if yes_returns and no_returns:
                    return actions, True
                if yes_returns or no_returns:
                    continued = no_env if yes_returns else yes_env
                    env.local_exprs = dict(continued.local_exprs)
                    env.object_bindings = dict(continued.object_bindings)
                    env.json_narrowing = dict(continued.json_narrowing)
                    env.narrowed_absences = dict(continued.narrowed_absences)
                continue
            if isinstance(stmt, (JSVarDecl, JSDestructVarDecl)):
                if nested and stmt.kind == "var":
                    self._fail(env, stmt.span, "function-scoped 'var' in a nested block is unsupported")
                if isinstance(stmt, JSVarDecl) and isinstance(stmt.init, JSArrowFunc):
                    frame.functions[stmt.name] = (stmt.init, frame)
                    env.unsupported_locals.discard(stmt.name)
                    continue
                if stmt.init is None:
                    self._fail(env, stmt.span, "uninitialized or reassigned function locals are unsupported")
                if (
                    isinstance(stmt, JSDestructVarDecl)
                    and isinstance(stmt.init, JSIdent)
                    and stmt.init.name in env.virtual_objects
                    and isinstance(stmt.pattern, JSObjectPattern)
                ):
                    prefix = (stmt.init.name,)
                    obj_b = {k: v for (o, k), v in env.object_bindings.items() if o == prefix[0]}
                    obj_s = {
                        k: (
                            (None if vt.kind == "null" else JS_UNDEFINED)
                            if vt.kind in ("null", "undefined")
                            else (ve.value if isinstance(ve, IRLiteralExpr) else _NOT_STATIC)
                        )
                        for k, (ve, vt) in obj_b.items()
                    }
                    self._bind_virtual_object_pattern(stmt.pattern, obj_b, obj_s, env, actions, body)
                    continue
                var_hint = None
                if isinstance(stmt, JSVarDecl) and stmt.type_hint is not None and self.registry.is_resolved(stmt.type_hint):
                    var_hint = stmt.type_hint
                if (env.collection_target and var_hint is None and isinstance(stmt, JSVarDecl)
                        and isinstance(stmt.init, JSObjectLiteral) and not stmt.init.entries):
                    var_hint = self._infer_empty_record(stmt.name, rest, env)
                self._mark_date_aliases(stmt.init, body)
                inspect = (
                    env.collection_target and isinstance(stmt, JSVarDecl)
                    and _is_json_parse(stmt.init)
                    and not self.shadows_builtin("JSON", env)
                    and _inspects_json(rest, stmt.name)
                )
                observe_presence = (
                    env.collection_target and isinstance(stmt, JSVarDecl) and _inspects_presence(rest, stmt.name)
                )
                initializer_env = replace(
                    env, inspect_json=env.inspect_json or inspect,
                    inspect_presence=env.inspect_presence or observe_presence,
                ) if inspect or observe_presence else env
                value, t = self._value(stmt.init, initializer_env, expected=var_hint)
                known, static = try_eval_static(stmt.init, env)
                static_value = static if known else _static_ir(value)
                if isinstance(stmt, JSVarDecl):
                    self._bind(stmt.name, value, t, static_value, env, actions, body, store=True,
                               allow_undefined_fields=observe_presence or env.inspect_presence)
                    bound_ref = env.local_exprs[stmt.name][0]
                    if isinstance(bound_ref, IRVarRefExpr) and bound_ref.scope == "local":
                        if env.collection_target and stmt.kind == "let":
                            body.mutable_locals[bound_ref.name] = t
                            if stmt.name in written:
                                env.static_values.pop(stmt.name, None)
                        collection = t.kind in ("map", "set", "record")
                        fresh = (collection and isinstance(value, IRCallExpr) and value.callee == f"{t.kind}.from"
                                 or t.kind == "list" and isinstance(stmt.init, JSArrayLiteral))
                        if collection or t.kind == "list" and any(mutation_root(n) == stmt.name for n in nodes(rest)):
                            env.static_values.pop(stmt.name, None)
                        if fresh and not escapes(stmt.name, rest, record_struct=t.kind == "record"
                                                 and t.element_type.kind in ("struct", "list")):
                            body.owned_collections.add(bound_ref.name)
                            if t.kind == "record" and self._fresh_record_rows(stmt, rest):
                                body.owned_record_rows.add(bound_ref.name)
                        if t.kind == "date" and isinstance(stmt.init, JSNewExpr):
                            body.date_locals[stmt.name] = bound_ref.name
                else:
                    temp = self._name("destructured")
                    self._bind(temp, value, t, static_value, env, actions, body)
                    self._bind_pattern(stmt.pattern, env.local_exprs.pop(temp)[0], t, static_value, env, actions, body)
                continue
            if isinstance(stmt, JSExprStmt):
                if env.collection_target and self._is_mutation_statement(stmt.expr, env):
                    actions.extend(self._mutation_statement(stmt.expr, frame, env, body, expected))
                    continue
                # Support unaliased local Date mutation statements (e.g. `d.setDate(d.getDate() + 1);`).
                if (
                    env.collection_target
                    and isinstance(stmt.expr, JSCallExpr)
                    and not stmt.expr.optional
                    and isinstance(stmt.expr.callee, JSMemberExpr)
                    and not stmt.expr.callee.optional
                    and isinstance(stmt.expr.callee.obj, JSIdent)
                ):
                    mname = static_member_key(stmt.expr.callee)
                    target_name = stmt.expr.callee.obj.name
                    if mname in DATE_MUTATOR_BUILTINS and target_name in env.local_exprs and env.local_exprs[target_name][1].kind == "date":
                        if target_name not in body.date_locals or target_name in body.aliased_dates:
                            self._fail(
                                env,
                                stmt.span,
                                "mutating an aliased or shared Date reference is unsupported; construct a fresh Date copy with new Date(d.getTime())",
                            )
                        ir_builtin, min_a, max_a = DATE_MUTATOR_BUILTINS[mname]
                        if not (min_a <= len(stmt.expr.args) <= max_a):
                            self._fail(env, stmt.span, f"Date.{mname}() expects {min_a} to {max_a} numeric argument(s)")
                        arg_irs = []
                        for arg_e in stmt.expr.args:
                            a_ir, a_t = self._value(arg_e, env)
                            if a_t.kind not in ("int", "float"):
                                self._fail(env, arg_e.span, f"Date.{mname}() requires numeric arguments")
                            arg_irs.append(a_ir)
                        local_id = body.date_locals[target_name]
                        actions.append(IRSetLocalAction(
                            local_id,
                            IRCallExpr(ir_builtin, [IRVarRefExpr("local", local_id), *arg_irs]),
                        ))
                        continue
                self._mark_date_aliases(stmt.expr, body)
                value, t = self._value(stmt.expr, env)
                if self.registry.is_resolved(t):
                    actions.append(IRLetAction(self._name("discarded"), t, value, explicit_type=True))
                continue
            reason = stmt.reason if isinstance(stmt, JSUnsupportedStmt) else type(stmt).__name__
            self._fail(env, stmt.span, f"unsupported statement in pure function: {reason}")
        return actions, False

    @staticmethod
    def _fresh_record_rows(declaration, rest):
        initializer = declaration.init
        if not isinstance(initializer, JSObjectLiteral) or not all(
            isinstance(value, JSObjectLiteral) for _, value in initializer.entries
        ):
            return False
        for node in nodes(rest):
            if not isinstance(node, JSAssignExpr) or node.op != "=":
                continue
            target = record_target(node.left)
            if (target is not None and target[0] == declaration.name and not target[2]
                    and not isinstance(node.right, JSObjectLiteral)):
                return False
        return True

    def _infer_empty_record(self, name, rest, env):
        payload = None
        for node in nodes(rest):
            if not isinstance(node, JSAssignExpr) or node.op != "=":
                continue
            target = record_target(node.left)
            if target is None or target[0] != name or not node.left.computed or target[2]:
                continue
            probe = replace(env, diagnostics=[], seen_diagnostics=set())
            value, t = lower_js_expr(node.right, probe)
            if contains_unsupported(value) or not self.registry.is_resolved(t):
                continue
            payload = t if payload is None else unify_types(payload, t, registry=self.registry)
            if payload.kind == "unknown":
                return None
        return IRType("record", element_type=payload) if payload is not None else None

    def _is_mutation_statement(self, expr, env):
        if isinstance(expr, JSTernaryExpr):
            return (self._is_mutation_statement(expr.consequent, env)
                    and self._is_mutation_statement(expr.alternate, env))
        if isinstance(expr, JSBinaryExpr):
            if expr.op in ("&&", "||"):
                return self._is_mutation_statement(expr.right, env)
            if expr.op == ",":
                return (self._is_mutation_statement(expr.left, env)
                        and self._is_mutation_statement(expr.right, env))
        return isinstance(expr, (JSAssignExpr, JSUpdateExpr)) or self._collection_binding(expr, env) is not None

    def _mutation_statement(self, expr, frame, env, body, expected):
        if isinstance(expr, JSBinaryExpr) and expr.op == ",":
            left = self._mutation_statement(expr.left, frame, env, body, expected)
            right = self._mutation_statement(expr.right, frame, env, body, expected)
            return [*left, *right]
        if isinstance(expr, JSTernaryExpr) or isinstance(expr, JSBinaryExpr) and expr.op in ("&&", "||"):
            if isinstance(expr, JSTernaryExpr):
                test_expr, yes_expr, no_expr = expr.test, expr.consequent, expr.alternate
            else:
                test_expr = expr.left
                yes_expr, no_expr = (expr.right, None) if expr.op == "&&" else (None, expr.right)
            test, ok = lower_js_condition(test_expr, env)
            if not ok:
                self._fail(env, test_expr.span, "unsupported guard for local mutation")
            yes_scope, no_scope = _ternary_scopes(test_expr, env)

            def lower_branch(value, scope):
                if value is None:
                    return []
                actions, _ = self._branch([JSExprStmt(value, value.span)], frame, scope, body, expected)
                return actions

            return [IRIfAction(test, lower_branch(yes_expr, yes_scope), lower_branch(no_expr, no_scope))]
        collection = self._collection_binding(expr, env)
        if collection is not None:
            return [self._lower_collection_write(expr, collection, env, body)]
        return [self._lower_local_write(expr, env, body)]

    @staticmethod
    def _collection_binding(write, env):
        name = mutation_root(write)
        binding = env.local_exprs.get(name)
        if binding is not None and (
            binding[1].kind in ("map", "set", "record") or binding[1].kind == "list" and isinstance(write, JSCallExpr)
        ):
            return binding
        return None

    def _lower_collection_write(self, write, binding, env, body):
        ref, t = binding
        if (not isinstance(ref, IRVarRefExpr) or ref.scope != "local" or ref.field_path
                or ref.name not in body.owned_collections):
            self._fail(env, write.span, f"mutation requires a fresh, non-escaping local {t.kind.title()}")
        if t.kind == "list":
            method = static_member_key(write.callee)
            if method == "push":
                args = [self._collection_arg(arg, t.element_type, env) for arg in write.args]
            elif method == "splice" and len(write.args) >= 2:
                args = [self._collection_arg(arg, IRType.float(), env) for arg in write.args[:2]]
                args.extend(self._collection_arg(arg, t.element_type, env) for arg in write.args[2:])
            else:
                self._fail(env, write.span, "fresh arrays support statement push() and splice(start, deleteCount, ...items)")
            return IRLocalCollectionAction(ref.name, f"list.{method}", args)
        if t.kind == "record":
            target = write.left if isinstance(write, JSAssignExpr) else getattr(write, "arg", None)
            resolved = record_target(target)
            if resolved is None:
                self._fail(env, write.span, "Record mutation requires a direct string-key property target")
            _, key, path = resolved
            if path and (len(path) > 1 or ref.name not in body.owned_record_rows):
                self._fail(env, write.span, "Record field mutation requires a fresh, non-aliased row")
            if isinstance(write, JSUnaryExpr):
                if path:
                    self._fail(env, write.span, "deleting nested fields of a typed Record is unsupported")
                return IRLocalCollectionAction(ref.name, "record.delete", [self._collection_arg(key, IRType.string(), env)])
            payload = t.element_type
            for field in path:
                payload = self.registry.field_type(payload.struct_name, field) if payload.kind == "struct" else None
                if payload is None:
                    self._fail(env, write.span, f"cannot assign to unresolved Record field '{field}'")
            rhs = JSLiteral(1, "int", write.span) if isinstance(write, JSUpdateExpr) else write.right
            op = write.op[0] if write.op != "=" else None
            if op is not None and (not path or payload.kind not in ("int", "float") or op not in ("+", "-", "*")):
                self._fail(env, write.span, "compound Record mutation requires a numeric nested field")
            args = [self._collection_arg(key, IRType.string(), env), self._collection_arg(rhs, payload, env)]
            return IRLocalCollectionAction(ref.name, "record.put", args, path, op)

        method = static_member_key(write.callee) if isinstance(write, JSCallExpr) else None
        if t.kind == "map":
            payload = self.registry.field_type(t.element_type.struct_name, "value")
            signatures = {"set": (IRType.string(), payload), "delete": (IRType.string(),), "clear": ()}
        else:
            signatures = {"add": (t.element_type,), "delete": (t.element_type,), "clear": ()}
        params = signatures.get(method)
        if params is None or len(write.args) != len(params):
            self._fail(env, write.span, f"unsupported {t.kind.title()} mutation signature")
        args = [self._collection_arg(arg, expected, env) for arg, expected in zip(write.args, params)]
        return IRLocalCollectionAction(ref.name, f"{t.kind}.{method}", args)

    def _collection_arg(self, expr, expected, env):
        value, t = self._value(expr, env, expected=expected)
        coerced = coerce_value(value, t, expected, self.registry)
        if coerced is None:
            self._fail(env, expr.span, f"collection mutation expects '{expected}', got '{t}'")
        return coerced

    @staticmethod
    def _mutable_local(name, env, body):
        ref, _ = env.local_exprs.get(name, (None, None))
        if isinstance(ref, IRVarRefExpr) and ref.scope == "local" and not ref.field_path:
            if ref.name in body.mutable_locals:
                return ref.name, body.mutable_locals[ref.name]
        return None

    def _lower_local_write(self, write, env, body):
        target = write.left if isinstance(write, JSAssignExpr) else write.arg
        local = self._mutable_local(target.name, env, body) if isinstance(target, JSIdent) else None
        if local is None:
            self._fail(env, write.span, "assignment or mutation is unsupported without a writable lexical binding")
        target_id, target_t = local
        if target_t.kind in ("list", "map", "set", "record"):
            body.owned_collections.discard(target_id)
        if isinstance(write, JSUpdateExpr):
            rhs = JSBinaryExpr(write.op[0], target, JSLiteral(1, "int", write.span), write.span)
        elif write.op != "=":
            rhs = JSBinaryExpr(write.op[0], target, write.right, write.span)
        else:
            rhs = write.right
        self._mark_date_aliases(rhs, body)
        if target_t.kind == "date" and not isinstance(rhs, JSNewExpr):
            body.aliased_dates.add(target.name)
        rhs_val, rhs_t = self._value(rhs, env, expected=target_t)
        converted = coerce_value(rhs_val, rhs_t, target_t, self.registry)
        if converted is None:
            self._fail(env, write.span, f"cannot assign '{rhs_t}' to local '{target.name}' of type '{target_t}'")
        env.static_values.pop(target.name, None)
        env.json_narrowing = {p: t for p, t in env.json_narrowing.items() if p[0] != target.name}
        env.narrowed_absences = {p: t for p, t in env.narrowed_absences.items() if p[0] != target.name}
        return IRSetLocalAction(target_id, converted)

    def _branch(self, statements, frame, scope, body, expected):
        env = replace(scope, local_exprs=dict(scope.local_exprs), static_values=dict(scope.static_values),
                      unsupported_locals=set(scope.unsupported_locals),
                      object_bindings=dict(scope.object_bindings),
                      virtual_objects=set(scope.virtual_objects))
        branch = FunctionFrame(env, dict(frame.functions))
        env.function_frame = branch
        return self._block(statements, branch, body, expected, nested=True)
