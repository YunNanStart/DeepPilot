# -*- coding: utf-8 -*-
"""General line-art sketch generator with TRUE token-level stroke streaming.

Works for ANY subject (cat, dog, flower, house, car, cup, icon...) — NO canned drawing templates.
Emits:
- {"kind": "progress", "index": i, "pts": [...], "closed": False} -> current stroke growing point-by-point
  (only complete coordinate pairs, never half-streamed digits). Lets overlay draw live ink at ~TTFT!
- {"kind": "done", "index": i, "pts": [...], "closed": bool} -> one full `stroke` line completed (newline boundary).
  Used by real-mouse drawing so each pen stroke executes as one continuous `pdrag` drag command.
"""
from __future__ import annotations

import asyncio
import json
import math
from typing import AsyncIterator

import httpx

from .config import FastLaneConfig

SKETCH_SYSTEM_PROMPT = (
    "你是线稿速写引擎，用纯线条轮廓画出指定事物（任何动物、植物、物品、建筑、符号等都可以）。\n"
    "只输出 `stroke` 笔画行，格式严格为：\n"
    "stroke x1 y1 x2 y2 ...\n"
    "要求：\n"
    "1. 坐标是 0~1000 的整数（左上角 0,0，右下 1000,1000，x 向右，y 向下），不要带逗号或多余符号。\n"
    "2. 每条 stroke 是一笔连续不抬笔的线条：直线给 2 个点，曲线给 6~12 个点；闭合轮廓最后一个点必须回到起点坐标。\n"
    "3. 总共 8~15 笔，主体居中在 (500,500) 附近，充分利用 80..920 的空间，比例协调、左右对称、各部件在轮廓交点处精确相接不断开。\n"
    "4. 外轮廓尽量一笔连贯闭合画成，内部关键特征（眼睛、鼻子、门窗、花心等）再用短闭合笔画；突出最有辨识度的特征。\n"
    "5. 严禁输出任何解释、markdown、序号或空行——第一行就直接以 `stroke ` 开始，只输出笔画行。"
)


def _is_num(s: str) -> bool:
    try:
        float(s)
        return True
    except Exception:
        return False


def _parse_tokens_to_pairs(text_after_verb: str, drop_last_partial: bool) -> list[tuple[float, float]]:
    ends_ws = bool(text_after_verb) and text_after_verb[-1].isspace()
    toks = text_after_verb.replace(",", " ").split()
    if drop_last_partial and not ends_ws and toks:
        toks = toks[:-1]
    nums: list[float] = []
    for t in toks:
        if _is_num(t):
            nums.append(float(t))
        else:
            break
    n_pairs = min(len(nums) // 2, 32)
    if n_pairs * 2 != len(nums) and not drop_last_partial:
        # Complete line with odd trailing number -> drop trailing unpaired number cleanly
        pass
    pts = [(nums[2 * i], nums[2 * i + 1]) for i in range(n_pairs)]
    if any(not (0.0 <= x <= 1000.0 and 0.0 <= y <= 1000.0) for x, y in pts):
        return []
    return pts


def parse_stroke_complete(line: str) -> list[tuple[float, float]] | None:
    s = (line or "").strip()
    if not s or s.startswith("```"):
        return None
    if s.lower().startswith("stroke"):
        tail = s[6:]
    else:
        toks0 = s.split()
        if len(toks0) < 4 or not all(_is_num(t) for t in toks0):
            return None
        tail = s
    pts = _parse_tokens_to_pairs(tail, drop_last_partial=False)
    if len(pts) < 2:
        return None
    span = max(math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]) for i in range(len(pts) - 1))
    if span < 3.0:
        return None
    return pts


def polyline_is_closed(pts: list[tuple[float, float]]) -> bool:
    if len(pts) < 4:
        return False
    return math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) <= 42.0


_DEFAULT_CLIENT: httpx.AsyncClient | None = None


def _get_client() -> httpx.AsyncClient:
    global _DEFAULT_CLIENT
    if _DEFAULT_CLIENT is None or _DEFAULT_CLIENT.is_closed:
        _DEFAULT_CLIENT = httpx.AsyncClient(
            timeout=httpx.Timeout(22.0, connect=3.0),
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=4, keepalive_expiry=90.0),
            trust_env=False,
        )
    return _DEFAULT_CLIENT


