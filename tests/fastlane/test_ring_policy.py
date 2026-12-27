# -*- coding: utf-8 -*-
"""Unit tests for FastGate rare-ring policy (5s cursor ring ONLY for important actions)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from freefall.commands import parse_line
from freefall.elements import ElementTable
from freefall.fastlane.safety import FastGate, is_critical_activation, should_show_ring
from freefall.safety.gate import Verdict


def _table() -> ElementTable:
    return ElementTable(
        table="t_ring", frame_seq=1, width=1200, height=800,
        elements={
            1: {"role": "button", "title": "确定", "x": 10, "y": 10, "w": 60, "h": 24},
            2: {"role": "button", "title": "保存", "x": 90, "y": 10, "w": 60, "h": 24},
            3: {"role": "button", "title": "发送", "x": 170, "y": 10, "w": 60, "h": 24},
            4: {"role": "button", "title": "执行", "x": 250, "y": 10, "w": 60, "h": 24},
            5: {"role": "button", "title": "支付", "x": 330, "y": 10, "w": 60, "h": 24},
            6: {"role": "field", "title": "城市", "x": 10, "y": 60, "w": 160, "h": 24},
            7: {"role": "password", "title": "密码", "x": 10, "y": 100, "w": 160, "h": 24},
            8: {"role": "button", "title": "取消", "x": 250, "y": 10, "w": 60, "h": 24},
            9: {"role": "button", "title": "提交订单", "x": 410, "y": 10, "w": 90, "h": 24},
        },
    )


def test_policy_routine_no_ring_critical_ring():
    t = _table()
    for n in (1, 2, 8):
        cmd = parse_line(f"press #{n}", width=1200, height=800, elements=t)
        v = Verdict(action="confirm", reason=f'target is button "{cmd.args["element"]["title"]}"', force=False)
        assert not should_show_ring(cmd, v), n
        assert not is_critical_activation(cmd, v), n

    # Only outward Send button (#3) auto-rings; 执行 (#4) / 支付 (#5 non-force) / 提交订单 (#9 non-force) do NOT auto-ring!
    for n in (3,):
        cmd = parse_line(f"press #{n}", width=1200, height=800, elements=t)
        v_allow = Verdict(action="allow", reason="", force=False)
        assert is_critical_activation(cmd, v_allow), n
        assert should_show_ring(cmd, v_allow), n

    for n in (4, 5, 9):
        cmd = parse_line(f"press #{n}", width=1200, height=800, elements=t)
        v_allow = Verdict(action="allow", reason="", force=False)
        assert not is_critical_activation(cmd, v_allow), n
        assert not should_show_ring(cmd, v_allow), n
        # But upstream force=True payment/send verdicts still ring for #5/#9 via reason
    cmd_pay = parse_line("press #5", width=1200, height=800, elements=t)
    assert should_show_ring(cmd_pay, Verdict(action="confirm", reason="always asks: payment 支付", force=True))

    # Ordinary typing containing words like 发送/执行 is NOT an activation -> never rings
    cmd_type = parse_line('type #6 "请帮我执行并发给同事"', width=1200, height=800, elements=t)
    assert not is_critical_activation(cmd_type, Verdict(action="confirm", reason="risk"))
    assert not should_show_ring(cmd_type, Verdict(action="confirm", reason="risk 0.7"))

    # Coordinate click on a Send button via reason string
    cmd_xy = parse_line("click 200 22", width=1200, height=800, elements=t)
    assert is_critical_activation(cmd_xy, Verdict(action="allow", reason='target is button "发送"'))

    # Dangerous shell text rings
    cmd_sh = parse_line('type #6 "rm -rf /tmp/demo"', width=1200, height=800, elements=t)
    assert is_critical_activation(cmd_sh, Verdict(action="confirm", reason="terminal"))

    # shift+delete is NOT an outward send: stays silent (rare ring policy)
    cmd_sd = parse_line("press shift+delete", width=1200, height=800, elements=t)
    assert not should_show_ring(cmd_sd, Verdict(action="confirm", reason="keys"))

    # Password field typing must NEVER be given confirmed=True via routine auto-allow
    cmd_pw = parse_line('type #7 "abc123"', width=1200, height=800, elements=t)
    assert not should_show_ring(cmd_pw, Verdict(action="confirm", reason="password field", force=True))


def test_fastgate_finalize_sets_no_confirmed_on_auto_allow_and_rings_on_send(monkeypatch):
    import brain_host
    brain_host.as_brain_host(monkeypatch, "windows")

    async def _impl():
        t = _table()
        emitted = []

        class _S:
            cmd_id = "c_test"
            mode = "drive"
            held: set = set()
            typed_line = ""
            confirmations = True
            platform = "windows"
            state = {"held": []}
            cfg = SimpleNamespace(
                risk_threshold=0.6, risk_timeout_s=2.0, risk_check="mutating", risk_fast_path=True,
            )

            async def emit(self, typ, **kw):
                emitted.append((typ, kw))

            async def label(self, _t):
                pass

        class _Gate(FastGate):
            def __init__(self):
                super().__init__(_S(), decider=None)
                self.live = True
                self.asked = []

            async def ask(self, cmd, v):  # bound to self.confirm by SafetyGate.__init__
                self.asked.append(cmd.raw)
                return False  # user cancels / test default

            def in_order_verdict(self, cmd, v):
                return v

        g = _Gate()
        # Routine 确定 confirm -> allowed without calling confirm/ring and without confirmed=True
        c_ok = parse_line("press #1", width=1200, height=800, elements=t)
        v_ok = await g.finalize(c_ok, Verdict(action="confirm", reason='target is button "确定"'))
        assert v_ok.action == "allow" and v_ok.confirmed is False and g.asked == []

        # Send button even when upstream said allow -> upgraded to confirm and goes through self.confirm
        c_send = parse_line("press #3", width=1200, height=800, elements=t)
        v_send = await g.finalize(c_send, Verdict(action="allow", reason='target is button "发送"'))
        assert g.asked == ["press #3"]
        assert v_send.action == "deny"  # confirm returned False -> denied
        assert v_send.confirmed is False

        # Explicit deny is NEVER touched
        v_deny = await g.finalize(c_ok, Verdict(action="deny", reason="hard floor deny"))
        assert v_deny.action == "deny" and g.asked == ["press #3"]

    asyncio.run(_impl())
