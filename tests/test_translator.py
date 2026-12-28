from __future__ import annotations

import ast
import io
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from web_to_slint import CompileResult, compile_file, compile_html, compile_ir, translate
from web_to_slint.converter import (
    RECTANGLE_ONLY_PROPS,
    SlintComponent,
    SlintConverter,
    SlintNode,
    SlintProperty,
    SlintSlot,
    _eliminate_redundant_properties_in_tree,
)
from web_to_slint.emitter import emit_slint
from web_to_slint.ir import (
    ConversionStrategy,
    Diagnostic,
    IRAssetExpr,
    IRBinaryExpr,
    IRCallExpr,
    IRCallbackDecl,
    IRCollectionMutateAction,
    IRComponent,
    IRComponentInstance,
    IRConditionalNode,
    IRConstDecl,
    IRDerivedDecl,
    IRDocument,
    IREmitCallbackAction,
    IRFieldAccessExpr,
    IRIfAction,
    IRIndexExpr,
    IRLetAction,
    IRListLiteralExpr,
    IRLiteralExpr,
    IRNode,
    IRPropDecl,
    IRRepeatNode,
    IRSetFieldAction,
    IRSetStateAction,
    IRSlotNode,
    IRStateDecl,
    IRStruct,
    IRStructField,
    IRStructLiteralExpr,
    IRTemplateExpr,
    IRTernaryExpr,
    IRType,
    IRUnaryExpr,
    IRUnsupportedAction,
    IRUnsupportedExpr,
    IRVarRefExpr,
)
from web_to_slint.parser import apply_css_to_ir, parse_html
from web_to_slint.registry import parse_attr_mapping, strategy_for_role

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_HTML = REPO_ROOT / "example" / "index.html"
LOGIN_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "login_card.slint"


