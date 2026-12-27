# -*- coding: utf-8 -*-
"""Deep FastTaskBrain / run_step_batch tests over real loopback WebSockets with simulated clients."""
import asyncio
import contextlib
import json
import time

from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from freefall.brain.loop import NO_ACKNOWLEDGEMENT
from freefall.commands import parse_line
from freefall.elements import ElementTable
from freefall.fastlane.locks import ResourceLocks
from freefall.fastlane.protocol import cmd_sha256, make_envelope
from freefall.fastlane.safety import FastGate
from freefall.fastlane.session import FastLaneHub
from freefall.fastlane.session_view import SessionView
from freefall.fastlane.state import TaskContext
from freefall.fastlane.task_brain import (
    BatchIntake,
    FastTaskBrain,
    FastWireSink,
    run_step_batch,
)


def envelope(t: str, data: dict, session: str | None = None) -> str:
    return json.dumps(make_envelope(t, data, session), ensure_ascii=False)


class SimClient:
    """Simulated FastLane client on a real WebSocket (drives lease/command/confirm replies)."""

    def __init__(self, ws, session_id: str):
        self.ws = ws
        self.session_id = session_id
        self.commands: list[dict] = []
        self.cancels: list[dict] = []
        self.started_previews: list[str] = []
        self.finished_previews: list[str] = []
        self.cards: list[str] = []
        self.lease_grants: list[str] = []
        self.lease_closes: list[str] = []
        self.respond: object = None  # callable(cmd_dict) -> dict overrides result fields
        self.exec_delay_s = 0.01
        self.pending_confirm_requests: list[dict] = []
        self.auto_confirm: bool | None = None  # True/False to auto-reply to confirm.request

    def send_env(self, t: str, d: dict):
        return self.ws.send(envelope(t, d, self.session_id))

    async def run(self):
        next_lease = 0
        tasks = set()
        try:
            while True:
                raw = await self.ws.recv()
                msg = json.loads(raw)
                t = msg["type"]
                d = msg["data"]
                if t == "fl.ping":
                    await self.send_env("fl.pong", {"nonce": d["nonce"], "sent_t": d["sent_t"]})
                elif t == "fl.lease.request":
                    next_lease += 1
                    lid = f"L_{next_lease}"
                    self.lease_grants.append(lid)
                    await self.send_env("fl.lease.reply", {
                        "req_id": d["req_id"], "granted": True, "lease_id": lid,
                        "hard_deadline_t": 999999.0, "reason": "",
                    })
                elif t == "fl.lease.close":
                    lid = d["lease_id"]
                    self.lease_closes.append(lid)
                    await self.send_env("fl.lease.closed", {"lease_id": lid, "reason": d.get("reason", "")})
                elif t == "computer.commands":
                    cmd = d["cmds"][0]
                    self.commands.append(cmd)

                    async def handle_one(c):
                        await asyncio.sleep(self.exec_delay_s)
                        if self.respond is not None:
                            spec = self.respond(c) if callable(self.respond) else dict(self.respond)
                        else:
                            spec = {}
                        outc = spec.get("outcome", "executed")
                        ok = outc in ("executed", "already_satisfied")
                        at = spec.get("at", time.monotonic())
                        res = {
                            "cmd_id": c["cmd_id"], "op_id": c["op_id"], "task_id": c["task_id"],
                            "ok": ok, "at": at, "outcome": outc,
                            "typed_chars": spec.get("typed_chars", len(c["line"]) if outc == "executed" and c["line"].startswith("type") else 0),
                            "release_confirmed": spec.get("release_confirmed", True),
                            "verified": spec.get("verified", "unknown"),
                        }
                        if not ok:
                            res["error"] = spec.get("error", "simulated refusal")
                        if spec.get("via"):
                            res["observed"] = {"via": spec["via"]}
                        await self.send_env("computer.command.results", {"results": [res]})
                        # Lease close after command result unless suppressed
                        if c.get("lease_id") and spec.get("auto_close_lease", True):
                            lid = c["lease_id"]
                            self.lease_closes.append(lid)
                            await self.send_env("fl.lease.closed", {"lease_id": lid, "reason": "done"})

                    tk = asyncio.create_task(handle_one(cmd))
                    tasks.add(tk)
                    tk.add_done_callback(tasks.discard)
                elif t == "computer.input.cancel":
                    self.cancels.append(d)
                    for cid in d.get("confirm_ids") or []:
                        for entry in list(self.pending_confirm_requests):
                            if entry["confirm_id"] == cid:
                                self.pending_confirm_requests.remove(entry)
                                await self.send_env("confirm.reply", {"confirm_id": cid, "approved": False})
                elif t == "fl.confirm.begin":
                    await self.send_env("fl.confirm.ready", {
                        "confirm_id": d["confirm_id"], "registered": True, "reason": "",
                    })
                elif t == "confirm.request":
                    self.pending_confirm_requests.append(d)
                    if self.auto_confirm is not None:
                        ok = self.auto_confirm
                        self.auto_confirm = None
                        await asyncio.sleep(0.05)
                        await self.send_env("confirm.reply", {"confirm_id": d["confirm_id"], "approved": ok})
                elif t == "confirm.withdraw":
                    cid = d["confirm_id"]
                    self.pending_confirm_requests = [x for x in self.pending_confirm_requests if x["confirm_id"] != cid]
                    await self.send_env("confirm.reply", {"confirm_id": cid, "approved": False})
                elif t in ("computer.safety.started",):
                    self.started_previews.append(d["cmd_id"])
                elif t in ("computer.safety.finished",):
                    self.finished_previews.append(d["cmd_id"])
                elif t in ("say", "ink.draw", "say.partial"):
                    if t == "say":
                        self.cards.append(d["text"])
        except Exception:
            pass
        finally:
            for tk in tasks:
                tk.cancel()


