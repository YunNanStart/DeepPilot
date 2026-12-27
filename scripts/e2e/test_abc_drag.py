# -*- coding: utf-8 -*-
"""Controlled A/B/C smooth line-drawing test on the SAME live mspaint canvas (3 side-by-side regions):
- A (left third): upstream native 2-point `drag` segments (polygon chords)
- B (middle third): `pdrag` burst multi-point interpolated drag (no sleeps)
- C (right third): `sdrag`/`drag` interpolated multi-point drag with 1ms sleeps
Draws ONE circle in each region using identical radius and measures real dark ink pixels added per region.
"""
from __future__ import annotations

import asyncio
import ctypes
import json
import math
import subprocess
import sys
import time
import uuid
from ctypes import wintypes as W
from pathlib import Path

ctypes.windll.user32.SetProcessDPIAware()
ctypes.windll.winmm.timeBeginPeriod(1)

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_common import ProcessLog, WINLIVE_EXE  # noqa: E402
from freefall.fastlane.config import FastLaneConfig  # noqa: E402
from freefall.fastlane.server import run_server  # noqa: E402
from PIL import ImageGrab  # noqa: E402

u32 = ctypes.windll.user32
k32 = ctypes.windll.kernel32
u32.GetWindowRect.argtypes = [W.HWND, ctypes.c_void_p]
u32.ShowWindow.argtypes = [W.HWND, ctypes.c_int]
u32.MoveWindow.argtypes = [W.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, W.BOOL]
u32.SetForegroundWindow.argtypes = [W.HWND]


def force_foreground(h: int):
    cur_fg = int(u32.GetForegroundWindow() or 0)
    cur_tid = u32.GetWindowThreadProcessId(cur_fg, None) if cur_fg else 0
    target_tid = u32.GetWindowThreadProcessId(h, None)
    my_tid = k32.GetCurrentThreadId()
    u32.AttachThreadInput.argtypes = [W.DWORD, W.DWORD, W.BOOL]
    if cur_tid:
        u32.AttachThreadInput(my_tid, cur_tid, True)
    if target_tid:
        u32.AttachThreadInput(my_tid, target_tid, True)
    u32.ShowWindow(h, 9)
    u32.BringWindowToTop(h)
    u32.SetForegroundWindow(h)
    if cur_tid:
        u32.AttachThreadInput(my_tid, cur_tid, False)
    if target_tid:
        u32.AttachThreadInput(my_tid, target_tid, False)


def find_mspaint():
    res = []
    WNDENUM = ctypes.WINFUNCTYPE(ctypes.c_bool, W.HWND, W.LPARAM)

    def cb(h, l):
        if not u32.IsWindowVisible(h) or u32.GetWindow(h, 4):
            return True
        tb = ctypes.create_unicode_buffer(256)
        u32.GetWindowTextW(h, tb, 256)
        if "画图" in tb.value or "Paint" in tb.value:
            r = (ctypes.c_long * 4)()
            u32.GetWindowRect(h, r)
            if r[2] - r[0] > 600:
                res.append((int(h), (int(r[0]), int(r[1]), int(r[2]), int(r[3])), tb.value))
        return True

    u32.EnumWindows(WNDENUM(cb), 0)
    return max(res, key=lambda x: (x[1][2] - x[1][0]) * (x[1][3] - x[1][1]), default=None)


async def run_fg_cmd(fs, line: str, frame_seq: int, tid: int) -> tuple[dict, float]:
    rid = "lr_" + uuid.uuid4().hex[:10]
    lr = await fs.request_pend("lease:" + rid, "fl.lease.request", 2.0, {
        "req_id": rid, "view_key": 0, "timeout_ms": 1700, "task_id": tid, "epoch": 1, "revision": 1,
    })
    lease_id = (lr or {}).get("lease_id") or ""
    cid = "c_" + uuid.uuid4().hex[:20]
    w = {
        "cmd_id": cid, "op_id": "op_" + uuid.uuid4().hex[:24], "task_id": tid, "epoch": 1, "revision": 1,
        "lease_id": lease_id, "confirm_id": "", "channel": "foreground", "line": line, "mode": "drive",
        "view_key": 0, "frame_seq": frame_seq, "captured_after_t": 0.0,
        "pid": None, "pid_start": None, "ax_only": False, "confirmed": False,
        "payload_sha256": "", "timeout_ms": 1500, "settle_hint": "none",
    }
    t0 = time.monotonic()
    rep = await fs.request_pend(cid, "computer.commands", 8.0, {"cmds": [w]})
    return (rep or {"outcome": "timeout"}), (time.monotonic() - t0) * 1000.0


