from __future__ import annotations

from dataclasses import replace

from ..ir import Diagnostic, IRType
from .struct_types import StructRegistry
from .script_ast import (
    JSArrowFunc,
    JSAssignExpr,
    JSBinaryExpr,
    JSCallExpr,
    JSExpr,
    JSIdent,
    JSLiteral,
    JSMemberExpr,
    JSTemplateLiteral,
    JSTernaryExpr,
    JSUnaryExpr,
    JSUnsupportedExpr,
    JSUpdateExpr,
    SourceSpan,
)


def unify_types(
    left: IRType,
    right: IRType,
    diagnostics: list[Diagnostic] | None = None,
    span: SourceSpan | None = None,
    context: str = "expression",
    *,
    registry: StructRegistry | None = None,
    merge_missing: bool = False,
) -> IRType:
    """Unify two inferred IRTypes, promoting int+float -> float."""
    if left.kind == "unknown":
        return right
    if right.kind == "unknown":
        return left
    if left == right:
        return left
    if {left.kind, right.kind} == {"int", "float"}:
        return IRType.float()
    if {left.kind, right.kind} == {"null", "undefined"}:
        return IRType.nullable(IRType.unknown(), "null", "undefined")
    absences = set()
    payloads = []
    for t in (left, right):
        if t.kind == "nullable" and t.element_type is not None:
            absences.update(t.absence)
            payloads.append(t.element_type)
        elif t.kind in ("null", "undefined"):
            absences.add(t.kind)
        else:
            payloads.append(t)
    if absences and payloads:
        payload = payloads[0] if len(payloads) == 1 else unify_types(*payloads, registry=registry, merge_missing=merge_missing)
        return IRType.nullable(payload, *absences)
    if left.kind == right.kind == "list" and left.element_type and right.element_type:
        elem = unify_types(left.element_type, right.element_type, registry=registry, merge_missing=merge_missing)
        if elem.kind != "unknown":
            return IRType.list_of(elem)
    if registry is not None and left.kind == right.kind == "struct":
        a, b = registry.get(left.struct_name), registry.get(right.struct_name)
        if a is not None and b is not None:
            b_fields = {f.name: f.field_type for f in b.fields}
            a_fields = {f.name: f.field_type for f in a.fields}
            if a_fields.keys() == b_fields.keys() or merge_missing:
                merged = {}
                for name in dict.fromkeys((*a_fields, *b_fields)):
                    first = a_fields.get(name, IRType("undefined"))
                    second = b_fields.get(name, IRType("undefined"))
                    t = unify_types(first, second, registry=registry, merge_missing=merge_missing)
                    optional = (
                        first.optional_property or second.optional_property
                        or name not in a_fields or name not in b_fields
                    )
                    merged[name] = replace(t, optional_property=optional)
                if all(t.kind != "unknown" for t in merged.values()):
                    return IRType.struct_ref(registry.register_inferred(a.name, merged))
    if diagnostics is not None:
        diagnostics.append(
            Diagnostic(
                level="warning",
                message=f"incompatible types '{left.kind}' and '{right.kind}' in {context}",
                source=span.file if span else None,
                line=span.line if span else None,
                column=span.column if span else None,
            )
        )
    return IRType.unknown()


