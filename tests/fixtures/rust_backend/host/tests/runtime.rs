use i_slint_backend_testing::{ElementHandle, mock_elapsed_time};
use slint::{
    ComponentHandle, Model, PhysicalSize,
    platform::{PointerEventButton, WindowEvent},
};
use std::time::Duration;

mod existing_host {
    slint::include_modules!();
}

macro_rules! check_application {
    () => {{
        i_slint_backend_testing::init_no_event_loop();
        let host = existing_host::Host::new().unwrap();
        assert_eq!(host.get_label(), "Existing host");
        let app = ui::App::new().unwrap();
        assert!(!app.get_w2s_snapshot().ready);

        app.window().set_size(PhysicalSize::new(800, 660));
        app.show().unwrap();
        let element = |label: &str| {
            ElementHandle::find_by_accessible_label(&app, label)
                .next()
                .unwrap_or_else(|| panic!("no native element labelled {label:?}"))
        };
        let click = |label| {
            element(label).mock_single_click(PointerEventButton::Left);
            mock_elapsed_time(Duration::ZERO);
        };
        let mut oracle = include_str!("oracle.txt").lines();
        let mut check = |expected_count: usize| {
            let snapshot = app.get_w2s_snapshot();
            assert!(snapshot.ready);
            assert_eq!(snapshot.count as usize, expected_count);
            assert_eq!(snapshot.rows.row_count(), expected_count);
            assert_eq!(snapshot.empty, expected_count == 0);
            let mut revision = vec![snapshot.count.to_string(), snapshot.empty.to_string()];
            for row in snapshot.rows.iter() {
                element(row.text.as_str());
                revision.push(format!("{}:{}:{}", row.id, row.text, row.detail.group));
            }
            assert_eq!(
                revision.join("|"),
                oracle.next().expect("JavaScript reference revision")
            );
            let count_label = format!("Rows: {expected_count}");
            element(count_label.as_str());
            assert_eq!(
                ElementHandle::find_by_accessible_label(&app, "Nothing found")
                    .next()
                    .is_some(),
                expected_count == 0
            );
            snapshot.rows
        };

        // Native interaction before attachment cannot enter a Rust transaction.
        click("Group B");
        // Readiness is a view value, independent of attachment identity.
        let mut unattached = app.get_w2s_snapshot();
        unattached.ready = true;
        app.set_w2s_snapshot(unattached);
        generated::attach(&app).unwrap();
        assert!(generated::attach(&app).is_err());
        let attached = app.get_w2s_snapshot();
        let mut edited = attached.clone();
        edited.ready = false;
        app.set_w2s_snapshot(edited);
        assert!(generated::attach(&app).is_err());
        app.set_w2s_snapshot(attached);
        let initial_model = check(1);
        let mut row = initial_model.row_data(0).unwrap();
        row.text = "tampered".into();
        assert!(initial_model.push_row(row.clone()).is_err());
        initial_model.set_row_data(0, row);
        assert_eq!(initial_model.row_data(0).unwrap().text, "A");
        click("Toggle");
        assert!(check(1) == initial_model);
        click("Group B");
        let b_model = check(1);
        assert!(b_model != initial_model);
        click("Group B");
        assert!(check(1) == b_model);
        click("Group Z");
        check(0);
        click("Add");
        check(1);

        // A collection mutation and criterion write share one transaction.
        click("Add and switch");
        check(2);
        click("Rename");
        check(2);
        assert_eq!(initial_model.row_data(0).unwrap().text, "A");

        // Drive a typed text event through the native widget.
        ElementHandle::find_by_element_type_name(&app, "LineEdit")
            .next()
            .expect("the controlled filter input")
            .mock_single_click(PointerEventButton::Left);
        let keys: [slint::SharedString; 3] = [
            slint::platform::Key::End.into(),
            slint::platform::Key::Backspace.into(),
            "b".into(),
        ];
        for key in keys {
            app.window()
                .dispatch_event(WindowEvent::KeyPressed { text: key.clone() });
            app.window()
                .dispatch_event(WindowEvent::KeyReleased { text: key });
        }
        check(1);
        click("Group A");
        check(2);
        click("Remove first");
        check(1);
        assert_eq!(oracle.next(), None);

        let second = ui::App::new().unwrap();
        generated::attach(&second).unwrap();
        assert_eq!(
            second.get_w2s_snapshot().rows.row_data(0).unwrap().text,
            "A"
        );
        assert_eq!(
            app.get_w2s_snapshot().rows.row_data(0).unwrap().text,
            "Another"
        );
        let weak = app.as_weak();
        app.hide().unwrap();
        drop(app);
        assert!(weak.upgrade().is_none());
        assert_eq!(initial_model.row_data(0).unwrap().text, "A");
        assert_eq!(
            second.get_w2s_snapshot().rows.row_data(0).unwrap().text,
            "A"
        );
    }};
}

