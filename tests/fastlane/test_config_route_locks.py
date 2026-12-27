# -*- coding: utf-8 -*-
"""Tests for FastLaneConfig, safe local key loading, route matrix and ResourceLocks."""
import asyncio
import json
import time

import pytest

from freefall.commands import Command, parse_line
from freefall.elements import ElementTable
from freefall.fastlane.config import FastLaneConfig, MissingPlannerKey
from freefall.fastlane.locks import LockAcquireTimeout, ResourceLocks
from freefall.fastlane.route import route


def _table():
    els = {
        1: {"role": "button", "title": "确定", "x": 10, "y": 10, "w": 50, "h": 20},
        2: {"role": "field", "title": "姓名", "x": 10, "y": 40, "w": 100, "h": 20},
        3: {"role": "password", "x": 10, "y": 70, "w": 100, "h": 20},
        4: {"role": "button", "title": "无pattern按钮", "x": 10, "y": 100, "w": 50, "h": 20},
    }
    return ElementTable(table="t1", frame_seq=5, width=800, height=600, elements=els)


def _meta():
    return {
        "t1": {
            "topology_rev": 1,
            "procs": {"100": 999},
            "el_proc": {"1": 100, "2": 100, "3": 100, "4": 100},
            "el_act": {
                "1": ["invoke"],
                "2": ["set_value"],
                "3": ["set_value"],
                "4": [],
            },
        }
    }


def test_config_key_resolution_priority(tmp_path, monkeypatch):
    monkeypatch.delenv("FASTLANE_MODEL_API_KEY", raising=False)
    settings = tmp_path / "settings.json"
    settings.write_text(
        json.dumps({"api_keys": [{"id": "11111111-1111-1111-1111-111111111111", "key": "local-secret-key-abcdef0123456789"}]}),
        encoding="utf-8",
    )
    cfg = FastLaneConfig(wb_proxy_settings_path=str(settings))
    assert cfg.model_api_key() == "local-secret-key-abcdef0123456789"
    # Must never appear in repr
    assert "local-secret-key" not in repr(cfg)

    monkeypatch.setenv("FASTLANE_MODEL_API_KEY", "env-key-xyz")
    assert cfg.model_api_key() == "env-key-xyz"

    cfg2 = FastLaneConfig(planner_api_key="explicit-key", wb_proxy_settings_path=str(settings))
    assert cfg2.model_api_key() == "explicit-key"


def test_config_missing_key_and_validation(tmp_path, monkeypatch):
    monkeypatch.delenv("FASTLANE_MODEL_API_KEY", raising=False)
    # Avoid .env or real proxy fallback reading host files by pointing cwd to tmp
    monkeypatch.chdir(tmp_path)
    cfg = FastLaneConfig(wb_proxy_settings_path=str(tmp_path / "missing.json"))
    cfg.wb_proxy_settings_path = str(tmp_path / "missing.json")
    monkeypatch.setattr("freefall.fastlane.config.FastLaneConfig.model_api_key", FastLaneConfig.model_api_key)
    # dotenv load_dotenv searches cwd upward; tmp_path has no .env
    with pytest.raises(MissingPlannerKey):
        cfg.model_api_key()

    with pytest.raises(ValueError):
        FastLaneConfig(planner_strategy="bogus")
    with pytest.raises(ValueError):
        FastLaneConfig(max_type_chunk=101)


def test_route_matrix_elements_and_passwords():
    t = _table()
    m = _meta()
    c1 = parse_line("press #1", width=800, height=600, elements=t)
    r1 = route(c1, t, m, "background")
    assert (r1.channel, r1.mode_label, r1.resource_keys) == ("uia", "background", [("proc", "local", 100, 999)])

    # c2 set_value -> uia
    c2 = parse_line('type #2 "hello"', width=800, height=600, elements=t)
    r2 = route(c2, t, m, "background")
    assert r2.channel == "uia"

    # password type even in drive -> blocked password_manual_only (never secure_field)
    c3 = parse_line('type #3 "secret"', width=800, height=600, elements=t)
    r3 = route(c3, t, m, "drive")
    assert r3.blocked and r3.block_reason.startswith("password_manual_only")
    assert not r3.block_reason.startswith("secure_field")

    # password press focus allowed in drive foreground, blocked in background ceiling
    cp = parse_line("press #3", width=800, height=600, elements=t)
    rp_drive = route(cp, t, m, "drive")
    assert not rp_drive.blocked and rp_drive.channel == "foreground"
    rp_bg = route(cp, t, m, "background")
    assert rp_bg.blocked

    # element #4 without patterns -> foreground in drive, blocked in background
    c4 = parse_line("press #4", width=800, height=600, elements=t)
    assert route(c4, t, m, "drive").channel == "foreground"
    assert route(c4, t, m, "background").blocked

    # bare type never goes to uia
    ct = parse_line('type "hi"', width=800, height=600)
    assert route(ct, t, m, "drive").channel == "foreground"
    assert route(ct, t, m, "background").blocked

    # pixel click in drive -> foreground with fg lock
    cc = parse_line("click 120 150", width=800, height=600)
    rc = route(cc, t, m, "drive")
    assert rc.channel == "foreground" and rc.resource_keys == [("fg", "local")]

    # open blocked in background ceiling, patient settle in drive
    co = parse_line('open "notepad"', width=800, height=600)
    assert route(co, t, m, "background").blocked
    ro = route(co, t, m, "drive")
    assert ro.channel == "foreground" and ro.settle_hint == "patient"

    # forbidden verbs blocked
    for line in ("point 10 20", "hold ctrl"):
        cb = parse_line(line, width=800, height=600)
        if cb is not None and hasattr(cb, "verb"):
            assert route(cb, t, m, "drive").blocked


def test_resource_locks_sorted_no_deadlock_and_serialized():
    asyncio.run(_run_lock_test())


async def _run_lock_test():
    locks = ResourceLocks()
    order_log = []

    async def worker(name, keys, hold_s):
        async with locks.hold(keys, timeout=2.0):
            order_log.append(("start", name))
            await asyncio.sleep(hold_s)
            order_log.append(("end", name))

    # Opposite acquisition orders: sorted internally -> no deadlock, serialized overlap
    t1 = asyncio.create_task(worker("A", [("proc", "x", 1, 1), ("fg", "local")], 0.06))
    await asyncio.sleep(0.005)
    t2 = asyncio.create_task(worker("B", [("fg", "local"), ("proc", "x", 1, 1)], 0.01))
    await asyncio.gather(t1, t2)
    assert order_log[0] == ("start", "A")
    assert order_log[1] == ("end", "A")  # B could not interleave while A held shared keys

    # Disjoint locks run concurrently
    t0 = time.monotonic()
    async with locks.hold([("proc", "x", 1, 1)]):
        async def other():
            async with locks.hold([("proc", "x", 2, 2)]):
                await asyncio.sleep(0.05)
        await asyncio.gather(asyncio.sleep(0.05), other())
    assert time.monotonic() - t0 < 0.12

    # Timeout raises LockAcquireTimeout
    async with locks.hold([("fg", "local")]):
        with pytest.raises(LockAcquireTimeout):
            async with locks.hold([("fg", "local")], timeout=0.05):
                pass
