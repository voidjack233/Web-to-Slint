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
