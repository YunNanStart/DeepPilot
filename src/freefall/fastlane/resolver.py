"""Local element name resolver for fast zero-LLM targeting (never guesses among candidates)."""
from __future__ import annotations

import re
import unicodedata
from typing import Any

from freefall.elements import SECURE_ROLES, ElementTable, element_name

CLICKABLE_ROLES = ("button", "link", "tab", "menuitem", "checkbox", "radio")
FIELD_ROLES = ("field", "combobox")
_POSITION = re.compile(r"^(?:最?([左右上下])(?:边|侧|面|方)|最([左右上下]))的?\s*(.+)$")


def normalize_name(text: str) -> str:
    s = unicodedata.normalize("NFKC", str(text or ""))
    s = re.sub(r"\(&[a-zA-Z0-9]\)$", "", s.strip())
    s = s.replace("&", "")  # strip Windows mnemonic accelerator marker (e.g. "&Save")
    s = re.sub(r"[\s\"'“”‘’\[\]【】]+", "", s)
    return s.lower()


def find_matches(
    target_name: str,
    table: ElementTable | None,
    roles: tuple[str, ...] = CLICKABLE_ROLES,
    *,
    exact_only: bool = False,
) -> list[tuple[int, dict]]:
    if table is None:
        return []
    pos = _POSITION.match(target_name.strip())
    nt = normalize_name(pos[3] if pos else target_name)
    if not nt:
        return []

    pool: list[tuple[int, dict, str]] = []
    for n, el in table.elements.items():
        if not isinstance(el, dict) or n < 1:
            continue
        if el.get("enabled") is False or el.get("role") in SECURE_ROLES or el.get("offscreen"):
            continue
        role = str(el.get("role") or "")
        if roles and role not in roles:
            continue
        raw_name = element_name(el) or ""
        nn = normalize_name(raw_name)
        if nn:
            pool.append((int(n), el, nn))

    exact = [(n, el) for (n, el, nn) in pool if nn == nt]
    if pos:
        # A directional qualifier is meaningful only for distinct, non-overlapping
        # exact matches. Never choose by table order or a one-pixel difference.
        if len(exact) < 2:
            return []
        side = pos[1] or pos[2]
        axis, extent = ("x", "w") if side in "左右" else ("y", "h")
        sign = 1 if side in "左上" else -1
        ordered = sorted(exact, key=lambda pair: sign * (2 * pair[1][axis] + pair[1][extent]))
        first = ordered[0][1]
        edge = first[axis] + (first[extent] if sign == 1 else 0)
        for _, other in ordered[1:]:
            near = other[axis] + (other[extent] if sign == -1 else 0)
            if sign * (near - edge) < 0:
                return []
        return ordered[:1]
    if exact or exact_only or len(nt) < 2:
        return exact
    return [(n, el) for n, el, nn in pool if nt in nn]


def match_unique(target_name: str, table: ElementTable | None, roles: tuple[str, ...] = CLICKABLE_ROLES) -> int | None:
    matches = find_matches(target_name, table, roles)
    if len(matches) == 1:
        return int(matches[0][0])
    return None
