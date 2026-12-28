from __future__ import annotations

import re
from dataclasses import replace
from typing import Any, Callable

from ..ir import (
    IRBinaryExpr,
    IRExpr,
    IRFieldAccessExpr,
    IRIndexExpr,
    IRLiteralExpr,
    IRStruct,
    IRStructField,
    IRStructLiteralExpr,
    IRTernaryExpr,
    IRType,
    IRVarRefExpr,
)
from .script_ast import (
    JS_UNDEFINED,
    JSArrayPattern,
    JSObjectPattern,
    SourceSpan,
)


def type_signature(t: IRType) -> tuple[Any, ...]:
    """Return a recursive hashable signature for structural/schema deduplication."""
    elem_sig = type_signature(t.element_type) if t.element_type is not None else None
    return (t.kind, t.struct_name, elem_sig, t.absence, t.optional_property)


def types_compatible(actual: IRType, expected: IRType) -> bool:
    """Return True when `actual` is assignable to `expected` in Slint IR."""
    if actual == expected:
        return True
    if actual.kind == "int" and expected.kind == "float":
        return True
    if expected.kind == "nullable" and expected.element_type is not None:
        if actual.kind in ("null", "undefined"):
            return actual.kind in expected.absence
        if actual.kind == "nullable" and actual.element_type is not None:
            return actual.absence <= expected.absence and types_compatible(
                actual.element_type, expected.element_type
            )
        return types_compatible(actual, expected.element_type)
    if actual.kind == "list" and expected.kind == "list":
        if actual.element_type is None or expected.element_type is None:
            return False
        if actual.element_type.kind == "unknown":
            return expected.element_type.kind != "unknown"
        return actual.element_type == expected.element_type
    if actual.kind == "struct" and expected.kind == "struct":
        return bool(actual.struct_name and actual.struct_name == expected.struct_name)
    return False


def _clean_struct_name(hint: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9]+", " ", hint).title().replace(" ", "") or "Item"
    if not clean[0].isalpha():
        clean = "Item" + clean
    return clean


