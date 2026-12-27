# -*- coding: utf-8 -*-
"""Shared helpers for real desktop / real model / real Chinese-voice E2E runs on Windows."""
from __future__ import annotations

import ctypes
import json
import os
import socket
import subprocess
import sys
import threading
import time
import wave
from ctypes import wintypes
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[2]
VENV_PY = str(ROOT / ".venv" / "Scripts" / "python.exe")
WINLIVE_EXE = r"D:\ft-target\release\freefall-winlive.exe"
FIXTURE_EXE = r"D:\ft-target\release\winlive-fixture.exe"
UiaDUMP_PS1 = str(ROOT / "scripts" / "uia_dump.ps1")
SYNTH_PS1 = str(ROOT / "scripts" / "synth_zh.ps1")

u32 = ctypes.windll.user32
k32 = ctypes.windll.kernel32

# Proper 64-bit signatures
u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
u32.GetWindowTextW.restype = ctypes.c_int
u32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
u32.GetWindowTextLengthW.restype = ctypes.c_int
u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
u32.GetWindowThreadProcessId.restype = wintypes.DWORD
u32.IsWindowVisible.argtypes = [wintypes.HWND]
u32.IsWindowVisible.restype = wintypes.BOOL
u32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
u32.GetWindow.restype = wintypes.HWND
u32.SetForegroundWindow.argtypes = [wintypes.HWND]
u32.SetForegroundWindow.restype = wintypes.BOOL
u32.BringWindowToTop.argtypes = [wintypes.HWND]
u32.BringWindowToTop.restype = wintypes.BOOL
u32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
u32.ShowWindow.restype = wintypes.BOOL
u32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
u32.AttachThreadInput.restype = wintypes.BOOL
u32.GetForegroundWindow.restype = wintypes.HWND
u32.GetDlgItem.argtypes = [wintypes.HWND, ctypes.c_int]
u32.GetDlgItem.restype = wintypes.HWND
u32.SetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
u32.SetWindowTextW.restype = wintypes.BOOL
u32.SendMessageTimeoutW.argtypes = [
    wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_void_p,
    wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t),
]
u32.SendMessageTimeoutW.restype = wintypes.BOOL
u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t]
u32.PostMessageW.restype = wintypes.BOOL
u32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
u32.FindWindowExW.restype = wintypes.HWND
u32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
u32.GetAsyncKeyState.argtypes = [ctypes.c_int]
u32.GetAsyncKeyState.restype = ctypes.c_short
u32.SendInput.argtypes = [wintypes.UINT, ctypes.c_void_p, ctypes.c_int]
u32.SendInput.restype = wintypes.UINT
u32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
u32.OpenInputDesktop.restype = wintypes.HANDLE
u32.CloseDesktop.argtypes = [wintypes.HANDLE]
k32.GetCurrentThreadId.restype = wintypes.DWORD

WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)


def desktop_unlocked() -> bool:
    h = u32.OpenInputDesktop(0, False, 0x0100)
    if h:
        u32.CloseDesktop(h)
        return True
    return False


def find_top_windows(pid: int | None = None, title_sub: str | None = None) -> list[tuple[int, int, str]]:
    out: list[tuple[int, int, str]] = []

    def cb(hwnd, _):
        try:
            if not u32.IsWindowVisible(hwnd):
                return True
            buf = ctypes.create_unicode_buffer(512)
            u32.GetWindowTextW(hwnd, buf, 512)
            t = buf.value
            p = wintypes.DWORD()
            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
            if pid is not None and p.value != pid:
                return True
            if title_sub is not None and title_sub.lower() not in t.lower():
                return True
            if t or title_sub is not None:
                out.append((int(hwnd), int(p.value), t))
        except Exception:
            pass
        return True

    u32.EnumWindows(WNDENUMPROC(cb), 0)
    return out


def main_hwnd_for_pid(pid: int) -> int:
    wins = find_top_windows(pid=pid)
    if not wins:
        raise RuntimeError(f"no visible top-level window for pid {pid}")
    # Prefer non-empty title window
    wins.sort(key=lambda x: (0 if x[2] else 1))
    return wins[0][0]


