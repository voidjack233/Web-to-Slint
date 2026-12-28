"""Milestone D numeric integration, regression, determinism, and capability tests."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

from web_to_slint import compile_bundle
from web_to_slint.bundle import compile_ir_bundle
from web_to_slint.ir import (
    ConversionStrategy,
    IRBinaryExpr,
    IRCallExpr,
    IRCollectionDerivation,
    IRCollectionStage,
    IRDerivedDecl,
    IRDocument,
    IRLiteralExpr,
    IRNode,
    IRStateDecl,
    IRType,
    IRVarRefExpr,
    SourceSpan,
)
from web_to_slint.target_allocation import TargetError

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "rust_backend"
sys.path.insert(0, str(FIXTURES))
from numeric_capability_fixture import make_numeric_capability_ir


class TestNumericIntegration(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)

    def _compile(self, code: str, modules: dict[str, str] | None = None):
        app = self.work / "App.tsx"
        app.write_text(code, encoding="utf-8")
        for name, text in (modules or {}).items():
            (self.work / name).write_text(text, encoding="utf-8")
        return compile_bundle(app, output_dir=self.work / "out")

    def test_ternary_struct_float_field_and_const_struct_comparisons(self) -> None:
        cases = [
            ("eq_zero", "return (flag ? a : b).score === 0;"),
            ("eq_both", "return (flag ? a : b).score === (flag ? b : a).score;"),
            ("add_int", "return (flag ? a : b).score + 1;"),
        ]
        for label, body in cases:
            with self.subTest(case=label):
                out_dir = self.work / f"out_{label}"
                app = self.work / f"{label}.tsx"
                app.write_text(
                    f"""
import {{ useState }} from 'react';
type Row = {{ id: string; score: number }};
const LIMITS = {{ min: 0.5, max: 10.5 }};
function helper(flag: boolean, a: Row, b: Row) {{
  {body}
}}
export default function App() {{
  const [flag, setFlag] = useState(false);
  const [a] = useState<Row>({{ id: 'a', score: 1.5 }});
  const [b] = useState<Row>({{ id: 'b', score: 0.5 }});
  const ok = a.score >= LIMITS.min && b.score <= LIMITS.max;
  return <main>
    <button onClick={{() => setFlag(f => !f)}}>Toggle</button>
    <p>{{`${{helper(flag, a, b)}}|${{ok}}`}}</p>
  </main>;
}}
""",
                    encoding="utf-8",
                )
                result = compile_bundle(app, output_dir=out_dir)
                self.assertIn("f64", result.files["rust/logic.rs"])

    def test_pure_usememo_captured_in_let_and_if_in_rust_handlers(self) -> None:
        result = self._compile(
            """
import { useMemo, useState } from 'react';
export default function App() {
  const [count, setCount] = useState(1);
  const [total, setTotal] = useState(0.5);
  const doubled = useMemo(() => count * 2, [count]);
  const ready = useMemo(() => doubled > 0, [doubled]);
  return <main>
    <button onClick={() => {
      const step = doubled;
      if (ready) {
        setTotal(t => t + step + 0.25);
      }
    }}>Apply</button>
    <p>{doubled}</p>
    <p>{ready ? 'y' : 'n'}</p>
    <p>{total}</p>
  </main>;
}
"""
        )
        manifest = json.loads(result.files["manifest.json"])
        self.assertIn("doubled", manifest["snapshot"]["derived"])
        self.assertIn("ready", manifest["snapshot"]["derived"])
        self.assertIn("self.derived_", result.files["rust/logic.rs"].split("fn dispatch_0")[1])

    def test_forwarded_event_field_path_preserves_fine_grained_dependencies(self) -> None:
        result = self._compile(
            """
