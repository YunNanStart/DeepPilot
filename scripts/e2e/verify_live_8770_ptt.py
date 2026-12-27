# -*- coding: utf-8 -*-
"""Real local sherpa ASR E2E on the RUNNING resident 8770 service via winlive's loopback control bridge (18770).
Feeds 1.0x real-time paced SAPI 16kHz PCM into winlive's KIND_AUDIO_IN pipeline -> server ASR -> logged_handle_ear.
Only acts on our own temporary FixtureApp window. Asserts zero LLM planner turns for all local commands."""
from __future__ import annotations

import ctypes
import json
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

u32 = ctypes.windll.user32
u32.SetProcessDPIAware()
try:
    ctypes.windll.winmm.timeBeginPeriod(1)
except Exception:
    pass

sys.path.insert(0, str(Path(__file__).resolve().parent))
from e2e_common import ControlClient, FixtureApp, find_top_windows, synth_zh_wav

from PIL import ImageGrab

ROOT = Path(__file__).resolve().parents[2]


def rect(hwnd):
    r = wintypes.RECT()
    u32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(r))
    return (r.left, r.top, r.right, r.bottom)


def count_rgb(img, rgb, tol=48):
    px = img.convert("RGB").tobytes()
    n = 0
    r0, g0, b0 = rgb
    for i in range(0, len(px), 3):
        if abs(px[i] - r0) <= tol and abs(px[i + 1] - g0) <= tol and abs(px[i + 2] - b0) <= tol:
            n += 1
    return n


def overlay_rects(wl_pid: int):
    out = []
    for h, _, _ in find_top_windows(pid=wl_pid, title_sub="FastLane Ink Overlay"):
        rc = rect(h)
        if rc and rc[2] > rc[0] and rc[3] > rc[1]:
            out.append(rc)
    return sorted(out)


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


def _fresh_ctl():
    return ControlClient(18770, timeout=5.0)


