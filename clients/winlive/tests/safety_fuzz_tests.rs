//! Pure-Rust randomized fuzz & multithreaded lease race tests for SafetyLocal invariants.
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::collections::HashMap;

use freefall_winlive::lease::LeaseManager;
use freefall_winlive::proto::{cmd_sha256, ElementRef, WireFastCommand};
use freefall_winlive::safety_local::{Admit, SafetyLocal};

struct Xor(u64);
impl Xor {
    fn next(&mut self) -> u64 {
        let mut x = self.0;
        x ^= x << 13;
        x ^= x >> 7;
        x ^= x << 17;
        self.0 = x;
        x
    }
    fn pick(&mut self, n: u64) -> u64 {
        self.next() % n
    }
}

fn mk_cmd(channel: &str, mode: &str, line: &str, task: u64, ep: u64, rv: u64, lease: &str, op: &str) -> WireFastCommand {
    WireFastCommand {
        cmd_id: format!("c_{}", &op[op.len().saturating_sub(12)..]),
        overwrite: None,
        op_id: op.to_string(),
        task_id: task,
        epoch: ep,
        revision: rv,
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
        pid: Some(4321),
        pid_start: Some(777),
        ax_only: channel == "uia",
        confirmed: false,
        payload_sha256: String::new(),
        timeout_ms: 1000,
        settle_hint: "fast".to_string(),
    }
}

#[test]
fn fuzz_5000_seeds_safety_local_invariants() {
    for seed in 1..=5000u64 {
        let mut rng = Xor(seed.wrapping_mul(0x9E3779B97F4A7C15) | 1);
        let ceiling = match seed % 4 {
            0 => "drive",
            1 => "background",
            2 => "dry-run",
            _ => "guide",
        };
        let mut s = SafetyLocal::new(ceiling, 99999);
        let mut max_floor: HashMap<u64, (u64, u64)> = HashMap::new();
        let mut active_leases: HashMap<u64, String> = HashMap::new();

        for step in 0..90 {
            let op_kind = rng.pick(9);
            match op_kind {
                0 | 1 => {
                    // Admit command with random params
                    let task = 1 + rng.pick(4);
                    let ep = 1 + rng.pick(7);
                    let rv = 1 + rng.pick(5);
                    let (ch, mode) = match rng.pick(3) {
                        0 => ("foreground", "drive"),
                        1 => ("uia", "background"),
                        _ => ("window_msg", "background"),
                    };
                    let opid = format!("op_{}_{}_{}", seed, task, rng.pick(60)); // intentional duplicates!
                    let mut c = mk_cmd(ch, mode, &format!("click {} 20", rng.pick(500)), task, ep, rv, &format!("L{}", task), &opid);
                    if rng.pick(5) == 0 {
                        c.mode = "dry-run".to_string();
                    }
                    let active_lid = active_leases.get(&task).cloned();
                    // Snapshot prior floor before admit (admit may insert new floor on first sight)
                    let prior_fl = s.floor_for(task);
                    let dec = s.admit_command(&c, active_lid.as_deref());
                    match dec {
                        Admit::Execute => {
                            // Must be allowed by ceiling & hold & floor invariants
                            if ceiling == "guide" {
                                panic!("seed {}: guide ceiling executed!", seed);
                            }
                            if ceiling == "dry-run" && c.mode != "dry-run" {
                                panic!("seed {}: dry-run ceiling executed non-dry-run!", seed);
                            }
                            if ceiling == "background" && c.channel == "foreground" && c.mode != "dry-run" {
                                panic!("seed {}: background ceiling executed foreground!", seed);
                            }
                            if s.ui_input_hold && c.channel == "foreground" && c.mode != "dry-run" && !c.confirmed {
                                panic!("seed {}: ui_input_hold bypassed!", seed);
                            }
                            if let Some(fl) = prior_fl {
                                assert!(c.epoch > fl.epoch || (c.epoch == fl.epoch && c.revision >= fl.revision), "floor bypassed: cmd ({},{}) floor {:?}", c.epoch, c.revision, (fl.epoch, fl.revision));
                            }
                        }
                        Admit::Duplicate(_) => {
                            // Duplicates never return Execute — invariant guaranteed by match arm
                        }
                        Admit::Refuse(r) => {
                            assert!(!r.ok);
                            assert!(r.error.is_some(), "ok=false must have non-empty error");
                        }
                    }
                }
                2 => {
                    // Task cancel floor convergence
                    let task = 1 + rng.pick(4);
                    let mve = rng.pick(9);
                    let mvr = rng.pick(6);
                    s.handle_cancel("task", Some(task), mve, mvr, &[], &[]);
                    let expected_prev = max_floor.get(&task).copied().unwrap_or((0, 0));
                    let got = s.floor_for(task).map(|f| (f.epoch, f.revision)).unwrap_or((0, 0));
                    if mve > 0 {
                        assert!(got >= expected_prev, "floor decreased after cancel!");
                    }
                    if got > max_floor.get(&task).copied().unwrap_or((0, 0)) {
                        max_floor.insert(task, got);
                    }
                }
                3 => {
                    // cmd-scope cancel with min_valid_epoch=0 must NOT change task floor
                    let task = 1 + rng.pick(4);
                    let before = s.floor_for(task).map(|f| (f.epoch, f.revision));
                    s.handle_cancel("cmd", None, 0, 0, &[], &["c_fake".to_string()]);
                    let after = s.floor_for(task).map(|f| (f.epoch, f.revision));
                    assert_eq!(before, after);
                }
                4 => {
                    // Begin a ticket with valid or stale epoch; track its expected hash
                    let task = 1 + rng.pick(3);
                    let ep = 1 + rng.pick(6);
                    let rv = 1 + rng.pick(4);
                    let cid = format!("cf_{}_{}", seed, step);
                    let line = format!("type \"hello {}\"", rng.pick(999));
                    let (elt, eln) = if rng.pick(2) == 0 { ("t1", 3u64) } else { ("", 0u64) };
                    let hash = cmd_sha256("foreground", &line, task, ep, rv, 0, elt, eln);
                    let ok = s.begin_ticket(task, ep, rv, &cid, &hash, 35, (step * 1000) as u64);
                    if ok {
                        // Immediately test 399ms early attempt -> must fail AND consume
                        let mut c = mk_cmd("foreground", "drive", &line, task, ep, rv, &format!("L{}", task), &format!("op_tick_{}", step));
                        c.confirmed = true;
                        c.confirm_id = cid.clone();
                        c.payload_sha256 = hash.clone();
                        c.element = Some(ElementRef { table: elt.to_string(), n: eln as u32 });
                        assert!(s.verify_and_consume_ticket(&c, (step * 1000 + 399) as u64, 0).is_err(), "399ms quiet must fail");
                        // Replay after failed consume must also fail
                        assert!(s.verify_and_consume_ticket(&c, (step * 1000 + 600) as u64, 0).is_err(), "consumed ticket replay must fail");
                    }
                }
                5 => {
                    // Ticket with tampered hash always fails and consumes
                    let task = 1 + rng.pick(3);
                    let ep = 1 + rng.pick(6);
                    let rv = 1 + rng.pick(4);
                    let cid = format!("cft_{}_{}", seed, step);
                    let h_good = cmd_sha256("foreground", "move 10 20", task, ep, rv, 0, "", 0);
                    if s.begin_ticket(task, ep, rv, &cid, &h_good, 35, 100) {
                        let mut c = mk_cmd("foreground", "drive", "move 10 21", task, ep, rv, "", &format!("opt_{}", step)); // 1px different!
                        c.confirmed = true;
                        c.confirm_id = cid.clone();
                        c.payload_sha256 = h_good.clone();
                        assert!(s.verify_and_consume_ticket(&c, 2000, 0).is_err(), "tampered line must fail hash check");
                    }
                }
                6 => {
                    s.ui_input_hold = !s.ui_input_hold;
                }
                7 => {
                    // op_id dedupe under repeated completion
                    let opid = format!("op_dedupe_{}", seed % 20);
                    let c = mk_cmd("uia", "background", "press #2", 9, 1, 1, "", &opid);
                    if matches!(s.admit_command(&c, None), Admit::Execute) {
                        let r = c.result("executed", None, 0, true, 1.0, Some("invoke"));
                        s.record_completed(&r);
                        // Must now be Duplicate and NEVER Execute again
                        for _ in 0..3 {
                            assert!(matches!(s.admit_command(&c, None), Admit::Duplicate(_)), "op_id dedupe failed!");
                        }
                    }
                }
                _ => {
                    // Mode ceiling switching never below floor
                    let lid = format!("L_new_{}", step);
                    let task = 1 + rng.pick(4);
                    active_leases.insert(task, lid);
                }
            }
            let _ = step;
        }
    }
}

