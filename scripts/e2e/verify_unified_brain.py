# -*- coding: utf-8 -*-
"""Live E2E on controlled 8770 for unified brain:
1) '帮我标注一下输入框在哪里' -> local role match draws green box around real input, subtitle direction, no '没有找到唯一目标'
2) Visual non-UI target ('橙色笑脸图案') on own temporary canvas window -> VLM vision finds it on screenshot & draws box near it
3) Natural non-template command '在备注框里写上今天很开心' -> unified planner ACTUALLY fills the field (action aligned with words)
"""
from __future__ import annotations

import ctypes
import json
import subprocess
import sys
import time
import tkinter as tk
from ctypes import wintypes
from pathlib import Path

u32 = ctypes.windll.user32
u32.SetProcessDPIAware()
try:
    ctypes.windll.winmm.timeBeginPeriod(1)
except Exception:
    pass

sys.path.insert(0, str(Path(__file__).resolve().parent))
from e2e_common import ControlClient, FixtureApp, find_top_windows, focus_child_control, synth_zh_wav, uia_field_map
from PIL import ImageGrab

ROOT = Path(__file__).resolve().parents[2]


def rect(hwnd):
    r = wintypes.RECT()
    u32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(r))
    return (r.left, r.top, r.right, r.bottom)


def count_rgb(img, rgb, tol=55):
    px = img.convert("RGB").tobytes()
    n = 0
    r0, g0, b0 = rgb
    for i in range(0, len(px), 3):
        if abs(px[i] - r0) <= tol and abs(px[i + 1] - g0) <= tol and abs(px[i + 2] - b0) <= tol:
            n += 1
    return n


def read_events_from(vlog: Path, offset: int) -> list[dict]:
    with open(vlog, "rb") as f:
        f.seek(offset)
        chunk = f.read().decode("utf-8", errors="replace")
    out = []
    for ln in chunk.splitlines():
        try:
            out.append(json.loads(ln))
        except Exception:
            pass
    return out


def feed_pcm(pcm: bytes, trailing_sil_s: float = 1.8) -> float:
    full = (b"\x00\x00" * int(0.2 * 16000)) + pcm + (b"\x00\x00" * int(trailing_sil_s * 16000))
    ctl = ControlClient(18770, timeout=8.0)
    t0, ss, off = time.monotonic(), 0.0, 0
    try:
        while off < len(full):
            d = (t0 + ss) - time.monotonic()
            if d > 0:
                time.sleep(d)
            c = full[off:off + 1280]
            ctl.pcm(c)
            off += len(c)
            ss += len(c) / 32000.0
        return time.monotonic()
    finally:
        ctl.close()


