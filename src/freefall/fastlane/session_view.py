"""SessionView: per-task `s` facade given to WireGate / FastGate / FastWireSink."""
from __future__ import annotations

from typing import Any

from .route import RouteResult
from .state import TaskContext


class SessionView:
    def __init__(self, task: TaskContext, fast_session: Any, view_key: int) -> None:
        self.task = task
        self.fs = fast_session
        self.view_key = view_key
        self.task_id = task.task_id
        self.cfg = fast_session.cfg  # server Config (risk_* fields)
        self.clock = fast_session.clock
        base_mode = fast_session.mode_ceiling
        self.mode = base_mode if base_mode in ("dry-run", "background", "drive") else "dry-run"
        self.platform = "windows"
        self.capabilities = fast_session.capabilities
        self.local = False
        self.private_capture = False
        self.confirmations = bool(getattr(fast_session.cfg, "confirmations", True))
        self.target_app: str | None = None

        self.held = task.held_ref  # persistent set shared with gate.held
        self.typed_line = task.typed_line_ref  # TypedLine instance (NOT str)

        self.focus_moved_t: float = 0.0
        self.focus_moved_serial: int = 0
        self.last_sent_serial: int = 0
        self.serial: int = 0
        self.cmd_id: str = ""
        self.sent_cmd_id: str = ""

        self.current_route: RouteResult | None = None
        self.previews_opened = task.previews_opened

    @property
    def state(self) -> dict:
        return self.fs.state

    @property
    def state_t(self) -> float:
        return self.fs.state_t

    def next_cmd(self) -> tuple[int, str]:
        serial, cid = self.fs.next_cmd_id()
        self.serial = serial
        self.cmd_id = cid
        return serial, cid

    async def emit(self, kind: str, **data: Any) -> None:
        clean = {k: v for k, v in data.items() if v is not None}
        if kind == "computer.safety.finished":
            cid = clean.get("cmd_id")
            if isinstance(cid, str):
                self.previews_opened.discard(cid)
            clean.setdefault("task_id", self.task_id)
            clean.setdefault("view_key", self.view_key)
        elif kind in ("computer.safety.started", "say", "say.partial", "ink.draw", "clock.report"):
            clean.setdefault("task_id", self.task_id)
        await self.fs.send_json(kind, clean)

    async def request(self, key: str, kind: str, timeout: float, **data: Any) -> dict | None:
        return await self.fs.request_pend(key, kind, timeout, data)

    async def label(self, value: str) -> None:
        self.task.progress_text = str(value)[:160]
        coord = self.fs.coordinator
        if coord is not None and hasattr(coord, "publish_task_update"):
            await coord.publish_task_update(self.task, force=False)

    def frame_hold(self, frame: Any = None) -> str | None:
        if self.fs.frames_held is not None:
            return self.fs.frames_held[0]
        return None

    def validate_mode(self, m: str) -> None:
        if m == "drive" and self.fs.mode_ceiling not in ("drive",):
            raise ValueError(f"mode {m} exceeds session ceiling {self.fs.mode_ceiling}")
