"""Unit and diagnostic tests for Rust-owned useReducer() translation."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from test_reactive_types import _RUNTIME
from web_to_slint import compile_bundle, compile_file
from web_to_slint.target_allocation import TargetError


FIXTURE = Path(__file__).parent / "fixtures" / "rust_backend" / "reducer"


class TestRustReducers(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.path = Path(work.name)

    def write_files(self, files: dict[str, str], entry: str = "App.tsx") -> Path:
        for name, content in files.items():
            target = self.path / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        return self.path / entry

    def test_reducer_fixture_tsx_manifest_and_slint_check(self):
        out = self.path / "out"
        result = compile_bundle(FIXTURE / "App.tsx", output_dir=out)
        result.write()
        self.assertEqual(result.plan.state_owners, {"ws": "rust", "stepState": "rust", "panelOpen": "slint"})
        self.assertEqual([r.state_name for r in result.plan.reducers], ["ws", "stepState"])
        self.assertEqual([d.name for d in result.plan.hosted_derived], ["summary"])
        self.assertEqual([c.name for c in result.plan.collections], ["visible", "doneCount"])
        self.assertEqual(result.plan.tracked_state_fields, {"ws": (("onlyOpen",), ("tasks",))})
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["reducers"], ["ws", "stepState"])
        self.assertIn("summary", manifest["snapshot"]["derived"])
        self.assertIn("visible", manifest["snapshot"]["results"])
        self.assertIn("doneCount", manifest["snapshot"]["results"])
        self.assertIn("enum Nullable<T>", result.files["rust/logic.rs"])
        self.assertIn("fn js_trim(", result.files["rust/logic.rs"])
        self.assertIn("fn ingest_", result.files["rust/bridge.rs"])
        if viewer := shutil.which("slint-viewer"):
            checked = subprocess.run([viewer, "--check", out / "ui.slint"], capture_output=True, text=True, timeout=30)
            self.assertEqual(checked.returncode, 0, checked.stderr)

    def test_reducer_with_full_typescript_annotations_narrows_int_fields(self):
        entry = self.write_files({
            "reducer.ts": """
export type Subtask = { id: number; label: string; done: boolean };
export type Task = { id: number; title: string; done: boolean; subtasks: Subtask[] };
export type State = { tasks: Task[]; count: number; note: string | null; lastNote: string | null | undefined };
export type Action =
  | { type: 'inc' }
  | { type: 'add'; title: string; note: string | null }
  | { type: 'clear' };

export function reducer(state: State, action: Action): State {
  switch (action.type) {
    case 'inc':
      return { ...state, count: state.count + 1 };
    case 'add':
      return {
        ...state,
        tasks: [...state.tasks, { id: state.count, title: action.title.trim(), done: false, subtasks: [] }],
        note: action.note,
      };
    case 'clear':
      return { ...state, note: null, lastNote: null };
    default:
      return state;
  }
}
""",
            "App.tsx": """
import { useMemo, useReducer } from 'react';
import { reducer } from './reducer';

export default function App() {
  const [state, dispatch] = useReducer(reducer, {
    tasks: [{ id: 1, title: 'One', done: false, subtasks: [{ id: 10, label: 'Sub', done: false }] }],
    count: 2,
    note: 'hi',
    lastNote: undefined,
  });
  const open = useMemo(() => state.tasks.filter(t => !t.done).map(t => ({ id: t.id, title: t.title })), [state.tasks]);
  return (
    <main>
      <button onClick={() => dispatch({ type: 'inc' })}>Inc</button>
      <button onClick={() => dispatch({ type: 'add', title: ' Two ', note: null })}>Add</button>
      <button onClick={() => dispatch({ type: 'clear' })}>Clear</button>
      <p>{state.count}</p>
      {open.map(row => <p key={row.id}>{row.title}</p>)}
    </main>
  );
}
""",
        })
        result = compile_bundle(entry, output_dir=self.path / "out")
        self.assertEqual(result.plan.state_owners, {"state": "rust"})
        self.assertEqual([r.state_name for r in result.plan.reducers], ["state"])
        self.assertIn("i32", result.files["rust/logic.rs"])

    def test_reducer_alone_without_collection_derivation(self):
        entry = self.write_files({
            "App.tsx": """
