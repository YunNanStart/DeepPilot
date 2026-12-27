//! FastLane WebSocket client orchestrator for Windows (`freefall-winlive`).
use std::collections::{HashMap, HashSet, VecDeque};
use std::net::{SocketAddr, TcpStream, ToSocketAddrs};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Condvar, Mutex, OnceLock};
use std::time::{Duration, Instant};

use freefall_client_core::backend::Capture;
use freefall_client_core::lines::{self, Line};
use freefall_client_core::plan::{needs_mapping, plan, plan_unmapped, Mapping};
use freefall_client_core::privacy::{CapturePlan, TargetBinding};
use freefall_client_core::safety::{Decision, InputArbiter, UserEvent};
use freefall_windows::win::{self, capture::WinCapture, monitor};
use serde_json::{json, Value};
use tungstenite::Message;
use windows::Win32::Foundation::POINT;
use windows::Win32::UI::Input::KeyboardAndMouse::GetAsyncKeyState;
use windows::Win32::UI::Shell::ShellExecuteW;
use windows::Win32::UI::WindowsAndMessaging::{
    GetCursorPos, GetForegroundWindow, GetWindowTextLengthW, GetWindowTextW, SW_SHOWNORMAL,
};

use crate::background_msg::run_window_msg;
use crate::confirm_ui::{push_hud_status, spawn_confirm_dialog, start_top_hud, ConfirmUiShared, HudShared};
use crate::fast_input::{post_events_fast, release_everything, user_holding_modifier, InputLedger};
use crate::lease::LeaseManager;
use crate::proto::{
    make_envelope, owner_proof_hex, pack_media_header, unique_id, unix_secs, ElementRef, RawEnvelope,
    WireFastCommand, FASTLANE_PATH, KIND_SCREEN, OWNER_APP_DOMAIN,
};
use crate::safety_local::{Admit, SafetyLocal};
use crate::uia_exec::{UiaEngine, SharedTableCache};
use crate::{overlay, vk, watchdog};

// ---------------------------------------------------------------------------
// Loopback-only WebSocket wrapper (path /fastlane/v1/session, so we use tungstenite directly)
// ---------------------------------------------------------------------------

struct LoopWs {
    ws: tungstenite::WebSocket<TcpStream>,
    pub close_reason: String,
}

impl LoopWs {
    fn connect(url: &str) -> Result<Self, String> {
        let rest = url.strip_prefix("ws://").ok_or("only ws:// loopback URLs supported")?;
        let (authority, path) = match rest.split_once('/') {
            Some((a, p)) => (a, format!("/{}", p)),
            None => (rest, FASTLANE_PATH.to_string()),
        };
        if authority.contains('@') {
            return Err("credentials in URL not allowed".into());
        }
        if path != FASTLANE_PATH {
            return Err(format!("expected {} path, got {}", FASTLANE_PATH, path));
        }
        let addr: SocketAddr = authority
            .to_socket_addrs()
            .map_err(|e| format!("bad address {}: {}", authority, e))?
            .next()
            .ok_or("no address resolved")?;
        if !addr.ip().is_loopback() {
            return Err("refusing non-loopback brain URL".into());
        }
        let tcp = TcpStream::connect_timeout(&addr, Duration::from_secs(5)).map_err(|e| format!("connect failed: {}", e))?;
        tcp.set_nodelay(true).ok();
        tcp.set_read_timeout(Some(Duration::from_secs(6))).ok();
        tcp.set_write_timeout(Some(Duration::from_secs(10))).ok();
        let (ws, _resp) = tungstenite::client::client(url, tcp).map_err(|e| format!("WS handshake failed: {}", e))?;
        ws.get_ref().set_read_timeout(Some(Duration::from_millis(3))).ok();
        Ok(Self {
            ws,
            close_reason: String::new(),
        })
    }

    fn send_text(&mut self, s: String) -> Result<(), String> {
        self.ws.send(Message::text(s)).map_err(|e| format!("send text: {}", e))
    }

    fn send_bin(&mut self, b: Vec<u8>) -> Result<(), String> {
        self.ws.send(Message::binary(b)).map_err(|e| format!("send bin: {}", e))
    }

    fn flush(&mut self) {
        let _ = self.ws.flush();
    }

    /// Returns Ok(None) when no message within socket read timeout.
    fn recv(&mut self) -> Result<Option<Message>, String> {
        match self.ws.read() {
            Ok(Message::Text(t)) => Ok(Some(Message::Text(t))),
            Ok(Message::Binary(b)) => Ok(Some(Message::Binary(b))),
            Ok(Message::Close(frame)) => {
                if let Some(f) = frame {
                    self.close_reason = format!("{} {}", f.code, f.reason);
                } else {
                    self.close_reason = "close frame".to_string();
                }
                Ok(None)
            }
            Ok(_) => {
                // Ping/pong: tungstenite queues pong; flush so peer gets it promptly.
                self.flush();
                Ok(None)
            }
            Err(tungstenite::Error::Io(e))
                if matches!(
                    e.kind(),
                    std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut | std::io::ErrorKind::Interrupted
                ) =>
            {
                Ok(None)
            }
            Err(tungstenite::Error::ConnectionClosed | tungstenite::Error::AlreadyClosed) => {
                if self.close_reason.is_empty() {
                    self.close_reason = "connection closed".into();
                }
                Ok(None)
            }
            Err(e) => Err(format!("ws read: {}", e)),
        }
    }

}

// ---------------------------------------------------------------------------
// Shared helpers & registries
// ---------------------------------------------------------------------------

pub enum OutMsg {
    Text(String),
    Binary(Vec<u8>),
}

struct WorkQueue<T> {
    q: Mutex<VecDeque<T>>,
    cv: Condvar,
}

impl<T> WorkQueue<T> {
    fn new() -> Arc<Self> {
        Arc::new(Self {
            q: Mutex::new(VecDeque::new()),
            cv: Condvar::new(),
        })
    }

    fn push(&self, item: T) {
        if let Ok(mut g) = self.q.lock() {
            g.push_back(item);
            self.cv.notify_one();
        }
    }

    fn pop_timeout(&self, timeout: Duration) -> Option<T> {
        let mut g = self.q.lock().ok()?;
        loop {
            if let Some(v) = g.pop_front() {
                return Some(v);
            }
            let (next, res) = self.cv.wait_timeout(g, timeout).ok()?;
            g = next;
            if res.timed_out() && g.is_empty() {
                return None;
            }
        }
    }
}

struct ActiveJob {
    task_id: u64,
    epoch: u64,
    cancel: Arc<AtomicBool>,
    is_foreground: bool,
    lease_id: String,
}

#[derive(Default)]
struct JobRegistry {
    active: HashMap<String, ActiveJob>,
    pre_cancelled: HashSet<String>,
}

struct FrameGeomInner {
    by_seq: HashMap<(u64, u64), Mapping>,
    order: VecDeque<(u64, u64)>,
    latest: HashMap<u64, (u32, Mapping)>,
}

struct FrameGeomCache {
    inner: Mutex<FrameGeomInner>,
}

impl FrameGeomCache {
    fn new() -> Self {
        Self {
            inner: Mutex::new(FrameGeomInner {
                by_seq: HashMap::new(),
                order: VecDeque::new(),
                latest: HashMap::new(),
            }),
        }
    }

    fn record(&self, view_key: u64, seq: u32, m: Mapping) {
        if let Ok(mut g) = self.inner.lock() {
            let key = (view_key, seq as u64);
            if !g.by_seq.contains_key(&key) {
                g.order.push_back(key);
            }
            g.by_seq.insert(key, m);
            g.latest.insert(view_key, (seq, m));
            while g.order.len() > 512 {
                if let Some(old) = g.order.pop_front() {
                    g.by_seq.remove(&old);
                }
            }
        }
    }

    fn mapping_for(&self, view_key: u64, frame_seq: u64) -> Option<Mapping> {
        let g = self.inner.lock().ok()?;
        if frame_seq > 0 {
            if let Some(m) = g.by_seq.get(&(view_key, frame_seq)) {
                return Some(*m);
            }
        }
        g.latest.get(&view_key).map(|(_, m)| *m)
    }

    fn latest_geom(&self, view_key: u64) -> Option<(u32, Mapping)> {
        self.inner.lock().ok()?.latest.get(&view_key).copied()
    }
}

struct Shared {
    mode_ceiling: String,
    session_id: Mutex<String>,
    out_tx: std::sync::mpsc::Sender<OutMsg>,
    safety: Mutex<SafetyLocal>,
    lease_mgr: LeaseManager,
    jobs: Mutex<JobRegistry>,
    frame_cache: FrameGeomCache,
    capture_request: std::sync::mpsc::SyncSender<()>,
    ax_tx: std::sync::mpsc::Sender<AxEvent>,
    ax_refresh_pending: AtomicBool,
    tables: Arc<SharedTableCache>,
    ledger: Arc<InputLedger>,
    protected_hwnds: Arc<Mutex<HashSet<isize>>>,
    open_dialogs: Arc<AtomicUsize>,
    withdrawn: Arc<Mutex<HashMap<String, bool>>>,
    hud: Arc<Mutex<HudShared>>,
    audio_seq: std::sync::atomic::AtomicU64,
    running: AtomicBool,
}

fn send_json(sh: &Shared, type_: &str, data: Value) {
    let sid = sh.session_id.lock().map(|s| s.clone()).unwrap_or_default();
    let session = if sid.is_empty() { None } else { Some(sid.as_str()) };
    let env = make_envelope(type_, data, session);
    if let Ok(raw) = serde_json::to_string(&env) {
        let _ = sh.out_tx.send(OutMsg::Text(raw));
    }
}

fn send_results(sh: &Shared, results: Vec<crate::proto::FastCommandResult>) {
    let arr: Vec<Value> = results.into_iter().map(|r| serde_json::to_value(r).unwrap_or(json!({}))).collect();
    send_json(sh, "computer.command.results", json!({"results": arr}));
}

fn close_and_notify_lease(sh: &Shared, lease_id: &str, reason: &str) {
    if lease_id.is_empty() {
        return;
    }
    if let Some(l) = sh.lease_mgr.close(lease_id) {
        if !l.closed_sent.swap(true, Ordering::SeqCst) {
            send_json(sh, "fl.lease.closed", json!({"lease_id": lease_id, "reason": reason.chars().take(180).collect::<String>()}));
        }
    }
}

fn active_focus_pair() -> (u32, isize) {
    unsafe {
        use std::mem::size_of;
        use windows::Win32::UI::WindowsAndMessaging::{GetGUIThreadInfo, GetWindowThreadProcessId, GUITHREADINFO};
        let fg = GetForegroundWindow();
        let tid = GetWindowThreadProcessId(fg, None);
        let mut gui = GUITHREADINFO {
            cbSize: size_of::<GUITHREADINFO>() as u32,
            ..Default::default()
        };
        if GetGUIThreadInfo(tid, &mut gui).is_ok() {
            let h = if gui.hwndFocus.0 as isize != 0 { gui.hwndFocus } else { fg };
            if h.0 as isize != 0 {
                let pid = freefall_windows::win::probe::pid_of(h);
                return (pid, h.0 as isize);
            }
        }
        let fpid = freefall_windows::win::probe::pid_of(fg);
        (fpid, fg.0 as isize)
    }
}

fn foreground_info() -> Option<(isize, u32, u64, String)> {
    unsafe {
        let h = GetForegroundWindow();
        let raw = h.0 as isize;
        if raw == 0 {
            return None;
        }
        let n = GetWindowTextLengthW(h);
        let mut buf = vec![0u16; (n + 2).max(8) as usize];
        let got = GetWindowTextW(h, &mut buf);
        let title = String::from_utf16_lossy(&buf[..got.max(0) as usize]);
        // Store apps: resolve inner app PID via owner_of so UIA trees match element process IDs.
        let (owner_pid, owner_hwnd) = freefall_windows::win::probe::owner_of(h);
        let pid = if owner_pid != 0 {
            owner_pid
        } else {
            freefall_windows::win::probe::pid_of(h)
        };
        if pid == 0 {
            return None;
        }
        let st = freefall_windows::win::probe::start_time(pid)?;
        let hwnd_out = if owner_hwnd != 0 { owner_hwnd } else { raw };
        Some((hwnd_out, pid, st, title.chars().take(200).collect()))
    }
}

