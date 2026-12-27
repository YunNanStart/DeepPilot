"""L0 local reflex: turns high-confidence local intents into standard Commands.

IMPORTANT: output Commands go through the SAME `run_step_batch` + upstream `SafetyGate`
as LLM-planned commands. L0 never bypasses SafetyGate, confirmation or resource locks.
"""
from __future__ import annotations

import difflib
import re
import urllib.parse
from dataclasses import dataclass, field, replace

from freefall.commands import Command, parse_line, quote

from .instant_zh import match_instant
from .line_rules import split_type_chunks
from .resolver import CLICKABLE_ROLES, FIELD_ROLES, find_matches

MARK_ROLES = CLICKABLE_ROLES + FIELD_ROLES + ("text", "row", "cell", "slider")


def _mark_hits(name, table, *, exact_only=False):
    field = re.fullmatch(r"(.+?)(?:输入框|文本框)", name)
    if field:
        return find_matches(field[1], table, FIELD_ROLES, exact_only=True)
    direct = find_matches(name, table, CLICKABLE_ROLES + FIELD_ROLES, exact_only=True)
    return direct or find_matches(name, table, MARK_ROLES, exact_only=exact_only)


def process_table(table, table_meta: dict, pid: int):
    """Narrow lookup only. The safety assessment still receives the whole screen."""
    if table is None or not pid:
        return None
    pids = table_meta.get(table.table, {}).get("el_proc", {})
    return replace(table, elements={n: e for n, e in table.elements.items() if pids.get(str(n)) == pid})


def target_still_matches(cmd: Command, table, table_meta: dict) -> bool:
    """Validate queued local targets after an asynchronous frame/table refresh."""
    name = cmd.args.pop("_local_target", None)
    scope = cmd.args.pop("_local_pid", None)
    if scope:
        table = process_table(table, table_meta, scope)
    move = cmd.args.pop("_move_target", None)
    if move:
        name, owner, original = move
        hits = _mark_hits(name, table, exact_only=True)
        if len(hits) != 1 or hits[0][1] != original:
            return False
        return _owner(table_meta, table.table, hits[0][0]) == owner
    if not name:
        return True
    if table is None:
        return False
    old = cmd.args["table"]
    if old == table.table:
        return True
    field = cmd.verb in ("el_type", "el_focus")
    roles = FIELD_ROLES if field else CLICKABLE_ROLES if cmd.verb == "el_press" else MARK_ROLES
    hits = _mark_hits(name, table) if roles == MARK_ROLES else find_matches(name, table, roles, exact_only=field)
    n = cmd.args["el"]
    if len(hits) != 1:
        return False
    new_n, current = hits[0]
    # Merged desktop tables may renumber unchanged controls when another
    # window appears. Rebind only identical elements of the same process.
    if any(cmd.args["element"].get(k) != current.get(k)
           for k in ("role", "id", "title", "label", "x", "y", "w", "h", "enabled")):
        return False

    owner = _owner(table_meta, old, n)
    if owner != _owner(table_meta, table.table, new_n):
        return False
    if new_n != n:
        if not all(owner) or f"#{n}" not in cmd.raw:
            return False
        cmd.raw = cmd.raw.replace(f"#{n}", f"#{new_n}", 1)
    cmd.args.update(table=table.table, element=current, el=new_n)
    return True


def _owner(table_meta, key, n):
    meta = table_meta.get(key, {})
    pid = meta.get("el_proc", {}).get(str(n))
    return pid, meta.get("procs", {}).get(str(pid))


@dataclass
class ReflexResult:
    matched: bool
    commands: list[Command] = field(default_factory=list)
    note: str = ""
    fp: str = ""
    needs_clarification: bool = False


def _fp_key(text: str) -> str:
    return "fp:" + " ".join(text.split()).strip().lower()


