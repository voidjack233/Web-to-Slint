"""AST for the small FIFO used by generated native callbacks."""

from . import ast as r


def dispatch_items():
    name = r.Name
    transaction = r.Type("Transaction")
    state = r.Type("logic::State")
    driver = r.Struct(
        "Driver",
        (
            ("state", r.Type("RefCell", (state,))),
            ("pending", r.Type("RefCell", (r.Type("VecDeque", (transaction,)),))),
            ("draining", r.Type("Cell", (r.Type("bool"),))),
        ),
        visibility="pub(super) ",
    )
    guard = r.Struct("DrainGuard", (("draining", r.Type("Cell", (r.Type("bool"),), "&'a ")),), generics=("'a",))
    drop = r.Impl("DrainGuard<'_>", (
        r.Function("drop", (("&mut self", None),), (
            r.Evaluate(r.Method(name("self.draining"), "set", (r.Literal(False),))),
        )),
    ), "Drop")
    constructor = r.Function("new", (("state", state),), (
        r.Return(r.StructValue("Self", (
            ("state", r.Call("RefCell::new", (name("state"),))),
            ("pending", r.Call("RefCell::new", (r.Call("VecDeque::new"),))),
            ("draining", r.Call("Cell::new", (r.Literal(False),))),
        ))),
    ), r.Type("Self"), "pub(super) ")
    # Pending and committed state borrows end before a host can observe the view.
    # A draft shares the source Vec until its first mutation.
    run = r.Function("run", (("&self", None), ("transaction", transaction)), (
        r.Let("state", r.Method(name("self.state"), "borrow_mut"), mutable=True),
        r.Let("draft", r.Method(name("state"), "clone"), mutable=True),
        r.Let("result", r.Call("transaction", (r.Unary("&mut ", name("draft")),))),
        r.If(r.Method(name("result"), "is_ok"), (
            r.Assign(r.Unary("*", name("state")), name("draft")),
        )),
        r.Return(name("result")),
    ), r.Type("logic::DispatchResult"))
    submit = r.Function("submit", (
        ("&self", None), ("transaction", transaction), ("mut publish", r.Type("impl FnMut(logic::View)")),
    ), (
        r.Evaluate(r.Method(r.Method(name("self.pending"), "borrow_mut"), "push_back", (name("transaction"),))),
        r.If(r.Method(name("self.draining"), "replace", (r.Literal(True),)), (r.Return(name("()")),)),
        r.Let("_guard", r.StructValue("DrainGuard", (("draining", r.Unary("&", name("self.draining"))),))),
        r.Loop((
            r.Let("pending", r.Method(r.Method(name("self.pending"), "borrow_mut"), "pop_front")),
            r.IfLet("Some(transaction)", name("pending"), (
                r.Let("result", r.Method(name("self"), "run", (name("transaction"),))),
                r.IfLet("Ok(Some(view))", name("result"), (
                    r.Evaluate(r.Call("publish", (name("view"),))),
                ), (
                    r.IfLet("Err(message)", name("result"), (
                        r.Evaluate(r.Call("eprintln!", (r.Literal("Web-to-Slint transaction rejected: {}"), name("message")))),
                    )),
                )),
            ), (r.Break(),)),
        )),
    ), visibility="pub(super) ")
    return driver, guard, drop, r.Impl("Driver", (constructor, run, submit))
