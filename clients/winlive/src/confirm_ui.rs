//! Click-through voice status and live input envelope. Confirmation has exclusive priority.
//! - Rare 5s critical confirmation expands in place in the SAME fixed 560x190 layered window (no window
//!   resize flicker, no SetWindowRgn jaggies, pure per-pixel AA alpha via UpdateLayeredWindow).
//! - Never activates (WS_EX_NOACTIVATE), never steals focus, click-through (WS_EX_TRANSPARENT).
//! - Enter / Ctrl+Enter approves, Esc cancels, 5s timeout auto-cancels (never auto-approves).
use std::collections::{HashMap, HashSet};
use std::f64::consts::PI;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::json;
use windows::core::{w, PCWSTR};
use windows::Win32::Foundation::{COLORREF, HWND, LPARAM, LRESULT, POINT, RECT, SIZE, WPARAM};
use windows::Win32::Graphics::Gdi::{
    BeginPaint, CreateCompatibleDC, CreateDIBSection, CreateFontW, CreateSolidBrush, DeleteDC, DeleteObject, DrawTextW,
    EndPaint, FillRect, GetTextExtentPoint32W, SelectObject, SetBkMode, SetTextColor, BITMAPINFO,
    BLENDFUNCTION, DIB_RGB_COLORS, DRAW_TEXT_FORMAT, PAINTSTRUCT, TRANSPARENT, AC_SRC_ALPHA, AC_SRC_OVER,
};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::UI::Input::KeyboardAndMouse::GetAsyncKeyState;
use windows::Win32::UI::WindowsAndMessaging::{
    CreateWindowExW, DefWindowProcW, DestroyWindow, DispatchMessageW, GetSystemMetrics, IsWindow, LoadCursorW, MSG,
    PM_REMOVE, PeekMessageW, RegisterClassW, SetWindowPos, SetWindowTextW, ShowWindow, TranslateMessage, UpdateLayeredWindow,
    HWND_TOPMOST, IDC_ARROW, SM_CXSCREEN, SW_SHOWNOACTIVATE, SWP_NOACTIVATE, ULW_ALPHA, WM_DESTROY, WM_PAINT, WNDCLASSW, WS_POPUP,
    WS_EX_LAYERED, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW, WS_EX_TOPMOST, WS_EX_TRANSPARENT,
};

use crate::client::OutMsg;
use crate::proto::make_envelope;

pub const RING_COUNTDOWN_S: u64 = 5;
const CW: i32 = 560;
const CH: i32 = 190;

pub struct ConfirmUiShared {
    pub protected_hwnds: Arc<Mutex<HashSet<isize>>>,
    pub open_dialogs: Arc<AtomicUsize>,
    pub withdrawn: Arc<Mutex<HashMap<String, bool>>>,
    pub out_tx: std::sync::mpsc::Sender<OutMsg>,
}

pub struct ConfirmSlot {
    pub confirm_id: String,
    pub deadline: Instant,
    pub total_s: f64,
    pub shown_at: Instant,
}

pub struct HudShared {
    pub status_text: String,
    pub mode: String,
    pub confirm: Option<ConfirmSlot>,
    level: u8,
    last_sample: Instant,
}

fn color_rgb(r: u32, g: u32, b: u32) -> COLORREF {
    COLORREF(r | (g << 8) | (b << 16))
}

#[inline]
fn blend(buf: &mut [[f32; 4]], idx: usize, r: f32, g: f32, b: f32, a: f32) {
    if a <= 0.0005 {
        return;
    }
    let a = a.clamp(0.0, 1.0);
    let d = buf[idx];
    let k = 1.0 - a;
    buf[idx] = [r * a + d[0] * k, g * a + d[1] * k, b * a + d[2] * k, a + d[3] * k];
}

fn seg_dist(px: f32, py: f32, ax: f32, ay: f32, bx: f32, by: f32) -> f32 {
    let vx = bx - ax;
    let vy = by - ay;
    let l2 = vx * vx + vy * vy;
    let t = if l2 > 1e-9 { (((px - ax) * vx + (py - ay) * vy) / l2).clamp(0.0, 1.0) } else { 0.0 };
    let dx = px - (ax + t * vx);
    let dy = py - (ay + t * vy);
    (dx * dx + dy * dy).sqrt()
}

