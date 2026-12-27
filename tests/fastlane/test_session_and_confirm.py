# -*- coding: utf-8 -*-
"""Real loopback WebSocket tests for FastSession, FastLaneHub, SessionView, ConfirmBroker."""
import asyncio
import json

from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from freefall.commands import Command, parse_line
from freefall.elements import ElementTable
from freefall.safety.gate import Verdict
from freefall.fastlane.protocol import (
    KIND_AUDIO_IN,
    KIND_SCREEN,
    OWNER_APP_DOMAIN,
    OWNER_BRAIN_DOMAIN,
    cmd_sha256,
    make_envelope,
    owner_hmac_hex,
    pack_media_header,
)
from freefall.fastlane.route import RouteResult
from freefall.fastlane.safety import FastGate
from freefall.fastlane.session import FastLaneHub
from freefall.fastlane.session_view import SessionView
from freefall.fastlane.state import TaskContext


def envelope(t: str, data: dict, session: str | None = None) -> str:
    return json.dumps(make_envelope(t, data, session), ensure_ascii=False)


def create_payload(role: str = "local-client", mode: str = "dry-run", caps=None) -> dict:
    return {
        "v_proto": 1,
        "client_kind": "winlive",
        "role": role,
        "modes": ["dry-run", "background", "drive"],
        "mode": mode,
        "drive_consent": mode == "drive",
        "capabilities": caps if caps is not None else ["fastlane.v1", "ax.query"],
        "views": [{"view_key": 0, "kind": "screen", "display_id": 1}],
        "consent": {"accepted": True, "screen_to": ["local-relay"], "audio_to": ["local-brain"], "text_to": ["local-relay"]},
    }


async def recv_type(ws, expected_type: str, timeout: float = 3.0) -> dict:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        left = deadline - asyncio.get_running_loop().time()
        assert left > 0, f"timed out waiting for {expected_type}"
        raw = await asyncio.wait_for(ws.recv(), timeout=left)
        if isinstance(raw, bytes):
            continue
        msg = json.loads(raw)
        if msg["type"] == "fl.ping":
            await ws.send(envelope("fl.pong", {"nonce": msg["data"]["nonce"], "sent_t": msg["data"]["sent_t"]}, msg["session"]))
            continue
        if msg["type"] == expected_type:
            return msg


def _make_hub(**kw) -> FastLaneHub:
    h = FastLaneHub(**kw)
    h.auto_coordinator = False
    return h


async def _with_server(hub: FastLaneHub):
    srv = await serve(hub.handle_ws, "127.0.0.1", 0, max_size=16 * 1024 * 1024)
    port = srv.sockets[0].getsockname()[1]
    return srv, f"ws://127.0.0.1:{port}/fastlane/v1/session"


def test_handshake_and_role_rules():
    async def run():
        hub = _make_hub()
        srv, url = await _with_server(hub)
        try:
            # Normal local-client handshake
            async with connect(url) as ws:
                await ws.send(envelope("session.create", create_payload(), None))
                created = await recv_type(ws, "session.created")
                sid = created["data"]["session_id"]
                assert created["data"]["accepted_views"] == [0]
                assert created["data"]["owner"] is False
                assert created["data"]["features"]["local_asr"] is True
                assert created["data"]["features"]["race"] is True

                # Bad schema message triggers close 1008 and fl.error
                bad = {"v": 1, "type": "fl.ping", "id": "x", "session": sid, "ts": 1, "data": {"nonce": "a", "extra": 1}}
                await ws.send(json.dumps(bad))
                # Connection should close with code 1008
                closed_code = None
                try:
                    async with asyncio.timeout(2):
                        async for _ in ws:
                            pass
                except Exception as e:
                    closed_code = getattr(e, "code", None)
                closed_code = closed_code or ws.close_code
                assert closed_code == 1008

            # Worker role refused on non-TLS loopback listener
            async with connect(url) as ws2:
                p = create_payload(role="worker")
                p["worker_name"] = "vm1"
                await ws2.send(envelope("session.create", p, None))
                try:
                    await asyncio.wait_for(ws2.recv(), timeout=2)
                except Exception:
                    pass
                assert ws2.close_code == 1008
        finally:
            srv.close()
            await srv.wait_closed()

    asyncio.run(run())