def main():
    out = ROOT / "test_evidence" / f"live_8770_ptt_{int(time.time())}"
    out.mkdir(parents=True, exist_ok=True)

    vlog = sorted((ROOT / "logs").glob("voice_live_*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[0]
    print("Live service JSONL:", vlog, flush=True)

    wl_pid_info = json.loads(subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "Get-CimInstance Win32_Process -Filter \"Name='freefall-winlive.exe'\" | Select-Object ProcessId, ParentProcessId | ConvertTo-Json -Compress"],
        capture_output=True, text=True, encoding="utf-8").stdout or "[]")
    if isinstance(wl_pid_info, dict):
        wl_pid_info = [wl_pid_info]
    assert len(wl_pid_info) == 1, f"expected exactly 1 resident winlive, got {wl_pid_info}"
    wl_pid = wl_pid_info[0]["ProcessId"]

    phrases = [
        ("draw", "框出保存"),
        ("recolor", "框改成蓝色"),
        ("clear", "清除所有标注"),
        ("rt_watch", "实时检测保存"),
        ("close_rt", "关闭实时检测"),
    ]
    pre_pcm = {}
    for key, txt in phrases:
        pcm, dur = synth_zh_wav(txt, out / f"{key}.wav", rate=0)
        pre_pcm[key] = (txt, pcm, dur)
    print("All phrases pre-synthesized.", flush=True)

    fixture = FixtureApp("8770 PTT 真实识别验收", 240, 240, out, "ptt8770")
    report = {"steps": [], "evidence": str(out)}

    def ptt_realtime(txt: str, pcm: bytes, tag_name: str, pred, timeout_s: float = 5.0):
        mark = vlog.stat().st_size
        t_start = time.monotonic()
        uid = f"ptt_e2e_{int(t_start * 1000)}_{tag_name}"
        t0s, sent_s, off = time.monotonic(), 0.0, 0
        ctl = _fresh_ctl()
        try:
            ctl.ptt_start(uid)
            while off < len(pcm):
                d = (t0s + sent_s) - time.monotonic()
                if d > 0:
                    time.sleep(d)
                c = pcm[off:off + 1280]
                ctl.pcm(c)
                off += len(c)
                sent_s += len(c) / 32000.0
            t_audio_end = time.monotonic()
            ctl.ptt_end(uid)
        finally:
            ctl.close()
        t_end_sent = time.monotonic()

        t_deadline = time.monotonic() + timeout_s
        ok_pred = False
        t_satisfied = None
        while time.monotonic() < t_deadline:
            if pred():
                ok_pred = True
                t_satisfied = time.monotonic()
                break
            time.sleep(0.03)
        evs = read_events_from(vlog, mark)
        finals = [d.get("text") for d in evs if d.get("type") == "asr_final"]
        local_ink = [d.get("text") for d in evs if d.get("type") == "local_ink_draw"]
        planner_turns = sum(1 for d in evs if d.get("type") == "planner_turn")
        speech_end_to_done_ms = round((t_satisfied - t_audio_end) * 1000, 1) if t_satisfied is not None else None
        info = {
            "step": tag_name, "cmd": txt, "asr_finals_logged": finals, "local_ink_draw": local_ink,
            "planner_turns": planner_turns, "pred_ok": ok_pred,
            "speech_end_to_done_ms": speech_end_to_done_ms,
        }
        report["steps"].append(info)
        (out / "ptt_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"PTT [{txt}] local_ink={local_ink} asr_finals={finals} planner_turns={planner_turns} ok={ok_pred} speech_end_to_done_ms={speech_end_to_done_ms}", flush=True)
        return planner_turns, ok_pred

    try:
        fixture.bring_front()
        time.sleep(0.8)
        btn_save = int(u32.GetDlgItem(fixture.hwnd, 11))
        l, t, r, b = rect(btn_save)
        roi = (l - 60, max(0, t - 95), r + 60, b + 60)
        base_img = ImageGrab.grab(roi, include_layered_windows=True)
        base_g = count_rgb(base_img, (34, 197, 94))
        base_b = count_rgb(base_img, (59, 130, 246))

        # 1) Draw green box on 保存 ("框出保存", homophone-repaired from ASR '矿出保存')
        s1 = {"gp": 0}
        def p1():
            im = ImageGrab.grab(roi, include_layered_windows=True)
            s1["gp"] = max(0, count_rgb(im, (34, 197, 94)) - base_g)
            return s1["gp"] > 50
        pt1, ok1 = ptt_realtime(pre_pcm["draw"][0], pre_pcm["draw"][1], "draw", p1)
        ImageGrab.grab(roi, include_layered_windows=True).save(out / "ptt_1_green_box.png")
        time.sleep(0.4)

        # 2) Recolor last box to blue via voice ("框改成蓝色")
        s2 = {"gp": 0, "bp": 0}
        def p2():
            im = ImageGrab.grab(roi, include_layered_windows=True)
            s2["gp"] = max(0, count_rgb(im, (34, 197, 94)) - base_g)
            s2["bp"] = max(0, count_rgb(im, (59, 130, 246)) - base_b)
            return s2["bp"] > 50 and s2["gp"] < 15
        pt2, ok2 = ptt_realtime(pre_pcm["recolor"][0], pre_pcm["recolor"][1], "recolor", p2)
        ImageGrab.grab(roi, include_layered_windows=True).save(out / "ptt_2_blue_box.png")
        time.sleep(0.4)

        # 3) Clear all annotations ("清除所有标注") -> clean canvas & clean memory, zero overlays
        s3 = {"n": 99}
        def p3():
            s3["n"] = len(overlay_rects(wl_pid))
            return s3["n"] == 0
        pt3, ok3 = ptt_realtime(pre_pcm["clear"][0], pre_pcm["clear"][1], "clear", p3)
        time.sleep(0.3)

        # 4) Keyword real-time detection: 实时检测保存
        s4 = {"n": 0}
        def p4():
            s4["n"] = len(overlay_rects(wl_pid))
            return s4["n"] >= 2
        pt4, ok4 = ptt_realtime(pre_pcm["rt_watch"][0], pre_pcm["rt_watch"][1], "rt_watch", p4)
        ImageGrab.grab((l - 120, max(0, t - 110), r + 160, b + 80), include_layered_windows=True).save(out / "ptt_4_rt_lock.png")

        # 5) Close all real-time detection in one phrase: 关闭实时检测
        s5 = {"n": 99}
        def p5():
            s5["n"] = len(overlay_rects(wl_pid))
            return s5["n"] == 0
        pt5, ok5 = ptt_realtime(pre_pcm["close_rt"][0], pre_pcm["close_rt"][1], "close_rt", p5)

        report["metrics"] = {
            "draw_green_px": s1["gp"],
            "recolored": s2,
            "overlays_after_clear": s3["n"],
            "rt_overlays_while_on": s4["n"],
            "overlays_after_close_rt": s5["n"],
            "planner_turns_total_5_cmds": pt1 + pt2 + pt3 + pt4 + pt5,
        }
        report["verdict"] = {
            "draw_green": bool(ok1 and pt1 == 0),
            "recolor_blue_in_place": bool(ok2 and pt2 == 0),
            "clear_all": bool(ok3 and pt3 == 0),
            "rt_target_lock": bool(ok4 and pt4 == 0),
            "close_rt_one_phrase": bool(ok5 and pt5 == 0),
        }
        report["all_passed"] = all(report["verdict"].values())
        (out / "ptt_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print("VERDICT:", report["verdict"], flush=True)
        print("METRICS:", report["metrics"], flush=True)
    finally:
        fixture.stop()
        # Cleanup any leftover marks on live screen via 清除所有标注 on fresh connection
        try:
            _, pcm_c, _ = pre_pcm["clear"]
            cc = _fresh_ctl()
            u = "ptt_cleanup_final"
            cc.ptt_start(u)
            t0, ss, off = time.monotonic(), 0.0, 0
            while off < len(pcm_c):
                d = (t0 + ss) - time.monotonic()
                if d > 0:
                    time.sleep(d)
                ch = pcm_c[off:off + 1280]
                cc.pcm(ch)
                off += len(ch)
                ss += len(ch) / 32000.0
            cc.ptt_end(u)
            cc.close()
            time.sleep(1.5)
        except Exception as e:
            print("cleanup warn:", e)


if __name__ == "__main__":
    main()
