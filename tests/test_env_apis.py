"""Regression and dependency-gating tests for native Date, Random/Radix, JSON, Storage, and Hosted Effects."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from web_to_slint import compile_bundle
from web_to_slint.capabilities import Capability
from web_to_slint.target_allocation import TargetError


def _cargo_check_bundle(bundle_dir: Path, deps_toml: str) -> None:
    """Compile a generated bundle inside an isolated Cargo crate with ONLY the listed dependencies."""
    crate = bundle_dir.parent / (bundle_dir.name + "_crate")
    crate.mkdir()
    (crate / "Cargo.toml").write_text(
        f"""[package]
name = "w2s-dep-gate-check"
version = "0.0.0"
edition = "2024"

[dependencies]
slint = {{ version = "=1.19.1", default-features = false, features = ["compat-1-2", "std"] }}
{deps_toml}

[build-dependencies]
slint-build = "=1.19.1"
""",
        encoding="utf-8",
    )
    (crate / "build.rs").write_text(
        f"""use std::{{env, path::PathBuf}};
fn main() {{
    let out = PathBuf::from(env::var_os("OUT_DIR").unwrap());
    slint_build::compile_with_output_path(
        {json.dumps(str(bundle_dir / "ui.slint"))},
        out.join("ui.rs"),
        slint_build::CompilerConfiguration::new(),
    ).unwrap();
}}
""",
        encoding="utf-8",
    )
    src = crate / "src"
    src.mkdir()
    (src / "lib.rs").write_text(
        f"""pub mod ui {{
    include!(concat!(env!("OUT_DIR"), "/ui.rs"));
}}
#[path = {json.dumps(str(bundle_dir / "rust" / "mod.rs"))}]
pub mod generated;
""",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "CARGO_TARGET_DIR": os.environ.get("CARGO_TARGET_DIR", str(Path.home() / ".cache" / "w2s-cargo-target")),
    }
    proc = subprocess.run(
        ["cargo", "check", "--offline"],
        cwd=crate,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode != 0:
        raise AssertionError(f"cargo check failed for {bundle_dir.name}:\n{proc.stderr}")


class TestNativeEnvironmentAPIs(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.path = Path(work.name)

    def _write_app(self, name: str, code: str) -> Path:
        p = self.path / f"{name}.tsx"
        p.write_text(code, encoding="utf-8")
        return p

    # ------------------------------------------------------------------
    # 1. Dependency gating (manifest + real isolated Cargo compilation)
    # ------------------------------------------------------------------

    def test_dependency_gating_pure_utc_json_jiff_and_timer_only_crates(self):
        # A. Pure reducer: zero extra deps, no rust/env.rs
        pure_src = self._write_app("PureApp", """
import { useReducer } from "react";
function r(s: number, a: string): number { return a === "inc" ? s + 1 : s; }
export default function App() {
  const [n, d] = useReducer(r, 0);
  return <button onClick={() => d("inc")}>{n}</button>;
}
""")
        pure_out = self.path / "pure_out"
        pure_res = compile_bundle(pure_src, output_dir=pure_out)
        pure_res.write()
        pure_manifest = json.loads((pure_out / "manifest.json").read_text(encoding="utf-8"))
        self.assertNotIn("rust_dependencies", pure_manifest)
        self.assertNotIn("environment", pure_manifest)
        self.assertNotIn("serde", pure_res.files["rust/logic.rs"])
        self.assertNotIn("jiff", pure_res.files["rust/logic.rs"])
        _cargo_check_bundle(pure_out, "")

        # B. UTC Date + Math.random + radix: zero extra crates (no jiff, no serde!)
        utc_src = self._write_app("UtcApp", """
import { useReducer } from "react";
function makeToken(): string {
  const iso = new Date(Date.UTC(2024, 1, 29)).toISOString();
  const rnd = Math.random().toString(36).slice(2, 8);
  return `${iso}_${Date.now().toString(36)}_${rnd}`;
}
function r(s: string, a: string): string { return a === "go" ? makeToken() : s; }
export default function App() {
  const [tok, d] = useReducer(r, "");
  return <button onClick={() => d("go")}>{tok}</button>;
}
""")
        utc_out = self.path / "utc_out"
        utc_res = compile_bundle(utc_src, output_dir=utc_out)
        utc_res.write()
        self.assertEqual(utc_res.plan.capabilities.rust_dependencies, ())
        self.assertNotIn("jiff", utc_res.files["rust/logic.rs"])
        self.assertNotIn("jiff", utc_res.files["rust/env.rs"])
        self.assertNotIn("serde", utc_res.files["rust/logic.rs"])
        _cargo_check_bundle(utc_out, "")

        # C. JSON-only app: serde + serde_json ONLY (NO jiff, NO env.rs!)
        json_src = self._write_app("JsonOnlyApp", """
