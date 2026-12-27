# -*- coding: utf-8 -*-
"""Real-mouse smooth line-art drawing inside Windows Paint (mspaint.exe).

Uses the EXACT SAME canonical geometry (`cat_geom.cat_polylines_in_box`) as the on-screen SDF overlay,
so both paths draw the identical cat with zero internal offset. Draws with real mouse `pdrag` multi-point
burst drags (one lease + one command per stroke so left button stays down from start to end).

Coordinate pipeline (zero manual scale errors):
- Physical canvas coordinates detected from a fresh DPI-aware full-screen screenshot.
- Desired physical target point `gx` -> frame pixel `ix = gx/sx - 0.5` (exact inverse of client
  `Mapping::to_global(ix) = region[0] + (ix + 0.5)*sx`) -> Rust maps back via `m.to_global` to <=0.6px accuracy.
"""
from __future__ import annotations

import asyncio
import ctypes
import math
import subprocess
import time
import uuid
from ctypes import wintypes as W
from typing import Any

from .cat_geom import cat_polylines_in_box

u32 = ctypes.windll.user32
k32 = ctypes.windll.kernel32


def _setup_win32():
    try:
        u32.SetProcessDPIAware()
    except Exception:
        pass
    u32.GetWindowRect.argtypes = [W.HWND, ctypes.c_void_p]
    u32.ShowWindow.argtypes = [W.HWND, ctypes.c_int]
    u32.MoveWindow.argtypes = [W.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, W.BOOL]
    u32.SetForegroundWindow.argtypes = [W.HWND]
    u32.IsZoomed.argtypes = [W.HWND]
    u32.GetWindowTextW.argtypes = [W.HWND, ctypes.c_wchar_p, ctypes.c_int]
    u32.GetWindowThreadProcessId.argtypes = [W.HWND, ctypes.c_void_p]


def foreground_process_name() -> str:
    try:
        _setup_win32()
        h = int(u32.GetForegroundWindow() or 0)
        if not h:
            return ""
        pid = W.DWORD(0)
        u32.GetWindowThreadProcessId(h, ctypes.byref(pid))
        if not pid.value:
            return ""
        hproc = k32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not hproc:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(260)
            sz = W.DWORD(260)
            if k32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(sz)):
                return buf.value.replace("\\", "/").split("/")[-1].lower()
        finally:
            k32.CloseHandle(hproc)
    except Exception:
        pass
    return ""


def is_mspaint_foreground() -> bool:
    return foreground_process_name() == "mspaint.exe"


def force_foreground(h: int) -> None:
    _setup_win32()
    cur_fg = int(u32.GetForegroundWindow() or 0)
    cur_tid = u32.GetWindowThreadProcessId(cur_fg, None) if cur_fg else 0
    target_tid = u32.GetWindowThreadProcessId(h, None)
    my_tid = k32.GetCurrentThreadId()
    u32.AttachThreadInput.argtypes = [W.DWORD, W.DWORD, W.BOOL]
    if cur_tid and cur_tid != my_tid:
        u32.AttachThreadInput(my_tid, cur_tid, True)
    if target_tid and target_tid != my_tid:
        u32.AttachThreadInput(my_tid, target_tid, True)
    if u32.IsZoomed(h):
        u32.ShowWindow(h, 9)  # SW_RESTORE -> deterministic non-maximized client area
    u32.BringWindowToTop(h)
    u32.SetForegroundWindow(h)
    if cur_tid and cur_tid != my_tid:
        u32.AttachThreadInput(my_tid, cur_tid, False)
    if target_tid and target_tid != my_tid:
        u32.AttachThreadInput(my_tid, target_tid, False)


