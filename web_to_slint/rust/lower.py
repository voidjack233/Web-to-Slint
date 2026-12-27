"""Lower allocated application logic to Rust syntax."""

from __future__ import annotations

from dataclasses import dataclass, replace

from ..ir import (
    Diagnostic, IRBinaryExpr, IRCallExpr, IRCollectionExpr, IRCollectionMutateAction, IRFieldAccessExpr,
    IRIfAction, IRIndexExpr, IRLetAction, IRListConcatExpr, IRListLiteralExpr, IRLiteralExpr, IRReturnAction,
    IRSetFieldAction, IRSetStateAction, IRStructLiteralExpr, IRTemplateExpr, IRTernaryExpr,
    IRType, IRUnaryExpr, IRVarRefExpr,
)
from ..javascript.function_lowerer import reachable_functions
from ..target_allocation import EventPort, TargetError, TargetPlan, state_writes, walk
from . import ast as r
from .collections import _lower_chain, lower_collections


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
        self.collection = plan.collections[0] if plan.collections else None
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
            plan.collections, plan.hosted_derived, plan.hosted_state,
            [event.actions for event in plan.events],
            plan.semantic.constants,
        ))
        self.functions = {fn.name: (f"calculate_{i}", fn) for i, fn in enumerate(self.needed)}
        self.serial = 0
        self.uses_nullable_enum = False
        self.uses_js_trim = False
        self.uses_js_rem = False
        self.uses_js_replace_all = False
        self.uses_max_rows = False
        self.caps = plan.capabilities
        self.uses_env = plan.capabilities.uses_environment
        self.uses_env_bounded = False
        self.event_span = None
        self.collection_span = None

    def fail(self, message):
        fallback = (
            self.collection.span if self.collection is not None
            else (self.plan.reducers[0].span if self.plan.reducers else self.plan.semantic.source_span)
        )
        span = self.event_span or self.collection_span or fallback
        raise TargetError([Diagnostic(
            "warning", f"Rust collection target: {message}",
            source=span.file if span else None,
            line=span.line if span else None,
            column=span.column if span else None,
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
                if it.absence == {"null", "undefined"}:
                    self.uses_nullable_enum = True
                    return _generic("Nullable", self.ty(it.element_type))
                return _generic("Option", self.ty(it.element_type))
            case "struct" if it.struct_name in self.schemas and self.fields[it.struct_name]:
                return r.Type(self.domain.setdefault(it.struct_name, f"Record{len(self.domain) + 1}"))
        self.fail(f"unsupported value type '{it}'")

    def tracked_flag(self, state_name, field_name):
        state_field = self.states[state_name]
        state = next(s for s in self.plan.hosted_state if s.name == state_name)
        field_key, _ = self.fields[state.value_type.struct_name][field_name]
        return f"{state_field}_{field_key}"

    def member(self, base, t, field):
        if t.kind == "nullable" and t.element_type is not None:
            if field == "tag":
                if t.absence == {"null", "undefined"}:
                    return r.Method(base, "tag"), IRType.int()
                absent_tag = 1 if t.absence == {"null"} else 0
                return r.Choose(r.Method(base, "is_some"), r.Literal(2), r.Literal(absent_tag)), IRType.int()
            if field == "value":
                if t.absence == {"null", "undefined"}:
                    ref_val = r.Method(base, "as_value")
                else:
                    ref_val = r.Method(r.Method(base, "as_ref"), "expect", (r.Literal("nullable value was absent"),))
                return (
                    r.Unary("*", ref_val) if t.element_type.kind in {"bool", "int"}
                    else r.Method(ref_val, "clone")
                ), t.element_type
            self.fail(f"cannot read field '{field}' of '{t}'")
        if t.kind != "struct" or field not in self.fields.get(t.struct_name, {}):
            self.fail(f"cannot read field '{field}' of '{t}'")
        name, ft = self.fields[t.struct_name][field]
        return r.Field(base, name), ft

    def _index_guard_key(self, target_expr, index_expr):
        if isinstance(index_expr, IRVarRefExpr) and index_expr.scope in ("local", "event") and not index_expr.field_path:
            return (repr(target_expr), index_expr.scope, index_expr.name)
        return None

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
            legacy_ok = (
                isinstance(base, IRVarRefExpr) and base.scope == "state" and not base.field_path
                and isinstance(index, IRVarRefExpr) and index.scope == "local" and not index.field_path
                and (base.name, index.name) in scope.indices
            )
            key = self._index_guard_key(base, index)
            general_ok = key is not None and key in scope.indices
            lit_ok = (
                isinstance(index, IRLiteralExpr) and index.value_type.kind == "int"
                and isinstance(index.value, int) and index.value >= 0
                and (repr(base), "lit", str(index.value)) in scope.indices
            )
            if not (legacy_ok or general_ok or lit_ok):
                self.fail("array indexing requires a compiler-proven in-bounds collection update")
            array, t = self.place(base, scope)
            if write and self._owned_source(base):
                array = r.Call("Rc::make_mut", (r.Unary("&mut ", array),))
            elif isinstance(base, IRVarRefExpr) and base.scope == "state" and not base.field_path and base.name in self.sources:
                array = r.Method(array, "as_ref")
            index = self.value(index, scope, IRType.int())
            return r.Index(array, r.Call("index_to_usize", (index,))), t.element_type
        self.fail(f"unsupported assignment target '{type(expr).__name__}'")

    def value(self, expr, scope, expected=None):
        value, t = self.expression(expr, scope, expected=expected)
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

    def _nullable_ctor(self, fields, scope, expected):
        if expected is None or expected.kind != "nullable" or expected.element_type is None:
            self.fail("nullable literal requires an explicit nullable target type")
        self.ty(expected)
        is_tri = expected.absence == {"null", "undefined"}
        tag_expr = fields.get("tag")
        if isinstance(tag_expr, IRLiteralExpr) and tag_expr.value_type.kind == "int":
            tag = tag_expr.value
            if tag == 2:
                val = self.value(fields["value"], scope, expected.element_type)
                return (r.Call("Nullable::Value", (val,)) if is_tri else r.Call("Some", (val,))), expected
            if tag == 1:
                return (r.Name("Nullable::Null") if is_tri else r.Name("None")), expected
            return (r.Name("Nullable::Undefined") if is_tri else r.Name("None")), expected
        dyn_tag = self.value(tag_expr, scope, IRType.int())
        if is_tri:
            return r.Choose(
                r.Binary(dyn_tag, "==", r.Literal(1)),
                r.Name("Nullable::Null"),
                r.Name("Nullable::Undefined"),
            ), expected
        return r.Name("None"), expected

    def expression(self, expr, scope, *, expected=None):
        match expr:
            case IRLiteralExpr(value, t):
                self.ty(t)
                if t.kind == "int" and not -(2**31) <= value < 2**31:
                    self.fail(f"integer {value} exceeds the Slint int range")
                literal = r.Literal(value)
                return (r.Call("String::from", (literal,)) if t.kind == "string" else literal), t
            case IRVarRefExpr("const", name, path) if not path and name in self.constants:
                return self.expression(self.constants[name].value, Scope({}), expected=expected)
            case IRVarRefExpr() | IRIndexExpr():
                base, t = self.place(expr, scope)
                if isinstance(expr, IRVarRefExpr) and expr.scope == "state" and expr.name in self.sources:
                    base = r.Method(base, "as_ref")
                return (r.Method(base, "clone") if t.kind in {"struct", "string", "list", "nullable"} else base), t
            case IRFieldAccessExpr(target, field):
                base, t = self.expression(target, scope)
                return self.member(base, t, field)
            case IRStructLiteralExpr("", fields):
                return self._nullable_ctor(fields, scope, expected)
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
            case IRListConcatExpr(parts, element):
                self.uses_max_rows = True
                vec_name = self.new_local()
                vec = r.Name(vec_name)
                stmts = [r.Let(vec_name, r.Call("Vec::new"), _generic("Vec", self.ty(element)), mutable=True)]
                for part_expr, is_spread in parts:
                    if is_spread:
                        val = self.value(part_expr, scope, IRType.list_of(element))
                        stmts.append(r.Evaluate(r.Method(vec, "extend", (val,))))
                    else:
                        val = self.value(part_expr, scope, element)
                        stmts.append(r.Evaluate(r.Method(vec, "push", (val,))))
                stmts.append(self._check_source_size(vec, ">"))
                return r.Block(tuple(stmts), vec), IRType.list_of(element)
            case IRCollectionExpr():
                steps, result = _lower_chain(self, scope, expr)
                return r.Block(tuple(steps), result), expr.value_type
            case IRUnaryExpr("!", operand):
                return r.Unary("!", self.value(operand, scope, IRType.bool())), IRType.bool()
            case IRUnaryExpr("-", IRLiteralExpr(value, t)) if t.kind == "int":
                return self.expression(IRLiteralExpr(-value, t), scope)
            case IRUnaryExpr("-", operand):
                val = self.value(operand, scope, IRType.int())
                checked = r.Call("i32::checked_neg", (val,))
                return r.Try(r.Method(checked, "ok_or", (r.Literal("collection arithmetic exceeds the supported i32 range"),))), IRType.int()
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
                if op == "%" and lt == rt == IRType.int():
                    self.uses_js_rem = True
                    return r.Try(r.Call("js_rem", (lhs, rhs))), IRType.int()
                if op in ("&&", "||") and lt == rt == IRType.bool():
                    return r.Binary(lhs, op, rhs), IRType.bool()
                if op == "+" and lt == rt == IRType.string():
                    return r.Binary(lhs, "+", r.Method(rhs, "as_str")), IRType.string()
                self.fail(f"operator '{op}' on '{lt}' and '{rt}' is outside the Rust subset")
            case IRTernaryExpr(condition, yes, no):
                cond = self.value(condition, scope, IRType.bool())
                yes_scope = Scope(dict(scope.values), scope.indices | self._index_guard(condition))
                then, t = self.expression(yes, yes_scope, expected=expected)
                target_t = expected if (expected is not None and expected.kind == "nullable") else t
                if expected is not None and expected.kind == "nullable" and t != expected:
                    then, t = self.expression(yes, yes_scope, expected=target_t)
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
                call_args = tuple(self.argument(arg, scope, t) for arg, (_, t) in zip(args, fn.params))
                if self.caps.function_uses_env(callee):
                    call_args = (r.Name("env"), *call_args)
                return r.Try(r.Call(name, call_args)), fn.return_type
            case IRCallExpr("env.clock.now_ms_text", []):
                return r.Method(r.Method(r.Name("env"), "now_utc_millis"), "to_string"), IRType.string()
            case IRCallExpr("env.random.next_token", []):
                return r.Method(r.Method(r.Name("env"), "next_u64"), "to_string"), IRType.string()
            case IRCallExpr("env.random.next_bounded", [bound]):
                self.uses_env_bounded = True
                val = self.value(bound, scope, IRType.int())
                return r.Try(r.Call("env_next_bounded", (r.Name("env"), val))), IRType.int()
            case IRCallExpr("env.storage.get", [key]):
                k = self.value(key, scope, IRType.string())
                return r.Try(r.Method(r.Name("env"), "get_item", (r.Method(k, "as_str"),))), IRType.nullable(IRType.string(), "null")
            case IRCallExpr(callee, _) if callee.startswith("env.json."):
                self.fail("JSON capability lowering is not yet implemented in the Rust backend")
            case IRCallExpr("len", [arg]):
                val, t = self.expression(arg, scope)
                if t.kind == "list":
                    return r.Call("count_as_int", (r.Method(val, "len"),)), IRType.int()
                self.fail("only model lengths are supported in Rust transactions")
            case IRCallExpr("str.trim", [arg]):
                self.uses_js_trim = True
                val = self.value(arg, scope, IRType.string())
                return r.Call("js_trim", (r.Method(val, "as_str"),)), IRType.string()
            case IRCallExpr("str.to_lowercase", [arg]):
                val = self.value(arg, scope, IRType.string())
                return r.Method(val, "to_lowercase"), IRType.string()
            case IRCallExpr("str.utf16_len", [arg]):
                val = self.value(arg, scope, IRType.string())
                return r.Call("count_as_int", (r.Method(r.Method(val, "encode_utf16"), "count"),)), IRType.int()
            case IRCallExpr("str", [arg]):
                val, t = self.expression(arg, scope)
                if t.kind in ("int", "bool", "string"):
                    return (val if t.kind == "string" else r.Method(val, "to_string")), IRType.string()
                self.fail(f"cannot stringify '{t}' in Rust")
            case IRCallExpr("str.replace_all", [target, pat, rep]):
                self.uses_js_replace_all = True
                s = self.value(target, scope, IRType.string())
                p = self.value(pat, scope, IRType.string())
                rp = self.value(rep, scope, IRType.string())
                return r.Try(r.Call("js_replace_all", (r.Method(s, "as_str"), r.Method(p, "as_str"), r.Method(rp, "as_str")))), IRType.string()
            case IRCallExpr(callee, [left, right]) if callee in ("str.includes", "str.starts_with", "str.ends_with"):
                method = {"str.includes": "contains", "str.starts_with": "starts_with", "str.ends_with": "ends_with"}[callee]
                lhs = self.value(left, scope, IRType.string())
                rhs = self.value(right, scope, IRType.string())
                return r.Method(lhs, method, (r.Method(rhs, "as_str"),)), IRType.bool()
            case IRCallExpr("math.abs", [arg]):
                val = self.value(arg, scope, IRType.int())
                return r.Try(r.Method(r.Call("i32::checked_abs", (val,)), "ok_or", (r.Literal("collection arithmetic exceeds the supported i32 range"),))), IRType.int()
            case IRCallExpr(callee, args) if callee in ("math.min", "math.max") and len(args) >= 1:
                fn_name = "min" if callee == "math.min" else "max"
                acc = self.value(args[0], scope, IRType.int())
                for arg in args[1:]:
                    acc = r.Method(acc, fn_name, (self.value(arg, scope, IRType.int()),))
                return acc, IRType.int()
            case _:
                label = expr.callee if isinstance(expr, IRCallExpr) else type(expr).__name__
                self.fail(f"unsupported operation '{label}'")

    def _index_guard(self, expr):
        match expr:
            case IRBinaryExpr("&&",
                IRBinaryExpr(">=", lower, IRLiteralExpr(0, _)),
                IRBinaryExpr("<", upper, IRCallExpr("len", [source])),
            ) if lower == upper:
                if isinstance(source, IRVarRefExpr) and source.scope == "state" and not source.field_path and isinstance(lower, IRVarRefExpr) and lower.scope == "local":
                    return {(source.name, lower.name)}
                key = self._index_guard_key(source, lower)
                if key is not None:
                    return {key}
            case IRBinaryExpr("<", IRLiteralExpr(idx, t), IRCallExpr("len", [source])) if t.kind == "int" and isinstance(idx, int) and idx >= 0:
                return {(repr(source), "lit", str(idx))}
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
        for raw_name, (name, fn) in self.functions.items():
            params = tuple(
                (f"arg_{i}", replace(self.ty(t), reference="&") if t.kind == "struct" else self.ty(t))
                for i, (_, t) in enumerate(fn.params)
            )
            generics = ()
            if self.caps.function_uses_env(raw_name):
                params = (("env", r.Type("E", reference="&mut ")), *params)
                generics = ("E: super::env::Environment",)
            scope = Scope({
                ("event", raw): (r.Unary("*", r.Name(arg)) if t.kind == "struct" else r.Name(arg), t)
                for (raw, t), (arg, _) in zip(fn.params, params[1:] if generics else params)
            })
            result.append(r.Function(name, params, self.actions(fn.body, scope, fn.return_type), _result(self.ty(fn.return_type)), generics=generics))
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
        generics = ()
        if self.caps.event_uses_env(index):
            parameters = (("&mut self", None), ("env", r.Type("E", reference="&mut ")), *args)
            generics = ("E: super::env::Environment",)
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
                for path in self.plan.tracked_state_fields.get(name, ()):
                    field_key, _ = self.fields[self.plan.hosted_state[[s.name for s in self.plan.hosted_state].index(name)].value_type.struct_name][path[0]]
                    f_flag = _field("changes", self.tracked_flag(name, path[0]))
                    comparisons.append(r.Assign(f_flag, r.Binary(r.Field(r.Name(old), field_key), "!=", r.Field(_field("self", state_field), field_key))))
            dirty = flag if dirty is None else r.Binary(dirty, "||", flag)
        view = r.Try(r.Method(r.Name("self"), "refresh", (r.Name("changes"),)))
        return r.Function(
            f"dispatch_{index}", parameters,
            (r.Let("changes", r.Call("Changes::default"), mutable=True),
             *before, *statements, *comparisons,
             r.Return(r.Call("Ok", (r.Choose(dirty, r.Call("Some", (view,)), r.Name("None")),)))),
            result, "pub(super) ", generics=generics,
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
        derived_cache_types = tuple(_generic("Option", _generic("Rc", self.ty(d.value_type))) for d in self.plan.hosted_derived)
        derived_caches = tuple((f"derived_{j}", t) for j, t in enumerate(derived_cache_types))
        fields = (
            *((self.plan.collection_fields[c.name].value.replace("-", "_"), t)
              for c, t in zip(self.plan.collections, cache_types)),
            *((self.plan.derived_fields[d.name].replace("-", "_"), t)
              for d, t in zip(self.plan.hosted_derived, derived_cache_types)),
            *scalar_types,
        )
        change_fields_list = []
        for s in self.plan.hosted_state:
            if s.name in self.sources or s.name in self.plan.scalar_fields:
                change_fields_list.append((self.states[s.name], r.Type("bool")))
                for path in self.plan.tracked_state_fields.get(s.name, ()):
                    change_fields_list.append((self.tracked_flag(s.name, path[0]), r.Type("bool")))
        change_fields = tuple(change_fields_list)
        initializers = []
        for state in self.plan.hosted_state:
            value = self.value(state.initial_value, Scope({}), state.value_type)
            if state.name in self.sources:
                value = r.Call("Rc::new", (value,))
            initializers.append((self.states[state.name], value))
        initializers.extend((field, r.Name("None")) for field, _ in (*caches, *derived_caches))
        if self.uses_env:
            env_param = ("env" if self.caps.init_uses_env else "_env", r.Type("E", reference="&mut "))
            constructor = r.Function(
                "new", (env_param,), (r.Return(r.Call("Ok", (r.StructValue("Self", tuple(initializers)),))),),
                _result(r.Type("Self")), "pub(super) ", generics=("E: super::env::Environment",),
            )
        else:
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
                ("Clone", "PartialEq"), "pub(super) ",
            ))
        extra_helpers = []
        if self.uses_nullable_enum:
            extra_helpers.extend((
                r.Enum("Nullable", (
                    ("Undefined", None),
                    ("Null", None),
                    ("Value", r.Type("T")),
                ), ("Clone", "PartialEq"), "pub(super) ", ("T",)),
                r.Impl("Nullable<T>", (
                    r.Function("tag", (("&self", None),), (
                        r.IfLet("Nullable::Undefined", r.Name("self"), (r.Return(r.Literal(0)),)),
                        r.IfLet("Nullable::Null", r.Name("self"), (r.Return(r.Literal(1)),)),
                        r.Return(r.Literal(2)),
                    ), r.Type("i32"), "pub(super) "),
                    r.Function("as_value", (("&self", None),), (
                        r.IfLet("Nullable::Value(value)", r.Name("self"), (r.Return(r.Name("value")),)),
                        r.Evaluate(r.Call("panic!", (r.Literal("nullable value was absent"),))),
                    ), r.Type("T", reference="&"), "pub(super) "),
                    r.Function("into_value", (("self", None),), (
                        r.IfLet("Nullable::Value(value)", r.Name("self"), (r.Return(r.Name("value")),)),
                        r.Evaluate(r.Call("panic!", (r.Literal("nullable value was absent"),))),
                    ), r.Type("T"), "pub(super) "),
                ), generics=("T",)),
            ))
        if self.uses_js_trim:
            trim_cond = r.Call("matches!", (
                r.Name("c"),
                r.Name("'\\t' | '\\n' | '\\x0B' | '\\x0C' | '\\r' | ' ' | '\\u{00A0}' | '\\u{1680}' | '\\u{2000}'..='\\u{200A}' | '\\u{2028}' | '\\u{2029}' | '\\u{202F}' | '\\u{205F}' | '\\u{3000}' | '\\u{FEFF}'"),
            ))
            extra_helpers.append(r.Function("js_trim", (("value", r.Type("str", reference="&")),), (
                r.Return(r.Method(r.Method(r.Name("value"), "trim_matches", (r.Closure(("c",), (r.Return(trim_cond),)),)), "to_string")),
            ), r.Type("String")))
        if self.uses_js_rem:
            extra_helpers.append(r.Function("js_rem", (("lhs", r.Type("i32")), ("rhs", r.Type("i32"))), (
                r.If(r.Binary(r.Name("rhs"), "==", r.Literal(0)), (
                    r.Return(r.Call("Err", (r.Literal("modulo division failed"),))),
                )),
                r.If(r.Binary(r.Name("rhs"), "==", r.Literal(-1)), (
                    r.Return(r.Call("Ok", (r.Literal(0),))),
                )),
                r.Return(r.Call("Ok", (r.Binary(r.Name("lhs"), "%", r.Name("rhs")),))),
            ), _result(r.Type("i32"))))
        if self.uses_js_replace_all:
            extra_helpers.extend((
                r.Function("js_replace_sub", (
                    ("out", r.Type("String", reference="&mut ")),
                    ("value", r.Type("str", reference="&")),
                    ("start", r.Type("usize")),
                    ("end", r.Type("usize")),
                    ("replacement", r.Type("str", reference="&")),
                ), (
                    r.Let("iter", r.Method(r.Name("replacement"), "chars"), mutable=True),
                    r.Loop((
                        r.IfLet("Some(ch)", r.Method(r.Name("iter"), "next"), (
                            r.If(r.Binary(r.Name("ch"), "==", r.Name("'$'")), (
                                r.IfLet("Some(next)", r.Method(r.Name("iter"), "next"), (
                                    r.If(r.Binary(r.Name("next"), "==", r.Name("'$'")), (
                                        r.Evaluate(r.Method(r.Name("out"), "push", (r.Name("'$'"),))),
                                    ), (
                                        r.If(r.Binary(r.Name("next"), "==", r.Name("'&'")), (
                                            r.Evaluate(r.Method(r.Name("out"), "push_str", (r.Name("&value[start..end]"),))),
                                        ), (
                                            r.If(r.Binary(r.Name("next"), "==", r.Name("'`'")), (
                                                r.Evaluate(r.Method(r.Name("out"), "push_str", (r.Name("&value[..start]"),))),
                                            ), (
                                                r.If(r.Binary(r.Name("next"), "==", r.Name("'\\''")), (
                                                    r.Evaluate(r.Method(r.Name("out"), "push_str", (r.Name("&value[end..]"),))),
                                                ), (
                                                    r.Evaluate(r.Method(r.Name("out"), "push", (r.Name("'$'"),))),
                                                    r.Evaluate(r.Method(r.Name("out"), "push", (r.Name("next"),))),
                                                )),
                                            )),
                                        )),
                                    )),
                                ), (
                                    r.Evaluate(r.Method(r.Name("out"), "push", (r.Name("'$'"),))),
                                )),
                            ), (
                                r.Evaluate(r.Method(r.Name("out"), "push", (r.Name("ch"),))),
                            )),
                        ), (
                            r.Break(),
                        )),
                    )),
                )),
                r.Function("js_replace_all", (
                    ("value", r.Type("str", reference="&")),
                    ("search", r.Type("str", reference="&")),
                    ("replacement", r.Type("str", reference="&")),
                ), (
                    r.If(r.Method(r.Name("search"), "is_empty"), (
                        r.If(r.Method(r.Method(r.Name("value"), "chars"), "any", (
                            r.Closure(("c",), (r.Return(r.Binary(r.Name("c as u32"), ">", r.Name("0xFFFF"))),)),
                        )), (
                            r.Return(r.Call("Err", (r.Literal("empty replaceAll on non-BMP text requires UTF-16 surrogate splitting"),))),
                        )),
                        r.Let("out", r.Call("String::new"), mutable=True),
                        r.Evaluate(r.Call("js_replace_sub", (r.Name("&mut out"), r.Name("value"), r.Literal(0), r.Literal(0), r.Name("replacement")))),
                        r.For("(pos, ch)", r.Method(r.Name("value"), "char_indices"), (
                            r.Evaluate(r.Method(r.Name("out"), "push", (r.Name("ch"),))),
                            r.Let("next", r.Binary(r.Name("pos"), "+", r.Method(r.Name("ch"), "len_utf8"))),
                            r.Evaluate(r.Call("js_replace_sub", (r.Name("&mut out"), r.Name("value"), r.Name("next"), r.Name("next"), r.Name("replacement")))),
                        )),
                        r.Return(r.Call("Ok", (r.Name("out"),))),
                    )),
                    r.Let("out", r.Call("String::new"), mutable=True),
                    r.Let("pos", r.Literal(0), r.Type("usize"), mutable=True),
                    r.Loop((
                        r.IfLet("Some(rel)", r.Method(r.Name("value[pos..]"), "find", (r.Name("search"),)), (
                            r.Let("start", r.Binary(r.Name("pos"), "+", r.Name("rel"))),
                            r.Let("end", r.Binary(r.Name("start"), "+", r.Method(r.Name("search"), "len"))),
                            r.Evaluate(r.Method(r.Name("out"), "push_str", (r.Name("&value[pos..start]"),))),
                            r.Evaluate(r.Call("js_replace_sub", (r.Name("&mut out"), r.Name("value"), r.Name("start"), r.Name("end"), r.Name("replacement")))),
                            r.Assign(r.Name("pos"), r.Name("end")),
                        ), (
                            r.Evaluate(r.Method(r.Name("out"), "push_str", (r.Name("&value[pos..]"),))),
                            r.Break(),
                        )),
                    )),
                    r.Return(r.Call("Ok", (r.Name("out"),))),
                ), _result(r.Type("String"))),
            ))
        if self.uses_env_bounded:
            extra_helpers.append(r.Function(
                "env_next_bounded",
                (("env", r.Type("E", reference="&mut ")), ("bound", r.Type("i32"))),
                (
                    r.If(r.Binary(r.Name("bound"), "<=", r.Literal(0)), (
                        r.Return(r.Call("Err", (r.Literal("random bound must be positive"),))),
                    )),
                    r.Return(r.Call("Ok", (r.Name("(env.next_u64() % (bound as u64)) as i32"),))),
                ),
                _result(r.Type("i32")),
                generics=("E: super::env::Environment",),
            ))
        needs_bound = self.uses_max_rows or any(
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
            *extra_helpers,
            *records, r.Struct("State", (*state_types, *caches, *derived_caches), ("Clone",), "pub(super) "),
            r.Struct("Changes", change_fields, ("Default",)),
            r.Struct("View", tuple((f"pub(super) {n}", t) for n, t in fields), visibility="pub(super) "),
            count, *((index,) if any(
                isinstance(stmt, (IRIndexExpr, IRCollectionMutateAction)) and (
                    not isinstance(stmt, IRCollectionMutateAction) or stmt.index is not None
                )
                for port in self.plan.events for stmt in walk(port.actions)
            ) or any(
                isinstance(stmt, IRIndexExpr) for fn in self.needed for stmt in walk(fn.body)
            ) or any(
                isinstance(stmt, IRIndexExpr) for d in self.plan.hosted_derived for stmt in walk(d.expression)
            ) else ()),
            *pure, r.Impl("State", (constructor, refresh, view, *transactions)),
        ), ("use std::{convert::TryFrom, rc::Rc};",))
