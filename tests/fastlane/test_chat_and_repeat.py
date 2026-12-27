# -*- coding: utf-8 -*-
"""Tests for conversational reply never dropping user speech & exact-repeat folding."""
from __future__ import annotations

import asyncio

from freefall.fastlane.chat_reply import stream_chat_reply
from freefall.fastlane.config import FastLaneConfig
from freefall.fastlane.spoken_repair import collapse_exact_repeat, is_direct_desktop_action
from freefall.fastlane.subtitle import no_reply_complaint_answer


def test_collapse_exact_repeat_folds_human_repetition_not_stutter():
    assert collapse_exact_repeat("你好你可以干什么你好你可以干什么") == "你好你可以干什么"
    assert collapse_exact_repeat("你可以干什么你可以干什么") == "你可以干什么"
    assert collapse_exact_repeat("打开记事本打开记事本打开记事本") == "打开记事本"
    # Never mangles normal sentences or partial overlaps
    assert collapse_exact_repeat("为什么我说的话他没有回复我") == "为什么我说的话他没有回复我"
    assert collapse_exact_repeat("研究生活") == "研究生活"


def test_no_reply_complaint_gets_instant_local_answer():
    a = no_reply_complaint_answer("为什么我说的话他没有回复我")
    assert a is not None and "抱歉" in a
    assert no_reply_complaint_answer("有一些操作什么的都没有回复我") is not None
    assert no_reply_complaint_answer("打开记事本") is None


def test_direct_desktop_vs_chat_routing():
    # Desktop commands go to desktop
    assert is_direct_desktop_action("打开记事本") is True
    assert is_direct_desktop_action("在输入框里输入你好") is True
    assert is_direct_desktop_action("往下滚两格") is True
    assert is_direct_desktop_action("用蓝色圈出保存") is True
    assert is_direct_desktop_action("关闭实时检测") is True
    # Conversational / questions / complaints go to chat (never silently dropped!)
    assert is_direct_desktop_action("为什么我说的话他没有回复我") is False
    assert is_direct_desktop_action("今天天气怎么样") is False
    assert is_direct_desktop_action("有一些操作什么的都没有回复我") is False
    assert is_direct_desktop_action("你给我讲个笑话吧") is False


def test_stream_chat_reply_fallback_never_silent_on_failure(monkeypatch):
    from freefall.fastlane import chat_reply

    class _BadStream:
        async def __aenter__(self):
            raise RuntimeError("simulated network failure")
        async def __aexit__(self, *a):
            return False

    class _FakeClient:
        def stream(self, *a, **kw):
            return _BadStream()

    monkeypatch.setattr(chat_reply, "_client", lambda: _FakeClient())

    async def run():
        got = []

        async def on_u(t):
            got.append(t)

        final, total_ms, first_ms = await chat_reply.stream_chat_reply("测试网络断开", FastLaneConfig(), on_u)
        assert final and got and got[-1] == final
        assert first_ms is None

    asyncio.run(run())