fn open_target(target: &str) -> Result<(), String> {
    let trimmed = target.trim().trim_matches('"').to_string();
    if trimmed.is_empty() {
        return Err("bad_command: empty open target".into());
    }
    let expanded = if let Some(rest) = trimmed.strip_prefix("~/") {
        let home = std::env::var("USERPROFILE").unwrap_or_else(|_| r"C:\Users".into());
        format!("{}\\{}", home, rest.replace('/', "\\"))
    } else {
        trimmed.clone()
    };
    let low = expanded.to_ascii_lowercase();
    let mapped = match low.as_str() {
        "notepad" | "notepad.exe" | "记事本" => "notepad.exe".to_string(),
        "calc" | "calc.exe" | "calculator" | "计算器" => "calc.exe".to_string(),
        "mspaint" | "paint" | "画图" => "mspaint.exe".to_string(),
        "explorer" | "explorer.exe" | "资源管理器" | "文件管理器" => "explorer.exe".to_string(),
        "msedge" | "msedge.exe" | "edge" | "浏览器" | "微软浏览器" => "msedge.exe".to_string(),
        "chrome" | "chrome.exe" | "谷歌浏览器" | "谷歌" => "chrome.exe".to_string(),
        _ => expanded,
    };
    let wtarget: Vec<u16> = mapped.encode_utf16().chain(Some(0)).collect();
    let verb: Vec<u16> = "open".encode_utf16().chain(Some(0)).collect();
    let r = unsafe {
        ShellExecuteW(
            None,
            windows::core::PCWSTR(verb.as_ptr()),
            windows::core::PCWSTR(wtarget.as_ptr()),
            windows::core::PCWSTR::null(),
            windows::core::PCWSTR::null(),
            SW_SHOWNORMAL,
        )
    };
    if (r.0 as isize) > 32 {
        Ok(())
    } else {
        Err(format!("open_failed: ShellExecuteW returned {}", r.0 as isize))
    }
}

fn make_cancel_closure<'a>(
    job_cancel: &'a Arc<AtomicBool>,
    lease_cancel: Option<&'a Arc<AtomicBool>>,
    sh: &'a Shared,
    is_confirmed: bool,
) -> impl Fn() -> Option<String> + 'a {
    let lease_flag = lease_cancel.cloned();
    move || {
        if job_cancel.load(Ordering::SeqCst) {
            return Some("not_dispatched: cancelled".to_string());
        }
        if let Some(lf) = &lease_flag {
            if lf.load(Ordering::SeqCst) {
                return Some("not_dispatched: foreground lease cancelled".to_string());
            }
        }
        if !is_confirmed && sh.open_dialogs.load(Ordering::SeqCst) > 0 {
            return Some("ui_input_hold: confirmation dialog open".to_string());
        }
        None
    }
}

fn plan_for_line(sh: &Shared, cmd: &WireFastCommand, parsed: &Line) -> Result<Vec<freefall_client_core::plan::PlannedEvent>, String> {
    if needs_mapping(parsed) {
        let m = sh
            .frame_cache
            .mapping_for(cmd.view_key, cmd.frame_seq)
            .ok_or("no_frame_mapping: screenshot mapping for this view/frame is unavailable")?;
        plan(parsed, &m)
    } else {
        plan_unmapped(parsed)
    }
}

/// Parse `drag x1 y1 x2 y2 ... xn yn` with >= 4 numbers (even count) -> frame-pixel waypoints for smooth pen drag.
fn parse_multipoint_drag(line: &str) -> Option<Vec<(f64, f64)>> {
    let mut toks = line.split_whitespace();
    let verb = toks.next()?.to_ascii_lowercase();
    if !matches!(verb.as_str(), "drag" | "pdrag") { return None; }
    let mut nums: Vec<f64> = Vec::new();
    for tok in toks {
        if let Ok(v) = tok.parse::<f64>() {
            if !v.is_finite() { return None; }
            nums.push(v);
        } else {
            return None; // e.g. options/modifiers -> let upstream handle
        }
    }
    if nums.len() < 4 || nums.len() % 2 != 0 || nums.len() > 160 {
        return None;
    }
    let pts: Vec<(f64, f64)> = nums.chunks(2).map(|c| (c[0], c[1])).collect();
    // Two-point drag uses the strict upstream parser and frame binding.
    if verb == "drag" && pts.len() == 2 { return None; }
    Some(pts)
}

/// Execute smooth continuous mouse drag through multiple waypoints inside ONE command & ONE lease.
/// MouseDown and MouseUp always happen inside this single post_events_fast batch (never leave button stuck).
fn execute_smooth_drag(
    sh: &Shared,
    cmd: &WireFastCommand,
    pts_frame: &[(f64, f64)],
    job_cancel: &Arc<AtomicBool>,
) -> (String, Option<String>, u64, Option<String>) {
    let lease = sh.lease_mgr.get(&cmd.lease_id);
    let cancel_fn = make_cancel_closure(job_cancel, lease.as_ref().map(|l| &l.cancel), sh, cmd.confirmed);
    if let Some(reason) = cancel_fn() {
        return ("not_dispatched".into(), Some(reason), 0, None);
    }

    // Map frame pixels to global coordinates using current frame mapping (fallback to region/screen ratio)
    let cur_map: Option<Mapping> = sh.frame_cache.mapping_for(cmd.view_key, cmd.frame_seq)
        .or_else(|| sh.frame_cache.latest_geom(cmd.view_key).map(|(_s, m)| m));
    let map_pt = |px: f64, py: f64| -> Option<(f64, f64)> {
        let m = cur_map?;
        let fw = m.frame[0].max(1) as i64;
        let fh = m.frame[1].max(1) as i64;
        let ix = (px.round() as i64).clamp(0, fw - 1);
        let iy = (py.round() as i64).clamp(0, fh - 1);
        m.to_global(ix, iy).ok()
    };

    static LOG_MAP_ONCE: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);
    if !LOG_MAP_ONCE.swap(true, std::sync::atomic::Ordering::Relaxed) {
        if let Some(m) = cur_map {
            eprintln!("[smooth_drag] mapping region={:?} frame={:?} cmd_fs={}", m.region, m.frame, cmd.frame_seq);
        }
    }
    let mut gpts: Vec<(f64, f64)> = Vec::new();
    for &(px, py) in pts_frame {
        match map_pt(px, py) {
            Some(g) => gpts.push(g),
            None => return ("not_dispatched".into(), Some("no_frame_mapping: smooth drag frame unavailable".into()), 0, None),
        }
    }
    if gpts.len() < 2 {
        return ("not_dispatched".into(), Some("bad_command: drag needs >=2 points".into()), 0, None);
    }

    let events = crate::motion::drag(&gpts);
    let uc = monitor::user_input_count();
    let rep = post_events_fast(&events, &sh.ledger, &cancel_fn, uc);
    if let Some(e) = &rep.error {
        if e.starts_with("user_takeover") {
            emit_takeover_nack(sh, &[cmd.cmd_id.clone()], "foreground");
        } else if e.starts_with("input_blocked") {
            emit_permission_nack(sh, &cmd.cmd_id);
        }
    }
    (rep.outcome, rep.error, 0, Some("smooth-drag".into()))
}

fn execute_foreground(
    cmd: &WireFastCommand,
    parsed: &Line,
    job_cancel: &Arc<AtomicBool>,
    sh: &Arc<Shared>,
    uia_fg: &mut UiaEngine,
) -> (String, Option<String>, u64, Option<String>) {
    // Returns (outcome, error, typed_chars, via)
    let lease_cancel = sh.lease_mgr.get(&cmd.lease_id).map(|l| l.cancel);
    if let Some(lc) = &lease_cancel {
        if lc.load(Ordering::SeqCst) {
            return ("not_dispatched".into(), Some("not_dispatched: lease already cancelled".into()), 0, None);
        }
    }
    let cancel_fn = make_cancel_closure(job_cancel, lease_cancel.as_ref(), sh, cmd.confirmed);
    if let Some(reason) = cancel_fn() {
        return ("not_dispatched".into(), Some(reason), 0, None);
    }

    match parsed {
        Line::Open { target } => match open_target(target) {
            Ok(()) => ("executed".into(), None, 0, Some("shell-open".into())),
            Err(e) => ("not_dispatched".into(), Some(e), 0, None),
        },
        Line::PressElement { .. } | Line::TypeElement { .. } | Line::FocusElement { .. } => {
            use freefall_client_core::lines::Button;
            use freefall_client_core::plan::PlannedEvent;
            use windows::Win32::UI::WindowsAndMessaging::{GetAncestor, WindowFromPoint, GA_ROOT};

            let Some(el_ref) = &cmd.element else {
                return ("not_dispatched".into(), Some("bad_command: element line without element ref".into()), 0, None);
            };
            let Some(ct) = sh.tables.get(&el_ref.table) else {
                return ("not_dispatched".into(), Some("stale_target: element table not cached".into()), 0, None);
            };
            let (el_pid, el_ps) = ct.binding_for(el_ref.n);
            if el_pid == std::process::id() || (cmd.pid.is_some() && cmd.pid != Some(el_pid)) {
                return ("not_dispatched".into(), Some("off_target_element: element process mismatch".into()), 0, None);
            }
            let Some(cel) = ct.elements.iter().find(|e| e.n == Some(el_ref.n)) else {
                return ("not_dispatched".into(), Some("stale_target: element id missing in table".into()), 0, None);
            };
            let text_to_type = match parsed {
                Line::TypeElement { n, text } if *n == el_ref.n => {
                    if cel.role == "password" {
                        return ("not_dispatched".into(), Some("password_manual_only: password field never typed".into()), 0, None);
                    }
                    Some(text.clone())
                }
                Line::TypeElement { .. } => {
                    return ("not_dispatched".into(), Some("bad_command: element id differs from table ref".into()), 0, None);
                }
                _ => None,
            };

            // Compute element centre in global physical pixels using CachedTable mapping
            let map = Mapping { region: ct.region, frame: ct.frame };
            let px = cel.x + cel.w / 2;
            let py = cel.y + cel.h / 2;
            let Ok((gx, gy)) = map.to_global(px, py) else {
                return ("not_dispatched".into(), Some("no_frame_mapping: element centre outside frame".into()), 0, None);
            };
            // Verify point currently belongs to target process before physical click
            let sx = gx.floor() as i32;
            let sy = gy.floor() as i32;
            let owned = unsafe {
                let h = WindowFromPoint(POINT { x: sx, y: sy });
                if h.0 as isize == 0 {
                    false
                } else {
                    let root = GetAncestor(h, GA_ROOT);
                    let top = if root.0 as isize != 0 { root } else { h };
                    let p = freefall_windows::win::probe::pid_of(top);
                    p == el_pid && freefall_windows::win::probe::start_time(p) == Some(el_ps)
                }
            };
            if !owned {
                return ("not_dispatched".into(), Some("off_target_window: element point is covered by another window".into()), 0, None);
            }

            let click_ev = vec![
                PlannedEvent::MouseMove { x: gx, y: gy },
                PlannedEvent::MouseDown { button: Button::Left },
                PlannedEvent::MouseUp { button: Button::Left },
                // Only typing depends on the focus transition. A plain click
                // already has post-action capture and settle in the coordinator.
                PlannedEvent::Sleep { ms: if text_to_type.is_some() { 35 } else { 0 } },
            ];
            let uc0 = monitor::user_input_count();
            let crep = post_events_fast(&click_ev, &sh.ledger, &cancel_fn, uc0);
            if crep.outcome != "executed" {
                return (crep.outcome, crep.error, crep.typed_chars, Some("sendinput-fast".into()));
            }

            if let Some(text) = text_to_type {
                let binding = TargetBinding { pid: el_pid, start_time: el_ps };
                if uia_fg.focus_is_password(binding, ct.region, ct.frame) {
                    return ("not_dispatched".into(), Some("password_manual_only: focused field is password after click".into()), 0, None);
                }
                if cmd.overwrite.unwrap_or(false) {
                    // Ctrl+A select existing content before typing so overwrite replaces rather than appends
                    let ca_ev = plan_unmapped(&lines::parse("press ctrl+a").unwrap_or_else(|_| Line::Type { text: String::new() })).unwrap_or_default();
                    let uc_ca = monitor::user_input_count();
                    let _ = post_events_fast(&ca_ev, &sh.ledger, &cancel_fn, uc_ca);
                    std::thread::sleep(Duration::from_millis(20));
                }
                let ev = vec![PlannedEvent::Unicode { text }];
                let uc = monitor::user_input_count();
                let rep = post_events_fast(&ev, &sh.ledger, &cancel_fn, uc);
                (rep.outcome, rep.error, rep.typed_chars, Some("fg-click+sendinput".into()))
            } else {
                ("executed".into(), None, 0, Some("fg-el-click".into()))
            }
        }
        Line::Type { .. } => {
            // Bare typing: verify foreground focus is NOT a password field via UIA
            let fg_target = foreground_info().and_then(|(_, pid, st, _)| {
                let m = sh.frame_cache.mapping_for(cmd.view_key, cmd.frame_seq);
                m.map(|mm| (TargetBinding { pid, start_time: st }, mm.region, mm.frame))
            });
            if let Some((binding, region, frame_wh)) = fg_target {
                if uia_fg.focus_is_password(binding, region, frame_wh) {
                    return (
                        "not_dispatched".into(),
                        Some("password_manual_only: focused password field must be typed by the user".into()),
                        0,
                        None,
                    );
                }
            }
            match plan_for_line(sh, cmd, parsed) {
                Ok(events) => {
                    let uc = monitor::user_input_count();
                    let rep = post_events_fast(&events, &sh.ledger, &cancel_fn, uc);
                    if let Some(e) = &rep.error {
                        if e.starts_with("user_takeover") {
                            emit_takeover_nack(sh, &[cmd.cmd_id.clone()], "foreground");
                        } else if e.starts_with("input_blocked") {
                            emit_permission_nack(sh, &cmd.cmd_id);
                        }
                    }
                    (rep.outcome, rep.error, rep.typed_chars, Some("sendinput-fast".into()))
                }
                Err(e) => ("not_dispatched".into(), Some(e), 0, None),
            }
        }
        _ => match plan_for_line(sh, cmd, parsed) {
            Ok(events) => {
                use freefall_client_core::plan::PlannedEvent::MouseMove;
                let uc = monitor::user_input_count();
                let events = match (parsed, events.as_slice()) {
                    (Line::Drag { .. }, [MouseMove { x, y }, _, MouseMove { x: x2, y: y2 }, _]) =>
                        crate::motion::drag(&[(*x, *y), (*x2, *y2)]),
                    (Line::Move { .. }, [MouseMove { x, y }]) => {
                        let mut p = POINT::default();
                        if unsafe { GetCursorPos(&mut p) }.is_ok() {
                            crate::motion::glide((p.x as f64, p.y as f64), (*x, *y))
                        } else { events }
                    }
                    _ => events,
                };
                let rep = post_events_fast(&events, &sh.ledger, &cancel_fn, uc);
                if let Some(e) = &rep.error {
                    if e.starts_with("user_takeover") {
                        emit_takeover_nack(sh, &[cmd.cmd_id.clone()], "foreground");
                    } else if e.starts_with("input_blocked") {
                        emit_permission_nack(sh, &cmd.cmd_id);
                    }
                }
                (rep.outcome, rep.error, rep.typed_chars, Some("sendinput-fast".into()))
            }
            Err(e) => ("not_dispatched".into(), Some(e), 0, None),
        },
    }
}

