from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

from bs4 import BeautifulSoup

from ..assets import is_remote_url, resolve_web_asset
from ..ir import Diagnostic
from ..javascript.function_reads import literal_data, scalar_reader
from ..javascript.module_scope import ModuleScope
from ..javascript.script_ast import (
    JSArrayLiteral,
    JSArrayPattern,
    JSArrowFunc,
    JSAssignExpr,
    JSBinaryExpr,
    JSCallExpr,
    JSDestructVarDecl,
    JSExpr,
    JSExprStmt,
    JSExportDecl,
    JSFuncDecl,
    JSIdent,
    JSImportDecl,
    JSIfStmt,
    JSLetExpr,
    JSLiteral,
    JSMemberExpr,
    JSObjectLiteral,
    JSObjectPattern,
    JSReturnStmt,
    JSSpreadElement,
    JSStmt,
    JSSwitchCase,
    JSSwitchStmt,
    JSTemplateLiteral,
    JSTernaryExpr,
    JSUnaryExpr,
    JSUpdateExpr,
    JSVarDecl,
    SourceSpan,
    _node_text,
    _span_of,
)
from .memo_model import statement_names
from .bundle_temporaries import _descendants, fold_inlined_temporaries
from .react_ast import (
    ReactAppModel,
    ReactChild,
    ReactComponentDef,
    ReactElementNode,
    ReactExpr,
    ReactExprChild,
    ReactFragmentNode,
    ReactPropParam,
    ReactReturnBranch,
    ReactStateHook,
    ReactTextNode,
)
from .tsx_parser import _TSXConverter, _load_parser_for_suffix, _try_extract_component_def

_MUTATING_METHODS = frozenset(
    {
        "push",
        "pop",
        "shift",
        "unshift",
        "splice",
        "sort",
        "reverse",
        "fill",
        "copyWithin",
        "set",
        "add",
        "delete",
        "clear",
    }
)
_PURE_READ_METHODS = frozenset(
    {"map", "includes", "indexOf", "lastIndexOf", "join", "slice", "find", "some", "every", "length"}
)
_REACT_HOOK_NAMES = frozenset(
    {
        "useState",
        "useLayoutEffect",
        "useInsertionEffect",
        "useRef",
        "useContext",
        "useReducer",
        "useCallback",
        "useId",
        "useTransition",
        "useDeferredValue",
        "useSyncExternalStore",
    }
)


@dataclass
class _RuntimeInfo:
    wrapper_helpers: set[str]
    react_ns: set[str]
    react_dom_ns: set[str]
    jsx_ns: set[str]
    all_runtime_vars: set[str]
    hook_ns: set[str]
    hook_aliases: dict[str, set[str]]


def _ast_contains_modulepreload_markers(node: Any) -> bool:
    has_mp = False
    has_rel = False
    has_ce = False

    def _walk(n: Any) -> None:
        nonlocal has_mp, has_rel, has_ce
        if has_mp and has_rel and has_ce:
            return
        if n.type == "string":
            raw = _node_text(n)
            if raw.strip("'\"`") == "modulepreload":
                has_mp = True
        elif n.type == "template_string":
            raw = _node_text(n)
            if raw.strip("`") == "modulepreload":
                has_mp = True
        elif n.type == "member_expression":
            prop = n.child_by_field_name("property")
            if prop is not None:
                p_txt = _node_text(prop)
                if p_txt == "relList":
                    has_rel = True
                elif p_txt == "createElement":
                    has_ce = True
        for ch in n.named_children:
            _walk(ch)

    _walk(node)
    return has_mp and has_rel and has_ce


def _is_modulepreload_polyfill(stmt_node: Any, raw_text: str) -> bool:
    if stmt_node.type != "expression_statement":
        return False
    inner = _unwrap_parens(next((c for c in stmt_node.named_children if c.type != "comment"), None))
    if inner is None or inner.type != "call_expression":
        return False
    args = inner.child_by_field_name("arguments")
    if args is not None and any(c.type != "comment" for c in args.named_children):
        return False
    callee = _unwrap_parens(inner.child_by_field_name("function"))
    if callee is None or callee.type not in ("function_expression", "arrow_function"):
        return False
    return _ast_contains_modulepreload_markers(callee)


def _is_cjs_wrapper_helper(init_node: Any, raw_text: str) -> bool:
    fn = _unwrap_parens(init_node)
    if fn is None or fn.type not in ("arrow_function", "function_expression"):
        return False
    if len(raw_text) >= 260:
        return False
    params_node = fn.child_by_field_name("parameters")
    if params_node is not None:
        param_count = len([c for c in params_node.named_children if c.type != "comment"])
        if param_count < 1 or param_count > 2:
            return False
    body = _unwrap_parens(fn.child_by_field_name("body"))
    if body is None:
        return False
    # Must return a 0-arg lazy thunk function.
    returned_thunk: Any | None = None
    if body.type in ("arrow_function", "function_expression"):
        returned_thunk = body
    elif body.type == "statement_block":
        for ch in body.named_children:
            if ch.type == "return_statement" and ch.named_children:
                cand = _unwrap_parens(ch.named_children[0])
                if cand is not None and cand.type in ("arrow_function", "function_expression"):
                    returned_thunk = cand
                    break
    if returned_thunk is None:
        return False
    rt_params = returned_thunk.child_by_field_name("parameters")
    if rt_params is not None and any(c.type != "comment" for c in rt_params.named_children):
        return False
    # Must allocate `{ exports: {} }` and access `.exports`.
    has_exports_obj = False
    has_exports_member = False

    def _walk(n: Any) -> None:
        nonlocal has_exports_obj, has_exports_member
        if n.type == "object":
            for pair in n.named_children:
                if pair.type == "pair":
                    k = pair.child_by_field_name("key")
                    if k is not None and _node_text(k).strip("'\"") == "exports":
                        has_exports_obj = True
        elif n.type == "member_expression":
            prop = n.child_by_field_name("property")
            if prop is not None and _node_text(prop) == "exports":
                has_exports_member = True
        for ch in n.named_children:
            _walk(ch)

    _walk(returned_thunk)
    return has_exports_obj and has_exports_member


def _unwrap_parens(node: Any) -> Any:
    while node is not None and node.type == "parenthesized_expression":
        inner = next((c for c in node.named_children if c.type != "comment"), None)
        if inner is None:
            break
        node = inner
    return node


def _collect_local_decls_in_block(block_node: Any) -> set[str]:
    names: set[str] = set()
    if block_node is None:
        return names

    def _walk(n: Any, is_root: bool = False) -> None:
        if not is_root and n.type in ("function_declaration", "function_expression", "arrow_function"):
            if n.type == "function_declaration":
                nm = n.child_by_field_name("name")
                if nm is not None:
                    names.add(_node_text(nm))
            return
        if n.type == "variable_declarator":
            nm = n.child_by_field_name("name")
            if nm is not None and nm.type == "identifier":
                names.add(_node_text(nm))
        for ch in n.named_children:
            _walk(ch, False)

    _walk(block_node, True)
    return names


def _extract_exports_call_target(thunk_call_node: Any, declarator_names: set[str]) -> str | None:
    """For `W((e, mod) => { ... mod.exports = target(); })`, return `target` if it's an unshadowed 0-arg call."""
    args_node = thunk_call_node.child_by_field_name("arguments")
    if args_node is None or not args_node.named_children:
        return None
    fn = _unwrap_parens(args_node.named_children[0])
    if fn.type not in ("arrow_function", "function_expression"):
        return None
    params_node = fn.child_by_field_name("parameters")
    mod_param: str | None = None
    param_names: set[str] = set()
    if params_node is not None:
        for i, p in enumerate(params_node.named_children):
            if p.type == "identifier":
                pn = _node_text(p)
                param_names.add(pn)
                if i == 1:
                    mod_param = pn
    if mod_param is None:
        return None
    body = fn.child_by_field_name("body")
    if body is None:
        return None
    shadowed = param_names | _collect_local_decls_in_block(body)
    found: list[str] = []

    def _walk(n: Any) -> None:
        if n.type in ("function_declaration", "function_expression", "arrow_function"):
            return
        if n.type == "assignment_expression":
            left = n.child_by_field_name("left")
            right = n.child_by_field_name("right")
            if (
                left is not None
                and left.type == "member_expression"
                and right is not None
                and right.type == "call_expression"
            ):
                obj = left.child_by_field_name("object")
                prop = left.child_by_field_name("property")
                callee = right.child_by_field_name("function")
                r_args = right.child_by_field_name("arguments")
                zero_args = r_args is None or not any(c.type != "comment" for c in r_args.named_children)
                if (
                    zero_args
                    and obj is not None
                    and obj.type == "identifier"
                    and _node_text(obj) == mod_param
                    and prop is not None
                    and _node_text(prop) == "exports"
                    and callee is not None
                    and callee.type == "identifier"
                ):
                    nm = _node_text(callee)
                    if nm in declarator_names and nm not in shadowed:
                        found.append(nm)
        for ch in n.named_children:
            _walk(ch)

    _walk(body)
    return found[-1] if len(found) == 1 else None


