# -*- coding: utf-8 -*-
"""LIVE VISIBLE DEMO on the user's real desktop (they can watch or press keys themselves):
Stage 1: Tiny 10s countdown ring next to cursor — NO text, NO modal dialog.
         Round A: Esc cancels (zero click). Round B: Ctrl+Enter / Enter approves (exactly one click).
Stage 2: Real Edge browser on real Bing — search restaurants, mid-flight REAL Chinese voice change,
         model writes comparison of real restaurant names into native demo window.
"""
from __future__ import annotations

import ctypes
import os

ctypes.windll.user32.SetProcessDPIAware()

import asyncio
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests" / "fastlane"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from voice_util import synthesize_pcm16_16k  # noqa: E402
from e2e_common import (  # noqa: E402
    ControlClient, FixtureApp, ProcessLog, WINLIVE_EXE, desktop_unlocked,
    find_confirm_dialog, free_port, inject_user_ctrl_enter, inject_user_key_real,
    uia_field_map, u32,
)
from freefall.commands import parse_line  # noqa: E402
from freefall.fastlane.config import FastLaneConfig  # noqa: E402
from freefall.fastlane.server import run_server  # noqa: E402
from freefall.fastlane.state import TaskContext  # noqa: E402
from PIL import ImageGrab  # noqa: E402

EDGE_EXE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"


def save_ring_shot(ev_dir: Path, tag: str, rect) -> None:
    ImageGrab.grab().save(str(ev_dir / f"{tag}_fullscreen.png"))
    x0, y0, x1, y1 = rect
    cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
    crop = ImageGrab.grab(bbox=(max(0, cx - 80), max(0, cy - 80), cx + 80, cy + 80))
    crop.resize((640, 640)).save(str(ev_dir / f"{tag}_zoom4x.png"))


async def stream_pcm_rt(ctl: ControlClient, pcm: bytes) -> None:
    bpf = 1280
    t0 = time.monotonic()
    sent_s = 0.0
    off = 0
    while off < len(pcm):
        due = t0 + sent_s
        d = due - time.monotonic()
        if d > 0:
            await asyncio.sleep(d)
        c = pcm[off:off + bpf]
        if not c:
            break
        ctl.pcm(c)
        off += len(c)
        sent_s += len(c) / 32000.0