def _make_table():
    return ElementTable(
        table="t1", frame_seq=10, width=800, height=600,
        elements={
            1: {"role": "button", "title": "Seven", "x": 10, "y": 10, "w": 40, "h": 20},
            2: {"role": "button", "title": "Send", "x": 60, "y": 10, "w": 40, "h": 20},
            3: {"role": "password", "x": 10, "y": 50, "w": 120, "h": 20},
            4: {"role": "field", "title": "Name", "x": 10, "y": 80, "w": 120, "h": 20},
        },
    )


_META = {
    "t1": {
        "topology_rev": 1,
        "procs": {"100": 999},
        "el_proc": {"1": 100, "2": 100, "3": 100, "4": 100},
        "el_act": {"1": ["invoke"], "2": ["invoke"], "3": ["set_value"], "4": ["set_value"]},
    }
}


async def _make_env(mode_ceiling: str = "drive", monkeypatch=None):
    hub = FastLaneHub()
    hub.auto_coordinator = False
    srv = await serve(hub.handle_ws, "127.0.0.1", 0, max_size=16 * 1024 * 1024)
    port = srv.sockets[0].getsockname()[1]
    ws = await connect(f"ws://127.0.0.1:{port}/fastlane/v1/session")
    p = {
        "v_proto": 1, "client_kind": "winlive", "role": "local-client",
        "modes": ["dry-run", "background", "drive", "guide"], "mode": mode_ceiling,
        "drive_consent": mode_ceiling == "drive",
        "capabilities": ["fastlane.v1", "ax.query"],
        "views": [{"view_key": 0, "kind": "screen", "display_id": 1}],
        "consent": {"accepted": True, "screen_to": ["local-relay"], "audio_to": ["local-brain"], "text_to": ["local-relay"]},
    }
    await ws.send(envelope("session.create", p, None))
    # Read session.created
    created = json.loads(await asyncio.wait_for(ws.recv(), timeout=3))
    sid = created["data"]["session_id"]

    fs = hub.by_target["local"]
    view_state = fs.views[0]
    table = _make_table()
    view_state.element_store.put(table)
    view_state.table_meta["t1"] = _META["t1"]
    from freefall.types import Frame
    frame = Frame(jpeg=b"\xff\xd8fakejpeg", width=800, height=600, t=fs.clock.now(), changed=True, meta={"client_ts": 500.0, "meta_received": True, "display_id": 1})
    view_state.ring.push(frame, seq=10)
    # Send client.state so view_session.state has fresh held list
    await ws.send(envelope("client.state", {"held": [], "user_input_seq": 1, "last_user_input_t": 1.0, "hold_generation": 0}, sid))
    await asyncio.sleep(0.02)

    sim = SimClient(ws, sid)
    sim_task = asyncio.create_task(sim.run())
    task = TaskContext(task_id=next(hub.task_ids), target_id="local", user_text="press seven", session=fs, view_key=0)
    sv = SessionView(task, fs, 0)
    sv.mode = mode_ceiling
    gate = FastGate(sv, decider=None, confirm_broker=hub.confirm_broker)
    task.gate = gate if hasattr(task, "gate") else gate  # keep ref in closure too
    locks = ResourceLocks()

    def make_brain_and_sink():
        gate_task = FastGate(sv, decider=None, confirm_broker=hub.confirm_broker)
        sink = FastWireSink(task, sv, view_state, locks)
        b = FastTaskBrain(task=task, view_session=sv, view_state=view_state, gate=gate_task, executor=sink, decider=None)
        b.table = table
        b._table_for = 10
        return b, sink, gate_task

    async def cleanup():
        sim_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await sim_task
        await ws.close()
        await fs.close(1000, "test done")
        srv.close()
        await srv.wait_closed()

    return hub, fs, view_state, table, task, sv, locks, sim, make_brain_and_sink, cleanup


