"""Phase 4 regression tests: Modern CSS (Cascade Level 5, @layer, @property, @supports,
nesting, escapes, :is/:where/:host, MQ4 ranges), css_color, css_math, visual fallbacks,
Vite integration, multi-chunk bundles, and inline/sprite SVG support.
"""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path

from bs4 import BeautifulSoup

from web_to_slint import compile_file, compile_html, compile_ir
from web_to_slint.ir import ConversionStrategy, IRDocument, IRNode
from web_to_slint.assets import resolve_web_asset
from web_to_slint.css import (
    compute_raw_styles,
    compute_state_styles,
    compute_styles,
    extract_property_defs,
    media_condition_to_slint,
    parse_css_with_media,
    parse_declarations_with_important,
)
from web_to_slint.css_color import parse_css_color, rgba_to_hex
from web_to_slint.css_math import evaluate_css_math
from web_to_slint.vite import (
    discover_compiled_tailwind_css,
    extract_vite_base_url,
    has_tailwind_import,
    normalize_base_url,
)


def _first_tag(html: str, selector: str):
    soup = BeautifulSoup(html, "html.parser")
    return soup.select_one(selector)


class TestCascadeLevel5AndModernCSS(unittest.TestCase):
    def test_cascade_level5_layer_and_important_precedence(self) -> None:
        css = """
        @layer base, utilities;
        @layer base {
            p { color: red; background: #111 !important; border-color: #222 !important; }
        }
        @layer utilities {
            p { color: green; background: #333 !important; border-color: #444; }
        }
        p { color: blue; background: #555 !important; font-size: 14px; }
        """
        rules, _ = parse_css_with_media(css)
        tag = _first_tag('<p style="color: orange; font-size: 20px !important;">Hi</p>', "p")
        styles = compute_styles(tag, rules)
        # Normal: inline beats unlayered beats utilities beats base.
        self.assertEqual(styles["color"], "orange")
        # !important: reversed layers => base !important beats utilities !important beats unlayered !important.
        self.assertEqual(styles["background"], "#111")
        self.assertEqual(styles["border-color"], "#222")
        # !important inline wins over everything.
        self.assertEqual(styles["font-size"], "20px")

    def test_parse_declarations_with_important(self) -> None:
        decls, imp = parse_declarations_with_important(
            "color: red !important; color: blue; background: #000 ! important;"
        )
        self.assertEqual(decls["color"], "red")
        self.assertEqual(decls["background"], "#000")
        self.assertEqual(imp, frozenset({"color", "background"}))

    def test_property_defs_and_inherits_false(self) -> None:
        css = """
        @property --tw-ring-color { syntax: "*"; inherits: false; initial-value: #3b82f6; }
        @property --tw-inherited { syntax: "*"; inherits: true; initial-value: #10b981; }
        .parent { --tw-ring-color: #ef4444; --tw-inherited: #f59e0b; }
        .child { color: var(--tw-ring-color); background: var(--tw-inherited); }
        """
        pdefs = extract_property_defs(css)
        self.assertFalse(pdefs["--tw-ring-color"].inherits)
        self.assertEqual(pdefs["--tw-ring-color"].initial_value, "#3b82f6")
        self.assertTrue(pdefs["--tw-inherited"].inherits)

        res = compile_html(
            f'<style>{css}</style><div class="parent"><p class="child">X</p></div>'
        )
        # Non-inherited resets to @property initial-value (#3b82f6); inherited stays #f59e0b.
        self.assertIn("color: #3b82f6;", res.code)
        self.assertIn("background: #f59e0b;", res.code)

    def test_initial_custom_property_triggers_var_fallback(self) -> None:
        css = """
        :root { --tw-leading: initial; }
        h1 { font-size: var(--tw-leading, 32px); }
        """
        res = compile_html(f"<style>{css}</style><h1>Title</h1>")
        self.assertIn("font-size: 32px;", res.code)

    def test_supports_static_evaluation(self) -> None:
        css = """
        @supports (color: color-mix(in lab, red, red)) {
            .a { color: #123456; }
        }
        @supports (-webkit-hyphens: none) and (not (margin-trim: inline)) {
            .a { color: #ff0000; }
        }
        """
        rules, _ = parse_css_with_media(css)
        tag = _first_tag('<p class="a">Hi</p>', "p")
        self.assertEqual(compute_styles(tag, rules)["color"], "#123456")

    def test_css_nesting_and_escaped_tailwind_selectors(self) -> None:
        css = """
        .md\\:grid-cols-2 {
            @media (width >= 48rem) {
                grid-template-columns: repeat(2, minmax(0, 1fr));
            }
        }
        .bg-white\\/\\[0\\.03\\] {
            background-color: #ffffff08;
            &:hover {
                @media (hover: hover) {
                    background-color: #ffffff14;
                }
            }
        }
        """
        infos: list[str] = []
        rules, mrules = parse_css_with_media(css, assume_hover=True, info_messages=infos)
        self.assertTrue(any("hover" in m for m in infos))
        tag = _first_tag('<div class="md:grid-cols-2 bg-white/[0.03]"></div>', "div")
        self.assertEqual(compute_styles(tag, rules)["background"], "#ffffff08")
        states = compute_state_styles(tag, rules)
        self.assertEqual(states["hover"]["background"], "#ffffff14")
        self.assertEqual(len(mrules), 1)
        self.assertEqual(media_condition_to_slint(mrules[0].condition), "root.width >= 768px")

    def test_assume_hover_false_skips_hover_media(self) -> None:
        css = """
        @media (hover: hover) {
            .btn:hover { background: #112233; }
        }
        """
        infos: list[str] = []
        rules, _ = parse_css_with_media(css, assume_hover=False, info_messages=infos)
        self.assertEqual(rules, [])
        self.assertTrue(any("skipped" in m for m in infos))

    def test_is_where_host_specificity_and_mq4_ranges(self) -> None:
        css = """
        :host { --accent: #0ea5e9; }
        :where(#hero) { color: #111; }
        p { color: #222; }
        :is(.a, #hero) { background: #333; }
        .b { background: #444; }
        """
        rules, _ = parse_css_with_media(css)
        tag = _first_tag('<p id="hero" class="b">Hi</p>', "p")
        raw = compute_raw_styles(tag, rules)
        # :where(#hero) has (0,0,0) specificity so p (0,0,1) beats it.
        self.assertEqual(raw["color"], "#222")
        # :is(.a, #hero) has #hero's (1,0,0) specificity so it beats .b (0,1,0).
        self.assertEqual(raw["background"], "#333")
        self.assertEqual(media_condition_to_slint("(width>=40rem)"), "root.width >= 640px")
        self.assertEqual(
            media_condition_to_slint("(40rem <= width < 64rem)"),
            "root.width >= 640px && root.width < 1024px",
        )


