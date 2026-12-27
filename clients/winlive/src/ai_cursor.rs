//! Skydive-style BLACK rounded pointer cursor with SOFT WHITE outer glow (user reference image).
//! - No circle ring, no text badge, no blue fill: solid near-black rounded arrow surrounded by soft white halo.
//! - Per-pixel premultiplied alpha via UpdateLayeredWindow (pure-Rust anti-aliased signed-distance rasterizer).
//! - Follow posted moves exactly. Interpolate distant UIA targets on the display thread only.
//! - WS_EX_TRANSPARENT (click-through) | WS_EX_NOACTIVATE | WS_EX_TOPMOST; zero added input latency.
use std::collections::HashSet;
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

use windows::core::w;
use windows::Win32::Foundation::{COLORREF, HWND, LPARAM, LRESULT, POINT, SIZE, WPARAM};
use windows::Win32::Graphics::Gdi::{
    BeginPaint, CreateCompatibleDC, CreateDIBSection, DeleteDC, DeleteObject, EndPaint, SelectObject, BITMAPINFO,
    BLENDFUNCTION, DIB_RGB_COLORS, PAINTSTRUCT, AC_SRC_ALPHA, AC_SRC_OVER,
};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::UI::WindowsAndMessaging::{
    CreateWindowExW, DefWindowProcW, DestroyWindow, DispatchMessageW, GetCursorPos, IsWindow, LoadCursorW, MSG, PM_REMOVE,
    PeekMessageW, RegisterClassW, ShowWindow, TranslateMessage, UpdateLayeredWindow, IDC_ARROW, SW_HIDE, SW_SHOWNOACTIVATE,
    ULW_ALPHA, WM_DESTROY, WM_PAINT, WNDCLASSW, WS_POPUP, WS_EX_LAYERED, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW, WS_EX_TOPMOST,
    WS_EX_TRANSPARENT,
};

use freefall_client_core::plan::PlannedEvent;

const WIN_SZ: i32 = 128;
const HALF: f32 = 64.0;
const AUTO_HIDE_MS: u64 = 2500;

// Codex rounded-pick cursor measured from user reference (msg2390_0.png, IoU 0.88 fit).
// Coordinates relative to VISUAL rounded tip apex (0,0), y down, pointing up-left.
const ARROW_UNIT: [(f32, f32); 4] = [
    (-0.0550, -0.0631),
    (0.8851, 0.2778),
    (0.4439, 0.5516),
    (0.1300, 0.8441),
];
const CR_UNIT: f32 = 0.0801;
const UNIT_PX: f32 = 34.0;
const RIM_PX: f32 = 2.9;

struct CursorVis {
    from: (f64, f64),
    glide_ms: f64,
    target_x: f64,
    target_y: f64,
    has_pos: bool,
    last_action: Instant,
}

static CURSOR_VIS: OnceLock<Mutex<CursorVis>> = OnceLock::new();
static RENDERER: OnceLock<std::thread::Thread> = OnceLock::new();

impl CursorVis {
    fn position(&self, now: Instant) -> (f64, f64) {
        let target = (self.target_x, self.target_y);
        if self.glide_ms == 0. { return target; }
        let fraction = now.saturating_duration_since(self.last_action).as_secs_f64() * 1000. / self.glide_ms;
        crate::motion::between(self.from, target, fraction)
    }
}

fn sharp_points(scale: f32) -> Vec<(f32, f32)> {
    ARROW_UNIT.iter().map(|(x, y)| (HALF + x * UNIT_PX * scale, HALF + y * UNIT_PX * scale)).collect()
}

