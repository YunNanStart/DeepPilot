"""FastLane task state, append-only commit log and redacted receipt summaries."""
from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from freefall.commands import Command
from freefall.safety.gate import TypedLine
from freefall.tasks import TaskStore


def redact_line_for_log(cmd: Command | str) -> str:
    """Produce a short non-secret label for a Command (never logs `type` text verbatim)."""
    if isinstance(cmd, str):
        # Only for lines already known non-secret; truncate defensively.
        return cmd[:80]
    v = cmd.verb
    if v == "type":
        n = len(cmd.args.get("text", ""))
        return f'type "<{n} chars>"'
    if v == "el_type":
        n = len(cmd.args.get("text", ""))
        return f'type #{cmd.args.get("el")} "<{n} chars>"'
    if v == "open":
        t = str(cmd.args.get("text", ""))[:40]
        return f'open "{t}"'
    if v in ("say", "done", "note"):
        n = len(str(cmd.args.get("text", "")))
        return f"{v} (<{n} chars>)"
    return cmd.raw[:80]


@dataclass
class ReceiptEntry:
    receipt_seq: int
    op_id: str
    cmd_id: str
    label: str
    channel: str
    outcome: str
    typed_chars: int
    error: str | None
    t: float

    def summary_text(self) -> str:
        extra = f", error={self.error[:80]}" if self.error else ""
        tc = f", typed_chars={self.typed_chars}" if self.typed_chars else ""
        return f"#{self.receipt_seq} {self.label} [{self.channel}] -> {self.outcome}{tc}{extra}"


@dataclass
class TaskContext:
    task_id: int
    target_id: str
    user_text: str
    session: Any
    view_key: int = 0
    source: str = "text"
    utterance_id: str = ""
    epoch: int = 1
    revision: int = 1
    plan_round_id: str = field(default_factory=lambda: f"pr_{uuid.uuid4().hex}")
    state: str = "queued"
    pause_kind: str | None = None
    resumable: bool = True
    cancelled: bool = False
    progress_text: str = ""

    original_text: str = ""
    extra_text_inputs: list[str] = field(default_factory=list)
    last_heard_seq: int = 0
    reflex_done_keys: set[str] = field(default_factory=set)
    notes: list[str] = field(default_factory=list)
    last_feedback: list[str] = field(default_factory=list)
    task_store: TaskStore = field(default_factory=TaskStore)
    commit_log: list[ReceiptEntry] = field(default_factory=list)
    _receipt_seq: int = 0
    step_seq_counter: int = 0
    turn_counter: int = 0

    held_ref: set[str] = field(default_factory=set)
    typed_line_ref: TypedLine = field(default_factory=TypedLine)
    previews_opened: set[str] = field(default_factory=set)

    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    wake_event: asyncio.Event = field(default_factory=asyncio.Event)
    state_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_utterance_final: bool = True
    provisional_active: bool = False
    l0_queue: Any = field(default_factory=asyncio.Queue)
    l0_only_intent: bool = False
    l0_committed_uid: str = ""
    provisional_shell_uid: str = ""
    l0_standalone_done: bool = False
    active_foreground: bool = False
    ceiling_override: str | None = None
    planned_against_text: str = ""
    stream_open_text: str = ""
    preview_clause: str = ""
    stream_done_canons: set[str] = field(default_factory=set)
    replan_needed: bool = False
    active_aborts: set[Callable[[], None]] = field(default_factory=set)
    active_brain: Any = None
    last_brain: Any = None
    committed_open_targets: dict[str, float] = field(default_factory=dict)
    last_speculative_t: float = 0.0
    last_spec_text: str = ""
    pending_spec_handle: Any = None

    created_t: float = field(default_factory=time.monotonic)
    loop_task: asyncio.Task | None = None
    turns_run: int = 0
    counts_done: int = 0
    counts_skipped: int = 0
    counts_failed: int = 0

    def __post_init__(self) -> None:
        if not self.original_text:
            self.original_text = self.user_text

    def planning_text(self) -> str:
        """Text not yet handled by instant L0 clauses (full remaining intent for L1 planner)."""
        rem = (self.stream_open_text or "").strip()
        return rem if rem else self.effective_text()

    def effective_text(self) -> str:
        base = self.user_text.strip()
        if self.extra_text_inputs:
            extras = "，".join(x.strip() for x in self.extra_text_inputs if x.strip())
            if extras:
                return f"{base}（补充：{extras}）" if base else extras
        return base

    def next_step_serial(self) -> int:
        self.step_seq_counter += 1
        return self.step_seq_counter

    def allocate_turn_no(self) -> int:
        self.turn_counter += 1
        return self.turn_counter

    def add_receipt(
        self,
        *,
        op_id: str,
        cmd_id: str,
        cmd: Command | None,
        label: str | None,
        channel: str,
        outcome: str,
        typed_chars: int = 0,
        error: str | None = None,
        t: float | None = None,
    ) -> ReceiptEntry:
        self._receipt_seq += 1
        lbl = label if label is not None else redact_line_for_log(cmd if cmd is not None else "")
        # Hard safety: never put password-looking raw strings into receipts
        if error and ("password_manual_only" in error):
            error_clean = "password_manual_only: user must type password manually"
        else:
            error_clean = (error[:180] if error else None)
        entry = ReceiptEntry(
            receipt_seq=self._receipt_seq,
            op_id=op_id,
            cmd_id=cmd_id,
            label=lbl,
            channel=channel,
            outcome=outcome,
            typed_chars=typed_chars,
            error=error_clean,
            t=time.monotonic() if t is None else t,
        )
        self.commit_log.append(entry)
        if len(self.commit_log) > 2000:
            del self.commit_log[:1000]
        if outcome in ("executed", "already_satisfied"):
            self.counts_done += 1
        elif outcome == "not_dispatched":
            self.counts_failed += 1
        else:
            self.counts_skipped += 1
        return entry

    def recent_summaries(self, last: int = 8) -> list[str]:
        return [e.summary_text() for e in self.commit_log[-last:]]

    def is_terminal(self) -> bool:
        return self.cancelled or self.state in ("done", "cancelled", "failed")

    def title_label(self) -> str:
        t = " ".join(self.user_text.split())[:60] or "桌面任务"
        return t
