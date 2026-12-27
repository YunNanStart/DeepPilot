"""FastLane WebSocket sessions, view caches and FastLaneHub (path-isolated from legacy Session)."""
from __future__ import annotations

import asyncio
import hmac
import itertools
import json
import logging
import os
import re
import secrets
import time
import uuid
from collections import OrderedDict
from typing import Any, Callable

from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.config import Config
from freefall.elements import ElementStore
from freefall.types import Frame

from .config import FastLaneConfig
from .protocol import (
    FASTLANE_PATH,
    KIND_AUDIO_IN,
    KIND_SCREEN,
    OWNER_APP_DOMAIN,
    OWNER_BRAIN_DOMAIN,
    make_envelope,
    owner_hmac_hex,
    pack_media_header,
    unpack_media_frame,
    validate_envelope,
)
from .confirm_broker import ConfirmBroker

logger = logging.getLogger("freefall.fastlane.session")

_NONCE_RE = re.compile(r"^[0-9a-f]{32}$")
_MODE_RANK = {"guide": 0, "dry-run": 1, "background": 2, "drive": 3}
_RANK_MODE = {v: k for k, v in _MODE_RANK.items()}


def _min_mode(a: str, b: str) -> str:
    return _RANK_MODE[min(_MODE_RANK.get(a, 1), _MODE_RANK.get(b, 1))]


class ViewState:
    def __init__(self, view_key: int, decl: dict[str, Any]) -> None:
        self.view_key = view_key
        self.decl = dict(decl)
        self.ring = FrameRing(size=64)
        self.element_store = ElementStore()
        self.table_meta: dict[str, dict[str, Any]] = {}  # ordered by insertion
        self.frame_geoms: OrderedDict[int, dict[str, Any]] = OrderedDict()
        self.hold_generation: int = 0
        self.last_meta_seq: int = 0

    @property
    def default_pid(self) -> int | None:
        pid = self.decl.get("pid")
        return int(pid) if isinstance(pid, int) else None

    @property
    def default_pid_start(self) -> int | None:
        ps = self.decl.get("pid_start")
        return int(ps) if isinstance(ps, int) else None

    def record_table_meta(self, table_id: str, fl_meta: dict[str, Any]) -> None:
        if table_id in self.table_meta:
            del self.table_meta[table_id]
        self.table_meta[table_id] = fl_meta
        while len(self.table_meta) > 64:
            oldest = next(iter(self.table_meta))
            del self.table_meta[oldest]