def _inspect_cjs_thunk_exports(thunk_call_node: Any) -> tuple[set[str], set[str]]:
    """Return (exported_props, symbol_for_args) found at a CJS thunk's module top level."""
    exported_props: set[str] = set()
    symbol_for_args: set[str] = set()
    args_node = thunk_call_node.child_by_field_name("arguments")
    if args_node is None or not args_node.named_children:
        return exported_props, symbol_for_args
    fn = _unwrap_parens(args_node.named_children[0])
    if fn is None or fn.type not in ("arrow_function", "function_expression"):
        return exported_props, symbol_for_args
    params_node = fn.child_by_field_name("parameters")
    exports_param: str | None = None
    if params_node is not None and params_node.named_children:
        p0 = params_node.named_children[0]
        if p0.type == "identifier":
            exports_param = _node_text(p0)
    elif fn.type == "arrow_function":
        p_single = fn.child_by_field_name("parameter")
        if p_single is not None and p_single.type == "identifier":
            exports_param = _node_text(p_single)
    body = fn.child_by_field_name("body")
    if body is None:
        return exported_props, symbol_for_args

    def _walk(n: Any) -> None:
        # STOP at nested function boundaries so shadowed inner params cannot false-match.
        if n.type in ("function_declaration", "function_expression", "arrow_function"):
            return
        if exports_param is not None and n.type == "assignment_expression":
            left = n.child_by_field_name("left")
            if left is not None and left.type == "member_expression":
                obj = left.child_by_field_name("object")
                prop = left.child_by_field_name("property")
                if (
                    obj is not None
                    and obj.type == "identifier"
                    and _node_text(obj) == exports_param
                    and prop is not None
                ):
                    exported_props.add(_node_text(prop))
        elif n.type == "call_expression":
            callee = n.child_by_field_name("function")
            c_args = n.child_by_field_name("arguments")
            if callee is not None and callee.type == "member_expression" and c_args is not None:
                c_obj = callee.child_by_field_name("object")
                c_prop = callee.child_by_field_name("property")
                if (
                    c_obj is not None
                    and c_obj.type == "identifier"
                    and _node_text(c_obj) == "Symbol"
                    and c_prop is not None
                    and _node_text(c_prop) == "for"
                ):
                    named_args = [c for c in c_args.named_children if c.type != "comment"]
                    if len(named_args) == 1 and named_args[0].type in ("string", "template_string"):
                        symbol_for_args.add(_node_text(named_args[0]).strip("'\"`"))
        for ch in n.named_children:
            _walk(ch)

    _walk(body)
    return exported_props, symbol_for_args


def _collect_thunk_header_deps(thunk_call_node: Any, cjs_thunk_names: set[str]) -> set[str]:
    """Collect unshadowed 0-arg CJS thunk calls at module top-level inside a thunk body."""
    deps: set[str] = set()
    args_node = thunk_call_node.child_by_field_name("arguments")
    if args_node is None or not args_node.named_children:
        return deps
    fn = _unwrap_parens(args_node.named_children[0])
    if fn.type not in ("arrow_function", "function_expression"):
        return deps
    body = fn.child_by_field_name("body")
    if body is None or body.type != "statement_block":
        return deps
    param_names: set[str] = set()
    params_node = fn.child_by_field_name("parameters")
    if params_node is not None:
        for p in params_node.named_children:
            if p.type == "identifier":
                param_names.add(_node_text(p))
    shadowed = param_names | _collect_local_decls_in_block(body)

    def _walk_top(n: Any) -> None:
        if n.type in ("function_declaration", "function_expression", "arrow_function"):
            return
        if n.type == "call_expression":
            callee = n.child_by_field_name("function")
            c_args = n.child_by_field_name("arguments")
            zero_args = c_args is None or not any(c.type != "comment" for c in c_args.named_children)
            if zero_args and callee is not None and callee.type == "identifier":
                nm = _node_text(callee)
                if nm in cjs_thunk_names and nm not in shadowed:
                    deps.add(nm)
        for ch in n.named_children:
            _walk_top(ch)

    _walk_top(body)
    return deps


def _is_zero_arg_call_to(call_node: Any, target_names: set[str]) -> str | None:
    if call_node is None or call_node.type != "call_expression":
        return None
    fn = call_node.child_by_field_name("function")
    if fn is None or fn.type != "identifier":
        return None
    fn_name = _node_text(fn)
    if fn_name not in target_names:
        return None
    c_args = call_node.child_by_field_name("arguments")
    if c_args is not None and any(c.type != "comment" for c in c_args.named_children):
        return None
    return fn_name


def _has_namespace_wrapper_markers(node: Any) -> bool:
    """Recognize the CommonJS-to-ESM wrapper's default export setup."""
    node = _unwrap_parens(node)
    if node is None or node.type not in ("arrow_function", "function_expression"):
        return False
    markers = set()

    def visit(child):
        if child.type in ("identifier", "property_identifier", "string", "template_string"):
            markers.add(_node_text(child).strip("'\"`"))
        for nested in child.named_children:
            visit(nested)

    body = node.child_by_field_name("body")
    if body is None:
        return False
    visit(body)
    return {"__esModule", "default", "value", "enumerable"} <= markers


def _runtime_hook_aliases(declarators, react_ns):
    """Resolve memo and effect hooks through recognized bundler namespace wrappers."""
    hook_ns = set(react_ns)
    wrappers = {name for name, init in declarators.items() if _has_namespace_wrapper_markers(init)}
    for name, init in declarators.items():
        if init is None or init.type != "call_expression":
            continue
        callee = _unwrap_parens(init.child_by_field_name("function"))
        args = init.child_by_field_name("arguments")
        if callee is None or args is None:
            continue
        if callee.type == "identifier":
            is_wrapper = _node_text(callee) in wrappers
        else:
            is_wrapper = _has_namespace_wrapper_markers(callee)
        if not is_wrapper:
            continue
        values = [n for n in args.named_children if n.type != "comment"]
        if (
            len(values) in (1, 2)
            and (
                _is_zero_arg_call_to(values[0], react_ns)
                or values[0].type == "identifier" and _node_text(values[0]) in react_ns
            )
            and (len(values) == 1 or _node_text(values[1]) in {"0", "1", "true", "false"})
        ):
            hook_ns.add(name)
    aliases: dict[str, set[str]] = {"useMemo": set(), "useEffect": set()}
    for name, init in declarators.items():
        member = _unwrap_parens(init)
        if member is None or member.type != "member_expression":
            continue
        obj = member.child_by_field_name("object")
        prop = member.child_by_field_name("property")
        if obj is not None and obj.type == "identifier" and _node_text(obj) in hook_ns and prop is not None:
            method = _node_text(prop)
            if method in aliases:
                aliases[method].add(name)
    return hook_ns, aliases


