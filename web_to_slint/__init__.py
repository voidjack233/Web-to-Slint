from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .converter import (
    DEFAULT_MIN_WINDOW_HEIGHT,
    DEFAULT_MIN_WINDOW_WIDTH,
    UNSET,
    SlintConverter,
    SlintDocument,
    WindowConstraints,
)
from .emitter import emit_slint
from .ir import Diagnostic, IRDocument
from .parser import parse_file, parse_html
from .registry import Registry

__all__ = [
    "CompileResult",
    "DEFAULT_MIN_WINDOW_HEIGHT",
    "DEFAULT_MIN_WINDOW_WIDTH",
    "UNSET",
    "WindowConstraints",
    "compile_file",
    "compile_html",
    "compile_ir",
    "translate",
]


@dataclass
class CompileResult:
    ir: IRDocument
    slint_doc: SlintDocument
    code: str
    diagnostics: list[Diagnostic]


def compile_ir(
    ir_doc: IRDocument,
    registry: Registry | None = None,
    window_constraints: WindowConstraints | None = None,
) -> CompileResult:
    reg = registry or Registry()
    slint_doc = SlintConverter(
        registry=reg, window_constraints=window_constraints
    ).convert(ir_doc)
    code = emit_slint(slint_doc)
    return CompileResult(
        ir=ir_doc,
        slint_doc=slint_doc,
        code=code,
        diagnostics=slint_doc.diagnostics,
    )


def _load_extra_css_texts(
    extra_css: list[str | Path] | None,
    diagnostics: list[Diagnostic],
) -> list[str]:
    texts: list[str] = []
    if not extra_css:
        return texts
    for raw_p in extra_css:
        css_path = Path(raw_p).resolve()
        if css_path.is_file():
            try:
                texts.append(css_path.read_text(encoding="utf-8"))
            except OSError as exc:
                diagnostics.append(
                    Diagnostic(level="warning", message=f"failed to read --css file {css_path}: {exc}")
                )
        else:
            diagnostics.append(
                Diagnostic(level="warning", message=f"--css file not found: {css_path}")
            )
    return texts


def compile_html(
    html: str,
    base_dir: Path | None = None,
    registry: Registry | None = None,
    window_constraints: WindowConstraints | None = None,
    *,
    enable_js: bool = False,
    enable_react: bool = False,
    output_dir: Path | None = None,
    extra_css: list[str | Path] | None = None,
    base_url: str | None = None,
    assume_hover: bool = True,
    extract_interface: bool = False,
) -> CompileResult:
    reg = registry or Registry()
    resolved_base = base_url
    vite_diags: list[Diagnostic] = []
    if resolved_base is None and base_dir is not None and enable_react:
        from .vite import extract_vite_base_url

        resolved_base = extract_vite_base_url(base_dir, diagnostics=vite_diags)
    eff_base = resolved_base or "/"

    if enable_react:
        if base_dir is None:
            raise ValueError("React compilation from HTML requires base_dir to resolve local modules and assets.")
        from .react import lower_react_into_ir

        ir_doc = lower_react_into_ir(
            html,
            base_dir,
            registry=reg,
            output_dir=output_dir,
            extra_css=extra_css,
            base_url=eff_base,
            assume_hover=assume_hover,
            extract_interface=extract_interface,
        )
        if vite_diags:
            ir_doc.diagnostics[:0] = vite_diags
        return compile_ir(ir_doc, registry=reg, window_constraints=window_constraints)

    extra_css_diags: list[Diagnostic] = []
    extra_css_texts = _load_extra_css_texts(extra_css, extra_css_diags) if extra_css else None
    ir_doc = parse_html(
        html,
        base_dir=base_dir,
        registry=reg,
        assume_hover=assume_hover,
        extra_css_texts=extra_css_texts,
    )
    if extra_css_diags:
        ir_doc.diagnostics.extend(extra_css_diags)
    if enable_js:
        from .javascript import lower_javascript_into_ir

        lower_javascript_into_ir(ir_doc, html, base_dir=base_dir, registry=reg)
    slint_doc = SlintConverter(
        registry=reg, window_constraints=window_constraints
    ).convert(ir_doc)
    code = emit_slint(slint_doc)
    return CompileResult(
        ir=ir_doc,
        slint_doc=slint_doc,
        code=code,
        diagnostics=slint_doc.diagnostics,
    )


