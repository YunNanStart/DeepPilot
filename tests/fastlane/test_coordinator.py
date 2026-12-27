# -*- coding: utf-8 -*-
"""FastCoordinator dedicated tests: L0 zero-LLM path, revise/cancel fences, merge, acting.lock, nack scopes."""
import asyncio
import contextlib
import json
import subprocess
import sys
import time

from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from freefall.commands import parse_line
from freefall.elements import ElementTable
from freefall.fastlane.config import FastLaneConfig
from freefall.fastlane.coordinator import ActuationBroker, FastCoordinator
from freefall.fastlane.ear import EarEvent
from freefall.fastlane.protocol import make_envelope
from freefall.fastlane.session import FastLaneHub
from freefall.types import Frame


def envelope(t: str, data: dict, session: str | None = None) -> str:
    return json.dumps(make_envelope(t, data, session), ensure_ascii=False)


class CoordSimClient:
    def __init__(self, ws, sid: str):
        self.ws = ws
        self.sid = sid
        self.commands: list[dict] = []
        self.cancels: list[dict] = []
        self.nacks: list[dict] = []
        self.task_updates: list[dict] = []
        self.task_accepted: list[dict] = []
        self.pending_confirms: list[dict] = []
        self._lease_n = 0

    async def send_env(self, t: str, d: dict):
        await self.ws.send(envelope(t, d, self.sid))

    async def run(self):
        tasks = set()
        try:
            while True:
                msg = json.loads(await self.ws.recv())
                t, d = msg["type"], msg["data"]
                if t == "fl.lease.request":
                    self._lease_n += 1
                    await self.send_env("fl.lease.reply", {
                        "req_id": d["req_id"], "granted": True, "lease_id": f"CL_{self._lease_n}",
                        "hard_deadline_t": 999999.0, "reason": "",
                    })
                elif t == "fl.lease.close":
                    await self.send_env("fl.lease.closed", {"lease_id": d["lease_id"], "reason": "ok"})
                elif t == "computer.commands":
                    for c in d["cmds"]:
                        self.commands.append(c)

                        async def reply_one(c=c):
                            await asyncio.sleep(0.005)
                            out = {
                                "cmd_id": c["cmd_id"], "op_id": c["op_id"], "task_id": c["task_id"],
                                "ok": True, "at": time.monotonic(), "outcome": "executed",
                                "typed_chars": 0, "release_confirmed": True, "verified": "unknown",
                            }
                            await self.send_env("computer.command.results", {"results": [out]})
                            if c.get("lease_id"):
                                await self.send_env("fl.lease.closed", {"lease_id": c["lease_id"], "reason": "done"})

                        tk = asyncio.create_task(reply_one())
                        tasks.add(tk)
                        tk.add_done_callback(tasks.discard)
                elif t == "computer.input.cancel":
                    self.cancels.append(d)
                elif t == "fl.confirm.begin":
                    await self.send_env("fl.confirm.ready", {"confirm_id": d["confirm_id"], "registered": True, "reason": ""})
                elif t == "confirm.request":
                    self.pending_confirms.append(d)
                elif t == "confirm.withdraw":
                    self.pending_confirms = [p for p in self.pending_confirms if p["confirm_id"] != d["confirm_id"]]
                elif t == "task.updated":
                    self.task_updates.append(d)
                elif t == "fl.task.accepted":
                    self.task_accepted.append(d)
        except Exception:
            pass
        finally:
            for tk in tasks:
                tk.cancel()


def _table():
    return ElementTable(
        table="t_coord", frame_seq=1, width=1280, height=720,
        elements={
            1: {"role": "button", "title": "保存", "x": 100, "y": 100, "w": 60, "h": 24},
            2: {"role": "button", "title": "确定", "x": 200, "y": 100, "w": 60, "h": 24},
            3: {"role": "button", "title": "发送", "x": 300, "y": 100, "w": 60, "h": 24},
            4: {"role": "field", "title": "城市", "x": 100, "y": 160, "w": 160, "h": 24},
        },
    )


