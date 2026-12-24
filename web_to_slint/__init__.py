from pathlib import Path
from bs4 import BeautifulSoup
from .css import load_all_styles
from .emitter import SlintEmitter
from .registry import Registry


def translate(html_path: str | Path, output_path: str | Path | None = None) -> str:
    html_path = Path(html_path).resolve()
    soup = BeautifulSoup(html_path.read_text(encoding="utf-8"), "html.parser")
    rules = load_all_styles(soup, html_path.parent)

    slint_code = SlintEmitter(rules, Registry()).emit_document(soup)

    if output_path is not None:
        Path(output_path).write_text(slint_code, encoding="utf-8")

    return slint_code