class TestCSSColorAndMath(unittest.TestCase):
    def test_tailwind_v4_reference_colors(self) -> None:
        cases = [
            ("color-mix(in oklab, oklch(12.9% .042 264.695) 90%, transparent)", "#020618e6", 1),
            ("color-mix(in oklab, #fff 5%, transparent)", "#ffffff0d", 1),
            ("color-mix(in oklab, #fff 3%, transparent)", "#ffffff08", 1),
            ("color-mix(in oklab, oklch(51.1% .262 276.966) 20%, transparent)", "#4f39f633", 1),
            ("color-mix(in oklab, oklch(55.8% .288 302.321) 20%, transparent)", "#9810fa33", 1),
            ("color-mix(in oklab, oklch(71.5% .143 215.221) 20%, transparent)", "#00b7d733", 1),
            ("color-mix(in oklab, oklch(71.5% .143 215.221) 40%, transparent)", "#00b7d766", 1),
            ("color-mix(in oklab, oklch(12.9% .042 264.695) 60%, transparent)", "#02061899", 1),
            ("oklch(96.8% .007 247.896)", "#f1f5f9", 1),
            # Out-of-gamut emerald-400 documented within 2/255 under CSS Color 4 JND=0.02.
            ("oklch(76.5% .177 163.223)", "#00d492", 2),
        ]
        for expr, ref, tol in cases:
            rgba = parse_css_color(expr)
            self.assertIsNotNone(rgba, expr)
            got = rgba_to_hex(rgba)
            gr = [int(got[i : i + 2], 16) for i in range(1, len(got), 2)]
            rr = [int(ref[i : i + 2], 16) for i in range(1, len(ref), 2)]
            diff = max(abs(a - b) for a, b in zip(gr, rr))
            self.assertLessEqual(diff, tol, f"{expr}: {got} vs {ref} (diff={diff})")

    def test_modern_rgb_hsl_and_premultiplied_mix(self) -> None:
        self.assertEqual(rgba_to_hex(parse_css_color("rgb(255 0 128 / 50%)")), "#ff008080")
        self.assertEqual(rgba_to_hex(parse_css_color("hsl(0 100% 50% / 1)")), "#ff0000")
        self.assertEqual(
            rgba_to_hex(parse_css_color("color-mix(in srgb, #ff0000 50%, #0000ff 50%)")),
            "#800080",
        )

    def test_css_math_static_and_slint_clamp_order(self) -> None:
        self.assertEqual(evaluate_css_math("calc(.25rem * 5)"), "20px")
        self.assertEqual(evaluate_css_math("calc(1rem + 8px)"), "24px")
        self.assertEqual(evaluate_css_math("min(200px, 12rem)"), "192px")
        self.assertEqual(evaluate_css_math("max(16px, 2rem)"), "32px")
        self.assertEqual(evaluate_css_math("clamp(10px, 25px, 20px)"), "20px")
        # CSS clamp(min, val, max) MUST swap to Slint clamp(val, min, max)!
        self.assertEqual(
            evaluate_css_math("clamp(16px, 4vw, 48px)"),
            "clamp(root.width * 0.04, 16px, 48px)",
        )
        self.assertEqual(evaluate_css_math("calc(infinity * 1px)"), "9999px")


