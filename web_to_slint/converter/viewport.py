"""Keep viewport-dependent CSS independent of component intrinsic sizing."""

from __future__ import annotations

import re

from ..ir import IRType
from .ast import (
    SlintComponent, SlintNode, SlintProperty, SlintPropertyDecl,
    _get_prop_value, _set_or_replace_prop,
)
from .symbols import _DocSymbols

# Quoted literals are copied through. Only viewport values in bindings and
# responsive conditions are rewritten, never text or callback bodies.
_VIEWPORT = re.compile(r'"(?:\\.|[^"\\])*"|(?<![\w.-])root\.(width|height)(?![\w-])')
_AXES = ("width", "height")


def take_fixed_overlays(items, condition: str | None = None) -> list[SlintNode]:
    """Promote fixed layers out of clipping/scrolling content within one component."""
    overlays = []
    flow = []
    for item in items:
        if not isinstance(item, SlintNode) or item.for_loop is not None:
            flow.append(item)
            continue
        active = f"({condition}) && ({item.condition})" if condition and item.condition else condition or item.condition
        if item.fixed_overlay:
            item.condition = active
            overlays.append(item)
        else:
            flow.append(item)
            overlays.extend(take_fixed_overlays(item.children, active))
    items[:] = flow
    return overlays



def anchor_component_overlays(overlays: list[SlintNode], root_props: list[SlintProperty]) -> None:
    if not overlays:
        return
    root = SlintNode("Rectangle", properties=root_props)
    base_layer = _get_prop_value(root, "z") or "0"
    layers = [base_layer]
    for overlay in overlays:
        # A component can sit inside a scrolling or positioned ancestor. Offset
        # the local overlay by the component's window position.
        for axis in ("x", "y"):
            offset = _get_prop_value(overlay, axis) or "0px"
            binding = f"({offset}) - root.absolute-position.{axis}"
            _set_or_replace_prop(overlay, SlintProperty(axis, binding, "raw"))
        z = _get_prop_value(overlay, "z")
        layer = z if z is not None else "1"
        layers.append(
            f"({overlay.condition}) ? {layer} : ({base_layer})" if overlay.condition else layer
        )
    # Slint stacks siblings, so a fixed descendant's z only reaches adjacent
    # components when the containing component also participates in stacking.
    _set_or_replace_prop(root, SlintProperty("z", f"max({', '.join(layers)})", "raw"))


def _nodes(items):
    for item in items:
        if isinstance(item, SlintNode):
            yield item
            yield from _nodes(item.children)


def _viewport_bindings(properties, nodes, transform):
    for prop in properties:
        if prop.kind == "raw" and isinstance(prop.value, str):
            prop.value = _VIEWPORT.sub(transform, prop.value)
    for node in nodes:
        for prop in node.properties:
            if prop.kind == "raw" and isinstance(prop.value, str):
                prop.value = _VIEWPORT.sub(transform, prop.value)
        if node.condition:
            node.condition = _VIEWPORT.sub(transform, node.condition)
        if node.for_loop:
            item, index, model = node.for_loop
            node.for_loop = item, index, _VIEWPORT.sub(transform, model)


def connect_viewport_inputs(components: list[SlintComponent], app_children, symbols: _DocSymbols) -> None:
    """Thread window dimensions through reusable components only on axes they use."""
    scopes = {scope.component_name: scope for scope in symbols.component_scopes.values()}
    children = {comp.name: list(_nodes(comp.children)) for comp in components}
    needed: dict[str, set[str]] = {}

    for comp in components:
        axes: set[str] = set()

        def collect(match):
            if axis := match.group(1):
                axes.add(axis)
            return match.group()

        _viewport_bindings(comp.properties, children[comp.name], collect)
        needed[comp.name] = axes

    changed = True
    while changed:
        changed = False
        for comp in components:
            axes = needed[comp.name]
            old = len(axes)
            for node in children[comp.name]:
                axes.update(needed.get(node.element, ()))
            changed |= old != len(axes)

    ports: dict[str, dict[str, str]] = {}
    for comp in components:
        mapping = ports.setdefault(comp.name, {})
        for axis in _AXES:
            if axis in needed[comp.name]:
                name = scopes[comp.name].register("prop", f"#viewport-{axis}", IRType.length(), "viewport")
                mapping[axis] = name
                comp.property_decls.append(SlintPropertyDecl("in", "length", name))

    def connect(nodes, refs):
        for node in nodes:
            for axis, port in ports.get(node.element, {}).items():
                node.properties.append(SlintProperty(port, refs[axis], "raw"))

    for comp in components:
        refs = {axis: f"root.{name}" for axis, name in ports[comp.name].items()}
        _viewport_bindings(
            comp.properties, children[comp.name],
            lambda match: refs[match.group(1)] if match.group(1) else match.group(),
        )
        connect(children[comp.name], refs)
    connect(_nodes(app_children), {axis: f"root.{axis}" for axis in _AXES})