import { useMemo, useReducer } from 'react';
function weight(score: number, scale: number): number {
  return score * scale;
}
function reducer(state: { rows: { id: string; score: number }[]; scale: number }, action: { type: string; scale: number }) {
  return { ...state, scale: action.scale };
}
export default function App() {
  const [state, dispatch] = useReducer(reducer, { rows: [{ id: 'a', score: 1.5 }], scale: 2.0 });
  const filtered = useMemo(() => state.rows.filter(r => r.score > 0), [state.rows]);
  const projected = useMemo(
    () => filtered.map(r => ({ id: r.id, w: weight(r.score, state.scale) })),
    [filtered, state.scale],
  );
  return <main>
    <button onClick={() => dispatch({ type: 'set', scale: 3.5 })}>Scale</button>
    <p>{projected.length}</p>
  </main>;
}
"""
        )
        manifest = json.loads(result.files["manifest.json"])
        self.assertEqual(manifest["snapshot"]["results"]["projected"]["dependencies"]["derived"], ["filtered"])
        self.assertEqual(manifest["snapshot"]["results"]["projected"]["dependencies"]["state"], ["state"])

    def test_unannotated_usememo_collection_and_shadowed_reducer_params(self) -> None:
        result = self._compile(
            """
import { useMemo, useReducer } from 'react';
function init(seed) {
  return {
    rows: [
      { id: 'a', metrics: { score: 1.5, bonus: null, rank: 1 } },
      { id: 'b', metrics: { score: 2.5, bonus: 0.25, rank: 2 } },
    ],
    selected: null,
    scale: seed,
  };
}
function red(e, t) {
  switch (t.type) {
    case 'select': return { ...e, selected: t.row };
    case 'add': return { ...e, rows: [...e.rows, { id: t.id, metrics: { score: t.score, bonus: t.bonus, rank: t.rank } }] };
    default: return e;
  }
}
function Child({ onPick }) {
  return <button onClick={() => onPick(2)}>Child</button>;
}
export default function App() {
  const [e, t] = useReducer(red, 1.5, init);
  const sorted = useMemo(() => e.rows.toSorted((a, b) => a.metrics.score - b.metrics.score), [e.rows]);
  const proj = useMemo(() => sorted.map(r => ({ id: r.id, score: r.metrics.score, bonus: r.metrics.bonus })), [sorted]);
  return <main>
    {proj.map(e => (
      <div key={e.id}>
        <button onClick={() => t({ type: 'select', row: { id: e.id, metrics: { score: e.score, bonus: e.bonus, rank: 0 } } })}>Pick</button>
        <Child onPick={d => t({ type: 'add', id: e.id + '_c', score: e.score + d, bonus: e.bonus, rank: d })} />
      </div>
    ))}
    <p>{e.selected?.id ?? 'none'}</p>
  </main>;
}
"""
        )
        self.assertEqual([d for d in result.diagnostics if d.level == "warning"], [])
        self.assertIn("row_revision", json.loads(result.files["manifest.json"])["snapshot"]["results"]["proj"])

    def test_deterministic_codegen_for_numeric_integration_and_capabilities(self) -> None:
        ni_app = FIXTURES / "numeric_integration" / "App.tsx"
        ni_a = compile_bundle(ni_app, output_dir=self.work / "ni_a")
        ni_b = compile_bundle(ni_app, output_dir=self.work / "ni_b")
        self.assertEqual(ni_a.files, ni_b.files)

        nc_a = compile_ir_bundle(make_numeric_capability_ir(), output_dir=self.work / "nc_a", frontend_numeric=True)
        nc_b = compile_ir_bundle(make_numeric_capability_ir(), output_dir=self.work / "nc_b", frontend_numeric=True)
        self.assertEqual(nc_a.files, nc_b.files)

        ni_manifest = json.loads(ni_a.files["manifest.json"])
        self.assertEqual(ni_manifest["state_owners"]["panelOpen"], "slint")
        self.assertEqual(ni_manifest["reducers"], ["state"])
        self.assertEqual(ni_manifest["snapshot"]["results"]["projected"]["row_payload"], "payload")
        self.assertEqual(ni_manifest["snapshot"]["results"]["projected"]["row_revision"], "revision")
        self.assertNotIn("environment", ni_manifest)

        nc_manifest = json.loads(nc_a.files["manifest.json"])
        self.assertEqual(nc_manifest["environment"], "rust/env.rs")
        self.assertEqual(
            [c["name"] for c in nc_manifest["capabilities"]],
            ["clock", "random", "storage.read"],
        )
        self.assertEqual(nc_manifest["rust_dependencies"], [])
        self.assertNotIn("tsMs", nc_manifest["snapshot"]["state_fields"])
        self.assertNotIn("int64", nc_a.files["ui.slint"])
        self.assertNotIn("tsMs", nc_a.files["ui.slint"])

    def test_ambient_capability_rejected_in_float_collection_and_float_derived(self) -> None:
        span = SourceSpan("purity.tsx", 1, 1)
        float_list_t = IRType.list_of(IRType.float())
        col_ir = IRDocument(
            title="FloatCapCol",
            source_span=span,
            state=[IRStateDecl("nums", float_list_t, IRLiteralExpr([], float_list_t), collection_owned=True)],
            collection_derivations=[
                IRCollectionDerivation(
                    name="bad",
                    source=IRVarRefExpr("state", "nums"),
                    source_type=float_list_t,
                    fresh_source=False,
                    stages=(
                        IRCollectionStage(
                            operation="filter",
                            input_type=IRType.float(),
                            output_type=float_list_t,
                            expression=IRBinaryExpr(
                                "==",
                                IRCallExpr("env.clock.now_ms_text", []),
                                IRLiteralExpr("0", IRType.string()),
                            ),
                        ),
                    ),
                    dependencies=None,
                    span=span,
                    exclusively_owned=True,
                )
            ],
            root=IRNode("main", "container", ConversionStrategy.DIRECT),
        )
        with self.assertRaisesRegex(TargetError, "clock"):
            compile_ir_bundle(col_ir, output_dir=self.work / "bad_col", frontend_numeric=True)

        derived_ir = IRDocument(
            title="FloatCapDerived",
            source_span=span,
            state=[IRStateDecl("x", IRType.float(), IRLiteralExpr(1.5, IRType.float()))],
            derived=[
                IRDerivedDecl(
                    name="bad",
                    value_type=IRType.string(),
                    expression=IRCallExpr("env.clock.now_ms_text", []),
                )
            ],
            root=IRNode(
                "main", "container", ConversionStrategy.DIRECT,
                children=[IRNode("p", "text", ConversionStrategy.DIRECT, dynamic_text=IRVarRefExpr("derived", "bad"))],
            ),
        )
        with self.assertRaisesRegex(TargetError, "clock"):
            compile_ir_bundle(derived_ir, output_dir=self.work / "bad_der", frontend_numeric=True)

    def test_diagnoses_comma_sequence_and_accepts_nested_nullable_action(self) -> None:
        comma_app = self.work / "comma.tsx"
        comma_app.write_text(
            """
