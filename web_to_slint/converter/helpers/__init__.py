from __future__ import annotations

from functools import lru_cache
from importlib import resources

_HELPER_FILES: dict[str, str] = {
    "WebButton": "button.slint",
    "WebTextInput": "text_input.slint",
    "WebSelect": "select.slint",
    "WebProgress": "progress.slint",
    "WebScrollView": "scroll_view.slint",
}


@lru_cache(maxsize=None)
def get_helper_component(name: str) -> str:
    """Load a packaged Slint helper component source string by name."""
    filename = _HELPER_FILES[name]
    return (
        resources.files(__package__)
        .joinpath(filename)
        .read_text(encoding="utf-8")
        .rstrip("\n")
    )


_HELPER_COMPONENTS: dict[str, str] = {
    name: get_helper_component(name) for name in _HELPER_FILES
}

__all__ = ["_HELPER_COMPONENTS", "get_helper_component"]
