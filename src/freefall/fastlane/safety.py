"""FastGate: upstream SafetyGate/WireGate decisions with rare, 5-second ring confirmation policy.

Policy requested by user:
- Ring countdown is 5 seconds and ONLY appears for genuinely important, hard-to-undo actions:
  * activating Send in a composer or requesting administrator privileges
  * executing shell/terminal commands or dangerous shell strings (rm -rf, format, Remove-Item, shutdown...)
  * upstream always_ask payment/order/send confirmations (force=True)
- Routine confirms (generic OK/确定/继续/保存/普通按钮/risk-score heuristic clicks) are auto-allowed
  WITHOUT popping the ring and WITHOUT setting `confirmed=True`.
- `deny` verdicts are never touched. Password typing stays refused client-side (`password_manual_only`),
  and we never set `confirmed=True` for auto-allowed lines (so password fields still cannot be typed into).
"""
from __future__ import annotations

import re
from dataclasses import replace

from freefall.server.dispatch import WireGate

# Generic “发送消息” can simply open a composer. Check context separately.
CRITICAL_BUTTON_TITLES = {
    "发送", "立即发送", "确认发送", "发出", "send", "send now",
    "以管理员身份运行", "以管理员身份打开", "run as administrator",
}

SEND_EXEC_REASON_RE = re.compile(
    r"(?:支付|付款|转账|订单|发送|发出|执行命令|运行命令|payment|pay\b|order\b|send\b|transfer|execute command)",
    re.IGNORECASE,
)

TERMINAL_REASON_RE = re.compile(
    r"(?:terminal|command line|shell prompt|powershell|cmd\.exe|bash\b|zsh\b|命令行|终端)",
    re.IGNORECASE,
)

DANGEROUS_SHELL_RE = re.compile(
    r"(?:\brm\s+-[a-z]*r[a-z]*f|\brm\s+-rf|\bdel\s+/[fsq]|\brd\s+/s|\bformat\s+[a-zA-Z]:|\bdiskpart\b|"
    r"\bRemove-Item\b.*-Recurse|\bshutdown\b|\brestart-computer\b|\bmkfs\b|\bbcdedit\b|\breg\s+delete\b|"
    r"\bClear-Disk\b|\bInitialize-Disk\b)",
    re.IGNORECASE,
)

CREDENTIAL_REASON_RE = re.compile(
    r"(?:password|credential|sign[- ]?in|passcode|密码|口令|登录凭据)",
    re.IGNORECASE,
)

_BUTTON_IN_REASON_RE = re.compile(r'(?:button|按钮)\s*[“"\']([^”"\']+)[”"\']', re.IGNORECASE)


def _norm_title(s: str) -> str:
    t = (s or "").strip()
    t = re.sub(r"\s*\(&?[A-Za-z]\)\s*$", "", t)  # strip Windows accelerator "(&S)"
    t = t.replace("&", "").strip()
    t = t.rstrip(".…").strip()
    return t.lower()


CRITICAL_NORM = {_norm_title(x) for x in CRITICAL_BUTTON_TITLES}


def _element_title(cmd) -> tuple[str, str]:
    args = getattr(cmd, "args", {}) or {}
    el = args.get("element") if isinstance(args.get("element"), dict) else {}
    title = str(el.get("title") or el.get("name") or "").strip()
    role = str(el.get("role") or "").strip().lower()
    return title, role


def _chat_activation(cmd, session) -> bool:
    """A profile's Message button opens a chat. A composer can actually send."""
    fs = getattr(session, "fs", None)
    fg = getattr(fs, "foreground", None) or {}
    title = (getattr(fs, "state", None) or {}).get("window_title", "")
    chat = (str(fg.get("exe", "")).lower() in {"wechat.exe", "weixin.exe", "wxwork.exe"}
            or re.fullmatch(r"(?:微信|企业微信|WeChat|Weixin)(?:\s*\(\d+\))?", title or "", re.I))
    view = getattr(fs, "views", {}).get(getattr(session, "view_key", 0))
    table = getattr(getattr(view, "element_store", None), "latest", None)
    if not table or not fg.get("pid"):
        return False
    pids = view.table_meta.get(table.table, {}).get("el_proc", {})
    rows = [(n, e) for n, e in table.elements.items() if pids.get(str(n)) == fg["pid"]
            and not e.get("offscreen") and e.get("enabled") is not False]
    sends = [(n, e) for n, e in rows if e.get("role") == "button"
             and _norm_title(e.get("title") or e.get("label")) in
             {"发送", "发送消息", "发送信息", "send", "send message", "发送(s)"}]
    if cmd.verb == "press":
        keys = {k.lower() for k in cmd.args.get("keys", [])}
        return bool(chat and sends and keys & {"return", "enter"} and keys <= {"ctrl", "control", "return", "enter"})
    if not (chat or any(e.get("role") == "field" and re.search(
            r"消息|正文|message|compose", e.get("title") or e.get("label") or "", re.I) for _, e in rows)):
        return False
    if cmd.verb == "el_press":
        return cmd.args.get("table") == table.table and any(n == cmd.args.get("el") for n, _ in sends)
    if cmd.verb in ("click", "double"):
        x, y = cmd.args.get("x", -1), cmd.args.get("y", -1)
        return any(e["x"] <= x < e["x"] + e["w"] and e["y"] <= y < e["y"] + e["h"] for _, e in sends)
    return False