mod source {
    pub(super) mod ui {
        include!(concat!(env!("OUT_DIR"), "/source.rs"));
    }
    #[path = "../../source/rust/mod.rs"]
    mod generated;

    #[test]
    fn runs_generated_tsx() {
        check_application!();
    }

    use super::*;
}

mod bundle {
    mod ui {
        include!(concat!(env!("OUT_DIR"), "/bundle.rs"));
    }
    #[path = "../../bundle/rust/mod.rs"]
    mod generated;

    #[test]
    fn runs_generated_bundle() {
        check_application!();
    }

    use super::*;
}

mod dispatch {
    use super::source::ui;

    #[allow(dead_code)]
    mod generated {
        mod logic {
            include!(concat!(env!("CARGO_MANIFEST_DIR"), "/source/rust/logic.rs"));
        }

        mod bridge {
            include!(concat!(
                env!("CARGO_MANIFEST_DIR"),
                "/source/rust/bridge.rs"
            ));

            #[test]
            fn reentrant_submissions_are_fifo_and_failed_drafts_are_discarded() {
                use slint::Model;

                i_slint_backend_testing::init_no_event_loop();
                let app = ui::App::new().unwrap();
                let driver = Driver::new(logic::State::new().unwrap());
                let mut observed = Vec::new();
                let criterion = |value: &'static str| -> Transaction {
                    Box::new(move |state| state.dispatch_0(value.into()))
                };
                let nested_publish =
                    |_| panic!("nested submission published while the observer was active");

                driver.submit(criterion("b"), |view| {
                    publish(&app, view);
                    let snapshot = app.get_w2s_snapshot();
                    assert_eq!(snapshot.rows.row_count(), snapshot.count as usize);
                    assert_eq!(snapshot.empty, snapshot.count == 0);
                    observed.push((snapshot.count, snapshot.rows.row_data(0).map(|row| row.id)));
                    match observed.len() {
                        1 => {
                            driver.submit(criterion("z"), nested_publish);
                            driver.submit(
                                Box::new(|state| {
                                    state.dispatch_6()?;
                                    Err("test rejection after a draft mutation")
                                }),
                                nested_publish,
                            );
                            driver.submit(criterion("z"), nested_publish);
                            driver.submit(criterion("b"), nested_publish);
                        }
                        2 => driver.submit(criterion("a"), nested_publish),
                        _ => {}
                    }
                });
                assert_eq!(
                    observed,
                    [(1, Some(2)), (0, None), (1, Some(2)), (1, Some(1))]
                );
            }
        }
    }
}

