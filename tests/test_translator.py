from __future__ import annotations

import ast
import io
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from web_to_slint import CompileResult, compile_file, compile_html, translate
from web_to_slint.converter import SlintConverter
from web_to_slint.emitter import emit_slint
from web_to_slint.ir import ConversionStrategy, Diagnostic, IRDocument, IRNode
from web_to_slint.parser import parse_html
from web_to_slint.registry import parse_attr_mapping, strategy_for_role

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_HTML = REPO_ROOT / "example" / "index.html"
APP_SLINT = REPO_ROOT / "app.slint"


class TestLoginExampleAndCLI(unittest.TestCase):
    def test_compile_file_matches_app_slint_byte_for_byte(self) -> None:
        expected = APP_SLINT.read_bytes()
        buf = io.StringIO()
        with redirect_stdout(buf):
            result = compile_file(EXAMPLE_HTML)
        self.assertIsInstance(result, CompileResult)
        self.assertEqual(buf.getvalue(), "")
        self.assertEqual(result.diagnostics, [])
        self.assertEqual(result.code.encode("utf-8"), expected)

    def test_cli_writes_identical_bytes_to_temp_file(self) -> None:
        expected = APP_SLINT.read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "out.slint"
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "web_to_slint.cli",
                    str(EXAMPLE_HTML),
                    str(out_path),
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn(f"Translated index.html -> {out_path}", proc.stdout)
            self.assertEqual(out_path.read_bytes(), expected)

    def test_translate_backward_compatible_and_prints_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            html_path = Path(tmp) / "sample.html"
            out_path = Path(tmp) / "sample.slint"
            html_path.write_text(
                """
                <!DOCTYPE html>
                <html>
                <head><title>Diag</title><link rel="stylesheet" href="./missing.css" /></head>
                <body>
                    <svg></svg>
                    <custom-foo>hi</custom-foo>
                    <input type="file" />
                </body>
                </html>
                """,
                encoding="utf-8",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = translate(html_path, out_path)
            stdout = buf.getvalue()
            self.assertEqual(out_path.read_text(encoding="utf-8"), code)
            self.assertIn("Warning: CSS file not found:", stdout)
            self.assertIn("Warning: unsupported tag <svg>", stdout)
            self.assertIn("Warning: unknown HTML tag <custom-foo>", stdout)
            self.assertIn('Info: <input type="file">', stdout)


class TestCSSResolution(unittest.TestCase):
    def test_specificity_compound_descendant_source_order_and_inline(self) -> None:
        html = """
        <!DOCTYPE html>
        <html>
        <head>
            <style>
                p { color: #111111; font-size: 12px; }
                p { color: #222222; }
                .card h2 { color: #333333; }
                div.card { background: #aaaaaa; }
                .card { background: #bbbbbb; }
                #hero { color: #444444; }
                .card p { font-size: 16px; }
            </style>
        </head>
        <body>
            <div class="card">
                <h2>Title</h2>
                <p>Body</p>
                <p id="hero">Hero</p>
                <p id="hero" style="color: #555555;">Inline</p>
            </div>
        </body>
        </html>
        """
        result = compile_html(html)
        card = result.ir.root.children[0]
        self.assertEqual(card.styles["background"], "#aaaaaa")

        h2, p_body, p_hero, p_inline = card.children
        self.assertEqual(h2.styles["color"], "#333333")
        self.assertEqual(p_body.styles["color"], "#222222")
        self.assertEqual(p_body.styles["font-size"], "16px")
        self.assertEqual(p_hero.styles["color"], "#444444")
        self.assertEqual(p_inline.styles["color"], "#555555")


class TestLayoutsAndWrapping(unittest.TestCase):
    def test_row_column_grid_and_paint_wrapping(self) -> None:
        html = """
        <!DOCTYPE html>
        <html>
        <head>
            <style>
                .row { display: flex; flex-direction: row; gap: 8px; }
                .col { display: flex; flex-direction: column; }
                .grid { display: grid; gap: 4px; }
                .box { background: #ffffff; border: 1px solid #000000; }
            </style>
        </head>
        <body>
            <div class="row"><span>A</span></div>
            <div class="col"><span>B</span></div>
            <div class="grid"><span>C</span></div>
            <div class="box"><span>D</span></div>
        </body>
        </html>
        """
        code = compile_html(html).code
        self.assertIn("HorizontalLayout {\n            spacing: 8px;", code)
        self.assertIn("GridLayout {\n            spacing: 4px;", code)
        self.assertIn(
            "Rectangle {\n            background: #ffffff;\n"
            "            border-width: 1px;\n            border-color: #000000;\n"
            "            VerticalLayout {",
            code,
        )

    def test_overflow_hidden_scroll_and_auto(self) -> None:
        html = """
        <!DOCTYPE html>
        <html>
        <head>
            <style>
                .hidden { overflow: hidden; }
                .scroll { overflow: scroll; }
                .auto-painted { overflow: auto; background: #eee; }
            </style>
        </head>
        <body>
            <div class="hidden"><p>Clip</p></div>
            <div class="scroll"><p>Scroll</p></div>
            <div class="auto-painted"><p>Auto</p></div>
        </body>
        </html>
        """
        result = compile_html(html)
        self.assertIn("ScrollView", result.slint_doc.imports)
        code = result.code
        self.assertIn(
            "Rectangle {\n            clip: true;\n            VerticalLayout {",
            code,
        )
        self.assertIn("        ScrollView {\n            VerticalLayout {", code)
        self.assertIn(
            "        Rectangle {\n            background: #eee;\n"
            "            ScrollView {\n                VerticalLayout {",
            code,
        )


class TestInputsAndWidgets(unittest.TestCase):
    def test_input_types_and_textarea(self) -> None:
        html = """
        <!DOCTYPE html>
        <html>
        <body>
            <input type="text" placeholder="Name" value="Alice" />
            <input type="email" placeholder="Email" />
            <input type="password" placeholder="Secret" />
            <input type="checkbox" value="Accept" />
            <input type="range" min="0" max="100" value="42" />
            <input type="number" min="1" max="10" value="5" />
            <input type="submit" value="Send" />
            <input type="hidden" value="token" />
            <textarea placeholder="Notes"></textarea>
        </body>
        </html>
        """
        result = compile_html(html)
        code = result.code
        self.assertIn('placeholder-text: "Name";', code)
        self.assertIn('text: "Alice";', code)
        self.assertIn('placeholder-text: "Email";', code)
        self.assertIn("input-type: password;", code)
        self.assertIn('CheckBox {\n            text: "Accept";', code)
        self.assertIn(
            "Slider {\n            minimum: 0;\n            maximum: 100;\n            value: 42;",
            code,
        )
        self.assertIn(
            "SpinBox {\n            minimum: 1;\n            maximum: 10;\n            value: 5;",
            code,
        )
        self.assertIn('Button {\n            primary: true;\n            text: "Send";', code)
        self.assertNotIn("token", code)
        self.assertIn('TextEdit {\n            placeholder-text: "Notes";', code)
        for imp in ("LineEdit", "CheckBox", "Slider", "SpinBox", "Button", "TextEdit"):
            self.assertIn(imp, result.slint_doc.imports)


class TestCompositeComponents(unittest.TestCase):
    def test_link_with_callback(self) -> None:
        result = compile_html(
            '<a href="https://example.com?a=1&amp;b=&quot;2&quot;">Visit</a>'
        )
        self.assertIn("callback open-link(string);", result.code)
        self.assertIn("TouchArea {", result.code)
        self.assertIn("mouse-cursor: pointer;", result.code)
        self.assertIn(
            'clicked => { root.open-link("https://example.com?a=1&b=\\"2\\""); }',
            result.code,
        )
        self.assertIn('text: "Visit";', result.code)

    def test_unordered_and_ordered_lists(self) -> None:
        html = """
        <ul>
            <li>Plain item</li>
            <li><span>Nested item</span></li>
        </ul>
        <ol>
            <li>First</li>
            <li>Second</li>
        </ol>
        """
        code = compile_html(html).code
        self.assertIn('Text { text: "•"; }', code)
        self.assertIn('Text { text: "Plain item"; }', code)
        self.assertIn('text: "Nested item";', code)
        self.assertIn('Text { text: "1."; }', code)
        self.assertIn('Text { text: "2."; }', code)
        self.assertIn('Text { text: "First"; }', code)
        self.assertIn('Text { text: "Second"; }', code)

    def test_select_with_option_and_optgroup(self) -> None:
        html = """
        <select>
            <option>One</option>
            <optgroup label="More">
                <option>Two</option>
                <option>Three</option>
            </optgroup>
        </select>
        """
        result = compile_html(html)
        self.assertIn("ComboBox", result.slint_doc.imports)
        self.assertIn('model: ["One", "Two", "Three"];', result.code)

    def test_fieldset_with_legend(self) -> None:
        html = """
        <fieldset>
            <legend>Account</legend>
            <p>Details</p>
        </fieldset>
        """
        result = compile_html(html)
        self.assertIn("GroupBox", result.slint_doc.imports)
        self.assertIn('GroupBox {\n            title: "Account";', result.code)
        self.assertIn('text: "Details";', result.code)
        # <legend> is IGNORE when lowered as a child.
        self.assertEqual(result.code.count("Account"), 1)

    def test_table_with_sections_and_spans(self) -> None:
        html = """
        <table>
            <thead>
                <tr><th colspan="2">Header</th></tr>
            </thead>
            <tbody>
                <tr><td rowspan="2">Cell A</td><td>Cell B</td></tr>
                <tr><td>Cell C</td></tr>
            </tbody>
        </table>
        """
        code = compile_html(html).code
        self.assertIn("GridLayout {", code)
        self.assertIn("Row {", code)
        self.assertIn("colspan: 2;", code)
        self.assertIn("rowspan: 2;", code)
        self.assertIn('text: "Header";', code)
        self.assertIn('text: "Cell A";', code)
        self.assertIn('text: "Cell B";', code)
        self.assertIn('text: "Cell C";', code)

    def test_decorated_quote_and_pre_whitespace(self) -> None:
        html = """
        <u>Under</u>
        <s>Strike</s>
        <mark>Note</mark>
        <q>Hello</q>
        <pre>line 1
  line 2</pre>
        """
        code = compile_html(html).code
        self.assertIn("Rectangle { height: 1px; background: #000000; }", code)
        self.assertIn("background: #fef08a;", code)
        self.assertIn('text: "Note";', code)
        self.assertIn('text: "\\"Hello\\"";', code)
        self.assertIn('text: "line 1\\n  line 2";', code)
        self.assertIn("wrap: no-wrap;", code)


class TestDiagnostics(unittest.TestCase):
    def test_compile_html_is_silent_and_collects_diagnostics(self) -> None:
        html = """
        <html>
        <head><link rel="stylesheet" href="./nope.css" /></head>
        <body>
            <svg></svg>
            <video></video>
            <custom-foo></custom-foo>
            <input type="file" />
            <input type="radio" />
        </body>
        </html>
        """
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            with redirect_stdout(buf):
                result = compile_html(html, base_dir=Path(tmp))
        self.assertEqual(buf.getvalue(), "")

        levels_and_msgs = [(d.level, d.message) for d in result.diagnostics]
        self.assertTrue(
            any(lvl == "warning" and "CSS file not found:" in msg for lvl, msg in levels_and_msgs)
        )
        self.assertTrue(
            any(lvl == "warning" and "unsupported tag <svg>" in msg for lvl, msg in levels_and_msgs)
        )
        self.assertTrue(
            any(lvl == "warning" and "unsupported tag <video>" in msg for lvl, msg in levels_and_msgs)
        )
        self.assertTrue(
            any(lvl == "warning" and "unknown HTML tag <custom-foo>" in msg for lvl, msg in levels_and_msgs)
        )
        self.assertTrue(
            any(lvl == "info" and '<input type="file">' in msg for lvl, msg in levels_and_msgs)
        )
        self.assertTrue(
            any(lvl == "info" and '<input type="radio">' in msg for lvl, msg in levels_and_msgs)
        )

        self.assertIn("// Unsupported <svg>:", result.code)
        self.assertIn("// Unsupported <video>:", result.code)
        self.assertIn("// Unknown tag: <custom-foo>", result.code)

    def test_compile_html_skips_relative_stylesheet_when_base_dir_is_none(self) -> None:
        html = '<html><head><link rel="stylesheet" href="./missing.css" /></head><body></body></html>'
        result = compile_html(html, base_dir=None)
        self.assertEqual(result.diagnostics, [])


class TestDeterminismAndStateIsolation(unittest.TestCase):
    def test_reusing_converter_does_not_leak_state(self) -> None:
        converter = SlintConverter()
        ir_rich = parse_html(
            """
            <select><option>A</option></select>
            <a href="https://example.com">Link</a>
            <custom-bar></custom-bar>
            """
        )
        ir_plain = parse_html("<p>Simple</p>")

        doc1 = converter.convert(ir_rich)
        doc2 = converter.convert(ir_plain)
        doc1_again = converter.convert(ir_rich)

        self.assertIn("ComboBox", doc1.imports)
        self.assertIn("callback open-link(string);", doc1.callbacks)
        self.assertEqual(len(doc1.diagnostics), 1)
        # Input IRDocument must not be mutated across repeated convert() calls.
        self.assertEqual(ir_rich.diagnostics, [])

        self.assertEqual(doc2.imports, ["Palette"])
        self.assertEqual(doc2.callbacks, [])
        self.assertEqual(doc2.diagnostics, [])

        self.assertEqual(emit_slint(doc1), emit_slint(doc1_again))
        self.assertEqual(doc1.diagnostics, doc1_again.diagnostics)

    def test_repeated_compile_file_is_deterministic(self) -> None:
        first = compile_file(EXAMPLE_HTML).code
        second = compile_file(EXAMPLE_HTML).code
        self.assertEqual(first, second)


class TestIRInspectionAndBoundaries(unittest.TestCase):
    def test_ir_node_fields_and_retained_ignore_nodes(self) -> None:
        html = """
        <!DOCTYPE html>
        <html>
        <head><title>IR  Test</title></head>
        <body>
            <div class="a b" data-id="7">
                <select>
                    <optgroup label="G">
                        <option>Choice</option>
                    </optgroup>
                </select>
                <svg></svg>
                <custom-x>hi</custom-x>
                <p>Hello   world</p>
            </div>
        </body>
        </html>
        """
        doc = parse_html(html)
        self.assertIsInstance(doc, IRDocument)
        self.assertEqual(doc.title, "IR Test")
        self.assertEqual(doc.root.tag, "body")
        self.assertEqual(doc.root.role, "container")
        self.assertEqual(doc.root.strategy, ConversionStrategy.COMPOSITE)

        div = doc.root.children[0]
        self.assertIsInstance(div, IRNode)
        self.assertEqual(div.attributes, {"class": "a b", "data-id": "7"})

        select, svg, custom, para = div.children
        self.assertEqual(select.strategy, ConversionStrategy.COMPOSITE)
        # IGNORE nodes are retained inside IRNode.children for converter inspection.
        self.assertEqual(select.children[0].tag, "optgroup")
        self.assertEqual(select.children[0].strategy, ConversionStrategy.IGNORE)
        self.assertEqual(select.children[0].children[0].tag, "option")
        self.assertEqual(select.children[0].children[0].strategy, ConversionStrategy.IGNORE)

        self.assertEqual(svg.strategy, ConversionStrategy.UNSUPPORTED)
        self.assertEqual(custom.role, None)
        self.assertEqual(custom.strategy, ConversionStrategy.UNKNOWN)
        self.assertEqual(para.role, "text")
        self.assertEqual(para.strategy, ConversionStrategy.DIRECT)
        self.assertEqual(para.text, "Hello world")

    def test_registry_helpers(self) -> None:
        self.assertEqual(parse_attr_mapping("str:placeholder-text"), ("str", "placeholder-text"))
        self.assertEqual(parse_attr_mapping("image:source"), ("image", "source"))
        self.assertEqual(parse_attr_mapping("raw:progress"), ("raw", "progress"))
        self.assertEqual(strategy_for_role(None), ConversionStrategy.UNKNOWN)
        self.assertEqual(strategy_for_role("ignore"), ConversionStrategy.IGNORE)
        self.assertEqual(strategy_for_role("unsupported"), ConversionStrategy.UNSUPPORTED)
        self.assertEqual(strategy_for_role("input"), ConversionStrategy.DIRECT)
        self.assertEqual(strategy_for_role("container"), ConversionStrategy.COMPOSITE)

    def test_stage_import_boundaries(self) -> None:
        def imported_modules(rel_path: str) -> set[str]:
            source = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
            tree = ast.parse(source)
            mods: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    mods.update(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    mods.add(node.module)
            return mods

        ir_mods = imported_modules("web_to_slint/ir.py")
        self.assertNotIn("bs4", ir_mods)
        self.assertFalse(any("emitter" in m or "converter" in m for m in ir_mods))

        conv_mods = imported_modules("web_to_slint/converter.py")
        self.assertNotIn("bs4", conv_mods)

        emit_mods = imported_modules("web_to_slint/emitter.py")
        self.assertNotIn("bs4", emit_mods)
        self.assertNotIn("css", emit_mods)
        self.assertNotIn("registry", emit_mods)


if __name__ == "__main__":
    unittest.main()
