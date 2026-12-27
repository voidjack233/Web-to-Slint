"""Unit tests for static capability tracking, purity boundaries, and injectable Rust env."""

from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from fixtures.rust_backend.capability_fixture import make_capability_ir
from web_to_slint import compile_bundle
from web_to_slint.bundle import compile_ir_bundle
from web_to_slint.capabilities import Capability
from web_to_slint.ir import (
    ConversionStrategy,
    IRCallExpr,
    IRComponent,
    IRConstDecl,
    IRDerivedDecl,
    IRDocument,
    IRFunctionDecl,
    IRLiteralExpr,
    IRNode,
    IRReducerDecl,
    IRReturnAction,
    IRSetStateAction,
    IRStateDecl,
    IRType,
    IRVarRefExpr,
)
from web_to_slint.target_allocation import TargetError


class TestCapabilities(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.path = Path(work.name)

    def test_transitive_capability_propagation_and_signature_separation(self):
        out = self.path / "cap"
        result = compile_ir_bundle(make_capability_ir(), output_dir=out)
        result.write()

        caps = result.plan.capabilities
        self.assertEqual(caps.functions["read_token"], frozenset({Capability.RANDOM}))
        self.assertEqual(caps.functions["stamp_entry"], frozenset({Capability.CLOCK, Capability.RANDOM}))
        self.assertEqual(caps.functions["pure_label"], frozenset())
        self.assertEqual(caps.functions["init_state"], frozenset({Capability.CLOCK, Capability.STORAGE_READ}))
        self.assertEqual(caps.initializers["ws"], frozenset({Capability.CLOCK, Capability.STORAGE_READ}))
        self.assertEqual(caps.events[0], frozenset({Capability.CLOCK, Capability.RANDOM}))
        self.assertEqual(caps.events[1], frozenset({Capability.CLOCK, Capability.RANDOM}))
        self.assertEqual(caps.events[2], frozenset())
        self.assertEqual(caps.reducers["ws"], frozenset({Capability.CLOCK, Capability.RANDOM, Capability.STORAGE_READ}))
        self.assertEqual(caps.rust_dependencies, ())
        self.assertTrue(caps.uses_environment)

        logic = result.files["rust/logic.rs"]
        self.assertIn("pub(super) fn new<E: super::env::Environment>(env: &mut E)", logic)
        self.assertIn("pub(super) fn dispatch_0<E: super::env::Environment>(&mut self, env: &mut E)", logic)
        self.assertIn("pub(super) fn dispatch_1<E: super::env::Environment>(&mut self, env: &mut E)", logic)
        self.assertIn("pub(super) fn dispatch_2(&mut self)", logic)
        self.assertIn("fn refresh(&mut self, changes: Changes)", logic)
        self.assertIn("fn view(&mut self)", logic)
        self.assertIn("fn calculate_0<E: super::env::Environment>(env: &mut E) -> Result<String, &'static str>", logic)
        self.assertIn("fn calculate_1<E: super::env::Environment>(env: &mut E, arg_0: String) -> Result<String, &'static str>", logic)
        self.assertIn("fn calculate_2<E: super::env::Environment>(env: &mut E) -> Result<Record1, &'static str>", logic)
        self.assertIn("pure function pure-label", result.files["ui.slint"])

        self.assertIn("rust/env.rs", result.files)
        self.assertIn("pub use self::bridge::{attach, attach_with_env};", result.files["rust/mod.rs"])
        self.assertIn("pub fn attach_with_env<E: super::env::Environment + 'static>", result.files["rust/bridge.rs"])
        self.assertIn("pub fn attach(ui: &ui::r#App)", result.files["rust/bridge.rs"])
        self.assertIn("pub(super) fn set_post_commit(", result.files["rust/bridge.rs"])

        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["environment"], "rust/env.rs")
        self.assertEqual(manifest["capabilities"], [
            {"name": "clock", "origin": "ecmascript"},
            {"name": "random", "origin": "ecmascript"},
            {"name": "storage.read", "origin": "browser"},
        ])
        self.assertEqual(manifest["rust_dependencies"], [])
        if viewer := shutil.which("slint-viewer"):
            checked = subprocess.run([viewer, "--check", out / "ui.slint"], capture_output=True, text=True, timeout=30)
            self.assertEqual(checked.returncode, 0, checked.stderr)

    def test_pure_bundle_omits_env_module_and_keeps_attach_api(self):
        entry = self.path / "App.tsx"
        entry.write_text("""
import { useReducer } from 'react';
function r(s, a) { return a === 'inc' ? s + 1 : s; }
export default function App() {
  const [n, d] = useReducer(r, 0);
  return <button onClick={() => d('inc')}>{n}</button>;
}
""", encoding="utf-8")
        result = compile_bundle(entry, output_dir=self.path / "pure")
        self.assertFalse(result.plan.capabilities.uses_environment)
        self.assertEqual(result.plan.capabilities.required, frozenset())
        self.assertNotIn("rust/env.rs", result.files)
        self.assertNotIn("attach_with_env", result.files["rust/mod.rs"])
        manifest = json.loads(result.files["manifest.json"])
        self.assertNotIn("environment", manifest)
        self.assertNotIn("capabilities", manifest)
        self.assertNotIn("rust_dependencies", manifest)

    def test_rejects_ambient_capabilities_in_derived_values(self):
        for label, callee, expected in [
            ("clock in derived", "env.clock.now_ms_text", r"'clock' \(ecmascript\).*authored React dependency semantics"),
            ("random in derived", "env.random.next_token", r"'random' \(ecmascript\).*authored React dependency semantics"),
            ("storage.read in derived", "env.storage.get", r"'storage\.read' \(browser\).*authored React dependency semantics"),
            ("storage.write in derived", "env.storage.set", r"'storage\.write' \(browser\).*authored React dependency semantics"),
        ]:
            with self.subTest(case=label):
                args = [IRLiteralExpr("k", IRType.string())] if "storage" in callee else []
                if callee == "env.storage.set":
                    args.append(IRLiteralExpr("v", IRType.string()))
                ir = IRDocument(
                    title="BadDerived",
                    state=[IRStateDecl("n", IRType.int(), IRLiteralExpr(0, IRType.int()))],
                    reducers=[IRReducerDecl("n")],
                    derived=[IRDerivedDecl("bad", IRType.string(), IRCallExpr(callee, args))],
                    root=IRNode(tag="p", role="Text", strategy=ConversionStrategy.DIRECT, dynamic_text=IRVarRefExpr("derived", "bad")),
                )
                with self.assertRaisesRegex(TargetError, expected):
                    compile_ir_bundle(ir, output_dir=self.path / f"bad-{label.replace(' ', '-')}")

    def test_rejects_post_commit_storage_writes_in_init_and_transactions(self):
        init_ir = IRDocument(
            title="BadInit",
            state=[IRStateDecl("s", IRType.string(), IRCallExpr("env.storage.set", [
                IRLiteralExpr("k", IRType.string()), IRLiteralExpr("v", IRType.string()),
            ]))],
            reducers=[IRReducerDecl("s")],
            root=IRNode(tag="p", role="Text", strategy=ConversionStrategy.DIRECT, dynamic_text=IRVarRefExpr("state", "s")),
        )
        with self.assertRaisesRegex(TargetError, r"state initializer 's' cannot use post-commit capability 'storage\.write' \(browser\)"):
            compile_ir_bundle(init_ir, output_dir=self.path / "bad-init")

        txn_ir = IRDocument(
            title="BadTxn",
            state=[IRStateDecl("n", IRType.int(), IRLiteralExpr(0, IRType.int()))],
            reducers=[IRReducerDecl("n")],
            functions=[IRFunctionDecl(
                name="persist",
                params=[],
                return_type=IRType.int(),
                body=[
                    IRReturnAction(IRCallExpr("env.storage.remove", [IRLiteralExpr("k", IRType.string())])),
                ],
            )],
            root=IRNode(tag="button", role="WebButton", strategy=ConversionStrategy.COMPOSITE, text="Save", events={"click": [
                IRSetStateAction("n", IRCallExpr("persist", [])),
            ]}),
        )
        with self.assertRaisesRegex(TargetError, r"cannot use post-commit capability 'storage\.write' \(browser\)"):
            compile_ir_bundle(txn_ir, output_dir=self.path / "bad-txn")

    def test_rejects_ambient_capability_in_slint_owned_state(self):
        ir = IRDocument(
            title="BadSlintState",
            state=[
                IRStateDecl("n", IRType.int(), IRLiteralExpr(0, IRType.int())),
                IRStateDecl("ts", IRType.string(), IRCallExpr("env.clock.now_ms_text", [])),
            ],
            reducers=[IRReducerDecl("n")],
            root=IRNode(tag="p", role="Text", strategy=ConversionStrategy.DIRECT, dynamic_text=IRVarRefExpr("state", "ts")),
        )
        with self.assertRaisesRegex(TargetError, r"Slint-owned state 'ts' initializer cannot use ambient capability 'clock' \(ecmascript\)"):
            compile_ir_bundle(ir, output_dir=self.path / "bad-slint-state")

    def test_json_capability_reports_optional_serde_dependencies_and_origin(self):
        ir = IRDocument(
            title="JsonDep",
            state=[IRStateDecl("s", IRType.string(), IRLiteralExpr("{}", IRType.string()))],
            reducers=[IRReducerDecl("s")],
            derived=[IRDerivedDecl("out", IRType.string(), IRCallExpr("env.json.stringify", [IRVarRefExpr("state", "s")]))],
            root=IRNode(tag="p", role="Text", strategy=ConversionStrategy.DIRECT, dynamic_text=IRVarRefExpr("derived", "out")),
        )
        result = compile_ir_bundle(ir, output_dir=self.path / "json-dep")
        self.assertEqual(result.plan.capabilities.required, frozenset({Capability.JSON}))
        self.assertFalse(result.plan.capabilities.uses_environment)
        self.assertEqual(result.plan.capabilities.rust_dependencies, ("serde", "serde_json"))
        self.assertEqual(result.plan.capabilities.manifest_entries(), [{"name": "json", "origin": "ecmascript"}])
        self.assertIn("js_json_stringify", result.files["rust/logic.rs"])
        self.assertNotIn("rust/env.rs", result.files)
        manifest = json.loads(result.files["manifest.json"])
        self.assertEqual(manifest["rust_dependencies"], ["serde", "serde_json"])
        self.assertEqual(manifest["capabilities"], [{"name": "json", "origin": "ecmascript"}])

        # Verify pure analysis distinguishes JSON's ECMAScript origin and optional deps directly.
        from web_to_slint.capabilities import analyze_capabilities
        from web_to_slint.target_allocation import state_writes, walk

        errors = []
        analysis = analyze_capabilities(
            ir, replace(ir, state=[], derived=[]),
            ir.state, ir.reducers, [], ir.derived, [],
            walk, state_writes, lambda msg, _sp: errors.append(msg),
        )
        self.assertEqual(errors, [])
        self.assertEqual(analysis.required, frozenset({Capability.JSON}))
        self.assertFalse(analysis.uses_environment)
        self.assertEqual(analysis.rust_dependencies, ("serde", "serde_json"))
        self.assertEqual(analysis.manifest_entries(), [{"name": "json", "origin": "ecmascript"}])

    def test_recursive_mutual_indirect_and_unreachable_call_graphs(self):
        ir = IRDocument(
            title="CallGraphs",
            state=[IRStateDecl("label", IRType.string(), IRLiteralExpr("", IRType.string()))],
            reducers=[IRReducerDecl("label")],
            functions=[
                # Direct recursion (pure)
                IRFunctionDecl("pure_rec", [("n", IRType.int())], IRType.int(), [
                    IRReturnAction(IRCallExpr("pure_rec", [IRVarRefExpr("event", "n")])),
                ]),
                # Direct recursion (clock)
                IRFunctionDecl("clock_rec", [], IRType.string(), [
                    IRReturnAction(IRCallExpr("clock_rec", [])),
                ]),
                # Mutual recursion: alpha <-> beta, beta reads clock
                IRFunctionDecl("alpha", [], IRType.string(), [
                    IRReturnAction(IRCallExpr("beta", [])),
                ]),
                IRFunctionDecl("beta", [], IRType.string(), [
                    IRReturnAction(IRCallExpr("alpha", [])),
                ]),
                IRFunctionDecl("beta_leaf", [], IRType.string(), [
                    IRReturnAction(IRCallExpr("env.clock.now_ms_text", [])),
                ]),
                # 3-hop indirect chain: hop1 -> hop2 -> hop3 -> beta_leaf -> clock
                IRFunctionDecl("hop3", [], IRType.string(), [
                    IRReturnAction(IRCallExpr("beta_leaf", [])),
                ]),
                IRFunctionDecl("hop2", [], IRType.string(), [
                    IRReturnAction(IRCallExpr("hop3", [])),
                ]),
                IRFunctionDecl("hop1", [], IRType.string(), [
                    IRReturnAction(IRCallExpr("hop2", [])),
                ]),
                # Unreachable helper using random and storage.read
                IRFunctionDecl("unreachable_env", [], IRType.string(), [
                    IRReturnAction(IRCallExpr("env.random.next_token", [])),
                ]),
            ],
            root=IRNode(
                tag="div", role="container", strategy=ConversionStrategy.COMPOSITE,
                children=[
                    IRNode(tag="button", role="widget", strategy=ConversionStrategy.COMPOSITE, text="Go", events={
                        "click": [IRSetStateAction("label", IRCallExpr("hop1", []))],
                    }),
                ],
            ),
        )
        # Wire alpha -> beta -> beta_leaf and clock_rec -> beta_leaf via extra calls.
        ir.functions[1].body.append(IRReturnAction(IRCallExpr("beta_leaf", [])))
        ir.functions[3].body.append(IRReturnAction(IRCallExpr("beta_leaf", [])))

        from web_to_slint.capabilities import analyze_capabilities
        from web_to_slint.target_allocation import state_writes, walk

        errors: list[str] = []
        result = compile_ir_bundle(ir, output_dir=self.path / "call-graphs")
        caps = result.plan.capabilities
        self.assertEqual(caps.functions["pure_rec"], frozenset())
        self.assertEqual(caps.functions["clock_rec"], frozenset({Capability.CLOCK}))
        self.assertEqual(caps.functions["alpha"], frozenset({Capability.CLOCK}))
        self.assertEqual(caps.functions["beta"], frozenset({Capability.CLOCK}))
        self.assertEqual(caps.functions["hop1"], frozenset({Capability.CLOCK}))
        self.assertEqual(caps.functions["hop2"], frozenset({Capability.CLOCK}))
        self.assertEqual(caps.functions["hop3"], frozenset({Capability.CLOCK}))
        self.assertEqual(caps.functions["unreachable_env"], frozenset({Capability.RANDOM}))
        # Unreachable helper must not pollute required capabilities or manifest.
        self.assertEqual(caps.required, frozenset({Capability.CLOCK}))
        manifest = json.loads(result.files["manifest.json"])
        self.assertEqual(manifest["capabilities"], [{"name": "clock", "origin": "ecmascript"}])
        self.assertEqual(manifest["environment"], "rust/env.rs")

        # Direct analysis with unreachable function also confirms pure_rec stays empty.
        analysis = analyze_capabilities(
            ir, result.plan.slint,
            ir.state, ir.reducers, [], [], result.plan.events,
            walk, state_writes, lambda msg, _sp: errors.append(msg),
        )
        self.assertEqual(errors, [])
        self.assertEqual(analysis.required, frozenset({Capability.CLOCK}))

    def test_constant_indirect_and_child_component_boundaries(self):
        # Constant referencing env.clock indirectly through a helper rejected in derived.
        const_derived_ir = IRDocument(
            title="ConstDerived",
            constants=[IRConstDecl("NOW_TEXT", IRType.string(), IRCallExpr("env.clock.now_ms_text", []))],
            state=[IRStateDecl("n", IRType.int(), IRLiteralExpr(0, IRType.int()))],
            reducers=[IRReducerDecl("n")],
            derived=[IRDerivedDecl("bad", IRType.string(), IRVarRefExpr("const", "NOW_TEXT"))],
            root=IRNode(tag="p", role="text", strategy=ConversionStrategy.DIRECT, dynamic_text=IRVarRefExpr("derived", "bad")),
        )
        with self.assertRaisesRegex(TargetError, r"derived value 'bad' cannot use capability 'clock' \(ecmascript\)"):
            compile_ir_bundle(const_derived_ir, output_dir=self.path / "const-derived")

        # Constant chain -> helper -> clock propagates into hosted function/event.
        const_event_ir = IRDocument(
            title="ConstEvent",
            constants=[
                IRConstDecl("BASE_TS", IRType.string(), IRCallExpr("read_now", [])),
                IRConstDecl("ALIASED_TS", IRType.string(), IRVarRefExpr("const", "BASE_TS")),
            ],
            state=[IRStateDecl("s", IRType.string(), IRLiteralExpr("", IRType.string()))],
            reducers=[IRReducerDecl("s")],
            functions=[
                IRFunctionDecl("read_now", [], IRType.string(), [
                    IRReturnAction(IRCallExpr("env.clock.now_ms_text", [])),
                ]),
            ],
            root=IRNode(tag="button", role="widget", strategy=ConversionStrategy.COMPOSITE, text="Stamp", events={
                "click": [IRSetStateAction("s", IRVarRefExpr("const", "ALIASED_TS"))],
            }),
        )
        res = compile_ir_bundle(const_event_ir, output_dir=self.path / "const-event")
        self.assertEqual(res.plan.capabilities.required, frozenset({Capability.CLOCK}))
        self.assertEqual(res.plan.capabilities.events[0], frozenset({Capability.CLOCK}))

        # Ambient capability inside a child IRComponent is rejected.
        child_comp_ir = IRDocument(
            title="ChildCap",
            state=[IRStateDecl("n", IRType.int(), IRLiteralExpr(0, IRType.int()))],
            reducers=[IRReducerDecl("n")],
            components=[IRComponent(
                name="Child",
                root=IRNode(
                    tag="p", role="text", strategy=ConversionStrategy.DIRECT,
                    dynamic_text=IRCallExpr("env.clock.now_ms_text", []),
                ),
            )],
            root=IRNode(tag="p", role="text", strategy=ConversionStrategy.DIRECT, text="ok"),
        )
        with self.assertRaisesRegex(TargetError, r"Slint UI expressions and lifecycle cannot use ambient capability 'clock' \(ecmascript\)"):
            compile_ir_bundle(child_comp_ir, output_dir=self.path / "child-cap")

    def test_deterministic_generation_across_hash_seeds(self):
        script = (
            "import json, sys\n"
            "from fixtures.rust_backend.capability_fixture import make_capability_ir\n"
            "from web_to_slint.bundle import compile_ir_bundle\n"
            "res = compile_ir_bundle(make_capability_ir(), output_dir=sys.argv[1])\n"
            "out = {k: (v.decode('utf-8') if isinstance(v, bytes) else v) for k, v in res.files.items()}\n"
            "print(json.dumps(out, sort_keys=True))\n"
        )
        repo_root = Path(__file__).resolve().parent.parent
        outputs = []
        for seed in ("1", "42"):
            env = dict(os.environ)
            env["PYTHONHASHSEED"] = seed
            env["PYTHONPATH"] = f"{repo_root}:{repo_root / 'tests'}"
            proc = subprocess.run(
                ["python3", "-c", script, str(self.path / f"det-{seed}")],
                capture_output=True, text=True, check=True, env=env, timeout=30,
            )
            outputs.append(json.loads(proc.stdout))
        self.assertEqual(set(outputs[0].keys()), {
            "ui.slint", "rust/mod.rs", "rust/env.rs", "rust/logic.rs", "rust/bridge.rs", "manifest.json",
        })
        for key in sorted(outputs[0]):
            self.assertEqual(outputs[0][key], outputs[1][key], f"non-deterministic output for {key}")
        self.assertEqual(json.loads(outputs[0]["manifest.json"])["environment"], "rust/env.rs")

    def test_existing_pure_dual_target_fixtures_omit_env_metadata(self):
        fixtures = Path(__file__).resolve().parent / "fixtures" / "rust_backend"
        for label, entry in [
            ("ops", fixtures / "App.tsx"),
            ("reducer", fixtures / "reducer" / "App.tsx"),
        ]:
            with self.subTest(fixture=label):
                result = compile_bundle(entry, output_dir=self.path / f"pure-{label}")
                self.assertFalse(result.plan.capabilities.uses_environment)
                self.assertNotIn("rust/env.rs", result.files)
                self.assertNotIn("attach_with_env", result.files["rust/mod.rs"])
                manifest = json.loads(result.files["manifest.json"])
                self.assertNotIn("environment", manifest)
                self.assertNotIn("capabilities", manifest)
                self.assertNotIn("rust_dependencies", manifest)