import { useReducer } from 'react';
function reducer(state, action) {
  switch (action) {
    case 'inc': return state + 1;
    case 'dec': return state - 1;
    case 'reset': return 0;
    default: return state;
  }
}
export default function App() {
  const [count, dispatch] = useReducer(reducer, 0);
  return (
    <main>
      <button onClick={() => { dispatch('inc'); dispatch('inc'); }}>+2</button>
      <button onClick={() => dispatch('dec')}>-</button>
      <button onClick={() => dispatch('reset')}>Reset</button>
      <p>{count}</p>
    </main>
  );
}
""",
        })
        result = compile_bundle(entry, output_dir=self.path / "out")
        self.assertEqual(result.plan.collections, [])
        self.assertEqual([r.state_name for r in result.plan.reducers], ["count"])
        self.assertNotIn("struct PublishedRows", result.files["rust/bridge.rs"])

    def test_minified_bundle_reducer_with_dynamic_switch_and_fallthrough(self):
        entry = self.write_files({
            "index.html": '<script type="module" src="/entry.js"></script>',
            "entry.js": _RUNTIME + """
function r(e,t){switch(t.type){case"inc":return{n:e.n+1};case"zero":case"reset":return{n:0};default:return e}}
function c(){let[e,t]=R.useReducer(r,{n:1}),[m,s]=R.useState("inc");
  return J.jsxs("main",{children:[
    J.jsx("button",{onClick:()=>s("zero"),children:"Zero"}),
    J.jsx("button",{onClick:()=>t({type:m}),children:"Run"}),
    J.jsx("p",{children:e.n})
  ]})
}
D.createRoot(document.getElementById("root")).render(J.jsx(c,{}));
""",
        }, entry="index.html")
        result = compile_bundle(entry, output_dir=self.path / "out")
        self.assertEqual(result.plan.state_owners, {"e": "rust", "m": "slint"})
        self.assertEqual([x.name for x in result.plan.events], ["w2s-dispatch-1"])

    def test_reducer_deterministic_output(self):
        first, second = self.path / "first", self.path / "second"
        for seed, dest in (("1", first), ("99", second)):
            subprocess.run(
                [sys.executable, "-m", "web_to_slint.cli", FIXTURE / "App.tsx", "--target", "slint-rust", "--out-dir", dest],
                check=True, capture_output=True, text=True, env={**os.environ, "PYTHONHASHSEED": seed}, timeout=30,
            )
        contents = lambda d: {p.relative_to(d): p.read_bytes() for p in d.rglob("*") if p.is_file()}
        self.assertEqual(contents(first), contents(second))

    def test_standalone_slint_target_remains_unchanged(self):
        entry = self.write_files({
            "App.tsx": """
import { useReducer } from 'react';
function reducer(s: number, a: { type: 'inc' }) {
  switch (a.type) {
    case 'inc': return s + 1;
    default: return s;
  }
}
export default function App() {
  const [n, dispatch] = useReducer(reducer, 0);
  return <button onClick={() => dispatch({ type: 'inc' })}>{n}</button>;
}
""",
        })
        standalone = compile_file(entry, enable_react=True)
        self.assertEqual([d for d in standalone.diagnostics if d.level == "warning"], [])
        self.assertNotIn("W2sSnapshot", standalone.code)
        self.assertNotIn("w2s-dispatch", standalone.code)

    def test_rejects_unsupported_reducer_patterns(self):
        cases = [
            (
                "spread action",
                """
import { useReducer } from 'react';
function r(s, a) { return a.type === 'inc' ? s + 1 : s; }
export default function App() {
  const [n, d] = useReducer(r, 0);
  const base = { type: 'inc' };
  return <button onClick={() => d({ ...base })}>{n}</button>;
}
""",
                "unsupported action expression",
            ),
            (
                "bad dispatch arity",
                """
import { useReducer } from 'react';
function r(s, a) { return s + 1; }
export default function App() {
  const [n, d] = useReducer(r, 0);
  return <button onClick={() => d()}>{n}</button>;
}
""",
                "must be called directly with one action",
            ),
            (
                "bare dispatch on DOM event",
                """
import { useReducer } from 'react';
function r(s, a) { return s + 1; }
export default function App() {
  const [n, d] = useReducer(r, 0);
  return <button onClick={d}>{n}</button>;
}
""",
                "must be called directly with one action",
            ),
            (
                "side effect console.log",
                """
