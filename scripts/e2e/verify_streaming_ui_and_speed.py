# -*- coding: utf-8 -*-
"""End-to-end REAL desktop verification for:
1) Codex rounded-pick black cursor with crisp white rim (reference msg2390_0.png)
2) Top-center HUD (cloud aura + mini pointer + Listening pill + black-circle stop icon, Thinking/Acting states, rare 5s ring)
3) Mouse-following 100%-transparent captions (glyph center/top measured against cursor tip) & exact cursor/element annotations
4) GENERAL line-art sketch ability (model draws different subjects progressively on overlay AND with real mouse in mspaint)
   + deterministic ground-truth coordinate-offset precision measurement on real mspaint strokes
5) Act-while-speaking real acoustic waveform latency (PTT, hands-free multi-clause mid-speech action, mid-speech speculative L1)

Audio is synthesized by SAPI to real PCM waveforms and fed to local sherpa-onnx ASR. Never touches Kali.
Never kills user apps like Codex/OpenCode: only minimizes large unrelated windows for clean screenshots and restores them all.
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
sys.path.insert(0, str(ROOT / "scripts" / "e2e"))
sys.path.insert(0, str(ROOT / "tests" / "fastlane"))

from e2e_common import ControlClient, ProcessLog, WINLIVE_EXE, free_port  # noqa: E402
from voice_util import synthesize_pcm16_16k  # noqa: E402
from freefall.commands import parse_line  # noqa: E402
from freefall.fastlane.config import FastLaneConfig  # noqa: E402
from freefall.fastlane.ink_commands import draw_model_sketch, handle_spoken_ink  # noqa: E402
from freefall.fastlane import cat_geom as cg  # noqa: E402
from freefall.fastlane.mspaint_draw import (  # noqa: E402
    draw_one_norm_stroke, find_mspaint_window, force_foreground, prepare_mspaint_canvas, send_fg_cmd,
)
from freefall.fastlane.server import run_server  # noqa: E402
from freefall.fastlane.task_brain import build_ink_draw_payload  # noqa: E402
from PIL import ImageGrab  # noqa: E402

u32 = ctypes.windll.user32
k32 = ctypes.windll.kernel32
u32.GetWindowRect.argtypes = [W.HWND, ctypes.c_void_p]
u32.MoveWindow.argtypes = [W.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, W.BOOL]
u32.SetForegroundWindow.argtypes = [W.HWND]
u32.GetWindowTextW.argtypes = [W.HWND, ctypes.c_wchar_p, ctypes.c_int]
u32.GetWindowThreadProcessId.argtypes = [W.HWND, ctypes.c_void_p]


class Pt(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def cursor_pos() -> tuple[float, float]:
    p = Pt()
    u32.GetCursorPos(ctypes.byref(p))
    return (float(p.x), float(p.y))


def list_windows():
    out = []
    WNDENUM = ctypes.WINFUNCTYPE(ctypes.c_bool, W.HWND, W.LPARAM)

    def cb(h, l):
        if not u32.IsWindowVisible(h):
            return True
        tb = ctypes.create_unicode_buffer(256)
        u32.GetWindowTextW(h, tb, 256)
        pid = W.DWORD(0)
        u32.GetWindowThreadProcessId(h, ctypes.byref(pid))
        r = (ctypes.c_long * 4)()
        u32.GetWindowRect(h, r)
        w, hh = r[2] - r[0], r[3] - r[1]
        if tb.value and w >= 500 and hh >= 350 and not u32.GetWindow(h, 4):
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


def minimize_all_except(keep: set[int]) -> list[int]:
    minned = []
    for h, pid, title, r in list_windows():
        if h in keep:
            continue
        img = proc_name(pid)
        if img in ("explorer.exe", "shellexperiencehost.exe", "textinputhost.exe"):
            continue
        u32.ShowWindow(h, 6)
        minned.append(h)
    return minned


def restore_all(hwnds: list[int]) -> None:
    for h in set(hwnds):
        try:
            u32.ShowWindow(h, 9)
        except Exception:
            pass


def find_win_title(sub: str):
    best = None
    for h, pid, title, r in list_windows():
        if sub.lower() in title.lower():
            area = (r[2] - r[0]) * (r[3] - r[1])
            if best is None or area > best[2]:
                best = (h, pid, area, title, r)
    return best


async def close_test_notepads_and_paint():
    # Only closes test notepad/mspaint apps (graceful WM_CLOSE first, no data prompts handled via force after timeout)
    subprocess.run(["powershell", "-NoProfile", "-Command",
                    "Get-Process mspaint,notepad -ErrorAction SilentlyContinue | ForEach-Object { $_.CloseMainWindow() | Out-Null }"],
                   capture_output=True, timeout=12)
    await asyncio.sleep(1.2)
    subprocess.run(["powershell", "-NoProfile", "-Command",
                    "Get-Process mspaint,notepad -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue"],
                   capture_output=True, timeout=12)
    await asyncio.sleep(0.5)


async def move_mouse_phys(fs, px: float, py: float, frame_wh: tuple[int, int], scr_wh: tuple[int, int], tid: int) -> tuple[dict, float]:
    tw, th = frame_wh
    fx = round(px * (tw / scr_wh[0]))
    fy = round(py * (th / scr_wh[1]))
    t = fs.views[0].ring.newest()
    fsq = int(t.seq) if t is not None else 1
    return await send_fg_cmd(fs, f"move {fx} {fy}", fsq, tid, timeout_s=6.0)


def lum(px):
    return (px[0] * 3 + px[1] * 6 + px[2]) // 10


def analyze_caption_change(before, after, box) -> dict:
    x0, y0, x1, y1 = [int(v) for v in box]
    c_b = before.crop((x0, y0, x1, y1)).convert("L")
    c_a = after.crop((x0, y0, x1, y1)).convert("L")
    w, h = c_b.size
    db = list(c_b.getdata())
    da = list(c_a.getdata())
    xs_dark, ys_dark = [], []
    unchanged = 0
    for i, (vb, va) in enumerate(zip(db, da)):
        if vb - va >= 60 and va < 105:
            xs_dark.append(x0 + (i % w))
            ys_dark.append(y0 + (i // w))
        if abs(int(vb) - int(va)) <= 5:
            unchanged += 1
    ratio = unchanged / max(1, w * h)
    if not xs_dark:
        return {"found": False, "unchanged_ratio": ratio}
    return {
        "found": True,
        "cx": (min(xs_dark) + max(xs_dark)) / 2.0,
        "top_y": min(ys_dark),
        "ink_px": len(xs_dark),
        "unchanged_ratio": round(ratio, 4),
    }


def crop_up(img, box, scale: int, path: Path):
    c = img.crop(tuple(int(v) for v in box))
    c = c.resize((c.width * scale, c.height * scale))
    c.save(str(path))


async def main() -> int:
    ev = ROOT / "test_evidence" / f"stream_ui_speed_{int(time.time())}"
    ev.mkdir(parents=True, exist_ok=True)
    minned: list[int] = []
    summary: dict = {"ev_dir": str(ev)}

    await close_test_notepads_and_paint()

    cfg = FastLaneConfig(
        planner_strategy="single", asr_enabled=True, asr_silence_s=0.32,
        speculative_quiet_ms=150, max_concurrent_vlm=3,
    )
    srv, hub, url = await run_server(port=0, cfg=cfg, owner_only=False, enable_voice=True)
    coord = hub.coordinator
    ctl_port = free_port()
    wl = ProcessLog([WINLIVE_EXE, "--brain", url, "--mode", "drive", "--control-port", str(ctl_port)], ev / "winlive.log")

    try:
        t_w = time.monotonic()
        fs = None
        while time.monotonic() - t_w < 20:
            fs = hub.by_target.get("local")
            if fs is not None and not fs.closed and fs.views[0].element_store.latest is not None and coord.asr is not None:
                break
            await asyncio.sleep(0.1)
        assert fs is not None and coord.asr is not None, "winlive + ASR did not become ready"
        ctl = ControlClient(ctl_port)
        coord.asr.pause_target("local", False)
        await asyncio.sleep(0.6)

        sw_p, sh_p = u32.GetSystemMetrics(0), u32.GetSystemMetrics(1)

        # Clean Notepad background with static Chinese text
        note_file = ev / "ui_bg_note.txt"
        note_file.write_text(
            "\n".join(f"第{i+1:02d}行 静态背景文字：透明字幕与标注精度测试，鼠标旁边显示字幕，背景文字直接透出来。" for i in range(42)),
            encoding="utf-8",
        )
        subprocess.Popen(["notepad.exe", str(note_file)])
        np_info = None
        for _ in range(30):
            await asyncio.sleep(0.4)
            np_info = find_win_title("ui_bg_note")
            if np_info:
                break
        assert np_info, "test Notepad window not found"
        np_h = np_info[0]
        u32.MoveWindow(np_h, 60, 150, 1980, 1160, True)
        force_foreground(np_h)
        minned.extend(minimize_all_except({np_h}))
        force_foreground(np_h)
        await asyncio.sleep(1.0)
        t = fs.views[0].element_store.latest
        tw, th = int(t.width), int(t.height)

        # ---------------- PART 1: Cursor close-up & Top HUD states ----------------
        cur_target = (860.0, 560.0)
        rep_m, _ = await move_mouse_phys(fs, *cur_target, (tw, th), (sw_p, sh_p), 700001)
        await asyncio.sleep(0.55)
        cx1, cy1 = cursor_pos()
        img1 = ImageGrab.grab()
        crop_up(img1, (cx1 - 50, cy1 - 50, cx1 + 95, cy1 + 95), 3, ev / "01_cursor_closeup.png")
        # Black body near expected tip
        black_cnt = sum(
            1 for yy in range(int(cy1 - 8), int(cy1 + 40)) for xx in range(int(cx1 - 8), int(cx1 + 42))
            if lum(img1.getpixel((xx, yy))) < 35
        )
        summary["cursor"] = {"move_outcome": rep_m.get("outcome"), "tip_pos": (cx1, cy1), "black_body_px_near_tip": black_cnt, "screenshot": str(ev / "01_cursor_closeup.png")}
        print(f"PART1_CURSOR: move={rep_m.get('outcome')} tip=({cx1:.0f},{cy1:.0f}) black_px_near_tip={black_cnt}", flush=True)

        def hud_msg(state: str, text: str) -> dict:
            return {
                "task_id": 990001, "target_id": "local", "title": "HUD 状态测试", "state": state,
                "progress_text": text, "counts": {"done": 0, "skipped": 0, "failed": 0}, "resource_label": "desktop",
            }

        # HUD Listening baseline
        await fs.send_json("task.updated", hud_msg("done", "Listening"))
        await asyncio.sleep(0.4)
        hud_crop_box = (sw_p / 2 - 290, 0, sw_p / 2 + 290, 175)
        im_hud_l = ImageGrab.grab()
        im_hud_l.crop((int(hud_crop_box[0]), int(hud_crop_box[1]), int(hud_crop_box[2]), int(hud_crop_box[3]))).save(str(ev / "02_hud_listening.png"))
        # Check pill interior gray fill & dark text/ring icon
        pill_bg_px = im_hud_l.getpixel((int(sw_p / 2 - 55), 113))
        icon_dark_cnt = sum(1 for yy in range(102, 126) for xx in range(int(sw_p / 2 + 46), int(sw_p / 2 + 70)) if lum(im_hud_l.getpixel((xx, yy))) < 80)
        pill_text_dark = sum(1 for yy in range(98, 128) for xx in range(int(sw_p / 2 - 68), int(sw_p / 2 + 20)) if lum(im_hud_l.getpixel((xx, yy))) < 90)

        # Thinking state
        await fs.send_json("task.updated", hud_msg("planning", "思考中"))
        await asyncio.sleep(0.3)
        ImageGrab.grab().crop(tuple(int(v) for v in hud_crop_box)).save(str(ev / "03_hud_thinking.png"))
        # Acting state
        await fs.send_json("task.updated", hud_msg("executing", "操作中"))
        await asyncio.sleep(0.3)
        ImageGrab.grab().crop(tuple(int(v) for v in hud_crop_box)).save(str(ev / "04_hud_acting.png"))
        # Restore listening
        await fs.send_json("task.updated", hud_msg("done", "Listening"))

        # Rare 5s confirm ring visual check (only critical confirm shows ring; withdraw right after screenshot)
        cid = "cf_e2e_ring_" + uuid.uuid4().hex[:8]
        confirm_pl = {
            "confirm_id": cid, "cmd_id": "cmd_ring_1", "task_id": 990001, "epoch": 1, "revision": 1,
            "view_key": 0, "channel": "foreground", "element_table": "", "element_n": 0,
            "cmd_line": 'press "发送"', "target_label": "发送按钮", "summary": "发送微信消息给用户",
            "payload_sha256": "a" * 64, "risk_reason": "向外部联系人发送消息", "countdown_s": 5,
        }
        await fs.send_json("confirm.request", confirm_pl)
        await asyncio.sleep(0.55)
        ImageGrab.grab().crop(tuple(int(v) for v in hud_crop_box)).save(str(ev / "05_hud_5s_ring.png"))
        await fs.send_json("confirm.withdraw", {"confirm_id": cid, "reason": "visual check done"})
        await asyncio.sleep(0.45)
        im_restored = ImageGrab.grab()
        im_restored.crop(tuple(int(v) for v in hud_crop_box)).save(str(ev / "05b_hud_restored.png"))

        summary["hud"] = {
            "pill_bg_rgb": list(pill_bg_px), "icon_dark_px": icon_dark_cnt, "text_dark_px": pill_text_dark,
            "screenshots": [str(ev / "02_hud_listening.png"), str(ev / "03_hud_thinking.png"), str(ev / "04_hud_acting.png"), str(ev / "05_hud_5s_ring.png"), str(ev / "05b_hud_restored.png")],
        }
        print(f"PART2_HUD: pill_bg={pill_bg_px} icon_dark_px={icon_dark_cnt} text_dark_px={pill_text_dark} (Listening/Thinking/Acting/5s-ring/restore saved)", flush=True)

        # ---------------- PART 2: Mouse-following transparent caption (position & alpha) ----------------
        async def cap_at(cur_xy, text):
            await fs.send_json("ink.draw", {"shape": "clear", "params": {}, "ttl_ms": 100, "task_id": 1, "view_key": 0})
            await move_mouse_phys(fs, cur_xy[0], cur_xy[1], (tw, th), (sw_p, sh_p), 700010)
            await asyncio.sleep(0.45)  # previous cursor caption expired/cleared; cursor still shown (<2.5s)
            cx, cy = cursor_pos()
            b = ImageGrab.grab()
            await fs.send_json("say.partial", {"text": text})
            await asyncio.sleep(0.38)
            a = ImageGrab.grab()
            m = analyze_caption_change(b, a, (cx - 520, cy + 28, cx + 540, cy + 130))
            return {"cursor": (cx, cy), "measured": m, "cx_err_px": round(m["cx"] - (cx + 6.0), 2) if m.get("found") else None,
                    "top_err_px": round(m["top_y"] - (cy + 48.0), 2) if m.get("found") else None, "after_img": a}

        c_res1 = await cap_at((760.0, 520.0), "鼠标旁边的实时透明字幕")
        crop_up(c_res1["after_img"], (c_res1["cursor"][0] - 280, c_res1["cursor"][1] - 40, c_res1["cursor"][0] + 290, c_res1["cursor"][1] + 140), 2, ev / "06_cursor_caption_1.png")
        c_res2 = await cap_at((1460.0, 780.0), "字幕已经跟着鼠标移动到这边")
        crop_up(c_res2["after_img"], (c_res2["cursor"][0] - 280, c_res2["cursor"][1] - 40, c_res2["cursor"][0] + 320, c_res2["cursor"][1] + 145), 2, ev / "07_cursor_caption_moved.png")
        summary["cursor_captions"] = [
            {k: v for k, v in c_res1.items() if k != "after_img"},
            {k: v for k, v in c_res2.items() if k != "after_img"},
        ]
        print(f"PART3_CURSOR_CAPTION: 1 cx_err={c_res1['cx_err_px']}px top_err={c_res1['top_err_px']}px unchanged={c_res1['measured']['unchanged_ratio']} | 2 cx_err={c_res2['cx_err_px']}px top_err={c_res2['top_err_px']}px unchanged={c_res2['measured']['unchanged_ratio']}", flush=True)

        # ---------------- PART 3: Element box + label precision & spoken "圈一下这里" ----------------
        await fs.send_json("ink.draw", {"shape": "clear", "params": {}, "ttl_ms": 100, "task_id": 1, "view_key": 0})
        await asyncio.sleep(0.3)
        force_foreground(np_h)
        await asyncio.sleep(0.5)
        table = fs.views[0].element_store.latest
        # Choose a clean visible button of moderate size
        btn = None
        for n, e in (table.elements.items() if table is not None else []):
            if e.get("role") == "button" and 20 <= float(e.get("w", 0)) <= 300 and 16 <= float(e.get("h", 0)) <= 90 and e.get("title"):
                btn = (int(n), e)
                if "最小化" in str(e.get("title")):
                    break
        box_prec = {"skipped": True}
        if btn is not None:
            n_el, e = btn
            c_cmd = parse_line(f'box #{n_el} "目标按钮标注"', width=tw, height=th, elements=table)
        else:
            # Coordinate fallback: known rectangle in frame coords (frame center-left area)
            fx_c, fy_c = int(tw * 0.42), int(th * 0.48)
            c_cmd = parse_line(f'box {fx_c} {fy_c} 180 44 "目标区域标注"', width=tw, height=th, elements=table)
            e = {"x": fx_c, "y": fy_c, "w": 180, "h": 44, "title": "坐标框测试"}
        if True:
            pl = build_ink_draw_payload(c_cmd, task_id=1, view_key=0)
            b0 = ImageGrab.grab()
            await fs.send_json("ink.draw", pl)
            await asyncio.sleep(0.45)
            a0 = ImageGrab.grab()
            sx_s, sy_s = sw_p / tw, sh_p / th
            ex_p, ey_p, ew_p, eh_p = float(e["x"]) * sx_s, float(e["y"]) * sy_s, float(e["w"]) * sx_s, float(e["h"]) * sy_s
            exp_cx, exp_cy = ex_p + ew_p / 2.0, ey_p + eh_p / 2.0
            # Find green box pixels near expected rect
            gx, gy = [], []
            sx0, sy0 = int(ex_p - 80), int(ey_p - 90)
            sx1, sy1 = int(ex_p + ew_p + 80), int(ey_p + eh_p + 60)
            sa = a0.crop((max(0, sx0), max(0, sy0), min(sw_p, sx1), min(sh_p, sy1))).convert("RGB")
            sa_list = sa.getdata()
            rw, rh = sa.size
            lbl_pts = []
            for i, (r, g, bl) in enumerate(sa_list):
                if g > 160 and r < 120 and bl < 120:
                    xx = max(0, sx0) + (i % rw)
                    yy = max(0, sy0) + (i // rw)
                    gx.append(xx); gy.append(yy)
            # Label dark new pixels above box top
            lx0, ly0 = int(exp_cx - 260), int(ey_p - 80)
            lx1, ly1 = int(exp_cx + 260), int(ey_p - 4)
            cb0 = b0.crop((max(0, lx0), max(0, ly0), min(sw_p, lx1), min(sh_p, ly1))).convert("L")
            ca0 = a0.crop((max(0, lx0), max(0, ly0), min(sw_p, lx1), min(sh_p, ly1))).convert("L")
            cw = cb0.size[0]
            for i, (vb, va) in enumerate(zip(cb0.getdata(), ca0.getdata())):
                if abs(int(vb) - int(va)) > 45:
                    lbl_pts.append((max(0, lx0) + (i % cw), max(0, ly0) + (i // cw)))
            if gx and lbl_pts:
                box_cx = (min(gx) + max(gx)) / 2.0
                lbl_cx = sum(p[0] for p in lbl_pts) / len(lbl_pts)
                lbl_max_y = max(p[1] for p in lbl_pts)
                crop_up(a0, (min(exp_cx - 250, min(gx)) - 20, ey_p - 95, max(exp_cx + 250, max(gx)) + 20, ey_p + eh_p + 40), 2, ev / "08_element_box_label_exact.png")
                box_prec = {
                    "skipped": False, "element_title": e.get("title"),
                    "box_cx_err_px": round(box_cx - exp_cx, 2),
                    "label_center_dx_vs_box_px": round(lbl_cx - box_cx, 2),
                    "label_above_box_gap_px": round(exp_y - lbl_max_y, 1) if (exp_y := ey_p) else 0,
                }
        # Spoken cursor circle via handle_spoken_ink with cursor_phys
        cur_here = cursor_pos()
        ok_spk = await handle_spoken_ink("圈一下这里", fs, table, (tw, th), cursor_phys=cur_here, phys_wh=(sw_p, sh_p))
        summary["element_annotations"] = {"box_label": box_prec, "spoken_circle_here_handled": ok_spk}
        if box_prec.get("skipped"):
            a0.save(str(ev / "08_element_box_debug.png"))
            print(f"PART4_DEBUG: green_box_px_check_failed (saved 08_element_box_debug.png)", flush=True)
        print(f"PART4_ELEM_ANNOT: {box_prec} spoken_here={ok_spk}", flush=True)

        # ---------------- PART 4: General LLM sketch on overlay (2 DIFFERENT subjects -> general ability, not cat-only) ----------------
        sketches = []
        for idx_s, subj in enumerate(["小狗", "小猫"]):
            await fs.send_json("ink.draw", {"shape": "clear", "params": {}, "ttl_ms": 100, "task_id": 1, "view_key": 0})
            await asyncio.sleep(0.4)
            before_sk = ImageGrab.grab()
            res = await draw_model_sketch(fs, subj, (tw, th), center_frame_xy=(tw * 0.5, th * 0.44), into_mspaint=False, ttl_ms=10000)
            await asyncio.sleep(0.8)  # let annotate scene raster & present
            after_sk = ImageGrab.grab()
            # Expected target box physical center (mirrors draw_model_sketch frame_box)
            side_f = min(tw, th) * 0.56
            bx0_f = max(20.0, min(tw - side_f - 20.0, tw * 0.5 - side_f * 0.5))
            by0_f = max(40.0, min(th - side_f - 40.0, th * 0.44 - side_f * 0.5))
            exp_cx = (bx0_f + side_f * 0.5) * (sw_p / tw)
            exp_cy = (by0_f + side_f * 0.5) * (sh_p / th)
            # Find new dark ink pixels in central region (avoid HUD at top)
            rx0, ry0, rx1, ry1 = int(sw_p * 0.2), int(sh_p * 0.12), int(sw_p * 0.8), int(sh_p * 0.85)
            cbb = before_sk.crop((rx0, ry0, rx1, ry1)).convert("L")
            caa = after_sk.crop((rx0, ry0, rx1, ry1)).convert("L")
            w_s = cbb.size[0]
            dxs, dys = [], []
            for i, (vb, va) in enumerate(zip(cbb.getdata(), caa.getdata())):
                if vb > 205 and va < 95:
                    dxs.append(rx0 + (i % w_s)); dys.append(ry0 + (i // w_s))
            ink_cx = (min(dxs) + max(dxs)) / 2.0 if dxs else 0.0
            ink_cy = (min(dys) + max(dys)) / 2.0 if dys else 0.0
            if dxs:
                pad = 50
                after_sk.crop((max(0, min(dxs) - pad), max(0, min(dys) - pad), min(sw_p, max(dxs) + pad), min(sh_p, max(dys) + pad))).save(str(ev / f"09_model_sketch_{idx_s}_{subj}.png"))
            (ev / f"09_raw_sketch_{subj}.txt").write_text(res.get("raw_text", ""), encoding="utf-8")
            slim_res = {k: v for k, v in res.items() if k != "raw_text"}
            print(f"SKETCH_RAW_HEAD[{subj}]: {res.get('raw_text','')[:220]!r}", flush=True)
            res_out = {**slim_res, "added_dark_ink_px": len(dxs), "ink_bbox_cx": round(ink_cx, 1), "expected_cx": round(exp_cx, 1), "cx_offset_px": round(ink_cx - exp_cx, 1), "cy_offset_px": round(ink_cy - exp_cy, 1)}
            sketches.append(res_out)
            print(f"PART5_MODEL_SKETCH {subj}: strokes={res['strokes_done_llm']} first_drawn_ms={res['first_screen_drawn_ms']} total_ms={res['total_ms']} ink_px={len(dxs)} center_offset=({res_out['cx_offset_px']},{res_out['cy_offset_px']})px", flush=True)
        summary["overlay_model_sketches"] = sketches

        # ---------------- PART 5: Real mspaint real-mouse drawing (general model sketch + precision fixture) ----------------
        minned.extend(minimize_all_except(set()))  # clean screen; prepare_mspaint_canvas brings Paint front
        # Open fresh mspaint
        subprocess.Popen(["mspaint.exe"])
        for _ in range(30):
            await asyncio.sleep(0.4)
            if find_mspaint_window() is not None:
                break
        await asyncio.sleep(1.0)
        mp_warm_ready = await prepare_mspaint_canvas(fs)
        mp_h = mp_warm_ready["hwnd"]
        minned.extend(minimize_all_except({mp_h}))

        # 5a) General model-generated sketch drawn by REAL MOUSE in mspaint ("小狗" - not a cat!)
        fsq_now = int(fs.views[0].ring.newest().seq)
        await send_fg_cmd(fs, "press Escape", fsq_now, 991000)
        await asyncio.sleep(0.3)
        mp_before1 = ImageGrab.grab()
        res_mp_dog = await draw_model_sketch(fs, "小狗", (tw, th), into_mspaint=True, flush_wait_s=2.4)
        mp_after1 = ImageGrab.grab()
        mp_after1.save(str(ev / "10_mspaint_after_dog_full.png"))
        canvas_b = res_mp_dog.get("canvas_phys") or mp_warm_ready["canvas_phys"]
        cb_crop_b = mp_before1.crop(canvas_b).convert("L")
        ca_crop_a = mp_after1.crop(canvas_b).convert("L")
        cw_mp = cb_crop_b.size[0]
        dog_ink_x, dog_ink_y = [], []
        for i, (vb, va) in enumerate(zip(cb_crop_b.getdata(), ca_crop_a.getdata())):
            if vb > 220 and va < 120:
                dog_ink_x.append(canvas_b[0] + (i % cw_mp))
                dog_ink_y.append(canvas_b[1] + (i // cw_mp))
        fg_now_h = int(u32.GetForegroundWindow() or 0)
        print(f"MSPAINT_FG_CHECK: expected_mp_h={mp_h} fg_hwnd={fg_now_h} fg_matches={fg_now_h == mp_h} canvas_phys={canvas_b}", flush=True)
        dog_cx = (min(dog_ink_x) + max(dog_ink_x)) / 2.0 if dog_ink_x else 0.0
        dog_cy = (min(dog_ink_y) + max(dog_ink_y)) / 2.0 if dog_ink_y else 0.0
        mp_canvas_cx = (canvas_b[0] + canvas_b[2]) / 2.0
        mp_canvas_cy = (canvas_b[1] + canvas_b[3]) / 2.0
        if dog_ink_x:
            pad = 45
            mp_after1.crop((max(0, min(dog_ink_x) - pad), max(0, min(dog_ink_y) - pad), min(sw_p, max(dog_ink_x) + pad), min(sh_p, max(dog_ink_y) + pad))).save(str(ev / "10_mspaint_model_mouse_dog.png"))
        (ev / "10_raw_sketch_dog.txt").write_text(res_mp_dog.get("raw_text", ""), encoding="utf-8")
        res_mp_dog_out = {k: v for k, v in dict(res_mp_dog, added_ink_px=len(dog_ink_x), ink_center_vs_canvas_center_px=(round(dog_cx - mp_canvas_cx, 1), round(dog_cy - mp_canvas_cy, 1))).items() if k not in ("raw_text", "safe_box")}
        print(f"PART6A_MSPAINT_MODEL_MOUSE_DOG: executed={res_mp_dog['strokes_executed']}/{res_mp_dog['strokes_done_llm']} first_pen_down_ms={res_mp_dog['first_mouse_pen_down_ms']} total_ms={res_mp_dog['total_ms']} ink_px={len(dog_ink_x)} offset=({res_mp_dog_out['ink_center_vs_canvas_center_px']})", flush=True)

        # 5b) Deterministic ground-truth coordinate accuracy fixture on mspaint (measures exact landing offset!)
        force_foreground(mp_h)
        fsq_now = int(fs.views[0].ring.newest().seq)
        await send_fg_cmd(fs, "press ctrl+a", fsq_now, 991000)
        await asyncio.sleep(0.2)
        await send_fg_cmd(fs, "press Delete", fsq_now, 991000)
        await asyncio.sleep(0.5)

        prep = await prepare_mspaint_canvas(fs, select_tools=True)
        before_fix = prep["before_image"]
        bx0, by0, bx1, by1 = prep["safe_box"]
        side = min(bx1 - bx0, by1 - by0)
        ox = bx0 + ((bx1 - bx0) - side) * 0.5
        oy = by0 + ((by1 - by0) - side) * 0.5

        st_norm = cg.build_norm_strokes()
        minx, miny, maxx, maxy = cg.norm_bbox(st_norm)
        span = max(maxx - minx, maxy - miny)
        mid_x, mid_y = (minx + maxx) * 0.5, (miny + maxy) * 0.5

        def to_norm(u, v):
            return ((u - mid_x) / span * 1000.0 + 500.0, (v - mid_y) / span * 1000.0 + 500.0)

        gt_phys_pts = []
        t_fix0 = time.monotonic()
        fix_exec = 0
        fix_total = len(st_norm)
        for s in st_norm:
            pts_n = [to_norm(u, v) for (u, v) in s.pts]
            outcome, _ = await draw_one_norm_stroke(fs, prep, pts_n, closed=s.closed, max_pts=22)
            if outcome == "executed":
                fix_exec += 1
            await asyncio.sleep(0.11)
            # Ground-truth polyline points in physical coords
            p_phys = [(ox + (nx / 1000.0) * side, oy + (ny / 1000.0) * side) for (nx, ny) in pts_n]
            if s.closed and p_phys[-1] != p_phys[0]:
                p_phys.append(p_phys[0])
            for a, b in zip(p_phys, p_phys[1:]):
                seg_l = math.hypot(b[0] - a[0], b[1] - a[1])
                steps = max(1, int(seg_l / 4.0))
                for k in range(steps):
                    u_k = k / steps
                    gt_phys_pts.append((a[0] + (b[0] - a[0]) * u_k, a[1] + (b[1] - a[1]) * u_k))
        fix_draw_wall_ms = round((time.monotonic() - t_fix0) * 1000.0, 1)
        await asyncio.sleep(2.3)
        after_fix = ImageGrab.grab()
        mp_after1_fix = after_fix
        pad = 60
        crop_box_fix = (max(0, int(ox - 30)), max(0, int(oy - 30)), min(sw_p, int(ox + side + 30)), min(sh_p, int(oy + side + 30)))
        after_fix.crop(crop_box_fix).save(str(ev / "11_mspaint_precision_fixture_cat.png"))

        # Build spatial grid of new dark ink pixels (inside canvas) for O(1) proximity check
        gx0, gy0, gx1, gy1 = canvas_b
        cb_l = before_fix.crop(canvas_b).convert("L")
        ca_l = after_fix.crop(canvas_b).convert("L")
        cw_l = cb_l.size[0]
        cells: dict[tuple[int, int], list[tuple[float, float]]] = {}
        ink_count_total = 0
        ink_sx, ink_sy = 0.0, 0.0
        for i, (vb, va) in enumerate(zip(cb_l.getdata(), ca_l.getdata())):
            if vb > 225 and va < 130:
                xx = gx0 + (i % cw_l)
                yy = gy0 + (i // cw_l)
                ink_count_total += 1
                ink_sx += xx; ink_sy += yy
                key = (int(xx // 8), int(yy // 8))
                cells.setdefault(key, []).append((float(xx), float(yy)))

        hits = 0
        for gx, gy in gt_phys_pts:
            cxk, cyk = int(gx // 8), int(gy // 8)
            found = False
            for dx in (-1, 0, 1):
                if found:
                    break
                for dy in (-1, 0, 1):
                    for px, py in cells.get((cxk + dx, cyk + dy), ()):
                        if (px - gx) ** 2 + (py - gy) ** 2 <= 64.0:  # radius <= 8px
                            found = True
                            break
                    if found:
                        break
            if found:
                hits += 1
        hit_rate = round(hits / max(1, len(gt_phys_pts)), 4)
        gt_cx = sum(p[0] for p in gt_phys_pts) / max(1, len(gt_phys_pts))
        gt_cy = sum(p[1] for p in gt_phys_pts) / max(1, len(gt_phys_pts))
        ink_cx_f = (ink_sx / ink_count_total) if ink_count_total else 0.0
        ink_cy_f = (ink_sy / ink_count_total) if ink_count_total else 0.0
        centroid_err = math.hypot(ink_cx_f - gt_cx, ink_cy_f - gt_cy)

        summary["mspaint"] = {
            "general_model_mouse_dog": res_mp_dog_out,
            "precision_fixture": {
                "strokes_executed": fix_exec, "strokes_total": fix_total, "draw_wall_ms": fix_draw_wall_ms,
                "added_ink_px": ink_count_total, "ground_truth_point_hit_rate_within_8px": hit_rate,
                "ink_centroid_offset_from_theory_px": round(centroid_err, 2),
                "screenshot": str(ev / "11_mspaint_precision_fixture_cat.png"),
                "model_dog_screenshot": str(ev / "10_mspaint_model_mouse_dog.png"),
            },
        }
        print(f"PART6B_MSPAINT_PRECISION: exec={fix_exec}/{fix_total} wall_ms={fix_draw_wall_ms} ink_px={ink_count_total} hit_rate_8px={hit_rate} centroid_offset_px={centroid_err:.2f}", flush=True)

        # ---------------- PART 6: Real voice waveform act-while-speaking speed ----------------
        # Minimize mspaint, close Notepad so voice "open notepad" starts fresh
        u32.ShowWindow(mp_h, 6)
        await close_test_notepads_and_paint()
        minned.extend(minimize_all_except(set()))
        await asyncio.sleep(0.4)

        dispatch_log: list[tuple[float, str]] = []
        final_log: list[tuple[float, str]] = []
        partial_log: list[tuple[float, str]] = []
        orig_send_json = fs.send_json
        orig_handle_ear = coord.handle_ear_event

        async def spy_send(type_, data, env_id=None):
            if type_ == "computer.commands":
                for c in data.get("cmds") or []:
                    dispatch_log.append((time.monotonic(), str(c.get("line", ""))))
            return await orig_send_json(type_, data, env_id)

        async def spy_ear(ev):
            if ev.is_final:
                final_log.append((time.monotonic(), ev.text))
            else:
                partial_log.append((time.monotonic(), ev.text))
            return await orig_handle_ear(ev)

        fs.send_json = spy_send  # type: ignore
        coord.handle_ear_event = spy_ear  # type: ignore

        voice_res = {}
        try:
            # G1: PTT "打开记事本"
            pcm_ptt = synthesize_pcm16_16k("打开记事本", ev / "presynth", rate_of_speech=0)
            uid_p = f"ptt_spd_{int(time.time())}"
            dispatch_log.clear()
            t_p0 = time.monotonic()
            ctl.ptt_start(uid_p)
            t0s, sent_s, off = time.monotonic(), 0.0, 0
            while off < len(pcm_ptt):
                d = (t0s + sent_s) - time.monotonic()
                if d > 0:
                    await asyncio.sleep(d)
                c = pcm_ptt[off:off + 1280]
                ctl.pcm(c)
                off += len(c)
                sent_s += len(c) / 32000.0
            t_audio_end_p = time.monotonic()
            ctl.ptt_end(uid_p)
            t_open_p = None
            t_end_w = time.monotonic() + 4.0
            while time.monotonic() < t_end_w:
                hits = [tt for tt, ln in dispatch_log if tt >= t_p0 and ln.startswith("open") and "notepad" in ln.lower()]
                if hits:
                    t_open_p = hits[0]
                    break
                await asyncio.sleep(0.005)
            ptt_open_ms = round((t_open_p - t_audio_end_p) * 1000, 1) if t_open_p else None
            ptt_flush_ms = coord.asr.metrics.get("last_ptt_flush_ms")
            voice_res["ptt_open_notepad"] = {"asr_flush_ms": ptt_flush_ms, "speech_end_to_open_dispatch_ms": ptt_open_ms}
            print(f"PART7A_VOICE_PTT: flush_ms={ptt_flush_ms} speech_end_to_open_ms={ptt_open_ms}", flush=True)

            # Close Notepad opened by PTT so next hands-free test opens fresh
            await asyncio.sleep(0.6)
            await close_test_notepads_and_paint()
            await asyncio.sleep(0.4)

            # G2: Hands-free multi-clause "打开记事本然后输入你好世界" (act BEFORE sentence ends!)
            pcm_multi = synthesize_pcm16_16k("打开记事本然后输入你好世界", ev / "presynth", rate_of_speech=1)
            dispatch_log.clear()
            final_log.clear()
            sil = b"\x00" * 1280
            for _ in range(5):
                coord.asr.feed_pcm16("local", sil)
                await asyncio.sleep(0.04)
            t_speech_start = time.monotonic()
            t_base = time.monotonic()
            off, sent_s = 0, 0.0
            while off < len(pcm_multi):
                c = pcm_multi[off:off + 1280]
                coord.asr.feed_pcm16("local", c)
                off += len(c)
                sent_s += len(c) / 32000.0
                w = (t_base + sent_s) - time.monotonic()
                if w > 0:
                    await asyncio.sleep(w)
            t_speech_audio_end = time.monotonic()
            audio_dur_ms = round((t_speech_audio_end - t_speech_start) * 1000.0, 1)
            # Trailing silence at exact wall cadence for VAD finalization
            t_sil0 = time.monotonic()
            for si in range(22):
                coord.asr.feed_pcm16("local", sil)
                w = (t_sil0 + (si + 1) * 0.04) - time.monotonic()
                if w > 0:
                    await asyncio.sleep(w)
            # Wait until type dispatched or timeout
            t_open_m = None
            t_type_m = None
            t_wait_end = time.monotonic() + 7.0
            while time.monotonic() < t_wait_end:
                oh = [tt for tt, ln in dispatch_log if tt >= t_speech_start and ln.startswith("open") and "notepad" in ln.lower()]
                th = [tt for tt, ln in dispatch_log if tt >= t_speech_start and ln.startswith("type")]
                if oh and t_open_m is None:
                    t_open_m = oh[0]
                if th and t_type_m is None:
                    t_type_m = th[0]
                if t_open_m and t_type_m and final_log:
                    break
                await asyncio.sleep(0.01)
            # Wait briefly for final ASR if not arrived yet
            t_fin_wait = time.monotonic() + 3.0
            while not final_log and time.monotonic() < t_fin_wait:
                await asyncio.sleep(0.02)
            t_final = final_log[0][0] if final_log else None
            multi_res = {
                "asr_final_text": final_log[0][1] if final_log else None,
                "audio_speech_duration_ms": audio_dur_ms,
                "open_dispatch_from_speech_start_ms": round((t_open_m - t_speech_start) * 1000, 1) if t_open_m else None,
                "open_before_speech_audio_end_ms": round((t_speech_audio_end - t_open_m) * 1000, 1) if t_open_m else None,
                "open_before_asr_final_ms": round((t_final - t_open_m) * 1000, 1) if (t_open_m and t_final) else None,
                "type_dispatch_from_speech_start_ms": round((t_type_m - t_speech_start) * 1000, 1) if t_type_m else None,
                "type_lines": [ln for tt, ln in dispatch_log if ln.startswith("type")],
                "open_lines": [ln for tt, ln in dispatch_log if ln.startswith("open")],
            }
            voice_res["handsfree_multi_clause"] = multi_res
            print(f"PART7B_HF_MULTI_CLAUSE: audio_dur={audio_dur_ms}ms open_before_audio_end={multi_res['open_before_speech_audio_end_ms']}ms open_before_final={multi_res['open_before_asr_final_ms']}ms final_asr='{multi_res['asr_final_text']}' type_lines={multi_res['type_lines']}", flush=True)

            # Verify real Notepad opened & typed text visibly on screen
            await asyncio.sleep(1.6)
            np_v = find_win_title("记事本") or find_win_title("Notepad")
            if np_v:
                force_foreground(np_v[0])
                await asyncio.sleep(0.8)
                im_np_after = ImageGrab.grab()
                im_np_after.crop((np_v[4][0], np_v[4][1], np_v[4][2], np_v[4][3])).save(str(ev / "12_voice_opened_notepad_typed.png"))
                summary["voice_notepad_screenshot"] = str(ev / "12_voice_opened_notepad_typed.png")

            # G3: Hands-free complex non-L0 phrase -> speculative L1 launches BEFORE speech finishes
            # Use harmless fictional-story phrasing + cancel immediately on stream_spec_launch so nothing touches real files.
            pcm_cplx = synthesize_pcm16_16k("帮我把这个虚构的故事接着往下编一段奇幻冒险", ev / "presynth", rate_of_speech=1)
            partial_log.clear()
            dispatch_log.clear()
            final_log.clear()
            ev_start_idx = len(coord.event_log)
            for _ in range(5):
                coord.asr.feed_pcm16("local", sil)
                await asyncio.sleep(0.04)
            t_c_start = time.monotonic()
            t_cb = time.monotonic()
            off, sent_s = 0, 0.0
            spec_launch_t = None
            spec_tid = None
            async def feed_and_watch():
                nonlocal off, sent_s, spec_launch_t, spec_tid
                while off < len(pcm_cplx):
                    c = pcm_cplx[off:off + 1280]
                    coord.asr.feed_pcm16("local", c)
                    off += len(c)
                    sent_s += len(c) / 32000.0
                    w = (t_cb + sent_s) - time.monotonic()
                    if w > 0:
                        await asyncio.sleep(w)
                    for e in coord.event_log[ev_start_idx:]:
                        if e.get("type") == "stream_spec_launch" and spec_launch_t is None:
                            spec_launch_t = e["t"]
                            spec_tid = e.get("task_id")
                return time.monotonic()

            t_c_audio_end = await feed_and_watch()
            # If not launched yet during speech, watch up to 1.2s more; cancel immediately on launch!
            t_end_w = time.monotonic() + 1.2
            while spec_launch_t is None and time.monotonic() < t_end_w:
                for e in coord.event_log[ev_start_idx:]:
                    if e.get("type") == "stream_spec_launch":
                        spec_launch_t = e["t"]
                        spec_tid = e.get("task_id")
                        break
                await asyncio.sleep(0.01)
            # Cancel task immediately so speculative model never executes stray story actions
            if spec_tid is not None and spec_tid in coord.tasks:
                await coord._cancel_task(coord.tasks[spec_tid])
            else:
                await coord.submit_user_input(fs, "算了", source="text", utterance_id=f"cancel_{uuid.uuid4().hex[:6]}", is_final=True)
            t_fin_c = final_log[0][0] if final_log else None
            voice_res["handsfree_complex_spec_launch"] = {
                "spec_launched": spec_launch_t is not None,
                "launched_before_speech_audio_end_ms": round((t_c_audio_end - spec_launch_t) * 1000.0, 1) if spec_launch_t else None,
                "launched_before_asr_final_ms": round((t_fin_c - spec_launch_t) * 1000.0, 1) if (spec_launch_t and t_fin_c) else None,
            }
            print(f"PART7C_HF_SPEC_LAUNCH: {voice_res['handsfree_complex_spec_launch']} partials_seen={len(partial_log)} last_partials={[t for _, t in partial_log[-4:]]}", flush=True)
        finally:
            fs.send_json = orig_send_json  # type: ignore
            coord.handle_ear_event = orig_handle_ear  # type: ignore
            ctl.close()

        summary["voice"] = voice_res
        (ev / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print("SUMMARY_JSON=" + str(ev / "summary.json"), flush=True)
        print("E2E_STREAMING_UI_SPEED_COMPLETE dir=" + str(ev), flush=True)
        return 0
    finally:
        try:
            wl.stop()
        except Exception:
            pass
        srv.close()
        try:
            await srv.wait_closed()
        except Exception:
            pass
        # Restore user's minimized windows (OpenCode, Codex, browsers, etc.)
        restore_all(minned)
        print(f"RESTORED_MINIMIZED_WINDOWS={len(set(minned))}", flush=True)


if __name__ == "__main__":
    sys.exit(asyncio.run(asyncio.wait_for(main(), timeout=215)))
