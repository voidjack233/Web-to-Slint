use std::cell::RefCell;
use std::rc::Rc;

slint::include_modules!();

use slint::{Model, ModelRc, SharedString, VecModel};

#[test]
fn interface_properties_callbacks_and_presence_work() {
    i_slint_backend_testing::init_no_event_loop();

    let app = App::new().expect("App::new failed");

    // External inputs & typed model.
    app.set_prop_title(SharedString::from("Sprint Board"));
    assert_eq!(app.get_prop_title().as_str(), "Sprint Board");

    let tasks = Rc::new(VecModel::from(vec![
        Task { id: 1.0, title: SharedString::from("Alpha"), done: false },
        Task { id: 2.0, title: SharedString::from("Beta"), done: true },
    ]));
    app.set_tasks(ModelRc::from(tasks.clone()));
    assert_eq!(app.get_tasks().row_count(), 2);
    assert_eq!(app.get_tasks().row_data(1).unwrap().title.as_str(), "Beta");

    // External action callbacks.
    let saved = Rc::new(RefCell::new(Vec::<String>::new()));
    let saved_cb = saved.clone();
    app.on_save_task(move |text| {
        saved_cb.borrow_mut().push(text.to_string());
    });

    let deleted = Rc::new(RefCell::new(Vec::<f32>::new()));
    let deleted_cb = deleted.clone();
    app.on_delete_task(move |id| {
        deleted_cb.borrow_mut().push(id);
    });

    let closed = Rc::new(RefCell::new(0usize));
    let closed_cb = closed.clone();
    app.on_on_close(move || {
        *closed_cb.borrow_mut() += 1;
    });

    // Optional callback presence flag toggling.
    app.set_connected_on_close(false);
    let close_btn = i_slint_backend_testing::ElementHandle::find_by_accessible_label(&app, "Close")
        .next()
        .expect("Close button not found");
    close_btn.invoke_accessible_default_action();
    assert_eq!(*closed.borrow(), 0, "optional callback must not fire when disconnected");

    app.set_connected_on_close(true);
    close_btn.invoke_accessible_default_action();
    assert_eq!(*closed.borrow(), 1, "optional callback must fire when connected");

    // Mixed handler: UI-local draft read as render snapshot, then cleared.
    app.set_draft(SharedString::from("Ship interface"));
    let save_first = i_slint_backend_testing::ElementHandle::find_by_accessible_label(&app, "Save First")
        .next()
        .expect("Save First button not found");
    save_first.invoke_accessible_default_action();
    assert_eq!(*saved.borrow(), vec!["Ship interface".to_string()]);
    assert_eq!(app.get_draft().as_str(), "");

    // Rejected mixed handler: saveTask(draft); setDraft("") must not run or mutate state.
    app.set_draft(SharedString::from("Follow up"));
    let save_before = i_slint_backend_testing::ElementHandle::find_by_accessible_label(&app, "Save Before Clear")
        .next()
        .expect("Save Before Clear button not found");
    save_before.invoke_accessible_default_action();
    assert_eq!(*saved.borrow(), vec!["Ship interface".to_string()]);
    assert_eq!(app.get_draft().as_str(), "Follow up");

    // UI-local tab state.
    let open_tab = i_slint_backend_testing::ElementHandle::find_by_accessible_label(&app, "Open")
        .next()
        .expect("Open tab button not found");
    open_tab.invoke_accessible_default_action();
    assert_eq!(app.get_tab().as_str(), "open");

    // Select task from model, then invoke delete-task external action.
    let beta_btn = i_slint_backend_testing::ElementHandle::find_by_accessible_label(&app, "Beta")
        .next()
        .expect("Beta task button not found");
    beta_btn.invoke_accessible_default_action();
    assert_eq!(app.get_selected_id(), 2.0);

    let del_btn = i_slint_backend_testing::ElementHandle::find_by_accessible_label(&app, "Delete Selected")
        .next()
        .expect("Delete Selected button not found");
    del_btn.invoke_accessible_default_action();
    assert_eq!(*deleted.borrow(), vec![2.0]);
}
