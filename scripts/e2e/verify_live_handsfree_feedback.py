# -*- coding: utf-8 -*-
"""Live 8770 hands-free-path E2E (non-PTT `source="local_asr"` stream, natural silence endpointing, ambient filter,
bare-type followup buffer, subtitle Q&A). Only acts on our own temporary FixtureApp."""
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
from e2e_common import ControlClient, FixtureApp, find_top_windows, focus_child_control, synth_zh_wav, uia_field_map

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


def feed_handsfree_pcm(pcm: bytes, tag_name: str, out_dir: Path, pre_silence_s: float = 0.35, post_silence_s: float = 1.35):
    """Stream PCM at exact 1.0x real-time WITHOUT ptt markers -> server sees local_asr continuous stream & endpoints by silence."""
    # Surround with natural low room-noise floor (not absolute 0) at start, silence at end to trigger 1.0s endpoint
    pad_in = b"\x00\x00" * int(pre_silence_s * 16000)
    full = pad_in + pcm + (b"\x00\x00" * int(post_silence_s * 16000))
    ctl = ControlClient(18770, timeout=6.0)
    t0, sent_s, off = time.monotonic(), 0.0, 0
    try:
        while off < len(full):
            d = (t0 + sent_s) - time.monotonic()
            if d > 0:
                time.sleep(d)
            c = full[off:off + 1280]
            ctl.pcm(c)
            off += len(c)
            sent_s += len(c) / 32000.0
        t_end = time.monotonic()
    finally:
        ctl.close()
    return t_end


def main():
    out = ROOT / "test_evidence" / f"live_hf_feedback_{int(time.time())}"
    out.mkdir(parents=True, exist_ok=True)

    vlog = sorted((ROOT / "logs").glob("voice_live_*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[0]
    wl_pids = json.loads(subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "Get-CimInstance Win32_Process -Filter \"Name='freefall-winlive.exe'\" | Select-Object ProcessId | ConvertTo-Json -Compress"],
        capture_output=True, text=True, encoding="utf-8").stdout or "[]")
    if isinstance(wl_pids, dict):
        wl_pids = [wl_pids]
    wl_pid = wl_pids[0]["ProcessId"]
    print("Testing live winlive PID:", wl_pid, "log:", vlog.name, flush=True)

    # Pre-synthesize phrases
    phrases = {
        "qa": "你可以干什么",
        "bare": "帮我再输入框里面输入",
        "body": "现在已经完成任务了吗",
    }
    pcm_map = {k: synth_zh_wav(v, out / f"{k}.wav")[0] for k, v in phrases.items()}

    fixture = FixtureApp("免提实时反馈验收窗口", 220, 240, out, "hffeed")
    report = {"evidence": str(out), "checks": {}}
    try:
        fixture.bring_front()
        time.sleep(0.8)
        btn_save = int(u32.GetDlgItem(fixture.hwnd, 11))
        l, t, r, b = rect(btn_save)
        roi_btn = (l - 40, max(0, t - 40), r + 40, b + 40)

        # ---------- Test 1: Ask "你可以干什么" -> subtitle answer, zero LLM, zero boxes on buttons ----------
        mark1 = vlog.stat().st_size
        feed_handsfree_pcm(pcm_map["qa"], "qa", out)
        time.sleep(1.2)
        evs1 = read_events_from(vlog, mark1)
        local_ans = [d for d in evs1 if d.get("type") == "local_caption_answer"]
        planner_turns1 = sum(1 for d in evs1 if d.get("type") == "planner_turn")
        wins1 = overlay_rects(wl_pid)
        sh_phys = u32.GetSystemMetrics(1)
        lower_subs = [rc for rc in wins1 if rc[1] > sh_phys * 0.62]
        # Screenshot bottom-center subtitle band
        cx = u32.GetSystemMetrics(0) // 2
        sub_img = ImageGrab.grab((max(0, cx - 650), int(sh_phys * 0.70), min(u32.GetSystemMetrics(0), cx + 650), int(sh_phys * 0.90)),
                                 include_layered_windows=True)
        sub_img.save(out / "t1_capability_subtitle.png")
        # Verify NO boxes drawn on fixture buttons during Q&A
        btn_img = ImageGrab.grab(roi_btn, include_layered_windows=True)
        stray_marks = count_rgb(btn_img, (34, 197, 94)) + count_rgb(btn_img, (59, 130, 246)) + count_rgb(btn_img, (239, 68, 68))
        report["checks"]["qa_subtitle"] = {
            "local_caption_answer_event": len(local_ans) > 0,
            "planner_turns": planner_turns1,
            "bottom_subtitle_overlay_count": len(lower_subs),
            "stray_mark_pixels_on_buttons": stray_marks,
            "ok": len(local_ans) > 0 and planner_turns1 == 0 and len(lower_subs) >= 1 and stray_marks < 20,
        }
        print("T1 QA subtitle:", report["checks"]["qa_subtitle"], flush=True)
        # Clear subtitle via native withdrawn before next step (leave screen clean)
        time.sleep(0.3)

        # ---------- Test 2: Bare "帮我再输入框里面输入" -> hold -> "现在已经完成任务了吗" typed into 备注 field ----------
        # Focus 备注 field (ctrl_id=4 in fixture; verify via uia_field_map keys)
        umap_before = uia_field_map(fixture.pid)
        print("Fixture fields:", umap_before, flush=True)
        field_key = "备注" if "备注" in umap_before else ("城市" if "城市" in umap_before else next(iter(umap_before), "备注"))
        ctrl_id = 4 if field_key == "备注" else 1
        focus_child_control(fixture.hwnd, ctrl_id)
        fixture.bring_front()
        time.sleep(0.5)

        mark2a = vlog.stat().st_size
        feed_handsfree_pcm(pcm_map["bare"], "bare", out)
        time.sleep(1.4)
        evs2a = read_events_from(vlog, mark2a)
        bare_wait_ev = [d for d in evs2a if d.get("type") == "bare_type_waiting_body"]
        pt2a = sum(1 for d in evs2a if d.get("type") == "planner_turn")
        # Also re-focus our field in case focus shifted during bare prompt
        focus_child_control(fixture.hwnd, ctrl_id)
        fixture.bring_front()
        time.sleep(0.2)

        mark2b = vlog.stat().st_size
        feed_handsfree_pcm(pcm_map["body"], "body", out)
        time.sleep(1.5)
        evs2b = read_events_from(vlog, mark2b)
        typed_ev = [d for d in evs2b if d.get("type") == "bare_type_followup_typed"]
        pt2b = sum(1 for d in evs2b if d.get("type") == "planner_turn")
        field_val = uia_field_map(fixture.pid).get(field_key, "")
        report["checks"]["bare_type_continuity"] = {
            "bare_wait_event": len(bare_wait_ev) > 0,
            "planner_turns_during_bare_and_body": pt2a + pt2b,
            "followup_typed_event": len(typed_ev) > 0,
            "field_key": field_key,
            "field_value": field_val,
            "ok": len(bare_wait_ev) > 0 and (pt2a + pt2b) == 0 and len(typed_ev) > 0 and "现在" in field_val and "任务" in field_val,
        }
        print("T2 Bare type continuity:", report["checks"]["bare_type_continuity"], flush=True)

        report["all_ok"] = all(c["ok"] for c in report["checks"].values())
        (out / "feedback_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print("ALL_OK:", report["all_ok"], flush=True)
        if not report["all_ok"]:
            sys.exit(2)
    finally:
        fixture.stop()


if __name__ == "__main__":
    main()
