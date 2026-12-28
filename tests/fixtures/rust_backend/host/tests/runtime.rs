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

mod num_backend {
    use super::*;

    mod ui {
        include!(concat!(env!("OUT_DIR"), "/num_backend.rs"));
    }

    #[path = "../../num_backend/rust/mod.rs"]
    mod generated;

    fn click(app: &ui::App, label: &str) {
        ElementHandle::find_by_accessible_label(app, label)
            .next()
            .unwrap_or_else(|| panic!("no native element labelled {label:?}"))
            .mock_single_click(PointerEventButton::Left);
        mock_elapsed_time(Duration::ZERO);
    }

    #[test]
    fn numeric_backend_runtime_semantics_rollbacks_and_bridge() {
        i_slint_backend_testing::init_no_event_loop();
        let app = ui::App::new().unwrap();
        generated::attach(&app).unwrap();
        app.window().set_size(PhysicalSize::new(800, 600));
        app.show().unwrap();

        let s0 = app.get_w2s_snapshot();
        assert!(s0.ready);
        assert_eq!(s0.value_0.tag, "init");
        assert_eq!(s0.derived_1, "1700000000000");
        assert_eq!(s0.derived_2, 1_700_000_000_000.0_f64 as f32);

        // Backward numeric promotion: (2_000_000_000 + 2_000_000_000) / 2 == 2_000_000_000.0 (no i32 overflow).
        click(&app, "Avg big");
        let s1 = app.get_w2s_snapshot();
        assert_eq!(s1.value_0.tag, "2000000000");
        assert_eq!(s1.value_0.score, 2_000_000_000.0_f32);

        // Pure i32 overflow still rejects and rolls back the entire draft.
        click(&app, "I32 overflow");
        let s_err = app.get_w2s_snapshot();
        assert_eq!(s_err.value_0.tag, "2000000000");
        assert_eq!(s_err.value_0.count, 0);

        // Precision: 0.1 + 0.2 formatted in Rust f64 matches JS, while Slint receives f32 projection.
        click(&app, "Sum 0.1+0.2");
        let s_sum = app.get_w2s_snapshot();
        assert_eq!(s_sum.value_0.tag, "0.30000000000000004");
        assert_eq!(s_sum.value_0.score, (0.1_f64 + 0.2_f64) as f32);

        // 0.0 / 0.0 => NaN formatted as "NaN".
        click(&app, "Set NaN");
        let s_nan = app.get_w2s_snapshot();
        assert_eq!(s_nan.value_0.tag, "NaN");
        assert!(s_nan.value_0.score.is_nan());

        // 1.0 / -0.0 => -Infinity formatted as "-Infinity".
        click(&app, "Neg zero div");
        let s_ninf = app.get_w2s_snapshot();
        assert_eq!(s_ninf.value_0.tag, "-Infinity");
        assert_eq!(s_ninf.value_0.score, f32::NEG_INFINITY);

        // Rounding, remainder, pow, min(NaN), max(+0,-0), sign(-0), bool.from_float(NaN), isSafeInteger.
        click(&app, "Math edge");
        let s_math = app.get_w2s_snapshot();
        assert_eq!(s_math.value_0.tag, "-1|0|-1.5|NaN|1|NaN|0|0|false|true");
        assert_eq!(s_math.value_0.score, 0.0_f32);

        // Internal int64 timestamp updates cleanly and projects exact string into Slint.
        click(&app, "Add day");
        assert_eq!(app.get_w2s_snapshot().derived_1, "1700086400000");

        // int64.to_float rejects values above MAX_SAFE_INTEGER and rolls back cleanly.
        click(&app, "Ts unsafe");
        assert_eq!(app.get_w2s_snapshot().derived_1, "1700086400000");

        // int64.to_int rejects timestamp exceeding i32 range and rolls back cleanly.
        click(&app, "Ts to i32");
        assert_eq!(app.get_w2s_snapshot().value_0.count, 0);

        // Independent Slint UI float state crosses ingress via lossless f64::from.
        click(&app, "Add ui step");
        assert_eq!(app.get_w2s_snapshot().value_0.tag, "0.5");
        assert_eq!(app.get_w2s_snapshot().value_0.score, 0.5_f32);

        // Local float binding and function boundary backward promotion (no i32 overflow).
        click(&app, "Fn promote");
        assert_eq!(app.get_w2s_snapshot().value_0.tag, "4000000000");
        assert_eq!(app.get_w2s_snapshot().value_0.score, 8_000_000_000.0_f32);
        // Strictly Rust-internal Audit struct timestamp is projected cleanly as string.
        assert_eq!(app.get_w2s_snapshot().derived_3, "1700000000000");
    }

    #[allow(dead_code)]
    mod logic_check {
        include!(concat!(env!("CARGO_MANIFEST_DIR"), "/num_backend/rust/logic.rs"));

        #[test]
        fn float_to_string_matches_node_v22_oracle() {
            let values: Vec<(&str, f64)> = vec![
                ("0", 0.0),
                ("-0", -0.0),
                ("NaN", f64::NAN),
                ("Infinity", f64::INFINITY),
                ("-Infinity", f64::NEG_INFINITY),
                ("1", 1.0),
                ("-1", -1.0),
                ("0.1", 0.1),
                ("0.2", 0.2),
                ("0.1+0.2", 0.1 + 0.2),
                ("0.5", 0.5),
                ("-0.5", -0.5),
                ("1.5", 1.5),
                ("-1.5", -1.5),
                ("1e-5", 1e-5),
                ("1e-6", 1e-6),
                ("below-1e-6", 9.999999999999997e-7),
                ("1e-7", 1e-7),
                ("1.23e-7", 1.23e-7),
                ("5e-324", 5e-324),
                ("1e20", 1e20),
                ("below-1e21", 9.999999999999999e20),
                ("1e21", 1e21),
                ("1.5e21", 1.5e21),
                ("max_safe", 9_007_199_254_740_991.0),
                ("min_safe", -9_007_199_254_740_991.0),
                ("max_val", f64::MAX),
                ("ts", 1_700_000_000_000.0),
            ];
            let mut oracle = include_str!("num_float_oracle.txt").lines();
            for (label, v) in values {
                let line = oracle.next().expect("oracle line");
                let (olabel, expected) = line.split_once('\t').expect("tab separated oracle");
                assert_eq!(label, olabel);
                assert_eq!(js_float_to_string(v), expected, "mismatch for {label}");
            }
            assert_eq!(oracle.next(), None);
        }

        #[test]
        fn same_value_and_cache_eq_distinguish_nan_and_neg_zero() {
            assert!(js_same_value_f64(f64::NAN, f64::NAN));
            assert!(!js_same_value_f64(0.0, -0.0));
            assert!(js_same_value_f64(-0.0, -0.0));
            assert!(js_math_round(-0.5).is_sign_negative() && js_math_round(-0.5) == 0.0);
            assert!(js_math_min(0.0, -0.0).is_sign_negative());
            assert!(js_math_max(0.0, -0.0).is_sign_positive());
            assert!(js_math_sign(-0.0).is_sign_negative() && js_math_sign(-0.0) == 0.0);

            // NaN -> NaN is a no-op (Ok(None)); +0.0 -> -0.0 IS detected (Ok(Some(_))).
            let mut state = State::new().unwrap();
            let first_nan = state.dispatch_2().unwrap();
            assert!(first_nan.is_some());
            let second_nan = state.dispatch_2().unwrap();
            assert!(second_nan.is_none(), "NaN -> NaN must not perpetually dirty state");

            let mut zstate = State::new().unwrap();
            assert!(zstate.dispatch_4().unwrap().is_some(), "+0.0 -> -0.0 must be detected");
            assert!(zstate.dispatch_4().unwrap().is_none(), "-0.0 -> -0.0 must be a no-op");
            assert!(zstate.dispatch_11().unwrap().is_some(), "-0.0 -> +0.0 must be detected");

            // Nested W2sCacheEq across inner struct (Record4), Option<f64>, Nullable<f64>, and Vec<f64>.
            let mk = |v: f64| Record3 {
                field_0: Record4 { field_0: v },
                field_1: Some(v),
                field_2: Nullable::Value(v),
                field_3: vec![v],
            };
            assert!(mk(f64::NAN).w2s_cache_eq(&mk(f64::NAN)));
            assert!(mk(f64::INFINITY).w2s_cache_eq(&mk(f64::INFINITY)));
            assert!(!mk(f64::INFINITY).w2s_cache_eq(&mk(f64::NEG_INFINITY)));
            assert!(!mk(0.0).w2s_cache_eq(&mk(-0.0)));
            assert!(mk(-0.0).w2s_cache_eq(&mk(-0.0)));
            assert!(!mk(0.0).w2s_cache_eq(&Record3 {
                field_0: Record4 { field_0: 0.0 },
                field_1: Some(0.0),
                field_2: Nullable::Value(0.0),
                field_3: vec![-0.0],
            }));
            assert!(!mk(0.0).w2s_cache_eq(&Record3 {
                field_0: Record4 { field_0: 0.0 },
                field_1: Some(-0.0),
                field_2: Nullable::Value(0.0),
                field_3: vec![0.0],
            }));
            assert!(!mk(0.0).w2s_cache_eq(&Record3 {
                field_0: Record4 { field_0: 0.0 },
                field_1: Some(0.0),
                field_2: Nullable::Value(-0.0),
                field_3: vec![0.0],
            }));
        }