class StructRegistry:
    """Shared structured schema registry with lazy TypeScript interface materialization."""

    def __init__(self, *, share_equivalent_models: bool = False, rust_collections: bool = False) -> None:
        self.ts_schemas: dict[str, dict[str, IRType]] = {}
        self.structs: dict[str, IRStruct] = {}
        self._materializing: set[str] = set()
        self.share_equivalent_models = share_equivalent_models
        self.rust_collections = rust_collections
        self._local_serial = 0

    def expression_local(self):
        self._local_serial += 1
        return f"#object-value-{self._local_serial}"

    def add_named_schema(self, name: str, fields: dict[str, IRType]) -> None:
        self.ts_schemas[name] = dict(fields)

    def materialize_type(self, t: IRType) -> IRType:
        if t.kind in ("list", "nullable") and t.element_type is not None:
            self.materialize_type(t.element_type)
            return t
        if t.kind == "struct" and t.struct_name:
            if t.struct_name in self.structs or t.struct_name in self._materializing:
                return t
            schema = self.ts_schemas.get(t.struct_name)
            if schema is not None:
                self._materializing.add(t.struct_name)
                try:
                    data_fields: list[IRStructField] = []
                    for fname, ftype in schema.items():
                        if ftype.kind == "void":
                            continue
                        self.materialize_type(ftype)
                        data_fields.append(IRStructField(fname, ftype))
                    self.structs[t.struct_name] = IRStruct(
                        name=t.struct_name,
                        fields=data_fields,
                    )
                finally:
                    self._materializing.discard(t.struct_name)
        return t

    def get(self, name: str | None) -> IRStruct | None:
        if not name:
            return None
        if name in self.structs:
            return self.structs[name]
        if name in self.ts_schemas:
            self.materialize_type(IRType.struct_ref(name))
            return self.structs.get(name)
        return None

    def field_type(self, struct_name: str, field_name: str) -> IRType | None:
        st = self.get(struct_name)
        if st is None:
            return None
        for f in st.fields:
            if f.name == field_name:
                return f.field_type
        return None

    def promote_field_to_float(self, struct_name: str, field_name: str) -> bool:
        """Promote an `int` struct field to `float` when fractional/division updates occur."""
        changed = False
        st = self.structs.get(struct_name)
        if st is not None:
            new_fields: list[IRStructField] = []
            for f in st.fields:
                if f.name == field_name and f.field_type.kind == "int":
                    new_fields.append(IRStructField(f.name, IRType.float()))
                    changed = True
                else:
                    new_fields.append(f)
            if changed:
                st.fields = new_fields
        schema = self.ts_schemas.get(struct_name)
        if schema is not None and field_name in schema and schema[field_name].kind == "int":
            schema[field_name] = IRType.float()
            changed = True
        return changed

    def fork_with_promoted_field(
        self, struct_name: str, field_name: str, hint: str
    ) -> str | None:
        """Return a struct schema with `field_name` promoted to `float` without mutating `struct_name`."""
        st = self.get(struct_name)
        if st is None:
            return None
        new_fields: dict[str, IRType] = {}
        promoted = False
        for f in st.fields:
            if f.name == field_name and f.field_type.kind == "int":
                new_fields[f.name] = IRType.float()
                promoted = True
            else:
                new_fields[f.name] = f.field_type
        if not promoted:
            return None
        return self.register_inferred(hint, new_fields)

    def register_inferred(self, hint: str, field_types: dict[str, IRType]) -> str:
        clean = _clean_struct_name(hint)
        for ft in field_types.values():
            self.materialize_type(ft)
        sig = frozenset((k, type_signature(v)) for k, v in field_types.items())
        for nm, st in self.structs.items():
            st_sig = frozenset((f.name, type_signature(f.field_type)) for f in st.fields)
            if st_sig == sig:
                return nm
        cand = clean
        idx = 2
        while cand in self.structs or cand in self.ts_schemas:
            cand = f"{clean}{idx}"
            idx += 1
        self.structs[cand] = IRStruct(
            name=cand,
            fields=[IRStructField(k, v) for k, v in field_types.items()],
        )
        return cand

    def validate_object_fields(
        self,
        target_name: str,
        provided: dict[str, tuple[IRExpr, IRType]],
    ) -> str | None:
        schema = self.ts_schemas.get(target_name)
        if schema is not None:
            if any(ft.kind == "void" for ft in schema.values()):
                bad_keys = [k for k, ft in schema.items() if ft.kind == "void"]
                return (
                    f"struct '{target_name}' contains non-data/callback field(s) "
                    f"({', '.join(bad_keys)})"
                )
        st = self.get(target_name)
        if st is None:
            return f"unknown struct schema '{target_name}'"
        field_map = {f.name: f.field_type for f in st.fields}
        missing = [
            f.name for f in st.fields
            if f.name not in provided and "undefined" not in f.field_type.absence
        ]
        if missing:
            return (
                f"missing required field(s) {', '.join(missing)} "
                f"for struct '{target_name}'"
            )
        extra = [k for k in provided if k not in field_map]
        if extra:
            return (
                f"unknown field(s) {', '.join(extra)} "
                f"for struct '{target_name}'"
            )
        for f in st.fields:
            if f.name not in provided:
                continue
            _, actual_t = provided[f.name]
            if not types_compatible(actual_t, f.field_type):
                return (
                    f"field '{f.name}' on struct '{target_name}' expected "
                    f"'{f.field_type.kind}' but got '{actual_t.kind}'"
                )
        return None

    def all_structs(self) -> list[IRStruct]:
        return list(self.structs.values())

    def is_resolved(
        self, t: IRType, visiting: frozenset[str] = frozenset(), *, allow_null_fields: bool = True, allow_undefined_fields: bool = False,
    ) -> bool:
        if t.kind in ("unknown", "null", "undefined", "void"):
            return False
        if t.kind in ("list", "nullable", "set", "map", "record"):
            return t.element_type is not None and self.is_resolved(
                t.element_type, visiting, allow_null_fields=allow_null_fields,
                allow_undefined_fields=allow_undefined_fields,
            )
        if t.kind == "struct":
            st = self.get(t.struct_name)
            return st is not None and st.name not in visiting and all(
                self.is_resolved(f.field_type, visiting | {st.name}, allow_null_fields=allow_null_fields,
                                 allow_undefined_fields=allow_undefined_fields)
                or (allow_null_fields and self.rust_collections and f.field_type.kind == "null")
                or (allow_undefined_fields and self.rust_collections and f.field_type.kind == "undefined")
                for f in st.fields
            ) and all(ft.kind != "void" for ft in self.ts_schemas.get(st.name, {}).values())
        return True

    def shape(self, t: IRType, visiting: frozenset[str] = frozenset()) -> tuple[Any, ...]:
        if t.kind == "struct":
            st = self.get(t.struct_name)
            if st is not None and st.name not in visiting:
                return ("struct", frozenset(
                    (f.name, self.shape(f.field_type, visiting | {st.name})) for f in st.fields
                ))
        if t.element_type is not None:
            return (t.kind, t.absence, self.shape(t.element_type, visiting))
        return type_signature(t)


