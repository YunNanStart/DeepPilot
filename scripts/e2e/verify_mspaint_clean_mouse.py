# -*- coding: utf-8 -*-
"""Focused 25s verification of real-mouse line drawing in a fresh Paint window (zero auto-restore contamination).
Draws: (1) general model sketch of a cat/dog via `draw_model_sketch(..., into_mspaint=True)` on Window A,
       (2) ground-truth fixture cat on brand-new Window B (measures exact landing accuracy).
"""
from __future__ import annotations

import asyncio
import ctypes
import json
import math
import subprocess
import sys
import time
from ctypes import wintypes as W
from pathlib import Path

ctypes.windll.user32.SetProcessDPIAware()
ctypes.windll.winmm.timeBeginPeriod(1)
u32 = ctypes.windll.user32

ROOT = Path(r"D:\Users\liufu\Desktop\xm\skydive-fusion")
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts" / "e2e"))

from e2e_common import ProcessLog, WINLIVE_EXE  # noqa: E402
from freefall.fastlane.config import FastLaneConfig  # noqa: E402
from freefall.fastlane.server import run_server  # noqa: E402
from freefall.fastlane.ink_commands import draw_model_sketch  # noqa: E402
from freefall.fastlane.mspaint_draw import draw_one_norm_stroke, find_mspaint_window, force_foreground, prepare_mspaint_canvas  # noqa: E402
from freefall.fastlane import cat_geom as cg  # noqa: E402
from PIL import ImageGrab  # noqa: E402


async def close_paint_gracefully():
    # WM_CLOSE via taskkill without /F first; dismiss any "save changes?" dialog by clicking "不保存" if present
    subprocess.run(["taskkill", "/IM", "mspaint.exe"], capture_output=True)
    await asyncio.sleep(1.5)
    # Force-close any remaining hung prompt dialogs after 2s
    subprocess.run(["powershell", "-NoProfile", "-Command", "Get-Process mspaint -ErrorAction SilentlyContinue | Stop-Process -Force"], capture_output=True)
    await asyncio.sleep(1.0)
    # Also clear Paint's temporary unsaved recovery state? Instead always open fresh window and use unique process launch


def all_paint_handles() -> list[int]:
    out = []
    WNDENUM = ctypes.WINFUNCTYPE(ctypes.c_bool, W.HWND, W.LPARAM)

    def cb(h, l):
        if u32.IsWindowVisible(h) and not u32.GetWindow(h, 4):
            tb = ctypes.create_unicode_buffer(256)
            u32.GetWindowTextW(h, tb, 256)
            if "画图" in tb.value or "Paint" in tb.value:
                r = (ctypes.c_long * 4)()
                u32.GetWindowRect(h, r)
                if r[2] - r[0] > 600:
                    out.append(int(h))
        return True

    u32.EnumWindows(WNDENUM(cb), 0)
    return out


async def fresh_paint(extra_hwnd: int | None = None) -> int:
    subprocess.Popen(["mspaint.exe"])
    for _ in range(40):
        await asyncio.sleep(0.4)
        hs = [h for h in all_paint_handles() if h != extra_hwnd]
        if hs:
            h = max(hs)
            u32.MoveWindow(h, 60, 60, 2000, 1280, True)
            force_foreground(h)
            await asyncio.sleep(0.8)
            return h
    raise RuntimeError("new paint window not found")


