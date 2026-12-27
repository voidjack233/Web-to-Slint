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

    def test_diagnoses_float_collections_and_component_calculations(self):
        for code, diagnostic in [
            ("""import { useState } from 'react';
export default function App() {
    const [rows, setRows] = useState([1, 2]);
    const doubled = rows.map(x => x * 1.25);
    return <p>{doubled.length}</p>;
}""", "floating-point collection"),
            ("""import { useState } from 'react';
export default function App() {
    const [threshold, setThreshold] = useState(0.5);
    const [rows] = useState([{ id: 1 }, { id: 2 }]);
    const sorted = rows.toSorted((a, b) => threshold > 0 ? a.id - b.id : b.id - a.id);
    return <main><button onClick={() => setThreshold(-0.25)}>Reverse</button>
        {sorted.map(row => <p key={row.id}>{row.id}</p>)}</main>;
}""", "floating-point collection operations"),
            ("""import { useState } from 'react';
function Child({ n }: { n: number }) { return <p>{n + 1}</p>; }
export default function App() {
    const [n] = useState(0.25);
    return <Child n={n} />;
}""", "floating-point logic inside component"),
        ]:
            with self.subTest(diagnostic=diagnostic), self.assertRaisesRegex(TargetError, diagnostic):
                self.compile(code)
