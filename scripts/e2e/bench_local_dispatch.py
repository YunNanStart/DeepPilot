"""Loopback FastLane benchmark. No desktop input, microphone or planner calls."""
import asyncio
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / p) for p in ("src", "tests", "tests/fastlane")]

from freefall.types import Frame
from test_coordinator import _start_hub_with_coord, run_win


async def bench():
    _, fs, coord, sim, cleanup = await _start_hub_with_coord(mode="drive")
    try:
        view = fs.views[0]
        for lag in (0, 1):
            times = []
            for i in range(21):
                seq = view.ring.seq + 1
                view.ring.push(Frame(jpeg=b"fixture", width=1280, height=720, t=fs.clock.now(),
                                     changed=True, meta={"client_ts": fs.clock.now(), "display_id": 1}), seq=seq)
                view.element_store.latest.frame_seq = seq - lag
                start = time.perf_counter()
                task, _ = await coord.submit_user_input(
                    fs, "打开记事本", source="text", utterance_id=f"bench-{seq}"
                )
                async with asyncio.timeout(3):
                    while not sim.commands or sim.commands[-1]["task_id"] != task.task_id:
                        await asyncio.sleep(0.001)
                    times.append((time.perf_counter() - start) * 1000)
                    await task.loop_task
                assert task.state == "done" and task.turns_run == 0
            samples = sorted(times[1:])
            print(f"AX lag={lag} frames, n=20, median={statistics.median(samples):.2f}ms, "
                  f"p95={samples[18]:.2f}ms")
    finally:
        await cleanup()


if __name__ == "__main__":
    run_win(bench())
