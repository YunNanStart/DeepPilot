//! UIA element table reader (`ax.elements` + `fl_meta`, single- or multi-process merged)
//! and element command execution with per-element target process routing.
use std::collections::{HashMap, HashSet, VecDeque};
use std::sync::{Arc, Mutex};

use freefall_client_core::backend::{Accessibility, AxAction};
use freefall_client_core::lines::{self, Line};
use freefall_client_core::privacy::{self, TargetBinding};
use freefall_client_core::protocol::AxElement;
use freefall_windows::uia::{self, UiaElement};
use freefall_windows::win::ax::WinAx;
use freefall_windows::win::probe;
use serde_json::{json, Value};
use windows::Win32::Foundation::POINT;
use windows::Win32::UI::WindowsAndMessaging::{GetAncestor, WindowFromPoint, GA_ROOT};

use crate::fast_input::{post_events_fast, InputLedger};
use crate::proto::ElementRef;

const MAX_CACHED_TABLES: usize = 64;
const MAX_MERGED_ROWS: usize = 150;

pub struct CachedTable {
    pub table_id: String,
    pub pid: u32,
    pub pid_start: u64,
    pub elements: Vec<AxElement>,
    pub region: [f64; 4],
    pub frame: [u32; 2],
    pub el_pid: HashMap<u32, (u32, u64)>,
}

impl CachedTable {
    pub fn binding_for(&self, n: u32) -> (u32, u64) {
        self.el_pid.get(&n).copied().unwrap_or((self.pid, self.pid_start))
    }
}

#[derive(Default)]
pub struct SharedTableCache {
    inner: Mutex<TableCacheInner>,
}

#[derive(Default)]
struct TableCacheInner {
    map: HashMap<String, Arc<CachedTable>>,
    order: VecDeque<String>,
}

impl SharedTableCache {
    pub fn put(&self, ct: Arc<CachedTable>) {
        if let Ok(mut g) = self.inner.lock() {
            if !g.map.contains_key(&ct.table_id) {
                g.order.push_back(ct.table_id.clone());
            }
            g.map.insert(ct.table_id.clone(), ct);
            while g.order.len() > MAX_CACHED_TABLES {
                if let Some(old) = g.order.pop_front() {
                    g.map.remove(&old);
                }
            }
        }
    }

    pub fn get(&self, table_id: &str) -> Option<Arc<CachedTable>> {
        self.inner.lock().ok()?.map.get(table_id).cloned()
    }
}

fn clip_chars(s: &str, max: usize) -> String {
    s.chars().take(max).collect()
}

fn sanitize_elements(list: &mut [AxElement]) {
    for e in list.iter_mut() {
        e.role = clip_chars(&e.role, 64);
        if e.role.is_empty() {
            e.role = "group".to_string();
        }
        e.title = e.title.as_ref().map(|s| clip_chars(s, 200));
        e.label = e.label.as_ref().map(|s| clip_chars(s, 200));
        e.placeholder = e.placeholder.as_ref().map(|s| clip_chars(s, 200));
        e.id = e.id.as_ref().map(|s| clip_chars(s, 200));
        e.value = e.value.as_ref().map(|s| clip_chars(s, 200));
        e.dialog = e.dialog.as_ref().map(|s| clip_chars(s, 512));
        e.x = e.x.clamp(-100000, 100000);
        e.y = e.y.clamp(-100000, 100000);
        e.w = e.w.clamp(0, 100000);
        e.h = e.h.clamp(0, 100000);
    }
}

fn uia_identity(e: &UiaElement) -> (String, Option<String>, Option<String>, Option<String>) {
    if e.is_password {
        return ("password".to_string(), None, None, None);
    }
    let non_empty = |s: &str| if s.trim().is_empty() { None } else { Some(clip_chars(s, 200)) };
    (
        uia::role(e.control_type).to_string(),
        non_empty(&e.name),
        non_empty(&e.help_text),
        non_empty(&e.automation_id),
    )
}