        #[test]
        fn numeric_helpers_match_10k_node_v22_binary64_oracle() {
            let canonical = |x: f64| -> u64 {
                if x.is_nan() { 0x7ff8_0000_0000_0000 } else { x.to_bits() }
            };
            let rows: Vec<(u64, &str, u64, u64, u64, u64, u64, u64)> = include_str!("num_10k_oracle.txt")
                .lines()
                .map(|line| {
                    let parts: Vec<&str> = line.split('|').collect();
                    assert_eq!(parts.len(), 8);
                    (
                        u64::from_str_radix(parts[0], 16).unwrap(),
                        parts[1],
                        u64::from_str_radix(parts[2], 16).unwrap(),
                        u64::from_str_radix(parts[3], 16).unwrap(),
                        u64::from_str_radix(parts[4], 16).unwrap(),
                        u64::from_str_radix(parts[5], 16).unwrap(),
                        u64::from_str_radix(parts[6], 16).unwrap(),
                        u64::from_str_radix(parts[7], 16).unwrap(),
                    )
                })
                .collect();
            assert_eq!(rows.len(), 10_000);

            let mut str_diffs = 0usize;
            let mut pow_ulp_diffs = 0usize;
            for i in 0..rows.len() {
                let (xb, n_str, n_round, n_sign, n_min, n_max, n_rem, n_pow) = rows[i];
                let yb = rows[(i + 1) % rows.len()].0;
                let x = f64::from_bits(xb);
                let y = f64::from_bits(yb);

                assert_eq!(canonical(js_math_round(x)), n_round, "round mismatch at 0x{xb:016x}");
                assert_eq!(canonical(js_math_sign(x)), n_sign, "sign mismatch at 0x{xb:016x}");
                assert_eq!(canonical(js_math_min(x, y)), n_min, "min mismatch at 0x{xb:016x}, 0x{yb:016x}");
                assert_eq!(canonical(js_math_max(x, y)), n_max, "max mismatch at 0x{xb:016x}, 0x{yb:016x}");
                assert_eq!(canonical(x % y), n_rem, "rem mismatch at 0x{xb:016x}, 0x{yb:016x}");

                let r_pow = canonical(js_pow(x, y));
                if r_pow != n_pow {
                    let rf = f64::from_bits(r_pow);
                    let nf = f64::from_bits(n_pow);
                    assert!(
                        rf.is_finite() && nf.is_finite() && rf.is_sign_negative() == nf.is_sign_negative(),
                        "pow special/sign mismatch at 0x{xb:016x}, 0x{yb:016x}: rust=0x{r_pow:016x} node=0x{n_pow:016x}"
                    );
                    let ulp = r_pow.abs_diff(n_pow);
                    assert!(ulp <= 1, "pow >1 ULP ({ulp}) at 0x{xb:016x}, 0x{yb:016x}");
                    pow_ulp_diffs += 1;
                }

                let r_str = js_float_to_string(x);
                if r_str != n_str {
                    assert!(x.is_finite(), "non-finite str mismatch at 0x{xb:016x}: {r_str} vs {n_str}");
                    assert_eq!(
                        r_str.contains('e'),
                        n_str.contains('e'),
                        "sci-notation threshold mismatch at 0x{xb:016x}: {r_str} vs {n_str}"
                    );
                    assert_eq!(
                        r_str.parse::<f64>().unwrap().to_bits(),
                        x.to_bits(),
                        "str did not round-trip at 0x{xb:016x}: {r_str}"
                    );
                    str_diffs += 1;
                }
            }
            // Documented exact-midpoint tie-breaking differences (std::fmt vs ES262) and libm 1-ULP powf.
            assert!(str_diffs <= 50, "unexpectedly high str midpoint diffs: {str_diffs}");
            assert!(pow_ulp_diffs <= 100, "unexpectedly high pow 1-ULP diffs: {pow_ulp_diffs}");
        }
    }
}

macro_rules! check_frontend_numeric {
    () => {{
        i_slint_backend_testing::init_no_event_loop();
        let app = ui::App::new().unwrap();
        generated::attach(&app).unwrap();
        app.window().set_size(PhysicalSize::new(1000, 650));
        app.show().unwrap();
        let click = |label: &str| {
            ElementHandle::find_by_accessible_label(&app, label)
                .next()
                .unwrap_or_else(|| panic!("no native element labelled {label:?}"))
                .mock_single_click(PointerEventButton::Left);
            mock_elapsed_time(Duration::ZERO);
        };
        let mut oracle = include_str!("num_frontend_oracle.txt").lines();
        let constants = oracle.next().unwrap();
        let check = |trace: &str| {
            let snapshot = app.get_w2s_snapshot();
            assert!(snapshot.ready);
            assert_eq!(snapshot.derived_5, constants);
            assert_eq!(snapshot.derived_4, trace);
            assert!(ElementHandle::find_by_accessible_label(&app, trace).next().is_some());
        };
        check(oracle.next().unwrap());
        for label in [
            "Step", "Step", "Step", "Use derived", "Copy derived", "Exact callback",
            "Negative zero", "NaN", "Infinity",
        ] {
            click(label);
            check(oracle.next().unwrap());
        }
        assert!(oracle.next().is_none());
        let snapshot = app.get_w2s_snapshot();
        click("Checked overflow");
        assert_eq!(app.get_w2s_snapshot().derived_4, snapshot.derived_4);
        assert_eq!(app.get_w2s_snapshot().value_1, 2_000_000_000);
        click("Open guarded calculation");
        assert_eq!(app.get_w2s_snapshot().derived_4, snapshot.derived_4);
        assert!(ElementHandle::find_by_accessible_label(&app, "Guard closed").next().is_some());
    }};
}

mod num_frontend_source {
    use super::*;
    mod ui {
        include!(concat!(env!("OUT_DIR"), "/num_frontend_source.rs"));
    }
    #[path = "../../num_frontend_source/rust/mod.rs"]
    mod generated;

    #[test]
    fn tsx_matches_node() {
        check_frontend_numeric!();
    }
}

mod num_frontend_bundle {
    use super::*;
    mod ui {
        include!(concat!(env!("OUT_DIR"), "/num_frontend_bundle.rs"));
    }
    #[path = "../../num_frontend_bundle/rust/mod.rs"]
    mod generated;

    #[test]
    fn vite_bundle_matches_node() {
        check_frontend_numeric!();
    }
}