def set_foreground(hwnd: int) -> bool:
    fg = u32.GetForegroundWindow()
    fg_tid = u32.GetWindowThreadProcessId(fg, None) if fg else 0
    target_tid = u32.GetWindowThreadProcessId(hwnd, None)
    cur_tid = k32.GetCurrentThreadId()
    attached_fg = False
    attached_target = False
    try:
        if fg_tid and fg_tid != cur_tid:
            attached_fg = bool(u32.AttachThreadInput(cur_tid, fg_tid, True))
        if target_tid and target_tid != cur_tid:
            attached_target = bool(u32.AttachThreadInput(cur_tid, target_tid, True))
        u32.ShowWindow(hwnd, 9)  # SW_RESTORE
        u32.BringWindowToTop(hwnd)
        ok = bool(u32.SetForegroundWindow(hwnd))
        time.sleep(0.08)
        return ok or (u32.GetForegroundWindow() == hwnd)
    finally:
        if attached_target:
            u32.AttachThreadInput(cur_tid, target_tid, False)
        if attached_fg:
            u32.AttachThreadInput(cur_tid, fg_tid, False)


def edit_hwnd(hwnd: int, ctrl_id: int) -> int:
    h = u32.GetDlgItem(hwnd, ctrl_id)
    return int(h or 0)


FIELD_TOOL_EXE = r"D:\ft-target\release\examples\field_tool.exe"


def uia_field_map(pid: int, clear: bool = False) -> dict[str, str]:
    try:
        args = [FIELD_TOOL_EXE, "clear" if clear else "read", str(pid)]
        r = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8)
        line = (r.stdout or "").strip().splitlines()[-1]
        d = json.loads(line)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _pid_of_hwnd(hwnd: int) -> int:
    p = wintypes.DWORD()
    u32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
    return int(p.value)


def get_edit_text(hwnd: int, ctrl_id: int) -> str:
    """Ground-truth live field text via native UIA ValuePattern (avoids cross-process Win32 caption cache)."""
    pid = _pid_of_hwnd(hwnd)
    m = uia_field_map(pid)
    key = "城市" if ctrl_id == 1 else ("备注" if ctrl_id == 4 else "")
    v = m.get(key)
    return v if isinstance(v, str) else ""


def set_edit_text(hwnd: int, ctrl_id: int, text: str) -> None:
    # Only used for clearing in fixture reset
    if text == "":
        uia_field_map(_pid_of_hwnd(hwnd), clear=True)


def focus_child_control(hwnd: int, ctrl_id: int) -> None:
    child = u32.GetDlgItem(hwnd, ctrl_id)
    if not child:
        return
    set_foreground(hwnd)
    child_tid = u32.GetWindowThreadProcessId(child, None)
    cur_tid = k32.GetCurrentThreadId()
    att = False
    try:
        if child_tid and child_tid != cur_tid:
            att = bool(u32.AttachThreadInput(cur_tid, child_tid, True))
        u32.SetFocus.argtypes = [wintypes.HWND]
        u32.SetFocus(child)
        time.sleep(0.05)
    finally:
        if att:
            u32.AttachThreadInput(cur_tid, child_tid, False)


def find_confirm_dialog() -> tuple[int, str] | None:
    for h, _pid, t in find_top_windows(title_sub="Freefall FastLane 安全确认"):
        return h, t
    return None


def dialog_button_click(dlg_hwnd: int, label: str) -> bool:
    btn = u32.FindWindowExW(dlg_hwnd, None, "Button", label)
    if not btn:
        # Find by substring among Button class children
        found = []

        def cb(c, _):
            cbuf = ctypes.create_unicode_buffer(64)
            u32.GetClassNameW(c, cbuf, 64)
            if cbuf.value == "Button":
                tbuf = ctypes.create_unicode_buffer(128)
                u32.GetWindowTextW(c, tbuf, 128)
                found.append((int(c), tbuf.value))
            return True

        u32.EnumChildWindows(WNDENUMPROC(cb), 0)
        # EnumChildWindows enumerates all children of desktop if parent arg wrong; filter by parent:
        found = []
        u32.GetParent.argtypes = [wintypes.HWND]

        def cb2(c, _):
            if int(u32.GetParent(c) or 0) != dlg_hwnd:
                return True
            cbuf = ctypes.create_unicode_buffer(64)
            u32.GetClassNameW(c, cbuf, 64)
            if cbuf.value == "Button":
                tbuf = ctypes.create_unicode_buffer(128)
                u32.GetWindowTextW(c, tbuf, 128)
                found.append((int(c), tbuf.value))
            return True

        u32.EnumChildWindows(WNDENUMPROC(cb2), 0)
        for h, t in found:
            if label in t:
                btn = h
                break
    if not btn:
        return False
    u32.PostMessageW(btn, 0x00F5, 0, 0)  # BM_CLICK
    return True


# Raw SendInput with dwExtraInfo = 0 (simulates REAL physical user input, triggers Monitor takeover / Esc)
class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort), ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long), ("dy", ctypes.c_long), ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]