fn emit_takeover_nack(sh: &Shared, cmd_ids: &[String], namespace: &str) {
    let seq = monitor::user_input_count().min(i64::MAX as u64);
    let released: Vec<String> = sh
        .ledger
        .inner
        .lock()
        .map(|g| g.held_vks.iter().map(|v| vk::vk_to_name(*v)).collect())
        .unwrap_or_default();
    send_json(
        sh,
        "computer.input.nack",
        json!({
            "scope": "user-input",
            "cmd_ids": cmd_ids,
            "released": released,
            "namespace": namespace,
            "user_input_seq": seq,
        }),
    );
}

fn emit_permission_nack(sh: &Shared, cmd_id: &str) {
    let seq = monitor::user_input_count().min(i64::MAX as u64);
    send_json(
        sh,
        "computer.input.nack",
        json!({
            "scope": "permission",
            "cmd_ids": [cmd_id],
            "released": [],
            "namespace": "foreground",
            "user_input_seq": seq,
        }),
    );
}

fn send_finished_result(sh: &Shared, cmd: &WireFastCommand, outcome: &str, error: Option<String>, chars: u64, via: Option<&str>) {
    let (fg_focus_pid, fg_focus_hwnd) = active_focus_pair();
    eprintln!(
        "[winlive res] cmd={} task={} ch={} mode={} ep={} outcome={} chars={} focus_pid={} focus_hwnd={} line={:?} err={:?}",
        cmd.cmd_id, cmd.task_id, cmd.channel, cmd.mode, cmd.epoch, outcome, chars, fg_focus_pid, fg_focus_hwnd, cmd.line, error
    );
    let mut err_c = error.map(|e| e.chars().take(480).collect::<String>());
    if outcome != "executed" && outcome != "already_satisfied" && err_c.is_none() {
        err_c = Some("not_dispatched: refused".to_string());
    }
    let mut res = cmd.result(outcome, err_c, chars, true, unix_secs(), via);
    if let Some(v) = via {
        res.observed = Some(json!({"via": v.chars().take(64).collect::<String>()}));
    }
    if !sh.running.load(Ordering::SeqCst) {
        return;
    }
    if let Ok(mut s) = sh.safety.lock() {
        s.record_completed(&res);
    }
    send_results(sh, vec![res]);
    if outcome == "executed" && cmd.mode != "dry-run" && cmd.settle_hint != "none" {
        // A burst only needs one outstanding capture. Never block an input worker.
        let _ = sh.capture_request.try_send(());
    }
}

fn verify_confirmed_or_reply(sh: &Shared, cmd: &WireFastCommand) -> bool {
    if !cmd.confirmed || cmd.mode == "dry-run" {
        return true;
    }
    let r = match sh.safety.lock() {
        Ok(mut s) => s.verify_and_consume_ticket(cmd, sh.ledger.now_ms(), sh.ledger.last_agent_hid_ms_val()),
        Err(_) => Err("confirm_mismatch: safety lock poisoned".to_string()),
    };
    if let Err(e) = r {
        send_finished_result(sh, cmd, "not_dispatched", Some(e), 0, None);
        if !cmd.lease_id.is_empty() {
            close_and_notify_lease(sh, &cmd.lease_id, "confirm_mismatch");
        }
        if let Ok(mut j) = sh.jobs.lock() {
            j.active.remove(&cmd.cmd_id);
        }
        return false;
    }
    true
}

fn admit_or_reply(sh: &Shared, cmd: &WireFastCommand) -> bool {
    let active_lease = sh.lease_mgr.active_id();
    let decision = match sh.safety.lock() {
        Ok(mut s) => s.admit_command(cmd, active_lease.as_deref()),
        Err(_) => return false,
    };
    match decision {
        Admit::Execute => true,
        Admit::Duplicate(res) => {
            send_results(sh, vec![res]);
            if !cmd.lease_id.is_empty() {
                close_and_notify_lease(sh, &cmd.lease_id, "duplicate_or_done");
            }
            false
        }
        Admit::Refuse(res) => {
            eprintln!("[winlive refuse] cmd={} ch={} line={:?} err={:?}", cmd.cmd_id, cmd.channel, cmd.line, res.error);
            send_results(sh, vec![res]);
            if !cmd.lease_id.is_empty() {
                close_and_notify_lease(sh, &cmd.lease_id, "refused");
            }
            false
        }
    }
}

// ---------------------------------------------------------------------------
// Background threads
// ---------------------------------------------------------------------------

fn start_foreground_worker(sh: Arc<Shared>, rx_fg: Arc<WorkQueue<WireFastCommand>>) {
    let _ = std::thread::Builder::new().name("winlive-fg-worker".into()).spawn(move || {
        let _ = win::init();
        let mut uia_fg = match UiaEngine::new(false, Arc::clone(&sh.protected_hwnds)) {
            Ok(u) => u,
            Err(e) => {
                eprintln!("[winlive fg worker] UIA init failed: {}", e);
                return;
            }
        };
        while sh.running.load(Ordering::SeqCst) {
            let Some(cmd) = rx_fg.pop_timeout(Duration::from_millis(100)) else {
                continue;
            };
            let (job_cancel, pre_cancelled) = {
                let mut jobs = sh.jobs.lock().unwrap_or_else(|e| e.into_inner());
                let c = jobs.active.get(&cmd.cmd_id).map(|j| Arc::clone(&j.cancel));
                let pc = jobs.pre_cancelled.remove(&cmd.cmd_id);
                (c.unwrap_or_else(|| Arc::new(AtomicBool::new(false))), pc)
            };
            if pre_cancelled || job_cancel.load(Ordering::SeqCst) {
                send_finished_result(&sh, &cmd, "not_dispatched", Some("stale_epoch: cancelled before dispatch".into()), 0, None);
                close_and_notify_lease(&sh, &cmd.lease_id, "cancelled");
                if let Ok(mut j) = sh.jobs.lock() {
                    j.active.remove(&cmd.cmd_id);
                }
                continue;
            }

            if !admit_or_reply(&sh, &cmd) {
                if let Ok(mut j) = sh.jobs.lock() {
                    j.active.remove(&cmd.cmd_id);
                }
                continue;
            }

            if !verify_confirmed_or_reply(&sh, &cmd) {
                continue;
            }

            eprintln!(
                "[winlive begin] cmd={} task={} ch={} mode={} ep={} line={:?}",
                cmd.cmd_id, cmd.task_id, cmd.channel, cmd.mode, cmd.epoch, cmd.line
            );

            if cmd.mode == "dry-run" {
                let res = lines::parse(&cmd.line)
                    .map_err(|e| e.to_string())
                    .and_then(|p| plan_for_line(&sh, &cmd, &p));
                match res {
                    Ok(_) => send_finished_result(&sh, &cmd, "executed", None, 0, Some("dry-run")),
                    Err(e) => send_finished_result(&sh, &cmd, "not_dispatched", Some(e), 0, None),
                }
                close_and_notify_lease(&sh, &cmd.lease_id, "dry-run");
                if let Ok(mut j) = sh.jobs.lock() {
                    j.active.remove(&cmd.cmd_id);
                }
                continue;
            }

            if let Some(pts) = parse_multipoint_drag(&cmd.line) {
                let (outcome, err, chars, via) = execute_smooth_drag(&sh, &cmd, &pts, &job_cancel);
                send_finished_result(&sh, &cmd, &outcome, err, chars, via.as_deref());
                close_and_notify_lease(&sh, &cmd.lease_id, "command_done");
                if let Ok(mut j) = sh.jobs.lock() {
                    j.active.remove(&cmd.cmd_id);
                }
                continue;
            }

            let parsed = match lines::parse(&cmd.line) {
                Ok(p) => p,
                Err(e) => {
                    send_finished_result(&sh, &cmd, "not_dispatched", Some(format!("bad_command: {}", e)), 0, None);
                    close_and_notify_lease(&sh, &cmd.lease_id, "bad_command");
                    if let Ok(mut j) = sh.jobs.lock() {
                        j.active.remove(&cmd.cmd_id);
                    }
                    continue;
                }
            };

            let (outcome, err, chars, via) = execute_foreground(&cmd, &parsed, &job_cancel, &sh, &mut uia_fg);
            send_finished_result(&sh, &cmd, &outcome, err, chars, via.as_deref());
            // Foreground lease released only after command execution ended and result emitted
            close_and_notify_lease(&sh, &cmd.lease_id, "command_done");
            if let Ok(mut j) = sh.jobs.lock() {
                j.active.remove(&cmd.cmd_id);
            }
        }
    });
}

fn start_uia_workers(sh: Arc<Shared>, rx_uia: Arc<WorkQueue<WireFastCommand>>, count: usize) {
    for idx in 0..count {
        let sh = Arc::clone(&sh);
        let rx = Arc::clone(&rx_uia);
        let _ = std::thread::Builder::new().name(format!("winlive-uia-worker-{}", idx)).spawn(move || {
            let _ = win::init();
            let mut eng = match UiaEngine::new(true, Arc::clone(&sh.protected_hwnds)) {
                Ok(e) => e,
                Err(e) => {
                    eprintln!("[winlive uia worker {}] init failed: {}", idx, e);
                    return;
                }
            };
            while sh.running.load(Ordering::SeqCst) {
                let Some(cmd) = rx.pop_timeout(Duration::from_millis(100)) else {
                    continue;
                };
                let (job_cancel, pre_cancelled) = {
                    let mut jobs = sh.jobs.lock().unwrap_or_else(|e| e.into_inner());
                    let c = jobs.active.get(&cmd.cmd_id).map(|j| Arc::clone(&j.cancel));
                    let pc = jobs.pre_cancelled.remove(&cmd.cmd_id);
                    (c.unwrap_or_else(|| Arc::new(AtomicBool::new(false))), pc)
                };
                if pre_cancelled || job_cancel.load(Ordering::SeqCst) {
                    send_finished_result(&sh, &cmd, "not_dispatched", Some("stale_epoch: cancelled before dispatch".into()), 0, None);
                    if let Ok(mut j) = sh.jobs.lock() {
                        j.active.remove(&cmd.cmd_id);
                    }
                    continue;
                }
                if !admit_or_reply(&sh, &cmd) {
                    if let Ok(mut j) = sh.jobs.lock() {
                        j.active.remove(&cmd.cmd_id);
                    }
                    continue;
                }
                if cmd.mode == "dry-run" {
                    let ok = lines::parse(&cmd.line).is_ok();
                    if ok {
                        send_finished_result(&sh, &cmd, "executed", None, 0, Some("dry-run"));
                    } else {
                        send_finished_result(&sh, &cmd, "not_dispatched", Some("bad_command: parse failed".into()), 0, None);
                    }
                    if let Ok(mut j) = sh.jobs.lock() {
                        j.active.remove(&cmd.cmd_id);
                    }
                    continue;
                }
                let Some(el_ref): Option<&ElementRef> = cmd.element.as_ref() else {
                    send_finished_result(&sh, &cmd, "not_dispatched", Some("bad_command: uia channel requires element reference".into()), 0, None);
                    if let Ok(mut j) = sh.jobs.lock() {
                        j.active.remove(&cmd.cmd_id);
                    }
                    continue;
                };
                if !verify_confirmed_or_reply(&sh, &cmd) {
                    continue;
                }
                let cancel_fn = make_cancel_closure(&job_cancel, None, &sh, cmd.confirmed);
                eprintln!(
                    "[winlive begin] cmd={} task={} ch={} ep={} line={:?}",
                    cmd.cmd_id, cmd.task_id, cmd.channel, cmd.epoch, cmd.line
                );
                let (outcome, err, via, chars) = eng.execute_element_command(
                    &cmd.line, el_ref, cmd.overwrite.unwrap_or(false), &sh.tables, &sh.ledger, &cancel_fn,
                );
                send_finished_result(&sh, &cmd, &outcome, err, chars, if via.is_empty() { None } else { Some(via.as_str()) });
                if let Ok(mut j) = sh.jobs.lock() {
                    j.active.remove(&cmd.cmd_id);
                }
            }
        });
    }
}

