"""The coordinated Slint and Rust compilation artifact set."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .converter import WindowConstraints
from .converter.ast import SlintProperty
from .ir import Diagnostic, IRAssetExpr, IRDocument
from .registry import Registry
from .rust.bridge import BridgeLowerer
from .rust.emitter import emit
from .rust.env import emit_env_module
from .rust.lower import RustLowerer
from .target_allocation import TargetError, TargetPlan, allocate_targets, walk


@dataclass
class BundleResult:
    plan: TargetPlan
    output_dir: Path
    files: dict[str, str | bytes]
    diagnostics: list[Diagnostic]

    def write(self) -> None:
        """Publish a complete bundle to a fresh directory on the same filesystem."""
        destination = self.output_dir
        if os.path.lexists(destination):
            raise FileExistsError(f"bundle output directory already exists: {destination}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        staged = Path(tempfile.mkdtemp(prefix=".web-to-slint-", dir=destination.parent))
        try:
            for relative, content in self.files.items():
                path = Path(relative)
                if path.is_absolute() or ".." in path.parts:
                    raise ValueError(f"invalid bundle artifact path: {relative}")
                path = staged / path
                path.parent.mkdir(parents=True, exist_ok=True)
                if isinstance(content, bytes):
                    path.write_bytes(content)
                else:
                    path.write_text(content, encoding="utf-8", newline="\n")
            staged.rename(destination)
        finally:
            if staged.exists():
                shutil.rmtree(staged)


def compile_bundle(
    entry_path: str | Path,
    *,
    output_dir: str | Path,
    registry: Registry | None = None,
    window_constraints: WindowConstraints | None = None,
    extra_css: list[str | Path] | None = None,
    base_url: str | None = None,
    assume_hover: bool = True,
) -> BundleResult:
    """Compile a React source entry or bundle HTML to coordinated Slint and Rust."""
    from . import compile_ir
    from .react import parse_react_entry_file, parse_react_from_html
    from .react.react_lowerer import lower_react_app_to_ir
    from .react.tsx_parser import _DYNAMIC_RECORD_TYPES
    from .vite import extract_vite_base_url

    source = Path(entry_path).resolve()
    destination = Path(output_dir)
    output = destination.parent.resolve() / destination.name
    diagnostics: list[Diagnostic] = []
    record_types = _DYNAMIC_RECORD_TYPES.set(True)
    try:
        if source.suffix.lower() in (".tsx", ".jsx", ".ts", ".js", ".mjs"):
            resolved_base = base_url or "/"
            model = parse_react_entry_file(source, base_url=resolved_base)
        else:
            resolved_base = base_url or extract_vite_base_url(source.parent, diagnostics=diagnostics) or "/"
            model = parse_react_from_html(source.read_text(encoding="utf-8"), source.parent, base_url=resolved_base)
    finally:
        _DYNAMIC_RECORD_TYPES.reset(record_types)

    assets: dict[str, bytes] = {}
    asset_names: dict[Path, str] = {}

    def package_asset(path: Path) -> str:
        if path not in asset_names:
            content = path.read_bytes()
            suffix = path.suffix.lower()
            if not suffix[1:].isascii() or not suffix[1:].isalnum():
                suffix = ""
            name = f"assets/{hashlib.sha256(content).hexdigest()}{suffix}"
            assets[name] = content
            asset_names[path] = name
        return asset_names[path]

    semantic = lower_react_app_to_ir(
        model, registry=registry, output_dir=output,
        extra_css=extra_css, base_url=resolved_base, assume_hover=assume_hover,
        materialize_collections=True, asset_path=package_asset,
    )
    semantic.diagnostics[:0] = diagnostics
    return compile_ir_bundle(
        semantic, output_dir=output, registry=registry,
        window_constraints=window_constraints, assets=assets, frontend_numeric=True,
    )


def compile_ir_bundle(
    semantic: IRDocument,
    *,
    output_dir: str | Path,
    registry: Registry | None = None,
    window_constraints: WindowConstraints | None = None,
    assets: dict[str, bytes] | None = None,
    allow_float: bool = True,
    frontend_numeric: bool = False,
) -> BundleResult:
    """Compile a typed semantic IRDocument into coordinated Slint and Rust artifacts."""
    from . import compile_ir

    destination = Path(output_dir)
    output = destination.parent.resolve() / destination.name
    assets = dict(assets or {})
    plan = allocate_targets(semantic, allow_float=allow_float, frontend_numeric=frontend_numeric)
    rust = RustLowerer(plan)
    logic = rust.logic()
    bridge = BridgeLowerer(plan, rust.domain, rust.fields, rust.timer_callbacks).lower()
    result = compile_ir(plan.slint, registry=registry, window_constraints=window_constraints)
    if problems := [d for d in result.diagnostics if d.level == "warning"]:
        raise TargetError(problems)
    used_assets = sorted(assets.keys() & {
        *(asset.path for asset in walk(plan.slint) if isinstance(asset, IRAssetExpr)),
        *(prop.value for prop in walk(result.slint_doc)
          if isinstance(prop, SlintProperty) and prop.kind == "image" and isinstance(prop.value, str)),
    })
    primary = next((f for f in plan.collection_fields.values() if f.count is not None), None)
    caps = plan.capabilities
    manifest = {
        "interface_version": 1,
        "slint_version": "1.19.1",
        "root": result.slint_doc.component_name,
        "slint": "ui.slint",
        "rust": "rust/mod.rs",
        "assets": used_assets,
        "snapshot": {
            "property": bridge.snapshot_property,
            "type": bridge.snapshot_type,
            "model": primary.value if primary else None,
            "count": primary.count if primary else None,
            "empty": primary.empty if primary else None,
            "ready": "ready",
            "state_fields": plan.scalar_fields,
            "results": {
                c.name: {
                    "field": plan.collection_fields[c.name].value,
                    "count": plan.collection_fields[c.name].count,
                    "empty": plan.collection_fields[c.name].empty,
                    "type": str(c.value_type),
                    **({"row_payload": "payload", "row_revision": "revision"} if c.name in plan.model_rows else {}),
                    "dependencies": {
                        "state": plan.collection_dependencies[c.name].state,
                        "derived": plan.collection_dependencies[c.name].derived,
                    },
                }
                for c in plan.collections
            },
            **({"ui_state": plan.ui_fields} if plan.ui_fields else {}),
            **({"derived": {
                d.name: {
                    "field": plan.derived_fields[d.name],
                    "type": str(d.value_type),
                    "dependencies": {
                        "state": d.dependencies.state,
                        "derived": d.dependencies.derived,
                    },
                }
                for d in plan.hosted_derived if d.name in plan.derived_fields
            }} if plan.derived_fields else {}),
        },
        **({"reducers": [r.state_name for r in plan.reducers]} if plan.reducers else {}),
        **({"environment": "rust/env.rs"} if caps.uses_environment else {}),
        **({"capabilities": caps.manifest_entries()} if caps.required else {}),
        **({"rust_dependencies": list(caps.rust_dependencies)} if caps.required else {}),
        "state_owners": plan.state_owners,
        "attachment_callback": bridge.attachment_callback,
        "callbacks": [
            {"name": name, "parameters": [str(t) for _, t in port.arguments]}
            for name, port in zip(bridge.events, plan.events)
        ],
    }
    if caps.uses_environment:
        mod_rs = (
            "// Generated by Web-to-Slint.\n"
            "pub mod env;\n"
            "mod logic;\n"
            "mod bridge;\n"
            "pub use self::bridge::{attach, attach_with_env};\n"
        )
        env_files = {"rust/env.rs": emit_env_module(uses_jiff=caps.uses_jiff)}
    else:
        mod_rs = "// Generated by Web-to-Slint.\nmod logic;\nmod bridge;\npub use self::bridge::attach;\n"
        env_files = {}
    return BundleResult(plan, output, {
        "ui.slint": result.code,
        "rust/mod.rs": mod_rs,
        **env_files,
        "rust/logic.rs": emit(logic),
        "rust/bridge.rs": emit(bridge.module),
        "manifest.json": json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        **{name: assets[name] for name in used_assets},
    }, result.diagnostics)
