"""Direct typed IR fixture for Milestone A numeric backend foundation tests."""

from __future__ import annotations

from web_to_slint.ir import (
    ConversionStrategy,
    IRBinaryExpr,
    IRCallExpr,
    IRDerivedDecl,
    IRDocument,
    IRFunctionDecl,
    IRLetAction,
    IRListLiteralExpr,
    IRLiteralExpr,
    IRNode,
    IRReducerDecl,
    IRReturnAction,
    IRSetFieldAction,
    IRSetStateAction,
    IRStateDecl,
    IRStruct,
    IRStructField,
    IRStructLiteralExpr,
    IRTemplateExpr,
    IRType,
    IRUnaryExpr,
    IRVarRefExpr,
)


def make_numeric_ir() -> IRDocument:
    """Build a direct typed IR app covering f64, i32, internal int64, and bridge conversions."""
    metrics = IRStruct(
        name="Metrics",
        fields=[
            IRStructField("score", IRType.float()),
            IRStructField("count", IRType.int()),
            IRStructField("tag", IRType.string()),
        ],
    )
    inner_float = IRStruct(
        name="InnerFloat",
        fields=[IRStructField("val", IRType.float())],
    )
    nested_float = IRStruct(
        name="NestedFloat",
        fields=[
            IRStructField("inner", IRType.struct_ref("InnerFloat")),
            IRStructField("opt_val", IRType.nullable(IRType.float(), "null")),
            IRStructField("tri_val", IRType.nullable(IRType.float(), "null", "undefined")),
            IRStructField("list_val", IRType.list_of(IRType.float())),
        ],
    )
    # Strictly Rust-internal struct containing int64 (must be omitted from ui.slint).
    audit = IRStruct(
        name="Audit",
        fields=[
            IRStructField("id", IRType.int()),
            IRStructField("updated_at", IRType.int64()),
        ],
    )
    return IRDocument(
        title="NumericBackend",
        structs=[metrics, inner_float, nested_float, audit],
        functions=[
            IRFunctionDecl(
                name="double_f64",
                params=[("x", IRType.float())],
                return_type=IRType.float(),
                body=[IRReturnAction(IRBinaryExpr("*", IRVarRefExpr("event", "x"), IRLiteralExpr(2.0, IRType.float())))],
            ),
            IRFunctionDecl(
                name="double_i32",
                params=[("x", IRType.int())],
                return_type=IRType.int(),
                body=[IRReturnAction(IRBinaryExpr("*", IRVarRefExpr("event", "x"), IRLiteralExpr(2, IRType.int())))],
            ),
        ],
        state=[
            IRStateDecl(
                "metrics",
                IRType.struct_ref("Metrics"),
                IRStructLiteralExpr("Metrics", {
                    "score": IRLiteralExpr(0.0, IRType.float()),
                    "count": IRLiteralExpr(0, IRType.int()),
                    "tag": IRLiteralExpr("init", IRType.string()),
                }),
            ),
            # Internal int64 timestamp state — must NOT appear directly in W2sSnapshot or ui.slint.
            IRStateDecl("ts", IRType.int64(), IRLiteralExpr(1_700_000_000_000, IRType.int64())),
            # Strictly internal struct containing int64.
            IRStateDecl(
                "audit",
                IRType.struct_ref("Audit"),
                IRStructLiteralExpr("Audit", {
                    "id": IRLiteralExpr(1, IRType.int()),
                    "updated_at": IRLiteralExpr(1_700_000_000_000, IRType.int64()),
                }),
            ),
            # Nested float-containing struct for W2sCacheEq validation.
            IRStateDecl(
                "nested",
                IRType.struct_ref("NestedFloat"),
                IRStructLiteralExpr("NestedFloat", {
                    "inner": IRStructLiteralExpr("InnerFloat", {"val": IRLiteralExpr(0.0, IRType.float())}),
                    "opt_val": IRStructLiteralExpr("", {"tag": IRLiteralExpr(2, IRType.int()), "value": IRLiteralExpr(0.0, IRType.float())}),
                    "tri_val": IRStructLiteralExpr("", {"tag": IRLiteralExpr(2, IRType.int()), "value": IRLiteralExpr(0.0, IRType.float())}),
                    "list_val": IRListLiteralExpr([IRLiteralExpr(0.0, IRType.float())], IRType.float()),
                }),
            ),
            # Independent Slint-owned float state (allowed to cross ingress via f64::from).
            IRStateDecl("ui_step", IRType.float(), IRLiteralExpr(0.5, IRType.float())),
        ],
        reducers=[IRReducerDecl("metrics"), IRReducerDecl("ts"), IRReducerDecl("audit"), IRReducerDecl("nested")],
        derived=[
            IRDerivedDecl("ts_text", IRType.string(), IRCallExpr("int64.to_string", [IRVarRefExpr("state", "ts")])),
            IRDerivedDecl("ts_float", IRType.float(), IRCallExpr("int64.to_float", [IRVarRefExpr("state", "ts")])),
            IRDerivedDecl("audit_ts_text", IRType.string(), IRCallExpr("int64.to_string", [IRVarRefExpr("state", "audit", ("updated_at",))])),
        ],
        root=IRNode(
            tag="div",
            role="container",
            strategy=ConversionStrategy.COMPOSITE,
            children=[
                IRNode(
                    tag="p", role="text", strategy=ConversionStrategy.DIRECT,
                    dynamic_text=IRTemplateExpr(["tag=", IRVarRefExpr("state", "metrics", ("tag",))]),
                ),
                IRNode(
                    tag="p", role="text", strategy=ConversionStrategy.DIRECT,
                    dynamic_text=IRTemplateExpr(["ts=", IRVarRefExpr("derived", "ts_text")]),
                ),
                # 0: Backward numeric promotion: (2_000_000_000 + 2_000_000_000) / 2 == 2_000_000_000.0
                # (must NOT overflow i32!)
                IRNode(
                    tag="button", role="widget", strategy=ConversionStrategy.COMPOSITE,
                    text="Avg big",
                    events={"click": [
                        IRSetFieldAction(
                            IRVarRefExpr("state", "metrics", ("score",)),
                            IRBinaryExpr(
                                "/",
                                IRBinaryExpr(
                                    "+",
                                    IRLiteralExpr(2_000_000_000, IRType.int()),
                                    IRLiteralExpr(2_000_000_000, IRType.int()),
                                ),
                                IRLiteralExpr(2, IRType.int()),
                            ),
                        ),
                        IRSetFieldAction(
                            IRVarRefExpr("state", "metrics", ("tag",)),
                            IRCallExpr("str", [IRVarRefExpr("state", "metrics", ("score",))]),
                        ),
                    ]},
                ),
                # 1: Checked i32 overflow rollback (must reject and leave metrics unchanged).
                IRNode(
                    tag="button", role="widget", strategy=ConversionStrategy.COMPOSITE,
                    text="I32 overflow",
                    events={"click": [
                        IRSetFieldAction(
                            IRVarRefExpr("state", "metrics", ("tag",)),
                            IRLiteralExpr("should-rollback", IRType.string()),
                        ),
                        IRSetFieldAction(
                            IRVarRefExpr("state", "metrics", ("count",)),
                            IRBinaryExpr(
                                "+",
                                IRLiteralExpr(2_000_000_000, IRType.int()),
                                IRLiteralExpr(2_000_000_000, IRType.int()),
                            ),
                        ),
                    ]},
                ),
                # 2: Set NaN score and verify bool.from_float(NaN) == false & str(NaN) == "NaN".
                IRNode(
                    tag="button", role="widget", strategy=ConversionStrategy.COMPOSITE,
                    text="Set NaN",
                    events={"click": [
                        IRSetFieldAction(
                            IRVarRefExpr("state", "metrics", ("score",)),
                            IRBinaryExpr("/", IRLiteralExpr(0.0, IRType.float()), IRLiteralExpr(0.0, IRType.float())),
                        ),
                        IRSetFieldAction(
                            IRVarRefExpr("state", "metrics", ("tag",)),
                            IRCallExpr("str", [IRVarRefExpr("state", "metrics", ("score",))]),
                        ),
                    ]},
                ),
                # 3: Set -0.0 and verify 1.0 / -0.0 == -Infinity and str(-0.0) == "0".
                IRNode(
                    tag="button", role="widget", strategy=ConversionStrategy.COMPOSITE,
                    text="Neg zero div",
                    events={"click": [
                        IRSetFieldAction(
                            IRVarRefExpr("state", "metrics", ("score",)),
                            IRBinaryExpr("/", IRLiteralExpr(1.0, IRType.float()), IRLiteralExpr(-0.0, IRType.float())),
                        ),
                        IRSetFieldAction(
                            IRVarRefExpr("state", "metrics", ("tag",)),
                            IRCallExpr("str", [IRVarRefExpr("state", "metrics", ("score",))]),
                        ),
                    ]},
                ),
                # 4: Set score to -0.0 directly.
                IRNode(
                    tag="button", role="widget", strategy=ConversionStrategy.COMPOSITE,
                    text="Set neg zero",
                    events={"click": [
                        IRSetFieldAction(
                            IRVarRefExpr("state", "metrics", ("score",)),
                            IRLiteralExpr(-0.0, IRType.float()),
                        ),
                    ]},
                ),
                # 5: Precision test: 0.1 + 0.2 and MAX_SAFE_INT formatted via js_float_to_string.
                IRNode(
                    tag="button", role="widget", strategy=ConversionStrategy.COMPOSITE,
                    text="Sum 0.1+0.2",
                    events={"click": [
                        IRSetFieldAction(
                            IRVarRefExpr("state", "metrics", ("score",)),
                            IRBinaryExpr("+", IRLiteralExpr(0.1, IRType.float()), IRLiteralExpr(0.2, IRType.float())),
                        ),
                        IRSetFieldAction(
                            IRVarRefExpr("state", "metrics", ("tag",)),
                            IRCallExpr("str", [IRVarRefExpr("state", "metrics", ("score",))]),
                        ),
                    ]},
                ),
                # 6: Rounding, remainder, pow, sign, min/max with NaN.
                IRNode(
                    tag="button", role="widget", strategy=ConversionStrategy.COMPOSITE,
                    text="Math edge",
                    events={"click": [
                        IRSetFieldAction(
                            IRVarRefExpr("state", "metrics", ("score",)),
                            IRCallExpr("math.round", [IRLiteralExpr(-0.5, IRType.float())]),
                        ),
                        IRSetFieldAction(
                            IRVarRefExpr("state", "metrics", ("tag",)),
                            IRTemplateExpr([
                                IRCallExpr("str", [IRCallExpr("math.round", [IRLiteralExpr(-1.5, IRType.float())])]),
                                "|",
                                IRCallExpr("str", [IRCallExpr("math.round", [IRLiteralExpr(0.49999999999999994, IRType.float())])]),
                                "|",
                                IRCallExpr("str", [IRBinaryExpr("%", IRLiteralExpr(-7.5, IRType.float()), IRLiteralExpr(2.0, IRType.float()))]),
                                "|",
                                IRCallExpr("str", [IRBinaryExpr("**", IRLiteralExpr(1.0, IRType.float()), IRLiteralExpr(float("inf"), IRType.float()))]),
                                "|",
                                IRCallExpr("str", [IRBinaryExpr("**", IRLiteralExpr(float("nan"), IRType.float()), IRLiteralExpr(0.0, IRType.float()))]),
                                "|",
                                IRCallExpr("str", [IRCallExpr("math.min", [IRLiteralExpr(float("nan"), IRType.float()), IRLiteralExpr(1.0, IRType.float())])]),
                                "|",
                                IRCallExpr("str", [IRCallExpr("math.max", [IRLiteralExpr(0.0, IRType.float()), IRLiteralExpr(-0.0, IRType.float())])]),
                                "|",
                                IRCallExpr("str", [IRCallExpr("math.sign", [IRLiteralExpr(-0.0, IRType.float())])]),
                                "|",
                                IRCallExpr("str", [IRCallExpr("bool.from_float", [IRLiteralExpr(float("nan"), IRType.float())])]),
                                "|",
                                IRCallExpr("str", [IRCallExpr("math.is_safe_integer", [IRLiteralExpr(9_007_199_254_740_991.0, IRType.float())])]),
                            ]),
                        ),
                    ]},
                ),
                # 7: Update internal int64 timestamp by +86_400_000 ms (1 day).
                IRNode(
                    tag="button", role="widget", strategy=ConversionStrategy.COMPOSITE,
                    text="Add day",
                    events={"click": [
                        IRSetStateAction(
                            "ts",
                            IRBinaryExpr("+", IRVarRefExpr("state", "ts"), IRLiteralExpr(86_400_000, IRType.int64())),
                        ),
                    ]},
                ),
                # 8: int64.to_float overflow rollback (above MAX_SAFE_INTEGER).
                IRNode(
                    tag="button", role="widget", strategy=ConversionStrategy.COMPOSITE,
                    text="Ts unsafe",
                    events={"click": [
                        IRSetStateAction("ts", IRLiteralExpr(9_007_199_254_740_992, IRType.int64())),
                    ]},
                ),
                # 9: int64.to_int overflow rollback.
                IRNode(
                    tag="button", role="widget", strategy=ConversionStrategy.COMPOSITE,
                    text="Ts to i32",
                    events={"click": [
                        IRSetFieldAction(
                            IRVarRefExpr("state", "metrics", ("count",)),
                            IRCallExpr("int64.to_int", [IRVarRefExpr("state", "ts")]),
                        ),
                    ]},
                ),
                # 10: Read independent Slint float state via ingress (f32 -> f64).
                IRNode(
                    tag="button", role="widget", strategy=ConversionStrategy.COMPOSITE,
                    text="Add ui step",
                    events={"click": [
                        IRSetFieldAction(
                            IRVarRefExpr("state", "metrics", ("score",)),
                            IRBinaryExpr("+", IRVarRefExpr("state", "metrics", ("score",)), IRVarRefExpr("state", "ui_step")),
                        ),
                        IRSetFieldAction(
                            IRVarRefExpr("state", "metrics", ("tag",)),
                            IRCallExpr("str", [IRVarRefExpr("state", "metrics", ("score",))]),
                        ),
                    ]},
                ),
                # 11: Unary negation on float score.
                IRNode(
                    tag="button", role="widget", strategy=ConversionStrategy.COMPOSITE,
                    text="Neg score",
                    events={"click": [
                        IRSetFieldAction(
                            IRVarRefExpr("state", "metrics", ("score",)),
                            IRUnaryExpr("-", IRVarRefExpr("state", "metrics", ("score",))),
                        ),
                    ]},
                ),
                # 12: Local float binding and function boundary backward promotion.
                IRNode(
                    tag="button", role="widget", strategy=ConversionStrategy.COMPOSITE,
                    text="Fn promote",
                    events={"click": [
                        IRLetAction(
                            "wide_sum",
                            IRType.float(),
                            IRBinaryExpr("+", IRLiteralExpr(2_000_000_000, IRType.int()), IRLiteralExpr(2_000_000_000, IRType.int())),
                        ),
                        IRSetFieldAction(
                            IRVarRefExpr("state", "metrics", ("score",)),
                            IRCallExpr("double_f64", [
                                IRBinaryExpr("+", IRLiteralExpr(2_000_000_000, IRType.int()), IRLiteralExpr(2_000_000_000, IRType.int())),
                            ]),
                        ),
                        IRSetFieldAction(
                            IRVarRefExpr("state", "metrics", ("tag",)),
                            IRCallExpr("str", [IRVarRefExpr("local", "wide_sum")]),
                        ),
                    ]},
                ),
            ],
        ),
    )
