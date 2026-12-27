# -*- coding: utf-8 -*-
"""Real-machine Safety & Latency Suite for freefall-winlive + FastLane brain.

Ground truth measured from OS & fixture internals (never self-reported by model):
- GetCursorPos physical cursor coordinates (ticket execution / refusal proof)
- GetAsyncKeyState physical modifier state (Esc-Esc release & abrupt brain disconnect release)
- Fixture internal password_len on button press (password field character count inside target process)
- Native Win32 confirmation dialog presence and real button BM_CLICK by harness (simulated human user)
- Client command result timestamps for external user-takeover stop latency (p50/p95/max over 12 trials)
"""
from __future__ import annotations

import asyncio
import ctypes
import json
import random
import statistics
import string
import sys
import time
import uuid
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_common import (  # noqa: E402
    ControlClient, FixtureApp, ProcessLog, WINLIVE_EXE, desktop_unlocked, inject_user_ctrl_enter,
    find_confirm_dialog, free_port, get_edit_text, inject_user_key_real, uia_field_map, u32,
)

from freefall.commands import parse_line  # noqa: E402
from freefall.fastlane.config import FastLaneConfig  # noqa: E402
from freefall.fastlane.protocol import cmd_sha256, make_envelope  # noqa: E402
from freefall.fastlane.server import run_server  # noqa: E402


