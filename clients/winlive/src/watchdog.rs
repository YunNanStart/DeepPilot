//! Independent native watchdog thread: releases held keys/buttons via SendInput
//! if the WS/main thread stops beating for >1.5s (wedged brain, hung write, etc.).
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Duration;

use crate::fast_input::{release_everything, InputLedger};

pub struct WatchdogHandle {
    pub beat_ms: Arc<AtomicU64>,
    pub stop: Arc<AtomicBool>,
}

impl WatchdogHandle {
    pub fn beat(&self, ledger: &InputLedger) {
        self.beat_ms.store(ledger.now_ms(), Ordering::SeqCst);
    }
}

pub fn start(ledger: Arc<InputLedger>) -> WatchdogHandle {
    let beat_ms = Arc::new(AtomicU64::new(ledger.now_ms()));
    let stop = Arc::new(AtomicBool::new(false));
    let h = WatchdogHandle {
        beat_ms: Arc::clone(&beat_ms),
        stop: Arc::clone(&stop),
    };
    std::thread::Builder::new()
        .name("winlive-watchdog".into())
        .spawn(move || {
            let mut last_warn_ms = 0u64;
            while !stop.load(Ordering::SeqCst) {
                std::thread::sleep(Duration::from_millis(80));
                let now = ledger.now_ms();
                let last = beat_ms.load(Ordering::SeqCst);
                if now.saturating_sub(last) > 1500 {
                    let released = release_everything(&ledger);
                    if now.saturating_sub(last_warn_ms) > 2000 {
                        last_warn_ms = now;
                        eprintln!(
                            "[winlive watchdog] main loop silent for {}ms; released {:?}",
                            now.saturating_sub(last),
                            released
                        );
                    }
                }
            }
            release_everything(&ledger);
        })
        .expect("spawn watchdog thread");
    h
}