def main():
    out = ROOT / "test_evidence" / f"unified_brain_{int(time.time())}"
    out.mkdir(parents=True, exist_ok=True)
    vlog = sorted((ROOT / "logs").glob("voice_live_*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[0]
    wl_logs = sorted((ROOT / "logs").glob("winlive_live_*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    wl_log = wl_logs[0]
    wl_mark = wl_log.stat().st_size

    phrases = [
        "帮我标注一下输入框在哪里",
        "帮我找出橙色笑脸图案并标注一下",
        "在备注框里写上今天很开心",
    ]
    pre = {i: synth_zh_wav(p, out / f"p{i}.wav")[0] for i, p in enumerate(phrases)}

    report = {"evidence": str(out), "results": []}
    fixture = FixtureApp("统一视觉大脑验收窗口", 160, 200, out, "ub")

    # Temporary own tkinter canvas window with a bright orange smiley drawn at known position for visual model test
    root_win = tk.Tk()
    root_win.title("笑脸测试画板")
    root_win.geometry("520x420+1100+480")
    root_win.configure(bg="white")
    cv = tk.Canvas(root_win, width=520, height=420, bg="white", highlightthickness=0)
    cv.pack()
    # Draw orange circle + smiley face at fixed canvas coords (cx=350, cy=210, r=70)
    cx_c, cy_c, rr = 350, 210, 70
    cv.create_oval(cx_c - rr, cy_c - rr, cx_c + rr, cy_c + rr, fill="#FF7A00", outline="#D95F00", width=4)
    cv.create_oval(cx_c - 32, cy_c - 24, cx_c - 12, cy_c - 4, fill="#222222", outline="")
    cv.create_oval(cx_c + 12, cy_c - 24, cx_c + 32, cy_c - 4, fill="#222222", outline="")
    cv.create_arc(cx_c - 38, cy_c - 18, cx_c + 38, cy_c + 46, start=200, extent=140, style="arc", width=6, outline="#222222")
    root_win.update()

    try:
        # ---- T1: 帮我标注一下输入框在哪里 (with fixture front) ----
        fixture.bring_front()
        focus_child_control(fixture.hwnd, 1)
        fixture.bring_front()
        time.sleep(0.6)
        mark1 = vlog.stat().st_size
        t_end1 = feed_pcm(pre[0])
        t1_done = None
        for _ in range(100):
            evs1 = read_events_from(vlog, mark1)
            if any(d.get("type") == "visual_locate" for d in evs1):
                t1_done = time.monotonic()
                break
            time.sleep(0.1)
        time.sleep(0.5)
        evs1 = read_events_from(vlog, mark1)
        edits = [u32.GetDlgItem(fixture.hwnd, cid) for cid in (1, 4)]
        # Measure green border pixels near any edit box on fixture (choose first edit HWND rect)
        green_found = 0
        for eh in edits:
            if not eh:
                continue
            l, t, r, b = rect(int(eh))
            im = ImageGrab.grab((l - 20, t - 20, r + 20, b + 20), include_layered_windows=True)
            green_found = max(green_found, count_rgb(im, (34, 197, 94)))
        loc_shot = out / "t1_locate_inputbox.png"
        l1, t1_, r1, b1 = rect(fixture.hwnd)
        ImageGrab.grab((max(0, l1 - 60), max(0, t1_ - 40), r1 + 120, b1 + 80), include_layered_windows=True).save(loc_shot)
        new_wl1 = wl_log.read_text(encoding="utf-8", errors="replace")
        with open(wl_log, "rb") as f:
            f.seek(wl_mark)
            wl_chunk1 = f.read().decode("utf-8", errors="replace")
        bad_clarify1 = "没有找到唯一目标" in wl_chunk1
        pt1 = sum(1 for d in evs1 if d.get("type") == "planner_turn")
        ok1 = t1_done is not None and green_found > 40 and not bad_clarify1 and pt1 == 0
        report["results"].append({
            "name": "t1_locate_inputbox_where", "ok": ok1, "green_px_near_input": green_found,
            "no_canned_not_found": not bad_clarify1, "planner_turns": pt1,
            "locate_ms_after_speech_end": round((t1_done - t_end1) * 1000, 1) if t1_done else None,
        })
        print("T1:", report["results"][-1], flush=True)

        # Clear marks cleanly via say? Use control message or direct ink.draw clear through... fixture front, speak 清除标注 is extra; leave marks, VLM can ignore green box or we move window on top so canvas clean
        # ---- T2: Visual target ('橙色笑脸图案') on our own tkinter canvas ----
        root_win.lift()
        root_win.focus_force()
        time.sleep(0.8)
        # Get screen rect of canvas window client area
        hwnd_cv = int(root_win.winfo_id())
        # Calculate approximate canvas screen rect via root_win.winfo_rootx/y
        rx, ry = root_win.winfo_rootx(), root_win.winfo_rooty()
        # Convert tk logical coords to physical (tk process is DPI-aware? SetProcessDPIAware called above -> tk scales? Check scale)
        # Use client area mapping via ClientToScreen on the Tk window for exact physical coordinates:
        class PT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
        pt = PT(int(root_win.winfo_rootx() / u32.GetDpiForWindow(wintypes.HWND(hwnd_cv)) * 96) if u32.GetDpiForWindow(wintypes.HWND(hwnd_cv)) else int(root_win.winfo_rootx()), 0)
        # Safer: use root_win.winfo_rootx() in physical if process DPI-aware (tk uses physical when process DPI-aware)
        fx0, fy0 = float(root_win.winfo_rootx()), float(root_win.winfo_rooty())
        sm_cx = float(u32.GetSystemMetrics(0))
        scale_est = sm_cx / root_win.winfo_screenwidth()
        sx_c = fx0 * scale_est + (cx_c * (root_win.winfo_width() / 520.0)) * scale_est
        sy_c = fy0 * scale_est + (cy_c * (root_win.winfo_height() / 420.0)) * scale_est
        face_box_phys = (sx_c - 100 * scale_est, sy_c - 100 * scale_est, sx_c + 100 * scale_est, sy_c + 100 * scale_est)

        mark2 = vlog.stat().st_size
        wl_mark2 = wl_log.stat().st_size
        t_end2 = feed_pcm(pre[1])
        t2_done = None
        for _ in range(240):
            evs2 = read_events_from(vlog, mark2)
            if any(d.get("type") == "visual_locate" for d in evs2):
                t2_done = time.monotonic()
                break
            time.sleep(0.1)
        time.sleep(0.4)
        evs2 = read_events_from(vlog, mark2)
        im_face = ImageGrab.grab((int(face_box_phys[0] - 30), int(face_box_phys[1] - 30), int(face_box_phys[2] + 30), int(face_box_phys[3] + 30)), include_layered_windows=True)
        im_face.save(out / "t2_vlm_face_region.png")
        # Also wider area check for green rect drawn by VLM
        im_wide = ImageGrab.grab((int(face_box_phys[0] - 260), int(face_box_phys[1] - 260), int(face_box_phys[2] + 260), int(face_box_phys[3] + 260)), include_layered_windows=True)
        im_wide.save(out / "t2_vlm_face_wide.png")
        green_near_face = count_rgb(im_face, (34, 197, 94))
        green_wide = count_rgb(im_wide, (34, 197, 94))
        pt2 = sum(1 for d in evs2 if d.get("type") == "planner_turn")
        with open(wl_log, "rb") as f:
            f.seek(wl_mark2)
            wl_chunk2 = f.read().decode("utf-8", errors="replace")
        ok2 = t2_done is not None and green_wide > 40 and "没有找到唯一目标" not in wl_chunk2 and pt2 == 0
        report["results"].append({
            "name": "t2_vlm_visual_smiley", "ok": ok2, "green_px_on_face": green_near_face, "green_px_nearby": green_wide,
            "vlm_locate_ms": round((t2_done - t_end2) * 1000, 1) if t2_done else None, "planner_turns": pt2,
        })
        print("T2:", report["results"][-1], flush=True)

        # ---- T3: Natural non-template action '在备注框里写上今天很开心' -> unified planner really types it ----
        fixture.bring_front()
        focus_child_control(fixture.hwnd, 4)
        fixture.bring_front()
        time.sleep(0.6)
        # Reset 备注 field to empty first via clear
        uia_field_map(fixture.pid, clear=True)
        time.sleep(0.3)
        mark3 = vlog.stat().st_size
        feed_pcm(pre[2], trailing_sil_s=2.0)
        field_got = ""
        for _ in range(120):
            m = uia_field_map(fixture.pid)
            field_got = m.get("备注", "")
            if "开心" in field_got:
                break
            time.sleep(0.4)
        evs3 = read_events_from(vlog, mark3)
        finals3 = [d.get("text") for d in evs3 if d.get("type") == "asr_final"]
        ok3 = "开心" in field_got
        report["results"].append({
            "name": "t3_unified_planner_real_action", "ok": ok3, "asr_finals": finals3, "field_value_after": field_got,
        })
        print("T3:", report["results"][-1], flush=True)

        report["all_ok"] = all(r["ok"] for r in report["results"])
        (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print("UNIFIED_ALL_OK:", report["all_ok"], "Evidence:", out, flush=True)
        if not report["all_ok"]:
            raise SystemExit(2)
    finally:
        try:
            root_win.destroy()
        except Exception:
            pass
        fixture.stop()


if __name__ == "__main__":
    main()