fn ax_identity(e: &AxElement) -> (String, Option<String>, Option<String>, Option<String>) {
    (e.role.clone(), e.title.clone(), e.label.clone(), e.id.clone())
}

fn flatten_uia<'a>(e: &'a UiaElement, out: &mut Vec<&'a UiaElement>) {
    out.push(e);
    for c in &e.children {
        flatten_uia(c, out);
    }
}

fn el_actions(ax: &WinAx, ue: &UiaElement) -> Vec<String> {
    if ue.is_password || !ue.is_enabled {
        return Vec::new();
    }
    let mut e = ue.clone();
    e.patterns = ax.patterns_for(&ue);
    let mut acts = Vec::new();
    if let Ok(act) = uia::plan_act(&e, &AxAction::Press, None, false) {
        let s = match act {
            uia::UiaAct::Invoke => Some("invoke"),
            uia::UiaAct::Toggle => Some("toggle"),
            uia::UiaAct::Select => Some("select"),
            uia::UiaAct::Expand => Some("expand"),
            uia::UiaAct::DefaultAction => Some("default_action"),
            _ => None,
        };
        if let Some(s) = s {
            acts.push(s.to_string());
        }
    }
    if uia::plan_act(&e, &AxAction::Insert("x".to_string()), Some("cur"), false).is_ok() {
        acts.push("set_value".to_string());
    }
    if uia::plan_act(&e, &AxAction::Focus, None, false).is_ok() {
        acts.push("focus".to_string());
    }
    acts
}

pub struct UiaEngine {
    pub ax: WinAx,
    pub is_background: bool,
    pub protected_hwnds: Arc<Mutex<HashSet<isize>>>,
    table_counter: u64,
    last_published: Option<(String, String)>,
}

impl UiaEngine {
    /// `background = true` for strict background UIA workers; `false` for foreground element fallback.
    pub fn new(background: bool, protected_hwnds: Arc<Mutex<HashSet<isize>>>) -> Result<Self, String> {
        let mut last_err = String::new();
        for attempt in 0..6 {
            match WinAx::new(background) {
                Ok(ax) => {
                    return Ok(Self {
                        ax,
                        is_background: background,
                        protected_hwnds,
                        table_counter: 0,
                        last_published: None,
                    });
                }
                Err(e) => {
                    last_err = e;
                    std::thread::sleep(std::time::Duration::from_millis(30 * (attempt + 1) as u64));
                }
            }
        }
        Err(last_err)
    }

    fn acts_for_rows(&self, table: &[AxElement]) -> HashMap<u32, Vec<String>> {
        let mut uia_rows = Vec::new();
        for r in self.ax.last_uia_tree() {
            flatten_uia(r, &mut uia_rows);
        }
        let mut used: Vec<bool> = vec![false; uia_rows.len()];
        let mut out: HashMap<u32, Vec<String>> = HashMap::new();
        for el in table {
            let Some(n) = el.n else { continue };
            let eid = ax_identity(el);
            let mut found_acts: Vec<String> = Vec::new();
            for (i, ue) in uia_rows.iter().enumerate() {
                if used[i] {
                    continue;
                }
                let close = (ue.rect[0] - el.x).abs() <= 1
                    && (ue.rect[1] - el.y).abs() <= 1
                    && (ue.rect[2] - el.w).abs() <= 1
                    && (ue.rect[3] - el.h).abs() <= 1;
                if close && uia_identity(ue) == eid {
                    used[i] = true;
                    found_acts = el_actions(&self.ax, ue);
                    break;
                }
            }
            out.insert(n, found_acts);
        }
        out
    }

    pub fn build_elements_payload(
        &mut self,
        target: TargetBinding,
        view_key: u64,
        frame_seq: u32,
        region: [f64; 4],
        frame_wh: [u32; 2],
        topology_rev: u64,
        query_id: Option<&str>,
    ) -> Result<(Value, Arc<CachedTable>), String> {
        self.build_merged_elements_payload(
            &[(target.pid, target.start_time)], view_key, frame_seq, region, frame_wh, topology_rev, query_id,
        )
    }

