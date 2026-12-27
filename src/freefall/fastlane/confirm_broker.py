"""ConfirmBroker: trusted cross-session confirmation, one-time hashed tickets, withdrawal."""
from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass
from typing import Any

from freefall.commands import ELEMENT_REF_VERBS, Command

from .protocol import cmd_sha256
from .state import TaskContext, redact_line_for_log

CONFIRM_TICKET_TTL_S = 35.0


@dataclass
class PendingUserConfirm:
    confirm_id: str
    origin_session: Any  # UI session (where confirm.request was sent)
    exec_session: Any  # target machine session
    future: asyncio.Future
    cmd_id: str
    cmd_sha256: str
    cmd_line: str
    task_id: int
    epoch: int
    revision: int
    view_key: int
    channel: str
    element_table: str
    element_n: int
    approved: bool = False


@dataclass
class ApprovedConfirm:
    confirm_id: str
    cmd_id: str
    task_id: int
    cmd_sha256: str
    cmd_line: str
    epoch: int
    revision: int
    view_key: int
    channel: str
    expire_t: float


class ConfirmBroker:
    def __init__(self, hub: Any) -> None:
        self.hub = hub
        self.user_pending: dict[str, PendingUserConfirm] = {}
        self.approved_tokens: dict[str, ApprovedConfirm] = {}
        self.rejected_foreign_replies = 0
        # Optional test override: callable(task, exec_session) -> ui_session | None
        self.ui_selector: Any = None

    def select_ui_session(self, task: TaskContext, exec_session: Any) -> Any | None:
        if self.ui_selector is not None:
            return self.ui_selector(task, exec_session)
        ui = self.hub.find_app_ui_session()
        if ui is not None and not ui.closed:
            return ui
        if "trusted_confirm" in exec_session.capabilities and not exec_session.closed:
            return exec_session
        return None

    async def request_confirmation(self, task: TaskContext, view_session: Any, cmd: Command, verdict: Any) -> bool:
        exec_session = task.session
        ui_session = self.select_ui_session(task, exec_session)
        if ui_session is None or ui_session.closed:
            return False

        channel = view_session.current_route.channel if view_session.current_route else "foreground"
        if channel not in ("foreground", "uia", "window_msg"):
            channel = "foreground"
        cmd_id = view_session.cmd_id
        cmd_line = cmd.raw
        if not cmd_line or len(cmd_line) > 512:
            return False
        task_id = task.task_id
        epoch = task.epoch
        revision = task.revision
        view_key = view_session.view_key

        if cmd.verb in ELEMENT_REF_VERBS:
            element_table = cmd.args.get("table") or ""
            element_n = int(cmd.args.get("el") or 0)
        else:
            element_table = ""
            element_n = 0

        c_hash = cmd_sha256(channel, cmd_line, task_id, epoch, revision, view_key, element_table, element_n)
        confirm_id = uuid.uuid4().hex

        # 1) Register one-time quiet-window ticket on the EXECUTION machine
        ready = await exec_session.request_pend(
            "cready:" + confirm_id,
            "fl.confirm.begin",
            1.0,
            {
                "confirm_id": confirm_id,
                "task_id": task_id,
                "epoch": epoch,
                "revision": revision,
                "cmd_sha256": c_hash,
                "timeout_s": int(CONFIRM_TICKET_TTL_S),
            },
        )
        if not ready or ready.get("registered") is not True:
            return False

        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        entry = PendingUserConfirm(
            confirm_id=confirm_id,
            origin_session=ui_session,
            exec_session=exec_session,
            future=fut,
            cmd_id=cmd_id,
            cmd_sha256=c_hash,
            cmd_line=cmd_line,
            task_id=task_id,
            epoch=epoch,
            revision=revision,
            view_key=view_key,
            channel=channel,
            element_table=element_table,
            element_n=element_n,
        )
        self.user_pending[confirm_id] = entry

        countdown_s = 5  # exact 5-second cursor ring countdown
        summary_label = redact_line_for_log(cmd)
        summary = f"{summary_label} ({getattr(verdict, 'reason', 'risk')})"[:590] or "敏感操作需要确认"
        risk_reason = str(getattr(verdict, "reason", ""))[:290]
        req_data = {
            "confirm_id": confirm_id,
            "cmd_id": cmd_id,
            "task_id": task_id,
            "epoch": epoch,
            "revision": revision,
            "view_key": view_key,
            "channel": channel,
            "element_table": element_table,
            "element_n": element_n,
            "cmd_line": cmd_line,
            "target_label": "本机" if task.target_id == "local" else f"[目标: {task.target_id}]"[:120],
            "summary": summary,
            "payload_sha256": c_hash,
            "risk_reason": risk_reason,
            "countdown_s": countdown_s,
        }
        try:
            await ui_session.send_json("confirm.request", req_data)
        except Exception:
            await self.withdraw(confirm_id, "send_failed")
            return False

        def _abort_cb() -> None:
            loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self.withdraw(confirm_id, "aborted")))

        task.active_aborts.add(_abort_cb)
        try:
            async with asyncio.timeout(float(countdown_s)):
                await fut
        except (asyncio.TimeoutError, TimeoutError):
            await self.withdraw(confirm_id, "timeout")
            return False
        finally:
            task.active_aborts.discard(_abort_cb)

        # Remove from user_pending if abort path didn't already pop it
        self.user_pending.pop(confirm_id, None)
        if not entry.approved:
            return False
        if task.epoch != epoch or task.revision != revision or task.cancelled:
            # Revoke the ticket on the execution machine because epoch changed
            try:
                await exec_session.send_json(
                    "computer.input.cancel",
                    {
                        "cancel_scope": "cmd",
                        "cmd_ids": [cmd_id],
                        "min_valid_epoch": 0,
                        "confirm_ids": [confirm_id],
                    },
                )
            except Exception:
                pass
            return False

        self.approved_tokens[cmd_id] = ApprovedConfirm(
            confirm_id=confirm_id,
            cmd_id=cmd_id,
            task_id=task_id,
            cmd_sha256=c_hash,
            cmd_line=cmd_line,
            epoch=epoch,
            revision=revision,
            view_key=view_key,
            channel=channel,
            expire_t=time.monotonic() + min(30.0, float(countdown_s) + 5.0),
        )
        return True

    async def handle_confirm_reply(self, session: Any, data: dict) -> bool:
        cid = data.get("confirm_id")
        if not isinstance(cid, str):
            return False
        entry = self.user_pending.get(cid)
        if entry is None:
            return False  # stale / already withdrawn -> idempotent ignore
        if entry.origin_session is not session:
            # Forged reply from a session that never got this confirm.request: NEVER pop real entry
            self.rejected_foreign_replies += 1
            return False
        self.user_pending.pop(cid, None)
        entry.approved = bool(data.get("approved") is True)
        if not entry.future.done():
            entry.future.set_result(entry.approved)
        return True

    async def withdraw(self, confirm_id: str, reason: str = "cancelled") -> None:
        entry = self.user_pending.pop(confirm_id, None)
        for k in [k for k, tok in self.approved_tokens.items() if tok.confirm_id == confirm_id]:
            self.approved_tokens.pop(k, None)
        if entry is None:
            return
        if not entry.origin_session.closed:
            try:
                await entry.origin_session.send_json("confirm.withdraw", {"confirm_id": confirm_id, "reason": reason[:180]})
            except Exception:
                pass
        # Also tell execution machine to invalidate the ticket
        if entry.exec_session is not entry.origin_session and not entry.exec_session.closed:
            try:
                await entry.exec_session.send_json(
                    "computer.input.cancel",
                    {
                        "cancel_scope": "cmd",
                        "cmd_ids": [entry.cmd_id],
                        "min_valid_epoch": 0,
                        "confirm_ids": [confirm_id],
                    },
                )
            except Exception:
                pass
        if not entry.future.done():
            entry.future.set_result(False)

    def withdraw_for_task(self, task_id: int) -> None:
        cids = [cid for cid, e in self.user_pending.items() if e.task_id == task_id]
        for cid in cids:
            asyncio.ensure_future(self.withdraw(cid, "task_withdraw"))
        for k in [k for k, tok in self.approved_tokens.items() if tok.task_id == task_id]:
            self.approved_tokens.pop(k, None)

    def withdraw_for_session(self, session: Any) -> None:
        cids = [
            cid
            for cid, e in self.user_pending.items()
            if e.origin_session is session or e.exec_session is session
        ]
        for cid in cids:
            asyncio.ensure_future(self.withdraw(cid, "session_closed"))

    def consume_approved(self, cmd_id: str, epoch: int, revision: int) -> ApprovedConfirm | None:
        tok = self.approved_tokens.pop(cmd_id, None)
        if tok is None:
            return None
        if tok.epoch != epoch or tok.revision != revision or time.monotonic() > tok.expire_t:
            return None
        return tok

    def on_session_closed(self, session: Any) -> None:
        for cid, entry in list(self.user_pending.items()):
            if entry.origin_session is session or entry.exec_session is session:
                self.user_pending.pop(cid, None)
                if not entry.future.done():
                    entry.future.set_result(False)
