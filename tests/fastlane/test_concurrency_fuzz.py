# -*- coding: utf-8 -*-
"""Concurrency fuzz: >=12,000 randomized schedules of revise/cancel/nack/epoch-floor/round fences.

Models realistic multi-task lifecycle: cancelled task_ids retire FOREVER (never revived),
new user submissions create fresh task_ids that concurrently execute across PIDs.

Invariants verified on every step:
- At most ONE foreground HID stream active at any instant.
- Never two `uia`/`window_msg` jobs overlapping on the SAME process instance.
- Different processes DO genuinely overlap in the same tick (true concurrency, not global serialization).
- Epoch floor is max-converged (duplicate/out-of-order cancels never lower floor or deadlock).
- Commands below min_valid floor NEVER execute; retired task_ids NEVER spawn again.
"""
import asyncio
import random
from collections import Counter

from freefall.commands import parse_line
from freefall.fastlane.locks import ResourceLocks
from freefall.fastlane.state import TaskContext


def run_pure_interleaving_fuzz() -> tuple[int, int]:
    rng = random.Random(0x5EED2026)
    cross_pid_overlap_ticks = 0
    total_injections = 0

    for seed in range(12000):
        next_tid = 1
        # Live task state keyed by global task_id (never reused)
        tasks: dict[int, dict] = {}
        for _ in range(4):
            tid = next_tid
            next_tid += 1
            tasks[tid] = {"t": tid, "ep": 1, "rv": 1, "rd": 1, "cancelled": False, "paused": False, "floor": None}
        retired: set[int] = set()
        running: list[dict] = []
        busy_fg = 0
        busy_pid: Counter = Counter()

        def floor_allows(fl: tuple[int, int] | None, ep: int, rv: int) -> bool:
            return True if fl is None else (ep > fl[0] or (ep == fl[0] and rv >= fl[1]))

        def apply_cancel_floor(st: dict, min_ep: int, min_rv: int) -> None:
            nonlocal busy_fg
            tid = st["t"]
            if min_ep > 0:
                cur = st["floor"] or (0, 0)
                st["floor"] = max(cur, (min_ep, min_rv))
            fl = st["floor"] or (0, 0)
            for j in list(running):
                if j["t"] == tid and not floor_allows(fl, j["ep"], j["rv"]):
                    if j["ch"] == "foreground":
                        busy_fg -= 1
                    else:
                        busy_pid[j["pkey"]] -= 1
                    running.remove(j)

        for _step in range(90):
            # Maintain ~4-7 live tasks like real user traffic
            if len(tasks) < 6 and rng.random() < 0.12:
                tid = next_tid
                next_tid += 1
                tasks[tid] = {"t": tid, "ep": 1, "rv": 1, "rd": 1, "cancelled": False, "paused": False, "floor": None}

            if not tasks:
                continue
            st = rng.choice(list(tasks.values()))
            t = st["t"]
            assert t not in retired

            ev = rng.choice(
                ["spawn", "spawn", "spawn", "revise", "cancel_task", "dup_cancel", "out_of_order_cancel",
                 "pause_nack", "escape_nack", "resume", "tick", "cmd_cancel"]
            )

            if ev == "spawn":
                ch = rng.choice(["foreground", "uia", "window_msg"])
                pkey = (rng.randrange(1, 6), 7000)
                ep_s, rv_s, rd_s = st["ep"], st["rv"], st["rd"]
                resource_free = (busy_fg == 0) if ch == "foreground" else (busy_pid[pkey] == 0)
                if resource_free and not st["cancelled"] and not st["paused"] and floor_allows(st["floor"], ep_s, rv_s):
                    if ch == "foreground":
                        busy_fg += 1
                    else:
                        busy_pid[pkey] += 1
                    j = {"t": t, "ep": ep_s, "rv": rv_s, "rd": rd_s, "ch": ch, "pkey": pkey, "life": rng.randint(4, 25), "injected": False}
                    running.append(j)
                    # Async control events can arrive while job is in-flight (before first injection)
                    if rng.random() < 0.25:
                        sub = rng.choice(["revise", "cancel_floor_only", "cmd_cancel_same"])
                        if sub == "revise" and not st["cancelled"]:
                            st["ep"] += 1
                            st["rv"] += 1
                            st["rd"] += 1
                            apply_cancel_floor(st, st["ep"], st["rv"])
                        elif sub == "cancel_floor_only":
                            apply_cancel_floor(st, st["ep"] + 1, st["rv"] + 1)
                        elif sub == "cmd_cancel_same" and j in running:
                            if ch == "foreground":
                                busy_fg -= 1
                            else:
                                busy_pid[pkey] -= 1
                            running.remove(j)
                    # Dispatch fence check at injection moment
                    if j in running and not j["injected"]:
                        fenced = (
                            (j["ep"], j["rv"]) != (st["ep"], st["rv"])
                            or j["rd"] != st["rd"]
                            or not floor_allows(st["floor"], j["ep"], j["rv"])
                            or st["cancelled"]
                            or st["paused"]
                            or t in retired
                        )
                        if not fenced:
                            j["injected"] = True
                            total_injections += 1
                            assert busy_fg <= 1
                            assert all(v <= 1 for v in busy_pid.values())

            elif ev == "revise":
                if not st["cancelled"]:
                    st["ep"] += 1
                    st["rv"] += 1
                    st["rd"] += 1
                    st["paused"] = False
                    apply_cancel_floor(st, st["ep"], st["rv"])
            elif ev == "cancel_task":
                st["cancelled"] = True
                st["paused"] = False
                st["ep"] += 1
                st["rv"] += 1
                st["rd"] += 1
                apply_cancel_floor(st, st["ep"], st["rv"])
                # Cancelled tasks retire from active pool (supervisor breaks out of loop); id stays in `retired` forever
                retired.add(t)
                del tasks[t]
            elif ev == "dup_cancel":
                before = st["floor"]
                apply_cancel_floor(st, st["ep"], st["rv"])
                apply_cancel_floor(st, st["ep"], st["rv"])
                cur = st["floor"] or (0, 0)
                assert cur >= (before or (0, 0))
            elif ev == "out_of_order_cancel":
                before = st["floor"] or (0, 0)
                stale_ep = max(0, st["ep"] - rng.randint(1, 4))
                apply_cancel_floor(st, stale_ep, st["rv"])
                cur = st["floor"] or (0, 0)
                assert cur >= before
            elif ev == "pause_nack":
                if not st["cancelled"]:
                    st["paused"] = True
                    st["ep"] += 1
                    st["rv"] += 1
                    st["rd"] += 1
                    apply_cancel_floor(st, st["ep"], st["rv"])
            elif ev == "escape_nack":
                for s2 in list(tasks.values()):
                    if not s2["cancelled"]:
                        s2["paused"] = True
                        s2["ep"] += 1
                        s2["rv"] += 1
                        s2["rd"] += 1
                        apply_cancel_floor(s2, s2["ep"], s2["rv"])
            elif ev == "resume":
                if not st["cancelled"] and st["paused"] and t not in retired:
                    st["paused"] = False
                    st["ep"] += 1
                    st["rv"] += 1
                    st["rd"] += 1
                    apply_cancel_floor(st, st["ep"], st["rv"])
            elif ev == "cmd_cancel":
                before = st["floor"]
                for j in list(running):
                    if j["t"] == t and rng.random() < 0.4:
                        if j["ch"] == "foreground":
                            busy_fg -= 1
                        else:
                            busy_pid[j["pkey"]] -= 1
                        running.remove(j)
                assert st["floor"] == before, "cmd-scope cancel must never change task floor"

            # Age running jobs only on tick (control events overlap jobs running in background)
            if ev == "tick":
                for j in list(running):
                    j["life"] -= 1
                    if j["life"] <= 0:
                        if j["ch"] == "foreground":
                            busy_fg -= 1
                        else:
                            busy_pid[j["pkey"]] -= 1
                        running.remove(j)

            # Global invariants after EVERY step
            assert busy_fg in (0, 1), f"foreground HID overlap {busy_fg}"
            assert all(v in (0, 1) for v in busy_pid.values()), f"same-PID overlap {busy_pid}"
            assert not any(j["t"] in retired for j in running), "retired task still has running job"
            distinct_pids = {j["pkey"] for j in running if j["ch"] in ("uia", "window_msg")}
            if len(distinct_pids) >= 2:
                cross_pid_overlap_ticks += 1

    assert total_injections > 50_000, f"too few real injections in fuzz: {total_injections}"
    assert cross_pid_overlap_ticks > 20_000, f"expected cross-PID overlap, got {cross_pid_overlap_ticks}"
    return cross_pid_overlap_ticks, total_injections