    /// Build ONE unified element table across multiple visible app windows so model can address
    /// multiple processes without window switching. `el_proc` in fl_meta maps each #n to its own PID.
    pub fn build_merged_elements_payload(
        &mut self,
        targets: &[(u32, u64)],
        view_key: u64,
        frame_seq: u32,
        region: [f64; 4],
        frame_wh: [u32; 2],
        topology_rev: u64,
        query_id: Option<&str>,
    ) -> Result<(Value, Arc<CachedTable>), String> {
        let own_pid = std::process::id();
        let mut seen_pids: HashSet<u32> = HashSet::new();
        let mut ordered_targets: Vec<(u32, u64)> = Vec::new();
        for &(pid, st) in targets {
            if pid == 0 || pid == own_pid || seen_pids.contains(&pid) {
                continue;
            }
            if probe::start_time(pid) != Some(st) {
                continue; // process exited / changed
            }
            seen_pids.insert(pid);
            ordered_targets.push((pid, st));
            if ordered_targets.len() >= 5 {
                break; // bound UIA read cost
            }
        }
        if ordered_targets.is_empty() {
            return Err("protected_window: no eligible target process for table".into());
        }

        let mut merged_rows: Vec<AxElement> = Vec::new();
        let mut merged_off: Vec<AxElement> = Vec::new();
        let mut merged_acts_by_new_n: Vec<Vec<String>> = Vec::new();
        let mut el_pid: HashMap<u32, (u32, u64)> = HashMap::new();
        let mut any_truncated = false;

        struct Bucket {
            rows: Vec<AxElement>,
            acts: HashMap<u32, Vec<String>>,
            pid: u32,
            st: u64,
        }
        let mut buckets: Vec<Bucket> = Vec::new();
        for &(pid, st) in &ordered_targets {
            let binding = TargetBinding { pid, start_time: st };
            let Ok(tree) = self.ax.tree(binding, region, frame_wh) else {
                continue;
            };
            let (mut t_rows, t_trunc) = privacy::element_table(&tree, binding, frame_wh);
            let mut off_rows = privacy::gate_table(&tree, binding, frame_wh, &t_rows);
            off_rows.truncate(40);
            sanitize_elements(&mut t_rows);
            sanitize_elements(&mut off_rows);
            let acts_map = self.acts_for_rows(&t_rows);
            if t_trunc {
                any_truncated = true;
            }
            for mut orow in off_rows {
                orow.n = None;
                merged_off.push(orow);
            }
            buckets.push(Bucket {
                rows: t_rows, acts: acts_map, pid, st,
            });
        }
        if merged_off.len() > 80 {
            merged_off.truncate(80);
        }

        // Round-robin across target processes so one huge Electron app cannot starve smaller windows.
        any_truncated |= buckets.iter().map(|b| b.rows.len()).sum::<usize>() > MAX_MERGED_ROWS;
        // Controls are sorted first in each process's table, so top prompt rows cover every window.
        let max_bucket_len = buckets.iter().map(|b| b.rows.len()).max().unwrap_or(0);
        for pass_idx in 0..max_bucket_len {
            if merged_rows.len() >= MAX_MERGED_ROWS {
                break;
            }
            for b in &buckets {
                if merged_rows.len() >= MAX_MERGED_ROWS {
                    break;
                }
                if let Some(row) = b.rows.get(pass_idx) {
                    let mut row = row.clone();
                    let old_n = row.n.unwrap_or(0);
                    let new_n = (merged_rows.len() + 1) as u32;
                    let acts = b.acts.get(&old_n).cloned().unwrap_or_default();
                    row.n = Some(new_n);
                    merged_rows.push(row);
                    merged_acts_by_new_n.push(acts);
                    el_pid.insert(new_n, (b.pid, b.st));
                }
            }
        }

        self.table_counter += 1;
        // HashMap iteration is randomized. Serialize bindings in row order and
        // include every safety-relevant input, including offscreen gate context.
        let bindings: Vec<_> = (1..=merged_rows.len() as u32).map(|n| el_pid[&n]).collect();
        let signature = serde_json::to_vec(&(
            view_key, topology_rev, region, frame_wh, any_truncated, &merged_rows,
            &merged_off, bindings, &merged_acts_by_new_n,
        )).map_err(|e| e.to_string())?;
        let sig = crate::sha::sha256_hex(&signature);

        if query_id.is_none() {
            let prev_id_opt = self.last_published.as_ref().and_then(|(prev_sig, prev_id)| {
                if *prev_sig == sig { Some(prev_id.clone()) } else { None }
            });
            if let Some(prev_id) = prev_id_opt {
                let pid0 = el_pid.get(&1).map(|x| x.0).unwrap_or(ordered_targets[0].0);
                let ps0 = el_pid.get(&1).map(|x| x.1).unwrap_or(ordered_targets[0].1);
                let ct = Arc::new(CachedTable {
                    table_id: prev_id.clone(),
                    pid: pid0,
                    pid_start: ps0,
                    elements: merged_rows,
                    region,
                    frame: frame_wh,
                    el_pid,
                });
                self.last_published = Some((sig, prev_id.clone()));
                let data = json!({
                    "view_key": view_key,
                    "table": prev_id,
                    "frame_seq": frame_seq,
                    "frame": frame_wh,
                    "elements": [],
                    "unchanged": true,
                    "ok": true,
                });
                return Ok((data, ct));
            }
        }

        let table_id = format!("t_{}_{}", self.table_counter, frame_seq);
        let mut el_proc = serde_json::Map::new();
        let mut procs = serde_json::Map::new();
        let mut el_act = serde_json::Map::new();
        for (n, (pid, st)) in el_pid.iter() {
            el_proc.insert(n.to_string(), json!(*pid));
            procs.insert(pid.to_string(), json!(*st));
        }
        for (i, acts) in merged_acts_by_new_n.iter().enumerate() {
            el_act.insert((i + 1).to_string(), json!(acts));
        }
        let fl_meta = json!({
            "topology_rev": topology_rev,
            "procs": procs,
            "el_proc": el_proc,
            "el_act": el_act,
        });

        let mut data = json!({
            "view_key": view_key,
            "table": table_id,
            "frame_seq": frame_seq,
            "frame": frame_wh,
            "elements": serde_json::to_value(&merged_rows).unwrap_or(json!([])),
            "offscreen": serde_json::to_value(&merged_off).unwrap_or(json!([])),
            "fl_meta": fl_meta,
            "ok": true,
        });
        if any_truncated {
            data["truncated"] = json!(true);
        }
        if let Some(q) = query_id {
            data["query_id"] = json!(clip_chars(q, 64));
        }

        let pid0 = el_pid.get(&1).map(|x| x.0).unwrap_or(ordered_targets[0].0);
        let ps0 = el_pid.get(&1).map(|x| x.1).unwrap_or(ordered_targets[0].1);
        let ct = Arc::new(CachedTable {
            table_id: table_id.clone(),
            pid: pid0,
            pid_start: ps0,
            elements: merged_rows,
            region,
            frame: frame_wh,
            el_pid,
        });
        // An explicit query also replaces the receiver's latest full table.
        self.last_published = Some((sig, table_id));
        Ok((data, ct))
    }

