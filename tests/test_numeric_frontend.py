"""React frontend inference and allocation against the existing Rust numeric backend."""

import json
from pathlib import Path
import tempfile
import unittest

from web_to_slint import compile_bundle
from web_to_slint.target_allocation import TargetError


class TestNumericFrontend(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)

    def compile(self, code, modules=None):
        app = self.work / "App.tsx"
        app.write_text(code, encoding="utf-8")
        for name, text in (modules or {}).items():
            (self.work / name).write_text(text, encoding="utf-8")
        return compile_bundle(app, output_dir=self.work / "generated")

    def test_reducer_infers_nested_optional_float_from_updates(self):
        for annotation in (False, True):
            with self.subTest(annotated=annotation):
                state_type = ": State" if annotation else ""
                action_type = ": { delta: number | null }" if annotation else ""
                result = self.compile(f"""
import {{useReducer}} from 'react';
import {{increment}} from './math';
type State = {{ data: {{ score: number }}, last: number | null }};
function update(state{state_type}, action{action_type}){state_type} {{
    const delta = action.delta ?? 0;
    return {{ data: {{ score: increment(state.data.score, delta) }}, last: action.delta }};
}}
export default function App() {{
    const [state, dispatch] = useReducer(update, {{ data: {{ score: 0 }}, last: null }});
    return <main>
        <button onClick={{() => dispatch({{ delta: 0.25 }})}}>{{state.data.score}}</button>
        <button onClick={{() => dispatch({{ delta: null }})}}>Reset</button>
        <p>{{state.last ?? 0}}</p>
    </main>
}}
""", {"math.ts": "export const increment = (a: number, b: number): number => a + b;"})
                self.assertIn("score: float", result.files["ui.slint"])
                self.assertIn("last: { tag: int, value: float }", result.files["ui.slint"])
                self.assertIn("Option<f64>", result.files["rust/logic.rs"])
                self.assertIn("js_float_to_string", result.files["rust/logic.rs"])

    def test_scalar_state_lazy_initialization_dependencies_and_backward_promotion(self):
        result = self.compile("""
import {useState} from 'react';
import {halfSum, initialize} from './math';
export default function App() {
    const [big, setBig] = useState<number>(2000000000);
    const [value, setValue] = useState(initialize);
    const adjusted = big + 1;
    const half = halfSum(big, big);
    const average = (adjusted + 1.25) / 2;
    return <main>
        <button onClick={() => setValue(average)}>Update {value}</button>
        <button onClick={() => setBig(n => n + big)}>Checked {half}</button>
    </main>
}
""", {"math.ts": """
export function halfSum(a: number, b: number): number { return (a + b) / 2; }
export function initialize(): number { return .25; }
"""})
        manifest = json.loads(result.files["manifest.json"])
        self.assertEqual(manifest["state_owners"], {"big": "rust", "value": "rust"})
        self.assertEqual(manifest["snapshot"]["derived"]["adjusted"]["type"], "int")
        self.assertEqual(manifest["snapshot"]["derived"]["average"]["dependencies"]["derived"], ["adjusted"])
        self.assertIn("f64::from(arg_0) + f64::from(arg_1)", result.files["rust/logic.rs"])
        self.assertIn("checked_add", result.files["rust/logic.rs"])
        self.assertIn("0.25_f64", result.files["rust/logic.rs"])

    def test_destructured_action_and_structured_helper_keep_concrete_numeric_types(self):
        result = self.compile("""
import {useReducer} from 'react';
import {metrics} from './math';
function reducer(state, { delta }) {
    const { count, total } = metrics({ count: state.count, total: state.total }, delta);
    return { count, total };
}
export default function App() {
    const [state, dispatch] = useReducer(reducer, { count: 0, total: 0 });
    return <button onClick={() => dispatch({ delta: 1.25 })}>{state.total}</button>;
}
""", {"math.ts": """
type Metric = { count: number, total: number };
export function metrics(input: Metric, delta: number): Metric {
    return { count: input.count + 1, total: input.total + delta };
}
"""})
        self.assertIn("count: int", result.files["ui.slint"])
        self.assertIn("total: float", result.files["ui.slint"])
        self.assertIn("checked_add", result.files["rust/logic.rs"])

    def test_special_literals_and_numeric_builtins_including_lexical_shadows(self):
        result = self.compile("""
const Number = { EPSILON: 17 };
const Infinity = 3;
export default function App() {
    return <p>{`${Number.EPSILON}|${Infinity}|${9007199254740993}|${-0}|${NaN}|${1e309}|${-1e309}|${Math["PI"]}|${Boolean(Math.sign(-0))}`}</p>;
}
""")
        logic = result.files["rust/logic.rs"]
        self.assertIn("9007199254740992.0_f64", logic)
        for token in ("-0.0_f64", "f64::NAN", "f64::INFINITY", "f64::NEG_INFINITY", "js_float_truthy"):
            self.assertIn(token, logic)
        self.assertIn("17", logic)
        self.assertIn("3.141592653589793_f64", logic)
        self.assertNotIn("f64::", result.files["ui.slint"])

    def test_float_collection_promotion_and_dependency_order(self):
        result = self.compile("""
import { useMemo, useState } from 'react';
export default function App() {
    const [threshold, setThreshold] = useState(1);
    const [rows, setRows] = useState([1, 2]);
    const minimum = threshold / 2;
    const scaled = rows.map(x => x * 1.25);
    const shown = useMemo(() => scaled.filter(x => x >= minimum), [scaled, minimum]);
    const sum = shown.reduce((acc, value) => acc + value, 0);
    return <main><button onClick={() => setRows(old => [...old, 0.125])}>Append</button>
        <button onClick={() => setThreshold(2)}>{sum}</button></main>;
}
""")
        self.assertEqual(result.plan.collections[0].source_type.element_type.kind, "float")
        index = result.plan.evaluation_order.index
        self.assertLess(index("minimum"), index("shown"))
        self.assertLess(index("scaled"), index("shown"))
        self.assertLess(index("shown"), index("sum"))
        self.assertEqual(result.plan.collections[-1].value_type.kind, "float")

    def test_direct_float_repeater_reads_authoritative_rows(self):
        result = self.compile("""
import { useState } from 'react';
export default function App() {
    const [values, setValues] = useState([1, .25]);
    const [selected, setSelected] = useState(false);
    return <main>
      <button onClick={() => setValues(previous => [...previous, .125])}>Add</button>
      {values.map(value => <button onClick={() => setSelected(value > 0)}>{value}</button>)}
      <p>{selected ? "yes" : "no"}</p>
    </main>;
}
""")
        plan = result.plan
        self.assertEqual(plan.state_owners, {"values": "rust", "selected": "rust"})
        self.assertTrue(plan.events[-1].rows)
        self.assertEqual([t.kind for _, t in plan.events[-1].arguments], ["int", "int"])
        self.assertIn("stale collection row", result.files["rust/logic.rs"])
        self.assertIn("revision: int", result.files["ui.slint"])
        self.assertNotIn("f64::from(arg", result.files["rust/bridge.rs"])

    def test_concat_infers_an_initially_empty_float_collection(self):
        for hint in ("", "<number[]>"):
            with self.subTest(hint=hint):
                result = self.compile(f"""
import {{ useState }} from 'react';
export default function App() {{
    const [values, setValues] = useState{hint}([]);
    const sorted = values.toSorted((a, b) => a - b);
    return <button onClick={{() => setValues(previous => previous.concat(0.125))}}>{{sorted.length}}</button>;
}}
""")
                self.assertEqual(result.plan.collections[0].source_type.element_type.kind, "float")
                self.assertIn("numeric collection sort cannot order NaN keys", result.files["rust/logic.rs"])

    def test_float_derived_integer_model_keeps_revision_checked_callbacks(self):
        result = self.compile("""
import { useState } from 'react';
export default function App() {
    const [values, setValues] = useState([1.25, 2.5]);
    const [picked, setPicked] = useState(0);
    const ids = values.filter(value => value > 0).map((value, i) => i);
    return <main><button onClick={() => setValues([-.125, 2.5])}>Filter</button>
        {ids.map((id, i) => <button key={id} onClick={() => setPicked(i)}>{id}</button>)}
        <p>{picked}</p></main>;
}
""")
        self.assertEqual(result.plan.model_rows["ids"].fields[0].field_type.kind, "int")
        self.assertEqual(result.plan.events[-1].rows[0].collection, "ids")
        self.assertIn("stale collection row callback", result.files["rust/logic.rs"])

    def test_float_scan_result_is_read_from_the_rust_cache_in_a_callback(self):
        result = self.compile("""
import { useState } from 'react';
export default function App() {
    const [values] = useState([16777217.125]);
    const [picked, setPicked] = useState(0);
    const found = values.find(value => value > 0);
    return <button onClick={() => setPicked(found ?? 0)}>{picked}</button>;
}
""")
        self.assertFalse(result.plan.events[0].arguments)
        self.assertIn("self.collection_0", result.files["rust/logic.rs"].split("fn dispatch_0")[1])

    def test_diagnoses_unsupported_float_sort_and_component_calculations(self):
        for code, diagnostic in [
            ("""import { useState } from 'react';
export default function App() {
    const [rows] = useState([{ score: .25 }, { score: null }]);
    const sorted = rows.toSorted((a, b) => a.score - b.score);
    return <p>{sorted.length}</p>;
}""", "nullable operands"),
            ("""import { useState } from 'react';
export default function App() {
    const [rows] = useState([.25]);
    return <main>{rows.map(x => x > 0 ? <p>hit</p> : null)}</main>;
}""", "repeater predicates"),
            ("""import { useState } from 'react';
function Child({ n }: { n: number }) { return <p>{n + 1}</p>; }
export default function App() {
    const [n] = useState(0.25);
    return <Child n={n} />;
}""", "floating-point logic inside component"),
        ]:
            with self.subTest(diagnostic=diagnostic), self.assertRaisesRegex(TargetError, diagnostic):
                self.compile(code)
            self.assertFalse((self.work / "generated").exists())
