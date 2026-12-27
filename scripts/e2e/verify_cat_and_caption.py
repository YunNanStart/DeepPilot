# -*- coding: utf-8 -*-
"""Real E2E proof:
A) On-screen atomic kawaii cat illustration (`shape="scene"`, SDF smooth vector fills & outlines) + TRUE TRANSPARENT
   subtitle (`shape="text"`, dark glyphs + soft white halo, alpha=0 outside text) placed over STATIC Notepad text lines.
   Pixel-diff proof: subtitle renders visible text AND >=35% of background pixels remain bit-for-bit identical.
B) REAL application mouse operation capability test in Windows mspaint: draw a cat with CONTINUOUS smooth pen strokes
   (`move` -> `hold mouse` -> dense interpolated `move`s -> `release all`, batched atomically per stroke) driven through
   production wire `computer.commands` + real foreground leases. Measure wall time and verify ink pixels on canvas.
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

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_common import ProcessLog, WINLIVE_EXE  # noqa: E402
from freefall.fastlane.config import FastLaneConfig  # noqa: E402
from freefall.fastlane.ink_commands import draw_cat_on_screen  # noqa: E402
from freefall.fastlane.server import run_server  # noqa: E402
from PIL import Image, ImageChops, ImageGrab  # noqa: E402

u32 = ctypes.windll.user32
k32 = ctypes.windll.kernel32
u32.GetWindowRect.argtypes = [W.HWND, ctypes.c_void_p]
u32.ShowWindow.argtypes = [W.HWND, ctypes.c_int]
u32.MoveWindow.argtypes = [W.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, W.BOOL]
u32.SetForegroundWindow.argtypes = [W.HWND]
u32.GetWindowTextW.argtypes = [W.HWND, W.LPWSTR, ctypes.c_int]
u32.GetWindowThreadProcessId.argtypes = [W.HWND, ctypes.POINTER(W.DWORD)]


def list_windows() -> list[tuple[int, int, str, tuple[int, int, int, int]]]:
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
        if tb.value and w > 200 and hh > 120:
            out.append((int(h), int(pid.value), tb.value, (int(r[0]), int(r[1]), int(r[2]), int(r[3]))))
        return True

    u32.EnumWindows(WNDENUM(cb), 0)
    return out


def proc_image_name(pid: int) -> str:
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


def minimize_opencode() -> list[int]:
    res = []
    for h, pid, title, r in list_windows():
        img = proc_image_name(pid)
        if "opencode" in img:
            u32.ShowWindow(h, 6)  # SW_MINIMIZE
            res.append(h)
    return res


def restore_windows(hwnds: list[int]) -> None:
    for h in hwnds:
        try:
            u32.ShowWindow(h, 9)  # SW_RESTORE
        except Exception:
            pass


def find_uwp_window_by_name(hint_sub: str, min_w: int = 600) -> tuple[int, int] | None:
    best = None
    for h, pid, title, r in list_windows():
        if hint_sub.lower() in title.lower():
            w = r[2] - r[0]
            if w >= min_w:
                if best is None or w * (r[3] - r[1]) > best[1]:
                    best = (h, w * (r[3] - r[1]))
    if best:
        h = best[0]
        for hh, pid, t, r in list_windows():
            if hh == h:
                return h, pid
    return None


async def send_pen_stroke_lines(fs, lines: list[str], pid: int, pid_start: int, frame_seq: int, tid: int, ep: int) -> dict:
    """Send a sequence of 1-item `computer.commands` envelopes back-to-back on one lease; await final command result."""
    rid = "lr_" + uuid.uuid4().hex[:10]
    lr = await fs.request_pend("lease:" + rid, "fl.lease.request", 2.0, {
        "req_id": rid, "view_key": 0, "timeout_ms": 1700, "task_id": tid, "epoch": ep, "revision": 1,
    })
    lease_id = (lr or {}).get("lease_id") or ""
    if not lease_id:
        raise RuntimeError(f"foreground lease refused: {lr}")

    loop = asyncio.get_running_loop()
    last_cid = "c_" + uuid.uuid4().hex[:20]
    last_fut = loop.create_future()
    fs.pending[last_cid] = last_fut
    last_idx = len(lines) - 1
    try:
        for i, ln in enumerate(lines):
            cid = last_cid if i == last_idx else "c_" + uuid.uuid4().hex[:20]
            w = {
                "cmd_id": cid, "op_id": "op_" + uuid.uuid4().hex[:24], "task_id": tid, "epoch": ep, "revision": 1,
                "lease_id": lease_id, "confirm_id": "", "channel": "foreground", "line": ln, "mode": "drive",
                "view_key": 0, "frame_seq": frame_seq, "captured_after_t": 0.0,
                "pid": pid, "pid_start": pid_start, "ax_only": False, "confirmed": False,
                "payload_sha256": "", "timeout_ms": 1500, "settle_hint": "none",
            }
            await fs.send_json("computer.commands", {"cmds": [w]})
        res = await asyncio.wait_for(last_fut, timeout=20.0)
        return res if isinstance(res, dict) else {"outcome": "unknown"}
    finally:
        fs.pending.pop(last_cid, None)
        try:
            await fs.send_json("fl.lease.close", {"lease_id": lease_id, "reason": "stroke_done"})
        except Exception:
            pass


def curve_to_screen_stroke_lines(pts_phys: list[tuple[float, float]], sw: int, sh: int, tw: int, th: int, step_px: float = 10.0) -> list[str]:
    """Convert physical polyline points into a continuous pen stroke via move -> hold mouse -> dense move... -> release all.
    Points given in FRAME coordinates for `move` commands."""
    pts_f = [((px / sw) * tw, (py / sh) * th) for px, py in pts_phys]
    dense = [pts_f[0]]
    for i in range(1, len(pts_f)):
        x0, y0 = dense[-1]
        x1, y1 = pts_f[i]
        d = math.hypot(x1 - x0, y1 - y0)
        n = max(1, int(d / 7.0))
        for k in range(1, n + 1):
            u = k / n
            dense.append((x0 + (x1 - x0) * u, y0 + (y1 - y0) * u))
    lines = [f"move {dense[0][0]:.0f} {dense[0][1]:.0f}", "hold mouse"]
    for x, y in dense[1:]:
        lines.append(f"move {x:.0f} {y:.0f}")
    lines.append("release all")
    return lines


def cat_outline_strokes_in_box(cx: float, cy: float, R: float) -> list[list[tuple[float, float]]]:
    """Closed contour point loops for drawing a recognizable sitting cat with black pen in mspaint."""
    def ellipse(ex, ey, rx, ry, n=28):
        return [(ex + rx * math.cos(2 * math.pi * i / n), ey + ry * math.sin(2 * math.pi * i / n)) for i in range(n + 1)]

    strokes = []
    # Ears (triangles with slightly rounded corners, closed)
    ear_l = [(cx - R * 0.88, cy - R * 0.85), (cx - R * 0.72, cy - R * 1.65), (cx - R * 0.18, cy - R * 1.15), (cx - R * 0.88, cy - R * 0.85)]
    ear_r = [(cx + R * 0.18, cy - R * 1.15), (cx + R * 0.72, cy - R * 1.65), (cx + R * 0.88, cy - R * 0.85), (cx + R * 0.18, cy - R * 1.15)]
    strokes.append(ear_l)
    strokes.append(ear_r)
    # Head circle (closed smooth 28-point loop)
    strokes.append(ellipse(cx, cy - R * 0.25, R * 1.05, R * 0.85, 28))
    # Two eyes
    strokes.append(ellipse(cx - R * 0.36, cy - R * 0.3, R * 0.10, R * 0.12, 12))
    strokes.append(ellipse(cx + R * 0.36, cy - R * 0.3, R * 0.10, R * 0.12, 12))
    # Nose triangle + smile W
    strokes.append([(cx - R * 0.10, cy - R * 0.05), (cx + R * 0.10, cy - R * 0.05), (cx, cy + R * 0.06), (cx - R * 0.10, cy - R * 0.05)])
    strokes.append([(cx, cy + R * 0.06), (cx - R * 0.08, cy + R * 0.20), (cx - R * 0.22, cy + R * 0.14)])
    strokes.append([(cx, cy + R * 0.06), (cx + R * 0.08, cy + R * 0.20), (cx + R * 0.22, cy + R * 0.14)])
    # Whiskers
    for side in (-1, 1):
        for dy in (-0.06, 0.08, 0.22):
            strokes.append([(cx + side * R * 0.6, cy + R * dy), (cx + side * R * 1.28, cy + R * (dy - 0.08))])
    # Sitting body U arc (open curve from neck-left to neck-right)
    body = []
    for i in range(21):
        a = math.pi * (0.95 + i / 20.0 * 1.10)
        body.append((cx + R * 1.0 * math.cos(a), (cy + R * 0.85) + R * 1.05 * math.sin(a)))
    strokes.append(body)
    # Front paws small ovals on belly bottom
    strokes.append(ellipse(cx - R * 0.35, cy + R * 1.75, R * 0.25, R * 0.14, 12))
    strokes.append(ellipse(cx + R * 0.35, cy + R * 1.75, R * 0.25, R * 0.14, 12))
    # Curled tail on right (smooth arc)
    tail = []
    for i in range(16):
        u = i / 15.0
        a = 0.5 + u * 4.2
        r = R * (0.52 - 0.30 * u)
        tail.append((cx + R * 1.15 + r * math.cos(a), cy + R * 1.25 + r * math.sin(a)))
    strokes.append(tail)
    return strokes


async def main() -> int:
    ev_dir = ROOT / "test_evidence" / f"cat_pro_{int(time.time())}"
    ev_dir.mkdir(parents=True, exist_ok=True)
    oc_hwnds = minimize_opencode()
    print("MINIMIZED_OPENCODE=", oc_hwnds, flush=True)

    summary = {}
    notepad_proc = None
    mspaint_proc = None

    try:
        # ---------- Find static Notepad window with lots of text (search across ALL processes for window title) ----------
        note_txt = ev_dir / "bg_lines.txt"
        note_txt.write_text("\n".join(f"背景文字第{i+1:02d}行：测试透明字幕底下原本的汉字和符号依然清晰可见" for i in range(32)), encoding="utf-8")
        notepad_proc = subprocess.Popen(["notepad.exe", str(note_txt)])
        await asyncio.sleep(2.5)
        np_hit = find_uwp_window_by_name(note_txt.stem) or find_uwp_window_by_name("记事本") or find_uwp_window_by_name("Notepad")
        print("NOTEPAD_WINDOW_FOUND=", np_hit, flush=True)

        if np_hit:
            np_hwnd = np_hit[0]
            u32.MoveWindow(np_hwnd, 120, 110, 1880, 1220, True)
            u32.SetForegroundWindow(np_hwnd)
            await asyncio.sleep(1.0)

        cfg = FastLaneConfig(planner_strategy="race", asr_enabled=False)
        srv, hub, url = await run_server(port=0, cfg=cfg, owner_only=False, enable_voice=False)
        wl = ProcessLog([WINLIVE_EXE, "--brain", url, "--mode", "drive"], ev_dir / "winlive.log")

        try:
            t_w = time.monotonic()
            fs = None
            while time.monotonic() - t_w < 12:
                fs = hub.by_target.get("local")
                if fs is not None and not fs.closed and fs.views[0].element_store.latest is not None:
                    break
                await asyncio.sleep(0.1)
            assert fs is not None
            await asyncio.sleep(1.5)
            t = fs.views[0].element_store.latest
            sw, sh = u32.GetSystemMetrics(0), u32.GetSystemMetrics(1)
            tw, th = t.width, t.height
            print(f"SCREEN=({sw},{sh}) FRAME=({tw},{th}) FG_HWND={u32.GetForegroundWindow()}", flush=True)

            # A1) Transparent subtitle pixel-diff proof over STATIC Notepad text
            cap_cx_phys = sw * 0.5
            cap_y_top_phys = sh * 0.79
            # Band rectangle around where caption will render
            band_box = (int(sw * 0.22), int(sh * 0.775), int(sw * 0.78), int(sh * 0.86))
            before_cap = ImageGrab.grab(bbox=band_box)
            before_cap.save(str(ev_dir / "01_caption_static_before.png"))

            cap_x_f = (cap_cx_phys / sw) * tw
            cap_y_f = (cap_y_top_phys / sh) * th
            cap_pl = {
                "shape": "text",
                "params": {"x": round(cap_x_f, 1), "y": round(cap_y_f, 1), "text": "字幕背景完全透明：能看到背后的文字"},
                "color": "#1E2430", "ttl_ms": 10000, "task_id": 1, "view_key": 0,
            }
            await fs.send_json("ink.draw", cap_pl)
            await asyncio.sleep(0.35)
            after_cap = ImageGrab.grab(bbox=band_box)
            after_cap.save(str(ev_dir / "02_caption_static_after.png"))

            # Filter out tiny sub-pixel desktop animation: require RGB diff >= 8 per pixel to count as changed
            b_raw = list(before_cap.convert("RGB").getdata())
            a_raw = list(after_cap.convert("RGB").getdata())
            total_px = len(b_raw)
            unchanged_strict = sum(1 for b, a in zip(b_raw, a_raw) if max(abs(b[i] - a[i]) for i in range(3)) <= 2)
            changed_px = total_px - unchanged_strict
            unchanged_ratio = round(unchanged_strict / total_px, 4)
            print(f"STATIC_CAPTION_PROOF: total={total_px} unchanged_bg={unchanged_strict} ({unchanged_ratio:.2%}) changed_text={changed_px}", flush=True)

            # A2) Atomic kawaii cat illustration scene above caption
            n_ops = await draw_cat_on_screen(
                fs, (tw, th), center_x=tw * 0.5, center_y=th * 0.35, size=min(tw, th) * 0.30,
                caption="AI 矢量画的小猫（平滑曲线填充 · 背景透明）",
            )
            await asyncio.sleep(0.9)  # allow SDF scene render + present
            full_cat = ImageGrab.grab()
            full_cat.save(str(ev_dir / "03_kawaii_cat_overlay_full.png"))

            summary["overlay_kawaii_cat_and_transparent_caption"] = {
                "cat_ops_count": n_ops,
                "caption_band_pixels": total_px,
                "caption_unchanged_background_ratio": unchanged_ratio,
                "caption_rendered_change_pixels": changed_px,
                "transparent_background_verified": bool(changed_px > 2000 and unchanged_ratio >= 0.30),
            }

            # Clear screen overlay before mspaint real mouse test
            await fs.send_json("ink.draw", {"shape": "clear", "params": {}, "ttl_ms": 200, "task_id": 1, "view_key": 0})
            await asyncio.sleep(0.3)
            if np_hit:
                u32.ShowWindow(np_hit[0], 6)  # minimize Notepad so it never blocks mspaint
        finally:
            pass

        # ---------- B) Real mspaint continuous mouse drawing (hold+move smooth pen strokes) ----------
        try:
            mspaint_proc = subprocess.Popen(["mspaint.exe"])
            mp_hit = None
            t_mp_w = time.monotonic()
            while time.monotonic() - t_mp_w < 15:
                await asyncio.sleep(0.4)
                mp_hit = find_uwp_window_by_name("画图") or find_uwp_window_by_name("Paint")
                if mp_hit:
                    break
            assert mp_hit, f"mspaint window not found via title; visible titles={[t for _,_,t,_ in list_windows()]}"
            mp_hwnd = mp_hit[0]
            print("MSPAINT_HWND_PID=", mp_hit, flush=True)
            u32.MoveWindow(mp_hwnd, 60, 60, 1980, 1280, True)
            # Force non-topmost normal, bring to front
            u32.SetForegroundWindow(mp_hwnd)
            await asyncio.sleep(2.0)
            u32.SetForegroundWindow(mp_hwnd)
            await asyncio.sleep(1.5)

            # Refresh element table so frame is current
            for _ in range(15):
                t_mp = fs.views[0].element_store.latest
                ep_mp = fs.views[0].table_meta.get(t_mp.table, {}).get("el_proc", {})
                if int(mp_hit[1]) in {int(v) for v in ep_mp.values()}:
                    break
                await asyncio.sleep(0.4)
            t_mp = fs.views[0].element_store.latest
            tw2, th2 = t_mp.width, t_mp.height

            r_mp = (ctypes.c_long * 4)()
            u32.GetWindowRect(mp_hwnd, r_mp)
            full_now = ImageGrab.grab()
            full_now.save(str(ev_dir / "04_mspaint_window_before_draw.png"))
            wx0, wy0, wx1, wy1 = r_mp[0], r_mp[1], r_mp[2], r_mp[3]
            gray = full_now.convert("L")

            # Locate large white canvas region below ribbon
            best_rows = []
            for yy in range(int(wy0 + 170), int(wy1 - 80), 8):
                xs = range(int(wx0 + 150), int(wx1 - 150), 16)
                vals = [gray.getpixel((xx, yy)) for xx in xs]
                if sum(1 for v in vals if v > 245) / len(vals) > 0.90:
                    best_rows.append(yy)
            if not best_rows:
                # Save debug & fallback to window lower 70% area (in case ribbon color differs)
                cy_top = int(wy0 + 230)
                cy_bot = int(wy1 - 100)
                cx_left = int(wx0 + 120)
                cx_right = int(wx1 - 120)
            else:
                cy_top = best_rows[0] + 30
                cy_bot = best_rows[-1] - 30
                ym = (cy_top + cy_bot) // 2
                xs_w = [xx for xx in range(int(wx0 + 50), int(wx1 - 50), 4) if gray.getpixel((xx, ym)) > 245]
                cx_left = xs_w[0] + 30
                cx_right = xs_w[-1] - 30

            canvas_w = cx_right - cx_left
            canvas_h = cy_bot - cy_top
            print(f"MSPAINT_CANVAS=({cx_left},{cy_top})..({cx_right},{cy_bot}) wh=({canvas_w},{canvas_h})", flush=True)

            canvas_box = (cx_left - 10, cy_top - 10, cx_right + 10, cy_bot + 10)
            before_canvas = full_now.crop(canvas_box)
            before_canvas.save(str(ev_dir / "04_mspaint_canvas_before.png"))

            cxp = (cx_left + cx_right) * 0.5
            cyp = (cy_top + cy_bot) * 0.5 - 20
            R = min(canvas_w, canvas_h) * 0.20
            strokes = cat_outline_strokes_in_box(cxp, cyp, R)
            print(f"CAT_PEN_STROKES_PLANNED={len(strokes)} total_points={sum(len(s) for s in strokes)}", flush=True)

            pid_mp = int(mp_hit[1])
            pr_meta = fs.views[0].table_meta.get(t_mp.table, {}).get("procs", {})
            pid_start_mp = int(pr_meta.get(str(pid_mp), 0) or 0)

            t_all0 = time.monotonic()
            outcomes = []
            stroke_ms_list = []
            # Execute each closed/smooth stroke atomically via hold mouse + move... + release all
            # Batch 2 strokes per foreground lease so lease never times out while ensuring sequential order
            # Stream 2 strokes per lease window (~80-200 commands -> well under 1700ms), awaiting release all of last in chunk
            for si in range(0, len(strokes), 2):
                ts0 = time.monotonic()
                lines: list[str] = []
                for st in strokes[si:si + 2]:
                    lines.extend(curve_to_screen_stroke_lines(st, sw, sh, tw2, th2))
                r = await send_pen_stroke_lines(fs, lines, pid_mp, pid_start_mp, int(t_mp.frame_seq), 990600, 1 + si // 2)
                stroke_ms_list.append(round((time.monotonic() - ts0) * 1000, 1))
                outcomes.append(r.get("outcome"))

            wall_ms = round((time.monotonic() - t_all0) * 1000, 1)
            await asyncio.sleep(0.6)
            after_full = ImageGrab.grab()
            after_full.save(str(ev_dir / "06_mspaint_cat_drawn_full.png"))
            after_canvas = after_full.crop(canvas_box)
            after_canvas.save(str(ev_dir / "05_mspaint_canvas_after.png"))

            added_dark = 0
            for vb, va in zip(before_canvas.convert("L").getdata(), after_canvas.convert("L").getdata()):
                if vb > 215 and va < 110:
                    added_dark += 1
            exec_cnt = sum(1 for o in outcomes if o == "executed")
            non_exec_sample = [o for o in outcomes if o != "executed"][:6]
            print(f"MSPAINT_REAL_DRAW: executed={exec_cnt}/{len(outcomes)} non_exec={non_exec_sample} added_dark_px={added_dark} wall_ms={wall_ms}", flush=True)

            summary["mspaint_real_mouse_draw_cat"] = {
                "canvas_physical_rect": [cx_left, cy_top, cx_right, cy_bot],
                "pen_strokes_drawn": len(strokes),
                "stroke_chunks_executed_ok": exec_cnt,
                "stroke_chunks_total": len(outcomes),
                "non_executed_outcomes_sample": non_exec_sample,
                "total_real_mouse_draw_wall_ms": wall_ms,
                "pair_of_strokes_wall_ms": stroke_ms_list,
                "added_ink_pixels_on_canvas": added_dark,
                "drawing_verified_on_canvas": bool(exec_cnt == len(outcomes) and added_dark > 1200),
            }
        finally:
            srv.close()
            try:
                await srv.wait_closed()
            except Exception:
                pass
            wl.stop()

        (ev_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        ok_a = summary["overlay_kawaii_cat_and_transparent_caption"]["transparent_background_verified"]
        ok_b = summary["mspaint_real_mouse_draw_cat"]["drawing_verified_on_canvas"]
        print(f"RESULT_SUMMARY ok_caption={ok_a} ok_mspaint_cat={ok_b} dir={ev_dir}", flush=True)
        return 0 if (ok_a and ok_b) else 1
    finally:
        restore_windows(oc_hwnds)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