class TestVisualFallbacksAndShorthands(unittest.TestCase):
    def test_logical_shorthands_pill_radius_gradient_and_shadow_filter(self) -> None:
        html = """
        <style>
        .box {
            padding-inline: 16px 24px;
            padding-block: 8px;
            border-radius: calc(infinity * 1px);
            background-image: linear-gradient(to bottom right in oklab, #ffffff, #000000);
            box-shadow: 0 0 #0000, 0 0 #0000, 0 4px 12px rgba(0,0,0,0.5);
        }
        </style>
        <div class="box"><span>Hello</span></div>
        """
        res = compile_html(html)
        self.assertIn("padding-left: 16px;", res.code)
        self.assertIn("padding-right: 24px;", res.code)
        self.assertIn("padding-top: 8px;", res.code)
        self.assertIn("border-radius: min(self.width, self.height) / 2;", res.code)
        self.assertIn("@linear-gradient(135deg, #ffffff 0%, #000000 100%)", res.code)
        self.assertIn("drop-shadow-blur: 12px;", res.code)
        # Zero placeholders must NOT emit misleading multiple-shadow warning.
        self.assertFalse(any("multiple box-shadows" in d.message for d in res.diagnostics))

    def test_background_clip_text_keeps_headline_visible(self) -> None:
        html = """
        <style>
        h1 {
            background-image: linear-gradient(to bottom in oklab, #f8fafc, #94a3b8);
            background-clip: text;
            color: transparent;
        }
        </style>
        <h1>Visible Headline</h1>
        """
        res = compile_html(html)
        self.assertIn("color: #f8fafc;", res.code)
        self.assertNotIn("color: transparent;", res.code)
        self.assertNotIn("@linear-gradient", res.code)
        self.assertTrue(any("background-clip: text" in d.message for d in res.diagnostics))

    def test_filter_drop_shadow_and_centered_overlay(self) -> None:
        html = """
        <style>
        .parent { position: relative; width: 400px; height: 200px; }
        .glow {
            position: absolute;
            top: 0px;
            left: 50%;
            width: 100px;
            height: 50px;
            translate: calc(calc(1 / 2 * 100%) * -1) 0;
            filter: drop-shadow(0 0 #0000) drop-shadow(0 6px 12px #0000ff);
        }
        </style>
        <div class="parent"><div class="glow"></div></div>
        """
        res = compile_html(html)
        self.assertIn("x: (parent.width - self.width) / 2;", res.code)
        self.assertIn("drop-shadow-offset-y: 6px;", res.code)
        self.assertIn("drop-shadow-color: #0000ff;", res.code)

    def test_mobile_first_responsive_grid_defaults_to_one_column(self) -> None:
        html = """
        <style>
        .bento { display: grid; gap: 24px; }
        @media (width >= 48rem) {
            .bento { grid-template-columns: repeat(2, minmax(0, 1fr)); }
        }
        </style>
        <div class="bento">
            <div><span>Card A</span></div>
            <div><span>Card B</span></div>
        </div>
        """
        res = compile_html(html)
        self.assertIn("row: root.width >= 768px ? 0 : 1;", res.code)
        self.assertIn("col: root.width >= 768px ? 1 : 0;", res.code)


class TestViteIntegrationAndMultiChunk(unittest.TestCase):
    def test_base_url_extraction_and_asset_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "vite.config.ts").write_text(
                'import { defineConfig } from "vite";\nexport default defineConfig({ base: "/my-app/" });\n',
                encoding="utf-8",
            )
            (root / "assets").mkdir()
            logo = root / "assets" / "logo.png"
            logo.write_bytes(b"PNG")

            self.assertEqual(normalize_base_url("/my-app"), "/my-app/")
            self.assertEqual(extract_vite_base_url(root), "/my-app/")
            resolved, err = resolve_web_asset(
                "/my-app/assets/logo.png", web_root=root, base_url="/my-app/"
            )
            self.assertIsNone(err)
            self.assertEqual(resolved, logo.resolve())
            # Path traversal must still be rejected.
            esc, esc_err = resolve_web_asset(
                "/my-app/../../etc/passwd", web_root=root, base_url="/my-app/"
            )
            self.assertIsNone(esc)
            self.assertIn("escapes", esc_err or "")

    def test_tailwind_discovery_staleness_and_missing_warning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_css = root / "src" / "index.css"
            src_css.parent.mkdir(parents=True)
            src_css.write_text('@import "tailwindcss";\n', encoding="utf-8")
            self.assertTrue(has_tailwind_import(src_css.read_text()))

            # Missing dist/.
            found, diags = discover_compiled_tailwind_css(root, [src_css])
            self.assertEqual(found, [])
            self.assertTrue(any("no compiled stylesheet" in d.message for d in diags))

            # Create older dist CSS -> stale warning.
            dist_css = root / "dist" / "assets" / "app.css"
            dist_css.parent.mkdir(parents=True)
            dist_css.write_text(".a { color: red; }\n", encoding="utf-8")
            now = time.time()
            os.utime(dist_css, (now - 100, now - 100))
            os.utime(src_css, (now, now))
            found2, diags2 = discover_compiled_tailwind_css(root, [src_css])
            self.assertEqual(found2, [dist_css.resolve()])
            self.assertTrue(any("using compiled Tailwind stylesheet:" in d.message for d in diags2))
            self.assertTrue(any("may be stale" in d.message for d in diags2))

    def test_dynamic_import_warning_in_bundle(self) -> None:
        from web_to_slint.react.bundle_extractor import parse_react_bundle_html

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            html = (
                '<html><body><div id="root"></div>'
                '<script type="module" src="/entry.js"></script></body></html>'
            )
            (root / "index.html").write_text(html, encoding="utf-8")
            (root / "entry.js").write_text(
                'import "./chunk.js";\nimport("./lazy.js");\n',
                encoding="utf-8",
            )
            (root / "chunk.js").write_text('import "./entry.js";\n', encoding="utf-8")
            model = parse_react_bundle_html(html, root)
            self.assertTrue(
                any("dynamic import()" in d.message for d in model.diagnostics),
                model.diagnostics,
            )