def _fingerprint_runtimes(
    declarators: dict[str, Any],
    declarator_texts: dict[str, str],
    wrapper_helpers: set[str],
) -> _RuntimeInfo:
    """Classify minified CJS/ESM runtime bindings structurally via AST inspection."""
    raw_react: set[str] = set()
    raw_react_dom: set[str] = set()
    raw_jsx: set[str] = set()
    cjs_thunk_names: set[str] = set()

    for nm, init_node in declarators.items():
        if init_node is not None and init_node.type == "call_expression":
            fn = init_node.child_by_field_name("function")
            if fn is not None and fn.type == "identifier" and _node_text(fn) in wrapper_helpers:
                cjs_thunk_names.add(nm)

    thunk_deps: dict[str, set[str]] = {}
    exports_retarget: dict[str, str] = {}

    # ONLY inspect actual CJS wrapper thunks — never classify plain app strings/objects/functions.
    for nm in cjs_thunk_names:
        init_node = declarators[nm]
        exported_props, sym_args = _inspect_cjs_thunk_exports(init_node)
        has_elem_sym = bool(sym_args & {"react.transitional.element", "react.element"})
        is_react = has_elem_sym and "useState" in exported_props
        is_react_dom = "createRoot" in exported_props or "hydrateRoot" in exported_props
        is_jsx = has_elem_sym and bool(exported_props & {"jsx", "jsxs"})

        # Disjoint classification: skip ambiguous multi-role thunks safely.
        role_count = int(is_react) + int(is_react_dom) + int(is_jsx)
        if role_count == 1:
            if is_react:
                raw_react.add(nm)
            elif is_react_dom:
                raw_react_dom.add(nm)
            elif is_jsx:
                raw_jsx.add(nm)

        thunk_deps[nm] = _collect_thunk_header_deps(init_node, cjs_thunk_names)
        re_target = _extract_exports_call_target(init_node, cjs_thunk_names)
        if re_target is not None:
            exports_retarget[nm] = re_target

    # Propagate re-export wrappers (`n = W((e,m) => m.exports = t()); l = n();`).
    react_ns = set(raw_react)
    react_dom_ns = set(raw_react_dom)
    jsx_ns = set(raw_jsx)
    all_rt = set(wrapper_helpers) | react_ns | react_dom_ns | jsx_ns

    changed = True
    while changed:
        changed = False
        for nm, init_node in declarators.items():
            if init_node is None or init_node.type != "call_expression":
                continue
            # Direct 0-arg instantiation `l = n()` where n is a classified runtime thunk.
            if _is_zero_arg_call_to(init_node, react_ns) and nm not in react_ns:
                react_ns.add(nm)
                all_rt.add(nm)
                changed = True
            elif _is_zero_arg_call_to(init_node, react_dom_ns) and nm not in react_dom_ns:
                react_dom_ns.add(nm)
                all_rt.add(nm)
                changed = True
            elif _is_zero_arg_call_to(init_node, jsx_ns) and nm not in jsx_ns:
                jsx_ns.add(nm)
                all_rt.add(nm)
                changed = True
            # Re-export thunk `n = W((e,t) => { ... t.exports = r() })`
            elif nm in exports_retarget:
                only = exports_retarget[nm]
                if only in react_ns and nm not in react_ns:
                    react_ns.add(nm)
                    all_rt.add(nm)
                    changed = True
                elif only in react_dom_ns and nm not in react_dom_ns:
                    react_dom_ns.add(nm)
                    all_rt.add(nm)
                    changed = True
                elif only in jsx_ns and nm not in jsx_ns:
                    jsx_ns.add(nm)
                    all_rt.add(nm)
                    changed = True
            # Immediately invoked 0-arg wrapper `m = W((e,t) => { t.exports = p() })()`
            fn = init_node.child_by_field_name("function")
            c_args = init_node.child_by_field_name("arguments")
            outer_zero_args = c_args is None or not any(c.type != "comment" for c in c_args.named_children)
            if outer_zero_args and fn is not None and fn.type == "call_expression":
                inner_fn = fn.child_by_field_name("function")
                if inner_fn is not None and inner_fn.type == "identifier" and _node_text(inner_fn) in wrapper_helpers:
                    only = _extract_exports_call_target(fn, cjs_thunk_names)
                    if only is not None:
                        if only in react_ns and nm not in react_ns:
                            react_ns.add(nm)
                            all_rt.add(nm)
                            changed = True
                        elif only in react_dom_ns and nm not in react_dom_ns:
                            react_dom_ns.add(nm)
                            all_rt.add(nm)
                            changed = True
                        elif only in jsx_ns and nm not in jsx_ns:
                            jsx_ns.add(nm)
                            all_rt.add(nm)
                            changed = True

    # Pull in internal support thunks (e.g. scheduler, react-dom base) ONLY if they are
    # unshadowed CJS wrapper thunks referenced at module top-level by classified runtime thunks.
    queue = list(all_rt & set(thunk_deps.keys()))
    while queue:
        cur = queue.pop()
        for dep in thunk_deps.get(cur, set()):
            if dep in cjs_thunk_names and dep not in all_rt:
                all_rt.add(dep)
                queue.append(dep)

    hook_ns, hook_aliases = _runtime_hook_aliases(declarators, react_ns)
    return _RuntimeInfo(
        wrapper_helpers=wrapper_helpers,
        react_ns=react_ns,
        react_dom_ns=react_dom_ns,
        jsx_ns=jsx_ns,
        all_runtime_vars=all_rt | hook_ns | set().union(*hook_aliases.values()),
        hook_ns=hook_ns,
        hook_aliases=hook_aliases,
    )


def _collect_called_idents(node: Any | None, out: set[str]) -> None:
    if node is None:
        return
    if node.type == "call_expression":
        fn = node.child_by_field_name("function")
        if fn is not None and fn.type == "identifier":
            out.add(_node_text(fn))
    for ch in node.named_children:
        _collect_called_idents(ch, out)


# ---------------------------------------------------------------------------
# Effectively-constant analysis for top-level bundle `var` declarations
# ---------------------------------------------------------------------------


def _collect_idents_in_expr(expr: Any, out: set[str]) -> None:
    if isinstance(expr, JSIdent):
        out.add(expr.name)
    elif isinstance(expr, JSMemberExpr):
        _collect_idents_in_expr(expr.obj, out)
        if expr.index_expr is not None:
            _collect_idents_in_expr(expr.index_expr, out)
    elif isinstance(expr, JSCallExpr):
        _collect_idents_in_expr(expr.callee, out)
        for a in expr.args:
            _collect_idents_in_expr(a, out)
    elif isinstance(expr, JSBinaryExpr):
        _collect_idents_in_expr(expr.left, out)
        _collect_idents_in_expr(expr.right, out)
    elif isinstance(expr, JSLetExpr):
        _collect_idents_in_expr(expr.value, out)
        _collect_idents_in_expr(expr.body, out)
    elif isinstance(expr, JSUnaryExpr):
        _collect_idents_in_expr(expr.arg, out)
    elif isinstance(expr, JSUpdateExpr):
        _collect_idents_in_expr(expr.arg, out)
    elif isinstance(expr, JSAssignExpr):
        _collect_idents_in_expr(expr.left, out)
        _collect_idents_in_expr(expr.right, out)
    elif isinstance(expr, JSTernaryExpr):
        _collect_idents_in_expr(expr.test, out)
        _collect_idents_in_expr(expr.consequent, out)
        _collect_idents_in_expr(expr.alternate, out)
    elif isinstance(expr, JSTemplateLiteral):
        for p in expr.parts:
            if not isinstance(p, str):
                _collect_idents_in_expr(p, out)
    elif isinstance(expr, JSSpreadElement):
        _collect_idents_in_expr(expr.argument, out)
    elif isinstance(expr, JSArrayLiteral):
        for el in expr.elements:
            _collect_idents_in_expr(el, out)
    elif isinstance(expr, JSObjectLiteral):
        for _, v in expr.entries:
            _collect_idents_in_expr(v, out)
    elif isinstance(expr, JSArrowFunc):
        if isinstance(expr.body, list):
            for st in expr.body:
                _collect_idents_in_stmt(st, out)
        else:
            _collect_idents_in_expr(expr.body, out)
    elif isinstance(expr, ReactElementNode):
        for pv in expr.props.values():
            _collect_idents_in_expr(pv, out)
        if expr.key_expr is not None:
            _collect_idents_in_expr(expr.key_expr, out)
        for ch in expr.children:
            _collect_idents_in_child(ch, out)
    elif isinstance(expr, ReactFragmentNode):
        for ch in expr.children:
            _collect_idents_in_child(ch, out)


def _collect_idents_in_child(child: ReactChild | None, out: set[str]) -> None:
    if isinstance(child, ReactExprChild):
        _collect_idents_in_expr(child.expr, out)
    elif isinstance(child, (ReactElementNode, ReactFragmentNode)):
        _collect_idents_in_expr(child, out)


