"""Unit tests for Milestone A numeric backend foundation (f64, int64, bridge, boundaries)."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from fixtures.rust_backend.numeric_fixture import make_numeric_ir
from web_to_slint import compile_bundle
from web_to_slint.bundle import compile_ir_bundle
from web_to_slint.ir import (
    ConversionStrategy,
    IRBinaryExpr,
    IRCallExpr,
    IRCallbackDecl,
    IRCallbackHandler,
    IRComponent,
    IRComponentInstance,
    IRConstDecl,
    IRDerivedDecl,
    IRDocument,
    IRFunctionDecl,
    IRIndexExpr,
    IRLetAction,
    IRListLiteralExpr,
    IRLiteralExpr,
    IRNode,
    IRPropDecl,
    IRReducerDecl,
    IRRepeatNode,
    IRReturnAction,
    IRSetFieldAction,
    IRSetStateAction,
    IRStateDecl,
    IRStruct,
    IRStructField,
    IRStructLiteralExpr,
    IRType,
    IRVarRefExpr,
)
from web_to_slint.rust import ast as r
from web_to_slint.rust.emitter import expr_code
from web_to_slint.target_allocation import TargetError


class TestNumericBackend(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.path = Path(work.name)

    def test_numeric_fixture_emits_f64_int64_helpers_and_hides_int64_from_slint(self):
        out = self.path / "num"
        result = compile_ir_bundle(make_numeric_ir(), output_dir=out)
        result.write()

        logic = result.files["rust/logic.rs"]
        bridge = result.files["rust/bridge.rs"]
        slint = result.files["ui.slint"]

        # Internal int64 stays strictly in Rust, never in Slint snapshot or UI.
        self.assertIn("i64", logic)
        self.assertIn("f64", logic)
        self.assertIn("fn js_same_value_f64(", logic)
        self.assertIn("trait W2sCacheEq", logic)
        self.assertIn("impl W2sCacheEq for Record1", logic)
        self.assertIn("fn js_float_to_string(", logic)
        self.assertIn("fn js_math_round(", logic)
        self.assertIn("fn js_math_min(", logic)
        self.assertIn("fn js_pow(", logic)
        self.assertIn("fn js_i64_to_f64_exact(", logic)
        self.assertIn("fn js_i64_to_i32(", logic)
        self.assertIn("fn js_float_truthy(", logic)
        self.assertIn("fn js_is_safe_integer(", logic)

        # Float-containing Record1 must NOT derive PartialEq (kept separate from W2sCacheEq).
        self.assertIn("#[derive(Clone)]\npub(super) struct Record1", logic)

        # Backward numeric promotion: (2e9 + 2e9) / 2 uses f64 literals without checked_add.
        self.assertIn("(2000000000.0_f64 + 2000000000.0_f64) / 2.0_f64", logic)
        # Pure i32 overflow path still uses checked_add.
        self.assertIn("checked_add", logic)

        # Explicit Rust <-> Slint f64 <-> f32 conversions.
        self.assertIn("as f32", bridge)
        self.assertIn("f64::from(", bridge)

        # No int64 leaks into Slint or manifest (including internal Audit struct).
        self.assertNotIn("int64", slint)
        self.assertNotIn("i64", slint)
        self.assertNotIn("Audit", slint)
        manifest = json.loads(result.files["manifest.json"])
        self.assertNotIn("ts", manifest["snapshot"]["state_fields"])
        self.assertNotIn("audit", manifest["snapshot"]["state_fields"])
        self.assertIn("metrics", manifest["snapshot"]["state_fields"])
        self.assertIn("nested", manifest["snapshot"]["state_fields"])

        if viewer := shutil.which("slint-viewer"):
            checked = subprocess.run([viewer, "--check", out / "ui.slint"], capture_output=True, text=True, timeout=30)
            self.assertEqual(checked.returncode, 0, checked.stderr)

    def test_emitter_formats_special_f64_i64_and_cast_nodes(self):
        self.assertEqual(expr_code(r.Literal(float("nan"))), "f64::NAN")
        self.assertEqual(expr_code(r.Literal(float("inf"))), "f64::INFINITY")
        self.assertEqual(expr_code(r.Literal(float("-inf"))), "f64::NEG_INFINITY")
        self.assertEqual(expr_code(r.Literal(-0.0)), "-0.0_f64")
        self.assertEqual(expr_code(r.Literal(0.0)), "0.0_f64")
        self.assertEqual(expr_code(r.Literal(42.0)), "42.0_f64")
        self.assertEqual(expr_code(r.Int64Literal(-(2**63))), "i64::MIN")
        self.assertEqual(expr_code(r.Int64Literal(1_700_000_000_000)), "1700000000000_i64")
        self.assertEqual(expr_code(r.Cast(r.Name("x"), r.Type("f32"))), "x as f32")
        self.assertEqual(expr_code(r.Unary("-", r.Cast(r.Name("x"), r.Type("f32")))), "-(x as f32)")

    def test_rejects_direct_int64_exposure_to_slint(self):
        cases = [
            (
                "slint state",
                IRDocument(
                    title="BadInt64State",
                    state=[
                        IRStateDecl("n", IRType.int(), IRLiteralExpr(0, IRType.int())),
                        IRStateDecl("ts", IRType.int64(), IRLiteralExpr(0, IRType.int64())),
                    ],
                    reducers=[IRReducerDecl("n")],
                    root=IRNode(tag="p", role="text", strategy=ConversionStrategy.DIRECT, text="ok"),
                ),
            ),
            (
                "prop",
                IRDocument(
                    title="BadInt64Prop",
                    props=[IRPropDecl("ts", IRType.int64())],
                    state=[IRStateDecl("n", IRType.int(), IRLiteralExpr(0, IRType.int()))],
                    reducers=[IRReducerDecl("n")],
                    root=IRNode(tag="p", role="text", strategy=ConversionStrategy.DIRECT, text="ok"),
                ),
            ),
            (
                "derived return",
                IRDocument(
                    title="BadInt64Derived",
                    state=[IRStateDecl("ts", IRType.int64(), IRLiteralExpr(0, IRType.int64()))],
                    reducers=[IRReducerDecl("ts")],
                    derived=[IRDerivedDecl("bad", IRType.int64(), IRVarRefExpr("state", "ts"))],
                    root=IRNode(tag="p", role="text", strategy=ConversionStrategy.DIRECT, text="ok"),
                ),
            ),
            (
                "callback param",
                IRDocument(
                    title="BadInt64Cb",
                    callbacks=[IRCallbackDecl("tick", [IRType.int64()])],
                    state=[IRStateDecl("n", IRType.int(), IRLiteralExpr(0, IRType.int()))],
                    reducers=[IRReducerDecl("n")],
                    root=IRNode(tag="p", role="text", strategy=ConversionStrategy.DIRECT, text="ok"),
                ),
            ),
            (
                "direct ui ref",
                IRDocument(
                    title="BadInt64UiRef",
                    state=[IRStateDecl("ts", IRType.int64(), IRLiteralExpr(0, IRType.int64()))],
                    reducers=[IRReducerDecl("ts")],
                    root=IRNode(tag="p", role="text", strategy=ConversionStrategy.DIRECT, dynamic_text=IRVarRefExpr("state", "ts")),
                ),
            ),
        ]
        for label, doc in cases:
            with self.subTest(case=label):
                with self.assertRaisesRegex(TargetError, "internal int64"):
                    compile_ir_bundle(doc, output_dir=self.path / f"bad-{label.replace(' ', '-')}")

    def test_rejects_lossy_slint_f32_feedback_into_rust_f64_state(self):
        # Case 1: Capturing a float field from a Rust-backed repeater loop_item.
        row_t = IRStruct("Row", [IRStructField("price", IRType.float()), IRStructField("id", IRType.int())])
        repeat_ir = IRDocument(
            title="BadLoopFloatFeedback",
            structs=[row_t],
            state=[
                IRStateDecl("items", IRType.list_of(IRType.struct_ref("Row")), IRVarRefExpr("const", "INIT")),
                IRStateDecl("selected", IRType.float(), IRLiteralExpr(0.0, IRType.float())),
            ],
            reducers=[IRReducerDecl("items"), IRReducerDecl("selected")],
            root=IRNode(
                tag="div", role="container", strategy=ConversionStrategy.COMPOSITE,
                children=[
                    IRRepeatNode(
                        iterable=IRVarRefExpr("state", "items"),
                        item_name="row",
                        template=IRNode(
                            tag="button", role="widget", strategy=ConversionStrategy.COMPOSITE,
                            text="Pick",
                            events={"click": [
                                IRSetStateAction("selected", IRVarRefExpr("loop_item", "row", ("price",))),
                            ]},
                        ),
                    ),
                ],
            ),
        )
        with self.assertRaisesRegex(TargetError, "lossy Slint f32 projection"):
            compile_ir_bundle(repeat_ir, output_dir=self.path / "bad-loop-f32")

        # Case 2: Child component fed by Rust f64 prop returning a float callback param.
        child_ir = IRDocument(
            title="BadChildFloatFeedback",
            state=[IRStateDecl("price", IRType.float(), IRLiteralExpr(1.5, IRType.float()))],
            reducers=[IRReducerDecl("price")],
            components=[IRComponent(
                name="Editor",
                props=[IRPropDecl("value", IRType.float())],
                callbacks=[IRCallbackDecl("on_commit", [IRType.float()])],
                root=IRNode(tag="p", role="text", strategy=ConversionStrategy.DIRECT, text="ed"),
            )],
            root=IRNode(
                tag="div", role="container", strategy=ConversionStrategy.COMPOSITE,
                children=[
                    IRComponentInstance(
                        component_name="Editor",
                        prop_bindings={"value": IRVarRefExpr("state", "price")},
                        event_handlers={
                            "on_commit": IRCallbackHandler(
                                params=["next_val"],
                                actions=[IRSetStateAction("price", IRVarRefExpr("event", "next_val"))],
                            ),
                        },
                    ),
                ],
            ),
        )
        with self.assertRaisesRegex(TargetError, "lossy Slint f32 callback parameter"):
            compile_ir_bundle(child_ir, output_dir=self.path / "bad-child-f32")

    def test_pure_i32_dual_target_fixtures_emit_no_float_helpers(self):
        fixtures = Path(__file__).resolve().parent / "fixtures" / "rust_backend"
        for label, entry in [("ops", fixtures / "App.tsx"), ("reducer", fixtures / "reducer" / "App.tsx")]:
            with self.subTest(fixture=label):
                result = compile_bundle(entry, output_dir=self.path / f"i32-{label}")
                logic = result.files["rust/logic.rs"]
                for token in ("W2sCacheEq", "js_same_value_f64", "js_float_to_string", "js_math_round", "js_pow"):
                    self.assertNotIn(token, logic)

    def test_backward_promotion_nested_locals_functions_and_index(self):
        doc = IRDocument(
            title="BackwardPromote",
            state=[
                IRStateDecl("scores", IRType.list_of(IRType.float()), IRListLiteralExpr([IRLiteralExpr(1.5, IRType.float())], IRType.float())),
                IRStateDecl("out", IRType.float(), IRLiteralExpr(0.0, IRType.float())),
                IRStateDecl("cnt", IRType.int(), IRLiteralExpr(0, IRType.int())),
            ],
            reducers=[IRReducerDecl("scores"), IRReducerDecl("out"), IRReducerDecl("cnt")],
            functions=[
                IRFunctionDecl("take_f", [("x", IRType.float())], IRType.float(), [IRReturnAction(IRVarRefExpr("event", "x"))]),
                IRFunctionDecl("take_i", [("x", IRType.int())], IRType.int(), [IRReturnAction(IRVarRefExpr("event", "x"))]),
            ],
            root=IRNode(
                tag="div", role="container", strategy=ConversionStrategy.COMPOSITE,
                children=[
                    IRNode(tag="button", role="widget", strategy=ConversionStrategy.COMPOSITE, text="Go", events={"click": [
                        # Nested expression promoted by outer / 4
                        IRSetStateAction("out", IRBinaryExpr(
                            "/",
                            IRBinaryExpr("*", IRBinaryExpr("+", IRLiteralExpr(2_000_000_000, IRType.int()), IRLiteralExpr(2_000_000_000, IRType.int())), IRLiteralExpr(2, IRType.int())),
                            IRLiteralExpr(4, IRType.int()),
                        )),
                        # Local float binding promotes RHS
                        IRLetAction("lf", IRType.float(), IRBinaryExpr("+", IRLiteralExpr(10, IRType.int()), IRLiteralExpr(20, IRType.int()))),
                        # Local int binding stays checked i32
                        IRLetAction("li", IRType.int(), IRBinaryExpr("+", IRLiteralExpr(10, IRType.int()), IRLiteralExpr(20, IRType.int()))),
                        # Function boundary: float param promotes, int param stays checked i32
                        IRSetStateAction("out", IRCallExpr("take_f", [IRBinaryExpr("+", IRLiteralExpr(2_000_000_000, IRType.int()), IRLiteralExpr(2_000_000_000, IRType.int()))])),
                        IRSetStateAction("cnt", IRCallExpr("take_i", [IRBinaryExpr("+", IRVarRefExpr("local", "li"), IRLiteralExpr(1, IRType.int()))])),
                    ]}),
                ],
            ),
        )
        res = compile_ir_bundle(doc, output_dir=self.path / "bp")
        logic = res.files["rust/logic.rs"]
        self.assertIn("(2000000000.0_f64 + 2000000000.0_f64) * 2.0_f64 / 4.0_f64", logic)
        self.assertIn("10.0_f64 + 20.0_f64", logic)
        self.assertIn("i32::checked_add(10, 20)", logic)
        self.assertIn("calculate_0(2000000000.0_f64 + 2000000000.0_f64)", logic)
        self.assertIn("checked_add(1)", logic)

        # Verify IRIndexExpr type inference in RustLowerer detects float list elements.
        from web_to_slint.rust.lower import RustLowerer, Scope
        from web_to_slint.rust import ast as r_ast
        lowerer = RustLowerer(res.plan)
        scope = Scope({("state", "scores"): (r_ast.Name("scores"), IRType.list_of(IRType.float()))})
        idx_expr = IRIndexExpr(IRVarRefExpr("state", "scores"), IRLiteralExpr(0, IRType.int()))
        self.assertTrue(lowerer._expr_prefers_float(idx_expr, scope))

    def test_recursive_int64_boundary_rejection(self):
        inner = IRStruct("InnerTs", [IRStructField("ts", IRType.int64())])
        outer = IRStruct("OuterTs", [IRStructField("inner", IRType.struct_ref("InnerTs"))])
        cases = [
            (
                "nested struct prop",
                IRDocument(
                    title="BadNested",
                    structs=[inner, outer],
                    props=[IRPropDecl("o", IRType.struct_ref("OuterTs"))],
                    state=[IRStateDecl("n", IRType.int(), IRLiteralExpr(0, IRType.int()))],
                    reducers=[IRReducerDecl("n")],
                    root=IRNode(tag="p", role="text", strategy=ConversionStrategy.DIRECT, text="ok"),
                ),
            ),
            (
                "list of int64",
                IRDocument(
                    title="BadList",
                    props=[IRPropDecl("xs", IRType.list_of(IRType.int64()))],
                    state=[IRStateDecl("n", IRType.int(), IRLiteralExpr(0, IRType.int()))],
                    reducers=[IRReducerDecl("n")],
                    root=IRNode(tag="p", role="text", strategy=ConversionStrategy.DIRECT, text="ok"),
                ),
            ),
            (
                "nullable int64",
                IRDocument(
                    title="BadNullable",
                    state=[
                        IRStateDecl("n", IRType.int(), IRLiteralExpr(0, IRType.int())),
                        IRStateDecl("opt", IRType.nullable(IRType.int64(), "null"), IRStructLiteralExpr("", {"tag": IRLiteralExpr(1, IRType.int())})),
                    ],
                    reducers=[IRReducerDecl("n")],
                    root=IRNode(tag="p", role="text", strategy=ConversionStrategy.DIRECT, text="ok"),
                ),
            ),
            (
                "component constant",
                IRDocument(
                    title="BadCompConst",
                    state=[IRStateDecl("n", IRType.int(), IRLiteralExpr(0, IRType.int()))],
                    reducers=[IRReducerDecl("n")],
                    components=[IRComponent(
                        name="Sub",
                        constants=[IRConstDecl("C", IRType.int64(), IRLiteralExpr(1, IRType.int64()))],
                        root=IRNode(tag="p", role="text", strategy=ConversionStrategy.DIRECT, text="ok"),
                    )],
                    root=IRNode(tag="p", role="text", strategy=ConversionStrategy.DIRECT, text="ok"),
                ),
            ),
            (
                "component function",
                IRDocument(
                    title="BadCompFn",
                    state=[IRStateDecl("n", IRType.int(), IRLiteralExpr(0, IRType.int()))],
                    reducers=[IRReducerDecl("n")],
                    components=[IRComponent(
                        name="Sub",
                        functions=[IRFunctionDecl("f", [("t", IRType.int64())], IRType.int(), [IRReturnAction(IRLiteralExpr(0, IRType.int()))])],
                        root=IRNode(tag="p", role="text", strategy=ConversionStrategy.DIRECT, text="ok"),
                    )],
                    root=IRNode(tag="p", role="text", strategy=ConversionStrategy.DIRECT, text="ok"),
                ),
            ),
            (
                "slint constant ref",
                IRDocument(
                    title="BadConstRef",
                    constants=[IRConstDecl("EPOCH", IRType.int64(), IRLiteralExpr(0, IRType.int64()))],
                    state=[IRStateDecl("n", IRType.int(), IRLiteralExpr(0, IRType.int()))],
                    reducers=[IRReducerDecl("n")],
                    root=IRNode(tag="p", role="text", strategy=ConversionStrategy.DIRECT, dynamic_text=IRVarRefExpr("const", "EPOCH")),
                ),
            ),
        ]
        for label, doc in cases:
            with self.subTest(case=label):
                with self.assertRaisesRegex(TargetError, "internal int64"):
                    compile_ir_bundle(doc, output_dir=self.path / f"i64-{label.replace(' ', '-')}")

    def test_indirect_lossy_f32_feedback_protection_and_non_float_field_allowed(self):
        # 1) Derived alias into child component prop returning float callback param.
        alias_ir = IRDocument(
            title="BadAliasFeedback",
            state=[IRStateDecl("price", IRType.float(), IRLiteralExpr(1.5, IRType.float()))],
            reducers=[IRReducerDecl("price")],
            derived=[IRDerivedDecl("price_alias", IRType.float(), IRVarRefExpr("state", "price"))],
            components=[IRComponent(
                name="Editor",
                props=[IRPropDecl("value", IRType.float())],
                callbacks=[IRCallbackDecl("on_commit", [IRType.float()])],
                root=IRNode(tag="p", role="text", strategy=ConversionStrategy.DIRECT, text="ed"),
            )],
            root=IRNode(
                tag="div", role="container", strategy=ConversionStrategy.COMPOSITE,
                children=[IRComponentInstance(
                    component_name="Editor",
                    prop_bindings={"value": IRVarRefExpr("derived", "price_alias")},
                    event_handlers={"on_commit": IRCallbackHandler(
                        params=["next_val"],
                        actions=[IRSetStateAction("price", IRVarRefExpr("event", "next_val"))],
                    )},
                )],
            ),
        )
        with self.assertRaisesRegex(TargetError, "lossy Slint f32 callback parameter"):
            compile_ir_bundle(alias_ir, output_dir=self.path / "bad-alias-f32")

        # 2) Tainted Slint state written from Rust f64 projection and read back into Rust tx.
        tainted_ir = IRDocument(
            title="BadTaintedFeedback",
            state=[
                IRStateDecl("price", IRType.float(), IRLiteralExpr(1.5, IRType.float())),
                IRStateDecl("ui_copy", IRType.float(), IRLiteralExpr(0.0, IRType.float())),
            ],
            reducers=[IRReducerDecl("price")],
            root=IRNode(
                tag="div", role="container", strategy=ConversionStrategy.COMPOSITE,
                children=[
                    IRNode(tag="button", role="widget", strategy=ConversionStrategy.COMPOSITE, text="Copy", events={
                        "click": [IRSetStateAction("ui_copy", IRVarRefExpr("state", "price"))],
                    }),
                    IRNode(tag="button", role="widget", strategy=ConversionStrategy.COMPOSITE, text="WriteBack", events={
                        "click": [IRSetStateAction("price", IRVarRefExpr("state", "ui_copy"))],
                    }),
                ],
            ),
        )
        with self.assertRaisesRegex(TargetError, "tainted by a lossy f32 projection"):
            compile_ir_bundle(tainted_ir, output_dir=self.path / "bad-tainted-f32")

        # 3) Passing a NON-float field (metrics.tag: string) of a float-containing struct is ALLOWED.
        row_t = IRStruct("Metrics", [IRStructField("score", IRType.float()), IRStructField("tag", IRType.string())])
        ok_ir = IRDocument(
            title="OkNonFloatField",
            structs=[row_t],
            state=[IRStateDecl("m", IRType.struct_ref("Metrics"), IRStructLiteralExpr("Metrics", {
                "score": IRLiteralExpr(1.0, IRType.float()),
                "tag": IRLiteralExpr("ok", IRType.string()),
            }))],
            reducers=[IRReducerDecl("m")],
            components=[IRComponent(
                name="Picker",
                props=[IRPropDecl("label", IRType.string())],
                callbacks=[IRCallbackDecl("on_pick", [IRType.float()])],
                root=IRNode(tag="p", role="text", strategy=ConversionStrategy.DIRECT, text="pk"),
            )],
            root=IRNode(
                tag="div", role="container", strategy=ConversionStrategy.COMPOSITE,
                children=[IRComponentInstance(
                    component_name="Picker",
                    prop_bindings={"label": IRVarRefExpr("state", "m", ("tag",))},
                    event_handlers={"on_pick": IRCallbackHandler(
                        params=["v"],
                        actions=[IRSetFieldAction(IRVarRefExpr("state", "m", ("score",)), IRVarRefExpr("event", "v"))],
                    )},
                )],
            ),
        )
        res = compile_ir_bundle(ok_ir, output_dir=self.path / "ok-nonfloat-field")
        self.assertIn("f64::from(", res.files["rust/bridge.rs"])
