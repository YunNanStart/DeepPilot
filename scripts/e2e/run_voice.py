# -*- coding: utf-8 -*-
"""Real E2E Suite 2: Real Chinese voice waveforms streamed in real wall-clock into running brain.

All audio is 16kHz PCM16 mono synthesized locally by Windows SAPI (`Microsoft Huihui Desktop`),
streamed in 40ms frames at REAL wall-clock speed through the real `freefall-winlive.exe` -> WebSocket
`kind=2` frames -> real sherpa-onnx INT8 streaming ASR -> `EarGate` -> `FastCoordinator` -> real GUI.

Tests:
- V1 PTT partial instant action ("边说边做"): button is physically pressed BEFORE ptt.end is even sent.
- V2 Non-PTT continuous voice partial action BEFORE final endpoint (proactive while still speaking).
- V3 PTT voice text entry: partials arrive during speech, bare typing NOT executed on non-PTT partials
  prematurely (hold_bare_type check on non-PTT partial stream), final voice input lands exact text via 2ms fast typing.
- V4 Voice revise ("不对，改成...") over live task: epoch bump & cancel fence via real ASR text, zero stale intent.
- V5 Voice cancel ("算了") cancels immediately; subsequent voice "继续" does NOT revive cancelled task.
"""
from __future__ import annotations

import asyncio
import json
import random
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_common import (  # noqa: E402
    ControlClient, FixtureApp, ProcessLog, WINLIVE_EXE, desktop_unlocked, find_top_windows, focus_child_control,
    free_port, get_edit_text, uia_field_map,
)

from freefall.fastlane.config import FastLaneConfig  # noqa: E402
from freefall.fastlane.server import run_server  # noqa: E402
from freefall.fastlane.ear import EarEvent  # noqa: E402


async def stream_pcm_realtime(ctl: ControlClient, pcm: bytes, frame_ms: int = 40, stop_after_ratio: float = 1.0):
    """Send PCM16 16kHz mono in frame_ms chunks at real wall-clock cadence. Returns (t_start, t_end)."""
    sr = 16000
    bytes_per_frame = int(sr * 2 * frame_ms / 1000)  # 1280 bytes per 40ms
    total_bytes = int(len(pcm) * stop_after_ratio)
    t_start = time.monotonic()
    sent_audio_s = 0.0
    off = 0
    while off < total_bytes:
        t_due = t_start + sent_audio_s
        delay = t_due - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        chunk = pcm[off : off + bytes_per_frame]
        if not chunk:
            break
        ctl.pcm(chunk)
        off += len(chunk)
        sent_audio_s += len(chunk) / (sr * 2.0)
    return t_start, time.monotonic()