async def _start_hub_with_coord(mode: str = "background", monkeypatch=None):
    cfg = FastLaneConfig(planner_strategy="single")
    cfg.asr_enabled = False
    hub = FastLaneHub(cfg=cfg)
    hub.auto_coordinator = False
    srv = await serve(hub.handle_ws, "127.0.0.1", 0, max_size=16 * 1024 * 1024)
    port = srv.sockets[0].getsockname()[1]
    ws = await connect(f"ws://127.0.0.1:{port}/fastlane/v1/session")
    caps = ["fastlane.v1", "ax.query"]
    if mode != "dry-run":
        caps.append("trusted_confirm")
    p = {
        "v_proto": 1, "client_kind": "winlive", "role": "local-client",
        "modes": ["dry-run", "background", "drive"], "mode": mode,
        "drive_consent": mode == "drive", "capabilities": caps,
        "views": [{"view_key": 0, "kind": "screen", "display_id": 1}],
        "consent": {"accepted": True, "screen_to": ["local-relay"], "audio_to": ["local-brain"], "text_to": ["local-relay"]},
    }
    await ws.send(envelope("session.create", p, None))
    created = json.loads(await asyncio.wait_for(ws.recv(), timeout=3))
    sid = created["data"]["session_id"]
    fs = hub.by_target["local"]
    coord = FastCoordinator(hub, start_asr=False)
    hub.coordinator = coord
    fs.coordinator = coord

    vs = fs.views[0]
    table = _table()
    vs.element_store.put(table)
    vs.table_meta["t_coord"] = {
        "topology_rev": 1,
        "procs": {"4242": 8888},
        "el_proc": {str(k): 4242 for k in table.elements},
        "el_act": {k: ["invoke"] for k in (1, 2, 3)},
    }
    for k in (4,):
        vs.table_meta["t_coord"]["el_act"][k] = ["set_value"]
    vs.table_meta["t_coord"]["el_act"] = {str(k): v for k, v in vs.table_meta["t_coord"]["el_act"].items()}
    # Fix el_act keys to strings
    vs.table_meta["t_coord"]["el_act"] = {"1": ["invoke"], "2": ["invoke"], "3": ["invoke"], "4": ["set_value"]}

    frame = Frame(
        jpeg=b"\xff\xd8fake", width=1280, height=720, t=fs.clock.now(), changed=True,
        meta={"client_ts": fs.clock.now(), "meta_received": True, "display_id": 1},
    )
    vs.ring.push(frame, seq=1)
    await ws.send(envelope("client.state", {"held": [], "user_input_seq": 1, "last_user_input_t": 1.0, "hold_generation": 0}, sid))

    sim = CoordSimClient(ws, sid)
    sim_task = asyncio.create_task(sim.run())

    async def cleanup():
        await coord.stop()
        sim_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await sim_task
        with contextlib.suppress(Exception):
            await ws.close()
        await fs.close(1000, "done")
        srv.close()
        await srv.wait_closed()

    return hub, fs, coord, sim, cleanup


def run_win(coro):
    import brain_host
    from _pytest.monkeypatch import MonkeyPatch

    mp = MonkeyPatch()
    brain_host.as_brain_host(mp, "windows")
    try:
        return asyncio.run(coro)
    finally:
        mp.undo()


def test_l0_named_click_runs_without_llm_and_releases_locks(monkeypatch):
    calls = {"llm": 0}

    async def fake_produce(*args, **kwargs):
        calls["llm"] += 1

    monkeypatch.setattr("freefall.fastlane.coordinator.produce_planner_into_intake", fake_produce)

    async def run():
        hub, fs, coord, sim, cleanup = await _start_hub_with_coord(mode="background")
        try:
            task, merged = await coord.submit_user_input(
                fs, "点击保存", source="text", utterance_id="u_l0_1", is_final=True,
            )
            assert task is not None and not merged
            for _ in range(120):
                if task.state == "done":
                    break
                await asyncio.sleep(0.03)
            assert task.state == "done", f"expected L0 task done, got {task.state} ({task.progress_text})"
            assert calls["llm"] == 0, "L0 named click must NEVER call the LLM planner"
            assert len(sim.commands) >= 1
            # Background ceiling with invoke pattern routes to uia press #1
            assert any(c["channel"] == "uia" and "1" in c["line"] for c in sim.commands), [c["line"] for c in sim.commands]
            assert coord.locks.held_keys() == []
            assert coord.actuation._fd is None

            # Partial bare typing must NEVER fire L0 before final
            t2, _ = await coord.submit_user_input(
                fs, "输入北京", source="local_asr", utterance_id="u_l0_partial", is_final=False,
                last_change_t=time.monotonic(),
            )
            assert t2 is not None
            await asyncio.sleep(0.1)
            assert not any(c["line"].startswith("type") and c["epoch"] == t2.epoch and c["task_id"] == t2.task_id and "北京" in c["line"] for c in sim.commands)
            # Same utterance partial -> same task id, full text replace
            t2b, merged2 = await coord.submit_user_input(
                fs, "输入北京上海", source="local_asr", utterance_id="u_l0_partial", is_final=False,
            )
            assert t2b is t2 and merged2 and t2.user_text == "输入北京上海"
            await coord._cancel_task(t2)
        finally:
            await cleanup()

    run_win(run())