async def main():
    await close_paint_gracefully()
    ev = ROOT / "test_evidence" / f"clean_mouse_{int(time.time())}"
    ev.mkdir(parents=True, exist_ok=True)

    cfg = FastLaneConfig(asr_enabled=False)
    srv, hub, url = await run_server(port=0, cfg=cfg, owner_only=False, enable_voice=False)
    wl = ProcessLog([WINLIVE_EXE, "--brain", url, "--mode", "drive"], ev / "winlive.log")
    try:
        t0 = time.monotonic()
        fs = None
        while time.monotonic() - t0 < 15:
            fs = hub.by_target.get("local")
            if fs and not fs.closed and fs.views[0].element_store.latest is not None:
                break
            await asyncio.sleep(0.1)

        # Window A: general model sketch -> real mouse
        ha = await fresh_paint()
        rA = await draw_model_sketch(fs, "小狗", (1920, 1280), into_mspaint=True, flush_wait_s=2.4)
        tA = fs.views[0].element_store.latest
        imA = ImageGrab.grab()
        imA.save(str(ev / "A_full_dog_paint.png"))
        cbA = rA.get("canvas_phys")
        print("MODEL_MOUSE_DOG:", {k: v for k, v in rA.items() if k not in ("raw_text", "safe_box")}, flush=True)
        # Crop actual ink region within canvas
        if cbA:
            cA = imA.crop(cbA)
            # find dark bbox
            gA = cA.convert("L")
            wA, hA = gA.size
            xs, ys = [], []
            for yy in range(0, hA, 2):
                for xx in range(0, wA, 2):
                    if gA.getpixel((xx, yy)) < 120:
                        xs.append(xx); ys.append(yy)
            if xs:
                pad = 30
                box = (max(0, min(xs) - pad), max(0, min(ys) - pad), min(wA, max(xs) + pad), min(hA, max(ys) + pad))
                cA.crop(box).save(str(ev / "A_dog_clean_crop.png"))
                print(f"DOG_INK: dark_px_sampled={len(xs)} bbox=({min(xs)},{min(ys)})..({max(xs)},{max(ys)})", flush=True)

        # Window B: brand-new second mspaint window (do NOT kill A -> no crash-restore!) for deterministic precision cat
        hb = await fresh_paint(extra_hwnd=ha)
        print(f"FRESH_WINDOW_B: hb={hb} ha={ha} distinct={hb != ha}", flush=True)
        prep = await prepare_mspaint_canvas(fs, select_tools=True)
        # Ensure foreground is hb specifically (prepare uses find_mspaint_window largest; force hb)
        force_foreground(hb)
        u32.MoveWindow(hb, 60, 60, 2000, 1280, True)
        await asyncio.sleep(0.5)
        # Recompute prep safe_box on hb rect explicitly
        rbuf = (ctypes.c_long * 4)()
        u32.GetWindowRect(hb, rbuf)
        from freefall.fastlane.mspaint_draw import detect_white_canvas
        beforeB = ImageGrab.grab()
        cl, ct, cr, cb = detect_white_canvas(beforeB, (int(rbuf[0]), int(rbuf[1]), int(rbuf[2]), int(rbuf[3])))
        mx, my = (cr - cl) * 0.10, (cb - ct) * 0.10
        prep["safe_box"] = (cl + mx, ct + my, cr - mx, cb - my)
        prep["canvas_phys"] = (cl, ct, cr, cb)
        prep["before_image"] = beforeB
        print(f"CANVAS_B: {prep['canvas_phys']} safe={prep['safe_box']}", flush=True)

        bx0, by0, bx1, by1 = prep["safe_box"]
        side = min(bx1 - bx0, by1 - by0)
        ox = bx0 + ((bx1 - bx0) - side) * 0.5
        oy = by0 + ((by1 - by0) - side) * 0.5

        st_norm = cg.build_norm_strokes()
        minx, miny, maxx, maxy = cg.norm_bbox(st_norm)
        span = max(maxx - minx, maxy - miny)
        mid_x, mid_y = (minx + maxx) * 0.5, (miny + maxy) * 0.5

        gt_pts = []
        exec_ok = 0
        t_b0 = time.monotonic()
        for s in st_norm:
            pts_n = [((u - mid_x) / span * 1000.0 + 500.0, (v - mid_y) / span * 1000.0 + 500.0) for (u, v) in s.pts]
            oc, _ = await draw_one_norm_stroke(fs, prep, pts_n, closed=s.closed, max_pts=22)
            if oc == "executed":
                exec_ok += 1
            await asyncio.sleep(0.11)
            p_phys = [(ox + (nx / 1000.0) * side, oy + (ny / 1000.0) * side) for (nx, ny) in pts_n]
            if s.closed and p_phys[-1] != p_phys[0]:
                p_phys.append(p_phys[0])
            for a, b in zip(p_phys, p_phys[1:]):
                sl = math.hypot(b[0] - a[0], b[1] - a[1])
                steps = max(1, int(sl / 4.0))
                for k in range(steps):
                    u = k / steps
                    gt_pts.append((a[0] + (b[0] - a[0]) * u, a[1] + (b[1] - a[1]) * u))
        draw_ms = round((time.monotonic() - t_b0) * 1000.0, 1)
        await asyncio.sleep(2.3)
        afterB = ImageGrab.grab()
        afterB.save(str(ev / "B_full_cat_paint.png"))

        cb_l = beforeB.crop(prep["canvas_phys"]).convert("L")
        ca_l = afterB.crop(prep["canvas_phys"]).convert("L")
        cwx = cb_l.size[0]
        cells = {}
        ink_cnt = 0
        isx, isy = 0.0, 0.0
        gx0, gy0 = prep["canvas_phys"][0], prep["canvas_phys"][1]
        for i, (vb, va) in enumerate(zip(cb_l.getdata(), ca_l.getdata())):
            if vb > 225 and va < 130:
                xx, yy = gx0 + (i % cwx), gy0 + (i // cwx)
                # Exclude the AI pointer cursor icon itself (sits at last stroke end) from ink metrics
                cur_x, cur_y = ctypes.c_long(0), ctypes.c_long(0)
                # use last stroke end (prep safe box right-bottom tail end) -> exclude via u32.GetCursorPos
                cp = W.POINT() if hasattr(W, 'POINT') else None
                from ctypes import Structure
                class _P(Structure):
                    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
                _pp = _P()
                u32.GetCursorPos(ctypes.byref(_pp))
                if abs(xx - _pp.x) < 34 and abs(yy - _pp.y) < 34:
                    continue
                ink_cnt += 1
                isx += xx; isy += yy
                cells.setdefault((int(xx // 8), int(yy // 8)), []).append((xx, yy))

        hits = 0
        for gx, gy in gt_pts:
            cxk, cyk = int(gx // 8), int(gy // 8)
            ok = False
            for dx in (-1, 0, 1):
                if ok: break
                for dy in (-1, 0, 1):
                    if ok: break
                    for px, py in cells.get((cxk + dx, cyk + dy), ()):
                        if (px - gx) ** 2 + (py - gy) ** 2 <= 64.0:
                            ok = True; break
            if ok:
                hits += 1
        hit_rate = round(hits / max(1, len(gt_pts)), 4)
        icx, icy = isx / max(1, ink_cnt), isy / max(1, ink_cnt)
        gcx = sum(p[0] for p in gt_pts) / max(1, len(gt_pts))
        gcy = sum(p[1] for p in gt_pts) / max(1, len(gt_pts))
        centroid_off = round(math.hypot(icx - gcx, icy - gcy), 2)

        # Crop ink region
        ca_full = afterB.crop(prep["canvas_phys"]).convert("L")
        wc, hc = ca_full.size
        xs2, ys2 = [], []
        for yy in range(0, hc, 2):
            for xx in range(0, wc, 2):
                if ca_full.getpixel((xx, yy)) < 120:
                    xs2.append(xx); ys2.append(yy)
        if xs2:
            pad = 30
            box = (max(0, min(xs2) - pad), max(0, min(ys2) - pad), min(wc, max(xs2) + pad), min(hc, max(ys2) + pad))
            afterB.crop(prep["canvas_phys"]).crop(box).save(str(ev / "B_cat_clean_crop.png"))
        print(f"CLEAN_PRECISION_CAT: exec={exec_ok}/{len(st_norm)} wall_ms={draw_ms} ink_px={ink_cnt} hit_rate_8px={hit_rate} centroid_offset_px={centroid_off}", flush=True)
        print("EV_DIR=" + str(ev), flush=True)
    finally:
        wl.stop()
        srv.close()
        try:
            await srv.wait_closed()
        except Exception:
            pass


if __name__ == "__main__":
    asyncio.run(main())