def inject_real_user_key(vk: int) -> None:
    """Send real (untagged) keydown+keyup via SendInput — counted by Monitor as physical user input."""
    # Note: ctypes layout for dwExtraInfo must be ULONG_PTR; redefine field cleanly below.
    raise RuntimeError("use inject_real_user_key_v2")


def inject_user_key_real(vk: int) -> float:
    """Returns monotonic timestamp right before SendInput of untagged physical key."""
    import ctypes as C

    class KI(C.Structure):
        _fields_ = [("wVk", C.c_ushort), ("wScan", C.c_ushort), ("dwFlags", C.c_ulong),
                    ("time", C.c_ulong), ("dwExtraInfo", C.c_size_t)]

    class MI(C.Structure):
        _fields_ = [("dx", C.c_long), ("dy", C.c_long), ("mouseData", C.c_ulong),
                    ("dwFlags", C.c_ulong), ("time", C.c_ulong), ("dwExtraInfo", C.c_size_t)]

    class U(C.Union):
        _fields_ = [("ki", KI), ("mi", MI)]

    class INP(C.Structure):
        _fields_ = [("type", C.c_ulong), ("u", U)]

    arr = (INP * 2)()
    arr[0].type = 1
    arr[0].u.ki.wVk = vk
    arr[0].u.ki.dwFlags = 0
    arr[0].u.ki.dwExtraInfo = 0  # untagged -> physical user
    arr[1].type = 1
    arr[1].u.ki.wVk = vk
    arr[1].u.ki.dwFlags = 2  # KEYEVENTF_KEYUP
    arr[1].u.ki.dwExtraInfo = 0
    t = time.monotonic()
    sent = u32.SendInput(2, C.byref(arr), C.sizeof(INP))
    if sent != 2:
        raise RuntimeError(f"external user SendInput sent {sent}/2 (blocked or wrong struct size {C.sizeof(INP)})")
    return t


def inject_user_ctrl_enter() -> float:
    """Inject untagged physical Ctrl+Enter via SendInput (keyboard approval of cursor confirm ring)."""
    import ctypes as C

    class KI(C.Structure):
        _fields_ = [("wVk", C.c_ushort), ("wScan", C.c_ushort), ("dwFlags", C.c_ulong),
                    ("time", C.c_ulong), ("dwExtraInfo", C.c_size_t)]

    class MI(C.Structure):
        _fields_ = [("dx", C.c_long), ("dy", C.c_long), ("mouseData", C.c_ulong),
                    ("dwFlags", C.c_ulong), ("time", C.c_ulong), ("dwExtraInfo", C.c_size_t)]

    class U(C.Union):
        _fields_ = [("ki", KI), ("mi", MI)]

    class INP(C.Structure):
        _fields_ = [("type", C.c_ulong), ("u", U)]

    arr = (INP * 4)()
    seq = [(0x11, 0), (0x0D, 0), (0x0D, 2), (0x11, 2)]  # LCtrl down, Enter down, Enter up, LCtrl up
    for i, (vk, fl) in enumerate(seq):
        arr[i].type = 1
        arr[i].u.ki.wVk = vk
        arr[i].u.ki.dwFlags = fl
        arr[i].u.ki.dwExtraInfo = 0
    t = time.monotonic()
    sent = u32.SendInput(4, C.byref(arr), C.sizeof(INP))
    if sent != 4:
        raise RuntimeError(f"Ctrl+Enter SendInput sent {sent}/4")
    return t


def synth_zh_wav(text: str, out_path: Path, rate: int = 0) -> tuple[bytes, float]:
    subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", SYNTH_PS1,
         "-Text", text, "-OutPath", str(out_path), "-Rate", str(rate)],
        check=True, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
    )
    with wave.open(str(out_path), "rb") as w:
        assert w.getnchannels() == 1 and w.getsampwidth() == 2 and w.getframerate() == 16000
        n = w.getnframes()
        pcm = w.readframes(n)
    return pcm, n / 16000.0