class TestLoginExampleAndCLI(unittest.TestCase):
    def test_compile_file_matches_login_fixture_byte_for_byte(self) -> None:
        login_html = """<!DOCTYPE html>
<html>
<head>
  <title>Login</title>
  <style>
    body {
      width: 360px;
      height: 300px;
      background: #f3f4f6;
      display: flex;
      flex-direction: column;
      justify-content: center;
      padding: 24px;
    }
    .card {
      background: #ffffff;
      border-radius: 12px;
      border: 1px solid #e5e7eb;
      display: flex;
      flex-direction: column;
      padding: 24px;
      gap: 12px;
    }
    h2 { font-size: 24px; font-weight: 700; color: #111827; }
    p  { font-size: 14px; color: #6b7280; }
  </style>
</head>
<body>
  <div class="card">
    <h2>Welcome Back</h2>
    <p>Sign in to your account</p>
    <input type="email" placeholder="Email" />
    <input type="password" placeholder="Password" />
    <button>Sign In</button>
  </div>
</body>
</html>"""
        expected = LOGIN_FIXTURE.read_bytes()
        buf = io.StringIO()
        with redirect_stdout(buf):
            result = compile_html(login_html)
        self.assertIsInstance(result, CompileResult)
        self.assertEqual(buf.getvalue(), "")
        self.assertEqual(result.diagnostics, [])
        self.assertEqual(result.code.encode("utf-8"), expected)

    def test_cli_writes_identical_bytes_to_temp_file(self) -> None:
        expected = compile_file(EXAMPLE_HTML).code.encode("utf-8")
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

    def test_cli_and_public_api_only_offer_standalone_output(self) -> None:
        import web_to_slint

        self.assertFalse(hasattr(web_to_slint, "compile_bundle"))
        self.assertFalse(hasattr(web_to_slint, "BundleResult"))
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "app.slint"
            cli = [sys.executable, "-m", "web_to_slint.cli", str(EXAMPLE_HTML)]
            for args, option in (
                (["--target", "slint-rust"], "invalid choice"),
                (["--out-dir", tmp], "unrecognized arguments: --out-dir"),
            ):
                with self.subTest(args=args):
                    result = subprocess.run(cli + [str(output), *args], cwd=REPO_ROOT, capture_output=True, text=True)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn(option, result.stderr)
                    self.assertFalse(output.exists())
            subprocess.run(cli + [str(output), "--target", "slint"], cwd=REPO_ROOT, check=True, capture_output=True)
            self.assertEqual(output.read_text(encoding="utf-8"), compile_file(EXAMPLE_HTML).code)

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
        self.assertNotIn("ScrollView", result.slint_doc.imports)
        code = result.code
        self.assertIn("component WebScrollView {", code)
        self.assertIn(
            "Rectangle {\n            clip: true;\n            VerticalLayout {",
            code,
        )
        self.assertIn(
            "        WebScrollView {\n"
            "            horizontal-scrollbar-policy: ScrollBarPolicy.always-on;\n"
            "            vertical-scrollbar-policy: ScrollBarPolicy.always-on;\n"
            "            preferred-height: self.natural-height;\n"
            "            vertical-stretch: 0;\n"
            "            VerticalLayout {",
            code,
        )
        self.assertIn(
            "        Rectangle {\n"
            "            background: #eee;\n"
            "            vertical-stretch: 0;\n"
            "            preferred-height: scroll-1.preferred-height;\n"
            "            scroll-1 := WebScrollView {\n"
            "                preferred-height: self.natural-height;\n"
            "                vertical-stretch: 0;\n"
            "                VerticalLayout {",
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
        # Default wrap: no-wrap is omitted on <pre> (and never turned into word-wrap).
        self.assertNotIn("wrap: no-wrap;", code)
        self.assertNotIn("wrap: word-wrap;", code)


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

        conv_dir = REPO_ROOT / "web_to_slint" / "converter"
        conv_files = sorted(conv_dir.rglob("*.py"))
        self.assertTrue(conv_files)
        for conv_file in conv_files:
            conv_mods = imported_modules(str(conv_file.relative_to(REPO_ROOT)))
            self.assertNotIn("bs4", conv_mods, f"{conv_file} must not import bs4")
            self.assertNotIn("tree_sitter", conv_mods, f"{conv_file} must not import tree_sitter")
            self.assertNotIn("tree_sitter_javascript", conv_mods, f"{conv_file} must not import tree_sitter_javascript")

        css_files = [
            str(p.relative_to(REPO_ROOT))
            for p in sorted((REPO_ROOT / "web_to_slint" / "css").glob("*.py"))
        ]
        for rel in (
            "web_to_slint/ir.py",
            "web_to_slint/emitter.py",
            "web_to_slint/parser.py",
            *css_files,
            "web_to_slint/registry.py",
        ):
            mods = imported_modules(rel)
            self.assertNotIn("tree_sitter", mods, f"{rel} must not import tree_sitter")
            self.assertNotIn("tree_sitter_javascript", mods, f"{rel} must not import tree_sitter_javascript")

        # Tree-sitter imports must be isolated exclusively to javascript/script_ast.py.
        js_dir = REPO_ROOT / "web_to_slint" / "javascript"
        for js_file in sorted(js_dir.rglob("*.py")):
            if js_file.name == "script_ast.py":
                continue
            js_mods = imported_modules(str(js_file.relative_to(REPO_ROOT)))
            self.assertNotIn("tree_sitter", js_mods, f"{js_file} must not import tree_sitter directly")
            self.assertNotIn("tree_sitter_javascript", js_mods, f"{js_file} must not import tree_sitter_javascript directly")

        emit_mods = imported_modules("web_to_slint/emitter.py")
        self.assertNotIn("bs4", emit_mods)
        self.assertNotIn("css", emit_mods)
        self.assertNotIn("registry", emit_mods)


class TestBoxModelAndUnits(unittest.TestCase):
    def test_relative_units_calc_box_sizing_and_circle_radius(self) -> None:
        html = """
        <!DOCTYPE html>
        <html style="font-size: 16px;">
        <head>
            <style>
                .box {
                    box-sizing: content-box;
                    width: 100px;
                    height: 50px;
                    padding: 10px 20px;
                    border: 2px solid #000;
                    margin: 8px 12px 16px 4px;
                }
                .units {
                    font-size: 1.5rem;
                    padding-left: 2em;
                    width: 50vw;
                    height: 25vh;
                    max-width: calc(100% - 32px);
                    border-radius: 50%;
                }
                .centered {
                    width: 200px;
                    margin: 0 auto;
                }
                .pt {
                    font-size: 12pt;
                }
            </style>
        </head>
        <body>
            <div class="box"><p>Box</p></div>
            <div class="units"><p>Units</p></div>
            <div class="centered"><p>Center</p></div>
            <p class="pt">PT</p>
        </body>
        </html>
        """
        result = compile_html(html)
        box, units, centered, pt = result.ir.root.children
        # content-box: 100 + 20 + 20 + 2 + 2 = 144px; 50 + 10 + 10 + 2 + 2 = 74px
        self.assertEqual(box.styles["width"], "144px")
        self.assertEqual(box.styles["height"], "74px")
        self.assertEqual(units.styles["font-size"], "24px")
        self.assertEqual(units.styles["padding-left"], "48px")
        self.assertEqual(units.styles["width"], "root.width * 0.5")
        self.assertEqual(units.styles["height"], "root.height * 0.25")
        self.assertEqual(units.styles["max-width"], "parent.width - 32px")
        self.assertEqual(units.styles["border-radius"], "min(self.width, self.height) / 2")
        self.assertEqual(pt.styles["font-size"], "16px")

        code = result.code
        self.assertIn("padding-top: 8px;", code)
        self.assertIn("padding-right: 12px;", code)
        self.assertIn("padding-bottom: 16px;", code)
        self.assertIn("padding-left: 4px;", code)
        self.assertIn("HorizontalLayout {\n            alignment: center;", code)


class TestFlexboxFeatures(unittest.TestCase):
    def test_flex_grow_basis_order_reverse_align_and_auto_margin(self) -> None:
        html = """
        <style>
            .row {
                display: flex;
                flex-direction: row;
                align-items: center;
                justify-content: space-evenly;
                column-gap: 10px;
            }
            .a { order: 2; flex: 1 2 120px; }
            .b { order: 1; margin-left: auto; }
            .wrap {
                display: flex;
                flex-wrap: wrap;
                gap: 8px 16px;
            }
            .half { flex-basis: 50%; }
            .rev { display: flex; flex-direction: column-reverse; }
        </style>
        <div class="row">
            <div class="a"><span>Second</span></div>
            <div class="b"><span>First</span></div>
        </div>
        <div class="wrap">
            <div class="half"><span>1</span></div>
            <div class="half"><span>2</span></div>
            <div class="half"><span>3</span></div>
        </div>
        <div class="rev">
            <span>Bottom</span>
            <span>Top</span>
        </div>
        """
        result = compile_html(html)
        code = result.code
        # Native space-evenly alignment (no approximation diagnostic).
        self.assertIn("alignment: space-evenly;", code)
        self.assertIn("spacing: 10px;", code)
        self.assertIn("cross-axis-alignment: center;", code)
        self.assertIn("horizontal-stretch: 1;", code)
        self.assertIn("preferred-width: 120px;", code)
        self.assertIn("Rectangle { horizontal-stretch: 1; }", code)
        # Native layout-order preserves DOM order instead of statically reordering.
        self.assertIn("layout-order: 2;", code)
        self.assertIn("layout-order: 1;", code)
        self.assertLess(code.index('"Second"'), code.index('"First"'))
        # Native column-reverse on FlexboxLayout preserves DOM order.
        self.assertIn("flex-direction: column-reverse;", code)
        self.assertIn("flex-wrap: no-wrap;", code)
        self.assertLess(code.index('"Bottom"'), code.index('"Top"'))
        # Native FlexboxLayout for wrap with distinct row/column gap and % basis.
        self.assertIn("FlexboxLayout {", code)
        self.assertIn("spacing-vertical: 8px;", code)
        self.assertIn("spacing-horizontal: 16px;", code)
        self.assertIn("width: 50%;", code)
        msgs = [d.message for d in result.diagnostics]
        self.assertFalse(any("space-evenly" in m for m in msgs))
        self.assertTrue(any("flex-shrink" in m for m in msgs))
        self.assertFalse(any("flex-wrap" in m for m in msgs))


class TestCSSGridFeatures(unittest.TestCase):
    def test_grid_templates_tracks_spanning_and_auto_fit(self) -> None:
        html = """
        <style>
            .grid {
                display: grid;
                grid-template-columns: 200px 1fr 2fr;
                grid-template-rows: 60px minmax(80px, 1fr);
                gap: 8px;
            }
            .wide { grid-column: 1 / -1; }
            .tall { grid-row: span 2; }
            .auto {
                display: grid;
                grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
            }
        </style>
        <div class="grid">
            <div class="wide"><span>Header</span></div>
            <div class="tall"><span>Side</span></div>
            <div><span>Main</span></div>
            <div><span>Right</span></div>
        </div>
        <div class="auto">
            <div><span>A</span></div>
            <div><span>B</span></div>
        </div>
        """
        result = compile_html(html)
        code = result.code
        self.assertIn("colspan: 3;", code)
        self.assertIn("rowspan: 2;", code)
        self.assertIn("width: 200px;", code)
        self.assertIn("horizontal-stretch: 0.5;", code)
        self.assertIn("horizontal-stretch: 1;", code)
        self.assertIn("min-height: 80px;", code)
        self.assertTrue(
            any("auto-fit" in d.message for d in result.diagnostics)
        )


class TestInheritanceAndCustomProperties(unittest.TestCase):
    def test_root_vars_fallback_inheritance_and_keywords(self) -> None:
        html = """
        <!DOCTYPE html>
        <html>
        <head>
            <style>
                :root {
                    --primary: #2563eb;
                    --nested: var(--primary);
                }
                body {
                    color: #111827;
                    font-family: "Inter", sans-serif;
                }
                .accent { color: var(--nested); }
                .fallback { color: var(--missing, #16a34a); }
                .broken { color: var(--no-such-var); }
                .child-inherit { color: inherit; }
                .child-initial { color: initial; }
            </style>
        </head>
        <body>
            <p class="accent">Primary</p>
            <p class="fallback">Fallback</p>
            <p class="broken">Broken</p>
            <div style="color: #dc2626;">
                <p class="child-inherit">Inherit</p>
                <p class="child-initial">Initial</p>
            </div>
        </body>
        </html>
        """
        result = compile_html(html)
        accent, fallback, broken, box = result.ir.root.children
        self.assertEqual(accent.styles["color"], "#2563eb")
        self.assertEqual(accent.styles["font-family"], '"Inter", sans-serif')
        self.assertEqual(fallback.styles["color"], "#16a34a")
        self.assertEqual(box.children[0].styles["color"], "#dc2626")
        self.assertNotIn("color", box.children[1].styles)
        self.assertIn('font-family: "Inter";', result.code)
        self.assertTrue(
            any(
                d.level == "warning" and "--no-such-var" in d.message
                for d in result.diagnostics
            )
        )


class TestMediaQueriesAndPositioning(unittest.TestCase):
    def test_media_queries_display_toggle_flip_and_unsupported(self) -> None:
        html = """
        <style>
            .sidebar { width: 200px; }
            .bar { display: flex; flex-direction: row; }
            .grid { display: grid; grid-template-columns: repeat(4, 1fr); }
            @media (max-width: 768px) {
                .sidebar { display: none; }
                .bar { flex-direction: column; }
                .grid { grid-template-columns: 1fr; }
            }
            @media (prefers-color-scheme: dark) {
                .bar { background: #111827; }
            }
            @media print {
                .bar { opacity: 0.5; }
            }
        </style>
        <div class="sidebar"><span>Nav</span></div>
        <div class="bar"><span>L</span><span>R</span></div>
        <div class="grid"><div>1</div><div>2</div></div>
        """
        result = compile_html(html)
        code = result.code
        self.assertIn("if !(root.width <= 768px) :", code)
        self.assertIn("root.width <= 768px ? 1 : 0", code)
        self.assertIn("Palette.color-scheme == ColorScheme.dark ? #111827 : transparent", code)
        self.assertTrue(
            any("unsupported @media condition 'print'" in d.message for d in result.diagnostics)
        )

    def test_absolute_relative_fixed_and_sticky_positioning(self) -> None:
        html = """
        <style>
            .host { width: 300px; height: 200px; }
            .abs { position: absolute; top: 8px; right: 12px; }
            .stretch { position: absolute; left: 10px; right: 10px; top: 20px; bottom: 20px; }
            .rel { position: relative; left: 5px; top: 6px; }
            .fix { position: fixed; bottom: 4px; right: 4px; }
            .stk { position: sticky; top: 0; }
        </style>
        <div class="host">
            <span class="abs">Badge</span>
            <div class="stretch"><span>Fill</span></div>
            <span class="rel">Offset</span>
            <span class="fix">Toast</span>
            <span class="stk">Header</span>
        </div>
        """
        result = compile_html(html)
        code = result.code
        self.assertIn("x: parent.width - self.width - 12px;", code)
        self.assertIn("y: 8px;", code)
        self.assertIn("width: parent.width - 10px - 10px;", code)
        self.assertIn("height: parent.height - 20px - 20px;", code)
        self.assertIn("x: 5px;", code)
        self.assertIn("y: 6px;", code)
        msgs = [d.message for d in result.diagnostics]
        self.assertTrue(any("position: fixed" in m for m in msgs))
        self.assertTrue(any("position: sticky" in m for m in msgs))

    def test_percentage_insets_resolve_against_the_correct_axis(self) -> None:
        result = compile_html("""
            <style>
              .host { position: relative; width: 300px; height: 200px; }
              .stretch { position: absolute; top: 10%; bottom: 20%; left: 15%; right: 25%; }
              .corner { position: absolute; right: 10%; bottom: 15%; }
              .offset { position: relative; right: 5%; top: 25%; }
            </style>
            <div class="host">
              <div class="stretch">Stretch</div>
              <span class="corner">Corner</span>
              <span class="offset">Offset</span>
            </div>
        """)
        code = result.code
        for expected in (
            "y: parent.height * 0.1;",
            "height: parent.height - parent.height * 0.1 - parent.height * 0.2;",
            "width: parent.width - parent.width * 0.15 - parent.width * 0.25;",
            "x: parent.width - self.width - parent.width * 0.1;",
            "y: parent.height - self.height - parent.height * 0.15;",
            "x: -(parent.width * 0.05);",
            "y: parent.height * 0.25;",
        ):
            self.assertIn(expected, code)


class TestTypographyBordersBackgroundsOverflow(unittest.TestCase):
    def test_gradients_shadows_side_borders_text_props_and_mixed_overflow(self) -> None:
        html = """
        <style>
            .grad {
                background: linear-gradient(135deg, #2563eb, #4f46e5);
                box-shadow: 0 2px 8px #00000022;
                border-bottom: 1px solid #cbd5e1;
                border-radius: 4px 8px 12px 16px;
                overflow-x: hidden;
                overflow-y: auto;
            }
            .rad { background: radial-gradient(circle, #fff, #000); }
            .dashed { border: 2px dashed #94a3b8; }
            .title {
                text-transform: uppercase;
                text-decoration: underline;
                text-overflow: ellipsis;
                font-style: italic;
                line-height: 1.5;
            }
        </style>
        <div class="grad">
            <span class="title">Hello</span>
        </div>
        <div class="rad"><span>Rad</span></div>
        <div class="dashed"><span>Dash</span></div>
        """
        result = compile_html(html)
        code = result.code
        self.assertIn("@linear-gradient(135deg, #2563eb 0%, #4f46e5 100%)", code)
        self.assertIn("@radial-gradient(circle, #fff 0%, #000 100%)", code)
        self.assertIn("drop-shadow-offset-y: 2px;", code)
        self.assertIn("drop-shadow-blur: 8px;", code)
        self.assertIn("border-top-left-radius: 4px;", code)
        self.assertIn("border-bottom-right-radius: 12px;", code)
        self.assertIn("content-width: self.visible-width;", code)
        self.assertIn("y: parent.height - 1px;", code)
        self.assertIn('text: "HELLO";', code)
        self.assertIn("overflow: elide;", code)
        self.assertIn("font-italic: true;", code)
        msgs = [d.message for d in result.diagnostics]
        self.assertTrue(any("overflow-x: hidden" in m for m in msgs))
        self.assertTrue(any("border-style 'dashed'" in m for m in msgs))
        self.assertTrue(any("line-height" in m for m in msgs))


def _walk_slint_nodes(nodes: list) -> list[SlintNode]:
    found: list[SlintNode] = []
    for node in nodes:
        if isinstance(node, SlintNode):
            found.append(node)
            found.extend(_walk_slint_nodes(node.children))
    return found


class TestRectangleOnlySurfaceProps(unittest.TestCase):
    _FORBIDDEN_TARGETS = frozenset(
        {
            "Text",
            "Image",
            "LineEdit",
            "Button",
            "ComboBox",
            "ProgressIndicator",
            "CheckBox",
            "Slider",
            "SpinBox",
            "TextEdit",
            "TouchArea",
            "WebScrollView",
        }
    )

    def _assert_no_rect_only_props_on_non_rect(self, nodes: list) -> None:
        for node in _walk_slint_nodes(nodes):
            if node.element in self._FORBIDDEN_TARGETS:
                bad = [p.name for p in node.properties if p.name in RECTANGLE_ONLY_PROPS]
                self.assertEqual(
                    bad,
                    [],
                    f"{node.element} received Rectangle-only properties: {bad}",
                )

    def test_styled_span_pill_and_empty_status_dot(self) -> None:
        html = """
        <style>
            .pill {
                background: #ecfdf5;
                color: #059669;
                border-radius: 999px;
                padding: 2px 8px;
                font-size: 12px;
            }
            .status-dot {
                width: 8px;
                height: 8px;
                border-radius: 999px;
                background: #059669;
            }
            .badge {
                position: absolute;
                top: 10px;
                right: 12px;
                background: #2563eb;
                color: #ffffff;
                border-radius: 999px;
            }
        </style>
        <div class="host">
            <span class="pill">Active</span>
            <span class="status-dot"></span>
            <span class="badge">Live</span>
        </div>
        """
        result = compile_html(html)
        self._assert_no_rect_only_props_on_non_rect(result.slint_doc.children)
        nodes = _walk_slint_nodes(result.slint_doc.children)

        # Styled pill: Rectangle -> HorizontalLayout(padding) -> Text
        pill_rect = next(
            n
            for n in nodes
            if n.element == "Rectangle"
            and any(p.name == "background" and p.value == "#ecfdf5" for p in n.properties)
        )
        self.assertEqual(len(pill_rect.children), 1)
        pill_pad = pill_rect.children[0]
        self.assertEqual(pill_pad.element, "HorizontalLayout")
        self.assertTrue(any(p.name == "padding-left" for p in pill_pad.properties))
        pill_text = pill_pad.children[0]
        self.assertEqual(pill_text.element, "Text")
        self.assertTrue(any(p.name == "color" and p.value == "#059669" for p in pill_text.properties))

        # Empty status dot: Rectangle only, no Text child
        dot_rect = next(
            n
            for n in nodes
            if n.element == "Rectangle"
            and any(p.name == "width" and p.value == "8px" for p in n.properties)
        )
        self.assertEqual(dot_rect.children, [])

        # Positioned badge: x/y and background live on outer Rectangle
        badge_rect = next(
            n
            for n in nodes
            if n.element == "Rectangle"
            and any(p.name == "background" and p.value == "#2563eb" for p in n.properties)
        )
        self.assertTrue(any(p.name == "y" and p.value == "10px" for p in badge_rect.properties))
        self.assertTrue(any(p.name == "x" and "parent.width - self.width - 12px" in str(p.value) for p in badge_rect.properties))
        self.assertEqual(badge_rect.children[0].element, "Text")

    def test_responsive_and_conditional_wrappers_preserve_bindings(self) -> None:
        html = """
        <style>
            .tag { background: #ffffff; color: #111111; }
            @media (max-width: 768px) {
                .tag { display: none; background: #000000; }
            }
        </style>
        <span class="tag">Info</span>
        """
        result = compile_html(html)
        self._assert_no_rect_only_props_on_non_rect(result.slint_doc.children)
        tag_rect = next(
            n for n in _walk_slint_nodes(result.slint_doc.children) if n.element == "Rectangle"
        )
        self.assertEqual(tag_rect.condition, "!(root.width <= 768px)")
        bg_prop = next(p for p in tag_rect.properties if p.name == "background")
        self.assertEqual(bg_prop.value, "root.width <= 768px ? #000000 : #ffffff")

    def test_styled_widgets_link_and_image(self) -> None:
        html = """
        <style>
            .ctrl {
                width: 180px;
                height: 36px;
                background: #f8fafc;
                border: 1px solid #e2e8f0;
                border-radius: 8px;
                box-shadow: 0 1px 2px #00000022;
            }
            .nav-link {
                background: #eff6ff;
                border-radius: 8px;
                padding: 8px 12px;
                color: #2563eb;
            }
            .avatar {
                width: 40px;
                height: 40px;
                border-radius: 999px;
                background: #cbd5e1;
            }
        </style>
        <input class="ctrl" type="search" placeholder="Search" />
        <button class="ctrl">Save</button>
        <select class="ctrl"><option>A</option><option>B</option></select>
        <progress class="ctrl" value="0.5"></progress>
        <input class="ctrl" type="checkbox" />
        <textarea class="ctrl"></textarea>
        <a class="nav-link" href="#home">Home</a>
        <img class="avatar" src="avatar.png" alt="Avatar" />
        """
        result = compile_html(html)
        self._assert_no_rect_only_props_on_non_rect(result.slint_doc.children)
        nodes = _walk_slint_nodes(result.slint_doc.children)

        # Styled controls lower to reusable Rectangle-backed helper components preserving CSS styling.
        for helper in ("WebTextInput", "WebButton", "WebSelect", "WebProgress"):
            wnode = next(n for n in nodes if n.element == helper)
            pnames = {p.name for p in wnode.properties}
            self.assertIn("width", pnames)
            self.assertIn("height", pnames)
            self.assertIn("border-radius", pnames)
            self.assertIn(f"component {helper} inherits Rectangle", result.code)

        # Non-customizable std-widgets still omit Rectangle-only surface properties cleanly.
        for std_widget in ("CheckBox", "TextEdit"):
            wnode = next(n for n in nodes if n.element == std_widget)
            pnames = {p.name for p in wnode.properties}
            self.assertEqual(pnames & RECTANGLE_ONLY_PROPS, set())
            self.assertTrue(
                any(
                    d.level == "info"
                    and "omitted unsupported surface properties" in d.message
                    and std_widget in d.message
                    for d in result.diagnostics
                ),
                f"Expected info diagnostic for {std_widget}",
            )

        # Styled link wraps padded HorizontalLayout + sibling TouchArea inside Rectangle.
        link_rect = next(
            n
            for n in nodes
            if n.element == "Rectangle"
            and any(p.name == "background" and p.value == "#eff6ff" for p in n.properties)
        )
        self.assertEqual(link_rect.children[0].element, "HorizontalLayout")
        touch = link_rect.children[1]
        self.assertEqual(touch.element, "TouchArea")
        self.assertEqual(touch.handlers[0].name, "clicked")

        # Styled image wraps Image in clipped Rectangle
        img_rect = next(
            n
            for n in nodes
            if n.element == "Rectangle"
            and any(p.name == "background" and p.value == "#cbd5e1" for p in n.properties)
        )
        self.assertTrue(any(p.name == "clip" and p.value == "true" for p in img_rect.properties))
        self.assertEqual(img_rect.children[0].element, "Image")


class TestResponsiveDashboardExample(unittest.TestCase):
    def test_dashboard_compiles_with_valid_structure(self) -> None:
        import shutil

        result = compile_file(EXAMPLE_HTML)
        code = result.code

        # Balanced braces sanity check.
        self.assertEqual(code.count("{"), code.count("}"))
        self.assertIn("import {", code)
        self.assertNotIn("ScrollView", result.slint_doc.imports)
        self.assertIn("component WebScrollView {", code)
        for helper in ("WebButton", "WebProgress", "WebSelect"):
            self.assertIn(f"component {helper} inherits Rectangle", code)
        self.assertIn("if !(root.width <= 768px) :", code)
        self.assertIn("root.width <= 768px ? 1 : 0", code)
        self.assertIn("@linear-gradient(135deg, #2563eb 0%, #4338ca 100%)", code)
        self.assertIn("callback open-link(string);", code)

        # Structural AST check: no non-Rectangle element receives Rectangle-only props,
        # and no node emits duplicate property declarations.
        for node in _walk_slint_nodes(result.slint_doc.children):
            prop_names = [p.name for p in node.properties]
            self.assertEqual(
                len(prop_names),
                len(set(prop_names)),
                f"Duplicate properties on {node.element}: {prop_names}",
            )
            if node.element in TestRectangleOnlySurfaceProps._FORBIDDEN_TARGETS:
                bad = [p.name for p in node.properties if p.name in RECTANGLE_ONLY_PROPS]
                self.assertEqual(bad, [], f"{node.element} received {bad}")

        compiler = shutil.which("slint-compiler") or shutil.which("slint-viewer")
        if compiler:
            with tempfile.TemporaryDirectory() as tmp:
                out_path = Path(tmp) / "dashboard.slint"
                out_path.write_text(code, encoding="utf-8")
                proc = subprocess.run(
                    [compiler, "--check", str(out_path)],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)


class TestSizingAndBindingSemantics(unittest.TestCase):
    def test_window_drops_self_referencing_responsive_and_auto_percent_dims(self) -> None:
        html = """
        <!DOCTYPE html>
        <html>
        <head>
        <style>
            body { width: 1280px; height: 800px; background: #ffffff; }
            .box { padding: 8px; }
            @media (max-width: 1024px) {
                body { width: 100%; height: auto; background: #0f172a; }
                .box { padding: 4px; }
            }
        </style>
        </head>
        <body><div class="box"><p>Hi</p></div></body>
        </html>
        """
        result = compile_html(html)
        wprops = {p.name: str(p.value) for p in result.slint_doc.properties}
        self.assertNotIn("width", wprops)
        self.assertNotIn("height", wprops)
        self.assertEqual(wprops["preferred-width"], "1280px")
        self.assertEqual(wprops["preferred-height"], "800px")
        self.assertNotIn("root.width", wprops["preferred-width"])
        self.assertNotIn("auto", wprops["preferred-height"])
        self.assertEqual(
            wprops["background"], "root.width <= 1024px ? #0f172a : #ffffff"
        )
        self.assertTrue(
            any("window dimensions" in d.message for d in result.diagnostics)
        )
        # Responsive root body layout is decoupled from Window layoutinfo to avoid loops.
        root_body = result.slint_doc.children[0]
        rb_props = {p.name: str(p.value) for p in root_body.properties}
        self.assertEqual(rb_props.get("x"), "0px")
        self.assertEqual(rb_props.get("y"), "0px")
        self.assertEqual(rb_props.get("width"), "100%")
        self.assertEqual(rb_props.get("height"), "100%")

    def test_window_preserves_explicit_min_max_and_skips_viewport_units(self) -> None:
        html = """
        <!DOCTYPE html>
        <html>
        <head>
        <style>
            body {
                width: 100vw;
                height: 100vh;
                min-width: 320px;
                max-width: 1440px;
                min-height: 240px;
            }
        </style>
        </head>
        <body><p>Hi</p></body>
        </html>
        """
        result = compile_html(html)
        wprops = {p.name: str(p.value) for p in result.slint_doc.properties}
        self.assertNotIn("width", wprops)
        self.assertNotIn("height", wprops)
        self.assertNotIn("preferred-width", wprops)
        self.assertNotIn("preferred-height", wprops)
        self.assertEqual(wprops["min-width"], "320px")
        self.assertEqual(wprops["max-width"], "1440px")
        self.assertEqual(wprops["min-height"], "240px")

    def test_scrollbar_color_inherits_but_scrollbar_width_does_not(self) -> None:
        html = """
        <style>
            .outer {
                overflow-y: auto;
                scrollbar-color: #2563eb #e2e8f0;
                scrollbar-width: none;
            }
            .inner {
                overflow-y: auto;
            }
            .inner-explicit {
                overflow-y: auto;
                scrollbar-width: inherit;
            }
        </style>
        <div class="outer">
            <div class="inner"><p>A</p></div>
            <div class="inner-explicit"><p>B</p></div>
        </div>
        """
        result = compile_html(html)
        scrolls = [
            n
            for n in _walk_slint_nodes(result.slint_doc.children)
            if n.element == "WebScrollView"
        ]
        self.assertEqual(len(scrolls), 3)
        outer_p = {p.name: p.value for p in scrolls[0].properties}
        inner_p = {p.name: p.value for p in scrolls[1].properties}
        explicit_p = {p.name: p.value for p in scrolls[2].properties}

        # outer has scrollbar-width: none and scrollbar-color
        self.assertEqual(outer_p["vertical-scrollbar-policy"], "ScrollBarPolicy.always-off")
        self.assertEqual(outer_p["scrollbar-thumb-color"], "#2563eb")
        self.assertEqual(outer_p["scrollbar-track-color"], "#e2e8f0")

        # inner inherits scrollbar-color, NOT scrollbar-width (omits default as-needed policy)
        self.assertNotIn("vertical-scrollbar-policy", inner_p)
        self.assertEqual(inner_p["scrollbar-thumb-color"], "#2563eb")
        self.assertEqual(inner_p["scrollbar-track-color"], "#e2e8f0")

        # inner-explicit opts into scrollbar-width: inherit
        self.assertEqual(explicit_p["vertical-scrollbar-policy"], "ScrollBarPolicy.always-off")

    def test_no_literal_auto_and_compatible_ternary_types(self) -> None:
        html = """
        <style>
            .panel { width: 240px; height: auto; top: auto; }
            .responsive-full { padding: 8px; }
            @media (max-width: 768px) {
                .panel { width: 100%; height: 200px; }
                .responsive-full { width: 100%; }
            }
        </style>
        <div class="panel"><span>Panel</span></div>
        <div class="responsive-full"><span>Full</span></div>
        """
        result = compile_html(html)
        nodes = _walk_slint_nodes(result.slint_doc.children)
        for node in nodes:
            for p in node.properties:
                if isinstance(p.value, str):
                    self.assertNotEqual(p.value.strip(), "auto")
                    if "?" in p.value:
                        self.assertNotIn("%", p.value)
        self.assertTrue(
            any(
                p.name == "width" and p.value == "root.width <= 768px ? parent.width : 240px"
                for n in nodes
                for p in n.properties
            )
        )
        self.assertTrue(
            any(
                p.name == "horizontal-stretch" and p.value == "root.width <= 768px ? 1 : 0"
                for n in nodes
                for p in n.properties
            )
        )

    def test_conflicting_dimensions_and_circular_layout_children(self) -> None:
        html = """
        <style>
            .search { width: 240px; min-width: 180px; height: 36px; max-height: 48px; }
            .bar { width: 100%; height: 8px; }
            .row { display: flex; flex-direction: row; }
        </style>
        <div class="row">
            <input class="search" type="search" />
            <progress class="bar" value="0.5"></progress>
        </div>
        """
        result = compile_html(html)
        nodes = _walk_slint_nodes(result.slint_doc.children)
        line_edit = next(n for n in nodes if n.element == "LineEdit")
        le_props = {p.name for p in line_edit.properties}
        self.assertNotIn("width", le_props)
        self.assertIn("preferred-width", le_props)
        self.assertIn("min-width", le_props)
        self.assertNotIn("height", le_props)
        self.assertIn("preferred-height", le_props)
        self.assertIn("max-height", le_props)

        prog = next(n for n in nodes if n.element == "ProgressIndicator")
        p_props = {p.name: p.value for p in prog.properties}
        self.assertNotIn("width", p_props)
        self.assertEqual(p_props.get("horizontal-stretch"), "1")

    def test_content_width_and_redundant_wrap_removed(self) -> None:
        html = """
        <style>
            .scroll { overflow-x: hidden; overflow-y: auto; max-height: 200px; }
            .nowrap-span { white-space: nowrap; }
            .nowrap-p { white-space: nowrap; }
        </style>
        <div class="scroll">
            <span class="nowrap-span">2m ago</span>
            <p class="nowrap-p">Single line</p>
        </div>
        """
        result = compile_html(html)
        nodes = _walk_slint_nodes(result.slint_doc.children)
        scroll = next(n for n in nodes if n.element == "WebScrollView")
        scroll_props = {p.name: p.value for p in scroll.properties}
        self.assertEqual(scroll_props.get("content-width"), "self.visible-width")
        self.assertEqual(
            scroll_props.get("horizontal-scrollbar-policy"),
            "ScrollBarPolicy.always-off",
        )
        # Default ScrollBarPolicy.as-needed is omitted on WebScrollView.
        self.assertNotIn("vertical-scrollbar-policy", scroll_props)
        self.assertNotIn("viewport-width", scroll_props)
        for text_node in (n for n in nodes if n.element == "Text"):
            self.assertFalse(any(p.name == "wrap" for p in text_node.properties))

    def test_example_index_has_no_sizing_or_binding_defects(self) -> None:
        result = compile_file(EXAMPLE_HTML)
        wprops = {p.name: str(p.value) for p in result.slint_doc.properties}
        # Window uses preferred-width/preferred-height (resizable) and never fixes width/height.
        self.assertNotIn("width", wprops)
        self.assertNotIn("height", wprops)
        self.assertEqual(wprops.get("preferred-width"), "1280px")
        self.assertEqual(wprops.get("preferred-height"), "800px")
        # Responsive root body layout is decoupled from Window layoutinfo.
        root_body = result.slint_doc.children[0]
        rb_props = {p.name: str(p.value) for p in root_body.properties}
        self.assertEqual(rb_props.get("x"), "0px")
        self.assertEqual(rb_props.get("y"), "0px")
        self.assertEqual(rb_props.get("width"), "100%")
        self.assertEqual(rb_props.get("height"), "100%")
        # Window properties must never self-reference root.width/height or use auto/%
        for p in result.slint_doc.properties:
            if p.name in ("width", "height", "preferred-width", "preferred-height"):
                val = str(p.value)
                self.assertNotIn("root.width", val)
                self.assertNotIn("root.height", val)
                self.assertNotEqual(val, "auto")
                self.assertFalse(val.endswith("%"))

        all_nodes = _walk_slint_nodes(result.slint_doc.children)
        for node in all_nodes:
            pnames = {p.name for p in node.properties}
            self.assertNotIn("viewport-width", pnames)
            self.assertNotIn("viewport-height", pnames)
            self.assertFalse("width" in pnames and ("min-width" in pnames or "max-width" in pnames))
            self.assertFalse("height" in pnames and ("min-height" in pnames or "max-height" in pnames))
            for p in node.properties:
                if isinstance(p.value, str):
                    self.assertNotEqual(p.value.strip(), "auto")
                    if "?" in p.value:
                        self.assertNotIn("%", p.value)
            if node.element in ("VerticalLayout", "HorizontalLayout", "GridLayout"):
                for child in node.children:
                    if isinstance(child, SlintNode):
                        for cp in child.properties:
                            if cp.name in ("width", "height") and isinstance(cp.value, str):
                                self.assertNotIn(cp.value, ("100%", "parent.width", "parent.height"))


class TestVisualFidelityAndLayoutSemantics(unittest.TestCase):
    def test_direct_text_inside_flex_container_and_default_row_direction(self) -> None:
        html = """
        <style>
            .mark {
                display: flex;
                align-items: center;
                justify-content: center;
                width: 34px;
                height: 34px;
                background: #2563eb;
                color: #ffffff;
                font-weight: 700;
            }
        </style>
        <div class="mark">P</div>
        """
        result = compile_html(html)
        nodes = _walk_slint_nodes(result.slint_doc.children)
        mark = next(
            n
            for n in nodes
            if n.element == "Rectangle"
            and any(p.name == "width" and p.value == "34px" for p in n.properties)
        )
        # display: flex defaults to row -> HorizontalLayout, with direct text preserved.
        self.assertEqual(mark.children[0].element, "HorizontalLayout")
        txt = next(n for n in _walk_slint_nodes(mark.children) if n.element == "Text")
        tprops = {p.name: p.value for p in txt.properties}
        self.assertEqual(tprops["text"], "P")
        self.assertEqual(tprops["color"], "#ffffff")
        self.assertEqual(tprops["font-weight"], "700")

    def test_nested_elements_inside_link_and_hover_cascade_precedence(self) -> None:
        html = """
        <style>
            .nav-link {
                display: flex;
                align-items: center;
                gap: 10px;
                padding: 8px 10px;
                border-radius: 8px;
                color: #475569;
            }
            .nav-link:hover {
                background: #f8fafc;
                color: #0f172a;
            }
            .nav-link.active {
                background: #eff6ff;
                color: #2563eb;
            }
            .dot {
                width: 6px;
                height: 6px;
                border-radius: 999px;
                background: #cbd5e1;
            }
        </style>
        <a class="nav-link active" href="#overview"><span class="dot"></span>Dashboard</a>
        <a class="nav-link" href="#revenue"><span class="dot"></span>Revenue</a>
        """
        result = compile_html(html)
        nodes = _walk_slint_nodes(result.slint_doc.children)
        # Both links preserve their nested dot Rectangle AND text label.
        dots = [
            n
            for n in nodes
            if n.element == "Rectangle"
            and any(p.name == "width" and p.value == "6px" for p in n.properties)
        ]
        self.assertEqual(len(dots), 2)
        self.assertIn('text: "Dashboard";', result.code)
        self.assertIn('text: "Revenue";', result.code)
        # Active link comes after :hover with equal specificity -> static #eff6ff, no hover override.
        active_rect = next(
            n
            for n in nodes
            if n.element == "Rectangle"
            and any(p.name == "background" and p.value == "#eff6ff" for p in n.properties)
        )
        self.assertIsNotNone(active_rect)
        # Inactive link binds hover background and hover text color via TouchArea id.
        self.assertIn(".has-hover ? #f8fafc : transparent;", result.code)
        self.assertIn(".has-hover ? #0f172a : #475569;", result.code)

    def test_column_auto_margin_spacer_and_compact_vertical_packing(self) -> None:
        html = """
        <style>
            .two-child {
                display: flex;
                flex-direction: column;
                gap: 16px;
                width: 240px;
            }
            .sidebar {
                display: flex;
                flex-direction: column;
                gap: 16px;
                width: 240px;
            }
            .footer { margin-top: auto; }
        </style>
        <aside class="two-child">
            <div class="top"><span>Top</span></div>
            <div class="footer"><span>Bottom</span></div>
        </aside>
        <aside class="sidebar">
            <div class="top"><span>Top</span></div>
            <div class="mid"><span>Middle</span></div>
            <div class="footer"><span>Bottom</span></div>
        </aside>
        """
        result = compile_html(html)
        # 2-child margin-top: auto collapses cleanly to alignment: space-between.
        self.assertIn("alignment: space-between;", result.code)
        # 3+ child column keeps explicit vertical-stretch spacer + non-growing siblings pinned to 0.
        self.assertIn("Rectangle { vertical-stretch: 1; }", result.code)
        self.assertIn("vertical-stretch: 0;", result.code)

    def test_positioned_overlay_shrinks_to_preferred_size(self) -> None:
        html = """
        <style>
            .card { position: relative; background: #2563eb; }
            .badge {
                position: absolute;
                top: 14px;
                right: 14px;
                padding: 3px 8px;
                border-radius: 999px;
                background: #ffffff2e;
                color: #ffffff;
                text-transform: uppercase;
            }
        </style>
        <div class="card">
            <span class="badge">Live</span>
            <p>Revenue</p>
        </div>
        """
        result = compile_html(html)
        nodes = _walk_slint_nodes(result.slint_doc.children)
        badge = next(
            n
            for n in nodes
            if n.element == "Rectangle"
            and any(p.name == "background" and p.value == "#ffffff2e" for p in n.properties)
        )
        bprops = {p.name: p.value for p in badge.properties}
        self.assertEqual(bprops.get("width"), "self.preferred-width")
        self.assertEqual(bprops.get("height"), "self.preferred-height")
        self.assertIn('text: "LIVE";', result.code)

    def test_list_style_none_structural_pseudos_and_shorthand_override(self) -> None:
        html = """
        <style>
            ul { list-style: none; padding: 0; margin: 0; }
            .row {
                display: flex;
                gap: 12px;
                padding: 12px 0;
                border-bottom: 1px solid #f1f5f9;
            }
            .row:first-child { padding-top: 2px; }
            .row:last-child { border-bottom: none; padding-bottom: 0; }
            .dot { width: 8px; height: 8px; margin-top: 6px; background: #059669; }
            .body { flex: 1; }
        </style>
        <ul>
            <li class="row"><span class="dot"></span><div class="body"><span>One</span></div></li>
            <li class="row"><span class="dot"></span><div class="body"><span>Two</span></div></li>
        </ul>
        """
        result = compile_html(html)
        # No bullet markers and no leaked 16px default padding-left.
        self.assertNotIn('Text { text: "•"; }', result.code)
        self.assertNotIn("padding-left: 16px;", result.code)
        # First child overrides padding-top; last child drops the bottom divider.
        self.assertIn("padding-top: 2px;", result.code)
        self.assertEqual(
            result.code.count("y: parent.height - 1px; width: 100%; height: 1px; background: #f1f5f9;"),
            1,
        )
        # Margin wrapper around fixed-size dot does not stretch horizontally.
        self.assertIn("horizontal-stretch: 0;", result.code)

    def test_progress_colors_normalization_and_table_cell_padding_borders(self) -> None:
        html = """
        <style>
            .bar {
                height: 8px;
                border-radius: 999px;
                background: #f1f5f9;
                accent-color: #2563eb;
            }
            .bar.warn::-webkit-progress-value { background: #d97706; }
            table { border-collapse: collapse; }
            th { padding: 0 12px 10px 0; border-bottom: 1px solid #e2e8f0; text-transform: uppercase; }
            td { padding: 12px 12px 12px 0; border-bottom: 1px solid #f1f5f9; }
            tbody tr:last-child td { border-bottom: none; }
            .pill { background: #ecfdf5; color: #059669; border-radius: 999px; padding: 2px 8px; }
        </style>
        <progress class="bar" value="45" max="100"></progress>
        <progress class="bar warn" value="87" max="100"></progress>
        <table>
            <thead><tr><th>Status</th></tr></thead>
            <tbody>
                <tr><td><span class="pill">Active</span></td></tr>
                <tr><td><span class="pill">Pending</span></td></tr>
            </tbody>
        </table>
        """
        result = compile_html(html)
        nodes = _walk_slint_nodes(result.slint_doc.children)
        bars = [n for n in nodes if n.element == "WebProgress"]
        self.assertEqual(len(bars), 2)
        b0 = {p.name: p.value for p in bars[0].properties}
        b1 = {p.name: p.value for p in bars[1].properties}
        self.assertEqual(b0["progress"], "0.45")
        # Default WebProgress fill-color (#2563eb) is omitted; non-default is preserved.
        self.assertNotIn("fill-color", b0)
        self.assertEqual(b1["progress"], "0.87")
        self.assertEqual(b1["fill-color"], "#d97706")

        # Table cell padding shorthand overrides default padding: 6px and applies side borders.
        self.assertNotIn("padding: 6px;", result.code)
        self.assertIn('text: "STATUS";', result.code)
        self.assertIn("background: #e2e8f0;", result.code)
        self.assertEqual(result.code.count("background: #f1f5f9;"), 3)  # 2 progress tracks + 1 non-last td divider

    def test_text_padding_without_surface_and_scroll_max_height(self) -> None:
        html = """
        <style>
            .label { padding: 0 10px 6px; font-size: 11px; text-transform: uppercase; }
            .scroll { max-height: 224px; overflow-y: auto; overflow-x: hidden; }
        </style>
        <span class="label">Overview</span>
        <div class="scroll"><p>Item 1</p><p>Item 2</p></div>
        """
        result = compile_html(html)
        self.assertIn("padding-left: 10px;", result.code)
        self.assertIn("padding-bottom: 6px;", result.code)
        self.assertIn('text: "OVERVIEW";', result.code)
        self.assertIn("max-height: 224px;", result.code)
        self.assertIn("preferred-height: min(self.natural-height, 224px);", result.code)
        self.assertNotIn("preferred-height: min(self.content-height", result.code)
        self.assertIn("vertical-stretch: 0;", result.code)
        self.assertNotIn(":= VerticalLayout", result.code)

    def test_overflow_auto_vs_scroll_policies_and_intrinsic_sizing(self) -> None:
        html = """
        <style>
            .auto-capped {
                max-height: 224px;
                overflow-y: auto;
                overflow-x: hidden;
                display: flex;
                flex-direction: column;
                gap: 14px;
                padding-right: 4px;
            }
            .painted-capped {
                background: #ffffff;
                max-height: 180px;
                overflow-y: auto;
                overflow-x: hidden;
            }
            .flex-scroll {
                flex: 1;
                overflow-y: auto;
            }
            .horiz-scroll {
                max-width: 320px;
                overflow-x: scroll;
                overflow-y: hidden;
                display: flex;
                flex-direction: row;
            }
        </style>
        <div class="auto-capped"><p>A</p><p>B</p></div>
        <div class="painted-capped"><p>C</p></div>
        <div class="flex-scroll"><p>D</p></div>
        <div class="horiz-scroll"><p>E</p><p>F</p></div>
        """
        result = compile_html(html)
        code = result.code

        # WebScrollView uses full viewport without stealing scrollbar gutter space,
        # and measures natural content size via content-box to avoid Flickable binding loops.
        self.assertIn("component WebScrollView {", code)
        self.assertIn("out property <length> natural-height: content-box.preferred-height;", code)
        self.assertNotIn("wheel-ta := TouchArea {\n        x: 0px;", code)
        self.assertNotIn("viewport := Rectangle {\n            x: 0px;", code)
        self.assertIn(
            "(root.vertical-scrollbar-policy == ScrollBarPolicy.always-on)", code
        )
        self.assertIn(
            "(root.vertical-scrollbar-policy == ScrollBarPolicy.as-needed && root.has-v-overflow)",
            code,
        )

        nodes = _walk_slint_nodes(result.slint_doc.children)
        scrolls = [n for n in nodes if n.element == "WebScrollView"]
        self.assertEqual(len(scrolls), 4)

        # 1. Unpainted max-height + overflow-y: auto + overflow-x: hidden
        s0 = {p.name: p.value for p in scrolls[0].properties}
        self.assertEqual(s0["horizontal-scrollbar-policy"], "ScrollBarPolicy.always-off")
        self.assertNotIn("vertical-scrollbar-policy", s0)
        self.assertEqual(s0["content-width"], "self.visible-width")
        self.assertEqual(s0["max-height"], "224px")
        self.assertEqual(s0["preferred-height"], "min(self.natural-height, 224px)")
        self.assertEqual(s0["vertical-stretch"], "0")
        inner_v0 = scrolls[0].children[0]
        v0_props = {p.name: p.value for p in inner_v0.properties}
        self.assertEqual(v0_props["spacing"], "14px")
        self.assertEqual(v0_props["padding-right"], "4px")

        # 2. Painted max-height + overflow-y: auto propagates intrinsic sizing to inner WebScrollView
        s1 = {p.name: p.value for p in scrolls[1].properties}
        self.assertEqual(s1["max-height"], "180px")
        self.assertEqual(s1["preferred-height"], "min(self.natural-height, 180px)")
        self.assertEqual(s1["vertical-stretch"], "0")

        # 3. flex: 1 + overflow-y: auto relies on WebScrollView's default vertical-stretch: 1
        # and does not clamp preferred-height or emit redundant as-needed policy.
        s2 = {p.name: p.value for p in scrolls[2].properties}
        self.assertNotIn("vertical-stretch", s2)
        self.assertEqual(s2["horizontal-scrollbar-policy"], "ScrollBarPolicy.always-off")
        self.assertNotIn("vertical-scrollbar-policy", s2)
        self.assertNotIn("preferred-height", s2)

        # 4. Horizontal overflow-x: scroll + overflow-y: hidden + max-width
        s3 = {p.name: p.value for p in scrolls[3].properties}
        self.assertEqual(s3["horizontal-scrollbar-policy"], "ScrollBarPolicy.always-on")
        self.assertEqual(s3["vertical-scrollbar-policy"], "ScrollBarPolicy.always-off")
        self.assertEqual(s3["vertical-scrolling-enabled"], "false")
        self.assertEqual(s3["content-height"], "self.visible-height")
        self.assertEqual(s3["max-width"], "320px")
        self.assertEqual(s3["preferred-width"], "min(self.natural-width, 320px)")
        self.assertEqual(s3["horizontal-stretch"], "0")
        self.assertEqual(s3["preferred-height"], "self.natural-height")
        self.assertEqual(s3["vertical-stretch"], "0")

    def test_webscrollview_boundary_propagation_and_css_scrollbar_styling(self) -> None:
        html = """
        <style>
            .styled-scroll {
                overflow-y: auto;
                overflow-x: hidden;
                max-height: 150px;
                scrollbar-width: thin;
                scrollbar-color: #2563eb #e2e8f0;
            }
            .styled-scroll::-webkit-scrollbar {
                width: 8px;
            }
            .styled-scroll::-webkit-scrollbar-thumb {
                background: #1d4ed8;
                border-radius: 4px;
            }
            .styled-scroll::-webkit-scrollbar-thumb:hover {
                background: #1e40af;
            }
            .hidden-bar {
                overflow-y: auto;
                scrollbar-width: none;
            }
            .painted-scroll {
                background: #ffffff;
                max-height: 120px;
                overflow-y: auto;
            }
        </style>
        <div class="styled-scroll"><p>Row 1</p></div>
        <div class="hidden-bar"><p>Row 2</p></div>
        <div class="painted-scroll"><p>Row 3</p></div>
        """
        result = compile_html(html)
        code = result.code

        # WebScrollView wraps a clipping viewport inside wheel-ta (avoiding Flickable
        # boundary wheel-swallow) so rejected child wheel events bubble straight to the
        # parent scroll container, and clamps stale offsets on resize.
        self.assertNotIn("Flickable", code)
        self.assertIn("wheel-ta := TouchArea {", code)
        self.assertIn("viewport := Rectangle {", code)
        self.assertLess(code.index("wheel-ta := TouchArea {"), code.index("viewport := Rectangle {"))
        self.assertIn("changed v-max => {", code)
        self.assertIn("changed h-max => {", code)
        self.assertIn("in property <length> scrollbar-size: 6px;", code)
        self.assertIn("in property <brush> scrollbar-thumb-color: #94a3b899;", code)
        self.assertNotIn("preferred-width: 100%;\n    preferred-height: 100%;", code)

        nodes = _walk_slint_nodes(result.slint_doc.children)
        scrolls = [n for n in nodes if n.element == "WebScrollView"]
        self.assertEqual(len(scrolls), 3)

        s0 = {p.name: p.value for p in scrolls[0].properties}
        self.assertEqual(s0["scrollbar-size"], "8px")
        self.assertEqual(s0["scrollbar-track-color"], "#e2e8f0")
        self.assertEqual(s0["scrollbar-thumb-color"], "#1d4ed8")
        self.assertEqual(s0["scrollbar-thumb-hover-color"], "#1e40af")
        self.assertEqual(s0["scrollbar-radius"], "4px")
        self.assertEqual(s0["horizontal-scrolling-enabled"], "false")

        s1 = {p.name: p.value for p in scrolls[1].properties}
        self.assertEqual(s1["vertical-scrollbar-policy"], "ScrollBarPolicy.always-off")
        self.assertEqual(s1["horizontal-scrollbar-policy"], "ScrollBarPolicy.always-off")
        self.assertEqual(s1["horizontal-scrolling-enabled"], "false")
        self.assertNotIn("vertical-scrolling-enabled", s1)

        painted_rect = next(
            n
            for n in nodes
            if n.element == "Rectangle"
            and any(p.name == "background" and p.value == "#ffffff" for p in n.properties)
        )
        pr_props = {p.name: p.value for p in painted_rect.properties}
        self.assertTrue(
            str(pr_props.get("preferred-height", "")).endswith(".preferred-height")
        )


class TestRedundantPropertyElimination(unittest.TestCase):
    def test_native_element_defaults_and_non_defaults(self) -> None:
        html = """
        <style>
            .row { display: flex; align-items: flex-start; }
            .plain-text {
                white-space: nowrap;
                font-weight: 400;
                color: #000000;
                text-align: left;
            }
            .centered-text {
                vertical-align: middle;
                text-align: center;
            }
            .plain-box {
                background: transparent;
                border: 0px solid transparent;
                opacity: 1;
            }
        </style>
        <div class="row">
            <span class="plain-text">Top</span>
            <span class="centered-text">Center</span>
            <div class="plain-box"><span>Inner</span></div>
        </div>
        """
        result = compile_html(html)
        nodes = _walk_slint_nodes(result.slint_doc.children)
        plain_text = next(
            n
            for n in nodes
            if n.element == "Text"
            and any(p.name == "text" and p.value == "Top" for p in n.properties)
        )
        pt = {p.name: p.value for p in plain_text.properties}
        # Native Text omits guaranteed defaults (vertical-alignment: top, wrap: no-wrap).
        self.assertNotIn("vertical-alignment", pt)
        self.assertNotIn("wrap", pt)
        # Native Text preserves font-weight: 400 (default is 0), color (style-computed),
        # and explicit horizontal-alignment: left (default is start).
        self.assertEqual(pt.get("font-weight"), "400")
        self.assertEqual(pt.get("color"), "#000000")
        self.assertEqual(pt.get("horizontal-alignment"), "left")

        centered = next(
            n
            for n in nodes
            if n.element == "Text"
            and any(p.name == "text" and p.value == "Center" for p in n.properties)
        )
        cp = {p.name: p.value for p in centered.properties}
        self.assertEqual(cp.get("horizontal-alignment"), "center")

        # Empty-surface Rectangle drops background: transparent, border-width: 0px,
        # border-color: transparent, opacity: 1.
        for rect in (n for n in nodes if n.element == "Rectangle"):
            rp = {p.name: p.value for p in rect.properties}
            self.assertNotEqual(rp.get("background"), "transparent")
            self.assertNotIn("border-width", rp)
            self.assertNotIn("opacity", rp)

    def test_custom_component_defaults_vs_explicit_overrides(self) -> None:
        html = """
        <style>
            .sel-zero { padding: 0; border-width: 1px; border-color: #e2e8f0; }
            .sel-default { padding: 0 10px; border-width: 1px; border-color: #e2e8f0; }
            .inp-default { padding: 0 12px; color: #0f172a; background: #ffffff; }
            .inp-custom { padding: 6px 12px; color: #dc2626; background: #f8fafc; }
            .btn-default { padding: 0 14px; font-weight: 400; font-size: 14px; background: #2563eb; }
            .prog-default { background: #f1f5f9; border-width: 0; accent-color: #2563eb; }
            .prog-custom { background: #f1f5f9; border-width: 0; accent-color: #d97706; }
            .scroll-capped { overflow-y: auto; max-height: 120px; }
        </style>
        <select class="sel-zero"><option>A</option></select>
        <select class="sel-default"><option>B</option></select>
        <input class="inp-default" type="text" />
        <input class="inp-custom" type="text" />
        <button class="btn-default">Go</button>
        <progress class="prog-default" value="0.5"></progress>
        <progress class="prog-custom" value="0.5"></progress>
        <div class="scroll-capped"><p>Scroll</p></div>
        """
        result = compile_html(html)
        nodes = _walk_slint_nodes(result.slint_doc.children)

        selects = [n for n in nodes if n.element == "WebSelect"]
        s_zero = {p.name: p.value for p in selects[0].properties}
        s_def = {p.name: p.value for p in selects[1].properties}
        # WebSelect defaults pad-left/pad-right to 10px: explicit 0px overrides MUST survive!
        self.assertNotIn("pad-top", s_zero)
        self.assertNotIn("pad-bottom", s_zero)
        self.assertEqual(s_zero.get("pad-left"), "0px")
        self.assertEqual(s_zero.get("pad-right"), "0px")
        # Matching 0 10px drops all four pad-* properties.
        for side in ("pad-top", "pad-right", "pad-bottom", "pad-left"):
            self.assertNotIn(side, s_def)

        inputs = [n for n in nodes if n.element == "WebTextInput"]
        i_def = {p.name: p.value for p in inputs[0].properties}
        i_cus = {p.name: p.value for p in inputs[1].properties}
        self.assertNotIn("pad-top", i_def)
        self.assertNotIn("pad-bottom", i_def)
        self.assertNotIn("text-color", i_def)
        self.assertNotIn("normal-background", i_def)
        self.assertEqual(i_def.get("pad-left"), "12px")
        self.assertEqual(i_cus.get("pad-top"), "6px")
        self.assertEqual(i_cus.get("text-color"), "#dc2626")
        self.assertEqual(i_cus.get("normal-background"), "#f8fafc")

        btn = {p.name: p.value for p in next(n for n in nodes if n.element == "WebButton").properties}
        self.assertNotIn("pad-top", btn)
        self.assertNotIn("pad-bottom", btn)
        self.assertNotIn("font-weight", btn)
        self.assertNotIn("font-size", btn)
        self.assertEqual(btn.get("pad-left"), "14px")

        progs = [n for n in nodes if n.element == "WebProgress"]
        p_def = {p.name: p.value for p in progs[0].properties}
        p_cus = {p.name: p.value for p in progs[1].properties}
        self.assertNotIn("border-width", p_def)
        self.assertNotIn("fill-color", p_def)
        self.assertNotIn("border-width", p_cus)
        self.assertEqual(p_cus.get("fill-color"), "#d97706")

        scroll = {p.name: p.value for p in next(n for n in nodes if n.element == "WebScrollView").properties}
        # WebScrollView defaults vertical-stretch to 1: explicit 0 MUST survive!
        self.assertEqual(scroll.get("vertical-stretch"), "0")
        self.assertNotIn("vertical-scrollbar-policy", scroll)

    def test_guards_preserve_shadows_responsive_root_and_dividers(self) -> None:
        html = """
        <style>
            .shadow-rect {
                background: transparent;
                box-shadow: 0 2px 8px #00000022;
            }
            .shadow-btn {
                background: #2563eb;
                border-width: 0px;
                box-shadow: 0 1px 2px #2563eb33;
            }
            .divider {
                border-bottom: 1px solid #e2e8f0;
                background: #ffffff;
            }
            .resp {
                background: #ffffff;
            }
            @media (max-width: 768px) {
                .resp {
                    background: transparent;
                }
            }
        </style>
        <div class="shadow-rect"><span>Sh</span></div>
        <button class="shadow-btn">Act</button>
        <div class="divider"><span>Div</span></div>
        <div class="resp"><span>R</span></div>
        """
        result = compile_html(html)
        nodes = _walk_slint_nodes(result.slint_doc.children)

        # Responsive root layout keeps decoupling bindings.
        root_body = result.slint_doc.children[0]
        rb = {p.name: p.value for p in root_body.properties}
        self.assertEqual(rb.get("x"), "0px")
        self.assertEqual(rb.get("y"), "0px")
        self.assertEqual(rb.get("width"), "100%")
        self.assertEqual(rb.get("height"), "100%")

        # Drop-shadow shape guard keeps background: transparent on Rectangle
        # and border-width: 0px on WebButton.
        shadow_rect = next(
            n
            for n in nodes
            if n.element == "Rectangle"
            and any(p.name == "drop-shadow-blur" and p.value == "8px" for p in n.properties)
        )
        self.assertTrue(
            any(p.name == "background" and p.value == "transparent" for p in shadow_rect.properties)
        )
        shadow_btn = next(n for n in nodes if n.element == "WebButton")
        self.assertTrue(
            any(p.name == "border-width" and p.value == "0px" for p in shadow_btn.properties)
        )

        # Side-border divider Rectangle keeps width: 100%; height: 1px; pair.
        divider = next(
            n
            for n in nodes
            if n.element == "Rectangle"
            and any(p.name == "height" and p.value == "1px" for p in n.properties)
            and any(p.name == "background" and p.value == "#e2e8f0" for p in n.properties)
        )
        self.assertTrue(
            any(p.name == "width" and p.value == "100%" for p in divider.properties)
        )

        # Responsive ternary referencing default value (transparent) is never stripped.
        self.assertTrue(
            any(
                p.name == "background"
                and p.value == "root.width <= 768px ? transparent : #ffffff"
                for n in nodes
                for p in n.properties
            )
        )

    def test_std_widgets_are_not_stripped(self) -> None:
        html = """
        <button>Plain</button>
        <input type="text" placeholder="" />
        <select><option>One</option></select>
        """
        result = compile_html(html)
        nodes = _walk_slint_nodes(result.slint_doc.children)
        line_edit = next(n for n in nodes if n.element == "LineEdit")
        self.assertTrue(
            any(p.name == "placeholder-text" and p.value == "" for p in line_edit.properties)
        )


class TestNativeFlexboxLayout(unittest.TestCase):
    def test_selection_policy_flexbox_vs_box_layouts(self) -> None:
        html = """
        <style>
            .simple-row { display: flex; gap: 8px; align-items: center; }
            .simple-col { display: flex; flex-direction: column; }
            .plain-block { padding: 4px; }
            .wrapped { display: flex; flex-wrap: wrap; }
            .wrap-rev { display: flex; flex-wrap: wrap-reverse; }
            .row-rev { display: flex; flex-direction: row-reverse; }
            .col-rev { display: flex; flex-direction: column-reverse; }
            .align-cont { display: flex; flex-wrap: wrap; align-content: center; }
            .diff-gaps { display: flex; row-gap: 4px; column-gap: 12px; }
            .resp-dir { display: flex; flex-direction: row; }
            @media (max-width: 600px) {
                .resp-dir { flex-direction: column; }
            }
        </style>
        <div class="simple-row"><span>A</span></div>
        <div class="simple-col"><span>B</span></div>
        <div class="plain-block"><span>C</span></div>
        <div class="wrapped"><span>D</span></div>
        <div class="wrap-rev"><span>E</span></div>
        <div class="row-rev"><span>F</span></div>
        <div class="col-rev"><span>G</span></div>
        <div class="align-cont"><span>H</span></div>
        <div class="diff-gaps"><span>I</span></div>
        <div class="resp-dir"><span>J</span></div>
        """
        result = compile_html(html)
        nodes = _walk_slint_nodes(result.slint_doc.children)
        top_layouts = [n for n in result.slint_doc.children[0].children if isinstance(n, SlintNode)]
        self.assertEqual(top_layouts[0].element, "HorizontalLayout")
        self.assertEqual(top_layouts[1].element, "VerticalLayout")
        self.assertEqual(top_layouts[2].element, "VerticalLayout")
        for idx in range(3, 10):
            self.assertEqual(top_layouts[idx].element, "FlexboxLayout", f"child {idx} expected FlexboxLayout")

        # Verify flex-wrap polarity and redundant-default elimination on FlexboxLayout.
        w_props = {p.name: p.value for p in top_layouts[3].properties}
        self.assertNotIn("flex-wrap", w_props)  # Slint FlexboxLayout defaults to wrap
        self.assertNotIn("flex-direction", w_props)  # defaults to row
        self.assertNotIn("alignment", w_props)  # defaults to start
        wr_props = {p.name: p.value for p in top_layouts[4].properties}
        self.assertEqual(wr_props.get("flex-wrap"), "wrap-reverse")
        rr_props = {p.name: p.value for p in top_layouts[5].properties}
        self.assertEqual(rr_props.get("flex-direction"), "row-reverse")
        self.assertEqual(rr_props.get("flex-wrap"), "no-wrap")  # CSS default preserved
        ac_props = {p.name: p.value for p in top_layouts[7].properties}
        self.assertEqual(ac_props.get("cross-axis-line-alignment"), "center")
        dg_props = {p.name: p.value for p in top_layouts[8].properties}
        self.assertEqual(dg_props.get("spacing-vertical"), "4px")
        self.assertEqual(dg_props.get("spacing-horizontal"), "12px")
        rd_props = {p.name: p.value for p in top_layouts[9].properties}
        self.assertEqual(rd_props.get("flex-direction"), "root.width <= 600px ? column : row")
        # Ensure child defaults are stripped cleanly
        for n in nodes:
            np = {p.name: p.value for p in n.properties}
            self.assertNotEqual(np.get("cross-axis-self-alignment"), "auto")
            self.assertNotEqual(np.get("layout-order"), "0")

    def test_flex_flow_shorthands_basis_shrink_inline_flex_and_baseline(self) -> None:
        html = """
        <style>
            .flow { display: flex; flex-flow: row-reverse wrap; }
            .init { flex: initial; }
            .auto { flex: auto; }
            .none { flex: none; }
            .grow-pct { flex: 1 0 40%; }
            .fixed-shrink0 { flex: 0 0 120px; }
            .custom-shrink { flex: 0 3 80px; }
            .inl { display: inline-flex; }
            .base-row { display: flex; align-items: baseline; }
            .self-base { align-self: baseline; }
            .nonwrap-ac { display: flex; flex-direction: row-reverse; align-content: center; }
        </style>
        <div class="flow">
            <div class="init"><span>I</span></div>
            <div class="auto"><span>A</span></div>
            <div class="none"><span>N</span></div>
            <div class="grow-pct"><span>G</span></div>
            <div class="fixed-shrink0"><span>F</span></div>
            <div class="custom-shrink"><span>C</span></div>
            <div class="inl"><span>In</span></div>
        </div>
        <div class="base-row">
            <span class="self-base">B</span>
        </div>
        <div class="nonwrap-ac"><span>W</span></div>
        """
        result = compile_html(html)
        flow = next(
            n for n in result.slint_doc.children[0].children
            if isinstance(n, SlintNode) and n.element == "FlexboxLayout"
        )
        fp = {p.name: p.value for p in flow.properties}
        self.assertEqual(fp.get("flex-direction"), "row-reverse")
        self.assertNotIn("flex-wrap", fp)  # wrap is FlexboxLayout default
        self.assertEqual(fp.get("alignment"), "stretch")  # items grow

        children = [c for c in flow.children if isinstance(c, SlintNode)]
        grow_pct = {p.name: p.value for p in children[3].properties}
        self.assertEqual(grow_pct.get("horizontal-stretch"), "1")
        self.assertEqual(grow_pct.get("min-width"), "40%")
        fixed_s0 = {p.name: p.value for p in children[4].properties}
        self.assertEqual(fixed_s0.get("preferred-width"), "120px")
        self.assertEqual(fixed_s0.get("min-width"), "120px")
        inl = {p.name: p.value for p in children[6].properties}
        self.assertEqual(inl.get("horizontal-stretch"), "0")

        msgs = [d.message for d in result.diagnostics]
        self.assertTrue(any("flex-shrink (3)" in m for m in msgs))
        self.assertTrue(any("align-items: baseline" in m for m in msgs))
        self.assertTrue(any("align-self: baseline" in m for m in msgs))
        self.assertTrue(any("align-content on non-wrapping" in m for m in msgs))

    def test_conditional_growth_margin_clear_responsive_order_and_margin_hoisting(self) -> None:
        html = """
        <style>
            .bar { display: flex; flex-direction: row; gap: 12px; }
            .a { width: 100px; }
            .b { margin-left: auto; width: 80px; }
            .act { display: flex; flex-wrap: nowrap; gap: 8px; }
            .inp { preferred-width: 200px; }
            .btn { width: 90px; }
            .ord { display: flex; }
            .ord-item { order: 1; align-self: flex-end; margin-top: 6px; background: #fff; }
            @media (max-width: 768px) {
                .b { margin-left: 0; }
                .act { flex-wrap: wrap; }
                .inp { flex: 1; }
                .ord-item { order: 3; align-self: center; }
            }
        </style>
        <div class="bar">
            <div class="a"><span>A</span></div>
            <div class="b"><span>B</span></div>
        </div>
        <div class="act">
            <input class="inp" type="text" />
            <button class="btn">Ok</button>
        </div>
        <div class="ord">
            <div class="ord-item"><span>O</span></div>
        </div>
        """
        result = compile_html(html)
        top = [c for c in result.slint_doc.children[0].children if isinstance(c, SlintNode)]
        bar_p = {p.name: p.value for p in top[0].properties}
        self.assertEqual(bar_p.get("alignment"), "root.width <= 768px ? start : space-between")

        act = top[1]
        self.assertEqual(act.element, "FlexboxLayout")
        act_p = {p.name: p.value for p in act.properties}
        self.assertEqual(act_p.get("flex-wrap"), "root.width <= 768px ? wrap : no-wrap")
        # Avoid Taffy all-zero-stretch fallback on desktop when growth is conditional.
        self.assertEqual(act_p.get("alignment"), "root.width <= 768px ? stretch : start")

        # Margin wrapper + painted Rectangle hoist layout-order and cross-axis-self-alignment.
        ord_cell = [c for c in top[2].children if isinstance(c, SlintNode)][0]
        ord_p = {p.name: p.value for p in ord_cell.properties}
        self.assertEqual(ord_p.get("layout-order"), "root.width <= 768px ? 3 : 1")
        self.assertEqual(ord_p.get("cross-axis-self-alignment"), "root.width <= 768px ? center : end")

    def test_grid_fallback_for_direction_flipping_container_with_wrapping_child(self) -> None:
        html = """
        <style>
            .tb { display: flex; flex-direction: row; align-items: center; gap: 16px; }
            .acts { display: flex; margin-left: auto; gap: 8px; }
            @media (max-width: 768px) {
                .tb { flex-direction: column; align-items: flex-start; }
                .acts { margin-left: 0; width: 100%; flex-wrap: wrap; }
            }
        </style>
        <header class="tb">
            <div><span>Title</span></div>
            <div class="acts"><button>A</button><button>B</button></div>
        </header>
        """
        result = compile_html(html)
        header = result.slint_doc.children[0].children[0]
        self.assertEqual(header.element, "GridLayout")
        self.assertTrue(any(n.element == "FlexboxLayout" for n in _walk_slint_nodes(header.children)))
        self.assertTrue(
            any("lowered to GridLayout" in d.message and d.level == "info" for d in result.diagnostics)
        )

        # Also verify PulseUI example uses FlexboxLayout for .toolbar-actions and GridLayout for .toolbar.
        dash = compile_file(EXAMPLE_HTML)
        dash_nodes = _walk_slint_nodes(dash.slint_doc.children)
        flex_nodes = [n for n in dash_nodes if n.element == "FlexboxLayout"]
        self.assertEqual(len(flex_nodes), 1)
        fp = {p.name: p.value for p in flex_nodes[0].properties}
        self.assertEqual(fp.get("flex-wrap"), "root.width <= 768px ? wrap : no-wrap")
        self.assertIn(fp.get("alignment"), (None, "start", "root.width <= 768px ? stretch : start"))


class TestCSSGridSizingAndTracks(unittest.TestCase):
    def test_equal_fr_tracks_and_normalized_ratios(self) -> None:
        html = """
        <style>
            .equal { display: grid; grid-template-columns: repeat(4, 1fr); gap: 16px; }
            .ratio { display: grid; grid-template-columns: 1.55fr 1fr; }
            .triple { display: grid; grid-template-columns: 1fr 2fr 3fr; }
        </style>
        <div class="equal"><div>A</div><div>B</div><div>C</div><div>D</div></div>
        <div class="ratio"><div>Left</div><div>Right</div></div>
        <div class="triple"><div>1</div><div>2</div><div>3</div></div>
        """
        result = compile_html(html)
        grids = [n for n in _walk_slint_nodes(result.slint_doc.children) if n.element == "GridLayout"]
        self.assertEqual(len(grids), 3)

        for cell in grids[0].children:
            p = {prop.name: prop.value for prop in cell.properties}
            self.assertEqual(p.get("min-width"), "0px")
            self.assertEqual(p.get("preferred-width"), "0px")
            self.assertEqual(p.get("horizontal-stretch"), "1")

        r0 = {prop.name: prop.value for prop in grids[1].children[0].properties}
        r1 = {prop.name: prop.value for prop in grids[1].children[1].properties}
        self.assertEqual(r0.get("horizontal-stretch"), "1")
        self.assertAlmostEqual(float(r1["horizontal-stretch"]), 1.0 / 1.55, places=5)
        self.assertEqual(r0.get("min-width"), "0px")
        self.assertEqual(r1.get("preferred-width"), "0px")

        t_stretches = [
            float({prop.name: prop.value for prop in c.properties}["horizontal-stretch"])
            for c in grids[2].children
        ]
        self.assertAlmostEqual(t_stretches[0], 1.0 / 3.0, places=5)
        self.assertAlmostEqual(t_stretches[1], 2.0 / 3.0, places=5)
        self.assertAlmostEqual(t_stretches[2], 1.0, places=5)

    def test_minmax_fit_content_keywords_percent_and_rem_normalization(self) -> None:
        html = """
        <style>
            .g1 {
                display: grid;
                grid-template-columns: minmax(0, 1fr) minmax(10rem, 1fr) minmax(100px, 240px);
            }
            .g2 {
                display: grid;
                grid-template-columns: auto min-content max-content 25%;
            }
        </style>
        <div class="g1"><div>A</div><div>B</div><div>C</div></div>
        <div class="g2"><div>Auto</div><div>Min</div><div>Max</div><div>Pct</div></div>
        """
        result = compile_html(html)
        grids = [n for n in _walk_slint_nodes(result.slint_doc.children) if n.element == "GridLayout"]
        g1c = [{prop.name: prop.value for prop in c.properties} for c in grids[0].children]
        self.assertEqual(g1c[0].get("min-width"), "0px")
        self.assertEqual(g1c[0].get("preferred-width"), "0px")
        self.assertEqual(g1c[0].get("horizontal-stretch"), "1")
        self.assertEqual(g1c[1].get("min-width"), "160px")
        self.assertEqual(g1c[1].get("preferred-width"), "160px")
        self.assertEqual(g1c[2].get("min-width"), "100px")
        self.assertEqual(g1c[2].get("max-width"), "240px")
        self.assertEqual(g1c[2].get("preferred-width"), "240px")
        self.assertEqual(g1c[2].get("horizontal-stretch"), "0")

        g2c = [{prop.name: prop.value for prop in c.properties} for c in grids[1].children]
        self.assertNotIn("horizontal-stretch", g2c[0])
        self.assertEqual(g2c[1].get("preferred-width"), "0px")
        self.assertEqual(g2c[1].get("horizontal-stretch"), "0")
        self.assertEqual(g2c[2].get("horizontal-stretch"), "0")
        self.assertEqual(g2c[3].get("width"), "25%")
        self.assertEqual(g2c[3].get("horizontal-stretch"), "0")
        self.assertNotIn("min-width", g2c[3])
        self.assertNotIn("max-width", g2c[3])

    def test_auto_tracks_auto_flow_gaps_and_negative_row_lines(self) -> None:
        html = """
        <style>
            .colflow {
                display: grid;
                grid-template-rows: 40px 40px;
                grid-auto-flow: column;
                grid-auto-columns: 120px;
                grid-row-gap: 6px;
                grid-column-gap: 12px;
            }
            .dense {
                display: grid;
                grid-template-columns: repeat(3, 1fr);
                grid-auto-flow: row dense;
                grid-auto-rows: 50px;
            }
            .span2 { grid-column: span 2; }
            .tall { grid-row: 1 / -1; }
        </style>
        <div class="colflow"><div>1</div><div>2</div><div>3</div></div>
        <div class="dense"><div>A</div><div class="span2">B</div><div>C</div></div>
        """
        result = compile_html(html)
        grids = [n for n in _walk_slint_nodes(result.slint_doc.children) if n.element == "GridLayout"]
        gp0 = {p.name: p.value for p in grids[0].properties}
        self.assertEqual(gp0.get("spacing-vertical"), "6px")
        self.assertEqual(gp0.get("spacing-horizontal"), "12px")

        c0 = [{p.name: p.value for p in c.properties} for c in grids[0].children]
        self.assertEqual((c0[0]["row"], c0[0]["col"]), ("0", "0"))
        self.assertEqual((c0[1]["row"], c0[1]["col"]), ("1", "0"))
        self.assertEqual((c0[2]["row"], c0[2]["col"]), ("0", "1"))
        self.assertEqual(c0[2].get("width"), "120px")

        d = [{p.name: p.value for p in c.properties} for c in grids[1].children]
        self.assertEqual((d[0]["row"], d[0]["col"]), ("0", "0"))
        self.assertEqual((d[1]["row"], d[1]["col"], d[1]["colspan"]), ("0", "1", "2"))
        # Dense packing backfills row 1 col 0 (no earlier gap in row 0).
        self.assertEqual((d[2]["row"], d[2]["col"]), ("1", "0"))
        self.assertEqual(d[2].get("height"), "50px")

    def test_responsive_grid_tracks_and_unsupported_grid_diagnostics(self) -> None:
        html = """
        <style>
            .layout {
                display: grid;
                grid-template-columns: 240px 1fr;
                justify-content: center;
                grid-template-areas: "side main";
            }
            .sub {
                display: grid;
                grid-template-columns: subgrid;
            }
            @media (max-width: 768px) {
                .layout { grid-template-columns: 1fr; }
            }
        </style>
        <div class="layout"><div>Sidebar</div><div>Main</div></div>
        <div class="sub"><div>X</div></div>
        """
        result = compile_html(html)
        grids = [n for n in _walk_slint_nodes(result.slint_doc.children) if n.element == "GridLayout"]
        lp = {p.name: p.value for p in grids[0].properties}
        self.assertNotIn("alignment", lp)

        side = {p.name: p.value for p in grids[0].children[0].properties}
        self.assertNotIn("width", side)
        self.assertEqual(side.get("min-width"), "root.width <= 768px ? 0px : 240px")
        self.assertEqual(side.get("max-width"), "root.width <= 768px ? root.width : 240px")
        self.assertEqual(side.get("preferred-width"), "root.width <= 768px ? 0px : 240px")
        self.assertEqual(side.get("horizontal-stretch"), "root.width <= 768px ? 1 : 0")

        msgs = [d.message for d in result.diagnostics]
        self.assertTrue(any("justify-content" in m for m in msgs))
        self.assertTrue(any("grid-template-areas" in m for m in msgs))
        self.assertTrue(any("subgrid" in m for m in msgs))

    def test_table_border_collapse_wrapping_and_fixed_layout(self) -> None:
        html = """
        <style>
            table { border-collapse: collapse; table-layout: fixed; }
            td.nowrap { white-space: nowrap; }
        </style>
        <table>
            <tbody>
                <tr><td>Northwind Labs</td><td class="nowrap">Two Words</td></tr>
            </tbody>
        </table>
        """
        result = compile_html(html)
        table = [n for n in _walk_slint_nodes(result.slint_doc.children) if n.element == "GridLayout"][0]
        tp = {p.name: p.value for p in table.properties}
        self.assertNotIn("spacing", tp)
        self.assertNotIn("spacing-horizontal", tp)
        self.assertNotIn("spacing-vertical", tp)

        row = table.children[0]
        c0, c1 = row.children[0], row.children[1]
        c0p = {p.name: p.value for p in c0.properties}
        self.assertEqual(c0p.get("min-width"), "0px")
        self.assertEqual(c0p.get("preferred-width"), "0px")
        self.assertEqual(c0p.get("horizontal-stretch"), "1")

        t0 = [n for n in _walk_slint_nodes([c0]) if n.element == "Text"][0]
        t1 = [n for n in _walk_slint_nodes([c1]) if n.element == "Text"][0]
        self.assertEqual({p.name: p.value for p in t0.properties}.get("wrap"), "word-wrap")
        self.assertNotIn("wrap", {p.name: p.value for p in t1.properties})


class TestIntrinsicSizingAndWindowConstraints(unittest.TestCase):
    def test_intrinsic_sizing_keywords_and_flex_basis(self) -> None:
        html = """
        <style>
            .minc { width: min-content; }
            .maxc { width: max-content; }
            .fit { width: fit-content; }
            .fitlen { width: fit-content(15rem); }
            .fitpct { width: fit-content(50%); }
            .badbound { min-width: min-content; max-width: max-content; }
            .row { display: flex; flex-direction: row; }
            .fb-min { flex-basis: min-content; }
            .fb-max { flex-basis: max-content; }
            .fb-fit { flex-basis: fit-content(220px); }
        </style>
        <div class="minc"><span>Hello World</span></div>
        <div class="maxc"><span>Keep Wide</span></div>
        <div class="fit"><span>Hug Me</span></div>
        <div class="fitlen"><span>Bounded</span></div>
        <div class="fitpct"><span>Percent Bound</span></div>
        <div class="badbound"><span>Bounds</span></div>
        <div class="row">
            <div class="fb-min"><span>A</span></div>
            <div class="fb-max"><span>B</span></div>
            <div class="fb-fit"><span>C</span></div>
        </div>
        """
        result = compile_html(html)
        all_nodes = _walk_slint_nodes(result.slint_doc.children)
        for node in all_nodes:
            for p in node.properties:
                if isinstance(p.value, str):
                    for kw in ("min-content", "max-content", "fit-content"):
                        self.assertNotIn(kw, p.value.lower(), f"leaked {kw} in {p.name}: {p.value}")

        top = result.slint_doc.children[0].children
        minc = {p.name: p.value for p in top[0].properties}
        maxc = {p.name: p.value for p in top[1].properties}
        fit = {p.name: p.value for p in top[2].properties}
        fitlen = {p.name: p.value for p in top[3].properties}
        fitpct = {p.name: p.value for p in top[4].properties}

        self.assertEqual(minc.get("preferred-width"), "0px")
        self.assertEqual(minc.get("horizontal-stretch"), "0")
        self.assertEqual(maxc.get("horizontal-stretch"), "0")
        self.assertEqual(fit.get("horizontal-stretch"), "0")
        self.assertEqual(fitlen.get("max-width"), "240px")
        self.assertEqual(fitlen.get("horizontal-stretch"), "0")
        self.assertEqual(fitpct.get("preferred-width"), "50%")
        self.assertEqual(fitpct.get("horizontal-stretch"), "0")

        row_children = [{p.name: p.value for p in c.properties} for c in top[6].children]
        self.assertEqual(row_children[0].get("preferred-width"), "0px")
        self.assertNotIn("preferred-width", row_children[1])
        self.assertEqual(row_children[2].get("max-width"), "220px")

        msgs = [d.message for d in result.diagnostics]
        self.assertTrue(any("max-content" in m for m in msgs))
        self.assertTrue(any("fit-content(50%)" in m for m in msgs))

    def test_image_intrinsic_attributes_and_object_fit(self) -> None:
        html = """
        <style>
            .cover { object-fit: cover; }
            .card-img { object-fit: contain; border-radius: 8px; }
        </style>
        <img class="cover" src="hero.png" width="320" height="180" alt="Hero" />
        <img class="card-img" src="thumb.png" width="80" height="60" alt="Thumb" />
        """
        result = compile_html(html)
        imgs = [n for n in _walk_slint_nodes(result.slint_doc.children) if n.element == "Image"]
        self.assertEqual(len(imgs), 2)
        p0 = {p.name: p.value for p in imgs[0].properties}
        self.assertEqual(p0.get("width"), "320px")
        self.assertEqual(p0.get("height"), "180px")
        self.assertEqual(p0.get("image-fit"), "cover")

        # Surface-wrapped image keeps width/height on outer Rectangle and image-fit on Image.
        rect = next(
            n for n in _walk_slint_nodes(result.slint_doc.children)
            if n.element == "Rectangle"
            and any(p.name == "border-radius" and p.value == "8px" for p in n.properties)
        )
        rp = {p.name: p.value for p in rect.properties}
        self.assertEqual(rp.get("width"), "80px")
        self.assertEqual(rp.get("height"), "60px")
        self.assertEqual({p.name: p.value for p in imgs[1].properties}.get("image-fit"), "contain")

    def test_percentage_height_definite_vs_indefinite_parent(self) -> None:
        html = """
        <style>
            .indef { padding: 4px; }
            .child-indef { height: 50%; background: #ef4444; }
            .def { height: 400px; }
            .child-def { height: 50%; background: #22c55e; }
        </style>
        <div class="indef"><div class="child-indef"></div></div>
        <div class="def"><div class="child-def"></div></div>
        """
        result = compile_html(html)
        rects = [n for n in _walk_slint_nodes(result.slint_doc.children) if n.element == "Rectangle"]
        r_indef = next(r for r in rects if any(p.value == "#ef4444" for p in r.properties))
        r_def = next(r for r in rects if any(p.value == "#22c55e" for p in r.properties))
        self.assertFalse(any(p.name == "height" for p in r_indef.properties))
        self.assertTrue(any(p.name == "height" and p.value == "50%" for p in r_def.properties))
        self.assertTrue(any("indefinite-height parent" in d.message for d in result.diagnostics))

    def test_content_box_adjusts_min_max_and_media_overrides(self) -> None:
        html = """
        <style>
            .box {
                box-sizing: content-box;
                width: 100px;
                min-width: 80px;
                max-width: 160px;
                padding: 10px 12px;
                border: 2px solid #000000;
            }
            @media (max-width: 600px) {
                .box { width: 90px; }
            }
        </style>
        <div class="box"><span>Content</span></div>
        """
        result = compile_html(html)
        box = next(
            n for n in _walk_slint_nodes(result.slint_doc.children)
            if n.element == "Rectangle"
        )
        bp = {p.name: p.value for p in box.properties}
        # Extra horizontal = 12 + 12 + 2 + 2 = 28px.
        self.assertEqual(bp.get("min-width"), "108px")
        self.assertEqual(bp.get("max-width"), "188px")
        self.assertEqual(bp.get("preferred-width"), "root.width <= 600px ? 118px : 128px")

    def test_grid_multipass_explicit_placement_definite_height_and_explicit_cell_width(self) -> None:
        html = """
        <style>
            .grid {
                display: grid;
                grid-template-columns: repeat(3, 1fr);
                grid-template-rows: 1fr;
                height: fit-content;
            }
            .explicit { grid-row: 1; grid-column: 1; }
            .fixed-cell { width: 120px; }
        </style>
        <div class="grid">
            <div><span>Auto1</span></div>
            <div class="explicit"><span>Pinned</span></div>
            <div class="fixed-cell"><span>Fixed</span></div>
        </div>
        """
        result = compile_html(html)
        grid = next(n for n in _walk_slint_nodes(result.slint_doc.children) if n.element == "GridLayout")
        c0, c1, c2 = [{p.name: p.value for p in c.properties} for c in grid.children]
        # Pass 1 pins item 1 ("Pinned") at (0, 0); auto items take (0, 1) and (0, 2) without colliding!
        self.assertEqual((c1["row"], c1["col"]), ("0", "0"))
        self.assertEqual((c0["row"], c0["col"]), ("0", "1"))
        self.assertEqual((c2["row"], c2["col"]), ("0", "2"))
        # height: fit-content is indefinite, so row 1fr must NOT collapse preferred-height to 0px.
        self.assertNotIn("preferred-height", c0)
        # Explicit fixed cell width must not be clobbered by min-width: 0px.
        self.assertEqual(c2.get("width"), "120px")
        self.assertNotIn("min-width", c2)

    def test_window_constraints_defaults_precedence_and_cli(self) -> None:
        from web_to_slint import WindowConstraints

        plain = "<html><head><title>Plain</title></head><body><p>Hi</p></body></html>"
        r_def = compile_html(plain)
        wp_def = {p.name: str(p.value) for p in r_def.slint_doc.properties}
        self.assertEqual(wp_def.get("min-width"), "320px")
        self.assertEqual(wp_def.get("min-height"), "240px")
        self.assertNotIn("max-width", wp_def)
        self.assertNotIn("max-height", wp_def)
        # Defaults never leak onto child components.
        for child in _walk_slint_nodes(r_def.slint_doc.children):
            cp = {p.name: p.value for p in child.properties}
            self.assertNotEqual(cp.get("min-width"), "320px")
            self.assertNotEqual(cp.get("min-height"), "240px")

        # Root CSS overrides defaults (priority 2 > priority 3).
        css_min = """
        <html>
        <head><style>body { min-width: 480px; max-width: 1200px; }</style></head>
        <body><p>CSS Min</p></body>
        </html>
        """
        wp_css = {p.name: str(p.value) for p in compile_html(css_min).slint_doc.properties}
        self.assertEqual(wp_css.get("min-width"), "480px")
        self.assertEqual(wp_css.get("min-height"), "240px")
        self.assertEqual(wp_css.get("max-width"), "1200px")

        # <html> root-level constraints act as fallback when <body> omits them.
        html_min = """
        <html>
        <head><style>html { min-width: 400px; } body { padding: 8px; }</style></head>
        <body><p>HTML Min</p></body>
        </html>
        """
        wp_html = {p.name: str(p.value) for p in compile_html(html_min).slint_doc.properties}
        self.assertEqual(wp_html.get("min-width"), "400px")
        self.assertEqual(wp_html.get("min-height"), "240px")

        # Default min-width is omitted with an info diagnostic when CSS max-width < 320px.
        narrow_max = """
        <html>
        <head><style>body { max-width: 260px; }</style></head>
        <body><p>Narrow</p></body>
        </html>
        """
        r_narrow = compile_html(narrow_max)
        wp_narrow = {p.name: str(p.value) for p in r_narrow.slint_doc.properties}
        self.assertNotIn("min-width", wp_narrow)
        self.assertEqual(wp_narrow.get("max-width"), "260px")
        self.assertEqual(wp_narrow.get("min-height"), "240px")
        self.assertTrue(
            any(d.level == "info" and "omitted default window min-width" in d.message for d in r_narrow.diagnostics)
        )

        # Explicit developer config beats CSS & defaults (priority 1 > 2 > 3).
        wc_over = WindowConstraints(min_width=200, min_height="150px", max_width="900px")
        wp_over = {
            p.name: str(p.value)
            for p in compile_html(css_min, window_constraints=wc_over).slint_doc.properties
        }
        self.assertEqual(wp_over.get("min-width"), "200px")
        self.assertEqual(wp_over.get("min-height"), "150px")
        self.assertEqual(wp_over.get("max-width"), "900px")

        # Explicit None disables a single constraint even when CSS sets it.
        wc_disable_one = WindowConstraints(min_width=None)
        wp_one = {
            p.name: str(p.value)
            for p in compile_html(css_min, window_constraints=wc_disable_one).slint_doc.properties
        }
        self.assertNotIn("min-width", wp_one)
        self.assertEqual(wp_one.get("min-height"), "240px")
        self.assertEqual(wp_one.get("max-width"), "1200px")

        # use_defaults=False keeps CSS constraints without default 320x240.
        wp_nodef = {
            p.name: str(p.value)
            for p in compile_html(
                css_min, window_constraints=WindowConstraints(use_defaults=False)
            ).slint_doc.properties
        }
        self.assertEqual(wp_nodef.get("min-width"), "480px")
        self.assertNotIn("min-height", wp_nodef)
        self.assertEqual(wp_nodef.get("max-width"), "1200px")

        # unconstrained() disables both defaults and CSS constraints.
        wp_un = {
            p.name: str(p.value)
            for p in compile_html(
                css_min, window_constraints=WindowConstraints.unconstrained()
            ).slint_doc.properties
        }
        for k in ("min-width", "min-height", "max-width", "max-height"):
            self.assertNotIn(k, wp_un)

        # min > max emits a warning diagnostic.
        bad = compile_html(
            plain, window_constraints=WindowConstraints(min_width=800, max_width=400)
        )
        self.assertTrue(
            any(d.level == "warning" and "exceeds max-width" in d.message for d in bad.diagnostics)
        )

        # CLI flags work for compact and unconstrained outputs.
        with tempfile.TemporaryDirectory() as tmp:
            html_p = Path(tmp) / "widget.html"
            out_p = Path(tmp) / "widget.slint"
            html_p.write_text(css_min, encoding="utf-8")
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "web_to_slint.cli",
                    str(html_p),
                    str(out_p),
                    "--min-width",
                    "180px",
                    "--min-height",
                    "none",
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=True,
            )
            txt = out_p.read_text(encoding="utf-8")
            self.assertIn("min-width: 180px;", txt)
            self.assertNotIn("min-height:", txt)