macro_rules! check_float_collections {
    ($model:ident, $count:ident, $empty:ident, $labels:ident) => {{
        i_slint_backend_testing::init_no_event_loop();
        let app = ui::App::new().unwrap();
        generated::attach(&app).unwrap();
        let second = ui::App::new().unwrap();
        generated::attach(&second).unwrap();
        let second_initial = second.get_w2s_snapshot();
        app.window().set_size(PhysicalSize::new(1000, 750));
        app.show().unwrap();
        let click = |label: &str| {
            ElementHandle::find_by_accessible_label(&app, label)
                .next().unwrap_or_else(|| panic!("missing button {label}"))
                .mock_single_click(PointerEventButton::Left);
            mock_elapsed_time(Duration::ZERO);
        };
        let mut oracle = include_str!("float_collections_oracle.txt").lines();
        let mut check = || {
            let snapshot = app.get_w2s_snapshot();
            assert_eq!(snapshot.derived_1, oracle.next().unwrap());
            let model = &snapshot.$model;
            let ids = model.iter().map(|row| row.payload.id.to_string()).collect::<Vec<_>>();
            assert_eq!(ids.join(","), oracle.next().unwrap());
            let labels = snapshot.$labels.iter().map(|row| row.payload.to_string()).collect::<Vec<_>>();
            assert_eq!(labels, ids);
            assert_eq!(snapshot.$count, model.row_count() as i32);
            assert_eq!(snapshot.$empty, ids.is_empty());
            let samples = snapshot.rows.iter().map(|value| {
                if value == 0.0 && value.is_sign_negative() { "-0".to_owned() }
                else if value.is_infinite() { "Infinity".to_owned() }
                else { value.to_string() }
            }).collect::<Vec<_>>();
            assert_eq!(samples.join(","), oracle.next().unwrap());
        };

        check();
        click("Seed samples");
        check();
        let source_rows = app.get_w2s_snapshot().value_0.rows;
        click("Pick A");
        check();
        assert_eq!(app.get_w2s_snapshot().value_0.rows, source_rows);
        click("Pick B");
        check();
        let before = app.get_w2s_snapshot();
        let revision = before.$model.row_data(0).unwrap().revision;
        click("Filter");
        check();
        let filtered = app.get_w2s_snapshot();
        assert_eq!(filtered.rows, before.rows);
        assert_eq!(filtered.rows_2, before.rows_2);
        assert_ne!(filtered.$model, before.$model);
        // An old model may still be held by a native caller. Even an index
        // that still exists must not select a row from the new revision.
        app.invoke_w2s_dispatch_7(0, revision);
        app.invoke_w2s_dispatch_7(100, filtered.$model.row_data(0).unwrap().revision);
        assert_eq!(app.get_w2s_snapshot().derived_1, filtered.derived_1);

        click("Add");
        check();
        let added = app.get_w2s_snapshot();
        assert_eq!(added.rows, filtered.rows);
        assert_eq!(added.$model, filtered.$model);
        click("Update nested");
        check();
        let revised = app.get_w2s_snapshot();
        assert_ne!(revised.rows_2, added.rows_2);
        assert_ne!(revised.$model, added.$model);
        assert_eq!(revised.$labels, added.$labels);
        assert_eq!(revised.$labels.row_data(0).unwrap().revision, added.$labels.row_data(0).unwrap().revision);
        click("Equal samples");
        check();
        assert_eq!(app.get_w2s_snapshot().rows, added.rows);
        click("Positive zero");
        check();
        let positive = app.get_w2s_snapshot();
        assert_ne!(positive.rows, added.rows);
        assert_eq!(positive.$model, revised.$model);
        click("Reject NaN sort");
        let rejected = app.get_w2s_snapshot();
        assert_eq!(rejected.derived_1, positive.derived_1);
        assert_eq!(rejected.rows, positive.rows);
        assert_eq!(rejected.rows_2, positive.rows_2);
        assert_eq!(rejected.$model, positive.$model);

        click("Delete A");
        check();
        let deleted = app.get_w2s_snapshot();
        let old_row_revision = positive.$model.row_data(0).unwrap().revision;
        let old_label_revision = positive.$labels.row_data(0).unwrap().revision;
        let row_revision = deleted.$model.row_data(0).unwrap().revision;
        let label_revision = deleted.$labels.row_data(0).unwrap().revision;
        app.invoke_w2s_dispatch_11(0, old_row_revision, 1, label_revision);
        app.invoke_w2s_dispatch_11(0, row_revision, 1, old_label_revision);
        assert_eq!(app.get_w2s_snapshot().derived_1, deleted.derived_1);
        // These are different positions despite both author indices being named i.
        app.invoke_w2s_dispatch_11(0, row_revision, 1, label_revision);
        check();
        click("Clear");
        check();
        assert!(oracle.next().is_none());

        let second_after = second.get_w2s_snapshot();
        assert_eq!(second_after.derived_1, second_initial.derived_1);
        assert_eq!(second_after.$model, second_initial.$model);
        assert_eq!(second_after.$labels, second_initial.$labels);
        let original = second_after.$model.row_data(0).unwrap();
        second.invoke_w2s_dispatch_7(0, original.revision);
        assert!(second.get_w2s_snapshot().derived_1.starts_with("0|-Infinity|"));
        assert!(app.get_w2s_snapshot().$empty);
    }};
}

mod float_collections_source {
    use super::*;
    mod ui {
        include!(concat!(env!("OUT_DIR"), "/float_collections_source.rs"));
    }
    #[path = "../../float_collections_source/rust/mod.rs"]
    mod generated;

    #[test]
    fn tsx_matches_node() {
        check_float_collections!(rows_4, count_4, empty_4, rows_5);
    }
    mod float_transaction_checks {
        mod logic {
            include!(concat!(env!("CARGO_MANIFEST_DIR"), "/float_collections_source/rust/logic.rs"));

            pub(super) fn start_labels_at_revision_limit(state: &mut State) {
                state.model_revision_10 = i32::MAX - 1;
            }
        }

        mod bridge {
            include!(concat!(env!("CARGO_MANIFEST_DIR"), "/float_collections_source/rust/bridge.rs"));
            use slint::Model;

            #[test]
            fn revision_overflow_rolls_back_earlier_model_changes() {
                i_slint_backend_testing::init_no_event_loop();
                let app = ui::App::new().unwrap();
                let mut state = logic::State::new().unwrap();
                logic::start_labels_at_revision_limit(&mut state);
                publish(&app, state.view().unwrap());
                let driver = Driver::new(state);
                let initial = app.get_w2s_snapshot();
                let row_revision = initial.rows_4.row_data(0).unwrap().revision;
                let label_revision = initial.rows_5.row_data(0).unwrap().revision;
                assert_eq!(label_revision, i32::MAX);

                driver.submit(Box::new(|state| {
                    let result = state.dispatch_0();
                    assert!(matches!(result, Err("model revision limit reached")));
                    result
                }), |_| panic!("overflowed transaction published"));

                // Filter's projected rows were calculated before its label model
                // failed. Both old revisions and the old rows must still be valid.
                driver.submit(
                    Box::new(move |state| state.dispatch_10(0, row_revision, 4, label_revision)),
                    |view| publish(&app, view),
                );
                let result = app.get_w2s_snapshot();
                assert!(result.derived_1.starts_with("1|1|"), "{}", result.derived_1);
                assert_eq!(result.count_4, initial.count_4);
                assert_eq!(result.rows_4, initial.rows_4);
                assert_eq!(result.rows_5, initial.rows_5);
            }

            #[test]
            fn queued_row_callbacks_validate_at_execution_and_publish_in_fifo_order() {
                i_slint_backend_testing::init_no_event_loop();
                let app = ui::App::new().unwrap();
                let mut state = logic::State::new().unwrap();
                publish(&app, state.view().unwrap());
                let driver = Driver::new(state);
                let before = app.get_w2s_snapshot().rows_4.row_data(0).unwrap().revision;
                let mut observed = Vec::new();
                let nested_publish = |_| panic!("nested caller published while the queue was draining");

                driver.submit(Box::new(|state| state.dispatch_7()), |view| {
                    publish(&app, view);
                    let snapshot = app.get_w2s_snapshot();
                    assert_eq!(snapshot.rows_4.row_count() as i32, snapshot.count_4);
                    assert_eq!(snapshot.rows_5.row_count(), snapshot.rows_4.row_count());
                    let revision = snapshot.rows_4.row_data(0).unwrap().revision;
                    let picked = snapshot.derived_1.split('|').next().unwrap().to_owned();
                    observed.push((snapshot.count_4, revision, picked));
                    if observed.len() == 1 {
                        driver.submit(Box::new(|state| state.dispatch_0()), nested_publish);
                        driver.submit(Box::new(move |state| {
                            let result = state.dispatch_6(0, before);
                            assert!(matches!(result, Err("stale collection row callback")));
                            result
                        }), nested_publish);
                        driver.submit(Box::new(move |state| state.dispatch_6(0, before + 1)), nested_publish);
                        driver.submit(Box::new(|state| state.dispatch_4()), nested_publish);
                    }
                });

                assert_eq!(observed, [
                    (5, before, "0".into()),
                    (3, before + 1, "0".into()),
                    (3, before + 1, "16777217.125".into()),
                ]);
                let final_view = app.get_w2s_snapshot();
                assert_eq!(final_view.count, 5);
                assert_eq!(final_view.rows_4.row_data(0).unwrap().revision, before + 1);
            }
        }
    }
}

mod float_collections_bundle {
    use super::*;
    mod ui {
        include!(concat!(env!("OUT_DIR"), "/float_collections_bundle.rs"));
    }
    #[path = "../../float_collections_bundle/rust/mod.rs"]
    mod generated;

    #[test]
    fn vite_bundle_matches_node() {
        check_float_collections!(rows_3, count_3, empty_3, rows_4);
    }
}