def find_mspaint_window() -> tuple[int, tuple[int, int, int, int]] | None:
    _setup_win32()
    res: list[tuple[int, tuple[int, int, int, int]]] = []
    WNDENUM = ctypes.WINFUNCTYPE(ctypes.c_bool, W.HWND, W.LPARAM)

    def cb(h, l):
        if not u32.IsWindowVisible(h) or u32.GetWindow(h, 4):  # GW_OWNER == 4
            return True
        tb = ctypes.create_unicode_buffer(256)
        u32.GetWindowTextW(h, tb, 256)
        if "画图" not in tb.value and "Paint" not in tb.value:
            return True
        # Check owner process image is mspaint.exe
        pid = W.DWORD(0)
        u32.GetWindowThreadProcessId(h, ctypes.byref(pid))
        pname = ""
        if pid.value:
            hproc = k32.OpenProcess(0x1000, False, pid.value)
            if hproc:
                try:
                    buf = ctypes.create_unicode_buffer(260)
                    sz = W.DWORD(260)
                    if k32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(sz)):
                        pname = buf.value.lower()
                finally:
                    k32.CloseHandle(hproc)
        if pname and not pname.endswith("mspaint.exe"):
            return True
        r = (ctypes.c_long * 4)()
        u32.GetWindowRect(h, r)
        rect = (int(r[0]), int(r[1]), int(r[2]), int(r[3]))
        if rect[2] - rect[0] > 500 and rect[3] - rect[1] > 400:
            res.append((int(h), rect))
        return True

    u32.EnumWindows(WNDENUM(cb), 0)
    if not res:
        return None
    return max(res, key=lambda x: (x[1][2] - x[1][0]) * (x[1][3] - x[1][1]))


async def ensure_mspaint_foreground(move_rect: tuple[int, int, int, int] | None = None) -> tuple[int, tuple[int, int, int, int]]:
    _setup_win32()
    hit = find_mspaint_window()
    if hit is None:
        subprocess.Popen(["mspaint.exe"])
        for _ in range(30):
            await asyncio.sleep(0.4)
            hit = find_mspaint_window()
            if hit is not None:
                break
    if hit is None:
        raise RuntimeError("mspaint window not found")
    h, rect = hit
    wx0, wy0, wx1, wy1 = rect
    # Ensure non-maximized & large enough for clean drawing (never kill user's window)
    if u32.IsZoomed(h):
        u32.ShowWindow(h, 9)
        await asyncio.sleep(0.25)
    u32.GetWindowRect(h, (rbuf := (ctypes.c_long * 4)()))
    wx0, wy0, wx1, wy1 = int(rbuf[0]), int(rbuf[1]), int(rbuf[2]), int(rbuf[3])
    sw, sh = u32.GetSystemMetrics(0), u32.GetSystemMetrics(1)
    if move_rect is not None:
        nx0, ny0, nx1, ny1 = move_rect
        u32.MoveWindow(h, nx0, ny0, nx1 - nx0, ny1 - ny0, True)
    elif (wx1 - wx0) < 1000 or (wy1 - wy0) < 650 or wx0 < 0 or wy0 < 0 or wx1 > sw or wy1 > sh:
        nx0, ny0 = max(20, min(90, sw - 1200)), 50
        nx1 = min(sw - 60, nx0 + 1960)
        ny1 = min(sh - 100, ny0 + 1260)
        u32.MoveWindow(h, nx0, ny0, nx1 - nx0, ny1 - ny0, True)
    force_foreground(h)
    await asyncio.sleep(0.35)
    force_foreground(h)
    u32.GetWindowRect(h, rbuf)
    return h, (int(rbuf[0]), int(rbuf[1]), int(rbuf[2]), int(rbuf[3]))


async def send_fg_cmd(fs: Any, line: str, frame_seq: int, task_id: int, timeout_s: float = 7.0) -> tuple[dict, float]:
    rid = "lr_" + uuid.uuid4().hex[:10]
    lr = await fs.request_pend("lease:" + rid, "fl.lease.request", 2.0, {
        "req_id": rid, "view_key": 0, "timeout_ms": 1700, "task_id": task_id, "epoch": 1, "revision": 1,
    })
    lease_id = (lr or {}).get("lease_id") or ""
    cid = "c_" + uuid.uuid4().hex[:20]
    w = {
        "cmd_id": cid, "op_id": "op_" + uuid.uuid4().hex[:24], "task_id": task_id, "epoch": 1, "revision": 1,
        "lease_id": lease_id, "confirm_id": "", "channel": "foreground", "line": line, "mode": "drive",
        "view_key": 0, "frame_seq": frame_seq, "captured_after_t": 0.0,
        "pid": None, "pid_start": None, "ax_only": False, "confirmed": False,
        "payload_sha256": "", "timeout_ms": 1500, "settle_hint": "none",
    }
    t0 = time.monotonic()
    rep = await fs.request_pend(cid, "computer.commands", timeout_s, {"cmds": [w]})
    return (rep or {"outcome": "timeout"}), (time.monotonic() - t0) * 1000.0


