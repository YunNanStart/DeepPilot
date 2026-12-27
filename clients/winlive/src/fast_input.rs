//! Ultra-fast SendInput poster (2ms Unicode typing instead of upstream 15ms) with
//! EVENT_TAG tagging, slice-level cancel & user-takeover checks, and thread-safe release ledger.
use std::mem::size_of;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use freefall_client_core::plan::PlannedEvent;
use freefall_windows::keys::{self, Record, EXTRA_INFO};
use freefall_windows::win::monitor;
use windows::Win32::UI::Input::KeyboardAndMouse::{
    GetAsyncKeyState, GetKeyboardLayout, HKL, INPUT, INPUT_0, INPUT_KEYBOARD, INPUT_MOUSE, KEYBD_EVENT_FLAGS, KEYBDINPUT,
    MOUSE_EVENT_FLAGS, MOUSEINPUT, SendInput, VIRTUAL_KEY, VkKeyScanExW,
};
use windows::Win32::UI::WindowsAndMessaging::{
    GetForegroundWindow, GetSystemMetrics, GetWindowThreadProcessId, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN,
    SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN,
};

#[derive(Default)]
pub struct LedgerInner {
    pub held_vks: Vec<u16>,
    pub held_buttons: Vec<u32>, // mouse down flags e.g. 0x0002
}

pub struct InputLedger {
    pub inner: Mutex<LedgerInner>,
    pub last_agent_hid_ms: AtomicU64,
    pub start_instant: Instant,
    pub global_stop: AtomicBool,
}

impl InputLedger {
    pub fn new() -> Self {
        Self {
            inner: Mutex::new(LedgerInner::default()),
            last_agent_hid_ms: AtomicU64::new(0),
            start_instant: Instant::now(),
            global_stop: AtomicBool::new(false),
        }
    }

    pub fn now_ms(&self) -> u64 {
        self.start_instant.elapsed().as_millis() as u64
    }

    pub fn now_s(&self) -> f64 {
        self.start_instant.elapsed().as_secs_f64()
    }

    pub fn note_agent_input(&self) {
        self.last_agent_hid_ms.store(self.now_ms(), Ordering::SeqCst);
    }

    pub fn last_agent_hid_ms_val(&self) -> u64 {
        self.last_agent_hid_ms.load(Ordering::SeqCst)
    }
}

impl Default for InputLedger {
    fn default() -> Self {
        Self::new()
    }
}

pub fn record_to_input(r: &Record) -> Option<INPUT> {
    Some(match *r {
        Record::Mouse { dx, dy, data, flags } => INPUT {
            r#type: INPUT_MOUSE,
            Anonymous: INPUT_0 {
                mi: MOUSEINPUT {
                    dx,
                    dy,
                    mouseData: data as u32,
                    dwFlags: MOUSE_EVENT_FLAGS(flags),
                    time: 0,
                    dwExtraInfo: EXTRA_INFO,
                },
            },
        },
        Record::Key { vk, scan, flags } => INPUT {
            r#type: INPUT_KEYBOARD,
            Anonymous: INPUT_0 {
                ki: KEYBDINPUT {
                    wVk: VIRTUAL_KEY(vk),
                    wScan: scan,
                    dwFlags: KEYBD_EVENT_FLAGS(flags),
                    time: 0,
                    dwExtraInfo: EXTRA_INFO,
                },
            },
        },
        Record::Sleep { .. } => return None,
    })
}

fn send_records(recs: &[Record], ledger: &InputLedger) -> usize {
    let inputs: Vec<INPUT> = recs.iter().filter_map(record_to_input).collect();
    if inputs.is_empty() {
        return recs.len();
    }
    ledger.note_agent_input();
    // SAFETY: slice of fully initialized INPUT records.
    unsafe { SendInput(&inputs, size_of::<INPUT>() as i32) as usize }
}

fn track_records(recs: &[Record], inner: &mut LedgerInner) {
    for r in recs {
        match *r {
            Record::Key { vk, flags, .. } => {
                if vk == 0 {
                    continue; // Unicode KEYEVENTF_UNICODE has wVk=0
                }
                if flags & keys::KEYEVENTF_KEYUP != 0 {
                    inner.held_vks.retain(|v| *v != vk);
                } else if !inner.held_vks.contains(&vk) {
                    inner.held_vks.push(vk);
                }
            }
            Record::Mouse { flags, .. } => {
                for (dn, up) in [(0x0002u32, 0x0004u32), (0x0008, 0x0010), (0x0020, 0x0040)] {
                    if flags & dn != 0 && !inner.held_buttons.contains(&up) {
                        inner.held_buttons.push(up);
                    }
                    if flags & up != 0 {
                        inner.held_buttons.retain(|u| *u != up);
                    }
                }
            }
            Record::Sleep { .. } => {}
        }
    }
}

