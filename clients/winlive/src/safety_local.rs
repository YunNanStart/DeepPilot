//! Client-local hard safety rules: mode ceiling, epoch floors (max converged),
//! op_id idempotency, confirmation tickets (single-use + 8-key hash + 400ms
//! foreground HID quiet), protected confirmation UI.
use std::collections::{HashMap, HashSet, VecDeque};

use crate::proto::{cmd_sha256, constant_time_eq_str, FastCommandResult, WireFastCommand};

#[derive(Debug, Clone, Copy)]
pub struct Floor {
    pub epoch: u64,
    pub revision: u64,
}

impl Floor {
    /// Whether this floor allows work stamped `(epoch, revision)`.
    fn allows(&self, epoch: u64, revision: u64) -> bool {
        epoch > self.epoch || (epoch == self.epoch && revision >= self.revision)
    }
}

#[derive(Debug, Clone)]
pub struct ConfirmTicket {
    pub confirm_id: String,
    pub task_id: u64,
    pub epoch: u64,
    pub revision: u64,
    pub cmd_sha256: String,
    pub begin_ms: u64,
    pub timeout_s: u64,
}

pub enum Admit {
    Execute,
    Duplicate(FastCommandResult),
    Refuse(FastCommandResult),
}

pub struct SafetyLocal {
    pub mode_ceiling: String,
    floors: HashMap<u64, Floor>,
    cancelled_tasks: HashSet<u64>,
    seen_ops: HashMap<String, FastCommandResult>,
    op_order: VecDeque<String>,
    pub confirm_tickets: HashMap<String, ConfirmTicket>,
    pub ui_input_hold: bool,
    pub esc_hold: bool,
    pub protected_hwnds: HashSet<isize>,
    pub own_pid: u32,
}

impl SafetyLocal {
    pub fn new(mode_ceiling: &str, own_pid: u32) -> Self {
        Self {
            mode_ceiling: mode_ceiling.to_string(),
            floors: HashMap::new(),
            cancelled_tasks: HashSet::new(),
            seen_ops: HashMap::new(),
            op_order: VecDeque::new(),
            confirm_tickets: HashMap::new(),
            ui_input_hold: false,
            esc_hold: false,
            protected_hwnds: HashSet::new(),
            own_pid,
        }
    }

    pub fn floor_for(&self, task_id: u64) -> Option<Floor> {
        self.floors.get(&task_id).copied()
    }

    pub fn handle_cancel(
        &mut self,
        scope: &str,
        task_id: Option<u64>,
        min_valid_epoch: u64,
        min_valid_revision: u64,
        confirm_ids: &[String],
        _cmd_ids: &[String],
    ) {
        for cid in confirm_ids {
            self.confirm_tickets.remove(cid);
        }
        if scope == "task" {
            if let Some(tid) = task_id {
                if min_valid_epoch > 0 {
                    let entry = self.floors.entry(tid).or_insert(Floor {
                        epoch: min_valid_epoch,
                        revision: min_valid_revision,
                    });
                    if min_valid_epoch > entry.epoch
                        || (min_valid_epoch == entry.epoch && min_valid_revision > entry.revision)
                    {
                        entry.epoch = min_valid_epoch;
                        entry.revision = min_valid_revision;
                    }
                    let fl = *entry;
                    self.confirm_tickets
                        .retain(|_, t| !(t.task_id == tid && !fl.allows(t.epoch, t.revision)));
                    self.cancelled_tasks.remove(&tid);
                    self.esc_hold = false;
                }
            }
        }
    }

    pub fn mark_escape_hold(&mut self) {
        self.esc_hold = true;
        self.confirm_tickets.clear();
    }

    fn refuse(&self, cmd: &WireFastCommand, code: &str) -> Admit {
        let mut r = cmd.result("not_dispatched", Some(code.to_string()), 0, true, 0.0, None);
        if let Some(e) = &mut r.error {
            *e = e.chars().take(500).collect();
        }
        Admit::Refuse(r)
    }