fn start_wmsg_workers(sh: Arc<Shared>, rx_w: Arc<WorkQueue<WireFastCommand>>, count: usize) {
    for _ in 0..count {
        let sh = Arc::clone(&sh);
        let rx = Arc::clone(&rx_w);
        let _ = std::thread::Builder::new().name("winlive-wmsg-worker".into()).spawn(move || {
            while sh.running.load(Ordering::SeqCst) {
                let Some(cmd) = rx.pop_timeout(Duration::from_millis(100)) else {
                    continue;
                };
                let (job_cancel, pre_cancelled) = {
                    let mut jobs = sh.jobs.lock().unwrap_or_else(|e| e.into_inner());
                    let c = jobs.active.get(&cmd.cmd_id).map(|j| Arc::clone(&j.cancel));
                    let pc = jobs.pre_cancelled.remove(&cmd.cmd_id);
                    (c.unwrap_or_else(|| Arc::new(AtomicBool::new(false))), pc)
                };
                if pre_cancelled || job_cancel.load(Ordering::SeqCst) {
                    send_finished_result(&sh, &cmd, "not_dispatched", Some("stale_epoch: cancelled before dispatch".into()), 0, None);
                    if let Ok(mut j) = sh.jobs.lock() {
                        j.active.remove(&cmd.cmd_id);
                    }
                    continue;
                }
                if !admit_or_reply(&sh, &cmd) {
                    if let Ok(mut j) = sh.jobs.lock() {
                        j.active.remove(&cmd.cmd_id);
                    }
                    continue;
                }
                if !verify_confirmed_or_reply(&sh, &cmd) {
                    continue;
                }
                eprintln!(
                    "[winlive begin] cmd={} task={} ch={} ep={} pid={:?} line={:?}",
                    cmd.cmd_id, cmd.task_id, cmd.channel, cmd.epoch, cmd.pid, cmd.line
                );
                if cmd.mode == "dry-run" {
                    send_finished_result(&sh, &cmd, "executed", None, 0, Some("dry-run"));
                    if let Ok(mut j) = sh.jobs.lock() {
                        j.active.remove(&cmd.cmd_id);
                    }
                    continue;
                }
                let parsed = match lines::parse(&cmd.line) {
                    Ok(p) => p,
                    Err(e) => {
                        send_finished_result(&sh, &cmd, "not_dispatched", Some(format!("bad_command: {}", e)), 0, None);
                        if let Ok(mut j) = sh.jobs.lock() {
                            j.active.remove(&cmd.cmd_id);
                        }
                        continue;
                    }
                };
                let Some(pid) = cmd.pid else {
                    send_finished_result(&sh, &cmd, "not_dispatched", Some("bad_command: window_msg missing pid".into()), 0, None);
                    if let Ok(mut j) = sh.jobs.lock() {
                        j.active.remove(&cmd.cmd_id);
                    }
                    continue;
                };
                let target = TargetBinding {
                    pid,
                    start_time: cmd.pid_start.unwrap_or(0),
                };
                let mapping = sh.frame_cache.mapping_for(cmd.view_key, cmd.frame_seq);
                let cancel_fn = make_cancel_closure(&job_cancel, None, &sh, cmd.confirmed);
                let cancel_bool = || cancel_fn().is_some();
                match run_window_msg(&parsed, mapping.as_ref(), target, &cancel_bool) {
                    Ok((_n, via)) => send_finished_result(&sh, &cmd, "executed", None, 0, Some(&via)),
                    Err(e) => {
                        let (outcome, mapped) = if e.starts_with("off_target_window") {
                            ("not_dispatched", e)
                        } else {
                            ("not_dispatched", e)
                        };
                        send_finished_result(&sh, &cmd, outcome, Some(mapped), 0, None);
                    }
                }
                if let Ok(mut j) = sh.jobs.lock() {
                    j.active.remove(&cmd.cmd_id);
                }
            }
        });
    }
}

fn start_capture_thread(sh: Arc<Shared>, view_key: u64, display_id: u32, interval_ms: u64,
                        requests: std::sync::mpsc::Receiver<()>) {
    let _ = std::thread::Builder::new().name("winlive-capture".into()).spawn(move || {
        if let Err(e) = win::init() {
            eprintln!("[winlive capture] win init failed: {}", e);
            return;
        }
        let mut cap = match WinCapture::new(None) {
            Ok(c) => c,
            Err(e) => {
                eprintln!("[winlive capture] WinCapture init failed: {}", e);
                return;
            }
        };
        let mut seq: u32 = 0;
        while sh.running.load(Ordering::SeqCst) {
            let started = Instant::now();
            cap.refresh();
            let Some(region) = cap.display_bounds(display_id) else {
                std::thread::sleep(Duration::from_millis(200));
                continue;
            };
            let plan_cp = CapturePlan {
                region,
                keep: None,
                windows: None,
                hide: cap.password_manager_windows(),
                target_pid: None,
                hide_password_managers: false,
            };
            // Timestamp the start: an in-flight grab must not count as post-action.
            let ts = unix_secs();
            match cap.grab(display_id, &plan_cp) {
                Ok(f) => {
                    seq = seq.wrapping_add(1).max(1);
                    let m = Mapping {
                        region,
                        frame: [f.width, f.height],
                    };
                    sh.frame_cache.record(view_key, seq, m);
                    let mut bin = pack_media_header(KIND_SCREEN, ts, seq, view_key);
                    bin.extend_from_slice(&f.jpeg);
                    let _ = sh.out_tx.send(OutMsg::Binary(bin));
                    let meta = json!({
                        "view_key": view_key,
                        "seq": seq,
                        "ts": ts,
                        "frame": [f.width, f.height],
                        "origin": [region[0], region[1]],
                        "scale": [region[2] / f.width.max(1) as f64, region[3] / f.height.max(1) as f64],
                        "display_id": display_id,
                        "topology_rev": 1,
                        "hold_generation": 0,
                    });
                    send_json(&sh, "media.frame.meta", meta);
                    if !sh.ax_refresh_pending.swap(true, Ordering::AcqRel) {
                        let _ = sh.ax_tx.send(AxEvent::Frame);
                    }
                }
                Err(e) => {
                    if seq % 20 == 0 {
                        eprintln!("[winlive capture] grab failed: {}", e.chars().take(120).collect::<String>());
                    }
                    seq = seq.wrapping_add(1).max(1);
                }
            }
            if requests.recv_timeout(Duration::from_millis(interval_ms.max(40))).is_ok() {
                // Give the app a compositor tick, limiting bursts to 25 grabs/s.
                let floor = Duration::from_millis(40).saturating_sub(started.elapsed());
                std::thread::sleep(floor.max(Duration::from_millis(16)));
                let _ = requests.try_recv();
            }
        }
    });
}

enum AxEvent {
    Frame,
    Query { query_id: String, view_key: u64 },
}

fn start_ax_thread(sh: Arc<Shared>, rx_q: std::sync::mpsc::Receiver<AxEvent>) {
    let _ = std::thread::Builder::new().name("winlive-ax-table".into()).spawn(move || {
        if let Err(e) = win::init() {
            eprintln!("[winlive ax] win init failed: {}", e);
            return;
        }
        let mut eng = match UiaEngine::new(true, Arc::clone(&sh.protected_hwnds)) {
            Ok(e) => e,
            Err(e) => {
                eprintln!("[winlive ax] UiaEngine init failed: {}", e);
                return;
            }
        };
        if let Err(e) = eng.ax.cache_routing_patterns() {
            eprintln!("[winlive ax] could not cache all routing properties: {}", e);
        }
        let mut last_push = Instant::now() - Duration::from_millis(500);
        let mut deferred = false;
        while sh.running.load(Ordering::SeqCst) {
            // Keep the last frame in a burst, even if it arrived inside the
            // refresh interval. Explicit queries can wake this wait immediately.
            let min_gap = Duration::from_millis(75);
            let timeout = if deferred {
                min_gap.saturating_sub(last_push.elapsed())
            } else {
                Duration::from_millis(250)
            };
            let event = rx_q.recv_timeout(timeout);
            if let Ok(AxEvent::Query { query_id, view_key }) = event {
                if let Some((seq, m)) = sh.frame_cache.latest_geom(view_key) {
                    let targets = multi_view_targets(view_key, sh.as_ref());
                    if !targets.is_empty() {
                        match eng.build_merged_elements_payload(
                            &targets, view_key, seq, m.region, m.frame, 1, Some(&query_id),
                        ) {
                            Ok((data, ct)) => {
                                if view_key == 0 { crate::annotate::publish_table(&ct); }
                                sh.tables.put(ct);
                                send_json(&sh, "ax.elements", data);
                            }
                            Err(e) => {
                                send_json(&sh, "ax.elements", json!({
                                    "view_key": view_key,
                                    "query_id": query_id.chars().take(64).collect::<String>(),
                                    "table": format!("err_{}", query_id.chars().take(12).collect::<String>()),
                                    "frame_seq": seq,
                                    "frame": m.frame,
                                    "elements": [],
                                    "ok": false,
                                    "error": e.chars().take(200).collect::<String>(),
                                }));
                            }
                        }
                    }
                }
                continue;
            }
            if event.is_ok() {
                sh.ax_refresh_pending.store(false, Ordering::Release);
            }
            deferred = last_push.elapsed() < min_gap;
            if !deferred {
                last_push = Instant::now();
                if let Some((seq, m)) = sh.frame_cache.latest_geom(0) {
                    let targets = multi_view_targets(0, sh.as_ref());
                    if !targets.is_empty() {
                        if let Ok((data, ct)) = eng.build_merged_elements_payload(&targets, 0, seq, m.region, m.frame, 1, None) {
                            crate::annotate::publish_table(&ct);
                            sh.tables.put(ct);
                            send_json(&sh, "ax.elements", data);
                        }
                    }
                }
            }
        }
    });
}

fn is_shell_desktop_class(cls: &str) -> bool {
    cls == "Progman"
        || cls == "WorkerW"
        || cls.starts_with("Shell_TrayWnd")
        || cls.starts_with("Shell_SecondaryTrayWnd")
        || cls.starts_with("NotifyIconOverflowWindow")
}

fn multi_view_targets(view_key: u64, sh: &Shared) -> Vec<(u32, u64)> {
    use freefall_windows::win::probe;
    if view_key != 0 {
        if let Some(b) = view_target_binding(view_key, sh) {
            return vec![(b.pid, b.start_time)];
        }
        return Vec::new();
    }
    let mut out: Vec<(u32, u64)> = Vec::new();
    let mut seen: HashSet<u32> = HashSet::new();
    let own = std::process::id();
    if let Some((_, pid, st, _)) = foreground_info() {
        if pid != own && pid != 0 && probe_start_ok(pid, st) {
            seen.insert(pid);
            out.push((pid, st));
        }
    }
    for (h, wi) in probe::windows() {
        if out.len() >= 6 {
            break;
        }
        let pid = wi.owner.pid;
        if pid == 0 || pid == own || seen.contains(&pid) {
            continue;
        }
        if !wi.on_screen {
            continue;
        }
        let cls = probe::class_name(probe::hwnd(h));
        if is_shell_desktop_class(&cls) {
            continue;
        }
        // Exclude shell / TextInputHost background PIDs via window title check on desktop/system text hosts
        let title = probe::title(h);
        if title.is_empty() && cls != "Chrome_WidgetWin_1" {
            continue;
        }
        if probe_start_ok(pid, wi.owner.start_time) {
            seen.insert(pid);
            out.push((pid, wi.owner.start_time));
        }
    }
    out
}

fn probe_start_ok(pid: u32, st: u64) -> bool {
    freefall_windows::win::probe::start_time(pid) == Some(st)
}

fn view_target_binding(view_key: u64, _sh: &Shared) -> Option<TargetBinding> {
    let _ = view_key;
    let (_, pid, st, _) = foreground_info()?;
    if pid == std::process::id() {
        // When our own confirm UI / overlay is in front, read the next underlying window's process instead
        return find_underlying_user_target();
    }
    Some(TargetBinding { pid, start_time: st })
}