def _collect_idents_in_stmt(stmt: JSStmt, out: set[str]) -> None:
    if isinstance(stmt, JSVarDecl) and stmt.init is not None:
        _collect_idents_in_expr(stmt.init, out)
    elif isinstance(stmt, JSDestructVarDecl):
        _collect_idents_in_expr(stmt.init, out)
    elif isinstance(stmt, JSExprStmt):
        _collect_idents_in_expr(stmt.expr, out)
    elif isinstance(stmt, JSIfStmt):
        _collect_idents_in_expr(stmt.test, out)
        for s in stmt.consequent:
            _collect_idents_in_stmt(s, out)
        for s in stmt.alternate:
            _collect_idents_in_stmt(s, out)
    elif isinstance(stmt, JSReturnStmt) and stmt.value is not None:
        _collect_idents_in_expr(stmt.value, out)
    elif isinstance(stmt, JSFuncDecl):
        for s in stmt.body:
            _collect_idents_in_stmt(s, out)


def _root_ident_of(expr: Any) -> str | None:
    cur = expr
    while isinstance(cur, JSMemberExpr):
        cur = cur.obj
    return cur.name if isinstance(cur, JSIdent) else None


def _analyze_immutability(
    target_names: set[str],
    app_nodes: list[Any],
    *,
    literal_origins: set[str] | None = None,
    read_only_call: Callable[[JSCallExpr], bool] | None = None,
) -> dict[str, str]:
    """Return {var_name: violation_reason} for any mutated, aliased, or escaping binding.

    Rejects:
      - Direct reassignment (=, +=, ++, --)
      - Property/index writes (x.a = ..., x[0] = ..., delete x.a)
      - Mutating method calls (push, pop, splice, sort, reverse, ...)
      - Object.assign(x, ...) / Object.defineProperty(x, ...)
      - Aliases (`const a = x` or `const item = x[0]`): flagged conservatively if ambiguous
      - Escaping references (passed as arg to unknown fn or returned directly)
    """
    violations: dict[str, str] = {}
    tracked = set(target_names)
    aliases: dict[str, str] = {}  # alias -> origin
    shadowed: set[str] = set()

    def _origin(name: str) -> str | None:
        if name in tracked and name not in shadowed:
            return name
        return aliases.get(name)

    def _flag(name: str, reason: str) -> None:
        orig = _origin(name)
        if orig and orig not in violations:
            violations[orig] = reason

    def _visit_expr(expr: Any, *, allow_direct_read: bool = False) -> None:
        if isinstance(expr, JSAssignExpr):
            lhs_root = _root_ident_of(expr.left)
            if lhs_root is not None:
                if isinstance(expr.left, JSIdent):
                    _flag(lhs_root, "variable is reassigned")
                else:
                    _flag(lhs_root, "object/array property or element is mutated")
            _visit_expr(expr.right)
            return
        if isinstance(expr, JSUpdateExpr):
            lhs_root = _root_ident_of(expr.arg)
            if lhs_root is not None:
                _flag(lhs_root, "variable is mutated by ++/--")
            return
        if isinstance(expr, JSUnaryExpr) and expr.op == "delete":
            lhs_root = _root_ident_of(expr.arg)
            if lhs_root is not None:
                _flag(lhs_root, "property deleted from object/array")
            return
        if isinstance(expr, JSCallExpr):
            # Check Object.assign(x, ...) / Object.defineProperty(x, ...)
            if (
                isinstance(expr.callee, JSMemberExpr)
                and not expr.callee.computed
                and isinstance(expr.callee.obj, JSIdent)
                and expr.callee.obj.name == "Object"
                and expr.callee.prop in ("assign", "defineProperty", "defineProperties", "setPrototypeOf")
                and expr.args
            ):
                r = _root_ident_of(expr.args[0])
                if r is not None:
                    _flag(r, f"mutated via Object.{expr.callee.prop}()")
            # Check mutating vs pure method call `x.push(...)` vs `x.map(...)`.
            if isinstance(expr.callee, JSMemberExpr) and not expr.callee.computed:
                recv_root = _root_ident_of(expr.callee.obj)
                method = expr.callee.prop
                if recv_root is not None and _origin(recv_root) is not None:
                    if method in _MUTATING_METHODS:
                        _flag(recv_root, f"mutated via .{method}()")
                    elif method not in _PURE_READ_METHODS:
                        _flag(recv_root, f"unknown method .{method}() may mutate binding")
                else:
                    _visit_expr(expr.callee.obj)
            else:
                _visit_expr(expr.callee)
            for a in expr.args:
                if isinstance(a, JSIdent) and _origin(a.name) is not None:
                    if not (literal_origins and _origin(a.name) in literal_origins
                            and read_only_call is not None and read_only_call(expr)
                            and all(
                                literal_data(arg) or isinstance(arg, JSIdent) and _origin(arg.name) in literal_origins
                                for arg in expr.args
                            )):
                        _flag(a.name, "reference escapes via function argument")
                else:
                    _visit_expr(a)
            return
        if isinstance(expr, JSMemberExpr):
            _visit_expr(expr.obj, allow_direct_read=True)
            if expr.index_expr is not None:
                _visit_expr(expr.index_expr)
            return
        if isinstance(expr, JSBinaryExpr):
            _visit_expr(expr.left)
            _visit_expr(expr.right)
        elif isinstance(expr, JSLetExpr):
            _visit_expr(expr.value)
            _visit_expr(expr.body)
        elif isinstance(expr, JSUnaryExpr):
            _visit_expr(expr.arg)
        elif isinstance(expr, JSTernaryExpr):
            _visit_expr(expr.test)
            _visit_expr(expr.consequent)
            _visit_expr(expr.alternate)
        elif isinstance(expr, JSTemplateLiteral):
            for p in expr.parts:
                if not isinstance(p, str):
                    _visit_expr(p)
        elif isinstance(expr, JSSpreadElement):
            _visit_expr(expr.argument, allow_direct_read=True)
        elif isinstance(expr, JSArrayLiteral):
            for el in expr.elements:
                if isinstance(el, JSIdent) and _origin(el.name) is not None:
                    _flag(el.name, "reference escapes into array literal")
                else:
                    _visit_expr(el)
        elif isinstance(expr, JSObjectLiteral):
            for _, v in expr.entries:
                if isinstance(v, JSIdent) and _origin(v.name) is not None:
                    _flag(v.name, "reference escapes into object literal")
                else:
                    _visit_expr(v)
        elif isinstance(expr, JSArrowFunc):
            if isinstance(expr.body, list):
                for st in expr.body:
                    _visit_stmt(st)
            else:
                _visit_expr(expr.body)
        elif isinstance(expr, ReactElementNode):
            for pv in expr.props.values():
                # Asset / scalar prop reads on intrinsic elements do not mutate.
                _visit_expr(pv, allow_direct_read=True)
            if expr.key_expr is not None:
                _visit_expr(expr.key_expr, allow_direct_read=True)
            for ch in expr.children:
                _visit_child(ch)
        elif isinstance(expr, ReactFragmentNode):
            for ch in expr.children:
                _visit_child(ch)

    def _visit_child(ch: ReactChild | None) -> None:
        if isinstance(ch, ReactExprChild):
            _visit_expr(ch.expr)
        elif isinstance(ch, (ReactElementNode, ReactFragmentNode)):
            _visit_expr(ch)

    def _visit_stmt(st: JSStmt) -> None:
        if isinstance(st, JSVarDecl) and st.init is not None:
            r = _root_ident_of(st.init)
            if r is not None and _origin(r) is not None and (
                isinstance(st.init, JSIdent) or isinstance(st.init, JSMemberExpr)
            ):
                # Record alias conservatively and flag escaping alias!
                aliases[st.name] = _origin(r) or r
                _flag(r, f"aliased via '{st.name}'")
            else:
                _visit_expr(st.init)
        elif isinstance(st, JSDestructVarDecl):
            _visit_expr(st.init)
        elif isinstance(st, JSExprStmt):
            _visit_expr(st.expr)
        elif isinstance(st, JSIfStmt):
            _visit_expr(st.test)
            for s in st.consequent:
                _visit_stmt(s)
            for s in st.alternate:
                _visit_stmt(s)
        elif isinstance(st, JSReturnStmt) and st.value is not None:
            if isinstance(st.value, JSIdent) and _origin(st.value.name) is not None:
                _flag(st.value.name, "reference escapes via return value")
            else:
                _visit_expr(st.value)
        elif isinstance(st, JSFuncDecl):
            for s in st.body:
                _visit_stmt(s)

    for item in app_nodes:
        shadowed = set()
        aliases.clear()
        if isinstance(item, ReactComponentDef):
            shadowed = {p.local_name for p in item.params} | set(item.helpers)
            if item.props_object_name is not None:
                shadowed.add(item.props_object_name)
            for h in item.state_hooks:
                shadowed.update((h.state_name, h.setter_name))
            for h in item.reducer_hooks:
                shadowed.update((h.state_name, h.dispatch_name))
            for st in item.local_stmts:
                shadowed.update(statement_names(st))
            for h in item.state_hooks:
                _visit_expr(h.initial_expr)
            for h in item.reducer_hooks:
                _visit_expr(h.reducer)
                _visit_expr(h.initial_expr)
            for call in item.effect_calls:
                if call.args:
                    _visit_expr(call.args[0])
            for st in item.local_stmts:
                _visit_stmt(st)
            for fn in item.helpers.values():
                if isinstance(fn, JSFuncDecl):
                    for st in fn.body:
                        _visit_stmt(st)
                elif isinstance(fn.body, list):
                    for st in fn.body:
                        _visit_stmt(st)
                else:
                    _visit_expr(fn.body)
            for ret in item.returns:
                if ret.condition is not None:
                    _visit_expr(ret.condition)
                _visit_child(ret.value)
        else:
            _visit_child(item)

    return violations