def field_expr(base: IRExpr, name: str) -> IRExpr:
    if isinstance(base, IRStructLiteralExpr) and name in base.fields:
        return base.fields[name]
    if isinstance(base, IRVarRefExpr):
        return IRVarRefExpr(base.scope, base.name, base.field_path + (name,))
    return IRFieldAccessExpr(base, name)


def own_property(base: IRExpr, name: str, optional: bool) -> IRExpr:
    from ..ir import IRCallExpr

    if isinstance(base, IRStructLiteralExpr):
        return base.presence.get(name, IRLiteralExpr(name in base.fields, IRType.bool()))
    if not optional:
        return IRLiteralExpr(True, IRType.bool())
    return IRCallExpr("object.has_field", [base, IRLiteralExpr(name, IRType.string())])


# A native Slint struct with tag 0 for undefined, 1 for null, and 2 for a value.
def nullable_value(value: IRExpr | None = None, *, null: bool = False) -> IRExpr:
    tag = 2 if value is not None else int(null)
    fields: dict[str, IRExpr] = {"tag": IRLiteralExpr(tag, IRType.int())}
    if value is not None:
        fields["value"] = value
    return IRStructLiteralExpr("", fields)


def has_value(expr: IRExpr) -> IRExpr:
    return IRBinaryExpr("==", field_expr(expr, "tag"), IRLiteralExpr(2, IRType.int()))


def select_present(expr: IRExpr, present: Callable[[IRExpr], IRExpr], absent: IRExpr) -> IRExpr:
    """Branch on presence without reading an absent payload or reconstructing wrappers."""
    if isinstance(expr, IRTernaryExpr):
        return IRTernaryExpr(
            expr.condition, select_present(expr.when_true, present, absent),
            select_present(expr.when_false, present, absent),
        )
    if isinstance(expr, IRStructLiteralExpr) and expr.struct_name == "":
        tag = expr.fields.get("tag")
        if isinstance(tag, IRLiteralExpr):
            return present(expr.fields["value"]) if tag.value == 2 else absent
    return IRTernaryExpr(has_value(expr), present(field_expr(expr, "value")), absent)