fn point_in_poly(x: f32, y: f32, pts: &[(f32, f32)]) -> bool {
    let mut inside = false;
    let mut j = pts.len() - 1;
    for i in 0..pts.len() {
        let (xi, yi) = pts[i];
        let (xj, yj) = pts[j];
        if ((yi > y) != (yj > y)) && (x < (xj - xi) * (y - yi) / (yj - yi + 1e-9) + xi) {
            inside = !inside;
        }
        j = i;
    }
    inside
}

fn sd_poly(x: f32, y: f32, pts: &[(f32, f32)]) -> f32 {
    let mut dmin = 1e9_f32;
    for i in 0..pts.len() {
        let (ax, ay) = pts[i];
        let (bx, by) = pts[(i + 1) % pts.len()];
        dmin = dmin.min(seg_dist(x, y, ax, ay, bx, by));
    }
    if point_in_poly(x, y, pts) { -dmin } else { dmin }
}

fn sd_round_rect(px: f32, py: f32, cx: f32, cy: f32, hw: f32, hh: f32, r: f32) -> f32 {
    let qx = (px - cx).abs() - (hw - r);
    let qy = (py - cy).abs() - (hh - r);
    qx.max(0.0).hypot(qy.max(0.0)) + qx.max(qy).min(0.0) - r
}

pub fn push_mic_level(hud: &Arc<Mutex<HudShared>>, level: u8) {
    if let Ok(mut state) = hud.lock() {
        state.level = level.min(100);
        state.last_sample = Instant::now();
    }
}

const BARS: usize = 15;

fn advance_wave(wave: &mut [u8; BARS], input: u8) {
    let prev = wave[BARS - 1];
    wave.rotate_left(1);
    // Fast attack, short release. With no input the graph returns to rest.
    wave[BARS - 1] = input.max((prev as u16 * 55 / 100) as u8);
}

const PICK_UNIT: [(f32, f32); 4] = [
    (-0.0550, -0.0631),
    (0.8851, 0.2778),
    (0.4439, 0.5516),
    (0.1300, 0.8441),
];