/// Watchdog-safe independent release of everything the agent may hold (direct SendInput).
pub fn release_everything(ledger: &InputLedger) -> Vec<String> {
    let (vks, btn_ups) = {
        let mut guard = match ledger.inner.lock() {
            Ok(g) => g,
            Err(_) => return vec![],
        };
        let vks = std::mem::take(&mut guard.held_vks);
        let b = std::mem::take(&mut guard.held_buttons);
        (vks, b)
    };
    let mut names: Vec<String> = vks.iter().map(|v| format!("vk_{}", v)).collect();
    names.extend(btn_ups.iter().map(|b| format!("btn_{}", b)));
    let mut recs: Vec<Record> = Vec::new();
    for &vk in vks.iter().rev() {
        recs.push(Record::Key {
            vk,
            scan: 0,
            flags: keys::KEYEVENTF_KEYUP,
        });
    }
    for &up in btn_ups.iter().rev() {
        recs.push(Record::Mouse {
            dx: 0,
            dy: 0,
            data: 0,
            flags: up,
        });
    }
    if !recs.is_empty() {
        send_records(&recs, ledger);
    }
    names
}

pub fn screen_and_layout() -> (keys::VirtualScreen, HKL) {
    unsafe {
        let screen = [
            GetSystemMetrics(SM_XVIRTUALSCREEN),
            GetSystemMetrics(SM_YVIRTUALSCREEN),
            GetSystemMetrics(SM_CXVIRTUALSCREEN),
            GetSystemMetrics(SM_CYVIRTUALSCREEN),
        ];
        let thread = GetWindowThreadProcessId(GetForegroundWindow(), None);
        (screen, GetKeyboardLayout(thread))
    }
}

fn layout_fn(layout: HKL) -> impl Fn(char) -> Option<i16> {
    move |c| {
        let mut units = [0u16; 2];
        (c.encode_utf16(&mut units).len() == 1).then(|| unsafe { VkKeyScanExW(units[0], layout) })
    }
}

pub struct PostReport {
    pub outcome: String, // "executed" | "not_dispatched" | "partial"
    pub typed_chars: u64,
    pub error: Option<String>,
}

/// Check if user physically holds Shift/Ctrl/Alt/Win (excluding agent-held keys).
pub fn user_holding_modifier(ledger: &InputLedger) -> bool {
    let agent_held = ledger.inner.lock().map(|g| g.held_vks.clone()).unwrap_or_default();
    keys::MODIFIER_VKS.iter().any(|vk| {
        !agent_held.contains(vk) && unsafe { GetAsyncKeyState(*vk as i32) } < 0
    })
}

