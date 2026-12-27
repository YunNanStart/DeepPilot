# -*- coding: utf-8 -*-
import ctypes
from ctypes import wintypes

u = ctypes.windll.user32
u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
u.IsWindowVisible.argtypes = [wintypes.HWND]
u.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]

WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
rows = []


def cb(hwnd, lparam):
    if u.IsWindowVisible(hwnd):
        buf = ctypes.create_unicode_buffer(512)
        u.GetWindowTextW(hwnd, buf, 512)
        pid = wintypes.DWORD()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if buf.value:
            rows.append((hwnd, pid.value, buf.value))
    return True


u.EnumWindows(WNDENUMPROC(cb), 0)
for h, pid, t in rows:
    print(f"hwnd={h} pid={pid} title={t!r}")