def test_streaming_batch_executes_uia_and_records():
    import brain_host

    async def run():
        brain_host_pin = True
        hub, fs, vs, table, task, sv, locks, sim, mk, cleanup = await _make_env("drive")
        try:
            b, sink, gate = mk()
            intake = BatchIntake(
                task=task, view_session=sv, view_state=vs, b=b, basis_frame=vs.ring.newest(),
                basis_table=table, mode_ceiling="drive",
            )

            # Producer runs concurrently with consumer: stream 3 lines through intake.enqueue_command
            lines = ["press #1", "press #1", 'type #4 "hi"']
            cmds = [parse_line(l, width=800, height=600, elements=table) for l in lines]

            async def produce():
                for c in cmds:
                    assert isinstance(c, object) and hasattr(c, "verb")
                    res = await intake.enqueue_command(c, from_model=True)
                    assert res == "queued"
                    await asyncio.sleep(0.01)
                await intake.finish()

            prod = asyncio.create_task(produce())
            cons = asyncio.create_task(run_step_batch(
                task=task, b=b, sink=sink, intake=intake, basis_frame=vs.ring.newest(), locks=locks,
                settle_enabled=True,
            ))
            summary, _ = await asyncio.wait_for(asyncio.gather(cons, prod), timeout=10)

            # Note: 'type #4 "hi"' on field "Name" via set_value -> uia; buttons -> uia invoke
            assert summary.executed == 3, f"expected 3 executed, got {summary}: {task.commit_log}"
            assert summary.stopped_reason == "completed"
            assert len(sim.commands) == 3
            assert all(c["channel"] == "uia" and c["ax_only"] is True and c["mode"] == "background" for c in sim.commands)
            assert sim.commands[2]["element"] == {"table": "t1", "n": 4}
            # Receipt log sequences & privacy
            seqs = [e.receipt_seq for e in task.commit_log if e.cmd_id]
            assert seqs == sorted(seqs) and len(seqs) >= 3
            assert all('"hi"' not in e.label for e in task.commit_log)  # typed text redacted in commit_log label
            # Every started preview eventually finished (or withdrawn) and no leftover previews
            assert task.previews_opened == set(), f"leftover previews: {task.previews_opened}"
            # Locks released at end
            assert locks.held_keys() == []
        finally:
            await cleanup()

    # Pin Windows brain host via monkeypatch context
    from _pytest.monkeypatch import MonkeyPatch
    mp = MonkeyPatch()
    brain_host.as_brain_host(mp, "windows")
    try:
        asyncio.run(run())
    finally:
        mp.undo()


