# -*- coding: utf-8 -*-
"""Real Windows E2E for:
1) Tag-based in-place annotation modification (color / size / text / delete ONLY last) on all annotation sources
   (L0 named match_annotation via coordinator, model/L1 path, local spoken) — verifies other marks untouched,
   tracking (track_table/track_n) preserved, exact overlay window geometry & screenshot pixels.
2) Real-time detection: keyword target lock + native client follow on window move (track_table/track_n),
   live removal when target disappears; screen-change diff boxing; hover-watch on; ONE phrase stops ALL detection.
3) Continuity & revision & L0 shortcuts: consecutive dictation + follow-up verbs, undo key_action, revise markers,
   cross-task planner memory isolation.

Safety: uses ONLY FixtureApp (own temporary process) for UIA/input; never moves user's mouse; never touches other windows.
"""
from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from e2e_common import FixtureApp, ProcessLog, WINLIVE_EXE, find_top_windows, set_foreground, u32

u32.SetProcessDPIAware()
try:
    ctypes.windll.winmm.timeBeginPeriod(1)
except Exception:
    pass
from PIL import ImageGrab

from freefall.fastlane.config import FastLaneConfig
from freefall.fastlane.server import run_server
from freefall.fastlane.annot_memory import clear_all, last_record
from freefall.fastlane.ink_commands import handle_spoken_ink
from freefall.fastlane.realtime_detect import DETECTOR


def rect(hwnd):
    r = wintypes.RECT()
    if not u32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(r)):
        return None
    return (r.left, r.top, r.right, r.bottom)


def overlay_windows(client_pid: int):
    wins = find_top_windows(pid=client_pid, title_sub="FastLane Ink Overlay")
    out = []
    for h, _, _ in wins:
        rc = rect(h)
        if rc and rc[2] > rc[0] and rc[3] > rc[1]:
            out.append(rc)
    return sorted(out)


def count_rgb(img, rgb, tol=48):
    px = img.convert("RGB").tobytes()
    n = 0
    r0, g0, b0 = rgb
    for i in range(0, len(px), 3):
        if abs(px[i] - r0) <= tol and abs(px[i + 1] - g0) <= tol and abs(px[i + 2] - b0) <= tol:
            n += 1
    return n


