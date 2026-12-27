from __future__ import annotations

import shutil
import subprocess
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

    def test_viewport_constraints_and_conditional_overlays_compile(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _write_files(root, {
                "App.tsx": """
                    import './app.css';
                    function Dialog() {
                      return <div className="modal"><div className="panel">Dialog</div></div>;
                    }
                    function Header({open}: {open: boolean}) {
                      return <header className="header"><div className="field">
                        Input{open && <button className="clear">Clear</button>}
                      </div></header>;
                    }
                    function Shell({open}: {open: boolean}) {
                      return <><main><Header open={open}/><div className="grid">
                        <div>One</div><div>Two</div>
                      </div></main>{open && <Dialog/>}</>;
                    }
                    export default function App() { return <Shell open={true}/>; }
                """,
                "app.css": """
                    main { min-height: 100vh; }
                    .grid { display:grid; grid-template-columns: 1fr; }
                    .header { position:sticky; top:0; display:flex; padding:4px; }
                    .field { position:relative; width: 140px; height: 40px; }
                    .clear { position:absolute; right:5%; top:50%; }
                    .modal { position:fixed; inset:0; display:flex; justify-content:center;
                             align-items:center; background:#0008; }
                    .panel { max-height:90vh; overflow-y:auto; }
                    @media (min-width: 640px) {
                      .header { padding:20px; }
                      .grid { grid-template-columns: repeat(2, 1fr); }
                    }
                """,
            })
            result = compile_file(root / "App.tsx", enable_react=True)
        code = result.code
        self.assertIn("root.viewport-width >= 640px", code)
        self.assertIn("max-height: root.viewport-height * 0.9;", code)
        self.assertIn("viewport-width: root.width;", code)
        self.assertIn("viewport-width: root.viewport-width;", code)
        self.assertIn("y: parent.height * 0.5;", code)
        self.assertIn("width: root.viewport-width - 0px - 0px;", code)
        if viewer := shutil.which("slint-viewer"):
            checked = subprocess.run(
                [viewer, "--check", "-"], input=code, text=True, capture_output=True, timeout=30,
            )
            self.assertEqual(checked.returncode, 0, checked.stderr)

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
            self.assertFalse(any("useEffect" in d.message for d in res.diagnostics))
            self.assertFalse(res.ir.deferred_init_actions)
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


class TestPhase5CDynamicCollectionsReact(unittest.TestCase):
    def test_task_list_source_and_bundle_equivalence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tsx_dir = Path(tmp) / "src_app"
            dist_dir = Path(tmp) / "dist_app"
            _write_files(
                tsx_dir,
                {
                    "index.html": '<html><head><title>Tasks</title></head><body><div id="root"></div><script type="module" src="/src/main.tsx"></script></body></html>',
                    "src/main.tsx": (
                        "import { createRoot } from 'react-dom/client';\n"
                        "import App from './App';\n"
                        "createRoot(document.getElementById('root')!).render(<App />);\n"
                    ),
                    "src/App.tsx": (
                        "import { useState } from 'react';\n"
                        "interface Task { id: number; title: string; done: boolean; }\n"
                        "function TaskRow({ task, onToggle, onDelete }: { task: Task; onToggle: () => void; onDelete: () => void }) {\n"
                        "  return <div><span>{task.title}</span><button onClick={onToggle}>Toggle</button><button onClick={onDelete}>Del</button></div>;\n"
                        "}\n"
                        "export default function App() {\n"
                        "  const [tasks, setTasks] = useState<Task[]>([]);\n"
                        "  const [draft, setDraft] = useState('');\n"
                        "  const [filter, setFilter] = useState('all');\n"
                        "  const [nextId, setNextId] = useState(1);\n"
                        "  const addTask = () => {\n"
                        "    if (draft === '') return;\n"
                        "    setTasks(prev => [...prev, { id: nextId, title: draft, done: false }]);\n"
                        "    setNextId(n => n + 1);\n"
                        "    setDraft('');\n"
                        "  };\n"
                        "  const prependTask = () => {\n"
                        "    setTasks(prev => [{ id: nextId, title: 'Top', done: false }, ...prev]);\n"
                        "    setNextId(n => n + 1);\n"
                        "  };\n"
                        "  const toggleTask = (idx: number) => {\n"
                        "    setTasks(prev => prev.map((t, i) => i === idx ? { ...t, done: !t.done } : t));\n"
                        "  };\n"
                        "  const deleteTask = (idx: number) => {\n"
                        "    setTasks(prev => prev.filter((_, i) => i !== idx));\n"
                        "  };\n"
                        "  const clearAll = () => setTasks([]);\n"
                        "  return (\n"
                        "    <div>\n"
                        "      <input value={draft} onChange={e => setDraft(e.target.value)} />\n"
                        "      <button onClick={addTask}>Add</button>\n"
                        "      <button onClick={prependTask}>Prepend</button>\n"
                        "      <button onClick={clearAll}>Clear</button>\n"
                        "      <button onClick={() => setFilter('done')}>DoneOnly</button>\n"
                        "      {tasks.length === 0 && <span>Empty</span>}\n"
                        "      {tasks.map((t, i) => (filter === 'all' || (filter === 'done' && t.done)) ? <TaskRow key={t.id} task={t} onToggle={() => toggleTask(i)} onDelete={() => deleteTask(i)} /> : null)}\n"
                        "    </div>\n"
                        "  );\n"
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
                "function TaskRow({task,onToggle,onDelete}){"
                "return je.jsxs('div',{children:[je.jsx('span',{children:task.title}),je.jsx('button',{onClick:onToggle,children:'Toggle'}),je.jsx('button',{onClick:onDelete,children:'Del'})]});}"
                "function App(){const[tasks,setTasks]=R.useState([]);const[draft,setDraft]=R.useState('');"
                "const[filter,setFilter]=R.useState('all');const[nextId,setNextId]=R.useState(1);"
                "const addTask=()=>{if(draft==='')return;setTasks(p=>[...p,{id:nextId,title:draft,done:false}]);setNextId(n=>n+1);setDraft('');};"
                "const prependTask=()=>{setTasks(p=>[{id:nextId,title:'Top',done:false},...p]);setNextId(n=>n+1);};"
                "const toggleTask=idx=>{setTasks(p=>p.map((t,i)=>i===idx?{...t,done:!t.done}:t));};"
                "const deleteTask=idx=>{setTasks(p=>p.filter((_,i)=>i!==idx));};"
                "const clearAll=()=>setTasks([]);"
                "return je.jsxs('div',{children:["
                "je.jsx('input',{value:draft,onChange:e=>setDraft(e.target.value)}),"
                "je.jsx('button',{onClick:addTask,children:'Add'}),"
                "je.jsx('button',{onClick:prependTask,children:'Prepend'}),"
                "je.jsx('button',{onClick:clearAll,children:'Clear'}),"
                "je.jsx('button',{onClick:()=>setFilter('done'),children:'DoneOnly'}),"
                "tasks.length===0&&je.jsx('span',{children:'Empty'}),"
                "tasks.map((t,i)=>(filter==='all'||(filter==='done'&&t.done))?je.jsx(TaskRow,{task:t,onToggle:()=>toggleTask(i),onDelete:()=>deleteTask(i)},t.id):null)"
                "]});}"
                "D.createRoot(document.getElementById('root')).render(je.jsx(App,{}));"
            )
            _write_files(
                dist_dir,
                {
                    "index.html": '<html><head><title>Tasks</title></head><body><div id="root"></div><script type="module" src="/app.js"></script></body></html>',
                    "app.js": bundle_js,
                },
            )
            src_res = compile_file(tsx_dir / "index.html", enable_react=True, output_dir=tsx_dir)
            dist_res = compile_file(dist_dir / "index.html", enable_react=True, output_dir=dist_dir)
            self.assertEqual([d for d in src_res.diagnostics if d.level == "warning"], [], src_res.diagnostics)
            self.assertEqual([d for d in dist_res.diagnostics if d.level == "warning"], [], dist_res.diagnostics)
            for res in (src_res, dist_res):
                self.assertIn(".push(", res.code)
                self.assertIn(".insert(0,", res.code)
                self.assertIn(".remove(", res.code)
                self.assertIn(".done = !", res.code)
                self.assertIn("root.tasks = [];", res.code)
                self.assertIn("component TaskRow {", res.code)

    def test_ownership_rejects_aliased_escaped_shallow_spread_and_stateful_child(self) -> None:
        cases = [
            (
                "state_alias",
                "const [items, setItems] = useState<Item[]>([{ id: 1, label: 'A' }]);"
                "const [backup, setBackup] = useState<Item[]>([]);"
                "const go = () => { setBackup(items); setItems(p => [...p, { id: 2, label: 'B' }]); };",
                "aliased into state 'backup'",
            ),
            (
                "callback_escape",
                "const [items, setItems] = useState<Item[]>([{ id: 1, label: 'A' }]);"
                "const go = () => { onExport(items); setItems(p => [...p, { id: 2, label: 'B' }]); };",
                "escapes through callback 'onExport()'",
            ),
            (
                "captured_handle_escape",
                "const [items, setItems] = useState<Item[]>([{ id: 1, label: 'A' }]);"
                "const go = () => { const snap = items; onExport(snap); setItems(p => [...p, { id: 2, label: 'B' }]); };",
                "escapes through callback 'onExport()'",
            ),
            (
                "shallow_spread_nested_list",
                "interface Bucket { title: string; tags: string[]; }"
                "const [items, setItems] = useState<Bucket[]>([{ title: 'A', tags: ['x'] }]);"
                "const [holder, setHolder] = useState<Bucket>({ title: 'H', tags: [] });"
                "const go = () => { setHolder({ ...items[0], title: 'Copy' }); setItems(p => [...p, { title: 'B', tags: [] }]); };",
                "aliased into state 'holder'",
            ),
        ]
        for label, body_js, expected_sub in cases:
            with self.subTest(label=label):
                with tempfile.TemporaryDirectory() as tmp:
                    d = Path(tmp)
                    _write_files(
                        d,
                        {
                            "index.html": '<html><body><div id="root"></div><script type="module" src="/src/main.tsx"></script></body></html>',
                            "src/main.tsx": "import { createRoot } from 'react-dom/client'; import App from './App'; createRoot(document.getElementById('root')!).render(<App onExport={() => {}} />);",
                            "src/App.tsx": (
                                "import { useState } from 'react';\n"
                                "interface Item { id: number; label: string; }\n"
                                "export default function App({ onExport }: { onExport: (xs: any) => void }) {\n"
                                f"  {body_js}\n"
                                "  return <button onClick={go}>Go</button>;\n"
                                "}\n"
                            ),
                        },
                    )
                    res = compile_file(d / "index.html", enable_react=True, output_dir=d)
                    warnings = [diag.message for diag in res.diagnostics if diag.level == "warning"]
                    self.assertTrue(any(expected_sub in w for w in warnings), f"{label}: {warnings}")
                    self.assertNotIn("root.items.push(", res.code)

    def test_ownership_child_prop_read_only_vs_stateful_and_structural_independence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            _write_files(
                d,
                {
                    "index.html": '<html><body><div id="root"></div><script type="module" src="/src/main.tsx"></script></body></html>',
                    "src/main.tsx": "import { createRoot } from 'react-dom/client'; import App from './App'; createRoot(document.getElementById('root')!).render(<App />);",
                    "src/App.tsx": (
                        "import { useState } from 'react';\n"
                        "interface Item { id: number; label: string; }\n"
                        "function ReadOnlyList({ list }: { list: Item[] }) {\n"
                        "  return <div>{list.map(x => <span>{x.label}</span>)}</div>;\n"
                        "}\n"
                        "function StatefulCopy({ list }: { list: Item[] }) {\n"
                        "  const [saved] = useState(list);\n"
                        "  return <span>{saved.length}</span>;\n"
                        "}\n"
                        "export default function App() {\n"
                        "  const [owned, setOwned] = useState<Item[]>([{ id: 1, label: 'A' }]);\n"
                        "  const [shared, setShared] = useState<Item[]>([{ id: 1, label: 'S' }]);\n"
                        "  const goOwned = () => setOwned(p => [...p, { id: 2, label: 'B' }]);\n"
                        "  const goShared = () => setShared(p => [...p, { id: 2, label: 'T' }]);\n"
                        "  return (<div><ReadOnlyList list={owned} /><StatefulCopy list={shared} />"
                        "    <button onClick={goOwned}>Owned</button><button onClick={goShared}>Shared</button></div>);\n"
                        "}\n"
                    ),
                },
            )
            res = compile_file(d / "index.html", enable_react=True, output_dir=d)
            warnings = [diag.message for diag in res.diagnostics if diag.level == "warning"]
            self.assertIn("root.owned.push(", res.code)
            self.assertNotIn("root.shared.push(", res.code)
            self.assertTrue(any("shared" in w and "StatefulCopy" in w for w in warnings), warnings)

    def test_queued_functional_vs_non_functional_and_mixed_scalar_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            _write_files(
                d,
                {
                    "index.html": '<html><body><div id="root"></div><script type="module" src="/src/main.tsx"></script></body></html>',
                    "src/main.tsx": "import { createRoot } from 'react-dom/client'; import App from './App'; createRoot(document.getElementById('root')!).render(<App />);",
                    "src/App.tsx": (
                        "import { useState } from 'react';\n"
                        "interface T { id: number; }\n"
                        "export default function App() {\n"
                        "  const [items, setItems] = useState<T[]>([]);\n"
                        "  const [lastLen, setLastLen] = useState(0);\n"
                        "  const chain = () => {\n"
                        "    setItems(p => [...p, { id: p.length }]);\n"
                        "    setItems(p => [...p, { id: p.length }]);\n"
                        "    setLastLen(items.length);\n"
                        "  };\n"
                        "  const replace = () => {\n"
                        "    setItems([...items, { id: 1 }]);\n"
                        "    setItems([...items, { id: 2 }]);\n"
                        "  };\n"
                        "  const overrideClear = () => {\n"
                        "    setItems(p => [...p, { id: 9 }]);\n"
                        "    setItems([]);\n"
                        "  };\n"
                        "  return (<div><button onClick={chain}>Chain</button><button onClick={replace}>Replace</button><button onClick={overrideClear}>Clear</button></div>);\n"
                        "}\n"
                    ),
                },
            )
            res = compile_file(d / "index.html", enable_react=True, output_dir=d)
            warnings = [diag.message for diag in res.diagnostics if diag.level == "warning"]
            self.assertEqual(warnings, [], res.diagnostics)
            # `chain` records pre-mutation length BEFORE pushing 2 items, and each push uses live length.
            chain_idx = res.code.index('text: "Chain";')
            replace_idx = res.code.index('text: "Replace";')
            clear_idx = res.code.index('text: "Clear";')
            chain_block = res.code[chain_idx:replace_idx]
            replace_block = res.code[replace_idx:clear_idx]
            clear_block = res.code[clear_idx:]
            self.assertLess(chain_block.index("root.last-len = root.items.length;"), chain_block.index("root.items.push("))
            self.assertEqual(chain_block.count("root.items.push("), 2)
            # Non-functional replacement drops `{ id: 1 }` and emits only `{ id: 2 }`.
            self.assertNotIn("id: 1", replace_block)
            self.assertIn("id: 2", replace_block)
            # `setItems([])` after queued functional push clears directly.
            self.assertNotIn("id: 9", clear_block)
            self.assertIn("root.items = [];", clear_block)

    def test_filtered_index_warning_and_derived_filter_length_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            _write_files(
                d,
                {
                    "index.html": '<html><body><div id="root"></div><script type="module" src="/src/main.tsx"></script></body></html>',
                    "src/main.tsx": "import { createRoot } from 'react-dom/client'; import App from './App'; createRoot(document.getElementById('root')!).render(<App />);",
                    "src/App.tsx": (
                        "import { useState } from 'react';\n"
                        "interface T { label: string; done: boolean; }\n"
                        "export default function App() {\n"
                        "  const [items] = useState<T[]>([{ label: 'A', done: true }]);\n"
                        "  const visible = items.filter(t => t.done);\n"
                        "  return <div><span>{visible.length}</span>{visible.map((t, i) => <span>{i}:{t.label}</span>)}</div>;\n"
                        "}\n"
                    ),
                },
            )
            res = compile_file(d / "index.html", enable_react=True, output_dir=d)
            warnings = [diag.message for diag in res.diagnostics if diag.level == "warning"]
            self.assertTrue(any(".filter().length" in w for w in warnings), warnings)
            self.assertTrue(any("source model index" in w for w in warnings), warnings)

    def test_required_field_and_unknown_field_validation_in_collection_updates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            _write_files(
                d,
                {
                    "index.html": '<html><body><div id="root"></div><script type="module" src="/src/main.tsx"></script></body></html>',
                    "src/main.tsx": "import { createRoot } from 'react-dom/client'; import App from './App'; createRoot(document.getElementById('root')!).render(<App />);",
                    "src/App.tsx": (
                        "import { useState } from 'react';\n"
                        "interface Task { id: number; title: string; done: boolean; }\n"
                        "export default function App() {\n"
                        "  const [tasks, setTasks] = useState<Task[]>([{ id: 1, title: 'A', done: false }]);\n"
                        "  const badAdd = () => setTasks(prev => [...prev, { id: 2, title: 'B' }]);\n"
                        "  const badUpd = () => setTasks(prev => prev.map((t, i) => i === 0 ? { ...t, bogus: true } : t));\n"
                        "  return <div><button onClick={badAdd}>BadAdd</button><button onClick={badUpd}>BadUpd</button></div>;\n"
                        "}\n"
                    ),
                },
            )
            res = compile_file(d / "index.html", enable_react=True, output_dir=d)
            warnings = [diag.message for diag in res.diagnostics if diag.level == "warning"]
            self.assertTrue(any("missing" in w for w in warnings), warnings)
            self.assertTrue(any("unknown property 'bogus'" in w for w in warnings), warnings)
            self.assertNotIn("root.tasks.push(", res.code)
            self.assertNotIn(".bogus", res.code)


class TestPhase5DEdgeCaseHardening(unittest.TestCase):
    def test_transitive_branch_alias_nested_bucket_child_escape_and_non_fresh_init(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            _write_files(
                d,
                {
                    "index.html": '<html><body><div id="root"></div><script type="module" src="/src/main.tsx"></script></body></html>',
                    "src/main.tsx": "import { createRoot } from 'react-dom/client'; import App from './App'; createRoot(document.getElementById('root')!).render(<App />);",
                    "src/App.tsx": (
                        "import { useState } from 'react';\n"
                        "interface Bucket { id: number; tags: string[]; }\n"
                        "function Leaker(props: { buckets: Bucket[]; onExport: (t: string[]) => void }) {\n"
                        "  const { buckets } = props;\n"
                        "  return <button onClick={() => props.onExport(buckets[0].tags)}>Leak</button>;\n"
                        "}\n"
                        "export default function App() {\n"
                        "  const [flag] = useState(true);\n"
                        "  const [items, setItems] = useState<string[]>(['a']);\n"
                        "  const [buckets, setBuckets] = useState<Bucket[]>([{ id: 1, tags: ['x'] }]);\n"
                        "  const shared: Bucket = { id: 2, tags: ['y'] };\n"
                        "  const [nonFresh, setNonFresh] = useState<Bucket[]>([shared]);\n"
                        "  const [saved, setSaved] = useState<string[]>([]);\n"
                        "  const [savedB, setSavedB] = useState<Bucket>({ id: 0, tags: [] });\n"
                        "  const escapeBranch = () => {\n"
                        "    let alias: string[] = [];\n"
                        "    if (flag) { alias = items; }\n"
                        "    setSaved(alias);\n"
                        "  };\n"
                        "  const escapeNested = () => {\n"
                        "    const b = buckets[0];\n"
                        "    setSavedB({ ...b });\n"
                        "  };\n"
                        "  return (\n"
                        "    <div>\n"
                        "      <Leaker buckets={buckets} onExport={(t: string[]) => setSaved(t)} />\n"
                        "      <button onClick={() => { escapeBranch(); setItems(p => [...p, 'b']); }}>BranchAlias</button>\n"
                        "      <button onClick={() => { escapeNested(); setBuckets(p => [...p, { id: 3, tags: ['z'] }]); }}>NestedAlias</button>\n"
                        "      <button onClick={() => setNonFresh(p => [...p, { id: 4, tags: ['w'] }])}>NonFresh</button>\n"
                        "      <span>{saved.length}:{savedB.id}:{nonFresh.length}</span>\n"
                        "    </div>\n"
                        "  );\n"
                        "}\n"
                    ),
                },
            )
            res = compile_file(d / "index.html", enable_react=True, output_dir=d)
            warnings = [diag.message for diag in res.diagnostics if diag.level == "warning"]
            self.assertTrue(any("items" in w and "refusing" in w for w in warnings), warnings)
            self.assertTrue(any("buckets" in w and "refusing" in w for w in warnings), warnings)
            self.assertTrue(any("nonFresh" in w and "fresh literal" in w for w in warnings), warnings)
            self.assertNotIn("root.items.push(", res.code)
            self.assertNotIn("root.buckets.push(", res.code)
            self.assertNotIn("root.non-fresh.push(", res.code)

    def test_partial_mutation_prevented_on_failed_setter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            _write_files(
                d,
                {
                    "index.html": '<html><body><div id="root"></div><script type="module" src="/src/main.tsx"></script></body></html>',
                    "src/main.tsx": "import { createRoot } from 'react-dom/client'; import App from './App'; createRoot(document.getElementById('root')!).render(<App />);",
                    "src/App.tsx": (
                        "import { useState } from 'react';\n"
                        "export default function App() {\n"
                        "  const [tasks, setTasks] = useState<string[]>(['a']);\n"
                        "  const broken = () => {\n"
                        "    setTasks(p => [...p, 'b']);\n"
                        "    setTasks(p => p.filter(x => x.length > 0));\n"
                        "  };\n"
                        "  return <div><button onClick={broken}>Broken</button><span>{tasks.length}</span></div>;\n"
                        "}\n"
                    ),
                },
            )
            res = compile_file(d / "index.html", enable_react=True, output_dir=d)
            warnings = [diag.message for diag in res.diagnostics if diag.level == "warning"]
            self.assertTrue(any(".filter()" in w for w in warnings), warnings)
            self.assertNotIn("root.tasks.push(", res.code)

    def test_prepend_append_eval_order_and_common_prefix_factoring(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            _write_files(
                d,
                {
                    "index.html": '<html><body><div id="root"></div><script type="module" src="/src/main.tsx"></script></body></html>',
                    "src/main.tsx": "import { createRoot } from 'react-dom/client'; import App from './App'; createRoot(document.getElementById('root')!).render(<App />);",
                    "src/App.tsx": (
                        "import { useState } from 'react';\n"
                        "export default function App() {\n"
                        "  const [flag] = useState(true);\n"
                        "  const [nums, setNums] = useState<number[]>([5]);\n"
                        "  const wrap = () => setNums(p => [p.length, ...p, p.length + 100]);\n"
                        "  const condSeq = () => {\n"
                        "    setNums(p => [...p, 10]);\n"
                        "    if (flag) { setNums(p => [...p, 20]); }\n"
                        "  };\n"
                        "  return <div><button onClick={wrap}>Wrap</button><button onClick={condSeq}>CondSeq</button><span>{nums.length}</span></div>;\n"
                        "}\n"
                    ),
                },
            )
            res = compile_file(d / "index.html", enable_react=True, output_dir=d)
            warnings = [diag.message for diag in res.diagnostics if diag.level == "warning"]
            self.assertEqual(warnings, [], res.diagnostics)
            wrap_idx = res.code.index('text: "Wrap";')
            cond_idx = res.code.index('text: "CondSeq";')
            wrap_block = res.code[wrap_idx:cond_idx]
            cond_block = res.code[cond_idx:]
            # Wrap must snapshot pre-mutation length items BEFORE inserting at index 0.
            self.assertLess(wrap_block.index("let "), wrap_block.index("root.nums.insert("))
            # CondSeq must emit push(10) only ONCE outside the `if (root.flag)` branch.
            self.assertEqual(cond_block.count("root.nums.push(10)"), 1)
            self.assertEqual(cond_block.count("root.nums.push(20)"), 1)

    def test_fractional_literal_rejected_and_runtime_float_index_guarded_in_react(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            _write_files(
                d,
                {
                    "index.html": '<html><body><div id="root"></div><script type="module" src="/src/main.tsx"></script></body></html>',
                    "src/main.tsx": "import { createRoot } from 'react-dom/client'; import App from './App'; createRoot(document.getElementById('root')!).render(<App />);",
                    "src/App.tsx": (
                        "import { useState } from 'react';\n"
                        "export default function App() {\n"
                        "  const [nums, setNums] = useState<number[]>([10, 20, 30]);\n"
                        "  const [idx] = useState(1.5);\n"
                        "  const bad = () => setNums(p => p.filter((_, i) => i !== 1.5));\n"
                        "  const dyn = () => setNums(p => p.map((v, i) => i === idx ? 99 : v));\n"
                        "  return <div><button onClick={bad}>Bad</button><button onClick={dyn}>Dyn</button><span>{nums.length}</span></div>;\n"
                        "}\n"
                    ),
                },
            )
            res = compile_file(d / "index.html", enable_react=True, output_dir=d)
            warnings = [diag.message for diag in res.diagnostics if diag.level == "warning"]
            self.assertTrue(any("fractional array index" in w for w in warnings), warnings)
            self.assertIn("Math.floor(", res.code)
            self.assertIn("== ", res.code)

    def test_tsx_and_bundle_numeric_float_promotion_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d_src = Path(tmp) / "src_app"
            d_dist = Path(tmp) / "dist_app"
            _write_files(
                d_src,
                {
                    "index.html": '<html><body><div id="root"></div><script type="module" src="/src/main.tsx"></script></body></html>',
                    "src/main.tsx": "import { createRoot } from 'react-dom/client'; import App from './App'; createRoot(document.getElementById('root')!).render(<App />);",
                    "src/App.tsx": (
                        "import { useState } from 'react';\n"
                        "interface Item { id: number; score: number; }\n"
                        "export default function App() {\n"
                        "  const [val, setVal] = useState<number>(1);\n"
                        "  const [items, setItems] = useState<Item[]>([{ id: 1, score: 1 }]);\n"
                        "  return (\n"
                        "    <div>\n"
                        "      <span>{val}:{items[0].score}</span>\n"
                        "      <button onClick={() => setVal(v => v / 2)}>Halve</button>\n"
                        "      <button onClick={() => setVal(v => v + 0.5)}>AddHalf</button>\n"
                        "      <button onClick={() => setItems(p => p.map((m, i) => i === 0 ? { ...m, score: m.score / 2 } : m))}>HalveScore</button>\n"
                        "    </div>\n"
                        "  );\n"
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
                "function App(){"
                "const[val,setVal]=R.useState(1);"
                "const[items,setItems]=R.useState([{id:1,score:1}]);"
                "return je.jsxs('div',{children:["
                "je.jsx('span',{children:val+':'+items[0].score}),"
                "je.jsx('button',{onClick:()=>setVal(v=>v/2),children:'Halve'}),"
                "je.jsx('button',{onClick:()=>setVal(v=>v+0.5),children:'AddHalf'}),"
                "je.jsx('button',{onClick:()=>setItems(p=>p.map((m,i)=>i===0?{...m,score:m.score/2}:m)),children:'HalveScore'}),"
                "]});}"
                "D.createRoot(document.getElementById('root')).render(je.jsx(App,{}));"
            )
            _write_files(
                d_dist,
                {
                    "index.html": '<html><body><div id="root"></div><script type="module" src="/assets/app.js"></script></body></html>',
                    "assets/app.js": bundle_js,
                },
            )
            res_src = compile_file(d_src / "index.html", enable_react=True, output_dir=d_src)
            res_dist = compile_file(d_dist / "index.html", enable_react=True, output_dir=d_dist)
            self.assertEqual([d.message for d in res_src.diagnostics if d.level == "warning"], [], res_src.diagnostics)
            self.assertEqual([d.message for d in res_dist.diagnostics if d.level == "warning"], [], res_dist.diagnostics)
            self.assertIn("in-out property <float> val: 1;", res_src.code)
            self.assertIn("in-out property <float> val: 1;", res_dist.code)
            self.assertIn("score: float,", res_src.code)
            self.assertIn("score: float,", res_dist.code)

    def test_react_float_promotion_forks_shared_schema_and_tracks_local_floats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            _write_files(
                d,
                {
                    "index.html": '<html><body><div id="root"></div><script type="module" src="/src/main.tsx"></script></body></html>',
                    "src/main.tsx": "import { createRoot } from 'react-dom/client'; import App from './App'; createRoot(document.getElementById('root')!).render(<App />);",
                    "src/App.tsx": (
                        "import { useState } from 'react';\n"
                        "export default function App() {\n"
                        "  const [a, setA] = useState([{ id: 1, val: 1 }]);\n"
                        "  const [b] = useState([{ id: 1, val: 1 }]);\n"
                        "  const [x, setX] = useState(1);\n"
                        "  const halveLocal = () => {\n"
                        "    const half = x / 2;\n"
                        "    setX(half);\n"
                        "  };\n"
                        "  return (\n"
                        "    <div>\n"
                        "      <span>{a[0].val}:{b[0].val}:{x}</span>\n"
                        "      <button onClick={() => setA(p => p.map((m, i) => i === 0 ? { ...m, val: m.val / 2 } : m))}>HalveA</button>\n"
                        "      <button onClick={halveLocal}>HalveX</button>\n"
                        "    </div>\n"
                        "  );\n"
                        "}\n"
                    ),
                },
            )
            res = compile_file(d / "index.html", enable_react=True, output_dir=d)
            warnings = [diag.message for diag in res.diagnostics if diag.level == "warning"]
            self.assertEqual(warnings, [], res.diagnostics)
            self.assertIn("in-out property <float> state-x: 1;", res.code)
            self.assertIn("in-out property <[Aitem]> a:", res.code)
            self.assertIn("in-out property <[A]> b:", res.code)
            self.assertIn("val: float,", res.code)
            self.assertIn("val: int,", res.code)

    def test_failed_collection_setter_suppresses_dependent_scalar_updates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            _write_files(
                d,
                {
                    "index.html": '<html><body><div id="root"></div><script type="module" src="/src/main.tsx"></script></body></html>',
                    "src/main.tsx": "import { createRoot } from 'react-dom/client'; import App from './App'; createRoot(document.getElementById('root')!).render(<App />);",
                    "src/App.tsx": (
                        "import { useState } from 'react';\n"
                        "export default function App() {\n"
                        "  const [tasks, setTasks] = useState<string[]>(['a']);\n"
                        "  const [lastLen, setLastLen] = useState(0);\n"
                        "  const [count, setCount] = useState(0);\n"
                        "  const broken = () => {\n"
                        "    setTasks(p => [...p, 'b']);\n"
                        "    setLastLen(tasks.length);\n"
                        "    setCount(c => c + 1);\n"
                        "    setTasks(p => p.filter(t => t.length > 0));\n"
                        "  };\n"
                        "  return <div><button onClick={broken}>Broken</button><span>{tasks.length}:{lastLen}:{count}</span></div>;\n"
                        "}\n"
                    ),
                },
            )
            res = compile_file(d / "index.html", enable_react=True, output_dir=d)
            warnings = [diag.message for diag in res.diagnostics if diag.level == "warning"]
            self.assertTrue(any(".filter()" in w for w in warnings), warnings)
            self.assertNotIn("root.tasks.push(", res.code)
            self.assertNotIn("root.last-len =", res.code)
            self.assertNotIn("root.count =", res.code)


if __name__ == "__main__":
    unittest.main()