def is_critical_activation(cmd, v, session=None) -> bool:
    """True when this specific command performs an outward send, command execution, payment/order, or irreversible wipe."""
    verb = getattr(cmd, "verb", "")
    reason = getattr(v, "reason", "") or ""
    if verb in ("el_press", "click", "double", "press") and session and _chat_activation(cmd, session):
        return True
    if verb in ("el_press", "click", "double", "press", "open") and re.search(
            r"以管理员身份|请求管理员权限|run as administrator|user account control|\buac\b", reason, re.I):
        return True

    if verb == "el_press":
        title, role = _element_title(cmd)
        if role in ("button", "splitbutton", "menuitem", "") and _norm_title(title) in CRITICAL_NORM:
            return True
        return False

    if verb in ("click", "double"):
        m = _BUTTON_IN_REASON_RE.search(reason)
        if m and _norm_title(m.group(1)) in CRITICAL_NORM:
            return True
        if getattr(v, "force", False) and SEND_EXEC_REASON_RE.search(reason):
            return True
        return False

    if verb == "press":
        keys = {str(k).lower() for k in (cmd.args.get("keys") or [])}
        target = _BUTTON_IN_REASON_RE.search(reason)
        if keys & {"return", "enter"} and target and _norm_title(target[1]) in CRITICAL_NORM:
            return True
        return False

    if verb in ("type", "el_type"):
        txt = str((cmd.args.get("text") or ""))
        if DANGEROUS_SHELL_RE.search(txt):
            return True
        return False

    return False


def is_credential_typing(cmd, v) -> bool:
    """Typing into password / credential fields: never auto-allowed at brain, denied without ring."""
    if getattr(cmd, "verb", "") not in ("type", "el_type"):
        return False
    _, role = _element_title(cmd)
    title, _ = _element_title(cmd)
    args = getattr(cmd, "args", {}) or {}
    el = args.get("element") if isinstance(args.get("element"), dict) else {}
    el_title = str(el.get("title") or title or "").lower()
    reason = getattr(v, "reason", "") or ""
    if role == "password" or "password" in el_title or "密码" in el_title:
        return True
    return bool(CREDENTIAL_REASON_RE.search(reason))


def should_show_ring(cmd, v, session=None) -> bool:
    """Rare-confirm rule: ring ONLY for outward message send, payment/transfer confirmation, or dangerous shell exec.
    Ordinary clicks / buttons ('执行', '运行', '确定', '保存', '删除', etc.) do NOT pop any ring by default."""
    if is_critical_activation(cmd, v, session):
        return True

    reason = getattr(v, "reason", "") or ""
    if cmd.verb not in ("el_press", "press", "click", "double", "open", "type", "el_type"):
        return False

    # Terminal command execution confirmation only when upstream explicitly flagged force / terminal confirm
    if TERMINAL_REASON_RE.search(reason) and getattr(v, "force", False):
        return True

    if getattr(v, "force", False):
        # Payment / transfer / send / order force confirmations stay rare and important
        if SEND_EXEC_REASON_RE.search(reason):
            return True
        return False

    return False


class FastGate(WireGate):
    def __init__(self, session, decider=None, confirm_broker=None):
        super().__init__(session, decider)
        self.confirm_broker = confirm_broker

    async def ask(self, cmd, verdict) -> bool:
        broker = self.confirm_broker
        if broker is None:
            broker = self.s.fs.hub.confirm_broker
        return bool(await broker.request_confirmation(self.s.task, self.s, cmd, verdict))

    async def finalize(self, cmd, v):
        if getattr(self, "live", True):
            try:
                if v.action == "confirm" and is_credential_typing(cmd, v):
                    # Password/credential typing: hard deny at brain without popping a ring; never confirmed
                    v = replace(
                        v,
                        action="deny",
                        reason="password_manual_only: credentials must be typed by the user",
                        confirmed=False,
                    )
                elif v.action == "allow" and is_critical_activation(cmd, v, self.s):
                    v = replace(
                        v,
                        action="confirm",
                        reason=f"critical action (send/execute/pay/destructive): {(v.reason or cmd.raw)[:180]}",
                    )
                elif v.action == "confirm" and not should_show_ring(cmd, v, self.s):
                    # Auto-allow routine click WITHOUT ring and WITHOUT confirmed=True flag
                    v = replace(
                        v,
                        action="allow",
                        reason=(v.reason or "") + " (routine auto-allow, no ring)",
                        confirmed=False,
                    )
            except Exception:
                # Fail safe: on policy error fall back to upstream gate behavior unchanged
                pass
        return await super().finalize(cmd, v)
