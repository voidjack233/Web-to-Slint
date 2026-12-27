"""Reusable semantic IR fixture exercising native environment capabilities."""

from __future__ import annotations

from web_to_slint.ir import (
    ConversionStrategy,
    IRBinaryExpr,
    IRCallExpr,
    IRDerivedDecl,
    IRDocument,
    IRFieldAccessExpr,
    IRFunctionDecl,
    IRLetAction,
    IRLiteralExpr,
    IRNode,
    IRReducerDecl,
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
)


def make_capability_ir() -> IRDocument:
    """Build a minimal root reducer IR using CLOCK, RANDOM, and STORAGE_READ."""
    state_t = IRType.struct_ref("CapState")
    opt_str_t = IRType.nullable(IRType.string(), "null")

    # Transitive chain: stamp_entry -> read_token -> env.random.next_token
    read_token = IRFunctionDecl(
        name="read_token",
        params=[],
        return_type=IRType.string(),
        body=[IRReturnAction(IRCallExpr("env.random.next_token", []))],
    )
    stamp_entry = IRFunctionDecl(
        name="stamp_entry",
        params=[("prefix", IRType.string())],
        return_type=IRType.string(),
        body=[
            IRLetAction("ts", IRType.string(), IRCallExpr("env.clock.now_ms_text", []), explicit_type=True),
            IRLetAction("tok", IRType.string(), IRCallExpr("read_token", []), explicit_type=True),
            IRReturnAction(IRTemplateExpr([
                IRVarRefExpr("event", "prefix"),
                ":",
                IRVarRefExpr("local", "ts"),
                ":",
                IRVarRefExpr("local", "tok"),
            ])),
        ],
    )
    # Pure helper: must NOT receive an `env` parameter.
    pure_label = IRFunctionDecl(
        name="pure_label",
        params=[("count", IRType.int())],
        return_type=IRType.string(),
        body=[IRReturnAction(IRTemplateExpr(["count=", IRVarRefExpr("event", "count")]))],
    )
    # Initializer helper reading storage + clock.
    init_state = IRFunctionDecl(
        name="init_state",
        params=[],
        return_type=state_t,
        body=[
            IRLetAction("stored", opt_str_t, IRCallExpr("env.storage.get", [IRLiteralExpr("seed", IRType.string())]), explicit_type=True),
            IRLetAction("label", IRType.string(), IRTernaryExpr(
                IRBinaryExpr("==", IRFieldAccessExpr(IRVarRefExpr("local", "stored"), "tag"), IRLiteralExpr(2, IRType.int())),
                IRFieldAccessExpr(IRVarRefExpr("local", "stored"), "value"),
                IRLiteralExpr("default", IRType.string()),
            ), explicit_type=True),
            IRLetAction("ts", IRType.string(), IRCallExpr("env.clock.now_ms_text", []), explicit_type=True),
            IRReturnAction(IRStructLiteralExpr("CapState", {
                "count": IRLiteralExpr(0, IRType.int()),
                "lastStamp": IRTemplateExpr([IRVarRefExpr("local", "label"), "@", IRVarRefExpr("local", "ts")]),
                "roll": IRLiteralExpr(0, IRType.int()),
            })),
        ],
    )

    state_ref = IRVarRefExpr("state", "ws")
    count_field = IRFieldAccessExpr(state_ref, "count")
    record_btn = IRNode(
        tag="button",
        role="widget",
        strategy=ConversionStrategy.DIRECT,
        text="Record",
        events={"click": [
            IRLetAction("stamp", IRType.string(), IRCallExpr("stamp_entry", [IRLiteralExpr("ev", IRType.string())]), explicit_type=True),
            IRLetAction("roll", IRType.int(), IRCallExpr("env.random.next_bounded", [IRLiteralExpr(100, IRType.int())]), explicit_type=True),
            IRSetStateAction("ws", IRStructLiteralExpr("CapState", {
                "count": IRBinaryExpr("+", count_field, IRLiteralExpr(1, IRType.int())),
                "lastStamp": IRVarRefExpr("local", "stamp"),
                "roll": IRVarRefExpr("local", "roll"),
            })),
        ]},
    )
    fail_btn = IRNode(
        tag="button",
        role="widget",
        strategy=ConversionStrategy.DIRECT,
        text="Fail after random",
        events={"click": [
            IRLetAction("stamp", IRType.string(), IRCallExpr("stamp_entry", [IRLiteralExpr("bad", IRType.string())]), explicit_type=True),
            IRSetStateAction("ws", IRStructLiteralExpr("CapState", {
                "count": IRBinaryExpr("+", count_field, IRLiteralExpr(2147483647, IRType.int())),
                "lastStamp": IRVarRefExpr("local", "stamp"),
                "roll": IRLiteralExpr(99, IRType.int()),
            })),
        ]},
    )
    pure_inc_btn = IRNode(
        tag="button",
        role="widget",
        strategy=ConversionStrategy.DIRECT,
        text="Pure inc",
        events={"click": [
            IRSetStateAction("ws", IRStructLiteralExpr("CapState", {
                "count": IRBinaryExpr("+", count_field, IRLiteralExpr(1, IRType.int())),
                "lastStamp": IRFieldAccessExpr(state_ref, "lastStamp"),
                "roll": IRFieldAccessExpr(state_ref, "roll"),
            })),
        ]},
    )
    status_p = IRNode(
        tag="p",
        role="text",
        strategy=ConversionStrategy.DIRECT,
        dynamic_text=IRVarRefExpr("derived", "summary"),
    )

    return IRDocument(
        title="Capabilities",
        structs=[IRStruct("CapState", [
            IRStructField("count", IRType.int()),
            IRStructField("lastStamp", IRType.string()),
            IRStructField("roll", IRType.int()),
        ])],
        state=[IRStateDecl(
            name="ws",
            value_type=state_t,
            initial_value=IRCallExpr("init_state", []),
        )],
        reducers=[IRReducerDecl("ws")],
        functions=[read_token, stamp_entry, pure_label, init_state],
        derived=[IRDerivedDecl(
            name="summary",
            value_type=IRType.string(),
            expression=IRCallExpr("pure_label", [count_field]),
        )],
        root=IRNode(
            tag="main",
            role="container",
            strategy=ConversionStrategy.DIRECT,
            children=[record_btn, fail_btn, pure_inc_btn, status_p],
        ),
    )
