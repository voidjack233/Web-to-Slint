"""Deterministic Rust formatting and literal escaping."""

import math

from . import ast as r


def _indent(code):
    return "\n".join("    " + line if line else "" for line in code.split("\n"))


def _block(lines):
    return "{\n" + _indent("\n".join(lines)) + "\n}"


def type_code(t: r.Type) -> str:
    args = "<" + ", ".join(map(type_code, t.arguments)) + ">" if t.arguments else ""
    return t.reference + t.path + args


def _literal(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value):
            return "f64::NAN"
        if math.isinf(value):
            return "f64::INFINITY" if value > 0 else "f64::NEG_INFINITY"
        if value == 0.0 and math.copysign(1.0, value) < 0:
            return "-0.0_f64"
        text = repr(value)
        if "." not in text and "e" not in text and "E" not in text:
            text += ".0"
        return f"{text}_f64"
    escapes = {'"': '\\"', "\\": "\\\\", "\n": "\\n", "\r": "\\r", "\t": "\\t", "\0": "\\0"}
    return '"' + "".join(
        escapes.get(char, f"\\u{{{ord(char):x}}}" if ord(char) < 32 or char in "\x7f\x85\u2028\u2029" else char)
        for char in value
    ) + '"'


_PRECEDENCE = {"||": 1, "&&": 2, "==": 3, "!=": 3, "<": 3, ">": 3, "<=": 3, ">=": 3,
               "+": 4, "-": 4, "*": 5, "/": 5, "%": 5}


def expr_code(value: r.Expr, parent: int = 0) -> str:
    match value:
        case r.Name(path):
            return path
        case r.Literal(literal):
            code = _literal(literal)
            return f"({code})" if parent >= 6 and code.startswith("-") else code
        case r.Int64Literal(val):
            if val == -(2**63):
                return "i64::MIN"
            code = f"{val}_i64"
            return f"({code})" if parent >= 6 and code.startswith("-") else code
        case r.Cast(operand, target):
            code = f"{expr_code(operand, 7)} as {type_code(target)}"
            return f"({code})" if parent >= 6 else code
        case r.Field(target, name):
            return f"{expr_code(target, 7)}.{name}"
        case r.Index(target, index):
            return f"{expr_code(target, 7)}[{expr_code(index)}]"
        case r.Call(target, args):
            return f"{target}({', '.join(map(expr_code, args))})"
        case r.Method(target, name, args):
            return f"{expr_code(target, 7)}.{name}({', '.join(map(expr_code, args))})"
        case r.Unary(op, operand):
            code = op + expr_code(operand, 6)
            return f"({code})" if parent > 6 else code
        case r.Binary(left, op, right):
            precedence = _PRECEDENCE[op]
            code = f"{expr_code(left, precedence + int(precedence == 3))} {op} {expr_code(right, precedence + 1)}"
            return f"({code})" if parent > precedence else code
        case r.Choose(condition, yes, no):
            code = f"if {expr_code(condition)} {{ {expr_code(yes)} }} else {{ {expr_code(no)} }}"
            return f"({code})" if parent else code
        case r.StructValue(name, fields):
            return name + " " + _block(f"{field}: {expr_code(item)}," for field, item in fields)
        case r.Vector(items):
            return f"vec![{', '.join(map(expr_code, items))}]"
        case r.TupleValue(items):
            return "(" + ", ".join(map(expr_code, items)) + ("," if len(items) == 1 else "") + ")"
        case r.Try(value):
            return expr_code(value, 7) + "?"
        case r.Closure(args, body, move):
            return ("move " if move else "") + "|" + ", ".join(args) + "| " + _block(map(_stmt, body))
        case r.Block(stmts, tail):
            lines = [*map(_stmt, stmts)]
            if tail is not None:
                lines.append(expr_code(tail))
            return _block(lines)
    raise TypeError(f"unknown Rust expression {value!r}")


def _stmt(stmt: r.Stmt) -> str:
    match stmt:
        case r.Let(name, value, t, mutable):
            annotation = f": {type_code(t)}" if t else ""
            return f"let {'mut ' if mutable else ''}{name}{annotation} = {expr_code(value)};"
        case r.Assign(target, value):
            return f"{expr_code(target)} = {expr_code(value)};"
        case r.Return(value):
            return f"return {expr_code(value)};"
        case r.Evaluate(value):
            return f"{expr_code(value)};"
        case r.If(condition, yes, no):
            code = f"if {expr_code(condition)} " + _block(map(_stmt, yes))
            return code + (" else " + _block(map(_stmt, no)) if no else "")
        case r.IfLet(pattern, value, body, otherwise):
            code = f"if let {pattern} = {expr_code(value)} " + _block(map(_stmt, body))
            return code + (" else " + _block(map(_stmt, otherwise)) if otherwise else "")
        case r.For(name, iterable, body):
            return f"for {name} in {expr_code(iterable)} " + _block(map(_stmt, body))
        case r.Loop(body):
            return "loop " + _block(map(_stmt, body))
        case r.Break():
            return "break;"
    raise TypeError(f"unknown Rust statement {stmt!r}")


def _item(item) -> str:
    match item:
        case r.Function(name, params, body, result, visibility, generics):
            signature = ", ".join(f"{n}: {type_code(t)}" if t else n for n, t in params)
            returns = f" -> {type_code(result)}" if result else ""
            args = "<" + ", ".join(generics) + ">" if generics else ""
            return f"{visibility}fn {name}{args}({signature}){returns} " + _block(map(_stmt, body))
        case r.Struct(name, fields, derives, visibility, generics):
            attributes = "#[derive(" + ", ".join(derives) + ")]\n" if derives else ""
            arguments = "<" + ", ".join(generics) + ">" if generics else ""
            return f"{attributes}{visibility}struct {name}{arguments} " + _block(f"{f}: {type_code(t)}," for f, t in fields)
        case r.Enum(name, variants, derives, visibility, generics):
            attributes = "#[derive(" + ", ".join(derives) + ")]\n" if derives else ""
            arguments = "<" + ", ".join(generics) + ">" if generics else ""
            lines = [f"{v}({type_code(t)})," if t is not None else f"{v}," for v, t in variants]
            return f"{attributes}{visibility}enum {name}{arguments} " + _block(lines)
        case r.Trait(name, signatures, visibility):
            return f"{visibility}trait {name} " + _block(signatures)
        case r.Impl(target, functions, trait, associated, generics):
            args = "<" + ", ".join(generics) + ">" if generics else ""
            head = f"impl{args} {trait} for {target}" if trait else f"impl{args} {target}"
            return head + " " + _block([
                *(f"type {name} = {type_code(t)};" for name, t in associated),
                *map(_item, functions),
            ])
        case r.TypeAlias(name, t, visibility, generics):
            args = "<" + ", ".join(generics) + ">" if generics else ""
            return f"{visibility}type {name}{args} = {type_code(t)};"
        case r.Constant(name, t, value):
            return f"const {name}: {type_code(t)} = {expr_code(value)};"
        case r.RawItem(code):
            return code
    raise TypeError(f"unknown Rust item {item!r}")


def emit(module: r.Module) -> str:
    return "// Generated by Web-to-Slint.\n" + "\n\n".join(
        [*module.imports, *map(_item, module.items)]
    ) + "\n"