def detect_white_canvas(img, win_rect: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    """Locate white mspaint canvas via center cross-expansion (rejects rulers, ribbon, scrollbars & stray floating menus)."""
    gray = img.convert("L")
    wx0, wy0, wx1, wy1 = win_rect
    ww, wh = wx1 - wx0, wy1 - wy0

    def is_w(x: int, y: int) -> bool:
        return 0 <= x < img.width and 0 <= y < img.height and gray.getpixel((int(x), int(y))) > 244

    # Probe several center rows/cols to find dominant pure-white rectangle robust to a floating mini toolbar
    mx = int((wx0 + wx1) * 0.5)
    my = int(wy0 + wh * 0.55)
    if not is_w(mx, my):
        # search for a white point near window center
        found = False
        for dy in range(-120, 121, 20):
            for dx in range(-240, 241, 30):
                if is_w(mx + dx, my + dy):
                    mx, my = mx + dx, my + dy
                    found = True
                    break
            if found:
                break

    # Expand up & down from (mx, my) with pure-white check (require >=3 sample cols across width white to ignore thin cursor/icon)
    x_probes = [mx - 120, mx - 40, mx, mx + 40, mx + 120]
    y_probes = [my - 80, my - 20, my, my + 20, my + 80]
    y_top = my
    while y_top - 6 > wy0 + 40 and sum(1 for x in x_probes if is_w(x, y_top - 6)) >= 4:
        y_top -= 6
    y_bot = my
    while y_bot + 6 < wy1 - 20 and sum(1 for x in x_probes if is_w(x, y_bot + 6)) >= 4:
        y_bot += 6
    x_left = mx
    while x_left - 6 > wx0 + 10 and sum(1 for y in y_probes if y_top < y < y_bot and is_w(x_left - 6, y)) >= 3:
        x_left -= 6
    x_right = mx
    while x_right + 6 < wx1 - 20 and sum(1 for y in y_probes if y_top < y < y_bot and is_w(x_right + 6, y)) >= 3:
        x_right += 6

    # Inner pad away from scrollbar edge & ruler ticks
    cx_l, cy_t = x_left + 10, y_top + 8
    cx_r, cy_b = x_right - 10, y_bot - 10
    if (cx_r - cx_l) < 250 or (cy_b - cy_t) < 220:
        cx_l, cy_t = int(wx0 + ww * 0.12), int(wy0 + wh * 0.24)
        cx_r, cy_b = int(wx1 - ww * 0.09), int(wy1 - wh * 0.10)
    return (int(cx_l), int(cy_t), int(cx_r), int(cy_b))


def _resample_polyline(pts: list[tuple[float, float]], max_pts: int) -> list[tuple[float, float]]:
    if len(pts) <= max_pts:
        return list(pts)
    # Arc-length uniform resampling (keeps exact endpoints)
    seg_lens = [math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]) for i in range(len(pts) - 1)]
    total = sum(seg_lens)
    if total <= 1e-6:
        return [pts[0], pts[-1]]
    targets = [total * i / (max_pts - 1) for i in range(max_pts)]
    out = [pts[0]]
    acc = 0.0
    idx = 0
    for tg in targets[1:-1]:
        while idx < len(seg_lens) - 1 and acc + seg_lens[idx] < tg:
            acc += seg_lens[idx]
            idx += 1
        sl = seg_lens[idx] or 1e-9
        u = max(0.0, min(1.0, (tg - acc) / sl))
        out.append((pts[idx][0] + (pts[idx + 1][0] - pts[idx][0]) * u, pts[idx][1] + (pts[idx + 1][1] - pts[idx][1]) * u))
    out.append(pts[-1])
    return out


