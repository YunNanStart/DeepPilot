# -*- coding: utf-8 -*-
"""Shared annotation edit memory (`tag` -> latest sent ink.draw payload).

Fed from the single real `ink.draw` egress in `task_brain.FastWireSink._handle_local` AND local `ink_commands`
so L0 named annotations (`match_annotation`), model-planned draw lines (`box #N` / `circle` / `arrow` / `label`)
and local spoken marks all share ONE modification memory.

Preserves `track_table` / `track_n` on recorded payloads so re-sent edits keep following moving elements.
"""
from __future__ import annotations

import copy
from typing import Any

_EDITABLE_SHAPES = {"rect", "ellipse", "arrow", "poly", "text", "label"}
_SEQ = [0]
_ORDER: list[str] = []
_RECORDS: dict[str, dict[str, Any]] = {}


def prepare_outgoing(payload: dict[str, Any]) -> dict[str, Any]:
    """Record outgoing ink.draw payload into edit memory; auto-assign `tag` for editable shapes lacking one."""
    if not isinstance(payload, dict):
        return payload
    shape = str(payload.get("shape") or "").lower()
    params = payload.setdefault("params", {})
    if not isinstance(params, dict):
        params = {}
        payload["params"] = params

    if shape in ("clear",):
        _ORDER.clear()
        _RECORDS.clear()
        return payload
    if shape == "erase_tag":
        tg = str(params.get("tag") or "").strip()
        if tg and tg in _RECORDS:
            _RECORDS.pop(tg, None)
            if tg in _ORDER:
                _ORDER.remove(tg)
        return payload
    if shape == "erase_last":
        if _ORDER:
            tg = _ORDER.pop()
            _RECORDS.pop(tg, None)
        return payload

    if shape not in _EDITABLE_SHAPES:
        return payload

    tag = str(params.get("tag") or "").strip()
    if not tag:
        _SEQ[0] += 1
        tag = f"m_{_SEQ[0]}"
        params["tag"] = tag
    if tag in _ORDER:
        _ORDER.remove(tag)
    _ORDER.append(tag)
    # Deep-ish copy so later caller mutations don't corrupt recorded snapshot (track_table str / track_n int preserved)
    _RECORDS[tag] = copy.deepcopy(payload)
    # Bound memory size only (never touch on-screen annotations when trimming memory!)
    while len(_ORDER) > 48:
        old = _ORDER.pop(0)
        _RECORDS.pop(old, None)
    return payload


def last_record(*, shape: str | None = None, text_only: bool = False) -> tuple[str, dict[str, Any]] | None:
    """Most recently sent/updated record matching optional shape filter (or text_only)."""
    for tag in reversed(_ORDER):
        rec = _RECORDS.get(tag)
        if rec is None:
            continue
        r_shape = str(rec.get("shape") or "").lower()
        if text_only and r_shape not in ("text", "label"):
            continue
        if shape is not None and r_shape != shape:
            continue
        return tag, copy.deepcopy(rec)
    return None


def replace_record(tag: str, new_payload: dict[str, Any]) -> None:
    """Update edit memory after a modify command re-sends under the same tag (marks as most recent)."""
    if tag in _ORDER:
        _ORDER.remove(tag)
    _ORDER.append(tag)
    _RECORDS[tag] = copy.deepcopy(new_payload)


def clear_all() -> None:
    _ORDER.clear()
    _RECORDS.clear()