def try_reflex(
    text: str,
    *,
    source: str,
    is_final: bool,
    table,  # ElementTable | None
    last_change_t: float = 0.0,
    now: float = 0.0,
    quiet_required_s: float = 0.12,
    fp_seen: set[str] | None = None,
    frame_width: int = 1280,
    frame_height: int = 720,
) -> ReflexResult:
    instant = match_instant(text)
    if instant is None:
        return ReflexResult(False, note="no_template")

    kind = instant["kind"]
    if kind in ("open", "show_desktop", "scroll", "move_named"):
        quiet_required_s = min(quiet_required_s, 0.06)
    if not is_final and kind in ("type_named", "focus_named", "annotate", "key_action"):
        return ReflexResult(False, note="waiting_for_complete_target")
    w = int(table.width) if table is not None else frame_width
    h = int(table.height) if table is not None else frame_height

    # Partial-speech safety gates:
    # - type_text held on partial UNLESS user explicitly said "回车" (unambiguous end-of-text delimiter!)
    # - web_search query held on un-closed partial so half a search phrase never fires early (closed clauses pass is_final=True)
    if not is_final and kind == "type_text":
        if not instant.get("enter"):
            return ReflexResult(False, note="provisional_type_held")
        if source not in ("ptt", "text") and (now - last_change_t) < quiet_required_s:
            return ReflexResult(False, note="waiting_word_stability")
    if not is_final and kind == "web_search":
        return ReflexResult(False, note="search_partial_wait_boundary")
    if not is_final and source not in ("ptt", "text"):
        if (now - last_change_t) < quiet_required_s:
            return ReflexResult(False, note="waiting_word_stability")

    fp = _fp_key(f"{kind}:{text}")
    if fp_seen is not None and fp in fp_seen:
        return ReflexResult(False, note="duplicate_instant")

    cmds: list[Command] = []
    if kind == "open":
        raw_target = instant["target"]
        low_t = raw_target.strip().lower()
        open_map = {
            "浏览器": "msedge.exe", "edge": "msedge.exe", "edge浏览器": "msedge.exe", "微软浏览器": "msedge.exe",
            "谷歌浏览器": "chrome.exe", "谷歌": "chrome.exe", "chrome": "chrome.exe", "chrome浏览器": "chrome.exe",
            "记事本": "notepad.exe", "计算器": "calc.exe", "画图": "mspaint.exe",
            "资源管理器": "explorer.exe", "文件资源管理器": "explorer.exe", "文件管理器": "explorer.exe",
            "桌面": "~/Desktop", "桌面文件夹": "~/Desktop", "电脑桌面": "~/Desktop",
        }
        # Exact map first; then general ASR adjacent-stutter dedupe + close-match for short target names
        mapped_target = open_map.get(raw_target.strip()) or open_map.get(low_t)
        if mapped_target is None and 1 <= len(low_t) <= 10:
            dd = []
            for ch in low_t:
                if not dd or dd[-1] != ch:
                    dd.append(ch)
            dkey = "".join(dd)
            mapped_target = open_map.get(dkey)
            if mapped_target is None:
                close = difflib.get_close_matches(dkey, list(open_map.keys()), n=1, cutoff=0.7)
                if close and len(close[0]) >= 2:
                    mapped_target = open_map[close[0]]
        if mapped_target is None:
            mapped_target = raw_target
        known_app_target = mapped_target != raw_target
        if not is_final:
            # Never open half-spoken unknown app names ("打开记") on partial speech; known apps still need word stability.
            if not known_app_target:
                return ReflexResult(False, note="open_partial_unknown_app_wait_final")
            if (now - last_change_t) < quiet_required_s:
                return ReflexResult(False, note="waiting_word_stability")
        line = f"open {quote(mapped_target)}"
        c = parse_line(line, width=w, height=h, elements=table)
        if isinstance(c, Command):
            cmds = [c]
    elif kind == "web_search":
        q_enc = urllib.parse.quote(instant["query"])
        url = f"https://www.bing.com/search?q={q_enc}"
        c = parse_line(f"open {quote(url)}", width=w, height=h, elements=table)
        if isinstance(c, Command):
            cmds = [c]
    elif kind == "show_desktop":
        c = parse_line("press win+d", width=w, height=h, elements=table)
        if isinstance(c, Command):
            cmds = [c]
    elif kind == "scroll":
        direction = instant["direction"]
        amt = int(instant["amount"])
        delta = 120 * amt
        x, y = w // 2, h // 2
        dx, dy = (0, 0)
        if direction == "下":
            dy = delta
        elif direction == "上":
            dy = -delta
        elif direction == "右":
            dx = delta
        else:
            dx = -delta
        c = parse_line(f"scroll {x} {y} {dx} {dy}", width=w, height=h)
        if isinstance(c, Command):
            cmds = [c]
    elif kind in ("type_named", "focus_named"):
        matches = find_matches(instant["name"], table, FIELD_ROLES, exact_only=True)
        if len(matches) != 1:
            return ReflexResult(False, note="field_not_unique", needs_clarification=True)
        n = matches[0][0]
        line = f"focus #{n}" if kind == "focus_named" else f"type #{n} {quote(instant['text'])}"
        c = parse_line(line, width=w, height=h, elements=table)
        if isinstance(c, Command):
            c.args["_local_target"] = instant["name"]
            if instant.get("overwrite"):
                c.args["overwrite"] = True
            cmds = [c]
    elif kind == "annotate":
        # Resolve every name against the same table before showing the first mark.
        used = set()
        names = instant["names"]
        for i, name in enumerate(names, 1):
            matches = _mark_hits(name, table)
            if not matches and i == 1 and source in ("local_asr", "ptt") and text.startswith("标注"):
                # An acoustic echo of 注 can become 住 or 注册. Only recover a
                # literal, unique visible suffix if the prefix isn't a target too.
                echo = re.fullmatch(r"(住|注册|注{1,2})(.{2,})", name)
                if echo and not _mark_hits(echo[1], table, exact_only=True):
                    matches = _mark_hits(echo[2], table, exact_only=True)
                    name = echo[2]
            if len(matches) != 1 or matches[0][0] in used:
                return ReflexResult(False, note="annotation_not_unique", needs_clarification=True)
            n = matches[0][0]
            used.add(n)
            label = f"{i}. {name}" if len(names) > 1 else name
            line = f"{instant['shape']} #{n} {quote(label)}"
            if instant["color"]:
                line += f" color={instant['color']}"
            c = parse_line(line, width=w, height=h, elements=table)
            if not isinstance(c, Command):
                return ReflexResult(False, note="parse_failed")
            c.args["frame_wh"] = (w, h)
            c.args["_local_target"] = name
            cmds.append(c)
    elif kind == "move_named":
        hits = _mark_hits(instant["name"], table, exact_only=True)
        if len(hits) != 1:
            return ReflexResult(False, note="move_not_unique", needs_clarification=True)
        n, el = hits[0]
        x, y = el["x"] + el["w"] // 2, el["y"] + el["h"] // 2
        c = parse_line(f"move {x} {y}", width=w, height=h, elements=table)
        if isinstance(c, Command):
            c.args["_move_n"] = n
            cmds = [c]
    elif kind == "click_named":
        matches = find_matches(instant["name"], table)
        if len(matches) != 1:
            directional = re.match(r"^(?:最[左右上下]|[左右上下][边侧面方])", instant["name"])
            return ReflexResult(False, note="ambiguous_or_missing_target",
                                needs_clarification=len(matches) > 1 or bool(directional))
        n = matches[0][0]
        c = parse_line(f"press #{n}", width=w, height=h, elements=table)
        if isinstance(c, Command):
            c.args["_local_target"] = instant["name"]
            cmds = [c]
    elif kind == "key_action":
        c = parse_line(f"press {instant['combo']}", width=w, height=h)
        if isinstance(c, Command):
            cmds = [c]
    elif kind == "type_text":
        pieces = split_type_chunks(instant["text"], 100)
        for piece in pieces:
            c = parse_line(f"type {quote(piece)}", width=w, height=h)
            if isinstance(c, Command):
                cmds.append(c)
        if instant.get("enter"):
            c_ret = parse_line("press Return", width=w, height=h)
            if isinstance(c_ret, Command):
                cmds.append(c_ret)

    if not cmds:
        return ReflexResult(False, note="parse_failed")

    if fp_seen is not None:
        fp_seen.add(fp)
        if len(fp_seen) > 128:
            # Bound memory (arbitrary drop of half on overflow of dedupe cache)
            for old in list(fp_seen)[:64]:
                fp_seen.discard(old)
    return ReflexResult(True, commands=cmds, note=f"l0_{kind}", fp=fp)