/// Anchor point where cursor-linked captions/annotations attach (global physical px).
/// Uses AI cursor target while recently active, otherwise the real OS pointer position.
pub fn anchor_cursor_pos() -> (f64, f64) {
    if let Some(m) = CURSOR_VIS.get() {
        if let Ok(g) = m.lock() {
            if g.has_pos && g.last_action.elapsed() <= Duration::from_millis(AUTO_HIDE_MS) {
                return (g.target_x, g.target_y);
            }
        }
    }
    unsafe {
        let mut p = POINT { x: 0, y: 0 };
        let _ = GetCursorPos(&mut p);
        (p.x as f64, p.y as f64)
    }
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

fn seg_dist(px: f32, py: f32, ax: f32, ay: f32, bx: f32, by: f32) -> f32 {
    let vx = bx - ax;
    let vy = by - ay;
    let l2 = vx * vx + vy * vy;
    let t = if l2 > 1e-9 { (((px - ax) * vx + (py - ay) * vy) / l2).clamp(0.0, 1.0) } else { 0.0 };
    let dx = px - (ax + t * vx);
    let dy = py - (ay + t * vy);
    (dx * dx + dy * dy).sqrt()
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

fn raster_cursor(buf: &mut [[f32; 4]]) {
    let pts = sharp_points(1.0);
    let cr = CR_UNIT * UNIT_PX;
    let rim = RIM_PX;

    let x0 = (HALF - 22.0).floor() as i32;
    let y0 = (HALF - 22.0).floor() as i32;
    let x1 = (HALF + 52.0).ceil() as i32;
    let y1 = (HALF + 56.0).ceil() as i32;

    for y in y0.max(0)..y1.min(WIN_SZ) {
        for x in x0.max(0)..x1.min(WIN_SZ) {
            let px = x as f32 + 0.5;
            let py = y as f32 + 0.5;
            let d_sharp = sd_poly(px, py, &pts);
            let d_fill = d_sharp - cr;
            let d_white = d_fill - rim;

            let idx = (y * WIN_SZ + x) as usize;

            // 1) Soft subtle drop shadow outside white rim (gives clean lift on light backgrounds, zero ring circles)
            if d_white > -0.5 {
                let d_sh = sd_poly(px, py - 2.0, &pts) - cr - rim;
                if d_sh > -1.5 {
                    let sa = 0.22 * (-(d_sh.max(0.0)) / 4.8).exp();
                    blend(buf, idx, 58.0, 62.0, 72.0, sa);
                }
            }

            // 2) Crisp pure-white border rim (~2.9px) around black body (exact reference look)
            let white_cov = (0.5 - d_white).clamp(0.0, 1.0);
            if white_cov > 0.0 {
                blend(buf, idx, 255.0, 255.0, 255.0, white_cov);
            }

            // 3) Solid pure near-black rounded body with Minkowski-rounded corners
            let fill_cov = (0.5 - d_fill).clamp(0.0, 1.0);
            if fill_cov > 0.0 {
                let light = ((HALF + 28.0 - py) / 32.0).clamp(0., 1.) * 17.;
                blend(buf, idx, 9. + light, 13. + light, 22. + light, fill_cov);
            }
        }
    }
}

extern "system" fn wndproc(hwnd: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    if msg == WM_PAINT {
        unsafe {
            let mut ps = PAINTSTRUCT::default();
            let _ = BeginPaint(hwnd, &mut ps);
            let _ = EndPaint(hwnd, &ps);
        }
        return LRESULT(0);
    }
    if msg == WM_DESTROY {
        return LRESULT(0);
    }
    unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) }
}

struct FrameBuf {
    mem: windows::Win32::Graphics::Gdi::HDC,
    bmp: windows::Win32::Graphics::Gdi::HBITMAP,
    old_bmp: windows::Win32::Graphics::Gdi::HGDIOBJ,
    bits: *mut u32,
}

unsafe fn prepare_bitmap(fb: &FrameBuf) {
    unsafe {
        let mut acc = [[0.0_f32; 4]; (WIN_SZ * WIN_SZ) as usize];
        raster_cursor(&mut acc);
        for i in 0..acc.len() {
            let af = acc[i][3].clamp(0.0, 1.0);
            let a = (af * 255.0).round() as u32;
            let r = (acc[i][0].clamp(0.0, a as f32)).round() as u32;
            let g = (acc[i][1].clamp(0.0, a as f32)).round() as u32;
            let b = (acc[i][2].clamp(0.0, a as f32)).round() as u32;
            *fb.bits.add(i) = (a << 24) | (r << 16) | (g << 8) | b;
        }

    }
}

unsafe fn present(hwnd: HWND, fb: &FrameBuf, cur_x: f64, cur_y: f64) {
    unsafe {
        let dst = POINT { x: (cur_x.round() as i32) - (HALF as i32), y: (cur_y.round() as i32) - (HALF as i32) };
        let sz = SIZE { cx: WIN_SZ, cy: WIN_SZ };
        let src = POINT { x: 0, y: 0 };
        let blend_f = BLENDFUNCTION { BlendOp: AC_SRC_OVER as u8, BlendFlags: 0, SourceConstantAlpha: 255, AlphaFormat: AC_SRC_ALPHA as u8 };
        let _ = UpdateLayeredWindow(hwnd, None, Some(&dst), Some(&sz), Some(fb.mem), Some(&src), COLORREF(0), Some(&blend_f), ULW_ALPHA);
    }
}

pub fn notify_planned_event(ev: &PlannedEvent) {
    if let PlannedEvent::MouseMove { x, y } = ev {
        update_target(*x, *y, false);
    }
}

pub fn flash_target(x: f64, y: f64) {
    update_target(x, y, true);
}

fn update_target(x: f64, y: f64, animate: bool) {
    if let Some(mut g) = CURSOR_VIS.get().and_then(|m| m.lock().ok()) {
        let now = Instant::now();
        g.from = g.position(now);
        let d = (x - g.from.0).hypot(y - g.from.1);
        g.glide_ms = if animate && g.has_pos && d >= 16. && g.last_action.elapsed().as_millis() < AUTO_HIDE_MS as u128 {
            (d.sqrt() * 2.).clamp(22., 68.)
        } else { 0. };
        g.has_pos = true;
        g.target_x = x;
        g.target_y = y;
        g.last_action = now;
    }
    if let Some(worker) = RENDERER.get() { worker.unpark(); }
}

