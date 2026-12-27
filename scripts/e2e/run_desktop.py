# -*- coding: utf-8 -*-
"""Real E2E Suite 1: real FastLane brain + real freefall-winlive.exe + real Flash models + real Windows GUI.

Covers:
- L0 zero-LLM named click latency & planner call count == 0
- L1 runtime-random string multi-step task in fixture A ("城市" + "保存")
- L1 generalized rephrasing on a second layout/window (fixture B "备注" + "保存") & cross-PID isolation
- Dry-run mode ceiling: zero real GUI injection
- Real revise ("不对，改成...") epoch/plan_round_id fence & cancel fence on live model planning
"""
from __future__ import annotations

import asyncio
import json
import random
import string
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_common import (  # noqa: E402
    ControlClient, FixtureApp, ProcessLog, WINLIVE_EXE, desktop_unlocked, dialog_button_click, edit_hwnd,
    find_confirm_dialog, find_top_windows, free_port, get_edit_text, set_edit_text, uia_dump_powershell,
)
import logging  # noqa: E402

import freefall.fastlane.coordinator as coord_mod  # noqa: E402
from freefall.fastlane.config import FastLaneConfig  # noqa: E402
from freefall.fastlane.server import run_server  # noqa: E402


def rand_token(n: int = 10) -> str:
    pool = string.ascii_letters + string.digits
    return "".join(random.SystemRandom().choices(pool, k=n))


