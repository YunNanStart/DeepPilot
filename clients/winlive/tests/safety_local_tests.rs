//! Unit tests for pure SafetyLocal & LeaseManager rules.
use std::sync::atomic::Ordering;

use freefall_winlive::lease::LeaseManager;
use freefall_winlive::proto::{cmd_sha256, ElementRef, WireFastCommand};
use freefall_winlive::safety_local::{Admit, SafetyLocal};

fn cmd(channel: &str, mode: &str, line: &str, epoch: u64, rev: u64, lease: &str) -> WireFastCommand {
    let lh = &freefall_winlive::sha::sha256_hex(line.as_bytes())[..10];
    WireFastCommand {
        cmd_id: "c_000000000001".to_string(),
        overwrite: None,
        op_id: format!("op_{}_{}_{}_{}_{}", channel, lh, epoch, rev, lease),
        task_id: 7,
        epoch,
        revision: rev,
        lease_id: lease.to_string(),
        confirm_id: String::new(),
        channel: channel.to_string(),
        line: line.to_string(),
        mode: mode.to_string(),
        view_key: 0,
        frame_seq: 1,
        captured_after_t: 10.0,
        target: None,
        element: None,
        pid: Some(1234),
        pid_start: Some(555),
        ax_only: channel == "uia",
        confirmed: false,
        payload_sha256: String::new(),
        timeout_ms: 1000,
        settle_hint: "fast".to_string(),
    }
}

#[test]
fn mode_ceiling_and_epoch_floor_and_opid_dedupe() {
    let mut s = SafetyLocal::new("background", 99999);
    let f = cmd("foreground", "drive", "click 10 10", 1, 1, "L1");
    assert!(matches!(s.admit_command(&f, Some("L1")), Admit::Refuse(_)));

    let u = cmd("uia", "background", "press #1", 1, 1, "");
    assert!(matches!(s.admit_command(&u, None), Admit::Execute));
    let r = u.result("executed", None, 0, true, 2.0, Some("ax-press"));
    s.record_completed(&r);

    let mut u2 = u.clone();
    u2.cmd_id = "c_000000000002".into();
    match s.admit_command(&u2, None) {
        Admit::Duplicate(cached) => {
            assert!(cached.ok);
            assert_eq!(cached.cmd_id, "c_000000000002");
        }
        _ => panic!("expected duplicate cached result"),
    }

    s.handle_cancel("task", Some(7), 3, 1, &[], &[]);
    assert!(matches!(s.admit_command(&cmd("uia", "background", "press #2", 1, 1, ""), None), Admit::Refuse(_)));
    assert!(matches!(s.admit_command(&cmd("uia", "background", "press #2", 2, 1, ""), None), Admit::Refuse(_)));
    assert!(matches!(s.admit_command(&cmd("uia", "background", "press #2", 3, 1, ""), None), Admit::Execute));

    s.handle_cancel("task", Some(7), 1, 1, &[], &[]);
    assert_eq!(s.floor_for(7).unwrap().epoch, 3, "older out-of-order cancel cannot lower floor");

    let mut sd = SafetyLocal::new("drive", 99999);
    let fc = cmd("foreground", "drive", "click 10 10", 1, 1, "");
    assert!(matches!(sd.admit_command(&fc, None), Admit::Refuse(_)));
    let f2 = cmd("foreground", "drive", "click 10 10", 1, 1, "L9");
    assert!(matches!(sd.admit_command(&f2, Some("L9")), Admit::Execute));
    assert!(matches!(sd.admit_command(&f2, Some("OTHER")), Admit::Refuse(_)));
}