def test_revise_and_cancel_fences_and_bare_continue_never_revives_cancelled(monkeypatch):
    llm_started = asyncio.Event()

    async def fake_produce(*args, **kwargs):
        llm_started.set()
        # Simulate slow stream that should be aborted on cancel
        await asyncio.sleep(30)

    monkeypatch.setattr("freefall.fastlane.coordinator.produce_planner_into_intake", fake_produce)

    async def run():
        hub, fs, coord, sim, cleanup = await _start_hub_with_coord(mode="drive")
        try:
            task, _ = await coord.submit_user_input(
                fs, "帮我处理一下表格数据", source="text", utterance_id="u_slow_1", is_final=True,
            )
            assert task is not None
            try:
                await asyncio.wait_for(llm_started.wait(), timeout=3)
            except asyncio.TimeoutError:
                pass
            ep0 = task.epoch
            pr0 = task.plan_round_id

            # Explicit revise ("不对改成...") bumps epoch, new plan_round_id, sends cancel fence
            t_rev, merged_rev = await coord.submit_user_input(
                fs, "不对，改成保存", source="text", utterance_id="u_rev_1", is_final=True,
            )
            assert merged_rev and t_rev is task
            assert task.epoch > ep0 and task.plan_round_id != pr0
            for _ in range(50):
                if any(c.get("task_id") == task.task_id and c["min_valid_epoch"] >= ep0 + 1 for c in sim.cancels):
                    break
                await asyncio.sleep(0.03)
            assert any(c.get("task_id") == task.task_id for c in sim.cancels), "revise must emit computer.input.cancel fence"

            # Cancel via control word "算了" (even partial text)
            t_c, _ = await coord.submit_user_input(fs, "算了", source="text", utterance_id="u_cancel_1", is_final=True)
            assert t_c is task and task.cancelled and task.state == "cancelled" and not task.resumable

            # Bare "继续" after cancel must NOT revive cancelled task NOR spawn a new task
            n_before = len(coord.tasks)
            t_after, merged_after = await coord.submit_user_input(
                fs, "继续", source="text", utterance_id="u_cont_after_cancel", is_final=True,
            )
            assert t_after is None and not merged_after
            assert len(coord.tasks) == n_before, "bare continue after cancel must not create a new task"
            assert task.state == "cancelled" and task.cancelled

            # Also explicit "继续刚才的任务" after cancel cannot revive it (only paused+resumable tasks are resumable)
            t_res, _ = await coord.submit_user_input(
                fs, "继续刚才的任务", source="text", utterance_id="u_resume_after_cancel", is_final=True,
            )
            assert t_res is None
            assert task.state == "cancelled"
        finally:
            await cleanup()

    run_win(run())


def test_waiting_user_merge_pause_resume_and_continue(monkeypatch):
    async def fake_produce(*args, **kwargs):
        await asyncio.sleep(0.2)

    monkeypatch.setattr("freefall.fastlane.coordinator.produce_planner_into_intake", fake_produce)

    async def run():
        hub, fs, coord, sim, cleanup = await _start_hub_with_coord(mode="background")
        try:
            # Create a task directly without triggering L0, then set waiting_user
            task = task = (await coord.submit_user_input(
                fs, "帮我选一个合适的尺寸规格", source="text", utterance_id="u_wait_1", is_final=True,
            ))[0]
            assert task is not None
            task.state = "waiting_user"
            task.pause_kind = None
            rev0 = task.revision

            t_m, merged = await coord.submit_user_input(
                fs, "13寸", source="text", utterance_id="u_ans_13", is_final=True,
            )
            assert t_m is task and merged and task.revision == rev0 + 1
            assert "13寸" in task.extra_text_inputs

            # Pause then "继续" resumes same paused task (never spawns new task)
            task.state = "executing"
            await coord._pause_task(task, "user_takeover")
            assert task.state == "paused" and task.resumable
            n_before = len(coord.tasks)
            t_p, merged_p = await coord.submit_user_input(fs, "继续", source="text", utterance_id="u_cont_p", is_final=True)
            assert t_p is task and merged_p and len(coord.tasks) == n_before
            assert task.state != "paused"

            # On task submit via WS protocol path (fl.task.submit -> fl.task.accepted)
            # Cancel everything first so no interference
            await coord._cancel_task(task)
            await fs.handle_text(envelope("fl.task.submit", {"request_id": "req_abc", "text": "点击确定", "view_key": 0}, task.session.session_id))
            for _ in range(50):
                if sim.task_accepted:
                    break
                await asyncio.sleep(0.03)
            assert sim.task_accepted and sim.task_accepted[0]["request_id"] == "req_abc"
        finally:
            await cleanup()

    run_win(run())


