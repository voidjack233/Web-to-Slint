"""Regression tests for native application initialization and JSX integration."""

from pathlib import Path
import tempfile
import unittest

from web_to_slint import compile_bundle
from web_to_slint.target_allocation import TargetError


class TestAppIntegration(unittest.TestCase):
    def compile_body(self, body):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app = root / "App.tsx"
            app.write_text("""
import {useReducer} from "react";
function reducer(state: string, raw: string): string {
""" + body + """
}
export default function App() {
  const [state, dispatch] = useReducer(reducer, "");
  return <button onClick={() => dispatch("input")}>{state}</button>;
}
""", encoding="utf-8")
            return compile_bundle(app, output_dir=root / "generated")

    def test_late_guard_does_not_type_an_earlier_read(self):
        with self.assertRaises(TargetError):
            self.compile_body("""
const row = JSON.parse(raw);
const name = row.name.trim();
if (typeof row.name !== "string") return state;
return name;
""")

    def test_prototype_lookup_and_regex_outside_subset_are_diagnosed(self):
        with self.assertRaisesRegex(TargetError, "prototype member"):
            self.compile_body("""
const row = JSON.parse(raw);
return typeof row.constructor;
""")
        with self.assertRaisesRegex(TargetError, "outside the supported native test/replace subset"):
            self.compile_body('return /^a.*z$/i.test(raw) ? "match" : state;')

    def test_guarded_value_requires_projection_before_serialization(self):
        with self.assertRaisesRegex(TargetError, "JSON serialization or typed decoding"):
            self.compile_body("""
const row = JSON.parse(raw);
if (typeof row.name !== "string") return state;
return JSON.stringify(row);
""")

    def test_aliased_local_collections_reject_writes(self):
        for body, label in (
            ('const data = new Map([["a", 1]]); const alias = data; data.set("b", 2); return String(alias.size);', "Map"),
            ('const data = new Set(["a"]); const alias = data; data.add("b"); return String(alias.size);', "Set"),
            ('const data = [1]; const alias = data; data.splice(0, 0, 2); return String(alias.length);', "List"),
        ):
            with self.subTest(label=label), self.assertRaisesRegex(TargetError, f"non-escaping local {label}"):
                self.compile_body(body)

    def test_record_field_mutation_rejects_shared_rows(self):
        with self.assertRaisesRegex(TargetError, "requires a fresh, non-aliased row"):
            self.compile_body("""
const row = { count: 1 };
const records: Record<string, { count: number }> = {};
records[raw] = row;
records[raw].count += 1;
return String(row.count);
""")

    def test_locale_collation_does_not_use_ambient_defaults(self):
        for source in ('raw.localeCompare("x")', 'raw.localeCompare("x", "sv")'):
            with self.subTest(source=source), self.assertRaisesRegex(TargetError, "localeCompare"):
                self.compile_body(f'return String({source});')

    def test_nullable_jsx_logical_rendering(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app = root / "App.tsx"
            app.write_text("""
import {useReducer, useState} from "react";
export default function App() {
  const [value, setValue] = useState<number | null>(null);
  const [count, add] = useReducer((n: number, action: number) => n + action, 0);
  return <main>
    <button onClick={() => setValue(0)}>Zero</button>
    <button onClick={() => setValue(2)}>Two</button>
    <button onClick={() => add(1)}>{count}</button>
    {value && <span>Present</span>}
    {value || <span>Fallback</span>}
  </main>;
}
""", encoding="utf-8")
            slint = compile_bundle(app, output_dir=root / "generated").files["ui.slint"]
        self.assertIn('text: "0"', slint)
        self.assertIn('text: "Present"', slint)
        self.assertIn('text: "Fallback"', slint)