import { useReducer } from "react";
interface Box { label: string; opt?: string; nullable: string | null; }
function load(raw: string): Box {
  try { return JSON.parse(raw) as Box; } catch { return { label: "fb", opt: undefined, nullable: null }; }
}
function r(s: string, a: string): string {
  return a === "go" ? JSON.stringify(load('{"label":"ok","nullable":null}')) : s;
}
export default function App() {
  const [out, d] = useReducer(r, "");
  return <button onClick={() => d("go")}>{out}</button>;
}
""")
        json_out = self.path / "json_only_out"
        json_res = compile_bundle(json_src, output_dir=json_out)
        json_res.write()
        self.assertEqual(json_res.plan.capabilities.rust_dependencies, ("serde", "serde_json"))
        self.assertFalse(json_res.plan.capabilities.uses_environment)
        self.assertNotIn("rust/env.rs", json_res.files)
        self.assertNotIn("jiff", json_res.files["rust/logic.rs"])
        _cargo_check_bundle(json_out, 'serde = { version = "1", features = ["derive"] }\nserde_json = "1"')

        # D. Local-Date-only app: jiff ONLY (NO serde/serde_json!)
        jiff_src = self._write_app("JiffOnlyApp", """
import { useReducer } from "react";
function r(s: string, a: string): string {
  if (a !== "go") return s;
  const d = new Date(2024, 2, 10, 2, 30);
  return `${d.getFullYear()}-${d.getHours()}-${d.getTimezoneOffset()}`;
}
export default function App() {
  const [out, d] = useReducer(r, "");
  return <button onClick={() => d("go")}>{out}</button>;
}
""")
        jiff_out = self.path / "jiff_only_out"
        jiff_res = compile_bundle(jiff_src, output_dir=jiff_out)
        jiff_res.write()
        self.assertEqual(jiff_res.plan.capabilities.rust_dependencies, ("jiff",))
        self.assertNotIn("serde", jiff_res.files["rust/logic.rs"])
        _cargo_check_bundle(jiff_out, 'jiff = "1"')

        # E. Timer-only hosted useEffect app: zero extra deps, no rust/env.rs!
        timer_src = self._write_app("TimerOnlyApp", """
import { useEffect, useReducer } from "react";
function r(s: number, a: string): number { return a === "set" ? 1 : a === "clear" ? 0 : s; }
export default function App() {
  const [flag, dispatch] = useReducer(r, 0);
  useEffect(() => {
    if (flag === 0) return;
    const id = window.setTimeout(() => { dispatch("clear"); }, 200);
    return () => window.clearTimeout(id);
  }, [flag]);
  return <button onClick={() => dispatch("set")}>{flag}</button>;
}
""")
        timer_out = self.path / "timer_only_out"
        timer_res = compile_bundle(timer_src, output_dir=timer_out)
        timer_res.write()
        self.assertEqual(timer_res.plan.capabilities.rust_dependencies, ())
        self.assertEqual(timer_res.plan.capabilities.required, frozenset({Capability.TIMER}))
        self.assertFalse(timer_res.plan.capabilities.uses_environment)
        self.assertNotIn("rust/env.rs", timer_res.files)
        _cargo_check_bundle(timer_out, "")

    # ------------------------------------------------------------------
    # 2. Date safeguards
    # ------------------------------------------------------------------

    def test_date_rejects_aliased_mutation_shared_param_intl_and_slint_boundary(self):
        aliased = self._write_app("AliasedDate", """
