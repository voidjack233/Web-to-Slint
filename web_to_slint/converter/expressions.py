from __future__ import annotations

from ..ir import (
    Diagnostic,
    IRAssetExpr,
    IRAssignTarget,
    IRBinaryExpr,
    IRCallExpr,
    IRExpr,
    IRFieldAccessExpr,
    IRIndexExpr,
    IRListLiteralExpr,
    IRLiteralExpr,
    IRStructLiteralExpr,
    IRTemplateExpr,
    IRTernaryExpr,
    IRType,
    IRUnaryExpr,
    IRUnsupportedExpr,
    IRVarRefExpr,
)
from .ast import _escape_literal
from .context import _ConvertContext
from .symbols import _to_kebab_ident


def ir_type_to_slint( ir_type: IRType, ctx: _ConvertContext) -> str:
    if ir_type.kind == "int64":
        ctx.diagnostics.append(
            Diagnostic(
                level="warning",
                message="internal int64 type cannot be exposed directly to Slint; convert explicitly in Rust",
            )
        )
        return "string"
    if ir_type.kind in ("int", "float", "string", "bool", "color", "length", "image"):
        return ir_type.kind
    if ir_type.kind == "list":
        elem = (
            ir_type_to_slint(ir_type.element_type, ctx)
            if ir_type.element_type is not None
            else "string"
        )
        return f"[{elem}]"
    if ir_type.kind == "nullable" and ir_type.element_type is not None:
        return f"{{ tag: int, value: {ir_type_to_slint(ir_type.element_type, ctx)} }}"
    if ir_type.kind == "struct":
        if ctx.symbols and ir_type.struct_name in ctx.symbols.struct_names:
            return ctx.symbols.struct_names[ir_type.struct_name]
        ctx.diagnostics.append(
            Diagnostic(
                level="warning",
                message=f"unknown struct type '{ir_type.struct_name}'; falling back to string",
            )
        )
        return "string"
    if ir_type.kind == "unknown":
        ctx.diagnostics.append(
            Diagnostic(
                level="warning",
                message="unknown IR type encountered; falling back to string",
            )
        )
    return "string"


def default_literal_for_type( ir_type: IRType) -> str:
    if ir_type.kind == "int":
        return "0"
    if ir_type.kind == "float":
        return "0.0"
    if ir_type.kind == "bool":
        return "false"
    if ir_type.kind == "color":
        return "#000000"
    if ir_type.kind == "length":
        return "0px"
    if ir_type.kind == "list":
        return "[]"
    if ir_type.kind in ("struct", "nullable"):
        return "{}"
    return '""'


def resolve_field_path(
    base_expr: str,
    base_type: IRType,
    field_path: tuple[str, ...],
    ctx: _ConvertContext,
) -> tuple[str, IRType]:
    cur_expr = base_expr
    cur_type = base_type
    for field_name in field_path:
        if cur_type.kind == "nullable":
            cur_expr = f"{cur_expr}.{field_name}"
            cur_type = IRType.int() if field_name == "tag" else cur_type.element_type or IRType.unknown()
            continue
        if cur_type.kind == "struct" and ctx.symbols and cur_type.struct_name:
            fmap = ctx.symbols.struct_fields.get(cur_type.struct_name, {})
            ftypes = ctx.symbols.struct_field_types.get(cur_type.struct_name, {})
            if field_name in fmap:
                cur_expr = f"{cur_expr}.{fmap[field_name]}"
                cur_type = ftypes.get(field_name, IRType.unknown())
                continue
            ctx.diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=f"unknown field '{field_name}' on struct '{cur_type.struct_name}'",
                )
            )
        cur_expr = f"{cur_expr}.{_to_kebab_ident(field_name, 'field')}"
        cur_type = IRType.unknown()
    return cur_expr, cur_type


def coerce_to_slint_string(
    expr_str: str, expr_type: IRType
) -> str:
    if expr_type.kind == "string":
        return expr_str
    return f'"\\{{{expr_str}}}"'


