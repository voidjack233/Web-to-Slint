from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Literal

from bs4 import BeautifulSoup

from ..ir import Diagnostic
from .module_scope import Function, ModuleScope, resolve_binding

ImportKind = Literal["pure", "opaque", "missing"]
from .script_ast import (
    JSArrowFunc,
    JSIdent,
    JSExportDecl,
    JSFuncDecl,
    JSImportDecl,
    JSProgram,
    JSVarDecl,
    SourceSpan,
    parse_javascript,
)

_JS_MIME_TYPES = frozenset(
    {
        "",
        "text/javascript",
        "application/javascript",
        "text/ecmascript",
        "application/ecmascript",
        "module",
    }
)


@dataclass
class ScriptUnit:
    source: str
    filename: str
    is_module: bool = False
    path: Path | None = None


@dataclass
class LoadedModule:
    key: str
    path: Path | None
    program: JSProgram
    exported_vars: dict[str, JSVarDecl] = field(default_factory=dict)
    exported_funcs: dict[str, JSFuncDecl] = field(default_factory=dict)
    default_export: JSVarDecl | JSFuncDecl | object | None = None


@dataclass
class ModuleGraph:
    entry_scripts: list[LoadedModule] = field(default_factory=list)
    modules: dict[str, LoadedModule] = field(default_factory=dict)
    diagnostics: list[Diagnostic] = field(default_factory=list)


def _is_remote_src(src: str) -> bool:
    low = src.strip().lower()
    return low.startswith(("http://", "https://", "//", "data:"))


def _is_local_module_spec(spec: str) -> bool:
    s = spec.strip()
    return s.startswith(("./", "../", "/"))


def _resolve_local_js_path(base_dir: Path, specifier: str) -> Path | None:
    rel = specifier.strip()
    candidate = (base_dir / rel.lstrip("/")) if rel.startswith("/") else (base_dir / rel)
    candidate = candidate.resolve()
    if candidate.is_file():
        return candidate
    if not candidate.suffix:
        for ext in (".js", ".mjs"):
            alt = candidate.with_suffix(ext)
            if alt.is_file():
                return alt
        idx = candidate / "index.js"
        if idx.is_file():
            return idx
    return None


def _collect_exports(module: LoadedModule) -> None:
    local_vars: dict[str, JSVarDecl] = {}
    local_funcs: dict[str, JSFuncDecl] = {}
    for stmt in module.program.body:
        if isinstance(stmt, JSVarDecl):
            local_vars[stmt.name] = stmt
        elif isinstance(stmt, JSFuncDecl):
            local_funcs[stmt.name] = stmt
        elif isinstance(stmt, JSExportDecl):
            if isinstance(stmt.declaration, JSVarDecl):
                local_vars[stmt.declaration.name] = stmt.declaration
                module.exported_vars[stmt.declaration.name] = stmt.declaration
                if stmt.default:
                    module.default_export = stmt.declaration
            elif isinstance(stmt.declaration, JSFuncDecl):
                local_funcs[stmt.declaration.name] = stmt.declaration
                module.exported_funcs[stmt.declaration.name] = stmt.declaration
                if stmt.default:
                    module.default_export = stmt.declaration
            elif stmt.default and stmt.declaration is not None:
                module.default_export = stmt.declaration
            for orig, exp_name in stmt.named_exports:
                if orig in local_vars:
                    module.exported_vars[exp_name] = local_vars[orig]
                elif orig in local_funcs:
                    module.exported_funcs[exp_name] = local_funcs[orig]


