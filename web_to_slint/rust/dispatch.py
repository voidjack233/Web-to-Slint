"""AST for the small FIFO used by generated native callbacks."""

from . import ast as r


def hosted_effect_driver_item(
    *,
    uses_env: bool,
    ui_app: str,
    effects_count: int,
    effect_uses_env: list[bool],
    total_timer_slots: int,
    timer_callbacks: list[tuple[int, bool]],
) -> r.RawItem:
    """Emit Driver with hosted useEffect dependency tracking, cleanup, timers, and Drop safety."""
    dep_fields = "\n".join(f"    dep_{i}: Option<logic::EffectDeps{i}>," for i in range(effects_count))
    dep_inits = "\n".join(f"            dep_{i}: None," for i in range(effects_count))
    timers_field = "    timers: Vec<(Option<u64>, Option<slint::Timer>)>," if total_timer_slots > 0 else ""
    timers_init = (
        f"            timers: (0..{total_timer_slots}).map(|_| (Some(0_u64), None)).collect(),"
        if total_timer_slots > 0
        else ""
    )

    # Helper to apply EffectCommands (ScheduleTimer / CancelTimer).
    timer_match_arms = []
    for slot, cb_uses_env in timer_callbacks:
        if uses_env:
            tx_body = (
                f"state.effect_timer_{slot}(env)"
                if cb_uses_env
                else f"state.effect_timer_{slot}()"
            )
            tx_closure = f"Box::new(move |state, env| {{ let _ = &env; {tx_body} }})"
        else:
            tx_closure = f"Box::new(move |state| state.effect_timer_{slot}())"
        timer_match_arms.append(f"""                {slot} => {{
                    let weak_driver = Rc::downgrade(self);
                    let weak_ui = ui.as_weak();
                    timer.start(
                        slint::TimerMode::SingleShot,
                        std::time::Duration::from_millis(delay_ms),
                        move || {{
                            if let (Some(driver), Some(ui)) = (weak_driver.upgrade(), weak_ui.upgrade()) {{
                                let active = {{
                                    let mut es = driver.effects.borrow_mut();
                                    if es.timers[{slot}].0 == Some(expected_gen) {{
                                        es.timers[{slot}].1 = None;
                                        true
                                    }} else {{
                                        false
                                    }}
                                }};
                                if active {{
                                    driver.submit_with_ui(&ui, {tx_closure});
                                }}
                            }}
                        }},
                    );
                }}""")
    timer_dispatch = "\n".join(timer_match_arms)
    timer_overflow_report = (
        'self.report_post_commit_error(super::env::PostCommitError { operation: "timer", message: "timer generation counter exhausted" });'
        if uses_env
        else 'eprintln!("Web-to-Slint timer generation counter exhausted");'
    )
    apply_cmds_body = (
        f"""        for cmd in cmds {{
            match cmd {{
                logic::EffectCommand::CancelTimer(slot) => {{
                    let mut es = self.effects.borrow_mut();
                    if let Some((gen_id, handle)) = es.timers.get_mut(slot) {{
                        if let Some(t) = handle.take() {{
                            t.stop();
                        }}
                        *gen_id = gen_id.and_then(|g| g.checked_add(1));
                    }}
                }}
                logic::EffectCommand::ScheduleTimer(slot, delay_ms) => {{
                    let next_gen = {{
                        let mut es = self.effects.borrow_mut();
                        let entry = &mut es.timers[slot];
                        if let Some(old) = entry.1.take() {{
                            old.stop();
                        }}
                        entry.0 = entry.0.and_then(|g| g.checked_add(1));
                        entry.0
                    }};
                    let Some(expected_gen) = next_gen else {{
                        {timer_overflow_report}
                        continue;
                    }};
                    let timer = slint::Timer::default();
                    match slot {{
{timer_dispatch}
                        _ => {{}}
                    }}
                    let mut es = self.effects.borrow_mut();
                    if es.timers[slot].0 == Some(expected_gen) {{
                        es.timers[slot].1 = Some(timer);
                    }} else {{
                        timer.stop();
                    }}
                }}
            }}
        }}"""
        if total_timer_slots > 0
        else "        let _ = (ui, cmds);"
    )
    cancel_all_timers = (
        """        {
            let mut es = self.effects.borrow_mut();
            for (gen_id, handle) in &mut es.timers {
                if let Some(t) = handle.take() {
                    t.stop();
                }
                *gen_id = gen_id.and_then(|g| g.checked_add(1));
            }
        }"""
        if total_timer_slots > 0
        else ""
    )

    # React commit phase: evaluate deps, run ALL due cleanups in order, then run ALL due setups in order.
    eval_steps = []
    cleanup_steps = []
    setup_steps = []
    drop_cleanups = []
    for i in range(effects_count):
        call_cleanup = (
            f"st.effect_cleanup_{i}(&mut *env)" if effect_uses_env[i] else f"st.effect_cleanup_{i}()"
        )
        call_setup = (
            f"st.effect_setup_{i}(&mut *env)" if effect_uses_env[i] else f"st.effect_setup_{i}()"
        )
        env_borrow = "let mut env = self.env.borrow_mut();" if (uses_env and effect_uses_env[i]) else ""
        err_report = (
            "self.report_post_commit_error(err);"
            if uses_env
            else 'eprintln!("Web-to-Slint hosted effect failed: {}", err);'
        )
        dep_err_report = (
            'self.report_post_commit_error(super::env::PostCommitError { operation: "effect.deps", message: err });'
            if uses_env
            else 'eprintln!("Web-to-Slint hosted effect dependency failed: {}", err);'
        )
        eval_steps.append(f"""        let plan_{i} = {{
            let next_dep = {{
                let st = self.state.borrow();
                st.effect_deps_{i}()
            }};
            match next_dep {{
                Ok(next_dep) => {{
                    let es = self.effects.borrow();
                    match &es.dep_{i} {{
                        None => Some((next_dep, false)),
                        Some(prev) if !logic::effect_deps_{i}_eq(prev, &next_dep) => Some((next_dep, true)),
                        Some(_) => None,
                    }}
                }}
                Err(err) => {{
                    {dep_err_report}
                    None
                }}
            }}
        }};""")
        cleanup_steps.append(f"""        if let Some((_, true)) = &plan_{i} {{
            let cleanup_res = {{
                let st = self.state.borrow();
                {env_borrow}
                {call_cleanup}
            }};
            match cleanup_res {{
                Ok(cmds) => self.apply_effect_commands(ui, cmds),
                Err(err) => {{ {err_report} }}
            }}
        }}""")
        setup_steps.append(f"""        if let Some((next_dep, _)) = plan_{i} {{
            self.effects.borrow_mut().dep_{i} = Some(next_dep);
            let setup_res = {{
                let st = self.state.borrow();
                {env_borrow}
                {call_setup}
            }};
            match setup_res {{
                Ok(cmds) => self.apply_effect_commands(ui, cmds),
                Err(err) => {{ {err_report} }}
            }}
        }}""")
        drop_cleanups.append(f"""        if self.effects.borrow_mut().dep_{i}.take().is_some() {{
            let st = self.state.borrow();
            {env_borrow}
            let _ = {call_cleanup};
        }}""")

    effects_body = "\n".join([*eval_steps, *cleanup_steps, *setup_steps])
    drop_body = "\n".join(drop_cleanups)

    if uses_env:
        code = f"""pub(super) type PostCommitHook<E> = Box<dyn FnMut(&logic::State, &mut E) -> Result<(), super::env::PostCommitError>>;

pub(super) type PostCommitErrorHandler = Box<dyn FnMut(super::env::PostCommitError)>;

struct EffectState {{
{dep_fields}
{timers_field}
}}

impl EffectState {{
    fn new() -> Self {{
        Self {{
{dep_inits}
{timers_init}
        }}
    }}
}}

pub(super) struct Driver<E: super::env::Environment + 'static> {{
    state: RefCell<logic::State>,
    env: RefCell<E>,
    pending: RefCell<VecDeque<Transaction<E>>>,
    draining: Cell<bool>,
    effects: RefCell<EffectState>,
    post_commit: RefCell<Option<PostCommitHook<E>>>,
    on_post_commit_error: RefCell<Option<PostCommitErrorHandler>>,
}}

struct DrainGuard<'a> {{
    draining: &'a Cell<bool>,
}}

impl Drop for DrainGuard<'_> {{
    fn drop(&mut self) {{
        self.draining.set(false);
    }}
}}

impl<E: super::env::Environment + 'static> Drop for Driver<E> {{
    fn drop(&mut self) {{
{cancel_all_timers}
{drop_body}
    }}
}}

impl<E: super::env::Environment + 'static> Driver<E> {{
    pub(super) fn new(state: logic::State, env: E) -> Self {{
        Self {{
            state: RefCell::new(state),
            env: RefCell::new(env),
            pending: RefCell::new(VecDeque::new()),
            draining: Cell::new(false),
            effects: RefCell::new(EffectState::new()),
            post_commit: RefCell::new(None),
            on_post_commit_error: RefCell::new(None),
        }}
    }}

    #[allow(dead_code)]
    pub(super) fn set_post_commit(&self, hook: PostCommitHook<E>, on_error: PostCommitErrorHandler) {{
        *self.post_commit.borrow_mut() = Some(hook);
        *self.on_post_commit_error.borrow_mut() = Some(on_error);
    }}

    fn report_post_commit_error(&self, err: super::env::PostCommitError) {{
        let on_err = self.on_post_commit_error.borrow_mut().take();
        if let Some(mut on_err) = on_err {{
            on_err(err);
            let mut err_slot = self.on_post_commit_error.borrow_mut();
            if err_slot.is_none() {{
                *err_slot = Some(on_err);
            }}
        }} else {{
            eprintln!("Web-to-Slint post-commit {{}} failed: {{}}", err.operation, err.message);
        }}
    }}

    fn run(&self, transaction: Transaction<E>) -> logic::DispatchResult {{
        let mut state = self.state.borrow_mut();
        let mut env = self.env.borrow_mut();
        let mut draft = state.clone();
        let rng_checkpoint = env.checkpoint();
        let result = transaction(&mut draft, &mut *env);
        if result.is_ok() {{
            *state = draft;
        }} else {{
            env.restore(rng_checkpoint);
        }}
        result
    }}

    fn apply_effect_commands(self: &Rc<Self>, ui: &{ui_app}, cmds: Vec<logic::EffectCommand>) {{
{apply_cmds_body}
    }}

    fn run_effects(self: &Rc<Self>, ui: &{ui_app}) {{
{effects_body}
    }}

    fn run_post_commit(&self) {{
        let hook = self.post_commit.borrow_mut().take();
        if let Some(mut hook) = hook {{
            let outcome = {{
                let state = self.state.borrow();
                let mut env = self.env.borrow_mut();
                hook(&*state, &mut *env)
            }};
            let mut slot = self.post_commit.borrow_mut();
            if slot.is_none() {{
                *slot = Some(hook);
            }}
            drop(slot);
            if let Err(err) = outcome {{
                self.report_post_commit_error(err);
            }}
        }}
    }}

    pub(super) fn submit_with_ui(self: &Rc<Self>, ui: &{ui_app}, transaction: Transaction<E>) {{
        self.pending.borrow_mut().push_back(transaction);
        if self.draining.replace(true) {{
            return;
        }}
        let _guard = DrainGuard {{ draining: &self.draining }};
        loop {{
            let pending = self.pending.borrow_mut().pop_front();
            if let Some(transaction) = pending {{
                let result = self.run(transaction);
                if let Ok(Some(view)) = result {{
                    publish(ui, view);
                    self.run_effects(ui);
                    self.run_post_commit();
                }} else if let Err(message) = result {{
                    eprintln!("Web-to-Slint transaction rejected: {{}}", message);
                }}
            }} else {{
                break;
            }}
        }}
    }}
}}"""
    else:
        code = f"""struct EffectState {{
{dep_fields}
{timers_field}
}}

impl EffectState {{
    fn new() -> Self {{
        Self {{
{dep_inits}
{timers_init}
        }}
    }}
}}

pub(super) struct Driver {{
    state: RefCell<logic::State>,
    pending: RefCell<VecDeque<Transaction>>,
    draining: Cell<bool>,
    effects: RefCell<EffectState>,
}}

struct DrainGuard<'a> {{
    draining: &'a Cell<bool>,
}}

impl Drop for DrainGuard<'_> {{
    fn drop(&mut self) {{
        self.draining.set(false);
    }}
}}

impl Drop for Driver {{
    fn drop(&mut self) {{
{cancel_all_timers}
{drop_body}
    }}
}}

impl Driver {{
    pub(super) fn new(state: logic::State) -> Self {{
        Self {{
            state: RefCell::new(state),
            pending: RefCell::new(VecDeque::new()),
            draining: Cell::new(false),
            effects: RefCell::new(EffectState::new()),
        }}
    }}

    fn run(&self, transaction: Transaction) -> logic::DispatchResult {{
        let mut state = self.state.borrow_mut();
        let mut draft = state.clone();
        let result = transaction(&mut draft);
        if result.is_ok() {{
            *state = draft;
        }}
        result
    }}

    fn apply_effect_commands(self: &Rc<Self>, ui: &{ui_app}, cmds: Vec<logic::EffectCommand>) {{
{apply_cmds_body}
    }}

    fn run_effects(self: &Rc<Self>, ui: &{ui_app}) {{
{effects_body}
    }}

    pub(super) fn submit_with_ui(self: &Rc<Self>, ui: &{ui_app}, transaction: Transaction) {{
        self.pending.borrow_mut().push_back(transaction);
        if self.draining.replace(true) {{
            return;
        }}
        let _guard = DrainGuard {{ draining: &self.draining }};
        loop {{
            let pending = self.pending.borrow_mut().pop_front();
            if let Some(transaction) = pending {{
                let result = self.run(transaction);
                if let Ok(Some(view)) = result {{
                    publish(ui, view);
                    self.run_effects(ui);
                }} else if let Err(message) = result {{
                    eprintln!("Web-to-Slint transaction rejected: {{}}", message);
                }}
            }} else {{
                break;
            }}
        }}
    }}
}}"""
    return r.RawItem(code)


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
