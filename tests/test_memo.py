"""Memo type inference, dependency validation and native binding generation."""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from web_to_slint import compile_file
from web_to_slint.ir import IRCallExpr

from test_reactive_types import _RUNTIME


class TestMemo(unittest.TestCase):
    def compile(self, app, *, bundle=False):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            if bundle:
                (path / "index.html").write_text('<script type="module" src="/entry.js"></script>')
                (path / "entry.js").write_text(app)
                entry = "index.html"
            else:
                (path / "App.tsx").write_text(app)
                (path / "title.ts").write_text(
                    "export function title(n: number) { return n < 0 ? null : {label: 'N' + n}; }"
                )
                entry = "App.tsx"
            return compile_file(path / entry, enable_react=True, output_dir=path)

    def check_native(self, result):
        self.assertEqual([d.message for d in result.diagnostics if d.level == "warning"], [])
        if viewer := shutil.which("slint-viewer"):
            checked = subprocess.run(
                [viewer, "--check", "-"], input=result.code, text=True, capture_output=True, timeout=30,
            )
            self.assertEqual(checked.returncode, 0, checked.stderr)

    def test_imported_nullable_memo_chains_and_destructuring(self):
        result = self.compile("""
import React, {useMemo as memo, useState} from 'react';
import {title} from './title';
type Input = {count:number; ignored:boolean};
function Child(props: {input:Input}) {
    function count() {return props.input.count;}
    const info = memo(() => title(count()), [props.input.count]);
    const {label, short} = React.useMemo(() => ({label:info?.label ?? 'none', short: info == null}), [info]);
    const [initial] = useState(label);
    return <p>{label} {short ? 'empty' : initial}</p>;
}
export default function App() {
    const [state] = useState({count:1, ignored:true});
    return <Child input={state}/>;
}
""")
        comp = result.ir.components[0]
        self.assertEqual([d.value_type.kind for d in comp.derived], ["nullable", "struct", "string", "bool"])
        self.assertEqual([d.value_type.kind for d in comp.state], ["string"])
        self.assertTrue(all(isinstance(d.expression, IRCallExpr) for d in comp.derived[:2]))
        self.check_native(result)

    def test_minified_namespace_and_direct_alias(self):
        result = self.compile(
            _RUNTIME
            + 'const ns=(e,t)=>t||!e.__esModule?Object.defineProperty(Object.create(e),"default",'
              '{value:e,enumerable:true}):e;const X=ns(R),m=X.useMemo;'
              'function f(n){return n>0?{x:n}:null}function c(){const[e,t]=R.useState(1);'
              'const a=m(()=>f(e),[e]);const{x:b}=X.useMemo(()=>({x:a?.x??0}),[a]);'
              'return J.jsx("button",{onClick:()=>t(e-1),children:b})}'
              'D.createRoot(document.getElementById("root")).render(J.jsx(c,{}));',
            bundle=True,
        )
        self.assertEqual([d.value_type.kind for d in result.ir.derived], ["nullable", "struct", "int"])
        self.check_native(result)

    def test_callback_snapshot_and_scalar_model_read(self):
        result = self.compile("""
import {useMemo, useState} from 'react';
function Child({items, advance, report}: {items:string[]; advance:()=>void; report:(n:number)=>void}) {
    const count = useMemo(() => items.length, [items.length]);
    const next = useMemo(() => count + 1);
    return <button onClick={() => { advance(); report(next); }}>{next}</button>;
}
export default function App() {
    const [items] = useState(['a']);
    const [seen, save] = useState(0);
    return <Child items={items} advance={() => save(10)} report={save}/>;
}
""")
        self.assertRegex(result.code, r"(?s)let memo-snapshot-\d+: int = root.next;\s+root.advance\(\);\s+root.report\(memo-snapshot-\d+\);")
        self.check_native(result)

    def test_stale_dynamic_and_effectful_calculations_are_diagnosed(self):
        result = self.compile("""
import {useMemo, useState} from 'react';
export default function App() {
    const [n, setN] = useState(1);
    const deps = [n];
    const stale = useMemo(() => n, []);
    const dynamic = useMemo(() => n, deps);
    const effect = useMemo(() => {setN(3); return n;}, [n]);
    const dependencyEffect = useMemo(() => 3, [setN(3)]);
    const browser = useMemo(() => window.localStorage.getItem('x'), []);
    const {label} = useMemo(() => ({label:'value'}), []);
    const a = useMemo(() => ({same:label}), [label]);
    const b = useMemo(() => ({same:label}), [label]);
    return <p>{a === b ? 'equal' : 'distinct'}</p>;
}
""")
        messages = "\n".join(d.message for d in result.diagnostics)
        for expected in (
            "does not cover reactive capture(s) n", "dependency argument must be an inline array",
            "could not be lowered as a pure derived value", "dependency must be a resolved pure literal",
            "localStorage", "object reference equality",
        ):
            self.assertIn(expected, messages)
        self.assertEqual(len(result.ir.derived), 5)

    def test_cycles_conditional_hooks_and_model_transform_diagnostics(self):
        result = self.compile("""
import {useMemo, useState} from 'react';
export default function App() {
    const [items] = useState(['a']);
    const absent = useMemo(() => late(), []);
    const late = () => 10;
    const a = useMemo(() => b + 1, [b]);
    const b = useMemo(() => a + 1, [a]);
    const filtered = useMemo(() => items.filter(x => x !== 'a'), [items]);
    const mapped = useMemo(() => items.map(x => x + 'x'), [items]);
    const sorted = useMemo(() => items.sort(), [items]);
    const copy = useMemo(() => items, [items]);
    const first = useMemo(() => items[0], [items]);
    if (items.length) return <p>nonempty</p>;
    const conditional = useMemo(() => 1, []);
    return <p>empty</p>;
}
""")
        messages = "\n".join(d.message for d in result.diagnostics)
        for expected in (
            "forward capture of 'late'", "circular dependency involving a", "circular dependency involving b",
            "runtime '.filter()'",
            "runtime '.map()'", "runtime '.sort()'", "model-valued results", "runtime model indexing",
            "unconditional render-local declaration",
        ):
            self.assertIn(expected, messages)
        self.assertFalse(result.ir.derived)


if __name__ == "__main__":
    unittest.main()
