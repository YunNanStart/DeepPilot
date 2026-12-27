//! Reproduce winlive's foreground element press -> ctrl+a -> type sequence and log focus HWND & UIA values.
use freefall_client_core::backend::Accessibility;
use freefall_client_core::lines::parse;
use freefall_client_core::plan::{plan_unmapped, Mapping};
use freefall_client_core::privacy::{element_table, TargetBinding};
use freefall_windows::win::{self, ax::WinAx, probe};
use freefall_winlive::fast_input::{post_events_fast, InputLedger};
use std::sync::Arc;

fn focus_pair() -> (u32, isize) {
    unsafe {
        use std::mem::size_of;
        use windows::Win32::UI::WindowsAndMessaging::{GetForegroundWindow, GetGUIThreadInfo, GetWindowThreadProcessId, GUITHREADINFO};
        let fg = GetForegroundWindow();
        let tid = GetWindowThreadProcessId(fg, None);
        let mut gui = GUITHREADINFO { cbSize: size_of::<GUITHREADINFO>() as u32, ..Default::default() };
        if GetGUIThreadInfo(tid, &mut gui).is_ok() {
            let h = if gui.hwndFocus.0 as isize != 0 { gui.hwndFocus } else { fg };
            if h.0 as isize != 0 {
                return (freefall_windows::win::probe::pid_of(h), h.0 as isize);
            }
        }
        (probe::pid_of(fg), fg.0 as isize)
    }
}

fn dump_values(ax: &mut WinAx, b: TargetBinding, region: [f64; 4], frame: [u32; 2], label: &str) {
    let tree = ax.tree(b, region, frame).unwrap();
    let (table, _) = element_table(&tree, b, frame);
    let vals: Vec<String> = table.iter().filter(|e| e.role == "field" || e.role == "password")
        .map(|e| format!("role={} title={:?} value={:?}", e.role, e.title, e.value)).collect();
    let fp = focus_pair();
    println!("[{}] focus_pid={} focus_hwnd={} | {}", label, fp.0, fp.1, vals.join(" ; "));
}

fn main() {
    let pid: u32 = std::env::args().nth(1).unwrap().parse().unwrap();
    win::init().unwrap();
    let st = probe::start_time(pid).unwrap();
    let b = TargetBinding { pid, start_time: st };
    let region = [0.0, 0.0, 1920.0, 1280.0];
    let frame = [1920u32, 1280u32];
    let mut ax = WinAx::new(false).unwrap();
    let ledger = Arc::new(InputLedger::new());
    let m = Mapping { region, frame };

    dump_values(&mut ax, b, region, frame, "initial");

    // press #1 on city field via ax.act like execute_element_command
    let tree = ax.tree(b, region, frame).unwrap();
    let (table, _) = element_table(&tree, b, frame);
    let el1 = table.iter().find(|e| e.n == Some(1)).unwrap().clone();
    let r = ax.act(b, &el1, &freefall_client_core::backend::AxAction::Press);
    println!("ax.act Press on #1 -> {:?}", r);
    std::thread::sleep(std::time::Duration::from_millis(80));
    dump_values(&mut ax, b, region, frame, "after press #1");

    for cmd_s in ["press ctrl+a", "press Delete", "press Return"] {
        let p = parse(cmd_s).unwrap();
        let ev = plan_unmapped(&p).unwrap_or_else(|_| freefall_client_core::plan::plan(&p, &m).unwrap());
        let uc = freefall_windows::win::monitor::user_input_count();
        let rep = post_events_fast(&ev, &ledger, &|| None, uc);
        println!("posted {} -> outcome={} chars={} err={:?}", cmd_s, rep.outcome, rep.typed_chars, rep.error);
        std::thread::sleep(std::time::Duration::from_millis(80));
        dump_values(&mut ax, b, region, frame, &format!("after {}", cmd_s));
    }

    let p = parse(r#"type "NEWVAL_123""#).unwrap();
    let ev = freefall_client_core::plan::plan(&p, &m).unwrap();
    let uc = freefall_windows::win::monitor::user_input_count();
    let rep = post_events_fast(&ev, &ledger, &|| None, uc);
    println!("typed NEWVAL_123 -> outcome={} chars={} err={:?}", rep.outcome, rep.typed_chars, rep.error);
    std::thread::sleep(std::time::Duration::from_millis(100));
    dump_values(&mut ax, b, region, frame, "after type");
}