import { useReducer } from 'react';
function r(s, a) { console.log(a); return s + 1; }
export default function App() {
  const [n, d] = useReducer(r, 0);
  return <button onClick={() => d('inc')}>{n}</button>;
}
""",
                r"browser-dependent or effectful call 'console\.log\(\)'",
            ),
            (
                "throw in reducer",
                """
import { useReducer } from 'react';
function r(s, a) { throw new Error('boom'); }
export default function App() {
  const [n, d] = useReducer(r, 0);
  return <button onClick={() => d('inc')}>{n}</button>;
}
""",
                "throw_statement",
            ),
            (
                "missing return path",
                """
import { useReducer } from 'react';
function r(s, a) { if (a === 'inc') return s + 1; }
export default function App() {
  const [n, d] = useReducer(r, 0);
  return <button onClick={() => d('other')}>{n}</button>;
}
""",
                "reducer path does not return a state",
            ),
            (
                "nested break in switch",
                """
import { useReducer } from 'react';
function r(s, a) {
  switch (a) {
    case 'inc':
      if (s > 0) { break; }
      return s + 1;
    default:
      return s;
  }
}
export default function App() {
  const [n, d] = useReducer(r, 0);
  return <button onClick={() => d('inc')}>{n}</button>;
}
""",
                "nested break inside switch case",
            ),
            (
                "unresolved reducer",
                """
import { useReducer } from 'react';
export default function App() {
  const [n, d] = useReducer(missingReducer, 0);
  return <button onClick={() => d('inc')}>{n}</button>;
}
""",
                "could not resolve reducer",
            ),
            (
                "shared in-place sort inside reducer",
                """
import { useReducer } from 'react';
function r(s, a) { return { items: s.items.sort() }; }
export default function App() {
  const [s, d] = useReducer(r, { items: [2, 1] });
  return <button onClick={() => d('s')}>{s.items.length}</button>;
}
""",
                "shared in-place .sort()",
            ),
            (
                "mixed rust and slint state writes",
                """
import { useReducer, useState } from 'react';
function r(s, a) { return s + 1; }
export default function App() {
  const [n, d] = useReducer(r, 0);
  const [open, setOpen] = useState(false);
  return <button onClick={() => { d('inc'); setOpen(!open); }}>{n}</button>;
}
""",
                "mix Rust state writes",
            ),
            (
                "float reducer state rejected",
                """
import { useReducer } from 'react';
function r(s, a) { return s + 1.5; }
export default function App() {
  const [n, d] = useReducer(r, 1.5);
  return <button onClick={() => d('inc')}>{n}</button>;
}
""",
                "unsupported type 'float'",
            ),
            (
                "missing useMemo dependency on reducer field",
                """
import { useMemo, useReducer } from 'react';
function r(s, a) { return { ...s, onlyOpen: !s.onlyOpen }; }
export default function App() {
  const [s, d] = useReducer(r, { items: [{ id: 1, done: false }], onlyOpen: false });
  const visible = useMemo(() => s.items.filter(i => !s.onlyOpen || !i.done), [s.items]);
  return <button onClick={() => d('t')}>{visible.length}</button>;
}
""",
                "dependency array omits s.onlyOpen",
            ),
        ]
        for label, code, expected in cases:
            with self.subTest(case=label):
                dest = self.path / f"bad-{label.replace(' ', '-')}"
                fname = f"case-{label.replace(' ', '-')}.tsx"
                entry = self.write_files({fname: code}, entry=fname)
                with self.assertRaisesRegex(TargetError, expected):
                    compile_bundle(entry, output_dir=dest)
                self.assertFalse(dest.exists())

    def test_bundled_mutated_var_inside_reducer_is_rejected(self):
        entry = self.write_files({
            "index.html": '<script type="module" src="/entry.js"></script>',
            "entry.js": _RUNTIME + """
var g={count:0};
function r(e,t){g.count=1;return e+1}
function c(){let[e,t]=R.useReducer(r,0);
  return J.jsx("button",{onClick:()=>t("inc"),children:e})
}
D.createRoot(document.getElementById("root")).render(J.jsx(c,{}));
""",
        }, entry="index.html")
        with self.assertRaisesRegex(TargetError, "assignment or mutation is unsupported"):
            compile_bundle(entry, output_dir=self.path / "bad-bundle")

    def test_rejects_js_reference_equality_and_non_scalar_switch(self):
        cases = [
            (
                "struct equality in reducer",
                """