def narrow_ts_number_hint(hint: IRType, concrete: IRType, reg: StructRegistry) -> IRType:
    """Narrow TypeScript ``number`` (float) hints to ``int`` where concrete evidence is int."""
    if hint.kind == "float" and concrete.kind == "int":
        return IRType.int()
    if hint.kind == concrete.kind and hint.kind in ("list", "record") and hint.element_type and concrete.element_type:
        elem = narrow_ts_number_hint(hint.element_type, concrete.element_type, reg)
        return IRType(hint.kind, element_type=elem) if elem != hint.element_type else hint
    if hint.kind == "nullable" and hint.element_type:
        c_elem = concrete.element_type if concrete.kind == "nullable" else concrete
        if c_elem is not None and c_elem.kind not in ("null", "undefined", "unknown"):
            elem = narrow_ts_number_hint(hint.element_type, c_elem, reg)
            if elem != hint.element_type:
                return IRType.nullable(elem, *hint.absence)
        return hint
    if hint.kind == concrete.kind == "struct":
        h_st, c_st = reg.get(hint.struct_name), reg.get(concrete.struct_name)
        if h_st is not None and c_st is not None:
            c_map = {f.name: f.field_type for f in c_st.fields}
            new_fields = {}
            changed = False
            for f in h_st.fields:
                nf = narrow_ts_number_hint(f.field_type, c_map[f.name], reg) if f.name in c_map else f.field_type
                new_fields[f.name] = replace(nf, optional_property=f.field_type.optional_property)
                if nf != f.field_type:
                    changed = True
            if changed:
                return IRType.struct_ref(reg.register_inferred(h_st.name, new_fields))
    return hint


def coerce_value(
    expr: IRExpr, actual: IRType, expected: IRType, reg: StructRegistry | None
) -> IRExpr | None:
    """Convert a value at a typed boundary, including nested structural fields."""
    from ..ir import IRListLiteralExpr

    if actual == expected or (actual.kind, expected.kind) == ("int", "float"):
        return expr
    if expected.kind == "nullable" and expected.element_type is not None:
        if actual.kind in ("null", "undefined"):
            return nullable_value(null=actual.kind == "null") if actual.kind in expected.absence else None
        if actual.kind == "nullable" and actual.element_type is not None:
            if not actual.absence <= expected.absence:
                return None
            if actual.element_type == expected.element_type:
                return expr
            inner = coerce_value(field_expr(expr, "value"), actual.element_type, expected.element_type, reg)
            if inner is not None:
                return IRTernaryExpr(has_value(expr), nullable_value(inner),
                                     IRStructLiteralExpr("", {"tag": field_expr(expr, "tag")}))
            return None
        inner = coerce_value(expr, actual, expected.element_type, reg)
        return nullable_value(inner) if inner is not None else None
    if expected.kind == "list" and expected.element_type is not None and isinstance(expr, IRListLiteralExpr):
        items = [coerce_value(item, expr.element_type, expected.element_type, reg) for item in expr.items]
        if all(item is not None for item in items):
            return IRListLiteralExpr([item for item in items if item is not None], expected.element_type)
    if reg is not None and reg.share_equivalent_models and expected.kind == actual.kind == "list":
        if reg.shape(expected) == reg.shape(actual):
            return expr
    if (
        reg is not None and reg.rust_collections and actual.kind == expected.kind == "list"
        and actual.element_type is not None and expected.element_type is not None
    ):
        from ..ir import COLLECTION_ITEM, IRCollectionExpr, IRCollectionStage, IRVarRefExpr

        value = coerce_value(IRVarRefExpr("local", COLLECTION_ITEM), actual.element_type, expected.element_type, reg)
        if value is not None:
            return IRCollectionExpr(expr, actual, False, (
                IRCollectionStage("map", actual.element_type, expected, value),
            ))
    if reg is not None and actual.kind == expected.kind == "struct":
        from ..ir import IRLetValueExpr, IRVarRefExpr

        src, dst = reg.get(actual.struct_name), reg.get(expected.struct_name)
        if src is None or dst is None:
            return None
        fields = {f.name: f.field_type for f in src.fields}
        track_presence = reg.rust_collections and any(f.field_type.optional_property for f in dst.fields)
        simple = isinstance(expr, IRVarRefExpr) or (
            isinstance(expr, IRStructLiteralExpr)
            and all(isinstance(v, (IRLiteralExpr, IRVarRefExpr)) for v in (*expr.fields.values(), *expr.presence.values()))
        )
        bind = track_presence and not simple
        name = reg.expression_local() if bind else None
        source = IRVarRefExpr("local", name) if bind else expr
        values: dict[str, IRExpr] = {}
        presence: dict[str, IRExpr] = {}
        for field in dst.fields:
            ft = field.field_type
            if field.name in fields:
                src_t = fields[field.name]
                value = coerce_value(field_expr(source, field.name), src_t, ft, reg)
                if track_presence and ft.optional_property:
                    presence[field.name] = own_property(source, field.name, src_t.optional_property)
                elif src_t.optional_property and not ft.optional_property and reg.rust_collections:
                    # A required property cannot be manufactured by coercion.
                    return None
            elif "undefined" in ft.absence:
                value = nullable_value()
                if track_presence and ft.optional_property:
                    presence[field.name] = IRLiteralExpr(False, IRType.bool())
            else:
                return None
            if value is None:
                return None
            values[field.name] = value
        out = IRStructLiteralExpr(dst.name, values, presence)
        return IRLetValueExpr(name, actual, expr, out) if bind else out
    return None


