//! Rich on-screen ANNOTATION & INK overlay (`ink.draw`):
//! - Shapes: rounded boxes (`rect`), ellipses/circles (`ellipse`), thick arrows (`arrow`),
//!   smooth freehand polylines/curves (`poly`, Catmull-Rom interpolated with round caps & optional white under-stroke),
//!   and TRUE TRANSPARENT-BACKGROUND CAPTIONS (`label` / `text`: dark glyphs + soft white glow halo, ZERO background fill).
//! - Multiple items coexist (pool of 24 click-through layered windows). Auto-expire after ttl_ms; `clear` clears all.
//! - Per-pixel premultiplied alpha via UpdateLayeredWindow: outside glyphs/strokes pixels are strictly alpha=0.
use std::collections::HashSet;
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};
use crate::uia_exec::CachedTable;
use freefall_client_core::protocol::AxElement;

use windows::core::w;
use windows::Win32::Foundation::{COLORREF, HWND, LPARAM, LRESULT, POINT, RECT, SIZE, WPARAM};
use windows::Win32::Graphics::Gdi::{
    BeginPaint, CreateCompatibleDC, CreateDIBSection, CreateFontW, CreateSolidBrush, DeleteDC, DeleteObject,
    DrawTextW, EndPaint, FillRect, SelectObject, SetBkMode, SetTextColor, BITMAPINFO, BLENDFUNCTION,
    DIB_RGB_COLORS, DRAW_TEXT_FORMAT, FW_BOLD, HBRUSH, HGDIOBJ, PAINTSTRUCT, TRANSPARENT,
    AC_SRC_ALPHA, AC_SRC_OVER,
};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::UI::WindowsAndMessaging::{
    CreateWindowExW, DefWindowProcW, DestroyWindow, DispatchMessageW, GetSystemMetrics, IsWindow, LoadCursorW, MSG, PM_REMOVE,
    PeekMessageW, RegisterClassW, ShowWindow, TranslateMessage, UpdateLayeredWindow, IDC_ARROW, SM_CXSCREEN, SM_CYSCREEN,
    SetWindowPos, SWP_NOACTIVATE, SWP_NOSIZE, SWP_NOZORDER, SW_HIDE, SW_SHOWNOACTIVATE, ULW_ALPHA, WM_DESTROY, WM_PAINT, WNDCLASSW, WS_POPUP, WS_EX_LAYERED, WS_EX_NOACTIVATE,
    WS_EX_TOOLWINDOW, WS_EX_TOPMOST, WS_EX_TRANSPARENT,
};

const POOL_SIZE: usize = 24;
static INK_WAKE: OnceLock<std::sync::mpsc::SyncSender<()>> = OnceLock::new();

// Wake the window owner once per burst. A full queue already guarantees a redraw.
fn wake_renderer() {
    if let Some(tx) = INK_WAKE.get() {
        let _ = tx.try_send(());
    }
}

#[derive(Clone)]
pub struct InkItem {
    tracking: Option<(Arc<CachedTable>, u32)>,
    pub id: u64,
    pub shape: String,
    pub x: f64,
    pub y: f64,
    pub w: f64,
    pub h: f64,
    pub x2: f64,
    pub y2: f64,
    pub text: String,
    pub color: (u8, u8, u8),
    pub opacity: f32,
    pub pts: Vec<(f64, f64)>,
    pub stroke_w: f32,
    pub born: Instant,
    pub ttl_ms: u64,
    pub tag: String,
}

struct InkShared {
    next_id: u64,
    items: Vec<InkItem>,
    latest: Option<(Arc<CachedTable>, Instant)>,
    watch: bool,
    hover: Option<InkItem>,
}

static INK: OnceLock<Mutex<InkShared>> = OnceLock::new();

pub fn watch_cursor(enabled: bool) {
    if let Some(mut g) = INK.get().and_then(|m| m.lock().ok()) {
        g.watch = enabled;
        g.hover = None;
    }
    wake_renderer();
}

fn bounds(ct: &CachedTable, el: &AxElement) -> [f64; 4] {
    let [x, y, w, h] = ct.region;
    let sx = w / ct.frame[0].max(1) as f64;
    let sy = h / ct.frame[1].max(1) as f64;
    [x + (el.x as f64 + 0.5) * sx, y + (el.y as f64 + 0.5) * sy, el.w as f64 * sx, el.h as f64 * sy]
}

// Translation is available directly from the owning HWND, much earlier than
// the next full accessibility snapshot. UIA retains authority over identity,
// layout changes, disappearance and resize.
struct WindowAnchor {
    hwnd: HWND,
    pid: u32,
    origin: (i32, i32),
    last: (i32, i32),
}

impl WindowAnchor {
    fn for_mark(item: &InkItem, pos: (i32, i32)) -> Option<Self> {
        use windows::Win32::UI::WindowsAndMessaging::{GetAncestor, WindowFromPoint, GA_ROOT, GetWindowRect};
        let (table, n) = item.tracking.as_ref()?;
        let target = table.elements.iter().find(|e| e.n == Some(*n))?;
        let [x, y, w, h] = bounds(table, target);
        let point = POINT { x: (x + w/2.).round() as i32, y: (y + h/2.).round() as i32 };
        let hwnd = unsafe { GetAncestor(WindowFromPoint(point), GA_ROOT) };
        let pid = table.binding_for(*n).0;
        if freefall_windows::win::probe::pid_of(hwnd) != pid { return None; }
        let mut rect = RECT::default();
        unsafe { GetWindowRect(hwnd, &mut rect) }.ok()?;
        Some(Self { hwnd, pid, origin: (pos.0 - rect.left, pos.1 - rect.top), last: pos })
    }

    fn reposition(&mut self, overlay: HWND) -> bool {
        use windows::Win32::UI::WindowsAndMessaging::{IsIconic, IsWindowVisible, GetWindowRect};
        let mut rect = RECT::default();
        unsafe {
            if !IsWindowVisible(self.hwnd).as_bool() || IsIconic(self.hwnd).as_bool()
                || freefall_windows::win::probe::pid_of(self.hwnd) != self.pid
                || GetWindowRect(self.hwnd, &mut rect).is_err() {
                return false;
            }
            let next = (rect.left + self.origin.0, rect.top + self.origin.1);
            if next != self.last && SetWindowPos(overlay, None, next.0, next.1, 0, 0,
                SWP_NOACTIVATE | SWP_NOSIZE | SWP_NOZORDER).is_ok() {
                self.last = next;
            }
        }
        true
    }
}

fn follow(item: &mut InkItem, fresh: &Arc<CachedTable>, serial: &mut u64) -> bool {
    let Some((old, n)) = &item.tracking else { return true };
    if old.table_id == fresh.table_id { return true; }
    let Some(before) = old.elements.iter().find(|e| e.n == Some(*n)) else { return false };
    let owner = old.binding_for(*n);
    let mut hits = fresh.elements.iter().filter(|e| {
        e.n.is_some_and(|i| fresh.binding_for(i) == owner)
            && e.role == before.role && e.title == before.title && e.id == before.id
            && e.label == before.label && e.role != "password"
    });
    let Some(after) = hits.next() else { return false };
    let [x, y, w, h] = bounds(old, before);
    let [nx, ny, nw, nh] = bounds(fresh, after);
    if hits.next().is_some() {
        // Indistinguishable duplicates may stay put, but never jump to another one.
        return fresh.elements.iter().any(|e| e.n.is_some_and(|i| fresh.binding_for(i) == owner)
            && e.role == before.role && e.title == before.title && e.id == before.id && e.label == before.label
            && bounds(fresh, e) == [x, y, w, h]);
    }
    if [x, y, w, h] != [nx, ny, nw, nh] {
        if item.shape == "arrow" {
            item.x2 = nx + nw / 2.;
            item.y2 = ny + nh / 2.;
            let [left, top, width, height] = fresh.region;
            item.x = item.x2 + if item.x2 < left + width / 2. { 190. } else { -190. };
            item.y = item.y2 + if item.y2 < top + height / 2. { 120. } else { -120. };
        } else {
            item.x += nx - x;
            item.y += ny - y;
            item.w = (item.w + nw - w).max(2.);
            item.h = (item.h + nh - h).max(2.);
        }
        *serial += 1;
        item.id = *serial;
    }
    item.tracking = Some((Arc::clone(fresh), after.n.unwrap()));
    true
}

pub fn publish_table(ct: &Arc<CachedTable>) {
    if let Some(mut g) = INK.get().and_then(|m| m.lock().ok()) {
        let mut serial = g.next_id;
        let old_len = g.items.len();
        g.items.retain_mut(|item| follow(item, ct, &mut serial));
        if old_len != g.items.len() || serial != g.next_id || g.watch { wake_renderer(); }
        g.next_id = serial;
        g.latest = Some((Arc::clone(ct), Instant::now()));
    }
}

fn under_pointer(ct: &CachedTable, x: f64, y: f64, pid: u32) -> Option<([f64; 4], String)> {
    let mut best = None;
    let mut area = f64::MAX;
    for el in &ct.elements {
        if !el.n.is_some_and(|i| ct.binding_for(i).0 == pid)
            || matches!(el.role.as_str(), "password" | "window" | "pane" | "document" | "group" | "terminal") {
            continue;
        }
        let rect @ [l, t, w, h] = bounds(ct, el);
        if x >= l && y >= t && x < l+w && y < t+h && w*h < area {
            area = w*h;
            best = Some((rect, el));
        }
    }
    best.map(|(rect, el)| {
        let label = el.title.as_ref().or(el.label.as_ref()).map(String::as_str).unwrap_or(&el.role);
        (rect, label.chars().take(24).collect())
    })
}

