"""Static Vite configuration inspection and compiled Tailwind CSS discovery.

Never executes JavaScript or invokes Node.js/npm. All discovered paths are strictly
validated against the project root.
"""

from __future__ import annotations

import re
from pathlib import Path

from bs4 import BeautifulSoup

from .assets import is_remote_url, resolve_web_asset
from .ir import Diagnostic

_VITE_CONFIG_NAMES = ("vite.config.ts", "vite.config.js", "vite.config.mts", "vite.config.mjs")
_TAILWIND_IMPORT_RE = re.compile(
    r"""@import\s+["']tailwindcss["']|@tailwind\s+(?:base|components|utilities)\b""",
    flags=re.IGNORECASE,
)
_STATIC_BASE_FALLBACK_RE = re.compile(
    r"""(?<![A-Za-z0-9_$])base\s*:\s*(["'])([^"']*)\1"""
)
_DYNAMIC_BASE_FALLBACK_RE = re.compile(r"""(?<![A-Za-z0-9_$])base\s*:\s*([^,}\n]+)""")


def normalize_base_url(base_url: str | None) -> str:
    """Normalize a Vite base URL prefix to '/' or '/subpath/'."""
    if not base_url:
        return "/"
    raw = base_url.strip()
    if raw in ("", "/", "./", "."):
        return "/"
    if not raw.startswith("/"):
        raw = "/" + raw
    if not raw.endswith("/"):
        raw = raw + "/"
    return raw


def _is_within(candidate: Path, root: Path) -> bool:
    try:
        candidate.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _extract_base_from_ts_ast(cfg_path: Path) -> tuple[str | None, bool]:
    """Return (static_base_or_none, found_dynamic_base) using Tree-sitter AST."""
    from .react.tsx_parser import _load_parser_for_suffix

    parser = _load_parser_for_suffix(cfg_path.suffix)
    src = cfg_path.read_bytes()
    tree = parser.parse(src)

    def _node_text(n) -> str:
        return src[n.start_byte : n.end_byte].decode("utf-8", errors="replace")

    def _scan_object(obj_node) -> tuple[str | None, bool]:
        for ch in obj_node.named_children:
            if ch.type != "pair":
                continue
            key_node = ch.child_by_field_name("key")
            val_node = ch.child_by_field_name("value")
            if key_node is None or val_node is None:
                continue
            key_txt = _node_text(key_node).strip().strip("'\"")
            if key_txt != "base":
                continue
            if val_node.type == "string":
                raw = _node_text(val_node).strip()
                if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
                    return normalize_base_url(raw[1:-1]), False
            return None, True
        return None, False

    def _unwrap_export_expr(expr) -> tuple[str | None, bool]:
        while expr is not None and expr.type == "parenthesized_expression":
            expr = expr.named_children[0] if expr.named_children else None
        if expr is None:
            return None, False
        if expr.type == "object":
            return _scan_object(expr)
        if expr.type == "call_expression":
            args = expr.child_by_field_name("arguments")
            if args is not None and args.named_children:
                first = args.named_children[0]
                if first.type == "object":
                    return _scan_object(first)
        return None, False

    for stmt in tree.root_node.named_children:
        if stmt.type == "export_statement":
            val = stmt.child_by_field_name("value")
            if val is not None:
                res, is_dyn = _unwrap_export_expr(val)
                if res is not None or is_dyn:
                    return res, is_dyn
    return None, False


def extract_vite_base_url(
    project_root: Path,
    diagnostics: list[Diagnostic] | None = None,
) -> str | None:
    """Statically inspect vite.config.{ts,js,mts,mjs} for a static string literal `base`."""
    root = project_root.resolve()
    cfg_path: Path | None = None
    for name in _VITE_CONFIG_NAMES:
        cand = root / name
        if cand.is_file() and _is_within(cand, root):
            cfg_path = cand
            break
    if cfg_path is None:
        return None

    try:
        base_val, is_dynamic = _extract_base_from_ts_ast(cfg_path)
    except Exception:
        # Fallback when optional Tree-sitter dependency is not installed.
        try:
            text = cfg_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return None
        m = _STATIC_BASE_FALLBACK_RE.search(text)
        if m:
            return normalize_base_url(m.group(2))
        if _DYNAMIC_BASE_FALLBACK_RE.search(text):
            base_val, is_dynamic = None, True
        else:
            return None

    if is_dynamic and diagnostics is not None:
        diagnostics.append(
            Diagnostic(
                level="info",
                message=(
                    f"dynamic Vite `base` expression in {cfg_path.name} cannot be evaluated "
                    "statically; pass --base-url to override"
                ),
                source=str(cfg_path),
            )
        )
    return base_val