def test_confirm_blocks_input_and_holds_no_locks():
    import brain_host
    from _pytest.monkeypatch import MonkeyPatch

    async def run():
        # Also verify confirmation_unavailable fails closed immediately when no UI exists
        hub0, fs0, vs0, table0, task0, sv0, locks0, sim0, mk0, cleanup0 = await _make_env("drive")
        try:
            b0, sink0, gate0 = mk0()
            intake0 = BatchIntake(
                task=task0, view_session=sv0, view_state=vs0, b=b0, basis_frame=vs0.ring.newest(),
                basis_table=table0, mode_ceiling="drive",
            )
            c0 = parse_line("press #2", width=800, height=600, elements=table0)
            await intake0.enqueue_command(c0)
            await intake0.finish()
            s0 = await asyncio.wait_for(run_step_batch(
                task=task0, b=b0, sink=sink0, intake=intake0, basis_frame=vs0.ring.newest(), locks=locks0,
                settle_enabled=False,
            ), timeout=5)
            assert s0.denied == 1 and sim0.commands == []  # denied because no trusted UI -> fail closed, zero input
        finally:
            await cleanup0()

        # Now with trusted_confirm on client: confirm.request appears, zero input + zero locks held while pending
        hub, fs, vs, table, task, sv, locks, sim, mk, cleanup = await _make_env("drive")
        try:
            fs.capabilities.add("trusted_confirm")
            b, sink, gate = mk()
            intake = BatchIntake(
                task=task, view_session=sv, view_state=vs, b=b, basis_frame=vs.ring.newest(),
                basis_table=table, mode_ceiling="drive",
            )
            c_sensitive = parse_line("press #2", width=800, height=600, elements=table)
            c_next = parse_line("press #1", width=800, height=600, elements=table)
            await intake.enqueue_command(c_sensitive)
            await intake.enqueue_command(c_next)
            await intake.finish()

            runner = asyncio.create_task(run_step_batch(
                task=task, b=b, sink=sink, intake=intake, basis_frame=vs.ring.newest(), locks=locks,
                settle_enabled=False,
            ))
            deadline = time.monotonic() + 4.0
            while not sim.pending_confirm_requests and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            assert sim.pending_confirm_requests, "expected confirm.request for Send button"
            await asyncio.sleep(0.05)
            assert sim.commands == []
            assert locks.held_keys() == []

            req = sim.pending_confirm_requests[0]
            recomputed = cmd_sha256(
                req["channel"], req["cmd_line"], req["task_id"], req["epoch"], req["revision"], req["view_key"],
                req["element_table"], req["element_n"],
            )
            assert recomputed == req["payload_sha256"]
            await ws_send_confirm_reply(sim, req["confirm_id"], False)
            summary = await asyncio.wait_for(runner, timeout=5)
            assert summary.executed == 0 and len(sim.commands) == 0
            assert task.previews_opened == set()
        finally:
            await cleanup()

    mp = MonkeyPatch()
    brain_host.as_brain_host(mp, "windows")
    try:
        asyncio.run(run())
    finally:
        mp.undo()


async def ws_send_confirm_reply(sim: SimClient, confirm_id: str, approved: bool):
    await sim.send_env("confirm.reply", {"confirm_id": confirm_id, "approved": approved})


def test_confirm_approve_and_reject_real():
    import brain_host
    from _pytest.monkeypatch import MonkeyPatch

    async def once(approve: bool):
        hub, fs, vs, table, task, sv, locks, sim, mk, cleanup = await _make_env("drive")
        try:
            fs.capabilities.add("trusted_confirm")
            b, sink, gate = mk()
            intake = BatchIntake(
                task=task, view_session=sv, view_state=vs, b=b, basis_frame=vs.ring.newest(),
                basis_table=table, mode_ceiling="drive",
            )
            c_sensitive = parse_line("press #2", width=800, height=600, elements=table)
            c_next = parse_line("press #1", width=800, height=600, elements=table)
            await intake.enqueue_command(c_sensitive)
            await intake.enqueue_command(c_next)
            await intake.finish()

            runner = asyncio.create_task(run_step_batch(
                task=task, b=b, sink=sink, intake=intake, basis_frame=vs.ring.newest(), locks=locks,
                settle_enabled=False,
            ))
            deadline = time.monotonic() + 4.0
            while not sim.pending_confirm_requests and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            assert sim.pending_confirm_requests
            assert sim.commands == [] and locks.held_keys() == []
            req = sim.pending_confirm_requests[0]
            await ws_send_confirm_reply(sim, req["confirm_id"], approve)
            summary = await asyncio.wait_for(runner, timeout=5)
            if approve:
                # Sensitive executes; next queued command press #1 was planned before it and can run if allowed!
                assert summary.executed >= 1
                sent = [c for c in sim.commands if c["confirmed"]]
                assert len(sent) == 1 and sent[0]["payload_sha256"] == req["payload_sha256"]
                # Same approve token cannot be replayed on a second identical command!
                assert sent[0]["confirm_id"] == req["confirm_id"]
            else:
                assert summary.executed == 0 and len(sim.commands) == 0 and summary.stopped_reason == "denied"
            assert task.previews_opened == set()
        finally:
            await cleanup()

    mp = MonkeyPatch()
    brain_host.as_brain_host(mp, "windows")
    try:
        asyncio.run(once(True))
        asyncio.run(once(False))
    finally:
        mp.undo()