import { useReducer } from 'react';
function r(s, a) { return s.meta === s.other ? s : { ...s, count: s.count + 1 }; }
export default function App() {
  const [s, d] = useReducer(r, { meta: { k: 1 }, other: { k: 1 }, count: 0 });
  return <button onClick={() => d('go')}>{s.count}</button>;
}
""",
                "object reference equality",
            ),
            (
                "array equality in reducer",
                """
import { useReducer } from 'react';
function r(s, a) { return s.items === s.other ? s : { ...s, count: s.count + 1 }; }
export default function App() {
  const [s, d] = useReducer(r, { items: [1], other: [1], count: 0 });
  return <button onClick={() => d('go')}>{s.count}</button>;
}
""",
                "array reference equality",
            ),
            (
                "static switch on object",
                """
import { useReducer } from 'react';
const KEY = { k: 1 };
function r(s, a) {
  switch (KEY) {
    case { k: 1 }: return s + 1;
    default: return s;
  }
}
export default function App() {
  const [n, d] = useReducer(r, 0);
  return <button onClick={() => d('go')}>{n}</button>;
}
""",
                "switch discriminant must be int, string, or bool",
            ),
        ]
        for label, code, expected in cases:
            with self.subTest(case=label):
                fname = f"eq-{label.replace(' ', '-')}.tsx"
                entry = self.write_files({fname: code}, entry=fname)
                with self.assertRaisesRegex(TargetError, expected):
                    compile_bundle(entry, output_dir=self.path / f"out-{label.replace(' ', '-')}")

    def test_integer_inference_remainder_math_and_overflow(self):
        # TS `number` hint must NOT narrow to int when an update produces float.
        float_cases = [
            (
                "division update on TS number field",
                """
import { useReducer } from 'react';
type S = { score: number };
function r(s: S, a: { type: 'half' }): S {
  switch (a.type) {
    case 'half': return { score: s.score / 2 };
    default: return s;
  }
}
export default function App() {
  const [s, d] = useReducer(r, { score: 10 });
  return <button onClick={() => d({ type: 'half' })}>{s.score}</button>;
}
""",
                "uses unsupported type 'S'",
            ),
            (
                "float literal update on TS number field",
                """
import { useReducer } from 'react';
type S = { score: number };
function r(s: S, a: { type: 'bump' }): S {
  switch (a.type) {
    case 'bump': return { score: 1.5 };
    default: return s;
  }
}
export default function App() {
  const [s, d] = useReducer(r, { score: 0 });
  return <button onClick={() => d({ type: 'bump' })}>{s.score}</button>;
}
""",
                "uses unsupported type 'S'",
            ),
            (
                "bitwise or truncation",
                """
import { useReducer } from 'react';
function r(s, a) { return s | 0; }
export default function App() {
  const [n, d] = useReducer(r, 1);
  return <button onClick={() => d('x')}>{n}</button>;
}
""",
                r"unsupported binary operator '\|'",
            ),
            (
                "exponentiation operator",
                """
import { useReducer } from 'react';
function r(s, a) { return s ** 2; }
export default function App() {
  const [n, d] = useReducer(r, 2);
  return <button onClick={() => d('x')}>{n}</button>;
}
""",
                r"unsupported binary operator '\*\*'",
            ),
            (
                "Math.min with zero args",
                """
import { useReducer } from 'react';
function r(s, a) { return Math.min(); }
export default function App() {
  const [n, d] = useReducer(r, 0);
  return <button onClick={() => d('x')}>{n}</button>;
}
""",
                r"Math\.min\(\) requires at least 1 argument",
            ),
            (
                "Math.abs with non-numeric arg",
                """
import { useReducer } from 'react';
function r(s, a) { return Math.abs('5'); }
export default function App() {
  const [n, d] = useReducer(r, 0);
  return <button onClick={() => d('x')}>{n}</button>;
}
""",
                r"Math\.abs\(\) requires numeric arguments",
            ),
            (
                "static i32 overflow",
                """