fn find_underlying_user_target() -> Option<TargetBinding> {
    use windows::Win32::UI::WindowsAndMessaging::{GetWindow, GW_HWNDNEXT, IsWindowVisible};
    unsafe {
        let mut cur = GetForegroundWindow();
        for _ in 0..40 {
            if cur.0 as isize == 0 {
                return None;
            }
            if let Ok(next) = GetWindow(cur, GW_HWNDNEXT) {
                cur = next;
            } else {
                break;
            }
            if cur.0 as isize == 0 || !IsWindowVisible(cur).as_bool() {
                continue;
            }
            let pid = freefall_windows::win::probe::pid_of(cur);
            if pid != 0 && pid != std::process::id() {
                // Skip shell desktop/taskbar (roles filtered anyway)
                if let Some(st) = freefall_windows::win::probe::start_time(pid) {
                    return Some(TargetBinding { pid, start_time: st });
                }
            }
        }
    }
    None
}

fn start_monitor_and_state_thread(sh: Arc<Shared>) {
    let _ = std::thread::Builder::new().name("winlive-monitor-state".into()).spawn(move || {
        let mon = match monitor::Monitor::start() {
            Ok(m) => m,
            Err(e) => {
                eprintln!("[winlive monitor] failed to install hooks: {}", e);
                return;
            }
        };
        let mut arbiter = InputArbiter::new();
        let mut last_seq = monitor::user_input_count();
        let mut last_user_t = unix_secs();
        let mut last_state_send = Instant::now();
        let mut prev_f8_down = false;
        let mut ptt_active = false;
        let mut ptt_utter = String::new();

        while sh.running.load(Ordering::SeqCst) {
            // Watch F8 PTT edge (~10ms poll)
            let f8_down = unsafe { GetAsyncKeyState(0x77) < 0 }; // VK_F8
            if f8_down && !prev_f8_down && !ptt_active {
                ptt_active = true;
                ptt_utter = unique_id("u_");
                send_json(&sh, "fl.ptt.start", json!({"utterance_id": ptt_utter}));
            } else if !f8_down && prev_f8_down && ptt_active {
                ptt_active = false;
                send_json(&sh, "fl.ptt.end", json!({"utterance_id": ptt_utter}));
            }
            prev_f8_down = f8_down;

            let cur_seq = monitor::user_input_count();
            if cur_seq != last_seq {
                last_user_t = unix_secs();
                last_seq = cur_seq;
            }
            let events = mon.drain();
            let agent_busy = sh.lease_mgr.active_id().is_some();
            for e in events {
                let ev: UserEvent = e;
                let decision = arbiter.observe(ev, agent_busy || ev_escape(&ev));
                match decision {
                    Decision::Ignore => {}
                    Decision::Interrupt => {
                        eprintln!("[winlive monitor] interrupt event kind={:?} tag=0x{:x} agent_busy={}", ev.kind, ev.tag, agent_busy);
                        // User physical input takeover: stop foreground immediately, background UIA continues
                        if sh.lease_mgr.active_id().is_some() {
                            let (cmd_ids, lease_ids) = active_fg_jobs(&sh);
                            let released = release_everything(&sh.ledger);
                            for j in jobs_cancel_foreground(&sh) {
                                j.store(true, Ordering::SeqCst);
                            }
                            for lid in &lease_ids {
                                close_and_notify_lease(&sh, lid, "user_takeover");
                            }
                            emit_takeover_nack(&sh, &cmd_ids, "foreground");
                            eprintln!(
                                "[winlive monitor] user takeover -> released {:?}, fg cancelled",
                                released
                            );
                        }
                    }
                    Decision::KillAll => {
                        // Esc Esc: hard local stop of everything
                        let released = release_everything(&sh.ledger);
                        if let Ok(mut s) = sh.safety.lock() {
                            s.mark_escape_hold();
                        }
                        for j in jobs_cancel_all(&sh) {
                            j.store(true, Ordering::SeqCst);
                        }
                        let closed = sh.lease_mgr.close_all();
                        let lid_list: Vec<String> = closed.iter().map(|l| l.lease_id.clone()).collect();
                        for l in &closed {
                            if !l.closed_sent.swap(true, Ordering::SeqCst) {
                                send_json(&sh, "fl.lease.closed", json!({"lease_id": l.lease_id, "reason": "escape_stop"}));
                            }
                        }
                        let seq = monitor::user_input_count().min(i64::MAX as u64);
                        let all_cmd_ids: Vec<String> = sh
                            .jobs
                            .lock()
                            .map(|j| j.active.keys().cloned().collect())
                            .unwrap_or_default();
                        send_json(
                            &sh,
                            "computer.input.nack",
                            json!({
                                "scope": "escape",
                                "cmd_ids": all_cmd_ids,
                                "released": released,
                                "namespace": "all",
                                "user_input_seq": seq,
                            }),
                        );
                        eprintln!("[winlive monitor] Esc Esc -> local escape_hold, closed leases {:?}", lid_list);
                    }
                }
            }

            if last_state_send.elapsed() >= Duration::from_millis(90) {
                last_state_send = Instant::now();
                let (held, agent_held) = sh
                    .ledger
                    .inner
                    .lock()
                    .map(|g| {
                        let names: Vec<String> = g.held_vks.iter().map(|v| vk::vk_to_name(*v)).collect();
                        (names.clone(), names)
                    })
                    .unwrap_or((Vec::new(), Vec::new()));
                let fg_json = match foreground_info() {
                    Some((raw, pid, st, _)) => json!({"hwnd": raw.max(0), "pid": pid, "pid_start": st}),
                    None => Value::Null,
                };
                let mut cursor = POINT { x: 0, y: 0 };
                unsafe {
                    let _ = GetCursorPos(&mut cursor);
                }
                let title = foreground_info().map(|x| x.3).unwrap_or_default();
                let seq_u = monitor::user_input_count();
                let (seq_val, held_unknown) = if seq_u == u64::MAX {
                    (0u64, true)
                } else {
                    (seq_u.min(i64::MAX as u64), false)
                };
                let mut data = json!({
                    "held": held,
                    "agent_held": agent_held,
                    "user_held": [],
                    "held_unknown": held_unknown,
                    "user_input_seq": seq_val,
                    "last_user_input_t": last_user_t,
                    "hold_generation": 0,
                    "foreground": fg_json,
                    "cursor": {"x": cursor.x as f64, "y": cursor.y as f64},
                });
                if !title.is_empty() {
                    data["window_title"] = json!(title.chars().take(200).collect::<String>());
                }
                send_json(&sh, "client.state", data);
            }
            std::thread::sleep(Duration::from_millis(10));
        }
    });
}

fn ev_escape(e: &UserEvent) -> bool {
    matches!(e.kind, freefall_client_core::safety::UserEventKind::KeyDown { escape: true })
}

fn active_fg_jobs(sh: &Shared) -> (Vec<String>, Vec<String>) {
    let mut cmds = Vec::new();
    let mut leases = Vec::new();
    if let Ok(j) = sh.jobs.lock() {
        for (cid, job) in j.active.iter() {
            if job.is_foreground {
                cmds.push(cid.clone());
                if !job.lease_id.is_empty() {
                    leases.push(job.lease_id.clone());
                }
            }
        }
    }
    (cmds, leases)
}

fn jobs_cancel_foreground(sh: &Shared) -> Vec<Arc<AtomicBool>> {
    sh.jobs
        .lock()
        .map(|j| j.active.values().filter(|x| x.is_foreground).map(|x| Arc::clone(&x.cancel)).collect())
        .unwrap_or_default()
}

fn jobs_cancel_all(sh: &Shared) -> Vec<Arc<AtomicBool>> {
    sh.jobs
        .lock()
        .map(|j| j.active.values().map(|x| Arc::clone(&x.cancel)).collect())
        .unwrap_or_default()
}

// ---------------------------------------------------------------------------
// Inbound message handlers on WS thread
// ---------------------------------------------------------------------------

