import json
from pathlib import Path

MAPPINGS_DIR = Path(__file__).parent / "mappings"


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