import { useReducer } from "react";
function bad(): string {
  const a = new Date(Date.UTC(2024, 0, 1));
  const b = a;
  a.setUTCDate(5);
  return b.toISOString();
}
function r(s: string, a: string): string { return a === "go" ? bad() : s; }
export default function App() {
  const [v, d] = useReducer(r, "");
  return <button onClick={() => d("go")}>{v}</button>;
}
""")
        with self.assertRaisesRegex(TargetError, "mutating an aliased or shared Date reference is unsupported"):
            compile_bundle(aliased, output_dir=self.path / "aliased_out")

        # Reassigned Date alias mutation (`let b = new Date(0); b = a; b.setUTCDate(5);`) must be rejected.
        reassigned_alias = self._write_app("DateReassignedAlias", """
import { useReducer } from "react";
function mutate(flag: boolean): number {
  const a = new Date(0);
  let b = new Date(1000);
  if (flag) {
    b = a;
  }
  b.setUTCDate(5);
  return a.getUTCDate();
}
function r(s: number, a: string): number { return a === "go" ? mutate(true) : s; }
export default function App() {
  const [n, d] = useReducer(r, 0);
  return <button onClick={() => d("go")}>{n}</button>;
}
""")
        with self.assertRaisesRegex(TargetError, "aliased or shared Date"):
            compile_bundle(reassigned_alias, output_dir=self.path / "date_reassigned_alias_out")

        # Conditional Date alias (`const b = cond ? a : new Date(0); b.setUTCDate(5);`) must be rejected.
        ternary_alias = self._write_app("DateTernaryAlias", """
import { useReducer } from "react";
function mutate(flag: boolean): number {
  const a = new Date(0);
  const b = flag ? a : new Date(1000);
  b.setUTCDate(5);
  return a.getUTCDate();
}
function r(s: number, a: string): number { return a === "go" ? mutate(true) : s; }
export default function App() {
  const [n, d] = useReducer(r, 0);
  return <button onClick={() => d("go")}>{n}</button>;
}
""")
        with self.assertRaisesRegex(TargetError, "aliased or shared Date"):
            compile_bundle(ternary_alias, output_dir=self.path / "date_ternary_alias_out")

        param_mut = self._write_app("ParamDateMut", """
import { useReducer } from "react";
function mutateParam(d: Date): string {
  d.setUTCDate(5);
  return d.toISOString();
}
function r(s: string, a: string): string { return a === "go" ? mutateParam(new Date(0)) : s; }
export default function App() {
  const [v, d] = useReducer(r, "");
  return <button onClick={() => d("go")}>{v}</button>;
}
""")
        with self.assertRaisesRegex(TargetError, "mutating an aliased or shared Date reference is unsupported"):
            compile_bundle(param_mut, output_dir=self.path / "param_mut_out")

        intl = self._write_app("IntlDate", """
import { useReducer } from "react";
function r(s: string, a: string): string { return a === "go" ? new Date(0).toLocaleDateString("en-US") : s; }
export default function App() {
  const [v, d] = useReducer(r, "");
  return <button onClick={() => d("go")}>{v}</button>;
}
""")
        with self.assertRaisesRegex(TargetError, "Intl locale data"):
            compile_bundle(intl, output_dir=self.path / "intl_out")

        memo_clock = self._write_app("MemoClock", """
import { useMemo, useReducer } from "react";
function r(s: number, a: string): number { return a === "inc" ? s + 1 : s; }
export default function App() {
  const [n, d] = useReducer(r, 0);
  const stamp = useMemo(() => String(Date.now() + n), [n]);
  return <button onClick={() => d("inc")}>{stamp}</button>;
}
""")
        with self.assertRaisesRegex(TargetError, "'clock'.*authored React dependency semantics"):
            compile_bundle(memo_clock, output_dir=self.path / "memo_clock_out")

        # Direct Date exposure to Slint must be rejected at compile time.
        date_boundary = self._write_app("DateBoundary", """
import { useState } from "react";
export default function App() {
  const [d] = useState(() => new Date(0));
  return <p>{d}</p>;
}
""")
        with self.assertRaises(TargetError):
            compile_bundle(date_boundary, output_dir=self.path / "date_boundary_out")

        # Pure UTC Date inside useMemo IS allowed (no ambient clock or local TZ!).
        pure_utc_memo = self._write_app("PureUtcMemo", """