fn update_hover(g: &mut InkShared) {
    use windows::Win32::UI::WindowsAndMessaging::{GetCursorPos, WindowFromPoint};
    let hit = g.latest.as_ref().and_then(|(ct, at)| {
        if at.elapsed() > Duration::from_millis(900) { return None; }
        let mut p = POINT::default();
        unsafe { GetCursorPos(&mut p) }.ok()?;
        let pid = freefall_windows::win::probe::pid_of(unsafe { WindowFromPoint(p) });
        under_pointer(ct, p.x as f64, p.y as f64, pid)
    });
    let Some(([x,y,w,h], text)) = hit else { g.hover = None; return };
    if g.hover.as_ref().is_some_and(|i| [i.x,i.y,i.w,i.h] == [x,y,w,h] && i.text == text) { return; }
    g.next_id += 1;
    g.hover = Some(InkItem {
        id: g.next_id, tracking: None, tag: String::new(), shape: "rect".into(), x, y, w, h,
        x2: 0., y2: 0., text, color: (27, 100, 220), opacity: 1., pts: vec![],
        stroke_w: 3., born: Instant::now(), ttl_ms: 0,
    });
}

fn parse_color_rgba(c: Option<&str>, default: (u8, u8, u8)) -> ((u8, u8, u8), f32) {
    let Some(s) = c.map(|s| s.trim()) else { return (default, 1.0) };
    if s.starts_with('#') && (s.len() == 9 || s.len() == 7) {
        let r = u8::from_str_radix(&s[1..3], 16).unwrap_or(default.0);
        let g = u8::from_str_radix(&s[3..5], 16).unwrap_or(default.1);
        let b = u8::from_str_radix(&s[5..7], 16).unwrap_or(default.2);
        let a = if s.len() == 9 { u8::from_str_radix(&s[7..9], 16).unwrap_or(255) as f32 / 255.0 } else { 1.0 };
        return ((r, g, b), a);
    }
    match s.to_ascii_lowercase().as_str() {
        "red" => ((239, 68, 68), 1.0),
        "orange" => ((245, 158, 11), 1.0),
        "yellow" => ((234, 179, 8), 1.0),
        "green" => ((34, 197, 94), 1.0),
        "mint" | "teal" => ((20, 184, 166), 1.0),
        "blue" => ((59, 130, 246), 1.0),
        "purple" | "violet" => ((139, 92, 246), 1.0),
        "pink" => ((236, 72, 153), 1.0),
        "black" => ((24, 24, 28), 1.0),
        _ => (default, 1.0),
    }
}

pub fn draw_ink_full(
    tracking: Option<(Arc<CachedTable>, u32)>,
    shape: &str,
    x: f64,
    y: f64,
    w: f64,
    h: f64,
    x2: f64,
    y2: f64,
    text: &str,
    color: Option<&str>,
    ttl_ms: u64,
    pts: Vec<(f64, f64)>,
    stroke_w: f32,
) {
    draw_ink_tagged(tracking, shape, x, y, w, h, x2, y2, text, color, ttl_ms, pts, stroke_w, "");
}

/// Tagged variant: non-empty `tag` replaces previous item with same tag in place (others untouched).
/// shape="erase_tag" removes only items matching `tag`; shape="erase_last" removes only most recent item.
pub fn draw_ink_tagged(
    tracking: Option<(Arc<CachedTable>, u32)>,
    shape: &str,
    x: f64,
    y: f64,
    w: f64,
    h: f64,
    x2: f64,
    y2: f64,
    text: &str,
    color: Option<&str>,
    ttl_ms: u64,
    pts: Vec<(f64, f64)>,
    stroke_w: f32,
    tag: &str,
) {
    let Some(m) = INK.get() else { return };
    let shape_low = shape.to_ascii_lowercase();
    if shape_low == "erase_tag" {
        let tq = tag.trim().to_string();
        if !tq.is_empty() {
            if let Ok(mut g) = m.lock() {
                g.items.retain(|it| it.tag != tq);
            }
            wake_renderer();
        }
        return;
    }
    if shape_low == "erase_last" {
        if let Ok(mut g) = m.lock() {
            g.items.pop();
        }
        wake_renderer();
        return;
    }
    if shape_low == "clear" || (shape_low == "erase" && tag.trim().is_empty()) {
        if let Ok(mut g) = m.lock() {
            g.items.clear();
            g.watch = false;
            g.hover = None;
        }
        clear_scenes();
        return;
    }

    let (norm_shape, default_col, default_w) = match shape_low.as_str() {
        "rect" | "box" | "highlight" => ("rect", (34, 197, 94), 3.5),
        "ellipse" | "circle" | "oval" => ("ellipse", (245, 158, 11), 4.0),
        "arrow" | "line" => ("arrow", (239, 68, 68), 5.6),
        "poly" | "stroke" | "pen" => ("poly", (239, 68, 68), stroke_w.max(1.0)),
        "text" | "subtitle" => ("text", (20, 24, 32), 26.0),
        _ => ("label", (20, 24, 32), 24.0),
    };
    let (col, opacity) = parse_color_rgba(color, default_col);
    let ttl = ttl_ms.clamp(500, 10_000);
    let tag_clean = tag.trim().to_string();

    if let Ok(mut g) = m.lock() {
        if !tag_clean.is_empty() {
            g.items.retain(|it| it.tag != tag_clean);
        }
        g.next_id = g.next_id.wrapping_add(1);
        let id = g.next_id;
        g.items.push(InkItem {
            tag: tag_clean,
            tracking,
            id,
            shape: norm_shape.to_string(),
            x,
            y,
            w: w.clamp(0.0, 4000.0),
            h: h.clamp(0.0, 3000.0),
            x2,
            y2,
            text: text.chars().take(120).collect(),
            color: col,
            opacity,
            pts,
            stroke_w: if stroke_w > 0.0 { stroke_w } else { default_w },
            born: Instant::now(),
            ttl_ms: ttl,
        });
        while g.items.len() > POOL_SIZE {
            g.items.remove(0);
        }
    }
    wake_renderer();
}

// ---------------- Pure-Rust premultiplied raster helpers ----------------
#[inline]
fn blend_px(buf: &mut [[f32; 4]], w: i32, h: i32, x: i32, y: i32, r: f32, g: f32, b: f32, a: f32) {
    if x < 0 || y < 0 || x >= w || y >= h || a <= 0.0005 {
        return;
    }
    let a = a.clamp(0.0, 1.0);
    let idx = (y * w + x) as usize;
    let d = buf[idx];
    let k = 1.0 - a;
    buf[idx] = [r * a + d[0] * k, g * a + d[1] * k, b * a + d[2] * k, a + d[3] * k];
}

fn sd_round_rect(px: f32, py: f32, x: f32, y: f32, w: f32, h: f32, r: f32) -> f32 {
    let cx = x + w * 0.5;
    let cy = y + h * 0.5;
    let hx = (w * 0.5 - r).max(0.0);
    let hy = (h * 0.5 - r).max(0.0);
    let qx = (px - cx).abs() - hx;
    let qy = (py - cy).abs() - hy;
    let ox = qx.max(0.0);
    let oy = qy.max(0.0);
    (ox * ox + oy * oy).sqrt() + qx.max(qy).min(0.0) - r
}

fn round_rect_stroke(buf: &mut [[f32; 4]], ww: i32, wh: i32, x: f32, y: f32, w: f32, h: f32, r: f32, thick: f32, col: (u8, u8, u8), alpha_mul: f32) {
    let pad = thick + 2.0;
    let x0 = (x - pad).floor().max(0.0) as i32;
    let y0 = (y - pad).floor().max(0.0) as i32;
    let x1 = (x + w + pad).ceil().min(ww as f32) as i32;
    let y1 = (y + h + pad).ceil().min(wh as f32) as i32;
    for yy in y0..y1 {
        for xx in x0..x1 {
            let d = sd_round_rect(xx as f32 + 0.5, yy as f32 + 0.5, x, y, w, h, r);
            let cov = (thick * 0.5 + 0.5 - d.abs()).clamp(0.0, 1.0);
            if cov > 0.0 {
                blend_px(buf, ww, wh, xx, yy, col.0 as f32, col.1 as f32, col.2 as f32, cov * alpha_mul);
            }
        }
    }
}

fn ellipse_stroke(buf: &mut [[f32; 4]], ww: i32, wh: i32, x: f32, y: f32, w: f32, h: f32, thick: f32, col: (u8, u8, u8), alpha_mul: f32) {
    let rx = (w * 0.5).max(2.0);
    let ry = (h * 0.5).max(2.0);
    let cx = x + w * 0.5;
    let cy = y + h * 0.5;
    let pad = thick + 2.0;
    let x0 = (x - pad).floor().max(0.0) as i32;
    let y0 = (y - pad).floor().max(0.0) as i32;
    let x1 = (x + w + pad).ceil().min(ww as f32) as i32;
    let y1 = (y + h + pad).ceil().min(wh as f32) as i32;
    for yy in y0..y1 {
        for xx in x0..x1 {
            let nx = (xx as f32 + 0.5 - cx) / rx;
            let ny = (yy as f32 + 0.5 - cy) / ry;
            let d = (nx * nx + ny * ny).sqrt();
            let approx_px = (d - 1.0) * rx.min(ry);
            let cov = (thick * 0.5 + 0.5 - approx_px.abs()).clamp(0.0, 1.0);
            if cov > 0.0 {
                blend_px(buf, ww, wh, xx, yy, col.0 as f32, col.1 as f32, col.2 as f32, cov * alpha_mul);
            }
        }
    }
}

