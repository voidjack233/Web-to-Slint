"""Passive effect extraction, ordered state updates and diagnostics."""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from web_to_slint import compile_file
from web_to_slint.ir import IRSetStateAction

from test_reactive_types import _RUNTIME


class TestEffects(unittest.TestCase):
    def compile(self, app, *, bundled=False):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            if bundled:
                (path / "index.html").write_text('<script type="module" src="/entry.js"></script>')
                (path / "entry.js").write_text(app)
                entry = "index.html"
            else:
                (path / "App.tsx").write_text(app)
                (path / "util.ts").write_text("export const label = (s: string) => 'Current ' + s;")
                entry = "App.tsx"
            return compile_file(path / entry, enable_react=True, output_dir=path)

    def check_native(self, result):
        self.assertEqual([d.message for d in result.diagnostics if d.level == "warning"], [])
        if viewer := shutil.which("slint-viewer"):
            checked = subprocess.run(
                [viewer, "--check", "-"], input=result.code, text=True, capture_output=True, timeout=30,
            )
            self.assertEqual(checked.returncode, 0, checked.stderr)

    def test_mount_only_freezes_captures_and_defers_writes(self):
        result = self.compile("""
import React, {useState} from 'react';
export default function App() {
  const [value, setValue] = useState('initial');
  const [copy, save] = useState('');
  React.useEffect(initialize, []);
  function initialize() {
    save(value);
    return () => {};
  }
  return <button onClick={() => setValue('other')}>{copy}</button>;
}
""")
        self.assertEqual(result.ir.property_changes, [])
        self.assertIn("Timer {", result.code)
        self.assertIn("self.running = false;", result.code)
        self.assertRegex(result.code, r"root.effect-mount-copy = .*root.value.*;")
        self.assertIn("root.copy = root.effect-mount-copy;", result.code)
        self.assertEqual([a.state_name for a in result.ir.deferred_init_actions], ["copy"])
        self.check_native(result)

    def test_dependencies_order_nullable_and_prop_reads(self):
        result = self.compile("""
import {useEffect as watch, useMemo, useState} from 'react';
import {label} from './util';
function Child(props: {selected: string | null; other: boolean}) {
  const [copy, save] = useState('');
  const [count, tick] = useState(0);
  const text = useMemo(() => label(props.selected ?? 'none'), [props.selected]);
  watch(() => {
    save(text);
    tick(n => n * 10 + 1);
  }, [props.selected]);
  watch(() => tick(n => n * 10 + 2), [props.selected]);
  return <p>{copy} {count} {props.other ? 'yes' : 'no'}</p>;
}
export default function App() {
  const [selected, setSelected] = useState<string | null>(null);
  return <div><Child selected={selected} other={false}/><button onClick={() => setSelected('next')}>Next</button></div>;
}
""")
        child = result.ir.components[0]
        self.assertEqual(len(child.property_changes), 1)
        self.assertEqual(len(child.deferred_init_actions), 3)
        self.assertIn("changed effect-inputs =>", result.code)
        binding = next(line for line in result.code.splitlines() if "effect-inputs:" in line)
        self.assertIn("root.selected.tag", binding)
        self.assertNotIn("root.other", binding)
        self.assertIn("effect-run-0", result.code)
        self.assertIn("effect-run-1", result.code)
        self.check_native(result)

    def test_minified_effect_sequences_same_as_top_level_statements(self):
        result = self.compile(
            _RUNTIME
            + "const u=R.useEffect;function c(){let[n,t]=R.useState(1),[v,s]=R.useState(0);"
              "return u(()=>void t(2),[]),R.useEffect(()=>s(x=>x*10+n),[n]),"
              "J.jsx('button',{onClick:()=>t(n+1),children:v})}"
              "D.createRoot(document.getElementById('root')).render(J.jsx(c,{}));",
            bundled=True,
        )
        self.assertEqual(len(result.ir.property_changes), 1)
        self.assertEqual(len(result.ir.deferred_init_actions), 3)
        self.check_native(result)

    def test_unsupported_setups_emit_no_partial_state_updates(self):
        result = self.compile("""
import {useEffect, useState} from 'react';
export default function App() {
  const [value, setValue] = useState(0);
  const deps = [value];
  useEffect(() => { setValue(1); return () => { setValue(9); }; }, []);
  useEffect(() => { window.localStorage.setItem('a', 'b'); setValue(2); }, []);
  useEffect(() => { setTimeout(() => setValue(3), 10); }, []);
  useEffect(async () => { setValue(4); }, []);
  useEffect(() => setValue(5), deps);
  useEffect(() => setValue(6));
  if (value) useEffect(() => setValue(7), []);
  return <p>{value}</p>;
}
""")
        messages = "\n".join(d.message for d in result.diagnostics)
        for expected in ("returned cleanup", "browser API", "asynchronous operations",
                         "inline dependency array", "unconditional top-level effect"):
            self.assertIn(expected, messages)
        self.assertEqual(result.ir.property_changes, [])
        self.assertEqual(result.ir.deferred_init_actions, [])

    def test_minified_async_setup_without_whitespace_is_rejected(self):
        result = self.compile(
            _RUNTIME
            + "function c(){let[n,t]=R.useState(1);return R.useEffect(async()=>t(5),[]),"
              "J.jsx('p',{children:n})}"
              "D.createRoot(document.getElementById('root')).render(J.jsx(c,{}));",
            bundled=True,
        )
        self.assertTrue(any("asynchronous operations" in d.message for d in result.diagnostics))
        self.assertFalse(result.ir.deferred_init_actions)

    def test_feedback_through_memo_and_identity_dependency_are_rejected(self):
        result = self.compile("""
import {useEffect, useMemo, useState} from 'react';
export default function App() {
  const [x, setX] = useState(0);
  const [y, setY] = useState(0);
  const [z, setZ] = useState(0);
  const shape = {x};
  const memo = useMemo(() => x * 2, [x]);
  useEffect(() => setX(y), [y]);
  useEffect(() => setY(memo), [memo]);
  useEffect(() => setZ(z + 1), [z]);
  useEffect(() => setZ(shape.x), [shape]);
  return <p>{x + y + z}</p>;
}
""")
        messages = [d.message for d in result.diagnostics]
        self.assertEqual(sum("feedback cycle" in message for message in messages), 3)
        self.assertTrue(any("native scalar equality" in message for message in messages))
        self.assertFalse(result.ir.deferred_init_actions)
        self.assertFalse(any(isinstance(a, IRSetStateAction) for a in result.ir.init_actions))


if __name__ == "__main__":
    unittest.main()