macro_rules! check_num_integration {
    () => {{
        i_slint_backend_testing::init_no_event_loop();
        let app = ui::App::new().unwrap();
        generated::attach(&app).unwrap();
        let second = ui::App::new().unwrap();
        generated::attach(&second).unwrap();
        let second_initial = second.get_w2s_snapshot();
        app.window().set_size(PhysicalSize::new(1000, 750));
        app.show().unwrap();
        let click = |label: &str| {
            ElementHandle::find_by_accessible_label(&app, label)
                .next().unwrap_or_else(|| panic!("missing button {label}"))
                .mock_single_click(PointerEventButton::Left);
            mock_elapsed_time(Duration::ZERO);
        };
        let mut oracle = include_str!("num_integration_oracle.txt").lines();
        let mut check = |step: &str| {
            let expected = oracle.next().unwrap_or_else(|| panic!("missing oracle line for {step}"));
            let snapshot = app.get_w2s_snapshot();
            assert_eq!(snapshot.derived_6, expected, "step {step}");
            assert_eq!(snapshot.rows_3.row_count() as i32, snapshot.count_3, "count_3 at {step}");
            assert_eq!(snapshot.rows_4.row_count() as i32, snapshot.count_4, "count_4 at {step}");
            assert_eq!(snapshot.empty_3, snapshot.count_3 == 0, "empty_3 at {step}");
        };

        check("initial");
        click("Boost");
        check("Boost");
        click("Show all");
        check("Show all");
        click("Pick B");
        check("Pick B");
        let before_sort = app.get_w2s_snapshot();
        let old_rev = before_sort.rows_3.row_data(0).unwrap().revision;
        click("Toggle sort");
        check("Toggle sort");
        let after_sort = app.get_w2s_snapshot();
        assert_ne!(after_sort.rows, before_sort.rows);
        assert_ne!(after_sort.rows_3, before_sort.rows_3);
        let cur_rev = after_sort.rows_3.row_data(0).unwrap().revision;
        assert_eq!(cur_rev, old_rev + 1);
        // Reject stale revision and out-of-bounds index for Pick and Child callbacks.
        app.invoke_w2s_dispatch_16(0, old_rev);
        app.invoke_w2s_dispatch_16(99, cur_rev);
        app.invoke_w2s_dispatch_17(2, 0, old_rev);
        app.invoke_w2s_dispatch_17(2, 99, cur_rev);
        assert_eq!(app.get_w2s_snapshot().derived_6, after_sort.derived_6);

        click("Pick E");
        check("Pick E");
        click("Pick A");
        check("Pick A");
        click("Child A");
        check("Child A");
        click("Standalone");
        check("Standalone");

        // Unrelated reducer field update must preserve collection model handles & revision.
        let pre_note = app.get_w2s_snapshot();
        let pre_note_rev = pre_note.rows_3.row_data(0).unwrap().revision;
        click("Update note");
        check("Update note");
        let post_note = app.get_w2s_snapshot();
        assert_eq!(post_note.rows, pre_note.rows);
        assert_eq!(post_note.rows_2, pre_note.rows_2);
        assert_eq!(post_note.rows_3, pre_note.rows_3);
        assert_eq!(post_note.rows_4, pre_note.rows_4);
        assert_eq!(post_note.rows_3.row_data(0).unwrap().revision, pre_note_rev);

        // Independent Slint UI state toggle must leave Rust snapshot/models untouched.
        assert!(ElementHandle::find_by_accessible_label(&app, "closed").next().is_some());
        click("Toggle panel");
        assert!(ElementHandle::find_by_accessible_label(&app, "open").next().is_some());
        let after_panel = app.get_w2s_snapshot();
        assert_eq!(after_panel.derived_6, post_note.derived_6);
        assert_eq!(after_panel.rows_3, post_note.rows_3);
        assert_eq!(after_panel.rows_3.row_data(0).unwrap().revision, pre_note_rev);
        click("Toggle panel");
        assert!(ElementHandle::find_by_accessible_label(&app, "closed").next().is_some());

        // SameValue transitions: -0 -> -0 (no-op), -0 -> +0 (change), NaN -> NaN (no-op).
        click("Scale neg zero");
        check("Scale neg zero");
        let neg_zero = app.get_w2s_snapshot();
        let nz_rev = neg_zero.rows_3.row_data(0).unwrap().revision;
        click("Scale neg zero");
        let neg_zero_again = app.get_w2s_snapshot();
        assert_eq!(neg_zero_again.derived_6, neg_zero.derived_6);
        assert_eq!(neg_zero_again.rows_3, neg_zero.rows_3);
        assert_eq!(neg_zero_again.rows_3.row_data(0).unwrap().revision, nz_rev);

        click("Scale pos zero");
        check("Scale pos zero");
        let pos_zero = app.get_w2s_snapshot();
        assert_ne!(pos_zero.derived_6, neg_zero.derived_6);

        click("Scale NaN");
        check("Scale NaN");
        let nan_snap = app.get_w2s_snapshot();
        let nan_rev = nan_snap.rows_3.row_data(0).unwrap().revision;
        click("Scale NaN");
        let nan_again = app.get_w2s_snapshot();
        assert_eq!(nan_again.derived_6, nan_snap.derived_6);
        assert_eq!(nan_again.rows_3, nan_snap.rows_3);
        assert_eq!(nan_again.rows_3.row_data(0).unwrap().revision, nan_rev);

        // Failing NaN sort rolls back BOTH minScore (value_1) and reducer state/models.
        click("Fail NaN");
        let after_nan_fail = app.get_w2s_snapshot();
        assert_eq!(after_nan_fail.derived_6, nan_snap.derived_6);
        assert_eq!(after_nan_fail.value_1, nan_snap.value_1);
        assert_eq!(after_nan_fail.rows, nan_snap.rows);
        assert_eq!(after_nan_fail.rows_3, nan_snap.rows_3);
        assert_eq!(after_nan_fail.rows_3.row_data(0).unwrap().revision, nan_rev);

        // Failing checked i32 overflow rolls back multi-state draft (set_note + step).
        click("Fail overflow");
        let after_ovf = app.get_w2s_snapshot();
        assert_eq!(after_ovf.derived_6, nan_snap.derived_6);
        assert_eq!(after_ovf.value_3, nan_snap.value_3);
        assert_eq!(after_ovf.rows_3.row_data(0).unwrap().revision, nan_rev);

        click("Toggle tag");
        check("Toggle tag");
        click("Update E bonus");
        check("Update E bonus");
        click("Remove A");
        check("Remove A");
        assert!(oracle.next().is_none());

        // Second application instance stays completely isolated.
        let second_after = second.get_w2s_snapshot();
        assert_eq!(second_after.derived_6, second_initial.derived_6);
        assert_eq!(second_after.rows_3, second_initial.rows_3);
        assert_eq!(second_after.rows_3.row_data(0).unwrap().revision, second_initial.rows_3.row_data(0).unwrap().revision);
    }};
}

mod num_integration_source {
    use super::*;
    mod ui {
        include!(concat!(env!("OUT_DIR"), "/num_integration_source.rs"));
    }
    #[path = "../../num_integration_source/rust/mod.rs"]
    mod generated;

    #[test]
    fn tsx_matches_node() {
        check_num_integration!();
    }

    mod reentrant_checks {
        mod logic {
            include!(concat!(env!("CARGO_MANIFEST_DIR"), "/num_integration_source/rust/logic.rs"));
        }
        mod bridge {
            include!(concat!(env!("CARGO_MANIFEST_DIR"), "/num_integration_source/rust/bridge.rs"));
            use slint::Model;

            #[test]
            fn reentrant_submit_mixes_reducer_row_callbacks_and_nan_rollback_fifo() {
                i_slint_backend_testing::init_no_event_loop();
                let app = ui::App::new().unwrap();
                let mut state = logic::State::new().unwrap();
                publish(&app, state.view().unwrap());
                let driver = Driver::new(state);
                let initial = app.get_w2s_snapshot();
                let old_rev = initial.rows_3.row_data(0).unwrap().revision;
                let mut observed = Vec::new();
                let nested_publish = |_| panic!("nested caller published while queue was draining");

                // dispatch_3 sets minScore = -Infinity (all 6 rows visible, revision bumps).
                driver.submit(Box::new(|state| state.dispatch_3()), |view| {
                    publish(&app, view);
                    let snap = app.get_w2s_snapshot();
                    let cur_rev = snap.rows_3.row_data(0).unwrap().revision;
                    observed.push((snap.count_3, cur_rev, snap.derived_6.to_string()));
                    if observed.len() == 1 {
                        // Stale row callback rejected.
                        driver.submit(Box::new(move |state| {
                            let res = state.dispatch_15(0, old_rev);
                            assert!(matches!(res, Err("stale collection row callback")));
                            res
                        }), nested_publish);
                        // Failing NaN sort rolled back completely.
                        driver.submit(Box::new(|state| {
                            let res = state.dispatch_9();
                            assert!(matches!(res, Err("numeric collection sort cannot order NaN keys")));
                            res
                        }), nested_publish);
                        // Fresh row callback using updated revision commits.
                        driver.submit(Box::new(move |state| state.dispatch_15(0, cur_rev)), nested_publish);
                        // Reducer dispatch toggles activeTag to "hi".
                        driver.submit(Box::new(|state| state.dispatch_2()), nested_publish);
                    }
                });

                assert_eq!(observed.len(), 3);
                assert_eq!(observed[0].0, 6);
                assert_eq!(observed[0].1, old_rev + 1);
                // After picking row 0 (F, -Infinity) with fresh revision:
                assert!(observed[1].2.contains("|F|-Infinity|"), "{}", observed[1].2);
                // After toggling tag to "hi":
                assert_eq!(observed[2].0, 3);
                assert!(observed[2].2.contains("|F|-Infinity|"), "{}", observed[2].2);
            }
        }
    }
}