def test_owner_only_hmac_and_nonce_replay():
    async def run():
        token = "test-owner-token-32-bytes-hex-abcdef0123456789"
        hub = _make_hub(owner_token=token, owner_only=True)
        srv, url = await _with_server(hub)
        try:
            nonce = "a" * 32
            proof = owner_hmac_hex(token, OWNER_APP_DOMAIN, nonce)
            p = create_payload(role="app", mode="dry-run", caps=["trusted_confirm"])
            p["owner_nonce"] = nonce
            p["owner_proof"] = proof
            async with connect(url) as ws:
                await ws.send(envelope("session.create", p, None))
                created = await recv_type(ws, "session.created")
                assert created["data"]["owner"] is True
                assert created["data"]["owner_proof"] == owner_hmac_hex(token, OWNER_BRAIN_DOMAIN, nonce)

            # Replay same nonce must be refused
            async with connect(url) as ws2:
                await ws2.send(envelope("session.create", p, None))
                try:
                    await asyncio.wait_for(ws2.recv(), timeout=2)
                except Exception:
                    pass
                assert ws2.close_code == 1008

            # local-client refused when owner_only
            async with connect(url) as ws3:
                await ws3.send(envelope("session.create", create_payload(role="local-client"), None))
                try:
                    await asyncio.wait_for(ws3.recv(), timeout=2)
                except Exception:
                    pass
                assert ws3.close_code == 1008
        finally:
            srv.close()
            await srv.wait_closed()

    asyncio.run(run())


def test_pending_isolation_frame_pairing_and_state(monkeypatch):
    import brain_host
    brain_host.as_brain_host(monkeypatch, "windows")
    class FakeASR:
        def __init__(self):
            self.chunks = []

        def feed_pcm16(self, target_id, pcm, view_key=0):
            self.chunks.append((target_id, pcm))

    async def run():
        hub = _make_hub()
        fake_asr = FakeASR()
        hub.asr = fake_asr
        srv, url = await _with_server(hub)
        try:
            async with connect(url) as ws:
                await ws.send(envelope("session.create", create_payload(), None))
                created = await recv_type(ws, "session.created")
                sid = created["data"]["session_id"]
                fs = next(iter(hub.sessions))

                # 1) Concurrent pending requests for 3 different kinds resolved out-of-order
                t_cmd = asyncio.create_task(fs.request_pend("c_000000000001", "computer.commands", 2.0, {"cmds": [
                    {"cmd_id": "c_000000000001", "op_id": "op_a", "task_id": 1, "epoch": 1, "revision": 1, "lease_id": "",
                     "confirm_id": "", "channel": "uia", "line": "press #1", "mode": "background", "view_key": 0,
                     "frame_seq": 1, "captured_after_t": 0, "pid": 1, "pid_start": 1, "ax_only": True, "confirmed": False,
                     "payload_sha256": "", "timeout_ms": 1000, "settle_hint": "fast"}
                ]}))
                t_ax = asyncio.create_task(fs.request_pend("ax:q123", "ax.query", 2.0, {
                    "query_id": "q123", "view_key": 0, "budget_ms": 600, "purpose": "table"
                }))
                t_lease = asyncio.create_task(fs.request_pend("lease:lr1", "fl.lease.request", 2.0, {
                    "req_id": "lr1", "view_key": 0, "timeout_ms": 500, "task_id": 1, "epoch": 1, "revision": 1
                }))
                # Give server a tick to send and register pending
                await asyncio.sleep(0.05)

                # Client side: collect the 3 outbound requests
                seen = {}
                for _ in range(3):
                    m = json.loads(await asyncio.wait_for(ws.recv(), timeout=2))
                    seen[m["type"]] = m["data"]
                assert set(seen) == {"computer.commands", "ax.query", "fl.lease.request"}

                # Reply out of order: lease, cmd, ax
                await ws.send(envelope("fl.lease.reply", {
                    "req_id": "lr1", "granted": False, "lease_id": "", "hard_deadline_t": 0, "reason": "busy"
                }, sid))
                # ax.elements with query_id but ok=False must still resolve pending!
                await ws.send(envelope("ax.elements", {
                    "view_key": 0, "query_id": "q123", "table": "t_err", "frame_seq": 1, "frame": [800, 600],
                    "elements": [], "ok": False, "error": "timeout"
                }, sid))
                cmd_id_sent = seen["computer.commands"]["cmds"][0]["cmd_id"]
                await ws.send(envelope("computer.command.results", {
                    "results": [{
                        "cmd_id": cmd_id_sent, "op_id": "op_a", "task_id": 1, "ok": True, "at": 10.0,
                        "outcome": "executed", "typed_chars": 0, "release_confirmed": True, "verified": "unknown"
                    }]
                }, sid))

                r_cmd, r_ax, r_lease = await asyncio.gather(t_cmd, t_ax, t_lease)
                assert r_cmd["ok"] is True and r_cmd["cmd_id"] == cmd_id_sent
                assert r_ax["ok"] is False and r_ax["query_id"] == "q123"
                assert r_lease["granted"] is False
                assert fs.pending == {}

                # Timeout cleans only its own key
                t_missing = asyncio.create_task(fs.request_pend("never_answers", "ax.query", 0.1, {
                    "query_id": "never_answers", "view_key": 0, "budget_ms": 100, "purpose": "table"
                }))
                assert await t_missing is None
                assert fs.pending == {}

                # 2) Frame pairing: JPEG then meta, then meta then JPEG; seq aligned to meta.seq
                ts_c = 555.25
                await ws.send(pack_media_header(KIND_SCREEN, ts_c, 77, 0) + b"fakejpeg1")
                await ws.send(envelope("media.frame.meta", {
                    "view_key": 0, "seq": 77, "ts": ts_c, "frame": [640, 360], "origin": [0, 0],
                    "scale": [2.0, 2.0], "display_id": 1, "topology_rev": 1, "hold_generation": 0
                }, sid))
                ts_c2 = 556.5
                await ws.send(envelope("media.frame.meta", {
                    "view_key": 0, "seq": 78, "ts": ts_c2, "frame": [640, 360], "origin": [0, 0],
                    "scale": [2.0, 2.0], "display_id": 1, "topology_rev": 1, "hold_generation": 0
                }, sid))
                await ws.send(pack_media_header(KIND_SCREEN, ts_c2, 78, 0) + b"fakejpeg2")
                await asyncio.sleep(0.1)

                view = fs.views[0]
                frames = view.ring.latest(2)
                assert len(frames) == 2
                assert [f.seq for f in frames] == [77, 78]
                assert frames[0].meta["client_ts"] == ts_c and frames[0].meta["meta_received"] is True
                assert frames[1].jpeg == b"fakejpeg2"

                # Duplicate/old seq ignored
                await ws.send(pack_media_header(KIND_SCREEN, ts_c, 77, 0) + b"stale")
                await asyncio.sleep(0.05)
                assert fs.bad_seq_count >= 1
                assert view.ring.newest().seq == 78

                # 3) Audio kind=2 routed to LocalASR
                await ws.send(pack_media_header(KIND_AUDIO_IN, 600.0, 1, 0) + b"\x01\x00" * 640)
                await asyncio.sleep(0.05)
                assert fake_asr.chunks and fake_asr.chunks[0][1] == b"\x01\x00" * 640

                # 4) client.state held_unknown -> WireGate.reported_held returns modifier set
                t = TaskContext(task_id=next(hub.task_ids), target_id="local", user_text="test", session=fs)
                sv = SessionView(t, fs, 0)
                gate = FastGate(sv, decider=None, confirm_broker=hub.confirm_broker)
                await ws.send(envelope("client.state", {
                    "held": [], "held_unknown": True, "user_input_seq": 3, "last_user_input_t": 10.0, "hold_generation": 0
                }, sid))
                await asyncio.sleep(0.05)
                rh = gate.reported_held()
                assert len(rh) >= 4 and "control" in rh  # fail-closed assumes modifiers held

                await ws.send(envelope("client.state", {
                    "held": ["ctrl"], "user_input_seq": 4, "last_user_input_t": 11.0, "hold_generation": 0
                }, sid))
                await asyncio.sleep(0.05)
                assert gate.reported_held() == {"control"}
        finally:
            srv.close()
            await srv.wait_closed()

    asyncio.run(run())


