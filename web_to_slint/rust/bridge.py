"""Lower the typed Slint boundary and its per-instance transaction bridge."""

from dataclasses import dataclass

from ..converter.symbols import register_document_symbols
from . import ast as r
from .dispatch import dispatch_items, hosted_effect_driver_item


def _rust_member(name):
    if name in {"self", "Self", "super", "crate"}:
        return name + "_"
    return "r#" + name.replace("-", "_")


@dataclass
class BridgeOutput:
    module: r.Module
    snapshot_property: str
    snapshot_type: str
    attachment_callback: str
    events: list[str]


class BridgeLowerer:
    def __init__(self, plan, domain, fields, timer_callbacks=()):
        self.plan = plan
        self.domain = domain
        self.fields = fields
        self.timer_callbacks = [(slot, uses_env) for slot, uses_env, _ in timer_callbacks]
        self.symbols, self.scope = register_document_symbols(plan.slint)

    def _boundary(self, t, value, *, borrowed=False):
        if t.kind == "nullable":
            if t.absence == {"null", "undefined"}:
                ref = value if borrowed else r.Unary("&", value)
                return r.Choose(
                    r.Binary(r.Method(ref, "tag"), "==", r.Literal(2)),
                    r.TupleValue((r.Literal(2), self._boundary(t.element_type, r.Method(ref, "as_value"), borrowed=True))),
                    r.TupleValue((r.Method(ref, "tag"), r.Call("Default::default"))),
                )
            absent_tag = 1 if t.absence == {"null"} else 0
            return r.Method(r.Method(value, "as_ref"), "map_or_else", (
                r.Closure((), (r.Return(r.TupleValue((r.Literal(absent_tag), r.Call("Default::default")))),)),
                r.Closure(("payload",), (r.Return(r.TupleValue((
                    r.Literal(2), self._boundary(t.element_type, r.Name("payload"), borrowed=True),
                ))),)),
            ))
        if t.kind == "list":
            transform = r.Closure(("row",), (r.Return(self._boundary(t.element_type, r.Name("row"), borrowed=True)),))
            rows = r.Method(r.Method(r.Method(value, "iter"), "map", (transform,)), "collect")
            return r.Call("slint::ModelRc::new", (r.StructValue("PublishedRows", (("rows", rows),)),))
        if t.kind == "struct":
            arg = value if borrowed else r.Unary("&", value)
            return r.Call("publish_" + self.domain[t.struct_name].lower(), (arg,))
        if t.kind == "float":
            return r.Cast(r.Unary("*", value) if borrowed else value, r.Type("f32"))
        if t.kind == "int64":
            raise ValueError("internal int64 type cannot cross the Slint boundary")
        if t.kind == "date":
            raise ValueError("JavaScript Date type cannot cross the Slint boundary")
        if t.kind == "string":
            return r.Call("slint::SharedString::from", (r.Method(value, "as_str"),))
        return r.Unary("*", value) if borrowed else value

    def _ingress(self, t, value, *, borrowed=False):
        if t.kind == "nullable":
            tag = r.Field(value, "0")
            payload = r.Field(value, "1")
            if t.absence == {"null", "undefined"}:
                inner = self._ingress(t.element_type, payload, borrowed=True)
                return r.Choose(
                    r.Binary(tag, "==", r.Literal(2)),
                    r.Call("logic::Nullable::Value", (inner,)),
                    r.Choose(
                        r.Binary(tag, "==", r.Literal(1)),
                        r.Name("logic::Nullable::Null"),
                        r.Name("logic::Nullable::Undefined"),
                    ),
                )
            inner = self._ingress(t.element_type, payload, borrowed=True)
            return r.Choose(r.Binary(tag, "==", r.Literal(2)), r.Call("Some", (inner,)), r.Name("None"))
        if t.kind == "list":
            transform = r.Closure(("row",), (r.Return(self._ingress(t.element_type, r.Name("row"))),))
            return r.Method(r.Method(r.Method(value, "iter"), "map", (transform,)), "collect")
        if t.kind == "struct":
            arg = value if borrowed else r.Unary("&", value)
            return r.Call("ingest_" + self.domain[t.struct_name].lower(), (arg,))
        if t.kind == "float":
            return r.Call("f64::from", (r.Unary("*", value) if borrowed else value,))
        if t.kind == "int64":
            raise ValueError("internal int64 type cannot cross the Slint boundary")
        if t.kind == "date":
            raise ValueError("JavaScript Date type cannot cross the Slint boundary")
        if t.kind == "string":
            return r.Method(value, "to_string")
        return r.Unary("*", value) if borrowed else value

    def _type_contains_list(self, t, seen=frozenset()):
        if t.kind == "list":
            return True
        if t.kind == "nullable" and t.element_type is not None:
            return self._type_contains_list(t.element_type, seen)
        if t.kind == "struct" and t.struct_name in self.fields and t.struct_name not in seen:
            return any(self._type_contains_list(ft, seen | {t.struct_name}) for _, ft in self.fields[t.struct_name].values())
        return False

    def _collect_structs(self, types):
        ordered = []
        seen = set()

        def visit(t):
            if t.kind in ("list", "nullable") and t.element_type is not None:
                visit(t.element_type)
            elif t.kind == "struct" and t.struct_name in self.domain and t.struct_name not in seen:
                seen.add(t.struct_name)
                for _, (_, ft) in self.fields[t.struct_name].items():
                    visit(ft)
                ordered.append(t.struct_name)

        for t in types:
            visit(t)
        return ordered

    def _module(self, property_name, attachment_callback, event_names):
        ui_row = r.Type("T")
        ui_app = "ui::" + _rust_member(self.scope.component_name)
        model = r.Struct("PublishedRows", (("rows", r.Type("Vec", (ui_row,))),), generics=("T",))
        rows = r.Field(r.Name("self"), "rows")
        model_impl = r.Impl("PublishedRows<T>", (
            r.Function("row_count", (("&self", None),), (r.Return(r.Method(rows, "len")),), r.Type("usize")),
            r.Function("row_data", (("&self", None), ("index", r.Type("usize"))), (
                r.Return(r.Method(r.Method(rows, "get", (r.Name("index"),)), "cloned")),
            ), r.Type("Option", (ui_row,))),
            r.Function("model_tracker", (("&self", None),), (r.Return(r.Name("&()")),), r.Type("dyn slint::ModelTracker", reference="&")),
        ), "slint::Model", (("Data", ui_row),), ("T: Clone + 'static",))

        publish_types = [
            *(c.value_type for c in self.plan.collections),
            *(d.value_type for d in self.plan.hosted_derived if d.name in self.plan.derived_fields),
            *(s.value_type for s in self.plan.hosted_state if s.name in self.plan.scalar_fields),
        ]
        ingress_types = [t for event in self.plan.events for _, t in event.arguments]
        has_models = any(self._type_contains_list(t) for t in publish_types)
        uses_model_trait = any(self._type_contains_list(t) for t in ingress_types)

        conversions = []
        for name in self._collect_structs(publish_types):
            fields = []
            for raw, (field, t) in self.fields[name].items():
                dest = _rust_member(self.symbols.struct_fields[name][raw])
                fields.append((dest, self._boundary(t, r.Field(r.Name("value"), field))))
            domain_type = self.domain[name]
            ui_type = "ui::" + _rust_member(self.symbols.struct_names[name])
            conversions.append(r.Function(
                "publish_" + domain_type.lower(), (("value", r.Type("logic::" + domain_type, reference="&")),),
                (r.Return(r.StructValue(ui_type, tuple(fields))),), r.Type(ui_type),
            ))
        for name in self._collect_structs(ingress_types):
            fields = []
            for raw, (field, t) in self.fields[name].items():
                src = _rust_member(self.symbols.struct_fields[name][raw])
                fields.append((field, self._ingress(t, r.Field(r.Name("value"), src))))
            domain_type = self.domain[name]
            ui_type = "ui::" + _rust_member(self.symbols.struct_names[name])
            conversions.append(r.Function(
                "ingest_" + domain_type.lower(), (("value", r.Type(ui_type, reference="&")),),
                (r.Return(r.StructValue("logic::" + domain_type, tuple(fields))),), r.Type("logic::" + domain_type),
            ))

        snapshot = r.Name("snapshot")
        prepare = [
            r.Let("snapshot", r.Method(r.Name("ui"), "get_" + property_name), mutable=True),
            r.Assign(r.Field(snapshot, "ready"), r.Literal(True)),
        ]
        for index, collection in enumerate(self.plan.collections):
            fields = self.plan.collection_fields[collection.name]
            name = fields.value.replace("-", "_")
            projected = r.Field(r.Name("view"), name)
            t = collection.value_type
            value = r.Name("value")
            if fields.count is None:
                prepare.append(r.IfLet("Some(value)", projected, (
                    r.Assign(r.Field(snapshot, name), self._boundary(t, r.Method(value, "as_ref"), borrowed=True)),
                )))
                continue
            count = fields.count.replace("-", "_")
            empty = fields.empty.replace("-", "_")
            row = self._boundary(t.element_type, r.Name("row"), borrowed=True)
            if schema := self.plan.model_rows.get(collection.name):
                members = self.symbols.struct_fields[schema.name]
                row = r.StructValue("ui::" + _rust_member(self.symbols.struct_names[schema.name]), (
                    (_rust_member(members["payload"]), row),
                    (_rust_member(members["revision"]), r.Field(r.Name("view"), f"model_revision_{index}")),
                ))
            transform = r.Closure(("row",), (r.Return(row),))
            rows = r.Method(r.Method(r.Method(value, "iter"), "map", (transform,)), "collect")
            prepare.append(r.IfLet("Some(value)", projected, (
                r.Let("count", r.Call("logic::count_as_int", (r.Method(value, "len"),))),
                r.Assign(r.Field(snapshot, count), r.Name("count")),
                r.Assign(r.Field(snapshot, empty), r.Binary(r.Name("count"), "==", r.Literal(0))),
                r.Assign(r.Field(snapshot, name), r.Call("slint::ModelRc::new", (
                    r.StructValue("PublishedRows", (("rows", rows),)),
                ))),
            )))
        for item in self.plan.hosted_derived:
            projection = self.plan.derived_fields.get(item.name)
            if projection is None:
                continue
            name = projection.replace("-", "_")
            projected = r.Field(r.Name("view"), name)
            prepare.append(r.IfLet("Some(value)", projected, (
                r.Assign(r.Field(snapshot, name), self._boundary(item.value_type, r.Method(r.Name("value"), "as_ref"), borrowed=True)),
            )))
        for state in self.plan.hosted_state:
            if field := self.plan.scalar_fields.get(state.name):
                name = field.replace("-", "_")
                target = r.Field(snapshot, name)
                value = r.Field(r.Name("view"), name)
                if state.name in self.plan.model_state_projections:
                    prepare.append(r.IfLet("Some(value)", value, (
                        r.Assign(target, self._boundary(state.value_type, r.Name("value"))),
                    )))
                else:
                    prepare.append(r.Assign(target, self._boundary(state.value_type, value)))
        if self.plan.ui_fields:
            state_types = {s.name: s.value_type for s in self.plan.semantic.state}
            for name, field in self.plan.ui_fields.items():
                member = _rust_member(self.symbols.struct_fields[self.plan.snapshot.name][field])
                projected = r.Field(r.Name("view"), field.replace("-", "_"))
                prepare.append(r.IfLet("Some(value)", projected, (
                    r.Assign(r.Field(snapshot, member), self._boundary(state_types[name], r.Name("value"))),
                )))
        publish = r.Function("publish", (("ui", r.Type(ui_app, reference="&")), ("view", r.Type("logic::View"))), (
            *prepare, r.Evaluate(r.Method(r.Name("ui"), "set_" + property_name, (snapshot,))),
        ))
        register = []
        uses_env = self.plan.capabilities.uses_environment
        has_effects = bool(self.plan.hosted_effects)
        needs_driver = bool(self.plan.events) or has_effects
        for i, (name, event) in enumerate(zip(event_names, self.plan.events)):
            params = tuple(f"arg_{n}" for n in range(len(event.arguments)))
            args = tuple(
                self._ingress(t, r.Name(param))
                for param, (_, t) in zip(params, event.arguments)
            )
            if uses_env:
                ev_uses_env = self.plan.capabilities.event_uses_env(i)
                call_args = (r.Name("env"), *args) if ev_uses_env else args
                closure_params = ("state", "env" if ev_uses_env else "_env")
                transaction = r.Closure(closure_params, (
                    r.Return(r.Method(r.Name("state"), f"dispatch_{i}", call_args)),
                ), move=True)
            else:
                transaction = r.Closure(("state",), (
                    r.Return(r.Method(r.Name("state"), f"dispatch_{i}", args)),
                ), move=True)
            submit_stmt = (
                r.Evaluate(r.Method(r.Name("driver"), "submit_with_ui", (r.Unary("&", r.Name("ui")), r.Call("Box::new", (transaction,)))))
                if has_effects
                else self._submit("driver", transaction, r.Unary("&", r.Name("ui")))
            )
            register.extend((
                r.Let("driver", r.Call("Rc::clone", (r.Unary("&", r.Name("owner")),))),
                r.Let("weak", r.Method(r.Name("ui"), "as_weak")),
                r.Evaluate(r.Method(r.Name("ui"), "on_" + name, (r.Closure(params, (
                    r.IfLet("Some(ui)", r.Method(r.Name("weak"), "upgrade"), (
                        submit_stmt,
                    )),
                ), move=True),))),
            ))

        if uses_env:
            first_view = r.Closure(("_state", "_env"), (
                r.Return(r.Call("Ok", (r.Call("Some", (r.Name("view"),)),))),
            ), move=True)
            if needs_driver:
                if has_effects:
                    # Keep Driver alive for the lifetime of `ui` (drops cleanly when `ui` drops, zero cycles).
                    attach_owner_stmts = (
                        r.Let("owner", r.Call("Rc::new", (r.Call("Driver::new", (r.Name("initial"), r.Name("env"))),))),
                        r.Let("keep_owner", r.Call("Rc::clone", (r.Unary("&", r.Name("owner")),))),
                        r.Evaluate(r.Method(r.Name("ui"), "on_" + attachment_callback, (
                            r.Closure((), (
                                r.Let("_keep", r.Unary("&", r.Name("keep_owner"))),
                                r.Return(r.Literal(True)),
                            ), move=True),
                        ))),
                        *register,
                        r.Evaluate(r.Method(r.Name("owner"), "submit_with_ui", (r.Name("ui"), r.Call("Box::new", (first_view,))))),
                    )
                else:
                    attach_owner_stmts = (
                        r.Evaluate(r.Method(r.Name("ui"), "on_" + attachment_callback, (
                            r.Closure((), (r.Return(r.Literal(True)),)),
                        ))),
                        r.Let("owner", r.Call("Rc::new", (r.Call("Driver::new", (r.Name("initial"), r.Name("env"))),))),
                        *register,
                        self._submit("owner", first_view, r.Name("ui")),
                    )
            else:
                attach_owner_stmts = (
                    r.Evaluate(r.Method(r.Name("ui"), "on_" + attachment_callback, (
                        r.Closure((), (r.Return(r.Literal(True)),)),
                    ))),
                    r.Evaluate(r.Call("publish", (r.Name("ui"), r.Name("view")))),
                )
            attach_with_env = r.Function(
                "attach_with_env",
                (("ui", r.Type(ui_app, reference="&")), ("mut env", r.Type("E"))),
                (
                    r.If(r.Method(r.Name("ui"), "invoke_" + attachment_callback),
                         (r.Return(r.Call("Err", (r.Literal("generated application is already attached"),))),)),
                    r.Let("rng_checkpoint", r.Method(r.Name("env"), "checkpoint")),
                    r.Let("initial_result", r.Call("logic::State::new", (r.Unary("&mut ", r.Name("env")),))),
                    r.IfLet("Err(err)", r.Name("initial_result"), (
                        r.Evaluate(r.Method(r.Name("env"), "restore", (r.Name("rng_checkpoint"),))),
                        r.Return(r.Call("Err", (r.Name("err"),))),
                    )),
                    r.Let("initial", r.Method(r.Name("initial_result"), "expect", (r.Literal("checked above"),)), mutable=True),
                    r.Let("view_result", r.Method(r.Name("initial"), "view")),
                    r.IfLet("Err(err)", r.Name("view_result"), (
                        r.Evaluate(r.Method(r.Name("env"), "restore", (r.Name("rng_checkpoint"),))),
                        r.Return(r.Call("Err", (r.Name("err"),))),
                    )),
                    r.Let("view", r.Method(r.Name("view_result"), "expect", (r.Literal("checked above"),))),
                    *attach_owner_stmts,
                    r.Return(r.Call("Ok", (r.Name("()"),))),
                ),
                r.Type("Result", (r.Type("()"), r.Type("str", reference="&'static "))),
                "pub ",
                generics=("E: super::env::Environment + 'static",),
            )
            attach = r.Function("attach", (("ui", r.Type(ui_app, reference="&")),), (
                r.Return(r.Call("attach_with_env", (r.Name("ui"), r.Call("super::env::default_environment")))),
            ), r.Type("Result", (r.Type("()"), r.Type("str", reference="&'static "))), "pub ")
            attach_items = (attach_with_env, attach)
        else:
            first_view = r.Closure(("_state",), (
                r.Return(r.Call("Ok", (r.Call("Some", (r.Name("view"),)),))),
            ), move=True)
            if needs_driver:
                if has_effects:
                    attach_owner_stmts = (
                        r.Let("owner", r.Call("Rc::new", (r.Call("Driver::new", (r.Name("initial"),)),))),
                        r.Let("keep_owner", r.Call("Rc::clone", (r.Unary("&", r.Name("owner")),))),
                        r.Evaluate(r.Method(r.Name("ui"), "on_" + attachment_callback, (
                            r.Closure((), (
                                r.Let("_keep", r.Unary("&", r.Name("keep_owner"))),
                                r.Return(r.Literal(True)),
                            ), move=True),
                        ))),
                        *register,
                        r.Evaluate(r.Method(r.Name("owner"), "submit_with_ui", (r.Name("ui"), r.Call("Box::new", (first_view,))))),
                    )
                else:
                    attach_owner_stmts = (
                        r.Evaluate(r.Method(r.Name("ui"), "on_" + attachment_callback, (
                            r.Closure((), (r.Return(r.Literal(True)),)),
                        ))),
                        r.Let("owner", r.Call("Rc::new", (r.Call("Driver::new", (r.Name("initial"),)),))),
                        *register,
                        self._submit("owner", first_view, r.Name("ui")),
                    )
            else:
                attach_owner_stmts = (
                    r.Evaluate(r.Method(r.Name("ui"), "on_" + attachment_callback, (
                        r.Closure((), (r.Return(r.Literal(True)),)),
                    ))),
                    r.Evaluate(r.Call("publish", (r.Name("ui"), r.Name("view")))),
                )
            attach = r.Function("attach", (("ui", r.Type(ui_app, reference="&")),), (
                r.If(r.Method(r.Name("ui"), "invoke_" + attachment_callback),
                     (r.Return(r.Call("Err", (r.Literal("generated application is already attached"),))),)),
                r.Let("initial", r.Try(r.Call("logic::State::new")), mutable=True),
                r.Let("view", r.Try(r.Method(r.Name("initial"), "view"))),
                *attach_owner_stmts,
                r.Return(r.Call("Ok", (r.Name("()"),))),
            ), r.Type("Result", (r.Type("()"), r.Type("str", reference="&'static "))), "pub ")
            attach_items = (attach,)
        imports = ("use super::{logic, super::ui};",)
        if uses_model_trait:
            imports += ("use slint::Model;",)
        if needs_driver:
            imports += (
                "use slint::ComponentHandle;",
                "use std::{cell::{Cell, RefCell}, collections::VecDeque, rc::Rc};",
            )
        if uses_env:
            transaction = r.TypeAlias(
                "Transaction",
                r.Type("Box", (r.Type("dyn FnOnce(&mut logic::State, &mut E) -> logic::DispatchResult"),)),
                generics=("E",),
            )
        else:
            transaction = r.TypeAlias("Transaction", r.Type("Box", (
                r.Type("dyn FnOnce(&mut logic::State) -> logic::DispatchResult"),
            )))
        if needs_driver:
            if has_effects:
                total_timers = sum(e.timer_slots for e in self.plan.hosted_effects)
                driver_items = (
                    transaction,
                    hosted_effect_driver_item(
                        uses_env=uses_env,
                        ui_app=ui_app,
                        effects_count=len(self.plan.hosted_effects),
                        effect_uses_env=[self.plan.capabilities.effect_uses_env(i) for i in range(len(self.plan.hosted_effects))],
                        total_timer_slots=total_timers,
                        timer_callbacks=self.timer_callbacks,
                    ),
                )
            else:
                driver_items = (transaction, *dispatch_items(uses_env))
        else:
            driver_items = ()
        return r.Module((
            *((model, model_impl) if has_models else ()), *conversions, publish,
            *driver_items, *attach_items,
        ), imports)

    @staticmethod
    def _submit(driver, transaction, ui):
        sink = r.Closure(("view",), (r.Evaluate(r.Call("publish", (ui, r.Name("view")))),))
        return r.Evaluate(r.Method(r.Name(driver), "submit", (r.Call("Box::new", (transaction,)), sink)))

    def lower(self):
        prop = self.scope.resolve_member("prop", self.plan.snapshot_property)[0]
        attachment = self.scope.resolve_member("callback", self.plan.attachment_callback)[0]
        events = [self.scope.resolve_member("callback", event.name)[0] for event in self.plan.events]
        return BridgeOutput(
            self._module(prop.replace("-", "_"), attachment.replace("-", "_"),
                         [name.replace("-", "_") for name in events]),
            prop, self.symbols.struct_names[self.plan.snapshot.name], attachment, events,
        )