class TestReactiveIRAndSlintFoundation(unittest.TestCase):
    def test_shared_style_node_parity_and_dynamic_classes(self) -> None:
        css = """
            :root { --accent: #4f46e5; }
            .panel > .item { color: #334155; padding: 8px; }
            .panel > .item:first-child { font-weight: 700; }
            .panel > .item.active { color: var(--accent); background: #eef2ff; }
            .panel > .item:hover { background: #e0e7ff; }
            @media (max-width: 600px) {
                .panel > .item { padding: 4px; }
            }
        """
        html = """<!DOCTYPE html>
        <html><head><style>""" + css + """</style></head>
        <body><div class="panel">
            <div class="item">First</div>
            <div class="item">Second</div>
        </div></body></html>
        """
        html_ir = parse_html(html)

        active_flag = IRVarRefExpr("state", "isActive")
        ir_first = IRNode(
            tag="div",
            role="container",
            strategy=ConversionStrategy.COMPOSITE,
            attributes={"class": "item"},
            text="First",
            dynamic_classes=[(active_flag, ["active"])],
        )
        ir_second = IRNode(
            tag="div",
            role="container",
            strategy=ConversionStrategy.COMPOSITE,
            attributes={"class": "item"},
            text="Second",
        )
        ir_panel = IRNode(
            tag="div",
            role="container",
            strategy=ConversionStrategy.COMPOSITE,
            attributes={"class": "panel"},
            children=[ir_first, ir_second],
        )
        ir_doc = IRDocument(
            title="StyleParity",
            root=IRNode(
                tag="body",
                role="container",
                strategy=ConversionStrategy.COMPOSITE,
                children=[ir_panel],
            ),
            state=[
                IRStateDecl(
                    name="isActive",
                    value_type=IRType.bool(),
                    initial_value=IRLiteralExpr(False, IRType.bool()),
                )
            ],
        )
        apply_css_to_ir(ir_doc, css)

        html_panel = html_ir.root.children[0]
        self.assertEqual(ir_first.styles.get("color"), html_panel.children[0].styles.get("color"))
        self.assertEqual(ir_first.styles.get("font-weight"), "700")
        self.assertNotEqual(ir_second.styles.get("font-weight"), "700")
        self.assertEqual(ir_first.responsive_styles, html_panel.children[0].responsive_styles)
        self.assertEqual(ir_first.state_styles, html_panel.children[0].state_styles)
        # Dynamic class diff captures active color & background.
        self.assertEqual(len(ir_first.conditional_styles), 1)
        cond_expr, diff = ir_first.conditional_styles[0]
        self.assertEqual(cond_expr, active_flag)
        self.assertEqual(diff.get("color"), "#4f46e5")
        self.assertEqual(diff.get("background"), "#eef2ff")

        res = compile_ir(ir_doc)
        self.assertIn("root.is-active ? #eef2ff : transparent", res.code)

    def test_state_expressions_actions_conditionals_and_init(self) -> None:
        count_ref = IRVarRefExpr("state", "count")
        is_pos_ref = IRVarRefExpr("derived", "isPositive")
        ir_doc = IRDocument(
            title="Counter",
            state=[
                IRStateDecl("count", IRType.int(), IRLiteralExpr(0, IRType.int())),
                IRStateDecl("step", IRType.int(), IRLiteralExpr(1, IRType.int()), visibility="private"),
                IRStateDecl("label", IRType.string(), IRLiteralExpr("", IRType.string())),
            ],
            derived=[
                IRDerivedDecl(
                    "isPositive",
                    IRType.bool(),
                    IRBinaryExpr(">", count_ref, IRLiteralExpr(0, IRType.int())),
                ),
                IRDerivedDecl(
                    "parity",
                    IRType.int(),
                    IRBinaryExpr("%", count_ref, IRLiteralExpr(2, IRType.int())),
                ),
                IRDerivedDecl(
                    "clamped",
                    IRType.int(),
                    IRCallExpr("math.min", [count_ref, IRLiteralExpr(10, IRType.int())]),
                ),
                IRDerivedDecl(
                    "summary",
                    IRType.string(),
                    IRTemplateExpr(["Count=", count_ref, " pos=", is_pos_ref]),
                ),
                IRDerivedDecl(
                    "concatStr",
                    IRType.string(),
                    IRBinaryExpr("+", IRLiteralExpr("Value: ", IRType.string()), count_ref),
                ),
            ],
            callbacks=[
                IRCallbackDecl("changedCount", [IRType.int()]),
            ],
            init_actions=[
                IRSetStateAction("label", IRLiteralExpr("ready", IRType.string())),
            ],
            root=IRNode(
                tag="body",
                role="container",
                strategy=ConversionStrategy.COMPOSITE,
                children=[
                    IRNode(
                        tag="span",
                        role="text",
                        strategy=ConversionStrategy.DIRECT,
                        dynamic_text=IRVarRefExpr("derived", "summary"),
                    ),
                    IRNode(
                        tag="button",
                        role="widget",
                        strategy=ConversionStrategy.DIRECT,
                        text="+",
                        events={
                            "click": [
                                IRSetStateAction(
                                    "count",
                                    IRBinaryExpr("+", count_ref, IRVarRefExpr("state", "step")),
                                ),
                                IREmitCallbackAction("changedCount", [count_ref]),
                                IRIfAction(
                                    IRBinaryExpr(">=", count_ref, IRLiteralExpr(5, IRType.int())),
                                    [IRSetStateAction("label", IRLiteralExpr("high", IRType.string()))],
                                    [IRSetStateAction("label", IRLiteralExpr("low", IRType.string()))],
                                ),
                            ]
                        },
                    ),
                    IRConditionalNode(
                        condition=is_pos_ref,
                        then_children=[
                            IRNode(
                                tag="span",
                                role="text",
                                strategy=ConversionStrategy.DIRECT,
                                text="Positive",
                            )
                        ],
                        else_children=[
                            IRNode(
                                tag="span",
                                role="text",
                                strategy=ConversionStrategy.DIRECT,
                                text="Zero",
                            )
                        ],
                    ),
                ],
            ),
        )
        res = compile_ir(ir_doc)
        code = res.code
        self.assertIn("in-out property <int> count: 0;", code)
        self.assertIn("private property <int> step: 1;", code)
        self.assertIn("private property <bool> is-positive: root.count > 0;", code)
        self.assertIn("private property <int> parity: Math.mod(root.count, 2);", code)
        self.assertIn("private property <int> clamped: min(root.count, 10);", code)
        self.assertIn('private property <string> summary: "Count=\\{root.count} pos=\\{root.is-positive}";', code)
        self.assertIn('private property <string> concat-str: "Value: \\{root.count}";', code)
        self.assertIn("callback changed-count(int);", code)
        self.assertIn('root.label = "ready";', code)
        self.assertIn("if root.is-positive : Text {", code)
        self.assertIn("if !(root.is-positive) : Text {", code)
        self.assertIn("root.count = root.count + root.step;", code)
        self.assertIn("root.changed-count(root.count);", code)
        self.assertIn("if (root.count >= 5) {", code)
        self.assertFalse([d for d in res.diagnostics if d.level == "warning"])

    def test_components_structs_slots_repeaters_and_grid_handling(self) -> None:
        item_struct = IRStruct(
            name="navItem",
            fields=[
                IRStructField("label", IRType.string()),
                IRStructField("iconPath", IRType.image()),
                IRStructField("active", IRType.bool()),
            ],
        )
        badge_comp = IRComponent(
            name="StatusBadge",
            exported=False,
            props=[
                IRPropDecl("label", IRType.string(), IRLiteralExpr("", IRType.string())),
                IRPropDecl("active", IRType.bool(), IRLiteralExpr(False, IRType.bool())),
            ],
            callbacks=[IRCallbackDecl("pressed")],
            root=IRNode(
                tag="div",
                role="container",
                strategy=ConversionStrategy.COMPOSITE,
                styles={"background": "#1e293b", "border-radius": "6px"},
                events={"click": [IREmitCallbackAction("pressed")]},
                children=[
                    IRNode(
                        tag="span",
                        role="text",
                        strategy=ConversionStrategy.DIRECT,
                        dynamic_text=IRVarRefExpr("prop", "label"),
                    ),
                    IRSlotNode(),
                ],
            ),
        )
        static_links = IRListLiteralExpr(
            items=[
                IRStructLiteralExpr(
                    "navItem",
                    {
                        "label": IRLiteralExpr("Docs", IRType.string()),
                        "iconPath": IRAssetExpr("docs.png"),
                        "active": IRLiteralExpr(True, IRType.bool()),
                    },
                ),
                IRStructLiteralExpr(
                    "navItem",
                    {
                        "label": IRLiteralExpr("Code", IRType.string()),
                        "iconPath": IRAssetExpr("code.png"),
                        "active": IRLiteralExpr(False, IRType.bool()),
                    },
                ),
            ],
            element_type=IRType.struct_ref("navItem"),
        )
        ir_doc = IRDocument(
            title="CompTest",
            structs=[item_struct],
            components=[badge_comp],
            constants=[
                IRConstDecl(
                    "staticLinks",
                    IRType.list_of(IRType.struct_ref("navItem")),
                    static_links,
                )
            ],
            state=[
                IRStateDecl(
                    "dynamicItems",
                    IRType.list_of(IRType.struct_ref("navItem")),
                    static_links,
                ),
                IRStateDecl("selected", IRType.string(), IRLiteralExpr("", IRType.string())),
            ],
            callbacks=[IRCallbackDecl("itemClicked", [IRType.struct_ref("navItem")])],
            root=IRNode(
                tag="body",
                role="container",
                strategy=ConversionStrategy.COMPOSITE,
                children=[
                    # Dynamic repeater inside list
                    IRRepeatNode(
                        iterable=IRVarRefExpr("state", "dynamicItems"),
                        item_name="entry",
                        index_name="i",
                        template=IRComponentInstance(
                            component_name="StatusBadge",
                            prop_bindings={
                                "label": IRVarRefExpr("loop_item", "entry", ("label",)),
                                "active": IRVarRefExpr("loop_item", "entry", ("active",)),
                            },
                            event_handlers={
                                "pressed": [
                                    IRSetStateAction(
                                        "selected",
                                        IRVarRefExpr("loop_item", "entry", ("label",)),
                                    ),
                                    IREmitCallbackAction(
                                        "itemClicked",
                                        [IRVarRefExpr("loop_item", "entry")],
                                    ),
                                ]
                            },
                            children=[
                                IRNode(
                                    tag="span",
                                    role="text",
                                    strategy=ConversionStrategy.DIRECT,
                                    dynamic_text=IRVarRefExpr("loop_index", "i"),
                                )
                            ],
                        ),
                    ),
                    # Static const repeater inside CSS grid -> unrolled into row/col cells
                    IRNode(
                        tag="div",
                        role="container",
                        strategy=ConversionStrategy.COMPOSITE,
                        styles={
                            "display": "grid",
                            "grid-template-columns": "1fr 1fr",
                        },
                        children=[
                            IRRepeatNode(
                                iterable=IRVarRefExpr("const", "staticLinks"),
                                item_name="link",
                                index_name="idx",
                                template=IRNode(
                                    tag="span",
                                    role="text",
                                    strategy=ConversionStrategy.DIRECT,
                                    dynamic_text=IRVarRefExpr("loop_item", "link", ("label",)),
                                ),
                            )
                        ],
                    ),
                    # Dynamic repeater inside CSS grid -> FlexboxLayout fallback + info diagnostic
                    IRNode(
                        tag="div",
                        role="container",
                        strategy=ConversionStrategy.COMPOSITE,
                        styles={
                            "display": "grid",
                            "grid-template-columns": "1fr 1fr",
                        },
                        children=[
                            IRRepeatNode(
                                iterable=IRVarRefExpr("state", "dynamicItems"),
                                item_name="d",
                                template=IRNode(
                                    tag="span",
                                    role="text",
                                    strategy=ConversionStrategy.DIRECT,
                                    dynamic_text=IRVarRefExpr("loop_item", "d", ("label",)),
                                ),
                            )
                        ],
                    ),
                    # Conditional wrapping a repeater
                    IRConditionalNode(
                        condition=IRBinaryExpr(
                            ">",
                            IRCallExpr("len", [IRVarRefExpr("state", "dynamicItems")]),
                            IRLiteralExpr(0, IRType.int()),
                        ),
                        then_children=[
                            IRRepeatNode(
                                iterable=IRVarRefExpr("state", "dynamicItems"),
                                item_name="sub",
                                template=IRNode(
                                    tag="span",
                                    role="text",
                                    strategy=ConversionStrategy.DIRECT,
                                    dynamic_text=IRVarRefExpr("loop_item", "sub", ("label",)),
                                ),
                            )
                        ],
                    ),
                ],
            ),
        )
        res = compile_ir(ir_doc)
        code = res.code
        self.assertIn("export struct NavItem {", code)
        self.assertIn("icon-path: image,", code)
        self.assertIn("component StatusBadge inherits Rectangle {", code)
        self.assertIn("@children", code)
        self.assertIn("for entry[i] in root.dynamic-items : StatusBadge {", code)
        self.assertIn('@image-url("docs.png")', code)
        self.assertIn("GridLayout {", code)
        self.assertIn('text: "Docs";', code)
        self.assertIn('text: "Code";', code)
        self.assertIn("FlexboxLayout {", code)
        self.assertIn("if root.dynamic-items.length > 0 : VerticalLayout {", code)
        self.assertTrue(
            any("dynamic repeater inside CSS grid" in d.message for d in res.diagnostics)
        )

    def test_collision_safe_identifiers_and_nested_loop_scoping(self) -> None:
        ir_doc = IRDocument(
            title="Collisions",
            state=[
                IRStateDecl("title", IRType.string(), IRLiteralExpr("Hello", IRType.string())),
                IRStateDecl("width", IRType.int(), IRLiteralExpr(42, IRType.int())),
                IRStateDecl("userName", IRType.string(), IRLiteralExpr("Ada", IRType.string())),
                IRStateDecl("user_name", IRType.string(), IRLiteralExpr("Grace", IRType.string())),
                IRStateDecl(
                    "matrix",
                    IRType.list_of(IRType.list_of(IRType.string())),
                    IRListLiteralExpr(
                        [
                            IRListLiteralExpr(
                                [IRLiteralExpr("A", IRType.string())],
                                IRType.string(),
                            )
                        ],
                        IRType.list_of(IRType.string()),
                    ),
                ),
            ],
            root=IRNode(
                tag="body",
                role="container",
                strategy=ConversionStrategy.COMPOSITE,
                children=[
                    IRNode(
                        tag="span",
                        role="text",
                        strategy=ConversionStrategy.DIRECT,
                        dynamic_text=IRTemplateExpr(
                            [
                                IRVarRefExpr("state", "title"),
                                " ",
                                IRVarRefExpr("state", "width"),
                                " ",
                                IRVarRefExpr("state", "userName"),
                                " ",
                                IRVarRefExpr("state", "user_name"),
                            ]
                        ),
                    ),
                    IRRepeatNode(
                        iterable=IRVarRefExpr("state", "matrix"),
                        item_name="item",
                        template=IRRepeatNode(
                            iterable=IRVarRefExpr("loop_item", "item"),
                            item_name="item",
                            template=IRNode(
                                tag="span",
                                role="text",
                                strategy=ConversionStrategy.DIRECT,
                                dynamic_text=IRVarRefExpr("loop_item", "item"),
                            ),
                        ),
                    ),
                ],
            ),
        )
        res = compile_ir(ir_doc)
        code = res.code
        self.assertIn('in-out property <string> state-title: "Hello";', code)
        self.assertIn("in-out property <int> state-width: 42;", code)
        self.assertIn('in-out property <string> user-name: "Ada";', code)
        self.assertIn('in-out property <string> user-name-2: "Grace";', code)
        self.assertIn("for item in root.matrix : VerticalLayout {", code)
        self.assertIn("for item-2 in item : Text {", code)
        self.assertIn("text: item-2;", code)

    def test_optimizer_preserves_reactive_and_referenced_properties(self) -> None:
        from web_to_slint.converter import SlintHandler

        rect = SlintNode(
            element="Rectangle",
            node_id="box-1",
            properties=[
                SlintProperty("background", "transparent", "raw"),
                SlintProperty("opacity", "1", "raw"),
                SlintProperty("border-radius", "root.active ? 8px : 0px", "raw"),
                SlintProperty("clip", "false", "raw"),
            ],
        )
        trigger = SlintNode(
            element="TouchArea",
            handlers=[
                SlintHandler(name="clicked", body="box-1.background = #ff0000;")
            ],
        )
        _eliminate_redundant_properties_in_tree([rect, trigger], parent_element="Window")
        kept = {p.name: p.value for p in rect.properties}
        # Referenced/mutated by handler -> preserved!
        self.assertEqual(kept.get("background"), "transparent")
        # Reactive binding -> preserved!
        self.assertEqual(kept.get("border-radius"), "root.active ? 8px : 0px")
        # Static unreferenced defaults -> eliminated!
        self.assertNotIn("opacity", kept)
        self.assertNotIn("clip", kept)

    def test_unsupported_constructs_emit_structured_diagnostics(self) -> None:
        ir_doc = IRDocument(
            title="DiagnosticsTest",
            root=IRNode(
                tag="body",
                role="container",
                strategy=ConversionStrategy.COMPOSITE,
                children=[
                    IRNode(
                        tag="span",
                        role="text",
                        strategy=ConversionStrategy.DIRECT,
                        dynamic_text=IRUnsupportedExpr("fetch('/api')", "network fetch not supported", IRType.string()),
                        dynamic_styles={
                            "filter": IRLiteralExpr("blur(4px)", IRType.string())
                        },
                        events={
                            "wheel": [IRUnsupportedAction("onWheel", "custom wheel handler unsupported")],
                            "click": [IRUnsupportedAction("asyncFn()", "async action unsupported")],
                        },
                    ),
                    IRNode(
                        tag="span",
                        role="text",
                        strategy=ConversionStrategy.DIRECT,
                        dynamic_text=IRCallExpr("unknownHelper", [IRLiteralExpr(1, IRType.int())]),
                    ),
                    IRComponentInstance(component_name="MissingWidget"),
                ],
            ),
        )
        res = compile_ir(ir_doc)
        msgs = [d.message for d in res.diagnostics if d.level == "warning"]
        self.assertTrue(any("network fetch not supported" in m for m in msgs))
        self.assertTrue(any("unsupported dynamic style 'filter'" in m for m in msgs))
        self.assertTrue(any("unsupported event 'wheel'" in m for m in msgs))
        self.assertTrue(any("async action unsupported" in m for m in msgs))
        self.assertTrue(any("unsupported expression call 'unknownHelper'" in m for m in msgs))
        self.assertTrue(any("unknown component 'MissingWidget'" in m for m in msgs))
        self.assertIn("// Unsupported action: async action unsupported", res.code)
        self.assertIn("// Unknown component: MissingWidget", res.code)