class TestSVGSupportAndRotation(unittest.TestCase):
    def test_inline_svg_and_sprite_resolution_with_containment(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "icons.svg").write_text(
                '<svg xmlns="http://www.w3.org/2000/svg">'
                '<symbol id="star" viewBox="0 0 24 24">'
                '<path fill="currentColor" fill-rule="evenodd" d="M12 2L15 9L22 9L16 14L18 21L12 17L6 21L8 14L2 9L9 9Z"/>'
                "</symbol></svg>",
                encoding="utf-8",
            )
            html = """
            <style>.ico { width: 20px; height: 20px; color: #38bdf8; }</style>
            <svg class="ico"><use href="/icons.svg#star"></use></svg>
            <svg width="16" height="16" viewBox="0 0 16 16"><circle cx="8" cy="8" r="6" fill="#22c55e"></circle></svg>
            """
            res = compile_html(html, base_dir=root)
            self.assertEqual(res.code.count("Path {"), 2)
            self.assertIn("fill: #38bdf8;", res.code)
            self.assertIn("fill-rule: evenodd;", res.code)
            self.assertIn("fill: #22c55e;", res.code)

            # Traversal outside root must emit warning.
            esc = compile_html(
                '<svg><use href="/../../etc/passwd#x"></use></svg>', base_dir=root
            )
            self.assertTrue(any("escapes" in d.message for d in esc.diagnostics))

    def test_unsupported_svg_primitive_warning_and_image_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "a.png").write_bytes(b"PNG")
            html = """
            <style>img { rotate: -12deg; width: 40px; height: 40px; }</style>
            <img src="a.png">
            <svg viewBox="0 0 24 24"><defs></defs><filter id="blur"></filter><path d="M0 0L10 10" stroke="#fff" stroke-width="2"></path></svg>
            """
            res = compile_html(html, base_dir=root)
            self.assertIn("transform-rotation: -12deg;", res.code)
            self.assertTrue(
                any("unsupported SVG element <filter>" in d.message for d in res.diagnostics)
            )


