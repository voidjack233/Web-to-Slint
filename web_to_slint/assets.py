from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import unquote, urlsplit


def is_remote_url(url: str) -> bool:
    low = url.strip().lower()
    return low.startswith(("http://", "https://", "//", "data:", "blob:", "mailto:", "tel:"))


def _is_within_root(candidate: Path, root: Path) -> bool:
    try:
        candidate.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def resolve_web_asset(
    url: str,
    *,
    web_root: Path,
    current_dir: Path | None = None,
    public_dir: Path | None = None,
    base_url: str = "/",
) -> tuple[Path | None, str | None]:
    """Resolve a local web URL strictly within the application web root (or public_dir).

    Returns (resolved_path, error_reason).
    - Remote URLs return (None, "remote").
    - Root-relative URLs (leading "/") strip any non-root base_url prefix and resolve against
      web_root (never host filesystem "/"), with optional fallback to public_dir.
    - Relative URLs resolve against current_dir (defaulting to web_root) and must remain
      within web_root (or public_dir when applicable).
    - Missing files or path-traversal escapes return (None, reason).
    """
    raw = url.strip()
    if not raw:
        return None, "empty asset URL"
    if is_remote_url(raw):
        return None, "remote"

    parts = urlsplit(raw)
    if parts.scheme or parts.netloc:
        return None, "remote"

    path_part = unquote(parts.path)
    if not path_part:
        return None, "empty asset path"

    # Strip non-root Vite base_url prefix (e.g. "/my-app/assets/logo.svg" -> "/assets/logo.svg").
    norm_base = (base_url or "/").strip()
    if norm_base and norm_base != "/":
        if not norm_base.startswith("/"):
            norm_base = "/" + norm_base
        if not norm_base.endswith("/"):
            norm_base = norm_base + "/"
        if path_part.startswith(norm_base):
            path_part = "/" + path_part[len(norm_base) :]

    root_resolved = web_root.resolve()

    if path_part.startswith("/"):
        rel = path_part.lstrip("/")
        if not rel:
            return None, f"asset path refers to root directory: {url}"
        candidate = (root_resolved / rel).resolve()
        if not _is_within_root(candidate, root_resolved):
            return None, f"asset path escapes application web root: {url}"
        if candidate.is_file():
            return candidate, None

        if public_dir is not None:
            pub_resolved = public_dir.resolve()
            pub_candidate = (pub_resolved / rel).resolve()
            if not _is_within_root(pub_candidate, pub_resolved):
                return None, f"asset path escapes public directory: {url}"
            if pub_candidate.is_file():
                return pub_candidate, None

        return None, f"asset not found: {url}"

    base = (current_dir or web_root).resolve()
    candidate = (base / path_part).resolve()
    if not _is_within_root(candidate, root_resolved):
        return None, f"asset path escapes application web root: {url}"
    if candidate.is_file():
        return candidate, None

    if public_dir is not None:
        pub_resolved = public_dir.resolve()
        pub_candidate = (pub_resolved / path_part).resolve()
        if _is_within_root(pub_candidate, pub_resolved) and pub_candidate.is_file():
            return pub_candidate, None

    return None, f"asset not found: {url}"


def format_slint_asset_path(resolved_path: Path, output_dir: Path | None) -> str:
    """Format a resolved asset path for Slint @image-url(...)."""
    target = resolved_path.resolve()
    if output_dir is not None:
        try:
            rel = os.path.relpath(target, output_dir.resolve())
            return rel.replace("\\", "/")
        except ValueError:
            pass
    return str(target).replace("\\", "/")