/// Tight-cropped glyph coverage mask via GDI (white text on black DIB -> luminance).
fn text_mask(text: &str, font_px: i32, weight: i32, family: &str) -> (Vec<u8>, i32, i32) {
    unsafe {
        let fam_w: Vec<u16> = family.encode_utf16().chain(Some(0)).collect();
        let f = CreateFontW(
            -font_px, 0, 0, 0, weight, 0, 0, 0, Default::default(), Default::default(),
            Default::default(), Default::default(), 2, PCWSTR(fam_w.as_ptr()),
        );
        let mem0 = CreateCompatibleDC(None);
        let old_f0 = SelectObject(mem0, f.into());
        let mut wt: Vec<u16> = text.encode_utf16().collect();
        if wt.is_empty() {
            wt.push(0);
        }
        let mut sz = SIZE { cx: 0, cy: 0 };
        let _ = GetTextExtentPoint32W(mem0, &wt[..], &mut sz);
        SelectObject(mem0, old_f0);
        let _ = DeleteObject(f.into());
        let _ = DeleteDC(mem0);

        let pad = 10i32;
        let mw = (sz.cx.max(8) + pad * 2).min(1600);
        let mh = (sz.cy.max(font_px) + pad * 2 + 8).min(120);
        let mem = CreateCompatibleDC(None);
        let mut bmi = BITMAPINFO::default();
        bmi.bmiHeader.biSize = std::mem::size_of::<windows::Win32::Graphics::Gdi::BITMAPINFOHEADER>() as u32;
        bmi.bmiHeader.biWidth = mw;
        bmi.bmiHeader.biHeight = -mh;
        bmi.bmiHeader.biPlanes = 1;
        bmi.bmiHeader.biBitCount = 32;
        let mut bits_raw: *mut std::ffi::c_void = std::ptr::null_mut();
        let Ok(bmp) = CreateDIBSection(Some(mem), &bmi, DIB_RGB_COLORS, &mut bits_raw, None, 0) else {
            let _ = DeleteDC(mem);
            return (Vec::new(), 0, 0);
        };
        let old_b = SelectObject(mem, bmp.into());
        let black = CreateSolidBrush(color_rgb(0, 0, 0));
        let full = RECT { left: 0, top: 0, right: mw, bottom: mh };
        FillRect(mem, &full, black);
        let _ = DeleteObject(black.into());

        let f2 = CreateFontW(
            -font_px, 0, 0, 0, weight, 0, 0, 0, Default::default(), Default::default(),
            Default::default(), Default::default(), 2, PCWSTR(fam_w.as_ptr()),
        );
        let of2 = SelectObject(mem, f2.into());
        SetBkMode(mem, TRANSPARENT);
        SetTextColor(mem, COLORREF(0x00FFFFFF));
        let mut wt2: Vec<u16> = text.encode_utf16().collect();
        if wt2.is_empty() {
            wt2.push(0);
        }
        let mut rc = RECT { left: pad, top: pad, right: mw - pad, bottom: mh - pad };
        let _ = DrawTextW(mem, &mut wt2[..], &mut rc, DRAW_TEXT_FORMAT(0x00000020 | 0x00000004));
        SelectObject(mem, of2);
        let _ = DeleteObject(f2.into());

        let mut lum = vec![0u8; (mw * mh) as usize];
        let pbits = bits_raw as *const u32;
        for i in 0..(mw * mh) as usize {
            lum[i] = ((*pbits.add(i) >> 16) & 0xFF) as u8;
        }
        SelectObject(mem, old_b);
        let _ = DeleteObject(bmp.into());
        let _ = DeleteDC(mem);

        let mut minx = mw;
        let mut miny = mh;
        let mut maxx = -1i32;
        let mut maxy = -1i32;
        for y in 0..mh {
            for x in 0..mw {
                if lum[(y * mw + x) as usize] > 12 {
                    minx = minx.min(x);
                    miny = miny.min(y);
                    maxx = maxx.max(x);
                    maxy = maxy.max(y);
                }
            }
        }
        if maxx < minx {
            return (Vec::new(), 0, 0);
        }
        let cw = maxx - minx + 1;
        let ch = maxy - miny + 1;
        let mut tight = vec![0u8; (cw * ch) as usize];
        for y in 0..ch {
            for x in 0..cw {
                tight[(y * cw + x) as usize] = lum[((y + miny) * mw + (x + minx)) as usize];
            }
        }
        (tight, cw, ch)
    }
}

fn draw_mask(buf: &mut [[f32; 4]], bw: i32, bh: i32, mask: &[u8], mw: i32, mh: i32, gx: i32, gy: i32, col: (f32, f32, f32)) {
    for y in 0..mh {
        let yy = gy + y;
        if yy < 0 || yy >= bh {
            continue;
        }
        for x in 0..mw {
            let xx = gx + x;
            if xx < 0 || xx >= bw {
                continue;
            }
            let a = mask[(y * mw + x) as usize] as f32 / 255.0;
            if a > 0.004 {
                blend(buf, (yy * bw + xx) as usize, col.0, col.1, col.2, a);
            }
        }
    }
}

fn draw_centered_text(buf: &mut [[f32; 4]], text: &str, font_px: i32, weight: i32, family: &str, cx: f32, cy: f32, col: (f32, f32, f32)) {
    let (m, mw, mh) = text_mask(text, font_px, weight, family);
    if mw > 0 && mh > 0 {
        let gx = (cx - mw as f32 * 0.5).round() as i32;
        let gy = (cy - mh as f32 * 0.5).round() as i32;
        draw_mask(buf, CW, CH, &m, mw, mh, gx, gy, col);
    }
}