pub fn start_ai_cursor(protected_hwnds: Arc<Mutex<HashSet<isize>>>) {
    if CURSOR_VIS.get().is_some() {
        return;
    }
    let now = Instant::now() - Duration::from_secs(10);
    let _ = CURSOR_VIS.set(Mutex::new(CursorVis {
        from: (0., 0.), glide_ms: 0.,
        target_x: 0.0, target_y: 0.0, has_pos: false,
        last_action: now,
    }));

    let _ = std::thread::Builder::new().name("winlive-ai-cursor".into()).spawn(move || unsafe {
        let instance = GetModuleHandleW(None).unwrap_or_default();
        let wc = WNDCLASSW {
            lpfnWndProc: Some(wndproc),
            hInstance: instance.into(),
            lpszClassName: w!("WinliveAICursorClass"),
            hCursor: LoadCursorW(None, IDC_ARROW).unwrap_or_default(),
            ..Default::default()
        };
        RegisterClassW(&wc);

        let ex_style = WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_LAYERED | WS_EX_TRANSPARENT;
        let hwnd = CreateWindowExW(
            ex_style, w!("WinliveAICursorClass"), w!("FastLane AI Cursor"),
            WS_POPUP, 0, 0, WIN_SZ, WIN_SZ, None, None, Some(instance.into()), None,
        )
        .unwrap_or_default();
        if hwnd.0 as isize == 0 {
            return;
        }
        let hwnd_raw = hwnd.0 as isize;
        if let Ok(mut set) = protected_hwnds.lock() {
            set.insert(hwnd_raw);
        }

        let mem = CreateCompatibleDC(None);
        let mut bmi = BITMAPINFO::default();
        bmi.bmiHeader.biSize = std::mem::size_of::<windows::Win32::Graphics::Gdi::BITMAPINFOHEADER>() as u32;
        bmi.bmiHeader.biWidth = WIN_SZ;
        bmi.bmiHeader.biHeight = -WIN_SZ;
        bmi.bmiHeader.biPlanes = 1;
        bmi.bmiHeader.biBitCount = 32;
        let mut bits_raw: *mut std::ffi::c_void = std::ptr::null_mut();
        let bmp = match CreateDIBSection(Some(mem), &bmi, DIB_RGB_COLORS, &mut bits_raw, None, 0) {
            Ok(b) if !bits_raw.is_null() => b,
            _ => {
                eprintln!("[ai_cursor] CreateDIBSection failed");
                return;
            }
        };
        let old_bmp = SelectObject(mem, bmp.into());
        let fb = FrameBuf { mem, bmp, old_bmp, bits: bits_raw as *mut u32 };

        let mut msg = MSG::default();
        let mut is_shown = false;
        prepare_bitmap(&fb);
        let _ = RENDERER.set(std::thread::current());
        let mut drawn = None;
        while IsWindow(Some(hwnd)).as_bool() {
            while PeekMessageW(&mut msg, None, 0, 0, PM_REMOVE).0 != 0 {
                let _ = TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }
            if !IsWindow(Some(hwnd)).as_bool() {
                break;
            }

            let (show, cx, cy, active) = {
                let Some(g) = CURSOR_VIS.get().and_then(|m| m.lock().ok()) else { break };
                let now = Instant::now();
                let elapsed = now.saturating_duration_since(g.last_action);
                let (x, y) = g.position(now);
                (g.has_pos && elapsed <= Duration::from_millis(AUTO_HIDE_MS), x, y,
                 elapsed.as_secs_f64() * 1000. < g.glide_ms)
            };
            if show {
                let key = (cx.round() as i32, cy.round() as i32);
                if !is_shown || drawn != Some(key) {
                    if drawn.is_none() {
                        present(hwnd, &fb, cx, cy);
                    } else {
                        use windows::Win32::UI::WindowsAndMessaging::{SetWindowPos, SWP_NOACTIVATE, SWP_NOSIZE, SWP_NOZORDER};
                        let _ = SetWindowPos(hwnd, None, key.0 - HALF as i32, key.1 - HALF as i32,
                            0, 0, SWP_NOACTIVATE | SWP_NOSIZE | SWP_NOZORDER);
                    }
                    drawn = Some(key);
                }
                if !is_shown {
                    let _ = ShowWindow(hwnd, SW_SHOWNOACTIVATE);
                    is_shown = true;
                }
            } else if is_shown {
                let _ = ShowWindow(hwnd, SW_HIDE);
                is_shown = false;
            }

            std::thread::park_timeout(Duration::from_millis(if active { 6 } else { 80 }));
        }

        SelectObject(mem, old_bmp);
        let _ = DeleteObject(fb.bmp.into());
        let _ = DeleteDC(mem);
        if let Ok(mut set) = protected_hwnds.lock() {
            set.remove(&hwnd_raw);
        }
        let _ = DestroyWindow(hwnd);
    });
}