import { useReducer } from 'react';
function r(s, a) { return 2147483647 + 1; }
export default function App() {
  const [n, d] = useReducer(r, 0);
  return <button onClick={() => d('x')}>{n}</button>;
}
""",
                "exceeds the Slint int range",
            ),
        ]
        for label, code, expected in float_cases:
            with self.subTest(case=label):
                fname = f"num-{label.replace(' ', '-')}.tsx"
                entry = self.write_files({fname: code}, entry=fname)
                with self.assertRaisesRegex(TargetError, expected):
                    compile_bundle(entry, output_dir=self.path / f"num-out-{label.replace(' ', '-')}")

        # Static negative remainder matches JS truncated semantics, and Math.abs on struct field compiles cleanly.
        entry = self.write_files({
            "rem.tsx": """
import { useReducer } from 'react';
function r(s, a) {
  switch (a.type) {
    case 'fold': return { ...s, a: (-7) % 3, b: 7 % (-3), c: (-7) % (-3) };
    case 'abs': return { ...s, a: Math.abs(s.delta) };
    default: return s;
  }
}
export default function App() {
  const [s, d] = useReducer(r, { a: 0, b: 0, c: 0, delta: -5 });
  return (
    <main>
      <button onClick={() => d({ type: 'fold' })}>Fold</button>
      <button onClick={() => d({ type: 'abs' })}>Abs</button>
      <p>{s.a} {s.b} {s.c}</p>
    </main>
  );
}
""",
        }, entry="rem.tsx")
        result = compile_bundle(entry, output_dir=self.path / "rem-out")
        logic = result.files["rust/logic.rs"]
        self.assertIn("i32::checked_abs(", logic)
        self.assertIn("field_0: -1,", logic)
        self.assertIn("field_1: 1,", logic)
        self.assertIn("field_2: -1,", logic)

    def test_string_semantics_utf16_trim_and_replace_all(self):
        bad_cases = [
            (
                "String.replace unsupported",
                """
import { useReducer } from 'react';
function r(s, a) { return s.replace('a', 'b'); }
export default function App() {
  const [s, d] = useReducer(r, 'aba');
  return <button onClick={() => d('x')}>{s}</button>;
}
""",
                r"unsupported string method '\.replace\(\)'",
            ),
            (
                "replaceAll non-string replacement",
                """
import { useReducer } from 'react';
function r(s, a) { return s.replaceAll('a', 123); }
export default function App() {
  const [s, d] = useReducer(r, 'aba');
  return <button onClick={() => d('x')}>{s}</button>;
}
""",
                "requires a string replacement argument",
            ),
        ]
        for label, code, expected in bad_cases:
            with self.subTest(case=label):
                fname = f"str-{label.replace(' ', '-')}.tsx"
                entry = self.write_files({fname: code}, entry=fname)
                with self.assertRaisesRegex(TargetError, expected):
                    compile_bundle(entry, output_dir=self.path / f"str-out-{label.replace(' ', '-')}")

        entry = self.write_files({
            "str.tsx": """
import { useReducer } from 'react';
function r(s, a) {
  switch (a.type) {
    case 'fold':
      return {
        ...s,
        len: '😀'.length,
        sub1: 'aba'.replaceAll('a', '$$'),
        sub2: 'aba'.replaceAll('a', '$&!'),
        ok: s.text.trim() ? 'yes' : 'no',
      };
    default:
      return s;
  }
}
export default function App() {
  const [s, d] = useReducer(r, { text: ' hi ', len: 0, sub1: '', sub2: '', ok: '' });
  const dynLen = s.text.length;
  return (
    <main>
      <button onClick={() => d({ type: 'fold' })}>Run</button>
      <p>{s.len} {dynLen} {s.sub1} {s.sub2} {s.ok}</p>
    </main>
  );
}
""",
        }, entry="str.tsx")
        result = compile_bundle(entry, output_dir=self.path / "str-ok")
        logic = result.files["rust/logic.rs"]
        self.assertIn("field_1: 2,", logic)
        self.assertIn('String::from("$b$")', logic)
        self.assertIn('String::from("a!ba!")', logic)
        self.assertIn("encode_utf16().count()", logic)
        self.assertIn("fn js_trim(", logic)
        self.assertNotIn("replace_all", logic)

    def test_field_level_dependency_tracking_nested_nullable_and_conditional(self):
        entry = self.write_files({
            "helpers.ts": """
export function readMeta(ws) {
  return ws.meta.flags.active ? ws.meta.label.trim() : 'off';
}
export function readNote(ws) {
  return (ws.note ?? 'NONE').trim();
}
export function readBranch(ws) {
  return (ws.useAlt ? ws.alt : ws.primary).trim();
}
""",
            "App.tsx": """
