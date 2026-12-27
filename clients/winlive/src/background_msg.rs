//! Restricted `window_msg` background channel: non-blocking PostMessageW only (never SendMessageW).
use std::mem::size_of;

use freefall_client_core::lines::Line;
use freefall_client_core::plan::{plan, plan_unmapped, PlannedEvent, Mapping};
use freefall_client_core::privacy::TargetBinding;
use freefall_windows::background::{self, Msg};
use freefall_windows::win::probe;
use freefall_windows::winlist;
use windows::Win32::Foundation::{HWND, LPARAM, POINT, WPARAM};
use windows::Win32::Graphics::Gdi::ScreenToClient;
use windows::Win32::UI::Input::KeyboardAndMouse::{MapVirtualKeyW, MAPVK_VK_TO_VSC};
use windows::Win32::UI::WindowsAndMessaging::{
    GetAncestor, GetGUIThreadInfo, GetWindowThreadProcessId, PostMessageW, WindowFromPoint, GA_ROOT, GUITHREADINFO,
    WM_KEYUP, WM_MOUSEHWHEEL, WM_MOUSEWHEEL,
};

fn post(h: HWND, msg: u32, wparam: usize, lparam: isize) -> Result<(), String> {
    unsafe { PostMessageW(Some(h), msg, WPARAM(wparam), LPARAM(lparam)) }.map_err(|e| format!("post: {}", e.message()))
}

fn owned_by_root(h: HWND, target: TargetBinding) -> bool {
    if h.0 as isize == 0 {
        return false;
    }
    unsafe {
        let root = GetAncestor(h, GA_ROOT);
        let top = if root.0 as isize != 0 { root } else { h };
        let pid = GetWindowThreadProcessId(top, None);
        pid == target.pid && probe::start_time(pid) == Some(target.start_time)
    }
}

fn key_target_hwnd(target: TargetBinding, last_clicked: Option<isize>) -> Result<HWND, String> {
    unsafe {
        if let Some(raw) = last_clicked {
            let h = probe::hwnd(raw);
            if owned_by_root(h, target) {
                return Ok(h);
            }
        }
        let windows = probe::windows();
        let top = winlist::paint_order(&windows, target)
            .last()
            .map(|(h, _)| probe::hwnd(*h))
            .ok_or("off_target_window: target has no visible window")?;
        let top = probe::hwnd(probe::owner_of(top).1);
        let thread = GetWindowThreadProcessId(top, None);
        let mut gui = GUITHREADINFO {
            cbSize: size_of::<GUITHREADINFO>() as u32,
            ..Default::default()
        };
        let candidates = if GetGUIThreadInfo(thread, &mut gui).is_ok() {
            [gui.hwndFocus, gui.hwndCaret, gui.hwndActive].map(|h| h.0 as isize)
        } else {
            [0; 3]
        };
        let h = probe::hwnd(winlist::first_window(&candidates, top.0 as isize));
        if !owned_by_root(h, target) {
            return Err("off_target_window: no focus window owned by target".into());
        }
        Ok(h)
    }
}

fn is_click_msg(msg: u32) -> bool {
    matches!(
        msg,
        background::WM_LBUTTONDOWN | background::WM_RBUTTONDOWN | background::WM_MBUTTONDOWN
    )
}

fn key_lparam(msg: u32, vk: u16) -> isize {
    unsafe {
        let scan = MapVirtualKeyW(vk as u32, MAPVK_VK_TO_VSC) as isize;
        let base = 1 | (scan << 16);
        if msg == WM_KEYUP {
            base | 0xC000_0000u32 as isize
        } else {
            base
        }
    }
}

pub fn run_window_msg(
    parsed: &Line,
    mapping: Option<&Mapping>,
    target: TargetBinding,
    cancel_check: &dyn Fn() -> bool,
) -> Result<(u32, String), String> {
    let events: Vec<PlannedEvent> = if freefall_client_core::plan::needs_mapping(parsed) {
        let m = mapping.ok_or("no_frame_mapping")?;
        plan(parsed, m)?
    } else {
        plan_unmapped(parsed)?
    };
    let msgs = background::messages(&events)?;
    if msgs.len() > 40 {
        return Err("bad_command: window_msg batch exceeds 40 messages".into());
    }
    // Pre-check all mouse positions belong to target before posting ANY message (0 posted on reject)
    for m in &msgs {
        if let Msg::Mouse { x, y, .. } | Msg::Wheel { x, y, .. } = m {
            let p = POINT { x: x.floor() as i32, y: y.floor() as i32 };
            let h = unsafe { WindowFromPoint(p) };
            if !owned_by_root(h, target) {
                return Err("off_target_window: point belongs to another process".into());
            }
        }
    }

    let mut posted = 0u32;
    let mut last_clicked: Option<isize> = None;
    let mut focus_cache: Option<HWND> = None;

    for m in msgs {
        if cancel_check() {
            break;
        }
        match m {
            Msg::Mouse { msg, x, y, wparam } => {
                let screen = POINT { x: x.floor() as i32, y: y.floor() as i32 };
                let h = unsafe { WindowFromPoint(screen) };
                if !owned_by_root(h, target) {
                    return Err("off_target_window: point owner changed".into());
                }
                let mut client = screen;
                unsafe {
                    let _ = ScreenToClient(h, &mut client);
                }
                post(h, msg, wparam, background::point_lparam(client.x, client.y))?;
                if is_click_msg(msg) {
                    let raw = h.0 as isize;
                    last_clicked = Some(raw);
                    focus_cache = Some(h);
                }
                posted += 1;
            }
            Msg::Wheel { msg, x, y, delta } => {
                if msg != WM_MOUSEWHEEL && msg != WM_MOUSEHWHEEL {
                    continue;
                }
                let screen = POINT { x: x.floor() as i32, y: y.floor() as i32 };
                let h = unsafe { WindowFromPoint(screen) };
                if !owned_by_root(h, target) {
                    return Err("off_target_window: wheel point not in target".into());
                }
                post(h, msg, ((delta as u16 as u32) << 16) as usize, background::point_lparam(screen.x, screen.y))?;
                posted += 1;
            }
            Msg::Key { msg, vk } => {
                let h = match focus_cache {
                    Some(h) if owned_by_root(h, target) => h,
                    _ => {
                        let h = key_target_hwnd(target, last_clicked)?;
                        focus_cache = Some(h);
                        h
                    }
                };
                post(h, msg, vk as usize, key_lparam(msg, vk))?;
                posted += 1;
            }
            Msg::Char { unit } => {
                let h = match focus_cache {
                    Some(h) if owned_by_root(h, target) => h,
                    _ => {
                        let h = key_target_hwnd(target, last_clicked)?;
                        focus_cache = Some(h);
                        h
                    }
                };
                post(h, windows::Win32::UI::WindowsAndMessaging::WM_CHAR, unit as usize, 1)?;
                posted += 1;
            }
            Msg::Sleep { ms } => {
                std::thread::sleep(std::time::Duration::from_millis(ms.min(30)));
            }
        }
    }
    Ok((posted, "window-msg".to_string()))
}
