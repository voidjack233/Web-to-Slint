from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Protocol

from ..css import parse_px
from ..ir import Diagnostic, IRAction, IRChild, IRNode
from ..registry import Registry
from .ast import SlintComment, SlintNode, SlintSlot
from .symbols import _ComponentScope, _DocSymbols

DEFAULT_MIN_WINDOW_WIDTH = "320px"
DEFAULT_MIN_WINDOW_HEIGHT = "240px"
DEFAULT_PREFERRED_WINDOW_WIDTH = "1280px"
DEFAULT_PREFERRED_WINDOW_HEIGHT = "800px"


class _UnsetType:
    def __repr__(self) -> str:
        return "UNSET"


UNSET = _UnsetType()


@dataclass(frozen=True)
class WindowConstraints:
    """Native Slint Window size constraints.

    Priority order:
      1. Explicit field values (pass a px string/number to override, or None to disable)
      2. Applicable root-level CSS constraints on <body> (min-/max-width/height)
      3. Translator defaults (min-width: 320px, min-height: 240px; max-* unrestricted)

    Use `WindowConstraints(use_defaults=False)` to keep CSS <body> constraints without
    default minimums, or `WindowConstraints.unconstrained()` to disable all constraints.
    """

    min_width: str | int | float | None | _UnsetType = UNSET
    min_height: str | int | float | None | _UnsetType = UNSET
    max_width: str | int | float | None | _UnsetType = UNSET
    max_height: str | int | float | None | _UnsetType = UNSET
    preferred_width: str | int | float | None | _UnsetType = UNSET
    preferred_height: str | int | float | None | _UnsetType = UNSET
    use_defaults: bool = True

    @classmethod
    def unconstrained(cls) -> WindowConstraints:
        return cls(
            min_width=None,
            min_height=None,
            max_width=None,
            max_height=None,
            use_defaults=False,
        )


def _is_percent(val: str) -> bool:
    return bool(re.match(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)%$", val.strip()))


def _format_window_dim(val: str | int | float) -> str:
    if isinstance(val, bool):
        raise ValueError(f"invalid window constraint value: {val!r}")
    if isinstance(val, (int, float)):
        if val < 0:
            raise ValueError(f"window constraint cannot be negative: {val}")
        return f"{int(val)}px" if float(val).is_integer() else f"{val:g}px"
    s = val.strip()
    if not s:
        raise ValueError("window constraint string cannot be empty")
    low = s.lower()
    if low in ("auto", "none", "min-content", "max-content") or low.startswith("fit-content"):
        raise ValueError(f"unsupported window constraint value: {val!r}")
    if _is_percent(s):
        raise ValueError(f"percentage window constraint is not supported: {val!r}")
    if re.match(r"^\d+(?:\.\d+)?$", s):
        return f"{s}px"
    return s

@dataclass
class _ConvertContext:
    imports: set[str]
    callbacks: set[str]
    diagnostics: list[Diagnostic]
    helpers: set[str] = field(default_factory=set)
    warned_media: set[str] = field(default_factory=set)
    id_counter: int = 0
    in_grid_cell: bool = False
    parent_definite_width: bool = True
    parent_definite_height: bool = False
    symbols: _DocSymbols | None = None
    scope: _ComponentScope | None = None
    mutated_properties: set[str] = field(default_factory=set)
    active_form_submit: list[IRAction] | None = None
    group_hover_ta_id: str | None = None
    web_root: object | None = None
    public_dir: object | None = None
    base_url: str = "/"

    def next_id(self, prefix: str) -> str:
        self.id_counter += 1
        return f"{prefix}-{self.id_counter}"

class ConverterProtocol(Protocol):
    """Orchestration interface passed to converter helper modules."""

    registry: Registry

    def _convert_node(
        self,
        node: IRNode,
        ctx: _ConvertContext,
        _positioned: bool = False,
    ) -> list[SlintNode | SlintComment]: ...

    def _convert_child(
        self,
        child: IRChild,
        ctx: _ConvertContext,
        parent_layout: str = "VerticalLayout",
        parent_spacing: str | None = None,
        parent_spacing_prop: str | None = None,
    ) -> list[SlintNode | SlintComment | SlintSlot]: ...

    def _convert_children(
        self,
        node: IRNode,
        ctx: _ConvertContext,
        parent_layout: str = "VerticalLayout",
    ) -> list[SlintNode | SlintComment | SlintSlot]: ...

    def _convert_container(
        self,
        node: IRNode,
        ctx: _ConvertContext,
        skip_paint: bool = False,
        responsive: list[tuple[str, dict[str, str]]] | None = None,
        attach_events: bool = True,
    ) -> list[SlintNode | SlintComment]: ...
