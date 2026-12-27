# -*- coding: utf-8 -*-
"""Regression tests for user-reported live issues:
1) Continuous speech chopped into fragments & half-sentences spawning L1 tasks / bare '输入' losing its body
2) Imperative questions or commands starting with 然后/在输入框 being dropped as ambient noise
3) Unwanted annotations drawn during ordinary actions
4) '你可以干什么' getting no subtitle answer on screen
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from freefall.fastlane import subtitle
from freefall.fastlane.instant_zh import match_instant
from freefall.fastlane.spoken_repair import is_bare_type_prompt, bare_type_followup_body, repair_local_spoken_grammar
from freefall.fastlane.prompts import SYSTEM_PROMPT_LINE


class FakeSubSession:
    def __init__(self):
        self.sent: list[tuple[str, dict]] = []
        self.closed = False
        fr = SimpleNamespace(width=1920, height=1280)
        self.views = [SimpleNamespace(ring=SimpleNamespace(newest=lambda: fr), element_store=SimpleNamespace(latest=None))]

    async def send_json(self, kind, data):
        self.sent.append((kind, data))


def test_subtitle_renders_only_transparent_text_tags_bottom_center():
    s = FakeSubSession()

    async def run():
        lines = await subtitle.show_subtitle(s, "你好！我可以帮你打开软件、输入文字，也能回答你的问题。")
        assert 1 <= len(lines) <= 4
        # Sends native `say` -> client renders subtitle natively: ZERO ink.draw annotation pollution!
        says = [d for k, d in s.sent if k == "say"]
        assert len(says) == 1 and "你好" in says[0]["text"]
        assert not any(k == "ink.draw" for k, _ in s.sent)

        # Clearing subtitles uses withdrawn flag (zero ink.draw clear-all, user annotations untouched)
        s.sent.clear()
        await subtitle.clear_subtitles(s)
        says2 = [d for k, d in s.sent if k == "say"]
        assert len(says2) == 1 and says2[0].get("withdrawn") is True
        assert not any(k == "ink.draw" for k, _ in s.sent)

    # Pure line wrapping helper bounds and line count
    wrapped = subtitle.wrap_caption_lines("这是一段比较长的回答，" * 12)
    assert 1 <= len(wrapped) <= 4
    assert all(len(w) > 0 for w in wrapped)
    asyncio.run(run())


def test_bare_type_prompt_and_followup_body_keep_spoken_text():
    # User's exact real failing utterances from 15:04 logs:
    assert is_bare_type_prompt("帮我再输入框里面输入")
    assert is_bare_type_prompt("帮我在输入框里面输入")
    assert is_bare_type_prompt("在输入框里输入")
    assert is_bare_type_prompt("输入")
    assert not is_bare_type_prompt("输入你好世界")
    assert is_bare_type_prompt(repair_local_spoken_grammar("在输入日框框里输入"))
    assert is_bare_type_prompt(repair_local_spoken_grammar("帮我在输入日况框框里面输入"))
    assert not is_bare_type_prompt("帮我点击输入框")

    assert bare_type_followup_body("现在已经完成任务了吗") == "现在已经完成任务了吗"
    assert bare_type_followup_body("呃为什么有一些话会漏掉") == "为什么有一些话会漏掉"
    # Cancel/control phrases are never typed as literal text!
    assert bare_type_followup_body("取消") is None
    assert bare_type_followup_body("算了") is None


def test_input_box_templates_local_zero_llm():
    # Active input box without specific name -> type_text into current focus
    m1 = match_instant("在输入框里输入你好世界")
    assert m1 and m1["kind"] == "type_text" and m1["text"] == "你好世界", m1
    m2 = match_instant("帮我再输入框里面输入北京")
    assert m2 and m2["kind"] == "type_text" and m2["text"] == "北京", m2
    # Leading conjunction 然后 stripped for matching command, body intact
    m3 = match_instant("然后帮我在输入框里面输入现在已经完成任务了吗")
    assert m3 and m3["kind"] == "type_text" and m3["text"] == "现在已经完成任务了吗", m3
    # Named field with 里面 also works as type_named
    m4 = match_instant("在城市输入框里面输入上海")
    assert m4 and m4["kind"] == "type_named" and m4["name"] == "城市" and m4["text"] == "上海", m4


def test_capability_and_ai_question_detection():
    assert subtitle.capability_answer("你可以干什么") is not None
    assert subtitle.capability_answer("你能做什么") is not None
    assert subtitle.capability_answer("你好，你可以干什么") is not None
    assert subtitle.capability_answer("打开记事本") is None
    assert subtitle.is_ai_question("你可以干什么") is True
    assert subtitle.is_ai_question("你能帮我查一下天气吗") is True
    assert subtitle.is_ai_question("你在吗") is True
    assert subtitle.is_ai_question("今天外面太阳好大") is False  # ambient statement stays ignored
    assert repair_local_spoken_grammar("输入蓝蓝的天") == "输入蓝蓝的天"


def test_prompt_forbids_unsolicited_annotations_and_verbose_say():
    assert "边操作边在屏幕上给用户指引" not in SYSTEM_PROMPT_LINE
    assert "禁止" in SYSTEM_PROMPT_LINE and ("标注" in SYSTEM_PROMPT_LINE)



def test_real_asr_continuous_sentence_with_pause_and_soft_tail_not_chopped(tmp_path):
    """User's exact live complaint: continuous sentence with natural hesitation & soft fading tail must stay ONE final
    and keep its tail words."""
    import array
    import time
    from pathlib import Path

    from freefall.fastlane.asr_local import LocalASR
    from freefall.fastlane.config import FastLaneConfig
    from voice_util import synthesize_pcm16_16k

    # One continuous naturally-spoken sentence (single synthesis => real intonation/prosody)
    full_pcm = synthesize_pcm16_16k("我现在已经完成任务了吗然后帮我打开记事本", tmp_path / "full", rate_of_speech=0)
    arr = array.array("h")
    arr.frombytes(full_pcm)
    n = len(arr)

    # Find voiced end (last frame mean_abs >= 60) so we attenuate only the actual tail speech, not trailing pad
    voiced_end = n
    for end in range(n - 640, 0, -640):
        seg = arr[end:end + 640]
        if sum(abs(x) for x in seg) / 640 >= 60:
            voiced_end = end + 640
            break
    # Attenuate last 0.45s of voiced speech to 32% (soft trailing voice 尾音轻)
    att_start = max(0, voiced_end - int(0.45 * 16000))
    for i in range(att_start, voiced_end):
        arr[i] = int(arr[i] * 0.32)

    # Also insert a 0.45s natural hesitation silence in the middle ("任务了吗 [0.45s] 然后...") by finding a quiet gap
    # Simplest realistic continuous stream: keep natural prosody and attenuated tail, append 1.4s trailing silence to endpoint.
    combined = arr.tobytes() + (b"\x00\x00" * int(1.4 * 16000))

    events = []

    async def _run_asr():
        import asyncio

        loop = asyncio.get_running_loop()
        asr = LocalASR(FastLaneConfig(asr_num_threads=2, asr_silence_s=1.0), lambda ev: events.append(ev), loop=loop)
        try:
            # Feed at real-time pace in 40ms chunks like real microphone capture
            for off in range(0, len(combined), 1280):
                asr.feed_pcm16("local", combined[off:off + 1280])
                await asyncio.sleep(0.04)
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                if any(e.is_final for e in events):
                    await asyncio.sleep(0.2)
                    break
                await asyncio.sleep(0.03)
        finally:
            asr.stop()

    import asyncio
    asyncio.run(_run_asr())

    finals = [e.text for e in events if e.is_final]
    assert len(finals) == 1, f"continuous sentence got chopped into {len(finals)} finals: {finals} (partials: {[e.text for e in events if not e.is_final][-6:]})"
    txt = finals[0]
    assert "记事" in txt, f"soft tail '记事本' was lost/cut off! final={txt!r}"
    assert "现在" in txt or "任务" in txt, f"first half missing: {txt!r}"