fn paint_pill_sdf(mode: &str, ring_frac: Option<f64>, wave: &[u8; BARS]) -> Vec<[f32; 4]> {
    let mut buf = vec![[0.0_f32; 4]; (CW * CH) as usize];
    if mode != "confirm" {
        let cx = CW as f32 * 0.5;
        let cy = 36.0;
        let (label, accent) = match mode {
            "thinking" => ("思考中", (104., 84., 204.)),
            "executing" => ("执行中", (0., 136., 112.)),
            "paused" => ("已暂停", (171., 98., 12.)),
            "waiting" => ("待补充", (171., 98., 12.)),
            _ if wave.iter().rev().take(4).any(|&h| h > 4) => ("正在听", (27., 100., 220.)),
            _ => ("聆听中", (86., 111., 146.)),
        };
        let icon: Vec<_> = PICK_UNIT.iter().map(|(x,y)| (cx - 87. + x*17., cy - 7. + y*17.)).collect();
        for y in 0..79 {
            for x in (CW/2 - 123)..(CW/2 + 123) {
                let (px, py) = (x as f32 + 0.5, y as f32 + 0.5);
                let idx = (y * CW + x) as usize;
                let d = sd_round_rect(px, py, cx, cy, 104., 22., 22.);
                let sh = sd_round_rect(px, py - 3., cx, cy, 104., 22., 22.);
                blend(&mut buf, idx, 17., 30., 52., 0.22 * (-sh.max(0.) / 5.).exp());
                blend(&mut buf, idx, 167., 181., 199., (0.5 - d).clamp(0.,1.));
                blend(&mut buf, idx, 248., 250., 254., (-0.5 - d).clamp(0.,1.) * 0.98);
                let medallion = (px - cx + 81.).hypot(py - cy);
                blend(&mut buf, idx, accent.0, accent.1, accent.2, (15.5 - medallion).clamp(0.,1.));
                if medallion < 15. {
                    let a = (1.75 - sd_poly(px, py, &icon)).clamp(0.,1.);
                    blend(&mut buf, idx, 255., 255., 255., a);
                }
                if (px - cx + 1.).abs() <= 0.51 && (py - cy).abs() < 9. {
                    blend(&mut buf, idx, 198., 207., 220., 0.65);
                }
            }
        }
        draw_centered_text(&mut buf, label, 16, 600, "Microsoft YaHei UI", cx - 33., cy, (24., 37., 56.));
        for (k, &level) in wave.iter().enumerate() {
            let x = CW/2 + 14 + 5 * k as i32;
            let half = 1.5 + level as f32 * 0.115;
            for yy in 22..50 {
                for xx in x-2..=x+2 {
                    let d = sd_round_rect(xx as f32 + 0.5, yy as f32 + 0.5, x as f32, cy, 1.5, half, 1.5);
                    let cov = (0.5 - d).clamp(0.,1.) * (0.46 + 0.54 * (level as f32 / 24.).min(1.));
                    blend(&mut buf, (yy*CW+xx) as usize, accent.0, accent.1, accent.2, cov);
                }
            }
        }
        return buf;
    }

    // The confirmation replaces the microphone pill at the same center.
    let rcx = CW as f32 * 0.5;
    let rcy = 36.0;
    let f = ring_frac.unwrap_or(0.0).clamp(0.0, 1.0);
    for y in (rcy as i32 - 24)..(rcy as i32 + 24) {
        for x in (rcx as i32 - 24)..(rcx as i32 + 24) {
            let px = x as f32 + 0.5;
            let py = y as f32 + 0.5;
            let dx = px - rcx;
            let dy = py - rcy;
            let rr = (dx * dx + dy * dy).sqrt();
            let dr = (rr - 14.5).abs() - 3.0; // ring radius 14.5, half thickness 3
            let idx = (y * CW + x) as usize;
            blend(&mut buf, idx, 250.0, 251.0, 253.0, (21.5 - rr).clamp(0.0, 1.0));
            let track_a = (0.5 - dr).clamp(0.0, 1.0);
            if track_a > 0.0 {
                blend(&mut buf, idx, 226.0, 232.0, 240.0, track_a);
            }
            if f > 0.004 {
                let mut ang = dx.atan2(-dy);
                if ang < 0.0 {
                    ang += 2.0 * PI as f32;
                }
                let sweep = f as f32 * 2.0 * PI as f32;
                // smooth arc end coverage (~3 degrees AA)
                let end_cov = ((sweep - ang + 0.03) / 0.06).clamp(0.0, 1.0);
                let cov = (0.5 - dr).clamp(0.0, 1.0) * end_cov;
                let col = if f > 0.4 { (16.0, 185.0, 129.0) } else if f > 0.2 { (245.0, 158.0, 11.0) } else { (239.0, 68.0, 68.0) };
                if cov > 0.0 {
                    blend(&mut buf, idx, col.0, col.1, col.2, cov);
                }
            }
        }
    }
    let rem = ((f * RING_COUNTDOWN_S as f64).ceil()).max(1.0) as u64;
    draw_centered_text(&mut buf, &format!("{}", rem), 14, 700, "Segoe UI", rcx, rcy, (15.0, 23.0, 42.0));

    buf
}