fn draw_segment(buf: &mut [[f32; 4]], ww: i32, wh: i32, sx: f32, sy: f32, tx: f32, ty: f32, half_w: f32, col: (u8, u8, u8), alpha_mul: f32) {
    let pad = half_w + 2.0;
    let x0 = (sx.min(tx) - pad).floor().max(0.0) as i32;
    let y0 = (sy.min(ty) - pad).floor().max(0.0) as i32;
    let x1 = (sx.max(tx) + pad).ceil().min(ww as f32) as i32;
    let y1 = (sy.max(ty) + pad).ceil().min(wh as f32) as i32;
    let vx = tx - sx;
    let vy = ty - sy;
    let l2 = vx * vx + vy * vy;
    for yy in y0..y1 {
        for xx in x0..x1 {
            let qx = xx as f32 + 0.5;
            let qy = yy as f32 + 0.5;
            let t = if l2 > 1e-6 { ((qx - sx) * vx + (qy - sy) * vy) / l2 } else { 0.0 }.clamp(0.0, 1.0);
            let ddx = qx - (sx + t * vx);
            let ddy = qy - (sy + t * vy);
            let dist = (ddx * ddx + ddy * ddy).sqrt();
            let cov = (half_w + 0.5 - dist).clamp(0.0, 1.0);
            if cov > 0.0 {
                blend_px(buf, ww, wh, xx, yy, col.0 as f32, col.1 as f32, col.2 as f32, cov * alpha_mul);
            }
        }
    }
}

fn draw_arrow(buf: &mut [[f32; 4]], ww: i32, wh: i32, sx: f32, sy: f32, tx: f32, ty: f32, col: (u8, u8, u8)) {
    let dx = tx - sx;
    let dy = ty - sy;
    let len = (dx * dx + dy * dy).sqrt();
    if len < 8.0 {
        return;
    }
    let ux = dx / len;
    let uy = dy / len;
    let px = -uy;
    let py = ux;
    let head_len = 24.0_f32.min(len * 0.6);
    let head_half = 13.0_f32;
    let bx = tx - ux * (head_len - 4.0);
    let by = ty - uy * (head_len - 4.0);

    draw_segment(buf, ww, wh, sx, sy, bx, by, 2.8, col, 1.0);

    let v0 = (tx, ty);
    let v1 = (tx - ux * head_len + px * head_half, ty - uy * head_len + py * head_half);
    let v2 = (tx - ux * head_len - px * head_half, ty - uy * head_len - py * head_half);
    let tminx = (v0.0.min(v1.0).min(v2.0) - 2.0).floor().max(0.0) as i32;
    let tmaxx = (v0.0.max(v1.0).max(v2.0) + 2.0).ceil().min(ww as f32) as i32;
    let tminy = (v0.1.min(v1.1).min(v2.1) - 2.0).floor().max(0.0) as i32;
    let tmaxy = (v0.1.max(v1.1).max(v2.1) + 2.0).ceil().min(wh as f32) as i32;
    let cross = |ax: f32, ay: f32, bx2: f32, by2: f32, qx: f32, qy: f32| (bx2 - ax) * (qy - ay) - (by2 - ay) * (qx - ax);
    for yy in tminy..tmaxy {
        for xx in tminx..tmaxx {
            let mut inside_cnt = 0.0_f32;
            for sy2 in [0.25_f32, 0.75] {
                for sx2 in [0.25_f32, 0.75] {
                    let qx = xx as f32 + sx2;
                    let qy = yy as f32 + sy2;
                    let c1 = cross(v0.0, v0.1, v1.0, v1.1, qx, qy);
                    let c2 = cross(v1.0, v1.1, v2.0, v2.1, qx, qy);
                    let c3 = cross(v2.0, v2.1, v0.0, v0.1, qx, qy);
                    if (c1 >= -0.5 && c2 >= -0.5 && c3 >= -0.5) || (c1 <= 0.5 && c2 <= 0.5 && c3 <= 0.5) {
                        inside_cnt += 0.25;
                    }
                }
            }
            if inside_cnt > 0.0 {
                blend_px(buf, ww, wh, xx, yy, col.0 as f32, col.1 as f32, col.2 as f32, inside_cnt);
            }
        }
    }
}

/// Catmull-Rom spline through points -> smooth polyline samples.
/// Closed automatically when first and last point are within 4px.
fn catmull_rom_smooth(pts: &[(f32, f32)], closed: bool) -> Vec<(f32, f32)> {
    if pts.len() < 2 {
        return pts.to_vec();
    }
    let mut out = Vec::new();
    let n = pts.len();
    let get_p = |i: isize| -> (f32, f32) {
        if closed {
            let m = (n - 1).max(1) as isize;
            let mut k = i % m;
            if k < 0 {
                k += m;
            }
            pts[k as usize]
        } else {
            let k = i.clamp(0, n as isize - 1);
            pts[k as usize]
        }
    };
    let segs = if closed { n.saturating_sub(1).max(1) } else { n - 1 };
    for i in 0..segs {
        let p0 = get_p(i as isize - 1);
        let p1 = get_p(i as isize);
        let p2 = get_p(i as isize + 1);
        let p3 = get_p(i as isize + 2);
        let steps = 5;
        for s in 0..steps {
            let t = s as f32 / steps as f32;
            let t2 = t * t;
            let t3 = t2 * t;
            let x = 0.5 * ((2.0 * p1.0) + (-p0.0 + p2.0) * t + (2.0 * p0.0 - 5.0 * p1.0 + 4.0 * p2.0 - p3.0) * t2 + (-p0.0 + 3.0 * p1.0 - 3.0 * p2.0 + p3.0) * t3);
            let y = 0.5 * ((2.0 * p1.1) + (-p0.1 + p2.1) * t + (2.0 * p0.1 - 5.0 * p1.1 + 4.0 * p2.1 - p3.1) * t2 + (-p0.1 + 3.0 * p1.1 - 3.0 * p2.1 + p3.1) * t3);
            out.push((x, y));
        }
    }
    if !closed {
        out.push(*pts.last().unwrap());
    } else {
        out.push(out[0]);
    }
    out
}

fn dist_to_polyline(px: f32, py: f32, pts: &[(f32, f32)], closed: bool) -> f32 {
    let mut dmin = 1e9_f32;
    let n = pts.len();
    if n == 0 {
        return dmin;
    }
    let seg_cnt = if closed { n } else { n.saturating_sub(1) };
    for i in 0..seg_cnt {
        let (ax, ay) = pts[i];
        let (bx, by) = pts[(i + 1) % n];
        let vx = bx - ax;
        let vy = by - ay;
        let l2 = vx * vx + vy * vy;
        let tt = if l2 > 1e-9 { (((px - ax) * vx + (py - ay) * vy) / l2).clamp(0.0, 1.0) } else { 0.0 };
        let dx = px - (ax + tt * vx);
        let dy = py - (ay + tt * vy);
        let d2 = dx * dx + dy * dy;
        if d2 < dmin {
            dmin = d2;
        }
    }
    dmin.sqrt()
}

fn sd_closed_poly(px: f32, py: f32, pts: &[(f32, f32)]) -> f32 {
    let d = dist_to_polyline(px, py, pts, true);
    if point_in_poly_generic(px, py, pts) { -d } else { d }
}

