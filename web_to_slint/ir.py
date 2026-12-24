from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Literal


class ConversionStrategy(Enum):
    DIRECT = "direct"
    COMPOSITE = "composite"
    IGNORE = "ignore"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"


@dataclass
class Diagnostic:
    level: Literal["warning", "info"]
    message: str
    tag: str | None = None


@dataclass
class IRNode:
    tag: str
    role: str | None
    strategy: ConversionStrategy
    attributes: dict[str, str] = field(default_factory=dict)
    styles: dict[str, str] = field(default_factory=dict)
    text: str = ""
    children: list[IRNode] = field(default_factory=list)
    responsive_styles: list[tuple[str, dict[str, str]]] = field(default_factory=list)
    state_styles: dict[str, dict[str, str]] = field(default_factory=dict)


@dataclass
class IRDocument:
    title: str
    root: IRNode
    diagnostics: list[Diagnostic] = field(default_factory=list)