macro_rules! check_collection_operations {
    () => {{
        i_slint_backend_testing::init_no_event_loop();
        let app = ui::App::new().unwrap();
        generated::attach(&app).unwrap();
        app.window().set_size(PhysicalSize::new(800, 700));
        app.show().unwrap();

        let element = |label: &str| {
            ElementHandle::find_by_accessible_label(&app, label)
                .next()
                .unwrap_or_else(|| panic!("no native element labelled {label:?}"))
        };
        let mut oracle = include_str!("ops_oracle.txt").lines();
        for action in [
            None,
            Some("Reverse"),
            Some("Needle 3"),
            Some("Badge filter"),
            Some("Append badge"),
            Some("Toggle rows"),
            Some("Toggle rows"),
            Some("Overflow"),
            Some("Append"),
            Some("Skip middle"),
        ] {
            let previous = app.get_w2s_snapshot();
            if let Some(button) = action {
                element(button).mock_single_click(PointerEventButton::Left);
                mock_elapsed_time(Duration::ZERO);
            }
            let view = app.get_w2s_snapshot();
            assert_eq!(view.count as usize, view.rows.row_count());
            assert_eq!(view.count_2 as usize, view.rows_2.row_count());
            assert_eq!(view.count_3 as usize, view.rows_3.row_count());
            assert_eq!(view.count_4 as usize, view.rows_4.row_count());
            assert_eq!(view.count_5 as usize, view.rows_5.row_count());
            assert_eq!(view.count_6 as usize, view.rows_6.row_count());
            assert_eq!(view.empty, view.count == 0);
            assert_eq!(view.empty_2, view.count_2 == 0);
            assert_eq!(view.empty_3, view.count_3 == 0);
            assert_eq!(view.empty_4, view.count_4 == 0);
            assert_eq!(view.empty_5, view.count_5 == 0);
            assert_eq!(view.empty_6, view.count_6 == 0);
            let changed = [
                previous.rows != view.rows, previous.rows_2 != view.rows_2,
                previous.rows_3 != view.rows_3, previous.rows_4 != view.rows_4,
                previous.rows_5 != view.rows_5, previous.rows_6 != view.rows_6,
            ];
            let expected = match action {
                Some("Reverse") => [true, false, false, false, false, false],
                Some("Toggle rows" | "Skip middle") => [true, false, false, false, true, false],
                Some("Badge filter" | "Append badge") => [false, false, false, false, false, true],
                Some("Append") => [true, true, true, false, true, false],
                _ => [false; 6],
            };
            assert_eq!(changed, expected, "model invalidation after {action:?}");

            let found = if view.scan_1.0 == 2 {
                view.scan_1.1.id
            } else {
                assert_eq!(view.scan_1.0, 0);
                -1
            };
            let first = if view.scan_6.0 == 2 {
                view.scan_6.1.id
            } else {
                -1
            };
            element(&format!("Match {found}"));
            element(&format!("Index {}", view.scan_2));
            element(if view.scan_3 { "Some yes" } else { "Some no" });
            element(if view.scan_4 { "Every yes" } else { "Every no" });
            element(&format!("Sum {}", view.scan_5.sum));
            element(&format!("First {first}"));
            assert_eq!(
                ElementHandle::find_by_accessible_label(&app, "No rows")
                    .next()
                    .is_some(),
                view.empty,
            );
            let sorted = view
                .rows
                .iter()
                .map(|row| {
                    element(&format!("Row {}", row.id));
                    format!("{}:{}", row.id, row.index)
                })
                .collect::<Vec<_>>()
                .join(",");
            let copied = view
                .rows_2
                .iter()
                .map(|row| row.id.to_string())
                .collect::<Vec<_>>()
                .join(",");
            let labels = view
                .rows_3
                .iter()
                .map(|label| label.to_string())
                .collect::<Vec<_>>()
                .join(",");
            let numbers = view
                .rows_4
                .iter()
                .map(|n| n.to_string())
                .collect::<Vec<_>>()
                .join(",");
            let selected = view.rows_5.iter().map(|row| row.id.to_string()).collect::<Vec<_>>().join(",");
            let badges = view.rows_6.iter().map(|row| row.label.to_string()).collect::<Vec<_>>().join(",");
            assert_eq!(
                format!(
                    "{sorted}|{copied}|{labels}|{numbers}|{found}|{}|{}|{}|{}|{}|{first}|{selected}|{badges}",
                    view.scan_2, view.scan_3, view.scan_4, view.scan_5.sum, view.scan_5.count
                ),
                oracle.next().expect("JavaScript reference revision"),
            );
        }
        assert_eq!(oracle.next(), None);
    }};
}

mod ops_source {
    mod ui {
        include!(concat!(env!("OUT_DIR"), "/ops_source.rs"));
    }
    #[path = "../../ops_source/rust/mod.rs"]
    mod generated;

    #[test]
    fn sorts_and_scans_generated_tsx() {
        check_collection_operations!();
    }

    use super::*;
}

mod ops_bundle {
    mod ui {
        include!(concat!(env!("OUT_DIR"), "/ops_bundle.rs"));
    }
    #[path = "../../ops_bundle/rust/mod.rs"]
    mod generated;

    #[test]
    fn sorts_and_scans_generated_bundle() {
        check_collection_operations!();
    }

    use super::*;
}

