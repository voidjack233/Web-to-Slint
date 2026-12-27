"""Lower the typed Slint boundary and its per-instance transaction bridge."""

from dataclasses import dataclass

from ..converter.symbols import register_document_symbols
from . import ast as r
from .dispatch import dispatch_items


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
    def __init__(self, plan, domain, fields):
        self.plan = plan
        self.domain = domain
        self.fields = fields
        self.symbols, self.scope = register_document_symbols(plan.slint)

    def _boundary(self, t, value):
        if t.kind == "nullable":
            return r.Method(r.Method(value, "as_ref"), "map_or_else", (
                r.Closure((), (r.Return(r.TupleValue((r.Literal(0), r.Call("Default::default")))),)),
                r.Closure(("payload",), (r.Return(r.TupleValue((
                    r.Literal(2), self._boundary(t.element_type, r.Unary("*", r.Name("payload"))),
                ))),)),
            ))
        if t.kind == "struct":
            return r.Call("publish_" + self.domain[t.struct_name].lower(), (r.Unary("&", value),))
        if t.kind == "string":
            return r.Call("slint::SharedString::from", (r.Method(value, "as_str"),))
        return value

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

        conversions = []
        pending = []
        for collection in self.plan.collections:
            t = collection.value_type
            payload = t.element_type if t.kind in ("list", "nullable") else t
            if payload.kind == "struct":
                pending.append(payload.struct_name)
        seen = set()
        while pending:
            name = pending.pop()
            if name in seen:
                continue
            seen.add(name)
            fields = []
            for raw, (field, t) in self.fields[name].items():
                dest = _rust_member(self.symbols.struct_fields[name][raw])
                fields.append((dest, self._boundary(t, r.Field(r.Name("value"), field))))
                if t.kind == "struct":
                    pending.append(t.struct_name)
            domain_type = self.domain[name]
            ui_type = "ui::" + _rust_member(self.symbols.struct_names[name])
            conversions.append(r.Function(
                "publish_" + domain_type.lower(), (("value", r.Type("logic::" + domain_type, reference="&")),),
                (r.Return(r.StructValue(ui_type, tuple(fields))),), r.Type(ui_type),
            ))
        snapshot = r.Name("snapshot")
        prepare = [
            r.Let("snapshot", r.Method(r.Name("ui"), "get_" + property_name), mutable=True),
            r.Assign(r.Field(snapshot, "ready"), r.Literal(True)),
        ]
        has_models = False
        for collection in self.plan.collections:
            fields = self.plan.collection_fields[collection.name]
            name = fields.value.replace("-", "_")
            projected = r.Field(r.Name("view"), name)
            t = collection.value_type
            value = r.Name("value")
            if fields.count is None:
                prepare.append(r.IfLet("Some(value)", projected, (
                    r.Assign(r.Field(snapshot, name), self._boundary(t, r.Unary("*", value))),
                )))
                continue
            has_models = True
            count = fields.count.replace("-", "_")
            empty = fields.empty.replace("-", "_")
            transform = r.Closure(("row",), (r.Return(self._boundary(t.element_type, r.Unary("*", r.Name("row")))),))
            rows = r.Method(r.Method(r.Method(value, "iter"), "map", (transform,)), "collect")
            prepare.append(r.IfLet("Some(value)", projected, (
                r.Let("count", r.Call("logic::count_as_int", (r.Method(value, "len"),))),
                r.Assign(r.Field(snapshot, count), r.Name("count")),
                r.Assign(r.Field(snapshot, empty), r.Binary(r.Name("count"), "==", r.Literal(0))),
                r.Assign(r.Field(snapshot, name), r.Call("slint::ModelRc::new", (
                    r.StructValue("PublishedRows", (("rows", rows),)),
                ))),
            )))
        for state in self.plan.hosted_state:
            if field := self.plan.scalar_fields.get(state.name):
                name = field.replace("-", "_")
                prepare.append(r.Assign(r.Field(snapshot, name), self._boundary(state.value_type, r.Field(r.Name("view"), name))))
        publish = r.Function("publish", (("ui", r.Type(ui_app, reference="&")), ("view", r.Type("logic::View"))), (
            *prepare, r.Evaluate(r.Method(r.Name("ui"), "set_" + property_name, (snapshot,))),
        ))
        register = []
        for i, (name, event) in enumerate(zip(event_names, self.plan.events)):
            params = tuple(f"arg_{n}" for n in range(len(event.arguments)))
            args = tuple(
                r.Method(r.Name(param), "to_string") if t.kind == "string" else r.Name(param)
                for param, (_, t) in zip(params, event.arguments)
            )
            transaction = r.Closure(("state",), (
                r.Return(r.Method(r.Name("state"), f"dispatch_{i}", args)),
            ), move=True)
            register.extend((
                r.Let("driver", r.Call("Rc::clone", (r.Unary("&", r.Name("owner")),))),
                r.Let("weak", r.Method(r.Name("ui"), "as_weak")),
                r.Evaluate(r.Method(r.Name("ui"), "on_" + name, (r.Closure(params, (
                    r.IfLet("Some(ui)", r.Method(r.Name("weak"), "upgrade"), (
                        self._submit("driver", transaction, r.Unary("&", r.Name("ui"))),
                    )),
                ), move=True),))),
            ))

        first_view = r.Closure(("_state",), (
            r.Return(r.Call("Ok", (r.Call("Some", (r.Name("view"),)),))),
        ), move=True)
        attach = r.Function("attach", (("ui", r.Type(ui_app, reference="&")),), (
            r.If(r.Method(r.Name("ui"), "invoke_" + attachment_callback),
                 (r.Return(r.Call("Err", (r.Literal("generated application is already attached"),))),)),
            r.Let("initial", r.Try(r.Call("logic::State::new")), mutable=True),
            r.Let("view", r.Try(r.Method(r.Name("initial"), "view"))),
            r.Evaluate(r.Method(r.Name("ui"), "on_" + attachment_callback, (
                r.Closure((), (r.Return(r.Literal(True)),)),
            ))),
            *((r.Let("owner", r.Call("Rc::new", (r.Call("Driver::new", (r.Name("initial"),)),))),
               *register, self._submit("owner", first_view, r.Name("ui")))
              if register else (
                  r.Evaluate(r.Call("publish", (r.Name("ui"), r.Name("view")))),
              )),
            r.Return(r.Call("Ok", (r.Name("()"),))),
        ), r.Type("Result", (r.Type("()"), r.Type("str", reference="&'static "))), "pub ")
        imports = ("use super::{logic, super::ui};",)
        if register:
            imports += (
                "use slint::ComponentHandle;",
                "use std::{cell::{Cell, RefCell}, collections::VecDeque, rc::Rc};",
            )
        transaction = r.TypeAlias("Transaction", r.Type("Box", (
            r.Type("dyn FnOnce(&mut logic::State) -> logic::DispatchResult"),
        )))
        return r.Module((
            *((model, model_impl) if has_models else ()), *conversions, publish, *((transaction, *dispatch_items()) if register else ()), attach,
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