def compile_file(
    html_path: str | Path,
    registry: Registry | None = None,
    window_constraints: WindowConstraints | None = None,
    *,
    enable_js: bool = False,
    enable_react: bool = False,
    output_dir: Path | None = None,
    extra_css: list[str | Path] | None = None,
    base_url: str | None = None,
    assume_hover: bool = True,
    extract_interface: bool = False,
) -> CompileResult:
    reg = registry or Registry()
    path = Path(html_path).resolve()
    if enable_react:
        if path.suffix.lower() in (".tsx", ".jsx", ".ts", ".js", ".mjs"):
            from .react import lower_react_file_into_ir

            ir_doc = lower_react_file_into_ir(
                path,
                registry=reg,
                output_dir=output_dir,
                extra_css=extra_css,
                base_url=base_url or "/",
                assume_hover=assume_hover,
                extract_interface=extract_interface,
            )
            return compile_ir(
                ir_doc, registry=reg, window_constraints=window_constraints
            )
        html = path.read_text(encoding="utf-8")
        return compile_html(
            html,
            base_dir=path.parent,
            registry=reg,
            window_constraints=window_constraints,
            enable_react=True,
            output_dir=output_dir,
            extra_css=extra_css,
            base_url=base_url,
            assume_hover=assume_hover,
            extract_interface=extract_interface,
        )
    if enable_js:
        html = path.read_text(encoding="utf-8")
        return compile_html(
            html,
            base_dir=path.parent,
            registry=reg,
            window_constraints=window_constraints,
            enable_js=True,
            output_dir=output_dir,
            extra_css=extra_css,
            base_url=base_url,
            assume_hover=assume_hover,
        )
    extra_css_diags: list[Diagnostic] = []
    extra_css_texts = _load_extra_css_texts(extra_css, extra_css_diags) if extra_css else None
    ir_doc = parse_file(
        path,
        registry=reg,
        assume_hover=assume_hover,
        extra_css_texts=extra_css_texts,
    )
    if extra_css_diags:
        ir_doc.diagnostics.extend(extra_css_diags)
    slint_doc = SlintConverter(
        registry=reg, window_constraints=window_constraints
    ).convert(ir_doc)
    code = emit_slint(slint_doc)
    return CompileResult(
        ir=ir_doc,
        slint_doc=slint_doc,
        code=code,
        diagnostics=slint_doc.diagnostics,
    )


def translate(
    html_path: str | Path,
    output_path: str | Path | None = None,
    window_constraints: WindowConstraints | None = None,
    *,
    enable_js: bool = False,
    enable_react: bool = False,
    extra_css: list[str | Path] | None = None,
    base_url: str | None = None,
    assume_hover: bool = True,
    extract_interface: bool = False,
) -> str:
    out_dir = Path(output_path).resolve().parent if output_path is not None else None
    result = compile_file(
        html_path,
        window_constraints=window_constraints,
        enable_js=enable_js,
        enable_react=enable_react,
        output_dir=out_dir,
        extra_css=extra_css,
        base_url=base_url,
        assume_hover=assume_hover,
        extract_interface=extract_interface,
    )
    for diag in result.diagnostics:
        print(f"{diag.level.capitalize()}: {diag.message}")
    if extract_interface and result.ir.interface_summary is not None:
        from .react.boundary_model import format_slint_interface_summary

        print(format_slint_interface_summary(result.slint_doc, result.ir))

    if output_path is not None:
        Path(output_path).write_text(result.code, encoding="utf-8")

    return result.code