async def stream_sketch_events(
    subject: str,
    cfg: FastLaneConfig,
    *,
    model: str | None = None,
    effort: str | None = None,
    max_strokes: int = 16,
) -> AsyncIterator[dict]:
    base_url = cfg.planner_base_url.rstrip("/")
    m = model or cfg.planner_model_primary
    eff = cfg.planner_effort_primary if effort is None else effort

    payload = {
        "model": m,
        "messages": [
            {"role": "system", "content": SKETCH_SYSTEM_PROMPT},
            {"role": "user", "content": f"画：{subject.strip()[:50]}"},
        ],
        "stream": True,
        "max_tokens": 1100,
        "temperature": 0.2,
    }
    if eff:
        payload["reasoning_effort"] = eff

    loop = asyncio.get_running_loop()
    t0 = loop.time()
    headers = {"Authorization": f"Bearer {cfg.model_api_key()}", "Content-Type": "application/json"}

    text_all = ""
    raw_line_pos = 0
    stroke_idx = 0
    cur_emitted_pts = 0

    def drain(final: bool) -> list[dict]:
        nonlocal raw_line_pos, stroke_idx, cur_emitted_pts
        events: list[dict] = []
        while True:
            nl = text_all.find("\n", raw_line_pos)
            if nl == -1:
                break
            ln = text_all[raw_line_pos:nl]
            raw_line_pos = nl + 1
            cur_emitted_pts = 0
            pts = parse_stroke_complete(ln)
            if pts is not None and stroke_idx < max_strokes:
                events.append({"kind": "done", "index": stroke_idx, "pts": pts, "closed": polyline_is_closed(pts),
                               "t_rel_ms": round((loop.time() - t0) * 1000.0, 1)})
                stroke_idx += 1
        if final:
            tail_ln = text_all[raw_line_pos:]
            raw_line_pos = len(text_all)
            cur_emitted_pts = 0
            pts = parse_stroke_complete(tail_ln)
            if pts is not None and stroke_idx < max_strokes:
                events.append({"kind": "done", "index": stroke_idx, "pts": pts, "closed": polyline_is_closed(pts),
                               "t_rel_ms": round((loop.time() - t0) * 1000.0, 1)})
                stroke_idx += 1
            return events

        # Partial tail -> progressive in-progress stroke updates
        tail = text_all[raw_line_pos:]
        ls = tail.lstrip()
        tail_body: str | None = None
        if ls.lower().startswith("stroke "):
            tail_body = ls[7:]
        elif ls.lower() == "stroke":
            tail_body = ""
        elif ls[:1].isdigit() or ls[:1] == "-" or ls[:1] == " ":
            tail_body = ls
        if tail_body is not None and stroke_idx < max_strokes:
            pairs = _parse_tokens_to_pairs(tail_body, drop_last_partial=True)
            if len(pairs) >= 2 and len(pairs) > cur_emitted_pts:
                if cur_emitted_pts == 0 or (len(pairs) - cur_emitted_pts) >= 2:
                    events.append({"kind": "progress", "index": stroke_idx, "pts": pairs, "closed": False,
                                   "t_rel_ms": round((loop.time() - t0) * 1000.0, 1)})
                    cur_emitted_pts = len(pairs)
        return events

    client = _get_client()
    async with asyncio.timeout(25.0):
        async with client.stream("POST", f"{base_url}/chat/completions", json=payload, headers=headers) as resp:
            if resp.status_code != 200:
                body = (await resp.aread())[:200]
                raise RuntimeError(f"sketch HTTP {resp.status_code}: {body!r}")
            async for sse_line in resp.aiter_lines():
                s = sse_line.strip()
                if not s.startswith("data:"):
                    continue
                ds = s[5:].strip()
                if ds == "[DONE]":
                    break
                try:
                    obj = json.loads(ds)
                except Exception:
                    continue
                ch = obj.get("choices") or []
                if not ch:
                    continue
                delta = (ch[0].get("delta") or {}).get("content") or ""
                if not delta:
                    continue
                text_all += delta
                for ev in drain(final=False):
                    yield ev
                if stroke_idx >= max_strokes:
                    break

    for ev in drain(final=True):
        yield ev
    yield {"kind": "raw_done", "raw": text_all}


async def warm_sketch_cache(cfg: FastLaneConfig, *, model: str | None = None, effort: str | None = None) -> float:
    """Pre-warm KV prefix cache for SKETCH_SYSTEM_PROMPT at service startup so first user sketch hits warm cache."""
    base_url = cfg.planner_base_url.rstrip("/")
    m = model or cfg.planner_model_primary
    eff = cfg.planner_effort_primary if effort is None else effort
    payload = {
        "model": m,
        "messages": [
            {"role": "system", "content": SKETCH_SYSTEM_PROMPT},
            {"role": "user", "content": "画：太阳"},
        ],
        "stream": False,
        "max_tokens": 16,
        "temperature": 0.2,
    }
    if eff:
        payload["reasoning_effort"] = eff
    headers = {"Authorization": f"Bearer {cfg.model_api_key()}", "Content-Type": "application/json"}
    t0 = asyncio.get_running_loop().time()
    try:
        client = _get_client()
        await client.post(f"{base_url}/chat/completions", json=payload, headers=headers)
    except Exception:
        pass
    return round((asyncio.get_running_loop().time() - t0) * 1000.0, 1)


def map_norm_stroke_to_box(pts: list[tuple[float, float]], box: tuple[float, float, float, float]) -> list[list[float]]:
    """Map normalized (0..1000) points into target rectangle (x0, y0, x1, y1) preserving aspect ratio 1:1."""
    x0, y0, x1, y1 = box
    side = min(x1 - x0, y1 - y0)
    ox = x0 + ((x1 - x0) - side) * 0.5
    oy = y0 + ((y1 - y0) - side) * 0.5
    return [[round(ox + (px / 1000.0) * side, 1), round(oy + (py / 1000.0) * side, 1)] for px, py in pts]