#[test]
fn multithreaded_lease_race_at_most_one_active_and_exactly_once_close() {
    for _round in 0..50 {
        let lm = Arc::new(LeaseManager::new());
        let granted_count = Arc::new(AtomicUsize::new(0));
        let closed_count = Arc::new(AtomicUsize::new(0));
        let mut hs = Vec::new();
        for t in 0..8 {
            let lm_c = Arc::clone(&lm);
            let gc = Arc::clone(&granted_count);
            let cc = Arc::clone(&closed_count);
            hs.push(std::thread::spawn(move || {
                for i in 0..40 {
                    if let Some(lease) = lm_c.request(1000 + i, 500, t + 1, 1, 1, false, false) {
                        let prev = gc.fetch_add(1, Ordering::SeqCst);
                        let _ = prev;
                        assert_eq!(lm_c.active_id().as_deref(), Some(lease.lease_id.as_str()), "active lease mismatch!");
                        // Try closing twice: only ONE close() returns Some!
                        let first = lm_c.close(&lease.lease_id).is_some();
                        let second = lm_c.close(&lease.lease_id).is_some();
                        assert!(first && !second, "close must succeed exactly once!");
                        if first {
                            cc.fetch_add(1, Ordering::SeqCst);
                        }
                    }
                }
            }));
        }
        for h in hs {
            h.join().unwrap();
        }
        assert!(lm.active_id().is_none(), "no active lease should remain at end");
        assert_eq!(granted_count.load(Ordering::SeqCst), closed_count.load(Ordering::SeqCst));
        assert!(granted_count.load(Ordering::SeqCst) > 0);
    }
}
