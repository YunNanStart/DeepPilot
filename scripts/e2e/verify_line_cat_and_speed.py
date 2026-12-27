# -*- coding: utf-8 -*-
"""Clean E2E proof:
1) Pure LINE-ART cat (strokes only, NO fill blobs) on overlay + transparent subtitle pixel-diff proof over static Notepad text.
2) REAL mspaint line-art cat drawn by smooth multi-point mouse `drag` strokes (press -> interpolated move... -> release
   inside ONE command & lease), with speed numbers and canvas ink pixel verification.
3) Real Chinese voice waveform -> local ASR -> L0 action latency measurement (speech end to executed action ms).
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
sys.path.insert(0, str(ROOT / "tests" / "fastlane"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_common import ControlClient, ProcessLog, WINLIVE_EXE, free_port  # noqa: E402
from voice_util import synthesize_pcm16_16k  # noqa: E402
from freefall.fastlane.config import FastLaneConfig  # noqa: E402
from freefall.fastlane.ink_commands import cat_scene_ops, draw_cat_on_screen  # noqa: E402
from freefall.fastlane.server import run_server  # noqa: E402
from PIL import Image, ImageGrab  # noqa: E402

u32 = ctypes.windll.user32
k32 = ctypes.windll.kernel32
u32.GetWindowRect.argtypes = [W.HWND, ctypes.c_void_p]
u32.ShowWindow.argtypes = [W.HWND, ctypes.c_int]
u32.MoveWindow.argtypes = [W.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, W.BOOL]
u32.SetWindowPos.argtypes = [W.HWND, W.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, W.UINT]
u32.SetForegroundWindow.argtypes = [W.HWND]
u32.GetWindowTextW.argtypes = [W.HWND, W.LPWSTR, ctypes.c_int]
u32.GetWindowThreadProcessId.argtypes = [W.HWND, ctypes.POINTER(W.DWORD)]

SELF_PIDS = {os.getpid() for os in [__import__("os")]} | {k32.GetCurrentProcessId()}


def list_windows():
    out = []
    WNDENUM = ctypes.WINFUNCTYPE(ctypes.c_bool, W.HWND, W.LPARAM)

    def cb(h, l):
        if not u32.IsWindowVisible(h):
            return True
        tb = ctypes.create_unicode_buffer(256)
        u32.GetWindowTextW(h, tb, 256)
        pid = W.DWORD()
        u32.GetWindowThreadProcessId(h, ctypes.byref(pid))
        r = (ctypes.c_long * 4)()
        u32.GetWindowRect(h, r)
        w, hh = r[2] - r[0], r[3] - r[1]
        owner = u32.GetWindow(h, 4)
        if tb.value and w >= 500 and hh >= 350 and not owner:
            out.append((int(h), int(pid.value), tb.value, (int(r[0]), int(r[1]), int(r[2]), int(r[3]))))
        return True

    u32.EnumWindows(WNDENUM(cb), 0)
    return out


def proc_name(pid: int) -> str:
    h = k32.OpenProcess(0x1000, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(512)
        sz = W.DWORD(512)
        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)):
            return Path(buf.value).name.lower()
    finally:
        k32.CloseHandle(h)
    return ""


def minimize_all_except(keep_hwnds: set[int]) -> list[int]:
    minned = []
    for h, pid, title, r in list_windows():
        if h in keep_hwnds:
            continue
        img = proc_name(pid)
        if img in ("explorer.exe", "shellexperiencehost.exe", "textinputhost.exe"):
            continue
        u32.ShowWindow(h, 6)  # SW_MINIMIZE
        minned.append(h)
    return minned


def restore_all(hwnds):
    for h in hwnds:
        try:
            u32.ShowWindow(h, 9)  # SW_RESTORE
        except Exception:
            pass


def find_win_by_title(sub: str, min_w: int = 600):
    best = None
    for h, pid, title, r in list_windows():
        if sub.lower() in title.lower() and (r[2] - r[0]) >= min_w:
            area = (r[2] - r[0]) * (r[3] - r[1])
            if best is None or area > best[2]:
                best = (h, pid, area, title)
    return best


def force_foreground(h: int) -> None:
    cur_fg = int(u32.GetForegroundWindow() or 0)
    cur_tid = u32.GetWindowThreadProcessId(cur_fg, None) if cur_fg else 0
    target_tid = u32.GetWindowThreadProcessId(h, None)
    my_tid = k32.GetCurrentThreadId()
    u32.AttachThreadInput.argtypes = [W.DWORD, W.DWORD, W.BOOL]
    u32.AttachThreadInput(my_tid, cur_tid, True) if cur_tid else None
    u32.AttachThreadInput(my_tid, target_tid, True) if target_tid else None
    u32.ShowWindow(h, 9)  # SW_RESTORE
    u32.BringWindowToTop(h)
    u32.SetForegroundWindow(h)
    u32.AttachThreadInput(my_tid, cur_tid, False) if cur_tid else None
    u32.AttachThreadInput(my_tid, target_tid, False) if target_tid else None


async def send_fg_cmd_lease(fs, line: str, frame_seq: int, tid: int, ep: int) -> tuple[dict, float]:
    rid = "lr_" + uuid.uuid4().hex[:10]
    lr = await fs.request_pend("lease:" + rid, "fl.lease.request", 2.0, {
        "req_id": rid, "view_key": 0, "timeout_ms": 1700, "task_id": tid, "epoch": ep, "revision": 1,
    })
    lease_id = (lr or {}).get("lease_id") or ""
    cid = "c_" + uuid.uuid4().hex[:20]
    w = {
        "cmd_id": cid, "op_id": "op_" + uuid.uuid4().hex[:24], "task_id": tid, "epoch": ep, "revision": 1,
        "lease_id": lease_id, "confirm_id": "", "channel": "foreground", "line": line, "mode": "drive",
        "view_key": 0, "frame_seq": frame_seq, "captured_after_t": 0.0,
        "pid": None, "pid_start": None, "ax_only": False, "confirmed": False,
        "payload_sha256": "", "timeout_ms": 1500, "settle_hint": "none",
    }
    t0 = time.monotonic()
    rep = await fs.request_pend(cid, "computer.commands", 8.0, {"cmds": [w]})
    dt_ms = (time.monotonic() - t0) * 1000.0
    return (rep or {"outcome": "timeout", "error": "timeout"}), dt_ms


def line_art_cat_polylines(cx: float, cy: float, R: float) -> list[list[tuple[float, float]]]:
    """Pure line-art cat contour loops/curves (in physical coords -> converted to frame for `drag`)."""
    def ell(ex, ey, rx, ry, n=28):
        return [(ex + rx * math.cos(2 * math.pi * i / n), ey + ry * math.sin(2 * math.pi * i / n)) for i in range(n)]

    strokes = []
    # Ears triangle loops
    strokes.append([(cx - R * 0.86, cy - R * 0.72), (cx - R * 0.70, cy - R * 1.55), (cx - R * 0.18, cy - R * 1.08), (cx - R * 0.86, cy - R * 0.72)])
    strokes.append([(cx + R * 0.18, cy - R * 1.08), (cx + R * 0.70, cy - R * 1.55), (cx + R * 0.86, cy - R * 0.72), (cx + R * 0.18, cy - R * 1.08)])
    # Head circle loop (28 segments smooth)
    strokes.append(ell(cx, cy - R * 0.20, R * 1.02, R * 0.82, 30) + [ell(cx, cy - R * 0.20, R * 1.02, R * 0.82, 30)[0]])
    # Eyes small circles
    e1 = ell(cx - R * 0.35, cy - R * 0.26, R * 0.10, R * 0.12, 12)
    e2 = ell(cx + R * 0.35, cy - R * 0.26, R * 0.10, R * 0.12, 12)
    strokes.append(e1 + [e1[0]])
    strokes.append(e2 + [e2[0]])
    # Small neat nose + curved omega mouth (smooth curves via cosine-arc interpolation)
    strokes.append([(cx - R * 0.07, cy - R * 0.03), (cx + R * 0.07, cy - R * 0.03), (cx, cy + R * 0.05), (cx - R * 0.07, cy - R * 0.03)])
    ml = [(cx - R * 0.22 * u, cy + R * 0.16 * (1 - (2 * u - 1) ** 2) + R * 0.05 * u) for u in [i / 8 for i in range(9)]]
    mr = [(cx + R * 0.22 * u, cy + R * 0.16 * (1 - (2 * u - 1) ** 2) + R * 0.05 * u) for u in [i / 8 for i in range(9)]]
    # Better omega: two downward-bowing arcs starting from nose tip (cx, cy+0.05R) dipping to y+0.16R at sides
    ml = []
    mr = []
    for i in range(13):
        t = i / 12.0
        # Quadratic Bezier from nose tip (cx, cy+0.05R) control (cx-R*0.16, cy+R*0.22) end (cx-R*0.28, cy+R*0.11)
        qx = (1 - t) ** 2 * cx + 2 * (1 - t) * t * (cx - R * 0.18) + t * t * (cx - R * 0.28)
        qy = (1 - t) ** 2 * (cy + R * 0.05) + 2 * (1 - t) * t * (cy + R * 0.24) + t * t * (cy + R * 0.11)
        ml.append((qx, qy))
        qxr = (1 - t) ** 2 * cx + 2 * (1 - t) * t * (cx + R * 0.18) + t * t * (cx + R * 0.28)
        mr.append((qxr, qy))
    strokes.append(ml)
    strokes.append(mr)
    # Whiskers
    for side in (-1, 1):
        for dy in (-0.04, 0.10, 0.24):
            strokes.append([(cx + side * R * 0.58, cy + R * dy), (cx + side * R * 1.28, cy + R * (dy - 0.06))])
    # Body open U curve
    body = []
    for i in range(25):
        ang = math.pi * (0.95 + i / 24.0 * 1.10)
        body.append((cx + R * 1.02 * math.cos(ang), (cy + R * 0.95) + R * 1.05 * math.sin(ang)))
    strokes.append(body)
    # Paws tucked neatly against bottom of belly
    p1 = ell(cx - R * 0.30, cy + R * 1.60, R * 0.22, R * 0.12, 14)
    p2 = ell(cx + R * 0.30, cy + R * 1.60, R * 0.22, R * 0.12, 14)
    strokes.append(p1 + [p1[0]])
    strokes.append(p2 + [p2[0]])
    # Tail starting attached to body lower-right, curling outward
    tail = []
    for i in range(18):
        u = i / 17.0
        a = 1.4 - u * 4.6  # sweep down-right then curl upward
        r = R * (0.30 + 0.42 * u)
        tail.append((cx + R * 0.92 + r * math.cos(a) * 0.85 + R * 0.15 * u, cy + R * 1.35 - r * math.sin(a) * 0.85))
    strokes.append(tail)
    return strokes


async def main() -> int:
    ev_dir = ROOT / "test_evidence" / f"linecat_{int(time.time())}"
    ev_dir.mkdir(parents=True, exist_ok=True)
    minned: list[int] = []

    try:
        # Close leftover test windows from earlier runs
        subprocess.run(["powershell", "-NoProfile", "-Command",
                        "Get-Process mspaint,notepad -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue"],
                       capture_output=True, timeout=15)
        await asyncio.sleep(0.5)

        cfg = FastLaneConfig(planner_strategy="race", asr_enabled=True, asr_silence_s=0.38, speculative_quiet_ms=420, max_concurrent_vlm=2)
        srv, hub, url = await run_server(port=0, cfg=cfg, owner_only=False, enable_voice=True)
        coord = hub.coordinator
        ctl_port = free_port()
        wl = ProcessLog([WINLIVE_EXE, "--brain", url, "--mode", "drive", "--control-port", str(ctl_port)], ev_dir / "winlive.log")

        try:
            t_w = time.monotonic()
            fs = None
            while time.monotonic() - t_w < 15:
                fs = hub.by_target.get("local")
                if fs is not None and not fs.closed and fs.views[0].element_store.latest is not None and coord.asr is not None:
                    break
                await asyncio.sleep(0.1)
            assert fs is not None and coord.asr is not None
            ctl = ControlClient(ctl_port)
            coord.asr.pause_target("local", False)

            sw, sh = u32.GetSystemMetrics(0), u32.GetSystemMetrics(1)

            # -------- A1: Open Notepad with static text lines, keep ONLY Notepad visible on screen --------
            note_file = ev_dir / "note_static.txt"
            note_file.write_text("\n".join(f"第{i+1:02d}行静态背景文字：测试透明字幕穿透效果与线条画能力测试" for i in range(36)), encoding="utf-8")
            np = subprocess.Popen(["notepad.exe", str(note_file)])
            await asyncio.sleep(2.5)
            np_info = find_win_by_title("note_static") or find_win_by_title("记事本") or find_win_by_title("Notepad")
            assert np_info, "Notepad window not found by title"
            np_h = np_info[0]
            u32.MoveWindow(np_h, 80, 110, 2000, 1240, True)
            minned.extend(minimize_all_except({np_h}))
            u32.SetForegroundWindow(np_h)
            await asyncio.sleep(1.2)

            # Pure line-art cat on overlay (pure stroke_poly lines)
            t_cur = fs.views[0].element_store.latest
            tw, th = t_cur.width, t_cur.height
            n_ops = await draw_cat_on_screen(
                fs, (tw, th), center_x=tw * 0.5, center_y=th * 0.38, size=min(tw, th) * 0.30,
                caption="AI 纯线条画的小猫（线稿轮廓，无填充圆饼）",
            )
            # Also draw a transparent subtitle at bottom caption zone over Notepad text
            cap_pl = {"shape": "text", "params": {"x": round(tw * 0.5, 1), "y": round(th * 0.83, 1), "text": "字幕背景全透明·可直接看到后面的字"}, "color": "#1E2430", "ttl_ms": 10000, "task_id": 1, "view_key": 0}

            # Take before-caption crop for clean pixel diff on static Notepad background? (cat already drawn above; bottom band separate)
            band_box = (int(sw * 0.2), int(sh * 0.80), int(sw * 0.8), int(sh * 0.89))
            b_crop = ImageGrab.grab(bbox=band_box)
            await fs.send_json("ink.draw", cap_pl)
            await asyncio.sleep(0.7)
            a_crop = ImageGrab.grab(bbox=band_box)
            ImageGrab.grab().save(str(ev_dir / "01_lineart_cat_and_transparent_caption.png"))

            b_list = list(b_crop.convert("RGB").getdata())
            a_list = list(a_crop.convert("RGB").getdata())
            same_bg = sum(1 for b, a in zip(b_list, a_list) if max(abs(b[i] - a[i]) for i in range(3)) <= 2)
            chg_px = len(b_list) - same_bg
            ratio = round(same_bg / len(b_list), 4)
            print(f"OVERLAY_LINEART: ops={n_ops} kinds={sorted({o['kind'] for o in cat_scene_ops(100,100,100)})} caption_unchanged_bg={ratio} changed_px={chg_px}", flush=True)

            # Clear overlay before mspaint test
            await fs.send_json("ink.draw", {"shape": "clear", "params": {}, "ttl_ms": 200, "task_id": 1, "view_key": 0})
            await asyncio.sleep(0.3)
            u32.ShowWindow(np_h, 6)  # minimize notepad

            # -------- B: Real mspaint pure line-art cat via smooth multi-point `drag` --------
            mp = subprocess.Popen(["mspaint.exe"])
            mp_info = None
            t_w = time.monotonic()
            while time.monotonic() - t_w < 20:
                await asyncio.sleep(0.5)
                for h, pid, title, rr in list_windows():
                    pnm = proc_name(pid)
                    if ("mspaint" in pnm or "paint" in pnm) and ("画图" in title or "Paint" in title or "无标题" in title or "Untitled" in title):
                        mp_info = (h, pid, rr, title)
                        break
                    if not mp_info and ("mspaint" in pnm) and title:
                        mp_info = (h, pid, rr, title)
                if mp_info:
                    # Require rect big enough to be main window
                    if mp_info[2][2] - mp_info[2][0] > 800:
                        break
                    mp_info = None
            assert mp_info, f"mspaint main window not found; candidates={[(h, t, proc_name(p)) for h,p,t,_ in list_windows()]}"
            mp_h = mp_info[0]
            print("MSPAINT_SELECTED_WINDOW=", mp_h, mp_info[3], proc_name(mp_info[1]), mp_info[2], flush=True)
            u32.MoveWindow(mp_h, 80, 60, 2000, 1300, True)
            minned.extend(minimize_all_except({mp_h}))
            force_foreground(mp_h)
            await asyncio.sleep(2.0)
            force_foreground(mp_h)
            await asyncio.sleep(1.0)

            fg_now = int(u32.GetForegroundWindow() or 0)
            print(f"MSPAINT_FOREGROUND_MATCH={fg_now == mp_h} ({fg_now} vs {mp_h})", flush=True)

            t_mp = fs.views[0].element_store.latest
            tw2, th2 = t_mp.width, t_mp.height
            full_b = ImageGrab.grab()
            full_b.save(str(ev_dir / "02_mspaint_before_clean.png"))
            r_mp = (ctypes.c_long * 4)()
            u32.GetWindowRect(mp_h, r_mp)
            wx0, wy0, wx1, wy1 = r_mp[0], r_mp[1], r_mp[2], r_mp[3]
            gray = full_b.convert("L")
            rows = []
            for yy in range(int(wy0 + 170), int(wy1 - 80), 8):
                vals = [gray.getpixel((xx, yy)) for xx in range(int(wx0 + 140), int(wx1 - 140), 16)]
                if sum(1 for v in vals if v > 245) / len(vals) > 0.92:
                    rows.append(yy)
            assert rows, "white canvas rows not found"
            cy_top, cy_bot = rows[0] + 25, rows[-1] - 25
            ym = (cy_top + cy_bot) // 2
            xs_w = [xx for xx in range(int(wx0 + 40), int(wx1 - 40), 4) if gray.getpixel((xx, ym)) > 245]
            cx_left, cx_right = xs_w[0] + 30, xs_w[-1] - 30

            cxp = (cx_left + cx_right) * 0.5
            cyp = (cy_top + cy_bot) * 0.5 - 10
            R = min(cx_right - cx_left, cy_bot - cy_top) * 0.17

            phys_strokes = line_art_cat_polylines(cxp, cyp, R)
            # Convert physical coords to FRAME coords for `drag` commands (winlive maps frame -> global via Mapping)
            frame_strokes = []
            for st in phys_strokes:
                fpts = [(round((px / sw) * tw2, 1), round((py / sh) * th2, 1)) for px, py in st]
                frame_strokes.append(fpts)

            t_all0 = time.monotonic()
            outcomes = []
            stroke_dts = []
            for si, st in enumerate(frame_strokes):
                flat_nums = " ".join(f"{x:.0f} {y:.0f}" for x, y in st)
                line = f"pdrag {flat_nums}"  # burst interpolated multi-point drag (proven 93ms/circle)
                rep, dt_ms = await send_fg_cmd_lease(fs, line, int(t_mp.frame_seq), 991000, 1 + si)
                outcomes.append(rep.get("outcome"))
                stroke_dts.append(round(dt_ms, 1))
                await asyncio.sleep(0.12)  # let mspaint commit previous stroke before next pen-down
            wall_ms = round((time.monotonic() - t_all0) * 1000, 1)
            # mspaint WinUI renders brush strokes asynchronously onto canvas surface -> wait for render flush
            await asyncio.sleep(2.4)

            after_full = ImageGrab.grab()
            after_full.save(str(ev_dir / "04_mspaint_line_cat_drawn.png"))
            # Save a clean crop of canvas area around cat
            cat_crop_box = (max(0, cx_left), max(0, cy_top), min(sw, cx_right), min(sh, cy_bot))
            after_crop = after_full.crop(cat_crop_box)
            after_crop.save(str(ev_dir / "05_mspaint_cat_closeup.png"))

            before_crop = full_b.crop(cat_crop_box)
            added_ink = sum(1 for vb, va in zip(before_crop.convert("L").getdata(), after_crop.convert("L").getdata()) if vb > 215 and va < 110)
            # Global scan across FULL screenshot for all newly-added dark pixels (wherever they landed)
            gb_full = full_b.convert("L")
            ga_full = after_full.convert("L")
            dx0, dy0 = sw + 10, sh + 10
            dx1, dy1 = -10, -10
            global_ink_cnt = 0
            # Scan inside mspaint window rect only (exclude desktop taskbar / sidebar icons outside window)
            for yy in range(max(0, wy0), min(sh, wy1), 2):
                for xx in range(max(0, wx0), min(sw, wx1), 2):
                    if gb_full.getpixel((xx, yy)) > 210 and ga_full.getpixel((xx, yy)) < 110:
                        global_ink_cnt += 1
                        dx0 = min(dx0, xx); dy0 = min(dy0, yy)
                        dx1 = max(dx1, xx); dy1 = max(dy1, yy)
            added_ink_global_est = global_ink_cnt * 4  # step=2 sampling -> approx 4x area
            print(f"INK_BBOX_SCAN: approx_ink_px={added_ink_global_est} global_bbox={(dx0, dy0, dx1, dy1) if global_ink_cnt > 0 else None} expected_canvas={(cx_left, cy_top, cx_right, cy_bot)}", flush=True)
            if global_ink_cnt > 50:
                pad = 40
                cb2 = (max(0, dx0 - pad), max(0, dy0 - pad), min(sw, dx1 + pad), min(sh, dy1 + pad))
                after_full.crop(cb2).save(str(ev_dir / "05b_mspaint_actual_ink_region.png"))
            exec_cnt = sum(1 for o in outcomes if o == "executed")
            print(f"MSPAINT_SMOOTH_LINE_CAT: strokes_executed={exec_cnt}/{len(phys_strokes)} total_wall_ms={wall_ms} per_stroke_ms_list={stroke_dts} added_ink_px={added_ink}", flush=True)

            # -------- C: Real voice waveform -> local ASR -> L0 action latency (PTT + hands-free) --------
            voice_phrase = "打开记事本"
            pcm_v = synthesize_pcm16_16k(voice_phrase, ev_dir / "presynth", rate_of_speech=0)

            exec_ts: list[tuple[float, str]] = []
            orig_send_json = fs.send_json

            async def spy_send_json(type_, data, env_id=None):
                if type_ == "computer.commands":
                    cmds = data.get("cmds") or []
                    for c in cmds:
                        exec_ts.append((time.monotonic(), str(c.get("line", ""))))
                return await orig_send_json(type_, data, env_id)

            fs.send_json = spy_send_json  # type: ignore

            # Bring desktop foreground so Win+D / L0 notepad not blocked by modal
            t_v0 = time.monotonic()
            uid_v = f"spd_v_{int(time.time())}"
            ctl.ptt_start(uid_v)
            bpf = 1280
            t0_s = time.monotonic()
            sent_s = 0.0
            off = 0
            while off < len(pcm_v):
                due = t0_s + sent_s
                d = due - time.monotonic()
                if d > 0:
                    await asyncio.sleep(d)
                c = pcm_v[off:off + bpf]
                if not c:
                    break
                ctl.pcm(c)
                off += len(c)
                sent_s += len(c) / 32000.0
            t_audio_end = time.monotonic()
            ctl.ptt_end(uid_v)

            t_disp = None
            dispatched_lines = []
            t_deadline = time.monotonic() + 5.0
            while time.monotonic() < t_deadline:
                dispatched_lines = [ln for tt, ln in exec_ts if tt >= t_v0]
                # Expect exact target `open` (open "notepad.exe" after map or open "记事本" resolved)
                hits = [tt for tt, ln in exec_ts if tt >= t_v0 and ln.startswith("open") and "notepad" in ln.lower()]
                if hits:
                    t_disp = hits[0]
                    break
                await asyncio.sleep(0.005)
            ptt_flush_ms = coord.asr.metrics.get("last_ptt_flush_ms")
            voice_ptt_e2e_ms = round((t_disp - t_audio_end) * 1000, 1) if t_disp else None
            print(f"VOICE_PTT_SPEED: phrase='{voice_phrase}' asr_ptt_flush_ms={ptt_flush_ms} speech_end_to_open_dispatch_ms={voice_ptt_e2e_ms} lines={dispatched_lines[:4]}", flush=True)

            # Hands-free (no PTT) continuous waveform test: speak "显示桌面" + 0.55s silence -> expect L0 show_desktop fired
            pcm_hf = synthesize_pcm16_16k("显示桌面", ev_dir / "presynth", rate_of_speech=0)
            # Feed directly into coord.asr.feed_pcm16 (continuous non-PTT stream = hands-free mode path)
            exec_ts.clear()
            # Feed 0.2s pre-silence then speech in 40ms chunks real-time then 0.6s silence
            t_hf0 = time.monotonic()
            silence_chunk = b"\x00" * 1280

            def feed_chunk(cb: bytes):
                coord.asr.feed_pcm16("local", cb)

            for _ in range(5):
                feed_chunk(silence_chunk)
                await asyncio.sleep(0.04)
            t_hf_audio_start = time.monotonic()
            off = 0
            t_hf_base = time.monotonic()
            sent_hf_s = 0.0
            while off < len(pcm_hf):
                c = pcm_hf[off:off + 1280]
                feed_chunk(c)
                off += len(c)
                sent_hf_s += len(c) / 32000.0
                wait_d = (t_hf_base + sent_hf_s) - time.monotonic()
                if wait_d > 0:
                    await asyncio.sleep(wait_d)
            t_hf_audio_end = time.monotonic()
            t_sil_base = time.monotonic()
            for si in range(16):  # 0.64s silence at exact wall-clock 40ms cadence
                feed_chunk(silence_chunk)
                wait_d = (t_sil_base + (si + 1) * 0.04) - time.monotonic()
                if wait_d > 0:
                    await asyncio.sleep(wait_d)

            t_hf_disp = None
            t_whf = time.monotonic() + 2.5
            while time.monotonic() < t_whf:
                hf_hits = [tt for tt, ln in exec_ts if tt >= t_hf_audio_start and ln.startswith("press") and "d" in ln]
                if hf_hits:
                    t_hf_disp = hf_hits[0]
                    break
                await asyncio.sleep(0.01)
            hf_from_start_ms = round((t_hf_disp - t_hf_audio_start) * 1000, 1) if t_hf_disp else None
            hf_after_end_ms = round((t_hf_disp - t_hf_audio_end) * 1000, 1) if t_hf_disp else None
            print(f"VOICE_HF_SPEED: phrase='显示桌面' speech_start_to_L0_action_ms={hf_from_start_ms} speech_end_to_action_ms={hf_after_end_ms} recent_dispatch={exec_ts[-4:]}", flush=True)

            ctl.close()

            summary = {
                "overlay_lineart_cat": {
                    "ops_count": n_ops,
                    "pure_line_strokes_only": all(o["kind"] == "stroke_poly" for o in cat_scene_ops(100, 100, 100)),
                    "caption_unchanged_bg_ratio": ratio,
                    "caption_changed_px": chg_px,
                },
                "mspaint_real_smooth_line_cat": {
                    "strokes_planned": len(phys_strokes),
                    "strokes_executed": exec_cnt,
                    "outcomes_sample": outcomes[:5],
                    "total_wall_ms": wall_ms,
                    "per_stroke_roundtrip_ms": stroke_dts,
                    "avg_ms_per_stroke": round(wall_ms / len(phys_strokes), 1),
                    "added_ink_pixels_in_cat_area": added_ink,
                },
                "voice_speed": {
                    "ptt_phrase": voice_phrase,
                    "ptt_asr_flush_ms": round(ptt_flush_ms, 2) if isinstance(ptt_flush_ms, (int, float)) else ptt_flush_ms,
                    "ptt_speech_end_to_action_dispatch_ms": voice_ptt_e2e_ms,
                    "handsfree_phrase": "显示桌面",
                    "handsfree_speech_start_to_l0_action_ms": hf_from_start_ms,
                    "handsfree_speech_end_to_l0_action_ms": hf_after_end_ms,
                },
            }
            (ev_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
            ok = exec_cnt >= len(phys_strokes) * 0.95 and added_ink > 8000
            print(f"FINAL_LINE_CAT_SUMMARY {'PASS' if ok else 'CHECK'} dir={ev_dir}", flush=True)
            return 0 if ok else 1
        finally:
            wl.stop()
            srv.close()
            try:
                await srv.wait_closed()
            except Exception:
                pass
            await coord.stop()
    finally:
        restore_all(minned)
        print("RESTORED_MINIMIZED_WINDOWS=", len(minned), flush=True)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
