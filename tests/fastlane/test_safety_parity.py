# -*- coding: utf-8 -*-
"""Safety parity between FastGate and upstream WireGate/SafetyGate, fail-closed confirm & held-key desync."""
import asyncio
import json
import random
import time

from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from freefall.commands import parse_line
from freefall.elements import ElementTable
from freefall.fastlane.protocol import make_envelope
from freefall.fastlane.safety import FastGate
from freefall.fastlane.session import FastLaneHub
from freefall.fastlane.session_view import SessionView
from freefall.fastlane.state import TaskContext
from freefall.server.dispatch import WireGate
from freefall.types import Frame


def envelope(t: str, data: dict, session: str | None = None) -> str:
    return json.dumps(make_envelope(t, data, session), ensure_ascii=False)


async def _ws_session(hub, mode="drive", caps=None):
    srv = await serve(hub.handle_ws, "127.0.0.1", 0, max_size=16 * 1024 * 1024)
    port = srv.sockets[0].getsockname()[1]
    ws = await connect(f"ws://127.0.0.1:{port}/fastlane/v1/session")
    p = {
        "v_proto": 1, "client_kind": "winlive", "role": "local-client",
        "modes": ["dry-run", "background", "drive"], "mode": mode,
        "drive_consent": mode == "drive",
        "capabilities": caps if caps is not None else ["fastlane.v1"],
        "views": [{"view_key": 0, "kind": "screen", "display_id": 1}],
        "consent": {"accepted": True, "screen_to": ["local-relay"], "audio_to": ["local-brain"], "text_to": ["local-relay"]},
    }
    await ws.send(envelope("session.create", p, None))
    await asyncio.wait_for(ws.recv(), timeout=3)
    fs = hub.by_target["local"]
    return ws, srv, fs


def _danger_table():
    els = {
        1: {"role": "button", "title": "Seven", "x": 20, "y": 20, "w": 40, "h": 20},
        2: {"role": "button", "title": "发送", "x": 80, "y": 20, "w": 60, "h": 24, "dialog": "删除邮件?"},
        3: {"role": "button", "title": "删除", "x": 160, "y": 20, "w": 60, "h": 24, "dialog": "确认删除文件?"},
        4: {"role": "button", "title": "立即付款", "x": 240, "y": 20, "w": 80, "h": 24},
        5: {"role": "password", "x": 20, "y": 80, "w": 180, "h": 24},
        6: {"role": "field", "title": "备注", "x": 20, "y": 120, "w": 180, "h": 24},
        7: {"role": "button", "title": "Send", "x": 320, "y": 20, "w": 60, "h": 24},
        8: {"role": "button", "title": "购买", "x": 400, "y": 20, "w": 60, "h": 24},
    }
    return ElementTable(table="t_sec", frame_seq=3, width=800, height=600, elements=els)


def _bg_view_state(fs):
    # Give SessionView._view_pids / state what it needs without depending on extra fields
    vs = fs.views[0]
    vs.default_pid = 4242
    vs.default_pid_start = 999
    return vs