pub fn post_events_fast(
    events: &[PlannedEvent],
    ledger: &InputLedger,
    cancel_fn: &dyn Fn() -> Option<String>,
    user_input_base: u64,
) -> PostReport {
    let (screen, layout) = screen_and_layout();
    let layout_cb = layout_fn(layout);

    // Modifier guard before starting input batch
    if user_holding_modifier(ledger) {
        return PostReport {
            outcome: "not_dispatched".into(),
            typed_chars: 0,
            error: Some("mouse_busy: user holding Shift/Ctrl/Alt/Win".into()),
        };
    }

    let mut typed_chars: u64 = 0;
    let mut posted_any = false;
    let mut motion_deadline = None;
    let moving = events.iter().filter(|e| matches!(e, PlannedEvent::MouseMove { .. })).take(2).count() == 2;

    for ev in events {
        // Per-slice cancellation & user takeover check
        if let Some(reason) = cancel_fn() {
            let released = release_everything(ledger);
            let _ = released;
            return PostReport {
                outcome: if posted_any { "partial".into() } else { "not_dispatched".into() },
                typed_chars,
                error: Some(reason),
            };
        }
        let ucount = monitor::user_input_count();
        if ucount > user_input_base || ucount == u64::MAX {
            release_everything(ledger);
            return PostReport {
                outcome: if posted_any { "partial".into() } else { "not_dispatched".into() },
                typed_chars,
                error: Some("user_takeover: user keyboard/mouse input".into()),
            };
        }

        if let PlannedEvent::Sleep { ms } = ev {
            // A path runs on one clock, not one independent timer per sample.
            // Explicit waits outside motion retain their full requested duration.
            let start = Instant::now();
            let deadline = motion_deadline.unwrap_or(start) + Duration::from_millis(*ms);
            if moving { motion_deadline = Some(deadline); }
            while Instant::now() < deadline {
                if let Some(reason) = cancel_fn() {
                    release_everything(ledger);
                    return PostReport {
                        outcome: if posted_any { "partial".into() } else { "not_dispatched".into() },
                        typed_chars,
                        error: Some(reason),
                    };
                }
                std::thread::sleep(deadline.saturating_duration_since(Instant::now()).min(Duration::from_millis(8)));
            }
            continue;
        }

        if let PlannedEvent::Unicode { text } = ev {
            // Keep cancellation and user takeover checks on every scalar. Yield
            // between small groups instead of sleeping after every character.
            let mut chars = text.chars().peekable();
            while let Some(ch) = chars.next() {
                if let Some(reason) = cancel_fn() {
                    release_everything(ledger);
                    return PostReport {
                        outcome: if posted_any || typed_chars > 0 { "partial".into() } else { "not_dispatched".into() },
                        typed_chars,
                        error: Some(reason),
                    };
                }
                let uc = monitor::user_input_count();
                if uc > user_input_base || uc == u64::MAX {
                    release_everything(ledger);
                    return PostReport {
                        outcome: if posted_any || typed_chars > 0 { "partial".into() } else { "not_dispatched".into() },
                        typed_chars,
                        error: Some("user_takeover: user keyboard/mouse input".into()),
                    };
                }
                let one_ev = [PlannedEvent::Unicode { text: ch.to_string() }];
                let recs = match keys::records_with(&one_ev, screen, &layout_cb) {
                    Ok(r) => r,
                    Err(e) => {
                        release_everything(ledger);
                        return PostReport {
                            outcome: if posted_any || typed_chars > 0 { "partial".into() } else { "not_dispatched".into() },
                            typed_chars,
                            error: Some(format!("input_map: {}", e)),
                        };
                    }
                };
                let expected_inputs = recs.iter().filter(|r| !matches!(r, Record::Sleep { .. })).count();
                let sent = send_records(&recs, ledger);
                if sent < expected_inputs {
                    release_everything(ledger);
                    return PostReport {
                        outcome: if posted_any || typed_chars > 0 { "partial".into() } else { "not_dispatched".into() },
                        typed_chars,
                        error: Some("input_blocked: SendInput blocked (UIPI or higher IL window)".into()),
                    };
                }
                if let Ok(mut g) = ledger.inner.lock() {
                    track_records(&recs, &mut g);
                }
                typed_chars += 1;
                posted_any = true;
                if typed_chars % 8 == 0 && chars.peek().is_some() {
                    std::thread::sleep(Duration::from_millis(1));
                }
            }
            continue;
        }

        let mut recs = match keys::records_with(std::slice::from_ref(ev), screen, &layout_cb) {
            Ok(r) => r,
            Err(e) => {
                release_everything(ledger);
                return PostReport {
                    outcome: if posted_any { "partial".into() } else { "not_dispatched".into() },
                    typed_chars,
                    error: Some(format!("input_map: {}", e)),
                };
            }
        };
        if moving && matches!(ev, PlannedEvent::MouseMove { .. }) {
            for rec in &mut recs {
                if let Record::Mouse { flags, .. } = rec {
                    *flags |= windows::Win32::UI::Input::KeyboardAndMouse::MOUSEEVENTF_MOVE_NOCOALESCE.0;
                }
            }
        }
        let non_sleep = recs.iter().filter(|r| !matches!(r, Record::Sleep { .. })).count();
        if non_sleep > 0 {
            let sent = send_records(&recs, ledger);
            if sent < non_sleep {
                release_everything(ledger);
                return PostReport {
                    outcome: if posted_any { "partial".into() } else { "not_dispatched".into() },
                    typed_chars,
                    error: Some("input_blocked: SendInput blocked (UIPI or higher IL window)".into()),
                };
            }
            if let Ok(mut g) = ledger.inner.lock() {
                track_records(&recs, &mut g);
            }
            crate::ai_cursor::notify_planned_event(ev);
            posted_any = true;
        }
    }

    PostReport {
        outcome: "executed".into(),
        typed_chars,
        error: None,
    }
}
