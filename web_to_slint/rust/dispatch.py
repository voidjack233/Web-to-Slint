"""AST for the small FIFO used by generated native callbacks."""

from . import ast as r


def dispatch_items(uses_env: bool = False):
    name = r.Name
    state = r.Type("logic::State")
    if not uses_env:
        transaction = r.Type("Transaction")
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

    env_bound = ("E: super::env::Environment",)
    transaction = r.Type("Transaction", (r.Type("E"),))
    hook_type = r.TypeAlias(
        "PostCommitHook",
        r.Type("Box", (
            r.Type("dyn FnMut(&logic::State, &mut E) -> Result<(), super::env::PostCommitError>"),
        )),
        "pub(super) ",
        generics=("E",),
    )
    error_handler_type = r.TypeAlias(
        "PostCommitErrorHandler",
        r.Type("Box", (
            r.Type("dyn FnMut(super::env::PostCommitError)"),
        )),
        "pub(super) ",
    )
    driver = r.Struct(
        "Driver",
        (
            ("state", r.Type("RefCell", (state,))),
            ("env", r.Type("RefCell", (r.Type("E"),))),
            ("pending", r.Type("RefCell", (r.Type("VecDeque", (transaction,)),))),
            ("draining", r.Type("Cell", (r.Type("bool"),))),
            ("post_commit", r.Type("RefCell", (r.Type("Option", (r.Type("PostCommitHook", (r.Type("E"),)),)),))),
            ("on_post_commit_error", r.Type("RefCell", (r.Type("Option", (r.Type("PostCommitErrorHandler"),)),))),
        ),
        visibility="pub(super) ",
        generics=env_bound,
    )
    guard = r.Struct("DrainGuard", (("draining", r.Type("Cell", (r.Type("bool"),), "&'a ")),), generics=("'a",))
    drop = r.Impl("DrainGuard<'_>", (
        r.Function("drop", (("&mut self", None),), (
            r.Evaluate(r.Method(name("self.draining"), "set", (r.Literal(False),))),
        )),
    ), "Drop")
    constructor = r.Function("new", (("state", state), ("env", r.Type("E"))), (
        r.Return(r.StructValue("Self", (
            ("state", r.Call("RefCell::new", (name("state"),))),
            ("env", r.Call("RefCell::new", (name("env"),))),
            ("pending", r.Call("RefCell::new", (r.Call("VecDeque::new"),))),
            ("draining", r.Call("Cell::new", (r.Literal(False),))),
            ("post_commit", r.Call("RefCell::new", (name("None"),))),
            ("on_post_commit_error", r.Call("RefCell::new", (name("None"),))),
        ))),
    ), r.Type("Self"), "pub(super) ")
    set_post_commit = r.Function("set_post_commit", (
        ("&self", None),
        ("hook", r.Type("PostCommitHook", (r.Type("E"),))),
        ("on_error", r.Type("PostCommitErrorHandler")),
    ), (
        r.Assign(r.Unary("*", r.Method(name("self.post_commit"), "borrow_mut")), r.Call("Some", (name("hook"),))),
        r.Assign(r.Unary("*", r.Method(name("self.on_post_commit_error"), "borrow_mut")), r.Call("Some", (name("on_error"),))),
    ), visibility="pub(super) ")
    # State and environment write borrows end before publication and post-commit hooks.
    # Failed transactions discard the draft and restore the PRNG checkpoint.
    # Post-commit persistence failures are reported separately and never roll back committed state.
    run = r.Function("run", (("&self", None), ("transaction", transaction)), (
        r.Let("state", r.Method(name("self.state"), "borrow_mut"), mutable=True),
        r.Let("env", r.Method(name("self.env"), "borrow_mut"), mutable=True),
        r.Let("draft", r.Method(name("state"), "clone"), mutable=True),
        r.Let("rng_checkpoint", r.Method(name("env"), "checkpoint")),
        r.Let("result", r.Call("transaction", (r.Unary("&mut ", name("draft")), r.Unary("&mut *", name("env"))))),
        r.If(r.Method(name("result"), "is_ok"), (
            r.Assign(r.Unary("*", name("state")), name("draft")),
        ), (
            r.Evaluate(r.Method(name("env"), "restore", (name("rng_checkpoint"),))),
        )),
        r.Return(name("result")),
    ), r.Type("logic::DispatchResult"))
    run_post_commit = r.Function("run_post_commit", (("&self", None),), (
        r.Let("hook", r.Method(r.Method(name("self.post_commit"), "borrow_mut"), "take")),
        r.IfLet("Some(mut hook)", name("hook"), (
            r.Let("outcome", r.Block((
                r.Let("state", r.Method(name("self.state"), "borrow")),
                r.Let("env", r.Method(name("self.env"), "borrow_mut"), mutable=True),
            ), r.Call("hook", (r.Unary("&*", name("state")), r.Unary("&mut *", name("env")))))),
            r.Let("slot", r.Method(name("self.post_commit"), "borrow_mut"), mutable=True),
            r.If(r.Method(name("slot"), "is_none"), (
                r.Assign(r.Unary("*", name("slot")), r.Call("Some", (name("hook"),))),
            )),
            r.Evaluate(r.Call("drop", (name("slot"),))),
            r.IfLet("Err(err)", name("outcome"), (
                r.Let("on_err", r.Method(r.Method(name("self.on_post_commit_error"), "borrow_mut"), "take")),
                r.IfLet("Some(mut on_err)", name("on_err"), (
                    r.Evaluate(r.Call("on_err", (name("err"),))),
                    r.Let("err_slot", r.Method(name("self.on_post_commit_error"), "borrow_mut"), mutable=True),
                    r.If(r.Method(name("err_slot"), "is_none"), (
                        r.Assign(r.Unary("*", name("err_slot")), r.Call("Some", (name("on_err"),))),
                    )),
                ), (
                    r.Evaluate(r.Call("eprintln!", (
                        r.Literal("Web-to-Slint post-commit {} failed: {}"),
                        r.Field(name("err"), "operation"),
                        r.Field(name("err"), "message"),
                    ))),
                )),
            )),
        )),
    ))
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
                    r.Evaluate(r.Method(name("self"), "run_post_commit")),
                ), (
                    r.IfLet("Err(message)", name("result"), (
                        r.Evaluate(r.Call("eprintln!", (r.Literal("Web-to-Slint transaction rejected: {}"), name("message")))),
                    )),
                )),
            ), (r.Break(),)),
        )),
    ), visibility="pub(super) ")
    return hook_type, error_handler_type, driver, guard, drop, r.Impl("Driver<E>", (constructor, set_post_commit, run, run_post_commit, submit), generics=env_bound)