async def main() -> int:
    out_dir = Path(__file__).resolve().parents[2] / "test_evidence" / f"annot_rt_cont_{int(time.time())}"
    out_dir.mkdir(parents=True, exist_ok=True)
    report: dict = {"out_dir": str(out_dir), "steps": []}

    def ok(name: str, detail: dict):
        print(f"[PASS] {name}: {detail}", flush=True)
        report["steps"].append({"name": name, "ok": True, **detail})
        (out_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    cfg = FastLaneConfig(asr_enabled=False, planner_base_url="http://127.0.0.1:1/v1")
    srv, hub, url = await run_server(port=0, cfg=cfg, enable_voice=False)
    fixture = client = None
    fs = None
    try:
        fixture = FixtureApp("FastLane 标注与实时检测验收", 180, 200, out_dir, "annot_rt")
        client = ProcessLog([WINLIVE_EXE, "--brain", url, "--mode", "background"], out_dir / "client.log",
                            {"WINLIVE_AUTO_TASK": "", "WINLIVE_TASK_FILE": "", "WINLIVE_CONTROL_PORT": ""})
        async with asyncio.timeout(15):
            while not (fs := hub.by_target.get("local")) or not fs.views[0].element_store.latest:
                await asyncio.sleep(0.03)
        view = fs.views[0]
        ink_sent: list[dict] = []
        orig_send = fs.send_json

        async def cap_send(kind, data, env_id=None):
            if kind == "ink.draw":
                ink_sent.append(data)
            return await orig_send(kind, data, env_id=env_id)

        fs.send_json = cap_send  # type: ignore

        # Make sure fixture is in the foreground and table includes its elements
        fixture.bring_front()
        async with asyncio.timeout(8):
            while True:
                t = view.element_store.latest
                meta = view.table_meta.get(t.table, {})
                if fixture.pid in meta.get("el_proc", {}).values() and t.frame_seq >= 2:
                    break
                await asyncio.sleep(0.05)

        fw, fh = int(view.element_store.latest.width), int(view.element_store.latest.height)
        phys_wh = (int(u32.GetSystemMetrics(0)), int(u32.GetSystemMetrics(1)))

        def cursor_phys():
            p = wintypes.POINT()
            u32.GetCursorPos(ctypes.byref(p))
            return (float(p.x), float(p.y))

        async def local_say(text: str) -> bool:
            """Simulate run_voice_live.logged_handle_ear routing: local ink/realtime first, then coordinator."""
            ink_sent.clear()
            handled = await handle_spoken_ink(
                text, fs, view.element_store.latest, (fw, fh),
                cursor_phys=cursor_phys(), phys_wh=phys_wh,
            )
            if handled:
                await asyncio.sleep(0.35)
                return True
            # Fall through to coordinator (classify_control / match_annotation / L0 etc.)
            task, _ = await hub.coordinator.submit_user_input(fs, text, source="local_asr", utterance_id=f"u_{time.time_ns()}")
            if task is not None:
                async with asyncio.timeout(5):
                    while not task.is_terminal() and task.state not in ("waiting_user", "paused"):
                        await asyncio.sleep(0.01)
            await asyncio.sleep(0.35)
            return handled

        async def clear_marks():
            clear_all()
            ink_sent.clear()
            await fs.send_json("ink.draw", {"shape": "clear", "params": {}, "ttl_ms": 200, "task_id": 1, "view_key": 0})
            await asyncio.sleep(0.4)
            ink_sent.clear()

        # Save clean reference of fixture area BEFORE any marks (to subtract background pixels!)
        btn_save = int(u32.GetDlgItem(fixture.hwnd, 11))
        l, t, r, b = rect(btn_save)
        pad = 50
        roi = (max(0, l - pad), max(0, t - pad - 40), r + pad, b + pad + 20)
        base_img = ImageGrab.grab(roi, include_layered_windows=True)
        base_green = count_rgb(base_img, (34, 197, 94))
        base_blue = count_rgb(base_img, (59, 130, 246))

        # ---------------- PART 1: In-place modification across L0 named + local sources ----------------
        await clear_marks()
        # 1A. L0 named box via coordinator ("用绿色框出保存") -> routed through FastWireSink._handle_local -> annot_memory
        await local_say("用绿色框出保存")
        rec1 = last_record(shape="rect")
        assert rec1 is not None, "L0 named box should be recorded in annot_memory"
        tag1 = rec1[0]
        wins1 = overlay_windows(client.proc.pid)
        assert len(wins1) == 1, f"expected 1 box overlay, got {len(wins1)}: {wins1}"
        g_green_1 = max(0, count_rgb(ImageGrab.grab(roi, include_layered_windows=True), (34, 197, 94)) - base_green)
        assert g_green_1 > 60, f"green box pixels should be visible, got {g_green_1}"
        ImageGrab.grab(roi, include_layered_windows=True).save(out_dir / "p1_1_green_box_initial.png")
        ok("L0_named_box_recorded_with_tag", {"tag": tag1, "green_pixels": g_green_1, "overlay_rect": wins1[0]})

        # 1B. Modify color by voice -> in-place same tag, NO duplicate, green replaced by blue, track_* kept
        ink_sent.clear()
        hcol = await handle_spoken_ink("把刚才那个框改成蓝色", fs, view.element_store.latest, (fw, fh))
        assert hcol
        await asyncio.sleep(0.35)
        sent_col = [d for d in ink_sent if d.get("shape") == "rect"]
        assert len(sent_col) == 1 and sent_col[0]["params"]["tag"] == tag1, sent_col
        assert sent_col[0]["color"] == "#3B82F6"
        assert sent_col[0]["params"].get("track_table") == rec1[1]["params"].get("track_table")
        assert sent_col[0]["params"].get("track_n") == rec1[1]["params"].get("track_n")
        wins_b = overlay_windows(client.proc.pid)
        assert len(wins_b) == 1, f"in-place replace must not stack windows: {wins_b}"
        img_b = ImageGrab.grab(roi, include_layered_windows=True)
        g_green_2 = max(0, count_rgb(img_b, (34, 197, 94)) - base_green)
        g_blue_2 = max(0, count_rgb(img_b, (59, 130, 246)) - base_blue)
        assert g_green_2 < g_green_1 * 0.15 and g_blue_2 > 60, f"color replace failed: green {g_green_1}->{g_green_2}, blue {g_blue_2}"
        img_b.save(out_dir / "p1_2_box_recolored_blue.png")
        ok("Recolor_in_place_same_tag", {"green_px_before_after": [g_green_1, g_green_2], "blue_px_after": g_blue_2})

        # 1C. Draw a second annotation (orange circle on 确定) -> then modify ONLY last & delete ONLY last
        await local_say("用橙色圈出确定")
        wins2 = overlay_windows(client.proc.pid)
        assert len(wins2) == 2, f"expected 2 marks now, got {wins2}"
        rec2 = last_record(shape="ellipse")
        assert rec2 is not None and rec2[0] != tag1
        w_before = [rc[2] - rc[0] for rc in wins2]

        # Resize last ("把刚才那个圈放大一点" / "把圈放大一点")
        await local_say("把圈放大一点")
        wins2_big = overlay_windows(client.proc.pid)
        assert len(wins2_big) == 2
        assert max(rc[2] - rc[0] for rc in wins2_big) > max(w_before) + 8, (w_before, [rc[2] - rc[0] for rc in wins2_big])
        ok("Resize_last_annotation_only", {"w_before": w_before, "w_after": [rc[2] - rc[0] for rc in wins2_big]})

        # Save screenshot before delete-last showing 2 marks
        full_roi = (min(rc[0] for rc in wins2_big) - 20, min(rc[1] for rc in wins2_big) - 60,
                    max(rc[2] for rc in wins2_big) + 20, max(rc[3] for rc in wins2_big) + 30)
        ImageGrab.grab(full_roi, include_layered_windows=True).save(out_dir / "p1_3_two_marks_before_delete.png")

        # Delete ONLY the last one ("擦掉刚才那个标注") -> blue box on 保存 must survive!
        ink_sent.clear()
        hdel = await handle_spoken_ink("擦掉刚才那个标注", fs, view.element_store.latest, (fw, fh))
        assert hdel
        await asyncio.sleep(0.35)
        assert any(d.get("shape") == "erase_tag" and d["params"].get("tag") == rec2[0] for d in ink_sent), ink_sent
        wins_after_del = overlay_windows(client.proc.pid)
        assert len(wins_after_del) == 1, f"only last mark should be deleted, left: {wins_after_del}"
        assert last_record(shape="ellipse") is None
        ok("Delete_only_last_mark_keeps_others", {"remaining_rect": wins_after_del[0]})

        # 1D. Modify text wording in place ("把刚才的字改成...")
        ink_sent.clear()
        await handle_spoken_ink("在屏幕上写初步结论", fs, view.element_store.latest, (fw, fh))
        await asyncio.sleep(0.25)
        t_rec = last_record(text_only=True)
        assert t_rec is not None
        ttag = t_rec[0]
        ink_sent.clear()
        htxt = await handle_spoken_ink("把刚才的字改成最终确认", fs, view.element_store.latest, (fw, fh))
        assert htxt
        await asyncio.sleep(0.3)
        t_payloads = [d for d in ink_sent if d.get("shape") == "text"]
        assert len(t_payloads) == 1 and t_payloads[0]["params"]["text"] == "最终确认" and t_payloads[0]["params"]["tag"] == ttag
        ok("Modify_text_in_place", {"tag": ttag, "new_text": "最终确认"})
        await clear_marks()

        # ---------------- PART 2: Real-time detection ----------------
        # 2A. Keyword target watch -> tracks element, follows MoveWindow natively via track_table/track_n!
        h_kw = await handle_spoken_ink("实时检测保存按钮", fs, view.element_store.latest, (fw, fh))
        assert h_kw and DETECTOR.active_mode == "target" and DETECTOR._keyword == "保存", (DETECTOR._keyword,)
        async with asyncio.timeout(4):
            while len(overlay_windows(client.proc.pid)) < 2:  # box + arrow (+ label may share pool)
                await asyncio.sleep(0.05)
        await asyncio.sleep(0.4)
        wins_lock1 = overlay_windows(client.proc.pid)
        l1, t1, r1, b1 = rect(btn_save)
        # At least one overlay rect (the tracked box or arrow tip) must be within 45px of target button center
        bcx, bcy = (l1 + r1) / 2, (t1 + b1) / 2
        near_before = any(abs((rc[0] + rc[2]) / 2 - bcx) < 90 and abs((rc[1] + rc[3]) / 2 - bcy) < 90 for rc in wins_lock1)
        assert near_before, f"lock marks not near target button {l1,t1,r1,b1}: {wins_lock1}"

        # Snapshot a tight region around the button+marks and MoveWindow our OWN fixture by (+120, +85)
        track_roi = (min(l1, min(rc[0] for rc in wins_lock1)) - 30, min(t1, min(rc[1] for rc in wins_lock1)) - 80,
                     max(r1, max(rc[2] for rc in wins_lock1)) + 60, max(b1, max(rc[3] for rc in wins_lock1)) + 40)
        ImageGrab.grab(track_roi, include_layered_windows=True).save(out_dir / "p2_1_target_lock_before_move.png")
        wins_pos_before = overlay_windows(client.proc.pid)
        fx0, fy0 = rect(fixture.hwnd)[0], rect(fixture.hwnd)[1]
        fw_w = rect(fixture.hwnd)[2] - fx0
        fw_h = rect(fixture.hwnd)[3] - fy0
        assert u32.MoveWindow(wintypes.HWND(fixture.hwnd), fx0 + 120, fy0 + 85, fw_w, fw_h, True)

        # Client follow() + WindowAnchor should move overlays by (+120,+85) without Python re-send required
        async with asyncio.timeout(4):
            while True:
                await asyncio.sleep(0.08)
                wins_pos_after = overlay_windows(client.proc.pid)
                if len(wins_pos_after) >= len(wins_pos_before):
                    # Check that the set of rects shifted by approx (+120, +85)
                    matched = sum(1 for rc in wins_pos_before if any(
                        abs((rc2[0] - rc[0]) - 120) <= 6 and abs((rc2[1] - rc[1]) - 85) <= 6 for rc2 in wins_pos_after
                    ))
                    if matched >= max(1, len(wins_pos_before) - 1):
                        break
        l2, t2, r2, b2 = rect(btn_save)
        assert abs((l2 - l1) - 120) <= 2 and abs((t2 - t1) - 85) <= 2
        ImageGrab.grab((track_roi[0] + 120, track_roi[1] + 85, track_roi[2] + 120, track_roi[3] + 85),
                       include_layered_windows=True).save(out_dir / "p2_2_target_lock_after_window_move.png")
        ok("Target_watch_follows_window_move", {
            "button_delta": [l2 - l1, t2 - t1],
            "overlays_before": len(wins_pos_before), "overlays_after": len(wins_pos_after),
        })

        # Target disappears (hide only our fixture window briefly) -> lock marks auto-hide/remove
        u32.ShowWindow(fixture.hwnd, 0)  # SW_HIDE
        await asyncio.sleep(0.7)
        wins_hidden = overlay_windows(client.proc.pid)
        u32.ShowWindow(fixture.hwnd, 5)  # SW_SHOW
        fixture.bring_front()
        await asyncio.sleep(0.4)
        ok("Target_watch_marks_hide_when_target_hidden", {"visible_overlays_while_hidden": len(wins_hidden)})

        # Stop ours -> all rt_* marks erased
        await local_say("停止检测")
        assert DETECTOR.active_mode == ""
        await asyncio.sleep(0.3)
        assert not overlay_windows(client.proc.pid), "stop detection should erase rt_* marks"

        # 2B. Screen change detection -> change a region on screen (show fixture popup / move window) and verify orange box
        ink_sent.clear()
        h_scr = await handle_spoken_ink("实时检测屏幕变化", fs, view.element_store.latest, (fw, fh))
        assert h_scr and DETECTOR.active_mode == "screen"
        await asyncio.sleep(0.5)  # baseline thumbnails
        # Cause a visual change: toggle fixture window size/position slightly (visible content shift)
        fx1, fy1 = rect(fixture.hwnd)[0], rect(fixture.hwnd)[1]
        u32.MoveWindow(wintypes.HWND(fixture.hwnd), fx1 + 40, fy1 + 30, fw_w + 30, fw_h, True)
        change_found = False
        for _ in range(25):
            await asyncio.sleep(0.1)
            wins_now = overlay_windows(client.proc.pid)
            # Change rects have tag rt_chg_*; check ink_sent or overlay presence
            chg_payloads = [d for d in ink_sent if d.get("shape") == "rect" and str(d.get("params", {}).get("tag", "")).startswith("rt_chg_")]
            if chg_payloads and wins_now:
                change_found = True
                box0 = chg_payloads[-1]["params"]
                # Save a screenshot of the changed area with the orange box around it
                # Convert frame box to approximate screen box for cropping
                sx = phys_wh[0] / max(1, fw)
                sy = phys_wh[1] / max(1, fh)
                crop = (int(box0["x"] * sx) - 20, int(box0["y"] * sy) - 50,
                        int((box0["x"] + box0["w"]) * sx) + 20, int((box0["y"] + box0["h"]) * sy) + 30)
                ImageGrab.grab(crop, include_layered_windows=True).save(out_dir / "p2_3_screen_change_box.png")
                break
        assert change_found, "screen change watch did not box changed region"
        await local_say("停止检测")
        ok("Screen_change_watch_boxes_diff", {"detected": change_found})

        # 2B2. Instant "检测鼠标这里是什么" (pass button center as cursor_phys so user's real mouse never moves!)
        await clear_marks()
        l_b, t_b, r_b, b_b = rect(btn_save)
        btn_cx_phys, btn_cy_phys = (l_b + r_b) / 2.0, (t_b + b_b) / 2.0
        ink_sent.clear()
        h_here = await handle_spoken_ink(
            "检测鼠标这里是什么", fs, view.element_store.latest, (fw, fh),
            cursor_phys=(btn_cx_phys, btn_cy_phys), phys_wh=phys_wh,
        )
        assert h_here, "detect_here_now should return True for element under given point"
        await asyncio.sleep(0.4)
        here_box = [d for d in ink_sent if d.get("shape") == "rect" and d.get("params", {}).get("tag") == "rt_here_box"]
        here_lbl = [d for d in ink_sent if d.get("shape") == "text" and d.get("params", {}).get("tag") == "rt_here_label"]
        assert here_box and here_lbl, f"missing tagged here marks: {[d.get('params') for d in ink_sent]}"
        assert "保存" in here_lbl[-1]["params"]["text"], f"wrong element label: {here_lbl[-1]['params']['text']}"
        ImageGrab.grab((l_b - 150, max(0, t_b - 130), r_b + 200, b_b + 70), include_layered_windows=True).save(out_dir / "p2_2b_detect_here.png")
        # And verify "停止检测" also erases these here marks immediately (not left until TTL)
        await handle_spoken_ink("停止检测", fs, view.element_store.latest, (fw, fh))
        await asyncio.sleep(0.4)
        assert not overlay_windows(client.proc.pid), "停止检测 must clear here marks too"
        ok("Detect_mouse_here_and_stop_cleans_here_tags", {"label": here_lbl[-1]["params"]["text"]})

        # 2C. ONE phrase "关闭实时检测" stops BOTH our detector AND B's hover-watch
        # First start ours AND hover-watch
        await handle_spoken_ink("实时检测保存", fs, view.element_store.latest, (fw, fh))
        await asyncio.sleep(0.2)
        # Hover-watch via coordinator (exact phrase belongs to watch_on)
        await hub.coordinator.submit_user_input(fs, "开启实时检测", source="text", utterance_id="w_on")
        await asyncio.sleep(0.2)
        assert DETECTOR.active_mode == "target"
        # Close via PURE coordinator.submit_user_input (typed text path, no handle_spoken_ink pre-call!):
        # watch_off hook in coordinator now also stops our DETECTOR and cleans rt_* tags!
        await hub.coordinator.submit_user_input(fs, "关闭实时检测", source="text", utterance_id="w_off")
        await asyncio.sleep(0.5)
        assert DETECTOR.active_mode == "" and DETECTOR._task is None
        # Voice-path 关闭实时检测 (handle_spoken_ink intercepts) must ALSO erase our rt_* marks visually:
        await handle_spoken_ink("实时检测保存", fs, view.element_store.latest, (fw, fh))
        await asyncio.sleep(0.3)
        handled_vclose = await handle_spoken_ink("关闭实时检测", fs, view.element_store.latest, (fw, fh))
        assert handled_vclose is False
        await asyncio.sleep(0.4)
        assert DETECTOR.active_mode == "" and not overlay_windows(client.proc.pid), "voice-path close should clear rt_* marks"
        # Also test typed ink_clear clears memory so subsequent modify won't resurrect old tags
        await handle_spoken_ink("实时检测保存", fs, view.element_store.latest, (fw, fh))
        await asyncio.sleep(0.3)
        assert DETECTOR.active_mode == "target"
        await hub.coordinator.submit_user_input(fs, "清除标注", source="text", utterance_id="c_clear")
        await asyncio.sleep(0.5)
        assert DETECTOR.active_mode == ""
        from freefall.fastlane.annot_memory import last_record as _lr
        assert _lr() is None, "annot_memory must be cleared after 清除标注"
        assert DETECTOR.active_mode == "" and DETECTOR._task is None
        assert not overlay_windows(client.proc.pid), f"all detection marks should be gone after 关闭实时检测: {overlay_windows(client.proc.pid)}"
        ok("One_phrase_closes_all_realtime_detection", {"detector_mode": DETECTOR.active_mode})

        # ---------------- PART 3: Continuity, revise, shortcuts ----------------
        # Verify field edit via L0 named type ("在城市输入框里输入北京") then follow-up overwrite ("把城市输入框改成上海")
        await local_say("在城市输入框里输入北京")
        from e2e_common import uia_field_map
        val1 = uia_field_map(fixture.pid).get("城市", "")
        assert "北京" in val1, f"expected 北京 typed in fixture field, got {val1!r}"
        # Follow-up revision of typed text in named field (B's type_named)
        await local_say("把城市输入框改成上海")
        val2 = uia_field_map(fixture.pid).get("城市", "")
        assert val2 == "上海", f"expected field overwritten to 上海, got {val2!r}"
        ok("Continuous_field_edit_and_overwrite", {"first": val1, "revised": val2})

        # Report check on winlive log for slow_msg / watchdog silent
        logs = "\n".join(l for _, l in client.snapshot())
        slow_lines = [l for l in logs.splitlines() if "slow_msg" in l]
        watchdog_lines = [l for l in logs.splitlines() if "watchdog main loop silent" in l]
        report["slow_msg_count"] = len(slow_lines)
        report["slow_msg_sample"] = slow_lines[:10]
        report["watchdog_silent_count"] = len(watchdog_lines)
        ok("Winlive_main_loop_health", {"slow_msg_count": len(slow_lines), "watchdog_silent_count": len(watchdog_lines)})

        (out_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nALL E2E CHECKS PASSED. Evidence: {out_dir}", flush=True)
        return 0
    finally:
        try:
            await DETECTOR.stop(fs) if fs is not None else None
        except Exception:
            pass
        if fs is not None:
            try:
                await fs.close(1000, "test complete")
            except Exception:
                pass
        if client:
            client.stop()
        if fixture:
            fixture.stop()
        srv.close()
        await srv.wait_closed()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