async def main() -> int:
    ev_dir = ROOT / "test_evidence" / f"live_demo_{int(time.time())}"
    ev_dir.mkdir(parents=True, exist_ok=True)
    print(f"[DEMO] 证据目录: {ev_dir}", flush=True)
    if not desktop_unlocked():
        print("[DEMO] 桌面处于锁屏状态，无法演示", flush=True)
        return 2

    cfg = FastLaneConfig(planner_strategy="race", asr_enabled=True)
    srv, hub, url = await run_server(port=0, cfg=cfg, owner_only=False, enable_voice=True)
    coord = hub.coordinator

    fx_a = FixtureApp("现场演示窗", 60, 80, ev_dir, "DEMO_A")
    sw = u32.GetSystemMetrics(0)
    sh = u32.GetSystemMetrics(1)
    u32.MoveWindow.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_bool]
    u32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    u32.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    u32.MoveWindow(fx_a.hwnd, 60, 80, 560, 430, True)

    ctl_port = free_port()
    wl = ProcessLog([WINLIVE_EXE, "--brain", url, "--mode", "drive", "--control-port", str(ctl_port)], ev_dir / "winlive_demo.log")
    ctl = None

    summary = {}

    try:
        t_w = time.monotonic()
        fs = None
        while time.monotonic() - t_w < 15:
            fs = hub.by_target.get("local")
            if fs is not None and not fs.closed and fs.views[0].element_store.latest is not None and coord.asr is not None:
                break
            await asyncio.sleep(0.1)
        ctl = ControlClient(ctl_port)
        coord.asr.pause_target("local", False)
        fx_a.bring_front()
        await asyncio.sleep(1.2)

        latest = lambda: fs.views[0].element_store.latest

        def find_btn(label: str) -> int:
            for _ in range(20):
                t = latest()
                ep = fs.views[0].table_meta.get(t.table, {}).get("el_proc", {})
                for n, e in t.elements.items():
                    if ep.get(str(n)) == fx_a.pid and e.get("role") == "button" and e.get("title") == label:
                        return int(n)
                time.sleep(0.2)
            raise RuntimeError(f"button {label} not in AX table")

        async def press_via_gate(label: str):
            n = find_btn(label)
            t = latest()
            cmd = parse_line(f"press #{n}", width=t.width, height=t.height, elements=t)
            task = TaskContext(task_id=next(hub.task_ids), target_id="local", user_text=f"演示点击{label}", session=fs, view_key=0)
            task.l0_queue.put_nowait(cmd)
            t0 = time.monotonic()
            summary_b = await coord._run_l0_queue_batch(task, fs.views[0])
            return task, summary_b, time.monotonic() - t0

        print("\n========================================================", flush=True)
        print("[演示 1/2] 鼠标旁会出现 10 秒倒计时小圆圈（无文字、不弹窗、不抢焦点）", flush=True)
        print("          你可以自己按 Enter 允许、按 Esc 取消；不按的话 3.5 秒后自动按 Esc", flush=True)
        print("========================================================\n", flush=True)

        fg_before = int(u32.GetForegroundWindow() or 0)
        u32.SetCursorPos(330, 390)
        del_before = len([1 for _, l in fx_a.press_events(0) if "label=删除" in l])
        tk1 = asyncio.create_task(press_via_gate("删除"))
        t_wd = time.monotonic()
        d1 = None
        while time.monotonic() - t_wd < 6:
            d1 = find_confirm_dialog()
            if d1:
                break
            await asyncio.sleep(0.02)
        if d1:
            r = (ctypes.c_long * 4)()
            u32.GetWindowRect(d1[0], r)
            save_ring_shot(ev_dir, "ring1_esc", tuple(r))
        await asyncio.sleep(3.5)
        user_acted_1 = tk1.done()
        if not tk1.done():
            inject_user_key_real(0x1B)  # Esc cancel
        task1, sum1, dt1 = await asyncio.wait_for(tk1, timeout=8)
        await asyncio.sleep(0.3)
        del_after_esc = len([1 for _, l in fx_a.press_events(0) if "label=删除" in l])
        summary["ring1_esc_cancel"] = {
            "ring_shown": bool(d1), "user_acted_before_script": user_acted_1,
            "cancel_to_close_ms": round(dt1 * 1000, 1),
            "delete_clicked_count_delta": del_after_esc - del_before,
            "foreground_unchanged_while_ring": int(u32.GetForegroundWindow() or 0) == fg_before or user_acted_1,
        }
        print(f"[结果 1] {json.dumps(summary['ring1_esc_cancel'], ensure_ascii=False)}", flush=True)

        await asyncio.sleep(1.0)
        print("\n========================================================", flush=True)
        print("[演示 2/2] 再来一次 10 秒小圆圈 —— 3.5 秒后按 Ctrl+Enter 放行（也可直接按 Enter）", flush=True)
        print("========================================================\n", flush=True)

        fg_before2 = int(u32.GetForegroundWindow() or 0)
        u32.SetCursorPos(360, 400)
        del_before2 = len([1 for _, l in fx_a.press_events(0) if "label=删除" in l])
        tk2 = asyncio.create_task(press_via_gate("删除"))
        t_wd2 = time.monotonic()
        d2 = None
        while time.monotonic() - t_wd2 < 6:
            d2 = find_confirm_dialog()
            if d2:
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(1.2)
        if d2:
            r = (ctypes.c_long * 4)()
            u32.GetWindowRect(d2[0], r)
            save_ring_shot(ev_dir, "ring2_allow", tuple(r))
        await asyncio.sleep(2.3)
        user_acted_2 = tk2.done()
        if not tk2.done():
            inject_user_ctrl_enter()
        task2, sum2, dt2 = await asyncio.wait_for(tk2, timeout=8)
        await asyncio.sleep(0.4)
        del_lines = [l for t_ev, l in fx_a.press_events(0) if l.startswith(f"[") and "label=删除" in l]
        del_after_allow = len([1 for _, l in fx_a.press_events(0) if "label=删除" in l])
        summary["ring2_enter_allow"] = {
            "ring_shown": bool(d2), "user_acted_before_script": user_acted_2,
            "total_round_time_s": round(dt2, 3),
            "delete_clicked_count_delta": del_after_allow - del_before2,
            "foreground_unchanged_while_ring": int(u32.GetForegroundWindow() or 0) == fg_before2,
        }
        print(f"[结果 2] {json.dumps(summary['ring2_enter_allow'], ensure_ascii=False)}", flush=True)

        # ================================================================= Stage 2: REAL browser Bing search + voice change
        print("\n========================================================", flush=True)
        print("[演示 3] 打开真实 Edge 浏览器上 Bing 搜饭店，中途用真实中文语音改口换地方/菜系", flush=True)
        print("========================================================\n", flush=True)

        # Shrink/move demo window to bottom strip so Bing page is large and demo window still visible
        u32.SetWindowPos(fx_a.hwnd, None, 20, max(700, sh - 280), 860, 260, 0x0010)  # NOACTIVATE
        u32.MoveWindow(fx_a.hwnd, 20, max(700, sh - 280), 860, 260, True)

        profile_dir = tempfile.mkdtemp(prefix="fastlane_demo_edge_")
        profile_tag = Path(profile_dir).name
        subprocess.Popen([
            EDGE_EXE,
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-features=msEdgeSidebarV2",
            "--force-renderer-accessibility",
            f"--window-position=20,20",
            f"--window-size={min(sw - 40, 1680)},{int(sh * 0.68)}",
            "https://www.bing.com/",
        ])

        # Give Edge a few seconds to load Bing, bring to front
        await asyncio.sleep(4.5)
        code = (
            "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | "
            f"Where-Object {{ $_.CommandLine -like '*{profile_tag}*' }} | "
            "Select-Object -ExpandProperty ProcessId"
        )
        r = subprocess.run(["powershell", "-NoProfile", "-Command", code], capture_output=True, text=True, timeout=15)
        epids = [int(x) for x in (r.stdout or "").split() if x.strip().isdigit()]
        h_edge = 0
        from e2e_common import find_top_windows

        for pid in epids:
            for (h, p, t) in find_top_windows(pid=pid):
                if t:
                    h_edge = h
                    break
            if h_edge:
                break
        if h_edge:
            u32.SetForegroundWindow(h_edge)
        await asyncio.sleep(2.0)
        ImageGrab.grab().save(str(ev_dir / "browser_00_bing_loaded.png"))

        # Auto-approve benign confirm rings during browser phase after 0.6s (so demo never stalls)
        auto_c = {"stop": False, "log": []}

        async def auto_confirm_loop():
            seen = set()
            while not auto_c["stop"]:
                try:
                    for cid in list(hub.confirm_broker.user_pending.keys()):
                        if cid in seen:
                            continue
                        seen.add(cid)
                        await asyncio.sleep(0.65)
                        if cid in hub.confirm_broker.user_pending and find_confirm_dialog():
                            inject_user_ctrl_enter()
                            auto_c["log"].append({"cid": cid, "t": time.time()})
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
                await asyncio.sleep(0.1)

        act = asyncio.create_task(auto_confirm_loop())

        t_b0 = time.monotonic()
        initial_task = (
            f"在当前打开的 Edge 浏览器必应(Bing)搜索框里输入“北京三里屯附近的饭店”并搜索（或回车），"
            f"等真实搜索结果加载出来后，从页面上真实出现的饭店里挑 2 到 3 家名字，"
            f"写到屏幕下方窗口“现场演示窗”（pid={fx_a.pid}）的“备注”输入框里，店名用中文分号隔开。不要关闭浏览器。"
        )
        task_b, _ = await coord.submit_user_input(fs, initial_task, source="text", utterance_id=f"live_b_{int(time.time())}", is_final=True, view_key=0)
        await asyncio.sleep(9.0)
        ImageGrab.grab().save(str(ev_dir / "browser_01_during_initial_search.png"))

        # Real voice change waveform via PTT (100% audio, zero text injection)
        rev_phrase = "改搜广州天河的火锅店"
        pcm_v = synthesize_pcm16_16k(rev_phrase, ev_dir / "presynth", rate_of_speech=0)
        uid_v = f"demo_ptt_{int(time.time())}"
        ctl.ptt_start(uid_v)
        await stream_pcm_rt(ctl, pcm_v)
        ctl.ptt_end(uid_v)
        print(f"[语音改口已播放] “{rev_phrase}”（真实声波流送入本地 ASR）", flush=True)

        # Watch live for up to 95s, saving snapshots every 12s and printing field updates
        t_end_watch = time.monotonic() + 95
        snap_idx = 2
        last_note = ""
        last_print = 0.0
        final_note = ""
        while time.monotonic() < t_end_watch:
            note = (await asyncio.to_thread(uia_field_map, fx_a.pid)).get("备注") or ""
            if note and note != last_note:
                print(f"[现场演示窗·备注 实时更新] {note}", flush=True)
                last_note = note
                final_note = note
            if time.monotonic() - last_print > 12:
                last_print = time.monotonic()
                ImageGrab.grab().save(str(ev_dir / f"browser_{snap_idx:02d}_live.png"))
                snap_idx += 1
            # Check current Edge window title
            r2 = subprocess.run(["powershell", "-NoProfile", "-Command", code], capture_output=True, text=True, timeout=15)
            ep2 = [int(x) for x in (r2.stdout or "").split() if x.strip().isdigit()]
            titles = []
            for pid in ep2:
                for (h, p, t) in find_top_windows(pid=pid):
                    if t:
                        titles.append(t)
            if final_note and any("火锅" in tt or "天河" in tt for tt in titles):
                # Give model a couple extra seconds to finish writing comparison cleanly
                await asyncio.sleep(2.0)
                final_note = (await asyncio.to_thread(uia_field_map, fx_a.pid)).get("备注") or final_note
                break
            await asyncio.sleep(2.0)

        ImageGrab.grab().save(str(ev_dir / "browser_final_result.png"))
        summary["browser_live"] = {
            "voice_phrase": rev_phrase,
            "comparison_written_in_demo_window_备注": final_note or last_note,
            "auto_confirm_rings_during_browser": len(auto_c["log"]),
            "wall_s_since_browser_task_start": round(time.monotonic() - t_b0, 1),
        }
        print(f"[浏览器演示结果] {json.dumps(summary['browser_live'], ensure_ascii=False)}", flush=True)
        auto_c["stop"] = True
        act.cancel()

        (ev_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n[DEMO DONE] 演示完成！浏览器保持打开供你查看。证据与截图都在:\n{ev_dir}", flush=True)
        return 0
    except Exception as e:
        import traceback

        traceback.print_exc()
        print(f"[DEMO ERROR] {type(e).__name__}: {e}", flush=True)
        return 1
    finally:
        if ctl is not None:
            ctl.close()
        wl.stop()
        try:
            await coord.stop()
            srv.close()
            await srv.wait_closed()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
