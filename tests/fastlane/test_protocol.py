# -*- coding: utf-8 -*-
"""Protocol schema validity, examples round-trip, binary header and canonical hash tests."""
import json
import struct
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from freefall.fastlane.protocol import (
    HEADER_SIZE,
    KIND_AUDIO_IN,
    KIND_SCREEN,
    canonical_bytes,
    cmd_sha256,
    make_hash_fields,
    pack_media_header,
    schema_path,
    unpack_media_frame,
    validate_envelope,
)


def _load_json(name: str):
    return json.loads((Path(schema_path()).parent / name).read_text(encoding="utf-8"))


def test_schema_is_valid_draft2020_12():
    doc = _load_json("fastlane-protocol.v1.json")
    Draft202012Validator.check_schema(doc)
    assert doc["$schema"] == "https://json-schema.org/draft/2020-12/schema"


def test_all_examples_validate_and_roundtrip():
    doc = _load_json("fastlane-protocol.v1.json")
    validator = Draft202012Validator(doc)
    examples = doc["examples"]
    assert len(examples) >= 30
    seen_types = {ex["type"] for ex in examples}
    # Every $defs message envelope key must have a corresponding example type
    expected_types = set()
    for k in doc["$defs"]:
        s = doc["$defs"][k]
        if s.get("type") == "object" and s.get("properties", {}).get("type", {}).get("const"):
            expected_types.add(s["properties"]["type"]["const"])
    assert expected_types == seen_types
    required_types = {
        "session.create", "session.created", "fl.ping", "fl.pong", "fl.error",
        "fl.view.define", "fl.view.remove", "fl.view.ack", "media.frame.meta",
        "ax.query", "ax.elements", "client.state",
        "fl.task.submit", "fl.task.accepted", "fl.task.control", "task.updated",
        "fl.lease.request", "fl.lease.reply", "fl.lease.close", "fl.lease.closed",
        "fl.confirm.begin", "fl.confirm.ready", "confirm.request", "confirm.reply", "confirm.withdraw",
        "computer.safety.started", "computer.safety.finished", "computer.commands",
        "computer.input.cancel", "computer.command.results", "computer.input.nack",
        "say", "say.partial", "ink.draw", "draw.event", "clock.report", "fl.ptt.start", "fl.ptt.end", "fl.mic.level",
    }
    assert seen_types == required_types, f"message type set mismatch: missing={required_types - seen_types}, extra={seen_types - required_types}"
    for ex in examples:
        validator.validate(ex)
        validate_envelope(ex)
        raw = json.dumps(ex, ensure_ascii=False)
        back = json.loads(raw)
        assert back == ex
        # additionalProperties: false -> adding an unknown top-level field fails
        bad = dict(ex)
        bad["unexpected_field"] = 1
        with pytest.raises(Exception):
            validator.validate(bad)


def test_envelope_strict_validation_rejects_bad_payloads():
    ex = next(e for e in _load_json("fastlane-protocol.v1.json")["examples"] if e["type"] == "computer.commands")
    validate_envelope(ex)
    # Mutating line beyond maxLength fails
    bad = json.loads(json.dumps(ex))
    bad["data"]["cmds"][0]["line"] = "x" * 513
    with pytest.raises(ValueError):
        validate_envelope(bad)
    # Unknown cmd field rejected
    bad2 = json.loads(json.dumps(ex))
    bad2["data"]["cmds"][0]["extra"] = True
    with pytest.raises(ValueError):
        validate_envelope(bad2)
    # cmd scope task missing task_id rejected
    bad3 = {
        "v": 1,
        "type": "computer.input.cancel",
        "id": "e_1",
        "session": "s1",
        "ts": 1.0,
        "data": {"cancel_scope": "task", "min_valid_epoch": 2},
    }
    with pytest.raises(ValueError):
        validate_envelope(bad3)


def test_binary_header_roundtrip_and_errors():
    for kind in (KIND_SCREEN, KIND_AUDIO_IN):
        ts = 123.456789
        seq = 42
        vk = 7
        hdr = pack_media_header(kind, ts, seq, vk)
        assert len(hdr) == HEADER_SIZE == 21
        payload = b"\x00\x01\x02" * 10
        k, t, s, v, p = unpack_media_frame(hdr + payload)
        assert (k, round(t, 6), s, v, p) == (kind, ts, seq, vk, payload)
    with pytest.raises(ValueError):
        unpack_media_frame(b"short")
    with pytest.raises(ValueError):
        pack_media_header(1, -1.0, 1, 0)
    with pytest.raises(ValueError):
        pack_media_header(1, float("nan"), 1, 0)
    with pytest.raises(ValueError):
        pack_media_header(1, 1.0, 0, 0)
    # audio chunk > 200ms refused
    hdr = pack_media_header(KIND_AUDIO_IN, 1.0, 1, 0)
    with pytest.raises(ValueError):
        unpack_media_frame(hdr + b"x" * 6401)


def test_canonical_hash_matches_all_golden_vectors():
    vectors = _load_json("fastlane-hash-vectors.json")
    assert len(vectors) >= 40
    for v in vectors:
        inp = v["input"]
        assert make_hash_fields(**inp) == v["fields"]
        got = cmd_sha256(**inp)
        assert got == v["cmd_sha256"], f"vector {v['index']} mismatch"
        # Hash is sensitive to line change and epoch change
        inp2 = dict(inp)
        inp2["epoch"] = inp["epoch"] + 1
        assert cmd_sha256(**inp2) != got
        inp3 = dict(inp)
        inp3["line"] = inp["line"] + " "
        assert cmd_sha256(**inp3) != got


def test_canonical_serialization_details():
    fields = {
        "channel": "foreground",
        "cmd_line_sha256": "0" * 64,
        "epoch": 1,
        "n": 0,
        "revision": 1,
        "table": "",
        "task_id": 1,
        "view_key": 0,
    }
    b = canonical_bytes(fields)
    # Keys sorted ASCII, no spaces, non-ascii unescaped
    s = b.decode("utf-8")
    assert ": " not in s and ", " not in s
    keys = [k for k in fields]
    positions = [s.index(f'"{k}":') for k in keys]
    assert positions == sorted(positions)
    assert struct.calcsize(">BdIQ") == 21


def test_ax_elements_unchanged_payload_schema_valid():
    from freefall.fastlane.protocol import make_envelope, validate_envelope

    env = make_envelope(
        "ax.elements",
        {
            "view_key": 0,
            "table": "t_1_5",
            "frame_seq": 42,
            "frame": [1920, 1280],
            "elements": [],
            "unchanged": True,
            "ok": True,
        },
        "s_test",
    )
    validate_envelope(env)
    # Missing elements must be rejected even for unchanged=true (Rust regression guard)
    bad = json.loads(json.dumps(env))
    del bad["data"]["elements"]
    try:
        validate_envelope(bad)
        raise AssertionError("missing required elements must fail schema validation")
    except ValueError:
        pass