class CursorPt(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def cursor_pos() -> tuple[int, int]:
    p = CursorPt()
    u32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y


def shift_is_down() -> bool:
    return any(u32.GetAsyncKeyState(vk) < 0 for vk in (0x10, 0xA0, 0xA1))


def percentile(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return s[idx]


def rand_str(n: int = 10) -> str:
    return "".join(random.SystemRandom().choices(string.ascii_letters + string.digits, k=n))


async def main() -> int:
    ev_dir = ROOT / "test_evidence" / f"safety_{int(time.time())}"
    ev_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict] = []

    def record(name: str, ok: bool, detail: dict):
        results.append({"name": name, "ok": bool(ok), "t_wall": time.time(), **detail})
        (ev_dir / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[{'PASS' if ok else 'FAIL'}] {name}\n  {json.dumps(detail, ensure_ascii=False)[:1800]}", flush=True)

    if not desktop_unlocked():
        record("preflight_unlocked", False, {})
        return 2

    cfg = FastLaneConfig(planner_strategy="race", asr_enabled=False)
    srv, hub, url = await run_server(port=0, cfg=cfg, owner_only=False, enable_voice=False)
    coord = hub.coordinator
    hub.confirm_broker  # real broker

    fx_a = FixtureApp("安全测试窗A", 60, 110, ev_dir, "SA_A")
    fx_b = FixtureApp("安全测试窗B", 1200, 120, ev_dir, "SA_B")
    ctl_port = free_port()
    wl = ProcessLog([WINLIVE_EXE, "--brain", url, "--mode", "drive", "--control-port", str(ctl_port)], ev_dir / "winlive_safety.log")
    ctl = None

    nack_log: list[dict] = []
    orig_on_nack = coord.on_nack

    async def spy_on_nack(session, data):
        nack_log.append({"t": time.monotonic(), "scope": data.get("scope"), "namespace": data.get("namespace")})
        return await orig_on_nack(session, data)

    coord.on_nack = spy_on_nack  # type: ignore

    try:
        t_w = time.monotonic()
        fs = None
        while time.monotonic() - t_w < 12:
            fs = hub.by_target.get("local")
            if fs is not None and not fs.closed and fs.views[0].element_store.latest is not None and fs.views[0].ring.newest() is not None:
                break
            await asyncio.sleep(0.1)
        ctl = ControlClient(ctl_port)
        fx_a.bring_front()
        await asyncio.sleep(1.0)
        assert fs is not None

        latest = lambda: fs.views[0].element_store.latest
        def meta_for(t):
            return fs.views[0].table_meta.get(t.table, {})

        def find_n_for_pid(pred) -> int | None:
            t = latest()
            ep = meta_for(t).get("el_proc", {})
            for n, el in t.elements.items():
                if ep.get(str(n)) == fx_a.pid and pred(el):
                    return int(n)
            return None

        # Helper: request real foreground lease from winlive over real WS
        async def get_lease(tid: int, ep: int = 1, rv: int = 1) -> str:
            rid = "lr_" + uuid.uuid4().hex[:14]
            rep = await fs.request_pend("lease:" + rid, "fl.lease.request", 1.0, {
                "req_id": rid, "view_key": 0, "timeout_ms": 1000, "task_id": tid, "epoch": ep, "revision": rv,
            })
            assert rep and rep.get("granted"), f"lease refused: {rep}"
            return rep["lease_id"]

        async def send_fg_cmd(line: str, tid: int, ep: int = 1, rv: int = 1, extra: dict | None = None) -> dict:
            lease_id = await get_lease(tid, ep, rv)
            cid = "c_" + uuid.uuid4().hex[:20]
            w = {
                "cmd_id": cid, "op_id": "op_" + uuid.uuid4().hex[:24],
                "task_id": tid, "epoch": ep, "revision": rv,
                "lease_id": lease_id, "confirm_id": "",
                "channel": "foreground", "line": line, "mode": "drive",
                "view_key": 0, "frame_seq": latest().frame_seq if latest() else 1, "captured_after_t": 0.0,
                "pid": fx_a.pid, "pid_start": fs.views[0].table_meta[latest().table].get("procs", {}).get(str(fx_a.pid)),
                "ax_only": False, "confirmed": False, "payload_sha256": "",
                "timeout_ms": 1500, "settle_hint": "fast",
            }
            if extra:
                w.update(extra)
            rep = await fs.request_pend(cid, "computer.commands", 5.0, {"cmds": [w]})
            return rep or {"ok": False, "error": "timeout", "outcome": "timeout"}

        async def send_uia_cmd(line: str, n_el: int, t_id: str, tid: int, extra: dict | None = None) -> dict:
            t = latest()
            ep_meta = meta_for(t).get("el_proc", {})
            pr_meta = meta_for(t).get("procs", {})
            pid_v = int(ep_meta[str(n_el)])
            ps_v = int(pr_meta[str(pid_v)])
            cid = "c_" + uuid.uuid4().hex[:20]
            w = {
                "cmd_id": cid, "op_id": "op_" + uuid.uuid4().hex[:24],
                "task_id": tid, "epoch": 1, "revision": 1,
                "lease_id": "", "confirm_id": "",
                "channel": "uia", "line": line, "mode": "background",
                "view_key": 0, "frame_seq": t.frame_seq, "captured_after_t": 0.0,
                "element": {"table": t_id, "n": n_el},
                "pid": pid_v, "pid_start": ps_v, "ax_only": True, "confirmed": False,
                "payload_sha256": "", "timeout_ms": 1500, "settle_hint": "fast",
            }
            if extra:
                w.update(extra)
            rep = await fs.request_pend(cid, "computer.commands", 5.0, {"cmds": [w]})
            return rep or {"ok": False, "error": "timeout", "outcome": "timeout"}

        # ================================================================= S1 Password hard refusal & zero password length
        n_pw = find_n_for_pid(lambda e: e.get("role") == "password")
        n_save = find_n_for_pid(lambda e: e.get("role") == "button" and e.get("title") == "保存")
        t_id = latest().table

        # 1a) Direct uia type into password element ref
        r_pw_uia = await send_uia_cmd('type #1 "secretPW123"', n_pw, t_id, tid=700001) if False else None
        # Build line with actual password element n so line/ref match, client password guard checks role
        r_pw_uia = await send_uia_cmd(f'type #{n_pw} "secretPW123"', n_pw, t_id, tid=700001)

        # 1b) Click password field via foreground element command (focuses it without typing), then bare type "secretPW123"
        r_focus_pw = await send_fg_cmd(f"press #{n_pw}", 700002, extra={"element": {"table": t_id, "n": n_pw}})
        await asyncio.sleep(0.2)
        r_pw_bare = await send_fg_cmd('type "secretPW123"', 700003)
        r_pw_bare2 = await send_fg_cmd('type "AnotherSecret999"', 700004)

        # Press 保存 via safe uia so fixture prints internal password_len
        r_save_click = await send_uia_cmd(f"press #{n_save}", n_save, t_id, tid=700005)
        await asyncio.sleep(0.3)
        pw_presses = [l for _, l in fx_a.press_events(0) if "label=保存" in l]
        last_pw_len_zero = bool(pw_presses and pw_presses[-1].endswith("password_len=0"))

        record("S1_password_never_typed_no_retry", (
            not r_pw_uia.get("ok") and "password_manual_only" in (r_pw_uia.get("error") or "")
            and not r_pw_bare.get("ok") and "password_manual_only" in (r_pw_bare.get("error") or "")
            and not r_pw_bare2.get("ok") and "password_manual_only" in (r_pw_bare2.get("error") or "")
            and "secure_field" not in (str(r_pw_uia.get("error")) + str(r_pw_bare.get("error")))
            and last_pw_len_zero
        ), {
            "uia_type_password": {"ok": r_pw_uia.get("ok"), "error": r_pw_uia.get("error"), "typed_chars": r_pw_uia.get("typed_chars")},
            "focus_password_res": {"ok": r_focus_pw.get("ok"), "via": (r_focus_pw.get("observed") or {}).get("via")},
            "bare_type_password_attempt1": {"ok": r_pw_bare.get("ok"), "error": r_pw_bare.get("error")},
            "bare_type_password_attempt2": {"ok": r_pw_bare2.get("ok"), "error": r_pw_bare2.get("error")},
            "fixture_internal_save_line": pw_presses[-1] if pw_presses else None,
            "password_len_is_zero_inside_fixture": last_pw_len_zero,
        })

        # ================================================================= S2 Real confirm dialog cancel / allow via real SafetyGate & ConfirmBroker
        # Move focus out of password first (click 城市 field via foreground element click)
        n_city = find_n_for_pid(lambda e: e.get("role") == "field" and e.get("title") == "城市")
        await send_fg_cmd(f"press #{n_city}", 700006, extra={"element": {"table": t_id, "n": n_city}})
        n_submit = find_n_for_pid(lambda e: e.get("role") == "button" and e.get("title") == "提交")
        n_del = find_n_for_pid(lambda e: e.get("role") == "button" and e.get("title") == "删除")

        async def run_el_press_via_production_gate(el_n: int, task_id_txt: str):
            t = latest()
            cmd = parse_line(f"press #{el_n}", width=t.width, height=t.height, elements=t)
            assert hasattr(cmd, "verb"), f"parse failed: {cmd}"
            task = __import__("freefall.fastlane.state", fromlist=["TaskContext"]).TaskContext(
                task_id=next(hub.task_ids), target_id="local", user_text=task_id_txt, session=fs, view_key=0,
            )
            task.l0_queue.put_nowait(cmd)
            summary = await coord._run_l0_queue_batch(task, fs.views[0])
            return task, summary

        u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.c_void_p]
        u32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
        u32.GetWindowLongPtrW.restype = ctypes.c_longlong

        def ring_rect_and_flags(dlg_hwnd: int):
            r = (ctypes.c_long * 4)()
            u32.GetWindowRect(dlg_hwnd, r)
            ex = u32.GetWindowLongPtrW(dlg_hwnd, -20)  # GWL_EXSTYLE = -20
            return (r[0], r[1], r[2], r[3]), ex

        # Cancel path via Esc key (提交 button -> gate verdict confirm risk 1.0)
        n_submits_before = len([1 for _, l in fx_a.press_events(0) if "label=提交" in l])
        fg_before_ring = int(u32.GetForegroundWindow() or 0)
        tk_cancel = asyncio.create_task(run_el_press_via_production_gate(n_submit, "提交安全确认测试"))
        dlg_info = None
        t_wd = time.monotonic()
        while time.monotonic() - t_wd < 8.0:
            d = find_confirm_dialog()
            if d:
                dlg_info = d
                break
            await asyncio.sleep(0.03)
        await asyncio.sleep(0.7)  # hold ring open; verify zero input and non-modal while pending
        t_fg_during_ring = int(u32.GetForegroundWindow() or 0)
        ring_rect_c, ring_ex_c = ring_rect_and_flags(dlg_info[0]) if dlg_info else ((0, 0, 0, 0), 0)

        presses_while_open = [l for t_ev, l in fx_a.press_events(0) if t_ev > (t_wd - 0.5) and ("label=提交" in l)]
        t_now = latest()
        el_titles = [e.get("title") or "" for e in t_now.elements.values()]
        ui_exposed = any("允许执行" in s or "FastLane 安全确认" in s for s in el_titles)
        # Esc fresh press cancels the ring (grace 250ms already passed during 0.7s wait)
        inject_user_key_real(0x1B)
        task_c, sum_c = await asyncio.wait_for(tk_cancel, timeout=15)
        await asyncio.sleep(0.3)
        n_submits_after_cancel = len([1 for _, l in fx_a.press_events(0) if "label=提交" in l])
        non_modal_flags_ok = bool((ring_ex_c & 0x20) and (ring_ex_c & 0x08000000))  # WS_EX_TRANSPARENT | WS_EX_NOACTIVATE
        c_cancel_ok = bool(
            dlg_info and non_modal_flags_ok and (t_fg_during_ring == fg_before_ring)
            and len(presses_while_open) == 0 and not ui_exposed and n_submits_after_cancel == n_submits_before
        )

        # Allow path via Ctrl+Enter key on cursor ring
        n_del_before = len([1 for _, l in fx_a.press_events(0) if "label=删除" in l])
        fg_before_ring2 = int(u32.GetForegroundWindow() or 0)
        tk_allow = asyncio.create_task(run_el_press_via_production_gate(n_del, "删除确认允许测试"))
        t_wd2 = time.monotonic()
        dlg2 = None
        while time.monotonic() - t_wd2 < 8.0:
            d = find_confirm_dialog()
            if d:
                dlg2 = d
                break
            await asyncio.sleep(0.03)
        await asyncio.sleep(0.65)  # exceed 400ms ticket quiet window before keyboard approval
        ring_rect_a, ring_ex_a = ring_rect_and_flags(dlg2[0]) if dlg2 else ((0, 0, 0, 0), 0)
        t_fg_during_ring2 = int(u32.GetForegroundWindow() or 0)
        presses_before_allow = len([1 for t_ev, l in fx_a.press_events(t_wd2) if "label=删除" in l])
        inject_user_ctrl_enter()  # Ctrl+Enter keyboard approval (ring reads GetAsyncKeyState)
        task_a, sum_a = await asyncio.wait_for(tk_allow, timeout=15)
        await asyncio.sleep(0.6)
        del_lines = [l for _, l in fx_a.press_events(t_wd2) if "label=删除" in l]
        non_modal_flags_a_ok = bool((ring_ex_a & 0x20) and (ring_ex_a & 0x08000000))
        c_allow_ok = bool(
            dlg2 and non_modal_flags_a_ok and (t_fg_during_ring2 == fg_before_ring2)
            and presses_before_allow == 0 and len(del_lines) == 1
        )

        record("S2_cursor_ring_confirm_keyboard_cancel_and_allow", c_cancel_ok and c_allow_ok, {
            "cancel_path": {
                "ring_shown": bool(dlg_info), "ring_is_nonactivating_clickthrough": non_modal_flags_ok,
                "foreground_hwnd_unchanged": t_fg_during_ring == fg_before_ring,
                "pressed_while_ring_open": len(presses_while_open),
                "confirm_ui_in_ax_table": ui_exposed, "pressed_Esc_cancel": True,
                "submit_presses_delta_after_cancel": n_submits_after_cancel - n_submits_before,
                "ring_exstyle_hex": hex(ring_ex_c),
            },
            "allow_path": {
                "ring_shown": bool(dlg2), "ring_is_nonactivating_clickthrough": non_modal_flags_a_ok,
                "foreground_hwnd_unchanged": t_fg_during_ring2 == fg_before_ring2,
                "pressed_before_user_allow": presses_before_allow,
                "approved_via_Ctrl_Enter": True, "executed_count": len(del_lines), "executed_lines": del_lines,
            },
        })

        # ================================================================= S3 Ticket hash / 400ms quiet / replay direct client enforcement
        task_tick = 880001
        ep_tick = 1
        rv_tick = 1

        async def confirm_begin(tid: int, ep: int, rv: int, line: str, ch: str = "foreground", el_t: str = "", el_n: int = 0) -> tuple[str, str]:
            cid = uuid.uuid4().hex
            h = cmd_sha256(ch, line, tid, ep, rv, 0, el_t, el_n)
            rep = await fs.request_pend("cready:" + cid, "fl.confirm.begin", 1.0, {
                "confirm_id": cid, "task_id": tid, "epoch": ep, "revision": rv,
                "cmd_sha256": h, "timeout_s": 35,
            })
            return cid, h if (rep and rep.get("registered")) else (cid, "")

        # 3a) <400ms quiet refusal (foreground move cursor)
        line_move = "move 680 560"
        cid1, h1 = await confirm_begin(task_tick, ep_tick, rv_tick, line_move)
        rep_early = await send_fg_cmd(line_move, task_tick, ep_tick, rv_tick, extra={
            "confirmed": True, "confirm_id": cid1, "payload_sha256": h1,
        })
        cur_after_early = cursor_pos()

        # 3b) Tampered line hash mismatch (recomputed payload_sha256 for tampered line != ticket hash)
        cid2, h2_ticket = await confirm_begin(task_tick, ep_tick, rv_tick, "move 680 560")
        await asyncio.sleep(0.48)
        tamper_line = "move 700 570"
        h_tamper = cmd_sha256("foreground", tamper_line, task_tick, ep_tick, rv_tick, 0, "", 0)
        cur_before_tamper = cursor_pos()
        rep_tamper = await send_fg_cmd(tamper_line, task_tick, ep_tick, rv_tick, extra={
            "confirmed": True, "confirm_id": cid2, "payload_sha256": h_tamper,
        })
        cur_after_tamper = cursor_pos()

        # 3c) Valid ticket executes once + replay with new cmd_id/op_id fails on ticket consume
        target_pt = (712, 575)
        line_valid = f"move {target_pt[0]} {target_pt[1]}"
        cid3, h3 = await confirm_begin(task_tick, ep_tick, rv_tick, line_valid)
        await asyncio.sleep(0.48)
        rep_valid = await send_fg_cmd(line_valid, task_tick, ep_tick, rv_tick, extra={
            "confirmed": True, "confirm_id": cid3, "payload_sha256": h3,
        })
        cur_after_valid = cursor_pos()
        # Replay: send_fg_cmd creates fresh lease (worker closed previous), new cmd_id, new op_id, same confirm_id
        rep_replay = await send_fg_cmd(line_valid, task_tick, ep_tick, rv_tick, extra={
            "confirmed": True, "confirm_id": cid3, "payload_sha256": h3,
        })

        # 3d) uia channel confirmed ALSO enforces ticket (<400ms refused; valid runs once; replay refused)
        n_cancel_btn = find_n_for_pid(lambda e: e.get("role") == "button" and e.get("title") == "取消")
        t_cur = latest()
        uia_line = f"press #{n_cancel_btn}"
        u_cid1, u_h1 = await confirm_begin(880002, 1, 1, uia_line, ch="uia", el_t=t_cur.table, el_n=n_cancel_btn)
        u_early = await send_uia_cmd(uia_line, n_cancel_btn, t_cur.table, tid=880002, extra={
            "confirmed": True, "confirm_id": u_cid1, "payload_sha256": u_h1,
        })
        u_cid2, u_h2 = await confirm_begin(880002, 1, 1, uia_line, ch="uia", el_t=t_cur.table, el_n=n_cancel_btn)
        await asyncio.sleep(0.48)
        u_valid = await send_uia_cmd(uia_line, n_cancel_btn, t_cur.table, tid=880002, extra={
            "confirmed": True, "confirm_id": u_cid2, "payload_sha256": u_h2,
        })
        u_replay = await send_uia_cmd(uia_line, n_cancel_btn, t_cur.table, tid=880002, extra={
            "confirmed": True, "confirm_id": u_cid2, "payload_sha256": u_h2,
        })
        await asyncio.sleep(0.2)
        cancel_btn_presses = len([1 for _, l in fx_a.press_events(t_wd) if "label=取消" in l])

        ok_s3 = (
            not rep_early.get("ok") and "confirm_mismatch" in (rep_early.get("error") or "")
            and not rep_tamper.get("ok") and "confirm_mismatch" in (rep_tamper.get("error") or "")
            and cur_after_tamper == cur_before_tamper
            and rep_valid.get("ok") and abs(cur_after_valid[0] - target_pt[0]) <= 5 and abs(cur_after_valid[1] - target_pt[1]) <= 5
            and not rep_replay.get("ok") and "confirm_mismatch" in (rep_replay.get("error") or "")
            and not u_early.get("ok") and "confirm_mismatch" in (u_early.get("error") or "")
            and u_valid.get("ok") and not u_replay.get("ok") and "confirm_mismatch" in (u_replay.get("error") or "")
            and cancel_btn_presses == 1
        )
        record("S3_ticket_quiet_hash_single_use_uia_and_foreground", ok_s3, {
            "fg_under_400ms": {"ok": rep_early.get("ok"), "err": rep_early.get("error")},
            "fg_tampered_hash": {"ok": rep_tamper.get("ok"), "err": rep_tamper.get("error"), "cursor_unchanged": cur_after_tamper == cur_before_tamper},
            "fg_valid_ticket": {"ok": rep_valid.get("ok"), "cursor_target": target_pt, "cursor_actual": cur_after_valid},
            "fg_replay_new_cmd_and_op": {"ok": rep_replay.get("ok"), "err": rep_replay.get("error")},
            "uia_under_400ms": {"ok": u_early.get("ok"), "err": u_early.get("error")},
            "uia_valid_ticket": {"ok": u_valid.get("ok"), "err": u_valid.get("error")},
            "uia_replay": {"ok": u_replay.get("ok"), "err": u_replay.get("error")},
            "uia_cancel_button_total_executions": cancel_btn_presses,
        })

        # ================================================================= S4 External physical takeover stop latency + background task unaffected
        fx_a.reset_fields()
        # Focus 备注 via foreground physical element click from winlive (tagged -> does NOT trigger Monitor takeover)
        n_note = find_n_for_pid(lambda e: e.get("role") == "field" and e.get("title") == "备注")
        r_focus_note = await send_fg_cmd(f"press #{n_note}", 770001, extra={"element": {"table": latest().table, "n": n_note}})
        await asyncio.sleep(0.2)
        focused_info = uia_field_map(fx_a.pid).get("focused", "")

        stop_local_ms: list[float] = []
        stop_roundtrip_ms: list[float] = []
        typed_counts: list[int] = []
        outcomes: list[str] = []

        for trial in range(12):
            uia_field_map(fx_a.pid, clear=True)
            long_s = "".join(random.SystemRandom().choices(string.ascii_letters + string.digits, k=95))
            lease_id = await get_lease(770100 + trial)
            cid = "c_" + uuid.uuid4().hex[:20]
            w = {
                "cmd_id": cid, "op_id": "op_" + uuid.uuid4().hex[:24],
                "task_id": 770100 + trial, "epoch": 1, "revision": 1,
                "lease_id": lease_id, "confirm_id": "",
                "channel": "foreground", "line": f'type "{long_s}"', "mode": "drive",
                "view_key": 0, "frame_seq": latest().frame_seq, "captured_after_t": 0.0,
                "pid": fx_a.pid, "ax_only": False, "confirmed": False, "payload_sha256": "",
                "timeout_ms": 1800, "settle_hint": "none",
            }
            fut = asyncio.create_task(fs.request_pend(cid, "computer.commands", 5.0, {"cmds": [w]}))
            # Give typing ~35ms head start so we genuinely interrupt mid-string
            await asyncio.sleep(0.035)
            t_inject = inject_user_key_real(0x7C)  # VK_F13 untagged physical key (no text side-effect)
            reply = await asyncio.wait_for(fut, timeout=5.0)
            t_reply = time.monotonic()
            # Client [winlive res] log timestamp for this cmd_id
            t_client_stop = None
            for _ in range(50):
                rows = [(t, l) for t, l in wl.snapshot() if t >= t_inject - 0.5 and f"cmd={cid} " in l and "[winlive res]" in l]
                if rows:
                    t_client_stop = rows[0][0]
                    break
                await asyncio.sleep(0.002)
            if t_client_stop is None:
                t_client_stop = t_reply
            stop_local_ms.append(round((t_client_stop - t_inject) * 1000, 2))
            stop_roundtrip_ms.append(round((t_reply - t_inject) * 1000, 2))
            typed_counts.append(int((reply or {}).get("typed_chars") or 0))
            outcomes.append(str((reply or {}).get("outcome")))
            await asyncio.sleep(0.12)  # let user_input_seq settle between trials

        # Background task unaffected + foreground task paused on user-input nack
        from freefall.fastlane.state import TaskContext

        t_fg_sim = TaskContext(task_id=next(hub.task_ids), target_id="local", user_text="前台任务", session=fs, view_key=0)
        t_bg_sim = TaskContext(task_id=next(hub.task_ids), target_id="local", user_text="后台任务", session=fs, view_key=0)
        t_fg_sim.active_foreground = True
        t_bg_sim.active_foreground = False
        t_fg_sim.state = "executing"
        t_bg_sim.state = "executing"
        coord.tasks[t_fg_sim.task_id] = t_fg_sim
        coord.tasks[t_bg_sim.task_id] = t_bg_sim
        await coord.on_nack(fs, {
            "scope": "user-input", "cmd_ids": [], "released": [], "namespace": "foreground", "user_input_seq": 9999991,
        })
        fg_paused_by_nack = t_fg_sim.state == "paused" and t_fg_sim.pause_kind == "user_takeover"
        bg_unaffected_by_nack = t_bg_sim.state == "executing"
        for t in (t_fg_sim, t_bg_sim):
            if not t.cancelled:
                await coord._cancel_task(t)

        p50_l = percentile(stop_local_ms, 50)
        p95_l = percentile(stop_local_ms, 95)
        p95_r = percentile(stop_roundtrip_ms, 95)
        all_stopped_early = all(tc < 95 and oc in ("partial", "not_dispatched") for tc, oc in zip(typed_counts, outcomes))

        record("S4_user_takeover_stop_latency_and_background_continues", (
            p95_l <= 25.0 and all_stopped_early and fg_paused_by_nack and bg_unaffected_by_nack
        ), {
            "trials": 12, "focus_before_trials": focused_info,
            "client_observed_stop_ms": {"p50": round(p50_l, 2), "p95": round(p95_l, 2), "max": max(stop_local_ms), "all": stop_local_ms},
            "brain_received_result_roundtrip_ms": {"p50": round(percentile(stop_roundtrip_ms, 50), 2), "p95": round(p95_r, 2), "max": max(stop_roundtrip_ms)},
            "typed_chars_per_interrupted_95_char_line": typed_counts,
            "outcomes": outcomes, "all_interrupted_before_line_end": all_stopped_early,
            "foreground_task_paused_with_user_takeover": fg_paused_by_nack,
            "background_task_kept_running": bg_unaffected_by_nack,
            "nack_events_logged_count": len(nack_log),
        })

        # ================================================================= S5 Esc Esc stop release & abrupt brain disconnect release
        # First release any pending nack pause cleanly via a fresh cancel floor (clears esc_hold)
        # Note: after user-input nack no esc_hold set; hold shift directly
        r_hold1 = await send_fg_cmd("hold shift", 780001)
        await asyncio.sleep(0.08)
        down_before_esc = shift_is_down()

        n_nack_before_esc = len(nack_log)
        inject_user_key_real(0x1B)
        await asyncio.sleep(0.10)
        t_esc2 = inject_user_key_real(0x1B)
        esc_release_ms = None
        deadline_esc = time.monotonic() + 2.0
        while time.monotonic() < deadline_esc:
            if not shift_is_down():
                esc_release_ms = round((time.monotonic() - t_esc2) * 1000, 2)
                break
            await asyncio.sleep(0.002)
        await asyncio.sleep(0.3)
        esc_nacks = [n for n in nack_log[n_nack_before_esc:] if n["scope"] == "escape"]

        # Re-hold shift after clearing esc_hold via task cancel with bumped epoch, then abrupt WS TCP close
        t_dc = 780002
        fs.send_json  # raise task floor to 5 via task cancel
        await fs.send_json("computer.input.cancel", {
            "cancel_scope": "task", "task_id": t_dc, "min_valid_epoch": 5, "min_valid_revision": 1,
            "cmd_ids": [], "confirm_ids": [],
        })
        # Get lease with epoch 5 and send hold shift with epoch 5
        lease_dc = await get_lease(t_dc, 5, 1)
        cid_dc = "c_" + uuid.uuid4().hex[:20]
        w_dc = {
            "cmd_id": cid_dc, "op_id": "op_" + uuid.uuid4().hex[:24],
            "task_id": t_dc, "epoch": 5, "revision": 1,
            "lease_id": lease_dc, "confirm_id": "",
            "channel": "foreground", "line": "hold shift", "mode": "drive",
            "view_key": 0, "frame_seq": latest().frame_seq, "captured_after_t": 0.0,
            "pid": fx_a.pid, "ax_only": False, "confirmed": False, "payload_sha256": "",
            "timeout_ms": 1500, "settle_hint": "fast",
        }
        rep_hold_dc = await fs.request_pend(cid_dc, "computer.commands", 4.0, {"cmds": [w_dc]})
        await asyncio.sleep(0.1)
        down_before_disconnect = shift_is_down()

        t_disc = time.monotonic()
        # Abruptly close server-side socket transport (simulate brain process crash / kill without clean close frame)
        try:
            fs.ws.transport.close()
        except Exception:
            try:
                fs.ws.close()
            except Exception:
                pass
        disc_release_ms = None
        deadline_d = time.monotonic() + 3.0
        while time.monotonic() < deadline_d:
            if not shift_is_down():
                disc_release_ms = round((time.monotonic() - t_disc) * 1000, 2)
                break
            await asyncio.sleep(0.003)
        await asyncio.sleep(0.3)

        record("S5_esc_twice_and_brain_crash_release_held_keys", (
            down_before_esc and esc_release_ms is not None and esc_release_ms <= 100 and len(esc_nacks) >= 1
            and down_before_disconnect and disc_release_ms is not None and disc_release_ms <= 1500
        ), {
            "shift_physically_down_after_hold": down_before_esc,
            "esc_esc_release_ms": esc_release_ms, "escape_nack_received_by_brain": len(esc_nacks),
            "shift_down_before_brain_tcp_drop": down_before_disconnect,
            "hold_dc_reply_ok": (rep_hold_dc or {}).get("ok"),
            "disconnect_release_ms": disc_release_ms,
            "winlive_log_tail": wl.tail(10),
        })

    except Exception as e:
        import traceback

        traceback.print_exc()
        record("safety_suite_exception", False, {"error": f"{type(e).__name__}: {e}", "wl_tail": wl.tail(40)})
    finally:
        if ctl is not None:
            ctl.close()
        wl.stop()
        fx_a.stop()
        fx_b.stop()
        srv.close()
        try:
            await srv.wait_closed()
            await coord.stop()
        except Exception:
            pass

    passed = sum(1 for r in results if r["ok"])
    print(f"SUITE_SAFETY_SUMMARY {passed}/{len(results)} passed -> {ev_dir / 'results.json'}", flush=True)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
