"""Local function resolution, typed closure conversion, and native Slint validation."""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from web_to_slint import compile_file
from web_to_slint.ir import IRType

from test_reactive_types import _RUNTIME


class TestFunctionTranslation(unittest.TestCase):
    def compile(self, files, entry="App.tsx", *, vanilla=False):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, content in files.items():
                (root / name).write_text(content, encoding="utf-8")
            return compile_file(root / entry, enable_react=not vanilla, enable_js=vanilla, output_dir=root)

    def check_native(self, code):
        if viewer := shutil.which("slint-viewer"):
            result = subprocess.run(
                [viewer, "--check", "-"], input=code, text=True, capture_output=True, timeout=30
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_date_annotation_and_unsupported_application_operations_are_diagnosed(self):
        result = self.compile({"App.tsx": """
import {useState} from 'react';
function format(date: Date) { return date.toISOString(); }
export default function App() {
    const [date] = useState<Date>(new Date());
    const [random] = useState(Math.random());
    const [parsed] = useState(JSON.parse('{"label":"example"}'));
    return <main><p>Interface</p><p>{format(date)} {random} {parsed.label}</p></main>;
}
"""})
        warnings = [d.message for d in result.diagnostics if d.level == "warning"]
        for operation in ("Date construction", "Math.random()", "JSON.parse()"):
            self.assertTrue(any(operation in message for message in warnings), warnings)
        self.assertFalse(result.ir.state)
        self.assertIn("Interface", result.code)
        self.check_native(result.code)

    def test_module_aliases_typed_returns_defaults_and_nested_capture(self):
        result = self.compile({
            "first.ts": """
const offset = 7;
export default function add(n: number) { return n + offset; }
""",
            "second.ts": """
const offset = 23;
export const add = (n: number) => n + offset;
""",
            "barrel.ts": "export { default as fromFirst } from './first'; export * from './second';",
            "App.tsx": """
import {useState} from 'react';
import * as utilities from './barrel';
type Result = {message: string; count: number};
function describe({ name = 'task', score }: {name?: string | null; score: number},
                  suffix: string = '!'): Result | null {
  if (score < 0) return null;
  const n = utilities.fromFirst(score) + utilities.add(score);
  const word = name ?? 'anonymous';
  function decorate(prefix = word) { const n = 'shadow'; return prefix + suffix; }
  return {message: decorate(), count: n};
}
export default function App() {
  const [score, setScore] = useState(1);
  const [last, setLast] = useState('');
  function text() { return describe({score})?.message ?? 'absent'; }
  return <div>
    <button onClick={() => { setScore(score+1); setLast(text()); }}>{text()}</button>
    <p>{last}</p><p>{describe({score, name:null}, '')?.message ?? 'absent'}</p>
  </div>;
}
""",
        })
        self.assertEqual([d.message for d in result.diagnostics if d.level == "warning"], [])
        self.assertIn(" + 7;", result.code)
        self.assertIn(" + 23;", result.code)
        self.assertTrue(any(f.return_type.kind == "nullable" for f in result.ir.functions))
        self.assertTrue(any(f.return_type == IRType.string() for f in result.ir.functions))
        self.assertIn("(root.score)", result.code)
        self.check_native(result.code)

    def test_split_minified_bundle_alias_and_default_parameter(self):
        result = self.compile({
            "index.html": '<html><body><script type="module" src="/app.js"></script></body></html>',
            "util.js": (
                "const x='local ';function y({v},z='!'){if(v==='')return null;"
                "const w=()=>x+v+z;return{label:w()};}export{y as a};"
            ),
            "app.js": (
                "import{a as f}from './util.js';" + _RUNTIME +
                "const x='wrong ';function c(){var m;const[t,u]=R.useState({v:'first'});"
                "const[q]=R.useState(`\\xA0\\u3000`);"
                "return J.jsxs('div',{children:[J.jsx('button',{onClick:()=>u({v:'next'}),children:'Next'}),"
                "J.jsx('p',{children:(m=f(t))==null?'empty':m.label}),"
                "J.jsx('p',{children:q.trim().length===0?'blank':'text'})]});}"
                "D.createRoot(document.getElementById('root')).render(J.jsx(c,{}));"
            ),
        }, "index.html")
        self.assertEqual([d.message for d in result.diagnostics if d.level == "warning"], [])
        self.assertIn('"local " +', result.code)
        self.assertIn('= "!";', result.code)
        self.assertIn("tag: 1", result.code)
        self.assertIn('"\u00a0\u3000"', result.code)
        self.assertIn("replace-all(", result.code)
        self.check_native(result.code)

    def test_nullable_struct_callback_uses_pure_function_with_explicit_undefined(self):
        result = self.compile({
            "App.tsx": """
import {useState} from 'react';
interface Item { text?: string | null; flag: boolean; }
function normalize({text = 'fallback', flag}: Item, suffix = '!'): Item | null {
  if (!flag) return null;
  return {text: text === null ? null : text + suffix, flag};
}
function Child({ done }: { done: (result: Item | null) => void }) {
  return <button onClick={() => done(normalize({flag:true}, undefined))}>Update</button>;
}
export default function App() {
  const [result, save] = useState<Item | null>(null);
  return <div><Child done={save}/><p>{result?.text ?? 'absent'}</p></div>;
}
""",
        })
        self.assertEqual([d.message for d in result.diagnostics if d.level == "warning"], [])
        signature = result.ir.components[0].callbacks[0].param_types[0]
        self.assertEqual(signature, IRType.nullable(IRType.struct_ref("Item"), "null"))
        self.assertIn("root.done(root.pure-normalize", result.code)
        self.assertIn("tag: int, value: Item", result.code)
        self.check_native(result.code)

    def test_failed_functions_do_not_emit_partial_bodies(self):
        result = self.compile({
            "App.tsx": """
import {useState} from 'react';
function first(n: number): number { return n ? second(n-1) : n; }
function second(n: number): number { return first(n); }
function dispatch(f: number) { return f(); }
function calendar() { return new Date().getDate(); }
export default function App() {
  const [n] = useState(2);
  function mutate() { return ++n; }
  const toUse = first(n);
  return <div><p>{toUse}</p><p>{dispatch(n)}</p><p>{calendar()}</p><p>{mutate()}</p></div>;
}
""",
        })
        messages = [d.message for d in result.diagnostics if d.level == "warning"]
        for word in ("recursive call", "dynamic dispatch", "Date construction", "mutation"):
            self.assertTrue(any(word in message for message in messages), messages)
        self.assertEqual(result.ir.functions, [])
        self.check_native(result.code)

    def test_vanilla_modules_use_native_functions_for_branching_and_defaults(self):
        result = self.compile({
            "index.html": """
<html><body><p id="output"></p><button id="run">Run</button>
<script type="module" src="./app.js"></script></body></html>
""",
            "app.js": """
import { label } from './utility.js';
let count = 1;
const output = document.getElementById('output');
document.getElementById('run').addEventListener('click', () => {
    count = count - 1;
    output.textContent = label(count);
});
""",
            "utility.js": """
const prefix = 'Count ';
export function label(value, suffix = '!') {
    if (value < 0) return 'Below zero';
    return prefix + String(value) + suffix;
}
""",
        }, "index.html", vanilla=True)
        self.assertEqual([d.message for d in result.diagnostics if d.level == "warning"], [])
        self.assertIn("pure function pure-label", result.code)
        self.assertIn("root.count = root.count - 1;", result.code)
        self.assertIn("root.pure-label-", result.code)
        self.check_native(result.code)

if __name__ == "__main__":
    unittest.main()