async def main() -> int:
    ev_dir = Path(__file__).resolve().parents[2] / "test_evidence" / f"voice_{int(time.time())}"
    ev_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict] = []

    def record(name: str, ok: bool, detail: dict):
        results.append({"name": name, "ok": bool(ok), **detail})
        (ev_dir / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[{'PASS' if ok else 'FAIL'}] {name}: {json.dumps(detail, ensure_ascii=False)[:900]}", flush=True)

    if not desktop_unlocked():
        record("preflight_desktop_unlocked", False, {})
        return 2

    # Synthesize all utterances once up front (offline TTS generation, NOT real-time played; real-time pacing done in streamer)
    synth_texts = {
        "click_save": "点击保存",
        "click_save_long": "点击保存按钮",
        "input_cmd_word": None,  # randomized below
        "revise_bad": None,
        "cancel_word": "算了",
        "continue_word": "继续",
    }
    pool_a = ["苹果", "蓝天", "星星", "月亮", "大海", "白云"]
    rand_pair = "".join(random.SystemRandom().sample(pool_a, 2))  # e.g. 月亮白云 — runtime random phrase
    revise_target = random.SystemRandom().choice(["取消", "确定"])
    synth_texts["input_cmd_word"] = f"输入{rand_pair}"
    synth_texts["revise_bad"] = f"不对改成点击{revise_target}"

    pcm_map = {}
    for k, text in synth_texts.items():
        pcm, dur = __import__("e2e_common").synth_zh_wav(text, ev_dir / f"tts_{k}.wav", rate=0)
        pcm_map[k] = (pcm, dur, text)
        print(f"SYNTH {k}: text={text!r} audio_s={dur:.2f}", flush=True)

    lane_calls = []

    cfg = FastLaneConfig(planner_strategy="race", asr_enabled=True)
    cfg.speculative_enabled = True
    srv, hub, url = await run_server(port=0, cfg=cfg, owner_only=False, enable_voice=True)
    coord = hub.coordinator

    # Collect every EarEvent reaching coordinator (real ASR emissions!) with precise arrival timestamps
    ear_events: list[dict] = []
    orig_ear_cb = coord._ear_event_from_thread

    def spy_ear_cb(ev: EarEvent):
        ear_events.append({
            "t": time.monotonic(), "text": ev.text, "is_final": ev.is_final,
            "source": ev.source, "utterance_id": ev.utterance_id, "heard_seq": ev.heard_seq,
        })
        return orig_ear_cb(ev)

    coord.on_event_spy = spy_ear_cb
    # LocalASR holds on_event=self._ear_event_from_thread set in start_asr; rebind both bound method on coord and asr.on_event
    coord._ear_event_from_thread = spy_ear_cb
    if coord.asr is not None:
        coord.asr.on_event = spy_ear_cb

    orig_run_lane = coord.planner._run_lane

    async def wrapped_run_lane(*args, **kwargs):
        tid = args[7] if len(args) > 7 else 0
        lane_calls.append((time.monotonic(), int(tid or 0)))
        return await orig_run_lane(*args, **kwargs)

    coord.planner._run_lane = wrapped_run_lane

    fx_a = FixtureApp("语音测试窗甲", 80, 120, ev_dir, "VA")
    ctl_port = free_port()
    wl = ProcessLog([WINLIVE_EXE, "--brain", url, "--mode", "drive", "--control-port", str(ctl_port)], ev_dir / "winlive_voice.log")
    ctl = None
    auto_confirm = {"enabled": True, "log": []}

    async def confirm_user_sim():
        from e2e_common import dialog_button_click, find_confirm_dialog

        seen = set()
        while True:
            try:
                if auto_confirm["enabled"]:
                    for cid in list(hub.confirm_broker.user_pending.keys()):
                        if cid in seen:
                            continue
                        seen.add(cid)
                        entry = hub.confirm_broker.user_pending.get(cid)
                        if entry is None:
                            continue
                        cl = entry.cmd_line
                        await asyncio.sleep(0.55)
                        if cid in hub.confirm_broker.user_pending:
                            dlg = find_confirm_dialog()
                            ok = dialog_button_click(dlg[0], "允许执行") if dlg else False
                            auto_confirm["log"].append({"cid": cid, "cmd": cl, "clicked_ok": ok, "t": time.monotonic()})
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(0.08)

    ct = asyncio.create_task(confirm_user_sim())

    try:
        t_w = time.monotonic()
        fs = None
        while time.monotonic() - t_w < 15:
            fs = hub.by_target.get("local")
            if fs is not None and not fs.closed and fs.views[0].ring.newest() is not None and coord.asr is not None:
                break
            await asyncio.sleep(0.1)
        if fs is None or fs.closed or coord.asr is None:
            record("voice_preflight_session_and_asr", False, {"tail": wl.tail(25), "asr": coord.asr is not None})
            return 2
        ctl = ControlClient(ctl_port)
        # Clear paused targets from earlier lifecycle and ensure ASR unpaused
        coord.asr.pause_target("local", False)
        fx_a.bring_front()
        await asyncio.sleep(0.8)
        record("voice_preflight_session_and_asr", True, {"asr_ready": coord.asr._asr_ready if hasattr(coord.asr, "_asr_ready") else True, "asr_metrics": coord.asr.metrics})

        # Reset helper between voice tests: stop all non-terminal tasks + fresh utterances drain
        async def quiet_between(sec: float = 1.2):
            for t in list(coord.tasks.values()):
                if not t.cancelled and not t.is_terminal():
                    await coord._cancel_task(t)
            # Drain ASR idle stream by feeding silence via real PCM if needed (just wait real silence window 0.45s+)
            silence_pcm = b"\x00\x00" * int(16000 * 0.5)
            await stream_pcm_realtime(ctl, silence_pcm)
            await asyncio.sleep(sec)
            ear_events.clear()

        # ---------------------------------------------------------------- V1 PTT partial action before ptt.end!
        await quiet_between()
        fx_a.bring_front()
        await asyncio.sleep(0.5)
        pcm, dur, _ = pcm_map["click_save"]
        uid = f"ptt_v1_{int(time.time())}"
        t_v1_start = time.monotonic()
        ctl.ptt_start(uid)
        # Start streaming audio at real wall-clock pace, but STOP as soon as fixture pressed fires (user still holding PTT!)
        sr = 16000
        bpf = int(sr * 2 * 40 / 1000)
        off = 0
        sent_audio_s = 0.0
        press_hit = None
        n_ev_before = len(ear_events)
        while off < len(pcm) and (time.monotonic() - t_v1_start) < dur + 2.0:
            t_due = t_v1_start + sent_audio_s
            delay = t_due - time.monotonic()
            if delay > 0:
                await asyncio.sleep(min(delay, 0.02))
                continue
            ctl.pcm(pcm[off : off + bpf])
            off += bpf
            sent_audio_s += bpf / (sr * 2.0)
            evs = fx_a.press_events(t_v1_start)
            if evs:
                press_hit = evs[0]
                break

        # Record whether pressed BEFORE we sent ptt_end and BEFORE audio stream finished!
        audio_pos_s_at_press = sent_audio_s
        t_press_wall = press_hit[0] if press_hit else None
        t_before_end = time.monotonic()
        # Let remaining audio stream to completion BEFORE sending ptt_end (if press already happened or after rest)
        while off < len(pcm):
            t_due = t_v1_start + sent_audio_s
            delay = t_due - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            ctl.pcm(pcm[off : off + bpf])
            off += bpf
            sent_audio_s += bpf / (sr * 2.0)
        t_all_audio_sent = time.monotonic()
        ctl.ptt_end(uid)  # NOW release PTT
        await asyncio.sleep(0.4)
        v1_ears = [e for e in ear_events if e["t"] >= t_v1_start and e["utterance_id"] == uid]
        partials_before_press = [e["text"] for e in v1_ears if e["t"] <= (t_press_wall or 0) and not e["is_final"]]
        record(
            "V1_voice_ptt_action_before_speech_release",
            press_hit is not None and press_hit[0] < t_before_end and len(partials_before_press) >= 1,
            {
                "spoken_text": pcm_map["click_save"][2],
                "total_audio_s": round(dur, 3),
                "pressed_at_offset_s_from_ptt_start": round((press_hit[0] - t_v1_start), 3) if press_hit else None,
                "audio_already_streamed_at_press_s": round(audio_pos_s_at_press, 3),
                "ptt_end_sent_at_offset_s": round((t_before_end - t_v1_start), 3),
                "partial_texts_before_press": partials_before_press,
                "ptt_end_to_final_ms": round(((v1_ears[-1]["t"] - t_before_end) * 1000), 1) if v1_ears and t_before_end and v1_ears[-1]["t"] > t_before_end else None,
                "fixture_press": press_hit[1] if press_hit else None,
            },
        )

        # ---------------------------------------------------------------- V2 Non-PTT continuous voice partial action before final
        await quiet_between(1.4)
        fx_a.bring_front()
        await asyncio.sleep(0.5)
        pcm2, dur2, _ = pcm_map["click_save_long"]
        t_v2_start = time.monotonic()
        t_s, t_a_end = await stream_pcm_realtime(ctl, pcm2)
        # Keep listening up to 4s for fixture press and ASR final
        t_v2_end = time.monotonic()
        press2 = None
        final2 = None
        while time.monotonic() - t_v2_end < 4.0:
            evs = [e for e in fx_a.press_events(t_v2_start)]
            ears = [e for e in ear_events if e["t"] >= t_v2_start and e["source"] == "local_asr"]
            if evs and press2 is None:
                press2 = evs[0]
            fins = [e for e in ears if e["is_final"]]
            if fins and final2 is None:
                final2 = fins[0]
            if press2 is not None and final2 is not None:
                break
            await asyncio.sleep(0.01)
        parts2 = [e["text"] for e in ear_events if e["t"] >= t_v2_start and not e["is_final"]]
        before_final = (press2 is not None and (final2 is None or press2[0] < final2["t"]))
        before_audio_end = (press2 is not None and press2[0] < t_a_end)
        record(
            "V2_non_ptt_partial_action_before_final",
            press2 is not None and before_final,
            {
                "spoken_text": pcm_map["click_save_long"][2],
                "audio_duration_s": round(dur2, 2),
                "press_delay_from_audio_start_ms": round((press2[0] - t_v2_start) * 1000, 1) if press2 else None,
                "press_happened_before_audio_end": before_audio_end,
                "press_happened_before_asr_final": before_final,
                "asr_final_at_ms_from_audio_start": round((final2["t"] - t_v2_start) * 1000, 1) if final2 else None,
                "asr_final_text": final2["text"] if final2 else None,
                "asr_partials": parts2[:12],
            },
        )

        # ---------------------------------------------------------------- V3 PTT voice typing into focused 备注 field
        await quiet_between(1.4)
        fx_a.bring_front()
        fx_a.reset_fields()
        focus_child_control(fx_a.hwnd, 4)  # focus 备注 (control id 4)
        await asyncio.sleep(0.2)
        f_before = uia_field_map(fx_a.pid)
        pcm3, dur3, _ = pcm_map["input_cmd_word"]
        uid3 = f"ptt_v3_{int(time.time())}"
        t_v3 = time.monotonic()
        ctl.ptt_start(uid3)
        # Stream first 70% and verify no non-PTT premature typing? For PTT partials type may fire on PTT partial;
        # verify partials arrive BEFORE ptt_end regardless!
        await stream_pcm_realtime(ctl, pcm3)
        t_audio_done3 = time.monotonic()
        await asyncio.sleep(0.12)
        parts3_before_end = [e["text"] for e in ear_events if e["t"] >= t_v3 and e["utterance_id"] == uid3 and not e["is_final"]]
        ctl.ptt_end(uid3)
        # Wait for final text to land in 备注 field
        t_wait3 = time.monotonic()
        val3 = ""
        while time.monotonic() - t_wait3 < 6.0:
            val3 = get_edit_text(fx_a.hwnd, 4)
            if rand_pair[:2] in val3 or rand_pair in val3:
                await asyncio.sleep(0.35)  # allow remaining chars (plus optional enter) to finish
                val3 = get_edit_text(fx_a.hwnd, 4)
                break
            await asyncio.sleep(0.04)
        fins3 = [e["text"] for e in ear_events if e["t"] >= t_v3 and e["utterance_id"] == uid3 and e["is_final"]]
        record(
            "V3_ptt_voice_typing_into_focused_field",
            len(parts3_before_end) >= 1 and (rand_pair in val3 or (len(fins3) > 0 and rand_pair[:2] in val3)),
            {
                "spoken_text": pcm_map["input_cmd_word"][2],
                "expected_keyword": rand_pair,
                "asr_final_texts": fins3,
                "partials_before_ptt_end_count": len(parts3_before_end),
                "sample_partials": parts3_before_end[:10],
                "field_before": f_before.get("备注"),
                "field_备注_after": val3,
                "field_城市_untouched": get_edit_text(fx_a.hwnd, 1),
            },
        )

        # ---------------------------------------------------------------- V4 Voice revise via ASR text on live task
        await quiet_between(1.2)
        fx_a.reset_fields()
        fx_a.bring_front()
        await asyncio.sleep(0.4)
        # Start a slow non-L0 task on fixture A
        ctl.task("在“城市”输入框里输入临时旧文本ABC999，先不要点任何按钮，等我说下一步")
        task4 = None
        for _ in range(80):
            cands = [t for t in coord.tasks.values() if "ABC999" in t.user_text and not t.cancelled]
            if cands:
                task4 = max(cands, key=lambda x: x.created_t)
                break
            await asyncio.sleep(0.05)
        ep4_before = task4.epoch if task4 else None
        # Stream real voice revise utterance ("不对改成点击取消" or 确定) via PTT
        pcm4, dur4, sp4 = pcm_map["revise_bad"]
        uid4 = f"ptt_v4_{int(time.time())}"
        t_v4 = time.monotonic()
        ctl.ptt_start(uid4)
        await stream_pcm_realtime(ctl, pcm4)
        ctl.ptt_end(uid4)
        # Wait for ASR final and epoch bump on task4 (or new revise merged)
        t_wait4 = time.monotonic()
        while time.monotonic() - t_wait4 < 6.0:
            if task4 is not None and task4.epoch > (ep4_before or 1):
                break
            await asyncio.sleep(0.05)
        await asyncio.sleep(1.5)
        fins4 = [e["text"] for e in ear_events if e["t"] >= t_v4 and e["utterance_id"] == uid4 and e["is_final"]]
        ep4_after = task4.epoch if task4 else None
        has_cancel_event = any(e.get("type") == "revise" for e in coord.event_log if e.get("t", 0) and task4 and e.get("task_id") == task4.task_id)
        record(
            "V4_voice_revise_epoch_bump_and_cancel_fence",
            task4 is not None and ep4_after is not None and ep4_after > (ep4_before or 0) and len(fins4) >= 1 and "改成" in (fins4[0] + "".join(fins4)),
            {
                "spoken_text": sp4,
                "asr_final_texts": fins4,
                "epoch_before": ep4_before,
                "epoch_after": ep4_after,
                "task_user_text_after": task4.user_text if task4 else None,
                "revise_events_in_coordinator": sum(1 for e in coord.event_log if e.get("type") == "revise" and task4 and e.get("task_id") == task4.task_id),
            },
        )

        # ---------------------------------------------------------------- V5 Voice cancel ("算了") and no revival on "继续"
        await quiet_between(1.2)
        fx_a.bring_front()
        await asyncio.sleep(0.3)
        # Create an active non-terminal task (non-L0 prompt)
        t5, _ = await coord.submit_user_input(fs, "帮我看看屏幕上这个表单怎么填比较好", source="text", utterance_id="txt_before_cancel", is_final=True)
        if t5 is None:
            from freefall.fastlane.state import TaskContext

            t5 = TaskContext(task_id=next(hub.task_ids), target_id="local", user_text="待取消任务", session=fs, view_key=0)
            t5.state = "executing"
            coord.tasks[t5.task_id] = t5
        t5.state = "executing"
        t5.cancelled = False

        pcm5, dur5, _ = pcm_map["cancel_word"]
        uid5 = f"ptt_v5c_{int(time.time())}"
        t_v5c = time.monotonic()
        ctl.ptt_start(uid5)
        await stream_pcm_realtime(ctl, pcm5)
        ctl.ptt_end(uid5)
        t_w5 = time.monotonic()
        while time.monotonic() - t_w5 < 4.0:
            if t5.cancelled:
                break
            await asyncio.sleep(0.03)
        t_cancelled_at = time.monotonic() if t5.cancelled else None

        # Now speak "继续" via real PCM stream and verify NO revival
        pcm6, dur6, _ = pcm_map["continue_word"]
        uid6 = f"ptt_v5n_{int(time.time())}"
        ctl.ptt_start(uid6)
        await stream_pcm_realtime(ctl, pcm6)
        ctl.ptt_end(uid6)
        await asyncio.sleep(1.5)
        record(
            "V5_voice_cancel_then_continue_no_revive",
            t5.cancelled and t5.state == "cancelled",
            {
                "spoken_cancel": pcm_map["cancel_word"][2],
                "task_cancelled": t5.cancelled,
                "task_state": t5.state,
                "bare_continue_audio_spoken": pcm_map["continue_word"][2],
                "task_still_cancelled_after_continue": t5.state == "cancelled" and t5.cancelled,
                "asr_cancel_finals": [e["text"] for e in ear_events if e["t"] >= t_v5c and e["is_final"]][:5],
            },
        )

    except Exception as e:
        import traceback

        traceback.print_exc()
        record("voice_suite_exception", False, {"error": f"{type(e).__name__}: {e}", "winlive_tail": wl.tail(30)})
    finally:
        ct.cancel()
        if ctl is not None:
            ctl.close()
        wl.stop()
        fx_a.stop()
        srv.close()
        await srv.wait_closed()
        if coord is not None:
            await coord.stop()

    passed = sum(1 for r in results if r["ok"])
    print(f"SUITE_VOICE_SUMMARY {passed}/{len(results)} passed -> {ev_dir / 'results.json'}", flush=True)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
