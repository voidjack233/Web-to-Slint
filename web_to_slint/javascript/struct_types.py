from __future__ import annotations

import re
from typing import Any, Callable

from ..ir import (
    IRExpr,
    IRFieldAccessExpr,
    IRIndexExpr,
    IRLiteralExpr,
    IRStruct,
    IRStructField,
    IRStructLiteralExpr,
    IRType,
    IRVarRefExpr,
)
from .script_ast import (
    JSArrayPattern,
    JSObjectPattern,
    SourceSpan,
)


def type_signature(t: IRType) -> tuple[Any, ...]:
    """Return a recursive hashable signature for structural/schema deduplication."""
    elem_sig = type_signature(t.element_type) if t.element_type is not None else None
    return (t.kind, t.struct_name, elem_sig)


def types_compatible(actual: IRType, expected: IRType) -> bool:
    """Return True when `actual` is assignable to `expected` in Slint IR."""
    if actual == expected:
        return True
    if actual.kind == "int" and expected.kind == "float":
        return True
    if actual.kind == "list" and expected.kind == "list":
        if actual.element_type is None or expected.element_type is None:
            return False
        if actual.element_type.kind == "unknown":
            return expected.element_type.kind != "unknown"
        return types_compatible(actual.element_type, expected.element_type)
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

    def __init__(self) -> None:
        self.ts_schemas: dict[str, dict[str, IRType]] = {}
        self.structs: dict[str, IRStruct] = {}
        self._materializing: set[str] = set()

    def add_named_schema(self, name: str, fields: dict[str, IRType]) -> None:
        self.ts_schemas[name] = dict(fields)

    def materialize_type(self, t: IRType) -> IRType:
        if t.kind == "list" and t.element_type is not None:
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

    def register_inferred(self, hint: str, field_types: dict[str, IRType]) -> str:
        clean = _clean_struct_name(hint)
        for ft in field_types.values():
            self.materialize_type(ft)
        sig = tuple((k, type_signature(v)) for k, v in field_types.items())
        for nm, st in self.structs.items():
            st_sig = tuple((f.name, type_signature(f.field_type)) for f in st.fields)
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
        missing = [f.name for f in st.fields if f.name not in provided]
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
            _, actual_t = provided[f.name]
            if not types_compatible(actual_t, f.field_type):
                return (
                    f"field '{f.name}' on struct '{target_name}' expected "
                    f"'{f.field_type.kind}' but got '{actual_t.kind}'"
                )
        return None

    def all_structs(self) -> list[IRStruct]:
        return list(self.structs.values())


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
                if entry.key in static_source and static_source[entry.key] is not None:
                    val = static_source[entry.key]
                    if entry.nested is not None:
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
            if idx < len(static_source) and static_source[idx] is not None:
                val = static_source[idx]
                if isinstance(el, (JSArrayPattern, JSObjectPattern)):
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
