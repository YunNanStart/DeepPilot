//! Non-activating, click-through preview/activity indicator (`computer.safety.*`, `ink.draw`).
//! WS_EX_NOACTIVATE | WS_EX_TRANSPARENT: never steals focus, never intercepts mouse clicks.
//! Owned by our own PID so `UiaEngine` never exposes it as a target.
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

use windows::core::w;
use windows::Win32::Foundation::{COLORREF, HWND, LPARAM, LRESULT, RECT, WPARAM};
use windows::Win32::Graphics::Gdi::{
    BeginPaint, CreateSolidBrush, DeleteObject, EndPaint, FillRect, SetBkMode, SetTextColor, TextOutW, HBRUSH, PAINTSTRUCT,
    TRANSPARENT,
};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::UI::WindowsAndMessaging::{
    CreateWindowExW, DefWindowProcW, DispatchMessageW, GetMessageW, KillTimer, LoadCursorW, MSG, PostMessageW,
    PostQuitMessage, RegisterClassW, SetTimer, SetWindowPos, ShowWindow, TranslateMessage, HWND_TOPMOST, SWP_NOMOVE,
    SWP_NOSIZE, SW_HIDE, SW_SHOWNOACTIVATE, WM_DESTROY, WM_PAINT, WM_TIMER, WNDCLASSW, WS_POPUP,
    WS_VISIBLE,
};

const CUSTOM_UPDATE: u32 = windows::Win32::UI::WindowsAndMessaging::WM_APP + 17;

#[derive(Clone)]
struct OverlayState {
    visible: bool,
    text: String,
    updated: Instant,
}

static STATE: OnceLock<Mutex<OverlayState>> = OnceLock::new();
static OVERLAY_HWND: OnceLock<isize> = OnceLock::new();
static RUNNING: AtomicBool = AtomicBool::new(false);

extern "system" fn wndproc(hwnd: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    match msg {
        WM_PAINT => unsafe {
            let mut ps = PAINTSTRUCT::default();
            let hdc = BeginPaint(hwnd, &mut ps);
            let brush = CreateSolidBrush(COLORREF(0x00203040)); // dark slate (BGR)
            let rc = RECT { left: 0, top: 0, right: 480, bottom: 40 };
            FillRect(hdc, &rc, HBRUSH(brush.0));
            let _ = DeleteObject(brush.into());
            SetBkMode(hdc, TRANSPARENT);
            SetTextColor(hdc, COLORREF(0x00FFFFFF));
            let text = STATE
                .get()
                .and_then(|s| s.lock().ok().map(|g| g.text.clone()))
                .unwrap_or_default();
            let wide: Vec<u16> = text.encode_utf16().collect();
            let _ = TextOutW(hdc, 12, 11, &wide);
            let _ = EndPaint(hwnd, &ps);
            LRESULT(0)
        },
        WM_TIMER => unsafe {
            let _ = KillTimer(Some(hwnd), 1);
            hide_overlay();
            LRESULT(0)
        }
        CUSTOM_UPDATE => {
            let show = STATE
                .get()
                .and_then(|s| s.lock().ok().map(|g| g.visible))
                .unwrap_or(false);
            unsafe {
                if show {
                    let _ = ShowWindow(hwnd, SW_SHOWNOACTIVATE);
                    let _ = SetWindowPos(hwnd, Some(HWND_TOPMOST), 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE);
                    SetTimer(Some(hwnd), 1, 2500, None);
                } else {
                    let _ = ShowWindow(hwnd, SW_HIDE);
                    let _ = KillTimer(Some(hwnd), 1);
                }
            }
            LRESULT(0)
        }
        WM_DESTROY => unsafe {
            PostQuitMessage(0);
            LRESULT(0)
        },
        _ => unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) },
    }
}

fn hide_overlay() {
    if let Some(s) = STATE.get() {
        if let Ok(mut g) = s.lock() {
            g.visible = false;
        }
    }
    if let Some(&raw) = OVERLAY_HWND.get() {
        unsafe {
            let h = HWND(raw as *mut std::ffi::c_void);
            let _ = PostMessageW(Some(h), CUSTOM_UPDATE, WPARAM(0), LPARAM(0));
        }
    }
}

fn show_overlay(text: String) {
    let s = STATE.get_or_init(|| {
        Mutex::new(OverlayState {
            visible: false,
            text: String::new(),
            updated: Instant::now(),
        })
    });
    if let Ok(mut g) = s.lock() {
        g.visible = true;
        g.text = text.chars().take(48).collect();
        g.updated = Instant::now();
    }
    if let Some(&raw) = OVERLAY_HWND.get() {
        unsafe {
            let h = HWND(raw as *mut std::ffi::c_void);
            let _ = PostMessageW(Some(h), CUSTOM_UPDATE, WPARAM(1), LPARAM(0));
        }
    }
}

pub fn on_safety_started(cmd_id: &str, task_id: u64, target: Option<&serde_json::Value>) {
    // Disabled legacy dark popup box; annotations handled by annotate.rs, status by Listening pill.
    let _ = (
        cmd_id, task_id, target,
    );
}

pub fn on_safety_finished(cmd_id: &str) {
    // Disabled legacy dark popup box; annotations handled by annotate.rs, status by Listening pill.
    let _ = (
        cmd_id,
    );
}

pub fn on_ink_draw(shape: &str, summary: &str) {
    // Disabled legacy dark popup box; annotations handled by annotate.rs, status by Listening pill.
    let _ = (
        shape, summary,
    );
}

pub fn start_overlay_thread() {
    if RUNNING.swap(true, Ordering::SeqCst) {
        return;
    }
    let _ = std::thread::Builder::new().name("winlive-overlay".into()).spawn(|| unsafe {
        let instance = GetModuleHandleW(None).unwrap_or_default();
        let wc = WNDCLASSW {
            lpfnWndProc: Some(wndproc),
            hInstance: instance.into(),
            lpszClassName: w!("WinliveOverlayClass"),
            hCursor: LoadCursorW(None, windows::Win32::UI::WindowsAndMessaging::IDC_ARROW).unwrap_or_default(),
            ..Default::default()
        };
        RegisterClassW(&wc);
        let sw = windows::Win32::UI::WindowsAndMessaging::GetSystemMetrics(
            windows::Win32::UI::WindowsAndMessaging::SM_CXSCREEN,
        );
        let hwnd = match CreateWindowExW(
            windows::Win32::UI::WindowsAndMessaging::WS_EX_TOPMOST
                | windows::Win32::UI::WindowsAndMessaging::WS_EX_NOACTIVATE
                | windows::Win32::UI::WindowsAndMessaging::WS_EX_TRANSPARENT
                | windows::Win32::UI::WindowsAndMessaging::WS_EX_TOOLWINDOW,
            w!("WinliveOverlayClass"),
            w!("winlive-overlay"),
            WS_POPUP | WS_VISIBLE,
            ((sw - 480) / 2).max(0),
            12,
            480,
            40,
            None,
            None,
            Some(instance.into()),
            None,
        ) {
            Ok(h) => h,
            Err(_) => return,
        };
        OVERLAY_HWND.set(hwnd.0 as isize).ok();
        let _ = ShowWindow(hwnd, SW_HIDE);
        let mut msg = MSG::default();
        while GetMessageW(&mut msg, None, 0, 0).0 > 0 {
            let _ = TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }
        let _ = Duration::from_millis(1);
    });
}