def _escape_ir_string(value: str) -> str:
    return "".join(
        f"\\u{{{ord(char):x}}}" if ord(char) < 32 or char in "\u2028\u2029" else char
        for char in _escape_literal(value)
    )


def lower_expr_as_string( expr: IRExpr, ctx: _ConvertContext) -> str:
    if isinstance(expr, IRLiteralExpr) and expr.value_type.kind == "string":
        return f'"{_escape_ir_string(str(expr.value or ""))}"'
    val, vtype = lower_expr(expr, ctx)
    return coerce_to_slint_string(val, vtype)


def lower_template_part( expr: IRExpr, ctx: _ConvertContext) -> str:
    val, vtype = lower_expr(expr, ctx)
    if vtype.kind == "string" and val.startswith('"') and val.endswith('"') and "\\{" not in val:
        return val[1:-1]
    return f"\\{{{val}}}"


def lower_expr(
    expr: IRExpr, ctx: _ConvertContext, *, top_level: bool = True
) -> tuple[str, IRType]:
    if isinstance(expr, IRLiteralExpr):
        vt = expr.value_type
        if expr.value is None:
            if vt.kind not in ("void", "unknown"):
                ctx.diagnostics.append(
                    Diagnostic(
                        level="warning",
                        message=f"null literal used for typed value '{vt.kind}'; using default fallback",
                    )
                )
            return default_literal_for_type(vt), vt
        if vt.kind == "bool":
            return ("true" if expr.value else "false"), vt
        if vt.kind == "int":
            return str(int(expr.value)), vt
        if vt.kind == "float":
            num = float(expr.value)
            return f"{num:g}", vt
        if vt.kind == "string":
            return f'"{_escape_ir_string(str(expr.value))}"', vt
        if vt.kind in ("color", "length"):
            return str(expr.value), vt
        return f'"{_escape_ir_string(str(expr.value))}"', IRType.string()

    if isinstance(expr, IRAssetExpr):
        return f'@image-url("{_escape_literal(expr.path)}")', IRType.image()

    if isinstance(expr, IRStructLiteralExpr):
        s_type = IRType.struct_ref(expr.struct_name)
        fmap = (
            ctx.symbols.struct_fields.get(expr.struct_name, {})
            if ctx.symbols
            else {}
        )
        parts: list[str] = []
        for k, v in expr.fields.items():
            mapped_k = fmap.get(k, _to_kebab_ident(k, "field"))
            v_str, _ = lower_expr(v, ctx)
            parts.append(f"{mapped_k}: {v_str}")
        if ctx.symbols is not None:
            s_def = ctx.symbols.struct_defs.get(expr.struct_name)
            if s_def is not None:
                for f in s_def.fields:
                    if f.name in expr.fields:
                        continue
                    mapped_k = fmap.get(f.name, _to_kebab_ident(f.name, "field"))
                    if f.default_value is not None:
                        v_str, _ = lower_expr(f.default_value, ctx)
                        parts.append(f"{mapped_k}: {v_str}")
                    elif f.field_type.kind == "list":
                        parts.append(f"{mapped_k}: []")
        return "{ " + ", ".join(parts) + " }", s_type

    if isinstance(expr, IRListLiteralExpr):
        items_out: list[str] = []
        elem_type = expr.element_type
        for item in expr.items:
            item_str, item_t = lower_expr(item, ctx)
            items_out.append(item_str)
            if elem_type is None:
                elem_type = item_t
        return "[" + ", ".join(items_out) + "]", IRType.list_of(
            elem_type or IRType.unknown()
        )

    if isinstance(expr, IRVarRefExpr):
        scope = ctx.scope
        if scope is not None:
            if expr.scope == "event":
                ev = scope.event_params.get(expr.name)
                if ev is not None:
                    return resolve_field_path(
                        ev[0], ev[1], expr.field_path, ctx
                    )
            elif expr.scope == "loop_item":
                const_item = scope.resolve_const_loop_item(expr.name)
                if const_item is not None:
                    c_expr, c_type = const_item
                    if expr.field_path and isinstance(c_expr, IRStructLiteralExpr):
                        cur_e: IRExpr = c_expr
                        cur_t = c_type
                        matched_all = True
                        for f_name in expr.field_path:
                            if (
                                isinstance(cur_e, IRStructLiteralExpr)
                                and f_name in cur_e.fields
                            ):
                                cur_e = cur_e.fields[f_name]
                                if ctx.symbols and cur_t.struct_name:
                                    cur_t = ctx.symbols.struct_field_types.get(
                                        cur_t.struct_name, {}
                                    ).get(f_name, IRType.unknown())
                            else:
                                matched_all = False
                                break
                        if matched_all:
                            return lower_expr(cur_e, ctx)
                    base_s, base_t = lower_expr(c_expr, ctx)
                    return resolve_field_path(
                        base_s, base_t, expr.field_path, ctx
                    )
                loop_item = scope.resolve_loop_item(expr.name)
                if loop_item is not None:
                    return resolve_field_path(
                        loop_item[0], loop_item[1], expr.field_path, ctx
                    )
            elif expr.scope == "local":
                local_entry = scope.resolve_local(expr.name)
                if local_entry is not None:
                    return resolve_field_path(
                        local_entry[0], local_entry[1], expr.field_path, ctx
                    )
            elif expr.scope == "loop_index":
                const_idx = scope.resolve_const_loop_index(expr.name)
                if const_idx is not None:
                    return str(const_idx), IRType.int()
                loop_idx = scope.resolve_loop_index(expr.name)
                if loop_idx is not None:
                    return loop_idx, IRType.int()
            else:
                resolved = scope.resolve_member(expr.scope, expr.name)
                if resolved is not None:
                    return resolve_field_path(
                        f"root.{resolved[0]}", resolved[1], expr.field_path, ctx
                    )
        ctx.diagnostics.append(
            Diagnostic(
                level="warning",
                message=f"unresolved {expr.scope} reference '{expr.name}'",
            )
        )
        return '""', IRType.unknown()

    if isinstance(expr, IRIndexExpr):
        target_s, target_t = lower_expr(expr.target, ctx, top_level=False)
        idx_s, _ = lower_expr(expr.index, ctx)
        elem_t = (
            target_t.element_type
            if target_t.kind == "list" and target_t.element_type is not None
            else IRType.unknown()
        )
        return f"{target_s}[{idx_s}]", elem_t

    if isinstance(expr, IRFieldAccessExpr):
        base_s, base_t = lower_expr(expr.target, ctx, top_level=False)
        return resolve_field_path(base_s, base_t, (expr.field,), ctx)

    if isinstance(expr, IRUnaryExpr):
        op_s, op_t = lower_expr(expr.operand, ctx, top_level=False)
        res_t = IRType.bool() if expr.op == "!" else op_t
        return f"{expr.op}{op_s}", res_t

    if isinstance(expr, IRBinaryExpr):
        left_s, left_t = lower_expr(expr.left, ctx, top_level=False)
        right_s, right_t = lower_expr(expr.right, ctx, top_level=False)
        op = expr.op
        if op == "%":
            res_t = (
                IRType.float()
                if (left_t.kind == "float" or right_t.kind == "float")
                else IRType.int()
            )
            return f"Math.mod({left_s}, {right_s})", res_t
        if op == "+" and (left_t.kind == "string" or right_t.kind == "string"):
            if left_t.kind == "string" and right_t.kind == "string":
                out_s = f"{left_s} + {right_s}"
            else:
                l_part = lower_template_part(expr.left, ctx)
                r_part = lower_template_part(expr.right, ctx)
                out_s = f'"{l_part}{r_part}"'
            return (out_s if top_level else f"({out_s})"), IRType.string()
        if op == "/" and (left_t.kind == "int" and right_t.kind == "int"):
            res_t = IRType.float()
            out_s = f"({left_s} * 1.0) / {right_s}"
            return (out_s if top_level else f"({out_s})"), res_t
        if op in ("==", "!=", "<", "<=", ">", ">=", "&&", "||"):
            res_t = IRType.bool()
        elif left_t.kind == "float" or right_t.kind == "float":
            res_t = IRType.float()
        elif left_t.kind == "length" or right_t.kind == "length":
            res_t = IRType.length()
        else:
            res_t = left_t if left_t.kind != "unknown" else right_t
        out_s = f"{left_s} {op} {right_s}"
        return (out_s if top_level else f"({out_s})"), res_t

    if isinstance(expr, IRTernaryExpr):
        cond_s, _ = lower_expr(expr.condition, ctx, top_level=False)
        t_s, t_t = lower_expr(expr.when_true, ctx, top_level=False)
        f_s, f_t = lower_expr(expr.when_false, ctx, top_level=False)
        res_t = t_t if t_t.kind != "unknown" else f_t
        out_s = f"{cond_s} ? {t_s} : {f_s}"
        return (out_s if top_level else f"({out_s})"), res_t

    if isinstance(expr, IRTemplateExpr):
        chunks: list[str] = []
        for part in expr.parts:
            if isinstance(part, str):
                chunks.append(_escape_literal(part))
            else:
                chunks.append(lower_template_part(part, ctx))
        return '"' + "".join(chunks) + '"', IRType.string()

    if isinstance(expr, IRCallExpr):
        resolved = ctx.scope.resolve_member("function", expr.callee) if ctx.scope is not None else None
        if resolved is not None:
            name, result_type = resolved
            args = ", ".join(lower_expr(a, ctx)[0] for a in expr.args)
            return f"root.{name}({args})", result_type
        callee = expr.callee.strip().lower()
        if callee == "len" and len(expr.args) == 1:
            arg_s, arg_t = lower_expr(expr.args[0], ctx, top_level=False)
            if arg_t.kind == "string":
                return f"{arg_s}.character-count", IRType.int()
            return f"{arg_s}.length", IRType.int()
        if callee == "str" and len(expr.args) == 1:
            return lower_expr_as_string(expr.args[0], ctx), IRType.string()
        if callee == "str.to_lowercase" and len(expr.args) == 1:
            arg_s, _ = lower_expr(expr.args[0], ctx, top_level=False)
            return f"{arg_s}.to-lowercase()", IRType.string()
        if callee == "str.to_uppercase" and len(expr.args) == 1:
            arg_s, _ = lower_expr(expr.args[0], ctx, top_level=False)
            return f"{arg_s}.to-uppercase()", IRType.string()
        if callee == "str.starts_with" and len(expr.args) == 2:
            a_s, _ = lower_expr(expr.args[0], ctx, top_level=False)
            b_s, _ = lower_expr(expr.args[1], ctx)
            return f"{a_s}.starts-with({b_s})", IRType.bool()
        if callee == "str.ends_with" and len(expr.args) == 2:
            a_s, _ = lower_expr(expr.args[0], ctx, top_level=False)
            b_s, _ = lower_expr(expr.args[1], ctx)
            return f"{a_s}.ends-with({b_s})", IRType.bool()
        if callee == "str.replace_all" and len(expr.args) == 3:
            a_s, _ = lower_expr(expr.args[0], ctx, top_level=False)
            b_s, _ = lower_expr(expr.args[1], ctx)
            c_s, _ = lower_expr(expr.args[2], ctx)
            return f"{a_s}.replace-all({b_s}, {c_s})", IRType.string()
        if callee == "str.includes" and len(expr.args) == 2:
            a_s, _ = lower_expr(expr.args[0], ctx, top_level=False)
            needle = expr.args[1]
            if isinstance(needle, IRLiteralExpr) and needle.value_type.kind == "string":
                if not str(needle.value or ""):
                    return "true", IRType.bool()
                b_s, _ = lower_expr(needle, ctx)
                out_s = f'{a_s}.replace-all({b_s}, "") != {a_s}'
                return (out_s if top_level else f"({out_s})"), IRType.bool()
            b_s, _ = lower_expr(needle, ctx, top_level=False)
            out_s = f'{b_s} == "" || {a_s}.replace-all({b_s}, "") != {a_s}'
            return (out_s if top_level else f"({out_s})"), IRType.bool()
        if callee == "str.trim" and len(expr.args) == 1:
            a_s, _ = lower_expr(expr.args[0], ctx, top_level=False)
            stripped = f'{a_s}.replace-all(" ", "").replace-all("\\u{{9}}", "").replace-all("\\n", "").replace-all("\\u{{d}}", "")'
            out_s = f'{stripped} == "" ? "" : {a_s}'
            return (out_s if top_level else f"({out_s})"), IRType.string()
        if callee in ("math.min", "math.max", "min", "max") and len(expr.args) == 2:
            fn = "min" if "min" in callee else "max"
            a_s, a_t = lower_expr(expr.args[0], ctx)
            b_s, b_t = lower_expr(expr.args[1], ctx)
            res_t = IRType.float() if (a_t.kind == "float" or b_t.kind == "float") else a_t
            return f"{fn}({a_s}, {b_s})", res_t
        if callee in ("math.abs", "abs") and len(expr.args) == 1:
            a_s, a_t = lower_expr(expr.args[0], ctx)
            return f"abs({a_s})", a_t
        if callee in ("math.floor", "math.ceil", "math.round") and len(expr.args) == 1:
            fn_name = f"Math.{callee.split('.')[1]}"
            a_s, _ = lower_expr(expr.args[0], ctx)
            return f"{fn_name}({a_s})", IRType.int()
        ctx.diagnostics.append(
            Diagnostic(
                level="warning",
                message=f"unsupported expression call '{expr.callee}'",
            )
        )
        return '""', IRType.unknown()

    if isinstance(expr, IRUnsupportedExpr):
        if not expr.reported:
            ctx.diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=f"unsupported expression: {expr.reason} ({expr.source})",
                )
            )
        return default_literal_for_type(expr.fallback_type), expr.fallback_type

    ctx.diagnostics.append(
        Diagnostic(
            level="warning",
            message=f"unrecognized expression node {type(expr).__name__}",
        )
    )
    return '""', IRType.unknown()


