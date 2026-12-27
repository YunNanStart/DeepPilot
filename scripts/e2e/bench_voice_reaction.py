"""Paced Chinese speech -> real streaming recognizer -> coordinator -> loopback.

No real desktop actions, microphone, or model requests. Use generated SAPI speech.
"""
import asyncio
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / p) for p in ("src", "tests", "tests/fastlane")]
from freefall.fastlane.asr_local import LocalASR
from freefall.fastlane.config import FastLaneConfig
from freefall.fastlane.ear import looks_like_asr_noise
from freefall.fastlane.instant_zh import normalize_spoken_commands
from freefall.types import Frame
from test_coordinator import _start_hub_with_coord, run_win
from voice_util import synthesize_pcm16_16k


async def bench():
    loop = asyncio.get_running_loop()
    events = []
    def heard(ev):
        events.append((time.perf_counter(), "final" if ev.is_final else "partial", ev.text))
        if looks_like_asr_noise(normalize_spoken_commands(ev.text)):
            events.append((time.perf_counter(), "noise-filter", ev.text))
            return
        coord._ear_event_from_thread(ev)

    async def offline(planner, intake, **kw):
        events.append((time.perf_counter(), "planner", kw["task"].planning_text()))
        await intake.finish()
        return {}

    asr = LocalASR(FastLaneConfig(asr_silence_s=0.32), heard, loop=loop)
    try:
        for sentence in sys.argv[1:] or ["打开记事本然后输入北京", "标注保存然后标注确定", "往下滚两格然后往上滚两格"]:
            pcm = synthesize_pcm16_16k(sentence, ROOT / ".cache/voice_cases")
            _, fs, coord, sim, cleanup = await _start_hub_with_coord(mode="drive")
            send = fs.send_json
            async def capture(kind, data, env_id=None):
                if kind in ("ink.draw", "computer.commands"):
                    line = data["cmds"][0]["line"] if "cmds" in data else data.get("params", {}).get("text")
                    events.append((time.perf_counter(), "dispatch", line))
                await send(kind, data, env_id=env_id)
            fs.send_json = capture
            try:
                events.clear()
                start = time.perf_counter()
                view = fs.views[0]
                with patch("freefall.fastlane.coordinator.produce_planner_into_intake", offline):
                    audio = pcm + bytes(32000)
                    for off in range(0, len(audio), 640):
                        if off % 3200 == 0:
                            frame = Frame(jpeg=b"fixture", width=1280, height=720, t=fs.clock.now(),
                                          changed=False, meta={"client_ts": fs.clock.now(), "display_id": 1})
                            view.ring.push(frame, seq=view.ring.seq+1)
                            view.element_store.latest.frame_seq = view.ring.seq-1
                        asr.feed_pcm16("local", audio[off:off+640])
                        await asyncio.sleep(max(0, start + (off+640)/32000 - time.perf_counter()))
                    await asyncio.sleep(0.2)
                print(sentence, " / ".join(f"{(t-start)*1000:.0f}ms {k} {v}" for t,k,v in events), flush=True)
            finally:
                await cleanup()
    finally:
        asr.stop()


if __name__ == "__main__":
    # This process has no desktop client. Keep simulator resource locks
    # separate from any live desktop session during an offline benchmark.
    with tempfile.TemporaryDirectory() as tmp, patch(
        "freefall.fastlane.coordinator.lock_path", return_value=Path(tmp) / "simulation.lock"
    ):
        run_win(bench())
