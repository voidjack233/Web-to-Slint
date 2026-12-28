"""Lexical bindings for statically linked application modules."""

from __future__ import annotations

from dataclasses import dataclass, field

from .script_ast import JSArrowFunc, JSExpr, JSFuncDecl

Function = JSArrowFunc | JSFuncDecl
Link = tuple[str, str]  # module ID, exported name (or "*" for a namespace)


@dataclass
class ModuleScope:
    functions: dict[str, Function] = field(default_factory=dict)
    constants: dict[str, JSExpr] = field(default_factory=dict)
    imports: dict[str, Link] = field(default_factory=dict)
    exports: dict[str, Link] = field(default_factory=dict)
    export_stars: list[str] = field(default_factory=list)

    # A mutable binding still shadows a same-named import or built-in.
    mutable: set[str] = field(default_factory=set)
    # Non-local package imports (local name -> module specifier), excluding React runtime packages.
    external_imports: dict[str, str] = field(default_factory=dict)
    # Exported symbols in this module whose declarations are opaque (e.g. async functions).
    opaque_exports: set[str] = field(default_factory=set)


def resolve_binding(
    modules: dict[str, ModuleScope], module: str, name: str, member: str | None = None
) -> tuple[str, str] | None:
    scope = modules.get(module)
    if scope is None:
        return None
    if member is None and (name in scope.functions or name in scope.constants or name in scope.mutable):
        return module, name
    link = scope.imports.get(name)
    if link is None or (link[1] == "*") != (member is not None):
        return None
    return _resolve_export(modules, link[0], member or link[1], set())


def _resolve_export(modules, module, name, visited) -> tuple[str, str] | None:
    key = module, name
    scope = modules.get(module)
    if scope is None or key in visited:
        return None
    branch = visited | {key}
    if name in scope.exports:
        target, symbol = scope.exports[name]
        if target == module:
            if symbol in scope.imports:
                target, symbol = scope.imports[symbol]
            else:
                return module, symbol
        return _resolve_export(modules, target, symbol, branch)
    if name == "default":
        return None
    candidates = {
        result for target in scope.export_stars
        if (result := _resolve_export(modules, target, name, branch)) is not None
    }
    return next(iter(candidates)) if len(candidates) == 1 else None