struct FrameBuf {
    mem: windows::Win32::Graphics::Gdi::HDC,
    bmp: windows::Win32::Graphics::Gdi::HBITMAP,
    old_bmp: windows::Win32::Graphics::Gdi::HGDIOBJ,
    bits: *mut u32,
}

unsafe fn present(hwnd: HWND, fb: &FrameBuf, buf: &[[f32; 4]], win_x: i32, win_y: i32) {
    unsafe {
        for (i, c) in buf.iter().enumerate() {
            let af = c[3].clamp(0.0, 1.0);
            let a = (af * 255.0).round() as u32;
            let r = c[0].clamp(0.0, a as f32).round() as u32;
            let g = c[1].clamp(0.0, a as f32).round() as u32;
            let b = c[2].clamp(0.0, a as f32).round() as u32;
            *fb.bits.add(i) = (a << 24) | (r << 16) | (g << 8) | b;
        }
        let dst = POINT { x: win_x, y: win_y };
        let sz = SIZE { cx: CW, cy: CH };
        let src = POINT { x: 0, y: 0 };
        let blend_f = BLENDFUNCTION { BlendOp: AC_SRC_OVER as u8, BlendFlags: 0, SourceConstantAlpha: 255, AlphaFormat: AC_SRC_ALPHA as u8 };
        let _ = UpdateLayeredWindow(hwnd, None, Some(&dst), Some(&sz), Some(fb.mem), Some(&src), COLORREF(0), Some(&blend_f), ULW_ALPHA);
    }
}

extern "system" fn wndproc(hwnd: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    match msg {
        WM_PAINT => unsafe {
            let mut ps = PAINTSTRUCT::default();
            let _ = BeginPaint(hwnd, &mut ps);
            let _ = EndPaint(hwnd, &ps);
            LRESULT(0)
        },
        WM_DESTROY => LRESULT(0),
        _ => unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) },
    }
}

