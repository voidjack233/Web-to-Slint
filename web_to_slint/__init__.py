from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .converter import SlintConverter, SlintDocument
from .emitter import emit_slint
from .ir import Diagnostic, IRDocument
from .parser import parse_file, parse_html
from .registry import Registry


@dataclass
class CompileResult:
    ir: IRDocument
    slint_doc: SlintDocument
    code: str
    diagnostics: list[Diagnostic]


def compile_html(
    html: str,
    base_dir: Path | None = None,
    registry: Registry | None = None,
) -> CompileResult:
    reg = registry or Registry()
    ir_doc = parse_html(html, base_dir=base_dir, registry=reg)
    slint_doc = SlintConverter(registry=reg).convert(ir_doc)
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
) -> CompileResult:
    reg = registry or Registry()
    ir_doc = parse_file(html_path, registry=reg)
    slint_doc = SlintConverter(registry=reg).convert(ir_doc)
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
) -> str:
    result = compile_file(html_path)
    for diag in result.diagnostics:
        print(f"{diag.level.capitalize()}: {diag.message}")

    if output_path is not None:
        Path(output_path).write_text(result.code, encoding="utf-8")

    return result.code