def extract_script_units(
    html: str,
    base_dir: Path | None,
    diagnostics: list[Diagnostic],
) -> list[ScriptUnit]:
    """Extract inline and local external <script> tags in document order."""
    soup = BeautifulSoup(html, "html.parser")
    units: list[ScriptUnit] = []
    inline_idx = 0

    for tag in soup.find_all("script"):
        script_type = (tag.get("type") or "").strip().lower()
        is_module = script_type == "module"
        if script_type not in _JS_MIME_TYPES:
            diagnostics.append(
                Diagnostic(
                    level="info",
                    message=f"skipped non-JavaScript <script type=\"{script_type}\">",
                    tag="script",
                )
            )
            continue

        src = tag.get("src")
        if src:
            src_str = str(src).strip()
            if _is_remote_src(src_str):
                diagnostics.append(
                    Diagnostic(
                        level="warning",
                        message=f"remote script '{src_str}' is not fetched or executed",
                        tag="script",
                        source=src_str,
                    )
                )
                continue
            if base_dir is None:
                diagnostics.append(
                    Diagnostic(
                        level="warning",
                        message=f"external script '{src_str}' skipped because base_dir is not set",
                        tag="script",
                        source=src_str,
                    )
                )
                continue
            resolved = _resolve_local_js_path(base_dir, src_str)
            if resolved is None:
                diagnostics.append(
                    Diagnostic(
                        level="warning",
                        message=f"JavaScript file not found: {src_str}",
                        tag="script",
                        source=src_str,
                    )
                )
                continue
            units.append(
                ScriptUnit(
                    source=resolved.read_text(encoding="utf-8"),
                    filename=str(resolved),
                    is_module=is_module,
                    path=resolved,
                )
            )
        else:
            raw_code = tag.string if tag.string is not None else tag.get_text()
            if not raw_code or not raw_code.strip():
                continue
            inline_idx += 1
            units.append(
                ScriptUnit(
                    source=raw_code,
                    filename=f"<inline script #{inline_idx}>",
                    is_module=is_module,
                    path=None,
                )
            )
    return units


def _load_module_recursive(
    unit: ScriptUnit,
    base_dir: Path | None,
    graph: ModuleGraph,
    visiting: set[str],
) -> LoadedModule:
    key = str(unit.path.resolve()) if unit.path is not None else unit.filename
    if key in graph.modules:
        return graph.modules[key]

    visiting.add(key)
    program, parse_diags = parse_javascript(unit.source, filename=unit.filename)
    graph.diagnostics.extend(parse_diags)
    mod = LoadedModule(key=key, path=unit.path, program=program)
    graph.modules[key] = mod

    effective_base = unit.path.parent if unit.path is not None else base_dir
    for stmt in program.body:
        if not isinstance(stmt, (JSImportDecl, JSExportDecl)) or stmt.source is None:
            continue
        spec = stmt.source
        if _is_remote_src(spec) or not _is_local_module_spec(spec):
            graph.diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=f"unsupported module import '{spec}' (only local relative ES modules are supported)",
                    tag="script",
                    source=stmt.span.file,
                    line=stmt.span.line,
                    column=stmt.span.column,
                )
            )
            continue
        if effective_base is None:
            graph.diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=f"cannot resolve module import '{spec}' without base_dir",
                    tag="script",
                    source=stmt.span.file,
                    line=stmt.span.line,
                    column=stmt.span.column,
                )
            )
            continue
        resolved = _resolve_local_js_path(effective_base, spec)
        if resolved is None:
            graph.diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=f"imported module not found: '{spec}'",
                    tag="script",
                    source=stmt.span.file,
                    line=stmt.span.line,
                    column=stmt.span.column,
                )
            )
            continue
        dep_key = str(resolved.resolve())
        if dep_key in visiting:
            graph.diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=f"circular ES module import detected: '{spec}'",
                    tag="script",
                    source=stmt.span.file,
                    line=stmt.span.line,
                    column=stmt.span.column,
                )
            )
            continue
        if dep_key not in graph.modules:
            dep_unit = ScriptUnit(
                source=resolved.read_text(encoding="utf-8"),
                filename=str(resolved),
                is_module=True,
                path=resolved,
            )
            _load_module_recursive(dep_unit, effective_base, graph, visiting)

    _collect_exports(mod)
    visiting.discard(key)
    return mod