mod num_integration_bundle {
    use super::*;
    mod ui {
        include!(concat!(env!("OUT_DIR"), "/num_integration_bundle.rs"));
    }
    #[path = "../../num_integration_bundle/rust/mod.rs"]
    mod generated;

    #[test]
    fn vite_bundle_matches_node() {
        check_num_integration!();
    }
}

mod num_cap {
    use super::*;
    mod ui {
        include!(concat!(env!("OUT_DIR"), "/num_cap.rs"));
    }
    #[path = "../../num_cap/rust/mod.rs"]
    mod generated;

    #[test]
    fn numeric_capabilities_isolate_instances_and_preserve_f64() {
        use generated::env::{AppEnvironment, FixedClock, MemoryStorage, SeededRandom};

        i_slint_backend_testing::init_no_event_loop();
        let a = ui::App::new().unwrap();
        let b = ui::App::new().unwrap();
        let sa = MemoryStorage::with_entries([("seed_tag".to_string(), "alpha".to_string())]);
        let sb = MemoryStorage::with_entries([("seed_tag".to_string(), "beta".to_string())]);
        generated::attach_with_env(&a, AppEnvironment::new(FixedClock::new(1000), SeededRandom::new(11), sa)).unwrap();
        generated::attach_with_env(&b, AppEnvironment::new(FixedClock::new(2000), SeededRandom::new(22), sb)).unwrap();

        let snap_a = a.get_w2s_snapshot();
        let snap_b = b.get_w2s_snapshot();
        assert_eq!(snap_a.derived_1, "0|0|alpha@1000|1700000000000");
        assert_eq!(snap_b.derived_1, "0|0|beta@2000|1700000000000");
        assert_eq!(snap_a.count, 3);
        assert_eq!(snap_a.rows.row_data(2).unwrap().payload.value, 16777218.0_f32);
        // Independent default production seeding works too.
        let c = ui::App::new().unwrap();
        generated::attach(&c).unwrap();
        assert!(c.get_w2s_snapshot().derived_1.starts_with("0|0|seed@"));
    }

    mod driver_check {
        mod env {
            include!(concat!(env!("CARGO_MANIFEST_DIR"), "/num_cap/rust/env.rs"));
        }
        mod logic {
            include!(concat!(env!("CARGO_MANIFEST_DIR"), "/num_cap/rust/logic.rs"));
        }
        mod bridge {
            include!(concat!(env!("CARGO_MANIFEST_DIR"), "/num_cap/rust/bridge.rs"));
            use super::env;
            use slint::Model;

            #[test]
            fn numeric_capability_rollbacks_restore_prng_and_handle_post_commit_fifo() {
                i_slint_backend_testing::init_no_event_loop();
                let app = ui::App::new().unwrap();
                let storage = env::MemoryStorage::with_entries([("seed_tag".to_string(), "init".to_string())]);
                let mut e = env::AppEnvironment::new(env::FixedClock::new(500), env::SeededRandom::new(42), storage);
                let mut state = logic::State::new(&mut e).unwrap();
                publish(&app, state.view().unwrap());
                let driver = Rc::new(Driver::new(state, e));
                let log = Rc::new(RefCell::new(Vec::<String>::new()));
                let errors = Rc::new(RefCell::new(Vec::<String>::new()));
                let should_fail = Rc::new(RefCell::new(false));
                let queued_once = Rc::new(RefCell::new(false));

                let d_hook = Rc::clone(&driver);
                let l_hook = Rc::clone(&log);
                let f_hook = Rc::clone(&should_fail);
                let q_hook = Rc::clone(&queued_once);
                let app_weak = app.as_weak();
                driver.set_post_commit(
                    Box::new(move |_st, _env| {
                        let app_u = app_weak.upgrade().unwrap();
                        let summary = app_u.get_w2s_snapshot().derived_1.to_string();
                        l_hook.borrow_mut().push(summary);
                        if !*q_hook.borrow() {
                            *q_hook.borrow_mut() = true;
                            // Reentrant submit inside post_commit executes FIFO after current hook returns.
                            d_hook.submit(
                                Box::new(|s, ev| s.dispatch_0(ev)),
                                move |v| publish(&app_u, v),
                            );
                        }
                        if *f_hook.borrow() {
                            return Err(env::PostCommitError { operation: "storage.write", message: "disk full".into() });
                        }
                        Ok(())
                    }),
                    {
                        let e_hook = Rc::clone(&errors);
                        Box::new(move |err| { e_hook.borrow_mut().push(format!("{}:{}", err.operation, err.message)); })
                    },
                );

                // SameValueNoop: Ok(None) skips post_commit.
                driver.submit(Box::new(|s, _ev| s.dispatch_3()), |v| publish(&app, v));
                assert!(log.borrow().is_empty());

                // FailNaN: rolls back draft & PRNG, skips post_commit.
                let before_nan = app.get_w2s_snapshot();
                let rev_before = before_nan.rows.row_data(0).unwrap().revision;
                driver.submit(Box::new(|s, ev| {
                    let res = s.dispatch_1(ev);
                    assert!(matches!(res, Err("numeric collection sort cannot order NaN keys")));
                    res
                }), |_| panic!("FailNaN published"));
                assert!(log.borrow().is_empty());
                assert_eq!(app.get_w2s_snapshot().rows.row_data(0).unwrap().revision, rev_before);

                // FailSafeInt64: rolls back draft & PRNG, skips post_commit.
                driver.submit(Box::new(|s, ev| {
                    let res = s.dispatch_2(ev);
                    assert!(matches!(res, Err("int64 value exceeds exact f64 safe integer range")));
                    res
                }), |_| panic!("FailSafeInt64 published"));
                assert!(log.borrow().is_empty());

                // Stale row callback rejects before consuming PRNG or running post_commit.
                driver.submit(Box::new(move |s, ev| {
                    let res = s.dispatch_5(ev, 2, rev_before - 1);
                    assert!(matches!(res, Err("stale collection row callback")));
                    res
                }), |_| panic!("stale callback published"));
                assert!(log.borrow().is_empty());

                // FlipZero (-0 -> +0): triggers commit + post_commit, which queues Record FIFO!
                driver.submit(Box::new(|s, _ev| s.dispatch_4()), |v| publish(&app, v));
                assert_eq!(log.borrow().len(), 2);
                assert_eq!(log.borrow()[0], "0|0|init@500|1700000000000");
                assert!(log.borrow()[1].starts_with("0|1|500:"), "{}", log.borrow()[1]);
                assert_eq!(app.get_w2s_snapshot().count, 4);

                // Compare PRNG determinism against a fresh environment after the failed NaN/int64/stale calls.
                let ref_storage = env::MemoryStorage::with_entries([("seed_tag".to_string(), "init".to_string())]);
                let mut ref_env = env::AppEnvironment::new(env::FixedClock::new(500), env::SeededRandom::new(42), ref_storage);
                let mut ref_state = logic::State::new(&mut ref_env).unwrap();
                ref_state.view().unwrap();
                let ref_view = ref_state.dispatch_0(&mut ref_env).unwrap().unwrap();
                assert_eq!(log.borrow()[1], *ref_view.derived_1.unwrap());

                // Authoritative f64 row click (index 3 is 16777217.125) with PostCommitError:
                // persistence error is reported WITHOUT rolling back committed state!
                *should_fail.borrow_mut() = true;
                let cur_rev = app.get_w2s_snapshot().rows.row_data(0).unwrap().revision;
                let idx_16m = (0..app.get_w2s_snapshot().rows.row_count())
                    .find(|&i| app.get_w2s_snapshot().rows.row_data(i).unwrap().payload.id == "A")
                    .unwrap() as i32;
                driver.submit(Box::new(move |s, ev| s.dispatch_5(ev, idx_16m, cur_rev)), |v| publish(&app, v));
                assert_eq!(errors.borrow().as_slice(), ["storage.write:disk full"]);
                assert!(app.get_w2s_snapshot().derived_1.starts_with("16777217.125|1|"), "{}", app.get_w2s_snapshot().derived_1);
            }
        }
    }
}

