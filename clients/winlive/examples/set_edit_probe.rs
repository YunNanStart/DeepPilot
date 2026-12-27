//! Test WinAx SetValue on a target's field and print native HWND handles.
use freefall_client_core::backend::{Accessibility, AxAction};
use freefall_client_core::privacy::{element_table, TargetBinding};
use freefall_windows::win::{self, ax::WinAx, probe};

fn main() {
    let pid: u32 = std::env::args().nth(1).unwrap().parse().unwrap();
    let text = std::env::args().nth(2).unwrap_or_else(|| "UIA123".into());
    win::init().unwrap();
    let st = probe::start_time(pid).unwrap();
    let b = TargetBinding { pid, start_time: st };
    let mut ax = WinAx::new(false).unwrap();
    let region = [0.0, 0.0, 1920.0, 1280.0];
    let frame = [1920u32, 1280u32];
    let tree = ax.tree(b, region, frame).unwrap();
    let (table, _) = element_table(&tree, b, frame);
    for el in &table {
        println!("TABLE n={:?} role={} title={:?} value={:?}", el.n, el.role, el.title, el.value);
        if el.role == "field" {
            if let Some(w) = el.x.checked_add(0) { let _ = w; }
            let elc = el.clone();
            match ax.act(b, &elc, &AxAction::Insert(text.clone())) {
                Ok(via) => {
                    println!("ACT Insert on n={:?} ok via={}", el.n, via);
                    fn walk(e: &freefall_windows::uia::UiaElement) {
                        if freefall_windows::uia::role(e.control_type) == "field" {
                            println!("UIA_FIELD native_hwnd={} pid={} rect={:?}", e.native_window, e.process_id, e.rect);
                        }
                        for c in &e.children { walk(c); }
                    }
                    for ue in ax.last_uia_tree() { walk(ue); }
                }
                Err(e) => println!("ACT Insert err: {}", e),
            }
            break;
        }
    }
}
