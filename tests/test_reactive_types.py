"""Faithful typed boundaries in the source and production React frontends."""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from web_to_slint import compile_file
from web_to_slint.ir import IRType


_RUNTIME = (
    "var w=(a,b)=>()=>(b||(a((b={exports:{}}).exports,b,b.exports),a=null),b.exports);"
    "var r=w(e=>{Symbol.for('react.transitional.element');e.useState=()=>[];});"
    "var re=w((e,m)=>{m.exports=r();});"
    "var rd=w(e=>{e.createRoot=()=>({render:()=>{}});});"
    "var rde=w((e,m)=>{m.exports=rd();});"
    "var j=w(e=>{Symbol.for('react.transitional.element');e.jsx=()=>{};e.jsxs=()=>{};});"
    "var J=w((e,m)=>{m.exports=j();})();var R=re(),D=rde();"
)


class TestReactiveInterfaces(unittest.TestCase):
    def compile(self, files, entry="App.tsx"):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, source in files.items():
                (root / name).write_text(source, encoding="utf-8")
            return compile_file(root / entry, enable_react=True, output_dir=root)

    def native_check(self, code):
        viewer = shutil.which("slint-viewer")
        if viewer:
            check = subprocess.run(
                [viewer, "--check", "-"], input=code, text=True, capture_output=True, timeout=30
            )
            self.assertEqual(check.returncode, 0, check.stderr)

    def test_source_nested_props_callbacks_and_nullable_state(self):
        result = self.compile({
            "types.ts": """
export interface Row { nested: { title: string; rank?: number }; }
export type Send = (row: Row, amount?: number) => void;
""",
            "App.tsx": """
import { useState } from 'react';
import type { Row as Item, Send } from './types';
function Leaf(props: { row: Item | null; send?: Send }) {
  const { send: emit } = props;
  const [snapshot] = useState(props.row?.nested.title ?? 'first');
  return <div>
    <button onClick={() => emit?.({ nested: { title: snapshot } })}>Send</button>
    <p>{props.row?.nested.rank ?? 8}</p>
  </div>;
}
function Relay({ row, send }: { row: Item | null; send: Send }) {
  return <Leaf row={row} send={send} />;
}
export default function App() {
  const [row, setRow] = useState<Item | null>(null);
  const [name, setName] = useState('');
  const [amount, setAmount] = useState<number | undefined>(0);
  const [flag] = useState<boolean | null>(false);
  const [items] = useState<Item[]>([]);
  const [position] = useState(0);
  const downlevel = row == null ? void 0 : row.nested.title;
  return <div>
    <button onClick={() => setRow({ nested: { title: 'changed', rank: 0 } })}>Update</button>
    <Relay row={row} send={({nested}, value) => { setName(nested.title); setAmount(value); }} />
    <p>{name}</p><p>{amount ?? 6}</p><p>{String(flag ?? true)}</p>
    <p>{items[position]?.nested.title ?? 'outside'}</p>
    <p>{downlevel ?? 'unavailable'}</p>
    <p>{`${row === null}/${amount === undefined}`}</p>
  </div>;
}
""",
        })
        self.assertEqual([d.message for d in result.diagnostics if d.level == "warning"], [])
        by_name = {component.name: component for component in result.ir.components}
        leaf = by_name["Leaf"]
        self.assertEqual({p.name: p.value_type for p in leaf.props}["row"],
                         IRType.nullable(IRType.struct_ref("Row"), "null"))
        self.assertEqual(leaf.callbacks[0].param_types, [
            IRType.struct_ref("Row"), IRType.nullable(IRType.float(), "undefined"),
        ])
        self.assertTrue(leaf.init_actions)
        self.assertIn("if (root.connected-send)", result.code)
        self.assertIn("root.send(", result.code)
        self.assertIn("{ tag: 1 }", result.code)
        self.assertIn("{ tag: 2, value: false }", result.code)
        self.assertIn("root.position < root.items.length", result.code)
        self.native_check(result.code)

    def test_minified_bundle_infers_forwarded_callbacks_and_props(self):
        result = self.compile({
            "index.html": '<html><body><div id="root"></div><script type="module" src="/app.js"></script></body></html>',
            "app.js": _RUNTIME + (
                "function a(x){const{run:f}=x;return J.jsxs('div',{children:["
                "J.jsx('button',{onClick:()=>f?.({nested:{title:x.data?.['title']??''}},0),children:'Send'}),"
                "J.jsx('button',{onClick:()=>f?.({nested:{title:'other'}}),children:'Other'})]});}"
                "function b({data:d,run:q}){return J.jsx(a,{data:d,run:q});}"
                "function c(){const[d,u]=R.useState(null),[t,v]=R.useState(''),[n,z]=R.useState(1);"
                "return J.jsxs('div',{children:["
                "J.jsx(b,{data:d,run:(p,k)=>(v(p.nested.title),z(k??6))}),"
                "J.jsx('button',{onClick:()=>u({title:'next'}),children:'Update'}),"
                "J.jsx('p',{children:t}),J.jsx('p',{children:n})]});}"
                "D.createRoot(document.getElementById('root')).render(J.jsx(c,{}));"
            ),
        }, "index.html")
        self.assertEqual([d.message for d in result.diagnostics if d.level == "warning"], [])
        interfaces = [component for component in result.ir.components if component.callbacks]
        self.assertEqual(len(interfaces), 2)
        for component in interfaces:
            payload, number = component.callbacks[0].param_types
            self.assertEqual(payload.kind, "struct")
            self.assertEqual(number, IRType.nullable(IRType.int(), "undefined"))
        self.assertIn("value: 0", result.code)
        self.assertIn("tag: 0", result.code)
        self.assertIn("root.n =", result.code)
        self.assertIn("root.t =", result.code)
        self.native_check(result.code)

    def test_structural_models_and_conflicting_bindings(self):
        result = self.compile({
            "App.tsx": """
import { useState } from 'react';
interface Left { pair: { caption: string; done: boolean }; }
interface Right { pair: { done: boolean; caption: string }; }
function View({ rows }: { rows: Right[] }) { return <p>{rows[0]?.pair.caption ?? '-'}</p>; }
function Bad({ change }: { change: (n: number, label: string) => void }) {
  return <button onClick={() => change('bad', 'label')}>Bad</button>;
}
function Unresolved({ value }: { value: Missing }) { return <span>{value.title}</span>; }
export default function App() {
  const [rows] = useState<Left[]>([{pair: {caption:'yes',done:false}}]);
  return <div><View rows={rows} /><Bad change={() => {}} /><Unresolved /></div>;
}
""",
        })
        warnings = [d.message for d in result.diagnostics if d.level == "warning"]
        self.assertTrue(any("argument 1" in m and "change" in m for m in warnings), warnings)
        self.assertTrue(any("could not infer Slint type for prop 'value'" in m for m in warnings), warnings)
        self.assertNotIn("root.change(", result.code)
        self.assertNotIn("property <string> value", result.code)
        self.assertIn("rows: root.rows;", result.code)
        self.native_check(result.code)

    def test_nullish_short_circuit_and_optional_default(self):
        result = self.compile({
            "App.tsx": """
import { useState } from 'react';
function Leaf({ title = null }: { title?: string | null }) {
  return <p>{title ?? 'fallback'}</p>;
}
export default function App() {
  const [empty] = useState<string | null>('');
  return <div>
    <Leaf /><Leaf title={undefined} /><Leaf title={empty} />
    <p>{0 ?? unknownCall()}</p><p>{null?.x ?? 'safe'}</p>
    <p>{false ?? unknownCall()}</p><p>{'' ?? unknownCall()}</p>
  </div>;
}
""",
        })
        self.assertEqual([d.message for d in result.diagnostics if d.level == "warning"], [])
        self.assertIn('text: "safe";', result.code)
        self.assertNotIn("unknown-call", result.code)
        self.native_check(result.code)

    def test_entry_props_and_ordered_callbacks_snapshot_derived_fields(self):
        result = self.compile({
            "App.tsx": """
import { createRoot } from 'react-dom/client';
import { useState } from 'react';
function Child({ detail, change, report }) {
  const label = detail.label;
  return <button onClick={() => { change(); report(label); }}>Run</button>;
}
function App({ initial }) {
  const [detail, setDetail] = useState(initial);
  const [text, setText] = useState('');
  return <div>
    <Child detail={detail} change={() => setDetail({label: 'next'})} report={setText} />
    <p>{text}</p>
  </div>;
}
createRoot(document.getElementById('root')!).render(<App initial={{label:'first'}} />);
""",
        })
        self.assertEqual([d.message for d in result.diagnostics if d.level == "warning"], [])
        self.assertEqual(result.ir.props[0].value_type.kind, "struct")
        self.assertTrue(result.ir.init_actions)
        save = result.code.index(" = root.detail;")
        call = result.code.index("root.change();")
        read = result.code.index("root.report(root.snap-prop-detail")
        self.assertLess(save, call)
        self.assertLess(call, read)
        self.native_check(result.code)


if __name__ == "__main__":
    unittest.main()