macro_rules! check_env_apis_app {
    ($label:literal) => {{
        use self::env::{AppEnvironment, FileStorage, FixedClock, SeededRandom, Storage};
        use std::sync::atomic::{AtomicU64, Ordering};

        static DIR_SEQ: AtomicU64 = AtomicU64::new(1);
        i_slint_backend_testing::init_no_event_loop();

        let oracle_lines: Vec<&str> = include_str!("env_apis_oracle.txt").lines().collect();
        let exp_date = oracle_lines[0];
        let exp_radix = oracle_lines[1];
        let exp_json = oracle_lines[2];
        let exp_id = oracle_lines[3];

        let base_dir = std::env::temp_dir().join(format!(
            "w2s_env_apis_{}_{}_{}",
            $label,
            std::process::id(),
            DIR_SEQ.fetch_add(1, Ordering::Relaxed)
        ));
        let _ = std::fs::remove_dir_all(&base_dir);
        let storage = FileStorage::new(&base_dir, "workspace_a").unwrap();
        let ny_tz = jiff::tz::TimeZone::get("America/New_York").unwrap();
        let app_env = AppEnvironment::new(
            FixedClock::with_time_zone(1_700_000_000_000, ny_tz.clone()),
            SeededRandom::new(42),
            storage.clone(),
        );

        let app = ui::App::new().unwrap();
        app.window().set_size(PhysicalSize::new(800, 660));
        app.show().unwrap();
        attach_with_env(&app, app_env).unwrap();

        let element = |label: &str| {
            ElementHandle::find_by_accessible_label(&app, label)
                .next()
                .unwrap_or_else(|| panic!("no native element labelled {label:?}"))
        };
        let click = |label: &str| {
            element(label).mock_single_click(PointerEventButton::Left);
            mock_elapsed_time(Duration::ZERO);
        };

        // 1. Date (UTC TimeClip, DST gap/ambiguous, mutations), fractional radix, and JSON probes match Node.js v22 exactly.
        click("Probes");
        let snap = app.get_w2s_snapshot();
        assert_eq!(snap.value_0.date_report.as_str(), exp_date);
        assert_eq!(snap.value_0.radix_report.as_str(), exp_radix);
        assert_eq!(snap.value_0.json_report.as_str(), exp_json);

        // 2. ID generation (Date.now().toString(36) + Math.random().toString(36).slice(2, 8)) matches Node.js SplitMix64 trace.
        click("Add");
        let snap_after_add = app.get_w2s_snapshot();
        assert_eq!(snap_after_add.value_0.last_id.as_str(), exp_id);
        assert_eq!(snap_after_add.value_0.banner.0, 2);
        assert_eq!(snap_after_add.value_0.banner.1.as_str(), "Added TaskA");
        // Persistence effect wrote state to FileStorage.
        let persisted = storage.get_item("w2s_env_apis_workspace").unwrap().expect("state persisted");
        assert!(persisted.contains(exp_id), "persisted JSON missing id: {persisted}");

        // 3. Unrelated state update (`Counter`) does NOT re-run persistence effect `[state.items, state.banner]` or reset timer `[state.banner]`.
        let mut sentinel_storage = storage.clone();
        sentinel_storage.set_item("w2s_env_apis_workspace", "SENTINEL_UNTOUCHED").unwrap();
        click("Counter");
        assert_eq!(app.get_w2s_snapshot().value_0.counter as i32, 1);
        assert_eq!(
            storage.get_item("w2s_env_apis_workspace").unwrap().as_deref(),
            Some("SENTINEL_UNTOUCHED"),
            "unrelated counter update must not re-run [state.items, state.banner] persistence effect"
        );

        // 4. Advance 300ms (timer from Add is at 500ms), then change banner -> cleanup cancels old timer!
        mock_elapsed_time(Duration::from_millis(300));
        assert_eq!(app.get_w2s_snapshot().value_0.banner.1.as_str(), "Added TaskA");
        click("Banner");
        assert_eq!(app.get_w2s_snapshot().value_0.banner.1.as_str(), "Updated");
        // Changing banner DID re-run persistence effect and replaced the sentinel.
        let persisted2 = storage.get_item("w2s_env_apis_workspace").unwrap().unwrap();
        assert!(persisted2.contains("\"banner\":\"Updated\""), "{persisted2}");

        // Advance another 300ms (600ms+ since Add, only ~300ms since Banner): stale Add timer MUST NOT have cleared banner!
        mock_elapsed_time(Duration::from_millis(300));
        assert_eq!(app.get_w2s_snapshot().value_0.banner.0, 2);
        assert_eq!(app.get_w2s_snapshot().value_0.banner.1.as_str(), "Updated");

        // Advance another 250ms (550ms since Banner): new timer fires and clears banner!
        mock_elapsed_time(Duration::from_millis(250));
        assert_eq!(app.get_w2s_snapshot().value_0.banner.0, 1, "banner timer should have cleared banner to null");

        // 5. Reload a brand-new App instance from the same FileStorage and verify persisted state hydrates cleanly!
        let app2 = ui::App::new().unwrap();
        let env2 = AppEnvironment::new(
            FixedClock::with_time_zone(1_700_000_000_000, ny_tz.clone()),
            SeededRandom::new(99),
            storage.clone(),
        );
        attach_with_env(&app2, env2).unwrap();
        let hydrated = app2.get_w2s_snapshot();
        assert_eq!(hydrated.value_0.last_id.as_str(), exp_id);
        assert_eq!(hydrated.value_0.items.row_count(), 1);
        assert_eq!(hydrated.value_0.items.row_data(0).unwrap().title.as_str(), "TaskA");
        assert_eq!(hydrated.value_0.banner.0, 1);

        // 6. Drop safety: schedule a timer, drop app, advance mock time well past timer delay -> no panic, no callback!
        click("Banner");
        assert_eq!(app.get_w2s_snapshot().value_0.banner.0, 2);
        drop(app);
        drop(app2);
        mock_elapsed_time(Duration::from_millis(750));

        let _ = std::fs::remove_dir_all(&base_dir);
    }};
}

mod env_apis_source {
    use super::*;
    pub mod ui {
        include!(concat!(env!("OUT_DIR"), "/env_apis_source.rs"));
    }
    #[path = "../../env_apis_source/rust/mod.rs"]
    mod rust;

    use self::rust::attach_with_env;
    use self::rust::env;

    #[test]
    fn env_apis_source_matches_node_oracle_timers_and_persistence() {
        check_env_apis_app!("src");
    }