def has_tailwind_import(css_text: str) -> bool:
    """Return True if css_text contains a Tailwind v3/v4 import/directive."""
    return bool(_TAILWIND_IMPORT_RE.search(css_text))


def _collect_source_mtime_candidates(
    project_root: Path, source_files: list[Path] | None
) -> list[Path]:
    root = project_root.resolve()
    candidates: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path) -> None:
        try:
            rp = p.resolve()
        except OSError:
            return
        if rp in seen or not rp.is_file() or not _is_within(rp, root):
            return
        seen.add(rp)
        candidates.append(rp)

    if source_files:
        for sf in source_files:
            _add(sf)

    idx_html = root / "index.html"
    if idx_html.is_file():
        _add(idx_html)
    for cfg in _VITE_CONFIG_NAMES:
        _add(root / cfg)
    src_dir = root / "src"
    if src_dir.is_dir():
        for ext in ("*.tsx", "*.jsx", "*.ts", "*.js", "*.css"):
            for fp in src_dir.rglob(ext):
                _add(fp)
    return candidates


def discover_compiled_tailwind_css(
    project_root: Path,
    source_files: list[Path] | None = None,
    *,
    base_url: str = "/",
) -> tuple[list[Path], list[Diagnostic]]:
    """Locate compiled Tailwind CSS under project_root/dist/ with staleness diagnostics."""
    root = project_root.resolve()
    dist_dir = (root / "dist").resolve()
    diagnostics: list[Diagnostic] = []

    if not dist_dir.is_dir() or not _is_within(dist_dir, root):
        diagnostics.append(
            Diagnostic(
                level="warning",
                message=(
                    "Tailwind CSS import detected but no compiled stylesheet found under dist/; "
                    "run Vite build or pass --css <path>"
                ),
            )
        )
        return [], diagnostics

    found: list[Path] = []
    dist_html = dist_dir / "index.html"
    if dist_html.is_file() and _is_within(dist_html, root):
        try:
            soup = BeautifulSoup(dist_html.read_text(encoding="utf-8"), "html.parser")
            for link in soup.find_all("link"):
                if "stylesheet" not in (link.get("rel") or []):
                    continue
                href = link.get("href")
                if not href or is_remote_url(str(href)):
                    continue
                resolved, _ = resolve_web_asset(
                    str(href),
                    web_root=dist_dir,
                    current_dir=dist_dir,
                    base_url=base_url,
                )
                if resolved is not None and _is_within(resolved, dist_dir) and resolved not in found:
                    found.append(resolved)
        except OSError:
            pass

    if not found:
        assets_dir = dist_dir / "assets"
        if assets_dir.is_dir() and _is_within(assets_dir, dist_dir):
            for css_p in sorted(assets_dir.glob("*.css")):
                if css_p.is_file() and _is_within(css_p, dist_dir):
                    found.append(css_p.resolve())

    if not found:
        diagnostics.append(
            Diagnostic(
                level="warning",
                message=(
                    "Tailwind CSS import detected but no compiled stylesheet found under dist/; "
                    "run Vite build or pass --css <path>"
                ),
            )
        )
        return [], diagnostics

    src_candidates = _collect_source_mtime_candidates(root, source_files)
    for css_path in found:
        try:
            rel_css = css_path.relative_to(root).as_posix()
        except ValueError:
            rel_css = css_path.name
        diagnostics.append(
            Diagnostic(
                level="info",
                message=f"using compiled Tailwind stylesheet: {rel_css}",
                source=str(css_path),
            )
        )
        try:
            css_mtime = css_path.stat().st_mtime
        except OSError:
            continue
        newest_src: tuple[float, Path] | None = None
        for sf in src_candidates:
            try:
                sm = sf.stat().st_mtime
            except OSError:
                continue
            if sm > css_mtime and (newest_src is None or sm > newest_src[0]):
                newest_src = (sm, sf)
        if newest_src is not None:
            try:
                newer_rel = newest_src[1].relative_to(root).as_posix()
            except ValueError:
                newer_rel = newest_src[1].name
            diagnostics.append(
                Diagnostic(
                    level="warning",
                    message=(
                        f"compiled stylesheet '{rel_css}' may be stale "
                        f"(older than {newer_rel}); rebuild with Vite or pass --css"
                    ),
                    source=str(css_path),
                )
            )

    return found, diagnostics