class TestVanillaJavaScriptTranslation(unittest.TestCase):
    def test_opt_in_disabled_by_default_and_cli_flag(self) -> None:
        html = """<!DOCTYPE html>
        <html><body>
            <span id="out">0</span>
            <button id="inc">+</button>
            <script>
                let count = 0;
                const btn = document.getElementById("inc");
                const out = document.getElementById("out");
                btn.addEventListener("click", () => {
                    count++;
                    out.textContent = String(count);
                });
            </script>
        </body></html>"""
        res_off = compile_html(html)
        self.assertNotIn("in-out property <int> count", res_off.code)
        self.assertNotIn("clicked =>", res_off.code)

        res_on = compile_html(html, enable_js=True)
        self.assertIn("in-out property <int> count: 0;", res_on.code)
        self.assertIn("root.count = root.count + 1;", res_on.code)
        self.assertIn("root.id-out-text = ", res_on.code)

        with tempfile.TemporaryDirectory() as tmp:
            html_p = Path(tmp) / "counter.html"
            out_p = Path(tmp) / "counter.slint"
            html_p.write_text(html, encoding="utf-8")
            subprocess.run(
                [sys.executable, "-m", "web_to_slint.cli", str(html_p), str(out_p), "--enable-js"],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=True,
            )
            txt = out_p.read_text(encoding="utf-8")
            self.assertIn("in-out property <int> count: 0;", txt)

    def test_types_expressions_templates_and_pure_functions(self) -> None:
        html = """<!DOCTYPE html>
        <html><body>
            <span id="res"></span>
            <button id="go">Go</button>
            <script>
                const step = 2;
                let n = 1;
                let ratio = 1.5;
                let active = true;
                const double = (x) => x * step;
                function fmt(val, ok) {
                    return ok ? `v=${val}` : "off";
                }
                document.getElementById("go").addEventListener("click", () => {
                    n = double(n + 1);
                    ratio = ratio + 0.5;
                    active = n < 10 && !false;
                    document.getElementById("res").textContent = fmt(Math.min(n, 8), active);
                });
            </script>
        </body></html>"""
        res = compile_html(html, enable_js=True)
        code = res.code
        self.assertIn("private property <int> step: 2;", code)
        self.assertIn("in-out property <int> n: 1;", code)
        self.assertIn("in-out property <float> ratio: 1.5;", code)
        self.assertIn("in-out property <bool> active: true;", code)
        self.assertIn("root.n = (root.n + 1) * root.step;", code)
        self.assertIn("root.active = (root.n < 10) && true;", code)
        self.assertIn("min(root.n, 8)", code)
        self.assertFalse([d for d in res.diagnostics if d.level == "warning"], res.diagnostics)

    def test_sequential_action_order_and_one_time_init_semantics(self) -> None:
        html = """<!DOCTYPE html>
        <html><body>
            <span id="trace"></span>
            <button id="step">Step</button>
            <script>
                let count = 0;
                let initialDouble = count * 2;
                const trace = document.getElementById("trace");
                trace.textContent = `init:${initialDouble}`;
                document.getElementById("step").addEventListener("click", () => {
                    const prev = count;
                    count += 1;
                    trace.textContent = `${prev}->${count}`;
                });
            </script>
        </body></html>"""
        res = compile_html(html, enable_js=True)
        # initialDouble is a one-time init assignment, NOT a continuously bound derived property.
        self.assertIn("in-out property <int> initial-double: 0;", res.code)
        self.assertIn("root.initial-double = root.count * 2;", res.code)
        self.assertIn('root.id-trace-text = "init:\\{root.initial-double}";', res.code)
        # `prev` snapshots count BEFORE `count += 1` into a private scratch state.
        self.assertIn("private property <int> tmp-prev-1: 0;", res.code)
        click_idx = res.code.index("clicked => {")
        click_block = res.code[click_idx : res.code.index("\n            }", click_idx)]
        self.assertLess(click_block.index("root.tmp-prev-1 = root.count;"), click_block.index("root.count = root.count + 1;"))
        self.assertLess(click_block.index("root.count = root.count + 1;"), click_block.index('root.id-trace-text = "\\{root.tmp-prev-1}->\\{root.count}";'))

    def test_input_value_two_way_binding_and_event_target(self) -> None:
        html = """<!DOCTYPE html>
        <html><body>
            <input id="name" type="text" value="Ada" />
            <span id="greet"></span>
            <button id="clear">Clear</button>
            <script>
                const input = document.getElementById("name");
                const greet = document.getElementById("greet");
                input.addEventListener("input", (e) => {
                    greet.textContent = `Hello, ${e.target.value}`;
                });
                document.getElementById("clear").addEventListener("click", () => {
                    input.value = "";
                    greet.textContent = "";
                });
            </script>
        </body></html>"""
        res = compile_html(html, enable_js=True)
        self.assertIn("text <=> root.id-name-value;", res.code)
        self.assertIn("edited(text) => {", res.code)
        self.assertIn('root.id-greet-text = "Hello, \\{text}";', res.code)
        self.assertIn('root.id-name-value = "";', res.code)

    def test_dynamic_classlist_cascade_and_overlap_warning(self) -> None:
        html = """<!DOCTYPE html>
        <html><head><style>
            .box { background: #111111; color: #ffffff; }
            .box.warn { background: #f59e0b; }
            .box.danger { background: #ef4444; }
            .box.warn.danger { background: #7f1d1d; }
            .hidden { display: none; }
        </style></head>
        <body>
            <div id="panel" class="box hidden">Msg</div>
            <button id="b1">1</button>
            <button id="b2">2</button>
            <script>
                const panel = document.getElementById("panel");
                document.getElementById("b1").addEventListener("click", () => {
                    panel.classList.remove("hidden");
                    panel.classList.toggle("warn");
                });
                document.getElementById("b2").addEventListener("click", () => {
                    panel.classList.add("danger");
                });
            </script>
        </body></html>"""
        res = compile_html(html, enable_js=True)
        # Initial HTML class="hidden" starts true; base style strips hidden so element uses condition.
        self.assertIn("in-out property <bool> id-panel-cls-hidden: true;", res.code)
        # Compound selector .box.warn.danger wins when both warn & danger are true.
        self.assertIn("#7f1d1d", res.code)
        self.assertIn("if !(root.id-panel-cls-hidden)", res.code)

        # >3 overlapping toggled classes emits explicit cascade warning.
        html_many = """<!DOCTYPE html>
        <html><head><style>
            .x { color: #000000; }
            .a { color: #111111; }
            .b { color: #222222; }
            .c { color: #333333; }
            .d { color: #444444; }
        </style></head><body>
            <span id="t" class="x">Hi</span>
            <button id="btn">Go</button>
            <script>
                const t = document.getElementById("t");
                document.getElementById("btn").addEventListener("click", () => {
                    t.classList.toggle("a");
                    t.classList.toggle("b");
                    t.classList.toggle("c");
                    t.classList.toggle("d");
                });
            </script>
        </body></html>"""
        res_many = compile_html(html_many, enable_js=True)
        self.assertTrue(any("capped at 3 classes" in d.message for d in res_many.diagnostics))

    def test_dom_queries_foreach_for_of_and_modules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            (tmp_dir / "math_util.js").write_text(
                "export const STEP = 5;\nexport function bump(x) { return x + STEP; }\n",
                encoding="utf-8",
            )
            (tmp_dir / "app.js").write_text(
                """
                import { bump } from "./math_util.js";
                let total = 0;
                const readout = document.getElementById("total");
                const chips = document.querySelectorAll(".chip");
                chips.forEach((chip) => {
                    chip.addEventListener("click", () => {
                        total = bump(total);
                        readout.textContent = String(total);
                    });
                });
                const firstChip = document.querySelector(".chip");
                """,
                encoding="utf-8",
            )
            html = """<!DOCTYPE html>
            <html><body>
                <span id="total">0</span>
                <button class="chip">A</button>
                <button class="chip">B</button>
                <script type="module" src="./app.js"></script>
            </body></html>"""
            html_p = tmp_dir / "index.html"
            html_p.write_text(html, encoding="utf-8")
            res = compile_file(html_p, enable_js=True)
            self.assertIn("private property <int> step: 5;", res.code)
            self.assertIn("root.total = root.total + root.step;", res.code)
            # Both chips got independent click handlers.
            self.assertEqual(res.code.count("clicked => {"), 2)
            # Ambiguous querySelector emits info diagnostic.
            self.assertTrue(any("matched 2 elements" in d.message and d.level == "info" for d in res.diagnostics))

    def test_diagnostics_with_source_locations_for_unsupported_js(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            (tmp_dir / "a.js").write_text('import { y } from "./b.js"; export const x = 1;', encoding="utf-8")
            (tmp_dir / "b.js").write_text('import { x } from "./a.js"; export const y = 2;', encoding="utf-8")
            html = """<!DOCTYPE html>
            <html><body>
                <div id="box">Hi</div>
                <script src="https://cdn.example.com/lib.js"></script>
                <script type="module" src="./a.js"></script>
                <script>
                    const missing = document.getElementById("nope");
                    const box = document.getElementById("box");
                    box.addEventListener("click", () => {
                        box.innerHTML = "<b>x</b>";
                        box.style.filter = "blur(2px)";
                        fetch("/api/data");
                    });
                    try { let z = 1; } catch (e) {}
                </script>
            </body></html>"""
            p = tmp_dir / "index.html"
            p.write_text(html, encoding="utf-8")
            res = compile_file(p, enable_js=True)
            warnings = [d for d in res.diagnostics if d.level == "warning"]
            self.assertTrue(any("remote script" in d.message for d in warnings))
            self.assertTrue(any("circular ES module" in d.message for d in warnings))
            self.assertTrue(any("matched no element" in d.message and d.line is not None for d in warnings))
            self.assertTrue(any("innerHTML" in d.message and d.line is not None and d.column is not None for d in warnings))
            self.assertTrue(any("style.filter" in d.message and d.line is not None for d in warnings))
            self.assertTrue(any("fetch()" in d.message and d.line is not None for d in warnings))
            self.assertTrue(any("try_statement" in d.message and d.line is not None for d in warnings))


class TestJavaScriptPhase21MappingsAndSemantics(unittest.TestCase):
    def test_js_mapping_registry_and_package_resources(self) -> None:
        from importlib import resources
        from web_to_slint.javascript.registry import get_js_mapping_registry

        js_res = sorted(
            p.name for p in resources.files("web_to_slint.mappings.javascript").iterdir() if p.name.endswith(".json")
        )
        self.assertEqual(
            js_res,
            [
                "arrays.json",
                "browser.json",
                "dom.json",
                "events.json",
                "math.json",
                "objects.json",
                "operators.json",
                "strings.json",
            ],
        )
        base_res = {p.name for p in resources.files("web_to_slint.mappings").iterdir() if p.name.endswith(".json")}
        self.assertTrue({"elements.json", "inputs.json", "css.json"}.issubset(base_res))
        helper_res = {
            p.name for p in resources.files("web_to_slint.converter.helpers").iterdir() if p.name.endswith(".slint")
        }
        self.assertTrue(
            {"button.slint", "text_input.slint", "select.slint", "progress.slint", "scroll_view.slint"}.issubset(
                helper_res
            )
        )

        reg = get_js_mapping_registry()
        inc = reg.lookup_method("string", "includes")
        self.assertIsNotNone(inc)
        assert inc is not None
        self.assertEqual(inc.status, "exact")
        self.assertEqual(inc.handler, "string_includes")
        self.assertTrue(reg.is_non_blocking_browser_call("history", "replaceState"))
        self.assertTrue(reg.is_async_continuation("setTimeout"))

    def test_unsupported_expression_propagation_no_invalid_if(self) -> None:
        html = """<!DOCTYPE html>
        <html><body>
            <h1 id="title">Hi</h1>
            <button id="btn">Go</button>
            <script>
                const META = { "#a": "Alpha" };
                if (window.location.hash && META[window.location.hash]) {
                    document.getElementById("title").textContent = "Changed";
                }
                document.getElementById("btn").addEventListener("click", () => {
                    if (!missingGlobal()) {
                        document.getElementById("title").textContent = "Bad";
                    }
                });
            </script>
        </body></html>"""
        res = compile_html(html, enable_js=True)
        self.assertNotIn('if (""', res.code)
        self.assertNotIn('if (!""', res.code)
        warnings = [d for d in res.diagnostics if d.level == "warning"]
        self.assertTrue(any("window.location.hash" in d.message and d.line is not None for d in warnings))
        self.assertTrue(any("missingGlobal" in d.message and d.line is not None for d in warnings))

    def test_js_truthiness_operand_returning_logical_and_numeric_semantics(self) -> None:
        html = """<!DOCTYPE html>
        <html><body>
            <span id="out"></span>
            <button id="btn">Run</button>
            <script>
                let label = "";
                let count = 0;
                let a = 5;
                let b = 2;
                let ratio = 0.0;
                let staticRatio = 0.0;
                let flag = false;
                let strLen = 0;
                document.getElementById("btn").addEventListener("click", () => {
                    if (label) { flag = true; }
                    if (!count) { label = label || "fallback"; }
                    ratio = a / b;
                    staticRatio = 5 / 2;
                    strLen = label.length;
                    document.getElementById("out").textContent = label;
                });
            </script>
        </body></html>"""
        res = compile_html(html, enable_js=True)
        self.assertIn('if (root.label != "")', res.code)
        self.assertIn("if (root.count == 0)", res.code)
        self.assertIn('root.label = (root.label != "") ? root.label : "fallback";', res.code)
        self.assertIn("root.ratio = (root.a * 1.0) / root.b;", res.code)
        self.assertIn("root.static-ratio = 2.5;", res.code)
        self.assertIn("root.str-len = root.label.character-count;", res.code)
        self.assertFalse([d for d in res.diagnostics if d.level == "warning"], res.diagnostics)

    def test_string_methods_static_and_dynamic(self) -> None:
        html = """<!DOCTYPE html>
        <html><body>
            <input id="q" type="text" value="" />
            <span id="out"></span>
            <script>
                const folded = "  Hello World  ".trim().toLowerCase();
                document.getElementById("q").addEventListener("input", () => {
                    const norm = document.getElementById("q").value.trim().toLowerCase();
                    const hit = folded.includes(norm) && norm.startsWith("he") && !norm.endsWith("x");
                    const replaced = norm.replaceAll("world", "slint");
                    document.getElementById("out").textContent = hit ? replaced.toUpperCase() : "no";
                });
            </script>
        </body></html>"""
        res = compile_html(html, enable_js=True)
        self.assertIn(".to-lowercase()", res.code)
        self.assertIn(".to-uppercase()", res.code)
        self.assertIn(".starts-with(", res.code)
        self.assertIn(".ends-with(", res.code)
        self.assertIn(".replace-all(", res.code)
        self.assertIn("tmp-norm-1", res.code)
        # Dynamic trim emits an explicit info diagnostic describing the Slint 1.19.1 approximation.
        self.assertTrue(any("trim()" in d.message and d.level == "info" for d in res.diagnostics))

    def test_scoped_queries_get_attribute_foreach_index_and_helper_scope(self) -> None:
        html = """<!DOCTYPE html>
        <html><body>
            <nav>
                <a class="nav" href="#one">One</a>
                <a class="nav" href="#two">Two</a>
            </nav>
            <h1 id="title">Init</h1>
            <div class="card"><span class="val">0</span></div>
            <div class="card"><span class="val">0</span></div>
            <style>
                .nav.active { background: #eff6ff; }
            </style>
            <script>
                const META = { "#one": "One Title", "#two": "Two Title" };
                const VALS = ["10", "20"];
                const navs = document.querySelectorAll(".nav");
                const cards = document.querySelectorAll(".card");
                const titleEl = document.getElementById("title");
                function activate(hash) {
                    const m = META[hash] || META["#one"];
                    navs.forEach((lnk) => {
                        lnk.classList.toggle("active", lnk.getAttribute("href") === hash);
                    });
                    titleEl.textContent = m;
                    cards.forEach((card, idx) => {
                        card.querySelector(".val").textContent = VALS[idx];
                    });
                }
                navs.forEach((lnk) => {
                    lnk.addEventListener("click", (e) => {
                        e.preventDefault();
                        const h = lnk.getAttribute("href");
                        activate(h);
                    });
                });
            </script>
        </body></html>"""
        res = compile_html(html, enable_js=True)
        self.assertIn('root.title-el-text' if 'title-el-text' in res.code else 'root.id-title-text = "One Title";', res.code)
        self.assertIn('root.id-title-text = "Two Title";', res.code)
        self.assertIn('root.span-1-text = "10";', res.code)
        self.assertIn('root.span-2-text = "20";', res.code)
        self.assertIn("a-1-cls-active", res.code)
        self.assertIn("a-2-cls-active", res.code)
        self.assertFalse([d for d in res.diagnostics if d.level == "warning"], res.diagnostics)

    def test_static_dict_dispatch_and_classname_css_cascade(self) -> None:
        html = """<!DOCTYPE html>
        <html><head><style>
            .pill-accent { background: #eff6ff; color: #2563eb; }
            .pill-success { background: #ecfdf5; color: #059669; }
            .sel { background: #ffffff; border: 1px solid #e2e8f0; }
        </style></head><body>
            <select id="rng" class="sel">
                <option>A</option>
                <option>B</option>
            </select>
            <span id="badge" class="pill pill-accent">old</span>
            <script>
                const DATA = {
                    "A": { label: "Alpha", cls: "pill-accent" },
                    "B": { label: "Beta", cls: "pill-success" },
                };
                const sel = document.getElementById("rng");
                const badge = document.getElementById("badge");
                sel.addEventListener("change", () => {
                    const d = DATA[sel.value];
                    if (!d) return;
                    badge.textContent = d.label;
                    badge.className = `pill ${d.cls}`;
                });
            </script>
        </body></html>"""
        res = compile_html(html, enable_js=True)
        self.assertIn("root.id-rng-value = val;", res.code)
        self.assertIn('if (root.id-rng-value == "A")', res.code)
        self.assertIn('if (root.id-rng-value == "B")', res.code)
        self.assertIn("id-badge-cls-pill-accent", res.code)
        self.assertIn("id-badge-cls-pill-success", res.code)
        self.assertFalse([d for d in res.diagnostics if d.level == "warning"], res.diagnostics)

    def test_disabled_native_and_web_button_and_settimeout_guard(self) -> None:
        html = """<!DOCTYPE html>
        <html><head><style>
            .styled { background: #2563eb; color: #ffffff; padding: 6px 12px; }
        </style></head><body>
            <button id="nat">Nat</button>
            <button id="web" class="styled">Web</button>
            <button id="async-btn">Async</button>
            <script>
                const nat = document.getElementById("nat");
                const web = document.getElementById("web");
                const asyncBtn = document.getElementById("async-btn");
                nat.addEventListener("click", () => {
                    nat.disabled = true;
                    web.disabled = true;
                });
                asyncBtn.addEventListener("click", () => {
                    asyncBtn.disabled = true;
                    asyncBtn.textContent = "Working...";
                    setTimeout(() => {
                        asyncBtn.disabled = false;
                        asyncBtn.textContent = "Async";
                    }, 500);
                });
            </script>
        </body></html>"""
        res = compile_html(html, enable_js=True)
        self.assertIn("enabled: !root.id-nat-disabled;", res.code)
        self.assertIn("opacity: root.id-web-disabled ? 0.5 : 1;", res.code)
        # Async button must NOT emit stuck `disabled = true` / `"Working..."` mutations.
        self.assertNotIn("Working...", res.code)
        self.assertTrue(any("setTimeout()" in d.message and d.level == "warning" for d in res.diagnostics))

    def test_diagnostic_deduplication_and_pulseui_determinism(self) -> None:
        html = """<!DOCTYPE html>
        <html><body>
            <button class="b">1</button>
            <button class="b">2</button>
            <button class="b">3</button>
            <script>
                document.querySelectorAll(".b").forEach((el) => {
                    el.title = "tip";
                });
            </script>
        </body></html>"""
        res = compile_html(html, enable_js=True)
        title_diags = [d for d in res.diagnostics if ".title" in d.message]
        self.assertEqual(len(title_diags), 1, title_diags)
        self.assertIsNotNone(title_diags[0].line)

        r1 = compile_file("example/index.html", enable_js=True)
        r2 = compile_file("example/index.html", enable_js=True)
        self.assertEqual(r1.code, r2.code)
        self.assertNotIn('if (""', r1.code)
        self.assertNotIn('if (!""', r1.code)
        self.assertLessEqual(len(r1.diagnostics), 20)

    def test_webselect_intrinsic_and_popup_sizing(self) -> None:
        html = """<!DOCTYPE html>
        <html><head><style>
            .auto-sel {
                height: 36px;
                padding: 0 10px;
                border: 1px solid #e2e8f0;
                border-radius: 8px;
                background: #ffffff;
                font-size: 13px;
                font-weight: 500;
            }
            .narrow-sel {
                width: 90px;
                min-width: 80px;
                max-width: 120px;
                height: 36px;
                padding: 0 10px;
                border: 1px solid #e2e8f0;
                background: #ffffff;
            }
        </style></head><body>
            <select id="auto" class="auto-sel">
                <option>Last 7 days</option>
                <option>Last 30 days</option>
                <option>Quarter to date</option>
            </select>
            <select id="narrow" class="narrow-sel">
                <option>Short</option>
                <option>A Much Longer Dropdown Option Label</option>
            </select>
            <script>
                const autoSel = document.getElementById("auto");
                autoSel.addEventListener("change", () => {});
            </script>
        </body></html>"""
        res = compile_html(html, enable_js=True)
        # Closed control measures all options via hidden label-sizer and elides under narrow width.
        self.assertIn("label-sizer := VerticalLayout {", res.code)
        self.assertIn("preferred-width: max(label-sizer.preferred-width, current-label.preferred-width);", res.code)
        self.assertIn("overflow: elide;", res.code)
        self.assertIn("padding-right: root.pad-right + root.border-width;", res.code)
        self.assertIn("padding-left: root.pad-left + root.border-width;", res.code)
        # Popup grows to fit widest option + border, never narrower than closed control.
        self.assertIn("width: max(root.width, popup-list.preferred-width + 2px);", res.code)
        self.assertIn("popup-list := VerticalLayout {", res.code)
        self.assertIn("preferred-width: item-row.preferred-width;", res.code)
        # Explicit CSS width and min/max constraints remain intact on narrow-sel.
        self.assertIn("width: 90px;", res.code)
        self.assertIn("min-width: 80px;", res.code)
        self.assertIn("max-width: 120px;", res.code)
        # Auto-sized select must not emit a hardcoded width property.
        import re

        auto_block = res.code.split('model: ["Last 7 days", "Last 30 days", "Quarter to date"];', 1)[1].split("}", 1)[0]
        self.assertIsNone(re.search(r"(?m)^\s+width:", auto_block))
        # Reactive JS value binding preserved.
        self.assertIn("root.id-auto-value = val;", res.code)

    def test_dynamic_table_cell_text_and_decorated_text(self) -> None:
        html = """<!DOCTYPE html>
        <html><body>
            <table>
                <tbody>
                    <tr>
                        <td id="name-cell">Custom Report</td>
                        <td id="fmt-cell">PDF</td>
                    </tr>
                </tbody>
            </table>
            <mark id="badge">old</mark>
            <button id="btn">Update</button>
            <script>
                document.getElementById("btn").addEventListener("click", () => {
                    document.getElementById("name-cell").textContent = "hello";
                    document.getElementById("fmt-cell").textContent = "CSV";
                    document.getElementById("badge").textContent = "new";
                });
            </script>
        </body></html>"""
        import re

        res = compile_html(html, enable_js=True)
        self.assertIn("text: root.id-name-cell-text;", res.code)
        self.assertIn("text: root.id-fmt-cell-text;", res.code)
        self.assertIn("text: root.id-badge-text;", res.code)
        self.assertIsNone(re.search(r'(?m)^\s+text:\s*"Custom Report";', res.code))
        self.assertFalse([d for d in res.diagnostics if d.level == "warning"], res.diagnostics)

    def test_conditionally_styled_button_lowers_to_webbutton(self) -> None:
        html = """<!DOCTYPE html>
        <html><head><style>
            .primary-btn { background: #2563eb; color: #ffffff; border-radius: 8px; padding: 0 14px; }
        </style></head><body>
            <button id="toggle" class="secondary-btn">Connected</button>
            <button id="plain">Plain</button>
            <script>
                let on = true;
                const toggle = document.getElementById("toggle");
                toggle.addEventListener("click", () => {
                    on = !on;
                    toggle.classList.toggle("secondary-btn", on);
                    toggle.classList.toggle("primary-btn", !on);
                });
            </script>
        </body></html>"""
        res = compile_html(html, enable_js=True)
        self.assertIn("WebButton {", res.code)
        self.assertIn("Button {", res.code)
        omitted = [d for d in res.diagnostics if "omitted unsupported surface properties" in d.message]
        self.assertEqual(omitted, [], omitted)

    def test_read_before_write_text_content_preserves_reactive_state(self) -> None:
        html = """<!DOCTYPE html>
        <html><body>
            <span id="out">Alpha</span>
            <button id="btn">Append</button>
            <button id="read">Read</button>
            <script>
                const out = document.getElementById("out");
                document.getElementById("read").addEventListener("click", () => {
                    const snap = out.textContent;
                    out.textContent = snap + "!";
                });
                document.getElementById("btn").addEventListener("click", () => {
                    out.textContent = "Beta";
                });
            </script>
        </body></html>"""
        res = compile_html(html, enable_js=True)
        self.assertIn("root.tmp-snap-1 = root.id-out-text;", res.code)
        self.assertNotIn('root.tmp-snap-1 = "Alpha";', res.code)

    def test_form_submission_two_way_bindings_and_snapshots(self) -> None:
        html = """<!DOCTYPE html>
        <html><body>
            <input id="name" type="text" value="Production" />
            <select id="region">
                <option>us-east-1</option>
                <option>eu-west-1</option>
            </select>
            <input id="maint" type="checkbox" />
            <button id="save">Save</button>
            <span id="out"></span>
            <script>
                const nameEl = document.getElementById("name");
                const regionEl = document.getElementById("region");
                const maintEl = document.getElementById("maint");
                const out = document.getElementById("out");
                document.getElementById("save").addEventListener("click", () => {
                    const name = nameEl.value === "" ? "Production" : nameEl.value;
                    const region = regionEl.value;
                    const maint = maintEl.checked;
                    out.textContent = maint ? `${name}:${region}:maint` : `${name}:${region}:ok`;
                });
            </script>
        </body></html>"""
        res = compile_html(html, enable_js=True)
        self.assertIn('in-out property <string> id-name-value: "Production";', res.code)
        self.assertIn("text <=> root.id-name-value;", res.code)
        self.assertIn("current-value <=> root.id-region-value;", res.code)
        self.assertIn("checked <=> root.id-maint-checked;", res.code)
        self.assertIn('root.tmp-name-1 = (root.id-name-value == "") ? "Production" : root.id-name-value;', res.code)
        self.assertIn("root.tmp-region-2 = root.id-region-value;", res.code)
        self.assertIn("root.tmp-maint-3 = root.id-maint-checked;", res.code)
        self.assertFalse([d for d in res.diagnostics if d.level == "warning"], res.diagnostics)

    def test_alias_chain_and_read_before_write_text_content(self) -> None:
        html = """<!DOCTYPE html>
        <html><body>
            <span id="out">Initial</span>
            <span id="mirror">Empty</span>
            <button id="read">Read</button>
            <button id="write">Write</button>
            <script>
                const output = document.getElementById("out");
                const alias = output;
                const alias2 = alias;
                const mirror = document.getElementById("mirror");
                document.getElementById("read").addEventListener("click", () => {
                    mirror.textContent = output.textContent;
                });
                document.getElementById("write").addEventListener("click", () => {
                    alias2.textContent = "Updated";
                });
            </script>
        </body></html>"""
        res = compile_html(html, enable_js=True)
        self.assertIn('in-out property <string> id-out-text: "Initial";', res.code)
        self.assertIn("root.id-mirror-text = root.id-out-text;", res.code)
        self.assertNotIn('root.id-mirror-text = "Initial";', res.code)
        self.assertIn('root.id-out-text = "Updated";', res.code)
        self.assertFalse([d for d in res.diagnostics if d.level == "warning"], res.diagnostics)

    def test_helper_parameter_and_nested_helper_text_mutation(self) -> None:
        html = """<!DOCTYPE html>
        <html><body>
            <span id="out">Initial</span>
            <span id="mirror">Empty</span>
            <button id="read">Read</button>
            <button id="upd">Update</button>
            <button id="fwd">Forward</button>
            <script>
                const output = document.getElementById("out");
                const alias = output;
                const mirror = document.getElementById("mirror");
                document.getElementById("read").addEventListener("click", () => {
                    mirror.textContent = output.textContent;
                });
                function outer(element) {
                    function inner(el) {
                        el.textContent = "Updated";
                    }
                    inner(element);
                }
                document.getElementById("upd").addEventListener("click", () => {
                    outer(alias);
                });
                document.getElementById("fwd").addEventListener("click", () => {
                    forwardUpdate(alias);
                });
                function forwardUpdate(target) {
                    target.textContent = "Forwarded";
                }
            </script>
        </body></html>"""
        res = compile_html(html, enable_js=True)
        self.assertIn('in-out property <string> id-out-text: "Initial";', res.code)
        self.assertIn("root.id-mirror-text = root.id-out-text;", res.code)
        self.assertNotIn('root.id-mirror-text = "Initial";', res.code)
        self.assertIn('root.id-out-text = "Updated";', res.code)
        self.assertIn('root.id-out-text = "Forwarded";', res.code)
        self.assertFalse([d for d in res.diagnostics if d.level == "warning"], res.diagnostics)

    def test_lexical_shadowing_text_mutation_isolation(self) -> None:
        html = """<!DOCTYPE html>
        <html><body>
            <span id="a">StaticA</span>
            <span id="b">InitialB</span>
            <span id="mirror">None</span>
            <button id="read">ReadA</button>
            <button id="btn">Shadow</button>
            <script>
                const out = document.getElementById("a");
                const other = document.getElementById("b");
                const mirror = document.getElementById("mirror");
                document.getElementById("read").addEventListener("click", () => {
                    mirror.textContent = out.textContent;
                });
                function f(out) {
                    out.textContent = "Shadowed";
                }
                document.getElementById("btn").addEventListener("click", () => {
                    f(other);
                    if (true) {
                        const out = other;
                        out.textContent = "Block";
                    }
                });
            </script>
        </body></html>"""
        res = compile_html(html, enable_js=True)
        self.assertNotIn("id-a-text", res.code)
        self.assertIn('in-out property <string> id-b-text: "InitialB";', res.code)
        self.assertIn('root.id-mirror-text = "StaticA";', res.code)
        self.assertIn('root.id-b-text = "Shadowed";', res.code)
        self.assertIn('root.id-b-text = "Block";', res.code)
        self.assertFalse([d for d in res.diagnostics if d.level == "warning"], res.diagnostics)

    def test_enable_js_on_scriptless_documents_is_byte_for_byte_identical(self) -> None:
        login_html = """<!DOCTYPE html>
<html>
<head>
  <title>Login</title>
  <style>
    body {
      width: 360px;
      height: 300px;
      background: #f3f4f6;
      display: flex;
      flex-direction: column;
      justify-content: center;
      padding: 24px;
    }
    .card {
      background: #ffffff;
      border-radius: 12px;
      border: 1px solid #e5e7eb;
      display: flex;
      flex-direction: column;
      padding: 24px;
      gap: 12px;
    }
    h2 { font-size: 24px; font-weight: 700; color: #111827; }
    p  { font-size: 14px; color: #6b7280; }
  </style>
</head>
<body>
  <div class="card">
    <h2>Welcome Back</h2>
    <p>Sign in to your account</p>
    <input type="email" placeholder="Email" />
    <input type="password" placeholder="Password" />
    <button>Sign In</button>
  </div>
</body>
</html>"""
        res_off = compile_html(login_html, enable_js=False)
        res_on = compile_html(login_html, enable_js=True)
        self.assertEqual(res_off.code, res_on.code)
        self.assertEqual(res_on.code.encode("utf-8"), LOGIN_FIXTURE.read_bytes())

        multi_widget = """<!DOCTYPE html>
        <html><head><style>
            .box { display: flex; gap: 8px; padding: 12px; background: #fff; }
        </style></head><body>
            <div class="box">
                <input type="text" placeholder="Name" />
                <select><option>One</option><option>Two</option></select>
                <button>Submit</button>
            </div>
        </body></html>"""
        mw_off = compile_html(multi_widget, enable_js=False)
        mw_on = compile_html(multi_widget, enable_js=True)
        self.assertEqual(mw_off.code, mw_on.code)


class TestPhase5ACollectionFoundation(unittest.TestCase):
    def _make_structs(self) -> tuple[IRStruct, IRStruct, IRStruct]:
        user_s = IRStruct(
            name="UserProfile",
            fields=[
                IRStructField("name", IRType.string()),
                IRStructField("active", IRType.bool()),
            ],
        )
        todo_s = IRStruct(
            name="TodoItem",
            fields=[
                IRStructField("id", IRType.int()),
                IRStructField("label", IRType.string()),
                IRStructField("done", IRType.bool()),
                IRStructField("tags", IRType.list_of(IRType.string())),
            ],
        )
        nested_s = IRStruct(
            name="NestedState",
            fields=[
                IRStructField("title", IRType.string()),
                IRStructField("meta", IRType.struct_ref("UserProfile")),
                IRStructField("tags", IRType.list_of(IRType.string())),
            ],
        )
        return user_s, todo_s, nested_s

    def test_let_action_lexical_scoping_shadowing_and_keywords(self) -> None:
        user_s, _, _ = self._make_structs()
        doc = IRDocument(
            title="LetTest",
            structs=[user_s],
            state=[
                IRStateDecl("count", IRType.int(), IRLiteralExpr(1, IRType.int())),
                IRStateDecl(
                    "profile",
                    IRType.struct_ref("UserProfile"),
                    IRStructLiteralExpr(
                        "UserProfile",
                        {
                            "name": IRLiteralExpr("Ada", IRType.string()),
                            "active": IRLiteralExpr(True, IRType.bool()),
                        },
                    ),
                ),
            ],
            root=IRNode(
                tag="body",
                role="container",
                strategy=ConversionStrategy.COMPOSITE,
                children=[
                    IRNode(
                        tag="button",
                        role="widget",
                        strategy=ConversionStrategy.DIRECT,
                        text="Run",
                        events={
                            "click": [
                                IRLetAction(
                                    "x", IRType.int(), IRLiteralExpr(10, IRType.int())
                                ),
                                IRIfAction(
                                    condition=IRLiteralExpr(True, IRType.bool()),
                                    then_actions=[
                                        # Evaluates outer x before declaring inner shadowed x.
                                        IRLetAction(
                                            "x",
                                            IRType.int(),
                                            IRBinaryExpr(
                                                "+",
                                                IRVarRefExpr("local", "x"),
                                                IRLiteralExpr(5, IRType.int()),
                                            ),
                                        ),
                                        IRLetAction(
                                            "in",
                                            IRType.string(),
                                            IRFieldAccessExpr(
                                                IRVarRefExpr("state", "profile"), "name"
                                            ),
                                        ),
                                        IRSetStateAction(
                                            "count", IRVarRefExpr("local", "x")
                                        ),
                                        IRSetFieldAction(
                                            IRVarRefExpr("state", "profile"),
                                            IRVarRefExpr("local", "in"),
                                            field_path=("name",),
                                        ),
                                    ],
                                    else_actions=[
                                        # Separate sibling scope can reuse `x` cleanly.
                                        IRLetAction(
                                            "x",
                                            IRType.int(),
                                            IRLiteralExpr(99, IRType.int()),
                                        ),
                                        IRSetStateAction(
                                            "count", IRVarRefExpr("local", "x")
                                        ),
                                    ],
                                ),
                                IRSetStateAction(
                                    "count", IRVarRefExpr("local", "x")
                                ),
                            ]
                        },
                    )
                ],
            ),
        )
        res = compile_ir(doc)
        self.assertIn("let local-x = 10;", res.code)
        self.assertIn("let local-x-2 = local-x + 5;", res.code)
        self.assertIn("let local-in = root.profile.name;", res.code)
        self.assertIn("root.count = local-x-2;", res.code)
        self.assertIn("root.profile.name = local-in;", res.code)
        self.assertIn("root.count = local-x;", res.code)
        self.assertEqual([d for d in res.diagnostics if d.level == "warning"], [])

    def test_typed_assignment_targets_and_readonly_rejections(self) -> None:
        user_s, todo_s, nested_s = self._make_structs()
        child_comp = IRComponent(
            name="Editor",
            props=[
                IRPropDecl("roFlag", IRType.bool(), visibility="in"),
                IRPropDecl("rwFlag", IRType.bool(), visibility="in-out"),
            ],
            root=IRNode(
                tag="button",
                role="widget",
                strategy=ConversionStrategy.DIRECT,
                text="Toggle",
                events={
                    "click": [
                        IRSetFieldAction(
                            IRVarRefExpr("prop", "rwFlag"),
                            IRUnaryExpr("!", IRVarRefExpr("prop", "rwFlag")),
                        ),
                        IRSetFieldAction(
                            IRVarRefExpr("prop", "roFlag"),
                            IRLiteralExpr(True, IRType.bool()),
                        ),
                    ]
                },
            ),
        )
        doc = IRDocument(
            title="AssignTargets",
            structs=[user_s, todo_s, nested_s],
            components=[child_comp],
            state=[
                IRStateDecl("idx", IRType.int(), IRLiteralExpr(0, IRType.int())),
                IRStateDecl(
                    "profile",
                    IRType.struct_ref("UserProfile"),
                    IRStructLiteralExpr(
                        "UserProfile",
                        {
                            "name": IRLiteralExpr("Ada", IRType.string()),
                            "active": IRLiteralExpr(True, IRType.bool()),
                        },
                    ),
                ),
                IRStateDecl(
                    "nested",
                    IRType.struct_ref("NestedState"),
                    IRStructLiteralExpr(
                        "NestedState",
                        {
                            "title": IRLiteralExpr("Main", IRType.string()),
                            "meta": IRStructLiteralExpr(
                                "UserProfile",
                                {
                                    "name": IRLiteralExpr("Grace", IRType.string()),
                                    "active": IRLiteralExpr(False, IRType.bool()),
                                },
                            ),
                        },
                    ),
                ),
                IRStateDecl(
                    "items",
                    IRType.list_of(IRType.struct_ref("TodoItem")),
                    IRListLiteralExpr(
                        [
                            IRStructLiteralExpr(
                                "TodoItem",
                                {
                                    "id": IRLiteralExpr(1, IRType.int()),
                                    "label": IRLiteralExpr("One", IRType.string()),
                                    "done": IRLiteralExpr(False, IRType.bool()),
                                },
                            )
                        ],
                        IRType.struct_ref("TodoItem"),
                    ),
                ),
            ],
            constants=[
                IRConstDecl("fixedNum", IRType.int(), IRLiteralExpr(7, IRType.int())),
            ],
            root=IRNode(
                tag="body",
                role="container",
                strategy=ConversionStrategy.COMPOSITE,
                children=[
                    IRNode(
                        tag="button",
                        role="widget",
                        strategy=ConversionStrategy.DIRECT,
                        text="Mutate",
                        events={
                            "click": [
                                IRSetFieldAction(
                                    IRVarRefExpr("state", "profile"),
                                    IRLiteralExpr("Linus", IRType.string()),
                                    field_path=("name",),
                                ),
                                IRSetFieldAction(
                                    IRFieldAccessExpr(
                                        IRVarRefExpr("state", "nested"), "meta"
                                    ),
                                    IRLiteralExpr("Updated", IRType.string()),
                                    field_path=("name",),
                                ),
                                IRSetFieldAction(
                                    IRIndexExpr(
                                        IRVarRefExpr("state", "items"),
                                        IRVarRefExpr("state", "idx"),
                                    ),
                                    IRStructLiteralExpr(
                                        "TodoItem",
                                        {
                                            "id": IRLiteralExpr(2, IRType.int()),
                                            "label": IRLiteralExpr("Two", IRType.string()),
                                            "done": IRLiteralExpr(True, IRType.bool()),
                                        },
                                    ),
                                ),
                                IRSetFieldAction(
                                    IRIndexExpr(
                                        IRVarRefExpr("state", "items"),
                                        IRVarRefExpr("state", "idx"),
                                    ),
                                    IRUnaryExpr(
                                        "!",
                                        IRFieldAccessExpr(
                                            IRIndexExpr(
                                                IRVarRefExpr("state", "items"),
                                                IRVarRefExpr("state", "idx"),
                                            ),
                                            "done",
                                        ),
                                    ),
                                    field_path=("done",),
                                ),
                                # Invalid targets must emit diagnostics, never bad Slint.
                                IRLetAction(
                                    "tmp", IRType.int(), IRLiteralExpr(1, IRType.int())
                                ),
                                IRSetFieldAction(
                                    IRVarRefExpr("local", "tmp"),
                                    IRLiteralExpr(2, IRType.int()),
                                ),
                                IRSetFieldAction(
                                    IRVarRefExpr("const", "fixedNum"),
                                    IRLiteralExpr(3, IRType.int()),
                                ),
                            ]
                        },
                    ),
                    IRRepeatNode(
                        iterable=IRVarRefExpr("state", "items"),
                        item_name="item",
                        index_name="i",
                        template=IRNode(
                            tag="button",
                            role="widget",
                            strategy=ConversionStrategy.DIRECT,
                            text="Row",
                            events={
                                "click": [
                                    IRSetFieldAction(
                                        IRVarRefExpr("loop_item", "item"),
                                        IRUnaryExpr(
                                            "!",
                                            IRVarRefExpr("loop_item", "item", ("done",)),
                                        ),
                                        field_path=("done",),
                                    ),
                                    IRSetFieldAction(
                                        IRVarRefExpr("loop_index", "i"),
                                        IRLiteralExpr(0, IRType.int()),
                                    ),
                                ]
                            },
                        ),
                    ),
                ],
            ),
        )
        res = compile_ir(doc)
        self.assertIn("root.rw-flag = !root.rw-flag;", res.code)
        self.assertIn('root.profile.name = "Linus";', res.code)
        self.assertIn('root.nested.meta.name = "Updated";', res.code)
        self.assertIn(
            'root.items[root.idx] = { id: 2, label: "Two", done: true, tags: [] };',
            res.code,
        )
        self.assertIn("root.items[root.idx].done = !root.items[root.idx].done;", res.code)
        self.assertIn("item.done = !item.done;", res.code)

        warnings = [d.message for d in res.diagnostics if d.level == "warning"]
        self.assertTrue(any("read-only prop 'roFlag'" in m for m in warnings))
        self.assertTrue(any("cannot mutate local reference 'tmp'" in m for m in warnings))
        self.assertTrue(any("cannot mutate const reference 'fixedNum'" in m for m in warnings))
        self.assertTrue(any("cannot mutate loop_index reference 'i'" in m for m in warnings))

    def test_collection_mutate_actions_nested_and_invalid(self) -> None:
        user_s, todo_s, nested_s = self._make_structs()
        doc = IRDocument(
            title="CollectionMutate",
            structs=[user_s, todo_s, nested_s],
            state=[
                IRStateDecl("count", IRType.int(), IRLiteralExpr(0, IRType.int())),
                IRStateDecl(
                    "emptyItems",
                    IRType.list_of(IRType.struct_ref("TodoItem")),
                    IRListLiteralExpr([], IRType.struct_ref("TodoItem")),
                ),
                IRStateDecl(
                    "matrix",
                    IRType.list_of(IRType.list_of(IRType.int())),
                    IRListLiteralExpr(
                        [
                            IRListLiteralExpr(
                                [IRLiteralExpr(1, IRType.int())], IRType.int()
                            )
                        ],
                        IRType.list_of(IRType.int()),
                    ),
                ),
                IRStateDecl(
                    "nested",
                    IRType.struct_ref("NestedState"),
                    IRStructLiteralExpr(
                        "NestedState",
                        {
                            "title": IRLiteralExpr("S", IRType.string()),
                            "meta": IRStructLiteralExpr(
                                "UserProfile",
                                {
                                    "name": IRLiteralExpr("A", IRType.string()),
                                    "active": IRLiteralExpr(True, IRType.bool()),
                                },
                            ),
                        },
                    ),
                ),
            ],
            root=IRNode(
                tag="body",
                role="container",
                strategy=ConversionStrategy.COMPOSITE,
                children=[
                    IRNode(
                        tag="button",
                        role="widget",
                        strategy=ConversionStrategy.DIRECT,
                        text="Ops",
                        events={
                            "click": [
                                IRCollectionMutateAction(
                                    target=IRVarRefExpr("state", "emptyItems"),
                                    op="push",
                                    value=IRStructLiteralExpr(
                                        "TodoItem",
                                        {
                                            "id": IRLiteralExpr(1, IRType.int()),
                                            "label": IRLiteralExpr("A", IRType.string()),
                                            "done": IRLiteralExpr(False, IRType.bool()),
                                        },
                                    ),
                                ),
                                IRCollectionMutateAction(
                                    target=IRVarRefExpr("state", "emptyItems"),
                                    op="insert",
                                    index=IRLiteralExpr(0, IRType.int()),
                                    value=IRStructLiteralExpr(
                                        "TodoItem",
                                        {
                                            "id": IRLiteralExpr(2, IRType.int()),
                                            "label": IRLiteralExpr("B", IRType.string()),
                                            "done": IRLiteralExpr(True, IRType.bool()),
                                        },
                                    ),
                                ),
                                IRCollectionMutateAction(
                                    target=IRVarRefExpr("state", "emptyItems"),
                                    op="remove",
                                    index=IRLiteralExpr(0, IRType.int()),
                                ),
                                IRCollectionMutateAction(
                                    target=IRFieldAccessExpr(
                                        IRVarRefExpr("state", "nested"), "tags"
                                    ),
                                    op="push",
                                    value=IRLiteralExpr("core", IRType.string()),
                                ),
                                IRCollectionMutateAction(
                                    target=IRIndexExpr(
                                        IRVarRefExpr("state", "matrix"),
                                        IRLiteralExpr(0, IRType.int()),
                                    ),
                                    op="push",
                                    value=IRLiteralExpr(9, IRType.int()),
                                ),
                                # Invalid: push on non-list int state.
                                IRCollectionMutateAction(
                                    target=IRVarRefExpr("state", "count"),
                                    op="push",
                                    value=IRLiteralExpr(5, IRType.int()),
                                ),
                            ]
                        },
                    ),
                    IRRepeatNode(
                        iterable=IRVarRefExpr("state", "emptyItems"),
                        item_name="item",
                        template=IRNode(
                            tag="button",
                            role="widget",
                            strategy=ConversionStrategy.DIRECT,
                            text="Tag",
                            events={
                                "click": [
                                    IRCollectionMutateAction(
                                        target=IRFieldAccessExpr(
                                            IRVarRefExpr("loop_item", "item"), "tags"
                                        ),
                                        op="push",
                                        value=IRLiteralExpr("x", IRType.string()),
                                    )
                                ]
                            },
                        ),
                    ),
                ],
            ),
        )
        res = compile_ir(doc)
        self.assertIn("in-out property <[TodoItem]> empty-items: [];", res.code)
        self.assertIn(
            'root.empty-items.push({ id: 1, label: "A", done: false, tags: [] });',
            res.code,
        )
        self.assertIn(
            'root.empty-items.insert(0, { id: 2, label: "B", done: true, tags: [] });',
            res.code,
        )
        self.assertIn("root.empty-items.remove(0);", res.code)
        self.assertIn('root.nested.tags.push("core");', res.code)
        self.assertIn("root.matrix[0].push(9);", res.code)
        self.assertIn('item.tags.push("x");', res.code)
        self.assertTrue(
            any(
                d.level == "warning" and "cannot perform 'push' on non-list target" in d.message
                for d in res.diagnostics
            )
        )

    def test_empty_mutable_list_initialization_for_state_props_and_structs(self) -> None:
        _, todo_s, _ = self._make_structs()
        comp = IRComponent(
            name="ListHolder",
            props=[
                IRPropDecl("rwList", IRType.list_of(IRType.string()), visibility="in-out"),
                IRPropDecl("roList", IRType.list_of(IRType.string()), visibility="in"),
            ],
            root=IRNode(tag="div", role="container", strategy=ConversionStrategy.COMPOSITE),
        )
        doc = IRDocument(
            title="EmptyListInit",
            structs=[todo_s],
            components=[comp],
            state=[
                IRStateDecl(
                    "empty",
                    IRType.list_of(IRType.struct_ref("TodoItem")),
                    IRListLiteralExpr([], IRType.struct_ref("TodoItem")),
                ),
                IRStateDecl(
                    "single",
                    IRType.struct_ref("TodoItem"),
                    IRStructLiteralExpr(
                        "TodoItem",
                        {
                            "id": IRLiteralExpr(1, IRType.int()),
                            "label": IRLiteralExpr("Init", IRType.string()),
                            "done": IRLiteralExpr(False, IRType.bool()),
                        },
                    ),
                ),
            ],
            root=IRNode(
                tag="body",
                role="container",
                strategy=ConversionStrategy.COMPOSITE,
                children=[IRComponentInstance("ListHolder")],
            ),
        )
        res = compile_ir(doc)
        self.assertIn("in-out property <[string]> rw-list: [];", res.code)
        self.assertIn("in property <[string]> ro-list;", res.code)
        self.assertNotIn("in property <[string]> ro-list: [];", res.code)
        self.assertIn("in-out property <[TodoItem]> empty: [];", res.code)
        self.assertIn(
            'in-out property <TodoItem> single: { id: 1, label: "Init", done: false, tags: [] };',
            res.code,
        )

    def test_two_way_bindings_struct_repeater_and_non_bindable_fallback(self) -> None:
        user_s, todo_s, _ = self._make_structs()
        doc = IRDocument(
            title="TwoWay",
            structs=[user_s, todo_s],
            state=[
                IRStateDecl(
                    "profile",
                    IRType.struct_ref("UserProfile"),
                    IRStructLiteralExpr(
                        "UserProfile",
                        {
                            "name": IRLiteralExpr("Ada", IRType.string()),
                            "active": IRLiteralExpr(True, IRType.bool()),
                        },
                    ),
                ),
                IRStateDecl(
                    "items",
                    IRType.list_of(IRType.struct_ref("TodoItem")),
                    IRListLiteralExpr([], IRType.struct_ref("TodoItem")),
                ),
            ],
            root=IRNode(
                tag="body",
                role="container",
                strategy=ConversionStrategy.COMPOSITE,
                children=[
                    IRNode(
                        tag="input",
                        role="input",
                        strategy=ConversionStrategy.DIRECT,
                        attributes={"type": "text"},
                        dynamic_attributes={
                            "value": IRVarRefExpr("state", "profile", ("name",))
                        },
                    ),
                    IRNode(
                        tag="input",
                        role="input",
                        strategy=ConversionStrategy.DIRECT,
                        attributes={"type": "text"},
                        dynamic_attributes={
                            "value": IRFieldAccessExpr(
                                IRIndexExpr(
                                    IRVarRefExpr("state", "items"),
                                    IRLiteralExpr(0, IRType.int()),
                                ),
                                "label",
                            )
                        },
                    ),
                    IRRepeatNode(
                        iterable=IRVarRefExpr("state", "items"),
                        item_name="item",
                        template=IRNode(
                            tag="div",
                            role="container",
                            strategy=ConversionStrategy.COMPOSITE,
                            children=[
                                IRNode(
                                    tag="input",
                                    role="input",
                                    strategy=ConversionStrategy.DIRECT,
                                    attributes={"type": "text"},
                                    dynamic_attributes={
                                        "value": IRVarRefExpr("loop_item", "item", ("label",))
                                    },
                                ),
                                IRNode(
                                    tag="input",
                                    role="input",
                                    strategy=ConversionStrategy.DIRECT,
                                    attributes={"type": "checkbox"},
                                    dynamic_attributes={
                                        "checked": IRVarRefExpr("loop_item", "item", ("done",))
                                    },
                                ),
                            ],
                        ),
                    ),
                ],
            ),
        )
        res = compile_ir(doc)
        self.assertIn("text <=> root.profile.name;", res.code)
        self.assertIn("text: root.items[0].label;", res.code)
        self.assertNotIn("text <=> root.items[0].label;", res.code)
        self.assertIn("text <=> item.label;", res.code)
        self.assertIn("checked <=> item.done;", res.code)

    def test_optimizer_protects_loop_item_indexed_and_two_way_props(self) -> None:
        tree = [
            SlintNode(
                element="VerticalLayout",
                for_loop=("item", "idx", "root.items"),
                children=[
                    SlintNode(
                        element="Rectangle",
                        properties=[
                            SlintProperty("opacity", "item.alpha", "raw"),
                            SlintProperty("visible", "item.shown", "raw"),
                            SlintProperty("clip", "false", "raw"),
                        ],
                    ),
                    SlintNode(
                        element="Text",
                        properties=[
                            SlintProperty("opacity", "root.alphas[idx]", "raw"),
                            SlintProperty("text", "item.label", "raw"),
                        ],
                    ),
                    SlintNode(
                        element="LineEdit",
                        properties=[
                            SlintProperty("text", "item.label", "two_way"),
                        ],
                    ),
                ],
            )
        ]
        _eliminate_redundant_properties_in_tree(tree, parent_element="Window")
        rect_props = {p.name: p.value for p in tree[0].children[0].properties}  # type: ignore[union-attr]
        text_props = {p.name: p.value for p in tree[0].children[1].properties}  # type: ignore[union-attr]
        edit_props = {p.name: (p.value, p.kind) for p in tree[0].children[2].properties}  # type: ignore[union-attr]
        self.assertEqual(rect_props.get("opacity"), "item.alpha")
        self.assertEqual(rect_props.get("visible"), "item.shown")
        self.assertNotIn("clip", rect_props)
        self.assertEqual(text_props.get("opacity"), "root.alphas[idx]")
        self.assertEqual(edit_props.get("text"), ("item.label", "two_way"))

    def test_filtered_repeater_spacing_and_diagnostics(self) -> None:
        _, todo_s, _ = self._make_structs()
        # Case 1: sole child inside VerticalLayout with gap: 8px -> moves spacing to padding-bottom.
        doc_sole = IRDocument(
            title="FilteredSole",
            structs=[todo_s],
            state=[
                IRStateDecl("onlyDone", IRType.bool(), IRLiteralExpr(False, IRType.bool())),
                IRStateDecl(
                    "items",
                    IRType.list_of(IRType.struct_ref("TodoItem")),
                    IRListLiteralExpr([], IRType.struct_ref("TodoItem")),
                ),
            ],
            root=IRNode(
                tag="body",
                role="container",
                strategy=ConversionStrategy.COMPOSITE,
                styles={"display": "flex", "flex-direction": "column", "gap": "8px"},
                children=[
                    IRRepeatNode(
                        iterable=IRVarRefExpr("state", "items"),
                        item_name="item",
                        index_name="i",
                        key_expr=IRVarRefExpr("loop_item", "item", ("id",)),
                        filter_condition=IRBinaryExpr(
                            "||",
                            IRUnaryExpr("!", IRVarRefExpr("state", "onlyDone")),
                            IRVarRefExpr("loop_item", "item", ("done",)),
                        ),
                        template=IRNode(
                            tag="div",
                            role="container",
                            strategy=ConversionStrategy.COMPOSITE,
                            styles={"height": "24px"},
                            children=[
                                IRNode(
                                    tag="span",
                                    role="text",
                                    strategy=ConversionStrategy.DIRECT,
                                    dynamic_text=IRVarRefExpr("loop_item", "item", ("label",)),
                                )
                            ],
                        ),
                    )
                ],
            ),
        )
        res_sole = compile_ir(doc_sole)
        self.assertIn("for item[i] in root.items : VerticalLayout {", res_sole.code)
        self.assertIn("if !root.only-done || item.done : VerticalLayout {", res_sole.code)
        self.assertIn("padding-bottom: 8px;", res_sole.code)
        self.assertNotIn("spacing: 0px;", res_sole.code)
        self.assertNotIn("spacing: 8px;", res_sole.code)
        infos = [d.message for d in res_sole.diagnostics if d.level == "info"]
        self.assertTrue(any("positional identity" in m for m in infos))
        self.assertTrue(any("source model" in m for m in infos))

        # Case 2: mixed siblings -> keeps outer spacing: 8px, wraps filtered repeater in 0-spacing box.
        doc_mixed = IRDocument(
            title="FilteredMixed",
            structs=[todo_s],
            state=[
                IRStateDecl("onlyDone", IRType.bool(), IRLiteralExpr(False, IRType.bool())),
                IRStateDecl(
                    "items",
                    IRType.list_of(IRType.struct_ref("TodoItem")),
                    IRListLiteralExpr([], IRType.struct_ref("TodoItem")),
                ),
            ],
            root=IRNode(
                tag="body",
                role="container",
                strategy=ConversionStrategy.COMPOSITE,
                styles={"display": "flex", "flex-direction": "column", "gap": "8px"},
                children=[
                    IRNode(tag="p", role="text", strategy=ConversionStrategy.DIRECT, text="Header"),
                    IRRepeatNode(
                        iterable=IRVarRefExpr("state", "items"),
                        item_name="item",
                        filter_condition=IRVarRefExpr("loop_item", "item", ("done",)),
                        template=IRNode(
                            tag="div",
                            role="container",
                            strategy=ConversionStrategy.COMPOSITE,
                            styles={"height": "24px"},
                        ),
                    ),
                    IRNode(tag="p", role="text", strategy=ConversionStrategy.DIRECT, text="Footer"),
                ],
            ),
        )
        res_mixed = compile_ir(doc_mixed)
        # Mixed container drops `spacing` and applies leading `padding-top` to filtered rows and trailing siblings.
        self.assertNotIn("spacing: 8px;", res_mixed.code)
        self.assertIn("padding-top: 8px;", res_mixed.code)
        self.assertNotIn("spacing: 0px;", res_mixed.code)


class TestPhase5BStructuredJS(unittest.TestCase):
    def test_spread_ast_and_override_order_in_js(self) -> None:
        from web_to_slint.javascript.script_ast import (
            JSArrayLiteral,
            JSObjectLiteral,
            JSSpreadElement,
            parse_javascript,
        )

        prog, diags = parse_javascript(
            "const a = { x: 1, y: 2 }; const b = { x: 9, ...a, y: 20, z: 3 }; const arr = [0, ...[1, 2], 3];"
        )
        self.assertEqual(diags, [])
        obj_b = prog.body[1].init  # type: ignore[union-attr]
        self.assertIsInstance(obj_b, JSObjectLiteral)
        self.assertEqual(obj_b.entries[0][0], "x")
        self.assertIsNone(obj_b.entries[1][0])
        self.assertIsInstance(obj_b.entries[1][1], JSSpreadElement)
        self.assertEqual([k for k, _ in obj_b.entries], ["x", None, "y", "z"])

        arr_e = prog.body[2].init  # type: ignore[union-attr]
        self.assertIsInstance(arr_e, JSArrayLiteral)
        self.assertIsInstance(arr_e.elements[1], JSSpreadElement)

    def test_vanilla_js_structured_state_spread_nested_updates_and_destructuring(self) -> None:
        html = """<!DOCTYPE html>
<html><head><title>JSStruct</title></head><body>
  <span id="out"></span>
  <span id="snap"></span>
  <button id="edit">Edit</button>
  <button id="spread">Spread</button>
  <script>
    let user = { name: "Ada", meta: { role: "dev", level: 1 } };
    const out = document.getElementById("out");
    const snap = document.getElementById("snap");
    const editBtn = document.getElementById("edit");
    const spreadBtn = document.getElementById("spread");

    out.textContent = `${user.name}:${user.meta.role}:${user.meta.level}`;

    editBtn.addEventListener("click", () => {
      const { name: prevName, meta: { role: prevRole } } = user;
      user.meta.role = "lead";
      user.meta.level++;
      user.meta.level += 2;
      snap.textContent = `${prevName}:${prevRole}`;
      out.textContent = `${user.name}:${user.meta.role}:${user.meta.level}`;
    });

    spreadBtn.addEventListener("click", () => {
      const override = { name: "Grace", meta: user.meta };
      user = { name: "Ignored", ...user, ...override };
      out.textContent = `${user.name}:${user.meta.role}:${user.meta.level}`;
    });
  </script>
</body></html>"""
        res = compile_html(html, enable_js=True)
        warnings = [d.message for d in res.diagnostics if d.level == "warning"]
        self.assertEqual(warnings, [], res.diagnostics)
        self.assertIn("export struct User {", res.code)
        self.assertIn("export struct UserMeta {", res.code)
        self.assertIn('root.user.meta.role = "lead";', res.code)
        self.assertIn("root.user.meta.level = root.user.meta.level + 1;", res.code)
        self.assertIn("root.user.meta.level = root.user.meta.level + 2;", res.code)
        # Destructuring snapshot emits a `let` local copy before mutating `root.user`.
        self.assertIn("let destruct-1 = root.user;", res.code)
        self.assertIn("destruct-1.name", res.code)
        self.assertIn("destruct-1.meta.role", res.code)

    def test_js_object_reference_equality_and_const_mutation_rejected(self) -> None:
        html = """<!DOCTYPE html>
<html><head><title>JSErrs</title></head><body>
  <span id="out"></span>
  <button id="btn">Go</button>
  <script>
    let a = { id: 1, name: "A" };
    let b = { id: 1, name: "A" };
    const frozen = { id: 2, name: "B" };
    const out = document.getElementById("out");
    document.getElementById("btn").addEventListener("click", () => {
      if (a === b) { out.textContent = "eq"; }
      frozen.name = "Nope";
    });
  </script>
</body></html>"""
        res = compile_html(html, enable_js=True)
        warnings = [d.message for d in res.diagnostics if d.level == "warning"]
        self.assertTrue(
            any("reference equality" in m for m in warnings),
            warnings,
        )
        self.assertTrue(
            any("mutating 'frozen' declared with 'const'" in m and "compiler limitation" in m for m in warnings),
            warnings,
        )
        self.assertNotIn("root.a == root.b", res.code)
        self.assertNotIn('root.frozen.name = "Nope";', res.code)


    def test_js_array_destructuring_holes_and_destructured_param(self) -> None:
        html = """<!DOCTYPE html>
<html><head><title>JSDestruct</title></head><body>
  <span id="out"></span>
  <button id="btn">Run</button>
  <script>
    const arr = ["first", "second", "third"];
    const [head, , third, missing = "fallback"] = arr;
    const out = document.getElementById("out");
    function formatPair({ a, b }) {
      out.textContent = `${a}-${b}`;
    }
    document.getElementById("btn").addEventListener("click", () => {
      formatPair({ a: head, b: `${third}:${missing}` });
    });
  </script>
</body></html>"""
        res = compile_html(html, enable_js=True)
        warnings = [d.message for d in res.diagnostics if d.level == "warning"]
        self.assertEqual(warnings, [], res.diagnostics)
        self.assertIn("first-third:fallback", res.code)


class TestPhase5CDynamicCollectionsJS(unittest.TestCase):
    def test_static_destructuring_distinguishes_null_from_undefined(self) -> None:
        from web_to_slint.javascript.expression_lowerer import JSLoweringEnv, try_eval_static
        from web_to_slint.javascript.script_ast import JS_UNDEFINED, parse_javascript
        from web_to_slint.javascript.struct_types import bind_destructuring_pattern

        prog, diags = parse_javascript(
            "const obj = { a: null, b: undefined };"
            "const { a = 'defA', b = 'defB', c = 'defC' } = obj;"
            "const arr = [null, undefined];"
            "const [x = 1, y = 2, z = 3] = arr;"
        )
        self.assertEqual(diags, [])
        env = JSLoweringEnv()
        ok, obj_val = try_eval_static(prog.body[0].init, env)  # type: ignore[union-attr]
        self.assertTrue(ok)
        self.assertIsNone(obj_val["a"])
        self.assertIs(obj_val["b"], JS_UNDEFINED)
        warns: list[str] = []
        bs, b_ok = bind_destructuring_pattern(
            prog.body[1].pattern,  # type: ignore[union-attr]
            IRLiteralExpr(None, IRType.unknown()),
            IRType.unknown(),
            None,
            lambda lvl, msg, _sp: warns.append(msg) if lvl == "warning" else None,
            prog.body[1].span,  # type: ignore[union-attr]
            static_source=obj_val,
            has_static=True,
            eval_default_fn=lambda de: (lambda r: (r[0], r[1], None, IRType.unknown()))(try_eval_static(de, env)),
        )
        self.assertTrue(b_ok)
        self.assertEqual(warns, [])
        bmap = {b[0]: b[3] for b in bs}
        self.assertIsNone(bmap["a"])          # null MUST NOT trigger default
        self.assertEqual(bmap["b"], "defB")   # undefined triggers default
        self.assertEqual(bmap["c"], "defC")   # missing triggers default

        ok_a, arr_val = try_eval_static(prog.body[2].init, env)  # type: ignore[union-attr]
        self.assertTrue(ok_a)
        bs_a, ba_ok = bind_destructuring_pattern(
            prog.body[3].pattern,  # type: ignore[union-attr]
            IRLiteralExpr(None, IRType.unknown()),
            IRType.unknown(),
            None,
            lambda lvl, msg, _sp: warns.append(msg) if lvl == "warning" else None,
            prog.body[3].span,  # type: ignore[union-attr]
            static_source=arr_val,
            has_static=True,
            eval_default_fn=lambda de: (lambda r: (r[0], r[1], None, IRType.unknown()))(try_eval_static(de, env)),
        )
        self.assertTrue(ba_ok)
        amap = {b[0]: b[3] for b in bs_a}
        self.assertIsNone(amap["x"])          # null MUST NOT trigger default
        self.assertEqual(amap["y"], 2)        # undefined triggers default
        self.assertEqual(amap["z"], 3)        # OOB triggers default

    def test_static_nested_null_destructuring_warns(self) -> None:
        from web_to_slint.javascript.expression_lowerer import JSLoweringEnv, try_eval_static
        from web_to_slint.javascript.script_ast import parse_javascript
        from web_to_slint.javascript.struct_types import bind_destructuring_pattern

        prog, _ = parse_javascript("const { meta: { role } } = { meta: null };")
        env = JSLoweringEnv()
        _, obj_val = try_eval_static(prog.body[0].init, env)  # type: ignore[union-attr]
        warns: list[str] = []
        _, ok = bind_destructuring_pattern(
            prog.body[0].pattern,  # type: ignore[union-attr]
            IRLiteralExpr(None, IRType.unknown()),
            IRType.unknown(),
            None,
            lambda lvl, msg, _sp: warns.append(msg) if lvl == "warning" else None,
            prog.body[0].span,  # type: ignore[union-attr]
            static_source=obj_val,
            has_static=True,
        )
        self.assertFalse(ok)
        self.assertTrue(any("null" in w for w in warns), warns)

    def test_js_reactive_arrays_push_unshift_pop_shift_splice_and_bounds(self) -> None:
        html = """<!DOCTYPE html>
<html><head><title>JSArrays</title></head><body>
  <span id="out"></span>
  <span id="len"></span>
  <button id="pushBtn">Push</button>
  <button id="unshiftBtn">Unshift</button>
  <button id="popBtn">Pop</button>
  <button id="shiftBtn">Shift</button>
  <button id="spliceNeg">SpliceNeg</button>
  <button id="spliceRep">SpliceRep</button>
  <button id="extBtn">Extend</button>
  <button id="clearBtn">Clear</button>
  <button id="oobBtn">OOB</button>
  <script>
    let items = [];
    let lastLen = 0;
    let lastPopped = "";
    const out = document.getElementById("out");
    const lenEl = document.getElementById("len");

    document.getElementById("pushBtn").addEventListener("click", () => {
      const n = items.push("a", "b");
      lastLen = n;
      lenEl.textContent = String(n);
    });
    document.getElementById("unshiftBtn").addEventListener("click", () => {
      const n = items.unshift("x", "y");
      lastLen = n;
      lenEl.textContent = String(n);
    });
    document.getElementById("popBtn").addEventListener("click", () => {
      if (items.length > 0) {
        const v = items.pop();
        lastPopped = v;
        out.textContent = v;
      }
    });
    document.getElementById("shiftBtn").addEventListener("click", () => {
      if (items.length > 0) {
        const v = items.shift();
        lastPopped = v;
        out.textContent = v;
      }
    });
    document.getElementById("spliceNeg").addEventListener("click", () => {
      items.splice(-1, 1);
    });
    document.getElementById("spliceRep").addEventListener("click", () => {
      items.splice(1, 1, "z");
    });
    document.getElementById("extBtn").addEventListener("click", () => {
      items[items.length] = "end";
    });
    document.getElementById("clearBtn").addEventListener("click", () => {
      items.length = 0;
    });
    document.getElementById("oobBtn").addEventListener("click", () => {
      if (items[5] === undefined) { out.textContent = "missing"; }
    });
  </script>
</body></html>"""
        res = compile_html(html, enable_js=True)
        warnings = [d.message for d in res.diagnostics if d.level == "warning"]
        self.assertEqual(warnings, [], res.diagnostics)
        self.assertIn("in-out property <[string]> items: [];", res.code)
        self.assertIn('root.items.push("a");', res.code)
        self.assertIn('root.items.push("b");', res.code)
        self.assertIn('root.items.insert(0, "x");', res.code)
        self.assertIn('root.items.insert(1, "y");', res.code)
        self.assertIn('root.items.push("end");', res.code)
        self.assertIn("root.items = [];", res.code)
        self.assertIn("max(root.items.length + -1, 0)", res.code)
        self.assertIn("(5 < 0) || (5 >= root.items.length)", res.code)

    def test_js_unguarded_pop_captured_splice_dynamic_dc_and_array_eq_rejected(self) -> None:
        html = """<!DOCTYPE html>
<html><head><title>JSErr</title></head><body>
  <button id="b1">B1</button>
  <script>
    let items = ["a", "b"];
    let other = ["a", "b"];
    let k = 1;
    let flag = false;
    document.getElementById("b1").addEventListener("click", () => {
      const p = items.pop();
      const s = items.shift();
      const r = items.splice(0, 1);
      items.splice(0, k);
      items.length = 5;
      if (items === other) { flag = true; }
    });
  </script>
</body></html>"""
        res = compile_html(html, enable_js=True)
        warnings = [d.message for d in res.diagnostics if d.level == "warning"]
        self.assertTrue(any(".pop()" in w and "length > 0" in w for w in warnings), warnings)
        self.assertTrue(any(".shift()" in w and "length > 0" in w for w in warnings), warnings)
        self.assertTrue(any(".splice()" in w and "removed-elements" in w for w in warnings), warnings)
        self.assertTrue(any("deleteCount" in w for w in warnings), warnings)
        self.assertTrue(any("non-zero '.length'" in w for w in warnings), warnings)
        self.assertTrue(any("array reference equality" in w for w in warnings), warnings)

    def test_static_array_methods_compile_time_evaluation(self) -> None:
        html = """<!DOCTYPE html>
<html><head><title>JSStatic</title></head><body>
  <span id="out"></span>
  <script>
    const nums = [1, 2, 3, 4];
    const summary = nums.filter(n => n % 2 === 0).map(n => n * 10).join("-");
    const total = nums.reduce((acc, n) => acc + n, 0);
    const tail = nums.at(-1);
    const mid = nums.slice(-3, -1).join(",");
    const has2 = nums.includes(2);
    const idx3 = nums.indexOf(3);
    const someBig = nums.some(n => n > 3);
    const allPos = nums.every(n => n > 0);
    const found = nums.find(n => n > 2);
    const fidx = nums.findIndex(n => n > 2);
    document.getElementById("out").textContent = `${summary}|${total}|${tail}|${mid}|${has2}|${idx3}|${someBig}|${allPos}|${found}|${fidx}`;
  </script>
</body></html>"""
        res = compile_html(html, enable_js=True)
        warnings = [d.message for d in res.diagnostics if d.level == "warning"]
        self.assertEqual(warnings, [], res.diagnostics)
        self.assertIn('private property <string> summary: "20-40";', res.code)
        self.assertIn("private property <int> total: 10;", res.code)
        self.assertIn("private property <int> tail: 4;", res.code)
        self.assertIn('private property <string> mid: "2,3";', res.code)
        self.assertIn("private property <bool> has2: true;", res.code)
        self.assertIn("private property <int> idx3: 2;", res.code)
        self.assertIn("private property <bool> some-big: true;", res.code)
        self.assertIn("private property <bool> all-pos: true;", res.code)
        self.assertIn("private property <int> found: 3;", res.code)
        self.assertIn("private property <int> fidx: 2;", res.code)

    def test_static_includes_rejects_object_equality(self) -> None:
        from web_to_slint.javascript.expression_lowerer import JSLoweringEnv, try_eval_static
        from web_to_slint.javascript.script_ast import parse_javascript

        prog, _ = parse_javascript("const items = [{ id: 1 }]; items.includes({ id: 1 });")
        env = JSLoweringEnv()
        _, items_val = try_eval_static(prog.body[0].init, env)  # type: ignore[union-attr]
        env.static_values["items"] = items_val
        ok, _ = try_eval_static(prog.body[1].expr, env)  # type: ignore[union-attr]
        self.assertFalse(ok)

    def test_filtered_repeater_leading_and_trailing_mixed_siblings(self) -> None:
        todo_struct = IRStruct(
            name="T",
            fields=[IRStructField("done", IRType.bool())],
        )
        doc = IRDocument(
            title="FiltLead",
            structs=[todo_struct],
            state=[IRStateDecl("items", IRType.list_of(IRType.struct_ref("T")), IRListLiteralExpr([], IRType.struct_ref("T")))],
            root=IRNode(
                tag="div",
                role="container",
                strategy=ConversionStrategy.COMPOSITE,
                styles={"display": "flex", "flex-direction": "column", "gap": "8px"},
                children=[
                    IRRepeatNode(
                        iterable=IRVarRefExpr("state", "items"),
                        item_name="it",
                        filter_condition=IRVarRefExpr("loop_item", "it", ("done",)),
                        template=IRNode(tag="div", role="container", strategy=ConversionStrategy.COMPOSITE, styles={"height": "24px"}),
                    ),
                    IRNode(tag="p", role="text", strategy=ConversionStrategy.DIRECT, text="Footer"),
                ],
            ),
        )
        res = compile_ir(doc)
        self.assertNotIn("spacing: 8px;", res.code)
        self.assertIn("padding-bottom: 8px;", res.code)

    def test_js_push_rejects_missing_required_struct_fields(self) -> None:
        html = """<!DOCTYPE html>
<html><head><title>JSReq</title></head><body>
  <button id="b">Add</button>
  <script>
    let items = [{ id: 1, title: "A", done: false }];
    document.getElementById("b").addEventListener("click", () => {
      items.push({ id: 2 });
    });
  </script>
</body></html>"""
        res = compile_html(html, enable_js=True)
        warnings = [d.message for d in res.diagnostics if d.level == "warning"]
        self.assertTrue(any("missing" in w for w in warnings), warnings)
        self.assertNotIn("root.items.push(", res.code)


class TestPhase5DEdgeCaseHardening(unittest.TestCase):
    def test_fractional_literal_and_runtime_float_indices_in_js(self) -> None:
        html = """<!DOCTYPE html>
<html><head><title>JSFracIdx</title></head><body>
  <span id="out"></span>
  <button id="b1">BadRead</button>
  <button id="b2">BadWrite</button>
  <button id="b3">BadSplice</button>
  <button id="b4">FloatRead</button>
  <script>
    let nums = [10, 20, 30];
    let fi = 1.5;
    document.getElementById("b1").addEventListener("click", () => {
      document.getElementById("out").textContent = String(nums[1.5]);
    });
    document.getElementById("b2").addEventListener("click", () => {
      nums[1.5] = 99;
    });
    document.getElementById("b3").addEventListener("click", () => {
      nums.splice(1.5, 1);
    });
    document.getElementById("b4").addEventListener("click", () => {
      document.getElementById("out").textContent = String(nums[fi]);
    });
  </script>
</body></html>"""
        res = compile_html(html, enable_js=True)
        warnings = [d.message for d in res.diagnostics if d.level == "warning"]
        self.assertTrue(any("fractional array index" in w for w in warnings), warnings)
        self.assertTrue(any("fractional '.splice()'" in w for w in warnings), warnings)
        self.assertTrue(any("runtime float array index" in w for w in warnings), warnings)
        self.assertNotIn("root.nums[1.5]", res.code)
        self.assertNotIn("root.nums[root.fi]", res.code)

    def test_runtime_float_write_and_splice_guarded_in_js(self) -> None:
        html = """<!DOCTYPE html>
<html><head><title>JSFloatW</title></head><body>
  <button id="bw">Write</button>
  <button id="bs">Splice</button>
  <script>
    let nums = [10, 20, 30];
    let fi = 1.5;
    document.getElementById("bw").addEventListener("click", () => {
      nums[fi] = 99;
    });
    document.getElementById("bs").addEventListener("click", () => {
      nums.splice(fi, 1, 77);
    });
  </script>
</body></html>"""
        res = compile_html(html, enable_js=True)
        self.assertIn("Math.floor(", res.code)
        self.assertIn("Math.ceil(", res.code)
        self.assertNotIn("root.nums[root.fi]", res.code)

    def test_js_type_mismatch_rejected_without_partial_mutation(self) -> None:
        html = """<!DOCTYPE html>
<html><head><title>JSTypeMis</title></head><body>
  <button id="bp">Push</button>
  <button id="bs">Splice</button>
  <button id="ba">Assign</button>
  <script>
    let nums = [1, 2, 3];
    document.getElementById("bp").addEventListener("click", () => {
      nums.push("bad");
    });
    document.getElementById("bs").addEventListener("click", () => {
      nums.splice(0, 1, "bad");
    });
    document.getElementById("ba").addEventListener("click", () => {
      nums[0] = "bad";
    });
  </script>
</body></html>"""
        res = compile_html(html, enable_js=True)
        warnings = [d.message for d in res.diagnostics if d.level == "warning"]
        self.assertGreaterEqual(sum(1 for w in warnings if "incompatible" in w), 3, warnings)
        self.assertNotIn('push("bad")', res.code)
        self.assertNotIn('.remove(', res.code)
        self.assertNotIn('= "bad"', res.code)

    def test_js_float_promotion_and_sparse_info(self) -> None:
        html = """<!DOCTYPE html>
<html><head><title>JSFloatPromo</title></head><body>
  <button id="bd">Div</button>
  <button id="bp">PushF</button>
  <button id="bs">Sparse</button>
  <script>
    let val = 1;
    let scores = [1, 2];
    document.getElementById("bd").addEventListener("click", () => {
      val = val / 2;
    });
    document.getElementById("bp").addEventListener("click", () => {
      scores.push(2.5);
    });
    document.getElementById("bs").addEventListener("click", () => {
      scores[9] = 4.0;
    });
  </script>
</body></html>"""
        res = compile_html(html, enable_js=True)
        self.assertIn("in-out property <float> val: 1;", res.code)
        self.assertIn("in-out property <[float]> scores: [1, 2];", res.code)
        infos = [d.message for d in res.diagnostics if d.level == "info"]
        self.assertTrue(any("does not extend sparse arrays" in m for m in infos), infos)

    def test_js_unguarded_empty_pop_and_shift_rejected(self) -> None:
        html = """<!DOCTYPE html>
<html><head><title>JSEmptyPop</title></head><body>
  <span id="out"></span>
  <button id="bp">Pop</button>
  <button id="bs">Shift</button>
  <script>
    let nums = [1];
    document.getElementById("bp").addEventListener("click", () => {
      const x = nums.pop();
      document.getElementById("out").textContent = String(x);
    });
    document.getElementById("bs").addEventListener("click", () => {
      const y = nums.shift();
      document.getElementById("out").textContent = String(y);
    });
  </script>
</body></html>"""
        res = compile_html(html, enable_js=True)
        warnings = [d.message for d in res.diagnostics if d.level == "warning"]
        self.assertTrue(any(".pop()" in w and "undefined" in w for w in warnings), warnings)
        self.assertTrue(any(".shift()" in w and "undefined" in w for w in warnings), warnings)

    def test_external_prop_models_and_loop_items_reject_collection_mutation(self) -> None:
        row_s = IRStruct(
            name="Bucket",
            fields=[
                IRStructField("label", IRType.string()),
                IRStructField("tags", IRType.list_of(IRType.string())),
            ],
        )
        comp = IRComponent(
            name="ExtView",
            props=[
                IRPropDecl("in_items", IRType.list_of(IRType.struct_ref("Bucket")), visibility="in"),
                IRPropDecl("inout_items", IRType.list_of(IRType.struct_ref("Bucket")), visibility="in-out"),
            ],
            root=IRNode(
                tag="div",
                role="container",
                strategy=ConversionStrategy.COMPOSITE,
                children=[
                    IRNode(
                        tag="button",
                        role="widget",
                        strategy=ConversionStrategy.DIRECT,
                        text="MutIn",
                        events={
                            "click": [
                                IRCollectionMutateAction(
                                    IRVarRefExpr("prop", "in_items"),
                                    "push",
                                    value=IRStructLiteralExpr(
                                        "Bucket",
                                        {
                                            "label": IRLiteralExpr("x", IRType.string()),
                                            "tags": IRListLiteralExpr([], IRType.string()),
                                        },
                                    ),
                                )
                            ]
                        },
                    ),
                    IRNode(
                        tag="button",
                        role="widget",
                        strategy=ConversionStrategy.DIRECT,
                        text="MutInOut",
                        events={
                            "click": [
                                IRCollectionMutateAction(
                                    IRVarRefExpr("prop", "inout_items"),
                                    "remove",
                                    index=IRLiteralExpr(0, IRType.int()),
                                )
                            ]
                        },
                    ),
                    IRRepeatNode(
                        iterable=IRVarRefExpr("prop", "inout_items"),
                        item_name="b",
                        template=IRNode(
                            tag="button",
                            role="widget",
                            strategy=ConversionStrategy.DIRECT,
                            text="MutItem",
                            events={
                                "click": [
                                    IRSetFieldAction(
                                        IRVarRefExpr("loop_item", "b", ("label",)),
                                        IRLiteralExpr("hack", IRType.string()),
                                    ),
                                    IRCollectionMutateAction(
                                        IRVarRefExpr("loop_item", "b", ("tags",)),
                                        "push",
                                        value=IRLiteralExpr("t", IRType.string()),
                                    ),
                                ]
                            },
                        ),
                    ),
                ],
            ),
        )
        doc = IRDocument(
            title="ExtModelTest",
            structs=[row_s],
            components=[comp],
            root=IRNode(tag="div", role="container", strategy=ConversionStrategy.COMPOSITE),
        )
        res = compile_ir(doc)
        warnings = [d.message for d in res.diagnostics if d.level == "warning"]
        self.assertTrue(any("externally supplied prop model 'in_items'" in w for w in warnings), warnings)
        self.assertTrue(any("externally supplied prop model 'inout_items'" in w for w in warnings), warnings)
        self.assertTrue(any("loop item 'b'" in w and "read-only or externally supplied" in w for w in warnings), warnings)
        self.assertNotIn(".push(", res.code)
        self.assertNotIn(".remove(", res.code)
        self.assertNotIn('"hack"', res.code)

    def test_float_model_push_insert_emits_slint_1191_codegen_warning(self) -> None:
        html = """<!DOCTYPE html>
<html><head><title>FloatPush</title></head><body>
  <button id="bp">Push</button>
  <button id="bu">Unshift</button>
  <script>
    let scores = [1, 2];
    document.getElementById("bp").addEventListener("click", () => {
      scores.push(2.5);
    });
    document.getElementById("bu").addEventListener("click", () => {
      scores.unshift(0.5);
    });
  </script>
</body></html>"""
        res = compile_html(html, enable_js=True)
        warnings = [d.message for d in res.diagnostics if d.level == "warning"]
        self.assertTrue(
            any("Slint 1.19.1 upstream Rust-codegen limitation" in w and "[float]" in w for w in warnings),
            warnings,
        )

    def test_js_float_promotion_forks_shared_struct_schema(self) -> None:
        html = """<!DOCTYPE html>
<html><head><title>JSFork</title></head><body>
  <button id="b">Div</button>
  <script>
    let a = [{ id: 1, val: 1 }];
    let b = [{ id: 1, val: 1 }];
    document.getElementById("b").addEventListener("click", () => {
      a[0].val = a[0].val / 2;
    });
  </script>
</body></html>"""
        res = compile_html(html, enable_js=True)
        self.assertIn("in-out property <[A]> a:", res.code)
        self.assertIn("in-out property <[B]> b:", res.code)
        self.assertIn("val: float,", res.code)
        self.assertIn("val: int,", res.code)


if __name__ == "__main__":
    unittest.main()
