# -*- coding: utf-8 -*-
"""Benchmark planner model strategies on local relay 127.0.0.1:18888 (race vs single DeepSeek none vs single Kimi low)."""
from __future__ import annotations

import asyncio
import io
import json
import statistics
import sys
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from freefall.elements import ElementTable
from freefall.fastlane.config import FastLaneConfig
from freefall.fastlane.planner_http import LinePlanner, produce_planner_into_intake
from freefall.fastlane.state import TaskContext
from freefall.types import Frame


class _Intake:
    def __init__(self, table, view_state):
        self.items: list[str] = []
        self.basis_table = table
        self.view_state = view_state
        self.mode_ceiling = "drive"
        self.closed = False
        self.plan_round_id = "pr_bench"
        self.commands_enqueued = 0

    async def enqueue_command(self, cmd, **kw):
        self.items.append(getattr(cmd, "raw", str(cmd)))
        self.commands_enqueued += 1
        return "queued"

    async def finish(self):
        pass


async def one_turn(strategy: str, primary: str, secondary: str, frame, table, idx: int):
    cfg = FastLaneConfig(
        planner_strategy=strategy,
        planner_model_primary=primary,
        planner_model_secondary=secondary,
    )
    planner = LinePlanner(cfg)
    sess = SimpleNamespace(target_id="local", closed=False, current_route=None)
    task = TaskContext(
        task_id=int(time.time() * 1000) % 900000 + idx + 1,
        target_id="local", user_text="把备注框里填上HELLO123并点击保存", session=sess, view_key=0,
    )
    vs = SimpleNamespace(table_meta={}, default_pid=None, default_pid_start=None)
    intake = _Intake(table, vs)
    intake.plan_round_id = task.plan_round_id
    t0 = time.monotonic()
    st = await produce_planner_into_intake(
        planner, intake,
        task=task, basis_frame=frame, basis_table=table,
        extra_images=[], extra_instruction="",
    )
    dt_ms = (time.monotonic() - t0) * 1000.0
    lanes = st.get("lanes") or {}
    tfcls = {k: round((v.get("tfcl_ms") or 0), 1) for k, v in lanes.items() if isinstance(v, dict)}
    ttfts = {k: round((v.get("ttft_ms") or 0), 1) for k, v in lanes.items() if isinstance(v, dict)}
    return {"total_ms": round(dt_ms, 1), "ttft": ttfts, "tfcl": tfcls, "cmds": intake.items[:3], "winner": st.get("winner_lane")}


async def main():
    im_img = Image_new()
    buf = io.BytesIO()
    im_img.save(buf, format="JPEG", quality=70)
    jpeg = buf.getvalue()
    print(f"BENCH_JPEG_BYTES={len(jpeg)}", flush=True)

    frame = Frame(jpeg=jpeg, width=1600, height=1000, t=time.monotonic(), changed=False, meta={"display": 0})
    els = {}
    for i in range(60):
        els[i + 1] = {
            "role": "button" if i % 3 == 0 else "field",
            "title": f"保存{i}" if i % 3 == 0 else f"备注{i}",
            "x": 80 + (i % 8) * 180, "y": 60 + (i // 8) * 110, "w": 90, "h": 32,
        }
    table = ElementTable(table="tb_bench", frame_seq=1, width=1600, height=1000, elements=els)

    configs = [
        ("race_kimi_low_vs_deepseek_none", "race", "kimi-k3.2-flash", "deepseek-v4.1-flash"),
        ("single_deepseek_none", "single", "deepseek-v4.1-flash", "kimi-k3.2-flash"),
        ("single_kimi_low", "single", "kimi-k3.2-flash", "deepseek-v4.1-flash"),
    ]
    out = {}
    for name, strat, p, s in configs:
        runs = []
        for i in range(3):
            r = await one_turn(strat, p, s, frame, table, i * 7)
            runs.append(r)
        totals = sorted(r["total_ms"] for r in runs)
        out[name] = {"runs": runs, "median_total_ms": statistics.median(totals), "min_total_ms": min(totals)}
        print(f"BENCH {name}: median={out[name]['median_total_ms']}ms min={min(totals)}ms runs={runs}", flush=True)

    (ROOT / "test_evidence/model_bench.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")


def Image_new():
    from PIL import Image, ImageDraw

    im = Image.new("RGB", (1600, 1000), (245, 247, 250))
    d = ImageDraw.Draw(im)
    for i in range(40):
        d.rectangle((60, 40 + i * 23, 1500, 58 + i * 23), fill=(225, 230, 238))
        d.text((75, 42 + i * 23), f"Element row {i} label text button field", fill=(30, 35, 45))
    return im


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