def test_password_routes_and_client_refusal_no_retry():
    import brain_host
    from _pytest.monkeypatch import MonkeyPatch

    async def run():
        # Path A: element password type #3 blocked BEFORE _dispatch -> 0 computer.commands
        hub, fs, vs, table, task, sv, locks, sim, mk, cleanup = await _make_env("drive")
        try:
            b, sink, gate = mk()
            intake = BatchIntake(
                task=task, view_session=sv, view_state=vs, b=b, basis_frame=vs.ring.newest(),
                basis_table=table, mode_ceiling="drive",
            )
            c_pw = parse_line('type #3 "my-secret-pw"', width=800, height=600, elements=table)
            assert intake is not None
            res = await intake.enqueue_command(c_pw)
            assert res == "rejected"
            await intake.finish()
            summary = await run_step_batch(
                task=task, b=b, sink=sink, intake=intake, basis_frame=vs.ring.newest(), locks=locks,
                settle_enabled=False,
            )
            assert summary.stopped_reason == "password_manual_only" and summary.asked_user
            assert task.state == "waiting_user"
            assert sim.commands == []
            # Password string must never appear in receipts, feedback or cards
            blob = json.dumps([e.__dict__ for e in task.commit_log]) + json.dumps(task.last_feedback) + json.dumps(sim.cards)
            assert "my-secret-pw" not in blob
        finally:
            await cleanup()

        # Path B: bare pixel type refused by client with password_manual_only -> NO secure_field retry (1 command only)
        hub, fs, vs, table, task, sv, locks, sim, mk, cleanup = await _make_env("drive")
        try:
            b, sink, gate = mk()
            sim.respond = {"outcome": "not_dispatched", "error": "password_manual_only: focused password field"}
            intake = BatchIntake(
                task=task, view_session=sv, view_state=vs, b=b, basis_frame=vs.ring.newest(),
                basis_table=table, mode_ceiling="drive",
            )
            # Bare type "hello" targets unknown focus -> SafetyGate may ask unknown focus floor!
            # To isolate client-refusal test from floor, put element arg? No: bare type without floor requires
            # client simulator to handle confirm — enable auto-confirm on sim so SafetyGate asks -> approved -> sent.
            fs.capabilities.add("trusted_confirm")
            sim.auto_confirm = True

            c_type = parse_line('type "hello"', width=800, height=600)
            res = await intake.enqueue_command(c_type)
            assert res == "queued"
            await intake.finish()
            summary = await asyncio.wait_for(run_step_batch(
                task=task, b=b, sink=sink, intake=intake, basis_frame=vs.ring.newest(), locks=locks,
                settle_enabled=False,
            ), timeout=8)
            # Confirm request arrived first? SimClient auto-replies when confirm.request arrives.
            assert len(sim.commands) == 1, f"expected exactly 1 attempt (no secure_field retry), got {len(sim.commands)}"
            assert summary.stopped_reason == "password_manual_only"
            assert task.state == "waiting_user"
            blob = json.dumps([e.__dict__ for e in task.commit_log])
            assert "hello" not in blob
        finally:
            await cleanup()

    mp = MonkeyPatch()
    brain_host.as_brain_host(mp, "windows")
    try:
        asyncio.run(run())
    finally:
        mp.undo()