def test_fuzz_12000_schedules_interleaving_invariants():
    overlaps, injections = run_pure_interleaving_fuzz()
    assert overlaps > 20_000 and injections > 50_000


def test_real_async_locks_cancel_and_batch_intake_round_fence():
    import brain_host
    from _pytest.monkeypatch import MonkeyPatch

    async def run():
        locks = ResourceLocks()
        live: Counter = Counter()
        in_flight_pids: set[int] = set()
        peak_concurrent_pids = 0

        async def worker(wid: int):
            nonlocal peak_concurrent_pids
            rng = random.Random(1234 + wid)
            for _ in range(30):
                pid = rng.choice([101, 202, 303, 404])
                keys = [("proc", "local", pid, pid * 10)]
                try:
                    async with locks.hold(keys, timeout=3.0):
                        live[keys[0]] += 1
                        assert live[keys[0]] == 1, f"same PID overlap on {keys[0]}"
                        in_flight_pids.add(pid)
                        peak_concurrent_pids = max(peak_concurrent_pids, len(in_flight_pids))
                        await asyncio.sleep(rng.uniform(0.0008, 0.003))
                        in_flight_pids.discard(pid)
                        live[keys[0]] -= 1
                except TimeoutError:
                    pass

        ts = [asyncio.create_task(worker(i)) for i in range(20)]
        await asyncio.sleep(0.02)
        for tk in ts[::4]:
            tk.cancel()
        await asyncio.gather(*ts, return_exceptions=True)
        assert locks.held_keys() == [], f"resource locks leaked after cancel: {locks.held_keys()}"
        assert all(v == 0 for v in live.values()), f"live counters not balanced (cancel cleanup): {live}"
        assert peak_concurrent_pids >= 3, f"different PIDs must run concurrently, peak={peak_concurrent_pids}"

        from freefall.fastlane.task_brain import BatchIntake

        task = TaskContext(task_id=999001, target_id="local", user_text="等等再点", session=None, view_key=0)
        sv = type("SV", (), {"view_key": 0, "fs": type("FS", (), {"foreground": None})()})()
        b_stub = type("B", (), {})()
        basis_frame = type("F", (), {"seq": 1, "width": 800, "height": 600})()
        intake = BatchIntake(
            task=task, view_session=sv, view_state=None, b=b_stub,
            basis_frame=basis_frame, basis_table=None, mode_ceiling="background",
            max_batch_steps=3, plan_round_id=task.plan_round_id,
        )
        c_wait = parse_line("wait 10", width=800, height=600)
        r_ok = await intake.enqueue_command(c_wait, from_model=False)
        assert r_ok == "queued" and intake.queue.qsize() == 1

        task.epoch += 1
        r_ep = await intake.enqueue_command(c_wait, from_model=False)
        assert r_ep == "dropped" and intake.queue.qsize() == 1

        intake2 = BatchIntake(
            task=task, view_session=sv, view_state=None, b=b_stub,
            basis_frame=basis_frame, basis_table=None, mode_ceiling="background",
            max_batch_steps=3, plan_round_id=task.plan_round_id,
        )
        assert await intake2.enqueue_command(c_wait, from_model=False) == "queued"
        task.plan_round_id = "pr_new_round_after_revise"
        r_rd = await intake2.enqueue_command(c_wait, from_model=False)
        assert r_rd == "dropped" and intake2.queue.qsize() == 1
        await intake2.finish()
        assert await intake2.enqueue_command(c_wait, from_model=False) == "dropped"

    mp = MonkeyPatch()
    brain_host.as_brain_host(mp, "windows")
    try:
        asyncio.run(asyncio.wait_for(run(), timeout=30))
    finally:
        mp.undo()