# ---------------------------------------------------------------------------
# JSX factory call normalizer: jsx() / jsxs() / createElement() -> ReactChild
# ---------------------------------------------------------------------------


class _BundleNormalizer:
    def __init__(
        self,
        rt: _RuntimeInfo,
        top_funcs: dict[str, JSFuncDecl | JSArrowFunc],
        conv: _TSXConverter,
        diagnostics: list[Diagnostic],
    ):
        self.rt = rt
        self.top_funcs = top_funcs
        self.conv = conv
        self.diagnostics = diagnostics
        self.components: dict[str, ReactComponentDef] = {}
        self._inline_counter = 0

    def _is_ns_member(self, expr: JSExpr, ns_set: set[str], prop_names: set[str]) -> str | None:
        if (
            isinstance(expr, JSMemberExpr)
            and not expr.computed
            and isinstance(expr.obj, JSIdent)
            and expr.obj.name in ns_set
            and expr.prop in prop_names
        ):
            return expr.prop
        return None

    def _is_jsx_factory_call(self, expr: JSExpr) -> str | None:
        if not isinstance(expr, JSCallExpr):
            return None
        p = self._is_ns_member(expr.callee, self.rt.jsx_ns, {"jsx", "jsxs", "jsxDEV"})
        if p is not None:
            return p
        p2 = self._is_ns_member(expr.callee, self.rt.react_ns, {"createElement"})
        if p2 is not None:
            return p2
        return None

    def _rewrite_hook_expr(self, expr: JSExpr) -> JSExpr:
        """Convert `<react_ns>.useState(...)` -> `useState(...)` inside component bodies."""
        if isinstance(expr, JSCallExpr):
            hk = self._is_ns_member(expr.callee, self.rt.react_ns, _REACT_HOOK_NAMES)
            if hk is not None:
                return JSCallExpr(JSIdent(hk, expr.callee.span), [self._rewrite_hook_expr(a) for a in expr.args], expr.span)
            return JSCallExpr(
                self._rewrite_hook_expr(expr.callee),
                [self._rewrite_hook_expr(a) for a in expr.args],
                expr.span,
                optional=expr.optional,
                chain_boundary=expr.chain_boundary,
            )
        if isinstance(expr, JSArrowFunc):
            body: JSExpr | list[JSStmt]
            if isinstance(expr.body, list):
                body = [self._rewrite_stmt(s) for s in fold_inlined_temporaries(expr.body)]
            else:
                body = self._rewrite_expr_with_jsx(expr.body)
            return replace(expr, body=body)
        if isinstance(expr, JSMemberExpr):
            return JSMemberExpr(
                self._rewrite_hook_expr(expr.obj),
                expr.prop,
                expr.computed,
                expr.span,
                index_expr=(
                    self._rewrite_hook_expr(expr.index_expr)
                    if expr.index_expr is not None
                    else None
                ),
                optional=expr.optional,
                chain_boundary=expr.chain_boundary,
            )
        if isinstance(expr, JSSpreadElement):
            return JSSpreadElement(self._rewrite_hook_expr(expr.argument), expr.span)
        if isinstance(expr, JSObjectLiteral):
            return JSObjectLiteral(
                [(k, self._rewrite_hook_expr(v)) for k, v in expr.entries],
                expr.span,
            )
        if isinstance(expr, JSArrayLiteral):
            return replace(expr, elements=[self._rewrite_hook_expr(el) for el in expr.elements])
        return expr

    def _rewrite_expr_with_jsx(self, expr: JSExpr) -> ReactExpr:
        if isinstance(expr, JSCallExpr) and self._is_jsx_factory_call(expr) is not None:
            res = self.normalize_jsx_call(expr)
            if res is not None:
                return res
        if isinstance(expr, JSLetExpr):
            return replace(expr, value=self._rewrite_expr_with_jsx(expr.value),
                           body=self._rewrite_expr_with_jsx(expr.body))
        if isinstance(expr, JSCallExpr):
            hk = self._is_ns_member(expr.callee, self.rt.react_ns, _REACT_HOOK_NAMES)
            if hk is not None:
                return JSCallExpr(
                    JSIdent(hk, expr.callee.span),
                    [self._rewrite_expr_with_jsx(a) for a in expr.args],  # type: ignore[arg-type]
                    expr.span,
                )
            return JSCallExpr(
                self._rewrite_expr_with_jsx(expr.callee),  # type: ignore[arg-type]
                [self._rewrite_expr_with_jsx(a) for a in expr.args],  # type: ignore[arg-type]
                expr.span,
                optional=expr.optional,
                chain_boundary=expr.chain_boundary,
            )
        if isinstance(expr, JSTernaryExpr):
            return JSTernaryExpr(
                self._rewrite_expr_with_jsx(expr.test),  # type: ignore[arg-type]
                self._rewrite_expr_with_jsx(expr.consequent),  # type: ignore[arg-type]
                self._rewrite_expr_with_jsx(expr.alternate),  # type: ignore[arg-type]
                expr.span,
            )
        if isinstance(expr, JSBinaryExpr):
            return JSBinaryExpr(
                expr.op,
                self._rewrite_expr_with_jsx(expr.left),  # type: ignore[arg-type]
                self._rewrite_expr_with_jsx(expr.right),  # type: ignore[arg-type]
                expr.span,
            )
        if isinstance(expr, JSArrowFunc):
            body: ReactExpr | list[JSStmt]
            if isinstance(expr.body, list):
                body = [self._rewrite_stmt(s) for s in fold_inlined_temporaries(expr.body)]
            else:
                body = self._rewrite_expr_with_jsx(expr.body)
            return replace(expr, body=body)  # type: ignore[arg-type]
        if isinstance(expr, JSMemberExpr):
            return JSMemberExpr(
                self._rewrite_expr_with_jsx(expr.obj),  # type: ignore[arg-type]
                expr.prop,
                expr.computed,
                expr.span,
                index_expr=(
                    self._rewrite_expr_with_jsx(expr.index_expr)  # type: ignore[arg-type]
                    if expr.index_expr is not None
                    else None
                ),
                optional=expr.optional,
                chain_boundary=expr.chain_boundary,
            )
        if isinstance(expr, JSSpreadElement):
            return JSSpreadElement(self._rewrite_expr_with_jsx(expr.argument), expr.span)  # type: ignore[arg-type]
        if isinstance(expr, JSObjectLiteral):
            return JSObjectLiteral(
                [(k, self._rewrite_expr_with_jsx(v)) for k, v in expr.entries],  # type: ignore[misc]
                expr.span,
            )
        if isinstance(expr, JSArrayLiteral):
            return replace(expr, elements=[self._rewrite_expr_with_jsx(el) for el in expr.elements])  # type: ignore[misc]
        return expr

    def _rewrite_stmt(self, st: JSStmt) -> JSStmt:
        if isinstance(st, JSDestructVarDecl):
            return JSDestructVarDecl(st.kind, st.pattern, self._rewrite_expr_with_jsx(st.init), st.span)  # type: ignore[arg-type]
        if isinstance(st, JSVarDecl) and st.init is not None:
            return JSVarDecl(st.kind, st.name, self._rewrite_expr_with_jsx(st.init), st.span)  # type: ignore[arg-type]
        if isinstance(st, JSReturnStmt) and st.value is not None:
            return JSReturnStmt(self._rewrite_expr_with_jsx(st.value), st.span)  # type: ignore[arg-type]
        if isinstance(st, JSExprStmt):
            return JSExprStmt(self._rewrite_expr_with_jsx(st.expr), st.span)  # type: ignore[arg-type]
        if isinstance(st, JSIfStmt):
            return JSIfStmt(
                self._rewrite_expr_with_jsx(st.test),  # type: ignore[arg-type]
                [self._rewrite_stmt(s) for s in st.consequent],
                [self._rewrite_stmt(s) for s in st.alternate],
                st.span,
            )
        if isinstance(st, JSSwitchStmt):
            return JSSwitchStmt(
                self._rewrite_expr_with_jsx(st.discriminant),  # type: ignore[arg-type]
                [
                    JSSwitchCase(
                        self._rewrite_expr_with_jsx(c.test) if c.test is not None else None,  # type: ignore[arg-type]
                        [self._rewrite_stmt(s) for s in c.body],
                    )
                    for c in st.cases
                ],
                st.span,
            )
        if isinstance(st, JSFuncDecl):
            return replace(st, body=[self._rewrite_stmt(s) for s in st.body])
        return st

    def _hook_symbols(self, name: str) -> set[tuple[str, str | None]]:
        return {(ns, name) for ns in self.rt.hook_ns} | {(alias, None) for alias in self.rt.hook_aliases[name]}

    def _extract_component_from_fn(
        self,
        name: str,
        fn: JSFuncDecl | JSArrowFunc,
    ) -> ReactComponentDef:
        raw_body = fn.body if isinstance(fn.body, list) else [JSReturnStmt(fn.body, fn.span)]
        rewritten_body = [self._rewrite_stmt(s) for s in fold_inlined_temporaries(raw_body)]
        prop_params: list[ReactPropParam] = []
        props_obj_name: str | None = fn.params[0] if fn.params else None
        if fn.param_patterns:
            pat_map = dict(fn.param_patterns)
            if 0 in pat_map and isinstance(pat_map[0], JSObjectPattern):
                props_obj_name = None
                for entry in pat_map[0].entries:
                    prop_params.append(
                        ReactPropParam(
                            name=entry.key,
                            local_name=entry.local_name,
                            default_expr=entry.default,
                            is_children=(entry.key == "children"),
                            span=fn.span,
                        )
                    )
        comp = _try_extract_component_def(
            name=name,
            prop_params=prop_params,
            props_obj_name=props_obj_name,
            body_stmts=rewritten_body,
            prop_hints={},
            cb_hints={},
            call_type_hints={},
            span=fn.span,
            force=True,
            memo_imports=self._hook_symbols("useMemo"),
            effect_imports=self._hook_symbols("useEffect"),
        )
        assert comp is not None
        self.components[name] = comp
        return comp

    def _normalize_child_value(self, val: ReactExpr) -> list[ReactChild]:
        if isinstance(val, (ReactElementNode, ReactFragmentNode)):
            return [val]
        if isinstance(val, JSCallExpr) and self._is_jsx_factory_call(val) is not None:
            el = self.normalize_jsx_call(val)
            return [el] if el is not None else []
        if isinstance(val, JSArrayLiteral):
            out: list[ReactChild] = []
            for item in val.elements:
                out.extend(self._normalize_child_value(item))
            return out
        if isinstance(val, JSLiteral):
            if val.kind in ("null", "undefined", "bool"):
                return []
            if val.kind == "string":
                return [ReactTextNode(str(val.value), val.span)] if val.value else []
            return [ReactExprChild(val, val.span)]
        rewritten = self._rewrite_expr_with_jsx(val)
        if isinstance(rewritten, (ReactElementNode, ReactFragmentNode)):
            return [rewritten]
        return [ReactExprChild(rewritten, getattr(val, "span", None))]

    def normalize_jsx_call(self, call: JSCallExpr) -> ReactElementNode | ReactFragmentNode | None:
        factory = self._is_jsx_factory_call(call)
        if factory is None or not call.args:
            return None
        type_arg = call.args[0]
        props_arg = call.args[1] if len(call.args) > 1 else None
        key_expr: ReactExpr | None = None
        if factory != "createElement" and len(call.args) > 2:
            key_expr = call.args[2]

        props_dict: dict[str, ReactExpr] = {}
        children: list[ReactChild] = []
        if isinstance(props_arg, JSObjectLiteral):
            for pk, pv in props_arg.entries:
                if pk is None:
                    self.diagnostics.append(
                        Diagnostic(
                            level="warning",
                            message="JSX spread attributes in bundle are not supported",
                            source=call.span.file,
                            line=call.span.line,
                            column=call.span.column,
                        )
                    )
                    continue
                if pk == "key":
                    key_expr = pv
                elif pk == "children":
                    children.extend(self._normalize_child_value(pv))
                else:
                    props_dict[pk] = self._rewrite_expr_with_jsx(pv)

        if factory == "createElement" and len(call.args) > 2:
            for extra in call.args[2:]:
                children.extend(self._normalize_child_value(extra))

        # Unwrap Fragment & StrictMode.
        if (
            self._is_ns_member(type_arg, self.rt.react_ns, {"StrictMode"}) is not None
            or self._is_ns_member(type_arg, self.rt.react_ns, {"Fragment"}) is not None
            or self._is_ns_member(type_arg, self.rt.jsx_ns, {"Fragment"}) is not None
        ):
            return ReactFragmentNode(children=children, span=call.span)

        # Intrinsic HTML tag string.
        if isinstance(type_arg, JSLiteral) and type_arg.kind == "string":
            return ReactElementNode(
                tag=str(type_arg.value),
                is_component=False,
                props=props_dict,
                key_expr=key_expr,
                children=children,
                span=call.span,
            )

        # Inlined anonymous component function: `m.jsx(function(){ ... }, {})`.
        if isinstance(type_arg, JSArrowFunc):
            self._inline_counter += 1
            comp_name = "App" if self._inline_counter == 1 else f"InlineComponent{self._inline_counter}"
            self._extract_component_from_fn(comp_name, type_arg)
            return ReactElementNode(
                tag=comp_name,
                is_component=True,
                props=props_dict,
                key_expr=key_expr,
                children=children,
                span=call.span,
            )

        # Named top-level component reference.
        if isinstance(type_arg, JSIdent) and type_arg.name in self.top_funcs:
            c_name = type_arg.name
            if c_name not in self.components:
                self._extract_component_from_fn(c_name, self.top_funcs[c_name])
            return ReactElementNode(
                tag=c_name,
                is_component=True,
                props=props_dict,
                key_expr=key_expr,
                children=children,
                span=call.span,
            )

        self.diagnostics.append(
            Diagnostic(
                level="warning",
                message="unrecognized component reference inside bundled jsx() call",
                source=call.span.file,
                line=call.span.line,
                column=call.span.column,
            )
        )
        return None


