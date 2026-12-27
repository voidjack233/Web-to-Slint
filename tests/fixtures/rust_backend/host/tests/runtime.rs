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
                let driver = Driver::new(logic::State::new());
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