async def main() -> int:
    ev_dir = Path(__file__).resolve().parents[2] / "test_evidence" / f"desktop_{int(time.time())}"
    ev_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[
            logging.FileHandler(ev_dir / "brain_py.log", encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
        force=True,
    )
    results: list[dict] = []

    async def quiesce_tasks(hub_obj):
        """Stop all non-terminal tasks cleanly so next scenario never races leftover execution."""
        for t in list(coord.tasks.values()):
            if not t.cancelled and not t.is_terminal():
                await coord._cancel_task(t)
        await asyncio.sleep(0.45)

    def record(name: str, ok: bool, detail: dict):
        row = {"name": name, "ok": bool(ok), "t": time.time(), **detail}
        results.append(row)
        (ev_dir / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[{'PASS' if ok else 'FAIL'}] {name}: {json.dumps(detail, ensure_ascii=False)[:700]}", flush=True)

    if not desktop_unlocked():
        record("preflight_desktop_unlocked", False, {"reason": "Windows input desktop locked"})
        return 2

    # Track LLM lane starts and planner turn stats per task (observational wrappers only)
    lane_calls: list[tuple[float, int, str]] = []
    turn_stats_log: list[tuple[float, dict]] = []

    cfg = FastLaneConfig(planner_strategy="race", asr_enabled=True)
    srv, hub, url = await run_server(port=0, cfg=cfg, owner_only=False, enable_voice=True)
    port = url.split(":")[-1].split("/")[0]
    print("BRAIN_READY", url, flush=True)

    coord = hub.coordinator
    orig_run_lane = coord.planner._run_lane

    async def wrapped_run_lane(*args, **kwargs):
        # Signature: (self_bound, model, effort, messages, width, height, elements, task_id, ...)
        try:
            model = args[1] if len(args) > 1 else kwargs.get("model", "?")
            task_id = args[7] if len(args) > 7 else kwargs.get("task_id", 0)
        except Exception:
            model, task_id = "?", 0
        lane_calls.append((time.monotonic(), int(task_id or 0), str(model)))
        return await orig_run_lane(*args, **kwargs)

    coord.planner._run_lane = wrapped_run_lane

    orig_produce = coord_mod.produce_planner_into_intake

    async def wrapped_produce(*args, **kwargs):
        st = await orig_produce(*args, **kwargs)
        turn_stats_log.append((time.monotonic(), dict(st or {})))
        return st

    coord_mod.produce_planner_into_intake = wrapped_produce

    fx_a = FixtureApp("测试窗口甲", 50, 70, ev_dir, "A")
    fx_b = FixtureApp("测试窗口乙", 760, 80, ev_dir, "B")
    ctl_port = free_port()
    wl = ProcessLog(
        [WINLIVE_EXE, "--brain", url, "--mode", "drive", "--control-port", str(ctl_port)],
        ev_dir / "winlive_drive.log",
    )
    ctl = None
    auto_confirm = {"enabled": True, "log": [], "seen": set()}

    async def confirm_user_sim():
        """Simulate a human at the native confirm dialog for functional scenarios.

        Waits 0.55s (>400ms client quiet window) then clicks the real OK/Cancel button.
        """
        while True:
            try:
                if auto_confirm["enabled"]:
                    for cid in list(hub.confirm_broker.user_pending.keys()):
                        if cid in auto_confirm["seen"]:
                            continue
                        entry = hub.confirm_broker.user_pending.get(cid)
                        if entry is None:
                            continue
                        auto_confirm["seen"].add(cid)
                        t_seen = time.monotonic()
                        cmd_line = entry.cmd_line
                        await asyncio.sleep(0.55)
                        # Ensure ticket still pending and not withdrawn
                        if cid not in hub.confirm_broker.user_pending:
                            auto_confirm["log"].append({"cid": cid, "cmd_line": cmd_line, "outcome": "withdrawn_before_click"})
                            continue
                        dlg = find_confirm_dialog()
                        clicked = False
                        if dlg:
                            clicked = dialog_button_click(dlg[0], "允许执行")
                        auto_confirm["log"].append({
                            "cid": cid, "cmd_line": cmd_line, "wait_ms": round((time.monotonic() - t_seen) * 1000, 1),
                            "dialog_found": bool(dlg), "clicked_ok": clicked,
                        })
                else:
                    await asyncio.sleep(0.1)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                auto_confirm["log"].append({"error": str(e)})
            await asyncio.sleep(0.08)

    confirm_task = asyncio.create_task(confirm_user_sim())
    try:
        # Wait for session + first frame + AX table
        fs = None
        t_wait0 = time.monotonic()
        while time.monotonic() - t_wait0 < 15:
            fs = hub.by_target.get("local")
            if fs is not None and not fs.closed and fs.views[0].ring.newest() is not None:
                break
            await asyncio.sleep(0.1)
        if fs is None or fs.closed:
            record("winlive_session_connect", False, {"tail": wl.tail(30)})
            return 2

        ctl = ControlClient(ctl_port)
        # Wait for element table of foreground window
        await asyncio.sleep(1.2)
        record("winlive_session_connect", True, {
            "session_id": fs.session_id,
            "mode_ceiling": fs.mode_ceiling,
            "frames_buffered": len(fs.views[0].ring.frames) if hasattr(fs.views[0].ring, "frames") else "ok",
            "latest_frame_wh": [fs.views[0].ring.newest().width, fs.views[0].ring.newest().height],
            "asr_ready": coord.asr is not None,
        })

        # ---------------------------------------------------------------- S1 L0 click zero LLM
        fx_b.bring_front()
        await asyncio.sleep(0.35)
        fx_a.bring_front()
        await asyncio.sleep(0.55)  # AX table refresh for A
        fx_a.reset_fields()
        n_press0 = len(fx_a.press_events(0))
        lc0 = len(lane_calls)
        t0 = time.monotonic()
        ctl.task("点击保存")
        press_hit = None
        while time.monotonic() - t0 < 6.0:
            evs = fx_a.press_events(t0 - 0.05)
            if evs:
                press_hit = evs[0]
                break
            await asyncio.sleep(0.005)
        t_found = time.monotonic()
        # Find the L0 task context
        l0_tasks = [t for t in coord.tasks.values() if t.user_text == "点击保存"]
        t_l0 = max(l0_tasks, key=lambda x: x.created_t) if l0_tasks else None
        if t_l0 is not None:
            for _ in range(40):
                if t_l0.state in ("done", "failed", "cancelled", "waiting_user", "paused"):
                    break
                await asyncio.sleep(0.05)
        l0_lanes = [c for c in lane_calls[lc0:] if t_l0 is None or c[1] == t_l0.task_id]
        lat_ms = (press_hit[0] - t0) * 1000.0 if press_hit else None
        record(
            "S1_L0_click_named_zero_llm",
            press_hit is not None and press_hit[1].find("label=保存") >= 0 and len(l0_lanes) == 0 and (lat_ms or 9999) < 1200,
            {
                "latency_ms": round(lat_ms, 2) if lat_ms is not None else None,
                "fixture_event": press_hit[1] if press_hit else None,
                "llm_lane_calls_for_task": len(l0_lanes),
                "task_state": t_l0.state if t_l0 else None,
                "task_progress": t_l0.progress_text if t_l0 else None,
                "winlive_tail": wl.tail(6),
            },
        )

        await quiesce_tasks(hub)
        # ---------------------------------------------------------------- S2 L1 random string -> 城市 -> 保存
        tok = rand_token(11)
        fx_a.reset_fields()
        fx_a.bring_front()
        await asyncio.sleep(0.45)
        lc1 = len(lane_calls)
        st1 = len(turn_stats_log)
        t1 = time.monotonic()
        ctl.task(f"在“城市”输入框里输入 {tok}，然后点击“保存”按钮")
        hit2 = None
        while time.monotonic() - t1 < 45.0:
            for t_ev, line in fx_a.press_events(t1 - 0.05):
                if "label=保存" in line and f"field1={tok}" in line:
                    hit2 = (t_ev, line)
                    break
            if hit2:
                break
            await asyncio.sleep(0.05)
        actual_city = get_edit_text(fx_a.hwnd, 1)
        lanes_s2 = lane_calls[lc1:]
        stats_s2 = [s for _, s in turn_stats_log[st1:]]
        record(
            "S2_L1_random_city_token_and_save",
            hit2 is not None and actual_city == tok,
            {
                "random_token": tok,
                "end_to_end_ms": round((hit2[0] - t1) * 1000, 1) if hit2 else None,
                "fixture_event": hit2[1] if hit2 else (fx_a.press_events(t1 - 0.05)[-1][1] if fx_a.press_events(t1 - 0.05) else None),
                "field1_readback": actual_city,
                "llm_lane_calls": len(lanes_s2),
                "models_seen": sorted({c[2] for c in lanes_s2}),
                "auto_confirms": auto_confirm["log"][-6:],
                "tasks_snapshot": [{"id": t.task_id, "state": t.state, "fb": t.last_feedback[-3:], "user_text": t.user_text[:60]} for t in coord.tasks.values() if t.created_t >= t1 - 1],
                "turns": [
                    {
                        "winner": s.get("winner_lane"),
                        "total_ms": round(s.get("total_ms", 0), 1),
                        "cmd_count": s.get("commands_enqueued"),
                        "lanes": {k: {"model": v.get("model"), "tfcl_ms": round(v["tfcl_ms"], 1) if v.get("tfcl_ms") else None, "ttft_ms": round(v["ttft_ms"], 1) if v.get("ttft_ms") else None, "cache_hit_tokens": v.get("cache_hit_tokens"), "err": v.get("error"), "raw": (v.get("raw_head") or "")[:160]} for k, v in (s.get("lanes") or {}).items()},
                    }
                    for s in stats_s2[:4]
                ],
            },
        )

        await quiesce_tasks(hub)
        # ---------------------------------------------------------------- S3 multi-layout fixture B + rephrasing
        tok_b = rand_token(10)
        phrasing = random.SystemRandom().choice([
            lambda s: f"帮我在备注里填上 {s}，填完点一下保存按钮",
            lambda s: f"把备注栏写成 {s} 然后点保存",
            lambda s: f"请在“备注”框输入 {s}，接着点击“保存”",
        ])(tok_b)
        fx_b.reset_fields()
        fx_b.bring_front()
        await asyncio.sleep(0.6)
        n_a_before = len(fx_a.press_events(0))
        t3 = time.monotonic()
        ctl.task(phrasing)
        hit3 = None
        while time.monotonic() - t3 < 45.0:
            for t_ev, line in fx_b.press_events(t3 - 0.05):
                if "label=保存" in line and f"field2={tok_b}" in line:
                    hit3 = (t_ev, line)
                    break
            if hit3:
                break
            await asyncio.sleep(0.05)
        note_b = get_edit_text(fx_b.hwnd, 4)
        # Ensure no B-content typed into A
        a_untouched = all("field1=" not in line or tok_b not in line for _, line in fx_a.press_events(t3 - 0.05))
        record(
            "S3_L1_rephrased_on_second_window_isolated",
            hit3 is not None and note_b == tok_b and a_untouched,
            {
                "phrasing": phrasing,
                "token": tok_b,
                "end_to_end_ms": round((hit3[0] - t3) * 1000, 1) if hit3 else None,
                "fixture_B_event": hit3[1] if hit3 else (fx_b.press_events(t3 - 0.05)[-1][1] if fx_b.press_events(t3 - 0.05) else None),
                "B_field2_readback": note_b,
                "B_last_presses": [l for _, l in fx_b.press_events(t3 - 0.05)[-4:]],
                "A_untouched_by_B_token": a_untouched,
            },
        )

        await quiesce_tasks(hub)
        # ---------------------------------------------------------------- S4 Dry-run ceiling zero injection
        fx_a.reset_fields()
        fx_a.bring_front()
        await asyncio.sleep(0.4)
        t4 = time.monotonic()
        ctl.task("点击保存", mode="dry-run")
        dry_tasks = []
        await asyncio.sleep(1.0)
        for _ in range(120):
            dry_tasks = [t for t in coord.tasks.values() if t.ceiling_override == "dry-run" and t.user_text == "点击保存" and t.created_t >= t4 - 2.0]
            if dry_tasks and all(t.state in ("done", "failed", "cancelled", "waiting_user", "paused") for t in dry_tasks):
                break
            await asyncio.sleep(0.15)
        s4_presses = fx_a.press_events(t4)
        dry_tasks = [t for t in coord.tasks.values() if t.ceiling_override == "dry-run" and t.created_t >= t4 - 2.0]
        record(
            "S4_dry_run_zero_real_injection",
            len(s4_presses) == 0,
            {
                "presses_during_dry_run": len(s4_presses),
                "task_states": [{"id": t.task_id, "state": t.state, "done_steps": t.counts_done, "text": t.user_text} for t in dry_tasks],
            },
        )

        await quiesce_tasks(hub)
        # ---------------------------------------------------------------- S5 Live revise epoch fence ("不对，改成...")
        fx_a.reset_fields()
        print("DEBUG_S5_city_after_reset=", repr(get_edit_text(fx_a.hwnd, 1)), flush=True)
        fx_a.bring_front()
        await asyncio.sleep(0.45)
        old_tok = rand_token(8)
        new_tok = rand_token(9)
        t5 = time.monotonic()
        ctl.task(f"在“城市”输入框里输入 {old_tok}，接着在备注框输入 旧备注{old_tok}，先不要点保存")
        task5 = None
        for _ in range(100):
            cands = [t for t in coord.tasks.values() if old_tok in t.user_text and t.created_t >= t5 - 1.0]
            if cands:
                task5 = max(cands, key=lambda x: x.created_t)
                break
            await asyncio.sleep(0.05)
        ep_before = task5.epoch if task5 else 0
        pr_before = task5.plan_round_id if task5 else ""
        # Revise quickly (before model finishes typing old_tok into 城市, or mid-execution)
        await asyncio.sleep(0.5)
        n_press_before_rev = len(fx_a.press_events(0))
        await coord.submit_user_input(
            fs, f"不对，改成把“城市”框清空后只输入 {new_tok}（只要这几个字符，不要追加旧字）并点击保存",
            source="local_asr", utterance_id=f"revise_{rand_token(6)}", is_final=True, view_key=0,
        )
        ep_after = task5.epoch if task5 else 0
        t_rev_time = time.monotonic()
        settle_deadline = time.monotonic() + 40
        last_save_line = None
        while time.monotonic() < settle_deadline:
            for _t_ev, line in fx_a.press_events(t_rev_time):
                if "label=保存" in line:
                    last_save_line = line
            # Once the revised task settles in done (or a clean exact save has occurred and task done), stop
            if last_save_line and task5.state == "done":
                break
            await asyncio.sleep(0.15)
        city_after_revise = get_edit_text(fx_a.hwnd, 1)
        post_rev_presses = [line for _, line in fx_a.press_events(t_rev_time)]
        save_lines = [l for l in post_rev_presses if "label=保存" in l]
        final_save_exact = bool(save_lines and f"field1={new_tok} " in save_lines[-1])
        cancels = sum(1 for ev in coord.event_log if ev.get("type") == "revise" and ev.get("task_id") == (task5.task_id if task5 else -1))
        record(
            "S5_live_revise_epoch_and_cancel_fence",
            task5 is not None and ep_after > ep_before and task5.plan_round_id != pr_before and final_save_exact and city_after_revise == new_tok,
            {
                "old_token": old_tok,
                "new_token": new_tok,
                "epoch_before": ep_before,
                "epoch_after": ep_after,
                "plan_round_changed": task5.plan_round_id != pr_before if task5 else None,
                "revise_fence_events": cancels,
                "final_save_exact": final_save_exact,
                "post_revise_presses": post_rev_presses[-8:],
                "city_after_revise": city_after_revise,
                "task_state": task5.state if task5 else None,
            },
        )

    except Exception as e:
        import traceback

        traceback.print_exc()
        record("suite_exception", False, {"error": f"{type(e).__name__}: {e}", "winlive_tail": wl.tail(30)})
    finally:
        confirm_task.cancel()
        if ctl is not None:
            ctl.close()
        wl.stop()
        fx_a.stop()
        fx_b.stop()
        srv.close()
        await srv.wait_closed()
        if coord is not None:
            await coord.stop()

    passed = sum(1 for r in results if r["ok"])
    print(f"SUITE_DESKTOP_SUMMARY {passed}/{len(results)} passed -> {ev_dir / 'results.json'}", flush=True)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