def build_module_graph(html: str, base_dir: Path | None = None) -> ModuleGraph:
    graph = ModuleGraph()
    units = extract_script_units(html, base_dir, graph.diagnostics)
    for unit in units:
        mod = _load_module_recursive(unit, base_dir, graph, set())
        graph.entry_scripts.append(mod)
    return graph


def resolve_import_path(current_mod: LoadedModule, specifier: str, fallback_base: Path | None) -> str | None:
    if not _is_local_module_spec(specifier) or _is_remote_src(specifier):
        return None
    base = current_mod.path.parent if current_mod.path is not None else fallback_base
    if base is None:
        return None
    resolved = _resolve_local_js_path(base, specifier)
    return str(resolved.resolve()) if resolved is not None else None


def function_scopes(graph: ModuleGraph, base_dir: Path | None) -> dict[str, ModuleScope]:
    scopes = {key: ModuleScope() for key in graph.modules}
    for key, module in graph.modules.items():
        scope = scopes[key]
        for stmt in module.program.body:
            if isinstance(stmt, JSImportDecl):
                target = resolve_import_path(module, stmt.source, base_dir)
                if target is not None and target in scopes:
                    if stmt.default_local is not None:
                        scope.imports[stmt.default_local] = (target, "default")
                    scope.imports.update({local: (target, original) for original, local in stmt.specifiers})
                continue
            decl = stmt.declaration if isinstance(stmt, JSExportDecl) else stmt
            if isinstance(decl, JSFuncDecl):
                scope.functions[decl.name] = decl
            elif isinstance(decl, JSVarDecl):
                if decl.kind != "const":
                    scope.mutable.add(decl.name)
                elif isinstance(decl.init, JSArrowFunc):
                    scope.functions[decl.name] = decl.init
                elif decl.init is not None:
                    scope.constants[decl.name] = decl.init
            if not isinstance(stmt, JSExportDecl):
                continue
            target = resolve_import_path(module, stmt.source, base_dir) if stmt.source is not None else key
            if target is None or target not in scopes:
                continue
            if stmt.export_all:
                scope.export_stars.append(target)
            scope.exports.update({exported: (target, original) for original, exported in stmt.named_exports})
            if isinstance(decl, (JSVarDecl, JSFuncDecl)):
                scope.exports["default" if stmt.default else decl.name] = (key, decl.name)
            elif stmt.default and isinstance(decl, JSIdent):
                scope.exports["default"] = (key, decl.name)
            elif stmt.default and isinstance(decl, JSArrowFunc):
                scope.functions["#default"] = decl
                scope.exports["default"] = (key, "#default")
    return scopes


def classify_import_binding(
    modules: dict[str, ModuleScope],
    module_id: str | None,
    local_name: str,
    member: str | None = None,
    *,
    pure_check: Callable[[str, Function], bool] | None = None,
) -> ImportKind:
    """Classify an imported binding as pure, opaque, or missing."""
    if module_id is None:
        return "missing"
    scope = modules.get(module_id)
    if scope is None:
        return "missing"
    if member is None and local_name in scope.external_imports:
        return "opaque"
    link = scope.imports.get(local_name)
    if link is not None and (link[1] == "*") == (member is not None):
        link_mod, link_sym = link[0], member or link[1]
        link_scope = modules.get(link_mod)
        if link_scope is not None and link_sym in link_scope.opaque_exports:
            return "opaque"
    target = resolve_binding(modules, module_id, local_name, member)
    if target is None:
        return "missing"
    target_mod, target_sym = target
    target_scope = modules.get(target_mod)
    if target_scope is None:
        return "missing"
    if target_sym in target_scope.opaque_exports or target_sym in target_scope.mutable:
        return "opaque"
    if target_sym in target_scope.constants:
        return "pure"
    fn = target_scope.functions.get(target_sym)
    if fn is not None:
        if pure_check is not None:
            return "pure" if pure_check(target_mod, fn) else "opaque"
        return "pure"
    return "missing"
