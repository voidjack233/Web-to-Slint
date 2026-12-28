"""Opt-in UI interface boundary classification for React applications."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from ..converter.symbols import (
    _COMPONENT_BUILTIN_PROPS,
    _SLINT_KEYWORDS,
    _WINDOW_BUILTIN_PROPS,
    _norm_ident_key,
    _to_kebab_ident,
)
from ..ir import Diagnostic, IRType
from ..javascript.module_graph import ImportKind, classify_import_binding
from ..javascript.module_scope import Function, ModuleScope, resolve_binding
from ..javascript.script_ast import (
    JSArrayLiteral,
    JSArrowFunc,
    JSAssignExpr,
    JSBinaryExpr,
    JSCallExpr,
    JSDestructVarDecl,
    JSExpr,
    JSExprStmt,
    JSForOfStmt,
    JSFuncDecl,
    JSIdent,
    JSIfStmt,
    JSLiteral,
    JSMemberExpr,
    JSNewExpr,
    JSObjectLiteral,
    JSReturnStmt,
    JSStmt,
    JSSwitchStmt,
    JSTemplateLiteral,
    JSTernaryExpr,
    JSTryStmt,
    JSUnaryExpr,
    JSUnsupportedExpr,
    JSUnsupportedStmt,
    JSUpdateExpr,
    JSVarDecl,
    SourceSpan,
    pattern_names,
)
from ..javascript.struct_types import StructRegistry
from .react_ast import (
    ReactAppModel,
    ReactChild,
    ReactElementNode,
    ReactExprChild,
    ReactFragmentNode,
)
from .react_types import ReactTypes

BoundaryKind = Literal["ui_local", "external_input", "external_action", "unsupported"]
ImpurityKind = Literal["none", "app", "ui"]

_SLINT_RESERVED_KEYS: frozenset[str] = frozenset(
    _norm_ident_key(k)
    for k in (_SLINT_KEYWORDS | _WINDOW_BUILTIN_PROPS | _COMPONENT_BUILTIN_PROPS)
)

_UI_GLOBALS = frozenset(
    {
        "window",
        "document",
        "alert",
        "confirm",
        "prompt",
        "history",
        "location",
        "requestAnimationFrame",
        "cancelAnimationFrame",
        "setTimeout",
        "setInterval",
        "clearTimeout",
        "clearInterval",
        "navigator",
    }
)

_APP_GLOBALS = frozenset(
    {
        "fetch",
        "XMLHttpRequest",
        "WebSocket",
        "localStorage",
        "sessionStorage",
        "crypto",
        "Date",
        "console",
    }
)

_BROWSER_GLOBALS = (
    _UI_GLOBALS
    | _APP_GLOBALS
    | frozenset(
        {
            "EventSource",
            "performance",
            "queueMicrotask",
            "structuredClone",
            "Math",
            "Object",
            "Array",
            "JSON",
            "Promise",
            "Number",
            "String",
            "Boolean",
            "RegExp",
            "Error",
            "Map",
            "Set",
            "parseInt",
            "parseFloat",
            "isNaN",
            "isFinite",
        }
    )
)


@dataclass
class ExternalInput:
    name: str
    slint_name: str
    value_type: IRType
    span: SourceSpan | None = None
    from_prop: bool = False


@dataclass
class ExternalAction:
    name: str
    slint_name: str
    param_types: tuple[IRType, ...]
    span: SourceSpan | None = None
    optional: bool = False
    from_prop: bool = False
    local_name: str | None = None
    member_name: str | None = None


@dataclass
class BoundaryPlan:
    inputs: list[ExternalInput] = field(default_factory=list)
    actions: list[ExternalAction] = field(default_factory=list)
    diagnostics: list[Diagnostic] = field(default_factory=list)
    classifications: dict[str, BoundaryKind] = field(default_factory=dict)
    action_by_callee: dict[tuple[str, str | None], ExternalAction] = field(default_factory=dict)
    rejected_handlers: dict[SourceSpan, str] = field(default_factory=dict)
    external_action_callees: set[tuple[str, str | None]] = field(default_factory=set)

    def lookup_action(self, local_name: str, member_name: str | None = None) -> ExternalAction | None:
        return self.action_by_callee.get((local_name, member_name))


def _diag(
    diags: list[Diagnostic],
    message: str,
    span: SourceSpan | None = None,
    level: Literal["warning", "info"] = "warning",
) -> None:
    diags.append(
        Diagnostic(
            level=level,
            message=message,
            source=span.file if span else None,
            line=span.line if span else None,
            column=span.column if span else None,
        )
    )


def _merge_impurity(a: ImpurityKind, b: ImpurityKind) -> ImpurityKind:
    if a == "ui" or b == "ui":
        return "ui"
    if a == "app" or b == "app":
        return "app"
    return "none"


def _walk_expr_impurity(
    expr: Any,
    modules: dict[str, ModuleScope],
    module_id: str,
    visited_fns: set[tuple[str, str]],
) -> ImpurityKind:
    if expr is None:
        return "none"
    if isinstance(expr, JSUnsupportedExpr):
        return "app"
    if isinstance(expr, JSNewExpr):
        return _merge_impurity("app", _walk_expr_impurity(expr.callee, modules, module_id, visited_fns))
    if isinstance(expr, JSIdent):
        if expr.name in _UI_GLOBALS:
            return "ui"
        if expr.name in _APP_GLOBALS:
            return "app"
        scope = modules.get(module_id)
        if scope is not None and expr.name in scope.mutable:
            return "app"
        return "none"
    if isinstance(expr, JSMemberExpr):
        if isinstance(expr.obj, JSIdent) and expr.obj.name == "Math" and expr.prop == "random":
            return "app"
        return _merge_impurity(
            _walk_expr_impurity(expr.obj, modules, module_id, visited_fns),
            _walk_expr_impurity(expr.index_expr, modules, module_id, visited_fns),
        )
    if isinstance(expr, JSCallExpr):
        acc: ImpurityKind = "none"
        if isinstance(expr.callee, JSIdent):
            resolved = resolve_binding(modules, module_id, expr.callee.name)
            if resolved is not None and resolved not in visited_fns:
                t_mod, t_sym = resolved
                t_scope = modules.get(t_mod)
                if t_scope is not None:
                    if t_sym in t_scope.opaque_exports or t_sym in t_scope.mutable:
                        acc = _merge_impurity(acc, "app")
                    t_fn = t_scope.functions.get(t_sym)
                    if t_fn is not None:
                        acc = _merge_impurity(
                            acc, _function_impurity(t_fn, modules, t_mod, visited_fns | {resolved})
                        )
            scope = modules.get(module_id)
            if scope is not None and expr.callee.name in scope.external_imports:
                acc = _merge_impurity(acc, "app")
        acc = _merge_impurity(acc, _walk_expr_impurity(expr.callee, modules, module_id, visited_fns))
        for a in expr.args:
            acc = _merge_impurity(acc, _walk_expr_impurity(a, modules, module_id, visited_fns))
        return acc
    if isinstance(expr, JSArrowFunc):
        if isinstance(expr.body, list):
            acc = "none"
            for s in expr.body:
                acc = _merge_impurity(acc, _walk_stmt_impurity(s, modules, module_id, visited_fns))
            return acc
        return _walk_expr_impurity(expr.body, modules, module_id, visited_fns)
    if isinstance(expr, JSBinaryExpr):
        return _merge_impurity(
            _walk_expr_impurity(expr.left, modules, module_id, visited_fns),
            _walk_expr_impurity(expr.right, modules, module_id, visited_fns),
        )
    if isinstance(expr, JSUnaryExpr):
        return _walk_expr_impurity(expr.arg, modules, module_id, visited_fns)
    if isinstance(expr, JSTernaryExpr):
        return _merge_impurity(
            _walk_expr_impurity(expr.test, modules, module_id, visited_fns),
            _merge_impurity(
                _walk_expr_impurity(expr.consequent, modules, module_id, visited_fns),
                _walk_expr_impurity(expr.alternate, modules, module_id, visited_fns),
            ),
        )
    if isinstance(expr, JSObjectLiteral):
        acc = "none"
        for _, v in expr.entries:
            acc = _merge_impurity(acc, _walk_expr_impurity(v, modules, module_id, visited_fns))
        return acc
    if isinstance(expr, JSArrayLiteral):
        acc = "none"
        for e in expr.elements:
            acc = _merge_impurity(acc, _walk_expr_impurity(e, modules, module_id, visited_fns))
        return acc
    if isinstance(expr, JSTemplateLiteral):
        acc = "none"
        for p in expr.parts:
            if not isinstance(p, str):
                acc = _merge_impurity(acc, _walk_expr_impurity(p, modules, module_id, visited_fns))
        return acc
    if isinstance(expr, (JSAssignExpr, JSUpdateExpr)):
        acc = "app"
        if isinstance(expr, JSAssignExpr):
            acc = _merge_impurity(acc, _walk_expr_impurity(expr.left, modules, module_id, visited_fns))
            acc = _merge_impurity(acc, _walk_expr_impurity(expr.right, modules, module_id, visited_fns))
        else:
            acc = _merge_impurity(acc, _walk_expr_impurity(expr.arg, modules, module_id, visited_fns))
        return acc
    return "none"


def _walk_stmt_impurity(
    stmt: JSStmt,
    modules: dict[str, ModuleScope],
    module_id: str,
    visited_fns: set[tuple[str, str]],
) -> ImpurityKind:
    if isinstance(stmt, (JSUnsupportedStmt, JSTryStmt)):
        return "app"
    if isinstance(stmt, JSExprStmt):
        return _walk_expr_impurity(stmt.expr, modules, module_id, visited_fns)
    if isinstance(stmt, (JSVarDecl, JSDestructVarDecl)):
        return _walk_expr_impurity(stmt.init, modules, module_id, visited_fns)
    if isinstance(stmt, JSReturnStmt):
        return _walk_expr_impurity(stmt.value, modules, module_id, visited_fns)
    if isinstance(stmt, JSIfStmt):
        acc = _walk_expr_impurity(stmt.test, modules, module_id, visited_fns)
        for s in (*stmt.consequent, *stmt.alternate):
            acc = _merge_impurity(acc, _walk_stmt_impurity(s, modules, module_id, visited_fns))
        return acc
    if isinstance(stmt, JSSwitchStmt):
        acc = _walk_expr_impurity(stmt.discriminant, modules, module_id, visited_fns)
        for c in stmt.cases:
            for s in c.body:
                acc = _merge_impurity(acc, _walk_stmt_impurity(s, modules, module_id, visited_fns))
        return acc
    if isinstance(stmt, JSForOfStmt):
        acc = _walk_expr_impurity(stmt.iterable, modules, module_id, visited_fns)
        for s in stmt.body:
            acc = _merge_impurity(acc, _walk_stmt_impurity(s, modules, module_id, visited_fns))
        return acc
    return "none"


def _function_impurity(
    fn: Function,
    modules: dict[str, ModuleScope],
    module_id: str,
    visited_fns: set[tuple[str, str]] | None = None,
) -> ImpurityKind:
    vis = visited_fns or set()
    body = fn.body
    if isinstance(body, list):
        acc: ImpurityKind = "none"
        for s in body:
            acc = _merge_impurity(acc, _walk_stmt_impurity(s, modules, module_id, vis))
        return acc
    return _walk_expr_impurity(body, modules, module_id, vis)


def _callee_parts(callee: JSExpr) -> tuple[str, str | None] | None:
    if isinstance(callee, JSIdent):
        if callee.name in _BROWSER_GLOBALS:
            return None
        return callee.name, None
    if (
        isinstance(callee, JSMemberExpr)
        and isinstance(callee.obj, JSIdent)
        and callee.prop is not None
        and not callee.computed
    ):
        if callee.obj.name in _BROWSER_GLOBALS:
            return None
        return callee.obj.name, callee.prop
    return None


def _classify_callee(
    parts: tuple[str, str | None],
    model: ReactAppModel,
    module_id: str | None,
    shadowed: set[str],
) -> tuple[Literal["pure", "opaque", "ui", "package", "missing"], str]:
    local_name, member_name = parts
    if local_name in shadowed:
        return "pure", local_name
    if module_id is None or module_id not in model.function_modules:
        return "missing", local_name
    scope = model.function_modules[module_id]
    label = f"{local_name}.{member_name}" if member_name else local_name

    # Bare package imports carry no source evidence; never extract as callbacks.
    if local_name in scope.external_imports:
        return "package", label

    # Local imported binding (named, default, or namespace member).
    if local_name in scope.imports:
        impurity: dict[str, ImpurityKind] = {}

        def _pure_check(t_mod: str, fn: Function) -> bool:
            imp = _function_impurity(fn, model.function_modules, t_mod)
            impurity["kind"] = imp
            return imp == "none"

        kind: ImportKind = classify_import_binding(
            model.function_modules,
            module_id,
            local_name,
            member_name,
            pure_check=_pure_check,
        )
        if kind == "opaque":
            if impurity.get("kind") == "ui":
                return "ui", label
            return "opaque", label
        return kind, label

    # In Vite production bundles, Rollup merges imported modules into one chunk.
    if model.is_bundle and member_name is None and local_name in scope.functions:
        fn = scope.functions[local_name]
        imp = _function_impurity(fn, model.function_modules, module_id)
        if imp == "ui":
            return "ui", label
        if imp == "app":
            return "opaque", label
        return "pure", label

    return "missing", label


def _is_valid_external_type(t: IRType, struct_registry: StructRegistry) -> bool:
    if t.kind in ("null", "undefined", "void", "unknown"):
        return False
    if t.kind == "nullable" and (t.element_type is None or t.element_type.kind in ("unknown", "void", "null", "undefined")):
        return False
    return struct_registry.is_resolved(t)


def _iter_event_handlers(tree: ReactChild | None) -> list[tuple[str, JSExpr, SourceSpan | None]]:
    out: list[tuple[str, JSExpr, SourceSpan | None]] = []
    if tree is None:
        return out
    if isinstance(tree, ReactFragmentNode):
        for ch in tree.children:
            out.extend(_iter_event_handlers(ch))
        return out
    if isinstance(tree, ReactExprChild):
        _iter_handlers_in_expr(tree.expr, out)
        return out
    if isinstance(tree, ReactElementNode):
        for prop_name, val in tree.props.items():
            if prop_name.startswith("on") and len(prop_name) > 2 and prop_name[2].isupper():
                if isinstance(val, (JSArrowFunc, JSIdent, JSMemberExpr, JSUnsupportedExpr)):
                    out.append((prop_name, val, getattr(val, "span", tree.span)))
        for ch in tree.children:
            out.extend(_iter_event_handlers(ch))
    return out


def _iter_handlers_in_expr(expr: Any, out: list[tuple[str, JSExpr, SourceSpan | None]]) -> None:
    if isinstance(expr, (ReactElementNode, ReactFragmentNode)):
        out.extend(_iter_event_handlers(expr))
    elif isinstance(expr, JSCallExpr):
        for a in expr.args:
            _iter_handlers_in_expr(a, out)
    elif isinstance(expr, JSArrowFunc):
        if isinstance(expr.body, (ReactElementNode, ReactFragmentNode)):
            out.extend(_iter_event_handlers(expr.body))
        elif isinstance(expr.body, list):
            for s in expr.body:
                if isinstance(s, JSReturnStmt) and s.value is not None:
                    _iter_handlers_in_expr(s.value, out)
    elif isinstance(expr, JSBinaryExpr):
        _iter_handlers_in_expr(expr.left, out)
        _iter_handlers_in_expr(expr.right, out)
    elif isinstance(expr, JSTernaryExpr):
        _iter_handlers_in_expr(expr.consequent, out)
        _iter_handlers_in_expr(expr.alternate, out)


def _iter_expr_calls(expr: Any) -> list[JSCallExpr]:
    out: list[JSCallExpr] = []
    if expr is None:
        return out
    if isinstance(expr, JSCallExpr):
        out.append(expr)
        out.extend(_iter_expr_calls(expr.callee))
        for a in expr.args:
            out.extend(_iter_expr_calls(a))
    elif isinstance(expr, JSMemberExpr):
        out.extend(_iter_expr_calls(expr.obj))
        out.extend(_iter_expr_calls(expr.index_expr))
    elif isinstance(expr, JSBinaryExpr):
        out.extend(_iter_expr_calls(expr.left))
        out.extend(_iter_expr_calls(expr.right))
    elif isinstance(expr, JSUnaryExpr):
        out.extend(_iter_expr_calls(expr.arg))
    elif isinstance(expr, JSTernaryExpr):
        out.extend(_iter_expr_calls(expr.test))
        out.extend(_iter_expr_calls(expr.consequent))
        out.extend(_iter_expr_calls(expr.alternate))
    elif isinstance(expr, JSAssignExpr):
        out.extend(_iter_expr_calls(expr.left))
        out.extend(_iter_expr_calls(expr.right))
    elif isinstance(expr, JSObjectLiteral):
        for _, v in expr.entries:
            out.extend(_iter_expr_calls(v))
    elif isinstance(expr, JSArrayLiteral):
        for e in expr.elements:
            out.extend(_iter_expr_calls(e))
    elif isinstance(expr, JSTemplateLiteral):
        for p in expr.parts:
            if not isinstance(p, str):
                out.extend(_iter_expr_calls(p))
    elif isinstance(expr, JSArrowFunc):
        if isinstance(expr.body, list):
            for s in expr.body:
                for c in _iter_stmt_value_calls(s):
                    out.append(c)
        else:
            out.extend(_iter_expr_calls(expr.body))
    return out


def _iter_stmt_value_calls(stmt: JSStmt) -> list[JSCallExpr]:
    if isinstance(stmt, (JSVarDecl, JSDestructVarDecl)):
        return _iter_expr_calls(stmt.init)
    if isinstance(stmt, JSReturnStmt):
        return _iter_expr_calls(stmt.value)
    if isinstance(stmt, JSExprStmt):
        if isinstance(stmt.expr, JSCallExpr):
            out: list[JSCallExpr] = []
            for a in stmt.expr.args:
                out.extend(_iter_expr_calls(a))
            if isinstance(stmt.expr.callee, JSMemberExpr) and stmt.expr.callee.prop in ("then", "catch", "finally"):
                out.extend(_iter_expr_calls(stmt.expr.callee.obj))
            return out
        return _iter_expr_calls(stmt.expr)
    if isinstance(stmt, JSIfStmt):
        out = _iter_expr_calls(stmt.test)
        for s in (*stmt.consequent, *stmt.alternate):
            out.extend(_iter_stmt_value_calls(s))
        return out
    return []


def _contains_async_unsupported(node: Any) -> bool:
    if isinstance(node, (JSUnsupportedExpr, JSUnsupportedStmt)):
        reason = node.reason.lower()
        return "await" in reason or "async" in reason
    if isinstance(node, list):
        return any(_contains_async_unsupported(x) for x in node)
    if isinstance(node, (JSVarDecl, JSDestructVarDecl)):
        return _contains_async_unsupported(node.init)
    if isinstance(node, JSExprStmt):
        return _contains_async_unsupported(node.expr)
    if isinstance(node, JSIfStmt):
        return (
            _contains_async_unsupported(node.test)
            or _contains_async_unsupported(node.consequent)
            or _contains_async_unsupported(node.alternate)
        )
    if isinstance(node, JSReturnStmt):
        return _contains_async_unsupported(node.value)
    if isinstance(node, JSCallExpr):
        return _contains_async_unsupported(node.callee) or any(
            _contains_async_unsupported(a) for a in node.args
        )
    return False


def _infer_arg_type(
    arg: JSExpr,
    value_env: dict[str, IRType],
    struct_registry: StructRegistry,
) -> IRType:
    if isinstance(arg, JSLiteral):
        if arg.kind == "string":
            return IRType.string()
        if arg.kind == "bool":
            return IRType.bool()
        if arg.kind == "int":
            return IRType.int()
        if arg.kind == "float":
            return IRType.float()
        if arg.kind == "null":
            return IRType("null")
        if arg.kind == "undefined":
            return IRType("undefined")
    if isinstance(arg, JSTemplateLiteral):
        return IRType.string()
    if isinstance(arg, JSIdent):
        return value_env.get(arg.name, IRType.unknown())
    if isinstance(arg, JSMemberExpr) and isinstance(arg.obj, JSIdent) and not arg.computed:
        base = value_env.get(arg.obj.name, IRType.unknown())
        if base.kind == "struct" and base.struct_name:
            st = struct_registry.get(base.struct_name)
            if st is not None:
                for f in st.fields:
                    if f.name == arg.prop:
                        return f.field_type
        if base.kind in ("list", "string") and arg.prop == "length":
            return IRType.int()
    if isinstance(arg, JSBinaryExpr):
        if arg.op in ("===", "!==", "==", "!=", "<", "<=", ">", ">=", "&&", "||"):
            return IRType.bool()
        lt = _infer_arg_type(arg.left, value_env, struct_registry)
        rt = _infer_arg_type(arg.right, value_env, struct_registry)
        if arg.op == "+" and (lt.kind == "string" or rt.kind == "string"):
            return IRType.string()
        if lt.kind == "float" or rt.kind == "float":
            return IRType.float()
        if lt.kind == "int" and rt.kind == "int":
            return IRType.int()
    if isinstance(arg, JSUnaryExpr):
        if arg.op == "!":
            return IRType.bool()
        return _infer_arg_type(arg.arg, value_env, struct_registry)
    if isinstance(arg, JSTernaryExpr):
        ct = _infer_arg_type(arg.consequent, value_env, struct_registry)
        at = _infer_arg_type(arg.alternate, value_env, struct_registry)
        if ct == at:
            return ct
    return IRType.unknown()


def classify_boundary(
    model: ReactAppModel,
    types: ReactTypes,
    struct_registry: StructRegistry,
) -> BoundaryPlan:
    """Classify the root component's UI-local, external input, external action, and unsupported boundaries."""
    plan = BoundaryPlan()
    root_name = model.root_component
    if not root_name or root_name not in model.components:
        return plan

    comp = model.components[root_name]
    module_id = comp.span.file if comp.span is not None else model.entry_module

    # Track names already owned by the root component.
    occupied_slint: dict[str, str] = {}
    value_env: dict[str, IRType] = {}

    def _occupy(raw: str, desc: str) -> None:
        occupied_slint.setdefault(_to_kebab_ident(raw), desc)

    for c_name in model.module_constants:
        _occupy(c_name, f"constant '{c_name}'")

    for hook in comp.state_hooks:
        st_type = types.states.get((comp.name, hook.state_name), hook.type_hint or IRType.unknown())
        value_env[hook.state_name] = st_type
        plan.classifications[hook.state_name] = "ui_local"
        _occupy(hook.state_name, f"state '{hook.state_name}'")

    for rh in comp.reducer_hooks:
        plan.classifications[rh.state_name] = "ui_local"
        _occupy(rh.state_name, f"state '{rh.state_name}'")

    for stmt in comp.local_stmts:
        if isinstance(stmt, JSVarDecl):
            _occupy(stmt.name, f"local '{stmt.name}'")
        elif isinstance(stmt, JSDestructVarDecl):
            for nm in pattern_names(stmt.pattern):
                _occupy(nm, f"local '{nm}'")

    for h_name in comp.helpers:
        _occupy(h_name, f"helper '{h_name}'")

    # 1. Root component props and callbacks.
    for pp in comp.params:
        if pp.is_children:
            continue
        key = (comp.name, pp.name)
        sig = types.callbacks.get(key)
        if sig is not None:
            if any(not struct_registry.is_resolved(t) for t in sig.params) or (
                sig.result is not None and not struct_registry.is_resolved(sig.result)
            ):
                plan.classifications[pp.name] = "unsupported"
                _diag(
                    plan.diagnostics,
                    f"interface: unresolved type for callback '{pp.name}' on '<{comp.name}>'",
                    pp.span,
                )
                continue
            if sig.result is not None and sig.result.kind != "void":
                plan.classifications[pp.name] = "unsupported"
                _diag(
                    plan.diagnostics,
                    f"interface: callback '{pp.name}' returns '{sig.result}'; returning callbacks are unsupported",
                    pp.span,
                )
                continue
            slint_nm = _to_kebab_ident(pp.name)
            optional = key in types.optional_callbacks
            plan.classifications[pp.name] = "external_action"
            plan.actions.append(
                ExternalAction(
                    name=pp.name,
                    slint_name=slint_nm,
                    param_types=tuple(sig.params),
                    span=pp.span,
                    optional=optional,
                    from_prop=True,
                )
            )
            occupied_slint[slint_nm] = f"callback '{pp.name}'"
            if optional:
                occupied_slint[f"connected-{slint_nm}"] = f"optional callback presence for '{pp.name}'"
            continue

        p_type = types.props.get(key, IRType.unknown())
        if not struct_registry.is_resolved(p_type):
            plan.classifications[pp.name] = "unsupported"
            _diag(
                plan.diagnostics,
                f"interface: unresolved type for input '{pp.name}' on '<{comp.name}>'",
                pp.span,
            )
            continue
        slint_nm = _to_kebab_ident(pp.name)
        plan.classifications[pp.name] = "external_input"
        plan.inputs.append(
            ExternalInput(
                name=pp.name,
                slint_name=slint_nm,
                value_type=p_type,
                span=pp.span,
                from_prop=True,
            )
        )
        occupied_slint[slint_nm] = f"input '{pp.name}'"
        if not pp.from_object:
            value_env[pp.local_name] = p_type

    # 2. Scan event handlers (and component-local helpers) for opaque external action calls.
    shadowed = (
        {h.state_name for h in comp.state_hooks}
        | {h.setter_name for h in comp.state_hooks}
        | {h.state_name for h in comp.reducer_hooks}
        | {h.dispatch_name for h in comp.reducer_hooks}
        | {p.local_name for p in comp.params if not p.from_object}
        | set(comp.helpers.keys())
    )
    if comp.props_object_name:
        shadowed.add(comp.props_object_name)

    handlers: list[tuple[str, JSExpr, SourceSpan | None]] = []
    for br in comp.returns:
        handlers.extend(_iter_event_handlers(br.value))
    for h_name, h_fn in comp.helpers.items():
        if isinstance(h_fn, (JSArrowFunc, JSFuncDecl)):
            handlers.append((h_name, h_fn, h_fn.span))

    candidates: dict[tuple[str, str | None], list[tuple[tuple[IRType, ...], SourceSpan | None, str]]] = {}

    def _reject_handler(handler_span: SourceSpan | None, msg: str, diag_span: SourceSpan | None = None) -> None:
        if handler_span is not None:
            plan.rejected_handlers[handler_span] = msg
        _diag(plan.diagnostics, msg, diag_span or handler_span)

    def _scan_handler_body(
        stmts: list[JSStmt],
        handler_span: SourceSpan | None,
        local_env: dict[str, IRType],
        handler_candidates: list[tuple[tuple[str, str | None], tuple[IRType, ...], SourceSpan | None, str]],
        *,
        in_unsafe_ctx: bool = False,
    ) -> tuple[bool, bool, str | None]:
        """Return (aborted, ends_with_external, last_external_label)."""
        if _contains_async_unsupported(stmts):
            _reject_handler(handler_span, "interface: asynchronous/result-dependent handler unsupported")
            return True, False, None

        for st in stmts:
            for vcall in _iter_stmt_value_calls(st):
                parts = _callee_parts(vcall.callee)
                if parts is None:
                    continue
                kind, label = _classify_callee(parts, model, module_id, shadowed)
                if kind == "opaque":
                    _reject_handler(
                        handler_span,
                        f"interface: asynchronous/result-dependent handler unsupported for '{label}()'",
                        vcall.span,
                    )
                    return True, False, None
                if kind == "package":
                    plan.classifications[label] = "unsupported"
                    _diag(plan.diagnostics, f"interface: package import '{label}' has no source evidence; not extracted", vcall.span)
                elif kind == "ui":
                    plan.classifications[label] = "unsupported"
                    _diag(plan.diagnostics, f"interface: '{label}()' uses browser UI APIs; not extracted", vcall.span)

        saw_external = False
        last_ext_label: str | None = None
        for st in stmts:
            if saw_external:
                _reject_handler(
                    handler_span,
                    f"interface: effects after external action '{last_ext_label}()' cannot preserve failure semantics",
                    getattr(st, "span", handler_span),
                )
                return True, False, None

            if isinstance(st, (JSTryStmt, JSForOfStmt)):
                inner = (
                    st.body
                    if isinstance(st, JSForOfStmt)
                    else (*st.try_body, *(st.catch_body or ()), *(st.finally_body or ()))
                )
                aborted, _, _ = _scan_handler_body(
                    list(inner), handler_span, dict(local_env), handler_candidates, in_unsafe_ctx=True
                )
                if aborted:
                    return True, False, None
                continue

            if isinstance(st, JSIfStmt):
                ab_t, ext_t, lbl_t = _scan_handler_body(
                    st.consequent, handler_span, dict(local_env), handler_candidates, in_unsafe_ctx=in_unsafe_ctx
                )
                if ab_t:
                    return True, False, None
                ab_a, ext_a, lbl_a = _scan_handler_body(
                    st.alternate, handler_span, dict(local_env), handler_candidates, in_unsafe_ctx=in_unsafe_ctx
                )
                if ab_a:
                    return True, False, None
                if ext_t or ext_a:
                    saw_external = True
                    last_ext_label = lbl_t if ext_t else lbl_a
                continue

            if isinstance(st, JSVarDecl) and st.init is not None:
                inferred = _infer_arg_type(st.init, local_env, struct_registry)
                if struct_registry.is_resolved(inferred):
                    local_env[st.name] = inferred
                continue

            if isinstance(st, JSExprStmt) and isinstance(st.expr, JSCallExpr):
                call = st.expr
                parts = _callee_parts(call.callee)
                if parts is None:
                    continue
                kind, label = _classify_callee(parts, model, module_id, shadowed)
                if kind == "package":
                    plan.classifications[label] = "unsupported"
                    _diag(plan.diagnostics, f"interface: package import '{label}' has no source evidence; not extracted", call.span)
                    continue
                if kind == "ui":
                    plan.classifications[label] = "unsupported"
                    _diag(plan.diagnostics, f"interface: '{label}()' uses browser UI APIs; not extracted", call.span)
                    continue
                if kind != "opaque":
                    continue
                if in_unsafe_ctx:
                    _reject_handler(
                        handler_span,
                        f"interface: external action '{label}()' inside try/catch or loop is unsupported",
                        call.span,
                    )
                    return True, False, None

                arg_types = tuple(_infer_arg_type(a, local_env, struct_registry) for a in call.args)
                scope = model.function_modules.get(module_id or "")
                if scope is not None:
                    target = resolve_binding(model.function_modules, module_id or "", parts[0], parts[1])
                    if target is not None:
                        t_fn = model.function_modules[target[0]].functions.get(target[1])
                        if t_fn is not None and t_fn.param_types:
                            merged = []
                            for idx, inferred_t in enumerate(arg_types):
                                hinted = t_fn.param_types[idx] if idx < len(t_fn.param_types) else None
                                if hinted is not None and _is_valid_external_type(hinted, struct_registry):
                                    merged.append(hinted)
                                else:
                                    merged.append(inferred_t)
                            arg_types = tuple(merged)

                handler_candidates.append((parts, arg_types, call.span, label))
                saw_external = True
                last_ext_label = label

        return False, saw_external, last_ext_label

    for _, h_expr, h_span in handlers:
        if isinstance(h_expr, JSUnsupportedExpr) and (
            "async" in h_expr.reason.lower() or "await" in h_expr.reason.lower()
        ):
            _reject_handler(h_span, "interface: asynchronous/result-dependent handler unsupported")
            continue
        if isinstance(h_expr, JSIdent):
            if h_expr.name in comp.helpers:
                continue
            parts = _callee_parts(h_expr)
            if parts is not None:
                kind, label = _classify_callee(parts, model, module_id, shadowed)
                if kind == "opaque":
                    candidates.setdefault(parts, []).append(((), h_span, label))
                elif kind == "package":
                    plan.classifications[label] = "unsupported"
                    _diag(plan.diagnostics, f"interface: package import '{label}' has no source evidence; not extracted", h_span)
                elif kind == "ui":
                    plan.classifications[label] = "unsupported"
                    _diag(plan.diagnostics, f"interface: '{label}()' uses browser UI APIs; not extracted", h_span)
            continue
        if isinstance(h_expr, (JSArrowFunc, JSFuncDecl)):
            body = h_expr.body if isinstance(h_expr.body, list) else [JSExprStmt(h_expr.body, h_expr.span)]
            h_cands: list[tuple[tuple[str, str | None], tuple[IRType, ...], SourceSpan | None, str]] = []
            aborted, _, _ = _scan_handler_body(body, h_span, dict(value_env), h_cands)
            if not aborted:
                for parts, arg_types, c_span, label in h_cands:
                    candidates.setdefault(parts, []).append((arg_types, c_span, label))

    # Also check component-level opaque imported values (diagnose if unresolved).
    scope = model.function_modules.get(module_id or "")
    if scope is not None:
        for local_nm in sorted(scope.imports):
            if local_nm in shadowed:
                continue
            target = resolve_binding(model.function_modules, module_id or "", local_nm)
            if target is None:
                continue
            t_mod, t_sym = target
            t_scope = model.function_modules.get(t_mod)
            if t_scope is not None and t_sym in t_scope.mutable:
                plan.classifications[local_nm] = "unsupported"
                _diag(
                    plan.diagnostics,
                    f"interface: unresolved type for imported value '{local_nm}'",
                    comp.span,
                )

    # 3. Validate candidate external actions: valid resolved types, consistent arity/types, no collisions.
    for parts, calls in candidates.items():
        local_name, member_name = parts
        raw_name = member_name or local_name
        slint_nm = _to_kebab_ident(raw_name, fallback="action")
        label = f"{local_name}.{member_name}" if member_name else local_name
        first_span = calls[0][1]

        first_types = calls[0][0]
        if any(not _is_valid_external_type(t, struct_registry) for t in first_types):
            plan.classifications[label] = "unsupported"
            _diag(
                plan.diagnostics,
                f"interface: unresolved type for external action '{label}'",
                first_span,
            )
            continue

        conflict = False
        for sig_t, sp, _ in calls[1:]:
            if sig_t != first_types:
                plan.classifications[label] = "unsupported"
                _diag(
                    plan.diagnostics,
                    f"interface: conflicting argument types for external action '{label}'",
                    sp,
                )
                conflict = True
                break
        if conflict:
            continue

        if _norm_ident_key(slint_nm) in _SLINT_RESERVED_KEYS:
            plan.classifications[label] = "unsupported"
            _diag(
                plan.diagnostics,
                f"interface: name collision for '{slint_nm}' (external action '{label}' conflicts with Slint reserved name)",
                first_span,
            )
            continue

        if slint_nm in occupied_slint:
            plan.classifications[label] = "unsupported"
            _diag(
                plan.diagnostics,
                f"interface: name collision for '{slint_nm}' (external action '{label}' conflicts with {occupied_slint[slint_nm]})",
                first_span,
            )
            continue

        action = ExternalAction(
            name=raw_name,
            slint_name=slint_nm,
            param_types=first_types,
            span=first_span,
            optional=False,
            from_prop=False,
            local_name=local_name,
            member_name=member_name,
        )
        plan.classifications[label] = "external_action"
        plan.actions.append(action)
        plan.action_by_callee[parts] = action
        plan.external_action_callees.add(parts)
        occupied_slint[slint_nm] = f"external action '{label}'"

    return plan