macro_rules! check_reducer_application {
    () => {{
        i_slint_backend_testing::init_no_event_loop();
        let app = ui::App::new().unwrap();
        assert!(!app.get_w2s_snapshot().ready);
        generated::attach(&app).unwrap();
        assert!(generated::attach(&app).is_err());
        app.window().set_size(PhysicalSize::new(900, 900));
        app.show().unwrap();

        let element = |label: &str| {
            ElementHandle::find_by_accessible_label(&app, label)
                .next()
                .unwrap_or_else(|| panic!("no native element labelled {label:?}"))
        };
        let mut oracle = include_str!("reducer_oracle.txt").lines();
        for action in [
            None,
            Some("Inc twice"),
            Some("Double snap"),
            Some("Add null note"),
            Some("Child add"),
            Some("Child blank"),
            Some("Add sub"),
            Some("Toggle sub"),
            Some("Delete sub"),
            Some("Toggle filter"),
            Some("Set note"),
            Some("Clear note"),
            Some("Unknown"),
            Some("Overflow"),
            Some("Toggle 1"),
            Some("Toggle filter"),
            Some("Remove 2"),
            Some("Child step +3"),
            Some("Child step reset"),
            Some("Reset"),
        ] {
            let previous = app.get_w2s_snapshot();
            if let Some(button) = action {
                element(button).mock_single_click(PointerEventButton::Left);
                mock_elapsed_time(Duration::ZERO);
            }
            let view = app.get_w2s_snapshot();
            assert!(view.ready);
            assert_eq!(view.count as usize, view.rows.row_count());
            assert_eq!(view.empty, view.count == 0);
            let rows_changed = previous.rows != view.rows;
            let expect_rows_changed = matches!(
                action,
                Some(
                    "Add null note"
                        | "Child add"
                        | "Add sub"
                        | "Toggle sub"
                        | "Delete sub"
                        | "Toggle filter"
                        | "Toggle 1"
                        | "Remove 2"
                        | "Reset"
                )
            );
            assert_eq!(
                rows_changed, expect_rows_changed,
                "model invalidation mismatch after {action:?}"
            );

            let ws = &view.value_0;
            let step = &view.value_1;
            let note = if ws.note.0 == 2 {
                ws.note.1.to_string()
            } else {
                assert_eq!(ws.note.0, 1);
                "NULL".to_string()
            };
            let last = match ws.last_note.0 {
                0 => "UNDEF".to_string(),
                1 => "NULL".to_string(),
                2 => ws.last_note.1.to_string(),
                other => panic!("unexpected nullable tag {other}"),
            };
            let visible = view
                .rows
                .iter()
                .map(|row| format!("{}:{}:{}:{}", row.id, row.title, row.done, row.sub_count))
                .collect::<Vec<_>>()
                .join(",");
            let actual = format!(
                "{}|{}|{}|{}|{}|{}|{visible}",
                ws.count, step.step, view.scan_1, view.derived_1, note, last
            );
            assert_eq!(
                actual,
                oracle.next().expect("JavaScript reducer reference revision"),
                "state mismatch after {action:?}"
            );

            // Verify visible native UI text bindings reflect the committed snapshot.
            element(&format!("Count {}", ws.count));
            element(&format!("Step {}", step.step));
            element(&format!("Done {}", view.scan_1));
            element(&format!("Summary {}", view.derived_1));
        }
        assert_eq!(oracle.next(), None);

        // UI-local Slint state toggles independently without invalidating Rust models.
        let before_panel = app.get_w2s_snapshot();
        assert!(ElementHandle::find_by_accessible_label(&app, "Panel open").next().is_none());
        element("Toggle panel").mock_single_click(PointerEventButton::Left);
        mock_elapsed_time(Duration::ZERO);
        element("Panel open");
        assert!(before_panel.rows == app.get_w2s_snapshot().rows);

        // Independent application instances do not share reducer state.
        let second = ui::App::new().unwrap();
        generated::attach(&second).unwrap();
        assert_eq!(second.get_w2s_snapshot().value_0.count, 10);
        assert_eq!(app.get_w2s_snapshot().value_0.count, 5);
        element("Inc twice").mock_single_click(PointerEventButton::Left);
        mock_elapsed_time(Duration::ZERO);
        assert_eq!(app.get_w2s_snapshot().value_0.count, 7);
        assert_eq!(second.get_w2s_snapshot().value_0.count, 10);

        let weak = app.as_weak();
        app.hide().unwrap();
        drop(app);
        assert!(weak.upgrade().is_none());
        assert_eq!(second.get_w2s_snapshot().value_0.count, 10);
    }};
}

mod reducer_source {
    mod ui {
        include!(concat!(env!("OUT_DIR"), "/reducer_source.rs"));
    }
    #[path = "../../reducer_source/rust/mod.rs"]
    mod generated;

