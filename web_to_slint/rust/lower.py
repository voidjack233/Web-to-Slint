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
        self.collection_indices = {c.name: i for i, c in enumerate(plan.collections)}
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
        self.uses_js_math_round = False
        self.uses_js_math_min = False
        self.uses_js_math_max = False
        self.uses_js_math_sign = False
        self.uses_js_pow = False
        self.uses_js_is_integer = False
        self.uses_js_is_safe_integer = False
        self.uses_js_float_to_string = False
        self.uses_js_float_truthy = False
        self.uses_js_same_value = False
        self.uses_cache_eq = False
        self.uses_i64_to_f64 = False
        self.uses_i64_to_i32 = False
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
            case "int64":
                return r.Type("i64")
            case "float":
                return r.Type("f64")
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

    def _type_contains_float(self, t, seen=frozenset()):
        if t.kind == "float":
            return True
        if t.kind in ("list", "nullable") and t.element_type is not None:
            return self._type_contains_float(t.element_type, seen)
        if t.kind == "struct" and t.struct_name in self.fields and t.struct_name not in seen:
            return any(self._type_contains_float(ft, seen | {t.struct_name}) for _, ft in self.fields[t.struct_name].values())
        return False

    def _type_contains_int64(self, t, seen=frozenset()):
        if t.kind == "int64":
            return True
        if t.kind in ("list", "nullable") and t.element_type is not None:
            return self._type_contains_int64(t.element_type, seen)
        if t.kind == "struct" and t.struct_name in self.fields and t.struct_name not in seen:
            return any(self._type_contains_int64(ft, seen | {t.struct_name}) for _, ft in self.fields[t.struct_name].values())
        return False

    def _expr_prefers_float(self, expr, scope, _seen_consts=frozenset()):
        match expr:
            case IRLiteralExpr(_, t):
                return t.kind == "float"
            case IRVarRefExpr("const", name, path) if not path and name in self.constants and name not in _seen_consts:
                return self._expr_prefers_float(self.constants[name].value, Scope({}), _seen_consts | {name})
            case IRVarRefExpr() | IRIndexExpr():
                t = self._infer_simple_type(expr, scope, _seen_consts)
                return t is not None and t.kind == "float"
            case IRCollectionExpr():
                return expr.value_type.kind == "float"
            case IRFieldAccessExpr(target, field):
                t = self._infer_simple_type(target, scope, _seen_consts)
                if t is not None and t.kind == "nullable":
                    return field == "value" and t.element_type is not None and t.element_type.kind == "float"
                if t is not None and t.kind == "struct" and t.struct_name in self.fields and field in self.fields[t.struct_name]:
                    return self.fields[t.struct_name][field][1].kind == "float"
                return False
            case IRUnaryExpr(op, operand) if op in ("-", "+"):
                return self._expr_prefers_float(operand, scope, _seen_consts)
            case IRBinaryExpr(op, left, right):
                if op in ("/", "**"):
                    return True
                if op in ("+", "-", "*", "%"):
                    return (
                        self._expr_prefers_float(left, scope, _seen_consts)
                        or self._expr_prefers_float(right, scope, _seen_consts)
                    )
                return False
            case IRTernaryExpr(_, yes, no):
                return (
                    self._expr_prefers_float(yes, scope, _seen_consts)
                    or self._expr_prefers_float(no, scope, _seen_consts)
                )
            case IRCallExpr(callee, args):
                if callee in (
                    "math.floor", "math.ceil", "math.round", "math.trunc",
                    "math.sqrt", "math.pow", "math.sign", "int64.to_float",
                ):
                    return True
                if callee in ("math.abs", "math.min", "math.max"):
                    return any(self._expr_prefers_float(a, scope, _seen_consts) for a in args)
                if callee in self.functions:
                    return self.functions[callee][1].return_type.kind == "float"
                return False
            case _:
                return False

    def _infer_simple_type(self, expr, scope, _seen_consts=frozenset()):
        if isinstance(expr, IRLiteralExpr):
            return expr.value_type
        if isinstance(expr, IRVarRefExpr):
            if expr.scope == "const" and expr.name in self.constants and expr.name not in _seen_consts:
                t = self._infer_simple_type(self.constants[expr.name].value, Scope({}), _seen_consts | {expr.name})
                if t is None:
                    t = self.constants[expr.name].value_type
            else:
                entry = scope.values.get((expr.scope, expr.name))
                if entry is None:
                    return None
                _, t = entry
            for field in expr.field_path:
                if t.kind == "nullable":
                    t = IRType.int() if field == "tag" else t.element_type
                elif t.kind == "struct" and t.struct_name in self.fields and field in self.fields[t.struct_name]:
                    _, t = self.fields[t.struct_name][field]
                else:
                    return None
            return t
        if isinstance(expr, IRTernaryExpr):
            yt = self._infer_simple_type(expr.when_true, scope, _seen_consts)
            nt = self._infer_simple_type(expr.when_false, scope, _seen_consts)
            if (yt is not None and yt.kind == "float") or (nt is not None and nt.kind == "float"):
                return IRType.float()
            return yt if yt is not None else nt
        if isinstance(expr, IRFieldAccessExpr):
            t = self._infer_simple_type(expr.target, scope, _seen_consts)
            if t is None:
                return None
            if t.kind == "nullable":
                return IRType.int() if expr.field == "tag" else t.element_type
            if t.kind == "struct" and t.struct_name in self.fields and expr.field in self.fields[t.struct_name]:
                return self.fields[t.struct_name][expr.field][1]
        if isinstance(expr, IRIndexExpr):
            target_t = self._infer_simple_type(expr.target, scope, _seen_consts)
            return target_t.element_type if target_t is not None and target_t.kind == "list" else None
        if isinstance(expr, IRCollectionExpr):
            return expr.value_type
        if isinstance(expr, IRStructLiteralExpr) and expr.struct_name:
            return IRType.struct_ref(expr.struct_name)
        if isinstance(expr, IRListLiteralExpr) and expr.element_type is not None:
            return IRType.list_of(expr.element_type)
        if isinstance(expr, IRCallExpr) and expr.callee in self.functions:
            return self.functions[expr.callee][1].return_type
        return None

    def _cache_unequal(self, old_expr, new_expr, t):
        if t.kind == "float":
            self.uses_js_same_value = True
            return r.Unary("!", r.Call("js_same_value_f64", (old_expr, new_expr)))
        if self._type_contains_float(t):
            self.uses_js_same_value = True
            self.uses_cache_eq = True
            return r.Unary("!", r.Method(old_expr, "w2s_cache_eq", (r.Unary("&", new_expr),)))
        return r.Binary(old_expr, "!=", new_expr)

    def value(self, expr, scope, expected=None):
        value, t = self.expression(expr, scope, expected=expected)
        if expected is not None and t == IRType.int() and expected == IRType.float():
            return r.Call("f64::from", (value,))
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
                if t.kind == "int":
                    if expected == IRType.float():
                        return r.Literal(float(value)), IRType.float()
                    if not -(2**31) <= value < 2**31:
                        self.fail(f"integer {value} exceeds the Slint int range")
                if t.kind == "int64":
                    if not -(2**63) <= value < 2**63:
                        self.fail(f"integer {value} exceeds the i64 range")
                    return r.Int64Literal(int(value)), t
                if t.kind == "float":
                    return r.Literal(float(value)), t
                literal = r.Literal(value)
                return (r.Call("String::from", (literal,)) if t.kind == "string" else literal), t
            case IRVarRefExpr("const", name, path) if name in self.constants:
                base, t = self.expression(self.constants[name].value, Scope({}), expected=None if path else expected)
                for field in path:
                    base, t = self.member(base, t, field)
                return base, t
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
                if expected == IRType.float():
                    return r.Literal(float(-value)), IRType.float()
                return self.expression(IRLiteralExpr(-value, t), scope)
            case IRUnaryExpr("-", IRLiteralExpr(value, t)) if t.kind == "float":
                return r.Literal(-float(value)), t
            case IRUnaryExpr("-", IRLiteralExpr(value, t)) if t.kind == "int64":
                return self.expression(IRLiteralExpr(-value, t), scope)
            case IRUnaryExpr("+", operand):
                if expected == IRType.float() or self._expr_prefers_float(operand, scope):
                    return self.value(operand, scope, IRType.float()), IRType.float()
                return self.expression(operand, scope, expected=expected)
            case IRUnaryExpr("-", operand):
                if expected == IRType.float() or self._expr_prefers_float(operand, scope):
                    return r.Unary("-", self.value(operand, scope, IRType.float())), IRType.float()
                val, ot = self.expression(operand, scope)
                if ot.kind == "int64":
                    checked = r.Call("i64::checked_neg", (val,))
                    return r.Try(r.Method(checked, "ok_or", (r.Literal("timestamp arithmetic exceeds the supported i64 range"),))), IRType.int64()
                if ot.kind != "int":
                    self.fail(f"expected 'int', got '{ot}'")
                checked = r.Call("i32::checked_neg", (val,))
                return r.Try(r.Method(checked, "ok_or", (r.Literal("collection arithmetic exceeds the supported i32 range"),))), IRType.int()
            case IRBinaryExpr(op, left, right):
                if op in ("/", "**") or (
                    op in ("+", "-", "*", "%")
                    and (expected == IRType.float() or self._expr_prefers_float(left, scope) or self._expr_prefers_float(right, scope))
                ):
                    lhs = self.value(left, scope, IRType.float())
                    rhs = self.value(right, scope, IRType.float())
                    if op == "**":
                        self.uses_js_pow = True
                        return r.Call("js_pow", (lhs, rhs)), IRType.float()
                    return r.Binary(lhs, op, rhs), IRType.float()
                if op in ("==", "!=", "<", "<=", ">", ">=") and (
                    self._expr_prefers_float(left, scope) or self._expr_prefers_float(right, scope)
                ):
                    lhs = self.value(left, scope, IRType.float())
                    rhs = self.value(right, scope, IRType.float())
                    return r.Binary(lhs, op, rhs), IRType.bool()
                lhs, lt = self.expression(left, scope)
                rhs, rt = self.expression(right, scope)
                if op in ("==", "!=") and lt == rt and lt.kind in {"bool", "int", "int64", "string"}:
                    return r.Binary(lhs, op, rhs), IRType.bool()
                if op in ("<", "<=", ">", ">=") and lt == rt and lt.kind in {"int", "int64"}:
                    return r.Binary(lhs, op, rhs), IRType.bool()
                if op in ("<", "<=", ">", ">=") and lt == rt == IRType.string():
                    cmp = r.Method(r.Method(lhs, "encode_utf16"), "cmp", (r.Method(rhs, "encode_utf16"),))
                    relation = {"<": "is_lt", "<=": "is_le", ">": "is_gt", ">=": "is_ge"}[op]
                    return r.Method(cmp, relation), IRType.bool()
                if op in ("+", "-", "*") and lt == rt == IRType.int():
                    method = {"+": "checked_add", "-": "checked_sub", "*": "checked_mul"}[op]
                    checked = (
                        r.Call(f"i32::{method}", (lhs, rhs))
                        if isinstance(lhs, r.Literal)
                        else r.Method(lhs, method, (rhs,))
                    )
                    return r.Try(r.Method(checked, "ok_or", (r.Literal("collection arithmetic exceeds the supported i32 range"),))), IRType.int()
                if op in ("+", "-", "*") and lt == rt == IRType.int64():
                    method = {"+": "checked_add", "-": "checked_sub", "*": "checked_mul"}[op]
                    checked = (
                        r.Call(f"i64::{method}", (lhs, rhs))
                        if isinstance(lhs, r.Int64Literal)
                        else r.Method(lhs, method, (rhs,))
                    )
                    return r.Try(r.Method(checked, "ok_or", (r.Literal("timestamp arithmetic exceeds the supported i64 range"),))), IRType.int64()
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
                branch_expected = expected
                if branch_expected is None and (self._expr_prefers_float(yes, yes_scope) or self._expr_prefers_float(no, scope)):
                    branch_expected = IRType.float()
                then, t = self.expression(yes, yes_scope, expected=branch_expected)
                target_t = expected if (expected is not None and expected.kind == "nullable") else t
                if expected is not None and expected.kind == "nullable" and t != expected:
                    then, t = self.expression(yes, yes_scope, expected=target_t)
                if t == IRType.int() and branch_expected == IRType.float():
                    then = r.Call("f64::from", (then,))
                    t = IRType.float()
                return r.Choose(cond, then, self.value(no, scope, t)), t
            case IRTemplateExpr(parts):
                result = r.Call("String::new")
                for part in parts:
                    text, t = (r.Literal(part), IRType.string()) if isinstance(part, str) else self.expression(part, scope)
                    if not isinstance(part, str):
                        if t.kind == "float":
                            self.uses_js_float_to_string = True
                            text = r.Method(r.Call("js_float_to_string", (text,)), "as_str")
                        elif t.kind in {"int", "int64", "bool", "string"}:
                            text = r.Method(text if t.kind == "string" else r.Method(text, "to_string"), "as_str")
                        else:
                            self.fail("template interpolation requires a primitive")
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
                if t.kind == "float":
                    self.uses_js_float_to_string = True
                    return r.Call("js_float_to_string", (val,)), IRType.string()
                if t.kind in ("int", "int64", "bool", "string"):
                    return (val if t.kind == "string" else r.Method(val, "to_string")), IRType.string()
                self.fail(f"cannot stringify '{t}' in Rust")
            case IRCallExpr("bool.from_float", [arg]):
                self.uses_js_float_truthy = True
                return r.Call("js_float_truthy", (self.value(arg, scope, IRType.float()),)), IRType.bool()
            case IRCallExpr("int64.from_int", [arg]):
                return r.Call("i64::from", (self.value(arg, scope, IRType.int()),)), IRType.int64()
            case IRCallExpr("int64.to_string", [arg]):
                return r.Method(self.value(arg, scope, IRType.int64()), "to_string"), IRType.string()
            case IRCallExpr("int64.to_float", [arg]):
                self.uses_i64_to_f64 = True
                return r.Try(r.Call("js_i64_to_f64_exact", (self.value(arg, scope, IRType.int64()),))), IRType.float()
            case IRCallExpr("int64.to_int", [arg]):
                self.uses_i64_to_i32 = True
                return r.Try(r.Call("js_i64_to_i32", (self.value(arg, scope, IRType.int64()),))), IRType.int()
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
                if expected == IRType.float() or self._expr_prefers_float(arg, scope):
                    return r.Method(self.value(arg, scope, IRType.float()), "abs"), IRType.float()
                val = self.value(arg, scope, IRType.int())
                return r.Try(r.Method(r.Call("i32::checked_abs", (val,)), "ok_or", (r.Literal("collection arithmetic exceeds the supported i32 range"),))), IRType.int()
            case IRCallExpr("math.floor", [arg]):
                return r.Method(self.value(arg, scope, IRType.float()), "floor"), IRType.float()
            case IRCallExpr("math.ceil", [arg]):
                return r.Method(self.value(arg, scope, IRType.float()), "ceil"), IRType.float()
            case IRCallExpr("math.trunc", [arg]):
                return r.Method(self.value(arg, scope, IRType.float()), "trunc"), IRType.float()
            case IRCallExpr("math.sqrt", [arg]):
                return r.Method(self.value(arg, scope, IRType.float()), "sqrt"), IRType.float()
            case IRCallExpr("math.round", [arg]):
                self.uses_js_math_round = True
                return r.Call("js_math_round", (self.value(arg, scope, IRType.float()),)), IRType.float()
            case IRCallExpr("math.sign", [arg]):
                self.uses_js_math_sign = True
                return r.Call("js_math_sign", (self.value(arg, scope, IRType.float()),)), IRType.float()
            case IRCallExpr("math.pow", [base, exp]):
                self.uses_js_pow = True
                return r.Call("js_pow", (self.value(base, scope, IRType.float()), self.value(exp, scope, IRType.float()))), IRType.float()
            case IRCallExpr("math.is_nan", [arg]):
                return r.Method(self.value(arg, scope, IRType.float()), "is_nan"), IRType.bool()
            case IRCallExpr("math.is_finite", [arg]):
                return r.Method(self.value(arg, scope, IRType.float()), "is_finite"), IRType.bool()
            case IRCallExpr("math.is_integer", [arg]):
                self.uses_js_is_integer = True
                return r.Call("js_is_integer", (self.value(arg, scope, IRType.float()),)), IRType.bool()
            case IRCallExpr("math.is_safe_integer", [arg]):
                self.uses_js_is_safe_integer = True
                return r.Call("js_is_safe_integer", (self.value(arg, scope, IRType.float()),)), IRType.bool()
            case IRCallExpr(callee, args) if callee in ("math.min", "math.max") and len(args) >= 1:
                if expected == IRType.float() or any(self._expr_prefers_float(a, scope) for a in args):
                    helper = "js_math_min" if callee == "math.min" else "js_math_max"
                    if callee == "math.min":
                        self.uses_js_math_min = True
                    else:
                        self.uses_js_math_max = True
                    acc = self.value(args[0], scope, IRType.float())
                    for arg in args[1:]:
                        acc = r.Call(helper, (acc, self.value(arg, scope, IRType.float())))
                    return acc, IRType.float()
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

    def model_revision(self, name):
        return f"model_revision_{self.collection_indices[name]}"

    def event(self, index: int, port: EventPort):
        scope = self.state_scope()
        args = tuple((f"input_{i}", self.ty(t)) for i, (_, t) in enumerate(port.arguments))
        scope.values.update({
            ("event", ref.name): (r.Name(name), t)
            for (ref, t), (name, _) in zip(port.arguments, args)
        })
        for i, collection in enumerate(self.plan.collections):
            if collection.value_type.kind != "list":
                cache = _field("self", f"collection_{i}")
                cached = r.Method(r.Method(cache, "as_deref"), "expect",
                                  (r.Literal("collection cache was initialized"),))
                scope.values["derived", collection.name] = (r.Unary("*", cached), collection.value_type)
        for j, derived in enumerate(self.plan.hosted_derived):
            cache = _field("self", f"derived_{j}")
            cached = r.Method(r.Method(cache, "as_deref"), "expect",
                              (r.Literal("derived cache was initialized"),))
            scope.values["derived", derived.name] = (r.Unary("*", cached), derived.value_type)
        captures = []
        for capture in port.rows:
            i = self.collection_indices[capture.collection]
            elem = self.plan.collections[i].value_type.element_type
            revision = scope.values["event", capture.revision][0]
            row_index = scope.values["event", capture.index][0]
            stale = r.Binary(revision, "!=", _field("self", self.model_revision(capture.collection)))
            error = r.Call("Err", (r.Literal("stale collection row callback"),))
            captures.append(r.If(r.Binary(stale, "||", r.Binary(row_index, "<", r.Literal(0))), (
                r.Return(error),
            )))
            slot = _field("self", f"collection_{i}")
            rows = r.Try(r.Method(r.Method(slot, "as_deref"), "ok_or", (r.Literal("model was not published"),)))
            find = r.Method(rows, "get", (r.Cast(row_index, r.Type("usize")),))
            value = r.Try(r.Method(r.Method(find, "cloned"), "ok_or", (r.Literal("stale collection row index"),)))
            captures.append(r.Let(capture.name, value, self.ty(elem)))
            scope.values["local", capture.name] = (r.Name(capture.name), elem)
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
                   (s.name in self.plan.scalar_fields or s.name in self.sources or self._type_contains_int64(s.value_type))]
        state_by_name = {s.name: s for s in self.plan.hosted_state}
        before = []
        comparisons = []
        dirty = None
        for name in touched:
            state_field = self.states[name]
            flag = _field("changes", state_field)
            st_t = state_by_name[name].value_type
            if name in self.sources and self._type_contains_float(st_t):
                old = "old_" + state_field
                current = _field("self", state_field)
                before.append(r.Let(old, r.Method(current, "clone")))
                old_rows = r.Method(r.Name(old), "as_ref")
                new_rows = r.Method(current, "as_ref")
                same_vector = r.Call("Rc::ptr_eq", (r.Unary("&", r.Name(old)), r.Unary("&", current)))
                comparisons.append(r.Assign(flag, r.Binary(
                    r.Unary("!", same_vector), "&&", self._cache_unequal(old_rows, new_rows, st_t)
                )))
            elif name in self.plan.scalar_fields or self._type_contains_int64(st_t):
                old = "old_" + state_field
                before.append(r.Let(old, self.value(IRVarRefExpr("state", name), scope)))
                comparisons.append(r.Assign(flag, self._cache_unequal(r.Name(old), _field("self", state_field), st_t)))
                for path in self.plan.tracked_state_fields.get(name, ()):
                    field_key, field_t = self.fields[st_t.struct_name][path[0]]
                    f_flag = _field("changes", self.tracked_flag(name, path[0]))
                    comparisons.append(r.Assign(f_flag, self._cache_unequal(r.Field(r.Name(old), field_key), r.Field(_field("self", state_field), field_key), field_t)))
            dirty = flag if dirty is None else r.Binary(dirty, "||", flag)
        view = r.Try(r.Method(r.Name("self"), "refresh", (r.Name("changes"),)))
        return r.Function(
            f"dispatch_{index}", parameters,
            (r.Let("changes", r.Call("Changes::default"), mutable=True),
             *captures, *before, *statements, *comparisons,
             r.Return(r.Call("Ok", (r.Choose(dirty, r.Call("Some", (view,)), r.Name("None")),)))),
            result, "pub(super) ", generics=generics,
        )

    def logic(self):
        pure = self.pure()
        state_types = tuple(
            (self.states[s.name], _generic("Rc", self.ty(s.value_type)) if s.name in self.sources else self.ty(s.value_type))
            for s in self.plan.hosted_state
        )
        patch_states = self.plan.model_state_projections
        scalar_types = tuple(
            (self.plan.scalar_fields[s.name].replace("-", "_"),
             _generic("Option", self.ty(s.value_type)) if s.name in patch_states else self.ty(s.value_type))
            for s in self.plan.hosted_state if s.name in self.plan.scalar_fields
        )
        cache_types = tuple(_generic("Option", _generic("Rc", self.ty(c.value_type))) for c in self.plan.collections)
        caches = tuple((f"collection_{i}", t) for i, t in enumerate(cache_types))
        derived_cache_types = tuple(_generic("Option", _generic("Rc", self.ty(d.value_type))) for d in self.plan.hosted_derived)
        derived_caches = tuple((f"derived_{j}", t) for j, t in enumerate(derived_cache_types))
        revisions = tuple((self.model_revision(c.name), r.Type("i32"))
                          for c in self.plan.collections if c.name in self.plan.model_rows)
        fields = (
            *((self.plan.collection_fields[c.name].value.replace("-", "_"), t)
              for c, t in zip(self.plan.collections, cache_types)),
            *((self.plan.derived_fields[d.name].replace("-", "_"), t)
              for d, t in zip(self.plan.hosted_derived, derived_cache_types)),
            *scalar_types, *revisions,
        )
        change_fields_list = [("initial", r.Type("bool"))] if patch_states else []
        for s in self.plan.hosted_state:
            if s.name in self.sources or s.name in self.plan.scalar_fields or self._type_contains_int64(s.value_type):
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
        initializers.extend((field, r.Literal(0)) for field, _ in revisions)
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
        scalar_values = []
        for s in self.plan.hosted_state:
            if field := self.plan.scalar_fields.get(s.name):
                value = self.value(IRVarRefExpr("state", s.name), stage_scope)
                if s.name in patch_states:
                    dirty = r.Binary(_field("changes", "initial"), "||", _field("changes", self.states[s.name]))
                    value = r.Choose(dirty, r.Call("Some", (value,)), r.Name("None"))
                scalar_values.append((field.replace("-", "_"), value))
        revision_values = tuple((field, _field("self", field)) for field, _ in revisions)
        refresh = r.Function("refresh", (("&mut self", None), ("changes", r.Type("Changes"))), (
            *steps, r.Return(r.Call("Ok", (r.StructValue("View", (*results, *scalar_values, *revision_values)),))),
        ), _result(r.Type("View")))
        initial_changes = r.Call("Changes::default")
        if patch_states:
            initial_changes = r.Block((
                r.Let("changes", initial_changes, mutable=True),
                r.Assign(_field("changes", "initial"), r.Literal(True)),
            ), r.Name("changes"))
        view = r.Function("view", (("&mut self", None),), (
            r.Return(r.Method(r.Name("self"), "refresh", (initial_changes,))),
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
        record_sources = []
        # Field types register nested domain structs as they are reached.
        while len(records) < len(self.domain):
            source_name = list(self.domain)[len(records)]
            record_sources.append(source_name)
            struct_has_float = self._type_contains_float(IRType.struct_ref(source_name))
            derives = ("Clone",) if struct_has_float else ("Clone", "PartialEq")
            records.append(r.Struct(
                self.domain[source_name],
                tuple((f"pub(super) {n}", self.ty(t)) for n, t in self.fields[source_name].values()),
                derives, "pub(super) ",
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
        if self.uses_js_same_value:
            extra_helpers.append(r.Function(
                "js_same_value_f64",
                (("a", r.Type("f64")), ("b", r.Type("f64"))),
                (r.Return(r.Name("(a.is_nan() && b.is_nan()) || a.to_bits() == b.to_bits()")),),
                r.Type("bool"),
            ))
        if self.uses_cache_eq:
            # Structural cache equality (Object.is semantics for f64) kept separate from Rust PartialEq.
            extra_helpers.extend((
                r.Trait("W2sCacheEq", ("fn w2s_cache_eq(&self, other: &Self) -> bool;",)),
                r.Impl("f64", (
                    r.Function("w2s_cache_eq", (("&self", None), ("other", r.Type("Self", reference="&"))), (
                        r.Return(r.Call("js_same_value_f64", (r.Name("*self"), r.Name("*other")))),
                    ), r.Type("bool")),
                ), "W2sCacheEq"),
                *(
                    r.Impl(prim, (
                        r.Function("w2s_cache_eq", (("&self", None), ("other", r.Type("Self", reference="&"))), (
                            r.Return(r.Name("self == other")),
                        ), r.Type("bool")),
                    ), "W2sCacheEq")
                    for prim in ("i32", "i64", "bool", "String")
                ),
                r.Impl("Option<T>", (
                    r.Function("w2s_cache_eq", (("&self", None), ("other", r.Type("Self", reference="&"))), (
                        r.Return(r.Name("match (self, other) { (None, None) => true, (Some(a), Some(b)) => a.w2s_cache_eq(b), _ => false }")),
                    ), r.Type("bool")),
                ), "W2sCacheEq", generics=("T: W2sCacheEq",)),
                r.Impl("Vec<T>", (
                    r.Function("w2s_cache_eq", (("&self", None), ("other", r.Type("Self", reference="&"))), (
                        r.Return(r.Name("self.len() == other.len() && self.iter().zip(other.iter()).all(|(a, b)| a.w2s_cache_eq(b))")),
                    ), r.Type("bool")),
                ), "W2sCacheEq", generics=("T: W2sCacheEq",)),
            ))
            if self.uses_nullable_enum:
                extra_helpers.append(r.Impl("Nullable<T>", (
                    r.Function("w2s_cache_eq", (("&self", None), ("other", r.Type("Self", reference="&"))), (
                        r.Return(r.Name("match (self, other) { (Nullable::Undefined, Nullable::Undefined) | (Nullable::Null, Nullable::Null) => true, (Nullable::Value(a), Nullable::Value(b)) => a.w2s_cache_eq(b), _ => false }")),
                    ), r.Type("bool")),
                ), "W2sCacheEq", generics=("T: W2sCacheEq",)))
            for source_name in record_sources:
                rname = self.domain[source_name]
                if self._type_contains_float(IRType.struct_ref(source_name)):
                    conj = " && ".join(f"self.{fn}.w2s_cache_eq(&other.{fn})" for fn, _ in self.fields[source_name].values())
                    extra_helpers.append(r.Impl(rname, (
                        r.Function("w2s_cache_eq", (("&self", None), ("other", r.Type("Self", reference="&"))), (
                            r.Return(r.Name(conj)),
                        ), r.Type("bool")),
                    ), "W2sCacheEq"))
                else:
                    extra_helpers.append(r.Impl(rname, (
                        r.Function("w2s_cache_eq", (("&self", None), ("other", r.Type("Self", reference="&"))), (
                            r.Return(r.Name("self == other")),
                        ), r.Type("bool")),
                    ), "W2sCacheEq"))
        if self.uses_js_math_round:
            extra_helpers.append(r.Function("js_math_round", (("x", r.Type("f64")),), (
                r.If(r.Name("!x.is_finite() || x == 0.0"), (r.Return(r.Name("x")),)),
                r.If(r.Name("x >= -0.5 && x < 0.0"), (r.Return(r.Literal(-0.0)),)),
                r.If(r.Name("x.abs() >= 4_503_599_627_370_496.0"), (r.Return(r.Name("x")),)),
                r.Let("f", r.Name("x.floor()")),
                r.Return(r.Name("if x - f >= 0.5 { f + 1.0 } else { f }")),
            ), r.Type("f64")))
        if self.uses_js_math_min:
            extra_helpers.append(r.Function("js_math_min", (("a", r.Type("f64")), ("b", r.Type("f64"))), (
                r.If(r.Name("a.is_nan() || b.is_nan()"), (r.Return(r.Literal(float("nan"))),)),
                r.If(r.Name("a == 0.0 && b == 0.0"), (r.Return(r.Name("if a.is_sign_negative() || b.is_sign_negative() { -0.0 } else { 0.0 }")),)),
                r.Return(r.Name("if a < b { a } else { b }")),
            ), r.Type("f64")))
        if self.uses_js_math_max:
            extra_helpers.append(r.Function("js_math_max", (("a", r.Type("f64")), ("b", r.Type("f64"))), (
                r.If(r.Name("a.is_nan() || b.is_nan()"), (r.Return(r.Literal(float("nan"))),)),
                r.If(r.Name("a == 0.0 && b == 0.0"), (r.Return(r.Name("if a.is_sign_positive() || b.is_sign_positive() { 0.0 } else { -0.0 }")),)),
                r.Return(r.Name("if a > b { a } else { b }")),
            ), r.Type("f64")))
        if self.uses_js_math_sign:
            extra_helpers.append(r.Function("js_math_sign", (("x", r.Type("f64")),), (
                r.If(r.Name("x.is_nan() || x == 0.0"), (r.Return(r.Name("x")),)),
                r.Return(r.Name("if x > 0.0 { 1.0 } else { -1.0 }")),
            ), r.Type("f64")))
        if self.uses_js_pow:
            extra_helpers.append(r.Function("js_pow", (("base", r.Type("f64")), ("exp", r.Type("f64"))), (
                r.If(r.Name("exp.is_nan()"), (r.Return(r.Literal(float("nan"))),)),
                r.If(r.Name("exp == 0.0"), (r.Return(r.Literal(1.0)),)),
                r.If(r.Name("base.abs() == 1.0 && exp.is_infinite()"), (r.Return(r.Literal(float("nan"))),)),
                r.Return(r.Name("base.powf(exp)")),
            ), r.Type("f64")))
        if self.uses_js_is_integer:
            extra_helpers.append(r.Function("js_is_integer", (("x", r.Type("f64")),), (
                r.Return(r.Name("x.is_finite() && x.trunc() == x")),
            ), r.Type("bool")))
        if self.uses_js_is_safe_integer:
            extra_helpers.append(r.Function("js_is_safe_integer", (("x", r.Type("f64")),), (
                r.Return(r.Name("x.is_finite() && x.trunc() == x && x.abs() <= 9_007_199_254_740_991.0")),
            ), r.Type("bool")))
        if self.uses_js_float_truthy:
            extra_helpers.append(r.Function("js_float_truthy", (("x", r.Type("f64")),), (
                r.Return(r.Name("x != 0.0 && !x.is_nan()")),
            ), r.Type("bool")))
        if self.uses_js_float_to_string:
            extra_helpers.append(r.Function("js_float_to_string", (("value", r.Type("f64")),), (
                r.If(r.Name("value.is_nan()"), (r.Return(r.Call("String::from", (r.Literal("NaN"),))),)),
                r.If(r.Name("value == f64::INFINITY"), (r.Return(r.Call("String::from", (r.Literal("Infinity"),))),)),
                r.If(r.Name("value == f64::NEG_INFINITY"), (r.Return(r.Call("String::from", (r.Literal("-Infinity"),))),)),
                r.If(r.Name("value == 0.0"), (r.Return(r.Call("String::from", (r.Literal("0"),))),)),
                r.Let("abs", r.Name("value.abs()")),
                r.If(r.Name("abs >= 1e21 || abs < 1e-6"), (
                    r.Let("raw", r.Name("format!(\"{:e}\", value)")),
                    r.IfLet("Some((mant, exp))", r.Name("raw.split_once('e')"), (
                        r.If(r.Name("exp.starts_with('-')"), (
                            r.Return(r.Name("raw")),
                        )),
                        r.Return(r.Name("format!(\"{}e+{}\", mant, exp)")),
                    )),
                    r.Return(r.Name("raw")),
                )),
                r.Return(r.Name("value.to_string()")),
            ), r.Type("String")))
        if self.uses_i64_to_f64:
            extra_helpers.append(r.Function("js_i64_to_f64_exact", (("value", r.Type("i64")),), (
                r.If(r.Name("!(-9_007_199_254_740_991_i64..=9_007_199_254_740_991_i64).contains(&value)"), (
                    r.Return(r.Call("Err", (r.Literal("int64 value exceeds exact f64 safe integer range"),))),
                )),
                r.Return(r.Call("Ok", (r.Name("value as f64"),))),
            ), _result(r.Type("f64"))))
        if self.uses_i64_to_i32:
            extra_helpers.append(r.Function("js_i64_to_i32", (("value", r.Type("i64")),), (
                r.Return(r.Name("i32::try_from(value).map_err(|_| \"int64 value exceeds the supported i32 range\")")),
            ), _result(r.Type("i32"))))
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
            *records, r.Struct("State", (*state_types, *caches, *derived_caches, *revisions), ("Clone",), "pub(super) "),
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
