"""FastTaskBrain(Brain), FastWireSink(Executor), BatchIntake and run_step_batch.

Reuses upstream `brain.loop.Brain._plan` and `Brain._dispatch` 100% per step; adds
FastLane loopback transport, deterministic local refusal/pause routing, resource
locks held ONLY around actual client execution, and lock-free confirmation.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import math
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterable, Callable

from freefall import draw
from freefall.act.executor import ExecResult, Executor
from freefall.brain.loop import NO_ACKNOWLEDGEMENT, Brain, BrainConfig
from freefall.clock import ActionTiming, SessionClock
from freefall.commands import ELEMENT_REF_VERBS, Command
from freefall.safety.killswitch import KillSwitch
import freefall.server.dispatch as _dispatch_consts
from freefall.server.dispatch import as_sent, _cmd_serial
from freefall.tasks import TaskStore

from .locks import LockAcquireTimeout, ResourceLocks
from .protocol import cmd_sha256
from .route import RouteResult, route
from .state import TaskContext, redact_line_for_log

MAX_TYPE_CHUNK = 100
BUSY_RETRY_WINDOW_S = 0.8
SECURE_FIELD_PREFIX = "secure_field"  # never use this prefix for password_manual_only

SETTLE_WINDOWS_S = {
    "none": (0.0, 0.0),
    "fast": (0.025, 0.12),
    "normal": (0.05, 0.26),
    "patient": (0.12, 0.90),
}

ALLOWED_MODEL_VERBS = {
    "press",
    "click",
    "double",
    "move",
    "drag",
    "scroll",
    "type",
    "open",
    "say",
    "note",
    "done",
    "inspect",
    "wait",
    "el_press",
    "el_type",
    "el_focus",
} | set(draw.ALL_DRAW_VERBS)


class _BackendLimits:
    def __init__(self, max_type_chars: int = MAX_TYPE_CHUNK) -> None:
        self.max_type_chars = max_type_chars


class _UnusedProvider:
    name = "fastlane-local"
    coordinate_space = "pixels"

    def stream(self, *args, **kwargs):
        raise RuntimeError("FastLane uses an external HTTP SSE line planner; Brain.stream is never called")


@dataclass
class StepRecord:
    cmd_id: str
    outcome: str
    error: str | None = None
    at: float | None = None
    typed_chars: int = 0
    release_confirmed: bool = True
    via: str = ""


def default_brain_config(task: TaskContext, capabilities: set[str]) -> BrainConfig:
    dry = task.session.mode_ceiling == "dry-run"
    return BrainConfig(
        dry_run=dry,
        guide=False,
        platform="windows",
        app_client=True,  # CRITICAL: makes Brain._finalize use gate.finalize (never terminal stdin!)
        background=False,
        private_drive=False,
        coordinate_space="pixels",
        max_turns=task_max_turns(task),
        max_seconds=task_max_seconds(task),
        max_tokens=400,
        frames_per_turn=1,
        show_events=False,
        draw=("draw" in capabilities) or True,  # draw handled locally via ink.draw overlay
        draw_visible=False,
    )


def task_max_turns(task: TaskContext) -> int:
    return int(getattr(task, "max_turns", 12) or 12)


def task_max_seconds(task: TaskContext) -> float:
    return float(getattr(task, "max_task_seconds", 180.0) or 180.0)


class FastTaskBrain(Brain):
    stops_on_refused_line = False

    def __init__(
        self,
        *,
        task: TaskContext,
        view_session: Any,
        view_state: Any,
        gate: Any,
        executor: "FastWireSink",
        decider: Any = None,
        config: BrainConfig | None = None,
    ) -> None:
        self.fast_task = task  # NEVER overwrite Brain.self.task with TaskContext (upstream expects a str)
        self.view_session = view_session
        super().__init__(
            provider=_UnusedProvider(),
            decider=decider,
            ring=view_state.ring,
            executor=executor,
            gate=gate,
            clock=view_session.clock,
            tasks=task.task_store or TaskStore(),
            config=config or default_brain_config(task, set(view_session.capabilities)),
            printer=lambda *_: None,
            telemetry=None,
            pointer=None,
            elements=view_state.element_store,
            killswitch=executor.killswitch,
            front_app=None,
        )
        self.cancel_event: asyncio.Event = task.cancel_event
        self.task = task.effective_text() or task.user_text  # Brain.__init__ never sets self.task (only run() does)
        self._turn_no = task.allocate_turn_no()  # >= 1 for carry_sends & _same_line_stuck
        self.table = None
        self._table_for = None
        self._planned_held = set(gate.held)
        self._plan_app_lost = True
        self._step_start_t = self.clock.now()
        if task.last_brain is not None:
            self.carry_sends(task.last_brain)

    def acting(self):
        return contextlib.nullcontext()

    def _stopping(self) -> bool:
        return (self.cancel_event.is_set() or self.interrupted.is_set() or self.killswitch.stopped) and not self._releasing

    def _cur_cmd_id(self) -> str:
        return self.executor.current_cmd_id

    def _posted_nothing(self, cmd, error) -> bool:
        rec = self.executor.last_step_record
        if rec is not None and rec.cmd_id == self._cur_cmd_id():
            return rec.outcome == "not_dispatched"
        return False

    def _may_have_sent(self, cmd, error) -> bool:
        if error == NO_ACKNOWLEDGEMENT:
            return True
        rec = self.executor.last_step_record
        return rec is not None and rec.cmd_id == self._cur_cmd_id() and rec.outcome in ("partial", "uncertain")

    def client_focus(self) -> dict | None:
        st = self.view_session.state
        f = st.get("ax_focus") if isinstance(st, dict) else None
        if not isinstance(f, dict):
            return None
        role = str(f.get("role") or "")[:64]
        title = "" if role == "password" else str(f.get("title") or "")[:200]
        if not role:
            return None
        after = _cmd_serial(f.get("after_cmd"))
        moved = getattr(self.view_session, "focus_moved_serial", 0)
        serial = getattr(self.view_session, "serial", 0)
        lag = float(getattr(_dispatch_consts, "FOCUS_REPORT_LAG_S", 0.35))
        st_t = float(getattr(self.view_session, "state_t", 0.0))
        if st_t < getattr(self.view_session, "focus_moved_t", 0.0) + lag:
            return None
        if after and (after < moved or (serial and after > serial)):
            return None
        out = {"role": role, "title": title}
        ctx = f.get("context")
        if isinstance(ctx, str) and ctx:
            out["context"] = ctx[:200]
        return out

    def _note_focus_moved(self) -> None:
        super()._note_focus_moved()
        self.view_session.focus_moved_t = self._focus_moved_t
        self.view_session.focus_moved_serial = self.view_session.serial

    def plan_app_now(self):
        return None

    async def front_bundle(self):
        return None


def arrow_tail(cx: float, cy: float, width: float, height: float) -> tuple[float, float]:
    """Point inward from the side with room, leaving the tip fixed."""
    x = cx + (230 if cx < width / 2 else -230)
    y = cy - 130 if cy >= 154 else cy + 130
    return max(24, min(width - 24, x)), max(24, min(height - 24, y))


def build_ink_draw_payload(cmd: Command, task_id: int, view_key: int = 0) -> dict[str, Any] | None:
    """Convert upstream draw verbs (coordinate & element #N forms) into schema-valid ink.draw payload.

    Coordinates in params are in FRAME pixels (client maps to global screen pixels using frame Mapping).
    Returns None for non-draw verbs. All fields strictly conform to protocol `ink.draw` schema.
    """
    v = cmd.verb
    if v not in draw.ALL_DRAW_VERBS:
        return None
    a = cmd.args or {}
    if v == "erase" and a.get("id"):
        return {"shape": "erase_tag", "params": {"tag": str(a["id"])[:48]}, "ttl_ms": 200, "task_id": task_id, "view_key": view_key}
    if v in ("clear", "erase"):
        return {"shape": "clear", "params": {}, "ttl_ms": 200, "task_id": task_id, "view_key": view_key}

    named = {
        "red": "#EF4444", "orange": "#F59E0B", "yellow": "#EAB308", "green": "#22C55E",
        "mint": "#14B8A6", "teal": "#14B8A6", "blue": "#3B82F6", "blueberry": "#3B82F6",
        "purple": "#8B5CF6", "violet": "#8B5CF6", "pink": "#EC4899", "black": "#1C1C20",
    }

    def col_hex(default_hex: str) -> str:
        c = str(a.get("color") or "").strip()
        if c.startswith("#") and len(c) >= 7:
            return c[:9]
        if c.lower() in named:
            return named[c.lower()]
        return default_hex

    lbl = str(a.get("label") or "").strip()
    el = a.get("element") if isinstance(a.get("element"), dict) else None
    ex = float(el.get("x", 0)) if el else 0.0
    ey = float(el.get("y", 0)) if el else 0.0
    ew = float(el.get("w", 0)) if el else 0.0
    eh = float(el.get("h", 0)) if el else 0.0

    ttl = 10000 if a.get("keep") else 8500
    params: dict[str, Any] = {}

    if v in ("box", "highlight", "rect", "el_box", "el_highlight"):
        x = ex if el is not None else float(a.get("x", 0))
        y = ey if el is not None else float(a.get("y", 0))
        w = ew if el is not None else float(a.get("w", 0))
        h = eh if el is not None else float(a.get("h", 0))
        params.update({"x": x, "y": y, "w": max(2.0, w), "h": max(2.0, h)})
        if lbl:
            params["text"] = lbl[:120]
        shape, default_c = "rect", "#22C55E"

    elif v in ("circle", "ellipse", "el_circle", "el_ellipse"):
        if v == "circle":
            r = max(4.0, float(a.get("r", 40)))
            x, y = float(a.get("x", 0)) - r, float(a.get("y", 0)) - r
            w = h = 2.0 * r
        elif el is not None:
            x, y = ex - 3.0, ey - 4.0
            w, h = ew + 6.0, eh + 8.0
        else:
            x, y = float(a.get("x", 0)), float(a.get("y", 0))
            w, h = float(a.get("w", 0)), float(a.get("h", 0))
        params.update({"x": x, "y": y, "w": max(6.0, w), "h": max(6.0, h)})
        if lbl:
            params["text"] = lbl[:120]
        shape, default_c = "ellipse", "#F59E0B"

    elif v in ("arrow", "line"):
        x1 = float(a.get("x1", a.get("x", 0)))
        y1 = float(a.get("y1", a.get("y", 0)))
        x2 = float(a.get("x2", a.get("x", 0)))
        y2 = float(a.get("y2", a.get("y", 0)))
        if v == "line":
            # Pure straight segment (no arrow head!) drawn via exact poly path
            params.update({"pts": [[round(x1, 1), round(y1, 1)], [round(x2, 1), round(y2, 1)]], "width": float(a.get("width") or 4.5)})
            shape, default_c = "poly", "#EF4444"
        else:
            params.update({"x": x1, "y": y1, "x2": x2, "y2": y2})
            if lbl:
                params["text"] = lbl[:120]
            shape, default_c = "arrow", "#EF4444"

    elif v == "el_arrow" and el is not None:
        width, height = a.get("frame_wh") or (1920, 1280)
        cx, cy = ex + ew * 0.5, ey + eh * 0.5
        sx, sy = arrow_tail(cx, cy, width, height)
        params.update({"x": round(sx, 1), "y": round(sy, 1), "x2": round(cx, 1), "y2": round(cy, 1)})
        if lbl:
            params["text"] = lbl[:120]
        shape, default_c = "arrow", "#EF4444"

    elif v == "stroke" or v == "poly":
        pts_raw = a.get("pts") or []
        pts: list[list[float]] = []
        for p in pts_raw[:64]:
            if isinstance(p, (list, tuple)) and len(p) >= 2:
                try:
                    pts.append([round(float(p[0]), 1), round(float(p[1]), 1)])
                except Exception:
                    pass
        if len(pts) < 2:
            return None
        params.update({"pts": pts, "width": float(a.get("width") or 4.0)})
        shape, default_c = "poly", "#EF4444"

    elif v in ("pen", "marker"):
        x0 = float(a.get("x", 0))
        y0 = float(a.get("y", 0))
        pts = [[round(x0, 1), round(y0, 1)]]
        cx, cy = x0, y0
        for m in (a.get("moves") or [])[:63]:
            if isinstance(m, (list, tuple)) and len(m) >= 2:
                cx += float(m[0])
                cy += float(m[1])
                pts.append([round(cx, 1), round(cy, 1)])
        if len(pts) < 2:
            return None
        default_w = 14.0 if v == "marker" else 3.5
        wpen = float(a.get("width") or default_w)
        params.update({"pts": pts[:64], "width": max(0.5, min(24.0, wpen))})
        shape = "poly"
        default_c = "#FACC15A6" if v == "marker" else "#3B82F6"

    elif v == "step" or v == "el_step":
        n = int(a.get("n", 1))
        txt = f"{n}" if not lbl else f"{n}. {lbl}"
        x = (ex + ew * 0.5) if el is not None else float(a.get("x", 0))
        y = (ey - 48.0) if el is not None else (float(a.get("y", 0)) - 36.0)
        params.update({"x": round(x, 1), "y": round(y, 1), "text": txt[:120]})
        shape, default_c = "text", "#1E293B"

    else:
        # label / text / card / el_label / el_card / el_text / el_answer ...
        if v in ("text",):
            txt = str(a.get("text") or lbl or "")
        else:
            txt = str(a.get("label") or a.get("text") or "")
        if not txt.strip():
            txt = "标注"
        # Exact anchor semantics in client render_item: params.x = glyph center-X, params.y = glyph top-Y.
        x = (ex + ew * 0.5) if el is not None else float(a.get("x", 0))
        y = (ey - 46.0) if el is not None else float(a.get("y", 0))
        params.update({"x": round(x, 1), "y": round(y, 1), "text": txt[:120]})
        shape, default_c = "text", "#1E293B"

    if shape in ("rect", "ellipse", "arrow") and el and a.get("table") and a.get("el"):
        params.update(track_table=a["table"], track_n=a["el"])
    if a.get("id"):
        params["tag"] = str(a["id"])[:48]
    data: dict[str, Any] = {
        "shape": shape,
        "params": params,
        "color": col_hex(default_c),
        "ttl_ms": ttl,
        "task_id": max(1, int(task_id)),
        "view_key": max(0, int(view_key)),
    }
    return data


class FastWireSink(Executor):
    """Only performs network delivery & client injection inside resource lock."""

    def __init__(self, task: TaskContext, view_session: Any, view_state: Any, locks: ResourceLocks) -> None:
        super().__init__(
            backend=_BackendLimits(MAX_TYPE_CHUNK),
            clock=view_session.clock,
            killswitch=KillSwitch(),
            live=(task.session.mode_ceiling != "dry-run"),
        )
        self.task = task
        self.s = view_session
        self.fs = view_session.fs
        self.view_state = view_state
        self.locks = locks
        self.route_ctx: RouteResult | None = None
        self.current_cmd_id: str = ""
        self.last_step_record: StepRecord | None = None
        self.records_by_cmd: dict[str, StepRecord] = {}
        self.pending_op_id: str = ""
        self.confirm_broker = self.fs.hub.confirm_broker
        self.leases_requested = 0
        self.commands_sent = 0

    def release_all(self) -> list:
        if self.task and self.fs and not self.fs.closed:
            data = {
                "cancel_scope": "task",
                "task_id": self.task.task_id,
                "min_valid_epoch": 0,
            }
            with contextlib.suppress(Exception):
                asyncio.get_running_loop().create_task(self.fs.send_json("computer.input.cancel", data))
        return []

    def _local_success(self, cmd: Command, rec: StepRecord, *, via: str = "local") -> ExecResult:
        rec.outcome = "executed"
        rec.error = None
        rec.release_confirmed = True
        rec.via = via
        rec.at = self.clock.now()
        return ExecResult(cmd, posted_t=self.clock.now(), error=None)

    async def _handle_local(self, cmd: Command, rec: StepRecord, route_res: RouteResult) -> ExecResult | None:
        v = cmd.verb
        if v in draw.ALL_DRAW_VERBS:
            data = build_ink_draw_payload(cmd, self.task.task_id, self.s.view_key)
            if data is not None:
                try:
                    from freefall.fastlane.annot_memory import prepare_outgoing

                    prepare_outgoing(data)  # tag auto-assigned & recorded for in-place edits; keeps track_table/track_n
                    await self.fs.send_json("ink.draw", data)
                except Exception as e:
                    print(f"[fastlane] ink.draw send failed: {type(e).__name__}: {e}", flush=True)
            return self._local_success(cmd, rec, via="overlay")
        if v == "say":
            text = str(cmd.args.get("text", ""))[:600]
            if text:
                with contextlib.suppress(Exception):
                    await self.fs.send_json("say", {"text": text, "task_id": self.task.task_id})
            self.task.progress_text = text[:160] or self.task.progress_text
            return self._local_success(cmd, rec, via="card")
        if v == "note":
            return self._local_success(cmd, rec, via="notes")
        if v == "inspect":
            # Upstream Brain._dispatch already cropped into self.extra_images via _inspect
            return self._local_success(cmd, rec, via="crop")
        if v == "done":
            return self._local_success(cmd, rec, via="done")
        if v == "wait":
            ms = min(max(0, int(cmd.args.get("ms", 0))), 500)
            await asyncio.sleep(ms / 1000.0)
            return self._local_success(cmd, rec, via="wait")
        if route_res.local_kind:
            return self._local_success(cmd, rec, via=route_res.local_kind)
        return None

    def _build_wire_command(
        self,
        cmd: Command,
        frame: Any,
        route_res: RouteResult,
        cid: str,
        lease_id: str,
        confirm_id: str,
        payload_sha256: str,
    ) -> dict:
        v = cmd.verb
        el_ref = None
        if v in ELEMENT_REF_VERBS:
            t_id = cmd.args.get("table")
            n = cmd.args.get("el")
            if not isinstance(t_id, str) or not t_id or not isinstance(n, int) or n < 1:
                raise ValueError("bad_element_ref: missing table/n")
            el_ref = {"table": t_id, "n": n}

        is_uia = route_res.channel == "uia"
        timeout_ms = max(100, min(1800, int(route_res.timeout_ms)))
        confirmed = bool(cmd.args.get("confirmed"))
        data = {
            "cmd_id": cid,
            "op_id": self.pending_op_id or ("op_" + uuid.uuid4().hex[:24]),
            "task_id": self.task.task_id,
            "epoch": self.task.epoch,
            "revision": self.task.revision,
            "lease_id": lease_id,
            "confirm_id": confirm_id,
            "channel": route_res.channel,
            "line": cmd.raw,
            "mode": route_res.mode_label,
            "view_key": self.s.view_key,
            "frame_seq": int(frame.seq) if frame is not None else 0,
            "captured_after_t": float(frame.meta.get("client_ts", 0.0)) if frame is not None and frame.meta else 0.0,
            "pid": route_res.pid,
            "pid_start": route_res.pid_start,
            "ax_only": bool(is_uia),
            "overwrite": bool(cmd.args.get("overwrite", False)),
            "confirmed": confirmed,
            "payload_sha256": payload_sha256 if confirmed else "",
            "timeout_ms": timeout_ms,
            "settle_hint": route_res.settle_hint,
        }
        if el_ref is not None:
            data["element"] = el_ref
        if v in ("click", "double", "move", "scroll") and "x" in cmd.args and "y" in cmd.args:
            data["target"] = {
                "x": float(cmd.args["x"]),
                "y": float(cmd.args["y"]),
                "display": int(frame.meta.get("display_id", 1)) if frame is not None and frame.meta else 1,
            }
        return data

    async def _request_lease(self, timeout_ms: int) -> tuple[str, str]:
        """Request a foreground lease with <=800ms busy retry window. Returns (lease_id, fail_reason)."""
        req_id = "lr_" + uuid.uuid4().hex[:16]
        reply = await self.fs.request_pend(
            "lease:" + req_id,
            "fl.lease.request",
            0.25,
            {
                "req_id": req_id,
                "view_key": self.s.view_key,
                "timeout_ms": timeout_ms,
                "task_id": self.task.task_id,
                "epoch": self.task.epoch,
                "revision": self.task.revision,
            },
        )
        self.leases_requested += 1
        if reply and reply.get("granted") and reply.get("lease_id"):
            return str(reply["lease_id"]), ""
        reason = (reply or {}).get("reason", "foreground busy or unavailable")
        return "", reason

    async def _release_lease_and_close(self, lease_id: str, reason: str = "done") -> None:
        if not lease_id or self.fs.closed:
            return
        ev_entry = self.fs.lease_events.get(lease_id)
        with contextlib.suppress(Exception):
            await self.fs.send_json("fl.lease.close", {"lease_id": lease_id, "reason": reason[:180]})
        if ev_entry is not None and not ev_entry["closed"].is_set():
            with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
                async with asyncio.timeout(0.6):
                    await ev_entry["closed"].wait()
        if ev_entry is not None and not ev_entry["closed"].is_set() and not self.fs.closed:
            # Never release fg lock while client might still be injecting -> disconnect WS
            await self.fs.close(1011, "lease closed timeout")

    async def execute(self, cmd: Command, frame: Any = None) -> ExecResult:
        cid = self.s.cmd_id
        self.current_cmd_id = cid
        rec = StepRecord(cmd_id=cid, outcome="not_dispatched")
        self.last_step_record = rec
        self.records_by_cmd[cid] = rec

        route_res = self.route_ctx
        if route_res is None:
            t = self.view_state.element_store.for_frame(frame.width, frame.height) if frame is not None else None
            route_res = route(
                cmd,
                t,
                self.view_state.table_meta,
                self.fs.mode_ceiling,
                target_id=self.task.target_id,
                view_pid=self.view_state.default_pid,
                view_pid_start=self.view_state.default_pid_start,
            )
            self.route_ctx = route_res

        local_res = await self._handle_local(cmd, rec, route_res)
        if local_res is not None:
            return local_res

        if self.task.cancelled or self.fs.closed or route_res.blocked:
            err = route_res.block_reason or "not_dispatched: task cancelled or session closed"
            rec.outcome = "not_dispatched"
            rec.error = err
            rec.release_confirmed = True
            return ExecResult(cmd, error=err)

        is_confirmed = bool(cmd.args.get("confirmed"))
        confirm_id = ""
        payload_sha256 = ""
        if is_confirmed:
            tok = self.confirm_broker.consume_approved(cid, self.task.epoch, self.task.revision)
            if tok is None or tok.cmd_line != cmd.raw:
                err = "confirm_mismatch: approved token missing, expired, epoch-mismatched or line changed"
                rec.outcome = "not_dispatched"
                rec.error = err
                return ExecResult(cmd, error=err)
            confirm_id = tok.confirm_id
            payload_sha256 = tok.cmd_sha256

        keys = list(route_res.resource_keys)
        timeout_s = max(0.6, route_res.timeout_ms / 1000.0 + 1.2)

        try:
            async with self.locks.hold(keys, timeout=timeout_s + 1.5):
                if self.task.cancelled or self.fs.closed:
                    err = "not_dispatched: cancelled before lock acquisition"
                    rec.outcome = "not_dispatched"
                    rec.error = err
                    return ExecResult(cmd, error=err)

                lease_id = ""
                if route_res.channel == "foreground" and route_res.mode_label != "dry-run":
                    busy_deadline = time.monotonic() + BUSY_RETRY_WINDOW_S
                    busy_reason = "foreground busy"
                    while True:
                        lease_id, busy_reason = await self._request_lease(route_res.timeout_ms)
                        if lease_id:
                            break
                        if time.monotonic() >= busy_deadline or self.task.cancelled or self.fs.closed:
                            err = f"mouse_busy: {busy_reason}"
                            rec.outcome = "not_dispatched"
                            rec.error = err
                            rec.release_confirmed = True
                            return ExecResult(cmd, error=err)
                        await asyncio.sleep(0.05)

                try:
                    wire = self._build_wire_command(cmd, frame, route_res, cid, lease_id, confirm_id, payload_sha256)
                except ValueError as exc:
                    err = str(exc)
                    rec.outcome = "not_dispatched"
                    rec.error = err
                    rec.release_confirmed = True
                    if lease_id:
                        await self._release_lease_and_close(lease_id, "bad element ref")
                    return ExecResult(cmd, error=err)

                self.sent_cmd_id_marker = cid
                self.s.last_sent_serial = self.s.serial
                self.commands_sent += 1
                req_task = asyncio.create_task(
                    self.fs.request_pend(cid, "computer.commands", timeout_s, {"cmds": [wire]})
                )
                reply = None
                try:
                    async with asyncio.timeout(timeout_s):
                        reply = await req_task
                except (asyncio.TimeoutError, TimeoutError):
                    reply = None
                finally:
                    if not req_task.done():
                        req_task.cancel()

                # Foreground lease release rule: BOTH terminal FastCommandResult and fl.lease.closed,
                # or escalate fl.lease.close then close WS (never time out releasing lock silently).
                if lease_id:
                    ev_entry = self.fs.lease_events.get(lease_id)
                    closed_ev = ev_entry["closed"] if ev_entry is not None else None
                    if closed_ev is not None and not closed_ev.is_set():
                        with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
                            async with asyncio.timeout(0.6):
                                await closed_ev.wait()
                    if closed_ev is not None and not closed_ev.is_set() and not self.fs.closed:
                        with contextlib.suppress(Exception):
                            await self.fs.send_json("fl.lease.close", {"lease_id": lease_id, "reason": "cleanup"})
                        with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
                            async with asyncio.timeout(0.5):
                                await closed_ev.wait()
                    if closed_ev is not None and not closed_ev.is_set() and not self.fs.closed:
                        await self.fs.close(1011, "foreground lease close timeout")
                elif not self.fs.closed:
                    # Background uia / window_msg / dry-run: release process lock ONLY on
                    # terminal FastCommandResult with release_confirmed=True or WS close.
                    if reply is None or not reply.get("release_confirmed", False):
                        # Never release process lock while client may still be writing -> disconnect WS
                        await self.fs.close(1011, "command release_confirmed missing or timeout")

                # Map reply -> StepRecord & ExecResult
                if reply is None:
                    err = NO_ACKNOWLEDGEMENT
                    rec.outcome = "uncertain"
                    rec.error = err
                    rec.release_confirmed = False
                    return ExecResult(cmd, posted_t=self.clock.now(), error=err)

                obs = reply.get("observed") or {}
                rec.at = reply.get("at") if isinstance(reply.get("at"), (int, float)) else None
                rec.typed_chars = int(reply.get("typed_chars") or 0)
                rec.via = str(obs.get("via") or "")
                rec.release_confirmed = bool(reply.get("release_confirmed"))

                if reply.get("ok") is True:
                    outc = str(reply.get("outcome") or "executed")
                    rec.outcome = outc if outc in ("executed", "already_satisfied") else "executed"
                    rec.error = None
                    if cmd.verb == "open" and rec.outcome == "executed":
                        tname = str(cmd.args.get("text", "")).strip().lower()
                        if tname:
                            self.task.committed_open_targets[tname] = time.monotonic()
                    return ExecResult(
                        cmd,
                        posted_t=self.clock.now(),
                        posted_client_t=rec.at,
                        error=None,
                        opened_kind=obs.get("open") if isinstance(obs.get("open"), str) else None,
                    )

                err_raw = str(reply.get("error") or "not_dispatched: refused by client")
                # Guard: never let our password refusal look like secure_field retry code
                if "password_manual_only" in err_raw and not err_raw.startswith("password_manual_only"):
                    err_raw = "password_manual_only: password must be typed by the user"
                if err_raw.startswith(SECURE_FIELD_PREFIX):
                    # Extra belt: client must never send secure_field for password in FastLane,
                    # but map defensively to non-retry code so upstream never re-types passwords.
                    err_raw = "password_manual_only: password field input refused on client"

                outc = str(reply.get("outcome") or "not_dispatched")
                rec.error = err_raw
                if outc == "partial":
                    rec.outcome = "partial"
                    return ExecResult(cmd, posted_t=self.clock.now(), posted_client_t=rec.at, error=f"partial_input: {err_raw}")
                if outc == "uncertain":
                    rec.outcome = "uncertain"
                    return ExecResult(cmd, posted_t=self.clock.now(), posted_client_t=rec.at, error=NO_ACKNOWLEDGEMENT)
                # uncertain fallback for unknown non-ok outcomes when client did not guarantee 0 input
                rec.outcome = "not_dispatched"
                if not err_raw.startswith("not_dispatched") and ":" not in err_raw:
                    err_raw = f"not_dispatched: {err_raw}"
                rec.error = err_raw
                return ExecResult(cmd, posted_t=self.clock.now(), posted_client_t=rec.at, error=err_raw)
        except LockAcquireTimeout as exc:
            err = f"not_dispatched: lock_busy ({exc})"
            rec.outcome = "not_dispatched"
            rec.error = err
            return ExecResult(cmd, error=err)


# ------------------------------------------------------------------ Batch items & intake


@dataclass
class StepItem:
    cmd: Command
    assessment: asyncio.Task | None
    plan: dict | None
    route: RouteResult
    op_id: str
    epoch: int
    revision: int
    plan_round_id: str
    line_start_t: float
    label: str
    settled: bool = False


@dataclass
class LocalPause:
    ms: int
    plan_round_id: str


@dataclass
class RouteReject:
    reason: str
    label: str
    channel: str
    plan_round_id: str


@dataclass
class EndOfStream:
    pass


@dataclass
class BatchSummary:
    executed: int = 0
    skipped: int = 0
    failed: int = 0
    denied: int = 0
    stopped_reason: str = "completed"
    task_done: bool = False
    asked_user: bool = False
    epoch_changed: bool = False


class BatchIntake:
    """Shared producer entry for both L0 local reflex commands and L1 LLM stream commands."""

    def __init__(
        self,
        *,
        task: TaskContext,
        view_session: Any,
        view_state: Any,
        b: FastTaskBrain,
        basis_frame: Any,
        basis_table: Any,
        mode_ceiling: str,
        max_batch_steps: int = 8,
        max_type_chunk: int = MAX_TYPE_CHUNK,
        plan_round_id: str | None = None,
        hold_bare_type: bool = False,
        planned_user_text: str = "",
    ) -> None:
        self.hold_bare_type = hold_bare_type
        self.planned_user_text = planned_user_text
        self.task = task
        self.s = view_session
        self.view_state = view_state
        self.b = b
        self.basis_frame = basis_frame
        self.basis_table = basis_table
        self.mode_ceiling = mode_ceiling
        self.max_batch_steps = max(1, max_batch_steps)
        self.max_type_chunk = max_type_chunk
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=128)
        self.closed = False
        self.plan_round_id = plan_round_id or task.plan_round_id
        self.epoch_at_start = task.epoch
        self.revision_at_start = task.revision
        self.model_steps_seen = 0
        self.commands_enqueued = 0

    def _view_pids(self) -> tuple[int | None, int | None]:
        pid = self.view_state.default_pid
        ps = self.view_state.default_pid_start
        if pid is None and isinstance(self.view_state.decl.get("pid"), int):
            pid = self.view_state.decl["pid"]
        fg = getattr(self.s.fs, "foreground", None)
        if pid is None and isinstance(fg, dict) and isinstance(fg.get("pid"), int):
            # Only use foreground pid for window_msg expectations when on view 0 and ceiling is background
            if self.mode_ceiling == "background":
                pid = fg.get("pid")
                ps = fg.get("pid_start")
        return pid, ps

    async def enqueue_command(self, cmd: Command | Any, *, from_model: bool = True) -> str:
        if self.closed:
            return "dropped"
        if self.task.plan_round_id != self.plan_round_id or self.task.epoch != self.epoch_at_start:
            return "dropped"

        if from_model:
            self.model_steps_seen += 1
            if self.model_steps_seen > self.max_batch_steps:
                return "over_cap"

        v = getattr(cmd, "verb", "")
        if v == "wait":
            ms = min(max(0, int(cmd.args.get("ms", 0))), 500)
            self._put(LocalPause(ms=ms, plan_round_id=self.plan_round_id))
            return "queued"

        if v not in ALLOWED_MODEL_VERBS:
            self._put(RouteReject(
                reason=f"route_rejected: verb {v!r} is not allowed in FastLane",
                label=redact_line_for_log(cmd) if isinstance(cmd, Command) else "invalid",
                channel="foreground",
                plan_round_id=self.plan_round_id,
            ))
            return "rejected"

        if from_model and v in ("type", "el_type"):
            # Dynamic release: typing is safe only once speech is FINAL and this batch was planned against
            # the exact current target text (not an earlier partial that has since grown).
            cur_plan_txt = self.task.planning_text() if hasattr(self.task, "planning_text") else self.task.effective_text()
            planned_txt = self.planned_user_text
            text_matches = (not planned_txt) or (cur_plan_txt.strip() == planned_txt.strip())
            allow_type_now = self.task.last_utterance_final and text_matches and not self.task.provisional_active
            if not allow_type_now:
                task_ref = self.task
                task_ref.add_receipt(
                    op_id=f"provisional_{time.monotonic_ns()}", cmd_id="", cmd=cmd,
                    label=redact_line_for_log(cmd), channel="local", outcome="skipped",
                    error="provisional typing held until speech final",
                )
                return "queued"

        if v in ("type", "el_type") and len(cmd.args.get("text", "")) > self.max_type_chunk:
            self._put(RouteReject(
                reason=f"type_chunk_too_long: keep each type line <= {self.max_type_chunk} characters",
                label=redact_line_for_log(cmd),
                channel="foreground",
                plan_round_id=self.plan_round_id,
            ))
            return "rejected"

        view_pid, view_ps = self._view_pids()
        r = route(
            cmd,
            self.basis_table,
            self.view_state.table_meta,
            self.mode_ceiling,
            target_id=self.task.target_id,
            view_pid=view_pid,
            view_pid_start=view_ps,
        )
        if r.blocked:
            self._put(RouteReject(
                reason=r.block_reason,
                label=redact_line_for_log(cmd),
                channel=r.channel,
                plan_round_id=self.plan_round_id,
            ))
            return "rejected"

        if v == "el_arrow":
            cmd.args["frame_wh"] = (self.basis_frame.width, self.basis_frame.height)
        plan = self.b._plan(cmd)
        context = f"Task: {self.b.task}\nRecent: {'; '.join(self.b.confirmed[-4:])}"
        assessment = asyncio.create_task(self.b.gate.assess(cmd, self.basis_frame, context, **plan))
        step_serial = self.task.next_step_serial()
        op_id = "op_" + hashlib.sha256(
            f"{self.task.task_id}:{step_serial}:{cmd.raw}:{r.channel}:{self.s.view_key}".encode("utf-8")
        ).hexdigest()[:24]
        item = StepItem(
            cmd=cmd,
            assessment=assessment,
            plan=plan,
            route=r,
            op_id=op_id,
            epoch=self.task.epoch,
            revision=self.task.revision,
            plan_round_id=self.plan_round_id,
            line_start_t=self.b.clock.now(),
            label=redact_line_for_log(cmd),
        )
        self.commands_enqueued += 1
        self._put(item)
        return "queued"

    def _put(self, item: Any) -> None:
        try:
            self.queue.put_nowait(item)
        except asyncio.QueueFull:
            if isinstance(item, StepItem) and item.assessment is not None:
                item.assessment.cancel()

    async def finish(self) -> None:
        if self.closed:
            return
        self.closed = True
        self._put(EndOfStream())


async def _drain_remaining(intake: BatchIntake, task: TaskContext, reason: str) -> int:
    n = 0
    while True:
        try:
            item = intake.queue.get_nowait()
        except asyncio.QueueEmpty:
            break
        if isinstance(item, StepItem) and not item.settled:
            item.settled = True
            if item.assessment is not None and not item.assessment.done():
                item.assessment.cancel()
            task.add_receipt(
                op_id=item.op_id, cmd_id="", cmd=item.cmd, label=item.label, channel=item.route.channel,
                outcome="skipped", error=reason,
            )
            n += 1
    return n


async def _notify_password_user(task: TaskContext, fs: Any) -> None:
    task.progress_text = "密码框请您本人手动输入密码，完成后告诉我“继续”"[:160]
    with contextlib.suppress(Exception):
        await fs.send_json("say", {"text": "密码需要您本人手动输入，我绝不会代打。输好后请说“继续”。", "task_id": task.task_id})


async def _event_settle(
    view_state: Any,
    clock: SessionClock,
    hint: str,
    *,
    posted_client_t: float | None,
    start_seq: int,
    cancel_event: asyncio.Event,
    interrupted: asyncio.Event,
) -> bool:
    """Lock-free short settle: returns False only if cancelled or screen still thrashing at cap."""
    quiet_s, max_s = SETTLE_WINDOWS_S.get(hint, SETTLE_WINDOWS_S["normal"])
    if max_s <= 0:
        return True
    t0 = time.monotonic()
    while True:
        if cancel_event.is_set() or interrupted.is_set():
            return True
        elapsed = time.monotonic() - t0
        now_ring = clock.now()
        last_change = view_state.ring.last_changed_t
        quiet_for = (now_ring - last_change) if last_change is not None else max_s
        newest = view_state.ring.newest()
        frame_new = False
        if newest is not None:
            if posted_client_t is not None:
                frame_new = float(newest.meta.get("client_ts", 0.0)) > posted_client_t
            else:
                frame_new = newest.seq > start_seq
        # Settle condition met: a newer frame arrived (or short quiet passed) AND quiet window satisfied
        if elapsed >= quiet_s and (frame_new or elapsed >= min(0.08, max_s * 0.5)) and quiet_for >= min(quiet_s, 0.08):
            return True
        if elapsed >= max_s:
            # Cap hit: if screen changed very recently (< quiet_s ago) it is still thrashing
            still_changing = (last_change is not None) and (now_ring - last_change < quiet_s)
            return not still_changing
        await asyncio.sleep(min(0.015, max(0.001, max_s - elapsed)))


async def run_step_batch(
    *,
    task: TaskContext,
    b: FastTaskBrain,
    sink: FastWireSink,
    intake: BatchIntake,
    basis_frame: Any,
    locks: ResourceLocks,
    settle_enabled: bool = True,
    first_item_timeout_s: float = 8.0,
    idle_item_timeout_s: float = 10.0,
) -> BatchSummary:
    """Single consumer executing one step at a time via upstream Brain._dispatch.

    `intake.basis_table` must already be set on `b.table` BEFORE producer ran `_plan`.
    """
    summary = BatchSummary()
    view_session = b.view_session
    view_state = sink.view_state
    clock = b.clock
    fs = view_session.fs
    start_epoch = task.epoch
    start_rev = task.revision
    start_round = task.plan_round_id

    b.table = intake.basis_table
    b._table_for = basis_frame.seq
    b.task = (task.planning_text() if hasattr(task, "planning_text") else task.effective_text()) or task.user_text

    executed_open_in_batch = False

    async def _next_item():
        tmo = first_item_timeout_s if (summary.executed + summary.failed + summary.skipped + summary.denied) == 0 else idle_item_timeout_s
        qget = asyncio.create_task(intake.queue.get())
        cancel_w = asyncio.create_task(task.cancel_event.wait())
        intr_w = asyncio.create_task(b.interrupted.wait())
        try:
            done, _pending = await asyncio.wait({qget, cancel_w, intr_w}, timeout=tmo, return_when=asyncio.FIRST_COMPLETED)
            if qget in done:
                return qget.result(), False
            for w in (qget, cancel_w, intr_w):
                if not w.done():
                    w.cancel()
            for w in (qget, cancel_w, intr_w):
                if w is not qget and w in done:
                    pass
            for w in (qget, cancel_w, intr_w):
                if w.done() and not w.cancelled() and w.exception() is None:
                    pass
            # Await cancelled qget to suppress warnings
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await qget
            return None, True
        finally:
            for w in (qget, cancel_w, intr_w):
                if not w.done():
                    w.cancel()

    try:
        while True:
            if task.cancelled or task.cancel_event.is_set():
                summary.stopped_reason = "cancelled"
                break
            if task.epoch != start_epoch or task.plan_round_id != start_round:
                summary.stopped_reason = "epoch_changed"
                summary.epoch_changed = True
                break

            item, was_cancel = await _next_item()
            if was_cancel or item is None:
                summary.stopped_reason = "timeout_or_interrupt" if not b.interrupted.is_set() else "interrupted"
                if b.interrupted.is_set() and (task.epoch != start_epoch or task.revision != start_rev):
                    summary.epoch_changed = True
                break

            if isinstance(item, EndOfStream):
                summary.stopped_reason = summary.stopped_reason if summary.stopped_reason != "completed" else "completed"
                break

            if isinstance(item, LocalPause):
                if item.plan_round_id != task.plan_round_id or task.epoch != start_epoch:
                    continue
                ms = min(max(0, item.ms), 500)
                elapsed = 0
                while elapsed < ms and not task.cancel_event.is_set() and not b.interrupted.is_set():
                    step = min(50, ms - elapsed)
                    await asyncio.sleep(step / 1000.0)
                    elapsed += step
                task.add_receipt(
                    op_id=f"pause_{item.plan_round_id}_{elapsed}", cmd_id="local_pause", cmd=None,
                    label=f"wait {ms}ms (local)", channel="local", outcome="executed",
                )
                continue

            if isinstance(item, RouteReject):
                is_pw = item.reason.startswith("password_manual_only")
                task.add_receipt(
                    op_id=f"rej_{time.monotonic_ns()}", cmd_id="", cmd=None, label=item.label,
                    channel=item.channel, outcome="not_dispatched", error=item.reason,
                )
                summary.failed += 1
                task.last_feedback.append(f"{item.label} not run: {item.reason}")
                if is_pw:
                    task.state = "waiting_user"
                    summary.asked_user = True
                    await _notify_password_user(task, fs)
                    await _drain_remaining(intake, task, "skipped: password input requires user")
                    summary.stopped_reason = "password_manual_only"
                    break
                # Non-dispatchable step: skip dependent blind steps after it (spec §8.4)
                summary.skipped += await _drain_remaining(intake, task, f"skipped: prior step not dispatched ({item.reason[:40]})")
                summary.stopped_reason = "prior_step_rejected"
                break

            if not isinstance(item, StepItem):
                continue

            # Fence / staleness checks
            if (
                item.settled
                or item.plan_round_id != task.plan_round_id
                or item.epoch != task.epoch
                or task.cancelled
                or b._stopping()
            ):
                item.settled = True
                if item.assessment is not None and not item.assessment.done():
                    item.assessment.cancel()
                task.add_receipt(
                    op_id=item.op_id, cmd_id="", cmd=item.cmd, label=item.label, channel=item.route.channel,
                    outcome="skipped", error="skipped: stale epoch/round or cancelled",
                )
                summary.skipped += 1
                continue

            cmd = item.cmd
            route_res = item.route

            # `open` dedupe (10s same target)
            if cmd.verb == "open":
                tname = str(cmd.args.get("text", "")).strip().lower()
                last_open = task.committed_open_targets.get(tname)
                if last_open is not None and (time.monotonic() - last_open) < 10.0:
                    item.settled = True
                    if item.assessment is not None and not item.assessment.done():
                        item.assessment.cancel()
                    task.add_receipt(
                        op_id=item.op_id, cmd_id="", cmd=cmd, label=item.label + " (already opened)",
                        channel=route_res.channel, outcome="already_satisfied",
                    )
                    summary.executed += 1
                    continue

            # After open leave_out: force skip subsequent mutating blind steps until model sees new frame
            if executed_open_in_batch and (cmd.verb in ("click", "double", "type", "press", "drag", "el_press", "el_type")):
                item.settled = True
                if item.assessment is not None and not item.assessment.done():
                    item.assessment.cancel()
                task.add_receipt(
                    op_id=item.op_id, cmd_id="", cmd=cmd, label=item.label, channel=route_res.channel,
                    outcome="skipped", error="leave_out: after open, look first",
                )
                summary.skipped += 1
                continue

            # Orderly context setup (single consumer per task -> no interleaving on these fields)
            b.cfg.background = route_res.effective_mode == "background"
            b.cfg.private_drive = False
            view_session.mode = route_res.mode_label
            view_session.current_route = route_res
            sink.route_ctx = route_res
            sink.pending_op_id = item.op_id

            cid = view_session.cmd_id  # allocated in producer? Allocate here strictly once per step:
            serial, cid = view_session.next_cmd()
            b.gate.s.cmd_id = cid  # same object (view_session); explicit clarity

            # Preview overlay (draw-only, never input)
            started_data: dict[str, Any] = {
                "cmd_id": cid,
                "task_id": task.task_id,
                "view_key": view_session.view_key,
                "frame_seq": int(basis_frame.seq),
            }
            if "x" in cmd.args and "y" in cmd.args and isinstance(cmd.args["x"], (int, float)):
                started_data["target"] = {
                    "x": float(cmd.args["x"]),
                    "y": float(cmd.args["y"]),
                    "display": int(basis_frame.meta.get("display_id", 1)) if basis_frame.meta else 1,
                }
            with contextlib.suppress(Exception):
                await view_session.emit("computer.safety.started", **started_data)
                view_session.previews_opened.add(cid)

            held_before = set(b.gate.held)
            typed_before = (b.gate.typed_line, b.gate.typed_overflow)
            t_now = clock.now()
            timing = ActionTiming(
                turn=b._turn_no,
                index=cmd.index,
                command=cmd.raw,
                frame_t=basis_frame.t,
                request_t=basis_frame.t,
                line_start_t=item.line_start_t,
                line_done_t=t_now,
            )

            send_cmd = as_sent(cmd, front=None)
            item.settled = True
            sink.last_step_record = None  # ensure stale previous step record is never misread
            task.active_foreground = (route_res.channel == "foreground" and route_res.mode_label != "dry-run")
            try:
                await Brain._dispatch(b, send_cmd, timing, basis_frame, item.assessment, item.plan)
            except asyncio.CancelledError:
                # Upstream _dispatch may propagate cancellation from our task cancellation
                if item.assessment is not None and not item.assessment.done():
                    item.assessment.cancel()
                raise
            except Exception as exc:
                sink.last_step_record = sink.last_step_record or None
                err = f"dispatch_exception: {type(exc).__name__}"
                task.add_receipt(
                    op_id=item.op_id, cmd_id=cid, cmd=cmd, label=item.label, channel=route_res.channel,
                    outcome="not_dispatched", error=err,
                )
                task.last_feedback.append(f"{item.label} failed: {err}")
                b._restore_gate(held_before, typed_before)
                await _drain_remaining(intake, task, "skipped: dispatch exception")
                summary.failed += 1
                summary.stopped_reason = "dispatch_exception"
                break
            finally:
                task.active_foreground = False
                if cid in task.previews_opened:
                    with contextlib.suppress(Exception):
                        await view_session.emit(
                            "computer.safety.finished",
                            cmd_id=cid,
                            outcome="block",
                            withdrawn=True,
                            reason="not finalized",
                        )

            rec = sink.last_step_record
            verdict_action = timing.extra.get("verdict")
            soft = bool(timing.extra.get("soft"))

            # Handle password_manual_only from client BEFORE generic not_dispatched handling
            rec_err = (rec.error or "") if rec is not None else ""
            if (rec is not None and rec.outcome == "not_dispatched" and rec_err.startswith("password_manual_only")) or (
                verdict_action == "deny" and "password_manual_only" in str(timing.extra.get("error", ""))
            ):
                b._restore_gate(held_before, typed_before)
                b.gate.typed_line = ""
                b.gate.typed_overflow = False
                task.add_receipt(
                    op_id=item.op_id, cmd_id=cid, cmd=cmd, label=item.label, channel=route_res.channel,
                    outcome="not_dispatched", error="password_manual_only: user must type password manually",
                )
                task.last_feedback.append("password_manual_only: ask user to type password and say continue")
                task.state = "waiting_user"
                summary.failed += 1
                summary.asked_user = True
                await _notify_password_user(task, fs)
                await _drain_remaining(intake, task, "skipped: password input requires user")
                summary.stopped_reason = "password_manual_only"
                break

            if verdict_action == "deny" or (rec is None and timing.extra.get("verdict") == "deny"):
                task.add_receipt(
                    op_id=item.op_id, cmd_id=cid, cmd=send_cmd, label=item.label, channel=route_res.channel,
                    outcome="denied" if not soft else "skipped",
                    error=str(timing.extra.get("error") or "denied by safety gate"),
                )
                if soft:
                    summary.skipped += 1
                    continue
                summary.denied += 1
                task.last_feedback.append(f"{item.label} was denied by safety gate")
                await _drain_remaining(intake, task, "skipped: prior step denied")
                summary.stopped_reason = "denied"
                break

            if rec is None:
                # Early pre-gate return (refuses / repeat skip / interrupted stop)
                if timing.extra.get("skipped") == "interrupted" or b._stopping():
                    task.add_receipt(
                        op_id=item.op_id, cmd_id=cid, cmd=send_cmd, label=item.label, channel=route_res.channel,
                        outcome="skipped", error="skipped: interrupted",
                    )
                    summary.skipped += 1
                    await _drain_remaining(intake, task, "skipped: interrupted")
                    summary.stopped_reason = "interrupted"
                    break
                task.add_receipt(
                    op_id=item.op_id, cmd_id=cid, cmd=send_cmd, label=item.label, channel=route_res.channel,
                    outcome="not_dispatched", error="refused by brain rules",
                )
                summary.failed += 1
                task.last_feedback.append(f"{item.label} refused by brain rules")
                await _drain_remaining(intake, task, "skipped: prior line refused by brain")
                summary.stopped_reason = "refused"
                break

            # Local or remote executed with record
            if rec.outcome in ("executed", "already_satisfied") and verdict_action != "deny":
                task.add_receipt(
                    op_id=item.op_id, cmd_id=cid, cmd=send_cmd, label=item.label, channel=route_res.channel,
                    outcome=rec.outcome, typed_chars=rec.typed_chars,
                )
                summary.executed += 1
                if cmd.verb == "done" or b._done_summary:
                    cur_pt = (task.planning_text() if hasattr(task, "planning_text") else task.effective_text()).strip()
                    planned_pt = (intake.planned_user_text or task.planned_against_text or "").strip()
                    speech_still_open = bool(task.provisional_active and not task.last_utterance_final)
                    target_shifted = bool(planned_pt and cur_pt != planned_pt)
                    if speech_still_open or target_shifted:
                        # Never finish task prematurely while user is still speaking or said more than planner saw!
                        b._done_summary = ""
                        task.progress_text = "已先做当前步骤，继续听你说完剩余要求"[:80]
                        await _drain_remaining(intake, task, "held: speech still in progress")
                        summary.stopped_reason = "partial_batch_complete"
                        break
                    task.state = "done"
                    task.progress_text = (b._done_summary or str(cmd.args.get("text", "")) or "已完成")[:160]
                    summary.task_done = True
                    await _drain_remaining(intake, task, "skipped: task done")
                    summary.stopped_reason = "done"
                    break
                # finish() appends one EndOfStream sentinel to a closed queue.
                if cmd.verb == "say" and intake.closed and intake.queue.qsize() <= 1:
                    task.state = "waiting_user"
                    task.progress_text = str(cmd.args.get("text", ""))[:160]
                    summary.asked_user = True
                    summary.stopped_reason = "waiting_user"
                    break
                if cmd.verb == "open" and rec.outcome == "executed":
                    executed_open_in_batch = True

                if settle_enabled and route_res.settle_hint != "none" and route_res.local_kind == "" and cmd.verb not in draw.ALL_DRAW_VERBS:
                    ok_screen = await _event_settle(
                        view_state,
                        clock,
                        route_res.settle_hint,
                        posted_client_t=rec.at,
                        start_seq=basis_frame.seq,
                        cancel_event=task.cancel_event,
                        interrupted=b.interrupted,
                    )
                    if not ok_screen and (not intake.queue.empty() or not intake.closed):
                        await _drain_remaining(intake, task, "skipped: screen still changing")
                        summary.stopped_reason = "screen_changing"
                        break
                continue

            if rec.outcome == "not_dispatched":
                b._restore_gate(held_before, typed_before)
                task.add_receipt(
                    op_id=item.op_id, cmd_id=cid, cmd=send_cmd, label=item.label, channel=route_res.channel,
                    outcome="not_dispatched", error=rec.error or "not_dispatched",
                )
                summary.failed += 1
                task.last_feedback.append(f"{item.label} failed: {rec.error}")
                await _drain_remaining(intake, task, "skipped: prior step not dispatched")
                summary.stopped_reason = "not_dispatched"
                break

            # partial / uncertain
            b._restore_gate(held_before, typed_before)
            b.gate.typed_line = ""
            b.gate.typed_overflow = False
            b._focus = None
            # Best-effort cancel/release for in-flight client work (does not bump epoch)
            with contextlib.suppress(Exception):
                await fs.send_json("computer.input.cancel", {
                    "cancel_scope": "task", "task_id": task.task_id, "min_valid_epoch": 0,
                })
            task.add_receipt(
                op_id=item.op_id, cmd_id=cid, cmd=send_cmd, label=item.label, channel=route_res.channel,
                outcome=rec.outcome, typed_chars=rec.typed_chars,
                error=rec.error or rec.outcome,
            )
            summary.failed += 1
            task.last_feedback.append(
                f"{item.label}: {rec.outcome} (typed_chars={rec.typed_chars}); observe new screen before retrying"
            )
            await _drain_remaining(intake, task, f"not executed due to {rec.outcome} prior step")
            summary.stopped_reason = rec.outcome
            break
    finally:
        # Cancel any dangling pre-computed assessments in queue (no receipt if not settled yet)
        await _drain_remaining(intake, task, "skipped: microbatch ended")
        if task.epoch != start_epoch or task.revision != start_rev or task.plan_round_id != start_round:
            summary.epoch_changed = True
        if summary.stopped_reason == "completed" and not summary.task_done:
            # Nothing left from producer; check what remains: if task did NOT say done and did not wait on user
            if task.state not in ("waiting_user", "done", "cancelled", "paused"):
                # Ready for coordinator's next autonomous turn with fresh screenshot
                pass

    task.last_brain = b
    return summary