fn handle_inbound_text(raw: &str, sh: &Arc<Shared>) {
    let env: RawEnvelope = match serde_json::from_str(raw) {
        Ok(e) => e,
        Err(e) => {
            eprintln!("[winlive] ignoring malformed envelope: {}", e);
            return;
        }
    };
    if env.v != 1 {
        return;
    }
    let t = env.type_.as_str();
    let d = &env.data;
    match t {
        "fl.ping" => {
            send_json(sh, "fl.pong", json!({"nonce": d["nonce"], "sent_t": d["sent_t"]}));
        }
        "fl.pong" => {}
        "computer.commands" => {
            if let Some(cmds) = d["cmds"].as_array() {
                for cv in cmds {
                    let cmd: WireFastCommand = match serde_json::from_value(cv.clone()) {
                        Ok(c) => c,
                        Err(e) => {
                            eprintln!("[winlive] WireFastCommand decode error: {}", e);
                            continue;
                        }
                    };
                    let is_fg = cmd.channel == "foreground";
                    let cancel = Arc::new(AtomicBool::new(false));
                    if let Ok(mut j) = sh.jobs.lock() {
                        j.active.insert(
                            cmd.cmd_id.clone(),
                            ActiveJob {
                                task_id: cmd.task_id,
                                epoch: cmd.epoch,
                                cancel,
                                is_foreground: is_fg,
                                lease_id: cmd.lease_id.clone(),
                            },
                        );
                    }
                    // Store in thread-local route: push to channel-specific queue via sh router
                    enqueue_command(sh, cmd, is_fg);
                }
            }
        }
        "computer.input.cancel" => {
            let scope = d["cancel_scope"].as_str().unwrap_or("task").to_string();
            let task_id = d["task_id"].as_u64();
            let min_epoch = d["min_valid_epoch"].as_u64().unwrap_or(0);
            let min_rev = d["min_valid_revision"].as_u64().unwrap_or(0);
            let cmd_ids: Vec<String> = d["cmd_ids"]
                .as_array()
                .map(|a| a.iter().filter_map(|v| v.as_str().map(str::to_string)).collect())
                .unwrap_or_default();
            let confirm_ids: Vec<String> = d["confirm_ids"]
                .as_array()
                .map(|a| a.iter().filter_map(|v| v.as_str().map(str::to_string)).collect())
                .unwrap_or_default();

            if let Ok(mut s) = sh.safety.lock() {
                s.handle_cancel(&scope, task_id, min_epoch, min_rev, &confirm_ids, &cmd_ids);
            }

            let mut cancel_lease_ids: Vec<String> = Vec::new();
            if let Ok(mut j) = sh.jobs.lock() {
                for cid in &cmd_ids {
                    if let Some(job) = j.active.get(cid) {
                        job.cancel.store(true, Ordering::SeqCst);
                        if job.is_foreground && !job.lease_id.is_empty() {
                            cancel_lease_ids.push(job.lease_id.clone());
                        }
                    } else if j.pre_cancelled.len() < 4096 {
                        j.pre_cancelled.insert(cid.clone());
                    }
                }
                if scope == "task" {
                    if let Some(tid) = task_id {
                        for job in j.active.values_mut() {
                            if job.task_id == tid && (min_epoch == 0 || job.epoch < min_epoch) {
                                job.cancel.store(true, Ordering::SeqCst);
                                if job.is_foreground && !job.lease_id.is_empty() {
                                    cancel_lease_ids.push(job.lease_id.clone());
                                }
                            }
                        }
                    }
                }
            }
            if !cancel_lease_ids.is_empty() {
                let rel = release_everything(&sh.ledger);
                for lid in &cancel_lease_ids {
                    close_and_notify_lease(sh, lid, "cancelled");
                }
                eprintln!("[winlive] cancel released foreground input {:?}", rel);
            }
        }
        "fl.lease.request" => {
            let req_id = d["req_id"].as_str().unwrap_or("").to_string();
            let timeout_ms = d["timeout_ms"].as_u64().unwrap_or(800) as u32;
            let task_id = d["task_id"].as_u64().unwrap_or(1).max(1);
            let epoch = d["epoch"].as_u64().unwrap_or(1).max(1);
            let rev = d["revision"].as_u64().unwrap_or(1).max(1);
            let allowed = sh.mode_ceiling == "drive"
                && !sh.safety.lock().map(|s| s.esc_hold || s.ui_input_hold).unwrap_or(true);
            let user_mod = user_holding_modifier(&sh.ledger);
            if allowed && !user_mod {
                let now_ms = sh.ledger.now_ms();
                if let Some(lease) = sh.lease_mgr.request(now_ms, timeout_ms, task_id, epoch, rev, false, false) {
                    send_json(
                        sh,
                        "fl.lease.reply",
                        json!({
                            "req_id": req_id,
                            "granted": true,
                            "lease_id": lease.lease_id,
                            "hard_deadline_t": unix_secs() + (timeout_ms as f64) / 1000.0 + 0.2,
                            "reason": "",
                        }),
                    );
                } else {
                    send_json(
                        sh,
                        "fl.lease.reply",
                        json!({"req_id": req_id, "granted": false, "lease_id": "", "hard_deadline_t": 0.0, "reason": "foreground lease busy"}),
                    );
                }
            } else {
                let reason = if !allowed { "mode ceiling disallows drive or UI hold" } else { "user modifier held" };
                send_json(
                    sh,
                    "fl.lease.reply",
                    json!({"req_id": req_id, "granted": false, "lease_id": "", "hard_deadline_t": 0.0, "reason": reason}),
                );
            }
        }
        "fl.lease.close" => {
            let lid = d["lease_id"].as_str().unwrap_or("");
            close_and_notify_lease(sh, lid, "brain_close");
        }
        "fl.confirm.begin" => {
            let cid = d["confirm_id"].as_str().unwrap_or("").to_string();
            let tid = d["task_id"].as_u64().unwrap_or(0);
            let ep = d["epoch"].as_u64().unwrap_or(0);
            let rv = d["revision"].as_u64().unwrap_or(0);
            let hash = d["cmd_sha256"].as_str().unwrap_or("").to_string();
            let timeout_s = d["timeout_s"].as_u64().unwrap_or(35);
            let registered = sh
                .safety
                .lock()
                .map(|mut s| s.begin_ticket(tid, ep, rv, &cid, &hash, timeout_s, sh.ledger.now_ms()))
                .unwrap_or(false);
            let reason = if registered { "" } else { "ticket rejected: stale epoch or cancelled task" };
            send_json(sh, "fl.confirm.ready", json!({"confirm_id": cid, "registered": registered, "reason": reason}));
        }
        "confirm.request" => {
            let d_clone = d.clone();
            let shared_ui = ConfirmUiShared {
                protected_hwnds: Arc::clone(&sh.protected_hwnds),
                open_dialogs: Arc::clone(&sh.open_dialogs),
                withdrawn: Arc::clone(&sh.withdrawn),
                out_tx: sh.out_tx.clone(),
            };
            // Immediately set ui_input_hold before window appears
            if let Ok(mut s) = sh.safety.lock() {
                s.ui_input_hold = true;
            }
            spawn_confirm_dialog(d_clone, shared_ui, Some(Arc::clone(&sh.hud)));
        }
        "confirm.withdraw" => {
            let cid = d["confirm_id"].as_str().unwrap_or("").to_string();
            if let Ok(mut m) = sh.withdrawn.lock() {
                m.insert(cid.clone(), true);
            }
            if let Ok(mut s) = sh.safety.lock() {
                s.cancel_ticket(&cid);
            }
        }
        "ax.query" => {
            let qid = d["query_id"].as_str().unwrap_or("").to_string();
            let vk = d["view_key"].as_u64().unwrap_or(0);
            let _ = sh.ax_tx.send(AxEvent::Query { query_id: qid, view_key: vk });
        }
        "computer.safety.started" => {
            overlay::on_safety_started(
                d["cmd_id"].as_str().unwrap_or(""),
                d["task_id"].as_u64().unwrap_or(0),
                d.get("target"),
            );
        }
        "computer.safety.finished" => {
            overlay::on_safety_finished(d["cmd_id"].as_str().unwrap_or(""));
        }
        "ink.draw" => {
            let shape = d["shape"].as_str().unwrap_or("rect");
            let p = d.get("params").cloned().unwrap_or_else(|| json!({}));
            let vk = d["view_key"].as_u64().unwrap_or(0);
            let ttl_ms = d["ttl_ms"].as_u64().unwrap_or(8000);
            let color = d["color"].as_str();
            let text = p["text"].as_str().unwrap_or("");
            // Exact same Mapping formula as plan()/Mapping::to_global (region[0] + (px + 0.5) * sx)
            let cur_m: Option<Mapping> = sh.frame_cache.latest_geom(vk).map(|(_s, m)| m);
            let map_pt = |px: f64, py: f64| -> (f64, f64) {
                if let Some(m) = cur_m {
                    let sx = m.region[2] / (m.frame[0].max(1)) as f64;
                    let sy = m.region[3] / (m.frame[1].max(1)) as f64;
                    (m.region[0] + (px + 0.5) * sx, m.region[1] + (py + 0.5) * sy)
                } else {
                    (px, py)
                }
            };
            if shape == "watch" {
                crate::annotate::watch_cursor(p["enabled"].as_bool().unwrap_or(false));
                return;
            }
            let tracking = p["track_table"].as_str().and_then(|id| {
                Some((sh.tables.get(id)?, u32::try_from(p["track_n"].as_u64()?).ok()?))
            });
            let anchor_cursor = p["anchor"].as_str().unwrap_or("") == "cursor";
            let tag_str = p["tag"].as_str().unwrap_or("");
            if shape == "scene" {
                let sx_ratio = if let Some((_sq, m)) = sh.frame_cache.latest_geom(vk) { m.region[2] / (m.frame[0].max(1)) as f64 } else { 1.0 };
                let sy_ratio = if let Some((_sq, m)) = sh.frame_cache.latest_geom(vk) { m.region[3] / (m.frame[1].max(1)) as f64 } else { 1.0 };
                let scene_id = p["scene_id"].as_str().unwrap_or("default_scene");
                let mut mapped_ops: Vec<serde_json::Value> = Vec::new();
                if let Some(ops_arr) = p["ops"].as_array() {
                    for op in ops_arr {
                        let mut o = op.clone();
                        if let Some(obj) = o.as_object_mut() {
                            for k in ["cx", "x", "x2"] {
                                if obj.contains_key(k) {
                                    let val = obj.get(k).and_then(|v| v.as_f64()).unwrap_or(0.0);
                                    obj.insert(k.to_string(), json!(map_pt(val, 0.0).0));
                                }
                            }
                            for k in ["cy", "y", "y2"] {
                                if obj.contains_key(k) {
                                    let val = obj.get(k).and_then(|v| v.as_f64()).unwrap_or(0.0);
                                    obj.insert(k.to_string(), json!(map_pt(0.0, val).1));
                                }
                            }
                            if obj.contains_key("rx") {
                                let r = obj.get("rx").and_then(|v| v.as_f64()).unwrap_or(1.0);
                                obj.insert("rx".to_string(), json!(r * sx_ratio));
                            }
                            if obj.contains_key("ry") {
                                let r = obj.get("ry").and_then(|v| v.as_f64()).unwrap_or(1.0);
                                obj.insert("ry".to_string(), json!(r * sy_ratio));
                            }
                            if obj.contains_key("width") {
                                let wv = obj.get("width").and_then(|v| v.as_f64()).unwrap_or(4.0);
                                obj.insert("width".to_string(), json!(wv * ((sx_ratio + sy_ratio) * 0.5)));
                            }
                            if let Some(pts_arr) = obj.get("pts").and_then(|v| v.as_array()).cloned() {
                                let mut gpts = Vec::new();
                                for pt in pts_arr {
                                    if let Some(a2) = pt.as_array() {
                                        if a2.len() >= 2 {
                                            let px = a2[0].as_f64().unwrap_or(0.0);
                                            let py = a2[1].as_f64().unwrap_or(0.0);
                                            let (gx, gy) = map_pt(px, py);
                                            gpts.push(json!([gx, gy]));
                                        }
                                    }
                                }
                                obj.insert("pts".to_string(), json!(gpts));
                            }
                        }
                        mapped_ops.push(o);
                    }
                }
                crate::annotate::draw_scene(scene_id, &mapped_ops, ttl_ms, text);
                return;
            }
            let stroke_w = p["width"].as_f64().unwrap_or(4.0) as f32;
            if anchor_cursor {
                let (ax, ay) = crate::ai_cursor::anchor_cursor_pos();
                let (srx, sry) = match cur_m {
                    Some(m) => (m.region[2] / (m.frame[0].max(1)) as f64, m.region[3] / (m.frame[1].max(1)) as f64),
                    None => (1.0, 1.0),
                };
                if shape == "erase_tag" || shape == "erase_last" {
                    crate::annotate::draw_ink_tagged(tracking, shape, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, "", color, ttl_ms, Vec::new(), 4.0, tag_str);
                    return;
                }
                if shape == "text" || shape == "label" || shape == "subtitle" {
                    crate::annotate::draw_ink_tagged(tracking, "text", ax, ay, 0.0, 0.0, 0.0, 0.0, text, color, ttl_ms, Vec::new(), 24.0, tag_str);
                    return;
                }
                if shape == "ellipse" || shape == "circle" || shape == "oval" {
                    let gw = (p["w"].as_f64().unwrap_or(116.0) * srx).clamp(56.0, 2000.0);
                    let gh = (p["h"].as_f64().unwrap_or(76.0) * sry).clamp(40.0, 2000.0);
                    crate::annotate::draw_ink_tagged(tracking, "ellipse", ax - gw * 0.5, ay - gh * 0.5, gw, gh, 0.0, 0.0, text, color, ttl_ms, Vec::new(), 4.0, tag_str);
                    return;
                }
                if shape == "arrow" || shape == "line" {
                    let (sx0, sy0) = if p.get("x").is_some() && p.get("y").is_some() {
                        map_pt(p["x"].as_f64().unwrap_or(0.0), p["y"].as_f64().unwrap_or(0.0))
                    } else {
                        (ax + 190.0, ay - 140.0)
                    };
                    crate::annotate::draw_ink_tagged(tracking, "arrow", sx0, sy0, 0.0, 0.0, ax, ay, text, color, ttl_ms, Vec::new(), 5.6, tag_str);
                    return;
                }
                let gw = (p["w"].as_f64().unwrap_or(140.0) * srx).clamp(60.0, 2000.0);
                let gh = (p["h"].as_f64().unwrap_or(68.0) * sry).clamp(36.0, 2000.0);
                crate::annotate::draw_ink_tagged(tracking, "rect", ax - gw * 0.5, ay - gh * 0.5, gw, gh, 0.0, 0.0, text, color, ttl_ms, Vec::new(), 3.5, tag_str);
                return;
            }
            if shape == "erase_tag" || shape == "erase_last" {
                crate::annotate::draw_ink_tagged(tracking, shape, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, "", color, ttl_ms, Vec::new(), 4.0, tag_str);
            } else if shape == "poly" || shape == "stroke" || shape == "pen" {
                let mut gpts: Vec<(f64, f64)> = Vec::new();
                if let Some(arr) = p["pts"].as_array() {
                    for pt in arr {
                        if let Some(a2) = pt.as_array() {
                            if a2.len() >= 2 {
                                let px = a2[0].as_f64().unwrap_or(0.0);
                                let py = a2[1].as_f64().unwrap_or(0.0);
                                gpts.push(map_pt(px, py));
                            }
                        }
                    }
                }
                crate::annotate::draw_ink_tagged(tracking, "poly", 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, "", color, ttl_ms, gpts, stroke_w, tag_str);
            } else if shape == "arrow" || shape == "line" {
                let x = p["x"].as_f64().unwrap_or(0.0);
                let y = p["y"].as_f64().unwrap_or(0.0);
                let x2 = p["x2"].as_f64().unwrap_or(x);
                let y2 = p["y2"].as_f64().unwrap_or(y);
                let (gx, gy) = map_pt(x, y);
                let (gx2, gy2) = map_pt(x2, y2);
                crate::annotate::draw_ink_tagged(tracking, "arrow", gx, gy, 0.0, 0.0, gx2, gy2, text, color, ttl_ms, Vec::new(), 5.6, tag_str);
            } else if shape == "label" || shape == "text" {
                let x = p["x"].as_f64().unwrap_or(0.0);
                let y = p["y"].as_f64().unwrap_or(0.0);
                let (gx, gy) = map_pt(x, y);
                crate::annotate::draw_ink_tagged(tracking, "text", gx, gy, 0.0, 0.0, 0.0, 0.0, text, color, ttl_ms, Vec::new(), 24.0, tag_str);
            } else {
                let x = p["x"].as_f64().unwrap_or(0.0);
                let y = p["y"].as_f64().unwrap_or(0.0);
                let w = p["w"].as_f64().unwrap_or(0.0);
                let h = p["h"].as_f64().unwrap_or(0.0);
                let (gx, gy) = map_pt(x, y);
                let (gx2, gy2) = map_pt(x + w, y + h);
                crate::annotate::draw_ink_tagged(tracking, shape, gx, gy, (gx2 - gx).max(2.0), (gy2 - gy).max(2.0), gx2, gy2, text, color, ttl_ms, Vec::new(), 3.5, tag_str);
            }
        }
        "fl.view.define" => {
            let vk = d["view"]["view_key"].as_u64().unwrap_or(0);
            send_json(sh, "fl.view.ack", json!({"view_key": vk, "accepted": false, "error": "view define not needed for screen view 0"}));
        }
        "fl.view.remove" => {
            let vk = d["view_key"].as_u64().unwrap_or(1);
            if vk != 0 {
                send_json(sh, "fl.view.ack", json!({"view_key": vk, "accepted": true}));
            }
        }
        "say" => {
            let text = d["text"].as_str().unwrap_or("");
            if !text.is_empty() {
                println!("[winlive say] {}", text);
            }
            let withdrawn = d["withdrawn"].as_bool().unwrap_or(false);
            render_say_caption(if withdrawn { "" } else { text });
        }
        "fl.mic.level" => {
            if let Some(level) = d["level"].as_u64() {
                crate::confirm_ui::push_mic_level(&sh.hud, level.min(100) as u8);
            }
        }
        "say.partial" => {
            push_hud_status(&sh.hud, "speaking", "");
        }
        "task.updated" => {
            let tid = d["task_id"].as_u64().unwrap_or(0);
            let st = d["state"].as_str().unwrap_or("");
            let prog = d["progress_text"].as_str().unwrap_or("");
            println!("[winlive task {}] state={} {}", tid, st, prog);
            match st {
                "queued" | "planning" => {
                    push_hud_status(&sh.hud, "thinking", prog);
                }
                "executing" => {
                    push_hud_status(&sh.hud, "executing", prog);
                }
                "paused" => push_hud_status(&sh.hud, "paused", prog),
                "waiting_user" => push_hud_status(&sh.hud, "waiting", prog),
                "done" => {
                    push_hud_status(&sh.hud, "listening", "Listening");
                    // Show meaningful planner completion summaries as bottom subtitles (skip internal L0 status strings)
                    let p = prog.trim();
                    let skip_p = p.starts_with("本地极速响应") || matches!(p, "" | "done" | "Done" | "已完成" | "ok" | "listening" | "Listening");
                    if !skip_p && p.chars().count() >= 3 {
                        render_say_caption(p);
                    }
                }
                "cancelled" | "failed" => {
                    push_hud_status(&sh.hud, "listening", "Listening");
                }
                _ => {}
            }
        }
        "fl.error" => {
            eprintln!("[winlive fl.error] code={} msg={}", d["code"], d["message"]);
        }
        _ => {}
    }
}

