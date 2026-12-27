"""FastCoordinator: task state machine, L0/L1 scheduling, local revise, locks & ActuationBroker."""
from __future__ import annotations

import asyncio
import contextlib
import re
import logging
import os
import time
import uuid
from collections import OrderedDict
from typing import Any

try:
    import msvcrt
except ImportError:
    msvcrt = None
try:
    import fcntl
except ImportError:
    fcntl = None

from freefall import draw
from freefall.commands import parse_line
from freefall.safety.acting import AgentActing, lock_path, _try_lock
from freefall.fastlane.budget import BudgetLedger
from freefall.fastlane.ear import (
    EarEvent, EarGate, chars_len_cn_aware, classify_control, clean_revise_instruction, is_revise_text,
)
from freefall.fastlane.instant_zh import match_instant, normalize_spoken_commands
from freefall.fastlane.locks import ResourceLocks
from freefall.fastlane.route import route
from freefall.fastlane.planner_http import LinePlanner, produce_planner_into_intake
from freefall.fastlane.reflex import _owner, process_table, target_still_matches, try_reflex
from freefall.fastlane.safety import FastGate
from freefall.fastlane.session_view import SessionView
from freefall.fastlane.state import TaskContext
from freefall.fastlane.task_brain import BatchIntake, FastTaskBrain, FastWireSink, build_ink_draw_payload, run_step_batch

logger = logging.getLogger("freefall.fastlane.coordinator")

_MODE_ORDER = {"guide": 0, "dry-run": 1, "background": 2, "drive": 3}


def _min_ceiling(a: str, b: str | None) -> str:
    if not b or b not in _MODE_ORDER:
        return a
    return a if _MODE_ORDER.get(a, 1) <= _MODE_ORDER.get(b, 1) else b


class ActuationBroker:
    """Shares upstream acting.lock file lock so external `freefall run` never fights FastLane (#63)."""

    def __init__(self) -> None:
        self._fd: int | None = None
        self._holders = 0

    def acquire(self) -> bool:
        """Non-blocking acquire for local desktop; returns False if another agent holds it."""
        if self._fd is not None and self._holders > 0:
            self._holders += 1
            return True
        path = lock_path()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
        if not _try_lock(fd):
            os.close(fd)
            return False
        self._fd = fd
        self._holders = 1
        return True

    def release(self) -> None:
        if self._fd is None:
            return
        self._holders -= 1
        if self._holders > 0:
            return
        fd = self._fd
        self._fd = None
        try:
            if msvcrt is not None:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            elif fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            os.close(fd)