    pub fn focus_is_password(&mut self, target: TargetBinding, region: [f64; 4], frame_wh: [u32; 2]) -> bool {
        match self.ax.tree(target, region, frame_wh) {
            Ok(tree) => privacy::types_into_secure(&tree, target, None),
            Err(_) => true,
        }
    }

    #[allow(clippy::too_many_arguments)]
    pub fn execute_element_command(
        &mut self,
        cmd_line: &str,
        el_ref: &ElementRef,
        overwrite: bool,
        tables: &SharedTableCache,
        ledger: &InputLedger,
        cancel_check: &dyn Fn() -> Option<String>,
    ) -> (String, Option<String>, String, u64) {
        let parsed = match lines::parse(cmd_line) {
            Ok(p) => p,
            Err(e) => {
                return (
                    "not_dispatched".into(),
                    Some(format!("bad_command: {}", clip_chars(&e, 180))),
                    String::new(),
                    0,
                )
            }
        };
        let action = match &parsed {
            Line::PressElement { n } if *n == el_ref.n => AxAction::Press,
            Line::TypeElement { n, text } if *n == el_ref.n => AxAction::Insert(text.clone()),
            Line::FocusElement { n } if *n == el_ref.n => AxAction::Focus,
            Line::PressElement { .. } | Line::TypeElement { .. } | Line::FocusElement { .. } => {
                return ("not_dispatched".into(), Some("bad_command: element id differs from table reference".into()), String::new(), 0);
            }
            _ => return ("not_dispatched".into(), Some("bad_command: line is not an element command".into()), String::new(), 0),
        };

        let Some(ct) = tables.get(&el_ref.table) else {
            return ("not_dispatched".into(), Some("stale_target: element table no longer cached".into()), String::new(), 0);
        };
        let Some((el_pid, el_ps)) = ct.el_pid.get(&el_ref.n).copied().or(Some(ct.binding_for(el_ref.n))) else {
            return ("not_dispatched".into(), Some("stale_target: element has no owner pid".into()), String::new(), 0);
        };
        let target = TargetBinding { pid: el_pid, start_time: el_ps };
        if target.pid == std::process::id() || probe::start_time(target.pid) != Some(target.start_time) {
            return ("not_dispatched".into(), Some("stale_target: target process exited or protected".into()), String::new(), 0);
        }
        let Some(cached_el) = ct.elements.iter().find(|e| e.n == Some(el_ref.n)).cloned() else {
            return ("not_dispatched".into(), Some("stale_target: element id not in cached table".into()), String::new(), 0);
        };
        if matches!(action, AxAction::Insert(_)) && cached_el.role == "password" {
            return ("not_dispatched".into(), Some("password_manual_only: password field requires user typing".into()), String::new(), 0);
        }

        let cx = (ct.region[0] + (cached_el.x as f64 + cached_el.w as f64 * 0.5) * (ct.region[2] / ct.frame[0] as f64)).floor() as i32;
        let cy = (ct.region[1] + (cached_el.y as f64 + cached_el.h as f64 * 0.5) * (ct.region[3] / ct.frame[1] as f64)).floor() as i32;
        if self.is_protected_point(POINT { x: cx, y: cy }) {
            return ("not_dispatched".into(), Some("protected_window: element belongs to confirmation UI".into()), String::new(), 0);
        }
        if let Some(reason) = cancel_check() {
            return ("not_dispatched".into(), Some(reason), String::new(), 0);
        }

        let live_nodes = match self.ax.tree(target, ct.region, ct.frame) {
            Ok(n) => n,
            Err(e) => return ("not_dispatched".into(), Some(map_uia_err(&e, matches!(action, AxAction::Insert(_)))), String::new(), 0),
        };
        let (mut live_table, _) = privacy::element_table(&live_nodes, target, ct.frame);
        sanitize_elements(&mut live_table);

        let same = |a: &AxElement, b: &AxElement| {
            a.role == b.role
                && (a.title.as_ref(), a.label.as_ref(), a.placeholder.as_ref(), a.id.as_ref())
                    == (b.title.as_ref(), b.label.as_ref(), b.placeholder.as_ref(), b.id.as_ref())
                && (a.x - b.x).abs() <= 2
                && (a.y - b.y).abs() <= 2
                && (a.w - b.w).abs() <= 2
                && (a.h - b.h).abs() <= 2
        };
        let candidate = live_table
            .iter()
            .find(|fe| fe.n == Some(el_ref.n) && same(fe, &cached_el))
            .or_else(|| live_table.iter().find(|fe| same(fe, &cached_el)));
        let Some(candidate) = candidate.cloned() else {
            return ("not_dispatched".into(), Some("stale_target: element changed or gone".into()), String::new(), 0);
        };
        if matches!(action, AxAction::Insert(_)) && candidate.role == "password" {
            return ("not_dispatched".into(), Some("password_manual_only: password field never typed".into()), String::new(), 0);
        }
        if candidate.enabled == Some(false) && !matches!(action, AxAction::Focus) {
            return ("not_dispatched".into(), Some("element_disabled: element is disabled".into()), String::new(), 0);
        }

        if overwrite {
            if let AxAction::Insert(txt) = &action {
                if candidate.role == "password" {
                    return ("not_dispatched".into(), Some("password_manual_only: password field never typed".into()), String::new(), 0);
                }
                return match self.ax.set_value_exact(target, &candidate, txt) {
                    Ok(via) => ("executed".into(), None, via.to_string(), txt.chars().count() as u64),
                    Err(e) => {
                        let msg = if e == "secure_text_refused" { "password_manual_only: password field refused".to_string() } else { map_uia_err(&e, false) };
                        ("not_dispatched".into(), Some(msg), String::new(), 0)
                    }
                };
            }
        }

        match self.ax.act(target, &candidate, &action) {
            Ok(via) => {
                if matches!(action, AxAction::Press) {
                    crate::ai_cursor::flash_target(cx as f64, cy as f64);
                }
                ("executed".into(), None, via.to_string(), 0)
            }
            Err(e) => {
                let mapped = map_uia_err(&e, matches!(action, AxAction::Insert(_)));
                if !self.is_background
                    && matches!(action, AxAction::Insert(_))
                    && !mapped.starts_with("password_manual_only")
                    && !mapped.starts_with("protected_window")
                {
                    if let Err(fe) = self.ax.act(target, &candidate, &AxAction::Focus) {
                        return ("not_dispatched".into(), Some(map_uia_err(&fe, true)), String::new(), 0);
                    }
                    if let AxAction::Insert(text) = &action {
                        let events = vec![freefall_client_core::plan::PlannedEvent::Unicode { text: text.clone() }];
                        let uc = freefall_windows::win::monitor::user_input_count();
                        let rep = post_events_fast(&events, ledger, cancel_check, uc);
                        let via = if rep.outcome == "executed" { "uia-focus+sendinput".to_string() } else { String::new() };
                        return (rep.outcome, rep.error, via, rep.typed_chars);
                    }
                }
                ("not_dispatched".into(), Some(mapped), String::new(), 0)
            }
        }
    }

