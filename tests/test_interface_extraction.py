from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from web_to_slint import compile_file
from web_to_slint.javascript.module_graph import classify_import_binding
from web_to_slint.javascript.module_scope import ModuleScope
from web_to_slint.javascript.script_ast import JSIdent, JSReturnStmt, JSFuncDecl, SourceSpan
from web_to_slint.react.boundary_model import format_slint_interface_summary

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "interface"
NEG_DIR = FIXTURE_DIR / "negative"
VITE_JS = Path("/mnt/NEXUS/Rust/web-slint/example/cadence/node_modules/vite/bin/vite.js")


class TestImportClassification(unittest.TestCase):
    def test_classify_pure_opaque_missing(self) -> None:
        span = SourceSpan("a.ts", 1, 1)
        pure_fn = JSFuncDecl("add", ["a", "b"], [JSReturnStmt(JSIdent("a", span), span)], span)
        modules = {
            "app.tsx": ModuleScope(
                imports={
                    "add": ("lib.ts", "add"),
                    "save": ("api.ts", "save"),
                    "ghost": ("lib.ts", "missing"),
                },
                external_imports={"ext": "some-pkg"},
            ),
            "lib.ts": ModuleScope(
                functions={"add": pure_fn},
                exports={"add": ("lib.ts", "add")},
            ),
            "api.ts": ModuleScope(
                opaque_exports={"save"},
            ),
        }
        self.assertEqual(classify_import_binding(modules, "app.tsx", "add"), "pure")
        self.assertEqual(classify_import_binding(modules, "app.tsx", "save"), "opaque")
        self.assertEqual(classify_import_binding(modules, "app.tsx", "ext"), "opaque")
        self.assertEqual(classify_import_binding(modules, "app.tsx", "ghost"), "missing")
        self.assertEqual(classify_import_binding(modules, "app.tsx", "absent"), "missing")


