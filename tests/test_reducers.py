"""Tests for React useReducer() desugaring into queued functional state updates."""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from web_to_slint import compile_file
from web_to_slint.javascript.script_ast import (
    JSBreakStmt,
    JSFuncDecl,
    JSSwitchStmt,
    parse_javascript,
)
from web_to_slint.react.tsx_parser import _TSXConverter, _load_parser_for_suffix

from test_reactive_types import _RUNTIME


class TestReducers(unittest.TestCase):
    def compile(self, files, entry="App.tsx"):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, content in files.items():
                (root / name).write_text(content, encoding="utf-8")
            return compile_file(root / entry, enable_react=True, output_dir=root)

    def check_native(self, code):
        if viewer := shutil.which("slint-viewer"):
            result = subprocess.run(
                [viewer, "--check", "-"],
                input=code,
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def warnings(self, result):
        return [d.message for d in result.diagnostics if d.level == "warning"]

    def test_counter_switch_and_queued_dispatches(self):
        result = self.compile({
            "App.tsx": """
import { useReducer } from 'react';

type State = { count: number };
type Action = { type: 'inc' } | { type: 'dec' } | { type: 'set'; amount: number };

function reducer(state: State, action: Action): State {
  switch (action.type) {
    case 'inc':
      return { count: state.count + 1 };
    case 'dec':
      return { count: state.count - 1 };
    case 'set':
      return { count: action.amount };
    default:
      return state;
  }
}

export default function App() {
  const [state, dispatch] = useReducer(reducer, { count: 0 });
  return (
    <div>
      <span>{state.count}</span>
      <button onClick={() => { dispatch({ type: 'inc' }); dispatch({ type: 'inc' }); }}>+2</button>
      <button onClick={() => dispatch({ type: 'dec' })}>-</button>
      <button onClick={() => dispatch({ type: 'set', amount: 10 })}>10</button>
    </div>
  );
}
"""
        })
        warns = self.warnings(result)
        self.assertEqual(warns, [])
        self.assertFalse(any("useReducer" in d.message for d in result.diagnostics))
        # Double increment in one handler must queue from the previous update.
        self.assertIn("+ 1 + 1", result.code.replace("(", "").replace(")", "").replace("  ", " "))
        self.check_native(result.code)

    def test_object_state_with_items_draft_and_input_event(self):
        result = self.compile({
            "App.tsx": """
import { useReducer } from 'react';

type State = { items: string[]; draft: string };
type Action =
  | { type: 'add' }
  | { type: 'remove'; index: number }
  | { type: 'edit'; value: string };

function reducer(state: State, action: Action): State {
  switch (action.type) {
    case 'add':
      return { ...state, items: [...state.items, state.draft], draft: '' };
    case 'remove':
      return { ...state, items: state.items.filter((_, i) => i !== action.index) };
    case 'edit':
      return { ...state, draft: action.value };
    default:
      return state;
  }
}

export default function App() {
  const [state, dispatch] = useReducer(reducer, { items: ['a'], draft: '' });
  return (
    <div>
      <input value={state.draft} onChange={(e) => dispatch({ type: 'edit', value: e.target.value })} />
      <button onClick={() => dispatch({ type: 'add' })}>Add</button>
      {state.items.map((item, idx) => (
        <button key={idx} onClick={() => dispatch({ type: 'remove', index: idx })}>{item}</button>
      ))}
    </div>
  );
}
"""
        })
        warns = self.warnings(result)
        if not warns:
            self.check_native(result.code)
        else:
            # Record existing setter limitation if list-in-struct update is not supported.
            self.assertFalse(any("useReducer" in w for w in warns), warns)
            self.assertFalse(any("could not specialize reducer" in w for w in warns), warns)

    def test_array_state_reducer_hits_collection_plan(self):
        result = self.compile({
            "App.tsx": """
import { useReducer } from 'react';

type Todo = { id: number; text: string };
type Action = { type: 'add'; todo: Todo };

function reducer(state: Todo[], action: Action): Todo[] {
  switch (action.type) {
    case 'add':
      return [...state, action.todo];
    default:
      return state;
  }
}

export default function App() {
  const [todos, dispatch] = useReducer(reducer, [] as Todo[]);
  return (
    <div>
      <button onClick={() => dispatch({ type: 'add', todo: { id: 1, text: 'hi' } })}>Add</button>
      {todos.map((t) => <span key={t.id}>{t.text}</span>)}
    </div>
  );
}
"""
        })
        self.assertEqual(self.warnings(result), [])
        self.assertIn(".push(", result.code)
        self.check_native(result.code)

    def test_lazy_initializer(self):
        result = self.compile({
            "App.tsx": """
import { useReducer } from 'react';

type State = { count: number };
function reducer(state: State, action: { type: 'inc' }): State {
  switch (action.type) {
    case 'inc':
      return { count: state.count + 1 };
    default:
      return state;
  }
}

export default function App() {
  const [state, dispatch] = useReducer(reducer, 5, (n: number) => ({ count: n }));
  return <button onClick={() => dispatch({ type: 'inc' })}>{state.count}</button>;
}
"""
        })
        self.assertEqual(self.warnings(result), [])
        self.assertTrue(
            "count: 5" in result.code
            or ("(5);" in result.code and "return { count:" in result.code),
            result.code,
        )
        self.check_native(result.code)

    def test_dynamic_discriminant_emits_runtime_ternary(self):
        result = self.compile({
            "App.tsx": """
import { useReducer, useState } from 'react';

type State = { count: number };
function reducer(state: State, action: { type: string }): State {
  switch (action.type) {
    case 'inc':
      return { count: state.count + 1 };
    case 'dec':
      return { count: state.count - 1 };
    default:
      return state;
  }
}

export default function App() {
  const [mode, setMode] = useState('inc');
  const [state, dispatch] = useReducer(reducer, { count: 0 });
  return (
    <div>
      <button onClick={() => setMode('dec')}>mode</button>
      <button onClick={() => dispatch({ type: mode })}>{state.count}</button>
    </div>
  );
}
"""
        })
        self.assertEqual(self.warnings(result), [])
        self.assertIn("?", result.code)
        self.assertIn("== \"inc\"", result.code)
        self.check_native(result.code)

    def test_diagnostics_for_bad_dispatch_side_effects_and_throw(self):
        bad_dispatch = self.compile({
            "App.tsx": """
import { useReducer } from 'react';
function reducer(s: number, a: string) { return s + 1; }
export default function App() {
  const [n, dispatch] = useReducer(reducer, 0);
  return <button onClick={dispatch}>{n}</button>;
}
"""
        })
        self.assertTrue(
            any("must be called directly with one action" in w for w in self.warnings(bad_dispatch)),
            self.warnings(bad_dispatch),
        )

        side_effect = self.compile({
            "App.tsx": """
import { useReducer } from 'react';
function reducer(s: number, a: string) {
  console.log(a);
  return s + 1;
}
export default function App() {
  const [n, dispatch] = useReducer(reducer, 0);
  return <button onClick={() => dispatch('inc')}>{n}</button>;
}
"""
        })
        self.assertTrue(
            any("reducer must be a pure function of state and action" in w for w in self.warnings(side_effect)),
            self.warnings(side_effect),
        )

        throws = self.compile({
            "App.tsx": """
import { useReducer } from 'react';
function reducer(s: number, a: { type: string }) {
  switch (a.type) {
    case 'boom':
      throw new Error('bad');
    default:
      return s;
  }
}
export default function App() {
  const [n, dispatch] = useReducer(reducer, 0);
  return <button onClick={() => dispatch({ type: 'boom' })}>{n}</button>;
}
"""
        })
        self.assertTrue(
            any("reducer path for this action is unsupported" in w for w in self.warnings(throws)),
            self.warnings(throws),
        )

    def test_minified_bundle_use_reducer(self):
        result = self.compile({
            "index.html": '<html><body><script type="module" src="/app.js"></script></body></html>',
            "app.js": (
                _RUNTIME
                + "function x(e,t){switch(t.type){case\"inc\":return{...e,count:e.count+1};default:return e}}"
                + "function A(){const[e,t]=R.useReducer(x,{count:0});"
                + "return J.jsxs(\"div\",{children:[J.jsx(\"span\",{children:e.count}),"
                + "J.jsx(\"button\",{onClick:()=>t({type:\"inc\"}),children:\"+\"})]});}"
                + "D.createRoot(document.getElementById(\"root\")).render(J.jsx(A,{}));"
            ),
        }, entry="index.html")
        self.assertEqual(self.warnings(result), [])
        self.assertIn("count + 1", result.code)
        self.check_native(result.code)

    def test_switch_parse_js_and_tsx(self):
        src = (
            "function r(s, a) { switch (a.type) { case 'a': break; "
            "case 'b': return s + 1; default: return s; } }"
        )
        prog, diags = parse_javascript(src, "test.js")
        self.assertEqual(diags, [])
        fn = prog.body[0]
        self.assertIsInstance(fn, JSFuncDecl)
        sw = fn.body[0]
        self.assertIsInstance(sw, JSSwitchStmt)
        self.assertEqual(len(sw.cases), 3)
        self.assertIsInstance(sw.cases[0].body[0], JSBreakStmt)
        self.assertIsNone(sw.cases[2].test)

        parser = _load_parser_for_suffix(".tsx")
        tree = parser.parse(src.encode("utf-8"))
        conv = _TSXConverter("test.tsx", [])
        stmts = [s for ch in tree.root_node.named_children for s in conv.convert_stmt(ch)]
        self.assertIsInstance(stmts[0], JSFuncDecl)
        tsx_sw = stmts[0].body[0]
        self.assertIsInstance(tsx_sw, JSSwitchStmt)
        self.assertEqual(len(tsx_sw.cases), 3)
        self.assertIsInstance(tsx_sw.cases[0].body[0], JSBreakStmt)
        self.assertIsNone(tsx_sw.cases[2].test)

    def test_sequential_dispatches_snapshot_and_queue_with_locals(self):
        tsx = self.compile({
            "App.tsx": """
import { useReducer, useState } from 'react';
type S = { count: number; log: number };
function r(s: S, a: { type: 'step'; delta: number }): S {
  switch (a.type) {
    case 'step': {
      const bonus = a.delta + 0;
      return { count: s.count + bonus, log: s.count };
    }
    default:
      return s;
  }
}
export default function App() {
  const [step, setStep] = useState(5);
  const [s, d] = useReducer(r, { count: 10, log: 0 });
  return (
    <button onClick={() => {
      setStep(99);
      d({ type: 'step', delta: s.count + step });
      d({ type: 'step', delta: s.count + step });
    }}>{s.count}:{s.log}:{step}</button>
  );
}
"""
        })
        self.assertEqual(self.warnings(tsx), [])
        self.check_native(tsx.code)

        bundle = self.compile({
            "index.html": '<html><body><script type="module" src="/app.js"></script></body></html>',
            "app.js": (
                _RUNTIME
                + 'function r(s,a){switch(a.type){case"step":{const b=a.delta+0;return{count:s.count+b,log:s.count}}default:return s}}'
                + 'function A(){const[step,setStep]=R.useState(5);const[s,d]=R.useReducer(r,{count:10,log:0});'
                + 'return J.jsx("button",{onClick:()=>{setStep(99);d({type:"step",delta:s.count+step});d({type:"step",delta:s.count+step})},children:s.count+":"+s.log+":"+step});}'
                + 'D.createRoot(document.getElementById("root")).render(J.jsx(A,{}));'
            ),
        }, entry="index.html")
        self.assertEqual(self.warnings(bundle), [])
        self.check_native(bundle.code)

    def test_child_callback_structured_action_with_optional_field(self):
        tsx = self.compile({
            "App.tsx": """
import { useReducer } from 'react';
type S = { count: number };
type A = { type: string; amount?: number };
function r(s: S, a: A): S {
  switch (a.type) {
    case 'add': return { count: s.count + (a.amount ?? 1) };
    case 'reset': return { count: 0 };
    default: return s;
  }
}
function Controls({ onAction }: { onAction: (a: A) => void }) {
  return (
    <div>
      <button onClick={() => onAction({ type: 'add', amount: 5 })}>+5</button>
      <button onClick={() => onAction({ type: 'add' })}>+1</button>
      <button onClick={() => onAction({ type: 'reset' })}>0</button>
    </div>
  );
}
export default function App() {
  const [s, dispatch] = useReducer(r, { count: 0 });
  return <div><span>{s.count}</span><Controls onAction={(act) => dispatch(act)} /></div>;
}
"""
        })
        self.assertEqual(self.warnings(tsx), [])
        self.assertIn("callback on-action", tsx.code)
        self.check_native(tsx.code)

        bundle = self.compile({
            "index.html": '<html><body><script type="module" src="/app.js"></script></body></html>',
            "app.js": (
                _RUNTIME
                + 'function r(s,a){switch(a.type){case"add":return{count:s.count+(a.amount??1)};case"reset":return{count:0};default:return s}}'
                + 'function C({onAction:o}){return J.jsxs("div",{children:['
                + 'J.jsx("button",{onClick:()=>o({type:"add",amount:5}),children:"+5"}),'
                + 'J.jsx("button",{onClick:()=>o({type:"add"}),children:"+1"}),'
                + 'J.jsx("button",{onClick:()=>o({type:"reset"}),children:"0"})'
                + ']});}'
                + 'function A(){const[s,d]=R.useReducer(r,{count:0});'
                + 'return J.jsxs("div",{children:[J.jsx("span",{children:s.count}),J.jsx(C,{onAction:a=>d(a)})]});}'
                + 'D.createRoot(document.getElementById("root")).render(J.jsx(A,{}));'
            ),
        }, entry="index.html")
        self.assertEqual(self.warnings(bundle), [])
        self.assertIn("callback on-action", bundle.code)
        self.check_native(bundle.code)

    def test_switch_fallthrough_break_default_early_return_and_unreachable_nested_break(self):
        static_res = self.compile({
            "App.tsx": """
import { useReducer } from 'react';
type S = { count: number };
function r(s: S, a: { type: string }): S {
  if (a.type === 'noop') return s;
  switch (a.type) {
    case 'a':
    case 'b':
      if (s.count >= 10) return s;
      return { count: s.count + 1 };
    case 'reset':
      break;
    case 'weird':
      if (s.count > 0) break;
      return { count: 99 };
    default:
      return { count: s.count - 1 };
  }
  return { count: 0 };
}
export default function App() {
  const [s, d] = useReducer(r, { count: 0 });
  return (
    <div>
      <button onClick={() => d({ type: 'a' })}>a</button>
      <button onClick={() => d({ type: 'b' })}>b</button>
      <button onClick={() => d({ type: 'reset' })}>reset</button>
      <button onClick={() => d({ type: 'other' })}>other</button>
      <button onClick={() => d({ type: 'noop' })}>noop</button>
      <span>{s.count}</span>
    </div>
  );
}
"""
        })
        self.assertEqual(self.warnings(static_res), [])
        self.check_native(static_res.code)

        dyn_res = self.compile({
            "App.tsx": """
import { useReducer, useState } from 'react';
type S = { count: number };
function r(s: S, a: { type: string }): S {
  if (a.type === 'noop') return s;
  switch (a.type) {
    case 'a':
    case 'b':
      if (s.count >= 10) return s;
      return { count: s.count + 1 };
    case 'reset':
      break;
    default:
      return { count: s.count - 1 };
  }
  return { count: 0 };
}
export default function App() {
  const [mode, setMode] = useState('a');
  const [s, d] = useReducer(r, { count: 0 });
  return (
    <div>
      <button onClick={() => d({ type: mode })}>dyn</button>
      <button onClick={() => setMode('other')}>mode_other</button>
      <span>{s.count}</span>
    </div>
  );
}
"""
        })
        self.assertEqual(self.warnings(dyn_res), [])
        self.check_native(dyn_res.code)

        dyn_nested_break = self.compile({
            "App.tsx": """
import { useReducer, useState } from 'react';
type S = { count: number };
function r(s: S, a: { type: string }): S {
  switch (a.type) {
    case 'weird':
      if (s.count > 0) break;
      return { count: 99 };
    default:
      return s;
  }
  return { count: 0 };
}
export default function App() {
  const [mode, setMode] = useState('weird');
  const [s, d] = useReducer(r, { count: 0 });
  return <button onClick={() => d({ type: mode })}>{s.count}</button>;
}
"""
        })
        self.assertTrue(
            any("nested break inside switch case is unsupported" in w for w in self.warnings(dyn_nested_break)),
            self.warnings(dyn_nested_break),
        )

    def test_lazy_init_undefined_third_arg_prop_freeze_and_independent_siblings(self):
        undef_init = self.compile({
            "App.tsx": """
import { useReducer } from 'react';
function r(s: number, a: string): number { return a === 'inc' ? s + 1 : s; }
export default function App() {
  const [n, d] = useReducer(r, 7, undefined);
  return <button onClick={() => d('inc')}>{n}</button>;
}
"""
        })
        self.assertEqual(self.warnings(undef_init), [])
        self.assertIn("in-out property <float> n: 7;", undef_init.code)
        self.check_native(undef_init.code)

        siblings = self.compile({
            "App.tsx": """
import { useReducer, useState } from 'react';
type S = { count: number };
function init(n: number): S { return { count: n * 10 }; }
function r(s: S, a: { type: 'inc' }): S {
  return a.type === 'inc' ? { count: s.count + 1 } : s;
}
function Counter({ start, label }: { start: number; label: string }) {
  const [s, d] = useReducer(r, start, init);
  return <button onClick={() => d({ type: 'inc' })}>{label}:{s.count}</button>;
}
export default function App() {
  const [seed, setSeed] = useState(1);
  return (
    <div>
      <button onClick={() => setSeed(9)}>reseed</button>
      <Counter start={seed} label="c1" />
      <Counter start={5} label="c2" />
    </div>
  );
}
"""
        })
        self.assertEqual(self.warnings(siblings), [])
        self.assertIn("init => { root.s = root.pure-init-", siblings.code)
        self.check_native(siblings.code)

    def test_unsupported_reducer_ops_prevent_partial_state_mutations(self):
        result = self.compile({
            "App.tsx": """
import { useReducer } from 'react';
type S = { count: number };
type Todo = { id: number; text: string };
function rScalar(s: S, a: { type: string }): S {
  switch (a.type) {
    case 'inc': return { count: s.count + 1 };
    case 'boom': throw new Error('fail');
    default: return s;
  }
}
function rList(s: Todo[], a: { type: string; todo?: Todo }): Todo[] {
  switch (a.type) {
    case 'add': return [...s, a.todo!];
    case 'boom': throw new Error('fail');
    default: return s;
  }
}
export default function App() {
  const [s, ds] = useReducer(rScalar, { count: 0 });
  const [todos, dt] = useReducer(rList, [] as Todo[]);
  return (
    <div>
      <button onClick={() => ds({ type: 'inc' })}>ok</button>
      <button onClick={() => { ds({ type: 'inc' }); ds({ type: 'boom' }); }}>valid_then_bad</button>
      <button onClick={() => { ds({ type: 'boom' }); ds({ type: 'inc' }); }}>bad_then_valid</button>
      <button onClick={() => { dt({ type: 'add', todo: { id: 1, text: 'x' } }); dt({ type: 'boom' }); }}>list_valid_then_bad</button>
      <span>{s.count}:{todos.length}</span>
    </div>
  );
}
"""
        })
        warns = self.warnings(result)
        self.assertTrue(any("throw_statement" in w for w in warns), warns)
        # Only the valid-only button should mutate state; the mixed handlers must be tainted.
        self.assertEqual(result.code.count("root.s = { count: root.s.count + 1 }"), 1, result.code)
        self.assertNotIn(".push(", result.code)
        self.check_native(result.code)


if __name__ == "__main__":
    unittest.main()