    #[test]
    fn runs_reducer_tsx() {
        check_reducer_application!();
    }

    use super::*;
}

mod reducer_bundle {
    mod ui {
        include!(concat!(env!("OUT_DIR"), "/reducer_bundle.rs"));
    }
    #[path = "../../reducer_bundle/rust/mod.rs"]
    mod generated;

    #[test]
    fn runs_reducer_bundle() {
        check_reducer_application!();
    }

    use super::*;
}

macro_rules! check_semantics_application {
    () => {{
        i_slint_backend_testing::init_no_event_loop();
        let app = ui::App::new().unwrap();
        generated::attach(&app).unwrap();
        app.window().set_size(PhysicalSize::new(900, 900));
        app.show().unwrap();

        let element = |label: &str| {
            ElementHandle::find_by_accessible_label(&app, label)
                .next()
                .unwrap_or_else(|| panic!("no native element labelled {label:?}"))
        };
        let mut oracle = include_str!("sem_oracle.txt").lines();
        for action in [
            None,
            Some("Rem -7 3"),
            Some("Rem 7 -3"),
            Some("Rem min -1"),
            Some("Rem zero"),
            Some("Abs -5"),
            Some("Abs min"),
            Some("Text greek"),
            Some("Text turkish"),
            Some("Text trim ws"),
            Some("Text trim keep"),
            Some("Text dollar"),
            Some("Text match"),
            Some("Text bad empty"),
            Some("Meta tag"),
            Some("Meta toggle"),
            Some("Note null"),
            Some("Note hi"),
            Some("Note undef"),
            Some("Use alt"),
            Some("Set branch"),
            Some("Unrelated"),
        ] {
            if let Some(button) = action {
                element(button).mock_single_click(PointerEventButton::Left);
                mock_elapsed_time(Duration::ZERO);
            }
            let view = app.get_w2s_snapshot();
            let ws = &view.value_0;
            let actual = format!(
                "{}::{}::{}::{}::{}::{}",
                ws.num, ws.unrelated, view.derived_2, view.derived_3, view.derived_4, view.derived_1
            );
            assert_eq!(
                actual,
                oracle.next().expect("JS semantics reference revision"),
                "semantics mismatch after {action:?}"
            );
        }
        assert_eq!(oracle.next(), None);
    }};
}

mod sem_source {
    mod ui {
        include!(concat!(env!("OUT_DIR"), "/sem_source.rs"));
    }
    #[path = "../../sem_source/rust/mod.rs"]
    mod generated;

    #[test]
    fn runs_semantics_tsx() {
        check_semantics_application!();
    }

    use super::*;
}

mod sem_bundle {
    mod ui {
        include!(concat!(env!("OUT_DIR"), "/sem_bundle.rs"));
    }
    #[path = "../../sem_bundle/rust/mod.rs"]
    mod generated;

    #[test]
    fn runs_semantics_bundle() {
        check_semantics_application!();
    }

    use super::*;
}

mod cap_env {
    use super::*;

    mod ui {
        include!(concat!(env!("OUT_DIR"), "/cap_env.rs"));
    }

    #[path = "../../cap_env/rust/mod.rs"]
    mod generated;

    fn click(app: &ui::App, label: &str) {
        ElementHandle::find_by_accessible_label(app, label)
            .next()
            .unwrap_or_else(|| panic!("no native element labelled {label:?}"))
            .mock_single_click(PointerEventButton::Left);
        mock_elapsed_time(Duration::ZERO);
    }