    fn is_protected_point(&self, p: POINT) -> bool {
        let h = unsafe { WindowFromPoint(p) };
        if h.0 as isize == 0 {
            return false;
        }
        unsafe {
            let root = GetAncestor(h, GA_ROOT);
            let top = if root.0 as isize != 0 { root } else { h };
            if let Ok(set) = self.protected_hwnds.lock() {
                if set.contains(&(top.0 as isize)) || set.contains(&(h.0 as isize)) {
                    return true;
                }
            }
            probe::pid_of(top) == std::process::id()
        }
    }
}

pub fn map_uia_err(e: &str, is_type_insert: bool) -> String {
    let low = e.to_ascii_lowercase();
    if e.starts_with("background_focus") {
        return format!("background_focus: {}", clip_chars(e, 180));
    }
    if is_type_insert && (low.contains("password") || low.contains("secure")) {
        return "password_manual_only: password field typing refused".to_string();
    }
    if e.starts_with("stale_target") || low.contains("uia: the target app exited") || low.contains("stale_target") {
        return "stale_target: target element or process changed".to_string();
    }
    if low.contains("no press action") || low.contains("takes no text") || low.contains("could not read") {
        return "element_no_press: element action pattern unavailable".to_string();
    }
    if low.contains("read-only") {
        return "element_read_only: field is read-only".to_string();
    }
    if low.contains("disabled") {
        return "element_disabled: element is disabled".to_string();
    }
    format!("uia_refused: {}", clip_chars(e, 160))
}
