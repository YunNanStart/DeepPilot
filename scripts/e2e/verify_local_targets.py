"""Windows smoke test. Only UIA writes to this script's own temporary fixture."""
import asyncio
import ctypes
from ctypes import wintypes
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from e2e_common import FixtureApp, ProcessLog, WINLIVE_EXE, find_top_windows, uia_field_map, u32

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from freefall.fastlane.config import FastLaneConfig
from freefall.fastlane.server import run_server


def rect(hwnd):
    r = wintypes.RECT()
    if not u32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(r)):
        return None
    return (r.left, r.top, r.right, r.bottom)


async def smoke(directory: Path):
    cfg = FastLaneConfig(asr_enabled=False, planner_base_url="http://127.0.0.1:1/v1")
    srv, hub, url = await run_server(port=0, cfg=cfg, enable_voice=False)
    fixture = client = None
    try:
        fixture = FixtureApp("FastLane local targets", 160, 220, directory, "local")
        exe = sys.argv[1] if len(sys.argv) > 1 else WINLIVE_EXE
        env = {k: "" for k in ("WINLIVE_AUTO_TASK", "WINLIVE_TASK_FILE", "WINLIVE_CONTROL_PORT")}
        client = ProcessLog([exe, "--brain", url, "--mode", "background"], directory / "client.log", env)
        async with asyncio.timeout(12):
            while not (fs := hub.by_target.get("local")) or not fs.views[0].element_store.latest:
                await asyncio.sleep(0.02)
        view = fs.views[0]
        send = fs.send_json
        marks = []

        async def checked_send(kind, data, env_id=None):
            if kind == "computer.commands":
                for c in data["cmds"]:
                    if c["channel"] != "uia" or c["pid"] != fixture.pid:
                        raise RuntimeError("refusing input outside test fixture")
            if kind == "ink.draw":
                marks.append(data)
            await send(kind, data, env_id=env_id)

        fs.send_json = checked_send
        request = fs.request_pend
        splits = []
        async def timed_request(key, kind, wait_timeout, data):
            sent = time.perf_counter()
            result = await request(key, kind, wait_timeout, data)
            if kind == "computer.commands":
                splits.append((sent, time.perf_counter()))
            return result
        fs.request_pend = timed_request

        async def submit(text, uid):
            splits.clear()
            started = time.perf_counter()
            task, _ = await hub.coordinator.submit_user_input(fs, text, source="text", utterance_id=uid)
            async with asyncio.timeout(5):
                while not task.is_terminal() and task.state not in ("waiting_user", "paused"):
                    await asyncio.sleep(0.01)
            assert task.turns_run == 0 and task.state == "done", (task.state, task.progress_text)
            assert not task.counts_failed and task.counts_done, task.commit_log
            end = time.perf_counter()
            if splits:
                sent, received = splits[0]
                print(f"{uid} pre-send {(sent-started)*1000:.1f} ms, UIA roundtrip {(received-sent)*1000:.1f} ms, "
                      f"post-receipt {(end-received)*1000:.1f} ms, total {(end-started)*1000:.1f} ms")

        fixture.bring_front()
        retry_at = time.monotonic() + 1.0
        async with asyncio.timeout(12):
            while True:
                table = view.element_store.latest
                meta = view.table_meta[table.table]
                if (fixture.pid in meta["el_proc"].values() and table.frame_seq >= 3
                        and (fs.foreground or {}).get("pid") == fixture.pid):
                    break
                if time.monotonic() >= retry_at and u32.GetForegroundWindow() != fixture.hwnd:
                    fixture.bring_front()
                    retry_at = float("inf")
                await asyncio.sleep(0.03)
        await submit("当前窗口在城市输入框里输入北京", "field")
        assert uia_field_map(fixture.pid).get("城市") == "北京"
        await submit("当前窗口把城市输入框改成上海", "change")
        assert uia_field_map(fixture.pid).get("城市") == "上海"
        await submit("当前窗口点击保存", "save")
        assert any("id=11" in line for _, line in fixture.press_events())
        print("UIA field readback and save button event passed")
        # Track only our client's transparent pointer. Both actions are UIA
        # invocations on the fixture, no OS mouse events are generated.
        await asyncio.sleep(0.08)
        ptr = find_top_windows(pid=client.proc.pid, title_sub="FastLane AI Cursor")
        assert ptr
        hwnd = ptr[0][0]
        samples = [rect(hwnd)[0]]
        async def sample_position():
            while True:
                x = rect(hwnd)[0]
                if x != samples[-1]:
                    samples.append(x)
                await asyncio.sleep(0.001)
        sampler = asyncio.create_task(sample_position())
        try:
            await submit("当前窗口点击确定", "ok")
            await asyncio.sleep(0.08)
        finally:
            sampler.cancel()
            await asyncio.gather(sampler, return_exceptions=True)
        assert any("id=10" in line for _, line in fixture.press_events())
        assert samples[0] > samples[-1] and samples == sorted(samples, reverse=True), samples
        print("AI cursor x samples:", samples)
        await asyncio.sleep(0.3)
        t0 = time.perf_counter()
        await submit("当前窗口用蓝色圈出保存和确定", "ink")
        assert len(marks) == 2
        async with asyncio.timeout(2):
            while True:
                windows = find_top_windows(pid=client.proc.pid, title_sub="FastLane Ink Overlay")
                if len(windows) == 2:
                    break
                await asyncio.sleep(0.005)
        print(f"Two visible ink windows in {(time.perf_counter() - t0) * 1000:.1f} ms")
        before = sorted(rect(h) for h, _, _ in windows)
        x, y, right, bottom = rect(fixture.hwnd)
        t0 = time.perf_counter()
        assert u32.MoveWindow(wintypes.HWND(fixture.hwnd), x + 110, y + 60, right-x, bottom-y, True)
        async with asyncio.timeout(4):
            while True:
                visible = find_top_windows(pid=client.proc.pid, title_sub="FastLane Ink Overlay")
                after = sorted(rect(h) for h, _, _ in visible)
                if len(after) == 2 and all(abs(b[0]-a[0]-110) <= 3 and abs(b[1]-a[1]-60) <= 3
                                           for a, b in zip(before, after)):
                    break
                await asyncio.sleep(0.01)
        print(f"Both marks followed +110,+60 px in {(time.perf_counter()-t0)*1000:.1f} ms")
        u32.ShowWindow(fixture.hwnd, 0)
        async with asyncio.timeout(3):
            while find_top_windows(pid=client.proc.pid, title_sub="FastLane Ink Overlay"):
                await asyncio.sleep(0.02)
        print("Marks automatically hidden on loss of target")
        await hub.coordinator.submit_user_input(fs, "清除标注", source="text", utterance_id="clear")
        # Move only our own window under the pointer, never the user's mouse.
        pointer = wintypes.POINT()
        u32.GetCursorPos(ctypes.byref(pointer))
        if 120 < pointer.x < u32.GetSystemMetrics(0)-120 and 100 < pointer.y < u32.GetSystemMetrics(1)-100:
            u32.ShowWindow(fixture.hwnd, 5)
            fixture.bring_front()
            l, t, r, b = rect(u32.GetDlgItem(fixture.hwnd, 11))
            wx, wy, wr, wb = rect(fixture.hwnd)
            assert u32.MoveWindow(fixture.hwnd, wx + pointer.x - (l+r)//2, wy + pointer.y - (t+b)//2, wr-wx, wb-wy, True)
            l, t, r, b = rect(u32.GetDlgItem(fixture.hwnd, 11))
            assert l < pointer.x < r and t < pointer.y < b, (pointer.x, pointer.y, l, t, r, b)
            await hub.coordinator.submit_user_input(fs, "开启实时检测", source="text", utterance_id="watch")
            async with asyncio.timeout(5):
                while True:
                    boxes = find_top_windows(pid=client.proc.pid, title_sub="FastLane Ink Overlay")
                    if len(boxes) == 1:
                        l, t, r, b = rect(boxes[0][0])
                        if l < pointer.x < r and t < pointer.y < b:
                            break
                    await asyncio.sleep(0.02)
            await hub.coordinator.submit_user_input(fs, "关闭实时检测", source="text", utterance_id="stop")
            await asyncio.sleep(0.15)
            assert not find_top_windows(pid=client.proc.pid, title_sub="FastLane Ink Overlay")
            print("Pointer detection and stop passed")
        await fs.send_json("say", {"text": "test"})
        await asyncio.sleep(0.1)
        assert not find_top_windows(pid=client.proc.pid, title_sub="Cursor Caption")
        for level in (20, 64, 32, 80, 45, 16, 36, 94, 70, 28, 40, 65, 37, 18, 12):
            await fs.send_json("fl.mic.level", {"level": level})
            await asyncio.sleep(0.033)
        if len(sys.argv) > 2:
            from PIL import ImageGrab
            cx = u32.GetSystemMetrics(0) // 2
            ImageGrab.grab((cx-114, 5, cx+114, 70), include_layered_windows=True).save(sys.argv[2])
        # UI only. There is no pending action attached to this test request.
        await fs.send_json("confirm.request", dict(confirm_id="display_only", cmd_id="test", task_id=99,
            epoch=1, revision=1, view_key=0, channel="uia", element_table="", element_n=0,
            cmd_line="test", target_label="fixture", summary="test", risk_reason="test", payload_sha256="0"*64, countdown_s=5))
        t0 = time.perf_counter()
        await asyncio.sleep(0.4)
        assert find_top_windows(pid=client.proc.pid, title_sub="安全确认")
        if len(sys.argv) > 2:
            ImageGrab.grab((cx-114, 5, cx+114, 70), include_layered_windows=True).save(
                Path(sys.argv[2]).with_name("fastlane-ring.png"))
        async with asyncio.timeout(6):
            while find_top_windows(pid=client.proc.pid, title_sub="安全确认"):
                await asyncio.sleep(0.02)
        elapsed = time.perf_counter()-t0
        assert 4.9 < elapsed < 5.6, elapsed
        print(f"Confirmation expired at {elapsed:.2f}s")
    finally:
        if fs := hub.by_target.get("local"):
            await fs.close(1000, "test complete")
        if client:
            client.stop()
        if fixture:
            fixture.stop()
        srv.close()
        await srv.wait_closed()
        await hub.coordinator.stop()


if __name__ == "__main__":
    ctypes.windll.user32.SetProcessDPIAware()
    with tempfile.TemporaryDirectory() as temp, patch(
        "freefall.fastlane.coordinator.produce_planner_into_intake", side_effect=AssertionError("unexpected planner")
    ):
        asyncio.run(smoke(Path(temp)))