def uia_dump_powershell(pid: int, filter_str: str = "") -> list[dict]:
    r = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
         f"[Console]::OutputEncoding=[Text.Encoding]::UTF8; & '{UiaDUMP_PS1}' -ProcessId {pid} -Filter '{filter_str}'"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
    )
    s = (r.stdout or "").strip()
    if not s:
        return []
    try:
        d = json.loads(s)
        if isinstance(d, dict):
            return [d]
        return d if isinstance(d, list) else []
    except Exception:
        return []


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class ProcessLog:
    """Spawn subprocess, stream stdout+stderr lines into timestamped list + log file."""

    def __init__(self, argv: list[str], log_path: Path, env: dict | None = None):
        self.argv = argv
        self.log_path = log_path
        log_path.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(log_path, "w", encoding="utf-8", buffering=1)
        self.lines: list[tuple[float, str]] = []
        self.lock = threading.Lock()
        e = dict(os.environ)
        e["PYTHONIOENCODING"] = "utf-8"
        e["PYTHONUTF8"] = "1"
        if env:
            e.update(env)
        self.proc = subprocess.Popen(
            argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1, env=e,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if False else 0,
        )
        self.thread = threading.Thread(target=self._reader, daemon=True)
        self.thread.start()

    def _reader(self):
        try:
            for line in self.proc.stdout:
                t = time.monotonic()
                s = line.rstrip("\r\n")
                with self.lock:
                    self.lines.append((t, s))
                    if len(self.lines) > 20000:
                        del self.lines[:2000]
                self.f.write(f"[{t:.6f}] {s}\n")
        except Exception:
            pass

    def snapshot(self) -> list[tuple[float, str]]:
        with self.lock:
            return list(self.lines)

    def tail(self, n: int = 40) -> list[str]:
        with self.lock:
            return [l for _, l in self.lines[-n:]]

    def find_since(self, t0: float, needle: str) -> list[tuple[float, str]]:
        return [(t, l) for (t, l) in self.snapshot() if t >= t0 and needle in l]

    def stop(self, timeout: float = 4.0):
        if self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=timeout)
            except Exception:
                try:
                    self.proc.kill()
                    self.proc.wait(timeout=3)
                except Exception:
                    pass
        try:
            self.f.close()
        except Exception:
            pass


class ControlClient:
    """TCP JSON-lines client for `winlive --control-port`."""

    def __init__(self, port: int, timeout: float = 5.0):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            try:
                self.sock = socket.create_connection(("127.0.0.1", port), timeout=2.0)
                self.sock.settimeout(2.0)
                self.f = self.sock.makefile("rwb", buffering=0)
                return
            except OSError as e:
                last = e
                time.sleep(0.1)
        raise RuntimeError(f"control bridge connect failed: {last}")

    def send(self, obj: dict) -> str:
        raw = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        self.sock.sendall(raw)
        line = self.f.readline()
        return line.decode("utf-8", errors="replace").strip()

    def task(self, text: str, mode: str | None = None, view_key: int = 0):
        d = {"op": "task", "text": text, "view_key": view_key}
        if mode:
            d["mode"] = mode
        return self.send(d)

    def ptt_start(self, uid: str):
        return self.send({"op": "ptt_start", "utterance_id": uid})

    def ptt_end(self, uid: str):
        return self.send({"op": "ptt_end", "utterance_id": uid})

    def pcm(self, pcm: bytes):
        return self.send({"op": "pcm_hex", "hex": pcm.hex()})

    def task_control(self, task_id: int, op_name: str, scope: str = "task"):
        return self.send({"op": "task_control", "task_id": task_id, "scope": scope, "op_name": op_name})

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


class FixtureApp:
    def __init__(self, title: str, x: int, y: int, ev_dir: Path, tag: str):
        self.title = title
        self.log = ProcessLog([FIXTURE_EXE, "--title", title, "--x", str(x), "--y", str(y), "--lifetime-ms", "600000"], ev_dir / f"fixture_{tag}.log")
        deadline = time.monotonic() + 8
        self.pid = None
        while time.monotonic() < deadline:
            if self.log.find_since(0, f"ready pid="):
                for _, l in self.log.find_since(0, "ready pid="):
                    self.pid = int(l.split("pid=")[1].strip())
                    break
            if self.pid:
                break
            time.sleep(0.05)
        if not self.pid:
            raise RuntimeError(f"fixture {title} did not start: {self.log.tail(10)}")
        self.hwnd = main_hwnd_for_pid(self.pid)

    def press_events(self, since_t: float = 0.0) -> list[tuple[float, str]]:
        out = []
        for t, l in self.log.snapshot():
            if t >= since_t and l.startswith("pressed "):
                out.append((t, l))
        return out

    def bring_front(self):
        set_foreground(self.hwnd)

    def reset_fields(self):
        for _ in range(3):
            uia_field_map(self.pid, clear=True)
            m = uia_field_map(self.pid)
            if m.get("城市", "") == "" and m.get("备注", "") == "":
                return
            time.sleep(0.08)

    def stop(self):
        self.log.stop()