def _unwrap_strict_fragment(child: ReactChild | None) -> ReactChild | None:
    cur = child
    while isinstance(cur, ReactFragmentNode) and len(cur.children) == 1:
        cur = cur.children[0]
    return cur


_MAX_BUNDLE_CHUNKS = 64


def _warn_dynamic_imports(root_node: Any, js_path: Path, diagnostics: list[Diagnostic]) -> None:
    """Emit warnings for any dynamic import() calls in a production bundle chunk."""

    def _walk(n: Any) -> None:
        if n.type == "call_expression":
            fn = n.child_by_field_name("function")
            if fn is not None and fn.type == "import":
                sp = _span_of(n, str(js_path))
                diagnostics.append(
                    Diagnostic(
                        level="warning",
                        message="dynamic import() is not statically supported in production bundles",
                        source=sp.file,
                        line=sp.line,
                        column=sp.column,
                    )
                )
        for ch in n.named_children:
            _walk(ch)

    _walk(root_node)


def _extract_bundle_js_into_model(
    js_path: Path,
    model: ReactAppModel,
    web_root: Path,
    *,
    base_url: str = "/",
) -> None:
    parser = _load_parser_for_suffix(".js")
    top_declarators: dict[str, Any] = {}
    declarator_texts: dict[str, str] = {}
    declarator_spans: dict[str, SourceSpan] = {}
    wrapper_helpers: set[str] = set()
    entry_stmts: list[tuple[Any, _TSXConverter, Path]] = []
    chunk_declarators: list[tuple[str, Any, _TSXConverter]] = []
    module_links: list[tuple[Any, _TSXConverter, Path]] = []
    model.entry_module = str(js_path.resolve())

    visited: set[Path] = set()
    queue: list[Path] = [js_path.resolve()]
    chunk_count = 0

    while queue:
        cur_path = queue.pop(0).resolve()
        if cur_path in visited:
            continue
        if chunk_count >= _MAX_BUNDLE_CHUNKS:
            model.diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=(
                        f"bundle chunk traversal limit ({_MAX_BUNDLE_CHUNKS}) exceeded; "
                        f"skipping '{cur_path.name}'"
                    ),
                    source=str(cur_path),
                )
            )
            continue
        visited.add(cur_path)
        chunk_count += 1

        try:
            src_bytes = cur_path.read_bytes()
        except OSError as exc:
            model.diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=f"failed to read bundle chunk {cur_path}: {exc}",
                    source=str(cur_path),
                )
            )
            continue

        tree = parser.parse(src_bytes)
        root = tree.root_node
        chunk_conv = _TSXConverter(str(cur_path), model.diagnostics)
        model.function_modules[str(cur_path)] = ModuleScope()
        _warn_dynamic_imports(root, cur_path, model.diagnostics)

        for stmt in root.named_children:
            raw_txt = _node_text(stmt)
            if _is_modulepreload_polyfill(stmt, raw_txt):
                continue

            if stmt.type == "import_statement":
                module_links.append((stmt, chunk_conv, cur_path))
                src_node = stmt.child_by_field_name("source")
                if src_node is not None:
                    spec = _node_text(src_node).strip().strip("'\"")
                    if spec and not is_remote_url(spec):
                        resolved_chunk, err = resolve_web_asset(
                            spec,
                            web_root=web_root,
                            current_dir=cur_path.parent,
                            base_url=base_url,
                        )
                        if resolved_chunk is not None:
                            if resolved_chunk.suffix.lower() == ".css":
                                if resolved_chunk not in model.css_files:
                                    model.css_files.append(resolved_chunk)
                            elif resolved_chunk not in visited:
                                queue.append(resolved_chunk)
                        elif err and err != "remote":
                            sp = _span_of(stmt, str(cur_path))
                            model.diagnostics.append(
                                Diagnostic(
                                    level="warning",
                                    message=err,
                                    source=sp.file,
                                    line=sp.line,
                                    column=sp.column,
                                )
                            )
                continue

            if stmt.type == "export_statement":
                module_links.append((stmt, chunk_conv, cur_path))
                src_node = stmt.child_by_field_name("source")
                if src_node is not None:
                    spec = _node_text(src_node).strip().strip("'\"")
                    if spec and not is_remote_url(spec):
                        resolved_chunk, err = resolve_web_asset(
                            spec,
                            web_root=web_root,
                            current_dir=cur_path.parent,
                            base_url=base_url,
                        )
                        if resolved_chunk is not None and resolved_chunk not in visited:
                            queue.append(resolved_chunk)
                        elif err and err != "remote":
                            sp = _span_of(stmt, str(cur_path))
                            model.diagnostics.append(
                                Diagnostic(
                                    level="warning",
                                    message=err,
                                    source=sp.file,
                                    line=sp.line,
                                    column=sp.column,
                                )
                            )
                    continue
                decl = stmt.child_by_field_name("declaration")
                if decl is not None:
                    stmt = decl
                else:
                    continue

            if stmt.type in ("variable_declaration", "lexical_declaration"):
                for ch in stmt.named_children:
                    if ch.type != "variable_declarator":
                        continue
                    nm_node = ch.child_by_field_name("name")
                    val_node = ch.child_by_field_name("value")
                    if nm_node is None or nm_node.type != "identifier":
                        model.diagnostics.append(
                            Diagnostic(
                                level="warning",
                                message="unrecognized top-level destructuring in production bundle",
                                source=str(cur_path),
                                line=ch.start_point[0] + 1,
                                column=ch.start_point[1] + 1,
                            )
                        )
                        continue
                    nm = _node_text(nm_node)
                    top_declarators[nm] = val_node
                    if val_node is not None:
                        chunk_declarators.append((nm, val_node, chunk_conv))
                    v_txt = _node_text(val_node) if val_node is not None else ""
                    declarator_texts[nm] = v_txt
                    declarator_spans[nm] = _span_of(ch, str(cur_path))
                    if _is_cjs_wrapper_helper(val_node, v_txt):
                        wrapper_helpers.add(nm)
            else:
                entry_stmts.append((stmt, chunk_conv, cur_path))

    conv = _TSXConverter(str(js_path), model.diagnostics)

    rt = _fingerprint_runtimes(top_declarators, declarator_texts, wrapper_helpers)
    if not rt.react_ns or not rt.react_dom_ns or (not rt.jsx_ns and not rt.react_ns):
        model.diagnostics.append(
            Diagnostic(
                level="warning",
                message=(
                    "could not unambiguously fingerprint React runtime in bundle "
                    f"(react={len(rt.react_ns)}, react-dom={len(rt.react_dom_ns)}, jsx={len(rt.jsx_ns)})"
                ),
                source=str(js_path),
            )
        )
        return

    # Collect non-runtime top-level functions (named components/helpers) and candidate constants.
    top_funcs: dict[str, JSFuncDecl | JSArrowFunc] = {}
    candidate_vars: dict[str, tuple[JSExpr, SourceSpan]] = {}
    for nm, val_node, owner in chunk_declarators:
        if nm in rt.all_runtime_vars:
            continue
        expr = owner.convert_expr(val_node)
        scope = model.function_modules[owner.filename]
        if isinstance(expr, JSArrowFunc):
            scope.functions[nm] = expr
            top_funcs[nm] = expr
        else:
            scope.constants[nm] = expr
            candidate_vars[nm] = (expr, declarator_spans[nm])  # type: ignore[assignment]

    # Parse entry statements and locate `<react_dom_ns>.createRoot(...).render(...)`.
    render_calls: list[JSCallExpr] = []
    unrecognized_entries: list[tuple[Any, Path]] = []
    for stmt, st_conv, st_path in entry_stmts:
        if stmt.type == "function_declaration":
            converted = st_conv.convert_stmt(stmt)
            for s in converted:
                if isinstance(s, JSFuncDecl):
                    model.function_modules[str(st_path)].functions[s.name] = s
                    top_funcs[s.name] = s
            continue
        converted = st_conv.convert_stmt(stmt)
        matched_render = False
        for s in converted:
            if isinstance(s, JSExprStmt) and isinstance(s.expr, JSCallExpr):
                c = s.expr
                if (
                    isinstance(c.callee, JSMemberExpr)
                    and not c.callee.computed
                    and c.callee.prop == "render"
                    and isinstance(c.callee.obj, JSCallExpr)
                    and isinstance(c.callee.obj.callee, JSMemberExpr)
                    and not c.callee.obj.callee.computed
                    and c.callee.obj.callee.prop == "createRoot"
                    and isinstance(c.callee.obj.callee.obj, JSIdent)
                    and c.callee.obj.callee.obj.name in rt.react_dom_ns
                ):
                    render_calls.append(c)
                    matched_render = True
        if not matched_render:
            unrecognized_entries.append((stmt, st_path))

    for u_stmt, u_path in unrecognized_entries:
        sp = _span_of(u_stmt, str(u_path))
        model.diagnostics.append(
            Diagnostic(
                level="warning",
                message=f"unrecognized top-level bundle code ({u_stmt.type}) was not translated",
                source=sp.file,
                line=sp.line,
                column=sp.column,
            )
        )

    if len(render_calls) != 1:
        model.diagnostics.append(
            Diagnostic(
                level="warning",
                message=(
                    f"expected exactly 1 React createRoot().render() entry in bundle, "
                    f"found {len(render_calls)}"
                ),
                source=str(js_path),
            )
        )
        return

    normalizer = _BundleNormalizer(rt, top_funcs, conv, model.diagnostics)
    for node, owner, path in module_links:
        scope = model.function_modules[str(path)]
        for stmt in owner.convert_stmt(node):
            source = stmt.source if isinstance(stmt, (JSImportDecl, JSExportDecl)) else None
            target = None
            if source is not None:
                resolved, _ = resolve_web_asset(source, web_root=web_root, current_dir=path.parent, base_url=base_url)
                if resolved is not None and str(resolved.resolve()) in model.function_modules:
                    target = str(resolved.resolve())
            if isinstance(stmt, JSImportDecl) and target is not None:
                if stmt.default_local is not None:
                    scope.imports[stmt.default_local] = (target, "default")
                for original, local in stmt.specifiers:
                    scope.imports[local] = (target, original)
            elif isinstance(stmt, JSExportDecl):
                if target is None and source is not None:
                    continue
                for original, name in stmt.named_exports:
                    scope.exports[name] = (target or str(path), original)
                if stmt.export_all and target is not None:
                    scope.export_stars.append(target)
                if isinstance(stmt.declaration, (JSFuncDecl, JSVarDecl)):
                    name = stmt.declaration.name
                    scope.exports["default" if stmt.default else name] = (str(path), name)
                elif stmt.default and isinstance(stmt.declaration, JSIdent):
                    scope.exports["default"] = (str(path), stmt.declaration.name)
    root_arg = render_calls[0].args[0] if render_calls[0].args else None
    if root_arg is None or not isinstance(root_arg, JSCallExpr):
        model.diagnostics.append(
            Diagnostic(level="warning", message="createRoot().render() argument is not a JSX factory call")
        )
        return

    normalized_root = _unwrap_strict_fragment(normalizer.normalize_jsx_call(root_arg))
    model.components = normalizer.components
    if isinstance(normalized_root, ReactElementNode) and normalized_root.is_component:
        model.root_component = normalized_root.tag
        model.root_tree = normalized_root
    elif normalized_root is not None:
        model.root_tree = normalized_root

    # Collect referenced top-level candidate vars from extracted application AST.
    app_nodes: list[Any] = list(model.components.values())
    if normalized_root is not None:
        app_nodes.append(normalized_root)

    referenced: set[str] = set()
    for node in app_nodes:
        if isinstance(node, ReactComponentDef):
            for h in node.state_hooks:
                _collect_idents_in_expr(h.initial_expr, referenced)
            for h in node.reducer_hooks:
                _collect_idents_in_expr(h.reducer, referenced)
                _collect_idents_in_expr(h.initial_expr, referenced)
            for call in node.effect_calls:
                for arg in call.args:
                    _collect_idents_in_expr(arg, referenced)
            for st in node.local_stmts:
                _collect_idents_in_stmt(st, referenced)
            for fn in node.helpers.values():
                if isinstance(fn, JSFuncDecl):
                    for st in fn.body:
                        _collect_idents_in_stmt(st, referenced)
                elif isinstance(fn.body, list):
                    for st in fn.body:
                        _collect_idents_in_stmt(st, referenced)
                else:
                    _collect_idents_in_expr(fn.body, referenced)
            for ret in node.returns:
                if ret.condition is not None:
                    _collect_idents_in_expr(ret.condition, referenced)
                _collect_idents_in_child(ret.value, referenced)
        else:
            _collect_idents_in_child(node, referenced)

    # Transitively include candidate vars referenced by other candidate vars (e.g. docsLinks -> viteLogo).
    changed = True
    while changed:
        changed = False
        for nm in list(referenced):
            if nm in candidate_vars:
                before = len(referenced)
                _collect_idents_in_expr(candidate_vars[nm][0], referenced)
                if len(referenced) > before:
                    changed = True

    used_candidates = {nm for nm in referenced if nm in candidate_vars}
    local_names: set[str] = set()
    for value, _ in _descendants(app_nodes):
        if isinstance(value, (JSVarDecl, JSFuncDecl)):
            local_names.add(value.name)
        if isinstance(value, (JSArrowFunc, JSFuncDecl)):
            local_names.update(value.params)
        if isinstance(value, ReactComponentDef):
            local_names.update(p.local_name for p in value.params)
            local_names.update(value.helpers)
            for state in value.state_hooks:
                local_names.update((state.state_name, state.setter_name))
            for reducer in value.reducer_hooks:
                local_names.update((reducer.state_name, reducer.dispatch_name))
        if isinstance(value, JSObjectPattern):
            local_names.update(entry.local_name for entry in value.entries)
            if value.rest_name is not None:
                local_names.add(value.rest_name)
        if isinstance(value, JSArrayPattern):
            local_names.update(element for element in value.elements if isinstance(element, str))
            if value.rest_name is not None:
                local_names.add(value.rest_name)
    readers = {
        (fn.span.file, name)
        for name, fn in top_funcs.items()
        if name in referenced and name not in local_names and scalar_reader(fn)
    }
    violations = _analyze_immutability(
        used_candidates, app_nodes,
        literal_origins={name for name in used_candidates if literal_data(candidate_vars[name][0])},
        read_only_call=lambda call: (
            isinstance(call.callee, JSIdent) and (call.callee.span.file, call.callee.name) in readers
        ),
    )
    for scope in model.function_modules.values():
        for name in scope.constants.keys() & violations.keys():
            scope.mutable.add(name)
            del scope.constants[name]

    for nm in sorted(used_candidates):
        expr, sp = candidate_vars[nm]
        if nm in violations:
            model.diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=(
                        f"bundled variable '{nm}' is not effectively constant "
                        f"({violations[nm]}); rejected from immutable constant lowering"
                    ),
                    source=sp.file,
                    line=sp.line,
                    column=sp.column,
                )
            )
            continue
        if isinstance(expr, JSLiteral) and expr.kind == "string":
            raw_s = str(expr.value or "")
            if raw_s.startswith(("./", "../", "/")):
                resolved_asset, err = resolve_web_asset(
                    raw_s,
                    web_root=web_root,
                    public_dir=model.public_dir,
                    base_url=base_url,
                )
                if resolved_asset is not None:
                    model.asset_bindings[nm] = resolved_asset
                    continue
                if err and err != "remote":
                    model.diagnostics.append(
                        Diagnostic(
                            level="warning",
                            message=err,
                            source=sp.file,
                            line=sp.line,
                            column=sp.column,
                        )
                    )
                    continue
        model.module_constants[nm] = (expr, sp)

    # Warn about unused non-runtime top-level vars only if they look like unextracted app code.
    for nm in sorted(set(candidate_vars.keys()) - used_candidates):
        sp = declarator_spans[nm]
        model.diagnostics.append(
            Diagnostic(
                level="info",
                message=f"unused top-level bundle declaration '{nm}' skipped",
                source=sp.file,
                line=sp.line,
                column=sp.column,
            )
        )