def format_interface_summary(ir_doc: Any, plan: BoundaryPlan | None = None) -> str:
    """Format a concise terminal summary of the extracted Slint interface and boundary diagnostics."""
    lines: list[str] = ["Extracted interface:"]

    def _fmt_type(t: IRType) -> str:
        if t.kind == "list" and t.element_type is not None:
            return f"[{_fmt_type(t.element_type)}]"
        if t.kind == "struct" and t.struct_name:
            return t.struct_name
        return str(t)

    props = [p for p in ir_doc.props if p.origin == "interface" or p.name.startswith("#connected-")]
    if props:
        lines.append("  Properties:")
        for p in props:
            lines.append(f"    in property <{_fmt_type(p.value_type)}> {_to_kebab_ident(p.name)}")
    else:
        lines.append("  Properties: (none)")

    cbs = list(ir_doc.callbacks)
    if cbs:
        lines.append("  Callbacks:")
        for cb in cbs:
            args = ", ".join(_fmt_type(t) for t in cb.param_types)
            suffix = ""
            if plan is not None:
                match = next((a for a in plan.actions if a.name == cb.name), None)
                if match is not None and match.optional:
                    suffix = f"  (optional; presence: connected-{_to_kebab_ident(cb.name)})"
            lines.append(f"    callback {_to_kebab_ident(cb.name)}({args}){suffix}")
    else:
        lines.append("  Callbacks: (none)")

    if plan is not None and plan.diagnostics:
        lines.append("  Interface diagnostics:")
        for d in plan.diagnostics:
            lines.append(f"    {d.level}: {d.message}")

    return "\n".join(lines)


def format_slint_interface_summary(slint_doc: Any, ir_doc: Any) -> str:
    """Format the terminal summary using the exact emitted Slint property and callback names."""
    lines: list[str] = ["Extracted interface:"]
    in_props = [p for p in slint_doc.property_decls if p.visibility == "in"]
    if in_props:
        lines.append("  Properties:")
        for p in in_props:
            lines.append(f"    in property <{p.slint_type}> {p.name}")
    else:
        lines.append("  Properties: (none)")

    if slint_doc.callbacks:
        lines.append("  Callbacks:")
        for cb_line in slint_doc.callbacks:
            lines.append(f"    {cb_line.rstrip(';')}")
    else:
        lines.append("  Callbacks: (none)")

    iface_diags = [d for d in ir_doc.diagnostics if d.message.startswith("interface:")]
    if iface_diags:
        lines.append("  Interface diagnostics:")
        for d in iface_diags:
            lines.append(f"    {d.level}: {d.message}")

    return "\n".join(lines)