    #[test]
    fn env_apis_file_storage_security_isolation_and_persistence_failure_isolation() {
        use self::env::{AppEnvironment, FileStorage, FixedClock, SeededRandom, Storage};
        use std::sync::atomic::{AtomicU64, Ordering};

        static SEC_SEQ: AtomicU64 = AtomicU64::new(1);
        let base_dir = std::env::temp_dir().join(format!(
            "w2s_filestorage_sec_{}_{}",
            std::process::id(),
            SEC_SEQ.fetch_add(1, Ordering::Relaxed)
        ));
        let _ = std::fs::remove_dir_all(&base_dir);
        std::fs::create_dir_all(&base_dir).unwrap();

        // 1. Reject invalid / path-traversal namespaces.
        for bad in ["", ".", "..", "../escape", "a/b", "a\\b", "bad name", &"x".repeat(65)] {
            assert!(FileStorage::new(&base_dir, bad).is_err(), "namespace {bad:?} must be rejected");
        }

        // 2. Namespace isolation + arbitrary traversal-looking keys stay safely inside storage.w2s.
        let mut s_a = FileStorage::new(&base_dir, "app_alpha").unwrap();
        let mut s_b = FileStorage::new(&base_dir, "app_beta").unwrap();
        let sibling_file = base_dir.join("app_alpha").join("keep_me.txt");
        std::fs::write(&sibling_file, "untouched").unwrap();

        s_a.set_item("../../etc/passwd", "line1\nline2\0end").unwrap();
        s_b.set_item("../../etc/passwd", "other").unwrap();
        assert_eq!(s_a.get_item("../../etc/passwd").unwrap().as_deref(), Some("line1\nline2\0end"));
        assert_eq!(s_b.get_item("../../etc/passwd").unwrap().as_deref(), Some("other"));

        // 3. clear() removes ONLY storage.w2s and preserves sibling files and other namespaces.
        s_a.clear().unwrap();
        assert_eq!(s_a.get_item("../../etc/passwd").unwrap(), None);
        assert_eq!(std::fs::read_to_string(&sibling_file).unwrap(), "untouched");
        assert_eq!(s_b.get_item("../../etc/passwd").unwrap().as_deref(), Some("other"));

        // 4. Reject symlinks on namespace dir and storage.w2s.
        #[cfg(unix)]
        {
            let outside = base_dir.join("outside_secret.txt");
            std::fs::write(&outside, "secret").unwrap();
            let sym_ns = base_dir.join("sym_ns");
            std::os::unix::fs::symlink(&base_dir, &sym_ns).unwrap();
            assert!(FileStorage::new(&base_dir, "sym_ns").is_err(), "symlinked namespace dir must be rejected");

            let mut s_c = FileStorage::new(&base_dir, "app_gamma").unwrap();
            std::os::unix::fs::symlink(&outside, s_c.data_file_path()).unwrap();
            assert!(s_c.get_item("k").is_err(), "symlinked storage.w2s read must be rejected");
            assert!(s_c.set_item("k", "v").is_err(), "symlinked storage.w2s write must be rejected");
            assert!(s_c.clear().is_err(), "symlinked storage.w2s clear must be rejected");
            assert_eq!(std::fs::read_to_string(&outside).unwrap(), "secret");
        }

        // 4b. Malformed, empty, truncated, invalid UTF-8, and directory storage.w2s files fail cleanly and recover via clear().
        let mut s_mal = FileStorage::new(&base_dir, "app_malformed").unwrap();
        for bad_bytes in [
            b"".as_slice(),
            b"BAD!\n".as_slice(),
            b"W2S1\n5:5".as_slice(),
            b"W2S1\n5:5\nabcde123".as_slice(),
            b"W2S1\n2:2\n\xff\xfeab\n".as_slice(),
        ] {
            std::fs::write(s_mal.data_file_path(), bad_bytes).unwrap();
            assert!(s_mal.get_item("k").is_err(), "malformed storage must error on read");
            assert!(s_mal.set_item("k", "v").is_err(), "malformed storage must error on write without clobbering");
        }
        s_mal.clear().unwrap();
        assert_eq!(s_mal.get_item("k").unwrap(), None);
        s_mal.set_item("k", "recovered").unwrap();
        assert_eq!(s_mal.get_item("k").unwrap().as_deref(), Some("recovered"));
        // Verify no stray .storage.*.tmp files remain in the namespace directory.
        let tmp_leftovers: Vec<_> = std::fs::read_dir(s_mal.data_file_path().parent().unwrap())
            .unwrap()
            .filter_map(|e| e.ok())
            .filter(|e| e.file_name().to_string_lossy().ends_with(".tmp"))
            .collect();
        assert!(tmp_leftovers.is_empty(), "no temp files should remain: {tmp_leftovers:?}");

        // 4c. Two independent attached app instances keep storage and timers completely isolated.
        i_slint_backend_testing::init_no_event_loop();
        let iso_a = ui::App::new().unwrap();
        let iso_b = ui::App::new().unwrap();
        iso_a.window().set_size(PhysicalSize::new(800, 660));
        iso_b.window().set_size(PhysicalSize::new(800, 660));
        iso_a.show().unwrap();
        iso_b.show().unwrap();
        let ny_tz_iso = jiff::tz::TimeZone::get("America/New_York").unwrap();
        let store_iso_a = FileStorage::new(&base_dir, "iso_app_a").unwrap();
        let store_iso_b = FileStorage::new(&base_dir, "iso_app_b").unwrap();
        attach_with_env(&iso_a, AppEnvironment::new(
            FixedClock::with_time_zone(1_700_000_000_000, ny_tz_iso.clone()),
            SeededRandom::new(101),
            store_iso_a.clone(),
        )).unwrap();
        attach_with_env(&iso_b, AppEnvironment::new(
            FixedClock::with_time_zone(1_700_000_000_000, ny_tz_iso),
            SeededRandom::new(202),
            store_iso_b.clone(),
        )).unwrap();
        ElementHandle::find_by_accessible_label(&iso_a, "Banner").next().unwrap().mock_single_click(PointerEventButton::Left);
        mock_elapsed_time(Duration::ZERO);
        assert_eq!(iso_a.get_w2s_snapshot().value_0.banner.0, 2);
        assert_eq!(iso_b.get_w2s_snapshot().value_0.banner.0, 1);
        assert!(store_iso_a.get_item("w2s_env_apis_workspace").unwrap().unwrap().contains("Updated"));
        assert!(!store_iso_b.get_item("w2s_env_apis_workspace").unwrap().unwrap().contains("Updated"));
        drop(iso_a);
        mock_elapsed_time(Duration::from_millis(600));
        assert_eq!(iso_b.get_w2s_snapshot().value_0.banner.0, 1);
        drop(iso_b);

        // 5. Persistence write failure never rolls back already-committed application state.
        struct FailingWriteStorage;
        impl Storage for FailingWriteStorage {
            fn get_item(&self, _key: &str) -> Result<Option<String>, &'static str> {
                Ok(None)
            }
            fn set_item(&mut self, _key: &str, _value: &str) -> Result<(), &'static str> {
                Err("simulated disk full")
            }
            fn remove_item(&mut self, _key: &str) -> Result<(), &'static str> {
                Err("simulated disk full")
            }
            fn clear(&mut self) -> Result<(), &'static str> {
                Err("simulated disk full")
            }
        }
        let app = ui::App::new().unwrap();
        app.window().set_size(PhysicalSize::new(800, 660));
        app.show().unwrap();
        let ny_tz = jiff::tz::TimeZone::get("America/New_York").unwrap();
        let env_fail = AppEnvironment::new(
            FixedClock::with_time_zone(1_700_000_000_000, ny_tz),
            SeededRandom::new(42),
            FailingWriteStorage,
        );
        attach_with_env(&app, env_fail).unwrap();
        ElementHandle::find_by_accessible_label(&app, "Add")
            .next()
            .unwrap()
            .mock_single_click(PointerEventButton::Left);
        mock_elapsed_time(Duration::ZERO);
        let snap = app.get_w2s_snapshot();
        assert_eq!(snap.value_0.items.row_count(), 1, "committed state must NOT roll back on persistence failure");
        assert_eq!(snap.value_0.banner.1.as_str(), "Added TaskA");

        let _ = std::fs::remove_dir_all(&base_dir);
    }

    #[allow(dead_code)]
    mod logic_check {
        include!(concat!(env!("CARGO_MANIFEST_DIR"), "/env_apis_source/rust/logic.rs"));

        #[test]
        fn env_apis_jiff_local_range_error_and_rng_rollback() {
            use super::env::{AppEnvironment, FixedClock, MemoryStorage, Random, SeededRandom};

            let ny_tz = jiff::tz::TimeZone::get("America/New_York").unwrap();
            let mut e = AppEnvironment::new(
                FixedClock::with_time_zone(1_700_000_000_000, ny_tz),
                SeededRandom::new(77),
                MemoryStorage::new(),
            );
            // Year +20000 is valid in ES262 UTC TimeClip but outside jiff's -9999..=9999 local range.
            let far_future = js_date_from_ms(js_date_utc(20_000.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0));
            assert_eq!(js_date_to_iso_string(far_future), Ok(String::from("+020000-01-01T00:00:00.000Z")));
            assert_eq!(
                js_date_get_local_field(&e, far_future, 0),
                Err("local timezone operation outside jiff supported calendar range (-9999..=9999)")
            );
            // Negative year -20000 is also valid in ES262 UTC TimeClip but rejected for local TZ.
            let far_past = js_date_from_ms(js_date_utc(-20_000.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0));
            assert_eq!(js_date_to_iso_string(far_past), Ok(String::from("-020000-01-01T00:00:00.000Z")));
            assert_eq!(
                js_date_get_local_field(&e, far_past, 0),
                Err("local timezone operation outside jiff supported calendar range (-9999..=9999)")
            );
            // PRNG checkpoint/restore preserves exact stream across rollback.
            let cp = e.checkpoint();
            let first = e.next_u64();
            e.restore(cp);
            let second = e.next_u64();
            assert_eq!(first, second);
            // Fractional radix RangeError on invalid radix & extreme f64 edge cases (no infinite loop / overflow).
            assert!(js_number_to_radix(0.5, 1.0).is_err());
            assert!(js_number_to_radix(0.5, 37.0).is_err());
            assert!(js_number_to_radix(0.5, f64::NAN).is_err());
            let max_hex = js_number_to_radix(f64::MAX, 16.0).unwrap();
            assert_eq!(max_hex.len(), 256);
            assert!(max_hex.starts_with("fffffffffffff800000"));
            let max_b36 = js_number_to_radix(f64::MAX, 36.0).unwrap();
            assert_eq!(max_b36.len(), 199);
            assert!(max_b36.starts_with("1a1e4vngaiqo0000"));
            let min_sub_hex = js_number_to_radix(f64::from_bits(1), 16.0).unwrap();
            assert_eq!(min_sub_hex.len(), 271);
            assert!(min_sub_hex.ends_with("0004"));

            // ES262 TimeClip boundary with timezone offsets applied BEFORE clipping.
            assert_eq!(
                js_date_parse_utc("+275760-09-13T02:00:00.000+02:00").0,
                Some(8_640_000_000_000_000)
            );
            assert_eq!(
                js_date_parse_utc("+275760-09-13T02:00:00.001+02:00").0,
                None
            );
            assert_eq!(
                js_date_parse_utc("-271821-04-19T22:00:00.000-02:00").0,
                Some(-8_640_000_000_000_000)
            );
            assert_eq!(
                js_date_parse_utc("-271821-04-19T21:59:59.999-02:00").0,
                None
            );

            // try/catch must catch only JS errors and never swallow transactional / compiler-limit failures.
            assert!(js_is_catchable_error("SyntaxError: invalid JSON", false));
            assert!(js_is_catchable_error("RangeError: Invalid time value", false));
            assert!(js_is_catchable_error("JSON missing required field", false));
            assert!(!js_is_catchable_error("StorageError: persistence operation failed", false));
            assert!(js_is_catchable_error("StorageError: persistence operation failed", true));
            assert!(!js_is_catchable_error("collection arithmetic exceeds the supported i32 range", false));
            assert!(!js_is_catchable_error("collection arithmetic exceeds the supported i32 range", true));
            assert!(!js_is_catchable_error("local timezone operation outside jiff supported calendar range (-9999..=9999)", false));
            assert!(!js_is_catchable_error("cannot sort collection with NaN or non-orderable float key", false));
        }
    }

    #[allow(dead_code)]
    mod driver_check {
        use super::env;
        use super::ui;
        mod logic {
            include!(concat!(env!("CARGO_MANIFEST_DIR"), "/env_apis_source/rust/logic.rs"));
        }
        mod bridge {
            include!(concat!(env!("CARGO_MANIFEST_DIR"), "/env_apis_source/rust/bridge.rs"));

            #[test]
            fn timer_generation_overflow_and_reentrant_fifo_dispatch() {
                use super::env::{AppEnvironment, FixedClock, MemoryStorage, PostCommitError, SeededRandom};
                use i_slint_backend_testing::mock_elapsed_time;
                use std::time::Duration;

                i_slint_backend_testing::init_no_event_loop();
                let app = super::ui::App::new().unwrap();
                let ny_tz = jiff::tz::TimeZone::get("America/New_York").unwrap();
                let mut e = AppEnvironment::new(
                    FixedClock::with_time_zone(1_700_000_000_000, ny_tz),
                    SeededRandom::new(55),
                    MemoryStorage::new(),
                );
                let initial = super::logic::State::new(&mut e).unwrap();
                let driver = Rc::new(Driver::new(initial, e));

                // 1. Reentrant FIFO submission inside post_commit executes in strict FIFO order.
                let order: Rc<RefCell<Vec<i32>>> = Rc::new(RefCell::new(Vec::new()));
                let errors: Rc<RefCell<Vec<PostCommitError>>> = Rc::new(RefCell::new(Vec::new()));
                let d_hook = Rc::clone(&driver);
                let app_weak = app.as_weak();
                let order_hook = Rc::clone(&order);
                let errors_cb = Rc::clone(&errors);
                driver.set_post_commit(
                    Box::new(move |state, _env| {
                        let c = state.clone().view().unwrap().value_0.unwrap().field_2 as i32;
                        order_hook.borrow_mut().push(c);
                        if c == 1 {
                            if let Some(ui) = app_weak.upgrade() {
                                d_hook.submit_with_ui(&ui, Box::new(|s, _e| s.dispatch_3()));
                            }
                        }
                        Ok(())
                    }),
                    Box::new(move |err| errors_cb.borrow_mut().push(err)),
                );
                driver.submit_with_ui(&app, Box::new(|s, _e| s.dispatch_3()));
                assert_eq!(*order.borrow(), vec![1, 2], "reentrant submit_with_ui must drain FIFO");

                // 2. Timer generation overflow exhausts cleanly to None (never wraps to 0) and reports error.
                driver.effects.borrow_mut().timers[0].0 = Some(u64::MAX);
                driver.apply_effect_commands(&app, vec![super::logic::EffectCommand::ScheduleTimer(0, 100)]);
                assert_eq!(driver.effects.borrow().timers[0].0, None);
                assert!(driver.effects.borrow().timers[0].1.is_none());
                assert!(
                    errors.borrow().iter().any(|e| e.operation == "timer" && e.message.contains("exhausted")),
                    "expected timer overflow error, got: {:?}",
                    errors.borrow()
                );
                mock_elapsed_time(Duration::from_millis(200));
            }
        }
    }
}