/// Wrap conversational text into <= max_lines visual lines (CJK char = 2 units, ASCII = 1).
/// Wrap conversational text into <= max_lines visual lines (CJK char = 2 units, ASCII = 1).
/// Breaks preferentially after punctuation/spaces and never leaves closing punctuation at line start.
fn wrap_say_caption_lines(text: &str, max_units: usize, max_lines: usize) -> Vec<String> {
    let clean = text.split_whitespace().collect::<Vec<_>>().join(" ");
    if clean.is_empty() {
        return Vec::new();
    }
    let chars: Vec<char> = clean.chars().collect();
    let n = chars.len();
    let mut lines: Vec<String> = Vec::new();
    let mut pos = 0usize;
    while pos < n {
        // Accumulate up to max_units from pos
        let mut end = pos;
        let mut units = 0usize;
        while end < n {
            let cu = if (chars[end] as u32) < 128 { 1 } else { 2 };
            if units + cu > max_units && end > pos {
                break;
            }
            units += cu;
            end += 1;
        }
        if end >= n {
            lines.push(chars[pos..n].iter().collect::<String>().trim().to_string());
            break;
        }
        // Try to break at a natural boundary (after punctuation or space) inside [pos+8, end]
        let mut brk = end;
        let min_b = pos + ((end - pos) / 2).max(1);
        for k in (min_b..end).rev() {
            if " ，,。！？!?；;、：:".contains(chars[k - 1]) {
                brk = k;
                break;
            }
        }
        // Never let a line START with closing punctuation: pull it onto previous line
        while brk < n && "，,。！？!?；;、”’）)】》」".contains(chars[brk]) {
            brk += 1;
        }
        let s: String = chars[pos..brk].iter().collect::<String>().trim().to_string();
        if !s.is_empty() {
            lines.push(s);
        }
        pos = brk;
        if lines.len() >= max_lines && pos < n {
            // Merge remaining tail into last line and mark ellipsis later
            let rem: String = chars[pos..].iter().collect();
            let last = format!("{} {}", lines[max_lines - 1], rem.trim());
            lines.truncate(max_lines);
            lines[max_lines - 1] = last;
            break;
        }
    }
    if lines.len() > max_lines {
        let overflow: String = lines[max_lines - 1..].join(" ");
        lines.truncate(max_lines);
        lines[max_lines - 1] = format!("{} {}", lines[max_lines - 1], overflow);
    }
    if lines.len() == max_lines && lines.len() > 0 {
        // Truncate visually long last line and append ellipsis
        let last = lines[max_lines - 1].clone();
        let mut u = 0usize;
        let mut out = String::new();
        for ch in last.chars() {
            let cu = if (ch as u32) < 128 { 1 } else { 2 };
            if u + cu > max_units - 2 {
                break;
            }
            u += cu;
            out.push(ch);
        }
        out = out.trim_end_matches(|c: char| "，,、 ".contains(c)).to_string();
        out.push('…');
        lines[max_lines - 1] = out;
    }
    lines.into_iter().filter(|s| !s.is_empty()).collect()
}

/// Render `say` text as fixed lower-center transparent subtitles (dark glyphs + soft white halo on the client).
/// Never follows cursor, never draws boxes/marks, never sends ink.draw from Python, auto-expires in 10s.
fn render_say_caption(text: &str) {
    use windows::Win32::UI::WindowsAndMessaging::{GetSystemMetrics, SM_CXSCREEN, SM_CYSCREEN};
    let (sw, sh) = unsafe { (GetSystemMetrics(SM_CXSCREEN).max(800) as f64, GetSystemMetrics(SM_CYSCREEN).max(600) as f64) };
    let lines = wrap_say_caption_lines(text, 52, 4);
    // Overwrite active line tags in place, then clear unused tail line tags
    for (i, ln) in lines.iter().enumerate() {
        let tag = format!("sys_say_sub_{}", i);
        let y = sh * 0.80 - (lines.len() as f64 - 1.0) * 22.0 + (i as f64) * 44.0;
        crate::annotate::draw_ink_tagged(
            None, "text", sw * 0.5, y, 0.0, 0.0, 0.0, 0.0,
            ln.as_str(), Some("#141820"), 10_000, Vec::new(), 26.0, tag.as_str(),
        );
    }
    for i in lines.len()..4 {
        let tag = format!("sys_say_sub_{}", i);
        crate::annotate::draw_ink_tagged(
            None, "erase_tag", 0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
            "", None, 100, Vec::new(), 4.0, tag.as_str(),
        );
    }
}

// Command channel queues stored in a global OnceLock after creation so `handle_inbound_text` stays lean.
struct Queues {
    fg: Arc<WorkQueue<WireFastCommand>>,
    uia: Arc<WorkQueue<WireFastCommand>>,
    wmsg: Arc<WorkQueue<WireFastCommand>>,
}

static QUEUES: OnceLock<Queues> = OnceLock::new();

fn enqueue_command(_sh: &Shared, cmd: WireFastCommand, is_fg: bool) {
    if let Some(qs) = QUEUES.get() {
        match cmd.channel.as_str() {
            "foreground" => qs.fg.push(cmd),
            "uia" => qs.uia.push(cmd),
            "window_msg" => qs.wmsg.push(cmd),
            _ => {
                let _ = is_fg;
            }
        }
    }
}

// ---------------------------------------------------------------------------
// Opt-in loopback control bridge (`--control-port`): JSON-lines over 127.0.0.1 TCP.
// Lets an external local UI or test harness submit text tasks, stream 16kHz PCM16
// audio (`kind=2` media frames) and PTT markers through this client's session.
// ---------------------------------------------------------------------------

fn start_control_bridge(port: u16, sh: Arc<Shared>) {
    use std::io::{Read, Write};
    let _ = std::thread::Builder::new().name("winlive-ctl-bridge".into()).spawn(move || {
        let listener = match std::net::TcpListener::bind(("127.0.0.1", port)) {
            Ok(l) => l,
            Err(e) => {
                eprintln!("[winlive ctl] bind 127.0.0.1:{} failed: {}", port, e);
                return;
            }
        };
        listener.set_nonblocking(true).ok();
        eprintln!("[winlive ctl] listening on 127.0.0.1:{}", port);
        let mut clients: Vec<(std::net::TcpStream, Vec<u8>)> = Vec::new();

        while sh.running.load(Ordering::SeqCst) {
            while let Ok((stream, _addr)) = listener.accept() {
                stream.set_nonblocking(true).ok();
                stream.set_nodelay(true).ok();
                clients.push((stream, Vec::new()));
            }

            let mut idx = 0;
            while idx < clients.len() {
                let mut closed = false;
                {
                    let (stream, buf) = &mut clients[idx];
                    let mut tmp = [0u8; 65536];
                    loop {
                        match stream.read(&mut tmp) {
                            Ok(0) => {
                                closed = true;
                                break;
                            }
                            Ok(n) => {
                                buf.extend_from_slice(&tmp[..n]);
                                if buf.len() > 16 * 1024 * 1024 {
                                    closed = true;
                                    break;
                                }
                            }
                            Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => break,
                            Err(_) => {
                                closed = true;
                                break;
                            }
                        }
                    }

                    if !closed {
                        while let Some(pos) = buf.iter().position(|b| *b == b'\n') {
                            let line: Vec<u8> = buf.drain(..=pos).collect();
                            let line = &line[..line.len().saturating_sub(1)];
                            let mut reply_ok = true;
                            if let Ok(v) = serde_json::from_slice::<Value>(line) {
                                handle_control_line(&sh, &v);
                            } else {
                                reply_ok = false;
                            }
                            let _ = stream.write_all(if reply_ok { b"ok\n" } else { b"err\n" });
                        }
                    }
                }
                if closed {
                    clients.remove(idx);
                } else {
                    idx += 1;
                }
            }
            std::thread::sleep(Duration::from_millis(5));
        }
    });
}

fn decode_hex(s: &str) -> Option<Vec<u8>> {
    if s.len() % 2 != 0 {
        return None;
    }
    let bytes = s.as_bytes();
    let mut out = Vec::with_capacity(s.len() / 2);
    let val = |c: u8| -> Option<u8> {
        match c {
            b'0'..=b'9' => Some(c - b'0'),
            b'a'..=b'f' => Some(c - b'a' + 10),
            b'A'..=b'F' => Some(c - b'A' + 10),
            _ => None,
        }
    };
    let mut i = 0;
    while i < bytes.len() {
        let hi = val(bytes[i])?;
        let lo = val(bytes[i + 1])?;
        out.push((hi << 4) | lo);
        i += 2;
    }
    Some(out)
}

fn handle_control_line(sh: &Arc<Shared>, v: &Value) {
    let op = v["op"].as_str().unwrap_or("");
    match op {
        "task" => {
            let text = v["text"].as_str().unwrap_or("").to_string();
            if text.is_empty() {
                return;
            }
            let req_id = unique_id("req_").chars().take(40).collect::<String>();
            let mut d = json!({
                "request_id": req_id,
                "text": text.chars().take(19000).collect::<String>(),
                "view_key": v["view_key"].as_u64().unwrap_or(0),
            });
            if let Some(m) = v["mode"].as_str() {
                if matches!(m, "dry-run" | "background" | "drive" | "guide") {
                    d["mode"] = json!(m);
                }
            }
            send_json(sh, "fl.task.submit", d);
        }
        "task_control" => {
            let tid = v["task_id"].as_u64().unwrap_or(0);
            let scope = v["scope"].as_str().unwrap_or("task");
            let op_name = v["op_name"].as_str().unwrap_or("cancel");
            if matches!(scope, "task" | "foreground" | "all") && matches!(op_name, "pause" | "resume" | "cancel") {
                send_json(sh, "fl.task.control", json!({"task_id": tid, "scope": scope, "op": op_name}));
            }
        }
        "ptt_start" => {
            let uid = v["utterance_id"].as_str().unwrap_or("").to_string();
            let uid = if uid.is_empty() { unique_id("ptt_") } else { uid.chars().take(64).collect() };
            send_json(sh, "fl.ptt.start", json!({"utterance_id": uid}));
        }
        "ptt_end" => {
            let uid = v["utterance_id"].as_str().unwrap_or("ptt").to_string();
            let uid = if uid.is_empty() { "ptt" } else { &uid[..uid.len().min(64)] };
            send_json(sh, "fl.ptt.end", json!({"utterance_id": uid}));
        }
        "pcm_hex" => {
            if let Some(pcm) = v["hex"].as_str().and_then(decode_hex) {
                // Server enforces <= 6400 bytes (200ms of 16kHz PCM16) per audio frame
                for chunk in pcm.chunks(1280) {
                    let seq_u = sh.audio_seq.fetch_add(1, Ordering::SeqCst) + 1;
                    if seq_u >= u32::MAX as u64 {
                        sh.audio_seq.store(1, Ordering::SeqCst);
                        continue;
                    }
                    let mut bin = pack_media_header(crate::proto::KIND_AUDIO_IN, unix_secs(), seq_u as u32, 0);
                    bin.extend_from_slice(chunk);
                    let _ = sh.out_tx.send(OutMsg::Binary(bin));
                }
            }
        }
        _ => {}
    }
}

// ---------------------------------------------------------------------------
// Entry point
// ---------------------------------------------------------------------------

fn env_or(key: &str, default: &str) -> String {
    std::env::var(key).unwrap_or_else(|_| default.to_string())
}

