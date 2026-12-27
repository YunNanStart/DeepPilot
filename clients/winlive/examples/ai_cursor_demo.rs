use std::collections::HashSet;
use std::sync::{Arc, Mutex};
use std::time::Duration;

fn main() {
    unsafe {
        let _ = windows::Win32::UI::HiDpi::SetProcessDpiAwarenessContext(
            windows::Win32::UI::HiDpi::DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
        );
    }
    let ph = Arc::new(Mutex::new(HashSet::new()));
    freefall_winlive::ai_cursor::start_ai_cursor(ph);
    std::thread::sleep(Duration::from_millis(250));
    freefall_winlive::ai_cursor::flash_target(960.0, 540.0);
    std::thread::sleep(Duration::from_millis(5000));
}
