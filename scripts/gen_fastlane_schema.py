# -*- coding: utf-8 -*-
"""Generate protocol/fastlane-protocol.v1.json and canonical hash golden vectors.

Single source of truth for FastLane v1 JSON Schemas + examples (draft 2020-12).
Every object sets additionalProperties: false (map types use additionalProperties: <schema>).
Run with repo venv: `.venv/Scripts/python.exe scripts/gen_fastlane_schema.py`
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from freefall.fastlane.protocol import cmd_sha256, make_hash_fields  # noqa: E402

OUT_DIR = ROOT / "protocol"
OUT_DIR.mkdir(parents=True, exist_ok=True)

UINT = {"type": "integer", "minimum": 0}


def s(max_len: int = 64, min_len: int = 0, pattern: str | None = None) -> dict:
    d: dict = {"type": "string", "maxLength": max_len}
    if min_len:
        d["minLength"] = min_len
    if pattern:
        d["pattern"] = pattern
    return d


def i(min_v: int = 0, max_v: int | None = None) -> dict:
    d: dict = {"type": "integer", "minimum": min_v}
    if max_v is not None:
        d["maximum"] = max_v
    return d


def num(min_v: float | None = None) -> dict:
    d: dict = {"type": "number"}
    if min_v is not None:
        d["minimum"] = min_v
    return d


def enum(*vals: str) -> dict:
    return {"type": "string", "enum": list(vals)}


def arr(item: dict, min_items: int | None = None, max_items: int | None = None) -> dict:
    d: dict = {"type": "array", "items": item}
    if min_items is not None:
        d["minItems"] = min_items
    if max_items is not None:
        d["maxItems"] = max_items
    return d


def obj(props: dict, required: list[str] | None = None) -> dict:
    d: dict = {
        "type": "object",
        "properties": props,
        "additionalProperties": False,
    }
    if required is None:
        required = list(props.keys())
    d["required"] = required
    return d


def tup(items: list[dict]) -> dict:
    return {"type": "array", "prefixItems": items, "items": False, "minItems": len(items), "maxItems": len(items)}


HASH64 = s(64, 64, r"^[0-9a-f]{64}$")
HASH64_EMPTY = {"type": "string", "pattern": r"^([0-9a-f]{64})?$", "maxLength": 64}

VIEW_DECL = obj(
    {
        "view_key": i(0),
        "kind": enum("screen", "window"),
        "pid": i(1),
        "pid_start": i(0),
        "hwnd": i(0),
        "display_id": i(1),
        "label": s(120),
    },
    ["view_key", "kind"],
)

AX_ELEMENT = obj(
    {
        "n": i(1),
        "role": s(64, 1),
        "title": s(200),
        "label": s(200),
        "placeholder": s(200),
        "id": s(200),
        "value": s(200),
        "enabled": {"type": "boolean"},
        "dialog": s(512),
        "x": i(-100000, 100000),
        "y": i(-100000, 100000),
        "w": i(0, 100000),
        "h": i(0, 100000),
    },
    ["role", "x", "y", "w", "h"],
)

FL_META = obj(
    {
        "topology_rev": i(0),
        "procs": {"type": "object", "additionalProperties": i(0)},
        "el_proc": {"type": "object", "additionalProperties": i(1)},
        "el_act": {
            "type": "object",
            "additionalProperties": arr(
                enum("invoke", "toggle", "select", "expand", "default_action", "set_value", "focus")
            ),
        },
    },
    ["topology_rev", "procs", "el_proc", "el_act"],
)

WIRE_COMMAND = obj(
    {
        "cmd_id": s(24, 1),
        "op_id": s(64, 1),
        "task_id": i(1),
        "epoch": i(1),
        "revision": i(1),
        "lease_id": s(64),
        "confirm_id": s(64),
        "channel": enum("foreground", "uia", "window_msg"),
        "line": s(512, 1),
        "mode": enum("dry-run", "background", "drive"),
        "view_key": i(0),
        "frame_seq": i(0),
        "captured_after_t": num(0),
        "target": obj({"x": num(), "y": num(), "display": i(1)}, ["x", "y", "display"]),
        "element": obj({"table": s(64, 1), "n": i(1)}, ["table", "n"]),
        "pid": {"type": ["integer", "null"], "minimum": 1},
        "pid_start": {"type": ["integer", "null"], "minimum": 0},
        "ax_only": {"type": "boolean"},
        "overwrite": {"type": "boolean"},
        "confirmed": {"type": "boolean"},
        "payload_sha256": HASH64_EMPTY,
        "timeout_ms": i(100, 1800),
        "settle_hint": enum("none", "fast", "normal", "patient"),
    },
    [
        "cmd_id",
        "op_id",
        "task_id",
        "epoch",
        "revision",
        "lease_id",
        "confirm_id",
        "channel",
        "line",
        "mode",
        "view_key",
        "frame_seq",
        "captured_after_t",
        "pid",
        "pid_start",
        "ax_only",
        "confirmed",
        "payload_sha256",
        "timeout_ms",
        "settle_hint",
    ],
)

FAST_RESULT = obj(
    {
        "cmd_id": s(24, 1),
        "op_id": s(64, 1),
        "task_id": i(1),
        "ok": {"type": "boolean"},
        "at": num(0),
        "outcome": enum("executed", "already_satisfied", "not_dispatched", "partial", "uncertain"),
        "typed_chars": i(0),
        "release_confirmed": {"type": "boolean"},
        "verified": enum("yes", "no", "unknown"),
        "error": s(512),
        "observed": obj(
            {
                "via": s(64),
                "button_may_be_down": {"type": "boolean"},
                "typed_text_len": i(0),
                "reason": s(200),
            },
            [],
        ),
    },
    ["cmd_id", "op_id", "task_id", "ok", "at", "outcome", "typed_chars", "release_confirmed", "verified"],
)

# Map message type -> (direction, data object schema)
SPECS: dict[str, tuple[str, dict]] = {}


def add(type_: str, direction: str, props: dict, required: list[str] | None = None):
    SPECS[type_] = (direction, obj(props, required))


add(
    "session.create",
    "C->B",
    {
        "v_proto": {"const": 1},
        "client_kind": {"const": "winlive"},
        "role": enum("app", "local-client", "worker"),
        "modes": arr(enum("dry-run", "background", "drive", "guide"), 1, 4),
        "mode": enum("dry-run", "background", "drive", "guide"),
        "drive_consent": {"type": "boolean"},
        "capabilities": arr(s(64, 1)),
        "views": arr(VIEW_DECL, 1, 32),
        "consent": obj(
            {
                "accepted": {"type": "boolean"},
                "screen_to": arr(s(120), 0, 16),
                "audio_to": arr(s(120), 0, 16),
                "text_to": arr(s(120), 0, 16),
            },
            ["accepted", "screen_to", "audio_to", "text_to"],
        ),
        "worker_name": s(64),
        "sim_target_id": s(64),
        "owner_nonce": s(64),
        "owner_proof": s(128),
    },
    [
        "v_proto",
        "client_kind",
        "role",
        "modes",
        "mode",
        "drive_consent",
        "capabilities",
        "views",
        "consent",
    ],
)
add(
    "session.created",
    "B->C",
    {
        "session_id": s(64, 1),
        "target_id": s(80, 1),
        "role": s(32, 1),
        "owner": {"type": "boolean"},
        "accepted_views": arr(i(0)),
        "rejected_views": arr(obj({"view_key": i(0), "error": s(256)}, ["view_key", "error"])),
        "features": obj(
            {
                "local_asr": {"type": "boolean"},
                "trusted_confirm": {"type": "boolean"},
                "concurrent_tasks": {"type": "boolean"},
                "ptt": {"type": "boolean"},
                "race": {"type": "boolean"},
            },
            ["local_asr", "trusted_confirm", "concurrent_tasks", "ptt", "race"],
        ),
        "limits": obj(
            {
                "max_concurrent_vlm": i(1, 32),
                "max_batch_steps": i(1, 16),
                "max_type_chunk": i(1, 100),
                "max_active_tasks": i(1, 64),
            },
            ["max_concurrent_vlm", "max_batch_steps", "max_type_chunk", "max_active_tasks"],
        ),
        "owner_proof": s(128),
    },
    [
        "session_id",
        "target_id",
        "role",
        "owner",
        "accepted_views",
        "rejected_views",
        "features",
        "limits",
    ],
)
add("fl.ping", "B<->C", {"nonce": s(64, 1), "sent_t": num(0)})
add("fl.pong", "B<->C", {"nonce": s(64, 1), "sent_t": num(0)})
add("fl.error", "B<->C", {"code": s(64, 1), "message": s(512, 1), "fatal": {"type": "boolean"}}, ["code", "message"])
add("fl.view.define", "C->B", {"view": VIEW_DECL})
add("fl.view.remove", "C->B", {"view_key": i(1)})
add("fl.view.ack", "B->C", {"view_key": i(0), "accepted": {"type": "boolean"}, "error": s(256)}, ["view_key", "accepted"])
add(
    "media.frame.meta",
    "C->B",
    {
        "view_key": i(0),
        "seq": i(1),
        "ts": num(0.000001),
        "frame": tup([i(1), i(1)]),
        "origin": tup([num(), num()]),
        "scale": tup([num(), num()]),
        "display_id": i(1),
        "topology_rev": i(0),
        "hold_generation": i(0),
        "masked_rects": arr(tup([i(), i(), i(), i()]), 0, 64),
    },
    [
        "view_key",
        "seq",
        "ts",
        "frame",
        "origin",
        "scale",
        "display_id",
        "topology_rev",
        "hold_generation",
    ],
)
add(
    "ax.query",
    "B->C",
    {
        "query_id": s(64, 1),
        "view_key": i(0),
        "budget_ms": i(100, 1500),
        "purpose": enum("table", "element_lookup"),
        "n": i(1),
        "windows_only": {"type": "boolean"},
    },
    ["query_id", "view_key", "budget_ms", "purpose"],
)
add(
    "ax.elements",
    "C->B",
    {
        "view_key": i(0),
        "query_id": s(64),
        "table": s(64, 1),
        "frame_seq": i(0),
        "frame": tup([i(1), i(1)]),
        "elements": arr(AX_ELEMENT, 0, 300),
        "offscreen": arr(AX_ELEMENT, 0, 300),
        "truncated": {"type": "boolean"},
        "unchanged": {"type": "boolean"},
        "ok": {"type": "boolean"},
        "error": s(512),
        "fl_meta": FL_META,
    },
    ["view_key", "table", "frame_seq", "frame", "elements"],
)
add(
    "client.state",
    "C->B",
    {
        "held": arr(s(32), 0, 64),
        "held_unknown": {"type": "boolean"},
        "user_held": arr(s(32), 0, 64),
        "agent_held": arr(s(32), 0, 64),
        "cursor": obj({"x": num(), "y": num()}, ["x", "y"]),
        "ax_focus": {
            "anyOf": [
                {"type": "null"},
                obj(
                    {"role": s(64), "title": s(200), "context": s(200), "after_cmd": s(24)},
                    ["role", "title"],
                ),
            ]
        },
        "user_input_seq": i(0),
        "last_user_input_t": num(0),
        "foreground": {
            "anyOf": [
                {"type": "null"},
                obj(
                    {"hwnd": i(0), "pid": i(1), "pid_start": i(0), "exe": s(120)},
                    ["hwnd", "pid", "pid_start"],
                ),
            ]
        },
        "window_title": s(200),
        "frames_held": s(200),
        "hold_generation": i(0),
        "il_blocked": {"type": "boolean"},
    },
    ["held", "user_input_seq", "last_user_input_t", "hold_generation"],
)
add(
    "fl.task.submit",
    "C->B",
    {
        "request_id": s(64, 1),
        "text": s(20000, 1),
        "mode": enum("dry-run", "background", "drive", "guide"),
        "view_key": i(0),
        "lock_view": {"type": "boolean"},
    },
    ["request_id", "text"],
)
add(
    "fl.task.accepted",
    "B->C",
    {
        "request_id": s(64, 1),
        "task_ids": arr(i(1), 1, 20),
        "merged_into_existing": {"type": "boolean"},
    },
)
add(
    "fl.task.control",
    "C->B",
    {
        "task_id": i(0),
        "scope": enum("task", "foreground", "all"),
        "op": enum("pause", "resume", "cancel"),
        "reason": s(256),
    },
    ["task_id", "scope", "op"],
)
add(
    "task.updated",
    "B->C",
    {
        "task_id": i(1),
        "target_id": s(80, 1),
        "title": s(120, 1),
        "state": enum("queued", "planning", "executing", "waiting_screen", "waiting_user", "paused", "done", "cancelled", "failed"),
        "pause_kind": enum("user_takeover", "pause", "escape", "confirm_unavailable"),
        "progress_text": s(160),
        "counts": obj({"done": i(0), "skipped": i(0), "failed": i(0)}, ["done", "skipped", "failed"]),
        "resource_label": s(80),
    },
    ["task_id", "target_id", "title", "state", "progress_text", "counts", "resource_label"],
)
add(
    "fl.lease.request",
    "B->C",
    {
        "req_id": s(64, 1),
        "view_key": i(0),
        "timeout_ms": i(100, 1800),
        "task_id": i(1),
        "epoch": i(1),
        "revision": i(1),
    },
)
add(
    "fl.lease.reply",
    "C->B",
    {
        "req_id": s(64, 1),
        "granted": {"type": "boolean"},
        "lease_id": s(64),
        "hard_deadline_t": num(0),
        "reason": s(200),
    },
)
add("fl.lease.close", "B->C", {"lease_id": s(64, 1), "reason": s(200)})
add("fl.lease.closed", "C->B", {"lease_id": s(64, 1), "reason": s(200)})
add(
    "fl.confirm.begin",
    "B->C",
    {
        "confirm_id": s(64, 1),
        "task_id": i(1),
        "epoch": i(1),
        "revision": i(1),
        "cmd_sha256": HASH64,
        "timeout_s": i(5, 120),
    },
)
add(
    "fl.confirm.ready",
    "C->B",
    {"confirm_id": s(64, 1), "registered": {"type": "boolean"}, "reason": s(200)},
)
add(
    "confirm.request",
    "B->C",
    {
        "confirm_id": s(64, 1),
        "cmd_id": s(24, 1),
        "task_id": i(1),
        "epoch": i(1),
        "revision": i(1),
        "view_key": i(0),
        "channel": enum("foreground", "uia", "window_msg"),
        "element_table": s(64),
        "element_n": i(0),
        "cmd_line": s(512, 1),
        "target_label": s(120, 1),
        "summary": s(600, 1),
        "payload_sha256": HASH64,
        "risk_reason": s(300),
        "countdown_s": i(5, 60),
        "context_jpeg_b64": s(2_000_000),
    },
    [
        "confirm_id",
        "cmd_id",
        "task_id",
        "epoch",
        "revision",
        "view_key",
        "channel",
        "element_table",
        "element_n",
        "cmd_line",
        "target_label",
        "summary",
        "payload_sha256",
        "risk_reason",
        "countdown_s",
    ],
)
add("confirm.reply", "C->B", {"confirm_id": s(64, 1), "approved": {"type": "boolean"}})
add("confirm.withdraw", "B->C", {"confirm_id": s(64, 1), "reason": s(200)})
add(
    "computer.safety.started",
    "B->C",
    {
        "cmd_id": s(24, 1),
        "task_id": i(1),
        "view_key": i(0),
        "target": obj({"x": num(), "y": num(), "display": i(1)}, ["x", "y", "display"]),
        "frame_seq": i(0),
    },
    ["cmd_id", "task_id", "view_key", "frame_seq"],
)
add(
    "computer.safety.finished",
    "B->C",
    {
        "cmd_id": s(24, 1),
        "task_id": i(1),
        "view_key": i(0),
        "outcome": enum("allow", "confirm", "block"),
        "risk": {"type": ["number", "null"]},
        "reason": {"type": ["string", "null"], "maxLength": 512},
        "withdrawn": {"type": "boolean"},
    },
    ["cmd_id"],
)
add("computer.commands", "B->C", {"cmds": arr(WIRE_COMMAND, 1, 1)})
add(
    "computer.input.cancel",
    "B->C",
    {
        "cancel_scope": enum("task", "cmd"),
        "task_id": i(0),
        "cmd_ids": arr(s(24, 1), 0, 256),
        "min_valid_epoch": i(0),
        "min_valid_revision": i(0),
        "confirm_ids": arr(s(64, 1), 0, 64),
    },
    ["cancel_scope", "min_valid_epoch"],
)
add("computer.command.results", "C->B", {"results": arr(FAST_RESULT, 1, 16)})
add(
    "computer.input.nack",
    "C->B",
    {
        "scope": enum("user-input", "escape", "permission"),
        "cmd_ids": arr(s(24, 1), 0, 256),
        "released": arr(s(32), 0, 64),
        "namespace": enum("foreground", "uia", "all"),
        "user_input_seq": i(0),
    },
    ["scope", "cmd_ids", "released", "user_input_seq"],
)
add("say", "B->C", {"text": s(600, 1), "task_id": i(1), "withdrawn": {"type": "boolean"}}, ["text"])
add("say.partial", "B->C", {"text": s(600), "task_id": i(1), "withdrawn": {"type": "boolean"}}, ["text"])
add("fl.mic.level", "B->C", {"level": i(0, 100)}, ["level"])
add(
    "ink.draw",
    "B->C",
    {
        "shape": s(32, 1),
        "params": obj(
            {
                "x": num(),
                "y": num(),
                "w": num(),
                "h": num(),
                "x2": num(),
                "y2": num(),
                "text": s(200),
                "pts": arr(arr(num(), 2, 2), 2, 64),
                "width": num(0.5),
                "scene_id": s(64),
                "anchor": s(16),
                "tag": s(48),
                "track_table": s(64, 1),
                "track_n": i(1),
                "enabled": {"type": "boolean"},
                "ops": {"type": "array", "maxItems": 80, "items": {"type": "object"}},
            },
            [],
        ),
        "color": s(32),
        "ttl_ms": i(50, 10000),
        "task_id": i(1),
        "view_key": i(0),
    },
    ["shape", "params"],
)
add("draw.event", "C->B", {"kind": s(64, 1), "task_id": i(1)}, ["kind"])
add(
    "clock.report",
    "C->B",
    {
        "cmd_id": s(24, 1),
        "obs": num(),
        "disp": num(),
        "app": num(),
    },
    ["cmd_id"],
)
add("fl.ptt.start", "C->B", {"utterance_id": s(64, 1)})
add("fl.ptt.end", "C->B", {"utterance_id": s(64, 1)})


def envelope_schema(type_: str, data_schema: dict) -> dict:
    session_spec = {} if type_ == "session.create" else None
    sess = {"type": ["string", "null"], "maxLength": 64}
    return obj(
        {
            "v": {"const": 1},
            "type": {"const": type_},
            "id": s(64, 1),
            "session": sess,
            "ts": num(),
            "data": data_schema,
        },
        ["v", "type", "id", "session", "ts", "data"],
    )


def sample_for_schema(sch: dict, overrides: dict | None = None) -> dict:
    if "const" in sch:
        return sch["const"]
    if "enum" in sch:
        return sch["enum"][0]
    if "anyOf" in sch:
        non_null = [x for x in sch["anyOf"] if x.get("type") != "null"]
        return sample_for_schema(non_null[0] if non_null else sch["anyOf"][0], overrides)
    t = sch.get("type")
    if isinstance(t, list):
        non_null = [x for x in t if x != "null"]
        t = non_null[0]
    if t == "string":
        if sch.get("pattern") == r"^[0-9a-f]{64}$":
            return "a" * 64
        return "ok" if sch.get("minLength", 0) <= 2 else "sample"
    if t == "integer":
        return max(1, int(sch.get("minimum", 1))) if sch.get("minimum", 0) > 0 else 0
    if t == "number":
        return max(0.5, float(sch.get("minimum", 0.5))) if sch.get("minimum", 0) > 0 else 0.5
    if t == "boolean":
        return True
    if t == "array":
        n = sch.get("minItems", 0)
        if "prefixItems" in sch:
            return [sample_for_schema(x) for x in sch["prefixItems"]]
        if n > 0:
            return [sample_for_schema(sch["items"]) for _ in range(n)]
        return []
    if t == "object":
        out = {}
        for k in sch.get("required", []):
            out[k] = sample_for_schema(sch["properties"][k])
        return out
    return {}


EXAMPLE_DATA_OVERRIDES: dict[str, dict] = {
    "session.create": {
        "v_proto": 1,
        "client_kind": "winlive",
        "role": "local-client",
        "modes": ["dry-run", "drive", "background"],
        "mode": "dry-run",
        "drive_consent": False,
        "capabilities": ["fastlane.v1", "ax.query", "trusted_confirm"],
        "views": [{"view_key": 0, "kind": "screen", "display_id": 1, "label": "主屏幕"}],
        "consent": {"accepted": True, "screen_to": ["local-relay"], "audio_to": ["local-brain"], "text_to": ["local-relay"]},
    },
    "session.created": {
        "session_id": "s_example1",
        "target_id": "local",
        "role": "local-client",
        "owner": False,
        "accepted_views": [0],
        "rejected_views": [],
        "features": {"local_asr": True, "trusted_confirm": True, "concurrent_tasks": True, "ptt": True, "race": True},
        "limits": {"max_concurrent_vlm": 6, "max_batch_steps": 8, "max_type_chunk": 100, "max_active_tasks": 8},
    },
    "media.frame.meta": {
        "view_key": 0,
        "seq": 42,
        "ts": 123.456,
        "frame": [1280, 720],
        "origin": [0, 0],
        "scale": [1.5, 1.5],
        "display_id": 1,
        "topology_rev": 1,
        "hold_generation": 0,
    },
    "ax.elements": {
        "view_key": 0,
        "table": "t_42",
        "frame_seq": 42,
        "frame": [1280, 720],
        "elements": [{"n": 1, "role": "button", "title": "确定", "x": 100, "y": 200, "w": 80, "h": 30}],
        "offscreen": [],
        "fl_meta": {
            "topology_rev": 1,
            "procs": {"1234": 132000000000000000},
            "el_proc": {"1": 1234},
            "el_act": {"1": ["invoke"]},
        },
    },
    "computer.input.cancel": {
        "cancel_scope": "task",
        "task_id": 12,
        "cmd_ids": [],
        "min_valid_epoch": 3,
        "min_valid_revision": 2,
        "confirm_ids": [],
    },
    "client.state": {
        "held": [],
        "user_held": [],
        "agent_held": [],
        "cursor": {"x": 100, "y": 200},
        "ax_focus": None,
        "user_input_seq": 5,
        "last_user_input_t": 120.0,
        "foreground": {"hwnd": 12345, "pid": 1234, "pid_start": 132000000000000000, "exe": "notepad.exe"},
        "hold_generation": 0,
    },
}


def main() -> None:
    defs = {}
    examples = []
    for idx, (type_, (_direction, data_schema)) in enumerate(SPECS.items(), start=1):
        key = type_.replace(".", "_")
        defs[key] = envelope_schema(type_, data_schema)
        data = EXAMPLE_DATA_OVERRIDES.get(type_) or sample_for_schema(data_schema)
        sess = None if type_ == "session.create" else "s_example1"
        examples.append(
            {
                "v": 1,
                "type": type_,
                "id": f"e_{idx:032x}",
                "session": sess,
                "ts": 100.0 + idx,
                "data": data,
            }
        )

    # Also provide a non-empty confirm.request example and a real confirmed WireFastCommand example
    cmd_line = 'type #3 "你好"'
    c_hash = cmd_sha256("foreground", cmd_line, 12, 2, 3, 0, "t_42", 3)
    for ex in examples:
        if ex["type"] == "confirm.request":
            ex["data"] = {
                "confirm_id": "f" * 32,
                "cmd_id": "c_000000000012",
                "task_id": 12,
                "epoch": 2,
                "revision": 3,
                "view_key": 0,
                "channel": "foreground",
                "element_table": "t_42",
                "element_n": 3,
                "cmd_line": cmd_line,
                "target_label": "本机",
                "summary": "输入文本到字段 #3",
                "payload_sha256": c_hash,
                "risk_reason": "always asks",
                "countdown_s": 30,
            }
        if ex["type"] == "computer.commands":
            ex["data"] = {
                "cmds": [
                    {
                        "cmd_id": "c_000000000012",
                        "op_id": "op_" + "b" * 24,
                        "task_id": 12,
                        "epoch": 2,
                        "revision": 3,
                        "lease_id": "L_1",
                        "confirm_id": "f" * 32,
                        "channel": "foreground",
                        "line": cmd_line,
                        "mode": "drive",
                        "view_key": 0,
                        "frame_seq": 42,
                        "captured_after_t": 123.4,
                        "element": {"table": "t_42", "n": 3},
                        "pid": 1234,
                        "pid_start": 132000000000000000,
                        "ax_only": False,
                        "confirmed": True,
                        "payload_sha256": c_hash,
                        "timeout_ms": 1000,
                        "settle_hint": "fast",
                    }
                ]
            }

    schema_doc = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://fastlane.local/protocol/fastlane-protocol.v1.json",
        "title": "FastLane Protocol v1",
        "oneOf": [{"$ref": f"#/$defs/{k}"} for k in defs],
        "$defs": {
            **defs,
            "WireFastCommand": WIRE_COMMAND,
            "FastCommandResult": FAST_RESULT,
            "ViewDecl": VIEW_DECL,
            "AxElement": AX_ELEMENT,
        },
        "examples": examples,
    }
    schema_path = OUT_DIR / "fastlane-protocol.v1.json"
    schema_path.write_text(json.dumps(schema_doc, ensure_ascii=False, indent=2), encoding="utf-8")

    # Generate >=40 canonical hash golden vectors covering unicode/control/emoji/edge strings
    lines_sample = [
        "",
        "a",
        "click 640 360",
        'type "你好，世界"',
        'type #3 "引号\\"测试\\\\反斜杠"',
        'type "行一\\n行二\\t制表\\r回车"',
        'type "退格\\b换页\\f"',
        'type "控制\\x00\\x01\\x1f字符"',
        'type "emoji 😀🚀 与组合 é é"',
        'type "U+2028 分隔\\u2028和 U+2029\\u2029"',
        'press ctrl+s',
        "press Return",
        'open "https://example.com/path?a=1&b=2"',
        'type "' + ("长" * 90) + '"',
    ]
    channels = ["foreground", "uia", "window_msg"]
    vectors = []
    vi = 0
    for li, line in enumerate(lines_sample):
        for ci in range(3):
            channel = channels[(li + ci) % 3]
            task_id = 10 + li
            epoch = 1 + (li % 3)
            revision = 1 + (ci % 3)
            view_key = (li * 3 + ci) % 4
            el_table = f"t_{li}" if (li + ci) % 2 == 0 else ""
            el_n = (li + 1) if el_table else 0
            h = cmd_sha256(channel, line, task_id, epoch, revision, view_key, el_table, el_n)
            vectors.append(
                {
                    "fields": make_hash_fields(channel, line, task_id, epoch, revision, view_key, el_table, el_n),
                    "input": {
                        "channel": channel,
                        "line": line,
                        "task_id": task_id,
                        "epoch": epoch,
                        "revision": revision,
                        "view_key": view_key,
                        "element_table": el_table,
                        "element_n": el_n,
                    },
                    "cmd_sha256": h,
                    "index": vi,
                }
            )
            vi += 1
    (OUT_DIR / "fastlane-hash-vectors.json").write_text(
        json.dumps(vectors, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"Wrote {schema_path} ({len(SPECS)} message types, {len(examples)} examples) and {len(vectors)} hash vectors.")


if __name__ == "__main__":
    main()
