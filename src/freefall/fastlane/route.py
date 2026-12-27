"""Deterministic step routing matrix: model Command -> channel, locks and timeouts."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from freefall import draw
from freefall.commands import ELEMENT_REF_VERBS, Command

MODIFIER_LIKE = ("ctrl", "control", "shift", "alt", "option", "cmd", "win", "meta", "super")


@dataclass
class RouteResult:
    channel: str  # "foreground" | "uia" | "window_msg" | "local"
    mode_label: str  # "dry-run" | "background" | "drive"
    effective_mode: str  # for b.cfg.background: "background" when uia/window_msg else "drive"
    pid: int | None = None
    pid_start: int | None = None
    resource_keys: list[tuple] = field(default_factory=list)
    settle_hint: str = "normal"
    timeout_ms: int = 1000
    blocked: bool = False
    block_reason: str = ""
    local_kind: str = ""  # "say" | "note" | "inspect" | "done" | "draw" | ""


def _blocked(reason: str, channel: str = "foreground") -> RouteResult:
    return RouteResult(
        channel=channel,
        mode_label="background" if channel != "foreground" else "drive",
        effective_mode="background" if channel != "foreground" else "drive",
        blocked=True,
        block_reason=reason,
    )


def _el_table_meta(table_meta: dict[str, Any] | None, table_id: str | None) -> dict[str, Any]:
    if not table_meta or not table_id:
        return {}
    return table_meta.get(table_id) or {}


def _is_password(el: dict | None) -> bool:
    return bool(el and el.get("role") == "password")


def route(
    cmd: Command,
    basis_table: Any,
    table_meta: dict[str, Any] | None,
    mode_ceiling: str,
    *,
    target_id: str = "local",
    view_pid: int | None = None,
    view_pid_start: int | None = None,
) -> RouteResult:
    """Map a parsed Command to a channel and ResourceKeys. Model never picks `channel` itself."""
    v = cmd.verb
    dry = mode_ceiling == "dry-run"

    # Local overlay / metadata verbs never inject input
    if v in draw.ALL_DRAW_VERBS:
        return RouteResult("local", "dry-run" if dry else "background", "background", local_kind="draw", settle_hint="none", timeout_ms=500)
    if v in ("say", "note", "inspect", "done"):
        return RouteResult(
            "local",
            "dry-run" if dry else ("background" if mode_ceiling == "background" else "drive"),
            "background",
            local_kind=v,
            settle_hint="none",
            timeout_ms=500,
        )
    if v == "wait":
        return RouteResult("local", "dry-run" if dry else "drive", "drive", local_kind="wait", settle_hint="none", timeout_ms=int(min(max(0, cmd.args.get("ms", 0)), 500)))

    if mode_ceiling == "guide":
        return _blocked("route_rejected: guide mode never injects input")
    if v in ("point", "point_at", "el_point", "copy", "task"):
        return _blocked(f"route_rejected: verb {v!r} is not supported in FastLane")

    # Element reference commands (el_press / el_type / el_focus)
    if v in ELEMENT_REF_VERBS:
        el = basis_table.get(cmd.args.get("el")) if basis_table is not None else cmd.args.get("element")
        n = cmd.args.get("el")
        if el is None or n is None:
            return _blocked(f"route_rejected: element #{n} is not in the current visible table")
        if el.get("enabled") is False and v != "el_focus":
            return _blocked("route_rejected: element_disabled")
        t_id = cmd.args.get("table") or (basis_table.table if basis_table is not None else "")
        meta = _el_table_meta(table_meta, t_id)
        el_proc = meta.get("el_proc", {})
        el_act = meta.get("el_act", {})
        procs = meta.get("procs", {})
        pid = el_proc.get(str(n)) or view_pid
        pid_start = procs.get(str(pid)) if pid is not None else None
        if pid_start is None and pid is not None and pid == view_pid:
            pid_start = view_pid_start
        acts = list(el_act.get(str(n), []))
        role = el.get("role", "")

        if v == "el_type":
            if _is_password(el):
                return _blocked("password_manual_only: password fields must be typed by the user", "foreground")
            if "set_value" in acts and pid is not None and pid_start is not None:
                return RouteResult(
                    "uia",
                    "dry-run" if dry else "background",
                    "background",
                    pid=pid,
                    pid_start=pid_start,
                    resource_keys=[("proc", target_id, int(pid), int(pid_start))],
                    settle_hint="fast",
                    timeout_ms=1000,
                )
            if mode_ceiling in ("drive", "dry-run"):
                return RouteResult(
                    "foreground",
                    "dry-run" if dry else "drive",
                    "drive",
                    pid=pid,
                    pid_start=pid_start,
                    resource_keys=[("fg", target_id)],
                    settle_hint="normal",
                    timeout_ms=1000,
                )
            return _blocked("route_rejected: field lacks set_value and foreground is not allowed")

        if v == "el_focus":
            if mode_ceiling in ("drive", "dry-run"):
                return RouteResult(
                    "foreground",
                    "dry-run" if dry else "drive",
                    "drive",
                    pid=pid,
                    pid_start=pid_start,
                    resource_keys=[("fg", target_id)],
                    settle_hint="fast",
                    timeout_ms=1000,
                )
            return _blocked("route_rejected: focus requires foreground/drive ceiling")

        # el_press
        if _is_password(el):
            if mode_ceiling in ("drive", "dry-run"):
                return RouteResult(
                    "foreground",
                    "dry-run" if dry else "drive",
                    "drive",
                    pid=pid,
                    pid_start=pid_start,
                    resource_keys=[("fg", target_id)],
                    settle_hint="normal",
                    timeout_ms=1000,
                )
            return _blocked("route_rejected: focusing password field requires drive ceiling")

        field_like = role in ("field", "combobox", "document")
        modern = any(a in acts for a in ("invoke", "toggle", "select", "expand"))
        legacy_ok = ("default_action" in acts) and not modern
        has_bg_press = (not field_like) and (modern or legacy_ok)
        if has_bg_press and pid is not None and pid_start is not None:
            return RouteResult(
                "uia",
                "dry-run" if dry else "background",
                "background",
                pid=pid,
                pid_start=pid_start,
                resource_keys=[("proc", target_id, int(pid), int(pid_start))],
                settle_hint="fast",
                timeout_ms=1000,
            )
        if mode_ceiling in ("drive", "dry-run"):
            return RouteResult(
                "foreground",
                "dry-run" if dry else "drive",
                "drive",
                pid=pid,
                pid_start=pid_start,
                resource_keys=[("fg", target_id)],
                settle_hint="normal",
                timeout_ms=1000,
            )
        return _blocked("route_rejected: element has no background press pattern and foreground disallowed")

    # Bare `type "..."` always uses global keyboard focus (foreground only)
    if v == "type":
        if mode_ceiling in ("drive", "dry-run"):
            return RouteResult(
                "foreground",
                "dry-run" if dry else "drive",
                "drive",
                pid=view_pid,
                pid_start=view_pid_start,
                resource_keys=[("fg", target_id)],
                settle_hint="fast",
                timeout_ms=1000,
            )
        return _blocked("route_rejected: bare type_text needs foreground focus (ceiling disallows)")

    if v == "open":
        if mode_ceiling in ("drive", "dry-run"):
            return RouteResult(
                "foreground",
                "dry-run" if dry else "drive",
                "drive",
                resource_keys=[("fg", target_id)],
                settle_hint="patient",
                timeout_ms=1500,
            )
        return _blocked("route_rejected: open requires drive ceiling (avoid background focus steal)")

    if (v == "hold" and cmd.args.get("key") == "mouse") or (v == "release" and cmd.args.get("key") in ("all", "mouse")):
        if mode_ceiling in ("drive", "dry-run"):
            return RouteResult(
                "foreground",
                "dry-run" if dry else "drive",
                "drive",
                resource_keys=[("fg", target_id)],
                settle_hint="none",
                timeout_ms=800,
            )
        return _blocked(f"route_rejected: {v} not allowed in background ceiling")

    if v == "move":
        if mode_ceiling in ("drive", "dry-run"):
            return RouteResult(
                "foreground",
                "dry-run" if dry else "drive",
                "drive",
                resource_keys=[("fg", target_id)],
                settle_hint="none",
                timeout_ms=600,
            )
        return _blocked("route_rejected: move not allowed in background ceiling")

    # Pointer clicks / scroll / drag / hotkey press
    if v in ("click", "double", "scroll", "drag", "press"):
        if mode_ceiling in ("drive", "dry-run"):
            hint = "normal" if v == "drag" else "fast"
            tms = 1200 if v == "drag" else 900
            return RouteResult(
                "foreground",
                "dry-run" if dry else "drive",
                "drive",
                pid=view_pid,
                pid_start=view_pid_start,
                resource_keys=[("fg", target_id)],
                settle_hint=hint,
                timeout_ms=tms,
            )
        # Restricted window_msg fallback in background ceiling
        pid = view_pid
        pid_start = view_pid_start
        allowed_wmsg = False
        if v in ("click", "double", "scroll"):
            allowed_wmsg = True
        elif v == "press":
            keys = list(cmd.args.get("keys", []))
            if len(keys) == 1:
                kl = str(keys[0]).lower()
                if not any(m in kl for m in MODIFIER_LIKE):
                    allowed_wmsg = True
        if allowed_wmsg and pid is not None and pid_start is not None and cmd.verb not in ("drag", "type"):
            return RouteResult(
                "window_msg",
                "background",
                "background",
                pid=int(pid),
                pid_start=int(pid_start),
                resource_keys=[("proc", target_id, int(pid), int(pid_start))],
                settle_hint="fast",
                timeout_ms=800,
            )
        return _blocked("route_rejected: foreground disallowed and window_msg preconditions not met")

    return _blocked(f"route_rejected: unhandled verb {v!r}")