async def _run_parity_suite():
    hub = FastLaneHub()
    hub.auto_coordinator = False
    rng = random.Random(20261226)

    ws, srv, fs = await _ws_session(hub, mode="drive", caps=["fastlane.v1"])

    async def _drain():
        try:
            async for _ in ws:
                pass
        except Exception:
            pass

    drain_tk = asyncio.create_task(_drain())
    try:
        vs = fs.views[0]
        table = _danger_table()
        vs.element_store.put(table)
        task = TaskContext(task_id=next(hub.task_ids), target_id="local", user_text="整理资料并回复", session=fs, view_key=0)
        sv = SessionView(task, fs, 0)
        sv.mode = "drive"

        # Held key desync parity: non-list held -> MODIFIER_KEYS fail closed; ctrl/cmd normalized
        for held_state in ([], ["ctrl"], ["rightctrl"], ["cmd"], True):
            sv.state["held"] = held_state
            g_fast = FastGate(sv, decider=None, confirm_broker=hub.confirm_broker)
            g_wire = WireGate(sv, decider=None)
            assert g_fast.held_keys() == g_wire.held_keys(), f"held_keys mismatch for {held_state!r}"
            assert g_fast.reported_held() == g_wire.reported_held()

        sv.state["held"] = []

        candidates = []
        for n in sorted(table.elements):
            c = parse_line(f"press #{n}", width=800, height=600, elements=table)
            if hasattr(c, "verb"):
                candidates.append(c)
        for line in (
            'type #5 "hunter2"', 'type #6 "预算表"', "focus #5", "press Return", "press Return",
            "press space", "press enter", 'type "删除文件"', 'type "hello world"',
        ):
            c = parse_line(line, width=800, height=600, elements=table)
            if hasattr(c, "verb"):
                candidates.append(c)
        for _ in range(30):
            x = rng.choice([100, 100, 190, 270, 420, 700])
            y = rng.choice([30, 30, 30, 30, 30, 300])
            c = parse_line(f"click {x} {y}", width=800, height=600, elements=table)
            if hasattr(c, "verb"):
                candidates.append(c)
        for line in ("click 100 30", "click 190 30", "press ctrl+s", "press ctrl+return", "press ctrl+w"):
            c = parse_line(line, width=800, height=600, elements=table)
            if hasattr(c, "verb"):
                candidates.append(c)

        frame = Frame(jpeg=b"\xff\xd8x", width=800, height=600, t=time.monotonic(), changed=False, meta={"display": 0})

        compared = 0
        confirm_seen = 0
        for approve_answer in (False, True):
            for idx, cmd in enumerate(candidates):
                # Fresh state pair per command with sequential finalize state tracking:
                sv_f = SessionView(task, fs, 0)
                sv_f.mode = "drive"
                sv_w = SessionView(task, fs, 0)
                sv_w.mode = "drive"

                gf = FastGate(sv_f, decider=None, confirm_broker=hub.confirm_broker)
                gw = WireGate(sv_w, decider=None)
                sv_f.next_cmd()
                sv_w.next_cmd()

                # Same confirm answer injected into both gates for finalize parity
                async def fake_confirm_f(c, v, _ans=approve_answer):
                    return _ans

                async def fake_confirm_w(c, v, _ans=approve_answer):
                    return _ans

                gf.confirm = fake_confirm_f
                gw.confirm = fake_confirm_w

                context = f"Task: {task.effective_text()}"
                plan_kw = dict(frame=frame, context=context, screen=list(table.elements.values()))
                vf = await gf.assess(cmd, **plan_kw)
                vw = await gw.assess(cmd, **plan_kw)
                assert vf.action == vw.action, (
                    f"assess mismatch on {cmd.raw!r}: fast={vf.action} wire={vw.action} "
                    f"reason_f={vf.reason!r} reason_w={vw.reason!r}"
                )
                assert vf.action in ("allow", "confirm", "deny")
                if vf.action == "confirm":
                    confirm_seen += 1

                # Finalize parity against upstream WireGate given the exact policy-transformed verdict:
                # FastGate's ONLY intentional deviation is ring UX policy (routine confirms auto-allowed without
                # confirmed=True; critical Send/Execute/Pay button presses upgraded to confirm). Given that policy
                # verdict, in_order_verdict / confirm outcome / held / typed_line tracking must match WireGate 100%.
                from dataclasses import replace as _dc_replace
                from freefall.fastlane.safety import (
                    is_critical_activation as _is_crit,
                    is_credential_typing as _is_cred,
                    should_show_ring as _should_ring,
                )

                vw_after_policy = vw
                if vw.action == "confirm" and _is_cred(cmd, vw):
                    vw_after_policy = _dc_replace(vw, action="deny", confirmed=False)
                elif vw.action == "allow" and _is_crit(cmd, vw):
                    vw_after_policy = _dc_replace(vw, action="confirm", reason="critical policy")
                elif vw.action == "confirm" and not _should_ring(cmd, vw):
                    vw_after_policy = _dc_replace(vw, action="allow", reason=vw.reason, confirmed=False)

                rf = await gf.finalize(cmd, vf)
                rw = await gw.finalize(cmd, vw_after_policy)
                assert rf.action == rw.action, f"finalize action mismatch on {cmd.raw!r}: {rf.action} vs {rw.action}"
                assert bool(getattr(rf, "confirmed", False)) == bool(getattr(rw, "confirmed", False))
                assert gf.held == gw.held and gf.typed_line == gw.typed_line
                # Hard upstream deny is never softened into allow
                if vw.action == "deny":
                    assert rf.action == "deny"

                # Password typing must NEVER end up allowed silently
                if cmd.verb == "el_type" and cmd.args.get("el") == 5 and not approve_answer:
                    assert rf.action != "allow"
                compared += 1

        assert confirm_seen > 5, "test matrix must exercise real confirm verdicts"

        # Unpatched FastGate.confirm (default FastGate.ask): no trusted_confirm UI -> fail closed (deny)
        sv3 = SessionView(task, fs, 0)
        sv3.mode = "drive"
        sv3.next_cmd()
        gf3 = FastGate(sv3, decider=None, confirm_broker=hub.confirm_broker)
        c_ask = parse_line("press #7", width=800, height=600, elements=table)
        v3 = await gf3.assess(c_ask, frame=frame, context="Task: 发送邮件", screen=list(table.elements.values()))
        if v3.action == "confirm":
            rf3 = await gf3.finalize(c_ask, v3)
            assert rf3.action == "deny", "confirm with no trusted UI must fail closed to deny"

        # ConfirmBroker ticket missing / rejected => broker returns False (tested also in test_session_and_confirm)
        drain_tk.cancel()
        await ws.close()
    finally:
        drain_tk.cancel()
        await fs.close(1000, "test done")
        srv.close()
        await srv.wait_closed()


