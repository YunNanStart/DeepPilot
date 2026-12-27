# -*- coding: utf-8 -*-
"""Benchmark progressive line-art sketch streaming on local relay: Kimi(low) vs DeepSeek(none) across 3 subjects."""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from freefall.fastlane.config import FastLaneConfig
from freefall.fastlane.sketch import map_norm_stroke_to_box, stream_sketch_events


async def bench_one(subject: str, model: str, effort: str, cfg: FastLaneConfig) -> dict:
    t0 = time.monotonic()
    done_strokes: dict[int, dict] = {}
    progress_map: dict[int, list] = {}
    first_ink_ms = None
    first_done_ms = None
    n_progress = 0
    async for ev in stream_sketch_events(subject, cfg, model=model, effort=effort, max_strokes=16):
        now_ms = round((time.monotonic() - t0) * 1000.0, 1)
        if first_ink_ms is None:
            first_ink_ms = now_ms
        if ev["kind"] == "progress":
            progress_map[ev["index"]] = ev["pts"]
            n_progress += 1
        elif ev["kind"] == "done":
            done_strokes[ev["index"]] = ev
            progress_map.pop(ev["index"], None)
            if first_done_ms is None:
                first_done_ms = now_ms
    total_ms = round((time.monotonic() - t0) * 1000.0, 1)
    strokes = [done_strokes[k] for k in sorted(done_strokes.keys())]
    return {
        "subject": subject, "model": model, "effort": effort,
        "first_ink_ms": first_ink_ms, "first_done_ms": first_done_ms, "total_ms": total_ms,
        "done_strokes": len(strokes), "progress_updates": n_progress, "strokes": strokes,
    }


async def render_preview(res: dict, out_dir: Path) -> None:
    from PIL import Image, ImageDraw

    im = Image.new("RGB", (720, 760), (255, 255, 255))
    d = ImageDraw.Draw(im)
    box = (40.0, 30.0, 680.0, 670.0)
    for s in res["strokes"]:
        pts = [(p[0], p[1]) for p in map_norm_stroke_to_box(s["pts"], box)]
        if len(pts) >= 2:
            d.line(pts, fill=(30, 36, 48), width=5, joint="curve")
            if s["closed"] and pts[-1] != pts[0]:
                d.line([pts[-1], pts[0]], fill=(30, 36, 48), width=5)
    fn = f"sketch_{res['model'].split('-')[0]}_{res['subject']}.png"
    im.save(str(out_dir / fn))
    slim = {k: v for k, v in res.items() if k != "strokes"}
    slim["png"] = fn
    return slim


async def main():
    out_dir = ROOT / "test_evidence" / f"sketch_bench_{int(time.time())}"
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg = FastLaneConfig()
    combos = [
        ("kimi-k3.2-flash", "low", ["小猫", "小狗", "一朵花"]),
        ("deepseek-v4.1-flash", "none", ["小猫", "小狗"]),
    ]
    summaries = []
    for model, eff, subjects in combos:
        for subj in subjects:
            r = await bench_one(subj, model, eff, cfg)
            slim = await render_preview(r, out_dir)
            summaries.append(slim)
            print(f"SKETCH_STREAM {model}({eff}) subj={subj}: first_ink={slim['first_ink_ms']}ms first_done={slim['first_done_ms']}ms total={slim['total_ms']}ms done_strokes={slim['done_strokes']}", flush=True)
    (out_dir / "summary.json").write_text(json.dumps({"dir": str(out_dir), "results": summaries}, ensure_ascii=False, indent=2), encoding="utf-8")
    print("SKETCH_BENCH_DIR=" + str(out_dir), flush=True)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
