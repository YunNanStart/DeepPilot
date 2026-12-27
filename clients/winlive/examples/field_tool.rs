//! Test ground-truth field reader/resetter via native UIA ValuePattern (`WinAx`), zero Win32 caption-cache issues.
use freefall_client_core::backend::Accessibility;
use freefall_client_core::privacy::{element_table, TargetBinding};
use freefall_windows::win::{self, ax::WinAx, probe};
use windows::core::BSTR;
use windows::Win32::System::Com::{CLSCTX_INPROC_SERVER, CoCreateInstance};
use windows::Win32::UI::Accessibility::{
    CUIAutomation, IUIAutomation, IUIAutomationValuePattern, TreeScope_Descendants, UIA_ValuePatternId,
};

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let mode = args.get(1).map(|s| s.as_str()).unwrap_or("read");
    let pid: u32 = args.get(2).and_then(|s| s.parse().ok()).unwrap_or(0);
    win::init().expect("win init");
    let Some(st) = probe::start_time(pid) else {
        println!("{}", serde_json::json!({"error": "no pid"}));
        return;
    };
    if mode == "clear" {
        let _ = clear_via_uia(pid);
    }

    let b = TargetBinding { pid, start_time: st };
    let mut ax = WinAx::new(false).expect("winax");
    let (vx, vy, vw, vh) = unsafe {
        use windows::Win32::UI::WindowsAndMessaging::{GetSystemMetrics, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN, SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN};
        (GetSystemMetrics(SM_XVIRTUALSCREEN), GetSystemMetrics(SM_YVIRTUALSCREEN), GetSystemMetrics(SM_CXVIRTUALSCREEN), GetSystemMetrics(SM_CYVIRTUALSCREEN))
    };
    let region = [vx as f64, vy as f64, vw.max(1) as f64, vh.max(1) as f64];
    let frame = [vw.max(1) as u32, vh.max(1) as u32];
    let tree = ax.tree(b, region, frame).expect("tree");
    let (table, _) = element_table(&tree, b, frame);
    let mut city: Option<String> = None;
    let mut note: Option<String> = None;
    for el in &table {
        if el.role == "field" {
            let v = el.value.clone().unwrap_or_default();
            if el.title.as_deref() == Some("城市") {
                city = Some(v);
            } else if el.title.as_deref() == Some("备注") {
                note = Some(v);
            }
        }
    }
    let mut focused_desc = String::new();
    fn find_focus(nodes: &[freefall_client_core::privacy::AxNode], out: &mut String) {
        for n in nodes {
            if n.focused {
                *out = format!("{}:{}", n.role, n.title.clone().unwrap_or_default());
            }
            find_focus(&n.children, out);
        }
    }
    find_focus(&tree, &mut focused_desc);
    println!("{}", serde_json::json!({"城市": city, "备注": note, "focused": focused_desc}));
}

fn clear_via_uia(pid: u32) -> Result<(), String> {
    unsafe {
        let uia: IUIAutomation = CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER).map_err(|e| e.message())?;
        let root = uia.GetRootElement().map_err(|e| e.message())?;
        let cond = uia.CreateTrueCondition().map_err(|e| e.message())?;
        let all = root.FindAll(TreeScope_Descendants, &cond).map_err(|e| e.message())?;
        let len = all.Length().unwrap_or(0);
        for i in 0..len {
            let el = match all.GetElement(i) { Ok(e) => e, Err(_) => continue };
            match el.CurrentProcessId() { Ok(p) if p == pid as i32 => {}, _ => continue };
            let ct = el.CurrentControlType().map(|c| c.0).unwrap_or(0);
            if ct != 50004 { continue; } // UIA Edit
            let aid = el.CurrentAutomationId().map(|s| s.to_string()).unwrap_or_default();
            if aid == "2" { continue; } // never touch password control
            if let Ok(vp) = el.GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId) {
                if let Ok(cur) = vp.CurrentValue() {
                    if !cur.is_empty() {
                        let _ = vp.SetValue(&BSTR::from(""));
                    }
                }
            }
        }
    }
    Ok(())
}
