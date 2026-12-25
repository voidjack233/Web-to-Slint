from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from importlib import resources
from typing import Any


@dataclass(frozen=True)
class JSMappingEntry:
    """Declarative metadata for a single JavaScript operation mapping."""

    key: str
    category: str
    operation: str
    receiver_type: str
    args: tuple[dict[str, str], ...]
    return_type: str
    overloads: tuple[dict[str, Any], ...]
    strategy: str
    handler: str
    status: str  # "exact" | "approximate" | "unsupported"
    limitations: str = ""
    non_blocking: bool = False
    async_continuation: bool = False

    @property
    def is_supported(self) -> bool:
        return self.status != "unsupported"


class JSMappingRegistry:
    """Loads declarative JavaScript mappings from web_to_slint/mappings/javascript/."""

    def __init__(self) -> None:
        self._entries: dict[str, JSMappingEntry] = {}
        self._by_receiver_op: dict[tuple[str, str], JSMappingEntry] = {}
        self._by_category_op: dict[tuple[str, str], JSMappingEntry] = {}
        self._load_all()

    def _load_all(self) -> None:
        pkg = resources.files("web_to_slint.mappings.javascript")
        for res in sorted(pkg.iterdir(), key=lambda p: p.name):
            if not res.name.endswith(".json"):
                continue
            raw = json.loads(res.read_text(encoding="utf-8"))
            category = str(raw.get("category", res.name[:-5]))
            entries = raw.get("entries", {})
            for key, spec in entries.items():
                entry = JSMappingEntry(
                    key=key,
                    category=category,
                    operation=str(spec["operation"]),
                    receiver_type=str(spec["receiver_type"]),
                    args=tuple(spec.get("args", ())),
                    return_type=str(spec.get("return_type", "unknown")),
                    overloads=tuple(spec.get("overloads", ())),
                    strategy=str(spec.get("strategy", "unsupported")),
                    handler=str(spec.get("handler", "unsupported")),
                    status=str(spec.get("status", "unsupported")),
                    limitations=str(spec.get("limitations", "")),
                    non_blocking=bool(spec.get("non_blocking", False)),
                    async_continuation=bool(spec.get("async_continuation", False)),
                )
                self._entries[key] = entry
                self._by_receiver_op[(entry.receiver_type, entry.operation)] = entry
                self._by_category_op[(category, entry.operation)] = entry

    def get(self, key: str) -> JSMappingEntry | None:
        return self._entries.get(key)

    def lookup_method(self, receiver_type: str, method_name: str) -> JSMappingEntry | None:
        return self._by_receiver_op.get((receiver_type, method_name))

    def lookup_property(self, receiver_type: str, prop_name: str) -> JSMappingEntry | None:
        return self._by_receiver_op.get((receiver_type, prop_name))

    def lookup_operator(self, kind: str, op: str) -> JSMappingEntry | None:
        return self._entries.get(f"{kind}.{op}")

    def lookup_browser(self, obj_name: str, prop_or_method: str | None = None) -> JSMappingEntry | None:
        if prop_or_method is None:
            return self._entries.get(obj_name)
        return self._entries.get(f"{obj_name}.{prop_or_method}")

    def is_non_blocking_browser_call(self, obj_name: str, method_name: str) -> bool:
        entry = self.lookup_browser(obj_name, method_name)
        return bool(entry and entry.non_blocking)

    def is_async_continuation(self, name: str) -> bool:
        entry = self._entries.get(name)
        return bool(entry and entry.async_continuation)

    def all_entries(self) -> dict[str, JSMappingEntry]:
        return dict(self._entries)

    def categories(self) -> list[str]:
        return sorted({e.category for e in self._entries.values()})


@lru_cache(maxsize=1)
def get_js_mapping_registry() -> JSMappingRegistry:
    return JSMappingRegistry()