class FastSession:
    """One `/fastlane/v1/session` WebSocket connection = one DesktopTarget namespace."""

    def __init__(
        self,
        hub: "FastLaneHub",
        ws: Any,
        session_id: str,
        role: str,
        target_id: str,
        owner: bool,
        mode_ceiling: str,
        tls: bool = False,
    ) -> None:
        self.hub = hub
        self.cfg: Config = hub.server_config  # server Config (risk_* fields for WireGate)
        self.ws = ws
        self.session_id = session_id
        self.role = role
        self.target_id = target_id
        self.owner = owner
        self.mode_ceiling = mode_ceiling
        self.drive_consent = False
        self.tls = tls
        self.clock = SessionClock()
        self.capabilities: set[str] = set()
        self.send_lock = asyncio.Lock()
        self.pending: dict[str, asyncio.Future] = {}
        self.views: dict[int, ViewState] = {}
        self.state: dict[str, Any] = {"held": [], "held_unknown": False}
        self.state_t: float = 0.0
        self.user_input_seq: int = 0
        self.last_user_input_t: float = 0.0
        self.foreground: dict | None = None
        self.frames_held: tuple[str, float] | None = None
        self.hold_generation: int = 0

        self.serial: int = 0
        self.cmd_id: str = ""
        self.sent_cmd_id: str = ""

        self.closed = False
        self.received_created = False
        self.last_rx_t: float = time.monotonic()
        self.pending_pairing: OrderedDict[tuple[int, int], dict[str, Any]] = OrderedDict()
        self.last_media_seq: dict[tuple[int, int], int] = {}
        self.bad_seq_count = 0
        self.lease_events: dict[str, dict[str, Any]] = {}
        self.coordinator: Any = None
        self.extra_handlers: dict[str, Callable] = {}

    # ------------------------------------------------------------------ send side
    def next_cmd_id(self) -> tuple[int, str]:
        serial = self.hub.next_serial()
        self.serial = serial
        cid = f"c_{serial:012d}"
        self.cmd_id = cid
        return serial, cid

    async def send_json(self, type_: str, data: dict[str, Any], env_id: str | None = None) -> None:
        env = make_envelope(type_, dict(data), self.session_id, env_id=env_id)
        validate_envelope(env)
        raw = json.dumps(env, ensure_ascii=False, separators=(",", ":"))
        async with self.send_lock:
            if self.closed:
                raise ConnectionError("FastSession is closed")
            await self.ws.send(raw)

    async def emit(self, kind: str, **data) -> None:
        data = {k: v for k, v in data.items() if v is not None}
        await self.send_json(kind, data)

    async def request_pend(self, key: str, kind: str, wait_timeout: float, data: dict) -> dict | None:
        """Register future under `key` BEFORE any await, send once, await matching reply or timeout.

        Timeout returns None and removes ONLY this `key` from `pending`; task cancellation
        (CancelledError) always propagates.
        """
        if key in self.pending:
            raise ValueError(f"duplicate pending key {key!r}")
        fut = asyncio.get_running_loop().create_future()
        self.pending[key] = fut
        try:
            await self.send_json(kind, data)
        except Exception:
            self.pending.pop(key, None)
            if not fut.done():
                fut.cancel()
            return None
        try:
            async with asyncio.timeout(wait_timeout):
                res = await fut
            return res if isinstance(res, dict) else None
        except (asyncio.TimeoutError, TimeoutError):
            return None
        finally:
            self.pending.pop(key, None)
            if not fut.done():
                fut.cancel()

    def _resolve_pending(self, key: str, payload: dict) -> bool:
        fut = self.pending.get(key)
        if fut is not None and not fut.done():
            self.pending.pop(key, None)
            fut.set_result(payload)
            return True
        return False

    async def close(self, code: int = 1000, reason: str = "session closed") -> None:
        if self.closed:
            return
        self.closed = True
        for key, fut in list(self.pending.items()):
            if not fut.done():
                fut.set_result(None)
        self.pending.clear()
        for ev in self.lease_events.values():
            ev["closed"].set()
            ev["reason"] = "ws_closed"
        try:
            await self.ws.close(code, reason[:120])
        except Exception:
            pass

    # ------------------------------------------------------------------ inbound text
    async def handle_text(self, raw: str) -> None:
        self.last_rx_t = time.monotonic()
        try:
            msg = json.loads(raw)
            validate_envelope(msg)
        except Exception as exc:
            logger.warning("FastLane invalid message rejected (%s)", type(exc).__name__)
            try:
                await self.send_json("fl.error", {"code": "bad_message", "message": "schema validation failed", "fatal": True})
            except Exception:
                pass
            await self.close(1008, "invalid FastLane message")
            return

        t = msg["type"]
        d = msg["data"]
        try:
            await self._dispatch_text(t, d)
        except Exception as exc:
            logger.exception("FastLane handler error for %s: %s", t, type(exc).__name__)
            try:
                await self.send_json("fl.error", {"code": "bad_event", "message": f"handler error for {t}"[:200], "fatal": False})
            except Exception:
                pass

    async def _dispatch_text(self, t: str, d: dict) -> None:
        if t == "fl.ping":
            await self.send_json("fl.pong", {"nonce": d["nonce"], "sent_t": d["sent_t"]})
        elif t == "fl.pong":
            return
        elif t == "computer.command.results":
            for r in d["results"]:
                self._resolve_pending(r["cmd_id"], r)
            if self.coordinator is not None:
                self.coordinator.on_command_results(self, d["results"])
        elif t == "fl.lease.reply":
            self._resolve_pending("lease:" + d["req_id"], d)
            if d["granted"] and d["lease_id"]:
                self.lease_events[d["lease_id"]] = {"closed": asyncio.Event(), "reason": "", "created_t": time.monotonic()}
            if len(self.lease_events) > 512:
                done_keys = [k for k, v in self.lease_events.items() if v["closed"].is_set()]
                for k in done_keys[:256]:
                    self.lease_events.pop(k, None)
        elif t == "fl.lease.closed":
            ev = self.lease_events.get(d["lease_id"])
            if ev is not None:
                ev["reason"] = d.get("reason", "")
                ev["closed"].set()
        elif t == "fl.confirm.ready":
            self._resolve_pending("cready:" + d["confirm_id"], d)
        elif t == "confirm.reply":
            await self.hub.confirm_broker.handle_confirm_reply(self, d)
        elif t == "media.frame.meta":
            self._on_frame_meta(d)
        elif t == "ax.elements":
            self._on_ax_elements(d)
        elif t == "client.state":
            self._on_client_state(d)
        elif t in ("fl.task.submit", "fl.task.control", "computer.input.nack", "fl.ptt.start", "fl.ptt.end"):
            if self.coordinator is not None:
                if t == "fl.task.submit":
                    await self.coordinator.on_task_submit(self, d)
                elif t == "fl.task.control":
                    await self.coordinator.on_task_control(self, d)
                elif t == "computer.input.nack":
                    await self.coordinator.on_nack(self, d)
                elif t == "fl.ptt.start":
                    await self.coordinator.on_ptt_start(self, d)
                elif t == "fl.ptt.end":
                    await self.coordinator.on_ptt_end(self, d)
        else:
            custom = self.extra_handlers.get(t)
            if custom is not None:
                res = custom(self, d)
                if asyncio.iscoroutine(res):
                    await res

    def _on_client_state(self, d: dict) -> None:
        s = dict(d)
        if d.get("held_unknown"):
            # Upstream dispatch.py:173 does `names = s.state.get("held") or []`: None/False/"" become [],
            # so pass a TRUTHY non-list value (True) to enter `not isinstance(names, list)` -> MODIFIER_KEYS.
            s["held"] = True
        else:
            s["held"] = list(d.get("held") or [])
        self.state = s
        self.state_t = self.clock.now()
        self.user_input_seq = int(d.get("user_input_seq", self.user_input_seq))
        self.last_user_input_t = float(d.get("last_user_input_t", self.last_user_input_t))
        self.foreground = d.get("foreground")
        self.hold_generation = int(d.get("hold_generation", 0))
        fh = d.get("frames_held")
        self.frames_held = (str(fh), self.clock.now()) if fh else None

    def _on_ax_elements(self, d: dict) -> None:
        view = self.views.get(int(d["view_key"]))
        if view is not None and d.get("ok", True) is not False:
            if d.get("unchanged"):
                # ElementStore handles unchanged using table + frame + frame_seq
                try:
                    view.element_store.receive(d)
                except ValueError:
                    logger.warning("ax.elements unchanged rejected by ElementStore")
            else:
                try:
                    view.element_store.receive(d)
                except ValueError as exc:
                    logger.warning("ax.elements table rejected (%s)", exc)
                else:
                    fl_meta = d.get("fl_meta")
                    if isinstance(fl_meta, dict):
                        view.record_table_meta(d["table"], fl_meta)
            view.hold_generation = self.hold_generation
        qid = d.get("query_id")
        if qid:
            self._resolve_pending("ax:" + qid, d)

    def _on_frame_meta(self, d: dict) -> None:
        view = self.views.get(int(d["view_key"]))
        if view is None:
            return
        view.hold_generation = int(d.get("hold_generation", self.hold_generation))
        key = (int(d["view_key"]), int(d["seq"]))
        entry = self.pending_pairing.get(key)
        if entry is None:
            entry = {"t0": time.monotonic()}
            self.pending_pairing[key] = entry
        entry["meta"] = d
        self._maybe_pair(view, key, entry)

    def handle_binary(self, raw: bytes) -> None:
        self.last_rx_t = time.monotonic()
        if not self.received_created:
            return
        try:
            kind, ts, seq, view_key, payload = unpack_media_frame(raw)
        except ValueError:
            self.bad_seq_count += 1
            return
        sk = (kind, view_key)
        prev_seq = self.last_media_seq.get(sk, 0)
        if seq <= prev_seq:
            self.bad_seq_count += 1
            return
        self.last_media_seq[sk] = seq

        if kind == KIND_AUDIO_IN:
            self.hub.on_audio_chunk(self, view_key, payload)
            return
        if kind == KIND_SCREEN:
            view = self.views.get(view_key)
            if view is None:
                return
            key = (view_key, seq)
            entry = self.pending_pairing.get(key)
            if entry is None:
                entry = {"t0": time.monotonic()}
                self.pending_pairing[key] = entry
            entry["jpeg"] = payload
            entry["ts_hdr"] = ts
            self._maybe_pair(view, key, entry)
        self._prune_pairing()

    def _prune_pairing(self) -> None:
        now = time.monotonic()
        while self.pending_pairing:
            first_key = next(iter(self.pending_pairing))
            e = self.pending_pairing[first_key]
            if len(self.pending_pairing) <= 128 and (now - e["t0"]) < 0.5:
                break
            self.pending_pairing.pop(first_key, None)

    def _maybe_pair(self, view: ViewState, key: tuple[int, int], entry: dict[str, Any]) -> None:
        jpeg = entry.get("jpeg")
        meta = entry.get("meta")
        if jpeg is None or meta is None:
            return
        self.pending_pairing.pop(key, None)
        w, h = int(meta["frame"][0]), int(meta["frame"][1])
        origin = [float(meta["origin"][0]), float(meta["origin"][1])]
        scale = [float(meta["scale"][0]), float(meta["scale"][1])]
        seq = int(meta["seq"])
        fmeta = {
            "client_ts": float(meta["ts"]),
            "meta_received": True,
            "origin": origin,
            "scale": scale,
            "display_id": int(meta["display_id"]),
            "topology_rev": int(meta.get("topology_rev", 0)),
            "hold_generation": int(meta.get("hold_generation", 0)),
        }
        prev = view.ring.newest()
        changed = prev is None or prev.jpeg != jpeg or prev.meta.get("topology_rev") != fmeta["topology_rev"]
        frame = Frame(jpeg=jpeg, width=w, height=h, t=self.clock.now(), changed=changed, meta=fmeta)
        view.ring.push(frame, seq=seq)
        view.last_meta_seq = seq
        view.frame_geoms[seq] = {
            "origin": origin,
            "scale": scale,
            "w": w,
            "h": h,
            "ts_client": float(meta["ts"]),
        }
        while len(view.frame_geoms) > 512:
            view.frame_geoms.popitem(last=False)

    def frame_bytes(self, frame: Frame, seq: int, view_key: int) -> bytes:
        return pack_media_header(KIND_SCREEN, time.monotonic(), seq, view_key) + frame.jpeg