class FastCoordinator:
    def __init__(self, hub: Any, start_asr: bool = False) -> None:
        self.hub = hub
        self.cfg = hub.fl_cfg
        self.locks = ResourceLocks()
        self.budget = BudgetLedger(self.cfg)
        self.planner = LinePlanner(self.cfg, self.budget)
        self.ear_gate = EarGate()
        self.actuation = ActuationBroker()
        self.tasks: dict[int, TaskContext] = {}
        self.utterance_map: dict[str, int] = {}
        self._nack_keys: OrderedDict[tuple, float] = OrderedDict()
        self._sv: dict[int, SessionView] = {}
        self._gates: dict[int, FastGate] = {}
        self._debounce_tasks: dict[str, asyncio.Task] = {}
        self._stream_spec_tasks: dict[str, asyncio.Task] = {}
        self._stable_partials: dict[int, asyncio.TimerHandle] = {}
        self._uid_done_canons: dict[str, set[str]] = {}
        self._progress_throttle: dict[int, float] = {}
        self.asr: Any = None
        self._asr_ready = False
        self.event_log: list[dict] = []  # redacted operational events for verification/doctor
        self.loop = asyncio.get_event_loop()
        self._tts_busy_until = 0.0
        if start_asr:
            asyncio.ensure_future(self.start_asr())

    # ------------------------------------------------------------------ events & logging
    def _record_event(self, event_type: str, **fields) -> None:
        self.event_log.append({"type": event_type, "t": time.monotonic(), **fields})
        if len(self.event_log) > 3000:
            del self.event_log[:1000]

    def _view_for_task(self, task: TaskContext) -> Any:
        vs = task.session.views.get(task.view_key)
        if vs is None:
            vs = task.session.views.get(0)
        return vs

    def _sv_for_task(self, task: TaskContext) -> SessionView:
        sv = self._sv.get(task.task_id)
        if sv is None or sv.fs is not task.session or sv.view_key != task.view_key:
            sv = SessionView(task, task.session, task.view_key)
            self._sv[task.task_id] = sv
            self._gates[task.task_id] = FastGate(sv, decider=None, confirm_broker=self.hub.confirm_broker)
        else:
            sv.fs = task.session
        return sv

    def _gate_for_task(self, task: TaskContext) -> FastGate:
        self._sv_for_task(task)
        return self._gates[task.task_id]

    def _task_ceiling(self, task: TaskContext) -> str:
        return _min_ceiling(task.session.mode_ceiling, task.ceiling_override)

    # ------------------------------------------------------------------ ASR wiring
    async def start_asr(self) -> None:
        if self._asr_ready:
            return
        from .asr_local import LocalASR

        loop = asyncio.get_running_loop()
        self.loop = loop

        def _build():
            return LocalASR(self.cfg, on_event=self._ear_event_from_thread, loop=loop, auto_start_thread=False)

        self.asr = await asyncio.to_thread(_build)
        self.asr.loop = loop
        self.asr.on_event = self._ear_event_from_thread
        self.asr.start()
        self.hub.asr = self.asr
        self._asr_ready = True
        self._record_event("asr_started")

    def _ear_event_from_thread(self, ev: EarEvent) -> None:
        # Called on event loop thread via loop.call_soon_threadsafe (or direct in tests)
        try:
            asyncio.get_running_loop()
            asyncio.ensure_future(self.handle_ear_event(ev))
        except RuntimeError:
            if self.loop and self.loop.is_running():
                asyncio.run_coroutine_threadsafe(self.handle_ear_event(ev), self.loop)

    async def on_ptt_start(self, session: Any, data: dict) -> None:
        uid = data["utterance_id"]
        if self.asr is not None:
            self.asr.pause_target(session.target_id, False)
            self.asr.begin_ptt(session.target_id, uid)
        self._record_event("ptt_start", utterance_id=uid)

    async def on_ptt_end(self, session: Any, data: dict) -> None:
        uid = data["utterance_id"]
        if self.asr is not None:
            self.asr.flush_ptt(session.target_id, uid)
        self._record_event("ptt_end", utterance_id=uid)

    async def stop(self) -> None:
        for timer in self._stable_partials.values():
            timer.cancel()
        for t in self._stream_spec_tasks.values():
            t.cancel()
        for t in self._debounce_tasks.values():
            t.cancel()
        for task in self.tasks.values():
            task.cancelled = True
            task.cancel_event.set()
            task.wake_event.set()
            for cb in list(task.active_aborts):
                with contextlib.suppress(Exception):
                    cb()
            if task.loop_task is not None and not task.loop_task.done():
                task.loop_task.cancel()
        if self.asr is not None:
            with contextlib.suppress(Exception):
                self.asr.stop()
        with contextlib.suppress(Exception):
            await self.planner.aclose()
        self.actuation.release()

    # ------------------------------------------------------------------ task publish
    async def publish_task_update(self, task: TaskContext, force: bool = True) -> None:
        now = time.monotonic()
        last = self._progress_throttle.get(task.task_id, 0.0)
        if not force and (now - last) < 0.5:
            return
        self._progress_throttle[task.task_id] = now
        state = task.state if task.state in ("queued", "planning", "executing", "waiting_screen", "waiting_user", "paused", "done", "cancelled", "failed") else "executing"
        data = {
            "task_id": task.task_id,
            "target_id": task.target_id[:80],
            "title": task.title_label()[:120] or "任务",
            "state": state,
            "progress_text": (task.progress_text or state)[:160],
            "counts": {"done": task.counts_done, "skipped": task.counts_skipped, "failed": task.counts_failed},
            "resource_label": ("前台" if task.active_foreground else "后台")[:80],
        }
        if task.pause_kind in ("user_takeover", "pause", "escape", "confirm_unavailable"):
            data["pause_kind"] = task.pause_kind
        self._record_event("task_state", task_id=task.task_id, state=state, progress=data["progress_text"][:60])
        if not task.session.closed:
            with contextlib.suppress(Exception):
                await task.session.send_json("task.updated", data)

    # ------------------------------------------------------------------ input entry points
    async def on_task_submit(self, session: Any, data: dict) -> None:
        request_id = data["request_id"]
        text = data["text"]
        view_key = int(data.get("view_key") or 0)
        mode_override = data.get("mode")
        task, merged = await self.submit_user_input(
            session,
            text,
            source="text",
            utterance_id=f"text:{request_id}",
            view_key=view_key,
            is_final=True,
            mode_override=mode_override,
        )
        if task is not None:
            await session.send_json("fl.task.accepted", {
                "request_id": request_id,
                "task_ids": [task.task_id],
                "merged_into_existing": bool(merged),
            })
        else:
            await session.send_json("fl.task.accepted", {
                "request_id": request_id,
                "task_ids": [t for t in self.tasks if self.tasks[t].target_id == session.target_id][-1:] or [1],
                "merged_into_existing": True,
            })

    def _target_tasks(self, target_id: str) -> list[TaskContext]:
        return [t for t in self.tasks.values() if t.target_id == target_id]

    def _pick_active(self, target_id: str, non_paused_only: bool = False) -> TaskContext | None:
        cands = [
            t for t in self._target_tasks(target_id)
            if not t.cancelled and not t.is_terminal() and not t.provisional_shell_uid and (not non_paused_only or (t.state != "paused" and t.state != "waiting_user"))
        ]
        if not cands:
            return None
        return max(cands, key=lambda t: t.created_t)

    async def submit_user_input(
        self,
        session: Any,
        text: str,
        *,
        source: str,
        utterance_id: str,
        view_key: int = 0,
        is_final: bool = True,
        last_change_t: float | None = None,
        heard_seq: int = 0,
        force_addressed: bool = False,
        mode_override: str | None = None,
    ) -> tuple[TaskContext | None, bool]:
        text = text.strip()
        if not text:
            return None, False
        now = time.monotonic()
        last_change = now if last_change_t is None else last_change_t
        target_id = session.target_id

        # 1) Strict local control words (cancel/pause work even on partial speech for instant stop!)
        ctrl = classify_control(text)
        if source in ("local_asr", "ptt") and not is_final and not ctrl and re.match(
            r"^(?:请|帮我)?(?:(?:关闭|开启|停止|开始|结束)实(?:时(?:检(?:测)?)?)?$"
            r"|实时检|清[除空](?:所(?:有)?)?标?$|(?:把|将)?(?:框|圈|箭头|标注)(?:改|换|变|放大|缩小)"
            r"|(?:把|将)?刚才(?:的|那(?:个|一(?:个)?)?)?(?:$|框|圈|箭头|标注|文字|字))", text,
        ):
            # The speech entry point consumes completed detector/edit intents.
            # Do not let the unfinished phrase launch an unrelated model turn.
            return None, False
        if ctrl in ("watch_on", "watch_off", "ink_clear"):
            if is_final:
                await self.finish_local_voice(session, utterance_id)
                await session.send_json("ink.draw", {
                    "shape": "clear" if ctrl == "ink_clear" else "watch",
                    "params": {} if ctrl == "ink_clear" else {"enabled": ctrl == "watch_on"},
                    "view_key": view_key,
                })
                if ctrl in ("watch_off", "ink_clear"):
                    from freefall.fastlane.realtime_detect import DETECTOR
                    await DETECTOR.stop_quiet()
                    if ctrl == "ink_clear":
                        from freefall.fastlane.annot_memory import clear_all
                        clear_all()
                self._record_event(ctrl)
            return None, False
        if ctrl == "cancel":
            uid_mapped = self.utterance_map.get(utterance_id)
            t = self.tasks.get(uid_mapped) if uid_mapped and uid_mapped != -1 else self._pick_active(target_id)
            if t is not None:
                await self._cancel_task(t)
            self.utterance_map[utterance_id] = -1
            self._record_event("control_cancel")
            return t, False
        if ctrl == "pause":
            t = self._pick_active(target_id, non_paused_only=True)
            if t is not None:
                await self._pause_task(t, "pause")
            self.utterance_map[utterance_id] = -1
            self._record_event("control_pause")
            return t, False
        if ctrl == "resume":
            paused = [
                t for t in self._target_tasks(target_id)
                if t.state == "paused" and t.resumable and not t.cancelled
            ]
            t = max(paused, key=lambda x: x.created_t) if paused else None
            if t is not None:
                await self._resume_task(t)
            self.utterance_map[utterance_id] = -1
            self._record_event("control_resume")
            return t, True

        # 2) Same utterance continuation (voice partials/finals of one sentence -> ONE task)
        mapped_tid = self.utterance_map.get(utterance_id)
        if mapped_tid == -1 and not is_revise_text(text):
            return None, False
        mapped_task = self.tasks.get(mapped_tid)
        if mapped_task and mapped_task.cancelled:
            return mapped_task, False
        # Stop stale work on the correction marker itself. Only commit its replacement
        # when the corrected phrase closes. Never submit a fragment like "不对，改成".
        correction = re.search(
            r"(?:不对|我是说|我说的是|应该是|不是这个|重新来)[，, ]*(?:改成|改为|换成)?[，, ]*"
            r"|^(?:(?:算了|取消)[，, ]*)?(?:改成|改为|换成)", text,
        )
        if correction and is_revise_text(text):
            active = [t for t in self._target_tasks(target_id) if not t.is_terminal() and t is not mapped_task]
            prior = mapped_task
            if (not prior or (not prior.counts_done and prior.state == "queued" and prior.l0_queue.empty())) and len(active) == 1:
                prior = active[0]
                if mapped_task:
                    await self._cancel_task(mapped_task)
            replacement = text[correction.end():].strip(" ，,。")
            if prior and not prior.cancelled and prior.target_id == target_id:
                if prior.utterance_id != utterance_id:
                    self.utterance_map[prior.utterance_id] = -1
                self.utterance_map[utterance_id] = prior.task_id
                if not is_final or not replacement:
                    if prior.state != "paused" and not prior.is_terminal():
                        await self._pause_task(prior)
                        prior.resumable = False
                    return prior, True
                prior.extra_text_inputs.clear()
                prior.utterance_id = utterance_id
                prior.resumable = True
                await self.revise_task(prior, replacement, reason="spoken_correction")
                return prior, True
            if not is_final or not replacement:
                return None, False
            text = replacement
        if mapped_tid and mapped_tid != -1 and mapped_tid in self.tasks:
            task = self.tasks[mapped_tid]
            if not task.cancelled and source in ("local_asr", "ptt") and not is_revise_text(text):
                # Streaming voice continuation: already-executed L0 clauses stay deduped, new clauses/remaining tail
                # continue executing while user is still speaking (no whole-utterance lockout after first L0!).
                return await self._voice_stream_step(task, text, source, is_final, last_change, is_new=False)
            # If L0 already acted on this utterance's partial and this is a non-revise tail/final, never fire twice!
            if not task.cancelled and task.l0_committed_uid == utterance_id and not is_revise_text(text):
                if is_final:
                    task.last_utterance_final = True
                return task, True

            if not task.cancelled and task.state != "done":
                # Self-correction mid-utterance ("不对，改成..." on a provisional shell that hasn't committed steps):
                # cancel the premature shell and revise the real prior active task instead.
                if is_revise_text(text) and task.provisional_shell_uid == utterance_id and task.counts_done == 0:
                    committed_any = any(r.outcome in ("executed", "already_satisfied") for r in task.commit_log)
                    others = [
                        t for t in self._target_tasks(target_id)
                        if t.task_id != task.task_id and not t.cancelled and not t.is_terminal()
                        and not t.provisional_shell_uid and t.state not in ("cancelled", "failed")
                    ]
                    if not committed_any and others:
                        prior = max(others, key=lambda x: x.created_t)
                        await self._cancel_task(task)
                        self.utterance_map[utterance_id] = prior.task_id
                        prior.extra_text_inputs.clear()
                        await self.revise_task(
                            prior, clean_revise_instruction(text), hard=False, reason="self_correction_in_utterance",
                        )
                        return prior, True

                prev_state = task.state
                task.user_text = text
                task.last_utterance_final = is_final
                task.progress_text = text[:60]

                if is_revise_text(text) and (is_final or (now - last_change) >= 0.10):
                    task.extra_text_inputs.clear()
                    await self.revise_task(task, clean_revise_instruction(text), hard=False, reason="utterance_revise")
                    return task, True

                # Re-attempt L0 on EVERY changed partial/final (grew from "点击保" to "点击保存" -> fire L0 immediately!)
                rr = self._match_l0(task, text, source, is_final, last_change)
                if rr.matched and rr.commands and rr.fp not in task.reflex_done_keys:
                    task.reflex_done_keys.add(rr.fp)
                    await self._promote_to_l0(task, rr.commands, utterance_id, note=rr.note)
                    return task, True

                if not is_final:
                    task.provisional_active = True
                    if prev_state in ("planning", "executing") and not task.l0_only_intent:
                        task.wake_event.set()
                    elif prev_state == "queued":
                        # Still on partial debounce shell -> reschedule debounce with latest partial text
                        self._schedule_partial_debounce(task, utterance_id)
                    return task, True

                # Final utterance not matching L0 -> run L1 with provisional typing released
                task.provisional_active = False
                task.l0_only_intent = False
                if prev_state in ("waiting_user", "paused", "queued"):
                    task.state = "queued"
                    task.pause_kind = None
                task.wake_event.set()
                self._ensure_supervisor(task)
                await self.publish_task_update(task, force=True)
                return task, True

        # 3) Merge into unique waiting task (answer to question / password done / "13寸" / "继续" while waiting_user)
        waiting = [t for t in self._target_tasks(target_id) if t.state == "waiting_user" and not t.cancelled]
        instant = match_instant(text)
        if len(waiting) == 1 and waiting[0].l0_only_intent:
            t = waiting[0]
            if not is_final:
                return t, True
            if self._match_l0(t, text, source, True, last_change).matched:
                self.utterance_map[t.utterance_id] = -1
                t.utterance_id = utterance_id
                self.utterance_map[utterance_id] = t.task_id
                await self.revise_task(t, text, reason="spoken_correction")
                return t, True
            t.l0_only_intent = False
        standalone = bool(instant and instant["kind"] in ("open", "annotate"))
        if len(waiting) == 1 and not standalone:
            t = waiting[0]
            t.extra_text_inputs.append(text)
            t.revision += 1
            t.last_utterance_final = True
            t.provisional_active = False
            t.state = "queued"
            t.wake_event.set()
            self.utterance_map[utterance_id] = t.task_id
            self._record_event("merge_waiting", task_id=t.task_id)
            self._ensure_supervisor(t)
            return t, True

        # 3b) Bare "继续" when nothing is waiting_user: resume unique resumable paused task,
        # NEVER resume or spawn a new task from a cancelled/non-resumable one.
        if text.strip(" ，。,.!！") in ("继续", "继续吧", "接着做"):
            paused_resumable = [
                t for t in self._target_tasks(target_id)
                if t.state == "paused" and t.resumable and not t.cancelled and not t.is_terminal()
            ]
            if not waiting and len(paused_resumable) == 1:
                t = paused_resumable[0]
                await self._resume_task(t)
                self.utterance_map[utterance_id] = t.task_id
                return t, True
            if not waiting:
                self._record_event("bare_continue_ignored")
                return None, False

        # 4) Explicit revision of unique active task
        if is_revise_text(text) or text.startswith(("补充一下", "再加上")):
            active = [t for t in self._target_tasks(target_id) if not t.is_terminal() and not t.provisional_shell_uid and t.state not in ("cancelled", "failed")]
            if len(active) == 1:
                t = active[0]
                if is_revise_text(text):
                    # Authoritative user correction replaces the unfinished intent (commit_log carries done steps)
                    t.extra_text_inputs.clear()
                    await self.revise_task(t, text, hard=False, reason="revision_rule")
                    t.last_feedback.append("用户已改口：以当前最新任务目标为准，结合已完成回执，不要重复已完成步骤或旧意图")
                    t.last_feedback = t.last_feedback[-6:]
                else:
                    # Additive supplement: keep user_text, append extra_text_inputs once (do not pass effective_text back)
                    t.extra_text_inputs.append(text)
                    await self.revise_task(t, "", hard=False, reason="supplement_rule")
                self.utterance_map[utterance_id] = t.task_id
                self._record_event("merge_revise", task_id=t.task_id)
                return t, True

        # 5) New TaskContext
        task = TaskContext(
            task_id=next(self.hub.task_ids),
            target_id=target_id,
            user_text=text,
            session=session,
            view_key=view_key,
            source=source,
            utterance_id=utterance_id,
        )
        task.ceiling_override = mode_override
        task.last_utterance_final = is_final
        self.tasks[task.task_id] = task
        self.utterance_map[utterance_id] = task.task_id
        self._record_event("task_created", task_id=task.task_id, source=source, is_final=is_final)

        if source in ("local_asr", "ptt") or (source == "text" and re.search(r"然后|接着|随后", text)
                                             and not text.startswith(("输入", "写下", "填写"))):
            return await self._voice_stream_step(task, text, source, is_final, last_change, is_new=True)

        # L0 local reflex first (zero LLM!)
        if not is_final and source in ("local_asr", "ptt"):
            task.provisional_shell_uid = utterance_id
            task.provisional_active = True
        handled_l0 = self._attempt_l0_on_task(task, text, source, is_final, last_change)
        if handled_l0:
            task.provisional_shell_uid = ""
            self._ensure_supervisor(task)
            await self.publish_task_update(task, force=True)
            return task, False

        # Partial that didn't immediately fire L0: NEVER start model L1 on a 1-syllable fragment.
        # Keep queued shell and debounce -> retry L0 or speculative L1 (with hold_bare_type).
        if not is_final and source in ("local_asr", "ptt") and chars_len_cn_aware(text) >= 2:
            if self.cfg.speculative_enabled:
                self._schedule_partial_debounce(task, utterance_id)
            task.state = "queued"
            await self.publish_task_update(task, force=True)
            return task, False

        # Full utterance / text / PTT without L0 match -> straight to L1 supervisor
        task.provisional_active = False
        task.state = "queued"
        self._ensure_supervisor(task)
        await self.publish_task_update(task, force=True)
        return task, False

    async def finish_local_voice(self, session: Any, uid: str) -> None:
        """Retire the partial when the final was consumed by a local handler."""
        task = self.tasks.get(self.utterance_map.get(uid))
        if task is None or task.session is not session or task.utterance_id != uid:
            return
        if task.source not in ("local_asr", "ptt") or task.last_utterance_final:
            return
        timer = self._stable_partials.pop(task.task_id, None)
        if timer:
            timer.cancel()
        self.utterance_map[uid] = -1
        if not task.is_terminal():
            await self._cancel_task(task)

    async def handle_ear_event(self, ev: EarEvent) -> None:
        if not self.ear_gate.accept(ev):
            return
        session = self.hub.by_target.get(ev.target_id) or next((s for s in self.hub.sessions if not s.closed), None)
        if session is None:
            return
        await self.submit_user_input(
            session,
            normalize_spoken_commands(ev.text) if ev.source in ("local_asr", "ptt") else ev.text,
            source=ev.source,
            utterance_id=ev.utterance_id,
            view_key=0,
            is_final=ev.is_final,
            last_change_t=ev.last_change_t,
            heard_seq=ev.heard_seq,
            force_addressed=ev.force_addressed,
        )

    # ------------------------------------------------------------------ L0 & debounce
    def _match_l0(self, task: TaskContext, text: str, source: str, is_final: bool, last_change_t: float, fp_dedupe: bool = False):
        vs = self._view_for_task(task)
        table = vs.element_store.latest if vs is not None else None
        frame = vs.ring.newest() if vs is not None else None
        w = frame.width if frame is not None else 1280
        h = frame.height if frame is not None else 720
        scoped = re.match(r"^(?:在)?当前窗口(?:中|里|的)?[，, ]*(.+)$", text)
        scope = None
        if scoped and (match_instant(scoped[1]) or {}).get("kind") in ("click_named", "type_named", "focus_named", "annotate", "move_named"):
            scope = (task.session.foreground or {}).get("pid") or 0
            table = process_table(table, vs.table_meta, scope) if vs else None
            text = scoped[1]
        result = try_reflex(
            text,
            source=source,
            is_final=is_final,
            table=table,
            last_change_t=last_change_t,
            now=time.monotonic(),
            fp_seen=(task.reflex_done_keys if fp_dedupe else None),
            frame_width=w,
            frame_height=h,
        )
        for cmd in result.commands:
            if (n := cmd.args.pop("_move_n", None)) is not None:
                cmd.args["_move_target"] = (match_instant(text)["name"], _owner(vs.table_meta, table.table, n), table.get(n))
        if scope is not None:
            for cmd in result.commands:
                cmd.args["_local_pid"] = scope
            result.needs_clarification = not result.matched
        if is_final and result.needs_clarification:
            # Do not ask a model to guess where to type or which duplicates to mark.
            result.commands = [parse_line('say "没有找到唯一目标，请说出完整名称或加上左边、右边等位置。"')]
            result.matched = True
            result.fp = "clarify:" + text
        return result

    async def _promote_to_l0(self, task: TaskContext, commands: list, utterance_id: str, note: str) -> None:
        """Atomically fence off in-flight L1 work on this task and switch to queued L0 commands."""
        async with task.state_lock:
            task.epoch += 1
            task.revision += 1
            task.plan_round_id = f"pr_{uuid.uuid4().hex}"
            task.provisional_active = False
            task.l0_only_intent = True
            task.l0_committed_uid = utterance_id
            task.provisional_shell_uid = ""
            while not task.l0_queue.empty():
                with contextlib.suppress(asyncio.QueueEmpty):
                    task.l0_queue.get_nowait()
            for c in commands:
                task.l0_queue.put_nowait(c)
            task.state = "queued"
            task.progress_text = f"本地极速响应 ({note})"[:160]

        for cb in list(task.active_aborts):
            with contextlib.suppress(Exception):
                cb()
        task.active_aborts.clear()
        if task.active_brain is not None:
            task.active_brain.interrupted.set()
        self.hub.confirm_broker.withdraw_for_task(task.task_id)
        if not task.session.closed:
            with contextlib.suppress(Exception):
                await task.session.send_json("computer.input.cancel", {
                    "cancel_scope": "task",
                    "task_id": task.task_id,
                    "min_valid_epoch": task.epoch,
                    "min_valid_revision": task.revision,
                    "cmd_ids": [],
                    "confirm_ids": [],
                })
        self._record_event("l0_promote", task_id=task.task_id, epoch=task.epoch, kind=note)
        task.wake_event.set()
        self._ensure_supervisor(task)
        await self.publish_task_update(task, force=True)

    def _attempt_l0_on_task(self, task: TaskContext, text: str, source: str, is_final: bool, last_change_t: float) -> bool:
        rr = self._match_l0(task, text, source, is_final, last_change_t, fp_dedupe=True)
        if rr.matched and rr.commands:
            for c in rr.commands:
                task.l0_queue.put_nowait(c)
            task.l0_only_intent = True
            task.l0_committed_uid = task.utterance_id
            task.provisional_active = False
            task.provisional_shell_uid = ""
            task.state = "queued"
            task.progress_text = f"本地极速响应 ({rr.note})"[:160]
            self._record_event("l0_reflex", task_id=task.task_id, kind=rr.note)
            return True
        return False

    # ------------------------------------------------------------------ streaming voice (act-while-speaking)
    _CLAUSE_SPLIT_RE = re.compile(r"(?:然后|接着|随后|紧接着|接下来|并且|，|,|；|;)")

    @staticmethod
    def _canon_clause(s: str) -> str:
        inst = match_instant(s)
        if inst and inst["kind"] == "move_named":
            return "move:" + inst["name"]
        return re.sub(r"[\s，,。；;、.!！]+", "", (s or "").strip())

    def _split_voice_clauses(self, text: str) -> list[tuple[str, bool]]:
        """Split into (clause_text, closed_by_boundary). A clause terminated by 然后/接着/comma is CLOSED
        so open-ended arguments (search query, typed body) inside it are provably complete even mid-speech."""
        out: list[tuple[str, bool]] = []
        last = 0
        for m in self._CLAUSE_SPLIT_RE.finditer(text or ""):
            seg = text[last:m.start()].strip(" ，,、")
            if not seg or (m[0] in "，,；;" and (match_instant(seg) or {}).get("kind") in ("type_text", "type_named")):
                continue
            out.append((seg, True))
            last = m.end()
        tail = text[last:].strip(" ，,、")
        out.append((tail, False))
        return out

    _L0_BARE_VERB_RE = re.compile(
        r"^(?:请|帮我|麻烦|给我)?(?:打开|启动|开启|输入|填入|填写|填上|写一下|写个|搜索|搜一下|查找|点击|点一下|按一下|往下滚|往上滚|滚动|显示桌面|聚焦|定位到|标注|框出|圈出|编号标注|箭头指向|(?:开启|关闭|开始|停止)实时检?测?|(?:在|把|将).{1,24}(?:输入框|文本框|栏)(?:里|中|的内容)?(?:输入|改成|改为|换成)?)$"
    )

    def _is_non_l0_text(self, text: str) -> bool:
        s = (text or "").strip(" ，,。")
        s = re.sub(r"^(?:在)?当前窗口(?:中|里|的)?[，, ]*", "", s)
        if chars_len_cn_aware(s) < 2:
            return False
        if s in ("往上", "往下", "向上", "向下", "往左", "往右", "标注住", "鼠标", "鼠标移", "鼠标移到",
                 "鼠标移动到", "移到", "移一到", "帮我", "帮我把", "帮我在"):
            return False
        if re.fullmatch(r"网[上下](?:滚+|滑+)动?", s):
            return False
        if re.fullmatch(r"(?:请|帮我)?用?[红橙黄绿蓝紫粉黑]色?[框矿况圈]?[出住]?", s):
            return False
        if self._L0_BARE_VERB_RE.match(s):
            return False  # bare half-spoken L0 verb ("输入" / "打开") -> wait for object locally, NEVER call LLM
        inst = match_instant(s)
        return inst is None

    def _fence_inflight_l1(self, task: TaskContext) -> None:
        task.epoch += 1
        task.revision += 1
        task.plan_round_id = f"pr_{uuid.uuid4().hex}"
        for cb in list(task.active_aborts):
            with contextlib.suppress(Exception):
                cb()
        task.active_aborts.clear()
        if task.active_brain is not None:
            with contextlib.suppress(Exception):
                task.active_brain.interrupted.set()

    async def _preview_mark(self, task: TaskContext, key: str, seg: str, source: str) -> None:
        """A temporary overlay only. No input, no edit history or task receipt until the boundary."""
        if task.preview_clause == key or self._task_ceiling(task) == "dry-run":
            return
        result = self._match_l0(task, seg, source, True, time.monotonic())
        if result.needs_clarification or len(result.commands) != 1:
            return
        cmd = result.commands[0]
        if cmd.verb not in draw.ALL_DRAW_VERBS or not cmd.args.get("_local_target"):
            return
        # No speculative substring hits, e.g. 保存 must not preview 保存草稿.
        from freefall.elements import element_name
        from freefall.fastlane.resolver import normalize_name
        name = re.sub(r"(输入框|文本框)$", "", cmd.args["_local_target"])
        if normalize_name(name) != normalize_name(element_name(cmd.args["element"])):
            return
        cmd.args["id"] = f"voice_{task.task_id}_{key.partition(':')[0]}"
        data = build_ink_draw_payload(cmd, task.task_id, task.view_key)
        if data:
            data["ttl_ms"] = 950
            task.preview_clause = key
            await task.session.send_json("ink.draw", data)

    async def _voice_stream_step(self, task: TaskContext, text: str, source: str, is_final: bool, last_change: float, is_new: bool):
        now = time.monotonic()
        timer = self._stable_partials.pop(task.task_id, None)
        if timer:
            timer.cancel()
        uid = task.utterance_id or ""
        done_set = self._uid_done_canons.setdefault(uid, set())
        task.stream_done_canons = done_set
        # fp dedupe keys persist across sequential tasks of the same utterance
        task._stream_fp_seen = getattr(task, "_stream_fp_seen", task.reflex_done_keys)

        queued_l0_now = False
        if not is_revise_text(text):
            segs = self._split_voice_clauses(text)
            for index, (seg, closed_by_conn) in enumerate(segs):
                if not seg:
                    continue
                ckey = f"{index}:{self._canon_clause(seg)}"
                if ckey in done_set:
                    continue
                closed = bool(closed_by_conn or is_final)
                # Word stability on partial L0: closed clause terminated by connector is already explicit;
                # For a trailing partial, require stability according to the action type.
                lc_eff = (now - 1.0) if closed else last_change
                rr = self._match_l0(task, seg, source, closed, lc_eff)
                if not rr.matched:
                    if (not closed and not queued_l0_now and rr.note == "waiting_for_complete_target"
                            and (match_instant(re.sub(r"^(?:在)?当前窗口(?:中|里|的)?[，, ]*", "", seg)) or {}).get("kind") == "annotate"):
                        await self._preview_mark(task, ckey, seg, source)
                    # Don't execute later clauses ahead of an unresolved dependency.
                    if not closed and rr.note == "waiting_word_stability":
                        self._arm_stable_reflex(task, text, seg, source, last_change)
                    break
                if rr.matched and rr.commands:
                    if rr.needs_clarification:
                        task.l0_queue.put_nowait(rr.commands[0])
                        queued_l0_now = True
                        break
                    if task.preview_clause.startswith(f"{index}:") and rr.commands[0].verb in draw.ALL_DRAW_VERBS:
                        rr.commands[0].args["id"] = f"voice_{task.task_id}_{index}"
                        task.preview_clause = ""
                    for c in rr.commands:
                        task.l0_queue.put_nowait(c)
                    done_set.add(ckey)
                    queued_l0_now = True
                    self._record_event("l0_stream_clause", task_id=task.task_id, clause=seg[:40], closed=closed)
                    if any(c.verb == "open" for c in rr.commands):
                        # The next target must be observed after launch.
                        break

        rem_parts = []
        if not is_revise_text(text):
            for index, (seg, _closed) in enumerate(segs):
                if seg and f"{index}:{self._canon_clause(seg)}" not in done_set:
                    rem_parts.append(seg)
        rem_text = "，".join(rem_parts).strip(" ，,") if not is_revise_text(text) else text

        task.user_text = text  # keep full raw utterance text (tests + context)
        task.stream_open_text = rem_text
        task.last_utterance_final = is_final
        task.progress_text = text[:60]

        if queued_l0_now:
            # Any real work -> no longer a throwaway provisional shell
            task.provisional_shell_uid = ""
            task.l0_committed_uid = uid
            if task.state == "planning":
                # Fence stale L1 planning so local deterministic L0 steps run right away
                self._fence_inflight_l1(task)
                task.state = "queued"
            elif task.state in ("done", "waiting_user", "paused"):
                task.state = "queued"
                task.pause_kind = None
            task.l0_only_intent = True
            task.provisional_active = False
            task.wake_event.set()
            self._ensure_supervisor(task)
            await self.publish_task_update(task, force=True)
            return task, (False if is_new else True)

        # No new L0 fired this round. Is anything left for L1 / future L0?
        if not rem_text:
            # Everything spoken so far is already executed by L0!
            task.provisional_active = False
            task.l0_only_intent = True
            if task.state == "planning":
                self._fence_inflight_l1(task)
            if not task.l0_queue.empty():
                task.state = "queued"
                task.wake_event.set()
                self._ensure_supervisor(task)
            elif not is_final:
                # Park non-terminal while user may continue same sentence (no done spam on every partial)
                if task.state in ("done", "waiting_user", "paused"):
                    task.state = "queued"
                task.wake_event.set()
            elif task.state != "executing":
                task.state = "done"
            await self.publish_task_update(task, force=True)
            return task, (False if is_new else True)

        # Remaining unexecuted text exists
        task.provisional_active = not is_final
        simple_l0_kind = not self._is_non_l0_text(rem_text)

        if is_final:
            task.l0_only_intent = False
            task.provisional_shell_uid = ""
            if task.state in ("done", "waiting_user", "paused"):
                task.state = "queued"
                task.pause_kind = None
            if task.state == "planning" and (task.planned_against_text or "").strip() != task.planning_text().strip():
                # Planner was working on an older partial snapshot -> restart planning on exact final text now
                self._fence_inflight_l1(task)
                task.state = "queued"
                task.replan_needed = True
            elif task.state in ("planning", "executing") and (task.planned_against_text or "").strip() != task.planning_text().strip():
                task.replan_needed = True
            elif task.state != "executing":
                task.state = "queued"
            task.wake_event.set()
            self._ensure_supervisor(task)
            await self.publish_task_update(task, force=True)
            return task, (False if is_new else True)

        # Still speaking (not final):
        if simple_l0_kind:
            # Deterministic template (open/search/type/scroll/click/desktop) or bare L0 verb head -> local only, no LLM
            task.l0_only_intent = True
            task.l0_queue_max = None
            if task.state == "planning" and task.l0_queue.empty():
                self._fence_inflight_l1(task)
                task.state = "queued"
            elif task.l0_queue.empty() and task.state not in ("planning", "executing"):
                task.state = "queued"
            await self.publish_task_update(task, force=False)
            return task, (False if is_new else True)

        # Non-template complex intent: leading-edge non-resetting speculative L1 launch (act while speaking!)
        task.l0_only_intent = False
        if task.state in ("done", "waiting_user", "paused"):
            task.state = "queued"
            task.pause_kind = None
        elif task.state not in ("planning", "executing"):
            task.state = "queued"
        # Arm single leading-edge speculative L1 launcher (150ms, non-resetting); it owns supervisor start & event logging
        self._schedule_stream_spec(task, uid, source)
        if task.loop_task and not task.loop_task.done():
            task.wake_event.set()
        await self.publish_task_update(task, force=False)
        return task, (False if is_new else True)

    def _arm_stable_reflex(self, task, text, seg, source, changed):
        # ASR emits changes only. Revisit a complete short command once, without
        # waiting for another token. No speculative typing, ambiguous clicks or URLs.
        inst = match_instant(re.sub(r"^(?:在)?当前窗口(?:中|里|的)?[，, ]*", "", seg)) or {}
        kind = inst.get("kind")
        if not (
            (kind == "open" and inst["target"] in ("记事本", "画图", "计算器", "资源管理器"))
            or (kind == "scroll" and seg.endswith(("格", "页", "屏", "次")))
            or (kind == "move_named" and seg.endswith(("按钮", "输入框", "链接", "图标", "上面")))
            or kind == "show_desktop"
        ):
            return
        epoch, uid = task.epoch, task.utterance_id

        def retry():
            self._stable_partials.pop(task.task_id, None)
            if (task.cancelled or task.session.closed or task.epoch != epoch or task.last_utterance_final
                    or task.user_text != text or task.utterance_id != uid or task.state in ("paused", "waiting_user")):
                return
            asyncio.create_task(self.submit_user_input(
                task.session, text, source=source, utterance_id=uid, view_key=task.view_key,
                is_final=False, last_change_t=changed,
            ))

        delay = max(0.001, 0.061 - (time.monotonic() - changed))
        self._stable_partials[task.task_id] = self.loop.call_later(delay, retry)

    def _schedule_stream_spec(self, task: TaskContext, utterance_id: str, source: str) -> None:
        """Leading-edge throttle timer: fires 150ms after FIRST eligible partial, NEVER reset by later partials."""
        if not self.cfg.speculative_enabled:
            return
        key = f"{task.task_id}:{utterance_id}"
        existing = self._stream_spec_tasks.get(key)
        if existing is not None and not existing.done():
            return  # already armed or running -> do NOT reset on subsequent partials!

        epoch = task.epoch
        async def _spec():
            try:
                await asyncio.sleep(0.15)
                if task.cancelled or task.is_terminal() or task.last_utterance_final or task.epoch != epoch or task.state == "paused":
                    return
                # Do not launch duplicate planner while already running a batch
                if task.state in ("planning", "executing"):
                    return
                rem = (task.stream_open_text or "").strip() or task.user_text.strip()
                if chars_len_cn_aware(rem) < 4 or not self._is_non_l0_text(rem):
                    return
                # Try L0 once more on stabilized partial before spending model call
                handled = self._attempt_l0_on_task(task, rem, task.source, is_final=False, last_change_t=time.monotonic() - 1.0)
                if handled:
                    task.provisional_shell_uid = ""
                    self._ensure_supervisor(task)
                    await self.publish_task_update(task, force=True)
                    return
                if not self.budget.can_start_speculative(task.task_id):
                    return
                self.budget.note_speculative_launch(task.task_id)
                task.provisional_active = True
                task.l0_only_intent = False
                task.provisional_shell_uid = ""
                task.state = "queued"
                self._record_event("stream_spec_launch", task_id=task.task_id, text=rem[:40])
                task.wake_event.set()
                self._ensure_supervisor(task)
                await self.publish_task_update(task, force=True)
            except asyncio.CancelledError:
                pass
            finally:
                self._stream_spec_tasks.pop(key, None)

        self._stream_spec_tasks[key] = asyncio.create_task(_spec())

    def _schedule_partial_debounce(self, task: TaskContext, utterance_id: str) -> None:
        old = self._debounce_tasks.get(utterance_id)
        if old is not None and not old.done():
            old.cancel()

        async def _debounce():
            try:
                await asyncio.sleep(max(0.15, self.cfg.speculative_quiet_ms / 1000.0))
                if task.cancelled or task.is_terminal():
                    return
                # Skip if supervisor already running a batch on newer epoch
                if task.state in ("planning", "executing"):
                    return
                handled = self._attempt_l0_on_task(task, task.user_text, task.source, is_final=False, last_change_t=time.monotonic() - 1.0)
                if handled:
                    task.provisional_shell_uid = ""
                    self._ensure_supervisor(task)
                    await self.publish_task_update(task, force=True)
                    return
                # Otherwise launch speculative L1 planning while user may still be speaking (hold bare typing)
                if chars_len_cn_aware(task.user_text) >= 4 and self.budget.can_start_speculative(task.task_id):
                    self.budget.note_speculative_launch(task.task_id)
                    task.provisional_active = True
                    task.l0_only_intent = False
                    task.provisional_shell_uid = ""
                    task.state = "queued"
                    self._record_event("speculative_plan", task_id=task.task_id)
                    self._ensure_supervisor(task)
                    await self.publish_task_update(task, force=True)
                elif task.provisional_shell_uid == utterance_id and task.loop_task is None and task.counts_done == 0:
                    # Never-started tiny partial shell that did not qualify for speculative L1: retire cleanly
                    # so it never pollutes active-task lists or accumulates in coordinator.tasks.
                    task.cancelled = True
                    task.state = "cancelled"
            except asyncio.CancelledError:
                pass

        self._debounce_tasks[utterance_id] = asyncio.create_task(_debounce())

    # ------------------------------------------------------------------ supervisor & task loop
    def _ensure_supervisor(self, task: TaskContext) -> None:
        if task.loop_task is None or task.loop_task.done():
            task.loop_task = asyncio.create_task(self._task_supervisor(task), name=f"fasttask-{task.task_id}")

    def _brain_bundle(self, task: TaskContext, view_state: Any):
        sv = self._sv_for_task(task)
        gate = self._gate_for_task(task)
        sink = FastWireSink(task, sv, view_state, self.locks)
        b = FastTaskBrain(task=task, view_session=sv, view_state=view_state, gate=gate, executor=sink, decider=None)
        return b, sink, gate

    async def _prepare_basis(self, task: TaskContext, view_state: Any, timeout_s: float = 0.7, *, wait_ax: bool = True):
        ring = view_state.ring
        frame = ring.newest()
        if frame is None:
            await ring.wait_first(timeout_s)
        elif task.session.clock.now() - frame.t > 2.0:
            seq = frame.seq
            await ring.wait_for(lambda f: f.seq > seq, min(timeout_s, 0.25))
        frame = ring.newest()
        if frame is None:
            return None, None
        if not wait_ax:
            return frame, view_state.element_store.for_frame(frame.width, frame.height)
        table = await view_state.element_store.wait_for(frame.seq, frame.width, frame.height, timeout=0.08)
        return frame, table

    async def _run_l0_queue_batch(self, task: TaskContext, view_state: Any) -> Any:
        # Pure overlay batches never inject input or need the foreground lease.
        # Lock BEFORE popping l0_queue so items are never lost on contention.
        ceiling = self._task_ceiling(task)
        locked_acting = False
        overlay_only = all(c.verb in draw.ALL_DRAW_VERBS for c in task.l0_queue._queue)
        if not overlay_only and task.session.target_id == "local" and ceiling == "drive" and self._task_might_use_fg(task):
            locked_acting = self.actuation.acquire()
            if not locked_acting:
                return None

        try:
            cmds = []
            while len(cmds) < 24 and not task.l0_queue.empty():
                cmds.append(task.l0_queue.get_nowait())
            # Only the native UIA worker independently re-reads the live target
            # before acting. Never use this shortcut for coordinate fallback.
            epoch = task.epoch
            frame = view_state.ring.newest()
            latest = view_state.element_store.latest
            single = cmds[0] if len(cmds) == 1 else None
            # A non-clicking hover may reuse the preceding frame's binding
            # when the change gate has explicitly reported no visual change.
            unchanged_move = bool(
                single and single.verb == "move" and single.args.get("_move_target")
                and latest and frame and not frame.changed and frame.seq == latest.frame_seq + 1
                and latest.fits(frame.width, frame.height) and task.session.clock.now() - frame.t < 0.25
            )
            native = bool(
                single and single.verb in ("el_type", "el_press")
                and single.args.get("_local_target") and latest and frame
                and latest.table == single.args.get("table") and latest.fits(frame.width, frame.height)
                and 0 <= frame.seq - latest.frame_seq <= 6
                and task.session.clock.now() - frame.t < 0.5
                and route(single, latest, view_state.table_meta, ceiling).channel == "uia"
            )
            basis_frame, basis_table = await self._prepare_basis(
                task, view_state, timeout_s=0.4,
                wait_ax=not (native or unchanged_move) and any(
                    c.verb not in ("open", "scroll") and c.verb not in draw.ALL_DRAW_VERBS for c in cmds
                ),
            )
            if task.epoch != epoch or task.cancelled:
                return None
            if basis_frame is None:
                # No frame yet: put back and defer briefly
                for c in reversed(cmds):
                    task.l0_queue._queue.appendleft(c)
                return None
            if not all(target_still_matches(c, basis_table, view_state.table_meta) for c in cmds):
                cmds = [parse_line('say "屏幕上的目标已变化，请重新指定。"')]
            b, sink, gate = self._brain_bundle(task, view_state)
            task.active_brain = b
            b.table = basis_table  # _plan reads screen context during enqueue
            intake = BatchIntake(
                task=task, view_session=b.view_session, view_state=view_state, b=b,
                basis_frame=basis_frame, basis_table=basis_table, mode_ceiling=ceiling,
                max_batch_steps=24, max_type_chunk=self.cfg.max_type_chunk, hold_bare_type=False,
            )
            for c in cmds:
                await intake.enqueue_command(c, from_model=False)
            await intake.finish()
            task.state = "executing"
            await self.publish_task_update(task, force=False)
            summary = await run_step_batch(
                task=task, b=b, sink=sink, intake=intake, basis_frame=basis_frame, locks=self.locks,
                # A standalone native action ends with its verified receipt.
                # Compound tasks still settle before observing the next screen.
                settle_enabled=not (native and task.last_utterance_final and not task.stream_open_text
                                    and task.l0_queue.empty() and task.l0_only_intent),
                first_item_timeout_s=5.0,
            )
            return summary
        finally:
            if locked_acting:
                self.actuation.release()

    @staticmethod
    async def _wait_for_update(task: TaskContext, timeout: float) -> None:
        """Let new clauses/revisions interrupt planner backoff immediately."""
        if task.cancelled or not task.l0_queue.empty() or task.replan_needed:
            return
        task.wake_event.clear()
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(timeout):
                await task.wake_event.wait()

    async def _task_supervisor(self, task: TaskContext) -> None:
        fail_streak = 0
        extra_images = []
        while True:
            try:
                # Wait while waiting for user or paused (and not cancelled)
                while task.state in ("waiting_user", "paused") and not task.cancelled:
                    task.wake_event.clear()
                    with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
                        async with asyncio.timeout(2.0):
                            await task.wake_event.wait()
                if task.cancelled or task.state in ("done", "cancelled", "failed"):
                    break

                if task.turns_run >= self.cfg.max_task_turns or (time.monotonic() - task.created_t) > self.cfg.max_task_seconds:
                    task.state = "paused"
                    task.pause_kind = "pause"
                    task.resumable = True
                    task.progress_text = "任务达到时长/轮次保护上限已安全暂停"
                    await self.publish_task_update(task, force=True)
                    continue

                view_state = self._view_for_task(task)
                if view_state is None:
                    task.state = "paused"
                    task.pause_kind = "pause"
                    task.progress_text = "目标视图不可用"
                    await self.publish_task_update(task, force=True)
                    continue

                # 1) L0 queue takes priority (never runs concurrently with L1 on same task!)
                if not task.l0_queue.empty():
                    task.l0_only_intent = True
                    ep_l0_before = task.epoch
                    summary = await self._run_l0_queue_batch(task, view_state)
                    if task.cancelled or task.is_terminal():
                        break
                    if task.state == "waiting_user":
                        await self.publish_task_update(task, force=True)
                        continue
                    if (
                        summary is None
                        or not task.l0_queue.empty()
                        or task.state in ("paused", "queued")
                        or task.epoch != ep_l0_before
                        or not task.l0_only_intent
                    ):
                        # Deferred (no frame, acting.lock busy) or epoch changed (revise during L0):
                        # never mark done while L0 work is queued/deferred or revise superseded it.
                        if task.state == "paused":
                            await self.publish_task_update(task, force=True)
                            continue
                        if task.epoch != ep_l0_before or not task.l0_only_intent:
                            # Revise already queued new intent for L1 (or queued new L0 items into l0_queue).
                            if task.l0_queue.empty():
                                task.state = "queued"
                                await self.publish_task_update(task, force=False)
                                # Fall through to L1 branch below in next loop iteration
                                continue
                        else:
                            task.state = "queued"
                            await self.publish_task_update(task, force=False)
                            if summary is None:
                                await asyncio.sleep(0.12)
                            continue
                    rem_after_l0 = (task.stream_open_text or "").strip()
                    if summary.failed or summary.denied or summary.skipped:
                        task.state = "waiting_user"
                        task.progress_text = "上一步未完成，请确认目标后继续。"
                        await self.publish_task_update(task, force=True)
                        continue
                    if rem_after_l0 and (task.last_utterance_final or self._is_non_l0_text(rem_after_l0)):
                        # L0 handled some clauses; remaining intent goes straight to L1 without finishing task
                        task.l0_only_intent = False
                        task.provisional_active = not task.last_utterance_final
                        task.state = "queued"
                        await self.publish_task_update(task, force=False)
                        continue
                    if task.state != "waiting_user":
                        task.state = "done"
                        task.progress_text = task.progress_text or "本地快速任务已完成"
                    await self.publish_task_update(task, force=True)
                    if task.state == "done":
                        break
                    continue

                # 2) L1 model planning turn
                # Hard fence: pure L0-only intent whose queue is already drained must NEVER fall into L1 LLM planning
                if task.l0_only_intent and task.l0_queue.empty():
                    if task.state != "done":
                        task.state = "done"
                        task.progress_text = task.progress_text or "本地快速任务已完成"
                    await self.publish_task_update(task, force=True)
                    break
                if not self.budget.can_start_task_request(task.task_id):
                    task.state = "paused"
                    task.pause_kind = "pause"
                    task.resumable = True
                    task.progress_text = "模型额度已达预算上限，已安全暂停"
                    await self.publish_task_update(task, force=True)
                    continue

                # Guard local acting.lock against legacy Freefall CLI sessions on local desktop
                ceiling = self._task_ceiling(task)
                locked_acting = False
                if task.session.target_id == "local" and ceiling == "drive" and self._task_might_use_fg(task):
                    locked_acting = self.actuation.acquire()
                    if not locked_acting:
                        task.last_feedback.append("另一 Freefall 程序正在占用本机输入(acting.lock)，稍后重试")
                        task.state = "paused"
                        task.pause_kind = "pause"
                        task.resumable = True
                        task.progress_text = "另一 Freefall 代理正在运行，已避免输入冲突并暂停"
                        await self.publish_task_update(task, force=True)
                        continue

                try:
                    task.turns_run += 1
                    task.state = "planning"
                    snap_epoch, snap_rev, snap_round = task.epoch, task.revision, task.plan_round_id
                    await self.publish_task_update(task, force=False)
                    basis_frame, basis_table = await self._prepare_basis(task, view_state)
                    if task.cancelled or task.state != "planning" or task.epoch != snap_epoch:
                        continue
                    if basis_frame is None:
                        await asyncio.sleep(0.25)
                        continue

                    b, sink, gate = self._brain_bundle(task, view_state)
                    task.active_brain = b
                    task.planned_against_text = task.planning_text()
                    intake = BatchIntake(
                        task=task, view_session=sv_of(b), view_state=view_state, b=b,
                        basis_frame=basis_frame, basis_table=basis_table, mode_ceiling=ceiling,
                        max_batch_steps=self.cfg.max_batch_steps, max_type_chunk=self.cfg.max_type_chunk,
                        hold_bare_type=task.provisional_active,
                        plan_round_id=snap_round,
                        planned_user_text=task.planned_against_text,
                    )
                    prod = asyncio.create_task(produce_planner_into_intake(
                        self.planner, intake, task=task, basis_frame=basis_frame, basis_table=basis_table,
                        extra_images=extra_images,
                    ))
                    cons = asyncio.create_task(run_step_batch(
                        task=task, b=b, sink=sink, intake=intake, basis_frame=basis_frame, locks=self.locks,
                        settle_enabled=True,
                    ))
                    try:
                        summary = await cons
                    finally:
                        if not prod.done():
                            prod.cancel()
                        with contextlib.suppress(Exception, asyncio.CancelledError):
                            await prod
                    extra_images = list(getattr(b, "extra_images", []) or [])[-2:]
                finally:
                    if locked_acting:
                        self.actuation.release()

                self._record_event(
                    "microbatch",
                    task_id=task.task_id,
                    reason=summary.stopped_reason,
                    executed=summary.executed,
                    epoch=task.epoch,
                    planner_stats=self.planner.last_turn_stats,
                )

                if task.cancelled or task.state in ("cancelled", "done", "failed"):
                    if task.state not in ("cancelled", "done"):
                        task.state = task.state
                    await self.publish_task_update(task, force=True)
                    break

                text_shifted = task.replan_needed or (task.planning_text().strip() != (task.planned_against_text or "").strip())
                speech_open = bool(task.provisional_active and not task.last_utterance_final)
                if summary.task_done or task.state == "done":
                    if speech_open or text_shifted:
                        task.replan_needed = False
                        task.state = "queued"
                        task.l0_only_intent = False
                        task.provisional_active = speech_open
                        await self.publish_task_update(task, force=False)
                        continue
                    task.stream_open_text = ""
                    task.state = "done"
                    await self.publish_task_update(task, force=True)
                    break

                if task.state == "waiting_user" or summary.asked_user:
                    task.state = "waiting_user"
                    task.progress_text = task.progress_text or "等待你的回复"
                    await self.publish_task_update(task, force=True)
                    continue

                if task.state == "paused":
                    await self.publish_task_update(task, force=True)
                    continue

                if summary.epoch_changed or task.epoch != snap_epoch or task.plan_round_id != snap_round:
                    task.state = "queued"
                    task.progress_text = "已按你的最新话重新规划"
                    fail_streak = 0
                    await self.publish_task_update(task, force=False)
                    continue

                if summary.executed > 0:
                    fail_streak = 0
                    task.state = "executing"
                    # run_step_batch already waited for the screen to settle.
                    await asyncio.sleep(0)
                    continue

                if speech_open or text_shifted:
                    # Batch paused at boundary or planned against stale partial: continue immediately with latest speech text
                    task.replan_needed = False
                    task.state = "queued"
                    task.l0_only_intent = False
                    task.provisional_active = speech_open
                    fail_streak = 0
                    await self.publish_task_update(task, force=False)
                    if not text_shifted and not task.last_utterance_final:
                        # A speculative pass that made no progress has no new
                        # evidence until the speaker continues. Park without
                        # any input locks instead of reissuing the same request.
                        while (task.epoch == snap_epoch and not task.last_utterance_final
                               and task.state == "queued" and not task.cancelled and not task.replan_needed
                               and task.l0_queue.empty() and not task.l0_only_intent
                               and task.planning_text().strip() == task.planned_against_text.strip()
                               and time.monotonic() - task.created_t < self.cfg.max_task_seconds):
                            await self._wait_for_update(task, 1.0)
                    continue
                if not task.last_utterance_final and task.source in ("local_asr", "ptt"):
                    # User is mid-sentence: never declare waiting_user for clarification
                    task.state = "queued"
                    task.l0_only_intent = False
                    fail_streak = 0
                    await self._wait_for_update(task, 0.3)
                    continue

                # 0 executed steps in this microbatch (all rejected/denied/empty)
                fail_streak += 1
                if fail_streak >= 2:
                    task.state = "waiting_user"
                    task.progress_text = (task.last_feedback[-1][:80] if task.last_feedback else "需要你进一步说明下一步")
                    await self.publish_task_update(task, force=True)
                    continue
                task.state = "executing"
                await asyncio.sleep(0.2)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("FastTask supervisor error on task %s: %s", task.task_id, type(exc).__name__)
                self.actuation.release()
                task.state = "paused"
                task.pause_kind = "pause"
                task.progress_text = f"内部错误已安全暂停 ({type(exc).__name__})"[:160]
                await self.publish_task_update(task, force=True)

    @staticmethod
    def _task_might_use_fg(task: TaskContext) -> bool:
        ceiling = task.session.mode_ceiling if task.ceiling_override is None else _min_ceiling(task.session.mode_ceiling, task.ceiling_override)
        return ceiling == "drive"

    # ------------------------------------------------------------------ revise / pause / resume / cancel
    async def revise_task(self, task: TaskContext, new_text: str, hard: bool = False, reason: str = "user_revise") -> None:
        async with task.state_lock:
            if task.cancelled:
                return
            if new_text:
                task.user_text = new_text
            task.epoch += 1
            task.revision += 1
            task.plan_round_id = f"pr_{uuid.uuid4().hex}"
            task.last_utterance_final = True
            task.provisional_active = False
            task.l0_only_intent = False
            task.stream_open_text = ""
            # Drain stale L0 queue items that belonged to pre-revise intent
            while not task.l0_queue.empty():
                with contextlib.suppress(asyncio.QueueEmpty):
                    task.l0_queue.get_nowait()
            if task.state in ("waiting_user", "paused", "done"):
                task.state = "queued"
                task.pause_kind = None
            if reason == "spoken_correction":
                task.state = "queued"
                task.replan_needed = False
                task.reflex_done_keys.clear()
                self._uid_done_canons.pop(task.utterance_id, None)
                self._attempt_l0_on_task(task, new_text, task.source, True, time.monotonic())

        # Outside lock: abort in-flight HTTP streams, brains, and confirmations immediately
        for cb in list(task.active_aborts):
            with contextlib.suppress(Exception):
                cb()
        task.active_aborts.clear()
        if task.active_brain is not None:
            task.active_brain.interrupted.set()
        self.hub.confirm_broker.withdraw_for_task(task.task_id)
        if not task.session.closed:
            with contextlib.suppress(Exception):
                await task.session.send_json("computer.input.cancel", {
                    "cancel_scope": "task",
                    "task_id": task.task_id,
                    "min_valid_epoch": task.epoch,
                    "min_valid_revision": task.revision,
                    "cmd_ids": [],
                    "confirm_ids": [],
                })
        task.wake_event.set()
        self._ensure_supervisor(task)
        self._record_event("revise", task_id=task.task_id, epoch=task.epoch, reason=reason)
        await self.publish_task_update(task, force=True)

    async def _pause_task(self, task: TaskContext, kind: str = "pause") -> None:
        if task.cancelled or task.is_terminal():
            return
        task.state = "paused"
        task.pause_kind = kind if kind in ("user_takeover", "pause", "escape", "confirm_unavailable") else "pause"
        task.resumable = True
        task.epoch += 1
        task.revision += 1
        task.plan_round_id = f"pr_{uuid.uuid4().hex}"
        for cb in list(task.active_aborts):
            with contextlib.suppress(Exception):
                cb()
        task.active_aborts.clear()
        if task.active_brain is not None:
            task.active_brain.interrupted.set()
        self.hub.confirm_broker.withdraw_for_task(task.task_id)
        if not task.session.closed:
            with contextlib.suppress(Exception):
                await task.session.send_json("computer.input.cancel", {
                    "cancel_scope": "task",
                    "task_id": task.task_id,
                    "min_valid_epoch": task.epoch,
                    "min_valid_revision": task.revision,
                    "cmd_ids": [],
                    "confirm_ids": [],
                })
        self._record_event("pause", task_id=task.task_id, kind=task.pause_kind)
        await self.publish_task_update(task, force=True)

    async def _resume_task(self, task: TaskContext) -> None:
        if task.cancelled or task.state != "paused" or not task.resumable:
            return
        if self.asr is not None:
            self.asr.pause_target(task.target_id, False)
        task.state = "queued"
        task.pause_kind = None
        task.epoch += 1
        task.revision += 1
        task.plan_round_id = f"pr_{uuid.uuid4().hex}"
        task.provisional_active = False
        task.wake_event.set()
        self._ensure_supervisor(task)
        self._record_event("resume", task_id=task.task_id)
        await self.publish_task_update(task, force=True)

    async def _cancel_task(self, task: TaskContext) -> None:
        task.cancelled = True
        task.state = "cancelled"
        task.resumable = False
        task.epoch += 1
        task.revision += 1
        task.cancel_event.set()
        task.wake_event.set()
        for cb in list(task.active_aborts):
            with contextlib.suppress(Exception):
                cb()
        task.active_aborts.clear()
        if task.active_brain is not None:
            task.active_brain.interrupted.set()
        self.hub.confirm_broker.withdraw_for_task(task.task_id)
        if not task.session.closed:
            with contextlib.suppress(Exception):
                await task.session.send_json("computer.input.cancel", {
                    "cancel_scope": "task",
                    "task_id": task.task_id,
                    "min_valid_epoch": task.epoch,
                    "min_valid_revision": task.revision,
                    "cmd_ids": [],
                    "confirm_ids": [],
                })
        self._record_event("cancel", task_id=task.task_id)
        await self.publish_task_update(task, force=True)

    # ------------------------------------------------------------------ nack & controls
    async def on_nack(self, session: Any, data: dict) -> None:
        scope = data["scope"]
        seq = int(data.get("user_input_seq", 0))
        nkey = (session.target_id, scope, seq)
        if seq and nkey in self._nack_keys:
            return  # idempotent on duplicate user_input_seq
        if seq:
            self._nack_keys[nkey] = time.monotonic()
            while len(self._nack_keys) > 4096:
                self._nack_keys.popitem(last=False)

        if scope == "escape":
            affected = [t for t in self._target_tasks(session.target_id) if not t.is_terminal() and not t.cancelled]
            for t in affected:
                await self._pause_task(t, "escape")
            self.hub.confirm_broker.withdraw_for_session(session)
            if self.asr is not None:
                self.asr.pause_target(session.target_id, True)
            self._record_event("escape_stop", target_id=session.target_id, count=len(affected))
        elif scope == "user-input":
            namespace = data.get("namespace", "foreground")
            if namespace == "all":
                affected = [t for t in self._target_tasks(session.target_id) if not t.is_terminal() and t.state not in ("paused",)]
            else:
                # Only tasks ACTUALLY using foreground input right now are paused; background UIA tasks keep running!
                affected = [t for t in self._target_tasks(session.target_id) if getattr(t, "active_foreground", False) and not t.cancelled]
            for t in affected:
                await self._pause_task(t, "user_takeover")
            self._record_event("user_takeover_nack", target_id=session.target_id, paused=len(affected))
        elif scope == "permission":
            for t in self._target_tasks(session.target_id):
                if not t.is_terminal() and t.state != "paused":
                    await self._pause_task(t, "confirm_unavailable")

    async def on_task_control(self, session: Any, data: dict) -> None:
        op = data["op"]
        scope = data["scope"]
        if scope == "task":
            t = self.tasks.get(int(data["task_id"]))
            targets = [t] if t is not None else []
        elif scope == "foreground":
            targets = [t for t in self._target_tasks(session.target_id) if t.active_foreground]
        else:
            targets = [t for t in self._target_tasks(session.target_id) if not t.is_terminal()]
        for t in targets:
            if op == "cancel":
                await self._cancel_task(t)
            elif op == "pause":
                await self._pause_task(t, "pause")
            elif op == "resume":
                await self._resume_task(t)

    def on_command_results(self, session: Any, results: list[dict]) -> None:
        return

    def on_session_closed(self, session: Any) -> None:
        self.actuation.release()
        for t in list(self.tasks.values()):
            if t.session is session and not t.cancelled and not t.is_terminal():
                t.epoch += 1
                t.state = "paused"
                t.pause_kind = "pause"
                t.progress_text = "执行客户端连接已断开，任务已安全暂停"
                for cb in list(t.active_aborts):
                    with contextlib.suppress(Exception):
                        cb()
                if t.active_brain is not None:
                    t.active_brain.interrupted.set()
                t.wake_event.set()


def sv_of(b: Any) -> Any:
    return b.view_session