def promote_ir_int_literals_to_float(expr: IRExpr) -> IRExpr:
    """Upgrade integer literal values to float literals inside promoted IR initializers."""
    from ..ir import IRListLiteralExpr

    if isinstance(expr, IRLiteralExpr) and expr.value_type.kind == "int" and isinstance(expr.value, int) and not isinstance(expr.value, bool):
        return IRLiteralExpr(float(expr.value), IRType.float())
    if isinstance(expr, IRListLiteralExpr):
        return IRListLiteralExpr(
            [promote_ir_int_literals_to_float(it) for it in expr.items],
            IRType.float() if expr.element_type.kind == "int" else expr.element_type,
        )
    return expr


def promote_ir_struct_field_literals_to_float(expr: IRExpr, struct_name: str, field_name: str) -> IRExpr:
    """Upgrade integer literal field values to float literals for a promoted struct field."""
    from ..ir import IRListLiteralExpr

    if isinstance(expr, IRStructLiteralExpr):
        new_fields = {
            k: (
                promote_ir_int_literals_to_float(v)
                if (expr.struct_name == struct_name and k == field_name)
                else promote_ir_struct_field_literals_to_float(v, struct_name, field_name)
            )
            for k, v in expr.fields.items()
        }
        return IRStructLiteralExpr(expr.struct_name, new_fields, expr.presence)
    if isinstance(expr, IRListLiteralExpr):
        return IRListLiteralExpr(
            [promote_ir_struct_field_literals_to_float(it, struct_name, field_name) for it in expr.items],
            expr.element_type,
        )
    return expr


def rewrite_ir_struct_field_to_float(
    expr: IRExpr, old_struct: str, new_struct: str, field_name: str
) -> IRExpr:
    """Rewrite `old_struct` literals to `new_struct` while promoting `field_name` literals to `float`."""
    from ..ir import IRListLiteralExpr

    if isinstance(expr, IRStructLiteralExpr):
        target_name = new_struct if expr.struct_name == old_struct else expr.struct_name
        new_fields = {
            k: (
                promote_ir_int_literals_to_float(v)
                if (expr.struct_name == old_struct and k == field_name)
                else rewrite_ir_struct_field_to_float(v, old_struct, new_struct, field_name)
            )
            for k, v in expr.fields.items()
        }
        return IRStructLiteralExpr(target_name, new_fields, expr.presence)
    if isinstance(expr, IRListLiteralExpr):
        new_elem_t = expr.element_type
        if new_elem_t.kind == "struct" and new_elem_t.struct_name == old_struct:
            new_elem_t = IRType.struct_ref(new_struct)
        return IRListLiteralExpr(
            [rewrite_ir_struct_field_to_float(it, old_struct, new_struct, field_name) for it in expr.items],
            new_elem_t,
        )
    return expr