def test_nack_scope_foreground_only_and_escape_pauses_all(monkeypatch):
    async def fake_produce(*args, **kwargs):
        await asyncio.sleep(30)

    monkeypatch.setattr("freefall.fastlane.coordinator.produce_planner_into_intake", fake_produce)

    async def run():
        hub, fs, coord, sim, cleanup = await _start_hub_with_coord(mode="drive")
        try:
            t_fg = (await coord.submit_user_input(fs, "帮我做个表格任务", source="text", utterance_id="u_fg", is_final=True))[0]
            t_bg = (await coord.submit_user_input(fs, "再后台整理一下目录", source="text", utterance_id="u_bg", is_final=True))[0]
            # Ensure distinct tasks (neither merged)
            if t_bg is t_fg:
                t_bg = task = next(t for tid, t in coord.tasks.items() if tid != t_fg.task_id) if len(coord.tasks) > 1 else None
            if t_bg is None or t_bg is t_fg:
                from freefall.fastlane.state import TaskContext
                t_bg = TaskContext(task_id=next(hub.task_ids), target_id="local", user_text="后台B", session=fs, view_key=0)
                coord.tasks[t_bg.task_id] = t_bg

            t_fg.active_foreground = True
            t_bg.active_foreground = False
            t_fg.state = "executing"
            t_bg.state = "executing"

            await coord.on_nack(fs, {
                "scope": "user-input", "cmd_ids": [], "released": [], "namespace": "foreground", "user_input_seq": 777,
            })
            assert t_fg.state == "paused" and t_fg.pause_kind == "user_takeover"
            assert t_bg.state != "paused", "background UIA task must NOT pause on foreground user takeover"

            # Idempotent nack with same user_input_seq: resume t_fg manually, re-deliver duplicate nack -> must NOT pause again
            t_fg.state = "executing"
            await coord.on_nack(fs, {
                "scope": "user-input", "cmd_ids": [], "released": [], "namespace": "foreground", "user_input_seq": 777,
            })
            assert t_fg.state == "executing", "duplicate user_input_seq nack must be deduplicated"

            # Esc nack pauses ALL non-terminal tasks (including background)
            await coord.on_nack(fs, {
                "scope": "escape", "cmd_ids": [], "released": ["shift"], "namespace": "all", "user_input_seq": 778,
            })
            assert t_fg.state == "paused" and t_fg.pause_kind == "escape"
            assert t_bg.state == "paused" and t_bg.pause_kind == "escape"
        finally:
            await cleanup()

    run_win(run())


def test_actuation_broker_cross_process_mutex_and_refcount(tmp_path):
    a = ActuationBroker()
    assert a.acquire() is True
    assert a.acquire() is True  # refcount 2

    # Child process tries to acquire the same upstream acting.lock: must fail while held
    code = (
        "from freefall.fastlane.coordinator import ActuationBroker; "
        "b = ActuationBroker(); ok = b.acquire(); print('ACQUIRED' if ok else 'BLOCKED'); "
        "b.release() if ok else None"
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=20)
    assert "BLOCKED" in res.stdout, f"child must be blocked by acting.lock, got {res.stdout} {res.stderr}"

    # Inner release still leaves outer lock held
    a.release()
    res2 = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=20)
    assert "BLOCKED" in res2.stdout

    # Final release frees lock so child CAN acquire
    a.release()
    a.release()  # extra release is safe no-op
    res3 = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=20)
    assert "ACQUIRED" in res3.stdout, f"after release child must acquire, got {res3.stdout}"
