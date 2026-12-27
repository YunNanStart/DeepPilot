"""FastLane wire constants, 21-byte binary header and canonical command hash."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import struct
import uuid
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

FASTLANE_PATH = "/fastlane/v1/session"
HEADER_FMT = ">BdIQ"
HEADER_SIZE = struct.calcsize(HEADER_FMT)  # 21
KIND_SCREEN = 1
KIND_AUDIO_IN = 2
KIND_VOICE_OUT = 3
MAX_BINARY_BYTES = 8 * 1024 * 1024
MAX_AUDIO_CHUNK_BYTES = 6400  # 200ms of 16kHz PCM16 mono

OWNER_APP_DOMAIN = "fastlane owner app\n"
OWNER_BRAIN_DOMAIN = "fastlane owner brain\n"

_SCHEMA_CACHE: dict[str, Any] = {}


def schema_path() -> Path:
    here = Path(__file__).resolve()
    # .../src/freefall/fastlane/protocol.py -> repo root is parents[3]
    cand = here.parents[3] / "protocol" / "fastlane-protocol.v1.json"
    if cand.exists():
        return cand
    return Path.cwd() / "protocol" / "fastlane-protocol.v1.json"


def load_schema() -> dict:
    if "doc" not in _SCHEMA_CACHE:
        p = schema_path()
        _SCHEMA_CACHE["doc"] = json.loads(p.read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(_SCHEMA_CACHE["doc"])
        # Pre-build per-type validators for fast dispatch
        by_type: dict[str, Draft202012Validator] = {}
        doc = _SCHEMA_CACHE["doc"]
        for key, sch in doc["$defs"].items():
            if key.endswith(("Command", "Result", "Decl", "Element")) or "properties" not in sch:
                continue
            props = sch.get("properties", {})
            tprop = props.get("type", {})
            tname = tprop.get("const")
            if isinstance(tname, str):
                by_type[tname] = Draft202012Validator(sch)
        _SCHEMA_CACHE["by_type"] = by_type
    return _SCHEMA_CACHE["doc"]


def validate_envelope(msg: Any) -> None:
    """Validate a full FastLane envelope strictly against its message-type schema."""
    if not isinstance(msg, dict):
        raise ValueError("envelope must be a JSON object")
    t = msg.get("type")
    load_schema()
    validator: Draft202012Validator | None = _SCHEMA_CACHE["by_type"].get(t)  # type: ignore[assignment]
    if validator is None:
        raise ValueError(f"unknown FastLane message type: {t!r}")
    errs = sorted(validator.iter_errors(msg), key=lambda e: list(e.path))
    if errs:
        first = errs[0]
        path = ".".join(str(p) for p in first.path) or "<root>"
        raise ValueError(f"schema violation at {path}: {first.message[:200]}")
    # Business cross-field rules beyond simple field types:
    data = msg["data"]
    if t == "computer.input.cancel" and data["cancel_scope"] == "task" and "task_id" not in data:
        raise ValueError("computer.input.cancel with cancel_scope='task' requires task_id")
    if t == "computer.command.results":
        for r in data["results"]:
            if not r["ok"] and not r.get("error"):
                raise ValueError("FastCommandResult with ok=False requires non-empty error")


def pack_media_header(kind: int, ts: float, seq: int, view_key: int) -> bytes:
    if not (0 < kind < 256):
        raise ValueError(f"invalid media kind {kind}")
    if not isinstance(ts, (int, float)) or not math.isfinite(ts) or ts < 0:
        raise ValueError("media ts must be finite >= 0")
    if not isinstance(seq, int) or not (1 <= seq < 2**32):
        raise ValueError("media seq must be uint32 >= 1")
    if not isinstance(view_key, int) or not (0 <= view_key < 2**64):
        raise ValueError("view_key out of uint64 range")
    return struct.pack(HEADER_FMT, kind, float(ts), seq, view_key)


def unpack_media_frame(data: bytes | bytearray) -> tuple[int, float, int, int, bytes]:
    if not isinstance(data, (bytes, bytearray)) or len(data) < HEADER_SIZE:
        raise ValueError(f"binary frame shorter than {HEADER_SIZE} bytes")
    kind, ts, seq, view_key = struct.unpack_from(HEADER_FMT, bytes(data[:HEADER_SIZE]))
    payload = bytes(data[HEADER_SIZE:])
    if not math.isfinite(ts) or ts < 0:
        raise ValueError("binary frame ts invalid")
    if seq < 1:
        raise ValueError("binary frame seq must be >= 1")
    if kind == KIND_AUDIO_IN and len(payload) > MAX_AUDIO_CHUNK_BYTES:
        raise ValueError("audio_in frame exceeds 200ms limit")
    if kind == KIND_SCREEN and len(payload) > MAX_BINARY_BYTES:
        raise ValueError("screen frame exceeds 8 MiB limit")
    return kind, ts, seq, view_key, payload


def sha256_hex_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def make_hash_fields(
    channel: str,
    line: str,
    task_id: int,
    epoch: int,
    revision: int,
    view_key: int,
    element_table: str = "",
    element_n: int = 0,
) -> dict[str, Any]:
    return {
        "channel": channel,
        "cmd_line_sha256": sha256_hex_text(line),
        "epoch": int(epoch),
        "n": int(element_n),
        "revision": int(revision),
        "table": element_table or "",
        "task_id": int(task_id),
        "view_key": int(view_key),
    }


def canonical_bytes(obj: dict[str, Any]) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def cmd_sha256(
    channel: str,
    line: str,
    task_id: int,
    epoch: int,
    revision: int,
    view_key: int,
    element_table: str = "",
    element_n: int = 0,
) -> str:
    fields = make_hash_fields(channel, line, task_id, epoch, revision, view_key, element_table, element_n)
    return hashlib.sha256(canonical_bytes(fields)).hexdigest()


def make_envelope(type_: str, data: dict[str, Any], session: str | None, env_id: str | None = None) -> dict[str, Any]:
    import time

    return {
        "v": 1,
        "type": type_,
        "id": env_id or f"e_{uuid.uuid4().hex}",
        "session": session,
        "ts": time.monotonic(),
        "data": data,
    }


def owner_hmac_hex(token: str, domain: str, nonce: str) -> str:
    return hmac.new(token.encode("utf-8"), (domain + nonce).encode("utf-8"), hashlib.sha256).hexdigest()
