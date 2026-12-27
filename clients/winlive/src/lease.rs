//! Foreground lease manager: pure logic + shared active-lease cancel flags.
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

#[derive(Clone)]
pub struct ActiveLease {
    pub lease_id: String,
    pub task_id: u64,
    pub epoch: u64,
    pub revision: u64,
    pub timeout_ms: u32,
    pub deadline_ms: u64,
    pub cancel: Arc<AtomicBool>,
    pub closed_sent: Arc<AtomicBool>,
}

pub struct LeaseManager {
    pub active: Mutex<Option<ActiveLease>>,
    next_id: AtomicU64,
}

impl LeaseManager {
    pub fn new() -> Self {
        Self {
            active: Mutex::new(None),
            next_id: AtomicU64::new(1),
        }
    }

    pub fn request(
        &self,
        now_ms: u64,
        timeout_ms: u32,
        task_id: u64,
        epoch: u64,
        revision: u64,
        user_keys_held: bool,
        il_blocked: bool,
    ) -> Option<ActiveLease> {
        if user_keys_held || il_blocked {
            return None;
        }
        let mut guard = self.active.lock().ok()?;
        if guard.is_some() {
            return None;
        }
        let n = self.next_id.fetch_add(1, Ordering::Relaxed);
        let lease = ActiveLease {
            lease_id: format!("L_{}_{}", now_ms, n),
            task_id,
            epoch,
            revision,
            timeout_ms,
            deadline_ms: now_ms + (timeout_ms as u64) + 200,
            cancel: Arc::new(AtomicBool::new(false)),
            closed_sent: Arc::new(AtomicBool::new(false)),
        };
        *guard = Some(lease.clone());
        Some(lease)
    }

    pub fn get(&self, lease_id: &str) -> Option<ActiveLease> {
        self.active.lock().ok()?.clone().filter(|l| l.lease_id == lease_id)
    }

    pub fn active_id(&self) -> Option<String> {
        self.active.lock().ok()?.as_ref().map(|l| l.lease_id.clone())
    }

    pub fn active_clone(&self) -> Option<ActiveLease> {
        self.active.lock().ok()?.clone()
    }

    pub fn close(&self, lease_id: &str) -> Option<ActiveLease> {
        let mut guard = self.active.lock().ok()?;
        if let Some(cur) = guard.as_ref() {
            if cur.lease_id == lease_id {
                let l = cur.clone();
                l.cancel.store(true, Ordering::SeqCst);
                *guard = None;
                return Some(l);
            }
        }
        None
    }

    pub fn close_all(&self) -> Vec<ActiveLease> {
        let mut guard = match self.active.lock() {
            Ok(g) => g,
            Err(_) => return vec![],
        };
        if let Some(cur) = guard.take() {
            cur.cancel.store(true, Ordering::SeqCst);
            vec![cur]
        } else {
            vec![]
        }
    }
}

impl Default for LeaseManager {
    fn default() -> Self {
        Self::new()
    }
}