def infer_expr_type(
    expr: JSExpr,
    var_types: dict[str, IRType],
    *,
    dom_refs: dict[str, str] | None = None,
    event_param: str | None = None,
    event_target_type: IRType | None = None,
) -> IRType:
    """Infer a static IRType for a vanilla JS expression."""
    if isinstance(expr, JSLiteral):
        if expr.kind == "int":
            return IRType.int()
        if expr.kind == "float":
            return IRType.float()
        if expr.kind == "string":
            return IRType.string()
        if expr.kind == "bool":
            return IRType.bool()
        return IRType.unknown()

    if isinstance(expr, JSIdent):
        return var_types.get(expr.name, IRType.unknown())

    if isinstance(expr, JSTemplateLiteral):
        return IRType.string()

    if isinstance(expr, JSUnaryExpr):
        if expr.op == "!":
            return IRType.bool()
        if expr.op in ("-", "+"):
            return infer_expr_type(
                expr.arg,
                var_types,
                dom_refs=dom_refs,
                event_param=event_param,
                event_target_type=event_target_type,
            )
        return IRType.unknown()

    if isinstance(expr, JSUpdateExpr):
        return infer_expr_type(
            expr.arg,
            var_types,
            dom_refs=dom_refs,
            event_param=event_param,
            event_target_type=event_target_type,
        )

    if isinstance(expr, JSBinaryExpr):
        op = expr.op
        if op in ("==", "===", "!=", "!==", "<", "<=", ">", ">=", "&&", "||"):
            return IRType.bool()
        lt = infer_expr_type(
            expr.left,
            var_types,
            dom_refs=dom_refs,
            event_param=event_param,
            event_target_type=event_target_type,
        )
        rt = infer_expr_type(
            expr.right,
            var_types,
            dom_refs=dom_refs,
            event_param=event_param,
            event_target_type=event_target_type,
        )
        if op == "+" and (lt.kind == "string" or rt.kind == "string"):
            return IRType.string()
        if op == "/" and lt.kind == "int" and rt.kind == "int":
            return IRType.float()
        if op in ("+", "-", "*", "/", "%"):
            if lt.kind == "float" or rt.kind == "float":
                return IRType.float()
            if lt.kind == "int" and rt.kind == "int":
                return IRType.int()
            return lt if lt.kind != "unknown" else rt
        return IRType.unknown()

    if isinstance(expr, JSTernaryExpr):
        ct = infer_expr_type(
            expr.consequent,
            var_types,
            dom_refs=dom_refs,
            event_param=event_param,
            event_target_type=event_target_type,
        )
        at = infer_expr_type(
            expr.alternate,
            var_types,
            dom_refs=dom_refs,
            event_param=event_param,
            event_target_type=event_target_type,
        )
        return unify_types(ct, at)

    if isinstance(expr, JSAssignExpr):
        return infer_expr_type(
            expr.right,
            var_types,
            dom_refs=dom_refs,
            event_param=event_param,
            event_target_type=event_target_type,
        )

    if isinstance(expr, JSMemberExpr) and not expr.computed:
        if expr.prop == "length":
            return IRType.int()
        if expr.prop in ("textContent", "value"):
            return IRType.string()
        if expr.prop in ("checked", "disabled"):
            return IRType.bool()
        if (
            event_param
            and isinstance(expr.obj, JSMemberExpr)
            and isinstance(expr.obj.obj, JSIdent)
            and expr.obj.obj.name == event_param
            and expr.obj.prop == "target"
        ):
            if expr.prop == "value":
                return event_target_type or IRType.string()
            if expr.prop == "checked":
                return IRType.bool()
        return IRType.unknown()

    if isinstance(expr, JSCallExpr):
        if isinstance(expr.callee, JSMemberExpr) and not expr.callee.computed:
            if (
                isinstance(expr.callee.obj, JSMemberExpr)
                and expr.callee.obj.prop == "classList"
                and expr.callee.prop == "contains"
            ):
                return IRType.bool()
            if expr.callee.prop in ("trim", "toLowerCase", "toUpperCase", "replaceAll"):
                return IRType.string()
            if expr.callee.prop in ("includes", "startsWith", "endsWith"):
                return IRType.bool()
            if expr.callee.prop == "getAttribute":
                return IRType.string()
            if isinstance(expr.callee.obj, JSIdent) and expr.callee.obj.name == "Math":
                if expr.callee.prop in ("floor", "ceil", "round"):
                    return IRType.int()
                if expr.callee.prop in ("min", "max", "abs"):
                    arg_ts = [
                        infer_expr_type(a, var_types, dom_refs=dom_refs)
                        for a in expr.args
                    ]
                    if any(t.kind == "float" for t in arg_ts):
                        return IRType.float()
                    return arg_ts[0] if arg_ts else IRType.float()
        if isinstance(expr.callee, JSIdent):
            if expr.callee.name == "String":
                return IRType.string()
            if expr.callee.name == "Boolean":
                return IRType.bool()
            if expr.callee.name in ("Number", "parseFloat"):
                return IRType.float()
            if expr.callee.name == "parseInt":
                return IRType.int()
        return IRType.unknown()

    if isinstance(expr, (JSArrowFunc, JSUnsupportedExpr)):
        return IRType.unknown()

    return IRType.unknown()