mod env_apis_bundle {
    use super::*;
    pub mod ui {
        include!(concat!(env!("OUT_DIR"), "/env_apis_bundle.rs"));
    }
    #[path = "../../env_apis_bundle/rust/mod.rs"]
    mod rust;

    use self::rust::attach_with_env;
    use self::rust::env;

    #[test]
    fn env_apis_bundle_matches_node_oracle_timers_and_persistence() {
        check_env_apis_app!("bnd");
    }
}

macro_rules! check_app_integration {
    () => {{
        i_slint_backend_testing::init_no_event_loop();
        let app = ui::App::new().unwrap();
        generated::attach(&app).unwrap();
        app.window().set_size(PhysicalSize::new(1000, 650));
        app.show().unwrap();
        let click = |label: &str| {
            ElementHandle::find_by_accessible_label(&app, label)
                .next().unwrap_or_else(|| panic!("missing button {label}"))
                .mock_single_click(PointerEventButton::Left);
            mock_elapsed_time(Duration::ZERO);
        };
        assert!(app.get_w2s_snapshot().ui_value_0);
        let mut oracle = include_str!("app_integration_oracle.txt").lines();
        for label in ["Convert", "State", "Omitted", "Undefined", "Null", "Present", "Spread failure",
                      "Load", "Empty", "Wrong shape", "Malformed"] {
            click(label);
            assert_eq!(app.get_w2s_snapshot().value_0, oracle.next().unwrap(), "{label}");
            let snapshot = app.get_w2s_snapshot();
            assert_eq!(snapshot.derived_1, snapshot.value_0);
            assert_eq!(snapshot.derived_2, snapshot.value_0);
            if label == "State" {
                assert!(!app.get_w2s_snapshot().ui_value_0);
            }
        }
        click("Nested");
        assert_eq!(app.get_w2s_snapshot().value_1.exact, oracle.next().unwrap());
        assert!(oracle.next().is_none());
        click("Reopen");
        let before = app.get_w2s_snapshot();
        assert!(app.get_w2s_snapshot().ui_value_0);
        click("Reject");
        assert_eq!(app.get_w2s_snapshot().value_0, before.value_0);
        assert!(app.get_w2s_snapshot().ui_value_0);
        click("Close only");
        assert_eq!(app.get_w2s_snapshot().value_0, before.value_0);
        assert!(!app.get_w2s_snapshot().ui_value_0);
        click("Close only");
        assert_eq!(app.get_w2s_snapshot().value_0, before.value_0);
        assert!(app.get_w2s_snapshot().ui_value_0);
    }};
}

mod app_integration_source {
    use super::*;
    mod ui {
        include!(concat!(env!("OUT_DIR"), "/app_integration_source.rs"));
    }
    #[path = "../../app_integration_source/rust/mod.rs"]
    mod generated;

    #[test]
    fn guarded_schema_and_builtins_match_node() {
        check_app_integration!();
    }
}

mod app_integration_bundle {
    use super::*;
    mod ui {
        include!(concat!(env!("OUT_DIR"), "/app_integration_bundle.rs"));
    }
    #[path = "../../app_integration_bundle/rust/mod.rs"]
    mod generated;

    #[test]
    fn minified_guarded_schema_and_builtins_match_node() {
        check_app_integration!();
    }
}