import { useMemo, useReducer } from "react";
function r(s: number, a: string): number { return a === "inc" ? s + 1 : s; }
export default function App() {
  const [day, d] = useReducer(r, 1);
  const iso = useMemo(() => new Date(Date.UTC(2024, 0, day)).toISOString(), [day]);
  return <button onClick={() => d("inc")}>{iso}</button>;
}
""")
        utc_memo_res = compile_bundle(pure_utc_memo, output_dir=self.path / "pure_utc_memo_out")
        self.assertEqual(utc_memo_res.plan.capabilities.required, frozenset())
        self.assertEqual(utc_memo_res.plan.capabilities.rust_dependencies, ())

    # ------------------------------------------------------------------
    # 3. JSON & try/catch safeguards
    # ------------------------------------------------------------------

    def test_json_and_try_catch_diagnostics(self):
        untyped_parse = self._write_app("UntypedJson", """
import { useReducer } from "react";
function load(raw: string) {
  return JSON.parse(raw);
}
function r(s: string, a: string): string { return a === "go" ? String(load("{}")) : s; }
export default function App() {
  const [v, d] = useReducer(r, "");
  return <button onClick={() => d("go")}>{v}</button>;
}
""")
        with self.assertRaisesRegex(TargetError, r"JSON\.parse\(\) requires a statically known target type"):
            compile_bundle(untyped_parse, output_dir=self.path / "untyped_json_out")

        replacer = self._write_app("JsonReplacer", """
import { useReducer } from "react";
function r(s: string, a: string): string { return a === "go" ? JSON.stringify({ a: 1 }, null, 2) : s; }
export default function App() {
  const [v, d] = useReducer(r, "");
  return <button onClick={() => d("go")}>{v}</button>;
}
""")
        with self.assertRaisesRegex(TargetError, "replacer and space arguments are unsupported"):
            compile_bundle(replacer, output_dir=self.path / "replacer_out")

        try_finally = self._write_app("TryFinally", """
import { useReducer } from "react";
function f(): string {
  try { return "a"; } catch { return "b"; } finally { }
}
function r(s: string, a: string): string { return a === "go" ? f() : s; }
export default function App() {
  const [v, d] = useReducer(r, "");
  return <button onClick={() => d("go")}>{v}</button>;
}
""")
        with self.assertRaisesRegex(TargetError, "try/finally is unsupported"):
            compile_bundle(try_finally, output_dir=self.path / "try_finally_out")

        catch_use = self._write_app("CatchInspect", """
import { useReducer } from "react";
function f(): string {
  try { return new Date(NaN).toISOString(); } catch (err) { return String(err); }
}
function r(s: string, a: string): string { return a === "go" ? f() : s; }
export default function App() {
  const [v, d] = useReducer(r, "");
  return <button onClick={() => d("go")}>{v}</button>;
}
""")
        with self.assertRaisesRegex(TargetError, "inspecting caught exception"):
            compile_bundle(catch_use, output_dir=self.path / "catch_use_out")

        # Top-level JSON.stringify of a potentially undefined value must be rejected.
        top_maybe_undef = self._write_app("JsonTopMaybeUndef", """
import { useReducer } from "react";
function encode(v: string | undefined): string {
  return JSON.stringify(v);
}
function r(s: string, a: string): string { return a === "go" ? encode(undefined) : s; }
export default function App() {
  const [v, d] = useReducer(r, "");
  return <button onClick={() => d("go")}>{v}</button>;
}
""")
        with self.assertRaisesRegex(TargetError, "potentially undefined value"):
            compile_bundle(top_maybe_undef, output_dir=self.path / "top_maybe_undef_out")

    # ------------------------------------------------------------------
    # 4. Persistent storage & hosted useEffect / timer safeguards
    # ------------------------------------------------------------------

    def test_storage_and_hosted_effect_diagnostics(self):
        write_in_txn = self._write_app("WriteInTxn", """
import { useReducer } from "react";
function r(s: number, a: string): number {
  if (a === "save") {
    localStorage.setItem("k", "v");
    return s + 1;
  }
  return s;
}
export default function App() {
  const [n, d] = useReducer(r, 0);
  return <button onClick={() => d("save")}>{n}</button>;
}
""")
        with self.assertRaisesRegex(TargetError, r"localStorage\.setItem\(\) is a post-commit persistence side effect"):
            compile_bundle(write_in_txn, output_dir=self.path / "write_in_txn_out")

        missing_deps = self._write_app("EffectNoDeps", """