class TestVisualPolishAndSpecificityFixes(unittest.TestCase):
    def test_mixed_text_node_inherits_color_and_responsive_font_size(self) -> None:
        html = """
        <style>
        .lead {
            color: #90a1b9;
            font-size: 16px;
            max-width: 576px;
            text-align: center;
        }
        @media (width >= 40rem) {
            .lead { font-size: 18px; }
        }
        .badge { color: #a4b3ff; }
        </style>
        <p class="lead">Edit <code class="badge">App.tsx</code> and save for <code class="badge">HMR</code>.</p>
        """
        res = compile_html(html)
        self.assertIn("FlexboxLayout {", res.code)
        self.assertIn("color: #90a1b9;", res.code)
        self.assertIn("font-size: root.width >= 640px ? 18px : 16px;", res.code)

    def test_svg_camelcase_stroke_width_and_default_stroke_width(self) -> None:
        html = """
        <div style="color: #7d87ff;">
          <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
            <path d="M2 2 L20 20" />
          </svg>
          <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor">
            <path d="M0 0 L10 10" />
          </svg>
        </div>
        """
        res = compile_html(html)
        self.assertIn("stroke: #7d87ff;", res.code)
        self.assertIn("stroke-width: 2px;", res.code)
        self.assertIn("stroke-width: 1px;", res.code)

    def test_overlay_stacking_order_opacity_and_blur_radial_fallback(self) -> None:
        html = """
        <style>
        .wrap { position: relative; width: 400px; height: 200px; }
        .glow {
            position: absolute;
            top: 0; left: 0; width: 200px; height: 200px;
            background-image: linear-gradient(45deg, #4f39f633, #00b7d733);
            filter: blur(64px);
        }
        .main { position: relative; z-index: 10; }
        .dots { position: absolute; inset: 0; opacity: 0.25; }
        </style>
        <div class="wrap">
            <div class="glow"></div>
            <div class="dots"></div>
            <main class="main"><span>Foreground</span></main>
        </div>
        """
        res = compile_html(html)
        self.assertIn("@radial-gradient(circle,", res.code)
        self.assertIn("#00000000 72%", res.code)
        self.assertIn("opacity: 0.25;", res.code)
        glow_idx = res.code.index("@radial-gradient(circle,")
        fg_idx = res.code.index('"Foreground"')
        self.assertLess(glow_idx, fg_idx, "ambient overlay must paint behind foreground flow layout")
        self.assertTrue(
            any("soft radial gradient fade" in d.message for d in res.diagnostics)
        )

    def test_mx_auto_max_width_and_unrolled_grid_defaults_to_one_column(self) -> None:
        from web_to_slint.ir import (
            ConversionStrategy,
            IRConstDecl,
            IRDocument,
            IRListLiteralExpr,
            IRLiteralExpr,
            IRNode,
            IRRepeatNode,
            IRType,
            IRVarRefExpr,
        )
        from web_to_slint import compile_ir

        html = """
        <style>
        .container { margin-left: auto; margin-right: auto; max-width: 1152px; }
        </style>
        <header class="container"><span>L</span><span>R</span></header>
        """
        res = compile_html(html)
        self.assertIn("width: min(parent.width, 1152px);", res.code)

        # Unrolled static-const repeater inside `display: grid` (no grid-template-columns) stacks in 1 col.
        item_node = IRNode(
            tag="div",
            role="container",
            strategy=ConversionStrategy.COMPOSITE,
            styles={"display": "flex"},
            dynamic_text=IRVarRefExpr("loop_item", "x"),
        )
        grid_root = IRNode(
            tag="div",
            role="container",
            strategy=ConversionStrategy.COMPOSITE,
            styles={"display": "grid", "gap": "12px"},
            children=[
                IRRepeatNode(
                    iterable=IRVarRefExpr("const", "items"),
                    item_name="x",
                    template=item_node,
                )
            ],
        )
        ir_doc = IRDocument(
            title="OneColGrid",
            root=IRNode(
                tag="body",
                role="container",
                strategy=ConversionStrategy.COMPOSITE,
                children=[grid_root],
            ),
            constants=[
                IRConstDecl(
                    "items",
                    IRType.list_of(IRType.string()),
                    IRListLiteralExpr(
                        [
                            IRLiteralExpr("A", IRType.string()),
                            IRLiteralExpr("B", IRType.string()),
                        ],
                        element_type=IRType.string(),
                    ),
                )
            ],
        )
        grid_res = compile_ir(ir_doc)
        self.assertIn("row: 1;", grid_res.code)
        self.assertNotIn("col: 1;", grid_res.code)

    def test_is_specificity_uses_max_of_all_arguments(self) -> None:
        css = """
        div:is(.a, #never-matches) { color: #112233; }
        div.a.b { color: #ff0000; }
        """
        rules, _ = parse_css_with_media(css)
        tag = _first_tag('<div class="a b">Test</div>', "div")
        # :is(.a, #never-matches) has specificity (1, 0, 1) > div.a.b (0, 2, 1)!
        self.assertEqual(compute_styles(tag, rules)["color"], "#112233")

    def test_viewport_scrollview_and_diagnostic_grouping(self) -> None:
        scrollable = compile_html(
            """
            <style>
            .page { min-height: 100vh; }
            @media (width >= 48rem) { p { font-size: 20px; } }
            p { line-height: 1.5; }
            </style>
            <div class="page"><p>A</p><p>B</p><p>C</p></div>
            """
        )
        self.assertIn("WebScrollView {", scrollable.code)
        self.assertTrue(
            any("line-height (1.5)" in d.message and "(3 occurrences)" in d.message for d in scrollable.diagnostics),
            scrollable.diagnostics,
        )

        fixed_body = compile_html(
            """
            <style>
            body { overflow: hidden; }
            .page { min-height: 100vh; }
            @media (width >= 48rem) { p { font-size: 20px; } }
            </style>
            <div class="page"><p>A</p></div>
            """
        )
        self.assertNotIn("WebScrollView {", fixed_body.code)

    def test_text_only_container_and_border_color_fallback(self) -> None:
        # 1. Self-contained React TSX project emits footer text & border-color divider.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_text(
                '<!doctype html><html><head><link rel="stylesheet" href="./styles.css"></head>'
                '<body><div id="root"></div><script type="module" src="/src/main.tsx"></script></body></html>',
                encoding="utf-8",
            )
            (root / "styles.css").write_text(
                "footer { border-top-style: solid; border-top-width: 1px; border-color: #ffffff0d; "
                "color: #62748e; text-align: center; padding: 24px 0; }",
                encoding="utf-8",
            )
            (root / "src").mkdir()
            (root / "src" / "main.tsx").write_text(
                "export function App() { return <footer>Built with Vite, React, and Tailwind CSS.</footer>; }\n"
                "export default App;\n",
                encoding="utf-8",
            )
            res = compile_file(root / "index.html", enable_react=True)
            footer_nodes = []

            def walk(node: object) -> None:
                if getattr(node, "element", None) == "Text":
                    props = {p.name: p.value for p in getattr(node, "properties", [])}
                    if props.get("text") == "Built with Vite, React, and Tailwind CSS.":
                        footer_nodes.append(props)
                for ch in getattr(node, "children", []):
                    walk(ch)

            walk(res.slint_doc)
            self.assertEqual(len(footer_nodes), 1, "expected 1 footer Text node")
            self.assertEqual(footer_nodes[0].get("color"), "#62748e")
            self.assertEqual(footer_nodes[0].get("horizontal-alignment"), "center")
            self.assertIn("background: #ffffff0d;", res.code)
            self.assertNotIn("background: #e5e7eb;", res.code)

        # 2. Directly constructed IR container carrying bare text must also emit Text.
        direct_ir = IRDocument(
            title="Direct IR Footer",
            root=IRNode(
                tag="body",
                role="container",
                strategy=ConversionStrategy.COMPOSITE,
                children=[
                    IRNode(
                        tag="footer",
                        role="container",
                        strategy=ConversionStrategy.COMPOSITE,
                        text="Direct IR footer",
                        styles={"color": "#62748e", "text-align": "center"},
                    )
                ],
            ),
            diagnostics=[],
        )
        direct_res = compile_ir(direct_ir)
        self.assertIn('text: "Direct IR footer";', direct_res.code)
        self.assertIn("color: #62748e;", direct_res.code)
        self.assertIn("horizontal-alignment: center;", direct_res.code)


