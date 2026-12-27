//! Diagnostic: dump `WinAx` element_table for a target PID (uses the exact stack `winlive` uses).
use freefall_client_core::backend::Accessibility;
use freefall_client_core::privacy::{element_table, TargetBinding};
use freefall_windows::win::{self, ax::WinAx, probe};

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let pid: u32 = args.get(1).and_then(|s| s.parse().ok()).unwrap_or(0);
    let ox: f64 = args.get(2).and_then(|s| s.parse().ok()).unwrap_or(0.0);
    let oy: f64 = args.get(3).and_then(|s| s.parse().ok()).unwrap_or(0.0);
    let w: f64 = args.get(4).and_then(|s| s.parse().ok()).unwrap_or(1920.0);
    let h: f64 = args.get(5).and_then(|s| s.parse().ok()).unwrap_or(1080.0);
    win::init().expect("win init");
    let st = probe::start_time(pid).expect("start time");
    let binding = TargetBinding { pid, start_time: st };
    let mut ax = WinAx::new(true).expect("winax");
    let region = [ox, oy, w, h];
    let frame = [w as u32, h as u32];
    let tree = ax.tree(binding, region, frame).expect("tree");
    let (table, trunc) = element_table(&tree, binding, frame);
    for el in &table {
        println!(
            "n={:?} role={} title={:?} label={:?} value={:?} en={:?} rect=({},{},{},{})",
            el.n, el.role, el.title, el.label, el.value, el.enabled, el.x, el.y, el.w, el.h
        );
    }
    println!("total={} truncated={}", table.len(), trunc);
}
