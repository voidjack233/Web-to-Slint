"""Lower allocated application logic to Rust syntax."""

from __future__ import annotations

from dataclasses import dataclass, replace

from ..ir import (
    Diagnostic, IRBinaryExpr, IRCallExpr, IRCollectionMutateAction, IRFieldAccessExpr,
    IRIfAction, IRIndexExpr, IRLetAction, IRListLiteralExpr, IRLiteralExpr, IRReturnAction,
    IRSetFieldAction, IRSetStateAction, IRStructLiteralExpr, IRTemplateExpr, IRTernaryExpr,
    IRType, IRUnaryExpr, IRVarRefExpr,
)
from ..javascript.function_lowerer import reachable_functions
from ..target_allocation import EventPort, TargetError, TargetPlan, state_writes, walk
from . import ast as r
from .collections import lower_collections


def _field(target, name):
    return r.Field(r.Name(target), name)


def _generic(path, argument):
    return r.Type(path, (argument,))


def _result(value):
    return r.Type("Result", (value, r.Type("str", reference="&'static ")))


@dataclass
class Scope:
    values: dict[tuple[str, str], tuple[r.Expr, IRType]]
    indices: frozenset[tuple[str, str]] = frozenset()


class RustLowerer:
    def __init__(self, plan: TargetPlan):
        self.plan = plan
        self.collection = plan.collection
        self.sources = plan.sources
        self.schemas = {schema.name: schema for schema in plan.semantic.structs}
        self.fields = {
            name: {field.name: (f"field_{i}", field.field_type) for i, field in enumerate(schema.fields)}
            for name, schema in self.schemas.items()
        }
        self.domain = {}
        self.states = {state.name: f"state_{i}" for i, state in enumerate(plan.hosted_state)}
        self.constants = {const.name: const for const in plan.semantic.constants}
        self.needed = reachable_functions(plan.semantic.functions, (
            plan.collections, plan.hosted_state, [event.actions for event in plan.events],
            plan.semantic.constants,
        ))
        self.functions = {fn.name: (f"calculate_{i}", fn) for i, fn in enumerate(self.needed)}
        self.serial = 0
        self.event_span = None
        self.collection_span = None

    def fail(self, message):
        span = self.event_span or self.collection_span or self.collection.span
        raise TargetError([Diagnostic(
            "warning", f"Rust collection target: {message}",
            source=span.file, line=span.line, column=span.column,
        )])

    def new_local(self):
        self.serial += 1
        return f"_local_{self.serial}"

    def ty(self, it):
        match it.kind:
            case "int":
                return r.Type("i32")
            case "bool":
                return r.Type("bool")
            case "string":
                return r.Type("String")
            case "list" if it.element_type is not None:
                return _generic("Vec", self.ty(it.element_type))
            case "nullable" if it.element_type is not None:
                return _generic("Option", self.ty(it.element_type))
            case "struct" if it.struct_name in self.schemas and self.fields[it.struct_name]:
                return r.Type(self.domain.setdefault(it.struct_name, f"Record{len(self.domain) + 1}"))
        self.fail(f"unsupported value type '{it}'")

    def member(self, base, t, field):
        if t.kind != "struct" or field not in self.fields.get(t.struct_name, {}):
            self.fail(f"cannot read field '{field}' of '{t}'")
        name, ft = self.fields[t.struct_name][field]
        return r.Field(base, name), ft

    def place(self, expr, scope, *, write=False):
        if isinstance(expr, IRVarRefExpr):
            entry = scope.values.get((expr.scope, expr.name))
            if entry is None:
                self.fail(f"unresolved value '{expr.name}'")
            place, t = entry
            for field in expr.field_path:
                place, t = self.member(place, t, field)
            return place, t
        if isinstance(expr, IRFieldAccessExpr):
            place, t = self.place(expr.target, scope, write=write)
            return self.member(place, t, expr.field)
        if isinstance(expr, IRIndexExpr):
            base, index = expr.target, expr.index
            if not (
                isinstance(base, IRVarRefExpr) and base.scope == "state" and not base.field_path
                and isinstance(index, IRVarRefExpr) and index.scope == "local" and not index.field_path
                and (base.name, index.name) in scope.indices
            ):
                self.fail("array indexing requires a compiler-proven in-bounds collection update")
            array, t = self.place(base, scope)
            if write and base.name in self.sources:
                array = r.Call("Rc::make_mut", (r.Unary("&mut ", array),))
            index = self.value(index, scope, IRType.int())
            return r.Index(array, r.Call("index_to_usize", (index,))), t.element_type
        self.fail(f"unsupported assignment target '{type(expr).__name__}'")

    def value(self, expr, scope, expected=None):
        value, t = self.expression(expr, scope)
        if expected is not None and t != expected:
            self.fail(f"expected '{expected}', got '{t}'")
        self.ty(t)
        return value

    def argument(self, expr, scope, expected):
        if expected.kind != "struct":
            return self.value(expr, scope, expected)
        if isinstance(expr, (IRVarRefExpr, IRIndexExpr)) and getattr(expr, "scope", None) != "const":
            place, actual = self.place(expr, scope)
            if actual == expected:
                return r.Unary("&", place)
        return r.Unary("&", self.value(expr, scope, expected))

    def expression(self, expr, scope):
        match expr:
            case IRLiteralExpr(value, t):
                self.ty(t)
                if t.kind == "int" and not -(2**31) <= value < 2**31:
                    self.fail(f"integer {value} exceeds the Slint int range")
                literal = r.Literal(value)
                return (r.Call("String::from", (literal,)) if t.kind == "string" else literal), t
            case IRVarRefExpr("const", name, path) if not path and name in self.constants:
                return self.expression(self.constants[name].value, Scope({}))
            case IRVarRefExpr() | IRIndexExpr():
                base, t = self.place(expr, scope)
                if isinstance(expr, IRVarRefExpr) and expr.scope == "state" and expr.name in self.sources:
                    base = r.Method(base, "as_ref")
                return (r.Method(base, "clone") if t.kind in {"struct", "string", "list", "nullable"} else base), t
            case IRFieldAccessExpr(target, field):
                base, t = self.expression(target, scope)
                return self.member(base, t, field)
            case IRStructLiteralExpr(name, fields):
                t = IRType.struct_ref(name)
                target = self.ty(t)
                if fields.keys() != self.fields[name].keys():
                    self.fail(f"structured value '{name}' needs every field initialized")
                return r.StructValue(target.path, tuple(
                    (self.fields[name][key][0], self.value(value, scope, self.fields[name][key][1]))
                    for key, value in fields.items()
                )), t
            case IRListLiteralExpr(items, element) if element is not None:
                return r.Vector(tuple(self.value(item, scope, element) for item in items)), IRType.list_of(element)
            case IRUnaryExpr("!", operand):
                return r.Unary("!", self.value(operand, scope, IRType.bool())), IRType.bool()
            case IRUnaryExpr("-", IRLiteralExpr(value, t)) if t.kind == "int":
                return self.expression(IRLiteralExpr(-value, t), scope)
            case IRBinaryExpr(op, left, right):
                lhs, lt = self.expression(left, scope)
                rhs, rt = self.expression(right, scope)
                if op in ("==", "!=") and lt == rt and lt.kind in {"bool", "int", "string"}:
                    return r.Binary(lhs, op, rhs), IRType.bool()
                if op in ("<", "<=", ">", ">=") and lt == rt == IRType.int():
                    return r.Binary(lhs, op, rhs), IRType.bool()
                if op in ("<", "<=", ">", ">=") and lt == rt == IRType.string():
                    cmp = r.Method(r.Method(lhs, "encode_utf16"), "cmp", (r.Method(rhs, "encode_utf16"),))
                    relation = {"<": "is_lt", "<=": "is_le", ">": "is_gt", ">=": "is_ge"}[op]
                    return r.Method(cmp, relation), IRType.bool()
                if op in ("+", "-", "*") and lt == rt == IRType.int():
                    method = {"+": "checked_add", "-": "checked_sub", "*": "checked_mul"}[op]
                    checked = r.Method(lhs, method, (rhs,))
                    return r.Try(r.Method(checked, "ok_or", (r.Literal("collection arithmetic exceeds the supported i32 range"),))), IRType.int()
                if op in ("&&", "||") and lt == rt == IRType.bool():
                    return r.Binary(lhs, op, rhs), IRType.bool()
                if op == "+" and lt == rt == IRType.string():
                    return r.Binary(lhs, "+", r.Method(rhs, "as_str")), IRType.string()
                self.fail(f"operator '{op}' on '{lt}' and '{rt}' is outside the Rust subset")
            case IRTernaryExpr(condition, yes, no):
                cond = self.value(condition, scope, IRType.bool())
                then, t = self.expression(yes, scope)
                return r.Choose(cond, then, self.value(no, scope, t)), t
            case IRTemplateExpr(parts):
                result = r.Call("String::new")
                for part in parts:
                    text, t = (r.Literal(part), IRType.string()) if isinstance(part, str) else self.expression(part, scope)
                    if not isinstance(part, str):
                        if t.kind not in {"int", "bool", "string"}:
                            self.fail("template interpolation requires a primitive")
                        text = r.Method(text if t.kind == "string" else r.Method(text, "to_string"), "as_str")
                    result = r.Binary(result, "+", text)
                return result, IRType.string()
            case IRCallExpr(callee, args) if callee in self.functions:
                name, fn = self.functions[callee]
                if len(args) != len(fn.params):
                    self.fail(f"invalid call signature for '{callee}'")
                return r.Try(r.Call(name, tuple(self.argument(arg, scope, t) for arg, (_, t) in zip(args, fn.params)))), fn.return_type
            case IRCallExpr("len", [IRVarRefExpr() as ref]):
                place, t = self.place(ref, scope)
                if t.kind == "list":
                    return r.Call("count_as_int", (r.Method(place, "len"),)), IRType.int()
                self.fail("only model lengths are supported in Rust transactions")
            case IRCallExpr(callee, [left, right]) if callee in ("str.includes", "str.starts_with", "str.ends_with"):
                method = {"str.includes": "contains", "str.starts_with": "starts_with", "str.ends_with": "ends_with"}[callee]
                lhs = self.value(left, scope, IRType.string())
                rhs = self.value(right, scope, IRType.string())
                return r.Method(lhs, method, (r.Method(rhs, "as_str"),)), IRType.bool()
            case _:
                label = expr.callee if isinstance(expr, IRCallExpr) else type(expr).__name__
                self.fail(f"unsupported operation '{label}'")

    def _index_guard(self, expr):
        match expr:
            case IRBinaryExpr("&&",
                IRBinaryExpr(">=", IRVarRefExpr("local", index, ()) as lower, IRLiteralExpr(0, _)),
                IRBinaryExpr("<", upper, IRCallExpr("len", [IRVarRefExpr("state", source, ())])),
            ) if lower == upper:
                return {(source, index)}
        return set()

    def actions(self, actions, scope, return_type=None):
        out = []
        for action in actions:
            target_root = None
            match action:
                case IRLetAction(name, t, value, _):
                    local = self.new_local()
                    out.append(r.Let(local, self.value(value, scope, t), self.ty(t)))
                    scope.values["local", name] = (r.Name(local), t)
                    scope.indices = frozenset(guard for guard in scope.indices if guard[1] != name)
                case IRReturnAction(value) if return_type is not None:
                    out.append(r.Return(r.Call("Ok", (self.value(value, scope, return_type),))))
                case IRIfAction(condition, yes, no):
                    cond = self.value(condition, scope, IRType.bool())
                    yes_scope = Scope(dict(scope.values), scope.indices | self._index_guard(condition))
                    no_scope = Scope(dict(scope.values), scope.indices)
                    out.append(r.If(cond, self.actions(yes, yes_scope, return_type),
                                    self.actions(no, no_scope, return_type)))
                    scope.indices &= yes_scope.indices & no_scope.indices
                case IRSetStateAction(name, value) if return_type is None:
                    target_root = IRVarRefExpr("state", name)
                    self._assign(out, target_root, value, scope)
                case IRSetFieldAction(target, value, path) if return_type is None:
                    target_root = target
                    for field in path:
                        target = IRFieldAccessExpr(target, field)
                    self._assign(out, target, value, scope)
                case IRCollectionMutateAction(target, op, index, value) if return_type is None:
                    target_root = target
                    base, t = self.place(target, scope)
                    if not self._owned_source(target) or t.kind != "list":
                        self.fail("collection mutation must target the Rust-owned source")
                    if (op == "push" and (index is not None or value is None)
                            or op == "remove" and (index is None or value is not None)):
                        self.fail(f"invalid arguments for collection {op}")
                    args = ()
                    if op != "push":
                        if op != "remove":
                            self.fail("insertion at a dynamic index is outside this Rust slice")
                        if not isinstance(index, IRVarRefExpr) or (target.name, index.name) not in scope.indices:
                            self.fail("collection removal requires an in-bounds guard")
                        args = (r.Call("index_to_usize", (self.value(index, scope, IRType.int()),)),)
                    if value is not None:
                        local = self.new_local()
                        out.append(r.Let(local, self.value(value, scope, t.element_type)))
                        args += (r.Name(local),)
                    if op == "push":
                        out.append(self._check_source_size(base, ">="))
                    else:
                        scope.indices = frozenset(guard for guard in scope.indices if guard[0] != target.name)
                    draft = r.Call("Rc::make_mut", (r.Unary("&mut ", base),))
                    out.append(r.Evaluate(r.Method(draft, op, args)))
                case _:
                    self.fail(f"unsupported transaction action '{type(action).__name__}'")
            while isinstance(target_root, (IRFieldAccessExpr, IRIndexExpr)):
                target_root = target_root.target
            if self._owned_source(target_root):
                out.append(r.Assign(_field("changes", self.states[target_root.name]), r.Literal(True)))
        return tuple(out)

    def _owned_source(self, ref):
        return isinstance(ref, IRVarRefExpr) and ref.scope == "state" and not ref.field_path and ref.name in self.sources

    def _assign(self, out, place, value, scope):
        target, t = self.place(place, scope, write=True)
        value = self.value(value, scope, t)
        if self._owned_source(place):
            local = self.new_local()
            out.append(r.Let(local, value, self.ty(t)))
            out.append(self._check_source_size(r.Name(local), ">"))
            value = r.Call("Rc::new", (r.Name(local),))
            scope.indices = frozenset(guard for guard in scope.indices if guard[0] != place.name)
        out.append(r.Assign(target, value))

    @staticmethod
    def _check_source_size(collection, comparison):
        return r.If(
            r.Binary(r.Method(collection, "len"), comparison, r.Name("MAX_ROWS")),
            (r.Return(r.Call("Err", (r.Literal("source collection exceeds the Slint int row limit"),))),),
        )

    def pure(self):
        result = []
        for _, (name, fn) in self.functions.items():
            params = tuple(
                (f"arg_{i}", replace(self.ty(t), reference="&") if t.kind == "struct" else self.ty(t))
                for i, (_, t) in enumerate(fn.params)
            )
            scope = Scope({
                ("event", raw): (r.Unary("*", r.Name(arg)) if t.kind == "struct" else r.Name(arg), t)
                for (raw, t), (arg, _) in zip(fn.params, params)
            })
            result.append(r.Function(name, params, self.actions(fn.body, scope, fn.return_type), _result(self.ty(fn.return_type))))
        return result

    def state_scope(self):
        return Scope({
            ("state", state.name): (_field("self", self.states[state.name]), state.value_type)
            for state in self.plan.hosted_state
        })

    def event(self, index: int, port: EventPort):
        scope = self.state_scope()
        args = tuple((f"input_{i}", self.ty(t)) for i, (_, t) in enumerate(port.arguments))
        scope.values.update({
            ("event", ref.name): (r.Name(name), t)
            for (ref, t), (name, _) in zip(port.arguments, args)
        })
        parameters = (("&mut self", None), *args)
        result = r.Type("DispatchResult")
        self.event_span = port.span
        try:
            statements = self.actions(port.actions, scope)
        finally:
            self.event_span = None
        written = state_writes(port.actions)
        touched = [s.name for s in self.plan.hosted_state if s.name in written and
                   (s.name in self.plan.scalar_fields or s.name in self.sources)]
        before = []
        comparisons = []
        dirty = None
        for name in touched:
            state_field = self.states[name]
            flag = _field("changes", state_field)
            if name in self.plan.scalar_fields:
                old = "old_" + state_field
                before.append(r.Let(old, self.value(IRVarRefExpr("state", name), scope)))
                comparisons.append(r.Assign(flag, r.Binary(r.Name(old), "!=", _field("self", state_field))))
            dirty = flag if dirty is None else r.Binary(dirty, "||", flag)
        view = r.Try(r.Method(r.Name("self"), "refresh", (r.Name("changes"),)))
        return r.Function(
            f"dispatch_{index}", parameters,
            (r.Let("changes", r.Call("Changes::default"), mutable=True),
             *before, *statements, *comparisons,
             r.Return(r.Call("Ok", (r.Choose(dirty, r.Call("Some", (view,)), r.Name("None")),)))),
            result, "pub(super) ",
        )

    def logic(self):
        pure = self.pure()
        state_types = tuple(
            (self.states[s.name], _generic("Rc", self.ty(s.value_type)) if s.name in self.sources else self.ty(s.value_type))
            for s in self.plan.hosted_state
        )
        scalar_types = tuple((self.plan.scalar_fields[s.name].replace("-", "_"), self.ty(s.value_type))
                             for s in self.plan.hosted_state if s.name in self.plan.scalar_fields)
        cache_types = tuple(_generic("Option", _generic("Rc", self.ty(c.value_type))) for c in self.plan.collections)
        caches = tuple((f"collection_{i}", t) for i, t in enumerate(cache_types))
        fields = (
            *((self.plan.collection_fields[c.name].value.replace("-", "_"), t)
              for c, t in zip(self.plan.collections, cache_types)),
            *scalar_types,
        )
        change_fields = tuple(
            (self.states[s.name], r.Type("bool")) for s in self.plan.hosted_state
            if s.name in self.sources or s.name in self.plan.scalar_fields
        )
        initializers = []
        for state in self.plan.hosted_state:
            value = self.value(state.initial_value, Scope({}), state.value_type)
            if state.name in self.sources:
                value = r.Call("Rc::new", (value,))
            initializers.append((self.states[state.name], value))
        initializers.extend((field, r.Name("None")) for field, _ in caches)
        constructor = r.Function("new", (), (r.Return(r.Call("Ok", (r.StructValue("Self", tuple(initializers)),))),),
                                 _result(r.Type("Self")), "pub(super) ")
        stage_scope = self.state_scope()
        steps, results = lower_collections(self, stage_scope)
        scalar_values = tuple(
            (self.plan.scalar_fields[s.name].replace("-", "_"), self.value(IRVarRefExpr("state", s.name), stage_scope))
            for s in self.plan.hosted_state if s.name in self.plan.scalar_fields
        )
        refresh = r.Function("refresh", (("&mut self", None), ("changes", r.Type("Changes"))), (
            *steps, r.Return(r.Call("Ok", (r.StructValue("View", (*results, *scalar_values)),))),
        ), _result(r.Type("View")))
        view = r.Function("view", (("&mut self", None),), (
            r.Return(r.Method(r.Name("self"), "refresh", (r.Call("Changes::default"),))),
        ), _result(r.Type("View")), "pub(super) ")
        transactions = [self.event(i, port) for i, port in enumerate(self.plan.events)]

        count = r.Function("count_as_int", (("count", r.Type("usize")),), (
            r.Return(r.Method(r.Call("i32::try_from", (r.Name("count"),)), "expect",
                              (r.Literal("model row count exceeds Slint int range"),))),
        ), r.Type("i32"), "pub(super) ")
        index = r.Function("index_to_usize", (("index", r.Type("i32")),), (
            r.Return(r.Method(r.Call("usize::try_from", (r.Name("index"),)), "expect",
                              (r.Literal("validated collection index is negative"),))),
        ), r.Type("usize"))

        records = []
        # Field types register nested domain structs as they are reached.
        while len(records) < len(self.domain):
            source_name = list(self.domain)[len(records)]
            records.append(r.Struct(
                self.domain[source_name],
                tuple((f"pub(super) {n}", self.ty(t)) for n, t in self.fields[source_name].values()),
                ("Clone",), "pub(super) ",
            ))
        needs_bound = any(
            isinstance(item, IRSetStateAction) and item.state_name in self.sources
            or isinstance(item, IRCollectionMutateAction) and item.op == "push"
            for event in self.plan.events for item in walk(event.actions)
        )
        dispatch_result = r.TypeAlias("DispatchResult", r.Type("Result", (
            _generic("Option", r.Type("View")), r.Type("str", reference="&'static "),
        )), "pub(super) ")
        return r.Module((
            *((dispatch_result,) if transactions else ()),
            *((r.Constant("MAX_ROWS", r.Type("usize"), r.Name("i32::MAX as usize")),) if needs_bound else ()),
            *records, r.Struct("State", (*state_types, *caches), ("Clone",), "pub(super) "),
            r.Struct("Changes", change_fields, ("Default",)),
            r.Struct("View", tuple((f"pub(super) {n}", t) for n, t in fields), visibility="pub(super) "),
            count, *((index,) if any(
                isinstance(stmt, (IRIndexExpr, IRCollectionMutateAction)) and (
                    not isinstance(stmt, IRCollectionMutateAction) or stmt.index is not None
                )
                for port in self.plan.events for stmt in walk(port.actions)
            ) else ()),
            *pure, r.Impl("State", (constructor, refresh, view, *transactions)),
        ), ("use std::{convert::TryFrom, rc::Rc};",))