pub fn start_top_hud(shared: ConfirmUiShared) -> Arc<Mutex<HudShared>> {
    let state = Arc::new(Mutex::new(HudShared {
        status_text: "Listening".to_string(),
        mode: "listening".to_string(),
        confirm: None,
        level: 0,
        last_sample: Instant::now(),
    }));
    let st_thread = Arc::clone(&state);

    let _ = std::thread::Builder::new().name("winlive-top-hud".into()).spawn(move || unsafe {
        let instance = GetModuleHandleW(None).unwrap_or_default();
        let wc = WNDCLASSW {
            lpfnWndProc: Some(wndproc),
            hInstance: instance.into(),
            lpszClassName: w!("WinliveTopHudPillClass"),
            hCursor: LoadCursorW(None, IDC_ARROW).unwrap_or_default(),
            hbrBackground: windows::Win32::Graphics::Gdi::HBRUSH(std::ptr::null_mut()),
            ..Default::default()
        };
        RegisterClassW(&wc);

        let sw = GetSystemMetrics(SM_CXSCREEN).max(800);
        let win_x = ((sw - CW) / 2).max(0);
        let win_y = 0;
        let ex_style = WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_LAYERED | WS_EX_TRANSPARENT;
        let title_w: Vec<u16> = "FastLane Listening".encode_utf16().chain(Some(0)).collect();
        let hwnd = CreateWindowExW(
            ex_style, w!("WinliveTopHudPillClass"), PCWSTR(title_w.as_ptr()), WS_POPUP,
            win_x, win_y, CW, CH, None, None, Some(instance.into()), None,
        )
        .unwrap_or_default();
        if hwnd.0 as isize == 0 {
            return;
        }
        let hwnd_raw = hwnd.0 as isize;
        if let Ok(mut set) = shared.protected_hwnds.lock() {
            set.insert(hwnd_raw);
        }

        let mem = CreateCompatibleDC(None);
        let mut bmi = BITMAPINFO::default();
        bmi.bmiHeader.biSize = std::mem::size_of::<windows::Win32::Graphics::Gdi::BITMAPINFOHEADER>() as u32;
        bmi.bmiHeader.biWidth = CW;
        bmi.bmiHeader.biHeight = -CH;
        bmi.bmiHeader.biPlanes = 1;
        bmi.bmiHeader.biBitCount = 32;
        let mut bits_raw: *mut std::ffi::c_void = std::ptr::null_mut();
        let bmp = match CreateDIBSection(Some(mem), &bmi, DIB_RGB_COLORS, &mut bits_raw, None, 0) {
            Ok(b) if !bits_raw.is_null() => b,
            _ => return,
        };
        let old_bmp = SelectObject(mem, bmp.into());
        let fb = FrameBuf { mem, bmp, old_bmp, bits: bits_raw as *mut u32 };

        let _ = SetWindowPos(hwnd, Some(HWND_TOPMOST), win_x, win_y, CW, CH, SWP_NOACTIVATE);
        let _ = ShowWindow(hwnd, SW_SHOWNOACTIVATE);

        let _ = GetAsyncKeyState(0x0D);
        let _ = GetAsyncKeyState(0x1B);
        let mut prev_enter_down = false;
        let mut prev_esc_down = false;
        let mut last_drawn_key = None;
        let mut wave = [0u8; BARS];
        let mut hud_confirm_title = false;
        let mut tick_count: u64 = 0;
        let mut iter: u64 = 0;
        let mut msg = MSG::default();

        loop {
            while PeekMessageW(&mut msg, None, 0, 0, PM_REMOVE).0 != 0 {
                let _ = TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }
            if !IsWindow(Some(hwnd)).as_bool() {
                break;
            }
            iter += 1;
            tick_count += 1;

            let mut reply: Option<(String, bool)> = None;
            let (mode_s, ring_frac, want_confirm) = {
                let mut guard = match st_thread.lock() {
                    Ok(g) => g,
                    Err(_) => break,
                };

                if tick_count % 2 == 0 {
                    let input = if guard.last_sample.elapsed() < Duration::from_millis(110) { guard.level } else { 0 };
                    advance_wave(&mut wave, input);
                }
                if let Some(slot) = guard.confirm.take() {
                    let cid = slot.confirm_id.clone();
                    let is_withdrawn = shared.withdrawn.lock().ok().and_then(|m| m.get(&cid).copied()).unwrap_or(false);
                    let now = Instant::now();
                    let timed_out = now >= slot.deadline;
                    let grace_done = now.duration_since(slot.shown_at) >= Duration::from_millis(250);

                    let mut finish: Option<bool> = None;
                    if is_withdrawn {
                        shared.open_dialogs.fetch_sub(1, Ordering::SeqCst);
                        guard.mode = "listening".into();
                    } else if timed_out {
                        finish = Some(false);
                    } else if grace_done {
                        let enter_st = GetAsyncKeyState(0x0D);
                        let esc_st = GetAsyncKeyState(0x1B);
                        let esc_hit = (esc_st & 1) != 0 || ((esc_st < 0) && !prev_esc_down);
                        let enter_hit = (enter_st & 1) != 0 || ((enter_st < 0) && !prev_enter_down);
                        prev_enter_down = enter_st < 0;
                        prev_esc_down = esc_st < 0;
                        if esc_hit {
                            finish = Some(false);
                        } else if enter_hit {
                            finish = Some(true);
                        }
                    }

                    if let Some(approved) = finish {
                        shared.open_dialogs.fetch_sub(1, Ordering::SeqCst);
                        guard.mode = if approved { "executing".into() } else { "listening".into() };
                        reply = Some((cid, approved));
                    } else if !is_withdrawn {
                        guard.confirm = Some(slot);
                    }
                } else {
                    prev_enter_down = GetAsyncKeyState(0x0D) < 0;
                    prev_esc_down = GetAsyncKeyState(0x1B) < 0;
                    if guard.mode == "done" || guard.mode == "confirm" {
                        guard.mode = "listening".into();
                    }
                }

                if let Some(slot) = guard.confirm.as_ref() {
                    let rem_s = slot.deadline.saturating_duration_since(Instant::now()).as_secs_f64();
                    let frac = (rem_s / slot.total_s.max(0.5)).clamp(0.0, 1.0);
                    ("confirm".to_string(), Some(frac), true)
                } else {
                    let m2 = match guard.mode.as_str() {
                        "thinking" => "thinking",
                        "executing" => "executing",
                        "speaking" => "speaking",
                        "paused" => "paused",
                        "waiting" => "waiting",
                        _ => "listening",
                    }
                    .to_string();
                    (m2, None, false)
                }
            };

            if let Some((cid, approved)) = reply {
                let env = make_envelope("confirm.reply", json!({"confirm_id": cid, "approved": approved}), None);
                let _ = shared.out_tx.send(OutMsg::Text(env.to_string()));
            }

            if want_confirm != hud_confirm_title {
                hud_confirm_title = want_confirm;
                let tw: Vec<u16> = (if hud_confirm_title { "Freefall FastLane 安全确认" } else { "FastLane Listening" })
                    .encode_utf16().chain(Some(0)).collect();
                let _ = SetWindowTextW(hwnd, PCWSTR(tw.as_ptr()));
            }

            if iter % 50 == 0 {
                // Keep pinned topmost & centered without activating
                let _ = SetWindowPos(hwnd, Some(HWND_TOPMOST), win_x, win_y, CW, CH, SWP_NOACTIVATE);
            }

            let frac_key = ring_frac.map(|f| (f * 200.0).round() as i32).unwrap_or(-1);
            let key = (mode_s.clone(), frac_key, if want_confirm { [0; BARS] } else { wave });
            if last_drawn_key.as_ref() != Some(&key) {
                last_drawn_key = Some(key);
                let buf = paint_pill_sdf(&mode_s, ring_frac, &wave);
                present(hwnd, &fb, &buf, win_x, win_y);
            }

            std::thread::sleep(Duration::from_millis(16));
        }

        if let Ok(mut set) = shared.protected_hwnds.lock() {
            set.remove(&hwnd_raw);
        }
        let _ = SelectObject(mem, old_bmp);
        let _ = DeleteObject(bmp.into());
        let _ = DeleteDC(mem);
        let _ = DestroyWindow(hwnd);
    });

    state
}