import { useState } from 'react';
export default function App() {
  const [x, setX] = useState(1.5);
  return <main>
    <button onClick={() => setX(2.5)}>Go</button>
    <p>{`${(0, x + 1)}`}</p>
  </main>;
}
""",
            encoding="utf-8",
        )
        with self.assertRaisesRegex(TargetError, "unsupported binary operator ','"):
            compile_bundle(comma_app, output_dir=self.work / "out_comma")

        nested_app = self.work / "nested.tsx"
        nested_app.write_text(
            """
import { useReducer } from 'react';
type Row = { id: string; metrics: { score: number; bonus: number | null } };
type State = { rows: Row[] };
type Action = { type: 'add'; row: Row };
function reducer(state: State, action: Action): State {
  return { rows: [...state.rows, action.row] };
}
export default function App() {
  const [state, dispatch] = useReducer(reducer, {
    rows: [{ id: 'A', metrics: { score: 1.5, bonus: 0.25 } }],
  });
  return <main>
    <button onClick={() => dispatch({ type: 'add', row: { id: 'B', metrics: { score: NaN, bonus: null } } })}>Add</button>
    <p>{state.rows.length}</p>
  </main>;
}
""",
            encoding="utf-8",
        )
        result = compile_bundle(nested_app, output_dir=self.work / "out_nested")
        self.assertIn(".extend(", result.files["rust/logic.rs"])
        self.assertIn("f64::NAN", result.files["rust/logic.rs"])