    pub fn admit_command(&mut self, cmd: &WireFastCommand, active_lease_id: Option<&str>) -> Admit {
        if let Some(prev) = self.seen_ops.get(&cmd.op_id) {
            let mut cached = prev.clone();
            cached.cmd_id = cmd.cmd_id.clone();
            return Admit::Duplicate(cached);
        }

        let pair_ok = match cmd.channel.as_str() {
            "foreground" => cmd.mode == "drive" || cmd.mode == "dry-run",
            "uia" | "window_msg" => cmd.mode == "background" || cmd.mode == "dry-run",
            _ => false,
        };
        if !pair_ok {
            return self.refuse(cmd, "bad_command: channel/mode mismatch");
        }

        let ceiling = self.mode_ceiling.as_str();
        match ceiling {
            "guide" => return self.refuse(cmd, "guide_mode: Guide never injects input"),
            "dry-run" => {
                if cmd.mode != "dry-run" {
                    return self.refuse(cmd, "dry_run_only: mode_ceiling is dry-run");
                }
            }
            "background" => {
                if cmd.channel == "foreground" && cmd.mode != "dry-run" {
                    return self.refuse(cmd, "background_mode: foreground disallowed by ceiling");
                }
                if cmd.channel == "uia" && !cmd.ax_only && cmd.mode != "dry-run" {
                    return self.refuse(cmd, "bad_command: uia requires ax_only");
                }
            }
            "drive" => {
                if cmd.channel == "foreground" && cmd.mode != "dry-run" {
                    if cmd.lease_id.is_empty() || active_lease_id != Some(cmd.lease_id.as_str()) {
                        return self.refuse(cmd, "bad_command: foreground requires valid active lease");
                    }
                }
                if cmd.channel == "uia" && !cmd.ax_only && cmd.mode != "dry-run" {
                    return self.refuse(cmd, "bad_command: uia requires ax_only");
                }
            }
            _ => return self.refuse(cmd, "bad_command: unknown local mode ceiling"),
        }

        if self.esc_hold && cmd.channel == "foreground" && cmd.mode != "dry-run" {
            let fl = self.floors.get(&cmd.task_id).copied();
            let newer_epoch = fl.map(|f| cmd.epoch > f.epoch).unwrap_or(false);
            if !newer_epoch {
                return self.refuse(cmd, "escape_hold: paused by local Esc stop until new epoch");
            }
            self.esc_hold = false;
        }

        if self.cancelled_tasks.contains(&cmd.task_id) {
            return self.refuse(cmd, "stale_epoch: task cancelled on client");
        }
        let fl = self.floors.entry(cmd.task_id).or_insert(Floor {
            epoch: cmd.epoch,
            revision: cmd.revision,
        });
        if cmd.epoch < fl.epoch || (cmd.epoch == fl.epoch && cmd.revision < fl.revision) {
            return self.refuse(cmd, "stale_epoch: command epoch below min_valid floor");
        }

        if self.ui_input_hold && cmd.channel == "foreground" && cmd.mode != "dry-run" && !cmd.confirmed {
            return self.refuse(cmd, "ui_input_hold: confirmation dialog open on this machine");
        }

        if (cmd.channel == "uia" || cmd.channel == "window_msg") && cmd.mode != "dry-run" {
            if cmd.pid.is_none() || cmd.pid_start.is_none() {
                return self.refuse(cmd, "bad_command: uia/window_msg require pid and pid_start");
            }
        }

        if cmd.confirmed && (cmd.confirm_id.is_empty() || cmd.payload_sha256.is_empty()) {
            return self.refuse(cmd, "confirm_mismatch: confirmed flag without confirm_id/payload_sha256");
        }

        Admit::Execute
    }

    pub fn record_completed(&mut self, res: &FastCommandResult) {
        if res.release_confirmed {
            if !self.seen_ops.contains_key(&res.op_id) {
                self.op_order.push_back(res.op_id.clone());
            }
            self.seen_ops.insert(res.op_id.clone(), res.clone());
            while self.op_order.len() > 2048 {
                if let Some(old) = self.op_order.pop_front() {
                    self.seen_ops.remove(&old);
                }
            }
        }
    }

    pub fn begin_ticket(
        &mut self,
        task_id: u64,
        epoch: u64,
        revision: u64,
        confirm_id: &str,
        cmd_sha: &str,
        timeout_s: u64,
        now_ms: u64,
    ) -> bool {
        if let Some(fl) = self.floors.get(&task_id) {
            if !fl.allows(epoch, revision) {
                return false;
            }
        }
        if self.cancelled_tasks.contains(&task_id) {
            return false;
        }
        let entry = self.floors.entry(task_id).or_insert(Floor { epoch, revision });
        if epoch > entry.epoch || (epoch == entry.epoch && revision > entry.revision) {
            entry.epoch = epoch;
            entry.revision = revision;
        }
        self.confirm_tickets.insert(
            confirm_id.to_string(),
            ConfirmTicket {
                confirm_id: confirm_id.to_string(),
                task_id,
                epoch,
                revision,
                cmd_sha256: cmd_sha.to_string(),
                begin_ms: now_ms,
                timeout_s,
            },
        );
        true
    }

    pub fn cancel_ticket(&mut self, confirm_id: &str) {
        self.confirm_tickets.remove(confirm_id);
    }

    pub fn verify_and_consume_ticket(&mut self, cmd: &WireFastCommand, now_ms: u64, last_agent_hid_ms: u64) -> Result<(), String> {
        let Some(ticket) = self.confirm_tickets.remove(&cmd.confirm_id) else {
            return Err("confirm_mismatch: ticket missing or already consumed".to_string());
        };
        if ticket.task_id != cmd.task_id || ticket.epoch != cmd.epoch || ticket.revision != cmd.revision {
            return Err("confirm_mismatch: task/epoch/revision mismatch".to_string());
        }
        if now_ms.saturating_sub(ticket.begin_ms) > ticket.timeout_s.saturating_mul(1000) {
            return Err("confirm_mismatch: ticket expired".to_string());
        }
        // 400ms foreground HID quiet proof (only foreground SendInput counted; UIA/window_msg excluded)
        let quiet_ms = now_ms.saturating_sub(last_agent_hid_ms.max(ticket.begin_ms));
        if quiet_ms < 400 {
            return Err("confirm_mismatch: agent foreground input too recent (<400ms quiet window)".to_string());
        }

        let (el_table, el_n) = match &cmd.element {
            Some(el) => (el.table.as_str(), el.n as u64),
            None => ("", 0u64),
        };
        let computed = cmd_sha256(
            &cmd.channel,
            &cmd.line,
            cmd.task_id,
            cmd.epoch,
            cmd.revision,
            cmd.view_key,
            el_table,
            el_n,
        );
        if !constant_time_eq_str(&computed, &ticket.cmd_sha256) || !constant_time_eq_str(&computed, &cmd.payload_sha256) {
            return Err("confirm_mismatch: cmd_sha256 mismatch (line or parameters changed)".to_string());
        }
        Ok(())
    }
}