async def prepare_mspaint_canvas(
    session_fs: Any,
    *,
    move_rect: tuple[int, int, int, int] | None = None,
    select_tools: bool = True,
    task_id: int = 991000,
) -> dict[str, Any]:
    """Bring mspaint to front, pick brush + black ink, detect white canvas safe area. Safe to run concurrently with LLM."""
    h_mp, _ = await ensure_mspaint_foreground(move_rect=move_rect)
    vs = session_fs.views[0]
    frame = vs.ring.newest()
    table0 = vs.element_store.latest
    fw = int(frame.width) if frame is not None else (int(table0.width) if table0 is not None else 1920)
    fh = int(frame.height) if frame is not None else (int(table0.height) if table0 is not None else 1280)
    fsq = int(frame.seq) if frame is not None else 1

    if select_tools:
        # 1) Close any open ribbon flyout & cancel any lingering selection marquee (Esc only, never Ctrl+A!)
        await send_fg_cmd(session_fs, "press Escape", fsq, task_id)
        await asyncio.sleep(0.08)
        await send_fg_cmd(session_fs, "press Escape", fsq, task_id)
        # 2) Refresh UIA table from winlive after foreground settled
        await asyncio.sleep(0.2)
        table_now = vs.element_store.latest
        tool_center_frame: tuple[float, float] | None = None
        if table_now is not None:
            # Prefer Pencil (`id` contains PencilTool or title == 铅笔, role button); fallback BrushesSplitButton / 画笔
            cands_p: list[tuple[float, float]] = []
            cands_b: list[tuple[float, float]] = []
            for n, el in table_now.elements.items():
                title = str(el.get("title") or "").strip()
                aid = str(el.get("id") or "")
                role = str(el.get("role") or "")
                cx_f = float(el.get("x", 0)) + float(el.get("w", 0)) * 0.5
                cy_f = float(el.get("y", 0)) + float(el.get("h", 0)) * 0.5
                w_f, h_f = float(el.get("w", 0)), float(el.get("h", 0))
                if w_f <= 0 or h_f <= 0 or w_f > 120 or h_f > 120:
                    continue
                if ("PencilTool" in aid or title == "铅笔") and role in ("button", "radio"):
                    cands_p.append((cx_f, cy_f))
                elif title == "画笔" and ("Brushes" in aid or role in ("radio", "button", "splitbutton")):
                    cands_b.append((cx_f, cy_f))
            if cands_p:
                tool_center_frame = cands_p[0]
            elif cands_b:
                tool_center_frame = cands_b[0]
        if tool_center_frame is not None:
            # Coordinate click in frame pixels (goes through client Mapping -> exact icon center physical pixel!)
            line_c = f"click {round(tool_center_frame[0])} {round(tool_center_frame[1])}"
            rep_c, _ = await send_fg_cmd(session_fs, line_c, fsq, task_id)
            print(f"[mspaint_draw] tool click line={line_c} outcome={rep_c.get('outcome')} err={rep_c.get('error')}", flush=True)
            await asyncio.sleep(0.2)

    force_foreground(h_mp)
    await asyncio.sleep(0.2)
    force_foreground(h_mp)

    from PIL import ImageGrab

    before_full = ImageGrab.grab()
    rbuf = (ctypes.c_long * 4)()
    u32.GetWindowRect(h_mp, rbuf)
    win_rect = (int(rbuf[0]), int(rbuf[1]), int(rbuf[2]), int(rbuf[3]))
    cx_left, cy_top, cx_right, cy_bot = detect_white_canvas(before_full, win_rect)

    mx = (cx_right - cx_left) * 0.10
    my = (cy_bot - cy_top) * 0.10
    safe_box = (cx_left + mx, cy_top + my, cx_right - mx, cy_bot - my)

    return {
        "hwnd": h_mp,
        "win_rect": win_rect,
        "canvas_phys": (cx_left, cy_top, cx_right, cy_bot),
        "safe_box": safe_box,
        "before_image": before_full,
        "frame_wh": (fw, fh),
    }


