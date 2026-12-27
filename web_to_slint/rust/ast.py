"""Rust syntax used by the application and bridge generators."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Type:
    path: str
    arguments: tuple[Type, ...] = ()
    reference: str = ""


@dataclass(frozen=True)
class Name:
    path: str


@dataclass(frozen=True)
class Literal:
    value: str | int | float | bool


@dataclass(frozen=True)
class Int64Literal:
    value: int


@dataclass(frozen=True)
class Field:
    target: Expr
    name: str


@dataclass(frozen=True)
class Index:
    target: Expr
    index: Expr


@dataclass(frozen=True)
class Call:
    target: str
    args: tuple[Expr, ...] = ()


@dataclass(frozen=True)
class Method:
    target: Expr
    name: str
    args: tuple[Expr, ...] = ()


@dataclass(frozen=True)
class Unary:
    operator: str
    operand: Expr


@dataclass(frozen=True)
class Cast:
    value: Expr
    target: Type


@dataclass(frozen=True)
class Binary:
    left: Expr
    operator: str
    right: Expr


@dataclass(frozen=True)
class Choose:
    condition: Expr
    yes: Expr
    no: Expr


@dataclass(frozen=True)
class StructValue:
    name: str
    fields: tuple[tuple[str, Expr], ...]


@dataclass(frozen=True)
class Vector:
    items: tuple[Expr, ...]


@dataclass(frozen=True)
class TupleValue:
    items: tuple[Expr, ...]


@dataclass(frozen=True)
class Try:
    value: Expr


@dataclass(frozen=True)
class Closure:
    args: tuple[str, ...]
    body: tuple[Stmt, ...]
    move: bool = False


@dataclass(frozen=True)
class Block:
    stmts: tuple[Stmt, ...]
    tail: Expr | None = None


Expr = Name | Literal | Int64Literal | Field | Index | Call | Method | Unary | Cast | Binary | Choose | StructValue | Vector | TupleValue | Try | Closure | Block


@dataclass(frozen=True)
class Let:
    name: str
    value: Expr
    type: Type | None = None
    mutable: bool = False


@dataclass(frozen=True)
class Assign:
    target: Expr
    value: Expr


@dataclass(frozen=True)
class Return:
    value: Expr


@dataclass(frozen=True)
class Evaluate:
    value: Expr


@dataclass(frozen=True)
class If:
    condition: Expr
    yes: tuple[Stmt, ...]
    no: tuple[Stmt, ...] = ()


@dataclass(frozen=True)
class IfLet:
    pattern: str
    value: Expr
    body: tuple[Stmt, ...]
    otherwise: tuple[Stmt, ...] = ()


@dataclass(frozen=True)
class For:
    name: str
    iterable: Expr
    body: tuple[Stmt, ...]


@dataclass(frozen=True)
class Loop:
    body: tuple[Stmt, ...]


@dataclass(frozen=True)
class Break:
    pass


Stmt = Let | Assign | Return | Evaluate | If | IfLet | For | Loop | Break


@dataclass(frozen=True)
class Function:
    name: str
    params: tuple[tuple[str, Type | None], ...]
    body: tuple[Stmt, ...]
    result: Type | None = None
    visibility: str = ""
    generics: tuple[str, ...] = ()


@dataclass(frozen=True)
class Struct:
    name: str
    fields: tuple[tuple[str, Type], ...]
    derives: tuple[str, ...] = ()
    visibility: str = ""
    generics: tuple[str, ...] = ()


@dataclass(frozen=True)
class Impl:
    target: str
    functions: tuple[Function, ...]
    trait: str = ""
    associated_types: tuple[tuple[str, Type], ...] = ()
    generics: tuple[str, ...] = ()


@dataclass(frozen=True)
class TypeAlias:
    name: str
    type: Type
    visibility: str = ""
    generics: tuple[str, ...] = ()


@dataclass(frozen=True)
class Constant:
    name: str
    type: Type
    value: Expr


@dataclass(frozen=True)
class Enum:
    name: str
    variants: tuple[tuple[str, Type | None], ...]
    derives: tuple[str, ...] = ()
    visibility: str = ""
    generics: tuple[str, ...] = ()


@dataclass(frozen=True)
class Trait:
    name: str
    signatures: tuple[str, ...]
    visibility: str = ""


@dataclass(frozen=True)
class RawItem:
    code: str


@dataclass(frozen=True)
class Module:
    items: tuple[Function | Struct | Enum | Trait | Impl | TypeAlias | Constant | RawItem, ...]
    imports: tuple[str, ...] = ()