#[test]
fn confirm_ticket_hash_400ms_hid_quiet_and_single_consume() {
    let mut s = SafetyLocal::new("drive", 99999);
    let line = "type #3 \"你好\"";
    let hash = cmd_sha256("foreground", line, 7, 1, 1, 0, "t1", 3);
    assert!(s.begin_ticket(7, 1, 1, "cf_1", &hash, 35, 1000));

    let mut c = cmd("foreground", "drive", line, 1, 1, "L1");
    c.confirmed = true;
    c.confirm_id = "cf_1".to_string();
    c.payload_sha256 = hash.clone();
    c.element = Some(ElementRef { table: "t1".to_string(), n: 3 });

    assert!(s.verify_and_consume_ticket(&c, 1399, 0).is_err());
    assert!(s.confirm_tickets.is_empty(), "ticket must be consumed even on failed attempt");

    assert!(s.begin_ticket(7, 1, 1, "cf_2", &hash, 35, 2000));
    c.confirm_id = "cf_2".to_string();
    assert!(s.verify_and_consume_ticket(&c, 2400, 0).is_ok());
    assert!(s.verify_and_consume_ticket(&c, 2500, 0).is_err(), "replay must fail");

    assert!(s.begin_ticket(7, 1, 1, "cf_3", &hash, 35, 2100));
    c.confirm_id = "cf_3".to_string();
    assert!(s.verify_and_consume_ticket(&c, 2450, 2300).is_err(), "agent injection at 2300 resets window");

    assert!(s.begin_ticket(7, 1, 1, "cf_4", &hash, 35, 2100));
    c.confirm_id = "cf_4".to_string();
    assert!(s.verify_and_consume_ticket(&c, 2701, 2300).is_ok());

    assert!(s.begin_ticket(7, 1, 1, "cf_5", &hash, 35, 3000));
    let mut c_tampered = c.clone();
    c_tampered.confirm_id = "cf_5".to_string();
    c_tampered.line = "click 10 10".to_string();
    assert!(s.verify_and_consume_ticket(&c_tampered, 3500, 0).is_err());

    assert!(s.begin_ticket(7, 1, 1, "cf_6", &hash, 35, 4000));
    let mut c_ep = c.clone();
    c_ep.confirm_id = "cf_6".to_string();
    c_ep.epoch = 2;
    assert!(s.verify_and_consume_ticket(&c_ep, 4500, 0).is_err());

    // Cancel revokes ticket before it is used
    assert!(s.begin_ticket(7, 2, 1, "cf_7", &cmd_sha256("foreground", line, 7, 2, 1, 0, "t1", 3), 35, 5000));
    s.handle_cancel("task", Some(7), 3, 1, &[], &[]);
    assert!(s.confirm_tickets.is_empty(), "epoch bump invalidates pending tickets");

    // Stale ticket cannot be created for cancelled floor
    assert!(!s.begin_ticket(7, 2, 1, "cf_8", &hash, 35, 6000));
}

#[test]
fn ui_input_hold_and_escape_hold_rules() {
    let mut s = SafetyLocal::new("drive", 99999);
    s.ui_input_hold = true;
    let c = cmd("foreground", "drive", "click 10 10", 1, 1, "L1");
    assert!(matches!(
        s.admit_command(&c, Some("L1")),
        Admit::Refuse(r) if r.error.as_deref().unwrap_or("").starts_with("ui_input_hold")
    ));

    s.ui_input_hold = false;
    s.mark_escape_hold();
    assert!(matches!(s.admit_command(&c, Some("L1")), Admit::Refuse(_)));
    // Brain's authoritative task cancel lifts local hold with converged floor
    s.handle_cancel("task", Some(7), 2, 1, &[], &[]);
    assert!(!s.esc_hold);
    let c2 = cmd("foreground", "drive", "click 10 10", 2, 1, "L1");
    assert!(matches!(s.admit_command(&c2, Some("L1")), Admit::Execute));
}

#[test]
fn lease_manager_single_active_mutual_exclusion_and_idempotent_close() {
    let lm = LeaseManager::new();
    let l1 = lm.request(1000, 800, 1, 1, 1, false, false).expect("first lease granted");
    assert!(lm.request(1010, 800, 2, 1, 1, false, false).is_none(), "second concurrent lease refused");

    // close from wrong lease_id does nothing
    assert!(lm.close("L_unknown").is_none());
    assert_eq!(lm.active_id().as_deref(), Some(l1.lease_id.as_str()));

    let closed1 = lm.close(&l1.lease_id).expect("close succeeds");
    assert!(closed1.cancel.load(Ordering::SeqCst));
    assert!(lm.close(&l1.lease_id).is_none(), "second close is a no-op (no double fl.lease.closed)");

    // User holding modifier or IL block refuses lease
    assert!(lm.request(2000, 800, 1, 1, 1, true, false).is_none());
    assert!(lm.request(2000, 800, 1, 1, 1, false, true).is_none());

    // After close, a new lease can be granted
    let l2 = lm.request(3000, 800, 1, 2, 1, false, false).expect("new lease after close");
    assert_ne!(l1.lease_id, l2.lease_id);
}