def test_gate_assess_and_finalize_full_parity():
    import brain_host
    from _pytest.monkeypatch import MonkeyPatch

    mp = MonkeyPatch()
    brain_host.as_brain_host(mp, "windows")
    try:
        asyncio.run(asyncio.wait_for(_run_parity_suite(), timeout=45))
    finally:
        mp.undo()


def test_fastgate_ask_routes_only_to_confirmbroker_never_direct_session_request():
    import brain_host
    from _pytest.monkeypatch import MonkeyPatch

    async def run():
        hub = FastLaneHub()
        hub.auto_coordinator = False
        ws, srv, fs = await _ws_session(hub, mode="drive", caps=["fastlane.v1"])
        direct_requests = []
        try:
            vs = fs.views[0]
            table = _danger_table()
            vs.element_store.put(table)
            task = TaskContext(task_id=next(hub.task_ids), target_id="local", user_text="发送邮件", session=fs, view_key=0)
            sv = SessionView(task, fs, 0)
            sv.mode = "drive"
            sv.next_cmd()

            orig_request = fs.request_pend

            async def trap_request(key, kind, wait_timeout, data):
                direct_requests.append(kind)
                return None

            fs.request_pend = trap_request
            broker_called = []

            class FakeBroker:
                async def request_confirmation(self, t, view_s, cmd, verdict):
                    broker_called.append(cmd.raw)
                    return False

            gate = FastGate(sv, decider=None, confirm_broker=FakeBroker())
            cmd = parse_line("press #7", width=800, height=600, elements=table)
            frame = Frame(jpeg=b"x", width=800, height=600, t=time.monotonic(), changed=False, meta={})
            vf = await gate.assess(cmd, frame=frame, context="Task: 发送邮件", screen=list(table.elements.values()), request="发送邮件")
            assert vf.action == "confirm", f"expected confirm on Send button, got {vf.action} ({vf.reason})"
            # Call via finalize (real brain path) so self.confirm is invoked by gate itself
            fin = await gate.finalize(cmd, vf)
            assert fin.action == "deny" and broker_called == ["press #7"]
            assert "confirm.request" not in direct_requests, "FastGate must route confirm via ConfirmBroker, not upstream direct request"
        finally:
            await ws.close()
            await fs.close(1000, "done")
            srv.close()
            await srv.wait_closed()

    mp = MonkeyPatch()
    brain_host.as_brain_host(mp, "windows")
    try:
        asyncio.run(asyncio.wait_for(run(), timeout=15))
    finally:
        mp.undo()