def expr_may_yield_float(
    expr: Any,
    float_idents: set[str],
    float_struct_fields: set[tuple[str, str]] | None = None,
) -> bool:
    """Return True if a JS expression contains float literals, `/` division, or float operands."""
    from .script_ast import JSBinaryExpr, JSIdent, JSLiteral, JSMemberExpr, JSTernaryExpr, JSUnaryExpr

    if isinstance(expr, JSLiteral):
        return expr.kind == "float" and isinstance(expr.value, float)
    if isinstance(expr, JSIdent):
        return expr.name in float_idents
    if isinstance(expr, JSMemberExpr) and not expr.computed and float_struct_fields:
        return any(f == expr.prop for _, f in float_struct_fields)
    if isinstance(expr, JSUnaryExpr):
        return expr.op in ("-", "+") and expr_may_yield_float(expr.arg, float_idents, float_struct_fields)
    if isinstance(expr, JSBinaryExpr):
        if expr.op == "/":
            return True
        if expr.op in ("+", "-", "*", "%"):
            return (
                expr_may_yield_float(expr.left, float_idents, float_struct_fields)
                or expr_may_yield_float(expr.right, float_idents, float_struct_fields)
            )
        return False
    if isinstance(expr, JSTernaryExpr):
        return (
            expr_may_yield_float(expr.consequent, float_idents, float_struct_fields)
            or expr_may_yield_float(expr.alternate, float_idents, float_struct_fields)
        )
    return False


def _static_scalar_to_ir(val: Any) -> tuple[IRExpr, IRType] | None:
    if isinstance(val, bool):
        return IRLiteralExpr(val, IRType.bool()), IRType.bool()
    if isinstance(val, int):
        return IRLiteralExpr(val, IRType.int()), IRType.int()
    if isinstance(val, float):
        return IRLiteralExpr(val, IRType.float()), IRType.float()
    if isinstance(val, str):
        return IRLiteralExpr(val, IRType.string()), IRType.string()
    return None


def _member_ir_of(source_ir: IRExpr, field_name: str) -> IRExpr:
    if isinstance(source_ir, IRVarRefExpr):
        return IRVarRefExpr(source_ir.scope, source_ir.name, source_ir.field_path + (field_name,))
    if isinstance(source_ir, IRStructLiteralExpr) and field_name in source_ir.fields:
        return source_ir.fields[field_name]
    return IRFieldAccessExpr(source_ir, field_name)


