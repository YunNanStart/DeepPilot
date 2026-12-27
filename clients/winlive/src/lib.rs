//! FastLane real-time Windows client (`freefall-winlive`).
//!
//! Pure logic modules (`sha`, `proto`, `safety_local`, `lease`) are OS-independent
//! and unit-tested everywhere. Windows IO modules live behind `cfg(windows)`.

pub mod lease;
#[cfg(any(windows, test))]
mod motion;
pub mod proto;
pub mod safety_local;
pub mod sha;
pub mod vk;

#[cfg(windows)]
pub mod background_msg;
#[cfg(windows)]
pub mod ai_cursor;
#[cfg(windows)]
pub mod annotate;
#[cfg(windows)]
pub mod client;
#[cfg(windows)]
pub mod confirm_ui;
#[cfg(windows)]
pub mod fast_input;
#[cfg(windows)]
pub mod overlay;
#[cfg(windows)]
pub mod uia_exec;
#[cfg(windows)]
pub mod watchdog;

pub fn main_cli() -> i32 {
    #[cfg(windows)]
    {
        client::run_from_env()
    }
    #[cfg(not(windows))]
    {
        eprintln!("freefall-winlive runs on Windows only");
        2
    }
}