def test_partial_rollback_and_revise_fence():
    import brain_host
    from _pytest.monkeypatch import MonkeyPatch

    async def run():
        # 1) partial stops microbatch, clears typed_line/focus, skips remaining queue
        hub, fs, vs, table, task, sv, locks, sim, mk, cleanup = await _make_env("drive")
        try:
            b, sink, gate = mk()
            sim.respond = lambda c: (
                {"outcome": "partial", "error": "cancelled mid-type", "typed_chars": 2}
                if c["line"].startswith("type") else {"outcome": "executed"}
            )
            intake = BatchIntake(
                task=task, view_session=sv, view_state=vs, b=b, basis_frame=vs.ring.newest(),
                basis_table=table, mode_ceiling="drive",
            )
            # Use type into element #4 via uia to avoid blind floor (or foreground click focus? use type #4 partial via client override)
            c1 = parse_line('type #4 "hello world"', width=800, height=600, elements=table)
            c2 = parse_line("press #1", width=800, height=600, elements=table)
            assert await intake.enqueue_command(c1) == "queued"
            assert await intake.enqueue_command(c2) == "queued"
            await intake.finish()
            summary = await asyncio.wait_for(run_step_batch(
                task=task, b=b, sink=sink, intake=intake, basis_frame=vs.ring.newest(), locks=locks,
                settle_enabled=False,
            ), timeout=8)
            assert summary.stopped_reason == "partial"
            assert len(sim.commands) == 1  # second command never dispatched!
            assert b.gate.typed_line == "" and b._focus is None
            await asyncio.sleep(0.08)  # allow WS frame delivery to simulated client
            assert any(c for c in sim.cancels if c["cancel_scope"] == "task")
            outcomes = [e.outcome for e in task.commit_log]
            assert "partial" in outcomes and "skipped" in outcomes
        finally:
            await cleanup()

        # 2) Epoch/revision bump + interrupted fences old producer items
        hub, fs, vs, table, task, sv, locks, sim, mk, cleanup = await _make_env("drive")
        try:
            b, sink, gate = mk()
            sim.exec_delay_s = 0.05
            intake = BatchIntake(
                task=task, view_session=sv, view_state=vs, b=b, basis_frame=vs.ring.newest(),
                basis_table=table, mode_ceiling="drive",
            )
            c1 = parse_line("press #1", width=800, height=600, elements=table)
            assert await intake.enqueue_command(c1) == "queued"

            async def revise_later():
                await asyncio.sleep(0.03)
                old_round = task.plan_round_id
                task.epoch += 1
                task.revision += 1
                task.plan_round_id = "pr_new_round"
                b.interrupted.set()
                assert task.plan_round_id != old_round

            rev = asyncio.create_task(revise_later())
            summary = await asyncio.wait_for(run_step_batch(
                task=task, b=b, sink=sink, intake=intake, basis_frame=vs.ring.newest(), locks=locks,
                settle_enabled=False,
            ), timeout=8)
            await rev
            # Only c1 (or zero if cancelled in flight) ever dispatched; new commands with old epoch cannot be enqueued
            assert len(sim.commands) <= 1
            assert summary.stopped_reason in ("epoch_changed", "interrupted", "timeout_or_interrupt")
            late = parse_line("press #1", width=800, height=600, elements=table)
            assert await intake.enqueue_command(late) == "dropped"
        finally:
            await cleanup()

    mp = MonkeyPatch()
    brain_host.as_brain_host(mp, "windows")
    try:
        asyncio.run(run())
    finally:
        mp.undo()


def test_open_leave_out_and_dedupe():
    import brain_host
    from _pytest.monkeypatch import MonkeyPatch

    async def run():
        hub, fs, vs, table, task, sv, locks, sim, mk, cleanup = await _make_env("drive")
        try:
            b, sink, gate = mk()
            intake = BatchIntake(
                task=task, view_session=sv, view_state=vs, b=b, basis_frame=vs.ring.newest(),
                basis_table=table, mode_ceiling="drive",
            )
            lines = ['open "notepad.exe"', "click 50 50", 'open "notepad.exe"', 'open "calc.exe"']
            cmds = [parse_line(l, width=800, height=600, elements=table) for l in lines]
            for c in cmds:
                await intake.enqueue_command(c)
            await intake.finish()
            summary = await asyncio.wait_for(run_step_batch(
                task=task, b=b, sink=sink, intake=intake, basis_frame=vs.ring.newest(), locks=locks,
                settle_enabled=False,
            ), timeout=8)
            open_lines = [c["line"] for c in sim.commands if c["line"].startswith("open ")]
            # First open runs; click after open skipped; duplicate open deduped; new open calc.exe runs
            assert len(open_lines) == 2, f"opens sent: {open_lines}, all={sim.commands}"
            assert sum(1 for l in open_lines if "notepad" in l) == 1
            assert not any(c["line"].startswith("click") for c in sim.commands), f"click after open should be skipped: {sim.commands}"
        finally:
            await cleanup()

    mp = MonkeyPatch()
    brain_host.as_brain_host(mp, "windows")
    try:
        asyncio.run(run())
    finally:
        mp.undo()