def bind_destructuring_pattern(
    pattern: JSArrayPattern | JSObjectPattern,
    source_ir: IRExpr,
    source_t: IRType,
    struct_registry: StructRegistry | None,
    diag_fn: Callable[..., Any],
    span: SourceSpan,
    *,
    static_source: Any = None,
    has_static: bool = False,
    eval_default_fn: Callable[[Any], tuple[bool, Any, IRExpr | None, IRType]] | None = None,
) -> tuple[list[tuple[str, IRExpr, IRType, Any, bool]], bool]:
    """Bind a destructuring pattern to (local_name, ir_expr, ir_type, static_val, is_static) tuples."""
    bindings: list[tuple[str, IRExpr, IRType, Any, bool]] = []
    ok = True

    if isinstance(pattern, JSObjectPattern):
        if has_static and isinstance(static_source, dict) and source_t.kind != "struct":
            consumed: set[str] = set()
            for entry in pattern.entries:
                consumed.add(entry.key)
                if entry.key in static_source and static_source[entry.key] is not JS_UNDEFINED:
                    val = static_source[entry.key]
                    if val is None:
                        if entry.nested is not None:
                            diag_fn(
                                "warning",
                                f"cannot destructure null value for key '{entry.key}'",
                                span,
                            )
                            ok = False
                        else:
                            # JS null does NOT trigger destructuring defaults (only undefined does).
                            bindings.append((entry.local_name, IRLiteralExpr(None, IRType.void()), IRType.void(), None, True))
                    elif entry.nested is not None:
                        sub_b, sub_ok = bind_destructuring_pattern(
                            entry.nested,
                            source_ir,
                            IRType.unknown(),
                            struct_registry,
                            diag_fn,
                            span,
                            static_source=val,
                            has_static=True,
                            eval_default_fn=eval_default_fn,
                        )
                        bindings.extend(sub_b)
                        ok = ok and sub_ok
                    else:
                        sc = _static_scalar_to_ir(val)
                        if sc is not None:
                            bindings.append((entry.local_name, sc[0], sc[1], val, True))
                        else:
                            bindings.append((entry.local_name, IRLiteralExpr(None, IRType.unknown()), IRType.unknown(), val, True))
                elif entry.default is not None and eval_default_fn is not None:
                    d_ok, d_val, d_ir, d_t = eval_default_fn(entry.default)
                    if d_ok:
                        if entry.nested is not None:
                            sub_b, sub_ok = bind_destructuring_pattern(
                                entry.nested,
                                d_ir or source_ir,
                                d_t,
                                struct_registry,
                                diag_fn,
                                span,
                                static_source=d_val,
                                has_static=True,
                                eval_default_fn=eval_default_fn,
                            )
                            bindings.extend(sub_b)
                            ok = ok and sub_ok
                        else:
                            sc = _static_scalar_to_ir(d_val)
                            if sc is not None:
                                bindings.append((entry.local_name, sc[0], sc[1], d_val, True))
                            else:
                                bindings.append((entry.local_name, d_ir or IRLiteralExpr(None, d_t), d_t, d_val, True))
                    else:
                        diag_fn("warning", f"default value for destructured key '{entry.key}' could not be evaluated", span)
                        ok = False
                elif entry.key in static_source:
                    bindings.append((entry.local_name, IRLiteralExpr(None, IRType.void()), IRType.void(), JS_UNDEFINED, True))
                else:
                    diag_fn("warning", f"destructured key '{entry.key}' not found on static object", span)
                    ok = False
            if pattern.rest_name is not None:
                rest_dict = {k: v for k, v in static_source.items() if k not in consumed}
                bindings.append((pattern.rest_name, IRLiteralExpr(None, IRType.unknown()), IRType.unknown(), rest_dict, True))
            return bindings, ok

        if source_t.kind == "struct" and struct_registry is not None:
            st = struct_registry.get(source_t.struct_name)
            if st is not None:
                field_map = {f.name: f.field_type for f in st.fields}
                consumed_keys: set[str] = set()
                for entry in pattern.entries:
                    consumed_keys.add(entry.key)
                    if entry.key not in field_map:
                        diag_fn(
                            "warning",
                            f"destructured property '{entry.key}' does not exist on struct '{st.name}'",
                            span,
                        )
                        ok = False
                        continue
                    if entry.default is not None:
                        diag_fn(
                            "warning",
                            f"default value on destructured field '{entry.key}' is not supported for non-nullable Slint structs",
                            span,
                        )
                        ok = False
                        continue
                    f_type = field_map[entry.key]
                    member_ir = _member_ir_of(source_ir, entry.key)
                    if entry.nested is not None:
                        sub_b, sub_ok = bind_destructuring_pattern(
                            entry.nested,
                            member_ir,
                            f_type,
                            struct_registry,
                            diag_fn,
                            span,
                            eval_default_fn=eval_default_fn,
                        )
                        bindings.extend(sub_b)
                        ok = ok and sub_ok
                    else:
                        bindings.append((entry.local_name, member_ir, f_type, None, False))
                if pattern.rest_name is not None:
                    remaining = [f for f in st.fields if f.name not in consumed_keys]
                    if not remaining:
                        diag_fn(
                            "warning",
                            "object rest destructuring produced an empty struct (unsupported in Slint)",
                            span,
                        )
                        ok = False
                    else:
                        rest_name = struct_registry.register_inferred(
                            f"{st.name}Rest",
                            {f.name: f.field_type for f in remaining},
                        )
                        rest_ir = IRStructLiteralExpr(
                            rest_name,
                            {f.name: _member_ir_of(source_ir, f.name) for f in remaining},
                        )
                        bindings.append(
                            (pattern.rest_name, rest_ir, IRType.struct_ref(rest_name), None, False)
                        )
                return bindings, ok

        diag_fn("warning", f"cannot object-destructure value of type '{source_t.kind}'", span)
        return [], False

    # JSArrayPattern
    defaults_map = dict(pattern.defaults)
    if has_static and isinstance(static_source, list) and source_t.kind != "list":
        for idx, el in enumerate(pattern.elements):
            if el is None:
                continue
            if idx < len(static_source) and static_source[idx] is not JS_UNDEFINED:
                val = static_source[idx]
                if val is None:
                    if isinstance(el, (JSArrayPattern, JSObjectPattern)):
                        diag_fn("warning", f"cannot destructure null value at array index {idx}", span)
                        ok = False
                    else:
                        # JS null does NOT trigger array destructuring defaults (only undefined does).
                        bindings.append((el, IRLiteralExpr(None, IRType.void()), IRType.void(), None, True))
                elif isinstance(el, (JSArrayPattern, JSObjectPattern)):
                    sub_b, sub_ok = bind_destructuring_pattern(
                        el,
                        source_ir,
                        IRType.unknown(),
                        struct_registry,
                        diag_fn,
                        span,
                        static_source=val,
                        has_static=True,
                        eval_default_fn=eval_default_fn,
                    )
                    bindings.extend(sub_b)
                    ok = ok and sub_ok
                else:
                    sc = _static_scalar_to_ir(val)
                    if sc is not None:
                        bindings.append((el, sc[0], sc[1], val, True))
                    else:
                        bindings.append((el, IRLiteralExpr(None, IRType.unknown()), IRType.unknown(), val, True))
            elif idx in defaults_map and eval_default_fn is not None:
                d_ok, d_val, d_ir, d_t = eval_default_fn(defaults_map[idx])
                if d_ok:
                    if isinstance(el, (JSArrayPattern, JSObjectPattern)):
                        sub_b, sub_ok = bind_destructuring_pattern(
                            el,
                            d_ir or source_ir,
                            d_t,
                            struct_registry,
                            diag_fn,
                            span,
                            static_source=d_val,
                            has_static=True,
                            eval_default_fn=eval_default_fn,
                        )
                        bindings.extend(sub_b)
                        ok = ok and sub_ok
                    else:
                        sc = _static_scalar_to_ir(d_val)
                        if sc is not None:
                            bindings.append((el, sc[0], sc[1], d_val, True))
                        else:
                            bindings.append((el, d_ir or IRLiteralExpr(None, d_t), d_t, d_val, True))
                else:
                    diag_fn("warning", f"default value for array element {idx} could not be evaluated", span)
                    ok = False
            elif idx < len(static_source):
                bindings.append((el, IRLiteralExpr(None, IRType.void()), IRType.void(), JS_UNDEFINED, True))
            else:
                diag_fn("warning", f"array destructuring index {idx} out of bounds on static array", span)
                ok = False
        if pattern.rest_name is not None:
            rest_slice = static_source[len(pattern.elements) :]
            bindings.append((pattern.rest_name, IRLiteralExpr(None, IRType.unknown()), IRType.unknown(), rest_slice, True))
        return bindings, ok

    if (
        source_t.kind == "list"
        and source_t.element_type is not None
        and source_t.element_type.kind != "unknown"
    ):
        if pattern.rest_name is not None:
            diag_fn("warning", "runtime array rest destructuring is not supported in Milestone 5B", span)
            ok = False
        elem_t = source_t.element_type
        for idx, el in enumerate(pattern.elements):
            if el is None:
                continue
            if idx in defaults_map:
                diag_fn(
                    "warning",
                    "default value in runtime array destructuring is not supported (Slint arrays have no undefined)",
                    span,
                )
                ok = False
                continue
            elem_ir = IRIndexExpr(source_ir, IRLiteralExpr(idx, IRType.int()))
            if isinstance(el, (JSArrayPattern, JSObjectPattern)):
                sub_b, sub_ok = bind_destructuring_pattern(
                    el,
                    elem_ir,
                    elem_t,
                    struct_registry,
                    diag_fn,
                    span,
                    eval_default_fn=eval_default_fn,
                )
                bindings.extend(sub_b)
                ok = ok and sub_ok
            else:
                bindings.append((el, elem_ir, elem_t, None, False))
        return bindings, ok

    diag_fn("warning", f"cannot array-destructure value of type '{source_t.kind}'", span)
    return [], False
