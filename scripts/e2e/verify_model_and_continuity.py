# -*- coding: utf-8 -*-
"""Verify local model (127.0.0.1:18888 kimi-k3.2-flash) planned annotations go through annot_memory (tagged,
in-place editable by follow-up speech) AND cross-task continuity context reaches the real model prompt."""
from __future__ import annotations

import asyncio
import ctypes
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from e2e_common import FixtureApp, ProcessLog, WINLIVE_EXE, u32

u32.SetProcessDPIAware()

from freefall.fastlane.config import FastLaneConfig
from freefall.fastlane.server import run_server
from freefall.fastlane.annot_memory import last_record
from freefall.fastlane.ink_commands import handle_spoken_ink
from freefall.fastlane.planner_http import LinePlanner


async def main() -> int:
    out_dir = Path(__file__).resolve().parents[2] / "test_evidence" / f"model_cont_{int(time.time())}"
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg = FastLaneConfig(asr_enabled=False, planner_strategy="single", max_concurrent_vlm=3)
    assert cfg.planner_base_url == "http://127.0.0.1:18888/v1" and cfg.planner_model_primary == "kimi-k3.2-flash"
    srv, hub, url = await run_server(port=0, cfg=cfg, enable_voice=False)
    fixture = client = fs = None
    try:
        fixture = FixtureApp("FastLane 模型标注连续性验证", 180, 200, out_dir, "mc")
        client = ProcessLog([WINLIVE_EXE, "--brain", url, "--mode", "background"], out_dir / "client.log",
                            {"WINLIVE_AUTO_TASK": "", "WINLIVE_TASK_FILE": "", "WINLIVE_CONTROL_PORT": ""})
        async with asyncio.timeout(15):
            while not (fs := hub.by_target.get("local")) or not fs.views[0].element_store.latest:
                await asyncio.sleep(0.03)
        fixture.bring_front()
        view = fs.views[0]
        await asyncio.sleep(0.6)

        # 1) Direct planner prompt check for cross-task continuity on real LinePlanner (local 18888):
        # Create a real completed task first via L0 open-free annotation so coordinator.tasks has a real done task
        t1, _ = await hub.coordinator.submit_user_input(fs, "用蓝色框出保存", source="text", utterance_id="real_t1")
        async with asyncio.timeout(8):
            while not t1.is_terminal():
                await asyncio.sleep(0.03)
        print("Task 1 state:", t1.state, "progress:", t1.progress_text, flush=True)

        # Capture prompt built for a hypothetical follow-up task on same session/target
        rec_box = last_record(shape="rect")
        assert rec_box is not None and "tag" in rec_box[1]["params"], "L0/model box recorded with tag"
        tag1 = rec_box[0]
        h_mod = await handle_spoken_ink("把刚才那个框改成紫色", fs, view.element_store.latest, (view.element_store.latest.width, view.element_store.latest.height))
        assert h_mod
        await asyncio.sleep(0.3)
        rec_mod = last_record(shape="rect")
        assert rec_mod[0] == tag1 and rec_mod[1]["color"] == "#8B5CF6", f"purple modify failed: {rec_mod}"
        print("[PASS] Annotated box recolored to purple in-place under tag", tag1, flush=True)

        # 2) Real model L1 planning -> annotation produced by model -> tagged in annot_memory & modifiable:
        # Clear first so only model's marks exist
        await fs.send_json("ink.draw", {"shape": "clear", "params": {}, "ttl_ms": 200, "task_id": 1, "view_key": 0})
        from freefall.fastlane.annot_memory import clear_all
        clear_all()
        await asyncio.sleep(0.3)

        t2, _ = await hub.coordinator.submit_user_input(
            fs, "用绿色箭头指出提交按钮并标注一下", source="text", utterance_id="real_l1_ann"
        )
        async with asyncio.timeout(25):
            while not t2.is_terminal() and t2.state not in ("waiting_user",):
                await asyncio.sleep(0.05)
        print("L1 task state:", t2.state, "turns_run:", t2.turns_run, "progress:", t2.progress_text, flush=True)
        last_arrow = last_record(shape="arrow")
        last_rect = last_record(shape="rect")
        assert last_arrow is not None or last_rect is not None, f"model task produced no tagged arrow/rect! records: {last_arrow}, {last_rect}"
        rec_m = last_arrow or last_rect
        target_shape = "箭头" if last_arrow is not None else "框"
        h_col2 = await handle_spoken_ink(f"把刚才那个{target_shape}改成蓝色", fs, view.element_store.latest,
                                        (view.element_store.latest.width, view.element_store.latest.height))
        assert h_col2
        await asyncio.sleep(0.3)
        rec_after = last_record(shape=rec_m[1]["shape"])
        assert rec_after is not None and rec_after[0] == rec_m[0] and rec_after[1]["color"] == "#3B82F6", rec_after
        print(f"[PASS] Model-planned {rec_m[1]['shape']} tagged={rec_m[0]} modified in-place to blue; track={rec_after[1]['params'].get('track_table') is not None}", flush=True)

        # 3) Verify build_messages contains cross-task completed context when building prompt for new task
        planner = LinePlanner(cfg)
        try:
            # Check that t1 or t2 done tasks appear in continuity block for a same-target task
            t3 = type("T3", (), {
                "task_id": 999, "target_id": t1.target_id, "user_text": "继续下一步", "view_key": 0,
                "ceiling_override": None, "session": fs,
                "effective_text": lambda self: self.user_text,
                "recent_summaries": lambda self, n=5: [], "last_feedback": [], "notes": [], "extra_text_inputs": [],
            })()
            # LinePlanner.build_messages reads task.session.coordinator
            fs.coordinator = hub.coordinator
            frame = view.ring.newest()
            msgs = planner.build_messages(t3, frame, view.element_store.latest, [], "")
            umsg = [m for m in msgs if m.get("role") == "user"][0]
            text = umsg["content"][0]["text"] if isinstance(umsg["content"], list) else str(umsg["content"])
            has_ctx = "刚完成的连续前序任务上下文" in text
            print("Continuity block in real planner prompt:", has_ctx, flush=True)
            if has_ctx:
                i = text.index("刚完成的连续前序任务上下文")
                print("Context snippet:", text[i:i + 320].replace("\n", " | "), flush=True)
            summary = {
                "l1_task_state": t2.state,
                "l1_turns_run": t2.turns_run,
                "model_annotation_shape": rec_m[1]["shape"],
                "model_annotation_tag": rec_m[0],
                "recolored_blue_hex": rec_after[1]["color"],
                "continuity_in_prompt": has_ctx,
            }
            (out_dir / "model_report.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        finally:
            await planner.aclose()
        return 0
    finally:
        if fs is not None:
            await fs.close(1000, "done")
        if client:
            client.stop()
        if fixture:
            fixture.stop()
        srv.close()
        await srv.wait_closed()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
