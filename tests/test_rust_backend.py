"""Semantic, allocation, and output contract for the compiled Rust target."""

import json
import os
from dataclasses import replace
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from test_reactive_types import _RUNTIME
from web_to_slint import compile_bundle, compile_file
from web_to_slint.ir import (
    IRBinaryExpr, IRCallExpr, IRCollectionMutateAction, IRIfAction, IRIndexExpr,
    IRLetAction, IRListLiteralExpr, IRLiteralExpr, IRSetStateAction, IRType, IRVarRefExpr,
)
from web_to_slint.rust import ast as rust
from web_to_slint.rust.emitter import expr_code
from web_to_slint.rust.lower import RustLowerer
from web_to_slint.target_allocation import TargetError, allocate_targets


FIXTURE = Path(__file__).parent / "fixtures" / "rust_backend"


class TestRustBackend(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.path = Path(work.name)

    def source(self, text=None):
        if text is None:
            return FIXTURE / "App.tsx"
        (self.path / "label.ts").write_text((FIXTURE / "label.ts").read_text())
        entry = self.path / "App.tsx"
        entry.write_text(text)
        return entry

    def test_typed_collection_and_single_owner(self):
        result = compile_bundle(self.source(), output_dir=self.path / "generated")
        plan = result.plan
        self.assertEqual(plan.state_owners, {"rows": "rust", "query": "rust", "popup": "slint"})
        self.assertEqual([s.name for s in plan.slint.state], ["popup"])
        self.assertEqual(plan.collection.stages[0].operation, "filter")
        self.assertEqual(plan.collection.value_type.element_type.kind, "struct")
        self.assertIsInstance(plan.collection.stages[1].expression, IRCallExpr)
        self.assertEqual([d.name for d in plan.collection.dependencies], ["rows", "query"])
        self.assertEqual([t for _, t in plan.events[0].arguments], [IRType.string()])
        self.assertEqual(plan.semantic.collection_derivations, [plan.collection])
        slint = result.files["ui.slint"]
        self.assertIn("in property <W2sSnapshot> w2s-snapshot", slint)
        self.assertIn("root.w2s-snapshot.count", slint)
        self.assertIn("if root.w2s-snapshot.empty", slint)
        self.assertIn("for item-row in root.shown", slint)
        self.assertNotIn("text <=> root.query", slint)
        standalone = compile_file(self.source(), enable_react=True)
        self.assertTrue(any("requires the slint-rust target" in d.message for d in standalone.diagnostics))
        self.assertNotIn("W2sSnapshot", standalone.code)

    def test_production_symbols_and_minified_arrow_temporaries(self):
        entry = self.path / "index.html"
        entry.write_text('<script type="module" src="/entry.js"></script>')
        (self.path / "entry.js").write_text(_RUNTIME + """
function c(){let[e,t]=R.useState([{id:1,title:"Alpha"}]),[n,r]=R.useState("A"),
    s=R.useMemo(()=>e.filter(e=>e.title.startsWith(n)).map(e=>{var t;
      return {id:e.id,text:(t=e.title)==="Alpha"?"A":t}
    }),[e,n]);
  return J.jsxs("main",{children:[
    J.jsx("input",{value:n,onChange:e=>r(e.target.value)}),
    J.jsx("button",{onClick:()=>t(e=>[...e,{id:2,title:"B"}]),children:"Add"}),
    s.length===0&&J.jsx("p",{children:"Empty"}),
    s.map(e=>J.jsx("p",{children:e.text},e.id))]})
}
D.createRoot(document.getElementById("root")).render(J.jsx(c,{}));
""")
        result = compile_bundle(entry, output_dir=self.path / "generated")
        self.assertEqual(result.plan.state_owners, {"e": "rust", "n": "rust"})
        self.assertIn(".starts_with(", result.files["rust/logic.rs"])
        self.assertIn("root.w2s-snapshot.empty", result.files["ui.slint"])
        self.assertFalse(any(d.level == "warning" for d in result.diagnostics))

    def test_publication_and_existing_directory(self):
        destination = self.path / "generated"
        result = compile_bundle(self.source(), output_dir=destination)
        self.assertFalse(destination.exists())
        result.write()
        expected = {"ui.slint", "rust/mod.rs", "rust/logic.rs", "rust/bridge.rs", "manifest.json"}
        self.assertEqual({p.relative_to(destination).as_posix() for p in destination.rglob("*") if p.is_file()}, expected)
        manifest = json.loads((destination / "manifest.json").read_text())
        self.assertEqual(manifest["interface_version"], 1)
        self.assertEqual(manifest["callbacks"][0]["parameters"], ["string"])
        with self.assertRaises(FileExistsError):
            result.write()
        self.assertEqual((destination / "ui.slint").read_text(), result.files["ui.slint"])
        if viewer := shutil.which("slint-viewer"):
            checked = subprocess.run([viewer, "--check", destination / "ui.slint"], capture_output=True, text=True, timeout=30)
            self.assertEqual(checked.returncode, 0, checked.stderr)

    def test_declines_semantic_gaps(self):
        original = self.source().read_text()
        for old, new, error in [
            ("[rows, query]);", "[rows]);", "dependency array omits query"),
            ("setQuery('b')", "{ setQuery('b'); setPopup(value => !value); }", "mix Rust state writes"),
            ("shown.length}</button>", "rows.length}</button>", "escapes its owning transaction"),
            (".filter(row =>", ".filter((row, index, input) =>", "original array argument"),
            ("const shown", "const sorted = rows.sort(); const shown", "shared in-place"),
        ]:
            with self.subTest(error=error):
                output = self.path / "generated"
                with self.assertRaisesRegex(TargetError, error) as exc:
                    compile_bundle(self.source(original.replace(old, new, 1)), output_dir=output)
                self.assertTrue(exc.exception.diagnostics[0].source)
                self.assertFalse(output.exists())

    def test_terminal_ui_patch_preserves_slint_state_ownership(self):
        source = self.source().read_text().replace(
            "setQuery('b')", "{ setQuery('b'); setPopup(!popup); }", 1,
        )
        result = compile_bundle(self.source(source), output_dir=self.path / "generated")
        self.assertEqual(result.plan.state_owners["popup"], "slint")
        self.assertEqual(result.plan.state_owners["query"], "rust")
        manifest = json.loads(result.files["manifest.json"])
        self.assertEqual(manifest["snapshot"]["ui_state"], result.plan.ui_fields)
        self.assertIn("in-out property <W2sSnapshot> w2s-snapshot", result.files["ui.slint"])
        self.assertIn("root.w2s-snapshot.ui-value-0", result.files["ui.slint"])

    def test_plain_derivation_and_lifecycle_boundary(self):
        original = self.source().read_text()
        plain = original.replace("useMemo(() => rows.filter", "rows.filter").replace("})), [rows, query]);", "}));")
        output = self.path / "generated"
        result = compile_bundle(self.source(plain), output_dir=output)
        self.assertIsNone(result.plan.collection.dependencies)
        self.assertEqual(result.plan.state_owners["query"], "rust")

        effect = original.replace("import {useState, useMemo}", "import {useState, useMemo, useEffect}").replace(
            "  return <main>", "  useEffect(() => setPopup(query === 'a'), [query]);\n  return <main>",
        )
        with self.assertRaisesRegex(TargetError, "hosted lifecycle scheduling"):
            compile_bundle(self.source(effect), output_dir=output)

    def test_relocatable_assets_and_deterministic_emission(self):
        svg = '<svg xmlns="http://www.w3.org/2000/svg" width="8" height="8"><rect width="8" height="8"/></svg>'
        for filename in ("logo.svg", "duplicate.svg"):
            (self.path / filename).write_text(svg, encoding="utf-8")
        entry = self.source(
            "import logo from './logo.svg';\n" + self.source().read_text().replace(
                "  return <main>", "  return <main><img src={logo}/><img src=\"./duplicate.svg\"/>",
            ),
        )
        first, second = self.path / "first output", self.path / "nested" / "second output"
        for seed, destination in (("1", first), ("43", second)):
            subprocess.run(
                [sys.executable, "-m", "web_to_slint.cli", entry, "--target", "slint-rust", "--out-dir", destination],
                check=True, capture_output=True, text=True, env={**os.environ, "PYTHONHASHSEED": seed}, timeout=30,
            )
        contents = lambda directory: {
            file.relative_to(directory): file.read_bytes() for file in directory.rglob("*") if file.is_file()
        }
        self.assertEqual(contents(first), contents(second))
        assets = json.loads((first / "manifest.json").read_text())["assets"]
        self.assertEqual(len(assets), 1)
        self.assertEqual((first / assets[0]).read_text(), svg)
        self.assertEqual((first / "ui.slint").read_text().count(assets[0]), 2)
        (self.path / "logo.svg").unlink()
        (self.path / "duplicate.svg").unlink()
        relocated = first.rename(self.path / "relocated output")
        if viewer := shutil.which("slint-viewer"):
            checked = subprocess.run([viewer, "--check", relocated / "ui.slint"], capture_output=True, text=True, timeout=30)
            self.assertEqual(checked.returncode, 0, checked.stderr)

    def test_late_unsupported_action_never_publishes(self):
        source = self.source().read_text()
        changed = source.replace("      setQuery('a');", "      setQuery(query.toUpperCase());")
        entry = self.source(changed)
        destination = self.path / "unpublished"
        with self.assertRaisesRegex(TargetError, "unsupported operation 'str.to_uppercase'") as exc:
            compile_bundle(entry, output_dir=destination)
        self.assertEqual(exc.exception.diagnostics[0].line, changed[:changed.index('    <button onClick={() => {')].count("\n") + 1)
        cli = subprocess.run(
            [sys.executable, "-m", "web_to_slint.cli", entry, "--target", "slint-rust", "--out-dir", destination],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(cli.returncode, 1)
        self.assertIn("unsupported operation 'str.to_uppercase'", cli.stderr)
        self.assertFalse(destination.exists())
        self.assertEqual(list(self.path.glob(".web-to-slint-*")), [])

    def test_index_proof_is_invalidated_after_a_shrink(self):
        plan = compile_bundle(self.source(), output_dir=self.path / "output").plan
        source = plan.collection.source
        index = IRVarRefExpr("local", "index")
        zero = IRLiteralExpr(0, IRType.int())
        guard = IRBinaryExpr("&&", IRBinaryExpr(">=", index, zero),
                             IRBinaryExpr("<", index, IRCallExpr("len", [source])))
        element = plan.collection.source_type.element_type
        for resize in (
            IRCollectionMutateAction(source, "remove", index),
            IRSetStateAction(source.name, IRListLiteralExpr([], element)),
        ):
            with self.subTest(resize=resize):
                event = plan.events[0]
                event.actions = [IRLetAction("index", IRType.int(), zero), IRIfAction(guard, [
                    resize, IRLetAction("row", element, IRIndexExpr(source, index)),
                ])]
                with self.assertRaisesRegex(TargetError, "compiler-proven in-bounds"):
                    RustLowerer(plan).logic()

    def test_rust_emitter_preserves_unicode_and_unary_precedence(self):
        literal = 'A\x85B\u2028C\u2029D'
        self.assertEqual(expr_code(rust.Literal(literal)), '"A\\u{85}B\\u{2028}C\\u{2029}D"')
        self.assertEqual(expr_code(rust.Method(rust.Literal(-2), "to_string")), "(-2).to_string()")

    def test_fresh_sort_chains_and_scan_only_contract(self):
        entry = self.source("""
import {useState} from 'react';
export default function App() {
  const [rows] = useState<{label:string}[]>([]);
  const fresh = rows.slice().sort((a,b) => a.label < b.label ? -1 : a.label > b.label ? 1 : 0);
  const found = fresh.find(row => row.label === 'x');
  const all = fresh.every(row => row.label !== '');
  return <div>{found?.label ?? 'missing'}{all ? 'all' : 'not all'}</div>;
}
""")
        result = compile_bundle(entry, output_dir=self.path / "generated")
        self.assertEqual(result.plan.state_owners, {"rows": "rust"})
        self.assertEqual([stage.operation for stage in result.plan.collections[0].stages], ["slice", "sort"])
        self.assertEqual(
            result.plan.collections[1].value_type,
            IRType.nullable(result.plan.collections[0].value_type.element_type, "undefined"),
        )
        self.assertIn(".sort_by(", result.files["rust/logic.rs"])

        scan_only = self.source(entry.read_text().replace(
            "  const fresh = rows.slice().sort((a,b) => a.label < b.label ? -1 : a.label > b.label ? 1 : 0);\n", "",
        ).replace("fresh.", "rows."))
        result = compile_bundle(scan_only, output_dir=self.path / "scan-only")
        snapshot = json.loads(result.files["manifest.json"])["snapshot"]
        self.assertIsNone(snapshot["model"])
        self.assertIn("found", snapshot["results"])
        self.assertNotIn("struct PublishedRows", result.files["rust/bridge.rs"])
        self.assertIn("map_or_else", result.files["rust/bridge.rs"])

    def test_comparator_and_scan_rejections(self):
        template = """
import {useState} from 'react';
export default function App() {
  const [rows] = useState([{rank:1,label:'one'}]);
  const alias = rows;
  const output = EXPRESSION;
  return <p>Collection</p>;
}
"""
        for expr, diagnostic in [
            ("alias.sort((a,b) => a.rank - b.rank)", "shared in-place .sort()"),
            ("rows.toSorted()", "default ordering is only supported for primitive rows"),
            ("rows.toSorted((a,b) => a.rank - b.rank + 1)", "provable numeric or string key"),
            ("rows.some(row => { row.rank = 1; return true; })", "mutation"),
            ("rows.find((row, index, source) => true)", "original array argument"),
            ("rows.reduce((acc,row) => acc + row.rank)", "explicit initializer"),
            ("rows.reduce((acc,row) => ({sum:acc.sum + row.rank, extra:true}), {sum:0})",
             "preserve its initializer's accumulator type"),
            ("[1,,3].find(value => value === 3)", "sparse arrays"),
        ]:
            with self.subTest(expr=expr):
                with self.assertRaisesRegex(TargetError, diagnostic):
                    compile_bundle(self.source(template.replace("EXPRESSION", expr)), output_dir=self.path / "invalid")
                self.assertFalse((self.path / "invalid").exists())

    def test_typed_dependency_order_and_shared_projection(self):
        entry = self.source("""
import {useMemo, useState} from 'react';
export default function App() {
  const [rows] = useState([{id:1, weight:2}]);
  const [limit] = useState(1);
  const subset = rows.filter(row => row.weight >= limit).map(row => ({id:row.id, weight:row.weight}));
  const stats = subset.reduce((acc,row) => ({total:acc.total + row.weight}), {total:0});
  const projected = useMemo(() => subset.map(row => ({id:row.id, total:stats.total})), [subset, stats]);
  return <main>{projected.map(row => <p key={row.id}>{row.total}</p>)}</main>;
}
""")
        result = compile_bundle(entry, output_dir=self.path / "generated")
        self.assertEqual(result.plan.sources, {"rows"})
        self.assertEqual(result.plan.collection_dependencies["subset"].state, ("rows", "limit"))
        self.assertEqual(result.plan.collection_dependencies["stats"].derived, ("subset",))
        self.assertEqual(result.plan.collection_dependencies["projected"].derived, ("subset", "stats"))
        self.assertIn(".push(&*row)", result.files["rust/logic.rs"])
        reordered = replace(result.plan.semantic, collection_derivations=list(reversed(result.plan.collections)))
        self.assertEqual([c.name for c in allocate_targets(reordered).collections], ["subset", "stats", "projected"])
        subset, stats, projected = result.plan.collections
        cyclic = replace(subset, dependencies=[
            IRVarRefExpr("state", "rows"), IRVarRefExpr("state", "limit"), IRVarRefExpr("derived", "projected"),
        ])
        with self.assertRaisesRegex(TargetError, "circular collection dependency: subset -> projected -> subset"):
            allocate_targets(replace(result.plan.semantic, collection_derivations=[cyclic, stats, projected]))

    def test_collection_cycles_and_forward_reads_are_diagnosed(self):
        for declarations, expected in (
            ("const a = b.filter(x => x > 0); const b = a.map(x => x);", "circular dependency"),
            ("const a = b.filter(x => x > 0); const b = [1, 2].map(x => x);", "forward capture of 'b'"),
        ):
            with self.subTest(declarations=declarations):
                entry = self.source(f"export default function App() {{ {declarations} return <p>{{a.length}}</p>; }}")
                with self.assertRaisesRegex(TargetError, expected):
                    compile_bundle(entry, output_dir=self.path / "invalid")