class FastLaneHub:
    """Registry of FastLane sessions; can attach to upstream Hub or run standalone."""

    def __init__(
        self,
        cfg: FastLaneConfig | None = None,
        server_config: Config | None = None,
        owner_token: str | None = None,
        owner_only: bool | None = None,
    ) -> None:
        self.fl_cfg = cfg or FastLaneConfig()
        self.server_config = server_config or Config()
        token = owner_token if owner_token is not None else os.environ.get("FREEFALL_OWNER_TOKEN")
        self.owner_token = token
        self.owner_only = (token is not None) if owner_only is None else bool(owner_only)
        if self.owner_only and not self.owner_token:
            raise ValueError("owner_only requires an owner_token")
        self.task_ids = itertools.count(int(time.time_ns() % 1_000_000_000) * 1000 + secrets.randbelow(500))
        self._serial_counter = itertools.count(1)
        self.sessions: set[FastSession] = set()
        self.by_target: dict[str, FastSession] = {}
        self.worker_tokens: dict[str, str] = {}  # worker_name -> sha256 hex of bearer token
        self.allow_sim_targets = False
        self._nonces: dict[str, float] = {}
        self.coordinator: Any = None
        self.auto_coordinator: bool = True
        self.confirm_broker = ConfirmBroker(self)
        self.asr: Any = None

    def next_serial(self) -> int:
        """Hub-wide unique command serial (makes cmd_id unique across all sessions)."""
        return next(self._serial_counter)

    async def get_coordinator(self):
        if self.coordinator is None:
            from .coordinator import FastCoordinator

            self.coordinator = FastCoordinator(self)
            for s in self.sessions:
                s.coordinator = self.coordinator
        return self.coordinator

    def on_audio_chunk(self, session: FastSession, view_key: int, pcm: bytes) -> None:
        if self.asr is not None:
            self.asr.feed_pcm16(session.target_id, pcm, view_key=view_key)

    def find_app_ui_session(self) -> FastSession | None:
        for s in list(self.sessions):
            if not s.closed and s.role == "app" and "trusted_confirm" in s.capabilities:
                return s
        return None

    def _check_owner_proof(self, d: dict) -> tuple[bool, str | None]:
        if not self.owner_token:
            return False, None
        nonce = d.get("owner_nonce")
        presented = d.get("owner_proof")
        if not isinstance(nonce, str) or not _NONCE_RE.match(nonce):
            return False, None
        if not isinstance(presented, str):
            return False, None
        if nonce in self._nonces or len(self._nonces) >= 10000:
            return False, None
        expected = owner_hmac_hex(self.owner_token, OWNER_APP_DOMAIN, nonce)
        if not hmac.compare_digest(presented, expected):
            return False, None
        self._nonces[nonce] = time.monotonic()
        brain_proof = owner_hmac_hex(self.owner_token, OWNER_BRAIN_DOMAIN, nonce)
        return True, brain_proof

    def _verify_worker_bearer(self, ws: Any, worker_name: str | None) -> bool:
        req = getattr(ws, "request", None)
        headers = getattr(req, "headers", None)
        auth = ""
        if headers is not None:
            try:
                auth = headers.get("Authorization", "") or ""
            except Exception:
                auth = ""
        if not auth.startswith("Bearer ") or not worker_name:
            return False
        import hashlib

        tok = auth[len("Bearer ") :].strip()
        digest = hashlib.sha256(tok.encode("utf-8")).hexdigest()
        expected = self.worker_tokens.get(worker_name)
        if not expected:
            return False
        return hmac.compare_digest(digest, expected)

    async def handle_ws(self, ws: Any, *, tls: bool = False) -> None:
        req = getattr(ws, "request", None)
        path = getattr(req, "path", None)
        if path is not None and path != FASTLANE_PATH:
            await ws.close(1008, "expected /fastlane/v1/session")
            return

        session: FastSession | None = None
        try:
            try:
                async with asyncio.timeout(10.0):
                    raw = await ws.recv()
            except Exception:
                await ws.close(1008, "expected session.create")
                return
            if not isinstance(raw, str):
                await ws.close(1008, "session.create must be text JSON")
                return
            try:
                first = json.loads(raw)
                validate_envelope(first)
            except Exception:
                await ws.close(1008, "invalid session.create")
                return
            if first.get("type") != "session.create":
                await ws.close(1008, "first message must be session.create")
                return
            d = first["data"]
            role = d["role"]
            owner_proof_reply: str | None = None
            owner = False

            if tls:
                if role != "worker" or not self._verify_worker_bearer(ws, d.get("worker_name")):
                    await ws.close(1008, "worker authentication failed")
                    return
            else:
                if role not in ("app", "local-client"):
                    await ws.close(1008, "role not allowed on loopback listener")
                    return

            if self.owner_only:
                if role != "app":
                    await ws.close(1008, "this brain serves only its app in owner_only mode")
                    return
                ok_proof, brain_proof = self._check_owner_proof(d)
                if not ok_proof:
                    await ws.close(1008, "valid owner proof required")
                    return
                owner = True
                owner_proof_reply = brain_proof
            else:
                if role == "app":
                    owner = True
                    ok_proof, bp = self._check_owner_proof(d)
                    if ok_proof:
                        owner_proof_reply = bp
                else:
                    owner = False

            # Compute effective permission ceiling (never above client's local mode setting)
            client_mode = d["mode"]
            ceiling = client_mode
            drive_consent = bool(d.get("drive_consent")) and bool(d["consent"]["accepted"])
            if client_mode == "drive" and (not drive_consent or (not owner and not self.fl_cfg.drive_allowed)):
                ceiling = "background" if _MODE_RANK[client_mode] >= _MODE_RANK["background"] else client_mode
                if _MODE_RANK[client_mode] < _MODE_RANK["background"]:
                    ceiling = client_mode

            target_id = "local"
            if role == "worker":
                target_id = "worker:" + str(d.get("worker_name") or "worker")
            elif d.get("sim_target_id") and self.allow_sim_targets:
                target_id = "sim:" + str(d["sim_target_id"])

            # Single live session per local target: new connection replaces stale one cleanly
            existing = self.by_target.get(target_id)
            if existing is not None and not existing.closed:
                existing.closed = True
                try:
                    await existing.ws.close(1012, "replaced by a new FastLane session")
                except Exception:
                    pass
                self.sessions.discard(existing)

            session_id = f"s_{uuid.uuid4().hex}"
            session = FastSession(self, ws, session_id, role, target_id, owner, ceiling, tls=tls)
            session.drive_consent = drive_consent
            session.capabilities = set(d.get("capabilities") or [])

            accepted_views: list[int] = []
            rejected_views: list[dict] = []
            for vd in d["views"]:
                vk = int(vd["view_key"])
                ok = True
                why = ""
                if vk in session.views or any(r["view_key"] == vk for r in rejected_views):
                    ok, why = False, "duplicate view_key"
                if vd["kind"] == "window" and ("pid" not in vd or "pid_start" not in vd or "hwnd" not in vd):
                    ok, why = False, "kind='window' requires pid, pid_start and hwnd"
                if ok:
                    session.views[vk] = ViewState(vk, vd)
                    accepted_views.append(vk)
                else:
                    rejected_views.append({"view_key": vk, "error": why})

            if 0 not in accepted_views:
                await ws.close(1008, "views must include view_key 0")
                return

            self.sessions.add(session)
            self.by_target[target_id] = session
            coord = await self.get_coordinator() if self.auto_coordinator else self.coordinator
            session.coordinator = coord
            session.received_created = True

            created_data = {
                "session_id": session_id,
                "target_id": target_id,
                "role": role,
                "owner": owner,
                "accepted_views": accepted_views,
                "rejected_views": rejected_views,
                "features": {
                    "local_asr": bool(self.fl_cfg.asr_enabled),
                    "trusted_confirm": "trusted_confirm" in session.capabilities,
                    "concurrent_tasks": True,
                    "ptt": True,
                    "race": self.fl_cfg.planner_strategy == "race",
                },
                "limits": {
                    "max_concurrent_vlm": self.fl_cfg.max_concurrent_vlm,
                    "max_batch_steps": self.fl_cfg.max_batch_steps,
                    "max_type_chunk": self.fl_cfg.max_type_chunk,
                    "max_active_tasks": self.fl_cfg.max_active_tasks,
                },
            }
            if owner_proof_reply is not None:
                created_data["owner_proof"] = owner_proof_reply
            await session.send_json("session.created", created_data)

            async for msg in ws:
                session.last_rx_t = time.monotonic()
                if isinstance(msg, (bytes, bytearray)):
                    session.handle_binary(bytes(msg))
                elif isinstance(msg, str):
                    await session.handle_text(msg)

        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("FastLane WS ended with %s: %s", type(exc).__name__, str(exc)[:200])
        finally:
            if session is not None:
                await session.close(1001, "connection closed")
                self.sessions.discard(session)
                if self.by_target.get(session.target_id) is session:
                    del self.by_target[session.target_id]
                self.confirm_broker.on_session_closed(session)
                if self.coordinator is not None:
                    self.coordinator.on_session_closed(session)
