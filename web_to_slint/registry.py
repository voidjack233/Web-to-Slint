import json
from pathlib import Path

from .ir import ConversionStrategy

MAPPINGS_DIR = Path(__file__).parent / "mappings"

_DIRECT_ROLES = frozenset({"text", "widget", "media", "void", "input"})
_COMPOSITE_ROLES = frozenset(
    {
        "container",
        "decorated",
        "link",
        "list",
        "list_item",
        "select",
        "fieldset",
        "table",
        "table_group",
        "table_row",
        "table_cell",
    }
)


def parse_attr_mapping(spec: str) -> tuple[str, str]:
    """Split an attr_map spec like 'str:placeholder-text' into (kind, prop)."""
    kind, prop = spec.split(":", 1)
    return kind, prop


def strategy_for_role(role: str | None) -> ConversionStrategy:
    """Map an element role (or None for unknown tags) to its ConversionStrategy."""
    if role is None:
        return ConversionStrategy.UNKNOWN
    if role == "ignore":
        return ConversionStrategy.IGNORE
    if role == "unsupported":
        return ConversionStrategy.UNSUPPORTED
    if role in _DIRECT_ROLES:
        return ConversionStrategy.DIRECT
    if role in _COMPOSITE_ROLES:
        return ConversionStrategy.COMPOSITE
    return ConversionStrategy.UNKNOWN


class Registry:
    """Loads HTML, input, and CSS translation rules from JSON files."""

    def __init__(self, mappings_dir: Path = MAPPINGS_DIR):
        self.elements: dict = json.loads((mappings_dir / "elements.json").read_text(encoding="utf-8"))
        self.inputs: dict = json.loads((mappings_dir / "inputs.json").read_text(encoding="utf-8"))
        self.css: dict = json.loads((mappings_dir / "css.json").read_text(encoding="utf-8"))

    def get_element(self, tag_name: str) -> dict | None:
        return self.elements.get(tag_name)

    def get_input(self, input_type: str) -> dict:
        return self.inputs.get(input_type, self.inputs["default"])

    def get_css(self, prop_name: str) -> dict | None:
        return self.css.get(prop_name)