pub fn run_from_env() -> i32 {
    let args: Vec<String> = std::env::args().collect();
    let mut url = env_or("FASTLANE_BRAIN_URL", "ws://127.0.0.1:8765/fastlane/v1/session");
    let mut mode = env_or("WINLIVE_MODE", "drive");
    let mut auto_tasks: Vec<String> = Vec::new();
    if let Ok(t) = std::env::var("WINLIVE_AUTO_TASK") {
        if !t.trim().is_empty() {
            auto_tasks.push(t);
        }
    }
    let mut i = 1;
    while i < args.len() {
        match args[i].as_str() {
            "--brain" | "--url" if i + 1 < args.len() => {
                url = args[i + 1].clone();
                i += 1;
            }
            "--mode" if i + 1 < args.len() => {
                mode = args[i + 1].clone();
                i += 1;
            }
            "--task" if i + 1 < args.len() => {
                auto_tasks.push(args[i + 1].clone());
                i += 1;
            }
            _ => {}
        }
        i += 1;
    }
    if !url.contains(FASTLANE_PATH) {
        url = format!("{}/{}", url.trim_end_matches('/'), FASTLANE_PATH.trim_start_matches('/'));
    }

    if let Err(e) = win::init() {
        eprintln!("[winlive] win::init failed: {}", e);
        return 2;
    }
    // Pre-initialize UIAutomationCore singleton on main thread before spawning parallel UIA workers.
    for _ in 0..4 {
        match freefall_windows::win::ax::WinAx::new(true) {
            Ok(ax) => {
                drop(ax);
                break;
            }
            Err(e) => {
                eprintln!("[winlive] UIA prewarm retry: {}", e);
                std::thread::sleep(Duration::from_millis(50));
            }
        }
    }

    let ledger = Arc::new(InputLedger::new());
    let wd = watchdog::start(Arc::clone(&ledger));
    overlay::start_overlay_thread();

    let owner_token = std::env::var("FREEFALL_OWNER_TOKEN").ok().filter(|s| !s.is_empty());
    let role = if owner_token.is_some() { "app" } else { "local-client" };
    let mut create_data = json!({
        "v_proto": 1,
        "client_kind": "winlive",
        "role": role,
        "modes": ["dry-run", "background", "drive"],
        "mode": mode,
        "drive_consent": mode == "drive",
        "capabilities": ["fastlane.v1", "ax.query", "trusted_confirm"],
        "views": [{"view_key": 0, "kind": "screen", "display_id": 1, "label": "主屏幕"}],
        "consent": {
            "accepted": true,
            "screen_to": ["local-brain"],
            "audio_to": ["local-brain"],
            "text_to": ["local-brain"],
        },
    });
    if let Some(tok) = &owner_token {
        let nonce_src = format!("{}:{}:{:?}", std::process::id(), unix_secs(), std::thread::current().id());
        let nonce = crate::sha::sha256_hex(nonce_src.as_bytes())[..32].to_string();
        let proof = owner_proof_hex(tok, OWNER_APP_DOMAIN, &nonce);
        create_data["owner_nonce"] = json!(nonce);
        create_data["owner_proof"] = json!(proof);
    }

    let mut ws = match LoopWs::connect(&url) {
        Ok(w) => w,
        Err(e) => {
            eprintln!("[winlive] connect to {} failed: {}", url, e);
            wd.stop.store(true, Ordering::SeqCst);
            return 3;
        }
    };
    let hello = make_envelope("session.create", create_data, None);
    if let Err(e) = ws.send_text(hello.to_string()) {
        eprintln!("[winlive] send session.create failed: {}", e);
        wd.stop.store(true, Ordering::SeqCst);
        return 3;
    }

    // Wait for session.created (timeout 10s)
    let hs_start = Instant::now();
    let session_id: String = loop {
        if hs_start.elapsed() > Duration::from_secs(10) {
            eprintln!("[winlive] timed out waiting for session.created; close={}", ws.close_reason);
            wd.stop.store(true, Ordering::SeqCst);
            return 4;
        }
        match ws.recv() {
            Ok(Some(Message::Text(t))) => {
                if let Ok(env) = serde_json::from_str::<RawEnvelope>(t.as_str()) {
                    if env.type_ == "session.created" {
                        let sid = env.data["session_id"].as_str().unwrap_or("").to_string();
                        eprintln!(
                            "[winlive] session.created id={} features={}",
                            sid, env.data["features"]
                        );
                        break sid;
                    } else if env.type_ == "fl.error" {
                        eprintln!("[winlive] server fl.error during handshake: {}", env.data);
                    }
                }
            }
            Ok(Some(_)) => {}
            Ok(None) => {
                if !ws.close_reason.is_empty() {
                    eprintln!("[winlive] closed during handshake: {}", ws.close_reason);
                    wd.stop.store(true, Ordering::SeqCst);
                    return 4;
                }
                std::thread::sleep(Duration::from_millis(2));
            }
            Err(e) => {
                eprintln!("[winlive] error during handshake: {} close={}", e, ws.close_reason);
                wd.stop.store(true, Ordering::SeqCst);
                return 4;
            }
        }
    };

    let (out_tx, out_rx) = std::sync::mpsc::channel::<OutMsg>();
    let protected_hwnds = Arc::new(Mutex::new(HashSet::new()));
    let open_dialogs = Arc::new(AtomicUsize::new(0));
    let withdrawn = Arc::new(Mutex::new(HashMap::new()));
    let hud = start_top_hud(ConfirmUiShared {
        protected_hwnds: Arc::clone(&protected_hwnds),
        open_dialogs: Arc::clone(&open_dialogs),
        withdrawn: Arc::clone(&withdrawn),
        out_tx: out_tx.clone(),
    });
    crate::ai_cursor::start_ai_cursor(Arc::clone(&protected_hwnds));
    crate::annotate::start_annotate_thread(Arc::clone(&protected_hwnds));
    let (capture_request, capture_rx) = std::sync::mpsc::sync_channel(1);
    let (ax_tx, ax_rx) = std::sync::mpsc::channel();
    let sh = Arc::new(Shared {
        mode_ceiling: mode.clone(),
        session_id: Mutex::new(session_id.clone()),
        out_tx,
        safety: Mutex::new(SafetyLocal::new(&mode, std::process::id())),
        lease_mgr: LeaseManager::new(),
        jobs: Mutex::new(JobRegistry::default()),
        frame_cache: FrameGeomCache::new(),
        capture_request,
        ax_tx,
        ax_refresh_pending: AtomicBool::new(false),
        tables: Arc::new(SharedTableCache::default()),
        ledger: Arc::clone(&ledger),
        protected_hwnds,
        open_dialogs,
        withdrawn,
        hud,
        audio_seq: std::sync::atomic::AtomicU64::new(0),
        running: AtomicBool::new(true),
    });

    let fg_q = WorkQueue::new();
    let uia_q = WorkQueue::new();
    let wmsg_q = WorkQueue::new();
    QUEUES.set(Queues {
        fg: Arc::clone(&fg_q),
        uia: Arc::clone(&uia_q),
        wmsg: Arc::clone(&wmsg_q),
    })
    .ok();

    start_foreground_worker(Arc::clone(&sh), fg_q);
    start_uia_workers(Arc::clone(&sh), uia_q, 4);
    start_wmsg_workers(Arc::clone(&sh), wmsg_q, 2);
    start_capture_thread(Arc::clone(&sh), 0, 1, env_or("WINLIVE_FRAME_INTERVAL_MS", "150").parse().unwrap_or(150), capture_rx);
    start_ax_thread(Arc::clone(&sh), ax_rx);
    start_monitor_and_state_thread(Arc::clone(&sh));

    let ctl_port_str = env_or("WINLIVE_CONTROL_PORT", "");
    if !ctl_port_str.is_empty() {
        if let Ok(p) = ctl_port_str.parse::<u16>() {
            if p > 0 {
                start_control_bridge(p, Arc::clone(&sh));
            }
        }
    }
    for w in 1..args.len() {
        if args[w] == "--control-port" && w + 1 < args.len() {
            if let Ok(p) = args[w + 1].parse::<u16>() {
                if p > 0 {
                    start_control_bridge(p, Arc::clone(&sh));
                }
            }
        }
    }

    // Optional automatic text task submission thread (CLI `--task` or WINLIVE_AUTO_TASK / WINLIVE_TASK_FILE)
    if let Ok(tf) = std::env::var("WINLIVE_TASK_FILE") {
        if let Ok(content) = std::fs::read_to_string(&tf) {
            for line in content.lines() {
                let t = line.trim();
                if !t.is_empty() && !t.starts_with('#') {
                    auto_tasks.push(t.to_string());
                }
            }
        }
    }
    if !auto_tasks.is_empty() {
        let sh_t = Arc::clone(&sh);
        let interval_ms: u64 = env_or("WINLIVE_TASK_INTERVAL_MS", "2000").parse().unwrap_or(2000);
        let initial_delay_ms: u64 = env_or("WINLIVE_TASK_INITIAL_DELAY_MS", "600").parse().unwrap_or(600);
        let _ = std::thread::Builder::new().name("winlive-task-submitter".into()).spawn(move || {
            std::thread::sleep(Duration::from_millis(initial_delay_ms));
            for text in auto_tasks {
                if !sh_t.running.load(Ordering::SeqCst) {
                    break;
                }
                let req_id = unique_id("req_").chars().take(64).collect::<String>();
                send_json(&sh_t, "fl.task.submit", json!({
                    "request_id": req_id,
                    "text": text,
                    "view_key": 0,
                }));
                std::thread::sleep(Duration::from_millis(interval_ms.max(200)));
            }
        });
    }

    // Main WS event loop
    let mut last_housekeep = Instant::now();
    loop {
        wd.beat(&ledger);
        if !sh.running.load(Ordering::SeqCst) {
            break;
        }

        // 1. Drain outbound queue (bounded per round so inbound cancel never starves)
        for _ in 0..200 {
            match out_rx.try_recv() {
                Ok(OutMsg::Text(s)) => {
                    if let Err(e) = ws.send_text(s) {
                        eprintln!("[winlive] outbound send failed: {}", e);
                        sh.running.store(false, Ordering::SeqCst);
                        break;
                    }
                }
                Ok(OutMsg::Binary(b)) => {
                    if let Err(e) = ws.send_bin(b) {
                        eprintln!("[winlive] outbound binary send failed: {}", e);
                        sh.running.store(false, Ordering::SeqCst);
                        break;
                    }
                }
                Err(std::sync::mpsc::TryRecvError::Empty) => break,
                Err(std::sync::mpsc::TryRecvError::Disconnected) => {
                    sh.running.store(false, Ordering::SeqCst);
                    break;
                }
            }
        }
        ws.flush();
        wd.beat(&ledger);

        // 2. Read inbound
        match ws.recv() {
            Ok(Some(Message::Text(t))) => {
                let _msg_t0 = Instant::now();
                handle_inbound_text(t.as_str(), &sh);
                let _msg_dt = _msg_t0.elapsed().as_millis();
                if _msg_dt >= 80 {
                    let head: String = t.chars().take(90).collect();
                    eprintln!("[winlive slow_msg] dt_ms={} head={}", _msg_dt, head);
                }
            }
            Ok(Some(Message::Binary(_))) => {} // server does not send binary to winlive
            Ok(Some(Message::Close(_))) | Ok(None) if !ws.close_reason.is_empty() => {
                eprintln!("[winlive] server closed connection: {}", ws.close_reason);
                sh.running.store(false, Ordering::SeqCst);
                break;
            }
            Ok(None) => {}
            Ok(Some(_)) => {}
            Err(e) => {
                eprintln!("[winlive] ws recv error: {}", e);
                sh.running.store(false, Ordering::SeqCst);
                break;
            }
        }

        wd.beat(&ledger);

        // 3. Housekeeping every 40ms (ui_input_hold flag from open dialogs, lease timeout)
        if last_housekeep.elapsed() >= Duration::from_millis(40) {
            last_housekeep = Instant::now();
            let open_cnt = sh.open_dialogs.load(Ordering::SeqCst);
            if let Ok(mut s) = sh.safety.lock() {
                s.ui_input_hold = open_cnt > 0;
            }
            if let Some(lease) = sh.lease_mgr.active_clone() {
                if sh.ledger.now_ms() > lease.deadline_ms {
                    lease.cancel.store(true, Ordering::SeqCst);
                    release_everything(&ledger);
                    close_and_notify_lease(&sh, &lease.lease_id, "lease_timeout");
                }
            }
        }
    }

    // Shutdown cleanup: never leave keys/buttons held
    sh.running.store(false, Ordering::SeqCst);
    ledger.global_stop.store(true, Ordering::SeqCst);
    let _ = sh.lease_mgr.close_all();
    release_everything(&ledger);
    wd.stop.store(true, Ordering::SeqCst);
    0
}

#[cfg(test)]
mod say_caption_tests {
    use super::wrap_say_caption_lines;

    #[test]
    fn wraps_long_answer_into_bounded_bottom_lines() {
        let s = "我能帮你打开软件、输入文字、点击按钮，也可以随时听你改口。".repeat(6);
        let lines = wrap_say_caption_lines(&s, 52, 4);
        assert!(!lines.is_empty() && lines.len() <= 4);
        assert!(lines.iter().all(|l| !l.is_empty()));
        for l in &lines {
            assert!(!l.starts_with('，') && !l.starts_with('。') && !l.starts_with('、'), "line starts with punctuation: {}", l);
        }
    }

    #[test]
    fn empty_or_whitespace_gives_no_lines() {
        assert!(wrap_say_caption_lines("", 52, 4).is_empty());
        assert!(wrap_say_caption_lines("   ", 52, 4).is_empty());
    }
}