def _validate_and_step_field(
    base_s: str,
    base_t: IRType,
    field_name: str,
    ctx: _ConvertContext,
) -> tuple[str, IRType] | None:
    if base_t.kind != "struct":
        ctx.diagnostics.append(
            Diagnostic(
                level="warning",
                message=f"cannot access field '{field_name}' on non-struct target of type '{base_t.kind}'",
            )
        )
        return None
    if ctx.symbols is not None and base_t.struct_name:
        fmap = ctx.symbols.struct_fields.get(base_t.struct_name, {})
        if field_name not in fmap:
            ctx.diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=f"unknown field '{field_name}' on struct '{base_t.struct_name}'",
                )
            )
            return None
    return resolve_field_path(base_s, base_t, (field_name,), ctx)


def lower_assign_target(
    target: IRAssignTarget,
    ctx: _ConvertContext,
    field_path: tuple[str, ...] = (),
    *,
    for_collection_mutate: bool = False,
) -> tuple[str, IRType, str | None] | None:
    """Resolve a mutable assignment/collection target to (lvalue, type, root_prop)."""
    scope = ctx.scope
    mutated_root: str | None = None
    if isinstance(target, IRVarRefExpr):
        if target.scope == "state":
            resolved = (
                scope.resolve_member("state", target.name)
                if scope is not None
                else None
            )
            if resolved is None:
                ctx.diagnostics.append(
                    Diagnostic(
                        level="warning",
                        message=f"unknown state target '{target.name}' in assignment",
                    )
                )
                return None
            mapped, st_type = resolved
            expr_s, expr_t = f"root.{mapped}", st_type
            mutated_root = mapped
            for fld in target.field_path:
                step = _validate_and_step_field(expr_s, expr_t, fld, ctx)
                if step is None:
                    return None
                expr_s, expr_t = step
        elif target.scope == "prop":
            if for_collection_mutate:
                ctx.diagnostics.append(
                    Diagnostic(
                        level="warning",
                        message=(
                            f"cannot mutate externally supplied prop model '{target.name}' "
                            "(external Slint models are not guaranteed writable)"
                        ),
                    )
                )
                return None
            if scope is None or not scope.is_writable_prop(target.name):
                ctx.diagnostics.append(
                    Diagnostic(
                        level="warning",
                        message=f"cannot mutate read-only prop '{target.name}'",
                    )
                )
                return None
            resolved = scope.resolve_member("prop", target.name)
            if resolved is None:
                ctx.diagnostics.append(
                    Diagnostic(
                        level="warning",
                        message=f"cannot mutate read-only prop '{target.name}'",
                    )
                )
                return None
            mapped, p_type = resolved
            expr_s, expr_t = f"root.{mapped}", p_type
            mutated_root = mapped
            for fld in target.field_path:
                step = _validate_and_step_field(expr_s, expr_t, fld, ctx)
                if step is None:
                    return None
                expr_s, expr_t = step
        elif target.scope == "loop_item":
            if scope is not None and scope.resolve_const_loop_item(target.name) is not None:
                ctx.diagnostics.append(
                    Diagnostic(
                        level="warning",
                        message=f"cannot mutate compile-time constant loop item '{target.name}'",
                    )
                )
                return None
            if scope is not None and not scope.is_loop_item_writable(target.name):
                ctx.diagnostics.append(
                    Diagnostic(
                        level="warning",
                        message=f"cannot mutate loop item '{target.name}' from read-only or externally supplied model",
                    )
                )
                return None
            loop_item = (
                scope.resolve_loop_item(target.name) if scope is not None else None
            )
            if loop_item is None:
                ctx.diagnostics.append(
                    Diagnostic(
                        level="warning",
                        message=f"unresolved loop_item reference '{target.name}' in assignment",
                    )
                )
                return None
            expr_s, expr_t = loop_item
            mutated_root = None
            for fld in target.field_path:
                step = _validate_and_step_field(expr_s, expr_t, fld, ctx)
                if step is None:
                    return None
                expr_s, expr_t = step
        else:
            ctx.diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=f"cannot mutate {target.scope} reference '{target.name}'",
                )
            )
            return None
    elif isinstance(target, IRFieldAccessExpr):
        base_res = lower_assign_target(
            target.target, ctx, for_collection_mutate=for_collection_mutate  # type: ignore[arg-type]
        )
        if base_res is None:
            return None
        base_s, base_t, mutated_root = base_res
        step = _validate_and_step_field(base_s, base_t, target.field, ctx)
        if step is None:
            return None
        expr_s, expr_t = step
    elif isinstance(target, IRIndexExpr):
        base_res = lower_assign_target(
            target.target, ctx, for_collection_mutate=for_collection_mutate  # type: ignore[arg-type]
        )
        if base_res is None:
            return None
        base_s, base_t, mutated_root = base_res
        if base_t.kind != "list":
            ctx.diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=f"cannot index non-list target of type '{base_t.kind}'",
                )
            )
            return None
        idx_s, _ = lower_expr(target.index, ctx)
        expr_s = f"{base_s}[{idx_s}]"
        expr_t = base_t.element_type or IRType.unknown()
    else:
        ctx.diagnostics.append(
            Diagnostic(
                level="warning",
                message=f"invalid assignment target node {type(target).__name__}",
            )
        )
        return None

    for fld in field_path:
        step = _validate_and_step_field(expr_s, expr_t, fld, ctx)
        if step is None:
            return None
        expr_s, expr_t = step

    return expr_s, expr_t, mutated_root


def resolve_static_iterable(
    expr: IRExpr, ctx: _ConvertContext
) -> tuple[list[IRExpr], IRType] | None:
    if isinstance(expr, IRListLiteralExpr):
        return expr.items, expr.element_type or IRType.unknown()
    if isinstance(expr, IRVarRefExpr) and expr.scope == "const" and ctx.scope:
        raw_const = ctx.scope.const_values.get(expr.name)
        if isinstance(raw_const, IRListLiteralExpr) and not expr.field_path:
            elem_t = ctx.scope.member_types.get(("const", expr.name))
            item_t = (
                elem_t.element_type
                if elem_t and elem_t.kind == "list" and elem_t.element_type
                else (raw_const.element_type or IRType.unknown())
            )
            return raw_const.items, item_t
    return None