def test_confirm_broker_end_to_end_two_sessions_security(monkeypatch):
    import brain_host
    brain_host.as_brain_host(monkeypatch, "windows")
    async def run():
        hub = _make_hub()
        srv, url = await _with_server(hub)
        try:
            # UI session A (role=app with trusted_confirm)
            ws_ui = await connect(url)
            p_ui = create_payload(role="app", mode="dry-run", caps=["fastlane.v1", "trusted_confirm"])
            await ws_ui.send(envelope("session.create", p_ui, None))
            c_ui = await recv_type(ws_ui, "session.created")
            assert c_ui["data"]["owner"] is True

            # Execution session B (local-client without trusted_confirm -> forces UI routing to A!)
            ws_ex = await connect(url)
            p_ex = create_payload(role="local-client", mode="drive", caps=["fastlane.v1"])
            # Note target "local" single session replacement: connecting B replaces A if same target!
            # To simulate two sessions on same hub without target replacement, mark hub allow_sim_targets and use sim_target_id on B.
            # Re-create A with sim_target_id "uihost" as well so neither replaces the other:
            await ws_ex.close()
            await ws_ui.close()
            hub.allow_sim_targets = True

            ws_ui = await connect(url)
            p_ui["sim_target_id"] = "uihost"
            await ws_ui.send(envelope("session.create", p_ui, None))
            c_ui = await recv_type(ws_ui, "session.created")
            sid_ui = c_ui["data"]["session_id"]

            ws_ex = await connect(url)
            p_ex["sim_target_id"] = "execbox"
            p_ex["drive_consent"] = True
            await ws_ex.send(envelope("session.create", p_ex, None))
            c_ex = await recv_type(ws_ex, "session.created")
            sid_ex = c_ex["data"]["session_id"]

            ex_fs = hub.by_target["sim:execbox"]
            ui_fs = hub.by_target["sim:uihost"]

            # Build a table with element #3
            t = ElementTable(table="t_99", frame_seq=10, width=800, height=600, elements={
                3: {"role": "button", "title": "Delete", "x": 10, "y": 10, "w": 40, "h": 20}
            })
            ex_fs.views[0].element_store.put(t)

            task = TaskContext(task_id=next(hub.task_ids), target_id="sim:execbox", user_text="test", session=ex_fs, view_key=0)
            sv = SessionView(task, ex_fs, 0)
            sv.current_route = RouteResult("foreground", "drive", "drive")
            sv.next_cmd()

            gate = FastGate(sv, decider=None, confirm_broker=hub.confirm_broker)
            cmd = parse_line("press #3", width=800, height=600, elements=t)
            # Build as_sent-like canonical Command
            assert cmd is not None and cmd.verb == "el_press"

            ask_task = asyncio.create_task(gate.ask(cmd, Verdict("confirm", "test sensitive target", force=True)))

            # Exec machine gets fl.confirm.begin and registers ticket
            cb_msg = await recv_type(ws_ex, "fl.confirm.begin")
            confirm_id = cb_msg["data"]["confirm_id"]
            await ws_ex.send(envelope("fl.confirm.ready", {
                "confirm_id": confirm_id, "registered": True, "reason": ""
            }, sid_ex))

            # UI session A receives confirm.request (not exec session!)
            cr = await recv_type(ws_ui, "confirm.request")
            cd = cr["data"]
            assert cd["confirm_id"] == confirm_id
            # UI client locally recomputes hash from confirm.request fields
            recomputed = cmd_sha256(
                cd["channel"], cd["cmd_line"], cd["task_id"], cd["epoch"], cd["revision"], cd["view_key"],
                cd["element_table"], cd["element_n"],
            )
            assert recomputed == cd["payload_sha256"] == cb_msg["data"]["cmd_sha256"]

            # 1) Forged confirm.reply from EXEC session (wrong session) must be ignored and NOT pop entry
            await ws_ex.send(envelope("confirm.reply", {"confirm_id": confirm_id, "approved": True}, sid_ex))
            await asyncio.sleep(0.1)
            assert not ask_task.done()
            assert hub.confirm_broker.rejected_foreign_replies == 1
            assert confirm_id in hub.confirm_broker.user_pending

            # 2) Real UI session replies approved=True -> ask resolves True, token consumable ONCE
            await ws_ui.send(envelope("confirm.reply", {"confirm_id": confirm_id, "approved": True}, sid_ui))
            ok = await asyncio.wait_for(ask_task, timeout=2)
            assert ok is True
            tok = hub.confirm_broker.consume_approved(sv.cmd_id, task.epoch, task.revision)
            assert tok is not None and tok.confirm_id == confirm_id
            assert hub.confirm_broker.consume_approved(sv.cmd_id, task.epoch, task.revision) is None

            # 3) Replay of confirm.reply from UI session for consumed confirm_id -> ignored
            await ws_ui.send(envelope("confirm.reply", {"confirm_id": confirm_id, "approved": True}, sid_ui))
            await asyncio.sleep(0.05)
            assert hub.confirm_broker.user_pending == {}

            # 4) Withdraw path: start another ask, withdraw_for_task -> returns False and sends confirm.withdraw + ticket cancel
            sv.next_cmd()
            ask2 = asyncio.create_task(gate.ask(cmd, Verdict("confirm", "second", force=True)))
            cb2 = await recv_type(ws_ex, "fl.confirm.begin")
            cid2 = cb2["data"]["confirm_id"]
            await ws_ex.send(envelope("fl.confirm.ready", {
                "confirm_id": cid2, "registered": True, "reason": ""
            }, sid_ex))
            cr2 = await recv_type(ws_ui, "confirm.request")
            assert cr2["data"]["confirm_id"] == cid2

            hub.confirm_broker.withdraw_for_task(task.task_id)
            res2 = await asyncio.wait_for(ask2, timeout=2)
            assert res2 is False
            wd = await recv_type(ws_ui, "confirm.withdraw")
            assert wd["data"]["confirm_id"] == cid2
            # Execution machine also gets cancel carrying confirm_ids
            cxl = await recv_type(ws_ex, "computer.input.cancel")
            assert cid2 in cxl["data"]["confirm_ids"]

            await ws_ui.close()
            await ws_ex.close()
        finally:
            srv.close()
            await srv.wait_closed()

    asyncio.run(run())