import { useEffect, useReducer } from "react";
function r(s: number, a: string): number { return a === "inc" ? s + 1 : s; }
export default function App() {
  const [n, d] = useReducer(r, 0);
  useEffect(() => { localStorage.setItem("k", String(n)); });
  return <button onClick={() => d("inc")}>{n}</button>;
}
""")
        with self.assertRaisesRegex(TargetError, "requires an explicit inline dependency array"):
            compile_bundle(missing_deps, output_dir=self.path / "missing_deps_out")

        interval_eff = self._write_app("EffectInterval", """
import { useEffect, useReducer } from "react";
function r(s: number, a: string): number { return a === "inc" ? s + 1 : s; }
export default function App() {
  const [n, d] = useReducer(r, 0);
  useEffect(() => {
    const id = window.setInterval(() => d("inc"), 100);
    return () => window.clearInterval(id);
  }, []);
  return <button onClick={() => d("inc")}>{n}</button>;
}
""")
        with self.assertRaisesRegex(TargetError, r"unsupported (browser|asynchronous) API.*setInterval"):
            compile_bundle(interval_eff, output_dir=self.path / "interval_eff_out")

        bare_interval = self._write_app("BareInterval", """
import { useEffect, useReducer } from "react";
function r(s: number, a: string): number { return a === "inc" ? s + 1 : s; }
export default function App() {
  const [n, d] = useReducer(r, 0);
  useEffect(() => {
    const id = setInterval(() => d("inc"), 100);
    return () => clearInterval(id);
  }, []);
  return <button onClick={() => d("inc")}>{n}</button>;
}
""")
        with self.assertRaisesRegex(TargetError, "unsupported asynchronous API 'setInterval'"):
            compile_bundle(bare_interval, output_dir=self.path / "bare_interval_out")

        keydown_eff = self._write_app("EffectKeydown", """
import { useEffect, useReducer } from "react";
function r(s: number, a: string): number { return a === "inc" ? s + 1 : s; }
export default function App() {
  const [n, d] = useReducer(r, 0);
  useEffect(() => {
    window.addEventListener("keydown", () => d("inc"));
  }, []);
  return <button onClick={() => d("inc")}>{n}</button>;
}
""")
        with self.assertRaisesRegex(TargetError, r"unsupported browser API window\.addEventListener"):
            compile_bundle(keydown_eff, output_dir=self.path / "keydown_eff_out")

        memo_rand = self._write_app("MemoRand", """
import { useMemo, useReducer } from "react";
function r(s: number, a: string): number { return a === "inc" ? s + 1 : s; }
export default function App() {
  const [n, d] = useReducer(r, 0);
  const v = useMemo(() => Math.random() + n, [n]);
  return <button onClick={() => d("inc")}>{v}</button>;
}
""")
        with self.assertRaisesRegex(TargetError, "'random'.*authored React dependency semantics"):
            compile_bundle(memo_rand, output_dir=self.path / "memo_rand_out")

        # Hosted useEffect must reject object/array dependencies (JS reference identity != structural equality).
        ref_dep = self._write_app("EffectRefDep", """
import { useEffect, useReducer } from "react";
interface S { items: string[]; }
function r(s: S, a: string): S { return a === "add" ? { items: [...s.items, "x"] } : s; }
export default function App() {
  const [state, d] = useReducer(r, { items: [] });
  useEffect(() => {
    localStorage.setItem("k", JSON.stringify(state.items));
  }, [state.items]);
  return <button onClick={() => d("add")}>{state.items.length}</button>;
}
""")
        with self.assertRaisesRegex(TargetError, "reference identity"):
            compile_bundle(ref_dep, output_dir=self.path / "ref_dep_out")

        # Hosted useEffect must reject cleanup functions reading render-time state (no prior-render closure snapshot).
        cleanup_state_read = self._write_app("EffectCleanupState", """
import { useEffect, useReducer } from "react";
function r(s: number, a: string): number { return a === "inc" ? s + 1 : s; }
export default function App() {
  const [n, d] = useReducer(r, 0);
  useEffect(() => {
    return () => { localStorage.setItem("prev", String(n)); };
  }, [n]);
  return <button onClick={() => d("inc")}>{n}</button>;
}
""")
        with self.assertRaisesRegex(TargetError, "cleanup functions reading render-time state"):
            compile_bundle(cleanup_state_read, output_dir=self.path / "cleanup_state_read_out")


if __name__ == "__main__":
    unittest.main()
