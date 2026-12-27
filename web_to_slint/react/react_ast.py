from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Union

from ..ir import Diagnostic, IRType
from ..javascript.module_scope import ModuleScope
from ..javascript.script_ast import (
    JSArrowFunc,
    JSCallExpr,
    JSExpr,
    JSFuncDecl,
    JSStmt,
    SourceSpan,
)


@dataclass(frozen=True)
class ReactTextNode:
    text: str
    span: SourceSpan | None = None


@dataclass(frozen=True)
class ReactExprChild:
    expr: ReactExpr
    span: SourceSpan | None = None


@dataclass(frozen=True)
class ReactFragmentNode:
    children: list[ReactChild] = field(default_factory=list)
    span: SourceSpan | None = None


@dataclass(frozen=True)
class ReactElementNode:
    tag: str
    is_component: bool
    props: dict[str, ReactPropValue] = field(default_factory=dict)
    key_expr: ReactExpr | None = None
    children: list[ReactChild] = field(default_factory=list)
    spread_props: list[JSExpr] = field(default_factory=list)
    span: SourceSpan | None = None


ReactChild = Union[
    ReactElementNode,
    ReactFragmentNode,
    ReactTextNode,
    ReactExprChild,
]

# Expressions allowed in React prop/return/child positions (includes JSX trees).
ReactExpr = Union[JSExpr, ReactElementNode, ReactFragmentNode]
ReactPropValue = ReactExpr


@dataclass
class ReactStateHook:
    state_name: str
    setter_name: str
    initial_expr: JSExpr
    type_hint: IRType | None = None
    span: SourceSpan | None = None


@dataclass
class ReactReducerHook:
    state_name: str
    dispatch_name: str
    reducer: JSExpr
    initial_expr: JSExpr
    span: SourceSpan | None = None


@dataclass
class ReactPropParam:
    name: str
    local_name: str
    default_expr: JSExpr | None = None
    type_hint: IRType | None = None
    callback_param_types: list[IRType] | None = None
    callback_return_type: IRType | None = None
    is_children: bool = False
    span: SourceSpan | None = None
    from_object: bool = False


@dataclass
class ReactReturnBranch:
    """Single return branch inside a component; condition=None is the fallback return."""

    condition: JSExpr | None
    value: ReactChild | None
    span: SourceSpan | None = None


@dataclass
class ReactComponentDef:
    name: str
    params: list[ReactPropParam] = field(default_factory=list)
    props_object_name: str | None = None
    state_hooks: list[ReactStateHook] = field(default_factory=list)
    reducer_hooks: list[ReactReducerHook] = field(default_factory=list)
    local_stmts: list[JSStmt] = field(default_factory=list)
    helpers: dict[str, JSFuncDecl | JSArrowFunc] = field(default_factory=dict)
    returns: list[ReactReturnBranch] = field(default_factory=list)
    unsupported_hooks: list[tuple[str, SourceSpan | None]] = field(default_factory=list)
    props_type_hints: dict[str, IRType] = field(default_factory=dict)
    callback_type_hints: dict[str, tuple[list[IRType], IRType | None]] = field(
        default_factory=dict
    )
    memo_calls: dict[SourceSpan, IRType | None] = field(default_factory=dict)
    effect_calls: list[JSCallExpr] = field(default_factory=list)
    span: SourceSpan | None = None
    exported: bool = False


@dataclass
class ReactAppModel:
    """Shared parser- and bundle-agnostic semantic model for React applications."""

    title: str = "React App"
    web_root: Path | None = None
    public_dir: Path | None = None
    root_component: str | None = None
    root_tree: ReactChild | None = None
    components: dict[str, ReactComponentDef] = field(default_factory=dict)
    module_constants: dict[str, tuple[JSExpr, SourceSpan | None]] = field(
        default_factory=dict
    )
    module_functions: dict[str, JSFuncDecl | JSArrowFunc] = field(default_factory=dict)
    asset_bindings: dict[str, Path] = field(default_factory=dict)
    css_files: list[Path] = field(default_factory=list)
    inline_css: list[str] = field(default_factory=list)
    type_aliases: dict[str, dict[str, IRType]] = field(default_factory=dict)
    diagnostics: list[Diagnostic] = field(default_factory=list)
    is_bundle: bool = False
    function_modules: dict[str, ModuleScope] = field(default_factory=dict)
    entry_module: str | None = None