class TestShorthandCascadeSurfaceAndWindowSizing(unittest.TestCase):
    def test_shorthand_vs_longhand_layers_and_resets(self) -> None:
        # Higher-layer shorthand overrides lower-layer longhand.
        r1 = compile_html(
            """
            <style>
            @layer base { .box { padding-top: 10px; margin-top: 8px; border-top-width: 1px; } }
            @layer utilities { .box { padding: 24px 12px; margin: 0; border-width: 2px; } }
            </style>
            <div class="box"><p>A</p></div>
            """
        )
        self.assertIn("padding-top: 24px;", r1.code)
        self.assertIn("padding-right: 12px;", r1.code)
        self.assertIn("border-width: 2px;", r1.code)
        self.assertNotIn("padding-top: 10px;", r1.code)
        self.assertNotIn("margin-top: 8px;", r1.code)

        # Later same-layer shorthand overrides earlier longhand; box-shadow: none resets lower shadow.
        r2 = compile_html(
            """
            <style>
            .card { padding-top: 10px; box-shadow: 0 4px 10px #00000040; }
            .card.flat { padding: 20px 8px; box-shadow: none; }
            </style>
            <div class="card flat"><p>B</p></div>
            """
        )
        self.assertIn("padding-top: 20px;", r2.code)
        self.assertNotIn("drop-shadow-blur:", r2.code)

    def test_media_longhand_over_base_shorthand_and_base_rank_gate(self) -> None:
        # Media longhand overriding base shorthand keeps base 16px on false branch (not 0px!).
        r1 = compile_html(
            """
            <style>
            .box { padding: 16px; }
            @media (width >= 768px) { .box { padding-top: 64px; } }
            </style>
            <div class="box"><p>Hi</p></div>
            """
        )
        self.assertIn("padding-top: root.width >= 768px ? 64px : 16px;", r1.code)
        self.assertIn("padding-right: 16px;", r1.code)

        # Lower-layer @media cannot override higher-layer base declaration.
        r2 = compile_html(
            """
            <style>
            @layer base { @media (min-width: 640px) { .t { font-size: 12px; } } }
            @layer utilities { .t { font-size: 18px; } }
            </style>
            <p class="t">Hi</p>
            """
        )
        self.assertIn("font-size: 18px;", r2.code)
        self.assertNotIn("12px", r2.code)

        # Overlapping @media conditions ordered by cascade rank (higher rank outermost).
        r3 = compile_html(
            """
            <style>
            @layer base, utilities;
            @layer base { .t { font-size: 14px; } }
            @layer utilities { @media (width >= 640px) { .t { font-size: 24px; } } }
            @layer base { @media (width >= 1024px) { .t { font-size: 12px; } } }
            </style>
            <p class="t">Hi</p>
            """
        )
        self.assertIn(
            "font-size: root.width >= 640px ? 24px : root.width >= 1024px ? 12px : 14px;",
            r3.code,
        )

    def test_state_local_vars_invalid_var_iacvt_and_shadow_color_mix(self) -> None:
        # State-local custom property overrides resolve inside :hover.
        r_hover = compile_html(
            """
            <style>
            :root { --accent: #ff0000; }
            .c { --accent: #00ff00; color: var(--accent); }
            .c:hover { --accent: #0000ff; color: var(--accent); }
            </style>
            <a class="c" href="#">Link</a>
            """
        )
        self.assertIn("color: link-ta-1.has-hover ? #0000ff : #00ff00;", r_hover.code)

        # Invalid var() substitution (IACVT) warns, resets declaration, never emits literal var(.
        r_iacvt = compile_html(
            """
            <style>
            .t { color: #00ff00; }
            .t.bad { color: var(--missing-var); }
            </style>
            <p class="t bad">Text</p>
            """
        )
        self.assertNotIn("var(", r_iacvt.code)
        self.assertNotIn("#00ff00", r_iacvt.code)
        self.assertTrue(any("unresolved CSS custom property '--missing-var'" in d.message for d in r_iacvt.diagnostics))

        # Nested color-mix() inside box-shadow resolves cleanly.
        r_shadow = compile_html(
            """
            <style>
            .s { box-shadow: 0 10px 15px -3px color-mix(in oklab, color-mix(in oklab, oklch(58.5% .233 277.117) 25%, transparent) 100%, transparent); }
            </style>
            <div class="s"><p>Hi</p></div>
            """
        )
        self.assertIn("drop-shadow-color: #625fff40;", r_shadow.code)
        self.assertNotIn("color-mix(", r_shadow.code)

    def test_overlay_stacking_css2_e2_order(self) -> None:
        # Positioned z-index: auto overlay BEFORE non-positioned flow paints AFTER (in front of) flow.
        r_auto = compile_html(
            """
            <style>
            .card { position: relative; }
            .badge { position: absolute; top: 8px; right: 8px; background: #fff; }
            </style>
            <div class="card">
              <span class="badge">LIVE</span>
              <p>Title</p>
            </div>
            """
        )
        self.assertLess(r_auto.code.index('"Title"'), r_auto.code.index('"LIVE"'))

        # Positioned z-index: auto overlay paints BEHIND flow sibling with positive z-index.
        r_behind = compile_html(
            """
            <style>
            .root { position: relative; }
            .glow { position: absolute; top: 0; left: 0; background: #6366f1; }
            .fg { position: relative; z-index: 10; }
            </style>
            <div class="root">
              <div class="glow"></div>
              <div class="fg"><p>Front</p></div>
            </div>
            """
        )
        self.assertLess(r_behind.code.index("#6366f1"), r_behind.code.index('"Front"'))

    def test_wrappers_hover_aspect_ratio_and_preferred_window(self) -> None:
        from web_to_slint import WindowConstraints

        html = """
        <style>
        @layer base { *, :before, :after { box-sizing: border-box; border: 0 solid; margin: 0; padding: 0; } }
        .page { min-height: 100vh; position: relative; }
        .dots { position: absolute; inset: 0; background-image: radial-gradient(#334155 1px, transparent 1px); background-size: 24px 24px; opacity: 0.25; }
        .hero-img { height: 144px; width: auto; filter: drop-shadow(0 0 35px #6366f159); }
        .rot-img { width: 40px; height: 40px; rotate: -12deg; filter: drop-shadow(0 4px 4px #00000026); }
        h1 { max-width: 768px; font-size: 48px; }
        @media (width >= 640px) { h1 { font-size: 60px; } }
        .lead { max-width: 576px; }
        .cta-inner { display: flex; align-items: center; gap: 8px; background: #020618e6; padding: 12px 24px; }
        :is(:where(.group):hover .gh-bg) { background: #02061899; }
        :is(:where(.group):hover .gh-txt) { color: #a4b3ff; }
        .card-link { display: flex; border-width: 1px; border-color: #ffffff0d; background: #0f172b99; color: #f1f5f9; }
        .card-link:hover { border-color: #625fff66; background: #0f172b; color: #ffffff; }
        .reset-btn { border-width: 1px; border-color: #ffffff1a; background: #ffffff0d; color: #cad5e2; padding: 12px 20px; }
        .reset-btn:hover { border-color: #ffffff33; background: #ffffff1a; color: #ffffff; }
        </style>
        <div class="page">
          <div class="dots"></div>
          <img class="hero-img" src="hero.png" width="170" height="179" />
          <img class="rot-img" src="logo.svg" />
          <h1>Build faster, ship sharper.</h1>
          <p class="lead">Edit <code>src/App.tsx</code> and save to see instant updates.</p>
          <button class="group"><span class="cta-inner gh-bg"><span>Count</span></span></button>
          <button class="reset-btn">Reset</button>
          <a class="group card-link" href="https://vite.dev/"><span class="gh-txt">Explore Vite</span><span>Social</span></a>
        </div>
        """
        res = compile_html(html)
        wp = {p.name: str(p.value) for p in res.slint_doc.properties}
        self.assertEqual(wp.get("preferred-width"), "1280px")
        self.assertEqual(wp.get("preferred-height"), "800px")
        self.assertEqual(wp.get("min-width"), "320px")
        self.assertEqual(wp.get("min-height"), "240px")

        # Preflight border: 0 solid must NOT wrap plain <h1> or <span> in Rectangle wrappers.
        self.assertIn("color: link-ta-2.has-hover ? #a4b3ff : #f1f5f9;", res.code)
        self.assertIn("color: link-ta-2.has-hover ? #ffffff : #f1f5f9;", res.code)
        self.assertIn("background: btn-ta-1.has-hover ? #02061899 : #020618e6;", res.code)
        self.assertIn("spacing: 8px;", res.code)
        self.assertIn("border-color: self.hovered ? #ffffff33 : #ffffff1a;", res.code)
        self.assertIn("text-color: self.hovered ? #ffffff : #cad5e2;", res.code)
        self.assertIn("width: 136.76px;", res.code)
        self.assertNotIn("clip: true;\n        Image {\n            source: @image-url(\"logo.svg\")", res.code)
        self.assertIn("max-width: 768px;", res.code)
        self.assertIn("max-width: 576px;", res.code)
        self.assertIn("wrap: word-wrap;", res.code)
        self.assertTrue(any("background-image pattern" in d.message for d in res.diagnostics))

        # Explicit preferred_width / preferred_height overrides and None disable work.
        r_pref = compile_html(html, window_constraints=WindowConstraints(preferred_width=1024, preferred_height=720))
        wp_pref = {p.name: str(p.value) for p in r_pref.slint_doc.properties}
        self.assertEqual(wp_pref.get("preferred-width"), "1024px")
        self.assertEqual(wp_pref.get("preferred-height"), "720px")

        r_none = compile_html(html, window_constraints=WindowConstraints(preferred_width=None, preferred_height=None))
        wp_none = {p.name: str(p.value) for p in r_none.slint_doc.properties}
        self.assertNotIn("preferred-width", wp_none)
        self.assertNotIn("preferred-height", wp_none)

        # Compact non-decoupled doc does NOT get 1280x800 fallback.
        r_compact = compile_html("<p>Tiny widget</p>")
        wp_compact = {p.name: str(p.value) for p in r_compact.slint_doc.properties}
        self.assertNotIn("preferred-width", wp_compact)
        self.assertNotIn("preferred-height", wp_compact)

    @unittest.skipUnless(
        Path("example/npmtesting/index.html").is_file()
        and Path("example/npmtesting/dist/index.html").is_file(),
        "untracked example/npmtesting fixture not present",
    )
    def test_npmtesting_optional_integration_checks(self) -> None:
        res = compile_file("example/npmtesting/dist/index.html", enable_react=True)
        counts: dict[str, int] = {}

        def count_nodes(n: object) -> None:
            el = getattr(n, "element", None)
            if el:
                counts[el] = counts.get(el, 0) + 1
            for ch in getattr(n, "children", []):
                count_nodes(ch)

        count_nodes(res.slint_doc)
        self.assertLessEqual(counts.get("Rectangle", 999), 35)
        self.assertLessEqual(counts.get("HorizontalLayout", 999), 32)
        self.assertIn("Built with Vite, React, and Tailwind CSS.", res.code)
        self.assertIn("width: 136.76px;", res.code)

    def test_global_source_order_between_base_and_media_rules(self) -> None:
        # 1. Equal-specificity base rule AFTER @media rule in same stylesheet wins.
        r_base_after = compile_html(
            """
            <style>
            @media (width >= 768px) { .box { color: #00ff00; } }
            .box { color: #ff0000; }
            </style>
            <p class="box">Hi</p>
            """
        )
        self.assertIn("color: #ff0000;", r_base_after.code)
        self.assertNotIn("#00ff00", r_base_after.code)

        # 2. Equal-specificity @media rule AFTER base rule in same stylesheet wins.
        r_media_after = compile_html(
            """
            <style>
            .box { color: #ff0000; }
            @media (width >= 768px) { .box { color: #00ff00; } }
            </style>
            <p class="box">Hi</p>
            """
        )
        self.assertIn("color: root.width >= 768px ? #00ff00 : #ff0000;", r_media_after.code)

        # 3. Across two <style> tags: later stylesheet's base rule beats earlier @media rule.
        r_cross = compile_html(
            """
            <style>@media (width >= 768px) { .box { color: #00ff00; } }</style>
            <style>.box { color: #ff0000; }</style>
            <p class="box">Hi</p>
            """
        )
        self.assertIn("color: #ff0000;", r_cross.code)
        self.assertNotIn("#00ff00", r_cross.code)

        # 4. Global source order governs state_guards when @media base rule beats earlier :hover
        #    vs loses to later :hover (equal specificity/layer/importance).
        r_guard_on = compile_html(
            """
            <style>
            a { color: #111111; }
            a:hover { color: #ff0000; }
            @media (width >= 768px) { a.active { color: #00ff00; } }
            </style>
            <a class="active" href="#">Go</a>
            """
        )
        self.assertIn("!(root.width >= 768px) && link-ta-1.has-hover ? #ff0000 :", r_guard_on.code)

    def test_combined_responsive_hover_and_dynamic_class_guards(self) -> None:
        # 1. @media-scoped :hover rule produces combined ((cond) && self.hovered) binding.
        r_med_hover = compile_html(
            """
            <style>
            .btn { background: #111111; padding: 8px; }
            @media (width >= 768px) { .btn:hover { background: #123456; } }
            </style>
            <button class="btn">Click</button>
            """
        )
        self.assertIn("((root.width >= 768px) && self.hovered) ? #123456 : #111111", r_med_hover.code)

        # 2. Higher-layer @media base rule guards lower-layer :hover rule.
        r_guard = compile_html(
            """
            <style>
            @layer base, utilities;
            @layer base { a { color: #111111; } a:hover { color: #ff0000; } }
            @layer utilities { @media (width >= 768px) { a { color: #00ff00; } } }
            </style>
            <a href="#">Go</a>
            """
        )
        self.assertIn("!(root.width >= 768px) && link-ta-1.has-hover ? #ff0000 :", r_guard.code)

        # 3. PulseUI dynamic class .active outranks .nav-link:hover so hover is guarded.
        r_pulse = compile_file("example/index.html", enable_js=True)
        self.assertIn("!root.id-nav-overview-cls-active && link-ta-", r_pulse.code)


if __name__ == "__main__":
    unittest.main()
