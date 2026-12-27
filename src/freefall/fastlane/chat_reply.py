# -*- coding: utf-8 -*-
"""Fast streaming pure-text conversational reply for live voice (chat / questions / feedback) via local free model."""
from __future__ import annotations

import json
import time
from typing import Any, Awaitable, Callable

import httpx

CHAT_SYSTEM_PROMPT = (
    "你是用户电脑上的实时语音助手。用户正对着电脑直接对你说话。请用简短自然的中文口语直接回应他："
    "一句话或两句话、总共不超过40个汉字，简洁自然；不要markdown符号、不要列表编号、不要表情符号。"
    "如果他是在抱怨你没回应，先简短道歉并告诉他你现在能听见。绝对不要声称你已经替他点击或输入了任何内容。"
)

_SHARED_CLIENT: httpx.AsyncClient | None = None


def _client() -> httpx.AsyncClient:
    global _SHARED_CLIENT
    if _SHARED_CLIENT is None or _SHARED_CLIENT.is_closed:
        _SHARED_CLIENT = httpx.AsyncClient(timeout=httpx.Timeout(12.0, connect=2.0))
    return _SHARED_CLIENT


async def close_chat_client() -> None:
    global _SHARED_CLIENT
    if _SHARED_CLIENT is not None and not _SHARED_CLIENT.is_closed:
        await _SHARED_CLIENT.aclose()
    _SHARED_CLIENT = None


def _headers(cfg: Any) -> dict[str, str]:
    h = {"Content-Type": "application/json"}
    try:
        k = cfg.model_api_key()
        if k:
            h["Authorization"] = f"Bearer {k}"
    except Exception:
        pass
    return h


async def warm_chat_cache(cfg: Any) -> float:
    t0 = time.monotonic()
    payload = {
        "model": cfg.planner_model_primary,
        "messages": [
            {"role": "system", "content": CHAT_SYSTEM_PROMPT},
            {"role": "user", "content": "你好"},
        ],
        "max_tokens": 80,
        "reasoning_effort": "none",
        "stream": False,
    }
    try:
        await _client().post(cfg.planner_base_url.rstrip("/") + "/chat/completions", json=payload, headers=_headers(cfg))
    except Exception:
        pass
    return (time.monotonic() - t0) * 1000.0


def _clean_md(s: str) -> str:
    for ch in ("*", "`", "#"):
        s = s.replace(ch, "")
    return " ".join(s.split()).strip()


def _finish_clean(s: str) -> str:
    """Avoid leaving user with a dangling half clause cut by token limit."""
    s = s.strip()
    if not s:
        return s
    if s[-1] in "。！？!?，,；;~…":
        return s
    # If very short tail dangling (<4 chars) after last comma/period, trim back to last punctuation
    m = list(s.rfind(p) for p in "。！!；;，,")
    last_p = max(m) if m else -1
    if last_p >= 0 and len(s) - last_p - 1 <= 3:
        return s[: last_p + 1].rstrip("，,") + "…"
    return s


async def stream_chat_reply(
    text: str,
    cfg: Any,
    on_update: Callable[[str], Awaitable[None]],
) -> tuple[str, float, float | None]:
    """Streams reply via SSE; calls `on_update` throttled (~120ms) and once at end. Always delivers non-empty final."""
    t0 = time.monotonic()
    clean = " ".join((text or "").split()).strip()[:300]
    if not clean:
        r = "我在听，你想让我做什么直接说就行。"
        await on_update(r)
        return r, (time.monotonic() - t0) * 1000.0, (time.monotonic() - t0) * 1000.0

    url = cfg.planner_base_url.rstrip("/") + "/chat/completions"
    models_to_try = [(cfg.planner_model_secondary, "none"), (cfg.planner_model_primary, "none")]

    for model, eff in models_to_try:
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": CHAT_SYSTEM_PROMPT},
                {"role": "user", "content": clean},
            ],
            "max_tokens": 260,  # generous headroom so hidden reasoning never truncates visible 40-char reply
            "temperature": 0.4,
            "reasoning_effort": eff,
            "stream": True,
        }
        acc = ""
        last_emit_t = 0.0
        last_emitted = ""
        first_ms: float | None = None
        try:
            async with _client().stream("POST", url, json=payload, headers=_headers(cfg)) as resp:
                if resp.status_code != 200:
                    continue
                async for raw_line in resp.aiter_lines():
                    line = raw_line.strip()
                    if not line.startswith("data:"):
                        continue
                    data_s = line[5:].strip()
                    if data_s == "[DONE]":
                        break
                    try:
                        j = json.loads(data_s)
                        delta = ((j.get("choices") or [{}])[0].get("delta") or {}).get("content") or ""
                    except Exception:
                        continue
                    if not delta:
                        continue
                    acc += delta
                    now = time.monotonic()
                    cur = _clean_md(acc)
                    if cur and (now - last_emit_t >= 0.12 or len(cur) - len(last_emitted) >= 8):
                        if first_ms is None:
                            first_ms = (now - t0) * 1000.0
                        last_emit_t = now
                        last_emitted = cur
                        await on_update(cur[:180])
            final_txt = _finish_clean(_clean_md(acc))
            if final_txt:
                if final_txt != last_emitted:
                    await on_update(final_txt[:180])
                return final_txt[:180], (time.monotonic() - t0) * 1000.0, first_ms
        except Exception:
            continue

    total_ms = (time.monotonic() - t0) * 1000.0
    fallback = "我在听，刚才模型有点慢没跟上。你要我做什么操作可以直接再说一遍，我马上执行。"
    await on_update(fallback)
    return fallback, total_ms, None