fn point_in_poly_generic(x: f32, y: f32, pts: &[(f32, f32)]) -> bool {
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

fn ellipse_dist(px: f32, py: f32, cx: f32, cy: f32, rx: f32, ry: f32) -> f32 {
    // Inigo Quilez approximate ellipse SDF (smooth & uniform along boundary)
    let x = (px - cx).abs();
    let y = (py - cy).abs();
    let rx = rx.max(0.5);
    let ry = ry.max(0.5);
    let k0 = ((x / rx).powi(2) + (y / ry).powi(2)).sqrt();
    let k1 = ((x / (rx * rx)).powi(2) + (y / (ry * ry)).powi(2)).sqrt();
    if k1 < 1e-6 { -rx.min(ry) } else { k0 * (k0 - 1.0) / k1 }
}

/// Ultra-fast capsule strip rasterizer: visits ONLY pixels within ±half_w of each segment (never whole curve bbox).
/// Complexity O(perimeter * stroke_width) instead of O(bbox_area * num_segments) -> ~100-500x faster on curves.
fn raster_polyline_strips(buf: &mut [[f32; 4]], bw: i32, bh: i32, curve: &[(f32, f32)], hw: f32, col: (u8, u8, u8), alpha: f32) {
    let n = curve.len();
    if n < 2 || alpha <= 0.001 {
        return;
    }
    let pad = hw + 1.5;
    for i in 0..(n - 1) {
        let (ax, ay) = curve[i];
        let (bx, by) = curve[i + 1];
        let vx = bx - ax;
        let vy = by - ay;
        let l2 = vx * vx + vy * vy;
        if l2 < 1e-8 {
            continue;
        }
        let x0 = (ax.min(bx) - pad).floor().max(0.0) as i32;
        let y0 = (ay.min(by) - pad).floor().max(0.0) as i32;
        let x1 = (ax.max(bx) + pad).ceil().min(bw as f32) as i32;
        let y1 = (ay.max(by) + pad).ceil().min(bh as f32) as i32;
        for yy in y0..y1 {
            let py = yy as f32 + 0.5;
            for xx in x0..x1 {
                let px = xx as f32 + 0.5;
                let tt = (((px - ax) * vx + (py - ay) * vy) / l2).clamp(0.0, 1.0);
                let dx = px - (ax + tt * vx);
                let dy = py - (ay + tt * vy);
                let d = (dx * dx + dy * dy).sqrt();
                let cov = (hw + 0.5 - d).clamp(0.0, 1.0);
                if cov > 0.0 {
                    blend_px(buf, bw, bh, xx, yy, col.0 as f32, col.1 as f32, col.2 as f32, cov * alpha);
                }
            }
        }
    }
}

fn draw_poly_curve_sdf(buf: &mut [[f32; 4]], ww: i32, wh: i32, pts_global: &[(f64, f64)], ox: f32, oy: f32, stroke_w: f32, col: (u8, u8, u8), alpha_mul: f32) {
    if pts_global.len() < 2 {
        return;
    }
    let raw: Vec<(f32, f32)> = pts_global.iter().map(|(x, y)| (*x as f32 - ox, *y as f32 - oy)).collect();
    let closed = raw.len() >= 4 && (raw[0].0 - raw[raw.len() - 1].0).hypot(raw[0].1 - raw[raw.len() - 1].1) < 4.0;
    let curve = if raw.len() > 2 { catmull_rom_smooth(&raw, closed) } else { raw.clone() };
    raster_polyline_strips(buf, ww, wh, &curve, stroke_w * 0.5 + 2.2, (255, 255, 255), 0.85 * alpha_mul);
    raster_polyline_strips(buf, ww, wh, &curve, stroke_w * 0.5, col, alpha_mul);
}

// ---------------- Transparent caption text (dark glyphs + soft white glow halo, alpha=0 outside text) ----------------
fn measure_glyph_mask(text_lines: &[String], font_px: i32) -> (Vec<u8>, i32, i32, usize) {
    // Render white text on opaque black bitmap via GDI -> pixel luminance IS exact AA glyph coverage!
    unsafe {
        let line_h = font_px + 8;
        let mut max_w = 120i32;
        let f = CreateFontW(
            -font_px, 0, 0, 0, FW_BOLD.0 as i32, 0, 0, 0, Default::default(), Default::default(),
            Default::default(), Default::default(), 2, w!("Microsoft YaHei UI"),
        );
        let mem0 = CreateCompatibleDC(None);
        let old_f = SelectObject(mem0, f.into());
        for s in text_lines {
            let mut wt: Vec<u16> = s.encode_utf16().collect();
            let mut rc = RECT { left: 0, top: 0, right: 0, bottom: 0 };
            // Use DrawTextW DT_CALCRECT to get exact wrapped/singleline bbox including fallback fonts
            let mut wtmp: Vec<u16> = s.encode_utf16().collect();
            let mut calc = RECT { left: 0, top: 0, right: 2000, bottom: 200 };
            let _ = DrawTextW(mem0, &mut wtmp[..], &mut calc, DRAW_TEXT_FORMAT(0x00000020 | 0x00000400)); // SINGLELINE | CALCRECT
            max_w = max_w.max(calc.right - calc.left);
            let _ = (&mut rc, &mut wt);
        }
        SelectObject(mem0, old_f);
        let _ = DeleteObject(f.into());
        let _ = DeleteDC(mem0);

        let pad = 16i32;
        let w = max_w + pad * 2 + 8;
        let h = line_h * text_lines.len() as i32 + pad * 2;

        // Create 32bpp DIB filled with BLACK, draw white text
        let mem = CreateCompatibleDC(None);
        let mut bmi = BITMAPINFO::default();
        bmi.bmiHeader.biSize = std::mem::size_of::<windows::Win32::Graphics::Gdi::BITMAPINFOHEADER>() as u32;
        bmi.bmiHeader.biWidth = w;
        bmi.bmiHeader.biHeight = -h;
        bmi.bmiHeader.biPlanes = 1;
        bmi.bmiHeader.biBitCount = 32;
        let mut bits_raw: *mut std::ffi::c_void = std::ptr::null_mut();
        let Ok(bmp) = CreateDIBSection(Some(mem), &bmi, DIB_RGB_COLORS, &mut bits_raw, None, 0) else {
            let _ = DeleteDC(mem);
            return (Vec::new(), 0, 0, 0);
        };
        let old_b = SelectObject(mem, bmp.into());
        let black = CreateSolidBrush(COLORREF(0));
        let full = RECT { left: 0, top: 0, right: w, bottom: h };
        FillRect(mem, &full, black);
        let _ = DeleteObject(black.into());

        let f2 = CreateFontW(
            -font_px, 0, 0, 0, FW_BOLD.0 as i32, 0, 0, 0, Default::default(), Default::default(),
            Default::default(), Default::default(), 2, w!("Microsoft YaHei UI"),
        );
        let of2 = SelectObject(mem, f2.into());
        SetBkMode(mem, TRANSPARENT);
        SetTextColor(mem, COLORREF(255 | (255 << 8) | (255 << 16)));
        for (i, line) in text_lines.iter().enumerate() {
            let mut wt: Vec<u16> = line.encode_utf16().collect();
            let mut rc_t = RECT {
                left: pad,
                top: pad + i as i32 * line_h,
                right: pad + max_w + 8,
                bottom: pad + i as i32 * line_h + line_h,
            };
            let _ = DrawTextW(mem, &mut wt[..], &mut rc_t, DRAW_TEXT_FORMAT(0x00000020 | 0x00000004));
        }
        SelectObject(mem, old_f_unused_restore(of2));
        let _ = DeleteObject(f2.into());

        let mut lum = vec![0u8; (w * h) as usize];
        let pbits = bits_raw as *const u32;
        for i in 0..(w * h) as usize {
            let px = *pbits.add(i);
            // BGRA -> brightness (white text on black -> red byte at bits 16..23)
            let r = ((px >> 16) & 0xFF) as u8;
            lum[i] = r;
        }
        SelectObject(mem, old_b);
        let _ = DeleteObject(bmp.into());
        let _ = DeleteDC(mem);
        (lum, w, h, pad as usize)
    }
}

fn old_f_unused_restore(h: windows::Win32::Graphics::Gdi::HGDIOBJ) -> windows::Win32::Graphics::Gdi::HGDIOBJ {
    h
}

const CAP_HP: i32 = 12; // halo margin around tight glyph mask (halo never clips)

fn caption_lines(text: &str) -> Vec<String> {
    let chars: Vec<char> = text.chars().collect();
    let max_per_line = if chars.len() > 32 { 22 } else { 44 };
    let lines: Vec<String> = if chars.len() > max_per_line {
        let cut = chars.len().min(max_per_line + 4);
        vec![chars[..cut].iter().collect(), chars[cut.min(chars.len())..].iter().collect()]
    } else {
        vec![text.to_string()]
    };
    lines.into_iter().filter(|s| !s.is_empty()).collect()
}

fn caption_font_px(text: &str) -> i32 {
    let n = text.chars().count();
    if n > 38 { 22 } else if n > 24 { 25 } else { 28 }
}

/// Exact tight-cropped glyph coverage mask (zero left/top padding inside returned bitmap).
fn tight_caption_mask(text: &str, font_px: i32) -> (Vec<u8>, i32, i32) {
    let lines = caption_lines(text);
    let (lum, lw, lh, _) = measure_glyph_mask(&lines, font_px);
    if lw <= 0 || lh <= 0 {
        return (Vec::new(), 0, 0);
    }
    let mut minx = lw;
    let mut miny = lh;
    let mut maxx = -1i32;
    let mut maxy = -1i32;
    for y in 0..lh {
        for x in 0..lw {
            if lum[(y * lw + x) as usize] > 12 {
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
            tight[(y * cw + x) as usize] = lum[((y + miny) * lw + (x + minx)) as usize];
        }
    }
    (tight, cw, ch)
}

fn tight_caption_size(text: &str, font_px: i32) -> (i32, i32) {
    let (_, w, h) = tight_caption_mask(text, font_px);
    (w, h)
}

/// Draw transparent caption so that the ACTUAL glyph ink top-left lands at (glyph_left, glyph_top).
/// Outside glyph + soft white halo every pixel stays strictly alpha = 0.
fn draw_caption_halo_at(buf: &mut [[f32; 4]], bw: i32, bh: i32, glyph_left: i32, glyph_top: i32, text: &str, font_px: i32, col: (u8, u8, u8)) {
    if text.trim().is_empty() {
        return;
    }
    let (tight, tw, th) = tight_caption_mask(text, font_px);
    if tw <= 0 || th <= 0 {
        return;
    }
    let pw = tw + CAP_HP * 2;
    let ph = th + CAP_HP * 2;
    let mut pad_mask = vec![0.0_f32; (pw * ph) as usize];
    for y in 0..th {
        for x in 0..tw {
            pad_mask[((y + CAP_HP) * pw + (x + CAP_HP)) as usize] = tight[(y * tw + x) as usize] as f32 / 255.0;
        }
    }

    // Two-pass separable box blur (approximates soft Gaussian halo without square corners)
    let mut cur = pad_mask;
    for _pass in 0..2 {
        let mut tmp = vec![0.0_f32; (pw * ph) as usize];
        let rad = 3i32;
        for y in 0..ph {
            for x in 0..pw {
                let mut sum = 0.0_f32;
                let mut cnt = 0.0_f32;
                for dx in -rad..=rad {
                    let xx = x + dx;
                    if xx >= 0 && xx < pw {
                        sum += cur[(y * pw + xx) as usize];
                        cnt += 1.0;
                    }
                }
                tmp[(y * pw + x) as usize] = sum / cnt.max(1.0);
            }
        }
        for y in 0..ph {
            for x in 0..pw {
                let mut sum = 0.0_f32;
                let mut cnt = 0.0_f32;
                for dy in -rad..=rad {
                    let yy = y + dy;
                    if yy >= 0 && yy < ph {
                        sum += tmp[(yy * pw + x) as usize];
                        cnt += 1.0;
                    }
                }
                cur[(y * pw + x) as usize] = sum / cnt.max(1.0);
            }
        }
    }

    let dst_x = glyph_left - CAP_HP;
    let dst_y = glyph_top - CAP_HP;
    for y in 0..ph {
        for x in 0..pw {
            let bx = dst_x + x;
            let by = dst_y + y;
            if bx < 0 || by < 0 || bx >= bw || by >= bh {
                continue;
            }
            let idx = (y * pw + x) as usize;
            let halo_a = (cur[idx] * 2.8).clamp(0.0, 0.96);
            if halo_a > 0.004 {
                blend_px(buf, bw, bh, bx, by, 255.0, 255.0, 255.0, halo_a);
            }
        }
    }
    // Crisp glyph body on top of halo (exact tight placement)
    for y in 0..th {
        for x in 0..tw {
            let bx = glyph_left + x;
            let by = glyph_top + y;
            if bx < 0 || by < 0 || bx >= bw || by >= bh {
                continue;
            }
            let body_a = tight[(y * tw + x) as usize] as f32 / 255.0;
            if body_a > 0.004 {
                blend_px(buf, bw, bh, bx, by, col.0 as f32, col.1 as f32, col.2 as f32, body_a);
            }
        }
    }
}

// ---------------- Windows slots ----------------
struct Slot {
    hwnd: HWND,
    item_id: Option<u64>,
    w: i32,
    h: i32,
    mem: windows::Win32::Graphics::Gdi::HDC,
    bmp: windows::Win32::Graphics::Gdi::HBITMAP,
    old_bmp: HGDIOBJ,
    bits: *mut u32,
}

unsafe fn ensure_dib(slot: &mut Slot, ww: i32, wh: i32) {
    unsafe {
        if slot.w == ww && slot.h == wh && slot.bmp.0 as isize != 0 {
            return;
        }
        if slot.bmp.0 as isize != 0 {
            SelectObject(slot.mem, slot.old_bmp);
            let _ = DeleteObject(slot.bmp.into());
        }
        let mut bmi = BITMAPINFO::default();
        bmi.bmiHeader.biSize = std::mem::size_of::<windows::Win32::Graphics::Gdi::BITMAPINFOHEADER>() as u32;
        bmi.bmiHeader.biWidth = ww;
        bmi.bmiHeader.biHeight = -wh;
        bmi.bmiHeader.biPlanes = 1;
        bmi.bmiHeader.biBitCount = 32;
        let mut bits_raw: *mut std::ffi::c_void = std::ptr::null_mut();
        if let Ok(bmp) = CreateDIBSection(Some(slot.mem), &bmi, DIB_RGB_COLORS, &mut bits_raw, None, 0) {
            slot.bmp = bmp;
            SelectObject(slot.mem, bmp.into());
            slot.bits = bits_raw as *mut u32;
            slot.w = ww;
            slot.h = wh;
        }
    }
}

/// Compute window rect (wx, wy, ww, wh) for an item using ONE global-coordinate layout so draw code
/// and placement share identical offsets (zero label/anchor left-shift bugs).
// Keep the geometry fixed. Only the label may move to stay visible.
fn label_origin(bounds: (f64, f64, f64, f64), tw: i32, th: i32, gap: f64,
                screen: (i32, i32)) -> (f64, f64) {
    let (left, top, right, bottom) = bounds;
    let margin = CAP_HP as f64;
    let x = (left + right - tw as f64) * 0.5;
    let above = top - gap - th as f64;
    let y = if above >= margin { above } else { bottom + gap };
    (x.clamp(margin, ((screen.0 - tw) as f64 - margin).max(margin)),
     y.clamp(margin, ((screen.1 - th) as f64 - margin).max(margin)))
}

struct ShapeLayout {
    rect: (i32, i32, i32, i32),
    label: Option<(f64, f64, i32)>,
}

fn shape_layout(item: &InkItem) -> ShapeLayout {
    let (bounds, pad, font, gap) = if item.shape == "arrow" {
        ((item.x.min(item.x2), item.y.min(item.y2), item.x.max(item.x2), item.y.max(item.y2)), 34.0, 20, 24.0)
    } else {
        ((item.x, item.y, item.x + item.w, item.y + item.h), 16.0, 22, 16.0)
    };
    let (mut x, mut y, mut r, mut b) = (bounds.0 - pad, bounds.1 - pad, bounds.2 + pad, bounds.3 + pad);
    let mut label = None;
    if !item.text.is_empty() {
        let (tw, th) = tight_caption_size(&item.text, font);
        let screen = unsafe { (GetSystemMetrics(SM_CXSCREEN), GetSystemMetrics(SM_CYSCREEN)) };
        let (lx, ly) = label_origin(bounds, tw, th, gap, screen);
        let halo = (CAP_HP + 6) as f64;
        x = x.min(lx - halo);
        y = y.min(ly - halo);
        r = r.max(lx + tw as f64 + halo);
        b = b.max(ly + th as f64 + halo);
        label = Some((lx, ly, font));
    }
    let rect = (x.floor() as i32, y.floor() as i32, (r.ceil() - x.floor()) as i32, (b.ceil() - y.floor()) as i32);
    ShapeLayout { rect, label }
}

fn item_window_rect(item: &InkItem) -> (i32, i32, i32, i32) {
    match item.shape.as_str() {
        "poly" => {
            let mut minx = 1e18_f64;
            let mut miny = 1e18_f64;
            let mut maxx = -1e18_f64;
            let mut maxy = -1e18_f64;
            for (px, py) in &item.pts {
                minx = minx.min(*px);
                miny = miny.min(*py);
                maxx = maxx.max(*px);
                maxy = maxy.max(*py);
            }
            let m = item.stroke_w as f64 + 24.0;
            let wx = (minx - m).floor() as i32;
            let wy = (miny - m).floor() as i32;
            let ww = ((maxx - minx) + m * 2.0).ceil() as i32;
            let wh = ((maxy - miny) + m * 2.0).ceil() as i32;
            (wx, wy, ww.max(20), wh.max(20))
        }
        _ => {
            // text / label: item.x = CENTER-X of glyph ink, item.y = TOP-Y of glyph ink (exact to <=0.5px)
            let font_px = caption_font_px(&item.text);
            let (tw, th) = tight_caption_size(&item.text, font_px);
            let ww = (tw + CAP_HP * 2 + 16).max(60);
            let wh = (th + CAP_HP * 2 + 16).max(40);
            let wx = (item.x - (tw as f64 * 0.5) - CAP_HP as f64 - 8.0).round() as i32;
            let wy = (item.y - (CAP_HP + 8) as f64).round() as i32;
            (wx, wy, ww, wh)
        }
    }
}

unsafe fn render_item(slot: &mut Slot, item: &InkItem) -> (i32, i32) {
    unsafe {
        let layout = if matches!(item.shape.as_str(), "rect" | "ellipse" | "arrow") {
            shape_layout(item)
        } else {
            ShapeLayout { rect: item_window_rect(item), label: None }
        };
        let (mut wx, mut wy, ww_raw, wh_raw) = layout.rect;
        let ww = ww_raw.clamp(24, 4000);
        let wh = wh_raw.clamp(24, 3000);
        ensure_dib(slot, ww, wh);
        if slot.bmp.0 as isize == 0 || slot.bits.is_null() {
            return (wx, wy);
        }

        let mut buf = vec![[0.0_f32; 4]; (ww * wh) as usize];
        match item.shape.as_str() {
            "rect" => {
                let lx = (item.x - wx as f64) as f32;
                let ly = (item.y - wy as f64) as f32;
                round_rect_stroke(&mut buf, ww, wh, lx, ly, item.w as f32, item.h as f32, 14.0, 3.5, item.color, item.opacity);
            }
            "ellipse" => {
                let lx = (item.x - wx as f64) as f32;
                let ly = (item.y - wy as f64) as f32;
                ellipse_stroke(&mut buf, ww, wh, lx, ly, item.w as f32, item.h as f32, 4.0, item.color, item.opacity);
            }
            "arrow" => {
                let sx = (item.x - wx as f64) as f32;
                let sy = (item.y - wy as f64) as f32;
                let tx = (item.x2 - wx as f64) as f32;
                let ty = (item.y2 - wy as f64) as f32;
                draw_arrow(&mut buf, ww, wh, sx, sy, tx, ty, item.color);
            }
            "poly" => {
                draw_poly_curve_sdf(&mut buf, ww, wh, &item.pts, wx as f32, wy as f32, item.stroke_w, item.color, item.opacity);
            }
            _ => {
                // Transparent caption: glyph centered exactly at item.x, top exactly at item.y
                let font_px = caption_font_px(&item.text);
                let (tw, _) = tight_caption_size(&item.text, font_px);
                let glyph_left = ((item.x - tw as f64 * 0.5 - wx as f64).round()) as i32;
                let glyph_top = (item.y.round() as i32) - wy;
                draw_caption_halo_at(&mut buf, ww, wh, glyph_left, glyph_top, &item.text, font_px, item.color);
            }
        }

        if let Some((lx, ly, font)) = layout.label {
            draw_caption_halo_at(&mut buf, ww, wh, (lx - wx as f64).round() as i32,
                (ly - wy as f64).round() as i32, &item.text, font, (20, 24, 32));
        }
        if matches!(item.shape.as_str(), "text" | "label") {
            wx = wx.clamp(2, (GetSystemMetrics(SM_CXSCREEN) - ww - 2).max(2));
            wy = wy.clamp(2, (GetSystemMetrics(SM_CYSCREEN) - wh - 2).max(2));
        }

        for i in 0..buf.len() {
            let af = buf[i][3].clamp(0.0, 1.0);
            let a = (af * 255.0).round() as u32;
            let r = (buf[i][0].clamp(0.0, a as f32)).round() as u32;
            let g = (buf[i][1].clamp(0.0, a as f32)).round() as u32;
            let b = (buf[i][2].clamp(0.0, a as f32)).round() as u32;
            *slot.bits.add(i) = (a << 24) | (r << 16) | (g << 8) | b;
        }

        let dst = POINT { x: wx, y: wy };
        let sz = SIZE { cx: ww, cy: wh };
        let src = POINT { x: 0, y: 0 };
        let blend_f = BLENDFUNCTION { BlendOp: AC_SRC_OVER as u8, BlendFlags: 0, SourceConstantAlpha: 255, AlphaFormat: AC_SRC_ALPHA as u8 };
        let _ = UpdateLayeredWindow(slot.hwnd, None, Some(&dst), Some(&sz), Some(slot.mem), Some(&src), COLORREF(0), Some(&blend_f), ULW_ALPHA);
        (wx, wy)
    }
}

// ================= Atomic multi-op SCENE renderer (vector illustration on ONE canvas) =================
struct SceneWin {
    hwnd: isize,
    ttl_until: Instant,
}

static SCENES: OnceLock<Mutex<std::collections::HashMap<String, SceneWin>>> = OnceLock::new();

fn hex_col_alpha(s: &str, default: (u8, u8, u8)) -> ((u8, u8, u8), f32) {
    if s.starts_with('#') && (s.len() == 7 || s.len() == 9) {
        let r = u8::from_str_radix(&s[1..3], 16).unwrap_or(default.0);
        let g = u8::from_str_radix(&s[3..5], 16).unwrap_or(default.1);
        let b = u8::from_str_radix(&s[5..7], 16).unwrap_or(default.2);
        let a = if s.len() == 9 { u8::from_str_radix(&s[7..9], 16).unwrap_or(255) as f32 / 255.0 } else { 1.0 };
        return ((r, g, b), a);
    }
    (default, 1.0)
}

/// Render a whole vector scene (many fill_poly / stroke_poly / fill_ellipse / stroke_ellipse + caption ops)
/// into ONE single offscreen buffer and push atomically in ONE UpdateLayeredWindow (no shard windows!).

struct SceneJob {
    scene_id: String,
    ops: Vec<serde_json::Value>,
    ttl_ms: u64,
    caption: String,
}

static SCENE_TX: OnceLock<std::sync::mpsc::Sender<SceneJob>> = OnceLock::new();
static SCENE_RX: OnceLock<Mutex<std::sync::mpsc::Receiver<SceneJob>>> = OnceLock::new();
static SCENE_CLEAR_REQ: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);

/// Non-blocking scene submission: enqueues work to the dedicated annotate render thread (never blocks main loop/WS heartbeats).
pub fn draw_scene(scene_id: &str, ops: &[serde_json::Value], ttl_ms: u64, caption_text: &str) {
    if let Some(tx) = SCENE_TX.get() {
        let job = SceneJob {
            scene_id: if scene_id.is_empty() { "default_scene".into() } else { scene_id.to_string() },
            ops: ops.to_vec(),
            ttl_ms,
            caption: caption_text.to_string(),
        };
        let _ = tx.send(job);
        wake_renderer();
        return;
    }
    draw_scene_now(scene_id, ops, ttl_ms, caption_text);
}

fn draw_scene_now(scene_id: &str, ops: &[serde_json::Value], ttl_ms: u64, caption_text: &str) {
    let _ = scene_id;
    unsafe {
        let mut minx = 1e18_f32;
        let mut miny = 1e18_f32;
        let mut maxx = -1e18_f32;
        let mut maxy = -1e18_f32;

        // Pre-parse primitives into local coordinate list with color/width
        enum Prim {
            FillE { cx: f32, cy: f32, rx: f32, ry: f32, c: (u8, u8, u8), a: f32 },
            StrokeE { cx: f32, cy: f32, rx: f32, ry: f32, w: f32, c: (u8, u8, u8), a: f32 },
            FillP { pts: Vec<(f32, f32)>, c: (u8, u8, u8), a: f32, smooth: bool },
            StrokeP { pts: Vec<(f32, f32)>, w: f32, c: (u8, u8, u8), a: f32, closed: bool, smooth: bool },
        }
        let mut prims: Vec<Prim> = Vec::new();

        for op in ops {
            let kind = op["kind"].as_str().unwrap_or("");
            let (col, opa) = hex_col_alpha(op["color"].as_str().unwrap_or("#262B38"), (38, 43, 56));
            let alpha_op = op["alpha"].as_f64().unwrap_or(1.0) as f32;
            let a = (opa * alpha_op).clamp(0.0, 1.0);
            match kind {
                "fill_ellipse" | "stroke_ellipse" => {
                    let cx = op["cx"].as_f64().unwrap_or(0.0) as f32;
                    let cy = op["cy"].as_f64().unwrap_or(0.0) as f32;
                    let rx = op["rx"].as_f64().unwrap_or(10.0) as f32;
                    let ry = op["ry"].as_f64().unwrap_or(10.0) as f32;
                    let w = op["width"].as_f64().unwrap_or(4.0) as f32;
                    minx = minx.min(cx - rx - w); maxx = maxx.max(cx + rx + w);
                    miny = miny.min(cy - ry - w); maxy = maxy.max(cy + ry + w);
                    if kind == "fill_ellipse" {
                        prims.push(Prim::FillE { cx, cy, rx, ry, c: col, a });
                    } else {
                        prims.push(Prim::StrokeE { cx, cy, rx, ry, w, c: col, a });
                    }
                }
                "fill_poly" | "stroke_poly" => {
                    let mut pts: Vec<(f32, f32)> = Vec::new();
                    if let Some(arr) = op["pts"].as_array() {
                        for p in arr {
                            if let Some(a2) = p.as_array() {
                                if a2.len() >= 2 {
                                    let px = a2[0].as_f64().unwrap_or(0.0) as f32;
                                    let py = a2[1].as_f64().unwrap_or(0.0) as f32;
                                    pts.push((px, py));
                                    minx = minx.min(px); maxx = maxx.max(px);
                                    miny = miny.min(py); maxy = maxy.max(py);
                                }
                            }
                        }
                    }
                    if pts.len() < 2 {
                        continue;
                    }
                    if kind == "fill_poly" {
                        if pts.len() < 3 { continue; }
                        prims.push(Prim::FillP { pts, c: col, a, smooth: op["smooth"].as_bool().unwrap_or(false) });
                    } else {
                        let w = op["width"].as_f64().unwrap_or(4.0) as f32;
                        let closed = op["closed"].as_bool().unwrap_or(false);
                        minx -= w; maxx += w; miny -= w; maxy += w;
                        prims.push(Prim::StrokeP { pts, w, c: col, a, closed, smooth: op["smooth"].as_bool().unwrap_or(false) });
                    }
                }
                _ => {}
            }
        }

        let cap_extra = if caption_text.is_empty() { 0.0_f32 } else { 56.0_f32 };
        minx -= 24.0;
        miny -= 24.0;
        maxx += 24.0;
        maxy += 24.0 + cap_extra;
        let wx = minx.floor() as i32;
        let wy = miny.floor() as i32;
        let ww = ((maxx - minx).ceil() as i32).clamp(32, 3600);
        let wh = ((maxy - miny).ceil() as i32).clamp(32, 3000);
        let ox = wx as f32;
        let oy = wy as f32;

        let mut buf = vec![[0.0_f32; 4]; (ww * wh) as usize];

        // First rasterize non-caption vector prims
        for prim in &prims {
            match prim {
                Prim::FillE { cx, cy, rx, ry, c, a } => {
                    let x0 = (cx - rx - ox - 3.0).floor().max(0.0) as i32;
                    let y0 = (cy - ry - oy - 3.0).floor().max(0.0) as i32;
                    let x1 = (cx + rx - ox + 3.0).ceil().min(ww as f32) as i32;
                    let y1 = (cy + ry - oy + 3.0).ceil().min(wh as f32) as i32;
                    for yy in y0..y1 {
                        for xx in x0..x1 {
                            let d = ellipse_dist(xx as f32 + 0.5 + ox, yy as f32 + 0.5 + oy, *cx, *cy, *rx, *ry);
                            let cov = (0.5 - d).clamp(0.0, 1.0);
                            if cov > 0.0 {
                                blend_px(&mut buf, ww, wh, xx, yy, c.0 as f32, c.1 as f32, c.2 as f32, cov * a);
                            }
                        }
                    }
                }
                Prim::StrokeE { cx, cy, rx, ry, w, c, a } => {
                    let hw = w * 0.5;
                    let x0 = (cx - rx - hw - ox - 3.0).floor().max(0.0) as i32;
                    let y0 = (cy - ry - hw - oy - 3.0).floor().max(0.0) as i32;
                    let x1 = (cx + rx + hw - ox + 3.0).ceil().min(ww as f32) as i32;
                    let y1 = (cy + ry + hw - oy + 3.0).ceil().min(wh as f32) as i32;
                    for yy in y0..y1 {
                        for xx in x0..x1 {
                            let d = ellipse_dist(xx as f32 + 0.5 + ox, yy as f32 + 0.5 + oy, *cx, *cy, *rx, *ry);
                            let cov = (hw + 0.5 - d.abs()).clamp(0.0, 1.0);
                            if cov > 0.0 {
                                blend_px(&mut buf, ww, wh, xx, yy, c.0 as f32, c.1 as f32, c.2 as f32, cov * a);
                            }
                        }
                    }
                }
                Prim::FillP { pts, c, a, smooth } => {
                    // Smooth closed outline via Catmull-Rom if curve-like (many points) else crisp poly
                    let curve = if *smooth && pts.len() >= 3 { catmull_rom_smooth(pts, true) } else { pts.clone() };
                    let mut px0 = 1e9_f32; let mut py0 = 1e9_f32; let mut px1 = -1e9_f32; let mut py1 = -1e9_f32;
                    for &(x, y) in &curve {
                        px0 = px0.min(x - ox); px1 = px1.max(x - ox);
                        py0 = py0.min(y - oy); py1 = py1.max(y - oy);
                    }
                    let x0 = (px0 - 2.0).floor().max(0.0) as i32;
                    let y0 = (py0 - 2.0).floor().max(0.0) as i32;
                    let x1 = (px1 + 2.0).ceil().min(ww as f32) as i32;
                    let y1 = (py1 + 2.0).ceil().min(wh as f32) as i32;
                    for yy in y0..y1 {
                        for xx in x0..x1 {
                            let d = sd_closed_poly(xx as f32 + 0.5 + ox, yy as f32 + 0.5 + oy, &curve);
                            let cov = (0.5 - d).clamp(0.0, 1.0);
                            if cov > 0.0 {
                                blend_px(&mut buf, ww, wh, xx, yy, c.0 as f32, c.1 as f32, c.2 as f32, cov * a);
                            }
                        }
                    }
                }
                Prim::StrokeP { pts, w, c, a, closed, smooth } => {
                    let closed_c = *closed && pts.len() >= 4;
                    let curve = if *smooth && pts.len() > 2 { catmull_rom_smooth(pts, closed_c) } else { pts.clone() };
                    let local_curve: Vec<(f32, f32)> = curve.iter().map(|(x, y)| (x - ox, y - oy)).collect();
                    let hw = w * 0.5;
                    raster_polyline_strips(&mut buf, ww, wh, &local_curve, hw + 2.0, (255, 255, 255), 0.80 * a);
                    raster_polyline_strips(&mut buf, ww, wh, &local_curve, hw, *c, *a);
                }
            }
        }

        // Optional transparent caption under illustration
        if !caption_text.is_empty() {
            let cap_y = (wh as f32 - cap_extra + 10.0) as i32;
            let (tw, _) = tight_caption_size(caption_text, 24);
            let lx = ((ww - tw) / 2).max(4);
            draw_caption_halo_at(&mut buf, ww, wh, lx, cap_y, caption_text, 24, (20, 24, 32));
        }

        // Create or reuse window for this scene_id -> draw atomically.
        // Mutex guard strictly scoped to pure map access ONLY (dropped before any Win32 window/DIB call!).
        let entry_key = if scene_id.is_empty() { "default_scene".to_string() } else { scene_id.to_string() };
        let mgr = SCENES.get_or_init(|| Mutex::new(std::collections::HashMap::new()));

        let existing_hr: Option<isize> = {
            let mut g = mgr.lock().unwrap_or_else(|e| e.into_inner());
            if let Some(sw) = g.get_mut(&entry_key) {
                sw.ttl_until = Instant::now() + Duration::from_millis(ttl_ms.max(500));
                Some(sw.hwnd)
            } else {
                None
            }
        };
        let hwnd_raw_val: isize = if let Some(hr) = existing_hr {
            hr
        } else {
            let instance = GetModuleHandleW(None).unwrap_or_default();
            let ex_style = WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_LAYERED | WS_EX_TRANSPARENT;
            let hwnd = CreateWindowExW(
                ex_style, w!("WinliveInkOverlayClass"), w!("FastLane Scene Canvas"),
                WS_POPUP, wx, wy, ww, wh, None, None, Some(instance.into()), None,
            )
            .unwrap_or_default();
            let hr = hwnd.0 as isize;
            if let Ok(mut g) = mgr.lock() {
                g.insert(entry_key.clone(), SceneWin { hwnd: hr, ttl_until: Instant::now() + Duration::from_millis(ttl_ms.max(500)) });
            }
            hr
        };
        if hwnd_raw_val == 0 {
            return;
        }
        let hwnd_val = HWND(hwnd_raw_val as *mut std::ffi::c_void);
        if let Some(sc) = SCENE_DIBS.get() {
            // managed below via SCENE_SLOTS map
            let _ = sc;
        }
        present_scene_hwnd(hwnd_val, &buf, ww, wh, wx, wy);
        let _ = ShowWindow(hwnd_val, SW_SHOWNOACTIVATE);
    }
}

struct SceneDib {
    mem: isize,
    bmp: isize,
    w: i32,
    h: i32,
    bits: usize,
}

static SCENE_DIBS: OnceLock<Mutex<std::collections::HashMap<isize, SceneDib>>> = OnceLock::new();

unsafe fn present_scene_hwnd(hwnd: HWND, buf: &[[f32; 4]], ww: i32, wh: i32, wx: i32, wy: i32) {
    unsafe {
        let m = SCENE_DIBS.get_or_init(|| Mutex::new(std::collections::HashMap::new()));
        let mut g = m.lock().unwrap_or_else(|e| e.into_inner());
        let key = hwnd.0 as isize;
        let need_new = match g.get(&key) {
            Some(d) => d.w != ww || d.h != wh,
            None => true,
        };
        if need_new {
            if let Some(old) = g.remove(&key) {
                let _ = DeleteObject(windows::Win32::Graphics::Gdi::HBITMAP(old.bmp as *mut std::ffi::c_void).into());
                let _ = DeleteDC(windows::Win32::Graphics::Gdi::HDC(old.mem as *mut std::ffi::c_void));
            }
            let mem = CreateCompatibleDC(None);
            let mut bmi = BITMAPINFO::default();
            bmi.bmiHeader.biSize = std::mem::size_of::<windows::Win32::Graphics::Gdi::BITMAPINFOHEADER>() as u32;
            bmi.bmiHeader.biWidth = ww;
            bmi.bmiHeader.biHeight = -wh;
            bmi.bmiHeader.biPlanes = 1;
            bmi.bmiHeader.biBitCount = 32;
            let mut bits_raw: *mut std::ffi::c_void = std::ptr::null_mut();
            if let Ok(bmp) = CreateDIBSection(Some(mem), &bmi, DIB_RGB_COLORS, &mut bits_raw, None, 0) {
                SelectObject(mem, bmp.into());
                g.insert(key, SceneDib { mem: mem.0 as isize, bmp: bmp.0 as isize, w: ww, h: wh, bits: bits_raw as usize });
            }
        }
        if let Some(d) = g.get_mut(&key) {
            if d.bits != 0 {
                for i in 0..buf.len().min((ww * wh) as usize) {
                    let af = buf[i][3].clamp(0.0, 1.0);
                    let a = (af * 255.0).round() as u32;
                    let r = (buf[i][0].clamp(0.0, a as f32)).round() as u32;
                    let gg = (buf[i][1].clamp(0.0, a as f32)).round() as u32;
                    let b = (buf[i][2].clamp(0.0, a as f32)).round() as u32;
                    *(d.bits as *mut u32).add(i) = (a << 24) | (r << 16) | (gg << 8) | b;
                }
                let dst = POINT { x: wx, y: wy };
                let sz = SIZE { cx: ww, cy: wh };
                let src = POINT { x: 0, y: 0 };
                let blend_f = BLENDFUNCTION { BlendOp: AC_SRC_OVER as u8, BlendFlags: 0, SourceConstantAlpha: 255, AlphaFormat: AC_SRC_ALPHA as u8 };
                let hdc_m = windows::Win32::Graphics::Gdi::HDC(d.mem as *mut std::ffi::c_void);
                let _ = UpdateLayeredWindow(hwnd, None, Some(&dst), Some(&sz), Some(hdc_m), Some(&src), COLORREF(0), Some(&blend_f), ULW_ALPHA);
            }
        }
    }
}

/// Thread-safe request to clear all scenes: sets a lock-free flag handled by the scene-owner thread.
/// NEVER touches window handles, mutexes on maps, or cross-thread DestroyWindow from caller threads.
pub fn clear_scenes() {
    SCENE_CLEAR_REQ.store(true, std::sync::atomic::Ordering::SeqCst);
    wake_renderer();
}

/// Drop pending queued scene jobs (best-effort, lock held only for non-Win32 channel drain).
fn drain_scene_queue() {
    if let Some(rxm) = SCENE_RX.get() {
        if let Ok(rx) = rxm.lock() {
            while rx.try_recv().is_ok() {}
        }
    }
}

/// Called ONLY on `winlive-annotate` (owner thread of all scene windows).
/// Destroys every scene window & DIB cleanly outside any map mutex.
unsafe fn destroy_all_scenes_on_owner_thread() {
    drain_scene_queue();
    let keys_hwnds: Vec<(String, isize)> = if let Some(m) = SCENES.get() {
        if let Ok(mut g) = m.lock() {
            let v: Vec<(String, isize)> = g.iter().map(|(k, sw)| (k.clone(), sw.hwnd)).collect();
            g.clear();
            v
        } else {
            Vec::new()
        }
    } else {
        Vec::new()
    };
    let mut dib_items = Vec::new();
    if let Some(dm) = SCENE_DIBS.get() {
        if let Ok(mut dg) = dm.lock() {
            for (_, hr) in &keys_hwnds {
                if let Some(sd) = dg.remove(hr) {
                    dib_items.push((*hr, sd));
                }
            }
        }
    }
    // Outside all locks now (and on owner thread -> DestroyWindow is local & immediate!)
    for (key_hr, sd) in dib_items {
        let _ = key_hr;
        unsafe {
            let _ = DeleteObject(windows::Win32::Graphics::Gdi::HBITMAP(sd.bmp as *mut std::ffi::c_void).into());
            let _ = DeleteDC(windows::Win32::Graphics::Gdi::HDC(sd.mem as *mut std::ffi::c_void));
        }
    }
    for (_, hr) in keys_hwnds {
        unsafe {
            let h = HWND(hr as *mut std::ffi::c_void);
            if IsWindow(Some(h)).as_bool() {
                let _ = ShowWindow(h, SW_HIDE);
                let _ = DestroyWindow(h);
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

pub fn start_annotate_thread(protected_hwnds: Arc<Mutex<HashSet<isize>>>) {
    if INK.get().is_some() {
        return;
    }
    let (wake_tx, wake_rx) = std::sync::mpsc::sync_channel(1);
    let _ = INK_WAKE.set(wake_tx);
    let _ = INK.set(Mutex::new(InkShared {
        next_id: 1, items: Vec::new(), latest: None, watch: false, hover: None,
    }));
    if SCENE_TX.get().is_none() {
        let (stx, srx) = std::sync::mpsc::channel::<SceneJob>();
        let _ = SCENE_TX.set(stx);
        let _ = SCENE_RX.set(Mutex::new(srx));
    }

    let _ = std::thread::Builder::new().name("winlive-annotate".into()).spawn(move || unsafe {
        let instance = GetModuleHandleW(None).unwrap_or_default();
        let wc = WNDCLASSW {
            lpfnWndProc: Some(wndproc),
            hInstance: instance.into(),
            lpszClassName: w!("WinliveInkOverlayClass"),
            hCursor: LoadCursorW(None, IDC_ARROW).unwrap_or_default(),
            hbrBackground: HBRUSH(std::ptr::null_mut()),
            ..Default::default()
        };
        RegisterClassW(&wc);

        let ex_style = WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_LAYERED | WS_EX_TRANSPARENT;
        let mut slots: Vec<Slot> = Vec::new();
        let mut anchors = std::collections::HashMap::<u64, WindowAnchor>::new();
        let mut msg = MSG::default();

        loop {
            while PeekMessageW(&mut msg, None, 0, 0, PM_REMOVE).0 != 0 {
                let _ = TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }

            let mut watching = false;
            let active_items: Vec<InkItem> = if let Some(m) = INK.get() {
                if let Ok(mut g) = m.lock() {
                    g.items.retain(|it| it.born.elapsed().as_millis() < it.ttl_ms as u128);
                    watching = g.watch;
                    if watching { update_hover(&mut g); }
                    let fresh = g.latest.as_ref().is_some_and(|(_, at)| at.elapsed() < Duration::from_secs(3));
                    g.hover.iter().chain(g.items.iter().filter(|i| fresh || i.tracking.is_none()))
                        .take(POOL_SIZE).cloned().collect()
                } else {
                    Vec::new()
                }
            } else {
                Vec::new()
            };
            let active_ids: HashSet<u64> = active_items.iter().map(|it| it.id).collect();
            anchors.retain(|id, _| active_ids.contains(id));

            while slots.len() < POOL_SIZE {
                let hwnd = CreateWindowExW(
                    ex_style, w!("WinliveInkOverlayClass"), w!("FastLane Ink Overlay"),
                    WS_POPUP, 0, 0, 64, 48, None, None, Some(instance.into()), None,
                )
                .unwrap_or_default();
                if hwnd.0 as isize == 0 {
                    break;
                }
                let hwnd_raw = hwnd.0 as isize;
                if let Ok(mut set) = protected_hwnds.lock() {
                    set.insert(hwnd_raw);
                }
                let _ = ShowWindow(hwnd, SW_HIDE);
                let mem = CreateCompatibleDC(None);
                slots.push(Slot { hwnd, item_id: None, w: 0, h: 0, mem, bmp: Default::default(), old_bmp: Default::default(), bits: std::ptr::null_mut() });
            }

            for slot in slots.iter_mut() {
                if let Some(id) = slot.item_id {
                    if !active_ids.contains(&id) {
                        let _ = ShowWindow(slot.hwnd, SW_HIDE);
                        slot.item_id = None;
                    }
                }
            }

            for item in &active_items {
                if let Some(slot) = slots.iter().find(|s| s.item_id == Some(item.id)) {
                    if let Some(anchor) = anchors.get_mut(&item.id) {
                        let visible = anchor.reposition(slot.hwnd);
                        if visible != windows::Win32::UI::WindowsAndMessaging::IsWindowVisible(slot.hwnd).as_bool() {
                            let _ = ShowWindow(slot.hwnd, if visible { SW_SHOWNOACTIVATE } else { SW_HIDE });
                        }
                    }
                    continue;
                }
                if let Some(slot) = slots.iter_mut().find(|s| s.item_id.is_none()) {
                    let pos = render_item(slot, item);
                    if let Some(anchor) = WindowAnchor::for_mark(item, pos) {
                        anchors.insert(item.id, anchor);
                    }
                    let _ = ShowWindow(slot.hwnd, SW_SHOWNOACTIVATE);
                    slot.item_id = Some(item.id);
                }
            }

            // Clear request handled ONLY on owner thread, outside any map/DIB locks
            if SCENE_CLEAR_REQ.swap(false, std::sync::atomic::Ordering::SeqCst) {
                destroy_all_scenes_on_owner_thread();
            }

            // Drain queued scene jobs (lock scoped to channel receive only), coalesce same scene_id to latest frame
            let mut batch: Vec<SceneJob> = Vec::new();
            if let Some(rxm) = SCENE_RX.get() {
                if let Ok(rx) = rxm.lock() {
                    while let Ok(j) = rx.try_recv() {
                        if let Some(pos) = batch.iter().position(|b| b.scene_id == j.scene_id) {
                            batch[pos] = j;
                        } else {
                            batch.push(j);
                        }
                    }
                }
            }
            for jb in batch {
                draw_scene_now(&jb.scene_id, &jb.ops, jb.ttl_ms, &jb.caption);
            }

            // Housekeep expired scenes on OWNER thread: collect expired under short map lock, drop lock, then hide/destroy safely
            let mut expired: Vec<(String, isize)> = Vec::new();
            if let Some(sm) = SCENES.get() {
                if let Ok(mut sg) = sm.lock() {
                    let now_i = Instant::now();
                    for (k, sw) in sg.iter() {
                        if now_i >= sw.ttl_until {
                            expired.push((k.clone(), sw.hwnd));
                        }
                    }
                    for (k, _) in &expired {
                        sg.remove(k);
                    }
                }
            }
            let mut expired_dibs = Vec::new();
            if let Some(dm) = SCENE_DIBS.get() {
                if let Ok(mut dg) = dm.lock() {
                    for (_, hr) in &expired {
                        if let Some(sd) = dg.remove(hr) {
                            expired_dibs.push(sd);
                        }
                    }
                }
            }
            for sd in expired_dibs {
                let _ = DeleteObject(windows::Win32::Graphics::Gdi::HBITMAP(sd.bmp as *mut std::ffi::c_void).into());
                let _ = DeleteDC(windows::Win32::Graphics::Gdi::HDC(sd.mem as *mut std::ffi::c_void));
            }
            for (_, hr) in expired {
                let h = HWND(hr as *mut std::ffi::c_void);
                if IsWindow(Some(h)).as_bool() {
                    let _ = ShowWindow(h, SW_HIDE);
                    let _ = DestroyWindow(h);
                }
            }

            let active = watching || !anchors.is_empty();
            let _ = wake_rx.recv_timeout(Duration::from_millis(if active { 16 } else { 40 }));
        }

        for slot in slots.into_iter() {
            if slot.bmp.0 as isize != 0 {
                SelectObject(slot.mem, slot.old_bmp);
                let _ = DeleteObject(slot.bmp.into());
            }
            let _ = DeleteDC(slot.mem);
            if IsWindow(Some(slot.hwnd)).as_bool() {
                let _ = DestroyWindow(slot.hwnd);
            }
            if let Ok(mut set) = protected_hwnds.lock() {
                set.remove(&(slot.hwnd.0 as isize));
            }
        }
    });
}

#[cfg(test)]
mod strip_tests {
    use super::*;

    #[test]
    fn label_flips_and_stays_on_screen_at_corners() {
        let screen = (1280, 720);
        let margin = CAP_HP as f64;
        assert_eq!(label_origin((0., 0., 30., 20.), 90, 20, 16., screen), (margin, 36.));
        assert_eq!(label_origin((1250., 690., 1280., 720.), 90, 20, 16., screen),
                   (1190. - margin, 654.));
        assert_eq!(label_origin((500., 200., 600., 240.), 90, 20, 16., screen), (505., 164.));
    }

    #[test]
    fn smooth_circle_raster_hits_all_control_points() {
        let mut pts = Vec::new();
        for i in 0..8 {
            let a = 2.0 * std::f32::consts::PI * (i as f32) / 8.0;
            pts.push((100.0 + 50.0 * a.cos(), 100.0 + 50.0 * a.sin()));
        }
        let curve = catmull_rom_smooth(&pts, true);
        assert!(curve.len() >= 35, "curve samples expected, got {}", curve.len());
        let mut buf = vec![[0.0_f32; 4]; 220 * 220];
        raster_polyline_strips(&mut buf, 220, 220, &curve, 3.0, (30, 36, 48), 1.0);
        for (k, &(cx, cy)) in pts.iter().enumerate() {
            let mut dark_near = 0;
            for yy in (cy as i32 - 10).max(0)..(cy as i32 + 10).min(220) {
                for xx in (cx as i32 - 10).max(0)..(cx as i32 + 10).min(220) {
                    if buf[(yy * 220 + xx) as usize][3] > 0.8 {
                        dark_near += 1;
                    }
                }
            }
            assert!(dark_near > 20, "control point {} at ({},{}) missing ink: dark_near={}", k, cx, cy, dark_near);
        }
    }
}