    #[test]
    fn injectable_env_is_deterministic_rolls_back_rng_and_isolates_instances() {
        use generated::env::{AppEnvironment, FixedClock, MemoryStorage, Random, SeededRandom};

        i_slint_backend_testing::init_no_event_loop();

        // Default attach() API still works with DefaultEnvironment.
        let default_app = ui::App::new().unwrap();
        generated::attach(&default_app).unwrap();
        assert!(default_app.get_w2s_snapshot().ready);
        assert!(generated::attach(&default_app).is_err());

        // Compute expected RNG sequence for seed 42.
        let mut expected_rng = SeededRandom::new(42);
        let tok1 = expected_rng.next_u64();
        let roll1 = (expected_rng.next_u64() % 100) as i32;
        let tok2 = expected_rng.next_u64();
        let roll2 = (expected_rng.next_u64() % 100) as i32;

        // First instance with injected deterministic providers.
        let app_a = ui::App::new().unwrap();
        let env_a = AppEnvironment::new(
            FixedClock::new(1_700_000_000_000),
            SeededRandom::new(42),
            MemoryStorage::with_entries([("seed".to_string(), "alpha".to_string())]),
        );
        generated::attach_with_env(&app_a, env_a).unwrap();
        app_a.window().set_size(PhysicalSize::new(600, 400));
        app_a.show().unwrap();

        let snap0 = app_a.get_w2s_snapshot();
        assert_eq!(snap0.value_0.count, 0);
        assert_eq!(snap0.value_0.last_stamp, "alpha@1700000000000");
        assert!(ElementHandle::find_by_accessible_label(&app_a, "count=0").next().is_some());

        // Second independent instance with distinct clock, seed, and storage.
        let app_b = ui::App::new().unwrap();
        let env_b = AppEnvironment::new(
            FixedClock::new(1_800_000_000_000),
            SeededRandom::new(999),
            MemoryStorage::with_entries([("seed".to_string(), "beta".to_string())]),
        );
        generated::attach_with_env(&app_b, env_b).unwrap();
        let snap_b = app_b.get_w2s_snapshot();
        assert_eq!(snap_b.value_0.last_stamp, "beta@1800000000000");

        // Deterministic Record event uses CLOCK + RANDOM via transitive helper chain.
        click(&app_a, "Record");
        let snap1 = app_a.get_w2s_snapshot();
        assert_eq!(snap1.value_0.count, 1);
        assert_eq!(snap1.value_0.last_stamp, format!("ev:1700000000000:{tok1}"));
        assert_eq!(snap1.value_0.roll, roll1);
        assert!(ElementHandle::find_by_accessible_label(&app_a, "count=1").next().is_some());
        assert_eq!(app_b.get_w2s_snapshot().value_0.count, 0);

        // Failed transaction after consuming RNG rolls back BOTH state and RNG checkpoint.
        click(&app_a, "Fail after random");
        let snap_fail = app_a.get_w2s_snapshot();
        assert_eq!(snap_fail.value_0.count, 1);
        assert_eq!(snap_fail.value_0.last_stamp, snap1.value_0.last_stamp);
        assert_eq!(snap_fail.value_0.roll, roll1);

        // Pure event increments without consuming RNG or reading Clock.
        click(&app_a, "Pure inc");
        let snap_pure = app_a.get_w2s_snapshot();
        assert_eq!(snap_pure.value_0.count, 2);
        assert_eq!(snap_pure.value_0.last_stamp, snap1.value_0.last_stamp);
        assert_eq!(snap_pure.value_0.roll, roll1);

        // Next Record observes exact pre-failure RNG tokens (tok2, roll2).
        click(&app_a, "Record");
        let snap2 = app_a.get_w2s_snapshot();
        assert_eq!(snap2.value_0.count, 3);
        assert_eq!(snap2.value_0.last_stamp, format!("ev:1700000000000:{tok2}"));
        assert_eq!(snap2.value_0.roll, roll2);
    }

    #[test]
    fn default_production_instances_are_independent_with_distinct_prng_seeds() {
        use generated::env::{Random, SeededRandom};

        i_slint_backend_testing::init_no_event_loop();

        // Consecutive system-seeded generators must produce distinct initial outputs.
        let mut r1 = SeededRandom::from_system();
        let mut r2 = SeededRandom::from_system();
        assert_ne!(r1.next_u64(), r2.next_u64());

        let app1 = ui::App::new().unwrap();
        let app2 = ui::App::new().unwrap();
        generated::attach(&app1).unwrap();
        generated::attach(&app2).unwrap();
        app1.window().set_size(PhysicalSize::new(600, 400));
        app2.window().set_size(PhysicalSize::new(600, 400));
        app1.show().unwrap();
        app2.show().unwrap();

        click(&app1, "Record");
        let s1 = app1.get_w2s_snapshot();
        assert_eq!(s1.value_0.count, 1);
        assert_eq!(app2.get_w2s_snapshot().value_0.count, 0);

        click(&app2, "Record");
        let s2 = app2.get_w2s_snapshot();
        assert_eq!(s2.value_0.count, 1);
        assert_ne!(s1.value_0.last_stamp.split(':').nth(2), s2.value_0.last_stamp.split(':').nth(2));
    }