class TestInterfaceExtraction(unittest.TestCase):
    def test_tsx_extraction_properties_callbacks_and_summary(self) -> None:
        res = compile_file(FIXTURE_DIR / "index.html", enable_react=True, extract_interface=True)
        code = res.code
        self.assertIn("export struct Task {", code)
        self.assertIn("in property <string> prop-title:", code)
        self.assertIn("in property <[Task]> tasks:", code)
        self.assertIn("in property <bool> connected-on-close;", code)
        self.assertIn("callback on-close;", code)
        self.assertIn("callback save-task(string);", code)
        self.assertIn("callback delete-task(float);", code)
        # Valid mixed handler (UI update before final external action) preserves snapshot ordering.
        self.assertIn("root.save-task(root.draft);\n                    root.draft = \"\";", code)
        # Rejected mixed handler (UI update after external action) emits no callback or mutation.
        self.assertIn("// Unsupported action: interface: effects after external action 'saveTask()' cannot preserve failure semantics", code)
        self.assertTrue(any("effects after external action 'saveTask()' cannot preserve failure semantics" in d.message for d in res.diagnostics))
        self.assertIn("if (root.connected-on-close) {\n                            root.on-close();\n                        }", code)

        summary = format_slint_interface_summary(res.slint_doc, res.ir)
        self.assertIn("in property <string> prop-title", summary)
        self.assertIn("in property <[Task]> tasks", summary)
        self.assertIn("in property <bool> connected-on-close", summary)
        self.assertIn("callback on-close", summary)
        self.assertIn("callback save-task(string)", summary)
        self.assertIn("callback delete-task(float)", summary)
        self.assertNotIn("draft", summary)

        # CLI produces only the target .slint file and prints summary to stdout.
        with tempfile.TemporaryDirectory() as td:
            out_path = Path(td) / "app.slint"
            proc = subprocess.run(
                [
                    "python3",
                    "-m",
                    "web_to_slint.cli",
                    str(FIXTURE_DIR / "index.html"),
                    str(out_path),
                    "--enable-react",
                    "--extract-interface",
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual([p.name for p in Path(td).iterdir()], ["app.slint"])
            self.assertIn("Extracted interface:", proc.stdout)
            self.assertIn("in property <string> prop-title", proc.stdout)

    def test_flag_off_matches_default(self) -> None:
        default_res = compile_file(FIXTURE_DIR / "index.html", enable_react=True)
        off_res = compile_file(FIXTURE_DIR / "index.html", enable_react=True, extract_interface=False)
        self.assertEqual(default_res.code, off_res.code)
        self.assertIsNone(default_res.ir.interface_summary)
        self.assertIsNone(off_res.ir.interface_summary)
        self.assertNotIn("callback save-task", default_res.code)

    def test_negative_untyped_prop(self) -> None:
        res = compile_file(NEG_DIR / "untyped_prop" / "App.tsx", enable_react=True, extract_interface=True)
        self.assertNotIn("payload", [p.name for p in res.slint_doc.property_decls])
        self.assertTrue(any("interface: unresolved type for input 'payload'" in d.message for d in res.diagnostics))

    def test_negative_async_result_handler(self) -> None:
        res = compile_file(NEG_DIR / "async_result" / "App.tsx", enable_react=True, extract_interface=True)
        self.assertEqual(res.slint_doc.callbacks, [])
        self.assertTrue(any("asynchronous/result-dependent handler unsupported" in d.message for d in res.diagnostics))

    def test_negative_sync_result_handler(self) -> None:
        res = compile_file(NEG_DIR / "sync_result" / "App.tsx", enable_react=True, extract_interface=True)
        self.assertEqual(res.slint_doc.callbacks, [])
        self.assertTrue(any("asynchronous/result-dependent handler unsupported for 'readDraft()'" in d.message for d in res.diagnostics))

    def test_negative_browser_api_stays_unsupported(self) -> None:
        res = compile_file(NEG_DIR / "browser_api" / "App.tsx", enable_react=True, extract_interface=True)
        self.assertEqual(res.slint_doc.callbacks, [])
        self.assertTrue(any("unsupported React handler call 'alert()'" in d.message for d in res.diagnostics))

    def test_negative_missing_import_stays_unsupported(self) -> None:
        res = compile_file(NEG_DIR / "missing_import" / "App.tsx", enable_react=True, extract_interface=True)
        self.assertEqual(res.slint_doc.callbacks, [])
        self.assertTrue(any("local module not found" in d.message for d in res.diagnostics))

    def test_negative_name_collision_diagnosed(self) -> None:
        res = compile_file(NEG_DIR / "name_collision" / "App.tsx", enable_react=True, extract_interface=True)
        self.assertEqual(res.slint_doc.callbacks, [])
        self.assertTrue(any("interface: name collision for 'title'" in d.message for d in res.diagnostics))

    def test_determinism(self) -> None:
        r1 = compile_file(FIXTURE_DIR / "index.html", enable_react=True, extract_interface=True)
        r2 = compile_file(FIXTURE_DIR / "index.html", enable_react=True, extract_interface=True)
        self.assertEqual(r1.code, r2.code)
        self.assertEqual(
            format_slint_interface_summary(r1.slint_doc, r1.ir),
            format_slint_interface_summary(r2.slint_doc, r2.ir),
        )

    def test_negative_two_actions_rejected(self) -> None:
        res = compile_file(NEG_DIR / "two_actions" / "App.tsx", enable_react=True, extract_interface=True)
        self.assertEqual(res.slint_doc.callbacks, [])
        self.assertTrue(any("effects after external action 'saveTask()' cannot preserve failure semantics" in d.message for d in res.diagnostics))

    def test_negative_after_if_rejected(self) -> None:
        res = compile_file(NEG_DIR / "after_if" / "App.tsx", enable_react=True, extract_interface=True)
        self.assertEqual(res.slint_doc.callbacks, [])
        self.assertTrue(any("effects after external action 'saveTask()' cannot preserve failure semantics" in d.message for d in res.diagnostics))

    def test_negative_helper_rejected(self) -> None:
        res = compile_file(NEG_DIR / "helper_rejected" / "App.tsx", enable_react=True, extract_interface=True)
        self.assertEqual(res.slint_doc.callbacks, [])
        self.assertNotIn("root.draft = \"\"", res.code)
        self.assertTrue(any("effects after external action 'saveTask()' cannot preserve failure semantics" in d.message for d in res.diagnostics))

    def test_negative_ui_helper_not_extracted(self) -> None:
        res = compile_file(NEG_DIR / "ui_helper" / "App.tsx", enable_react=True, extract_interface=True)
        self.assertEqual(res.slint_doc.callbacks, [])
        self.assertTrue(any("uses browser UI APIs; not extracted" in d.message for d in res.diagnostics))

    def test_negative_package_import_not_extracted(self) -> None:
        res = compile_file(NEG_DIR / "package_import" / "App.tsx", enable_react=True, extract_interface=True)
        self.assertEqual(res.slint_doc.callbacks, [])
        self.assertTrue(any("package import 'track' has no source evidence; not extracted" in d.message for d in res.diagnostics))

    def test_negative_null_arg_rejected(self) -> None:
        res = compile_file(NEG_DIR / "null_arg" / "App.tsx", enable_react=True, extract_interface=True)
        self.assertEqual(res.slint_doc.callbacks, [])
        self.assertTrue(any("unresolved type for external action 'saveTask'" in d.message for d in res.diagnostics))

    def test_negative_local_collision_diagnosed(self) -> None:
        res = compile_file(NEG_DIR / "local_collision" / "App.tsx", enable_react=True, extract_interface=True)
        self.assertEqual(res.slint_doc.callbacks, [])
        self.assertTrue(any("interface: name collision for 'save-task'" in d.message for d in res.diagnostics))

    def test_negative_reserved_callback_name_diagnosed(self) -> None:
        res = compile_file(NEG_DIR / "reserved_callback" / "App.tsx", enable_react=True, extract_interface=True)
        self.assertEqual(res.slint_doc.callbacks, [])
        self.assertTrue(any("conflicts with Slint reserved name" in d.message for d in res.diagnostics))

    def test_slint_viewer_check(self) -> None:
        viewer = shutil.which("slint-viewer")
        if viewer is None:
            self.skipTest("slint-viewer not installed")
        res = compile_file(FIXTURE_DIR / "index.html", enable_react=True, extract_interface=True)
        with tempfile.TemporaryDirectory() as td:
            slint_file = Path(td) / "app.slint"
            slint_file.write_text(res.code, encoding="utf-8")
            proc = subprocess.run([viewer, "--check", str(slint_file)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_vite_bundle_root_interface(self) -> None:
        if not VITE_JS.is_file():
            self.skipTest("vite toolchain unavailable")
        nm = VITE_JS.parent.parent.parent
        with tempfile.TemporaryDirectory() as td:
            work = Path(td) / "app"
            shutil.copytree(FIXTURE_DIR, work, ignore=shutil.ignore_patterns("host", "negative"))
            (work / "node_modules").symlink_to(nm)
            (work / "vite.config.mjs").write_text(
                "import { defineConfig } from 'vite';\n"
                "import react from '@vitejs/plugin-react';\n"
                "export default defineConfig({ plugins: [react()], build: { outDir: 'dist', emptyOutDir: true } });\n",
                encoding="utf-8",
            )
            build = subprocess.run(["node", str(VITE_JS), "build"], cwd=work, capture_output=True, text=True)
            self.assertEqual(build.returncode, 0, build.stderr)
            res = compile_file(work / "dist" / "index.html", enable_react=True, extract_interface=True)
            in_names = {p.name for p in res.slint_doc.property_decls if p.visibility == "in"}
            self.assertTrue({"prop-title", "tasks", "connected-on-close"}.issubset(in_names))
            self.assertIn("callback on-close;", res.slint_doc.callbacks)

    @unittest.skipUnless(os.environ.get("W2S_NATIVE") == "1", "set W2S_NATIVE=1 to run native Slint host test")
    def test_native_host_runtime(self) -> None:
        res = compile_file(FIXTURE_DIR / "index.html", enable_react=True, extract_interface=True)
        with tempfile.TemporaryDirectory() as td:
            slint_file = Path(td) / "app.slint"
            slint_file.write_text(res.code, encoding="utf-8")
            env = dict(os.environ)
            env["W2S_INTERFACE_SLINT"] = str(slint_file)
            env.setdefault("CARGO_TARGET_DIR", str(Path.home() / ".cache" / "w2s-cargo-target"))
            proc = subprocess.run(
                [
                    "cargo",
                    "test",
                    "--manifest-path",
                    str(FIXTURE_DIR / "host" / "Cargo.toml"),
                    "--offline",
                ],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)


if __name__ == "__main__":
    unittest.main()