pub fn spawn_confirm_dialog(d: serde_json::Value, shared: ConfirmUiShared, hud: Option<Arc<Mutex<HudShared>>>) {
    let confirm_id = d["confirm_id"].as_str().unwrap_or("").to_string();
    if confirm_id.is_empty() {
        return;
    }
    let now = Instant::now();

    shared.open_dialogs.fetch_add(1, Ordering::SeqCst);

    if let Some(h) = hud {
        if let Ok(mut g) = h.lock() {
            if g.confirm.is_some() {
                shared.open_dialogs.fetch_sub(1, Ordering::SeqCst);
            }
            g.confirm = Some(ConfirmSlot {
                confirm_id,
                deadline: now + Duration::from_secs(RING_COUNTDOWN_S),
                total_s: RING_COUNTDOWN_S as f64,
                shown_at: now,
            });
            g.mode = "confirm".to_string();
        }
    }
}

pub fn push_hud_status(hud: &Arc<Mutex<HudShared>>, mode: &str, text: &str) {
    if let Ok(mut g) = hud.lock() {
        if g.confirm.is_some() {
            return;
        }
        let t = text.trim();
        if !t.is_empty() {
            g.status_text = t.to_string();
        }
        if !mode.is_empty() {
            g.mode = mode.to_string();
        }
    }
}


#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn waveform_reacts_then_rests() {
        let mut w = [0; BARS];
        advance_wave(&mut w, 90);
        advance_wave(&mut w, 0);
        assert_eq!(&w[BARS - 2..], &[90, 49]);
        for _ in 0..30 { advance_wave(&mut w, 0); }
        assert_eq!(w, [0; BARS]);
    }
}