def parse_react_bundle_html(
    html: str,
    base_dir: Path,
    *,
    base_url: str = "/",
) -> ReactAppModel:
    """Parse a built React dist/index.html + JS bundle into a shared ReactAppModel."""
    web_root = base_dir.resolve()
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.string.strip() if soup.title and soup.title.string else "React App"
    model = ReactAppModel(title=title, web_root=web_root, is_bundle=True)

    for tag in soup.find_all(["link", "style"]):
        if tag.name == "link" and "stylesheet" in (tag.get("rel") or []):
            href = tag.get("href")
            if href and not is_remote_url(str(href)):
                css_path, err = resolve_web_asset(
                    str(href),
                    web_root=web_root,
                    current_dir=web_root,
                    base_url=base_url,
                )
                if css_path is not None and css_path not in model.css_files:
                    model.css_files.append(css_path)
                elif err and err != "remote":
                    model.diagnostics.append(Diagnostic(level="warning", message=err))
        elif tag.name == "style" and tag.string:
            model.inline_css.append(tag.string)

    scripts: list[Path] = []
    for tag in soup.find_all("script"):
        src = tag.get("src")
        if not src or is_remote_url(str(src)):
            continue
        js_path, err = resolve_web_asset(
            str(src),
            web_root=web_root,
            current_dir=web_root,
            base_url=base_url,
        )
        if js_path is not None:
            scripts.append(js_path)
        elif err and err != "remote":
            model.diagnostics.append(Diagnostic(level="warning", message=err, tag="script"))

    if not scripts:
        model.diagnostics.append(
            Diagnostic(level="warning", message="no local JavaScript bundle found in HTML")
        )
        return model

    _extract_bundle_js_into_model(scripts[0], model, web_root, base_url=base_url)
    return model
