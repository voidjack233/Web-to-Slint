from __future__ import annotations

from pathlib import Path

from bs4 import BeautifulSoup

from ..assets import is_remote_url, resolve_web_asset
from ..ir import IRDocument
from ..registry import Registry
from .bundle_extractor import parse_react_bundle_html
from .react_ast import ReactAppModel
from .react_lowerer import lower_react_app_to_ir
from .tsx_parser import parse_react_entry_file, parse_react_html


def _is_source_react_html(html: str, base_dir: Path | None) -> bool:
    if base_dir is None:
        return False
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all("script"):
        src = tag.get("src")
        if not src or is_remote_url(str(src)):
            continue
        ext = Path(str(src).split("?", 1)[0].split("#", 1)[0]).suffix.lower()
        if ext in (".tsx", ".jsx", ".ts"):
            return True
    return False


def _looks_like_react_bundle(
    html: str,
    base_dir: Path | None,
    *,
    base_url: str = "/",
) -> bool:
    if base_dir is None:
        return False
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all("script"):
        src = tag.get("src")
        if not src or is_remote_url(str(src)):
            continue
        resolved, _ = resolve_web_asset(
            str(src), web_root=base_dir, current_dir=base_dir, base_url=base_url
        )
        if resolved is None or not resolved.is_file():
            continue
        try:
            text = resolved.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if (
            ("react.transitional.element" in text or "react.element" in text)
            and "createRoot" in text
        ):
            return True
    return False


def parse_react_from_html(
    html: str,
    base_dir: Path,
    *,
    base_url: str = "/",
) -> ReactAppModel:
    """Detect source TSX/JSX vs production React bundle from HTML and parse into ReactAppModel."""
    if _is_source_react_html(html, base_dir):
        return parse_react_html(html, base_dir, base_url=base_url)
    if _looks_like_react_bundle(html, base_dir, base_url=base_url):
        return parse_react_bundle_html(html, base_dir, base_url=base_url)
    return parse_react_html(html, base_dir, base_url=base_url)


def lower_react_into_ir(
    html: str,
    base_dir: Path,
    *,
    registry: Registry | None = None,
    output_dir: Path | None = None,
    extra_css: list[str | Path] | None = None,
    base_url: str = "/",
    assume_hover: bool = True,
    extract_interface: bool = False,
) -> IRDocument:
    """Parse a React HTML entry (source TSX/JSX or production bundle) into IRDocument."""
    model = parse_react_from_html(html, base_dir, base_url=base_url)
    return lower_react_app_to_ir(
        model,
        registry=registry,
        output_dir=output_dir,
        extra_css=extra_css,
        assume_hover=assume_hover,
        base_url=base_url,
        extract_interface=extract_interface,
    )


def lower_react_file_into_ir(
    entry_path: str | Path,
    *,
    registry: Registry | None = None,
    output_dir: Path | None = None,
    extra_css: list[str | Path] | None = None,
    base_url: str = "/",
    assume_hover: bool = True,
    extract_interface: bool = False,
) -> IRDocument:
    """Parse a .tsx/.jsx/.ts/.js React entry file directly into IRDocument."""
    model = parse_react_entry_file(entry_path, base_url=base_url)
    return lower_react_app_to_ir(
        model,
        registry=registry,
        output_dir=output_dir,
        extra_css=extra_css,
        assume_hover=assume_hover,
        base_url=base_url,
        extract_interface=extract_interface,
    )


__all__ = [
    "ReactAppModel",
    "lower_react_app_to_ir",
    "lower_react_file_into_ir",
    "lower_react_into_ir",
    "parse_react_bundle_html",
    "parse_react_entry_file",
    "parse_react_from_html",
    "parse_react_html",
]