async def main() -> int:
    ev = ROOT / "test_evidence" / f"abc_drag_{int(time.time())}"
    ev.mkdir(parents=True, exist_ok=True)
    subprocess.run(["powershell", "-NoProfile", "-Command", "Get-Process mspaint -ErrorAction SilentlyContinue | Stop-Process -Force"],
                   capture_output=True, timeout=15)
    await asyncio.sleep(0.5)

    cfg = FastLaneConfig(asr_enabled=False)
    srv, hub, url = await run_server(port=0, cfg=cfg, owner_only=False, enable_voice=False)
    mp = subprocess.Popen(["mspaint.exe"])
    hit = None
    for _ in range(30):
        await asyncio.sleep(0.5)
        hit = find_mspaint()
        if hit:
            break
    assert hit, "mspaint window not found"
    h_mp, r_mp, title = hit
    u32.MoveWindow(h_mp, 80, 60, 1980, 1260, True)
    force_foreground(h_mp)
    await asyncio.sleep(2.0)
    force_foreground(h_mp)

    wl = ProcessLog([WINLIVE_EXE, "--brain", url, "--mode", "drive"], ev / "winlive.log")
    try:
        fs = None
        for _ in range(100):
            fs = hub.by_target.get("local")
            if fs and not fs.closed and fs.views[0].element_store.latest is not None:
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(1.5)
        t = fs.views[0].element_store.latest
        tw, th = t.width, t.height
        sw, sh = u32.GetSystemMetrics(0), u32.GetSystemMetrics(1)

        full_b = ImageGrab.grab()
        r = (ctypes.c_long * 4)()
        u32.GetWindowRect(h_mp, r)
        wx0, wy0, wx1, wy1 = r[0], r[1], r[2], r[3]
        gray = full_b.convert("L")
        rows = [yy for yy in range(int(wy0 + 170), int(wy1 - 80), 8)
                if sum(1 for v in [gray.getpixel((xx, yy)) for xx in range(int(wx0 + 140), int(wx1 - 140), 16)] if v > 245) / len(range(int(wx0 + 140), int(wx1 - 140), 16)) > 0.92]
        cy_top, cy_bot = rows[0] + 30, rows[-1] - 30
        ym = (cy_top + cy_bot) // 2
        xs = [xx for xx in range(int(wx0 + 40), int(wx1 - 40), 4) if gray.getpixel((xx, ym)) > 245]
        cx_left, cx_right = xs[0] + 30, xs[-1] - 30
        print(f"CANVAS_PHYS=({cx_left},{cy_top})..({cx_right},{cy_bot}) FG_OK={int(u32.GetForegroundWindow() or 0) == h_mp}", flush=True)

        # Three centers across left/middle/right of canvas
        band_w = (cx_right - cx_left) / 3.0
        centers = [(cx_left + band_w * (0.5 + i), (cy_top + cy_bot) * 0.5) for i in range(3)]
        R = min(band_w * 0.32, (cy_bot - cy_top) * 0.25)
        R = max(60.0, R)
        print(f"CIRCLE_R_PHYS={R:.1f} centers={[(round(a), round(b)) for a,b in centers]}", flush=True)

        def circle_fpts(ccx, ccy, n=28):
            pts = []
            for i in range(n + 1):
                a = 2 * math.pi * i / n
                px = ccx + R * math.cos(a)
                py = ccy + R * math.sin(a)
                pts.append((round((px / sw) * tw, 1), round((py / sh) * th, 1)))
            return pts

        # A: native 2-point drag chords (10 chords around circle -> 10 separate native `drag` commands)
        tA0 = time.monotonic()
        okA = 0
        ptsA = circle_fpts(centers[0][0], centers[0][1], n=10)
        for i in range(len(ptsA) - 1):
            x1, y1 = ptsA[i]
            x2, y2 = ptsA[i + 1]
            rep, _ = await run_fg_cmd(fs, f"drag {int(x1)} {int(y1)} {int(x2)} {int(y2)}", int(t.frame_seq), 770001)
            if rep.get("outcome") == "executed":
                okA += 1
        msA = round((time.monotonic() - tA0) * 1000, 1)
        await asyncio.sleep(0.25)

        # B: pdrag burst (one continuous interpolated circle in ONE command, no sleeps)
        tB0 = time.monotonic()
        ptsB = circle_fpts(centers[1][0], centers[1][1], n=36)
        lineB = "pdrag " + " ".join(f"{x:.0f} {y:.0f}" for x, y in ptsB)
        repB, msB_cmd = await run_fg_cmd(fs, lineB, int(t.frame_seq), 770002)
        msB = round((time.monotonic() - tB0) * 1000, 1)
        await asyncio.sleep(0.25)

        # C: smooth drag with sleeps (multi-point `drag` -> our execute_smooth_drag with_sleep=True)
        tC0 = time.monotonic()
        ptsC = circle_fpts(centers[2][0], centers[2][1], n=36)
        lineC = "drag " + " ".join(f"{x:.0f} {y:.0f}" for x, y in ptsC)
        repC, msC_cmd = await run_fg_cmd(fs, lineC, int(t.frame_seq), 770003)
        msC = round((time.monotonic() - tC0) * 1000, 1)
        await asyncio.sleep(2.0)  # let mspaint render all strokes

        after = ImageGrab.grab()
        after.save(str(ev / "abc_full.png"))

        res_bands = {}
        for name, (ccx, ccy) in zip(["A_native_2pt_drag", "B_pdrag_burst", "C_smooth_drag_sleep"], centers):
            box = (int(ccx - R * 1.4), int(ccy - R * 1.4), int(ccx + R * 1.4), int(ccy + R * 1.4))
            bb = full_b.crop(box).convert("L")
            aa = after.crop(box).convert("L")
            ink = sum(1 for vb, va in zip(bb.getdata(), aa.getdata()) if vb > 215 and va < 110)
            res_bands[name] = {"ink_pixels_added": ink}
        summary = {
            "mspaint_fg_ok": int(u32.GetForegroundWindow() or 0) == h_mp,
            "A_native_2pt": {"executed_chords": okA, "of": 10, "wall_ms": msA, **res_bands["A_native_2pt_drag"]},
            "B_pdrag_burst": {"outcome": repB.get("outcome"), "err": repB.get("error"), "wall_ms": msB, **res_bands["B_pdrag_burst"]},
            "C_smooth_sleep": {"outcome": repC.get("outcome"), "err": repC.get("error"), "wall_ms": msC, **res_bands["C_smooth_drag_sleep"]},
        }
        (ev / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print("ABC_RESULT=", json.dumps(summary, ensure_ascii=False), flush=True)
        return 0
    finally:
        wl.stop()
        srv.close()
        try:
            await srv.wait_closed()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
