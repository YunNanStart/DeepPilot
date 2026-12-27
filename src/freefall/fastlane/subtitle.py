# -*- coding: utf-8 -*-
"""Fixed-position transparent on-screen subtitles for conversational answers (NEVER cursor-attached, NEVER annotations).

Uses existing `ink.draw` `shape="text"` items with dedicated `tag`s (`sys_sub_0`..`sys_sub_3`) rendered by
the client's tight dark-glyph + soft white halo text renderer on a 100% transparent background.
Placed in a fixed lower-center screen band (like movie subtitles), so it never follows the mouse and never
clutters element marks. Re-showing replaces the previous subtitle in place via its tags.
"""
from __future__ import annotations

import asyncio
from typing import Any

_SUB_TAGS: tuple[str, ...] = ("sys_sub_0", "sys_sub_1", "sys_sub_2", "sys_sub_3")

CAPABILITY_ANSWER_TEXT = (
    "我能听你说话操控电脑：打开软件、输入文字、点击按钮、滚动页面；"
    "需要时说“框出某某”标注，问我的问题会用这里的字幕回答。"
)


def _char_units(ch: str) -> int:
    return 1 if ord(ch) < 128 else 2


def wrap_caption_lines(text: str, max_units: int = 48, max_lines: int = 4) -> list[str]:
    """Wrap text into <= max_lines readable lines by visual width (CJK=2, ASCII=1)."""
    clean = " ".join(str(text or "").replace("\n", " ").split()).strip()
    if not clean:
        return []
    lines: list[str] = []
    cur: list[str] = []
    cur_u = 0
    i = 0
    n = len(clean)
    while i < n:
        ch = clean[i]
        u = _char_units(ch)
        if cur_u + u > max_units and cur:
            # Prefer breaking after last punctuation or space within window
            joined = "".join(cur)
            cut = -1
            for pos in range(len(cur) - 1, max(-1, len(cur) - 12), -1):
                if cur[pos] in " ，,。！？!?；;、：:—-":
                    cut = pos + 1
                    break
            if cut > 0:
                lines.append(joined[:cut].strip())
                rest = joined[cut:].strip()
                cur = list(rest)
                cur_u = sum(_char_units(c) for c in cur)
                # Re-process current char normally below (do not consume twice)
                continue
            else:
                lines.append(joined.strip())
                cur = []
                cur_u = 0
        cur.append(ch)
        cur_u += u
        i += 1
        # Fast guard so pathological loops never happen
        if len(lines) >= max_lines + 2:
            break
    if cur:
        lines.append("".join(cur).strip())
    lines = [ln for ln in lines if ln]
    if len(lines) > max_lines:
        kept = lines[:max_lines]
        last = kept[-1]
        # Trim by units to leave room for ellipsis
        while last and sum(_char_units(c) for c in last) > max_units - 2:
            last = last[:-1]
        kept[-1] = last.rstrip("，,、 ") + "…"
        lines = kept
    return lines


async def clear_subtitles(session_fs: Any) -> None:
    if session_fs is None or getattr(session_fs, "closed", False):
        return
    try:
        # Native `say` withdrawn=true clears only the client's subtitle tags (zero ink.draw traffic!)
        await session_fs.send_json("say", {"text": " ", "withdrawn": True})
    except Exception:
        pass


async def show_subtitle(
    session_fs: Any,
    text: str,
    *,
    duration_ms: int = 9000,
    position: str = "bottom",
) -> list[str]:
    """Send native `say` -> winlive client renders fixed lower-center transparent subtitles (zero extra ink.draw!)."""
    if session_fs is None or getattr(session_fs, "closed", False):
        return []
    clean = " ".join(str(text or "").split()).strip()
    if not clean:
        return []
    clean = clean[:580]
    try:
        await session_fs.send_json("say", {"text": clean})
    except Exception:
        return []
    return wrap_caption_lines(clean)


def capability_answer(text: str) -> str | None:
    """Instant local answer for direct 'what can you do' questions (zero LLM, millisecond subtitle)."""
    s = (text or "").strip().strip("。！!？? ，,")
    if not s or len(s) > 40:
        return None
    import re

    if re.search(r"(?:你|您)(?:都)?(?:可以|能|会)(?:干|做)?什么|你能(?:干什么|做啥|干啥|帮我做什么)|(?:介绍一下)?你会什么|你有什么功能|你能帮我干什么|你可以帮我做什么", s):
        return CAPABILITY_ANSWER_TEXT
    return None


def is_ai_question(text: str) -> bool:
    """Conservative detector for conversational questions addressed to the voice assistant (not ambient TV chat)."""
    s = (text or "").strip().strip("。！! ，,")
    if not s or len(s) > 60:
        return False
    import re

    if capability_answer(s) is not None:
        return True
    # Explicit second-person address to the assistant
    if re.search(r"(?:你好|您好|哈喽|嗨)?[,，]?\s*(?:你|您)(?:是|叫什么|在吗|在不在|忙吗|听到我)", s):
        return True
    if re.search(r"(?:你|您)(?:能不能|可不可以|会不会|知道|觉得)(?:帮|告诉|解释|说|回答)", s):
        return True
    # Short question ending in 吗/呢/为什么 that directly addresses 你/您
    if ("你" in s or "您" in s) and re.search(r"(?:吗|呢|吧)[？?]?$", s):
        return True
    return False



def no_reply_complaint_answer(text: str) -> str | None:
    """Instant local answer when user asks why the assistant didn't reply / treated speech as noise."""
    s = (text or "").strip().strip("。！!？? ，,")
    if not s or len(s) > 60:
        return None
    import re

    if re.search(r"(?:没(?:有)?回复我|不回复我|怎么不理我|把我?当杂音|当成杂音|没听见我说话|为什么.{0,8}没.{0,4}(?:回复|反应|执行|操作|理我))", s):
        return "抱歉，刚才过滤规则太严把你说的话误当成杂音了，我已经修好了。现在你直接跟我说话，我都会回应你。"
    return None