    #[test]
    fn failed_init_leaves_app_unattached_and_retryable() {
        use generated::env::{AppEnvironment, FixedClock, MemoryStorage, SeededRandom, Storage};

        struct FailingReadStorage;
        impl Storage for FailingReadStorage {
            fn get_item(&self, _key: &str) -> Result<Option<String>, &'static str> {
                Err("storage unavailable")
            }
            fn set_item(&mut self, _key: &str, _value: &str) -> Result<(), &'static str> {
                Ok(())
            }
            fn remove_item(&mut self, _key: &str) -> Result<(), &'static str> {
                Ok(())
            }
            fn clear(&mut self) -> Result<(), &'static str> {
                Ok(())
            }
        }

        i_slint_backend_testing::init_no_event_loop();
        let app = ui::App::new().unwrap();
        app.window().set_size(PhysicalSize::new(600, 400));
        app.show().unwrap();

        let bad_env = AppEnvironment::new(FixedClock::new(1000), SeededRandom::new(1), FailingReadStorage);
        assert_eq!(generated::attach_with_env(&app, bad_env), Err("storage unavailable"));
        assert!(!app.get_w2s_snapshot().ready);
        // No event callbacks were registered by the failed attach.
        click(&app, "Pure inc");
        assert!(!app.get_w2s_snapshot().ready);
        assert_eq!(app.get_w2s_snapshot().value_0.count, 0);

        // Retrying with a healthy environment succeeds cleanly.
        let good_env = AppEnvironment::new(
            FixedClock::new(2000),
            SeededRandom::new(5),
            MemoryStorage::with_entries([("seed".to_string(), "recovered".to_string())]),
        );
        generated::attach_with_env(&app, good_env).unwrap();
        assert!(app.get_w2s_snapshot().ready);
        assert_eq!(app.get_w2s_snapshot().value_0.last_stamp, "recovered@2000");
        assert_eq!(
            generated::attach_with_env(
                &app,
                AppEnvironment::new(FixedClock::new(3000), SeededRandom::new(6), MemoryStorage::new()),
            ),
            Err("generated application is already attached"),
        );
    }

    #[allow(dead_code)]
    mod driver_check {
        use std::{cell::RefCell, rc::Rc};

        mod env {
            include!(concat!(env!("CARGO_MANIFEST_DIR"), "/cap_env/rust/env.rs"));
        }
        mod logic {
            include!(concat!(env!("CARGO_MANIFEST_DIR"), "/cap_env/rust/logic.rs"));
        }
        mod bridge {
            include!(concat!(env!("CARGO_MANIFEST_DIR"), "/cap_env/rust/bridge.rs"));

            #[test]
            fn post_commit_failure_does_not_roll_back_committed_state() {
                use super::env::{AppEnvironment, FixedClock, MemoryStorage, PostCommitError, SeededRandom};
                use super::{RefCell, Rc};

                let mut init_env = AppEnvironment::new(
                    FixedClock::new(1000),
                    SeededRandom::new(7),
                    MemoryStorage::new(),
                );
                let initial = super::logic::State::new(&mut init_env).unwrap();
                let driver = Driver::new(initial, init_env);
                let errors = Rc::new(RefCell::new(Vec::<PostCommitError>::new()));
                let errors_sink = Rc::clone(&errors);
                driver.set_post_commit(
                    Box::new(|_state, _env| {
                        Err(PostCommitError {
                            operation: "storage.set",
                            message: "disk full",
                        })
                    }),
                    Box::new(move |err| errors_sink.borrow_mut().push(err)),
                );

                let mut published = Vec::new();
                driver.submit(
                    Box::new(|state, _env| state.dispatch_2()),
                    |view| published.push(view.value_0.field_0),
                );
                assert_eq!(published, vec![1]);
                assert_eq!(
                    *errors.borrow(),
                    vec![PostCommitError {
                        operation: "storage.set",
                        message: "disk full",
                    }]
                );
            }

            #[test]
            fn post_commit_runs_after_publish_skips_noops_and_handles_reentrancy_fifo() {
                use super::env::{AppEnvironment, FixedClock, MemoryStorage, PostCommitError, SeededRandom};
                use super::{RefCell, Rc};

                let mut init_env = AppEnvironment::new(
                    FixedClock::new(1000),
                    SeededRandom::new(11),
                    MemoryStorage::new(),
                );
                let initial = super::logic::State::new(&mut init_env).unwrap();
                let driver = Rc::new(Driver::new(initial, init_env));
                let log = Rc::new(RefCell::new(Vec::<String>::new()));

                // 1) No-op transaction (Ok(None)) must NOT invoke post_commit.
                let hook_log = Rc::clone(&log);
                let err_log = Rc::clone(&log);
                driver.set_post_commit(
                    Box::new(move |state, _env| {
                        let count = state.clone().view().unwrap().value_0.field_0;
                        hook_log.borrow_mut().push(format!("post:{count}"));
                        Ok(())
                    }),
                    Box::new(move |err| {
                        err_log.borrow_mut().push(format!("err:{}", err.message));
                    }),
                );
                let pub_log = Rc::clone(&log);
                driver.submit(
                    Box::new(|_state, _env| Ok(None)),
                    |view| pub_log.borrow_mut().push(format!("pub:{}", view.value_0.field_0)),
                );
                assert!(log.borrow().is_empty(), "no-op must not publish or run post_commit");

                // 2) Re-entrant submit from publish, post_commit, and on_post_commit_error
                //    runs in strict FIFO order without RefCell borrow panics, and
                //    set_post_commit inside on_post_commit_error replaces the hook cleanly.
                let latest_snapshot = Rc::new(RefCell::new(0i32));
                let hook_driver = Rc::clone(&driver);
                let hook_log = Rc::clone(&log);
                let hook_snap = Rc::clone(&latest_snapshot);
                let hook_ran = Rc::new(RefCell::new(false));
                let hook_ran_c = Rc::clone(&hook_ran);

                let err_driver = Rc::clone(&driver);
                let err_log = Rc::clone(&log);

                driver.set_post_commit(
                    Box::new(move |state, _env| {
                        let count = state.clone().view().unwrap().value_0.field_0;
                        // Publish must already have updated the observable snapshot.
                        assert_eq!(*hook_snap.borrow(), count);
                        hook_log.borrow_mut().push(format!("post:{count}"));
                        if !*hook_ran_c.borrow() {
                            *hook_ran_c.borrow_mut() = true;
                            hook_driver.submit(
                                Box::new(|s, _e| s.dispatch_2()),
                                |_v| {},
                            );
                            return Err(PostCommitError {
                                operation: "storage.set",
                                message: "quota",
                            });
                        }
                        Ok(())
                    }),
                    Box::new(move |err| {
                        err_log.borrow_mut().push(format!("err:{}", err.message));
                        let replacement_log = Rc::clone(&err_log);
                        err_driver.set_post_commit(
                            Box::new(move |state, _env| {
                                let count = state.clone().view().unwrap().value_0.field_0;
                                replacement_log
                                    .borrow_mut()
                                    .push(format!("post2:{count}"));
                                Ok(())
                            }),
                            Box::new(|_| {}),
                        );
                        err_driver.submit(
                            Box::new(|s, _e| s.dispatch_2()),
                            |_v| {},
                        );
                    }),
                );

                let pub_driver = Rc::clone(&driver);
                let pub_log = Rc::clone(&log);
                let pub_snap = Rc::clone(&latest_snapshot);
                let pub_enqueued = Rc::new(RefCell::new(false));
                driver.submit(
                    Box::new(|state, _env| state.dispatch_2()),
                    |view| {
                        let count = view.value_0.field_0;
                        *pub_snap.borrow_mut() = count;
                        pub_log.borrow_mut().push(format!("pub:{count}"));
                        if !*pub_enqueued.borrow() {
                            *pub_enqueued.borrow_mut() = true;
                            pub_driver.submit(
                                Box::new(|s, _e| s.dispatch_2()),
                                |_v| {},
                            );
                        }
                    },
                );

                // Tx 1 (count=1): pub:1 -> (enqueues Tx 2) -> post:1 -> (enqueues Tx 3, returns Err)
                //                 -> err:quota -> (installs post2, enqueues Tx 4)
                // Tx 2 (count=2): pub:2 -> post2:2
                // Tx 3 (count=3): pub:3 -> post2:3
                // Tx 4 (count=4): pub:4 -> post2:4
                assert_eq!(
                    *log.borrow(),
                    vec![
                        "pub:1",
                        "post:1",
                        "err:quota",
                        "pub:2",
                        "post2:2",
                        "pub:3",
                        "post2:3",
                        "pub:4",
                        "post2:4",
                    ]
                );
            }
        }
    }
}
