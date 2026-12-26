from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from web_to_slint import compile_file
from web_to_slint.assets import resolve_web_asset
from web_to_slint.ir import (
    IRBinaryExpr,
    IRCallbackHandler,
    IRComponentInstance,
    IRConditionalNode,
    IRRepeatNode,
    IRSetStateAction,
    IRSlotNode,
    IRTernaryExpr,
    IRVarRefExpr,
)
from web_to_slint.react import parse_react_bundle_html, parse_react_entry_file

REPO_ROOT = Path(__file__).resolve().parent.parent
NPMTESTING = REPO_ROOT / "example" / "npmtesting"


def _write_files(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")


def _walk_ir(node):
    yield node
    for ch in getattr(node, "children", []):
        yield from _walk_ir(ch)
    if isinstance(node, IRConditionalNode):
        for ch in node.then_children:
            yield from _walk_ir(ch)
        for ch in node.else_children:
            yield from _walk_ir(ch)
    if isinstance(node, IRRepeatNode):
        yield from _walk_ir(node.template)


class TestAssetResolutionContainment(unittest.TestCase):
    def test_root_relative_resolves_against_web_root_not_filesystem(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "app"
            _write_files(root, {"assets/logo.png": "PNG", "public/icons.svg": "<svg/>"})
            p, err = resolve_web_asset("/assets/logo.png", web_root=root)
            self.assertIsNone(err)
            self.assertEqual(p, (root / "assets/logo.png").resolve())

            # Falls back to Vite public_dir when not directly under web_root.
            p2, err2 = resolve_web_asset(
                "/icons.svg#gh", web_root=root, public_dir=root / "public"
            )
            self.assertIsNone(err2)
            self.assertEqual(p2, (root / "public/icons.svg").resolve())

            # Never resolves host /etc/passwd via root-relative or traversal paths.
            for bad in ("/../../etc/passwd", "../secret.txt", "/etc/passwd"):
                res_p, res_err = resolve_web_asset(bad, web_root=root)
                self.assertIsNone(res_p)
                self.assertIsNotNone(res_err)

    def test_css_link_blocks_path_traversal_outside_base_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "app"
            root.mkdir()
            secret = Path(tmp) / "outside.css"
            secret.write_text("body { color: red; }", encoding="utf-8")
            html_file = root / "index.html"
            html_file.write_text(
                '<html><head><link rel="stylesheet" href="/../outside.css"></head><body>Hi</body></html>',
                encoding="utf-8",
            )
            res = compile_file(html_file)
            self.assertTrue(
                any("escapes application root" in d.message for d in res.diagnostics),
                res.diagnostics,
            )
            self.assertNotIn("color: #ff0000", res.code)


class TestReactStateSemantics(unittest.TestCase):
    def test_snapshot_vs_functional_updater_and_branching(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_files(
                root,
                {
                    "src/App.tsx": """
import { useState } from 'react';
export function App() {
  const [count, setCount] = useState<number>(0);
  const [flag, setFlag] = useState(true);
  const [a, setA] = useState(1);
  const [b, setB] = useState(2);

  const bumpPair = () => {
    setCount(c => c + 1);
  };

  return (
    <div>
      <span>{count}</span>
      <button onClick={() => { setCount(count + 1); setCount(count + 1); }}>Snap2</button>
      <button onClick={() => { setCount(c => c + 1); setCount(c => c + 1); }}>Upd2</button>
      <button onClick={() => { setCount(count + 1); setCount(c => c + 1); }}>Mix1</button>
      <button onClick={() => { setCount(c => c + 1); setCount(count + 1); }}>Mix2</button>
      <button onClick={() => { if (flag) { setCount(c => c + 1); } setCount(c => c + 1); }}>CondUpd</button>
      <button onClick={() => { if (flag) { setCount(c => c + 1); } setCount(count + 1); }}>CondSnap</button>
      <button onClick={() => { setA(b); setB(a); }}>Swap</button>
      <button onClick={() => { bumpPair(); bumpPair(); }}>Helper2</button>
      <button onClick={() => { setFlag(!flag); }}>Toggle</button>
    </div>
  );
}
export default App;
"""
                },
            )
            res = compile_file(root / "src/App.tsx", enable_react=True)
            code = res.code
            # Snap2 must emit +1 (NOT +2)
            self.assertIn("root.count = root.count + 1;", code)
            # Upd2 / Mix1 / Helper2 must emit nested (+1)+1
            self.assertIn("root.count = (root.count + 1) + 1;", code)
            # CondUpd must merge symbolically via ternary (no premature flush!)
            self.assertIn("root.count = (root.flag ? (root.count + 1) : root.count) + 1;", code)
            # Swap must allocate a private scratch snapshot state so a/b actually swap.
            self.assertTrue(any(s.visibility == "private" and "snap_" in s.name for s in res.ir.state))

    def test_early_return_and_callback_observes_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_files(
                root,
                {
                    "src/Child.tsx": """
import { useState } from 'react';
interface ChildProps {
  onNotify: (n: number) => void;
}
export function Child({ onNotify }: ChildProps) {
  const [n, setN] = useState(5);
  return (
    <button onClick={() => {
      if (n <= 0) { return; }
      setN(c => c + 1);
      onNotify(n);
    }}>Go</button>
  );
}
""",
                    "src/App.tsx": """
import { useState } from 'react';
import { Child } from './Child';
export default function App() {
  const [last, setLast] = useState(0);
  return (
    <div>
      <span>{last}</span>
      <Child onNotify={(val) => setLast(val)} />
    </div>
  );
}
""",
                },
            )
            res = compile_file(root / "src/App.tsx", enable_react=True)
            self.assertIn("on-notify(val) => { root.last = val; }", res.code)
            # Callback emits BEFORE root.n is updated, observing snapshot n.
            self.assertIn("root.on-notify(root.n);", res.code)


class TestJSXConditionalsAndComposition(unittest.TestCase):
    def test_jsx_conditional_zero_empty_string_bool_null_and_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_files(
                root,
                {
                    "src/App.tsx": """
import { useState } from 'react';
export default function App() {
  const [num, setNum] = useState(0);
  const [label, setLabel] = useState("");
  const [show, setShow] = useState(false);
  return (
    <div>
      {num && <span>HasNum</span>}
      {label && <span>HasLabel</span>}
      {show && <span>Shown</span>}
      {null}
      {undefined}
      {true}
      {false}
      {0}
      {""}
    </div>
  );
}
"""
                },
            )
            res = compile_file(root / "src/App.tsx", enable_react=True)
            # Numeric && renders "0" when falsy (matching React!).
            self.assertIn('text: "0";', res.code)
            self.assertIn("root.num != 0", res.code)
            self.assertIn('root.label != ""', res.code)
            self.assertIn("if root.show :", res.code)
            self.assertTrue(
                any("renders '0'" in d.message for d in res.diagnostics),
                res.diagnostics,
            )

    def test_components_props_slots_dynamic_class_and_inline_style(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_files(
                root,
                {
                    "src/index.css": ".pill { padding: 4px; color: #333333; } .pill.active { border-color: #ff0000; } .pill.active h2 { color: #ff0000; }",
                    "src/Card.tsx": """
interface CardProps {
  title: string;
  active?: boolean;
  children?: unknown;
}
export function Card({ title, active = false, children }: CardProps) {
  return (
    <div className={active ? "pill active" : "pill"} style={{ backgroundColor: "#112233", opacity: 0.9, paddingTop: 12 }}>
      <h2>{title}</h2>
      <div>{children}</div>
    </div>
  );
}
""",
                    "src/App.tsx": """
import './index.css';
import { useState } from 'react';
import { Card } from './Card';
export default function App() {
  const [active, setActive] = useState(false);
  return (
    <div>
      <Card title="One" active={active}><p>Slot body</p></Card>
      <button onClick={() => setActive(a => !a)}>Flip</button>
    </div>
  );
}
""",
                },
            )
            res = compile_file(root / "src/App.tsx", enable_react=True)
            self.assertIn("component Card", res.code)
            self.assertIn("@children", res.code)
            self.assertIn("background: #112233;", res.code)
            self.assertIn("opacity: 0.9;", res.code)
            self.assertIn("padding-top: 12px;", res.code)
            # Component-local dynamic className resolved through CSS cascade.
            self.assertIn("root.active ? #ff0000 : #333333", res.code)

    def test_unsupported_hooks_and_surface_wrapped_dynamic_img_src(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_files(
                root,
                {
                    "src/assets/a.png": "PNG",
                    "src/assets/b.png": "PNG",
                    "src/styles.css": "img { border-radius: 8px; border: 1px solid #000; }",
                    "src/App.tsx": """
import { useState, useEffect, useRef } from 'react';
import './styles.css';
import imgA from './assets/a.png';
import imgB from './assets/b.png';
export default function App() {
  const [swap, setSwap] = useState(false);
  useEffect(() => {}, []);
  const r = useRef(null);
  return (
    <div>
      <img src={swap ? imgB : imgA} alt="preview" />
      <button onClick={() => setSwap(s => !s)}>Swap</button>
    </div>
  );
}
""",
                },
            )
            res = compile_file(root / "src/App.tsx", enable_react=True)
            self.assertTrue(any("useEffect" in d.message for d in res.diagnostics))
            self.assertTrue(any("useRef" in d.message for d in res.diagnostics))
            # Surface-wrapped Image must receive dynamic source on the inner Image node.
            self.assertIn("source: root.swap ? @image-url(", res.code)
            self.assertFalse(
                any("unsupported dynamic attribute 'src'" in d.message for d in res.diagnostics),
                res.diagnostics,
            )


class TestControlledInputsAndForms(unittest.TestCase):
    def test_controlled_input_modes_and_form_submit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_files(
                root,
                {
                    "src/App.tsx": """
import { useState } from 'react';
export default function App() {
  const [name, setName] = useState("hi");
  const [code, setCode] = useState("AB");
  const [agree, setAgree] = useState(false);
  const [submitted, setSubmitted] = useState("");
  return (
    <form onSubmit={(e) => { e.preventDefault(); setSubmitted(name); }}>
      <input type="text" value={name} onChange={(e) => setName(e.target.value)} />
      <input type="text" value={code} onChange={(e) => setCode(e.target.value.toUpperCase())} />
      <input type="text" value={submitted} />
      <input type="checkbox" checked={agree} onChange={(e) => setAgree(e.target.checked)} />
      <button type="submit">Save</button>
    </form>
  );
}
""",
                },
            )
            res = compile_file(root / "src/App.tsx", enable_react=True)
            self.assertIn("text <=> root.name;", res.code)
            self.assertIn("text: root.code;", res.code)
            self.assertIn("self.text = root.code;", res.code)
            self.assertIn("read-only: true;", res.code)
            self.assertIn("checked <=> root.agree;", res.code)
            # Form submit wired to submit button AND input accepted.
            self.assertIn("accepted(text) => { root.submitted = root.name; }", res.code)
            self.assertIn("clicked => { root.submitted = root.name; }", res.code)


class TestBundleExtractorAndImmutability(unittest.TestCase):
    def _make_min_bundle(self, app_vars: str, app_render: str, *, prefix: str = "x") -> str:
        return (
            f"var {prefix}w=(a,b)=>()=>(b||(a((b={{exports:{{}}}}).exports,b,b.exports),a=null),b.exports);"
            f"var {prefix}r={prefix}w(e=>{{var s=Symbol.for('react.transitional.element');e.useState=()=>[];e.StrictMode=Symbol.for('react.strict_mode');}});"
            f"var {prefix}re={prefix}w((e,m)=>{{m.exports={prefix}r();}});"
            f"var {prefix}rd={prefix}w(e=>{{e.createRoot=()=>({{render:()=>{{}}}});}});"
            f"var {prefix}rde={prefix}w((e,m)=>{{m.exports={prefix}rd();}});"
            f"var {prefix}j={prefix}w(e=>{{var s=Symbol.for('react.transitional.element');e.jsx=()=>{{}};e.jsxs=()=>{{}};}});"
            f"var {prefix}je={prefix}w((e,m)=>{{m.exports={prefix}j();}})();"
            f"var {prefix}R={prefix}re(),{prefix}D={prefix}rde();"
            f"{app_vars}"
            f"{prefix}D.createRoot(document.getElementById('root')).render({prefix}je.jsx({prefix}R.StrictMode,{{children:{app_render}}}));"
        )

    def test_renamed_runtime_identifiers_fingerprint_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            js = self._make_min_bundle(
                "var z_items=['Alpha','Beta'];",
                "z_je.jsx(function(){let[c,s]=z_R.useState(0);return z_je.jsxs('div',{children:[z_je.jsx('span',{children:c}),z_items.map(i=>z_je.jsx('p',{children:i},i)),z_je.jsx('button',{onClick:()=>s(v=>v+1),children:'Inc'})]});},{})",
                prefix="z_",
            )
            _write_files(
                root,
                {
                    "index.html": '<html><body><div id="root"></div><script type="module" src="/app.js"></script></body></html>',
                    "app.js": js,
                },
            )
            res = compile_file(root / "index.html", enable_react=True)
            self.assertEqual(len(res.ir.state), 1)
            self.assertEqual([c.name for c in res.ir.constants], ["z_items"])
            self.assertIn("for i in root.z-items :", res.code)

    def test_mutated_aliased_and_escaped_bundle_vars_are_rejected(self):
        cases = [
            ("push", "var arr=['A'];", "arr.push('B');"),
            ("index_write", "var arr=['A'];", "arr[0]='B';"),
            ("reassign", "var arr=['A'];", "arr=['B'];"),
            ("alias", "var arr=['A'];", "var copy=arr;"),
            ("escape", "var arr=['A'];", "someHelper(arr);"),
        ]
        for label, decl, bad_op in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                js = self._make_min_bundle(
                    decl,
                    f"q_je.jsx(function(){{return q_je.jsxs('div',{{children:[arr.map(i=>q_je.jsx('p',{{children:i}},i)),q_je.jsx('button',{{onClick:()=>{{{bad_op}}},children:'X'}})]}});}},{{}})",
                    prefix="q_",
                )
                _write_files(
                    root,
                    {
                        "index.html": '<html><body><div id="root"></div><script type="module" src="/app.js"></script></body></html>',
                        "app.js": js,
                    },
                )
                model = parse_react_bundle_html((root / "index.html").read_text(), root)
                self.assertNotIn("arr", model.module_constants, f"{label} should be rejected")
                self.assertTrue(
                    any("not effectively constant" in d.message for d in model.diagnostics),
                    f"{label} missing immutability diagnostic: {model.diagnostics}",
                )

    def test_unrecognized_top_level_bundle_code_emits_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            js = (
                self._make_min_bundle(
                    "",
                    "xje.jsx(function(){return xje.jsx('div',{children:'ok'});},{})",
                )
                + "console.log('side effect');"
            )
            _write_files(
                root,
                {
                    "index.html": '<html><body><div id="root"></div><script type="module" src="/app.js"></script></body></html>',
                    "app.js": js,
                },
            )
            model = parse_react_bundle_html((root / "index.html").read_text(), root)
            self.assertTrue(
                any("unrecognized top-level bundle code" in d.message for d in model.diagnostics),
                model.diagnostics,
            )


@unittest.skipUnless(
    (NPMTESTING / "index.html").is_file() and (NPMTESTING / "dist" / "index.html").is_file(),
    "untracked example/npmtesting fixture not present",
)
class TestNpmTestingSourceVsBundleEquivalence(unittest.TestCase):
    def test_source_tsx_and_vite_bundle_produce_equivalent_ir_and_ui(self):
        src_res = compile_file(NPMTESTING / "index.html", enable_react=True)
        dist_res = compile_file(NPMTESTING / "dist" / "index.html", enable_react=True)

        # Both compile cleanly with 0 warnings, compiled Tailwind v4 styles, and native SVG Path nodes.
        src_warns = [d for d in src_res.diagnostics if d.level == "warning"]
        dist_warns = [d for d in dist_res.diagnostics if d.level == "warning"]
        self.assertEqual(len(src_warns), 0, src_warns)
        self.assertEqual(len(dist_warns), 0, dist_warns)
        self.assertTrue(
            any("using compiled Tailwind stylesheet:" in d.message for d in src_res.diagnostics),
            src_res.diagnostics,
        )
        for label, code in (("src", src_res.code), ("dist", dist_res.code)):
            self.assertIn("#020618", code, label)
            self.assertEqual(code.count("Path {"), 6, label)
            self.assertEqual(code.count("fill-rule: evenodd"), 2, label)
            self.assertNotIn("oklch(", code, label)
            self.assertNotIn("color-mix(", code, label)
            self.assertNotIn("calc(", code, label)
            self.assertIn("transform-rotation: -12deg;", code, label)

        # Equivalent state shape.
        self.assertEqual(len(src_res.ir.state), 1)
        self.assertEqual(len(dist_res.ir.state), 1)
        self.assertEqual(src_res.ir.state[0].value_type.kind, "int")
        self.assertEqual(dist_res.ir.state[0].value_type.kind, "int")

        # Equivalent struct schemas (sorted by field set).
        src_schemas = sorted(
            tuple((f.name, f.field_type.kind) for f in s.fields) for s in src_res.ir.structs
        )
        dist_schemas = sorted(
            tuple((f.name, f.field_type.kind) for f in s.fields) for s in dist_res.ir.structs
        )
        self.assertEqual(src_schemas, dist_schemas)

        # Equivalent rendered line count and key interactive constructs.
        self.assertEqual(
            src_res.code.count("\n"),
            dist_res.code.count("\n"),
        )
        for marker in ("Build faster, ship sharper.", "Count is", "Reset", "callback open-link(string);"):
            self.assertIn(marker, src_res.code)
            self.assertIn(marker, dist_res.code)
        self.assertIn("root.count = root.count + 1;", src_res.code)
        self.assertIn("root.e = root.e + 1;", dist_res.code)
        self.assertIn("root.count = 0;", src_res.code)
        self.assertIn("root.e = 0;", dist_res.code)


class TestStateModelEdgeSemanticsAndFingerprinting(unittest.TestCase):
    def test_identical_state_updates_across_branches_are_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_files(
                root,
                {
                    "src/App.tsx": """
import { useState } from 'react';
export default function App() {
  const [count, setCount] = useState(0);
  const [flag, setFlag] = useState(true);
  return (
    <div>
      <button onClick={() => {
        if (flag) { setCount(c => c + 1); } else { setCount(c => c + 1); }
      }}>SameUpd</button>
      <button onClick={() => {
        if (flag) { setCount(5); } else { setCount(5); }
      }}>SameVal</button>
    </div>
  );
}
"""
                },
            )
            res = compile_file(root / "src/App.tsx", enable_react=True)
            self.assertIn("root.count = root.count + 1;", res.code)
            self.assertIn("root.count = 5;", res.code)

    def test_early_return_with_explicit_else_and_nested_partial_return(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_files(
                root,
                {
                    "src/App.tsx": """
import { useState } from 'react';
export default function App() {
  const [flag, setFlag] = useState(true);
  const [inner, setInner] = useState(false);
  const [a, setA] = useState(0);
  const [b, setB] = useState(0);
  return (
    <div>
      <button onClick={() => {
        if (flag) { setA(1); return; } else { setA(2); }
        setB(3);
      }}>ThenRet</button>
      <button onClick={() => {
        if (flag) { setA(1); } else { setA(2); return; }
        setB(4);
      }}>ElseRet</button>
      <button onClick={() => {
        if (flag) { setA(1); return; } else { setA(2); return; }
        setB(99);
      }}>BothRet</button>
      <button onClick={() => {
        if (flag) {
          if (inner) { setA(10); return; }
          setA(20);
        }
        setB(5);
      }}>PartialRet</button>
    </div>
  );
}
"""
                },
            )
            res = compile_file(root / "src/App.tsx", enable_react=True)
            self.assertIn("root.b = root.flag ? root.b : 3;", res.code)
            self.assertIn("root.b = root.flag ? 4 : root.b;", res.code)
            self.assertNotIn("99", res.code)
            self.assertIn("(root.flag && root.inner) ? root.b : 5", res.code)

    def test_lexical_scope_isolation_for_helpers_and_branch_locals(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_files(
                root,
                {
                    "src/App.tsx": """
import { useState } from 'react';
export default function App() {
  const [count, setCount] = useState(0);
  const [flag, setFlag] = useState(true);
  const x = 10;
  function bumpByLexicalX() {
    setCount(c => c + x);
  }
  return (
    <div>
      <button onClick={() => {
        const x = 999;
        const localOnly = () => { setCount(777); };
        bumpByLexicalX();
      }}>Lexical</button>
      <button onClick={() => {
        localOnly();
      }}>NoLeak</button>
      <button onClick={() => {
        let delta = 1;
        if (flag) { delta = 5; }
        setCount(c => c + delta);
      }}>OuterMut</button>
      <button onClick={() => {
        let delta = 1;
        if (flag) { let delta = 99; }
        setCount(c => c + delta);
      }}>ShadowOnly</button>
    </div>
  );
}
"""
                },
            )
            res = compile_file(root / "src/App.tsx", enable_react=True)
            # Component helper sees lexical derived `root.derived-x` (10), NOT caller's `999`.
            self.assertIn("root.count = root.count + root.derived-x;", res.code)
            self.assertNotIn("999", res.code)
            # `localOnly` must NOT leak from Lexical button to NoLeak button.
            self.assertTrue(
                any("localOnly" in d.message for d in res.diagnostics),
                res.diagnostics,
            )
            # Outer `let delta` mutation merges across branch; shadowing `let delta = 99` does NOT.
            self.assertIn("root.count = root.count + (root.flag ? 5 : 1);", res.code)
            self.assertIn("root.count = root.count + 1;", res.code)
            self.assertNotIn("99", res.code)

    def test_multiple_callbacks_prop_snapshot_and_batching_diagnostics(self):
        # 1. Pure functional updaters + prop snapshot across callbacks: 0 warnings.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_files(
                root,
                {
                    "src/Child.tsx": """
interface ChildProps {
  total: number;
  onAdd: (n: number) => void;
  onRecord: (v: number) => void;
}
export function Child({ total, onAdd, onRecord }: ChildProps) {
  return (
    <button onClick={() => { onAdd(1); onRecord(total); onAdd(2); }}>Run</button>
  );
}
""",
                    "src/App.tsx": """
import { useState } from 'react';
import { Child } from './Child';
export default function App() {
  const [total, setTotal] = useState(10);
  const [seen, setSeen] = useState(0);
  return <Child total={total} onAdd={(n) => setTotal(t => t + n)} onRecord={(v) => setSeen(v)} />;
}
""",
                },
            )
            res = compile_file(root / "src/App.tsx", enable_react=True)
            warns = [d for d in res.diagnostics if d.level == "warning"]
            self.assertEqual(warns, [], warns)
            self.assertIn("snap-prop-total", res.code)

        # 2. Mutually exclusive branches with snapshot setter: at most 1 callback per path -> 0 warnings.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_files(
                root,
                {
                    "src/Child.tsx": """
interface ChildProps {
  flag: boolean;
  onAdd: (n: number) => void;
}
export function Child({ flag, onAdd }: ChildProps) {
  return (
    <button onClick={() => { if (flag) { onAdd(1); } else { onAdd(2); } }}>Pick</button>
  );
}
""",
                    "src/App.tsx": """
import { useState } from 'react';
import { Child } from './Child';
export default function App() {
  const [total, setTotal] = useState(0);
  return <Child flag={true} onAdd={(n) => setTotal(total + n)} />;
}
""",
                },
            )
            res = compile_file(root / "src/App.tsx", enable_react=True)
            warns = [d for d in res.diagnostics if d.level == "warning"]
            self.assertEqual(warns, [], warns)

        # 3. Repeated snapshot-dependent callback in one event: explicit cross-component batching warning.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_files(
                root,
                {
                    "src/Child.tsx": """
interface ChildProps {
  onAdd: (n: number) => void;
}
export function Child({ onAdd }: ChildProps) {
  return (
    <button onClick={() => { onAdd(1); onAdd(2); }}>Double</button>
  );
}
""",
                    "src/App.tsx": """
import { useState } from 'react';
import { Child } from './Child';
export default function App() {
  const [total, setTotal] = useState(0);
  return <Child onAdd={(n) => setTotal(total + n)} />;
}
""",
                },
            )
            res = compile_file(root / "src/App.tsx", enable_react=True)
            self.assertTrue(
                any("cross-component React batching is not supported" in d.message for d in res.diagnostics),
                res.diagnostics,
            )

    def test_bundle_fingerprinting_rejects_false_positives(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            js = (
                # Fake wrapper helper (does NOT allocate {exports:{}} lazy thunk).
                "var fakeW = (m) => m.exports;"
                # Fake modulepreload call (NOT a 0-arg IIFE).
                "run('modulepreload relList createElement');"
                # Real CJS wrapper helper + minimal runtime.
                "var w=(a,b)=>()=>(b||(a((b={exports:{}}).exports,b,b.exports),a=null),b.exports);"
                "var r=w(e=>{var s=Symbol.for('react.transitional.element');e.useState=()=>[];});"
                "var re=w((e,m)=>{m.exports=r();});"
                "var rd=w(e=>{e.createRoot=()=>({render:()=>{}});});"
                "var rde=w((e,m)=>{m.exports=rd();});"
                "var j=w(e=>{var s=Symbol.for('react.transitional.element');e.jsx=()=>{};e.jsxs=()=>{};});"
                "var je=w((e,m)=>{m.exports=j();})();"
                # Decoy plain string containing runtime markers MUST NOT be classified as runtime.
                "var decoy='react.element .createRoot= .useState=';"
                # Call with argument MUST NOT be classified as runtime namespace instantiation.
                "var notNs=re(123);"
                "var R=re(),D=rde();"
                "D.createRoot(document.getElementById('root')).render(je.jsx(function(){return je.jsx('div',{children:decoy});},{}));"
            )
            _write_files(
                root,
                {
                    "index.html": '<html><body><div id="root"></div><script type="module" src="/app.js"></script></body></html>',
                    "app.js": js,
                },
            )
            model = parse_react_bundle_html((root / "index.html").read_text(), root)
            # Non-IIFE `run(...)` MUST emit unrecognized top-level bundle code warning.
            self.assertTrue(
                any("unrecognized top-level bundle code" in d.message for d in model.diagnostics),
                model.diagnostics,
            )
            # `decoy` MUST remain a normal app constant, NOT be stripped as runtime.
            self.assertIn("decoy", model.module_constants)


class TestPhase5BStructuredReact(unittest.TestCase):
    def test_typed_empty_array_forward_ts_refs_and_inline_object_type(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_files(
                root,
                {
                    "index.html": '<html><body><div id="root"></div><script type="module" src="/src/main.tsx"></script></body></html>',
                    "src/main.tsx": (
                        "import { createRoot } from 'react-dom/client';\n"
                        "import App from './App';\n"
                        "createRoot(document.getElementById('root')!).render(<App />);\n"
                    ),
                    "src/types.ts": (
                        "export interface TodoItem {\n"
                        "  id: number;\n"
                        "  label: string;\n"
                        "  done: boolean;\n"
                        "}\n"
                    ),
                    "src/App.tsx": (
                        "import { useState } from 'react';\n"
                        "import type { TodoItem } from './types';\n"
                        "interface User { name: string; meta: Meta; }\n"
                        "interface Meta { role: string; count: number; }\n"
                        "interface UnusedProps { ignored: string; }\n"
                        "export default function App() {\n"
                        "  const [items] = useState<TodoItem[]>([]);\n"
                        "  const [user, setUser] = useState<User>({ name: 'Ada', meta: { role: 'dev', count: 0 } });\n"
                        "  const [badge] = useState<{ label: string }>({ label: 'ok' });\n"
                        "  const { name, meta: { role, count } } = user;\n"
                        "  const bump = () => {\n"
                        "    setUser(prev => ({ ...prev, meta: { ...prev.meta, count: prev.meta.count + 1 } }));\n"
                        "    setUser(prev => ({ ...prev, meta: { ...prev.meta, count: prev.meta.count + 1 } }));\n"
                        "  };\n"
                        "  return (\n"
                        "    <div>\n"
                        "      <span>{name}:{role}:{count}:{badge.label}</span>\n"
                        "      <button onClick={bump}>Bump</button>\n"
                        "      {items.map(({ id, label }) => <span key={id}>{label}</span>)}\n"
                        "    </div>\n"
                        "  );\n"
                        "}\n"
                    ),
                },
            )
            res = compile_file(root / "index.html", enable_react=True, output_dir=root)
            warnings = [d.message for d in res.diagnostics if d.level == "warning"]
            self.assertEqual(warnings, [], res.diagnostics)
            self.assertIn("export struct TodoItem {", res.code)
            self.assertIn("export struct User {", res.code)
            self.assertIn("export struct Meta {", res.code)
            self.assertNotIn("UnusedProps", res.code)
            self.assertIn("in-out property <[TodoItem]> items: [];", res.code)
            # Chained functional object updaters MUST compose (+1 then +1), not overwrite!
            self.assertIn("(root.user.meta.count + 1) + 1", res.code)
            # Destructured `.map(({ id, label }) => ...)`
            self.assertIn("for props in root.items : Text {", res.code)
            self.assertIn("text: props.label;", res.code)

    def test_missing_required_field_and_object_equality_emit_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_files(
                root,
                {
                    "index.html": '<html><body><div id="root"></div><script type="module" src="/src/main.tsx"></script></body></html>',
                    "src/App.tsx": (
                        "import { useState } from 'react';\n"
                        "interface User { name: string; age: number; }\n"
                        "export default function App() {\n"
                        "  const [a] = useState<User>({ name: 'Ada' });\n"
                        "  const [b] = useState<User>({ name: 'Ada', age: 30 });\n"
                        "  const [c] = useState<User>({ name: 'Ada', age: 30 });\n"
                        "  return <div><span>{b === c ? 'yes' : 'no'}</span><span>{a.name}</span></div>;\n"
                        "}\n"
                    ),
                },
            )
            res = compile_file(root / "src/App.tsx", enable_react=True, output_dir=root)
            warnings = [d.message for d in res.diagnostics if d.level == "warning"]
            self.assertTrue(any("missing required field(s) age" in m for m in warnings), warnings)
            self.assertTrue(any("reference equality" in m for m in warnings), warnings)
            self.assertNotIn("root.b == root.c", res.code)

    def test_react_snapshot_vs_functional_object_updater_and_rest_destructuring(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_files(
                root,
                {
                    "index.html": '<html><body><div id="root"></div><script type="module" src="/src/main.tsx"></script></body></html>',
                    "src/App.tsx": (
                        "import { useState } from 'react';\n"
                        "export default function App() {\n"
                        "  const [user, setUser] = useState({ name: 'Ada', count: 10, role: 'dev' });\n"
                        "  const snapOverwrite = () => {\n"
                        "    setUser({ ...user, count: user.count + 1 });\n"
                        "    setUser({ ...user, count: user.count + 1 });\n"
                        "  };\n"
                        "  const funcQueue = () => {\n"
                        "    setUser(({ count, ...rest }) => ({ ...rest, count: count + 1 }));\n"
                        "    setUser(prev => { const { count } = prev; return { ...prev, count: count + 1 }; });\n"
                        "  };\n"
                        "  return (\n"
                        "    <div>\n"
                        "      <span>{user.name}:{user.count}</span>\n"
                        "      <button onClick={snapOverwrite}>Snap</button>\n"
                        "      <button onClick={funcQueue}>Func</button>\n"
                        "    </div>\n"
                        "  );\n"
                        "}\n"
                    ),
                },
            )
            res = compile_file(root / "src/App.tsx", enable_react=True, output_dir=root)
            warnings = [d.message for d in res.diagnostics if d.level == "warning"]
            self.assertEqual(warnings, [], res.diagnostics)
            # Non-functional snapshot overwrite keeps single +1.
            self.assertIn("count: root.user.count + 1", res.code)
            # Chained functional updater with destructured param & block body composes +1 +1.
            self.assertIn("count: (root.user.count + 1) + 1", res.code)

    def test_source_tsx_and_bundle_equivalence_for_structured_state_spread(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tsx_dir = root / "src_app"
            dist_dir = root / "dist_app"
            _write_files(
                tsx_dir,
                {
                    "index.html": '<html><body><div id="root"></div><script type="module" src="/src/main.tsx"></script></body></html>',
                    "src/main.tsx": (
                        "import { createRoot } from 'react-dom/client';\n"
                        "import App from './App';\n"
                        "createRoot(document.getElementById('root')!).render(<App />);\n"
                    ),
                    "src/App.tsx": (
                        "import { useState } from 'react';\n"
                        "export default function App() {\n"
                        "  const [user, setUser] = useState({ name: 'Ada', count: 0 });\n"
                        "  const inc = () => setUser(prev => ({ ...prev, count: prev.count + 1 }));\n"
                        "  return <div><span>{user.name}:{user.count}</span><button onClick={inc}>Inc</button></div>;\n"
                        "}\n"
                    ),
                },
            )
            bundle_js = (
                "var w=(a,b)=>()=>(b||(a((b={exports:{}}).exports,b,b.exports),a=null),b.exports);"
                "var r=w(e=>{var s=Symbol.for('react.transitional.element');e.useState=()=>[];});"
                "var re=w((e,m)=>{m.exports=r();});"
                "var rd=w(e=>{e.createRoot=()=>({render:()=>{}});});"
                "var rde=w((e,m)=>{m.exports=rd();});"
                "var j=w(e=>{var s=Symbol.for('react.transitional.element');e.jsx=()=>{};e.jsxs=()=>{};});"
                "var je=w((e,m)=>{m.exports=j();})();"
                "var R=re(),D=rde();"
                "function App(){const[u,su]=R.useState({name:'Ada',count:0});"
                "const inc=()=>su(p=>({...p,count:p.count+1}));"
                "return je.jsxs('div',{children:[je.jsx('span',{children:`${u.name}:${u.count}`}),je.jsx('button',{onClick:inc,children:'Inc'})]});}"
                "D.createRoot(document.getElementById('root')).render(je.jsx(App,{}));"
            )
            _write_files(
                dist_dir,
                {
                    "index.html": '<html><body><div id="root"></div><script type="module" src="/app.js"></script></body></html>',
                    "app.js": bundle_js,
                },
            )
            src_res = compile_file(tsx_dir / "index.html", enable_react=True, output_dir=tsx_dir)
            dist_res = compile_file(dist_dir / "index.html", enable_react=True, output_dir=dist_dir)
            self.assertEqual([d for d in src_res.diagnostics if d.level == "warning"], [], src_res.diagnostics)
            self.assertEqual([d for d in dist_res.diagnostics if d.level == "warning"], [], dist_res.diagnostics)
            self.assertEqual(len(src_res.ir.structs), 1)
            self.assertEqual(len(dist_res.ir.structs), 1)
            self.assertEqual(
                [f.field_type.kind for f in src_res.ir.structs[0].fields],
                [f.field_type.kind for f in dist_res.ir.structs[0].fields],
            )
            self.assertIn("count: root.user.count + 1", src_res.code)
            self.assertIn("count: root.u.count + 1", dist_res.code)


if __name__ == "__main__":
    unittest.main()