async def draw_one_norm_stroke(
    session_fs: Any,
    prep: dict[str, Any],
    pts_norm: list[tuple[float, float]],
    *,
    closed: bool = False,
    max_pts: int = 22,
    task_id: int = 991000,
) -> tuple[str, float]:
    """Draw ONE normalized (0..1000) polyline into prep's mspaint safe canvas via real mouse `pdrag`.
    Uses exact inverse of client Mapping::to_global so global pen positions match intended canvas pixels.
    """
    sw_phys = int(u32.GetSystemMetrics(0))
    sh_phys = int(u32.GetSystemMetrics(1))
    fw, fh = prep["frame_wh"]
    sx_scale = fw / max(1, sw_phys)
    sy_scale = fh / max(1, sh_phys)

    bx0, by0, bx1, by1 = prep["safe_box"]
    side = min(bx1 - bx0, by1 - by0)
    ox = bx0 + ((bx1 - bx0) - side) * 0.5
    oy = by0 + ((by1 - by0) - side) * 0.5

    phys_pts = [(ox + (px / 1000.0) * side, oy + (py / 1000.0) * side) for (px, py) in pts_norm]
    if len(phys_pts) < 2:
        return ("not_dispatched", 0.0)
    if closed and phys_pts[-1] != phys_pts[0]:
        phys_pts = phys_pts + [phys_pts[0]]
    rs = _resample_polyline(phys_pts, max_pts)
    fpts = [(round(gx * sx_scale - 0.5), round(gy * sy_scale - 0.5)) for gx, gy in rs]
    fpts = [(max(0, min(fw - 1, int(x))), max(0, min(fh - 1, int(y)))) for x, y in fpts]

    vs = session_fs.views[0]
    frame = vs.ring.newest()
    fsq = int(frame.seq) if frame is not None else 1
    line = "pdrag " + " ".join(f"{x} {y}" for x, y in fpts)
    rep, dt_ms = await send_fg_cmd(session_fs, line, fsq, task_id, timeout_s=7.0)
    oc = str(rep.get("outcome"))
    if oc != "executed":
        print(f"[mspaint_draw] pdrag outcome={oc} err={rep.get('error')} dt_ms={dt_ms:.0f} line_head={line[:60]}", flush=True)
    return (oc, dt_ms)


