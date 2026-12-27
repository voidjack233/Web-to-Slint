"""Semantic IR fixture combining numeric execution, float collections, int64, and native capabilities."""

from __future__ import annotations

from web_to_slint.ir import (
    ConversionStrategy,
    IRBinaryExpr,
    IRCallExpr,
    IRCollectionDerivation,
    IRCollectionOrder,
    IRCollectionStage,
    IRDerivedDecl,
    IRDocument,
    IRFieldAccessExpr,
    IRFunctionDecl,
    IRLetAction,
    IRListConcatExpr,
    IRListLiteralExpr,
    IRLiteralExpr,
    IRNode,
    IRReducerDecl,
    IRRepeatNode,
    IRReturnAction,
    IRSetStateAction,
    IRStateDecl,
    IRStruct,
    IRStructField,
    IRStructLiteralExpr,
    IRTemplateExpr,
    IRTernaryExpr,
    IRType,
    IRVarRefExpr,
    SourceSpan,
)


def make_numeric_capability_ir() -> IRDocument:
    """Build a root reducer IR combining f64 rows, internal i64 state, and Clock/Random/Storage."""
    span = SourceSpan("numeric_capability.tsx", 1, 1)
    row_t = IRType.struct_ref("MetricRow")
    rows_t = IRType.list_of(row_t)
    state_t = IRType.struct_ref("CapNumState")
    opt_str_t = IRType.nullable(IRType.string(), "null")

    # Pure helper: must NOT receive an `env` parameter.
    format_summary = IRFunctionDecl(
        name="format_summary",
        params=[
            ("picked", IRType.float()),
            ("count", IRType.int()),
            ("stamp", IRType.string()),
            ("ts", IRType.int64()),
        ],
        return_type=IRType.string(),
        body=[IRReturnAction(IRTemplateExpr([
            IRCallExpr("str", [IRVarRefExpr("event", "picked")]),
            "|",
            IRVarRefExpr("event", "count"),
            "|",
            IRVarRefExpr("event", "stamp"),
            "|",
            IRCallExpr("int64.to_string", [IRVarRefExpr("event", "ts")]),
        ]))],
    )

    # Transitive capability helper: clock + random.
    make_stamp = IRFunctionDecl(
        name="make_stamp",
        params=[],
        return_type=IRType.string(),
        body=[
            IRLetAction("ts", IRType.string(), IRCallExpr("env.clock.now_ms_text", []), explicit_type=True),
            IRLetAction("tok", IRType.string(), IRCallExpr("env.random.next_token", []), explicit_type=True),
            IRReturnAction(IRTemplateExpr([
                IRVarRefExpr("local", "ts"),
                ":",
                IRVarRefExpr("local", "tok"),
            ])),
        ],
    )

    # Initializer reading storage + clock and seeding f64 precision-sensitive rows.
    init_ws = IRFunctionDecl(
        name="init_ws",
        params=[],
        return_type=state_t,
        body=[
            IRLetAction(
                "stored", opt_str_t,
                IRCallExpr("env.storage.get", [IRLiteralExpr("seed_tag", IRType.string())]),
                explicit_type=True,
            ),
            IRLetAction(
                "tag", IRType.string(),
                IRTernaryExpr(
                    IRBinaryExpr("==", IRFieldAccessExpr(IRVarRefExpr("local", "stored"), "tag"), IRLiteralExpr(2, IRType.int())),
                    IRFieldAccessExpr(IRVarRefExpr("local", "stored"), "value"),
                    IRLiteralExpr("seed", IRType.string()),
                ),
                explicit_type=True,
            ),
            IRLetAction("ts", IRType.string(), IRCallExpr("env.clock.now_ms_text", []), explicit_type=True),
            IRReturnAction(IRStructLiteralExpr("CapNumState", {
                "rows": IRListLiteralExpr([
                    IRStructLiteralExpr("MetricRow", {
                        "id": IRLiteralExpr("A", IRType.string()),
                        "value": IRLiteralExpr(16777217.125, IRType.float()),
                        "tag": IRVarRefExpr("local", "tag"),
                    }),
                    IRStructLiteralExpr("MetricRow", {
                        "id": IRLiteralExpr("B", IRType.string()),
                        "value": IRLiteralExpr(-0.0, IRType.float()),
                        "tag": IRVarRefExpr("local", "tag"),
                    }),
                    IRStructLiteralExpr("MetricRow", {
                        "id": IRLiteralExpr("C", IRType.string()),
                        "value": IRLiteralExpr(0.0, IRType.float()),
                        "tag": IRVarRefExpr("local", "tag"),
                    }),
                ], row_t),
                "lastStamp": IRTemplateExpr([IRVarRefExpr("local", "tag"), "@", IRVarRefExpr("local", "ts")]),
                "picked": IRLiteralExpr(-0.0, IRType.float()),
                "count": IRLiteralExpr(0, IRType.int()),
            })),
        ],
    )

    ws_ref = IRVarRefExpr("state", "ws")
    ws_rows = IRFieldAccessExpr(ws_ref, "rows")
    ws_stamp = IRFieldAccessExpr(ws_ref, "lastStamp")
    ws_picked = IRFieldAccessExpr(ws_ref, "picked")
    ws_count = IRFieldAccessExpr(ws_ref, "count")

    # 1. Record: valid finite f64 row + clock + random.
    record_btn = IRNode(
        tag="button",
        role="widget",
        strategy=ConversionStrategy.DIRECT,
        text="Record",
        events={"click": [
            IRLetAction("stamp", IRType.string(), IRCallExpr("make_stamp", []), explicit_type=True),
            IRLetAction("roll", IRType.int(), IRCallExpr("env.random.next_bounded", [IRLiteralExpr(100, IRType.int())]), explicit_type=True),
            IRLetAction("new_val", IRType.float(), IRBinaryExpr("+", IRVarRefExpr("local", "roll"), IRLiteralExpr(0.25, IRType.float())), explicit_type=True),
            IRLetAction("new_row", row_t, IRStructLiteralExpr("MetricRow", {
                "id": IRTemplateExpr(["R", IRVarRefExpr("local", "roll")]),
                "value": IRVarRefExpr("local", "new_val"),
                "tag": IRLiteralExpr("rec", IRType.string()),
            }), explicit_type=True),
            IRSetStateAction("ws", IRStructLiteralExpr("CapNumState", {
                "rows": IRListConcatExpr([(ws_rows, True), (IRVarRefExpr("local", "new_row"), False)], row_t),
                "lastStamp": IRVarRefExpr("local", "stamp"),
                "picked": ws_picked,
                "count": IRBinaryExpr("+", ws_count, IRLiteralExpr(1, IRType.int())),
            })),
        ]},
    )

    # 2. FailNaN: consumes random, appends NaN row -> sort fails -> rolls back draft & PRNG.
    fail_nan_btn = IRNode(
        tag="button",
        role="widget",
        strategy=ConversionStrategy.DIRECT,
        text="FailNaN",
        events={"click": [
            IRLetAction("stamp", IRType.string(), IRCallExpr("make_stamp", []), explicit_type=True),
            IRLetAction("roll", IRType.int(), IRCallExpr("env.random.next_bounded", [IRLiteralExpr(100, IRType.int())]), explicit_type=True),
            IRLetAction("bad_row", row_t, IRStructLiteralExpr("MetricRow", {
                "id": IRLiteralExpr("BAD", IRType.string()),
                "value": IRLiteralExpr(float("nan"), IRType.float()),
                "tag": IRLiteralExpr("bad", IRType.string()),
            }), explicit_type=True),
            IRSetStateAction("ws", IRStructLiteralExpr("CapNumState", {
                "rows": IRListConcatExpr([(ws_rows, True), (IRVarRefExpr("local", "bad_row"), False)], row_t),
                "lastStamp": IRVarRefExpr("local", "stamp"),
                "picked": ws_picked,
                "count": IRBinaryExpr("+", ws_count, IRLiteralExpr(1, IRType.int())),
            })),
        ]},
    )

    # 3. FailSafeInt64: consumes random, then converts out-of-safe-range int64 to float.
    fail_int64_btn = IRNode(
        tag="button",
        role="widget",
        strategy=ConversionStrategy.DIRECT,
        text="FailSafeInt64",
        events={"click": [
            IRLetAction("tok", IRType.string(), IRCallExpr("env.random.next_token", []), explicit_type=True),
            IRLetAction("unsafe_f", IRType.float(), IRCallExpr("int64.to_float", [IRLiteralExpr(9_007_199_254_740_992, IRType.int64())]), explicit_type=True),
            IRSetStateAction("ws", IRStructLiteralExpr("CapNumState", {
                "rows": ws_rows,
                "lastStamp": IRVarRefExpr("local", "tok"),
                "picked": IRVarRefExpr("local", "unsafe_f"),
                "count": IRBinaryExpr("+", ws_count, IRLiteralExpr(1, IRType.int())),
            })),
        ]},
    )

    # 4. SameValueNoop: writes identical state (preserving -0.0).
    noop_btn = IRNode(
        tag="button",
        role="widget",
        strategy=ConversionStrategy.DIRECT,
        text="SameValueNoop",
        events={"click": [
            IRSetStateAction("ws", IRStructLiteralExpr("CapNumState", {
                "rows": ws_rows,
                "lastStamp": ws_stamp,
                "picked": ws_picked,
                "count": ws_count,
            })),
        ]},
    )

    # 5. FlipZero: changes ws.picked from -0.0 to +0.0 -> SameValue detects change & commits.
    flip_zero_btn = IRNode(
        tag="button",
        role="widget",
        strategy=ConversionStrategy.DIRECT,
        text="FlipZero",
        events={"click": [
            IRSetStateAction("ws", IRStructLiteralExpr("CapNumState", {
                "rows": ws_rows,
                "lastStamp": ws_stamp,
                "picked": IRLiteralExpr(0.0, IRType.float()),
                "count": ws_count,
            })),
        ]},
    )

    # 6. Repeater over sorted float model with row click capturing authoritative f64 + PRNG token.
    row_btn = IRNode(
        tag="button",
        role="widget",
        strategy=ConversionStrategy.DIRECT,
        dynamic_text=IRVarRefExpr("loop_item", "row", ("id",)),
        events={"click": [
            IRLetAction("tok", IRType.string(), IRCallExpr("env.random.next_token", []), explicit_type=True),
            IRSetStateAction("ws", IRStructLiteralExpr("CapNumState", {
                "rows": ws_rows,
                "lastStamp": IRVarRefExpr("local", "tok"),
                "picked": IRVarRefExpr("loop_item", "row", ("value",)),
                "count": ws_count,
            })),
        ]},
    )
    repeater = IRRepeatNode(
        iterable=IRVarRefExpr("derived", "ordered"),
        item_name="row",
        index_name="row_idx",
        template=row_btn,
    )

    summary_p = IRNode(
        tag="p",
        role="text",
        strategy=ConversionStrategy.DIRECT,
        dynamic_text=IRVarRefExpr("derived", "summary"),
    )

    return IRDocument(
        title="NumericCapabilities",
        source_span=span,
        structs=[
            IRStruct("MetricRow", [
                IRStructField("id", IRType.string()),
                IRStructField("value", IRType.float()),
                IRStructField("tag", IRType.string()),
            ]),
            IRStruct("CapNumState", [
                IRStructField("rows", rows_t),
                IRStructField("lastStamp", IRType.string()),
                IRStructField("picked", IRType.float()),
                IRStructField("count", IRType.int()),
            ]),
        ],
        state=[
            IRStateDecl(
                name="ws",
                value_type=state_t,
                initial_value=IRCallExpr("init_ws", []),
            ),
            IRStateDecl(
                name="tsMs",
                value_type=IRType.int64(),
                initial_value=IRLiteralExpr(1_700_000_000_000, IRType.int64()),
            ),
        ],
        reducers=[IRReducerDecl("ws", span), IRReducerDecl("tsMs", span)],
        functions=[format_summary, make_stamp, init_ws],
        collection_derivations=[
            IRCollectionDerivation(
                name="ordered",
                source=IRVarRefExpr("state", "ws", ("rows",)),
                source_type=rows_t,
                fresh_source=False,
                stages=(
                    IRCollectionStage(
                        operation="toSorted",
                        input_type=row_t,
                        output_type=rows_t,
                        order=IRCollectionOrder(
                            path=("value",),
                            key_type=IRType.float(),
                            descending=IRLiteralExpr(False, IRType.bool()),
                        ),
                    ),
                ),
                dependencies=None,
                span=span,
            ),
        ],
        derived=[
            IRDerivedDecl(
                name="summary",
                value_type=IRType.string(),
                expression=IRCallExpr("format_summary", [
                    ws_picked, ws_count, ws_stamp, IRVarRefExpr("state", "tsMs"),
                ]),
            ),
        ],
        root=IRNode(
            tag="main",
            role="container",
            strategy=ConversionStrategy.DIRECT,
            children=[record_btn, fail_nan_btn, fail_int64_btn, noop_btn, flip_zero_btn, repeater, summary_p],
        ),
    )