import { useReducer } from 'react';
import { readBranch, readMeta, readNote } from './helpers';
function r(s, a) {
  switch (a.type) {
    case 'toggle': return { ...s, meta: { ...s.meta, flags: { active: !s.meta.flags.active } } };
    case 'note': return { ...s, note: a.note };
    case 'alt': return { ...s, useAlt: !s.useAlt };
    default: return s;
  }
}
export default function App() {
  const [ws, d] = useReducer(r, {
    meta: { label: 'on', flags: { active: true } },
    note: 'hi',
    useAlt: false,
    alt: 'A',
    primary: 'P',
    unrelated: 0,
  });
  const m = readMeta(ws);
  const n = readNote(ws);
  const b = readBranch(ws);
  return (
    <main>
      <button onClick={() => d({ type: 'toggle' })}>Toggle</button>
      <button onClick={() => d({ type: 'note', note: null })}>Clear</button>
      <button onClick={() => d({ type: 'alt' })}>Alt</button>
      <p>{m} {n} {b}</p>
    </main>
  );
}
""",
        })
        result = compile_bundle(entry, output_dir=self.path / "dep-out")
        self.assertEqual(result.plan.state_owners, {"ws": "rust"})
        tracked = [p[0] for p in result.plan.tracked_state_fields["ws"]]
        for expected_field in ("meta", "note", "useAlt", "alt", "primary"):
            self.assertIn(expected_field, tracked)
        self.assertNotIn("unrelated", tracked)

        # Nullable reducer state uses whole-state tracking (no field tracking crash).
        null_entry = self.write_files({
            "null_state.tsx": """
import { useReducer } from 'react';
function r(s, a) {
  return a === 'clear' ? null : { name: 'ok' };
}
export default function App() {
  const [s, d] = useReducer(r, null);
  const label = s !== null ? s.name.trim() : 'none';
  return <button onClick={() => d('set')}>{label}</button>;
}
""",
        }, entry="null_state.tsx")
        null_res = compile_bundle(null_entry, output_dir=self.path / "null-out")
        self.assertEqual(null_res.plan.tracked_state_fields.get("s", ()), ())

    def test_destructuring_var_decl_in_pure_function_and_reducer(self):
        entry = self.write_files({
            "helpers.ts": """
export function formatPair(pair) {
  const [first, second] = pair;
  return first !== undefined && second !== undefined ? `${first}:${second}` : '';
}
export function formatState(state, prefix) {
  const { count, label } = state;
  return `${prefix}:${label}:${count}`;
}
""",
            "App.tsx": """
import { useMemo, useReducer } from 'react';
import { formatPair, formatState } from './helpers';

function reducer(state, action) {
  const { count, label } = state;
  switch (action.type) {
    case 'rename': {
      const { nextLabel, delta } = action.payload;
      return { ...state, count: count + delta, label: nextLabel };
    }
    case 'add': {
      const { title } = action.payload;
      return { ...state, items: [...state.items, { id: count + 1, title }], count: count + 1, label };
    }
    default:
      return state;
  }
}

export default function App() {
  const [state, dispatch] = useReducer(reducer, {
    count: 1,
    label: 'outer',
    items: [{ id: 1, title: 'Alpha' }],
  });
  const summary = useMemo(() => {
    const { count } = state;
    return formatState(state, count > 0 ? 'pos' : 'zero');
  }, [state]);
  const paired = formatPair([state.label, 'tag']);
  return (
    <main>
      <button onClick={() => dispatch({ type: 'rename', payload: { nextLabel: 'renamed', delta: 2 } })}>Rename</button>
      <button onClick={() => dispatch({ type: 'add', payload: { title: 'Beta' } })}>Add</button>
      <p>{summary} {paired}</p>
    </main>
  );
}
""",
        })
        out = self.path / "destructure-out"
        result = compile_bundle(entry, output_dir=out)
        result.write()
        self.assertEqual(result.plan.state_owners, {"state": "rust"})
        self.assertIn("fn dispatch_", result.files["rust/logic.rs"])
        if viewer := shutil.which("slint-viewer"):
            checked = subprocess.run([viewer, "--check", out / "ui.slint"], capture_output=True, text=True, timeout=30)
            self.assertEqual(checked.returncode, 0, checked.stderr)