async def draw_cat_in_mspaint(
    session_fs: Any,
    *,
    max_strokes_pts: int = 22,
    inter_stroke_sleep_s: float = 0.11,
    settle_render_s: float = 2.0,
    move_rect: tuple[int, int, int, int] | None = None,
    task_id: int = 991000,
    log=print,
) -> dict[str, Any]:
    """Draw the canonical line-art cat in mspaint with REAL mouse strokes (`pdrag`)."""
    t_all0 = time.monotonic()
    h_mp, r_mp = await ensure_mspaint_foreground(move_rect=move_rect)
    vs = session_fs.views[0]
    frame = vs.ring.newest()
    fw = int(frame.width) if frame is not None else int(vs.element_store.latest.width)
    fh = int(frame.height) if frame is not None else int(vs.element_store.latest.height)
    fsq = int(frame.seq) if frame is not None else 1
    sw_phys = int(u32.GetSystemMetrics(0))
    sh_phys = int(u32.GetSystemMetrics(1))

    # 1) Close any open ribbon flyout (e.g. Shapes menu) & select Brush/Pencil + black color via UIA #N press
    await send_fg_cmd(session_fs, "press Escape", fsq, task_id)
    table = vs.element_store.latest
    tool_n = None
    black_n = None
    if table is not None:
        for n, el in table.elements.items():
            title = str(el.get("title") or "").strip()
            role = str(el.get("role") or "")
            if role in ("text", "row", "menuitem"):
                pass
            if tool_n is None and title in ("铅笔", "画笔", "Pencil", "Brush"):
                tool_n = int(n)
            if black_n is None and title in ("黑色", "Black") and "button" in role or (black_n is None and title == "黑色"):
                black_n = int(n)
    if tool_n is not None:
        await send_fg_cmd(session_fs, f"press #{tool_n}", fsq, task_id)
        await asyncio.sleep(0.15)
    if black_n is not None:
        await send_fg_cmd(session_fs, f"press #{black_n}", fsq, task_id)
        await asyncio.sleep(0.15)

    force_foreground(h_mp)
    await asyncio.sleep(0.25)
    force_foreground(h_mp)

    from PIL import ImageGrab

    before_full = ImageGrab.grab()
    # Refresh window rect after any tool switches
    rbuf = (ctypes.c_long * 4)()
    u32.GetWindowRect(h_mp, rbuf)
    win_rect = (int(rbuf[0]), int(rbuf[1]), int(rbuf[2]), int(rbuf[3]))
    cx_left, cy_top, cx_right, cy_bot = detect_white_canvas(before_full, win_rect)

    # Inner safety box (10% margin) so ears/whiskers/tail never hit rulers or scrollbars
    mx = (cx_right - cx_left) * 0.10
    my = (cy_top and cy_bot - cy_top) * 0.10
    safe_box = (cx_left + mx, cy_top + my, cx_right - mx, cy_bot - my)
    sb_w = max(240.0, safe_box[2] - safe_box[0])
    sb_h = max(240.0, safe_box[3] - safe_box[1])
    # Keep cat comfortably proportioned (not tiny when canvas is very wide): cap width box to height*1.1
    sb_w_eff = min(sb_w, sb_h * 1.15)
    ccx = (safe_box[0] + safe_box[2]) * 0.5
    ccy = (safe_box[1] + safe_box[3]) * 0.5

    polys = cat_polylines_in_box(ccx, ccy, sb_w_eff, sb_h)
    frame_strokes: list[list[tuple[float, float]]] = []
    sx_scale = fw / max(1, sw_phys)
    sy_scale = fh / max(1, sh_phys)
    for pts, closed in polys:
        full_pts = list(pts) + ([pts[0]] if closed else [])
        rs = _resample_polyline(full_pts, max_strokes_pts)
        # Exact inverse of Mapping::to_global(ix) = region[0] + (ix+0.5)*sx with region[0]=0:
        # ix = gx/sx - 0.5 -> round to int frame px
        fpts = [(round(gx * sx_scale - 0.5), round(gy * sy_scale - 0.5)) for gx, gy in rs]
        # clamp inside frame bounds
        fpts = [(max(0, min(fw - 1, int(x))), max(0, min(fh - 1, int(y)))) for x, y in fpts]
        frame_strokes.append(fpts)

    outcomes: list[str] = []
    per_stroke_ms: list[float] = []
    for si, st in enumerate(frame_strokes):
        flat = " ".join(f"{x} {y}" for x, y in st)
        line = f"pdrag {flat}"
        rep, dt_ms = await send_fg_cmd(session_fs, line, fsq, task_id, timeout_s=7.0)
        outcomes.append(str(rep.get("outcome")))
        per_stroke_ms.append(round(dt_ms, 1))
        if rep.get("outcome") != "executed" and log:
            log(f"[mspaint_draw] stroke {si} outcome={rep.get('outcome')} err={rep.get('error')}")
        await asyncio.sleep(inter_stroke_sleep_s)

    exec_cnt = sum(1 for o in outcomes if o == "executed")
    if log:
        log(f"[mspaint_draw] {exec_cnt}/{len(frame_strokes)} strokes executed in {(time.monotonic() - t_all0)*1000:.0f}ms")

    return {
        "hwnd": h_mp,
        "win_rect": win_rect,
        "canvas_phys": (cx_left, cy_top, cx_right, cy_bot),
        "safe_box": tuple(round(v, 1) for v in safe_box),
        "strokes_total": len(frame_strokes),
        "strokes_executed": exec_cnt,
        "outcomes": outcomes,
        "per_stroke_ms": per_stroke_ms,
        "draw_wall_ms": round((time.monotonic() - t_all0) * 1000.0, 1),
        "before_image": before_full,
        "frame_wh": (fw, fh),
    }
