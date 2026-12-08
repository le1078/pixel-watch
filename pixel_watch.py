#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Pixel Watch — 屏幕区域像素变化监测 + 自动点击联动工具（Windows）

功能
  1. 在屏幕上框选任意区域，按设定间隔采样像素；
  2. 与「基准画面」或「上一帧」对比，超过阈值即触发；
  3. 触发动作可任意组合：超大纯色闪烁弹窗 / 提示音 / 自动点击指定坐标；
  4. 规则可多条并存，各自独立配置动作，互不干扰；
  5. 全局热键：F9 开始/暂停监控，F12 紧急停止（暂停 + 关闭弹窗 + 停止提示音 + 中止点击 + 5 秒内禁止点击）。

依赖：仅 Python 标准库（tkinter / ctypes / winsound）。
运行：pythonw pixel_watch.py         （或双击 启动.bat）

自检：python pixel_watch.py --selftest
"""

from __future__ import annotations

import base64
import ctypes
import json
import math
import os
import queue
import shutil
import struct
import sys
import tempfile
import threading
import time
import traceback
import uuid
import zlib
from ctypes import wintypes
from pathlib import Path

import tkinter as tk
from tkinter import ttk, colorchooser, filedialog, messagebox
from tkinter import scrolledtext

try:
    import winsound
except Exception:  # 非 Windows 时仅为可选
    winsound = None


APP_TITLE = "Pixel Watch · 像素监测联动点击"
CONFIG_NAME = "config.json"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_NAME = "PixelWatch"


def autostart_command():
    """写入注册表 Run 键的命令行：打包后是 exe，源码运行用 pythonw。"""
    if getattr(sys, "frozen", False):
        return '"%s" --minimized' % Path(sys.executable).resolve()
    exe = Path(sys.executable).resolve()
    pyw = exe.with_name("pythonw.exe")
    interp = pyw if pyw.exists() else exe
    return '"%s" "%s" --minimized' % (interp, Path(__file__).resolve())


def autostart_status():
    """返回 (是否已启用, 当前命令)。读不到按未启用处理。"""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as k:
            val, _ = winreg.QueryValueEx(k, AUTOSTART_NAME)
            return True, str(val)
    except Exception:
        return False, ""


def autostart_set(enabled):
    """写入/删除当前用户的 Run 键。返回是否成功。"""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                            winreg.KEY_SET_VALUE) as k:
            if enabled:
                winreg.SetValueEx(k, AUTOSTART_NAME, 0, winreg.REG_SZ,
                                  autostart_command())
            else:
                try:
                    winreg.DeleteValue(k, AUTOSTART_NAME)
                except FileNotFoundError:
                    pass
        return True
    except Exception:
        return False


def app_dir():
    """程序所在目录：打包成 exe 后是 exe 目录，否则是脚本目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


_display_on = True
_wts = ctypes.WinDLL("wtsapi32", use_last_error=True)
_wts.WTSQuerySessionInformationW.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.c_int,
                                             ctypes.POINTER(ctypes.c_void_p),
                                             ctypes.POINTER(wintypes.DWORD)]
_wts.WTSQuerySessionInformationW.restype = wintypes.BOOL
_wts.WTSFreeMemory.argtypes = [ctypes.c_void_p]


def display_off():
    """显示器是否已关闭（由托盘窗口的电源通知更新）。"""
    return not _display_on


def session_disconnected():
    """远程桌面/会话是否已断开。"""
    try:
        buf = ctypes.c_void_p()
        n = wintypes.DWORD()
        if not _wts.WTSQuerySessionInformationW(None, 0xFFFFFFFF, 8,
                                                ctypes.byref(buf), ctypes.byref(n)):
            return False
        if not buf.value:
            return False
        state = ctypes.cast(buf, ctypes.POINTER(ctypes.c_int)).contents.value
        _wts.WTSFreeMemory(buf)
        return state == 4  # WTSDisconnected
    except Exception:
        return False


def desktop_ready():
    """真正可以操作桌面：没锁屏、锁屏背板已消失、且有前台窗口。"""
    try:
        if session_locked():
            return False
        if display_off() or session_disconnected():
            return False
        if not user32.GetForegroundWindow():
            return False
        return True
    except Exception:
        return False


def _icon_path():
    base = Path(sys._MEIPASS) if getattr(sys, "_MEIPASS", None) else app_dir()
    p = base / "icon.ico"
    return p if p.exists() else None

# ----------------------------------------------------------------------------
# A. Win32 封装
# ----------------------------------------------------------------------------

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN = 76, 77
SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 78, 79

SRCCOPY = 0x00CC0020
CAPTUREBLT = 0x40000000
BI_RGB = 0
DIB_RGB_COLORS = 0

INPUT_MOUSE = 0
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_VIRTUALDESK = 0x4000

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
PM_NOREMOVE = 0x0000
MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN, MOD_NOREPEAT = 1, 2, 4, 8, 0x4000

GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE = 0x0001, 0x0002, 0x0010
HWND_TOPMOST = -1

_VK = {
    "F1": 0x70, "F2": 0x71, "F3": 0x72, "F4": 0x73, "F5": 0x74, "F6": 0x75,
    "F7": 0x76, "F8": 0x77, "F9": 0x78, "F10": 0x79, "F11": 0x7A, "F12": 0x7B,
}

# 键盘动作支持的特殊键（字母/数字直接用 VK 码）
KEY_NAMES = {
    "ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B,
    "enter": 0x0D, "return": 0x0D, "tab": 0x09, "esc": 0x1B, "escape": 0x1B,
    "space": 0x20, "backspace": 0x08, "delete": 0x2E, "del": 0x2E,
    "insert": 0x2D, "home": 0x24, "end": 0x23,
    "pageup": 0x21, "pgup": 0x21, "pagedown": 0x22, "pgdn": 0x22,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "capslock": 0x14, "numlock": 0x90, "scrolllock": 0x91,
    "pause": 0x13, "printscreen": 0x2C, "apps": 0x5D,
}
KEY_MODIFIERS = {0x11, 0x10, 0x12, 0x5B}
# 需要带 KEYEVENTF_EXTENDEDKEY 的键
KEY_EXTENDED = {0x2D, 0x2E, 0x24, 0x23, 0x21, 0x22, 0x26, 0x28, 0x25, 0x27,
                0x5B, 0x5D, 0x2C, 0x90}

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
INPUT_KEYBOARD = 1


def parse_key_combo(text):
    """把 "ctrl+shift+s" 解析成 VK 列表；无法识别时抛 ValueError。"""
    raw = str(text or "").strip().replace("＋", "+").replace(" ", "")
    if not raw:
        return []
    vks = []
    for part in raw.split("+"):
        if not part:
            raise ValueError("组合键里有空的按键")
        low = part.lower()
        if len(part) == 1 and part.isascii() and part.isalnum():
            vk = ord(part.upper())
        elif low in KEY_NAMES:
            vk = KEY_NAMES[low]
        elif part.upper() in _VK:
            vk = _VK[part.upper()]
        else:
            raise ValueError("无法识别的按键：%s" % part)
        if vk not in vks:
            vks.append(vk)
    # 修饰键先按下（顺序不影响语义）
    return [v for v in vks if v in KEY_MODIFIERS] + [v for v in vks if v not in KEY_MODIFIERS]


def validate_key_combo(text):
    """校验并返回 VK 列表；F9/F12 是本程序热键，禁止作为键盘动作。"""
    vks = parse_key_combo(text)
    if not vks:
        raise ValueError("组合键为空")
    s = set(vks)
    if s in ({0x78}, {0x7B}, {0x11, 0x12, 0x78}, {0x11, 0x12, 0x7B}):
        raise ValueError("F9/F12（含 Ctrl+Alt+F9/F12）是本程序全局热键，不能用于键盘动作")
    return vks


def send_keys(combo, stop_event=None):
    """按组合键发送一次真实的键盘事件（按下后按相反顺序释放）。"""
    vks = parse_key_combo(combo)
    if not vks:
        return False
    s = set(vks)
    if s in ({0x78}, {0x7B}, {0x11, 0x12, 0x78}, {0x11, 0x12, 0x7B}):
        raise ValueError("F9/F12 是本程序热键，已阻止发送")

    def stopped():
        return stop_event is not None and stop_event.is_set()

    def one(vk, up):
        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        flags = KEYEVENTF_KEYUP if up else 0
        if vk in KEY_EXTENDED:
            flags |= KEYEVENTF_EXTENDEDKEY
        inp.u.ki = KEYBDINPUT(wintypes.WORD(vk), wintypes.WORD(0),
                              wintypes.DWORD(flags), wintypes.DWORD(0), 0)
        user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))

    for vk in vks:
        if stopped():
            return False
        one(vk, False)
        time.sleep(0.01)
    for vk in reversed(vks):
        one(vk, True)
        time.sleep(0.01)
    return True


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


user32.GetDC.restype = ctypes.c_void_p
user32.GetDC.argtypes = [ctypes.c_void_p]
user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.PrintWindow.argtypes = [wintypes.HWND, ctypes.c_void_p, wintypes.UINT]
user32.PrintWindow.restype = wintypes.BOOL
user32.IsWindow.argtypes = [wintypes.HWND]
user32.IsWindow.restype = wintypes.BOOL
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(POINT)]
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.EnumWindows.argtypes = [ctypes.c_void_p, wintypes.LPARAM]
user32.GetSystemMetrics.restype = ctypes.c_int
user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT
user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
user32.RegisterHotKey.restype = wintypes.BOOL
user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, wintypes.UINT]

gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
gdi32.CreateDIBSection.restype = ctypes.c_void_p
gdi32.CreateDIBSection.argtypes = [ctypes.c_void_p, ctypes.POINTER(BITMAPINFO), wintypes.UINT,
                                   ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, wintypes.DWORD]
gdi32.SelectObject.restype = ctypes.c_void_p
gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
gdi32.BitBlt.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                         ctypes.c_void_p, ctypes.c_int, ctypes.c_int, wintypes.DWORD]
gdi32.BitBlt.restype = wintypes.BOOL
gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
gdi32.DeleteDC.argtypes = [ctypes.c_void_p]

if ctypes.sizeof(ctypes.c_void_p) == 8:
    user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]

    def _get_exstyle(hwnd):
        return user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)

    def _set_exstyle(hwnd, val):
        return user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, val)
else:  # pragma: no cover - 32 位解释器
    user32.GetWindowLongW.restype = wintypes.LONG
    user32.SetWindowLongW.restype = wintypes.LONG

    def _get_exstyle(hwnd):
        return user32.GetWindowLongW(hwnd, GWL_EXSTYLE)

    def _set_exstyle(hwnd, val):
        return user32.SetWindowLongW(hwnd, GWL_EXSTYLE, val)


def set_dpi_aware():
    """必须在创建任何窗口之前调用，保证坐标 = 物理像素。"""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PER_MONITOR_AWARE_V2
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass


def virtual_rect():
    gm = user32.GetSystemMetrics
    return (gm(SM_XVIRTUALSCREEN), gm(SM_YVIRTUALSCREEN),
            gm(SM_CXVIRTUALSCREEN), gm(SM_CYVIRTUALSCREEN))


_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.OpenProcess.restype = ctypes.c_void_p
_k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_k32.QueryFullProcessImageNameW.argtypes = [ctypes.c_void_p, wintypes.DWORD,
                                            wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
_k32.CloseHandle.argtypes = [ctypes.c_void_p]
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetForegroundWindow.restype = wintypes.HWND
user32.FindWindowW.restype = ctypes.c_void_p
user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL


def session_locked():
    """锁屏 / 安全桌面 / 锁屏背板仍在时返回 True（此时抓屏只会看到黑屏或锁屏）。"""
    try:
        # 锁屏背板可见，且当前没有正常前台窗口（或前台就是背板）=> 锁屏/过渡中
        backstop = user32.FindWindowW("LockScreenBackstopFrame", None)
        hwnd = user32.GetForegroundWindow()
        if backstop and user32.IsWindowVisible(backstop):
            if not hwnd or hwnd == backstop:
                return True
        if not hwnd:
            return False
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        h = _k32.OpenProcess(0x1000, False, pid.value)  # QUERY_LIMITED_INFORMATION
        if not h:
            return False
        buf = ctypes.create_unicode_buffer(1024)
        n = wintypes.DWORD(1024)
        ok = _k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n))
        _k32.CloseHandle(h)
        path = buf.value.lower() if ok else ""
        return "lockapp" in path or "logonui" in path
    except Exception:
        return False


def get_cursor_pos():
    p = POINT()
    user32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y


class ScreenGrab:
    """基于 GDI BitBlt 的区域抓屏，复用内存位图，单次抓取返回 BGRA bytes。"""

    def __init__(self):
        self.hdc_screen = user32.GetDC(None)
        if not self.hdc_screen:
            raise OSError("GetDC 失败，无法抓屏")
        self.hdc_mem = gdi32.CreateCompatibleDC(self.hdc_screen)
        self._bmp = None
        self._old = None
        self._bits = None
        self._w = self._h = 0

    def _free_bitmap(self):
        if self._bmp:
            if self._old:
                gdi32.SelectObject(self.hdc_mem, self._old)
            gdi32.DeleteObject(self._bmp)
        self._bmp = self._old = self._bits = None
        self._w = self._h = 0

    def _ensure(self, w, h):
        if (w, h) == (self._w, self._h) and self._bmp:
            return
        self._free_bitmap()
        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # 负值 = 自上而下
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB
        bits = ctypes.c_void_p()
        self._bmp = gdi32.CreateDIBSection(self.hdc_mem, ctypes.byref(bmi), DIB_RGB_COLORS,
                                           ctypes.byref(bits), None, 0)
        if not self._bmp:
            raise OSError("CreateDIBSection 失败")
        self._bits = bits
        self._old = gdi32.SelectObject(self.hdc_mem, self._bmp)
        self._w, self._h = w, h

    def grab(self, x, y, w, h):
        w = max(1, int(w))
        h = max(1, int(h))
        self._ensure(w, h)
        ok = gdi32.BitBlt(self.hdc_mem, 0, 0, w, h, self.hdc_screen, int(x), int(y),
                          SRCCOPY | CAPTUREBLT)
        if not ok:
            raise OSError("BitBlt 失败 (err=%s)" % ctypes.get_last_error())
        return ctypes.string_at(self._bits, w * h * 4)

    def close(self):
        self._free_bitmap()
        if self.hdc_mem:
            gdi32.DeleteDC(self.hdc_mem)
            self.hdc_mem = None
        if self.hdc_screen:
            user32.ReleaseDC(None, self.hdc_screen)
            self.hdc_screen = None


class WindowGrab:
    """按窗口抓取：PrintWindow 渲染整窗，再按客户区相对坐标裁剪（窗口被遮挡也能抓）。"""

    def __init__(self):
        self.hdc_screen = user32.GetDC(None)
        if not self.hdc_screen:
            raise OSError("GetDC 失败")
        self.hdc_mem = gdi32.CreateCompatibleDC(self.hdc_screen)
        self._bmp = None
        self._old = None
        self._bits = None
        self._w = self._h = 0

    def _free_bitmap(self):
        if self._bmp:
            if self._old:
                gdi32.SelectObject(self.hdc_mem, self._old)
            gdi32.DeleteObject(self._bmp)
        self._bmp = self._old = self._bits = None
        self._w = self._h = 0

    def _ensure(self, w, h):
        if (w, h) == (self._w, self._h) and self._bmp:
            return
        self._free_bitmap()
        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB
        bits = ctypes.c_void_p()
        self._bmp = gdi32.CreateDIBSection(self.hdc_mem, ctypes.byref(bmi), DIB_RGB_COLORS,
                                           ctypes.byref(bits), None, 0)
        if not self._bmp:
            raise OSError("CreateDIBSection 失败")
        self._bits = bits
        self._old = gdi32.SelectObject(self.hdc_mem, self._bmp)
        self._w, self._h = w, h

    def grab(self, hwnd, rx, ry, rw, rh):
        hwnd = int(hwnd or 0)
        if not hwnd or not user32.IsWindow(hwnd):
            raise OSError("目标窗口不存在，请重新选择")
        if user32.IsIconic(hwnd):
            raise OSError("目标窗口已最小化")
        wr = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(wr))
        W, H = wr.right - wr.left, wr.bottom - wr.top
        if W < 2 or H < 2:
            raise OSError("目标窗口尺寸无效")
        cr = wintypes.RECT()
        user32.GetClientRect(hwnd, ctypes.byref(cr))
        cw, ch = cr.right, cr.bottom
        if cw < 1 or ch < 1:
            raise OSError("目标窗口没有客户区")
        pt = POINT(0, 0)
        user32.ClientToScreen(hwnd, ctypes.byref(pt))
        ox, oy = pt.x - wr.left, pt.y - wr.top

        rx = max(0, min(int(rx), cw - 1))
        ry = max(0, min(int(ry), ch - 1))
        rw = max(1, min(int(rw), cw - rx))
        rh = max(1, min(int(rh), ch - ry))

        self._ensure(W, H)
        if not user32.PrintWindow(hwnd, self.hdc_mem, 2):  # PW_RENDERFULLCONTENT
            raise OSError("PrintWindow 失败（该窗口可能不支持抓取）")

        sx, sy = ox + rx, oy + ry
        row = W * 4
        drow = rw * 4
        base = self._bits.value
        if sx == 0 and rw == W:
            return ctypes.string_at(base + sy * row, rh * row)
        out = bytearray(rw * rh * 4)
        for y in range(rh):
            out[y * drow:(y + 1) * drow] = ctypes.string_at(
                base + (sy + y) * row + sx * 4, drow)
        return bytes(out)

    def close(self):
        self._free_bitmap()
        if self.hdc_mem:
            gdi32.DeleteDC(self.hdc_mem)
            self.hdc_mem = None
        if self.hdc_screen:
            user32.ReleaseDC(None, self.hdc_screen)
            self.hdc_screen = None


def _png_chunk(tag, payload):
    return (struct.pack(">I", len(payload)) + tag + payload +
            struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF))


def write_png_bgra(path, w, h, bgra):
    """把 GDI 抓到的 BGRA 像素写成 PNG（无损，零第三方依赖）。"""
    if w < 1 or h < 1:
        raise ValueError("图片尺寸无效")
    stride = w * 4
    if len(bgra) < stride * h:
        raise ValueError("像素数据长度不足")
    raw = bytearray()
    mv = memoryview(bgra)
    for y in range(h):
        row = mv[y * stride:(y + 1) * stride]
        rgb = bytearray(w * 3)
        rgb[0::3] = row[2::4]
        rgb[1::3] = row[1::4]
        rgb[2::3] = row[0::4]
        raw.append(0)          # 每行 filter = None
        raw += rgb
    ihdr = struct.pack(">IIBBBBB", int(w), int(h), 8, 2, 0, 0, 0)
    tmp = Path("%s.%s.tmp" % (path, uuid.uuid4().hex[:6]))
    try:
        with open(str(tmp), "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n")
            f.write(_png_chunk(b"IHDR", ihdr))
            f.write(_png_chunk(b"IDAT", zlib.compress(bytes(raw), 6)))
            f.write(_png_chunk(b"IEND", b""))
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink()
        except Exception:
            pass
        raise


def safe_filename(name, limit=60):
    bad = '<>:"/\\|?*\r\n\t'
    out = "".join("_" if (c in bad or ord(c) < 32) else c for c in str(name or ""))
    out = out.strip(" .")
    return (out or "rule")[:limit]


def screenshot_dir(cfg):
    """截图保存目录：空 = 程序目录/screenshots；支持环境变量、~ 和日期格式。"""
    raw = str((cfg or {}).get("dir") or "").strip().strip('"')
    if raw:
        p = os.path.expandvars(os.path.expanduser(raw))
        if "%" in p:
            try:
                p = time.strftime(p)
            except Exception:
                pass
    else:
        p = str(app_dir() / "screenshots")
    return Path(p)


def grab_rule_frame(rule):
    """立即抓取规则当前画面，返回 (BGRA bytes, 实际宽, 实际高)。抓屏幕或指定窗口。"""
    x, y, w, h = [int(v) for v in rule.get("rect") or [0, 0, 0, 0]]
    if w < 1 or h < 1:
        raise ValueError("监测区域尺寸无效")
    if rule.get("capture") == "window":
        hwnd = int((rule.get("window") or {}).get("hwnd") or 0)
        cw, ch = client_size(hwnd)
        if cw < 1 or ch < 1:
            raise OSError("目标窗口不存在或没有客户区")
        x = max(0, min(x, cw - 1))
        y = max(0, min(y, ch - 1))
        w = max(1, min(w, cw - x))
        h = max(1, min(h, ch - y))
        g = WindowGrab()
        try:
            data = g.grab(hwnd, x, y, w, h)
        finally:
            g.close()
        if len(data) != w * h * 4:
            raise OSError("窗口截图尺寸不符")
        return data, w, h
    vx, vy, vw, vh = virtual_rect()
    if x + w <= vx or y + h <= vy or x >= vx + vw or y >= vy + vh:
        raise OSError("监测区域不在屏幕范围内")
    x = max(vx, min(x, vx + vw - 1))
    y = max(vy, min(y, vy + vh - 1))
    w = max(1, min(w, vx + vw - x))
    h = max(1, min(h, vy + vh - y))
    g = ScreenGrab()
    try:
        data = g.grab(x, y, w, h)
    finally:
        g.close()
    if len(data) != w * h * 4:
        raise OSError("屏幕截图尺寸不符")
    return data, w, h


def save_rule_screenshot(rule, cfg, frame=None, ts=None):
    """保存规则区域截图，返回文件路径；frame 可传入已抓好的画面避免弹窗遮挡。"""
    if frame is None:
        frame = grab_rule_frame(rule)
    data, w, h = frame
    folder = screenshot_dir(cfg)
    folder.mkdir(parents=True, exist_ok=True)
    now = time.time() if ts is None else float(ts)
    stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(now))
    stamp += "_%06d" % int((now % 1.0) * 1000000)
    base = "%s_%s" % (stamp, safe_filename(rule.get("name", "")))
    path = folder / (base + ".png")
    n = 2
    while path.exists():
        path = folder / ("%s_%d.png" % (base, n))
        n += 1
    write_png_bgra(path, w, h, data)
    return path


def client_origin(hwnd):
    """窗口客户区左上角的屏幕坐标。"""
    if not hwnd or not user32.IsWindow(hwnd):
        return None
    pt = POINT(0, 0)
    if not user32.ClientToScreen(hwnd, ctypes.byref(pt)):
        return None
    return pt.x, pt.y


def client_size(hwnd):
    if not hwnd or not user32.IsWindow(hwnd):
        return 0, 0
    cr = wintypes.RECT()
    user32.GetClientRect(hwnd, ctypes.byref(cr))
    return cr.right, cr.bottom


def window_class(hwnd):
    """窗口类名；句柄无效时返回空串。"""
    if not hwnd or not user32.IsWindow(hwnd):
        return ""
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def rule_screen_rect(rule):
    """规则实际对应的屏幕矩形（窗口模式下由客户区原点换算）。"""
    if not rule:
        return None
    try:
        x, y, w, h = [int(v) for v in rule.get("rect") or [0, 0, 0, 0]]
    except Exception:
        return None
    if rule.get("capture") == "window":
        hwnd = int((rule.get("window") or {}).get("hwnd") or 0)
        o = client_origin(hwnd)
        if not o:
            return None
        return (o[0] + x, o[1] + y, w, h)
    return (x, y, w, h)


def list_top_windows():
    """列出可选的顶层窗口（排除自身进程、不可见、无标题、过小）。"""
    res = []
    proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd, lparam):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            cls = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, cls, 256)
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value == os.getpid():
                return True
            wr = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(wr))
            if wr.right - wr.left < 40 or wr.bottom - wr.top < 30:
                return True
            res.append((int(hwnd), buf.value, cls.value))
        except Exception:
            pass
        return True

    try:
        user32.EnumWindows(proc(_cb), 0)
    except Exception:
        pass
    return res


def send_click(x, y, button="left", double=False, times=1, stop_event=None):
    """向屏幕物理坐标 (x, y) 发送鼠标点击；可用 stop_event 中途取消。"""
    vx, vy, vw, vh = virtual_rect()
    if vw <= 1 or vh <= 1:
        return False
    ax = int(round((x - vx) * 65535.0 / (vw - 1)))
    ay = int(round((y - vy) * 65535.0 / (vh - 1)))
    ax = max(0, min(65535, ax))
    ay = max(0, min(65535, ay))
    base = MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK | MOUSEEVENTF_MOVE

    down, up = {
        "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
        "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
        "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
    }.get(button, (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP))

    def send(flags):
        inp = INPUT()
        inp.type = INPUT_MOUSE
        inp.u.mi = MOUSEINPUT(ax, ay, 0, base | flags, 0, 0)
        user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))

    def aborted():
        return stop_event is not None and stop_event.is_set()

    def nap(sec):
        if stop_event is not None:
            return not stop_event.wait(sec)
        time.sleep(sec)
        return True

    if aborted():
        return False
    send(0)  # 先移动
    if not nap(0.02) or aborted():
        return False
    for i in range(max(1, int(times))):
        if aborted():
            return False
        send(down)
        if not nap(0.015) or aborted():
            return False
        send(up)
        if double:
            if not nap(0.035) or aborted():
                return False
            send(down)
            if not nap(0.015) or aborted():
                return False
            send(up)
        if i + 1 < max(1, int(times)):
            if not nap(0.06) or aborted():
                return False
    return True


class HotkeyThread(threading.Thread):
    """独立的全局热键线程（RegisterHotKey 绑定线程消息队列）。"""

    def __init__(self, mapping, callback):
        super().__init__(daemon=True, name="pixel-watch-hotkeys")
        self.mapping = mapping  # {hotkey_id: (modifiers, vk)}
        self.callback = callback
        self.failed = []
        self.fallbacks = []

    def run(self):
        msg = wintypes.MSG()
        # 先创建本线程的消息队列
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_NOREMOVE)
        for hid, (mods, vk) in self.mapping.items():
            if user32.RegisterHotKey(None, hid, mods | MOD_NOREPEAT, vk):
                continue
            # 裸热键被占用时，退回 Ctrl+Alt+同名键
            alt = mods | MOD_CONTROL | MOD_ALT
            if user32.RegisterHotKey(None, hid, alt | MOD_NOREPEAT, vk):
                self.fallbacks.append(hid)
            else:
                self.failed.append((hid, vk, ctypes.get_last_error()))
        while True:
            r = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if r <= 0:
                break
            if msg.message == WM_HOTKEY:
                try:
                    self.callback(int(msg.wParam))
                except Exception:
                    pass
        for hid in self.mapping:
            user32.UnregisterHotKey(None, hid)

    def stop(self):
        if self.ident:
            user32.PostThreadMessageW(self.ident, WM_QUIT, 0, 0)


# ----------------------------------------------------------------------------
# B. 图像与差异计算
# ----------------------------------------------------------------------------

def compute_diff(cur, ref, w, h, pixel_tol=16, max_samples=8000):
    """对比两帧 BGRA 数据。

    返回 (平均色差 0-255, 变化像素比例 0-1, 平均 RGB)。
    对超大区域做等步长抽样，保证单帧计算在毫秒级。
    """
    n = w * h
    if n <= 0 or len(cur) < n * 4 or len(ref) < n * 4:
        return 0.0, 0.0, (0, 0, 0)
    step = 1 if n <= max_samples else int(math.ceil(n / float(max_samples)))
    a = memoryview(cur)
    b = memoryview(ref)
    limit = n * 4
    total = 0
    changed = 0
    cnt = 0
    sr = sg = sb = 0
    for i in range(0, n, step):
        o = i * 4
        if o + 2 >= limit:
            break
        dr = a[o + 2] - b[o + 2]
        dg = a[o + 1] - b[o + 1]
        db = a[o] - b[o]
        if dr < 0:
            dr = -dr
        if dg < 0:
            dg = -dg
        if db < 0:
            db = -db
        total += dr + dg + db
        if dr > pixel_tol or dg > pixel_tol or db > pixel_tol:
            changed += 1
        sr += a[o + 2]
        sg += a[o + 1]
        sb += a[o]
        cnt += 1
    if not cnt:
        return 0.0, 0.0, (0, 0, 0)
    return total / cnt / 3.0, changed / float(cnt), (sr // cnt, sg // cnt, sb // cnt)


def make_thumb(data, w, h, max_w=220, max_h=140):
    """生成用于预览的 RGB 缩略图（最近邻抽样）。返回 (rgb_bytes, tw, th)。"""
    if w <= 0 or h <= 0 or len(data) < w * h * 4:
        return None, 0, 0
    scale = min(max_w / float(w), max_h / float(h), 1.0)
    tw = max(1, int(w * scale))
    th = max(1, int(h * scale))
    out = bytearray(tw * th * 3)
    mv = memoryview(data)
    for y in range(th):
        sy = int(y * h / th)
        row = sy * w * 4
        p = y * tw * 3
        for x in range(tw):
            o = row + int(x * w / tw) * 4
            out[p] = mv[o + 2]
            out[p + 1] = mv[o + 1]
            out[p + 2] = mv[o]
            p += 3
    return bytes(out), tw, th


# ----------------------------------------------------------------------------
# C. 规则 / 配置
# ----------------------------------------------------------------------------

COLORS = {
    "红": "#ff1f1f", "橙": "#ff8c00", "黄": "#ffe600", "绿": "#00d26a",
    "蓝": "#1f6bff", "白": "#ffffff", "品红": "#ff00cc", "深灰": "#222222",
}

MODE_OPTS = [("baseline", "对比基准（状态变化，推荐）"), ("frame", "对比上一帧（画面动一下）")]
METRIC_OPTS = [("mean", "平均色差 (0-255)"), ("ratio", "变化像素比例 (%)")]
BTN_OPTS = [("left", "左键"), ("right", "右键"), ("middle", "中键")]
SOUND_OPTS = [("alarm", "警报音（滴滴滴）"), ("ding", "提示音（叮）"),
              ("warn", "系统警告音"), ("error", "系统错误音"), ("wav", "自定义 WAV 文件")]

POPUP_AREA_OPTS = [("screen", "全屏"), ("region", "跟随监测区域"), ("custom", "自定义区域")]
CAPTURE_OPTS = [("screen", "屏幕区域"), ("window", "指定窗口")]
HOUR_CHOICES = ["%02d" % h for h in range(24)]
MINUTE_CHOICES = ["%02d" % m for m in range(60)]
SECOND_CHOICES = ["%02d" % s for s in range(60)]


def new_rule(name="新规则"):
    return {
        "id": "r" + uuid.uuid4().hex[:8],
        "name": name,
        "enabled": True,
        "rect": [120, 120, 220, 120],
        "capture": "screen",
        "window": {"hwnd": 0, "title": "", "class": "", "auto_rebind": True},
        "interval_ms": 500,
        "schedule": None,
        "compare": "baseline",
        "metric": "mean",
        "threshold": 8.0,
        "pixel_tol": 18,
        "cooldown_s": 5.0,
        "repeat_s": 0.0,
        "confirm_s": 0,
        "rebase_after_alert": False,
        "actions": {
            "popup": {
                "enabled": True, "color": "#ff1f1f", "text_color": "#ffffff",
                "duration_ms": 2500, "blink": 2, "alpha": 0.9,
                "click_through": True, "text": "",
                "area": "screen", "rect": [0, 0, 800, 400],
            },
            "sound": {"enabled": True, "kind": "alarm", "wav": "", "repeat": 2},
            "click": {
                "enabled": False, "delay_ms": 300, "loop": 1, "silent": True,
                "relative": False,
                "steps": [{"x": 0, "y": 0, "button": "left", "double": False,
                           "times": 1, "wait_ms": 200}],
            },
            "keys": {"enabled": False, "delay_ms": 300, "combo": ""},
            "notify": {"enabled": False},
            "shot": {"enabled": False, "dir": ""},
        },
    }


DAY_NAMES = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def default_schedule():
    return {
        "enabled": False,
        "auto_start": True,
        "days": [{"on": i < 5, "ranges": [["09:00", "18:00"]]} for i in range(7)],
        "exceptions": [],
    }


def normalize_date(text):
    """校验 YYYY-MM-DD，返回 (year, month, day) 或 None。"""
    try:
        t = time.strptime(str(text or "").strip(), "%Y-%m-%d")
        if t.tm_year < 2000 or t.tm_year > 2100:
            return None
        return (t.tm_year, t.tm_mon, t.tm_mday)
    except Exception:
        return None


def normalize_schedule(s):
    d = default_schedule()
    out = {"enabled": False, "auto_start": True, "days": [], "exceptions": []}
    if not isinstance(s, dict):
        return d
    out["enabled"] = bool(s.get("enabled", False))
    out["auto_start"] = bool(s.get("auto_start", True))
    days = s.get("days")
    for i in range(7):
        base = d["days"][i]
        item = days[i] if isinstance(days, list) and i < len(days) and isinstance(days[i], dict) else {}
        ranges = []
        raw = item.get("ranges")
        if isinstance(raw, list):
            for r in raw:
                nr = normalize_range(r)
                if nr:
                    ranges.append(nr)
        elif "start" in item or "end" in item:
            nr = normalize_range([item.get("start"), item.get("end")])
            if nr:
                ranges.append(nr)
        else:
            ranges = [list(r) for r in base["ranges"]]
        out["days"].append({"on": bool(item.get("on", base["on"])), "ranges": ranges})
    exc = []
    for e in s.get("exceptions") or []:
        if not isinstance(e, dict):
            continue
        nd = normalize_date(e.get("date"))
        mode = str(e.get("mode") or "off").lower()
        if nd and mode in ("off", "on"):
            exc.append({"date": "%04d-%02d-%02d" % nd,
                        "mode": mode, "note": str(e.get("note") or "")[:40]})
    out["exceptions"] = exc[:100]
    return out


def rule_schedule_of(rule, global_sched):
    """规则自身的独立计划；未设置时回落到全局计划。"""
    own = (rule or {}).get("schedule")
    return own if isinstance(own, dict) else global_sched


def rule_schedule_allows(rule, global_sched, now=None):
    return schedule_allows(rule_schedule_of(rule, global_sched), now)


LOG_NAME = "pixel_watch.log"


def log_path():
    return app_dir() / LOG_NAME


def log_to_file(msg):
    """追加写日志；超过 1MB 自动滚动为 .1（只保留一份旧日志）。"""
    try:
        p = log_path()
        if p.exists() and p.stat().st_size > 1_000_000:
            bak = p.with_name(LOG_NAME + ".1")
            try:
                if bak.exists():
                    bak.unlink()
                p.rename(bak)
            except Exception:
                pass
        line = "[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), str(msg).rstrip())
        with open(p, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


def normalize_history(raw, limit=200):
    """触发历史：只保留必要字段，按时间倒序，最多 limit 条。"""
    out = []
    for it in raw or []:
        if not isinstance(it, dict):
            continue
        try:
            ts = float(it.get("ts") or 0)
        except Exception:
            continue
        if ts <= 0:
            continue
        try:
            value = float(it.get("value") or 0.0)
        except Exception:
            value = 0.0
        try:
            pct = float(it.get("pct") or 0.0)
        except Exception:
            pct = 0.0
        out.append({
            "ts": ts,
            "name": str(it.get("name") or "")[:80],
            "value": round(value, 1),
            "pct": round(pct, 2),
            "acts": str(it.get("acts") or "")[:80],
            "dry": bool(it.get("dry", False)),
            "test": bool(it.get("test", False)),
        })
    out.sort(key=lambda x: -x["ts"])
    return out[:limit]


def default_config():
    return {
        "version": 1,
        "rules": [new_rule("告警区域 1")],
        "settings": {"start_monitoring": False,
                     "merge_popups": True, "merge_window_s": 8},
        "schedule": default_schedule(),
        "history": [],
    }


def parse_hms(s):
    """解析时间：H:M:S / HH:MM:SS / HH:MM（秒=0）/ 纯数字，失败返回 None。"""
    try:
        t = str(s).strip().replace("：", ":")
        if not t:
            return None
        if ":" in t:
            parts = t.split(":")
            if len(parts) == 2:
                h, m, sec = int(parts[0]), int(parts[1]), 0
            elif len(parts) == 3:
                h, m, sec = int(parts[0]), int(parts[1]), int(parts[2])
            else:
                return None
        else:
            if not t.isdigit():
                return None
            if len(t) <= 2:
                h, m, sec = int(t), 0, 0
            elif len(t) <= 4:
                h, m, sec = int(t[:-2]), int(t[-2:]), 0
            elif len(t) <= 6:
                h, m, sec = int(t[:-4]), int(t[-4:-2]), int(t[-2:])
            else:
                return None
        if 0 <= h <= 23 and 0 <= m <= 59 and 0 <= sec <= 59:
            return (h, m, sec)
    except Exception:
        pass
    return None


def parse_hhmm(s):
    """兼容旧接口：只返回 (时, 分)。"""
    r = parse_hms(s)
    return (r[0], r[1]) if r else None


def _split_range_text(s):
    s = str(s).strip()
    for sep in ("~", "至", "到"):
        s = s.replace(sep, "-")
    if s.count("-") != 1:
        return None
    a, b = s.split("-", 1)
    return a, b


def normalize_range(r):
    """接受 ["09:00","12:00"] / {"start":..,"end":..} / "09:00-12:00"。"""
    if isinstance(r, dict):
        r = [r.get("start"), r.get("end")]
    if isinstance(r, (list, tuple)) and len(r) >= 2:
        a, b = r[0], r[1]
    elif isinstance(r, str):
        parts = _split_range_text(r)
        if not parts:
            return None
        a, b = parts
    else:
        return None
    st = parse_hms(a)
    en = parse_hms(b)
    if not st or not en:
        return None
    return ["%02d:%02d:%02d" % st, "%02d:%02d:%02d" % en]


def parse_ranges_text(text):
    """把 "09:00-12:00, 14:00-18:00" 解析成 [["09:00","12:00"], ...]。"""
    s = str(text or "")
    for sep in ("，", "、", "；", ";", "/", "|"):
        s = s.replace(sep, ",")
    out = []
    for part in s.split(","):
        part = part.strip()
        if not part:
            continue
        nr = normalize_range(part)
        if nr:
            out.append(nr)
    out.sort(key=lambda r: parse_hhmm(r[0]) or (0, 0))
    return out[:8]


def format_ranges(ranges):
    out = []
    for r in ranges or []:
        nr = normalize_range(r)
        if nr:
            out.append("%s-%s" % (nr[0], nr[1]))
    return ", ".join(out)


def schedule_ranges(s):
    """把计划转成 [(on, [(start_min, end_min), ...])] * 7。"""
    out = []
    for d in (s.get("days") or []):
        d = d or {}
        rs = []
        raw = d.get("ranges")
        if not isinstance(raw, list) and ("start" in d or "end" in d):
            raw = [[d.get("start"), d.get("end")]]
        for rg in raw or []:
            nr = normalize_range(rg)
            if not nr:
                continue
            st = parse_hms(nr[0])
            en = parse_hms(nr[1])
            if st and en:
                rs.append((st[0] * 3600 + st[1] * 60 + st[2],
                           en[0] * 3600 + en[1] * 60 + en[2]))
        out.append((bool(d.get("on")), rs))
    return out


def allowed_in_ranges(ranges, dt):
    """多段计划（秒级）；跨夜段归属开始那天：周一 22:00-06:00 = 周一晚到周二早。"""
    if not ranges:
        return False
    idx = dt.tm_wday
    if not (0 <= idx < len(ranges)):
        return False
    cur = dt.tm_hour * 3600 + dt.tm_min * 60 + dt.tm_sec
    on, rs = ranges[idx]
    if on:
        for sm, em in rs:
            if sm == em:
                return True          # 起止相同视为全天
            if sm < em:
                if sm <= cur < em:
                    return True
            elif cur >= sm:          # 当天晚间部分
                return True
    # 前一天跨夜段的清晨部分
    on_y, rs_y = ranges[(idx - 1) % len(ranges)]
    if on_y:
        for sm, em in rs_y:
            if sm > em and cur < em:
                return True
    return False


def schedule_allows(s, now=None):
    """当前时间是否允许监控。now 为 time.struct_time，缺省取本地时间。
    日期例外优先：off=当天暂停，on=当天强制允许。"""
    if not isinstance(s, dict) or not s.get("enabled"):
        return True
    dt = now or time.localtime()
    date = "%04d-%02d-%02d" % (dt.tm_year, dt.tm_mon, dt.tm_mday)
    for e in reversed(s.get("exceptions") or []):
        if isinstance(e, dict) and e.get("date") == date:
            mode = str(e.get("mode") or "off").lower()
            if mode == "off":
                return False
            if mode == "on":
                return True
    return allowed_in_ranges(schedule_ranges(s), dt)


def fmt_duration(sec):
    """把秒数格式化成 “45 秒 / 3 分钟 / 1.5 分钟”。"""
    try:
        sec = max(0.0, float(sec))
    except Exception:
        sec = 0.0
    if sec >= 60:
        m = sec / 60.0
        return ("%d 分钟" % int(round(m))) if abs(m - round(m)) < 0.05 else ("%.1f 分钟" % m)
    return "%d 秒" % int(round(sec))


def normalize_step(s, default_wait=200):
    """单个点击步骤：坐标 / 按键 / 双击 / 该步点击次数 / 该步之后等待多久。"""
    d = {"x": 0, "y": 0, "button": "left", "double": False,
         "times": 1, "wait_ms": default_wait}
    if isinstance(s, dict):
        d.update({k: s[k] for k in d if k in s})
    for k in ("x", "y"):
        try:
            d[k] = int(d[k])
        except Exception:
            d[k] = 0
    try:
        d["times"] = max(1, min(50, int(d["times"])))
    except Exception:
        d["times"] = 1
    try:
        d["wait_ms"] = max(0, min(600000, int(d["wait_ms"])))
    except Exception:
        d["wait_ms"] = default_wait
    if d.get("button") not in ("left", "right", "middle"):
        d["button"] = "left"
    d["double"] = bool(d.get("double", False))
    return d


def normalize_notify(n):
    """Windows 通知（托盘气泡）配置。"""
    if not isinstance(n, dict):
        n = {}
    return {"enabled": bool(n.get("enabled", False))}


def normalize_shot(s):
    """触发截图配置：enabled + 保存目录（空 = 程序目录\\screenshots）。"""
    if not isinstance(s, dict):
        s = {}
    return {"enabled": bool(s.get("enabled", False)),
            "dir": str(s.get("dir") or "").strip()[:500]}


def normalize_keys(k):
    """键盘动作配置：可以是一串组合键步骤，每步可设后等待。"""
    if not isinstance(k, dict):
        k = {}
    try:
        delay = max(0, min(600000, int(k.get("delay_ms", 300))))
    except Exception:
        delay = 300
    raw = k.get("steps")
    steps = []
    if isinstance(raw, list):
        for s in raw:
            if not isinstance(s, dict):
                continue
            combo = str(s.get("combo") or "").strip()[:120]
            if not combo:
                continue
            try:
                wait = max(0, min(600000, int(s.get("wait_ms", 200))))
            except Exception:
                wait = 200
            steps.append({"combo": combo, "wait_ms": wait})
    if not steps:
        combo = str(k.get("combo") or "").strip()[:120]
        if combo:
            steps = [{"combo": combo, "wait_ms": 200}]
    steps = steps[:20]
    k["steps"] = steps
    k["enabled"] = bool(k.get("enabled", False))
    k["delay_ms"] = delay
    k["combo"] = steps[0]["combo"] if steps else ""
    return k


def normalize_click_plan(p, default_wait=200):
    """单个点击方案（具名、可独立启用、按列表顺序执行）。"""
    if not isinstance(p, dict):
        p = {}
    try:
        base_wait = int(p.get("interval_ms", default_wait) or default_wait)
    except Exception:
        base_wait = default_wait
    steps = p.get("steps")
    if isinstance(steps, list) and steps:
        out = [normalize_step(s, base_wait) for s in steps if isinstance(s, dict)]
    else:
        legacy = {
            "x": p.get("x", 0), "y": p.get("y", 0),
            "button": p.get("button", "left"),
            "double": p.get("double", False),
            "times": p.get("times", 1), "wait_ms": base_wait,
        }
        out = [normalize_step(legacy, base_wait)]
    plan = {
        "id": str(p.get("id") or ("ck-" + uuid.uuid4().hex[:8]))[:40],
        "name": str(p.get("name") or "点击方案").strip()[:40] or "点击方案",
        "enabled": bool(p.get("enabled", True)),
        "steps": out or [normalize_step({}, base_wait)],
    }
    try:
        plan["loop"] = max(1, min(999, int(p.get("loop", 1))))
    except Exception:
        plan["loop"] = 1
    try:
        plan["delay_ms"] = max(0, min(600000, int(p.get("delay_ms", 300))))
    except Exception:
        plan["delay_ms"] = 300
    plan["silent"] = bool(p.get("silent", True))
    plan["relative"] = bool(p.get("relative", False))
    for k in ("x", "y", "button", "double", "times", "interval_ms"):
        plan.pop(k, None)
    return plan


def normalize_click(ck, default_wait=200):
    """规范化点击配置：支持多个具名方案，兼容旧版单方案/单点结构。"""
    if not isinstance(ck, dict):
        ck = {}
    raw = ck.get("plans")
    plans = []
    if isinstance(raw, list) and raw:
        plans = [normalize_click_plan(p, default_wait)
                 for p in raw if isinstance(p, dict)]
    if not plans:
        legacy = {k: ck.get(k) for k in
                  ("id", "name", "x", "y", "button", "double", "times",
                   "steps", "loop", "delay_ms", "silent", "relative", "enabled")}
        legacy.setdefault("name", "方案 1")
        if not legacy.get("name"):
            legacy["name"] = "方案 1"
        if not legacy.get("id"):
            legacy.pop("id", None)
        legacy.setdefault("enabled", True)
        plans = [normalize_click_plan(legacy, default_wait)]
    seen = set()
    for i, p in enumerate(plans):
        while p["id"] in seen:
            p["id"] = "%s-%d" % (p["id"][:34], i)
        seen.add(p["id"])
        if not p["name"].strip():
            p["name"] = "方案 %d" % (i + 1)
    # 兼容旧代码直接改顶层字段（如 enabled / steps / loop）的写法
    p0 = plans[0]
    if len(plans) == 1 and "enabled" in ck:
        p0["enabled"] = bool(ck.get("enabled"))
    for k in ("loop", "delay_ms", "silent", "relative"):
        if k in ck and ck.get(k) != p0.get(k):
            try:
                if k == "loop":
                    p0["loop"] = max(1, min(999, int(ck.get(k))))
                elif k == "delay_ms":
                    p0["delay_ms"] = max(0, min(600000, int(ck.get(k))))
                else:
                    p0[k] = bool(ck.get(k))
            except Exception:
                pass
    raw_steps = ck.get("steps")
    if isinstance(raw_steps, list) and raw_steps and raw_steps is not p0["steps"]:
        try:
            base_wait = int(ck.get("interval_ms", default_wait) or default_wait)
        except Exception:
            base_wait = default_wait
        norm_steps = [normalize_step(s, base_wait) for s in raw_steps
                      if isinstance(s, dict)]
        if norm_steps and norm_steps != p0["steps"]:
            p0["steps"] = norm_steps
    ck["plans"] = plans
    for k in ("steps", "loop", "delay_ms", "silent", "relative"):
        ck[k] = p0[k]
    ck["enabled"] = any(p["enabled"] for p in plans)
    for k in ("x", "y", "button", "double", "times", "interval_ms"):
        ck.pop(k, None)
    return ck


def enabled_click_plans(ck):
    """触发时要执行的所有方案（按配置顺序）。"""
    return [p for p in ((ck or {}).get("plans") or [])
            if isinstance(p, dict) and p.get("enabled") and p.get("steps")]


def click_is_active(ck):
    """规则当前是否有会执行的点击方案（兼容尚未生成 plans 的旧配置）。"""
    ck = ck or {}
    plans = ck.get("plans")
    if isinstance(plans, list) and plans:
        return bool(enabled_click_plans(ck))
    return bool(ck.get("enabled")) and bool(ck.get("steps"))


def action_grace_seconds(rule):
    """告警后到“动作基本结束”的估计时长，用于在动作/弹窗结束后再重设基准。"""
    a = (rule or {}).get("actions") or {}
    end = 0.0

    def num(v, default, lo=None, hi=None):
        try:
            x = float(v)
        except Exception:
            x = float(default)
        if lo is not None:
            x = max(lo, x)
        if hi is not None:
            x = min(hi, x)
        return x

    pop = a.get("popup") or {}
    if pop.get("enabled") and (rule.get("capture") != "window"):
        dur = num(pop.get("duration_ms"), 2500, 200, 60000) / 1000.0
        blink = int(num(pop.get("blink"), 0, 0, 10))
        popup_end = blink * 2 * 0.17 + dur
        try:
            rx, ry, rw, rh = [int(v) for v in (rule_screen_rect(rule) or rule.get("rect"))]
            px, py, pw_, ph = popup_rect_for(rule)
            overlap = (px < rx + rw and rx < px + pw_ and
                       py < ry + rh and ry < py + ph)
        except Exception:
            overlap = True
        if overlap:
            end = max(end, popup_end)

    click = a.get("click") or {}
    plans = []
    if click.get("enabled"):
        plans = [p for p in (click.get("plans") or [])
                 if isinstance(p, dict) and p.get("enabled")]
        if not plans and click.get("steps"):
            plans = [click]
    total = 0.0
    for p in plans:
        steps = [s for s in (p.get("steps") or []) if isinstance(s, dict)]
        if not steps:
            continue
        loop = int(num(p.get("loop"), 1, 1, 999))
        per = 0.05
        for st in steps:
            times = int(num(st.get("times"), 1, 1, 50))
            per += 0.04 * times + num(st.get("wait_ms"), 200, 0, 600000) / 1000.0
        total += num(p.get("delay_ms"), 300, 0, 600000) / 1000.0 + per * loop
    end = max(end, total)

    keys = a.get("keys") or {}
    if keys.get("enabled") and keys.get("steps"):
        kt = num(keys.get("delay_ms"), 300, 0, 600000) / 1000.0 + 0.1
        for st in keys["steps"]:
            kt += 0.05 + num(st.get("wait_ms"), 200, 0, 600000) / 1000.0
        end = max(end, kt)
    return max(0.8, min(300.0, end + 0.6))


def click_summary(ck):
    """一行描述点击方案，用于列表和日志。"""
    ck = ck or {}
    plans = [p for p in (ck.get("plans") or []) if isinstance(p, dict)]
    active = [p for p in plans if p.get("enabled") and p.get("steps")]
    if len(active) > 1:
        total = sum(len(p.get("steps") or []) for p in active)
        return "点击%d方案/%d步" % (len(active), total)
    src = active[0] if active else (plans[0] if plans else ck)
    steps = [s for s in (src.get("steps") or []) if isinstance(s, dict)]
    loop = max(1, int(src.get("loop", 1) or 1))
    if not steps:
        return "点击"
    txt = "点击%d步" % len(steps)
    if loop > 1:
        txt += "×%d轮" % loop
    return txt


def normalize_popup(p):
    """规范化弹窗配置；area: screen=全屏 / region=跟随监测区域 / custom=自定义矩形。"""
    p = dict(p or {})
    if p.get("area") not in ("screen", "region", "custom"):
        p["area"] = "screen"
    r = p.get("rect")
    if not isinstance(r, (list, tuple)) or len(r) != 4:
        r = [0, 0, 800, 400]
    try:
        r = [int(v) for v in r]
    except Exception:
        r = [0, 0, 800, 400]
    r[2] = max(60, r[2])
    r[3] = max(40, r[3])
    p["rect"] = r
    p["enabled"] = bool(p.get("enabled", True))
    p["click_through"] = bool(p.get("click_through", True))
    try:
        p["duration_ms"] = max(200, min(60000, int(p.get("duration_ms", 2500))))
    except Exception:
        p["duration_ms"] = 2500
    try:
        p["blink"] = max(0, min(10, int(p.get("blink", 2))))
    except Exception:
        p["blink"] = 2
    try:
        p["alpha"] = max(0.2, min(1.0, float(p.get("alpha", 0.9))))
    except Exception:
        p["alpha"] = 0.9
    return p


def popup_rect_for(rule):
    """计算弹窗实际覆盖的屏幕矩形（物理像素，已钳制在屏幕内）。"""
    p = ((rule or {}).get("actions") or {}).get("popup") or {}
    vx, vy, vw, vh = virtual_rect()
    area = p.get("area", "screen")
    if area == "region":
        src = (rule_screen_rect(rule) or rule.get("rect") or [vx, vy, vw, vh])
    elif area == "custom":
        src = p.get("rect") or [vx, vy, vw, vh]
    else:
        return (vx, vy, vw, vh)
    try:
        x, y, w, h = [int(v) for v in src]
    except Exception:
        x, y, w, h = vx, vy, 800, 400
    x = max(vx, min(x, vx + vw - 40))
    y = max(vy, min(y, vy + vh - 30))
    w = max(40, min(w, vx + vw - x))
    h = max(30, min(h, vy + vh - y))
    return (x, y, w, h)


def _merge_rule(d, template=None):
    """把旧配置补齐成当前结构的规则字典。"""
    t = template or new_rule()
    out = dict(t)
    out.update({k: v for k, v in d.items() if k in t})
    out["actions"] = out["actions"] or {}
    acts = {}
    for key in ("popup", "sound", "click", "keys", "notify", "shot"):
        base = dict(t["actions"][key])
        base.update((d.get("actions") or {}).get(key) or {})
        acts[key] = base
    out["actions"] = acts
    # 旧配置只有 x/y/button/... 时，别让模板里的 steps 掩盖它
    raw_click = (d.get("actions") or {}).get("click") or {}
    if isinstance(raw_click, dict) and "steps" not in raw_click:
        acts["click"].pop("steps", None)
    acts["click"] = normalize_click(acts["click"])
    acts["popup"] = normalize_popup(acts["popup"])
    acts["keys"] = normalize_keys(acts["keys"])
    acts["notify"] = normalize_notify(acts["notify"])
    acts["shot"] = normalize_shot(acts["shot"])
    if not isinstance(out.get("rect"), (list, tuple)) or len(out["rect"]) != 4:
        out["rect"] = list(t["rect"])
    out["rect"] = [int(v) for v in out["rect"]]
    if out.get("capture") not in ("screen", "window"):
        out["capture"] = "screen"
    out["rebase_after_alert"] = bool(out.get("rebase_after_alert", False))
    win = out.get("window") if isinstance(out.get("window"), dict) else {}
    try:
        wh = int(win.get("hwnd") or 0)
    except Exception:
        wh = 0
    out["window"] = {"hwnd": wh, "title": str(win.get("title") or ""),
                     "class": str(win.get("class") or ""),
                     "auto_rebind": bool(win.get("auto_rebind", True))}
    rs = d.get("schedule")
    out["schedule"] = normalize_schedule(rs) if isinstance(rs, dict) else None
    return out


def _read_config_file(path):
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("配置格式错误")
    rules = [_merge_rule(r) for r in data.get("rules") or [] if isinstance(r, dict)]
    settings = data.get("settings") if isinstance(data.get("settings"), dict) else {}
    settings.setdefault("max_clicks_per_min", 30)
    settings.setdefault("merge_popups", True)
    settings.setdefault("merge_window_s", 8)
    try:
        settings["max_clicks_per_min"] = max(1, min(600, int(settings["max_clicks_per_min"])))
    except Exception:
        settings["max_clicks_per_min"] = 30
    try:
        settings["merge_window_s"] = max(1, min(120, int(settings["merge_window_s"])))
    except Exception:
        settings["merge_window_s"] = 8
    if not rules:
        rules = [new_rule("告警区域 1")]
    return {"version": 1, "rules": rules, "settings": settings,
            "schedule": normalize_schedule(data.get("schedule")),
            "history": normalize_history(data.get("history"))}


def load_config(path, warn=None):
    """读取配置；主文件损坏时先用 .bak 恢复，再退回默认并保留损坏副本。"""
    path = Path(path)

    def _w(msg):
        log_to_file(msg)
        if warn:
            try:
                warn(msg)
            except Exception:
                pass

    if not path.exists():
        return default_config()
    try:
        return _read_config_file(path)
    except Exception as e:
        _w("配置文件读取失败：%s" % e)
        corrupt_name = ""
        try:
            corrupt = path.with_name(path.name + ".corrupt-" + time.strftime("%Y%m%d-%H%M%S"))
            shutil.copy2(path, corrupt)
            corrupt_name = corrupt.name
        except Exception:
            pass
        bak = path.with_name(path.name + ".bak")
        if bak.exists():
            try:
                cfg = _read_config_file(bak)
                _w("已从备份 %s 恢复配置（原文件已另存为 %s）。" % (bak.name, corrupt_name or "未保存"))
                return cfg
            except Exception as e2:
                _w("备份文件也无法读取：%s" % e2)
        _w("本次使用默认配置（原文件已另存为 %s）。" % (corrupt_name or "未保存"))
        return default_config()


def save_config(path, cfg):
    path = Path(path)
    tmp = Path("%s.%s.tmp" % (path, uuid.uuid4().hex[:6]))
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    try:
        if path.exists():
            shutil.copy2(path, path.with_name(path.name + ".bak"))
    except Exception:
        pass
    os.replace(tmp, path)


# ----------------------------------------------------------------------------
# D. 检测引擎（后台线程）
# ----------------------------------------------------------------------------

class Engine:
    """后台采样线程。GUI 通过 sync() 下发规则，通过 events 队列接收触发事件。"""

    def __init__(self, events):
        self.events = events
        self._lock = threading.RLock()
        self._rules = {}
        self._states = {}
        self._pending_baseline = set()
        self._paused = True
        self._stop = threading.Event()
        self._thread = None
        self._grabber = None
        self._win_grabber = None
        self._preview_rid = None
        self._preview_on = False
        self._sample_once = set()
        self._global_schedule = None

    def set_schedule(self, sched):
        """全局计划（供没有独立计划的规则使用）。"""
        with self._lock:
            self._global_schedule = normalize_schedule(sched) if isinstance(sched, dict) else None

    def set_preview(self, rid, on):
        """只有当前选中且窗口可见的规则才生成预览缩略图（省 CPU）。"""
        self._preview_rid = rid
        self._preview_on = bool(on)

    def request_sample(self, rid):
        """暂停状态下请求做一次采样（采集基准 / 刷新预览用）。"""
        if rid:
            with self._lock:
                self._sample_once.add(rid)

    # ---- 生命周期 ----
    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="pixel-watch-engine", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    @property
    def paused(self):
        return self._paused

    def set_paused(self, paused, refresh_baseline=True):
        with self._lock:
            self._paused = bool(paused)
            if not self._paused and refresh_baseline:
                self._pending_baseline = set(self._rules.keys())
            if self._paused:
                for st in self._states.values():
                    st["alerting"] = False
                    st["pending_since"] = None
                    st["pending_left"] = 0.0
                    st["rebase_at"] = 0.0
                    st["rebase_pending"] = False

    # ---- 规则 ----
    def sync(self, rules):
        with self._lock:
            new_rules = {}
            new_states = {}
            for r in rules:
                rid = r["id"]
                rc = json.loads(json.dumps(r))  # 深拷贝，避免 GUI 线程与采样线程共享可变对象
                new_rules[rid] = rc
                st = self._states.get(rid)
                rect = tuple(rc["rect"])
                cap = rc.get("capture", "screen")
                wh = int((rc.get("window") or {}).get("hwnd") or 0)
                if (st is None or st["rect"] != rect or st["compare"] != rc["compare"]
                        or st.get("capture") != cap or st.get("hwnd") != wh):
                    st = {
                        "rect": rect, "compare": rc["compare"],
                        "capture": cap, "hwnd": wh,
                        "baseline": None, "prev": None,
                        "armed": True, "last_fire": 0.0, "alerting": False,
                        "pending_since": None, "pending_left": 0.0,
                        "confirm_base": None,
                        "next_due": 0.0, "thumb_ts": 0.0, "sched_on": True,
                        "enabled": True, "rebase_pending": False, "rebase_at": 0.0,
                        "value": 0.0, "ratio": 0.0, "rgb": (0, 0, 0),
                        "thumb": None, "thumb_w": 0, "thumb_h": 0,
                        "err": "", "ts": 0.0,
                    }
                    self._pending_baseline.add(rid)
                new_states[rid] = st
            self._rules = new_rules
            self._states = new_states
            self._pending_baseline &= set(new_rules.keys())

    def set_baseline(self, rid):
        with self._lock:
            self._pending_baseline.add(rid)
            st = self._states.get(rid)
            if st is not None:
                st["rebase_at"] = 0.0
                st["rebase_pending"] = False

    def is_armed(self, rid):
        with self._lock:
            st = self._states.get(rid)
            return bool(st["armed"]) if st else True

    def get_stats(self, rid):
        with self._lock:
            st = self._states.get(rid)
            if not st:
                return None
            return {

                "value": st["value"], "ratio": st["ratio"], "rgb": st["rgb"],
                "alerting": st["alerting"], "armed": st["armed"],
                "pending": st["pending_since"] is not None,
                "pending_left": st["pending_left"],
                "thumb": st["thumb"], "thumb_w": st["thumb_w"], "thumb_h": st["thumb_h"],
                "thumb_ts": st["thumb_ts"], "err": st["err"], "ts": st["ts"],
            }

    # ---- 后台循环 ----
    def _run(self):
        if self._grabber is None:
            try:
                self._grabber = ScreenGrab()
            except Exception as e:
                self.events.put({"kind": "log", "msg": "抓屏初始化失败：%s" % e})
                return
        if self._win_grabber is None:
            try:
                self._win_grabber = WindowGrab()
            except Exception as e:
                self._win_grabber = None
                self.events.put({"kind": "log", "msg": "窗口抓取初始化失败：%s" % e})
        while not self._stop.is_set():
            now = time.monotonic()
            try:
                with self._lock:
                    items = list(self._rules.items())
                for rid, rule in items:
                    if self._stop.is_set():
                        break
                    with self._lock:
                        st = self._states.get(rid)
                    if st is None:
                        continue
                    if not rule.get("enabled", True):
                        st["enabled"] = False
                        st["next_due"] = now + 1.0
                        st["err"] = ""
                        st["alerting"] = False
                        st["pending_since"] = None
                        st["pending_left"] = 0.0
                        st["rebase_at"] = 0.0
                        continue
                    if not st.get("enabled", True):
                        # 重新启用规则：以当前画面为新基准，避免拿停用前的旧基准误报
                        st["enabled"] = True
                        self._pending_baseline.add(rid)
                        st["next_due"] = now
                    if now < st["next_due"]:
                        continue
                    with self._lock:
                        paused = self._paused
                        once = rid in self._sample_once
                        if once:
                            self._sample_once.discard(rid)
                    if paused and not once:
                        # 暂停 = 完全停止识别（不抓屏，避免光标闪烁）
                        st["next_due"] = now + 0.5
                        st["alerting"] = False
                        continue
                    ra = st.get("rebase_at") or 0.0
                    if ra:
                        if now < ra:
                            # 告警动作/弹窗还在进行：先不采样，等结束后再取新基准
                            st["next_due"] = min(now + 0.2, ra)
                            continue
                        st["rebase_at"] = 0.0
                        self._pending_baseline.add(rid)
                        st["rebase_pending"] = True
                        st["next_due"] = now
                    # 计划门控：规则可用独立计划，未设置则跟随全局计划
                    sched = (rule.get("schedule")
                             if isinstance(rule.get("schedule"), dict)
                             else self._global_schedule)
                    if (isinstance(sched, dict) and sched.get("enabled")
                            and not once and not schedule_allows(sched)):
                        if st.get("sched_on", True):
                            st["sched_on"] = False
                            st["alerting"] = False
                            st["pending_since"] = None
                            st["pending_left"] = 0.0
                        st["next_due"] = now + 1.0
                        continue
                    if not st.get("sched_on", True):
                        # 重新进入计划时间段：以当时画面为新基准
                        st["sched_on"] = True
                        self._pending_baseline.add(rid)
                        st["next_due"] = now
                    interval = max(80, int(rule.get("interval_ms", 500))) / 1000.0
                    st["next_due"] = now + interval
                    try:
                        self._sample(rid, rule, st, now)
                    except Exception as e:
                        st["err"] = str(e)
                        st["next_due"] = now + 1.0
            except Exception:
                self.events.put({"kind": "log", "msg": "采样异常：\n" + traceback.format_exc(limit=2)})
            time.sleep(0.02)
        if self._grabber:
            self._grabber.close()
            self._grabber = None
        if self._win_grabber:
            self._win_grabber.close()
            self._win_grabber = None

    def _sample(self, rid, rule, st, now):
        x, y, w, h = [int(v) for v in rule["rect"]]
        if w < 1 or h < 1:
            st["err"] = "区域尺寸无效"
            return
        if rule.get("capture") == "window":
            if self._win_grabber is None:
                st["err"] = "窗口抓取不可用"
                return
            hwnd = int((rule.get("window") or {}).get("hwnd") or 0)
            try:
                cur = self._win_grabber.grab(hwnd, x, y, w, h)
            except Exception as e:
                st["err"] = str(e)
                st["alerting"] = False
                st["pending_since"] = None
                return
            if len(cur) != w * h * 4:
                st["err"] = "窗口尺寸小于监测区域，请重新框选"
                st["alerting"] = False
                st["pending_since"] = None
                return
        else:
            vx, vy, vw, vh = virtual_rect()
            # 允许部分越界，但完全在屏幕外则报错
            if x + w <= vx or y + h <= vy or x >= vx + vw or y >= vy + vh:
                st["err"] = "区域不在屏幕范围内"
                st["alerting"] = False
                return
            cur = self._grabber.grab(x, y, w, h)
        st["err"] = ""

        refresh_base = rid in self._pending_baseline
        if refresh_base:
            self._pending_baseline.discard(rid)
            st["pending_since"] = None
            st["pending_left"] = 0.0
            st["confirm_base"] = None
        pre_prev = st["prev"]

        if rule["compare"] == "baseline":
            if refresh_base or st["baseline"] is None or len(st["baseline"]) != len(cur):
                st["baseline"] = cur
            ref = st["baseline"]
        else:
            ref = None if refresh_base else st["prev"]
            if st["prev"] is None or refresh_base:
                st["prev"] = cur

        identical = False
        if ref is None or len(ref) != len(cur):
            value, ratio, rgb = 0.0, 0.0, self._mean_rgb(cur)
        elif cur == ref:
            # 字节级完全一致：跳过差异计算（静态画面省 CPU）
            identical = True
            value, ratio = 0.0, 0.0
            # 刚采基准时同步算一次平均色，避免预览颜色一直停在旧值
            rgb = self._mean_rgb(cur) if refresh_base else st["rgb"]
        else:
            value, ratio, rgb = compute_diff(cur, ref, w, h,
                                             int(rule.get("pixel_tol", 18)),
                                             int(rule.get("max_samples", 8000)))

        if rule["compare"] == "frame":
            st["prev"] = cur

        if rule.get("metric") == "ratio":
            cond = (ratio * 100.0) >= float(rule.get("threshold", 5.0))
        else:
            cond = value >= float(rule.get("threshold", 8.0))

        st["value"], st["ratio"], st["rgb"] = value, ratio, rgb
        st["ts"] = time.time()

        # 缩略图（只给当前预览的规则生成，1 秒一张，小尺寸）
        if (self._preview_on and rid == self._preview_rid
                and now - st["thumb_ts"] >= 1.0):
            if identical and st.get("thumb"):
                st["thumb_ts"] = now       # 画面没变，沿用上一张
            else:
                tw, th, rgb_data = 0, 0, None
                try:
                    rgb_data, tw, th = make_thumb(cur, w, h, 160, 100)
                except Exception:
                    pass
                if rgb_data:
                    st["thumb"], st["thumb_w"], st["thumb_h"] = rgb_data, tw, th
                st["thumb_ts"] = now

        if self._paused:
            st["alerting"] = False
            st["pending_since"] = None
            st["pending_left"] = 0.0
            return

        cooldown = max(0.0, float(rule.get("cooldown_s", 5.0)))
        repeat_s = max(0.0, float(rule.get("repeat_s", 0.0)))
        confirm_s = max(0.0, float(rule.get("confirm_s", 0) or 0))
        tol = int(rule.get("pixel_tol", 18))
        samples = int(rule.get("max_samples", 8000))

        def metric_cond(v, r):
            if rule.get("metric") == "ratio":
                return (r * 100.0) >= float(rule.get("threshold", 5.0))
            return v >= float(rule.get("threshold", 8.0))

        # —— 确认等待：变化持续 confirm_s 秒仍未恢复，才真正告警 ——
        if confirm_s > 0:
            still = cond
            if (st["pending_since"] is not None
                    and rule["compare"] == "frame" and st["confirm_base"]):
                v2, r2, _g2 = compute_diff(cur, st["confirm_base"], w, h, tol, samples)
                still = metric_cond(v2, r2)

            if cond and st["pending_since"] is None and st["armed"]:
                st["pending_since"] = now
                st["confirm_base"] = (st["baseline"] if rule["compare"] == "baseline"
                                      else pre_prev)
                st["pending_left"] = confirm_s
                st["alerting"] = False
                self.events.put({"kind": "pending",
                                 "rule": json.loads(json.dumps(rule)),
                                 "confirm_s": confirm_s})
                return

            if st["pending_since"] is not None:
                if not still:
                    st["pending_since"] = None
                    st["confirm_base"] = None
                    st["pending_left"] = 0.0
                    st["alerting"] = False
                    st["armed"] = True
                    self.events.put({"kind": "pending_cancel",
                                     "rule": json.loads(json.dumps(rule))})
                    return
                left = confirm_s - (now - st["pending_since"])
                if left > 0:
                    st["pending_left"] = left
                    st["alerting"] = False
                    return
                st["pending_since"] = None
                st["confirm_base"] = None
                st["pending_left"] = 0.0
                cond = True

        if cond:
            fire = False
            if st["armed"] and (now - st["last_fire"]) >= cooldown:
                fire = True
                st["armed"] = False
            elif (not st["armed"]) and repeat_s > 0 and (now - st["last_fire"]) >= repeat_s:
                fire = True
            if fire:
                st["last_fire"] = now
                st["alerting"] = True
                if (rule.get("rebase_after_alert")
                        and rule.get("compare") == "baseline"):
                    # 等弹窗/点击/键盘动作基本结束后，再以当时画面为新基准；
                    # 期间不采样，避免把自己弹窗或点击造成的画面变化当成新告警。
                    # 帧间模式没有“基准画面”概念，此选项不生效。
                    st["rebase_at"] = now + action_grace_seconds(rule)
                self.events.put({
                    "kind": "trigger", "rule": json.loads(json.dumps(rule)),
                    "value": value, "ratio": ratio, "rgb": rgb,
                })
        else:
            if st["alerting"]:
                # 自动重设基准后同一画面变回“正常”，不再报“已恢复”，
                # 否则会误以为异常真的消失了。
                if not st.get("rebase_pending"):
                    self.events.put({"kind": "recover",
                                     "rule": json.loads(json.dumps(rule))})
            st["alerting"] = False
            st["armed"] = True
            st["rebase_pending"] = False

    @staticmethod
    def _mean_rgb(data):
        mv = memoryview(data)
        n = len(mv) // 4
        if n <= 0:
            return (0, 0, 0)
        sr = sg = sb = 0
        step = max(1, n // 4096)
        cnt = 0
        for i in range(0, n, step):
            o = i * 4
            sb += mv[o]
            sg += mv[o + 1]
            sr += mv[o + 2]
            cnt += 1
        return (sr // cnt, sg // cnt, sb // cnt)


# ----------------------------------------------------------------------------
# E. 弹窗
# ----------------------------------------------------------------------------

def _apply_ex_flags(win, add_flags):
    """给 Toplevel（及其 wrapper）追加扩展样式；失败静默忽略。"""
    try:
        win.update_idletasks()
        hwnd = win.winfo_id()
        targets = [hwnd]
        parent = user32.GetParent(hwnd)
        if parent:
            targets.append(parent)
        for hwnd in targets:
            cur = _get_exstyle(hwnd)
            _set_exstyle(hwnd, cur | add_flags)
            user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
    except Exception:
        pass


class PopupManager:
    """超大纯色弹窗。两种模式：
       flash —— 点击穿透的全屏闪烁层，不抢焦点、不影响自动点击（推荐）；
       modal —— 普通置顶窗口，需要手动关掉（此时点击动作会提前执行）。
    """

    def __init__(self, root):
        self.root = root
        self._windows = set()
        self._timers = {}
        self._info = {}

    def show(self, rule, value=0.0, ratio=0.0, rect=None, force_through=False,
             merged=None):
        """按配置的区域显示弹窗；force_through 时强制点击穿透（防止挡住点击）。
        merged 不为空时表示这是合并弹窗，其中是最近触发过的规则名。"""
        cfg = rule["actions"]["popup"]
        color = cfg.get("color") or "#ff1f1f"
        text_color = cfg.get("text_color") or "#ffffff"
        click_through = bool(cfg.get("click_through", True)) or bool(force_through)
        alpha = max(0.2, min(1.0, float(cfg.get("alpha", 0.9))))
        duration = max(200, int(cfg.get("duration_ms", 2500)))
        blink = max(0, int(cfg.get("blink", 2)))

        if rect is None:
            rect = popup_rect_for(rule)
        x, y, w, h = [int(v) for v in rect]
        w, h = max(40, w), max(30, h)

        title = (cfg.get("text") or "").strip()
        if not title:
            if merged and len(merged) > 1:
                shown = "、".join(merged[:3])
                if len(merged) > 3:
                    shown += " 等 %d 条" % len(merged)
                title = "⚠ 检测到 %d 条规则变化：%s" % (len(merged), shown)
            else:
                title = "⚠ 检测到变化：%s" % rule.get("name", "")
        rr = rule_screen_rect(rule) or tuple(rule["rect"])
        sub = "%s  ·  色差 %.1f   变化像素 %.1f%%   区域 %d,%d %d×%d" % (
            time.strftime("%H:%M:%S"), value, ratio * 100.0,
            rr[0], rr[1], rr[2], rr[3])
        if merged and len(merged) > 1:
            sub = "合并提醒（%d 条）  ·  " % len(merged) + sub

        try:
            win = tk.Toplevel(self.root)
        except Exception:
            return
        win.withdraw()
        win.overrideredirect(True)
        win.geometry("%dx%d+%d+%d" % (w, h, x, y))
        win.configure(bg=color)
        win.attributes("-topmost", True)

        family = "Microsoft YaHei UI"
        wrap = max(60, w - 24)
        show_sub = h >= 120
        show_hint = click_through and h >= 170

        # 按标题长度和弹窗尺寸选一个不溢出的字号
        fs = max(10, min(int(h * 0.14), int(w * 0.09), 110))
        while fs > 10:
            per_line = max(1, int(wrap / (fs * 1.02)))
            lines = max(1, (len(title) + per_line - 1) // per_line)
            need = lines * fs * 1.4
            if show_sub:
                need += fs // 3 * 1.9
            if show_hint:
                need += fs // 5 * 1.9
            if need <= h * 0.92:
                break
            fs -= 2

        # 负号 = 以像素为单位，避免被 DPI/点数换算放大
        f1 = (family, -max(10, fs), "bold")
        f2 = (family, -max(9, fs // 3))
        f3 = (family, -max(8, fs // 5))

        frame = tk.Frame(win, bg=color)
        frame.pack(fill="both", expand=True)

        # 先占住底部区域，再让标题填满剩余空间，避免把副标题/按钮挤出去
        if click_through:
            if show_hint:
                tk.Label(frame, text="（鼠标可直接穿透本提示 · F12 关闭）", bg=color,
                         fg=text_color, font=f3).pack(side="bottom", pady=(0, 6))
        else:
            win.bind("<Escape>", lambda e: self.close(win))
            win.bind("<Return>", lambda e: self.close(win))
            win.bind("<Button-1>", lambda e: self.close(win))
            if h >= 110:
                tk.Button(frame, text="知道了（点击/Enter/Esc）", font=f2,
                          command=lambda: self.close(win), padx=10, pady=2).pack(
                    side="bottom", pady=(0, 6))

        if show_sub:
            tk.Label(frame, text=sub, bg=color, fg=text_color, font=f2,
                     wraplength=wrap, justify="center").pack(side="bottom", pady=(2, 2))

        tk.Label(frame, text=title, bg=color, fg=text_color, font=f1,
                 wraplength=wrap, justify="center").pack(
            expand=True, fill="both", padx=6, pady=(4, 0))

        if click_through:
            win.attributes("-alpha", alpha)
            win.deiconify()
            _apply_ex_flags(win, WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
        else:
            win.attributes("-alpha", max(alpha, 0.75))
            win.deiconify()
            win.lift()
            win.focus_force()
            _apply_ex_flags(win, WS_EX_TOOLWINDOW)

        self._windows.add(win)
        self._info[win] = {"rect": (x, y, w, h), "ct": click_through}
        self._schedule(win, alpha, blink, duration)

    def _schedule(self, win, alpha, blink, duration):
        steps = []

        def later(ms, fn, *a):
            try:
                return self.root.after(ms, fn, *a)
            except Exception:
                return None

        def close_later():
            self._timers.pop(win, None)
            self.close(win, force=True)

        def phase(i, t):
            if win not in self._windows:
                return
            if i >= blink * 2:
                self._timers[win] = later(duration, close_later)
                return
            try:
                win.attributes("-alpha", alpha * (0.22 if i % 2 else 1.0))
            except Exception:
                pass
            self._timers[win] = later(170, phase, i + 1, t)

        if blink > 0:
            phase(0, 0)
        else:
            self._timers[win] = later(duration, close_later)

    def close(self, win, force=False):
        tid = self._timers.pop(win, None)
        if tid:
            try:
                self.root.after_cancel(tid)
            except Exception:
                pass
        self._windows.discard(win)
        self._info.pop(win, None)
        try:
            win.destroy()
        except Exception:
            pass

    def close_blocking(self, points):
        """关闭“不可点击穿透”的弹窗中、覆盖到这些点击坐标的那些。返回关闭数量。"""
        if not points or not self._info:
            return 0
        closed = 0
        for win in list(self._windows):
            info = self._info.get(win)
            if not info or info.get("ct"):
                continue
            px, py, pw, ph = info["rect"]
            for (tx, ty) in points:
                if px <= tx < px + pw and py <= ty < py + ph:
                    self.close(win, force=True)
                    closed += 1
                    break
        return closed

    def close_all(self):
        for w in list(self._windows):
            self.close(w, force=True)

    def close_through(self):
        """只关闭“点击穿透”的弹窗（合并提醒时用，留着模态弹窗不打断用户操作）。"""
        for w in list(self._windows):
            if (self._info.get(w) or {}).get("ct"):
                self.close(w, force=True)

    def close_through_covering(self, rect):
        """关闭覆盖指定屏幕矩形的“点击穿透”弹窗，返回关闭数量。"""
        if not rect:
            return 0
        try:
            x, y, w, h = [int(v) for v in rect]
        except Exception:
            return 0
        closed = 0
        for win in list(self._windows):
            info = self._info.get(win)
            if not info or not info.get("ct"):
                continue
            px, py, pw, ph = info["rect"]
            if px < x + w and x < px + pw and py < y + h and y < py + ph:
                self.close(win, force=True)
                closed += 1
        return closed


# ----------------------------------------------------------------------------
# F. 声音
# ----------------------------------------------------------------------------

def play_sound(cfg, stop_event=None):
    if winsound is None:
        return
    def stopped():
        return stop_event is not None and stop_event.is_set()
    kind = cfg.get("kind", "alarm")
    rep = max(1, min(20, int(cfg.get("repeat", 1))))
    try:
        if kind == "wav":
            p = (cfg.get("wav") or "").strip()
            if p and os.path.isfile(p):
                winsound.PlaySound(p, winsound.SND_FILENAME | winsound.SND_ASYNC)
            else:
                winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
            return
        if kind in ("ding", "warn", "error"):
            beep = {"ding": winsound.MB_ICONASTERISK,
                    "warn": winsound.MB_ICONEXCLAMATION,
                    "error": winsound.MB_ICONHAND}[kind]
            for i in range(rep):
                if stopped():
                    return
                winsound.MessageBeep(beep)
                if i < rep - 1:
                    if stop_event is not None:
                        if stop_event.wait(0.35):
                            return
                    else:
                        time.sleep(0.35)
            return
        for _ in range(rep):
            if stopped():
                return
            winsound.Beep(1320, 110)
            if stopped():
                return
            winsound.Beep(880, 110)
            if stopped():
                return
            winsound.Beep(1320, 160)
            if stopped():
                return
            time.sleep(0.05)
    except Exception:
        try:
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        except Exception:
            pass


# ----------------------------------------------------------------------------
# F2. 多步点击序列
# ----------------------------------------------------------------------------

class ClickSequence(threading.Thread):
    """按列表顺序执行多个点击方案；每个方案内部多步骤、可选循环。"""

    def __init__(self, app, rule_id, plans, relative=False, hwnd=0):
        super().__init__(daemon=True, name="pixel-watch-clicks")
        self.app = app
        self.rule_id = rule_id
        if isinstance(plans, dict):
            one = json.loads(json.dumps(plans))
            if relative:
                one["relative"] = True
            plans = [one]
        else:
            plans = json.loads(json.dumps(plans or []))
        self.plans = [normalize_click_plan(p) for p in plans if isinstance(p, dict)]
        self.relative = bool(relative)
        self.hwnd = int(hwnd or 0)
        self.token = uuid.uuid4().hex[:8]
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        app = self.app
        plans = self.plans
        vx, vy, vw, vh = virtual_rect()
        done_clicks = 0
        reason = ""
        app.post_log("🖱 点击序列开始：%d 个方案" % len(plans), "ok")
        try:
            if not plans:
                reason = "没有方案"
                return
            for plan in plans:
                steps = plan["steps"]
                loop = max(1, int(plan.get("loop", 1)))
                if not steps:
                    continue
                delay = max(0, int(plan.get("delay_ms", 0))) / 1000.0
                if delay > 0 and self._stop.wait(delay):
                    reason = "已停止"
                    return
                origin = get_cursor_pos() if plan.get("silent", True) else None
                rel = bool(plan.get("relative"))
                try:
                    for li in range(loop):
                        for si, st in enumerate(steps):
                            if self._stop.is_set():
                                reason = "已停止"
                                return
                            if app.click_panic():
                                reason = "紧急停止保护中"
                                return
                            x, y = int(st["x"]), int(st["y"])
                            if rel:
                                o = client_origin(self.hwnd)
                                cw, ch = client_size(self.hwnd)
                                if not o or cw < 1 or ch < 1:
                                    app.post_log("点击序列中止：目标窗口已不存在，无法换算相对坐标。", "err")
                                    reason = "目标窗口不存在"
                                    return
                                if not (0 <= x < cw and 0 <= y < ch):
                                    app.post_log("点击序列中止：相对坐标 (%d,%d) 超出目标窗口客户区 %d×%d。"
                                                 % (x, y, cw, ch), "err")
                                    reason = "相对坐标超出窗口"
                                    return
                                x += o[0]
                                y += o[1]
                            if not (vx <= x < vx + vw and vy <= y < vy + vh):
                                app.post_log("点击序列中止：(%d,%d) 不在屏幕范围内。" % (x, y), "err")
                                reason = "坐标越界"
                                return
                            if not app.take_click_token(int(st["times"])):
                                app.post_log("点击序列中止：已达每分钟点击上限。", "err")
                                reason = "限流"
                                return
                            send_click(x, y, st["button"], bool(st["double"]),
                                       int(st["times"]), self._stop)
                            done_clicks += int(st["times"])
                            last = (li == loop - 1 and si == len(steps) - 1)
                            if not last:
                                wait = float(st.get("wait_ms", 200)) / 1000.0
                                if wait > 0 and self._stop.wait(wait):
                                    reason = "已停止"
                                    return
                finally:
                    if origin:
                        try:
                            user32.SetCursorPos(int(origin[0]), int(origin[1]))
                        except Exception:
                            pass
                if self._stop.is_set():
                    reason = "已停止"
                    return
        except Exception as e:
            reason = "出错：%s" % e
            app.post_log("点击序列出错：%s" % e, "err")
        finally:
            if not reason:
                app.post_log("🖱 点击序列完成：%d 个方案，共点击 %d 次。" % (
                    len(plans), done_clicks), "ok")
            elif reason not in ("已停止", "紧急停止保护中"):
                app.post_log("🖱 点击序列中止：%s（已执行 %d 次点击）" % (reason, done_clicks), "warn")
            app.post_event({"kind": "seq_done", "rule_id": self.rule_id,
                            "token": self.token, "clicks": done_clicks, "reason": reason})


# ----------------------------------------------------------------------------
# F2b. 键盘序列
# ----------------------------------------------------------------------------

class KeySequence(threading.Thread):
    """按顺序发送多个组合键，每步可设后等待；用于单键或多步键盘动作。"""

    def __init__(self, app, rule_id, cfg):
        super().__init__(daemon=True, name="pixel-watch-keys")
        self.app = app
        self.rule_id = rule_id
        self.cfg = normalize_keys(json.loads(json.dumps(cfg or {})))
        self.token = uuid.uuid4().hex[:8]
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        app = self.app
        cfg = self.cfg
        steps = [s for s in (cfg.get("steps") or []) if s.get("combo")]
        delay = max(0, int(cfg.get("delay_ms", 0))) / 1000.0
        reason = ""
        done = 0
        app.post_log("⌨ 键盘序列开始：%d 步" % len(steps), "ok")
        try:
            if not steps:
                reason = "没有按键"
                return
            if delay > 0 and self._stop.wait(delay):
                reason = "已停止"
                return
            for i, st in enumerate(steps):
                if self._stop.is_set() or app.click_panic():
                    reason = "已停止"
                    return
                send_keys(st["combo"], self._stop)
                done += 1
                if i < len(steps) - 1:
                    wait = float(st.get("wait_ms", 200)) / 1000.0
                    if wait > 0 and self._stop.wait(wait):
                        reason = "已停止"
                        return
        except Exception as e:
            reason = "出错：%s" % e
            app.post_log("键盘序列出错：%s" % e, "err")
        finally:
            if not reason:
                app.post_log("⌨ 键盘序列完成：共发送 %d 步。" % done, "ok")
            elif reason not in ("已停止",):
                app.post_log("⌨ 键盘序列中止：%s（已发送 %d 步）" % (reason, done), "warn")
            app.post_event({"kind": "keys_done", "rule_id": self.rule_id,
                            "token": self.token, "keys": done, "reason": reason})


# ----------------------------------------------------------------------------
# F3. 系统托盘（Shell_NotifyIcon + 隐藏窗口消息循环）
# ----------------------------------------------------------------------------

WM_APP = 0x8000
WM_TRAYICON = WM_APP + 1
WM_TRAY_STATUS = WM_APP + 2
WM_TRAY_INFO = WM_APP + 3
WM_SHOW_EXISTING = WM_APP + 9
WM_CLOSE = 0x0010
WM_NULL = 0x0000
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205

NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO = 0x1, 0x2, 0x4, 0x10
NIIF_INFO = 0x1
IMAGE_ICON = 1
LR_LOADFROMFILE, LR_DEFAULTSIZE = 0x0010, 0x0040
MF_STRING, MF_SEPARATOR = 0x0, 0x800
TPM_RIGHTBUTTON, TPM_RETURNCMD, TPM_NONOTIFY = 0x2, 0x100, 0x80

WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT,
                             wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", ctypes.c_void_p),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", ctypes.c_void_p),
        ("hIcon", ctypes.c_void_p),
        ("hCursor", ctypes.c_void_p),
        ("hbrBackground", ctypes.c_void_p),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


class GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]


class POWERBROADCAST_SETTING(ctypes.Structure):
    _fields_ = [("PowerSetting", GUID), ("DataLength", wintypes.DWORD),
                ("Data", ctypes.c_ubyte * 1)]


GUID_CONSOLE_DISPLAY_STATE = GUID(
    0x6FE69556, 0x704A, 0x47A0,
    (ctypes.c_ubyte * 8)(0x8F, 0x24, 0xC2, 0x8D, 0x93, 0x6F, 0xDA, 0x47))

WM_POWERBROADCAST = 0x0218
PBT_APMSUSPEND = 0x0004
PBT_APMRESUMESUSPEND = 0x0007
PBT_APMRESUMEAUTOMATIC = 0x0012
PBT_POWERSETTINGCHANGE = 0x8013


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", ctypes.c_void_p),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", ctypes.c_byte * 16),
        ("hBalloonIcon", ctypes.c_void_p),
    ]


kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)

kernel32.GetModuleHandleW.restype = ctypes.c_void_p
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
user32.CreateWindowExW.restype = ctypes.c_void_p
user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                   wintypes.DWORD, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_int, ctypes.c_int, wintypes.HWND,
                                   ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
user32.DefWindowProcW.restype = ctypes.c_ssize_t
user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT,
                                  wintypes.WPARAM, wintypes.LPARAM]
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.LoadImageW.restype = ctypes.c_void_p
user32.LoadImageW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, wintypes.UINT,
                              ctypes.c_int, ctypes.c_int, wintypes.UINT]
user32.LoadIconW.restype = ctypes.c_void_p
user32.LoadIconW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
user32.CreatePopupMenu.restype = ctypes.c_void_p
user32.AppendMenuW.argtypes = [ctypes.c_void_p, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
user32.SetMenuDefaultItem.argtypes = [ctypes.c_void_p, wintypes.UINT, wintypes.UINT]
user32.TrackPopupMenu.restype = ctypes.c_int
user32.TrackPopupMenu.argtypes = [ctypes.c_void_p, wintypes.UINT, ctypes.c_int,
                                  ctypes.c_int, ctypes.c_int, wintypes.HWND, ctypes.c_void_p]
user32.DestroyMenu.argtypes = [ctypes.c_void_p]
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
powrprof = ctypes.WinDLL("powrprof", use_last_error=True)
powrprof.PowerSettingRegisterNotification.argtypes = [
    ctypes.POINTER(GUID), wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
powrprof.PowerSettingUnregisterNotification.argtypes = [ctypes.c_void_p]
shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
shell32.Shell_NotifyIconW.restype = wintypes.BOOL


class TrayIcon:
    """托盘图标：右键菜单（显示 / 暂停 / 退出），双击显示窗口。

    所有命令通过 app.post_event 投递到 Tk 线程执行，托盘线程只做消息循环。
    """

    CLASS_NAME = "PixelWatchTrayWnd"

    def __init__(self, app, icon_path=None):
        self.app = app
        self.icon_path = str(icon_path) if icon_path else ""
        self.hwnd = None
        self.hicon = None
        self._owns_icon = False
        self._thread = None
        self._ready = threading.Event()
        self._ok = False
        self._status = "Pixel Watch"
        self._balloon = ("", "")
        self._power = None
        self._proc = WNDPROC(self._on_message)  # 必须持有引用，防止被回收

    @property
    def ok(self):
        return self._ok

    def start(self, timeout=3.0):
        self._thread = threading.Thread(target=self._run, name="pixel-watch-tray", daemon=True)
        self._thread.start()
        self._ready.wait(timeout)
        return self._ok

    def _run(self):
        try:
            hinst = kernel32.GetModuleHandleW(None)
            wc = WNDCLASSW()
            wc.style = 0
            wc.lpfnWndProc = ctypes.cast(self._proc, ctypes.c_void_p)
            wc.hInstance = hinst
            wc.lpszClassName = self.CLASS_NAME
            user32.RegisterClassW(ctypes.byref(wc))
            self.hwnd = user32.CreateWindowExW(
                0, self.CLASS_NAME, "PixelWatchTray", 0,
                0, 0, 0, 0, None, None, hinst, None)
            if not self.hwnd:
                self._ready.set()
                return
            self.hicon = self._load_icon()
            try:
                self._power = ctypes.c_void_p()
                powrprof.PowerSettingRegisterNotification(
                    ctypes.byref(GUID_CONSOLE_DISPLAY_STATE), 0, self.hwnd,
                    ctypes.byref(self._power))
            except Exception:
                self._power = None
            nid = self._new_nid()
            nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
            nid.uCallbackMessage = WM_TRAYICON
            nid.hIcon = self.hicon
            nid.szTip = self._status
            if shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)):
                self._ok = True
            self._ready.set()
            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception:
            self._ready.set()
        finally:
            self._cleanup()

    def _new_nid(self):
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self.hwnd
        nid.uID = 1
        return nid

    def _load_icon(self):
        if self.icon_path and os.path.isfile(self.icon_path):
            h = user32.LoadImageW(None, self.icon_path, IMAGE_ICON, 0, 0,
                                  LR_LOADFROMFILE | LR_DEFAULTSIZE)
            if h:
                self._owns_icon = True
                return h
        return user32.LoadIconW(None, ctypes.c_void_p(32512))  # IDI_APPLICATION

    def _on_message(self, hwnd, msg, wparam, lparam):
        try:
            if msg == WM_TRAYICON:
                event = int(lparam) & 0xFFFF
                if event in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                    self.app.post_event({"kind": "tray", "cmd": "show"})
                    return 0
                if event == WM_RBUTTONUP:
                    self._show_menu(hwnd)
                    return 0
            elif msg == WM_TRAY_STATUS:
                self._apply_status()
                return 0
            elif msg == WM_POWERBROADCAST:
                global _display_on
                if msg == WM_POWERBROADCAST:
                    if wparam == PBT_POWERSETTINGCHANGE:
                        try:
                            ps = ctypes.cast(ctypes.c_void_p(int(lparam)),
                                             ctypes.POINTER(POWERBROADCAST_SETTING)).contents
                            _display_on = int(ps.Data[0]) != 0
                        except Exception:
                            pass
                    elif wparam == PBT_APMSUSPEND:
                        _display_on = False
                    elif wparam in (PBT_APMRESUMESUSPEND, PBT_APMRESUMEAUTOMATIC):
                        _display_on = True
                return True
            elif msg == WM_TRAY_INFO:
                self._show_balloon()
                return 0
            elif msg == WM_SHOW_EXISTING:
                self.app.post_event({"kind": "tray", "cmd": "show"})
                return 0
            elif msg == WM_CLOSE:
                user32.DestroyWindow(hwnd)
                return 0
        except Exception:
            pass
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _show_menu(self, hwnd):
        # 用“用户意图”而不是引擎实际状态：计划外待命时也显示“暂停监控”
        running = bool(getattr(self.app, "_want_running", False))
        hmenu = user32.CreatePopupMenu()
        user32.AppendMenuW(hmenu, MF_STRING, 1, "显示主窗口")
        user32.AppendMenuW(hmenu, MF_STRING, 2, "暂停监控" if running else "开始监控")
        user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(hmenu, MF_STRING, 3, "退出 Pixel Watch")
        user32.SetMenuDefaultItem(hmenu, 1, 0)
        pt = POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        user32.SetForegroundWindow(hwnd)
        cmd = user32.TrackPopupMenu(hmenu, TPM_RIGHTBUTTON | TPM_RETURNCMD | TPM_NONOTIFY,
                                    pt.x, pt.y, 0, hwnd, None)
        user32.PostMessageW(hwnd, WM_NULL, 0, 0)
        user32.DestroyMenu(hmenu)
        if cmd == 1:
            self.app.post_event({"kind": "tray", "cmd": "show"})
        elif cmd == 2:
            self.app.post_event({"kind": "tray", "cmd": "toggle"})
        elif cmd == 3:
            self.app.post_event({"kind": "tray", "cmd": "quit"})

    def set_status(self, text):
        text = str(text)
        if text == self._status:
            return
        self._status = text
        if self.hwnd:
            user32.PostMessageW(self.hwnd, WM_TRAY_STATUS, 0, 0)

    def _apply_status(self):
        nid = self._new_nid()
        nid.uFlags = NIF_TIP
        nid.szTip = self._status[:127]
        shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def show_balloon(self, title, text):
        self._balloon = (str(title), str(text))
        if self.hwnd:
            user32.PostMessageW(self.hwnd, WM_TRAY_INFO, 0, 0)

    def _show_balloon(self):
        title, text = self._balloon
        nid = self._new_nid()
        nid.uFlags = NIF_INFO
        nid.szInfoTitle = title[:63]
        nid.szInfo = text[:255]
        nid.dwInfoFlags = NIIF_INFO
        shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def _cleanup(self):
        try:
            if self.hwnd:
                nid = self._new_nid()
                shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
        except Exception:
            pass
        try:
            if self.hicon and self._owns_icon:
                user32.DestroyIcon(self.hicon)
        except Exception:
            pass
        self._ok = False
        try:
            if self._power:
                powrprof.PowerSettingUnregisterNotification(self._power)
                self._power = None
        except Exception:
            pass
        try:
            if self.hwnd:
                user32.DestroyWindow(self.hwnd)
        except Exception:
            pass
        self.hwnd = None

    def stop(self):
        if self.hwnd:
            try:
                user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)


# ----------------------------------------------------------------------------
# G. 主界面
# ----------------------------------------------------------------------------

def _num(var, default=0.0):
    try:
        return float(str(var.get()).strip())
    except Exception:
        return default


def _int(var, default=0):
    try:
        return int(float(str(var.get()).strip()))
    except Exception:
        return default


def _combo_label(opts, key):
    for k, label in opts:
        if k == key:
            return label
    return opts[0][1]


def _combo_key(var, opts, default):
    label = str(var.get())
    for k, text in opts:
        if text == label:
            return k
    return default


class App:
    def __init__(self, root, cfg_path):
        self.root = root
        self.cfg_path = Path(cfg_path)
        self._load_warnings = []
        self.cfg = load_config(self.cfg_path, self._load_warnings.append)
        self._max_cpm = int((self.cfg.get("settings") or {}).get("max_clicks_per_min", 30))
        self.rules = self.cfg["rules"]
        self.current = 0 if self.rules else None

        self.events = queue.Queue()
        self.engine = Engine(self.events)
        self.popups = PopupManager(root)
        self.hotkeys = None
        self._loading = False
        self._apply_job = None
        self._save_job = None
        self._sound_busy = threading.Lock()
        self._sound_stop = threading.Event()
        self._blocked_until = 0.0
        self._click_times = []
        self._click_lock = threading.Lock()
        self._click_seq = None
        self._key_seq = None
        self._click_plan_idx = 0
        self._active_click_token = None
        self._active_click_points = []
        self._pending_modal = {}
        self._tray_hint_shown = False
        self._want_running = False
        self._locked = False
        self._disconnected = False
        self._blockers = []
        self._last_lock_check = 0.0
        self._next_cache = ""
        self._next_cache_ts = 0.0
        self._last_preview_ts = None
        self._preview_photo = None
        self._last_trigger = ""
        self.history = normalize_history(self.cfg.get("history"))
        self._recent_fires = []
        self._closing = False
        self._after_jobs = set()
        self._row_cache = {}

        self.root.report_callback_exception = self._on_tk_exception
        self._build_ui()
        self._load_form()
        self._refresh_tree(full=True)
        self._start_hotkeys()
        self.engine.start()
        self.engine.sync(self.rules)
        self.engine.set_schedule(self.cfg.get("schedule"))
        self._after(50, self._pump)
        self._after(300, self._tick)

        self.tray = TrayIcon(self, _icon_path())
        self.tray_ok = self.tray.start()
        try:
            self.root.protocol("WM_DELETE_WINDOW", self._on_window_close)
        except Exception:
            pass
        if not self.tray_ok:
            self._log("托盘图标创建失败，关闭窗口将直接退出。", "warn")
        else:
            self.tray.set_status("Pixel Watch · 已暂停")

        for w in self._load_warnings:
            self._log(w, "warn")
        self._log_screen_info()
        self._log("就绪。F9 开始/暂停监控，F12 紧急停止；点 X 会缩到托盘继续运行。先框选区域 → 开始监控 → 设好动作。")
        if not self.rules:
            self._log("还没有规则，点「新增规则」开始。")

        sched = self.cfg.get("schedule") or {}
        if sched.get("enabled") and sched.get("auto_start", True):
            self._want_running = True
            self.engine.sync(self.rules)
            self._reconcile()
            if self.engine.paused:
                self._log("监控计划已启用，当前待命（%s）。" % self._blockers_text(), "warn")

    def _log_screen_info(self):
        try:
            vx, vy, vw, vh = virtual_rect()
            try:
                dpi = int(ctypes.windll.user32.GetDpiForSystem())
            except Exception:
                dpi = 96
            self._log("屏幕 %d×%d，DPI %d（约 %d%%）" % (vw, vh, dpi, round(dpi * 100.0 / 96)))
        except Exception:
            pass

    def _on_tk_exception(self, exc, val, tb):
        try:
            self._log("界面回调异常：" + "".join(traceback.format_exception(exc, val, tb)), "err")
        except Exception:
            pass

    # ---------------- 定时任务 ----------------
    def _after(self, ms, fn, *args):
        """带生命周期追踪的 after：关窗时统一取消，避免 Tcl invalid command 报错。"""
        if self._closing:
            return None
        holder = {}

        def run():
            self._after_jobs.discard(holder.get("id"))
            if not self._closing:
                fn(*args)

        jid = self.root.after(ms, run)
        holder["id"] = jid
        self._after_jobs.add(jid)
        return jid

    # ---------------- 界面 ----------------
    def _build_ui(self):
        self.root.title(APP_TITLE)
        try:
            ico = _icon_path()
            if ico:
                self.root.iconbitmap(default=str(ico))
        except Exception:
            pass
        self.root.geometry("1280x860")
        self.root.minsize(1180, 700)
        try:
            style = ttk.Style(self.root)
            if "vista" in style.theme_names():
                style.theme_use("vista")
            else:
                style.theme_use("clam")
            style.configure("Treeview", rowheight=26)
            style.configure("Treeview.Heading", padding=(4, 4))
        except Exception:
            pass

        outer = ttk.Frame(self.root, padding=8)
        outer.pack(fill="both", expand=True)

        # 工具栏
        bar = ttk.Frame(outer)
        bar.pack(fill="x", pady=(0, 6))
        ttk.Button(bar, text="＋ 新增规则", command=self._new_rule).pack(side="left")
        ttk.Button(bar, text="复制", width=6, command=self._dup_rule).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="删除", width=6, command=self._del_rule).pack(side="left", padx=(6, 0))
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=10)
        self.btn_monitor = ttk.Button(bar, text="▶ 开始监控", command=self._toggle_monitor)
        self.btn_monitor.pack(side="left")
        ttk.Button(bar, text="■ 紧急停止", command=self._emergency_stop).pack(side="left", padx=(6, 0))
        self.v_dry = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="演练模式", variable=self.v_dry,
                        command=self._on_dry_change).pack(side="left", padx=(12, 0))
        ttk.Label(bar, text="  F9 开始/暂停   F12 紧急停止",
                  foreground="#666").pack(side="left", padx=8)
        ttk.Button(bar, text="使用帮助", command=self._help).pack(side="right")
        ttk.Button(bar, text="日志", command=self._open_log).pack(side="right", padx=(0, 6))

        body = ttk.Panedwindow(outer, orient="horizontal")
        body.pack(fill="both", expand=True)
        self.body = body

        # 左侧规则列表（固定宽度，避免挤压右侧表单）
        left = tk.Frame(body, width=530, bg="#f0f0f0")
        left.pack_propagate(False)
        body.add(left, weight=0)
        cols = ("on", "name", "rect", "acts", "status")
        self.tree = ttk.Treeview(left, columns=cols, show="headings", selectmode="browse")
        heads = {"on": "启用", "name": "规则名称", "rect": "监测区域", "acts": "触发动作", "status": "状态"}
        widths = {"on": 44, "name": 88, "rect": 126, "acts": 190, "status": 58}
        for c in cols:
            self.tree.heading(c, text=heads[c])
            self.tree.column(c, width=widths[c], minwidth=30,
                             anchor="w" if c in ("name", "rect", "acts") else "center",
                             stretch=(c == "name"))
        self.tree.tag_configure("alert", background="#ffd9d9")
        self.tree.tag_configure("pending", background="#fff4ce")
        self.tree.tag_configure("off", foreground="#999999")
        vsb = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)
        self.tree.bind("<Double-1>", lambda e: self._toggle_enabled())
        self.tree.bind("<space>", lambda e: self._toggle_enabled())
        self.tree.bind("<Delete>", lambda e: self._del_rule())

        # 右侧设置
        right = ttk.Frame(body)
        body.add(right, weight=1)
        self.notebook = ttk.Notebook(right)
        self.notebook.pack(fill="both", expand=True)

        self.tab_mon = ttk.Frame(self.notebook, padding=10)
        self.tab_alert = ttk.Frame(self.notebook, padding=10)
        self.tab_act = ttk.Frame(self.notebook, padding=10)
        self.tab_sched = ttk.Frame(self.notebook, padding=10)
        self.tab_hist = ttk.Frame(self.notebook, padding=10)
        self.notebook.add(self.tab_mon, text="  监测设置  ")
        self.notebook.add(self.tab_alert, text="  触发提示  ")
        self.notebook.add(self.tab_act, text="  触发动作  ")
        self.notebook.add(self.tab_sched, text="  监控计划  ")
        self.notebook.add(self.tab_hist, text="  触发历史  ")

        self._build_tab_monitor(self.tab_mon)
        self._build_tab_alerts(self.tab_alert)
        self._build_tab_actions(self.tab_act)
        self._build_tab_schedule(self.tab_sched)
        self._build_tab_history(self.tab_hist)

        # 日志
        logf = ttk.LabelFrame(outer, text="运行日志", padding=4)
        logf.pack(fill="both", expand=False, pady=(8, 0))
        self.log_text = scrolledtext.ScrolledText(logf, height=7, wrap="word",
                                                  font=("Consolas", 9), state="disabled",
                                                  background="#1b1b1b", foreground="#d8d8d8",
                                                  insertbackground="#d8d8d8")
        self.log_text.pack(fill="both", expand=True)
        self.log_text.tag_configure("warn", foreground="#ffb347")
        self.log_text.tag_configure("err", foreground="#ff6b6b")
        self.log_text.tag_configure("ok", foreground="#7dffb0")

        self.status = ttk.Label(outer, text="", anchor="w", foreground="#444")
        self.status.pack(fill="x", pady=(4, 0))

    def _set_sash(self):
        """保留接口（当前用固定宽度容器实现，无需再调）。"""
        pass

    def _build_tab_monitor(self, f):
        f.columnconfigure(1, weight=1)

        row = ttk.Frame(f)
        row.grid(row=0, column=0, columnspan=4, sticky="ew", pady=(0, 8))
        ttk.Label(row, text="名称").pack(side="left")
        self.v_name = tk.StringVar()
        ttk.Entry(row, textvariable=self.v_name, width=26).pack(side="left", padx=(6, 14))
        self.v_enabled = tk.BooleanVar(value=True)
        ttk.Checkbutton(row, text="启用此规则", variable=self.v_enabled).pack(side="left")
        ttk.Label(row, text="（双击列表切换启用）", foreground="#777").pack(side="left", padx=8)

        row = ttk.Frame(f)
        row.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(0, 8))
        ttk.Label(row, text="监测区域   X").pack(side="left")
        self.v_x = tk.StringVar()
        self.v_y = tk.StringVar()
        self.v_w = tk.StringVar()
        self.v_h = tk.StringVar()
        for label, var, width in (("", self.v_x, 6), ("Y", self.v_y, 6),
                                  ("宽", self.v_w, 6), ("高", self.v_h, 6)):
            if label:
                ttk.Label(row, text=label).pack(side="left", padx=(8, 0))
            ttk.Entry(row, textvariable=var, width=width).pack(side="left", padx=(4, 0))
        ttk.Button(row, text="框选屏幕区域…", command=self._pick_rect).pack(side="left", padx=12)
        ttk.Label(row, text="1×1 也可", foreground="#777").pack(side="left")

        row = ttk.Frame(f)
        row.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(0, 8))
        ttk.Label(row, text="抓取方式").pack(side="left")
        self.v_capture = tk.StringVar()
        self.cb_capture = ttk.Combobox(row, textvariable=self.v_capture, state="readonly",
                                       width=10, values=[t for _, t in CAPTURE_OPTS])
        self.cb_capture.pack(side="left", padx=(4, 12))
        self.cb_capture.bind("<<ComboboxSelected>>", lambda e: self._on_capture_change())
        self.lbl_window = ttk.Label(row, text="（未选择窗口）", foreground="#555", width=18)
        self.lbl_window.pack(side="left")
        ttk.Button(row, text="选择窗口…", command=self._pick_window).pack(side="left", padx=(6, 10))
        self.v_winrebind = tk.BooleanVar(value=True)
        ttk.Checkbutton(row, text="失效自动重绑", variable=self.v_winrebind).pack(side="left")
        ttk.Label(row, text="客户区坐标", foreground="#777").pack(side="left", padx=(8, 0))

        row = ttk.Frame(f)
        row.grid(row=3, column=0, columnspan=4, sticky="ew", pady=(0, 8))
        ttk.Label(row, text="检查间隔").pack(side="left")
        self.v_interval = tk.StringVar()
        ttk.Spinbox(row, from_=80, to=60000, increment=50, width=6,
                    textvariable=self.v_interval).pack(side="left", padx=(4, 2))
        ttk.Label(row, text="ms").pack(side="left", padx=(0, 14))
        ttk.Label(row, text="对比模式").pack(side="left")
        self.v_compare = tk.StringVar()
        ttk.Combobox(row, textvariable=self.v_compare, state="readonly", width=22,
                     values=[t for _, t in MODE_OPTS]).pack(side="left", padx=(4, 14))
        ttk.Label(row, text="判断指标").pack(side="left")
        self.v_metric = tk.StringVar()
        ttk.Combobox(row, textvariable=self.v_metric, state="readonly", width=18,
                     values=[t for _, t in METRIC_OPTS]).pack(side="left", padx=(4, 0))

        row = ttk.Frame(f)
        row.grid(row=4, column=0, columnspan=4, sticky="ew", pady=(0, 6))
        ttk.Label(row, text="触发阈值").pack(side="left")
        self.v_thresh = tk.DoubleVar(value=8.0)
        ttk.Scale(row, from_=0, to=100, variable=self.v_thresh, length=230,
                  command=self._on_scale).pack(side="left", padx=(6, 6))
        self.lbl_thresh = ttk.Label(row, text="8.0", width=7)
        self.lbl_thresh.pack(side="left")
        ttk.Label(row, text="像素容差").pack(side="left", padx=(16, 0))
        self.v_tol = tk.StringVar()
        ttk.Spinbox(row, from_=0, to=255, increment=1, width=5,
                    textvariable=self.v_tol).pack(side="left", padx=(4, 0))
        ttk.Label(row, text="（越大越抗噪）", foreground="#777").pack(side="left", padx=4)

        row = ttk.Frame(f)
        row.grid(row=5, column=0, columnspan=4, sticky="ew", pady=(0, 6))
        ttk.Label(row, text="冷却").pack(side="left")
        self.v_cool = tk.StringVar()
        ttk.Spinbox(row, from_=0, to=3600, increment=1, width=5,
                    textvariable=self.v_cool).pack(side="left", padx=(4, 2))
        ttk.Label(row, text="秒").pack(side="left", padx=(0, 18))
        ttk.Label(row, text="持续告警重复").pack(side="left")
        self.v_repeat = tk.StringVar()
        ttk.Spinbox(row, from_=0, to=3600, increment=10, width=5,
                    textvariable=self.v_repeat).pack(side="left", padx=(4, 2))
        ttk.Label(row, text="秒（0 = 只触发一次）").pack(side="left")

        row = ttk.Frame(f)
        row.grid(row=6, column=0, columnspan=4, sticky="ew", pady=(0, 6))
        ttk.Label(row, text="变化持续未恢复").pack(side="left")
        self.v_confirm = tk.StringVar()
        ttk.Spinbox(row, from_=0, to=1440, increment=0.5, width=6,
                    textvariable=self.v_confirm).pack(side="left", padx=(6, 4))
        ttk.Label(row, text="分钟后才告警（0 = 立即；期间恢复则取消本次告警）",
                  foreground="#555").pack(side="left")

        row = ttk.Frame(f)
        row.grid(row=7, column=0, columnspan=4, sticky="ew", pady=(0, 6))
        self.v_rebase = tk.BooleanVar(value=False)
        ttk.Checkbutton(row, text="告警动作结束后以当时画面为新基准（仅对比基准模式；同一异常只提醒一次）",
                        variable=self.v_rebase).pack(side="left")

        ttk.Separator(f).grid(row=8, column=0, columnspan=4, sticky="ew", pady=8)

        prev = ttk.Frame(f)
        prev.grid(row=9, column=0, columnspan=4, sticky="ew")

        self.preview = tk.Canvas(prev, width=330, height=190, bg="#101010",
                                 highlightthickness=1, highlightbackground="#333")
        self.preview.pack(side="left")
        info = ttk.Frame(prev)
        info.pack(side="left", fill="both", expand=True, padx=14)
        self.lbl_stat = ttk.Label(info, text="尚未采样", font=("Microsoft YaHei UI", 12, "bold"),
                                  wraplength=330, justify="left")
        self.lbl_stat.pack(anchor="w", pady=(4, 2))
        self.lbl_stat2 = ttk.Label(info, text="", foreground="#555")
        self.lbl_stat2.pack(anchor="w")
        self.lbl_stat3 = ttk.Label(info, text="", foreground="#555")
        self.lbl_stat3.pack(anchor="w")
        self.lbl_perf = ttk.Label(info, text="", foreground="#b36b00")
        self.lbl_perf.pack(anchor="w", pady=(6, 0))
        btns = ttk.Frame(info)
        btns.pack(anchor="w", pady=12)
        ttk.Button(btns, text="采集基准（以当前画面为参照）", command=self._capture_baseline).pack(anchor="w", pady=2)
        ttk.Button(btns, text="刷新预览一次（暂停时用）", command=self._refresh_preview).pack(anchor="w", pady=2)
        ttk.Button(btns, text="立即试运行一次（执行本规则全部动作）", command=self._test_rule).pack(anchor="w", pady=2)

    def _scrollable(self, parent):
        """给内容较多的页签加滚动（纵向 + 横向），避免控件被裁掉。"""
        host = ttk.Frame(parent)
        host.pack(fill="both", expand=True)
        canvas = tk.Canvas(host, highlightthickness=0)
        vsb = ttk.Scrollbar(host, orient="vertical", command=canvas.yview)
        hsb = ttk.Scrollbar(host, orient="horizontal", command=canvas.xview)
        canvas.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        vsb.pack(side="right", fill="y")
        hsb.pack(side="bottom", fill="x")
        canvas.pack(side="left", fill="both", expand=True)
        inner = ttk.Frame(canvas)
        win = canvas.create_window((0, 0), window=inner, anchor="nw")

        def fit(_=None):
            try:
                want = max(canvas.winfo_width(), inner.winfo_reqwidth())
                cur = int(float(canvas.itemcget(win, "width") or 0))
                if abs(cur - want) > 1:
                    canvas.itemconfigure(win, width=want)
                canvas.configure(scrollregion=canvas.bbox("all"))
            except Exception:
                pass

        def on_wheel(e):
            try:
                step = int(-e.delta / 120) or (-1 if e.delta > 0 else 1)
                if e.state & 0x0001:
                    canvas.xview_scroll(step, "units")
                else:
                    canvas.yview_scroll(step, "units")
            except Exception:
                pass

        inner.bind("<Configure>", fit)
        canvas.bind("<Configure>", fit)
        canvas.bind("<MouseWheel>", on_wheel)
        self._actions_wheel = on_wheel
        return inner

    def _bind_wheel_all(self, widget, handler):
        """把滚轮事件绑到页签内所有普通控件；列表/文本框保留自己的滚动。"""
        try:
            widget.bind("<MouseWheel>", handler, add="+")
        except Exception:
            pass
        for child in widget.winfo_children():
            if child.winfo_class() in ("Treeview", "Text", "TCombobox", "TSpinbox"):
                continue
            self._bind_wheel_all(child, handler)

    def _build_tab_alerts(self, f):
        f = self._scrollable(f)
        f.columnconfigure(0, weight=1)

        # 弹窗
        g1 = ttk.LabelFrame(f, text=" 超大纯色弹窗 ", padding=10)
        g1.grid(row=0, column=0, sticky="ew")
        r = ttk.Frame(g1)
        r.pack(fill="x")
        self.v_pop = tk.BooleanVar(value=True)
        ttk.Checkbutton(r, text="启用", variable=self.v_pop).pack(side="left")
        ttk.Label(r, text="颜色").pack(side="left", padx=(18, 4))
        self.v_pop_color = tk.StringVar(value="#ff1f1f")
        self.sw_color = tk.Label(r, text="      ", bg="#ff1f1f", relief="ridge", cursor="hand2")
        self.sw_color.pack(side="left")
        self.sw_color.bind("<Button-1>", lambda e: self._choose_color())
        ttk.Label(r, text="显示时长").pack(side="left", padx=(18, 4))
        self.v_pop_dur = tk.StringVar()
        ttk.Spinbox(r, from_=200, to=60000, increment=250, width=6,
                    textvariable=self.v_pop_dur).pack(side="left")
        ttk.Label(r, text="ms").pack(side="left", padx=(2, 14))
        ttk.Label(r, text="闪烁次数").pack(side="left")
        self.v_pop_blink = tk.StringVar()
        ttk.Spinbox(r, from_=0, to=10, width=4,
                    textvariable=self.v_pop_blink).pack(side="left", padx=(4, 14))
        ttk.Label(r, text="不透明度").pack(side="left")
        self.v_pop_alpha = tk.StringVar()
        ttk.Spinbox(r, from_=0.2, to=1.0, increment=0.05, width=5,
                    textvariable=self.v_pop_alpha).pack(side="left", padx=(4, 0))

        r = ttk.Frame(g1)
        r.pack(fill="x", pady=(8, 0))
        self.v_pop_ct = tk.BooleanVar(value=True)
        ttk.Checkbutton(r, text="点击穿透（弹窗不挡鼠标，可直接点下面的坐标）",
                        variable=self.v_pop_ct).pack(side="left")
        r = ttk.Frame(g1)
        r.pack(fill="x", pady=(8, 0))
        ttk.Label(r, text="覆盖范围").pack(side="left")
        self.v_pop_area = tk.StringVar()
        self.cb_pop_area = ttk.Combobox(r, textvariable=self.v_pop_area, state="readonly",
                                        width=14, values=[t for _, t in POPUP_AREA_OPTS])
        self.cb_pop_area.pack(side="left", padx=(4, 10))
        self.cb_pop_area.bind("<<ComboboxSelected>>", lambda e: self._toggle_pop_area())
        ttk.Label(r, text="X").pack(side="left")
        self.v_px = tk.StringVar()
        self._pop_entries = [ttk.Entry(r, textvariable=self.v_px, width=6)]
        self._pop_entries[-1].pack(side="left", padx=(3, 0))
        ttk.Label(r, text="Y").pack(side="left", padx=(6, 0))
        self.v_py = tk.StringVar()
        self._pop_entries.append(ttk.Entry(r, textvariable=self.v_py, width=6))
        self._pop_entries[-1].pack(side="left", padx=(3, 0))
        ttk.Label(r, text="宽").pack(side="left", padx=(6, 0))
        self.v_pw = tk.StringVar()
        self._pop_entries.append(ttk.Entry(r, textvariable=self.v_pw, width=6))
        self._pop_entries[-1].pack(side="left", padx=(3, 0))
        ttk.Label(r, text="高").pack(side="left", padx=(6, 0))
        self.v_ph = tk.StringVar()
        self._pop_entries.append(ttk.Entry(r, textvariable=self.v_ph, width=6))
        self._pop_entries[-1].pack(side="left", padx=(3, 0))
        r = ttk.Frame(g1)
        r.pack(fill="x", pady=(4, 0))
        ttk.Button(r, text="框选弹窗区域…", command=self._pick_popup_rect).pack(side="left")
        ttk.Button(r, text="预览弹窗", width=9, command=self._preview_popup).pack(side="left", padx=(6, 0))

        r = ttk.Frame(g1)
        r.pack(fill="x", pady=(8, 0))
        ttk.Label(r, text="弹窗文字").pack(side="left")
        self.v_pop_text = tk.StringVar()
        ttk.Entry(r, textvariable=self.v_pop_text, width=44).pack(side="left", padx=6)
        ttk.Label(r, text="（留空显示规则名）", foreground="#777").pack(side="left")

        # 声音
        g2 = ttk.LabelFrame(f, text=" 提示音 ", padding=10)
        g2.grid(row=1, column=0, sticky="ew", pady=(10, 0))
        r = ttk.Frame(g2)
        r.pack(fill="x")
        self.v_snd = tk.BooleanVar(value=True)
        ttk.Checkbutton(r, text="启用", variable=self.v_snd).pack(side="left")
        ttk.Label(r, text="音效").pack(side="left", padx=(18, 4))
        self.v_snd_kind = tk.StringVar()
        ttk.Combobox(r, textvariable=self.v_snd_kind, state="readonly", width=20,
                     values=[t for _, t in SOUND_OPTS]).pack(side="left")
        ttk.Label(r, text="重复").pack(side="left", padx=(16, 4))
        self.v_snd_rep = tk.StringVar()
        ttk.Spinbox(r, from_=1, to=20, width=4,
                    textvariable=self.v_snd_rep).pack(side="left")
        ttk.Label(r, text="次").pack(side="left", padx=(2, 0))

        r = ttk.Frame(g2)
        r.pack(fill="x", pady=(6, 0))
        ttk.Button(r, text="选择 WAV…", command=self._pick_wav).pack(side="left")
        ttk.Button(r, text="试听", width=5, command=self._test_sound).pack(side="left", padx=(6, 0))
        self.lbl_wav = ttk.Label(r, text="（未选择）", foreground="#777")
        self.lbl_wav.pack(side="left", padx=8, fill="x", expand=True)

        gnotify = ttk.LabelFrame(f, text=" Windows 通知 ", padding=10)
        gnotify.grid(row=2, column=0, sticky="ew", pady=(10, 0))
        self.v_notify = tk.BooleanVar(value=False)
        ttk.Checkbutton(gnotify, text="触发时在右下角显示托盘气泡（不抢焦点）",
                        variable=self.v_notify).pack(anchor="w")

        g5 = ttk.LabelFrame(f, text=" 触发截图（保留现场） ", padding=10)
        g5.grid(row=3, column=0, sticky="ew", pady=(10, 0))
        r = ttk.Frame(g5)
        r.pack(fill="x")
        self.v_shot = tk.BooleanVar(value=False)
        ttk.Checkbutton(r, text="触发告警时自动截图监测区域",
                        variable=self.v_shot).pack(side="left")
        ttk.Label(r, text="保存到").pack(side="left", padx=(16, 4))
        self.v_shot_dir = tk.StringVar()
        ttk.Entry(r, textvariable=self.v_shot_dir, width=12).pack(
            side="left", fill="x", expand=True, padx=(0, 6))
        ttk.Button(r, text="浏览…", width=6,
                   command=self._pick_shot_dir).pack(side="left")
        ttk.Button(r, text="打开", width=6,
                   command=self._open_shot_dir).pack(side="left", padx=(6, 0))
        ttk.Label(g5, text="留空则保存到程序目录\\screenshots。文件名：年月日_时分秒_微秒_规则名.png；"
                           "抓取方式为「指定窗口」时保存窗口内区域。目录支持环境变量、~ 和日期格式（如 D:\\shots\\%Y-%m-%d）。"
                           "截图在弹窗出现前完成，保留的是真实变化现场。",
                  foreground="#777", wraplength=630, justify="left").pack(anchor="w", pady=(8, 0))
        if getattr(self, "_actions_wheel", None):
            self._bind_wheel_all(f, self._actions_wheel)

    def _build_tab_actions(self, f):
        f = self._scrollable(f)
        f.columnconfigure(0, weight=1)

        # 点击
        g3 = ttk.LabelFrame(f, text=" 自动点击（多步骤序列） ", padding=10)
        g3.grid(row=0, column=0, sticky="ew", pady=(10, 0))

        # 点击方案列表（按顺序执行所有已启用方案）
        pf = ttk.Frame(g3)
        pf.pack(fill="x", pady=(0, 6))
        self.click_plans_tree = ttk.Treeview(
            pf, columns=("on", "name", "n", "loop"), show="headings",
            height=3, selectmode="browse")
        for col, head, w, anchor in (("on", "启用", 44, "center"),
                                     ("name", "方案名称", 150, "w"),
                                     ("n", "步骤", 50, "center"),
                                     ("loop", "循环", 50, "center")):
            self.click_plans_tree.heading(col, text=head)
            self.click_plans_tree.column(col, width=w, anchor=anchor, stretch=False)
        self.click_plans_tree.pack(side="left", fill="both", expand=True)
        pvsb = ttk.Scrollbar(pf, orient="vertical", command=self.click_plans_tree.yview)
        self.click_plans_tree.configure(yscrollcommand=pvsb.set)
        pvsb.pack(side="right", fill="y")
        self.click_plans_tree.bind("<<TreeviewSelect>>", self._on_plan_select)
        pfb = ttk.Frame(g3)
        pfb.pack(fill="x", pady=(4, 0))
        ttk.Button(pfb, text="＋ 新增方案", command=self._add_plan).pack(side="left")
        ttk.Button(pfb, text="复制", width=6, command=self._copy_plan).pack(side="left", padx=(6, 0))
        ttk.Button(pfb, text="删除", width=6, command=self._del_plan).pack(side="left", padx=(6, 0))
        ttk.Button(pfb, text="↑", width=3,
                   command=lambda: self._move_plan(-1)).pack(side="left", padx=(10, 0))
        ttk.Button(pfb, text="↓", width=3,
                   command=lambda: self._move_plan(1)).pack(side="left", padx=(2, 0))

        r = ttk.Frame(g3)
        r.pack(fill="x")
        self.v_click = tk.BooleanVar(value=False)
        ttk.Checkbutton(r, text="启用本方案", variable=self.v_click).pack(side="left")
        ttk.Label(r, text="方案名称").pack(side="left", padx=(14, 4))
        self.v_cname = tk.StringVar()
        ttk.Entry(r, textvariable=self.v_cname, width=16).pack(side="left")
        ttk.Label(r, text="触发后延迟").pack(side="left", padx=(14, 4))
        self.v_cdelay = tk.StringVar()
        ttk.Spinbox(r, from_=0, to=600000, increment=50, width=6,
                    textvariable=self.v_cdelay).pack(side="left")
        ttk.Label(r, text="ms").pack(side="left", padx=(2, 0))

        r = ttk.Frame(g3)
        r.pack(fill="x", pady=(4, 0))
        ttk.Label(r, text="整体循环").pack(side="left")
        self.v_cloop = tk.StringVar()
        ttk.Spinbox(r, from_=1, to=999, width=5,
                    textvariable=self.v_cloop).pack(side="left", padx=(4, 2))
        ttk.Label(r, text="轮").pack(side="left", padx=(0, 18))
        self.v_silent = tk.BooleanVar(value=True)
        ttk.Checkbutton(r, text="全部点完后把鼠标移回原位",
                        variable=self.v_silent).pack(side="left")

        r = ttk.Frame(g3)
        r.pack(fill="x", pady=(6, 0))
        self.v_crel = tk.BooleanVar(value=False)
        ttk.Checkbutton(r, text="坐标相对目标窗口客户区", variable=self.v_crel).pack(side="left", padx=(0, 18))
        ttk.Label(r, text="每分钟最多").pack(side="left")
        self.v_cpm = tk.StringVar(value="30")
        ttk.Spinbox(r, from_=1, to=600, width=5,
                    textvariable=self.v_cpm).pack(side="left", padx=(4, 2))
        ttk.Label(r, text="次点击（防误连点，超限自动中止当前序列）",
                  foreground="#777").pack(side="left")

        # 步骤列表
        lf = ttk.Frame(g3)
        lf.pack(fill="x", pady=(8, 6))
        self.steps_tree = ttk.Treeview(lf, columns=("i", "pt", "btn", "n", "w"),
                                       show="headings", height=4, selectmode="browse")
        for col, head, w, anchor in (("i", "#", 34, "center"), ("pt", "坐标", 130, "w"),
                                     ("btn", "按键", 70, "center"), ("n", "次数", 50, "center"),
                                     ("w", "等待ms", 100, "center")):
            self.steps_tree.heading(col, text=head)
            self.steps_tree.column(col, width=w, anchor=anchor,
                                   stretch=(col == "pt"))
        svb = ttk.Scrollbar(lf, orient="vertical", command=self.steps_tree.yview)
        self.steps_tree.configure(yscrollcommand=svb.set)
        self.steps_tree.pack(side="left", fill="x", expand=True)
        svb.pack(side="right", fill="y")
        self.steps_tree.bind("<<TreeviewSelect>>", self._on_step_select)

        # 步骤编辑
        r = ttk.Frame(g3)
        r.pack(fill="x", pady=(2, 4))
        ttk.Label(r, text="X").pack(side="left", padx=(0, 4))
        self.v_sx = tk.StringVar(value="0")
        ttk.Entry(r, textvariable=self.v_sx, width=7).pack(side="left")
        ttk.Label(r, text="Y").pack(side="left", padx=(8, 4))
        self.v_sy = tk.StringVar(value="0")
        ttk.Entry(r, textvariable=self.v_sy, width=7).pack(side="left")
        ttk.Label(r, text="按键").pack(side="left", padx=(10, 4))
        self.v_sbtn = tk.StringVar()
        ttk.Combobox(r, textvariable=self.v_sbtn, state="readonly", width=6,
                     values=[t for _, t in BTN_OPTS]).pack(side="left")
        self.v_sdbl = tk.BooleanVar(value=False)
        ttk.Checkbutton(r, text="双击", variable=self.v_sdbl).pack(side="left", padx=(8, 0))
        ttk.Label(r, text="次数").pack(side="left", padx=(10, 4))
        self.v_stimes = tk.StringVar(value="1")
        ttk.Spinbox(r, from_=1, to=50, width=4,
                    textvariable=self.v_stimes).pack(side="left")
        ttk.Label(r, text="后等待").pack(side="left", padx=(10, 4))
        self.v_swait = tk.StringVar(value="200")
        ttk.Spinbox(r, from_=0, to=600000, increment=50, width=6,
                    textvariable=self.v_swait).pack(side="left")
        ttk.Label(r, text="ms").pack(side="left", padx=(2, 0))

        r = ttk.Frame(g3)
        r.pack(fill="x")
        ttk.Button(r, text="＋ 添加步骤", command=self._add_step).pack(side="left")
        ttk.Button(r, text="应用到选中", command=self._update_step).pack(side="left", padx=6)
        ttk.Button(r, text="删除", width=5, command=self._del_step).pack(side="left")
        ttk.Button(r, text="↑", width=3, command=lambda: self._move_step(-1)).pack(side="left", padx=(6, 0))
        ttk.Button(r, text="↓", width=3, command=lambda: self._move_step(1)).pack(side="left", padx=(2, 0))
        ttk.Separator(r, orient="vertical").pack(side="left", fill="y", padx=8)
        ttk.Button(r, text="拾取坐标并添加…", command=self._pick_point_add).pack(side="left")

        r = ttk.Frame(g3)
        r.pack(fill="x", pady=(4, 0))
        ttk.Button(r, text="试跑当前方案", command=self._test_sequence).pack(side="left")
        ttk.Button(r, text="停止点击/按键", width=13, command=self._stop_clicks).pack(side="left", padx=(6, 0))
        ttk.Label(g3, text="可以建多个具名方案（新增/复制默认不启用）：勾选「启用本方案」的方案会按列表从上到下依次执行；"
                           "每个方案内部按步骤顺序点击，「次数」是本步点几下，「后等待」是这一步做完后隔多久做下一步，"
                           "「整体循环」把该方案重复多次。每 60 秒最多 30 次点击，超限自动中止。\n"
                           "勾选「坐标相对目标窗口客户区」后，该方案步骤坐标以窗口客户区左上角为原点，窗口移动也会点对位置"
                           "（需抓取方式为「指定窗口」）；「拾取坐标并添加」会自动换算。",
                  foreground="#777", wraplength=630, justify="left").pack(anchor="w", pady=(8, 0))

        g4 = ttk.LabelFrame(f, text=" 键盘动作（多步骤组合键） ", padding=10)
        g4.grid(row=1, column=0, sticky="ew", pady=(10, 0))
        r = ttk.Frame(g4)
        r.pack(fill="x")
        self.v_keys = tk.BooleanVar(value=False)
        ttk.Checkbutton(r, text="启用", variable=self.v_keys).pack(side="left")
        ttk.Label(r, text="触发后延迟").pack(side="left", padx=(18, 4))
        self.v_kdelay = tk.StringVar(value="300")
        ttk.Spinbox(r, from_=0, to=600000, increment=50, width=6,
                    textvariable=self.v_kdelay).pack(side="left")
        ttk.Label(r, text="ms").pack(side="left", padx=(2, 16))

        kf = ttk.Frame(g4)
        kf.pack(fill="x", pady=(6, 4))
        self.keys_tree = ttk.Treeview(kf, columns=("i", "combo", "w"),
                                      show="headings", height=3, selectmode="browse")
        for col, head, w, anchor in (("i", "#", 34, "center"),
                                     ("combo", "组合键", 190, "w"),
                                     ("w", "后等待(ms)", 92, "center")):
            self.keys_tree.heading(col, text=head)
            self.keys_tree.column(col, width=w, anchor=anchor,
                                  stretch=(col == "combo"))
        self.keys_tree.pack(side="left", fill="x", expand=True)
        kvsb = ttk.Scrollbar(kf, orient="vertical", command=self.keys_tree.yview)
        self.keys_tree.configure(yscrollcommand=kvsb.set)
        kvsb.pack(side="left", fill="y")
        self.keys_tree.bind("<<TreeviewSelect>>", self._on_ksel)

        r = ttk.Frame(g4)
        r.pack(fill="x", pady=(2, 2))
        ttk.Label(r, text="组合键").pack(side="left")
        self.v_kcombo = tk.StringVar()
        ttk.Entry(r, textvariable=self.v_kcombo, width=22).pack(side="left", padx=(4, 10))
        ttk.Label(r, text="后等待").pack(side="left")
        self.v_kwait = tk.StringVar(value="200")
        ttk.Spinbox(r, from_=0, to=600000, increment=50, width=6,
                    textvariable=self.v_kwait).pack(side="left", padx=(4, 2))
        ttk.Label(r, text="ms").pack(side="left", padx=(2, 8))

        r = ttk.Frame(g4)
        r.pack(fill="x")
        ttk.Button(r, text="＋ 添加步骤", command=self._kadd).pack(side="left")
        ttk.Button(r, text="应用到选中", command=self._kupdate).pack(side="left", padx=6)
        ttk.Button(r, text="删除", width=6, command=self._kdel).pack(side="left")
        ttk.Button(r, text="↑", width=3, command=lambda: self._kmove(-1)).pack(side="left", padx=(6, 0))
        ttk.Button(r, text="↓", width=3, command=lambda: self._kmove(1)).pack(side="left", padx=(2, 0))
        ttk.Separator(r, orient="vertical").pack(side="left", fill="y", padx=10)
        ttk.Button(r, text="发送当前组合键", command=self._test_keys).pack(side="left")
        ttk.Button(r, text="试跑整段按键", command=self._test_key_steps).pack(side="left", padx=(6, 0))
        ttk.Button(r, text="停止点击", width=8, command=self._stop_clicks).pack(side="left", padx=(6, 0))

        ttk.Label(g4, text="单个按键直接写名字，例如 f、f5、enter、space；组合键用 + 连接，例如 ctrl+shift+s、ctrl+enter。"
                           "支持 ctrl / shift / alt / win、字母数字、F1–F12、Enter / Esc / Tab / Space / "
                           "方向键 / Home / End / PageUp / PageDown 等。多个步骤按顺序发送，每步可设后等待。",
                  foreground="#777", wraplength=630, justify="left").pack(
            anchor="w", pady=(8, 0))

        if getattr(self, "_actions_wheel", None):
            self._bind_wheel_all(f, self._actions_wheel)

    def _load_form(self):
        # 切换规则时取消上一个规则尚未落盘的防抖保存，避免写错对象
        if self._apply_job:
            try:
                self.root.after_cancel(self._apply_job)
            except Exception:
                pass
            self._apply_job = None
        self._loading = True
        try:
            if self.current is None or not (0 <= self.current < len(self.rules)):
                for name in ("v_name", "v_cname", "v_kcombo", "v_shot_dir"):
                    if hasattr(self, name):
                        getattr(self, name).set("")
                if hasattr(self, "click_plans_tree"):
                    self.click_plans_tree.delete(*self.click_plans_tree.get_children())
                if hasattr(self, "keys_tree"):
                    self.keys_tree.delete(*self.keys_tree.get_children())
                self._fill_steps_tree([])
                self._fill_keys_tree([])
                return
            r = self.rules[self.current]
            a = r["actions"]
            self.v_name.set(r["name"])
            self.v_enabled.set(bool(r["enabled"]))
            self.v_x.set(str(r["rect"][0]))
            self.v_y.set(str(r["rect"][1]))
            self.v_w.set(str(r["rect"][2]))
            self.v_h.set(str(r["rect"][3]))
            self.v_capture.set(_combo_label(CAPTURE_OPTS, r.get("capture", "screen")))
            self.v_winrebind.set(bool((r.get("window") or {}).get("auto_rebind", True)))
            self._update_window_label()
            self.v_interval.set(str(r["interval_ms"]))
            self.v_compare.set(_combo_label(MODE_OPTS, r["compare"]))
            self.v_metric.set(_combo_label(METRIC_OPTS, r["metric"]))
            self.v_thresh.set(float(r["threshold"]))
            self.lbl_thresh.configure(text="%.1f" % float(r["threshold"]))
            self.v_tol.set(str(r["pixel_tol"]))
            self.v_cool.set(str(r["cooldown_s"]))
            self.v_repeat.set(str(r["repeat_s"]))
            self.v_confirm.set("%g" % (max(0.0, float(r.get("confirm_s", 0) or 0)) / 60.0))
            self.v_rebase.set(bool(r.get("rebase_after_alert", False)))
            self.v_cpm.set(str((self.cfg.get("settings") or {}).get("max_clicks_per_min", 30)))

            p = a["popup"]
            self.v_pop.set(bool(p["enabled"]))
            self.v_pop_color.set(p.get("color") or "#ff1f1f")
            self.sw_color.configure(bg=self.v_pop_color.get())
            self.v_pop_dur.set(str(p["duration_ms"]))
            self.v_pop_blink.set(str(p["blink"]))
            self.v_pop_alpha.set(str(p["alpha"]))
            self.v_pop_ct.set(bool(p.get("click_through", True)))
            self.v_pop_text.set(p.get("text") or "")
            p = normalize_popup(p)
            self.v_pop_area.set(_combo_label(POPUP_AREA_OPTS, p.get("area", "screen")))
            self.v_px.set(str(p["rect"][0]))
            self.v_py.set(str(p["rect"][1]))
            self.v_pw.set(str(p["rect"][2]))
            self.v_ph.set(str(p["rect"][3]))
            self._toggle_pop_area()

            s = a["sound"]
            self.v_snd.set(bool(s["enabled"]))
            self.v_snd_kind.set(_combo_label(SOUND_OPTS, s.get("kind", "alarm")))
            self.v_snd_rep.set(str(s.get("repeat", 1)))
            self.lbl_wav.configure(text=(s.get("wav") or "（未选择）"))

            c = normalize_click(a["click"])
            self._click_plan_idx = 0
            self._refresh_plan_tree(select=0)

            k = normalize_keys(a.get("keys") or {})
            self.v_keys.set(bool(k.get("enabled", False)))
            self.v_kdelay.set(str(k.get("delay_ms", 300)))
            steps = k.get("steps") or []
            self._fill_keys_tree(steps)
            if steps:
                self.keys_tree.selection_set("0")
                self._load_keditor(steps[0])
            self.v_notify.set(bool((a.get("notify") or {}).get("enabled", False)))
            sh = normalize_shot(a.get("shot"))
            self.v_shot.set(bool(sh["enabled"]))
            self.v_shot_dir.set(sh.get("dir") or "")

            sc = normalize_schedule(self.cfg.get("schedule"))
            self.v_sched_enabled.set(sc["enabled"])
            self.v_sched_auto.set(sc["auto_start"])
            for i in range(7):
                self.v_day_on[i].set(sc["days"][i]["on"])
                self.v_day_ranges[i].set(format_ranges(sc["days"][i]["ranges"]))
            self.v_rule_sched.set(isinstance(r.get("schedule"), dict))
            self._refresh_rule_sched_label()

            self._last_preview_ts = None
            self.preview.delete("all")
        finally:
            self._loading = False

    def _form_vars(self):
        names = ["v_name", "v_enabled", "v_x", "v_y", "v_w", "v_h", "v_interval",
                 "v_compare", "v_metric", "v_thresh", "v_tol", "v_cool", "v_repeat", "v_confirm",
                 "v_rebase",
                 "v_capture", "v_winrebind",
                 "v_cpm",
                 "v_pop", "v_pop_color", "v_pop_dur", "v_pop_blink", "v_pop_alpha",
                 "v_pop_ct", "v_pop_text", "v_pop_area", "v_px", "v_py", "v_pw", "v_ph",
                 "v_snd", "v_snd_kind", "v_snd_rep",
                 "v_click", "v_cdelay", "v_cloop", "v_silent", "v_crel", "v_cname",
                 "v_keys", "v_kdelay", "v_kcombo", "v_kwait", "v_notify",
                 "v_shot", "v_shot_dir",
                 "v_sched_enabled", "v_sched_auto"]
        vars_ = [getattr(self, n) for n in names if hasattr(self, n)]
        for arr in ("v_day_on", "v_day_ranges"):
            vars_.extend(getattr(self, arr, []))
        return vars_

    def _bind_form(self):
        for var in self._form_vars():
            var.trace_add("write", self._on_form_change)

    def _on_form_change(self, *args):
        if self._loading or self._closing:
            return
        if self.current is not None and 0 <= self.current < len(self.rules):
            try:
                self.sw_color.configure(bg=self.v_pop_color.get() or "#ff1f1f")
            except Exception:
                pass
        if self._apply_job:
            try:
                self.root.after_cancel(self._apply_job)
            except Exception:
                pass
        self._apply_job = self.root.after(350, self._apply_form)

    def _apply_form(self):
        jid = self._apply_job
        self._apply_job = None
        if jid:
            try:
                self.root.after_cancel(jid)
            except Exception:
                pass
        if self._loading or self._closing or self.current is None:
            return
        if not (0 <= self.current < len(self.rules)):
            return
        r = self.rules[self.current]
        try:
            r["name"] = self.v_name.get().strip() or "未命名规则"
            r["enabled"] = bool(self.v_enabled.get())
            r["rect"] = [
                int(_num(self.v_x, 0)), int(_num(self.v_y, 0)),
                max(1, int(_num(self.v_w, 100))), max(1, int(_num(self.v_h, 100))),
            ]
            r["capture"] = _combo_key(self.v_capture, CAPTURE_OPTS, "screen")
            r.setdefault("window", {})["auto_rebind"] = bool(self.v_winrebind.get())
            hwnd = int((r.get("window") or {}).get("hwnd") or 0)
            if r["capture"] == "window" and hwnd and user32.IsWindow(hwnd):
                cw, ch = client_size(hwnd)
                x, y, w, h = r["rect"]
                x = max(0, min(x, cw - 1))
                y = max(0, min(y, ch - 1))
                r["rect"] = [x, y, max(1, min(w, cw - x)), max(1, min(h, ch - y))]
            else:
                # 钳制到虚拟屏幕范围内，避免越界抓屏产生黑边/脏数据
                vx, vy, vw, vh = virtual_rect()
                x, y, w, h = r["rect"]
                x2, y2 = min(x + w, vx + vw), min(y + h, vy + vh)
                x, y = max(x, vx), max(y, vy)
                r["rect"] = [x, y, max(1, x2 - x), max(1, y2 - y)]
            r["interval_ms"] = max(80, min(60000, int(_num(self.v_interval, 500))))
            r["compare"] = _combo_key(self.v_compare, MODE_OPTS, "baseline")
            r["metric"] = _combo_key(self.v_metric, METRIC_OPTS, "mean")
            r["threshold"] = max(0.0, _num(self.v_thresh, 8.0))
            r["pixel_tol"] = max(0, min(255, int(_num(self.v_tol, 18))))
            r["cooldown_s"] = max(0.0, _num(self.v_cool, 5.0))
            r["repeat_s"] = max(0.0, _num(self.v_repeat, 0.0))
            r["confirm_s"] = max(0, min(86400, int(round(_num(self.v_confirm, 0.0) * 60))))
            r["rebase_after_alert"] = bool(self.v_rebase.get())
            cpm = max(1, min(600, int(_num(self.v_cpm, 30))))
            self._max_cpm = cpm
            self.cfg.setdefault("settings", {})["max_clicks_per_min"] = cpm

            p = r["actions"]["popup"]
            p["enabled"] = bool(self.v_pop.get())
            p["color"] = self.v_pop_color.get() or "#ff1f1f"
            p["duration_ms"] = max(200, min(60000, int(_num(self.v_pop_dur, 2500))))
            p["blink"] = max(0, min(10, int(_num(self.v_pop_blink, 2))))
            p["alpha"] = max(0.2, min(1.0, _num(self.v_pop_alpha, 0.9)))
            p["click_through"] = bool(self.v_pop_ct.get())
            p["text"] = self.v_pop_text.get().strip()
            p["area"] = _combo_key(self.v_pop_area, POPUP_AREA_OPTS, "screen")
            p["rect"] = [
                int(_num(self.v_px, 0)), int(_num(self.v_py, 0)),
                max(60, int(_num(self.v_pw, 800))), max(40, int(_num(self.v_ph, 400))),
            ]

            s = r["actions"]["sound"]
            s["enabled"] = bool(self.v_snd.get())
            s["kind"] = _combo_key(self.v_snd_kind, SOUND_OPTS, "alarm")
            s["repeat"] = max(1, min(20, int(_num(self.v_snd_rep, 1))))

            c = normalize_click(r["actions"]["click"])
            plans = c["plans"]
            i = max(0, min(int(getattr(self, "_click_plan_idx", 0)), len(plans) - 1))
            plan = plans[i]
            plan["enabled"] = bool(self.v_click.get())
            plan["name"] = self.v_cname.get().strip()[:40] or ("方案 %d" % (i + 1))
            plan["delay_ms"] = max(0, min(600000, int(_num(self.v_cdelay, 300))))
            plan["loop"] = max(1, min(999, int(_num(self.v_cloop, 1))))
            plan["silent"] = bool(self.v_silent.get())
            plan["relative"] = bool(self.v_crel.get())
            self._sync_click_mirror(c)
            normalize_click(c)  # 同步顶层镜像字段
            self._click_plan_idx = i
            self._update_plan_row()

            k = r["actions"].get("keys")
            if not isinstance(k, dict):
                k = r["actions"]["keys"] = {}
            k["enabled"] = bool(self.v_keys.get())
            k["delay_ms"] = max(0, min(600000, int(_num(self.v_kdelay, 300))))
            normalize_keys(k)
            n = r["actions"].get("notify")
            if not isinstance(n, dict):
                n = r["actions"]["notify"] = normalize_notify({})
            n["enabled"] = bool(self.v_notify.get())
            r["actions"]["shot"] = normalize_shot({
                "enabled": bool(self.v_shot.get()),
                "dir": self.v_shot_dir.get().strip(),
            })
        except Exception as e:
            self._log("输入解析失败：%s" % e, "err")
            return

        sched = normalize_schedule({
            "enabled": bool(self.v_sched_enabled.get()),
            "auto_start": bool(self.v_sched_auto.get()),
            "days": [{"on": bool(self.v_day_on[i].get()),
                      "ranges": parse_ranges_text(self.v_day_ranges[i].get())}
                     for i in range(7)],
            "exceptions": (self.cfg.get("schedule") or {}).get("exceptions") or [],
        })
        if sched != self.cfg.get("schedule"):
            self.cfg["schedule"] = sched
            self._next_cache_ts = 0.0
            self._loading = True
            try:
                for i in range(7):
                    self.v_day_ranges[i].set(format_ranges(sched["days"][i]["ranges"]))
            finally:
                self._loading = False
            self._reconcile()

        self.engine.set_schedule(self.cfg.get("schedule"))
        self.engine.sync(self.rules)
        self._refresh_tree()
        self._schedule_save()

    def _schedule_save(self):
        if self._save_job:
            try:
                self.root.after_cancel(self._save_job)
            except Exception:
                pass
        self._save_job = self.root.after(600, self._save_config)

    def _save_config(self):
        jid = self._save_job
        self._save_job = None
        if jid:
            try:
                self.root.after_cancel(jid)
            except Exception:
                pass
        self.cfg["rules"] = self.rules
        self.cfg["history"] = self.history
        try:
            save_config(self.cfg_path, self.cfg)
        except Exception as e:
            self._log("保存配置失败：%s" % e, "err")

    def _on_scale(self, value):
        try:
            self.lbl_thresh.configure(text="%.1f" % float(value))
        except Exception:
            pass

    # ---------------- 规则操作 ----------------
    def _flush_pending_edit(self):
        if self._apply_job:
            try:
                self.root.after_cancel(self._apply_job)
            except Exception:
                pass
            self._apply_job = None
            self._apply_form()

    def _new_rule(self):
        self._flush_pending_edit()
        r = new_rule("规则 %d" % (len(self.rules) + 1))
        vx, vy, vw, vh = virtual_rect()
        r["rect"] = [vx + vw // 3, vy + vh // 3, 200, 100]
        self.rules.append(r)
        self.current = len(self.rules) - 1
        self.engine.sync(self.rules)
        self._refresh_tree(full=True)
        self._load_form()
        self.tree.selection_set(r["id"])
        self._log("已新增规则「%s」，先点「框选屏幕区域…」确定监测位置。" % r["name"])
        self._schedule_save()

    def _dup_rule(self):
        if self.current is None:
            return
        self._flush_pending_edit()
        base = self.rules[self.current]
        r = json.loads(json.dumps(base))
        r["id"] = "r" + uuid.uuid4().hex[:8]
        r["name"] = base["name"] + " 副本"
        self.rules.insert(self.current + 1, r)
        self.current += 1
        self.engine.sync(self.rules)
        self._refresh_tree(full=True)
        self._load_form()
        self.tree.selection_set(r["id"])
        self._schedule_save()

    def _stop_rule_actions(self, rid):
        """停止属于指定规则、正在执行的点击/键盘序列。"""
        for attr in ("_click_seq", "_key_seq"):
            seq = getattr(self, attr, None)
            if (seq is not None and seq.is_alive()
                    and getattr(seq, "rule_id", None) == rid):
                seq.stop()

    def _del_rule(self):
        if self.current is None:
            return
        r = self.rules[self.current]
        if not messagebox.askyesno("删除规则", "确定删除「%s」？" % r["name"], parent=self.root):
            return
        self._stop_rule_actions(r.get("id"))
        self._pending_modal.pop(r.get("id"), None)
        self.rules.pop(self.current)
        self.current = min(self.current, len(self.rules) - 1) if self.rules else None
        self.engine.sync(self.rules)
        self._refresh_tree(full=True)
        self._load_form()
        self._schedule_save()

    def _toggle_enabled(self):
        if self.current is None:
            return
        r = self.rules[self.current]
        r["enabled"] = not r["enabled"]
        if not r["enabled"]:
            self._stop_rule_actions(r.get("id"))
            self._pending_modal.pop(r.get("id"), None)
        self._loading = True
        self.v_enabled.set(r["enabled"])
        self._loading = False
        sched = normalize_schedule({
            "enabled": bool(self.v_sched_enabled.get()),
            "auto_start": bool(self.v_sched_auto.get()),
            "days": [{"on": bool(self.v_day_on[i].get()),
                      "ranges": parse_ranges_text(self.v_day_ranges[i].get())}
                     for i in range(7)],
            "exceptions": (self.cfg.get("schedule") or {}).get("exceptions") or [],
        })
        if sched != self.cfg.get("schedule"):
            self.cfg["schedule"] = sched
            self._next_cache_ts = 0.0
            self._loading = True
            try:
                for i in range(7):
                    self.v_day_ranges[i].set(format_ranges(sched["days"][i]["ranges"]))
            finally:
                self._loading = False
            self._reconcile()

        self.engine.set_schedule(self.cfg.get("schedule"))
        self.engine.sync(self.rules)
        self._refresh_tree()
        self._schedule_save()
        self._log("规则「%s」已%s。" % (r["name"], "启用" if r["enabled"] else "停用"))

    def _on_tree_select(self, event=None):
        sel = self.tree.selection()
        if not sel:
            return
        rid = sel[0]
        for i, r in enumerate(self.rules):
            if r["id"] == rid:
                if i != self.current:
                    if self._apply_job:
                        try:
                            self.root.after_cancel(self._apply_job)
                        except Exception:
                            pass
                        self._apply_job = None
                        self._apply_form()  # 先把上一条规则未落盘的编辑写完
                    self.current = i
                    self._load_form()
                return

    def _refresh_tree(self, full=False):
        ids = [r["id"] for r in self.rules]
        existing = list(self.tree.get_children())
        if full or existing != ids:
            self._row_cache.clear()
            self.tree.delete(*existing)
            for r in self.rules:
                self.tree.insert("", "end", iid=r["id"], values=("", "", "", "", ""))
        for r in self.rules:
            if r["id"] not in self.tree.get_children():
                continue
            st = self.engine.get_stats(r["id"])
            acts = []
            a = r["actions"]
            if a["popup"]["enabled"]:
                acts.append("弹窗")
            if a["sound"]["enabled"]:
                acts.append("声音")
            if click_is_active(a["click"]):
                acts.append(click_summary(a["click"]))
            if (a.get("keys") or {}).get("enabled") and (a.get("keys") or {}).get("steps"):
                acts.append("按键%d步" % len(a["keys"]["steps"]))
            if (a.get("notify") or {}).get("enabled"):
                acts.append("通知")
            if (a.get("shot") or {}).get("enabled"):
                acts.append("截图")
            if not r["enabled"]:
                status, tag = "停用", ("off",)
            elif self.engine.paused:
                status, tag = "待机", ()
            elif not rule_schedule_allows(r, self.cfg.get("schedule"), self._now()):
                status, tag = "计划外", ()
            elif st and st.get("err"):
                status, tag = "区域错误", ("alert",)
            elif st and st.get("pending"):
                status, tag = "⏳ 待确认", ("pending",)
            elif st and st.get("alerting"):
                status, tag = "⚠ 告警", ("alert",)
            else:
                status, tag = "正常", ()
            vals = (
                "☑" if r["enabled"] else "☐",
                r["name"],
                ("窗 %d,%d  %d×%d" if r.get("capture") == "window" else "%d,%d  %d×%d") % tuple(r["rect"]),
                " ".join(acts) if acts else "无动作",
                status,
            )
            if self._row_cache.get(r["id"]) != (vals, tag):
                self._row_cache[r["id"]] = (vals, tag)
                self.tree.item(r["id"], values=vals, tags=tag)
        if self.current is not None and self.rules and not self.tree.selection():
            self.tree.selection_set(self.rules[self.current]["id"])

    # ---------------- 监控控制 ----------------
    def _toggle_monitor(self):
        if self._want_running:
            self._stop_monitor()
        elif ((self._click_seq is not None and self._click_seq.is_alive())
              or (self._key_seq is not None and self._key_seq.is_alive())):
            self._stop_click_sequence()
            self._log("已停止正在执行的点击/键盘序列（当前未在监控）。", "warn")
        else:
            self._start_monitor()

    def _start_monitor(self, silent=False):
        if not any(r["enabled"] for r in self.rules):
            if not silent:
                messagebox.showinfo("提示", "没有启用的规则。", parent=self.root)
            return
        self._want_running = True
        self.engine.sync(self.rules)
        self._reconcile()
        if self.engine.paused:
            why = self._blockers_text() or "等待中"
            self._log("已进入待命：%s，条件满足后自动开始。" % why, "warn")

    def _stop_monitor(self, silent=False):
        self._want_running = False
        self._stop_click_sequence()
        self._stop_sound()
        self._reconcile()

    def _emergency_stop(self):
        self._blocked_until = time.time() + 5.0
        self._stop_click_sequence()
        self._stop_sound()
        self._want_running = False
        self._reconcile()
        self.popups.close_all()
        self._log("■ 紧急停止：监控已暂停、弹窗已关闭、提示音已停止、5 秒内禁止点击。", "warn")

    @staticmethod
    def _now():
        return time.localtime()

    def _runtime_blockers(self):
        """当前阻碍监控运行的原因：schedule（不在计划时间段）/ lock（锁屏）。
        全局计划只对“没有独立计划”的规则生效；有独立计划时交给引擎逐条门控。"""
        blockers = []
        sched = self.cfg.get("schedule") or {}
        if sched.get("enabled"):
            followers = [r for r in self.rules
                         if r.get("enabled", True)
                         and not isinstance(r.get("schedule"), dict)]
            if followers and not schedule_allows(sched, self._now()):
                blockers.append("schedule")
        now = time.time()
        if now - self._last_lock_check >= 1.0:
            self._last_lock_check = now
            self._locked = session_locked()
            self._disconnected = session_disconnected()
        if self._locked:
            blockers.append("lock")
        if self._disconnected or display_off():
            blockers.append("display")
        return blockers

    def _blockers_text(self):
        names = {"schedule": "不在监控计划时间段内", "lock": "系统锁屏",
                 "display": "显示器已关闭或会话已断开"}
        return "、".join(names.get(b, b) for b in self._blockers)

    def _reconcile(self):
        """统一状态机：用户意图 + 时间计划 + 锁屏 => 实际是否在监控。"""
        blockers = self._runtime_blockers()
        active = bool(self._want_running) and not blockers
        was = not self.engine.paused
        if active and not was:
            self.engine.set_paused(False, refresh_baseline=True)
            self._log("▶ 开始监控（以当前画面为基准，只报告之后发生的变化）。", "ok")
        elif not active and was:
            self._stop_click_sequence()
            self._stop_sound()
            self.engine.set_paused(True, refresh_baseline=False)
            why = self._blockers_text()
            if why:
                self._log("⏸ 监控已暂停：%s。" % why, "warn")
            else:
                self._log("⏸ 已暂停监控。")
        self._blockers = blockers
        self._update_monitor_button()
        if getattr(self, "tray", None):
            if not self.engine.paused:
                self.tray.set_status("Pixel Watch · 监控中")
            elif blockers:
                self.tray.set_status("Pixel Watch · 已暂停（%s）" % self._blockers_text())
            else:
                self.tray.set_status("Pixel Watch · 已暂停")

    def _update_monitor_button(self):
        try:
            text = "⏸ 暂停监控" if self._want_running else "▶ 开始监控"
            if self.btn_monitor.cget("text") != text:
                self.btn_monitor.configure(text=text)
        except Exception:
            pass

    def _update_sched_state(self):
        r = self.rules[self.current] if self.current is not None and self.current < len(self.rules) else None
        own = (r or {}).get("schedule")
        if isinstance(own, dict):
            if not own.get("enabled"):
                txt = "当前规则：独立计划未启用（该规则持续运行）。"
            elif schedule_allows(own, self._now()):
                txt = "当前规则：在独立计划时间段内（允许监控）。"
            else:
                txt = "当前规则：独立计划外（仅该规则暂停，其他规则不受影响）。"
            try:
                if self.lbl_sched_state.cget("text") != txt:
                    self.lbl_sched_state.configure(text=txt)
            except Exception:
                pass
            return
        sched = self.cfg.get("schedule") or {}
        if not sched.get("enabled"):
            txt = "全局计划未启用：点「开始监控」后持续运行。"
        elif schedule_allows(sched, self._now()):
            txt = "现在：在全局计划时间段内（允许监控）。"
        else:
            hint = self._schedule_hint()
            txt = "现在：全局计划外（自动暂停）。" + (" " + hint if hint else "")
        try:
            if self.lbl_sched_state.cget("text") != txt:
                self.lbl_sched_state.configure(text=txt)
        except Exception:
            pass

    def _schedule_hint(self):
        sched = self.cfg.get("schedule") or {}
        if not sched.get("enabled"):
            return ""
        followers = [r for r in self.rules
                     if r.get("enabled", True)
                     and not isinstance(r.get("schedule"), dict)]
        if not followers:
            return ""
        nxt = self._next_start_text()
        return ("下次自动开始：%s" % nxt) if nxt else "当前在计划内"

    def _next_start_text(self):
        now = time.time()
        if now - self._next_cache_ts < 20.0:
            return self._next_cache
        sched = normalize_schedule(self.cfg.get("schedule"))
        ranges = schedule_ranges(sched)
        excs = [e for e in (sched.get("exceptions") or []) if isinstance(e, dict)]

        def allowed_at(dt):
            ds = "%04d-%02d-%02d" % (dt.tm_year, dt.tm_mon, dt.tm_mday)
            for e in reversed(excs):
                if e.get("date") == ds:
                    return str(e.get("mode") or "off").lower() == "on"
            return allowed_in_ranges(ranges, dt)

        bt = self._now()
        base = time.mktime(bt)
        prev = allowed_at(bt)
        txt = ""
        for k in range(1, 7 * 1440 + 1):
            t = base + k * 60
            cur = allowed_at(time.localtime(t))
            if cur and not prev:
                found = None
                for sec in range(1, 61):
                    cand = time.localtime(t - 60 + sec)
                    if allowed_at(cand):
                        found = cand
                        break
                if found is None:
                    found = time.localtime(t)
                days = int((time.mktime(found) - base) // 86400)
                prefix = "今天" if days <= 0 else ("明天" if days == 1 else DAY_NAMES[found.tm_wday])
                txt = "%s %02d:%02d:%02d" % (prefix, found.tm_hour, found.tm_min,
                                             found.tm_sec)
                break
            prev = cur
        self._next_cache, self._next_cache_ts = txt, now
        return txt

    # ---------------- 触发与动作 ----------------
    def _pump(self):
        try:
            while True:
                try:
                    ev = self.events.get_nowait()
                except queue.Empty:
                    break
                kind = ev.get("kind")
                if kind == "trigger":
                    self._on_trigger(ev)
                elif kind == "recover":
                    self._log("✅「%s」已恢复正常。" % ev["rule"]["name"], "ok")
                elif kind == "log":
                    self._log(ev.get("msg", ""), ev.get("tag"))
                elif kind == "hotkey":
                    self._on_hotkey(ev.get("id"))
                elif kind == "tray":
                    self._on_tray(ev.get("cmd"))
                elif kind == "seq_done":
                    self._on_seq_done(ev)
                elif kind == "keys_done":
                    self._on_keys_done(ev)
                elif kind == "pending":
                    self._log("⏳「%s」检测到变化，持续 %s 未恢复才告警（期间恢复则取消）。" % (
                        ev["rule"]["name"], fmt_duration(ev.get("confirm_s", 0))), "warn")
                elif kind == "pending_cancel":
                    self._log("✅「%s」已恢复，取消本次告警。" % ev["rule"]["name"], "ok")
        except Exception:
            self._log("事件处理异常：\n" + traceback.format_exc(limit=2), "err")
        self._after(50, self._pump)

    def _on_trigger(self, ev):
        rule = ev["rule"]
        value = ev.get("value", 0.0)
        ratio = ev.get("ratio", 0.0)
        self._last_trigger = time.strftime("%H:%M:%S")
        a = rule["actions"]
        acts = []
        if a["popup"]["enabled"]:
            acts.append("弹窗")
        if a["sound"]["enabled"]:
            acts.append("声音")
        if enabled_click_plans(normalize_click(a["click"])):
            acts.append(click_summary(a["click"]))
        if (a.get("keys") or {}).get("enabled") and (a.get("keys") or {}).get("steps"):
            acts.append("按键%d步" % len(a["keys"]["steps"]))
        if (a.get("notify") or {}).get("enabled"):
            acts.append("通知")
        if (a.get("shot") or {}).get("enabled"):
            acts.append("截图")
        self._log("⚠ 触发「%s」 色差=%.1f 变化=%.1f%% → %s" % (
            rule["name"], value, ratio * 100.0, " / ".join(acts) or "无动作"), "warn")
        self._run_actions(rule, value, ratio, test=False)

    def _merged_names(self, rule):
        """返回合并弹窗应列出的规则名（含本次）；无需合并时返回 None。"""
        try:
            if self.v_merge is not None and not self.v_merge.get():
                return None
            win = max(1, int(_num(self.v_merge_win, 8)))
        except Exception:
            win = 8
        now = time.monotonic()
        self._recent_fires.append((now, rule.get("name", "")))
        self._recent_fires = [(t, n) for t, n in self._recent_fires if now - t <= win]
        names = []
        for _, n in self._recent_fires:
            if n not in names:
                names.append(n)
        return names if len(names) > 1 else None

    def _click_points_of(self, rule):
        """所有启用方案的点击坐标（相对模式换算成屏幕绝对坐标，用于弹窗遮挡判断）。"""
        c = normalize_click(rule["actions"]["click"])
        hwnd = int((rule.get("window") or {}).get("hwnd") or 0)
        is_win = rule.get("capture") == "window"
        pts = []
        for plan in enabled_click_plans(c):
            o = client_origin(hwnd) if (plan.get("relative") and is_win) else None
            for st in (plan.get("steps") or []):
                if not isinstance(st, dict):
                    continue
                x, y = int(st.get("x", 0)), int(st.get("y", 0))
                if o:
                    x += o[0]
                    y += o[1]
                pts.append((x, y))
        return pts

    def _popup_covers_click(self, rule):
        """弹窗矩形是否盖住了“本次或正在执行的”任何点击坐标。"""
        pts = list(self._active_click_points)
        if enabled_click_plans(normalize_click(rule["actions"]["click"])):
            pts += self._click_points_of(rule)
        if not pts:
            return False
        x, y, w, h = popup_rect_for(rule)
        return any(x <= px < x + w and y <= py < y + h for px, py in pts)

    def _run_actions(self, rule, value=0.0, ratio=0.0, test=False):
        a = rule["actions"]
        pop = a["popup"]
        click = normalize_click(a.get("click") or {})
        keys = normalize_keys(a.get("keys") or {})
        plans = enabled_click_plans(click)
        has_click = bool(plans)
        has_keys = bool(keys.get("enabled") and keys.get("steps"))
        modal = pop["enabled"] and not pop.get("click_through", True)

        acts = []
        if pop["enabled"]:
            acts.append("弹窗")
        if a["sound"]["enabled"]:
            acts.append("声音")
        if has_click:
            acts.append(click_summary(click))
        if has_keys:
            acts.append("按键%d步" % len(keys["steps"]))
        if (a.get("notify") or {}).get("enabled"):
            acts.append("通知")
        shot = normalize_shot(a.get("shot") or {})
        if shot.get("enabled"):
            acts.append("截图")
        self._record_trigger(rule, value, ratio, acts, test=test)
        if getattr(self, "v_dry", None) is not None and self.v_dry.get():
            self._log("🧪 演练「%s」：本应执行 %s（已跳过真实动作）。" % (
                rule.get("name", ""), " / ".join(acts) or "无动作"), "ok")
            return

        # 截图必须在弹窗/点击改变画面之前完成，保留真实变化现场。
        # 只关掉覆盖本次监测区域的旧“点击穿透”提示层，避免把旧弹窗截进画面。
        if shot.get("enabled"):
            try:
                if rule.get("capture") != "window":
                    self.popups.close_through_covering(
                        rule_screen_rect(rule) or rule.get("rect"))
                frame = grab_rule_frame(rule)
                ts = time.time()
                threading.Thread(
                    target=self._save_shot_worker,
                    args=(rule.get("name", ""), dict(shot), frame, ts),
                    daemon=True).start()
            except Exception as e:
                self._log("📷 触发截图失败：%s" % e, "warn")

        merged = self._merged_names(rule) if pop["enabled"] else None

        if has_keys:
            self._start_key_sequence(rule)

        if has_click:
            if modal:
                # 模态弹窗会挡住鼠标，等整段点击序列结束再弹
                self._pending_modal[rule.get("id")] = (rule, value, ratio)
            self._start_click_sequence(rule)

        if pop["enabled"] and not (modal and has_click):
            force = False
            if not pop.get("click_through", True):
                if has_keys:
                    force = True
                    self._log("键盘动作需要前台焦点，本次弹窗已强制点击穿透，避免把按键发到弹窗上。", "warn")
                elif self._popup_covers_click(rule):
                    force = True
                    self._log("弹窗会盖住点击位置，本次已强制点击穿透，确保点击不被挡住。", "warn")
            if merged:
                self.popups.close_through()
            self.popups.show(rule, value, ratio, force_through=force, merged=merged)

        if a["sound"]["enabled"]:
            self._play_sound(a["sound"])

        if (a.get("notify") or {}).get("enabled"):
            tray = getattr(self, "tray", None)
            if tray is not None and getattr(self, "tray_ok", False):
                try:
                    tray.show_balloon(
                        "Pixel Watch · %s" % rule.get("name", ""),
                        "色差 %.1f · 变化像素 %.1f%% · %s" % (
                            value, ratio * 100.0, time.strftime("%H:%M:%S")))
                except Exception:
                    pass

    def _save_shot_worker(self, name, shot_cfg, frame, ts):
        try:
            path = save_rule_screenshot({"name": name}, shot_cfg, frame=frame, ts=ts)
            self.post_log("📷 已保存触发截图：%s" % path, "ok")
        except Exception as e:
            self.post_log("📷 保存触发截图失败：%s" % e, "err")

    def _play_sound(self, cfg):
        if not self._sound_busy.acquire(blocking=False):
            return
        self._sound_stop.clear()
        def worker():
            try:
                play_sound(cfg, self._sound_stop)
            finally:
                self._sound_busy.release()
        threading.Thread(target=worker, daemon=True).start()

    def _stop_sound(self):
        try:
            self._sound_stop.set()
        except Exception:
            pass
        try:
            if winsound:
                winsound.PlaySound(None, getattr(winsound, "SND_PURGE", 0))
        except Exception:
            pass

    # ---------------- 点击序列（线程执行） ----------------
    def _start_click_sequence(self, rule):
        cfg = normalize_click(rule["actions"]["click"])
        plans = enabled_click_plans(cfg)
        if not plans:
            self._finish_pending_modal(rule.get("id"))
            return
        with self._click_lock:
            if self._click_seq is not None and self._click_seq.is_alive():
                self._log("上一次点击序列仍在执行，本次跳过点击。", "warn")
                self._finish_pending_modal(rule.get("id"))
                return
            # 关键保护：先把挡住点击位置的“不可穿透”弹窗关掉
            pts = self._click_points_of(rule)
            try:
                closed = self.popups.close_blocking(pts)
            except Exception:
                closed = 0
            if closed:
                self._log("点击前已关闭 %d 个挡住点击位置的弹窗。" % closed, "warn")
            self._active_click_points = pts
            hwnd = int((rule.get("window") or {}).get("hwnd") or 0)
            if rule.get("capture") != "window":
                hwnd = 0
            seq = ClickSequence(self, rule.get("id"), plans, False, hwnd)
            self._click_seq = seq
            self._active_click_token = seq.token
            seq.start()

    def _start_key_sequence(self, rule):
        cfg = normalize_keys(rule["actions"].get("keys") or {})
        if not (cfg.get("enabled") and cfg.get("steps")):
            return
        with self._click_lock:
            seq = getattr(self, "_key_seq", None)
            if seq is not None and seq.is_alive():
                self._log("上一次键盘序列仍在执行，本次跳过按键。", "warn")
                return
            seq = KeySequence(self, rule.get("id"), cfg)
            self._key_seq = seq
            seq.start()

    def _stop_click_sequence(self):
        seq = getattr(self, "_click_seq", None)
        if seq is not None and seq.is_alive():
            seq.stop()
            self._log("正在停止点击序列…", "warn")
        kseq = getattr(self, "_key_seq", None)
        if kseq is not None and kseq.is_alive():
            kseq.stop()

    def _stop_clicks(self):
        stopped = False
        seq = getattr(self, "_click_seq", None)
        if seq is not None and seq.is_alive():
            seq.stop()
            stopped = True
        kseq = getattr(self, "_key_seq", None)
        if kseq is not None and kseq.is_alive():
            kseq.stop()
            stopped = True
        if not stopped:
            self._log("当前没有正在执行的点击/键盘序列。")

    def _finish_pending_modal(self, rule_id):
        pending = self._pending_modal.pop(rule_id, None)
        if pending:
            rule, value, ratio = pending
            k = (rule.get("actions") or {}).get("keys") or {}
            force = bool(k.get("enabled") and k.get("steps"))
            self.popups.show(rule, value, ratio, force_through=force)

    def _on_seq_done(self, ev):
        token = ev.get("token")
        current = (not token) or token == self._active_click_token
        if current:
            self._active_click_token = None
            self._active_click_points = []
            # 断开 App <-> 序列线程的循环引用，避免 Tk 对象被工作线程回收。
            # 只有当前序列的完成事件才能清空，避免旧序列的迟到事件把新序列“放走”。
            self._click_seq = None
            self._finish_pending_modal(ev.get("rule_id"))

    def _on_keys_done(self, ev):
        token = ev.get("token")
        cur = getattr(self, "_key_seq", None)
        if cur is None or not cur.is_alive() or getattr(cur, "token", None) == token:
            self._key_seq = None

    def click_panic(self):
        """紧急停止后的保护窗口内返回 True（点击线程会中止）。"""
        return time.time() < self._blocked_until

    def take_click_token(self, count=1):
        """每分钟点击次数限流（按真实点击次数计）。返回 False 表示会超限。"""
        try:
            n = max(1, int(count))
        except Exception:
            n = 1
        with self._click_lock:
            now = time.time()
            self._click_times = [t for t in self._click_times if now - t < 60.0]
            limit = max(1, int(getattr(self, "_max_cpm", 30)))
            if len(self._click_times) + n > limit:
                return False
            self._click_times.extend([now] * n)
            return True

    def post_log(self, msg, tag=None):
        self.events.put({"kind": "log", "msg": msg, "tag": tag})

    def post_event(self, ev):
        self.events.put(ev)

    @staticmethod
    def _restore_cursor(pos):
        try:
            user32.SetCursorPos(int(pos[0]), int(pos[1]))
        except Exception:
            pass

    def _test_rule(self):
        if self.current is None:
            return
        self._apply_form()
        rule = self.rules[self.current]
        a = rule["actions"]
        c = normalize_click(a["click"])
        k = normalize_keys(a.get("keys") or {})
        what = []
        if a["popup"]["enabled"]:
            what.append("弹窗")
        if a["sound"]["enabled"]:
            what.append("声音")
        if enabled_click_plans(c):
            what.append(click_summary(c))
        if k.get("enabled") and k.get("steps"):
            what.append("键盘%d步" % len(k["steps"]))
        if (a.get("shot") or {}).get("enabled"):
            what.append("截图")
        if not messagebox.askyesno(
                "试运行本规则",
                "将立刻执行：%s。\n开始前请确认屏幕和鼠标位置安全。继续？" % (
                    " / ".join(what) or "无动作"),
                parent=self.root):
            return
        self._log("试运行「%s」…" % rule["name"])
        self._run_actions(rule, 0.0, 0.0, test=True)

    # ---------------- 预览刷新 ----------------
    def _tick(self):
        try:
            self._sync_preview_target()
            self._try_rebind_windows()
            self._update_perf_hint()
            if self.current is not None and 0 <= self.current < len(self.rules):
                r = self.rules[self.current]
                st = self.engine.get_stats(r["id"])
                self._update_preview(r, st)
            self._refresh_tree()
            self._reconcile()
            if not self.engine.paused:
                now = self._now()
                off = [r for r in self.rules if r.get("enabled", True)
                       and not rule_schedule_allows(r, self.cfg.get("schedule"), now)]
                txt = "状态：监控中 · 规则 %d 条" % sum(1 for x in self.rules if x["enabled"])
                if off:
                    txt += "（%d 条在计划外暂停采样）" % len(off)
            elif "lock" in self._blockers:
                txt = "状态：已暂停 · 系统锁屏（解锁后自动恢复）"
            elif "schedule" in self._blockers:
                txt = "状态：计划外待命 · %s" % self._schedule_hint()
            elif self._want_running:
                txt = "状态：待命"
            else:
                txt = "状态：已暂停（不抓屏；可点“刷新预览一次”手动采样）"
            hint = self._schedule_hint()
            if hint and self.engine.paused:
                txt += "   |   " + hint
            self._update_sched_state()
            if self._last_trigger:
                txt += "   |   上次触发：%s" % self._last_trigger
            if getattr(self, "v_dry", None) is not None and self.v_dry.get():
                txt += "   |   🧪 演练模式（不执行真实动作）"
            txt += "   |   配置：%s" % self.cfg_path
            if self.status.cget("text") != txt:
                self.status.configure(text=txt)
        except Exception:
            pass
        self._after(300, self._tick)

    def _update_perf_hint(self):
        try:
            if self.current is None or not (0 <= self.current < len(self.rules)):
                self.lbl_perf.configure(text="")
                return
            r = self.rules[self.current]
            area = int(r["rect"][2]) * int(r["rect"][3])
            iv = int(r.get("interval_ms", 500))
            txt = ""
            if area >= 160000 and iv < 200:
                txt = "⚠ 区域较大（%d×%d）且间隔 %dms，CPU 会偏高，建议间隔 ≥200ms" % (
                    r["rect"][2], r["rect"][3], iv)
            if self.lbl_perf.cget("text") != txt:
                self.lbl_perf.configure(text=txt)
        except Exception:
            pass

    def _sync_preview_target(self):
        rid = None
        if self.current is not None and 0 <= self.current < len(self.rules):
            rid = self.rules[self.current]["id"]
        try:
            visible = (self.root.state() == "normal"
                       and self.notebook.index("current") == 0)
        except Exception:
            visible = False
        self.engine.set_preview(rid, visible)

    def _update_preview(self, rule, st):
        if st is None:
            self.lbl_stat.configure(text="尚未采样")
            self.lbl_stat2.configure(text="")
            self.lbl_stat3.configure(text="")
            return
        if self.engine.paused:
            t1 = "状态：已暂停（未抓屏）"
        elif st.get("err"):
            t1 = "⚠ " + st["err"]
        elif st.get("pending"):
            t1 = "状态：待确认（剩余 %s）" % fmt_duration(st.get("pending_left", 0))
        else:
            t1 = "状态：%s" % ("⚠ 告警" if st.get("alerting") else "正常")
        t2 = "色差 %.1f / 255     变化像素 %.2f%%" % (st["value"], st["ratio"] * 100.0)
        t3 = "平均色 RGB%s" % (tuple(st["rgb"]),)
        for lbl, txt in ((self.lbl_stat, t1), (self.lbl_stat2, t2), (self.lbl_stat3, t3)):
            if lbl.cget("text") != txt:
                lbl.configure(text=txt)
        ts = st.get("thumb_ts")
        if st.get("thumb") and ts != self._last_preview_ts:
            self._last_preview_ts = ts
            try:
                photo = self._photo(st["thumb"], st["thumb_w"], st["thumb_h"])
                if photo:
                    self._preview_photo = photo
                    self.preview.delete("all")
                    cw = int(self.preview.cget("width"))
                    ch = int(self.preview.cget("height"))
                    px = max(0, (cw - st["thumb_w"]) // 2)
                    py = max(0, (ch - st["thumb_h"]) // 2)
                    self.preview.create_image(px, py, image=photo, anchor="nw")
            except Exception as e:
                self.preview.delete("all")
                self.preview.create_text(10, 10, anchor="nw", fill="#ff8080",
                                         text="预览失败：%s" % e)
        if not st.get("thumb") and not self.preview.find_all():
            self.preview.create_text(12, 12, anchor="nw", fill="#777",
                                     text="开始监控后这里显示实时预览")

    @staticmethod
    def _photo(rgb_data, w, h):
        ppm = b"P6\n%d %d\n255\n" % (w, h) + rgb_data
        try:
            return tk.PhotoImage(data=base64.b64encode(ppm).decode("ascii"))
        except tk.TclError:
            p = Path(tempfile.gettempdir()) / "pixel_watch_preview.ppm"
            p.write_bytes(ppm)
            return tk.PhotoImage(file=str(p))

    # ---------------- 监控计划 ----------------
    def _build_tab_schedule(self, f):
        top = ttk.Frame(f)
        top.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        self.v_sched_enabled = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, text="按计划执行监控",
                        variable=self.v_sched_enabled).pack(side="left")
        self.v_sched_auto = tk.BooleanVar(value=True)
        ttk.Checkbutton(top, text="启动后自动运行",
                        variable=self.v_sched_auto).pack(side="left", padx=(20, 0))

        bar = ttk.Frame(f)
        bar.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        ttk.Button(bar, text="统一时间段", width=10,
                   command=self._uniform_time_dialog).pack(side="right")
        ttk.Button(bar, text="日期例外…", width=10,
                   command=self._edit_global_exceptions).pack(side="right", padx=(0, 6))
        ttk.Button(bar, text="工作日", width=7,
                   command=lambda: self._sched_quick(0, 5)).pack(side="right", padx=(0, 6))
        ttk.Button(bar, text="全周", width=6,
                   command=lambda: self._sched_quick(0, 7)).pack(side="right", padx=4)
        ttk.Button(bar, text="全不选", width=7,
                   command=lambda: self._sched_quick(0, 0)).pack(side="right")

        grid = ttk.Frame(f)
        grid.grid(row=2, column=0, sticky="w")
        heads = ["星期", "启用", "时间段（点「设置…」用下拉框选择）", "操作"]
        for c, h in enumerate(heads):
            ttk.Label(grid, text=h, foreground="#555").grid(
                row=0, column=c, padx=(0, 14), pady=(0, 4), sticky="w")

        self.v_day_on = []
        self.v_day_ranges = []
        for i, name in enumerate(DAY_NAMES):
            on = tk.BooleanVar(value=i < 5)
            rg = tk.StringVar(value="09:00:00-18:00:00")
            self.v_day_on.append(on)
            self.v_day_ranges.append(rg)
            ttk.Label(grid, text=name, width=5).grid(row=i + 1, column=0, sticky="w", pady=2)
            ttk.Checkbutton(grid, variable=on).grid(row=i + 1, column=1, sticky="w")
            lab = ttk.Label(grid, textvariable=rg, width=32, anchor="w",
                            relief="groove", padding=(5, 2))
            lab.grid(row=i + 1, column=2, sticky="w")
            lab.bind("<Double-1>", lambda e, d=i: self._edit_day_ranges(d))
            ttk.Button(grid, text="设置…", width=7,
                       command=lambda d=i: self._edit_day_ranges(d)).grid(
                row=i + 1, column=3, padx=(8, 0), sticky="w")

        ttk.Label(f, text="勾选的星期 + 时间段内自动开始监控，其余时间自动暂停（暂停期间不抓屏、不触发动作）。\n"
                          "时、分、秒分别用下拉框选择，不需要手动输入；每天可设多段。\n"
                          "开始晚于结束表示跨夜，起止相同视为全天。",
                  foreground="#777", justify="left", wraplength=680).grid(
            row=3, column=0, columnspan=4, sticky="w", pady=(14, 0))
        self.lbl_sched_state = ttk.Label(f, text="", font=("Microsoft YaHei UI", 10, "bold"))
        self.lbl_sched_state.grid(row=5, column=0, columnspan=4, sticky="w", pady=(10, 0))

        gf = ttk.LabelFrame(f, text=" 当前规则的独立计划 ", padding=8)
        gf.grid(row=4, column=0, columnspan=4, sticky="ew", pady=(14, 0))
        self.v_rule_sched = tk.BooleanVar(value=False)
        ttk.Checkbutton(gf, text="当前规则使用独立计划（覆盖全局计划）",
                        variable=self.v_rule_sched,
                        command=self._on_rule_sched_toggle).pack(side="left")
        ttk.Button(gf, text="编辑独立计划…",
                   command=self._edit_rule_schedule).pack(side="left", padx=10)
        self.lbl_rule_sched = ttk.Label(gf, text="跟随全局计划", foreground="#555",
                                        wraplength=520, justify="left")
        self.lbl_rule_sched.pack(side="left", padx=8)

        self.v_autostart = tk.BooleanVar(value=False)
        ttk.Checkbutton(f, text="开机自动启动（当前用户，启动后缩到托盘）",
                        variable=self.v_autostart,
                        command=self._on_autostart).grid(
            row=6, column=0, columnspan=4, sticky="w", pady=(14, 0))
        try:
            self.v_autostart.set(autostart_status()[0])
        except Exception:
            pass

    def _on_autostart(self):
        want = bool(self.v_autostart.get())
        if autostart_set(want):
            self._log("已%s开机自动启动（写入当前用户注册表 Run 键）。" %
                      ("开启" if want else "关闭"), "ok")
        else:
            self.v_autostart.set(not want)
            self._log("设置开机自启失败，可能被安全软件拦截。", "err")

    # ---------------- 每条规则的独立计划 ----------------
    def _refresh_rule_sched_label(self):
        r = self.rules[self.current] if (self.current is not None
                                        and 0 <= self.current < len(self.rules)) else None
        own = (r or {}).get("schedule")
        if not isinstance(own, dict):
            txt = "跟随全局计划"
        elif not own.get("enabled"):
            txt = "独立计划未启用（该规则持续运行）"
        else:
            parts = []
            for i, d in enumerate(own.get("days") or []):
                if d.get("on"):
                    parts.append("%s %s" % (DAY_NAMES[i],
                                            format_ranges(d.get("ranges")) or "未设时段"))
            txt = "；".join(parts) if parts else "没有任何启用的星期"
            n = len(own.get("exceptions") or [])
            if n:
                txt += "；日期例外 %d 条" % n
        try:
            if self.lbl_rule_sched.cget("text") != txt:
                self.lbl_rule_sched.configure(text=txt)
        except Exception:
            pass

    def _on_rule_sched_toggle(self):
        if self._loading or self.current is None:
            return
        r = self.rules[self.current]
        if self.v_rule_sched.get():
            if not isinstance(r.get("schedule"), dict):
                base = normalize_schedule(self.cfg.get("schedule"))
                base["enabled"] = True
                r["schedule"] = base
            self._log("规则「%s」已启用独立计划（不再受全局计划影响）。" % r["name"], "ok")
        else:
            r["schedule"] = None
            self._log("规则「%s」已改为跟随全局计划。" % r["name"])
        self.engine.sync(self.rules)
        self._refresh_rule_sched_label()
        self._refresh_tree()
        self._reconcile()
        self._schedule_save()

    def _edit_rule_schedule(self):
        if self.current is None:
            self._log("请先选中一条规则。", "warn")
            return
        r = self.rules[self.current]
        own = r.get("schedule")
        if not isinstance(own, dict):
            own = normalize_schedule(self.cfg.get("schedule"))
            own["enabled"] = True
        sched = json.loads(json.dumps(own))
        self.v_rule_sched.set(True)

        top = tk.Toplevel(self.root)
        top.title("独立计划 · %s" % r["name"])
        top.transient(self.root)
        top.resizable(False, False)
        body = ttk.Frame(top, padding=14)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="这条规则只在自己勾选的星期/时间段内采样和触发，不受全局计划影响。",
                  foreground="#555").pack(anchor="w", pady=(0, 8))

        grid = ttk.Frame(body)
        grid.pack(fill="x")
        heads = ["星期", "启用", "时间段", "操作"]
        for c, h in enumerate(heads):
            ttk.Label(grid, text=h, foreground="#555").grid(
                row=0, column=c, padx=(0, 12), pady=(0, 4), sticky="w")
        day_vars = []
        range_vars = []
        for i in range(7):
            d = sched["days"][i] if i < len(sched["days"]) else {"on": False, "ranges": []}
            onv = tk.BooleanVar(value=bool(d.get("on")))
            rgv = tk.StringVar(value=format_ranges(d.get("ranges")))
            day_vars.append(onv)
            range_vars.append(rgv)
            ttk.Label(grid, text=DAY_NAMES[i], width=5).grid(row=i + 1, column=0, sticky="w")
            ttk.Checkbutton(grid, variable=onv).grid(row=i + 1, column=1, sticky="w")
            ttk.Label(grid, textvariable=rgv, width=30, anchor="w",
                      relief="groove", padding=(5, 2)).grid(
                row=i + 1, column=2, sticky="w", padx=(0, 6))
            ttk.Button(
                grid, text="设置…", width=7,
                command=lambda d=i: self._edit_rule_day(range_vars[d], top)).grid(
                row=i + 1, column=3, sticky="w")

        ttk.Separator(body, orient="horizontal").pack(fill="x", pady=12)
        ttk.Label(body, text="日期例外（节假日 / 特批日期，优先于上面的星期时段）",
                  foreground="#555").pack(anchor="w", pady=(0, 6))
        exc_box = ttk.Frame(body)
        exc_box.pack(fill="x")
        exc_tree = ttk.Treeview(exc_box, columns=("date", "mode"), show="headings",
                                height=4, selectmode="browse")
        for c, h, w in (("date", "日期", 130), ("mode", "行为", 150)):
            exc_tree.heading(c, text=h)
            exc_tree.column(c, width=w, anchor="w")
        exc_tree.pack(side="left", fill="x", expand=True)

        def refresh_exc():
            for iid in exc_tree.get_children():
                exc_tree.delete(iid)
            for e in sched["exceptions"]:
                exc_tree.insert("", "end", values=(
                    e["date"], "当天暂停" if e.get("mode") == "off" else "当天强制监控"))

        refresh_exc()

        add_bar = ttk.Frame(body)
        add_bar.pack(fill="x", pady=(6, 0))
        ttk.Label(add_bar, text="日期").pack(side="left")
        date_var = tk.StringVar(value=time.strftime("%Y-%m-%d"))
        ttk.Entry(add_bar, textvariable=date_var, width=12).pack(side="left", padx=(4, 8))
        mode_var = tk.StringVar(value="当天暂停")
        ttk.Combobox(add_bar, textvariable=mode_var, state="readonly", width=14,
                     values=["当天暂停", "当天强制监控"]).pack(side="left")
        ttk.Button(add_bar, text="＋ 添加", width=8,
                   command=lambda: add_exc()).pack(side="left", padx=(8, 0))
        ttk.Button(add_bar, text="删除选中", width=9,
                   command=lambda: del_exc()).pack(side="left", padx=(6, 0))

        def add_exc():
            nd = normalize_date(date_var.get())
            if not nd:
                messagebox.showinfo("日期格式", "请输入 YYYY-MM-DD 格式的日期，例如 2026-10-01。",
                                    parent=top)
                return
            ds = "%04d-%02d-%02d" % nd
            mode = "on" if mode_var.get().startswith("当天强制") else "off"
            sched["exceptions"] = [e for e in sched["exceptions"] if e.get("date") != ds]
            sched["exceptions"].append({"date": ds, "mode": mode, "note": ""})
            sched["exceptions"].sort(key=lambda x: x["date"])
            refresh_exc()

        def del_exc():
            sel = exc_tree.selection()
            if not sel:
                return
            ds = exc_tree.item(sel[0], "values")[0]
            sched["exceptions"] = [e for e in sched["exceptions"] if e.get("date") != ds]
            refresh_exc()

        foot = ttk.Frame(body)
        foot.pack(fill="x", pady=(12, 0))
        ttk.Button(foot, text="取消", command=top.destroy).pack(side="right")

        def ok():
            days = []
            for i in range(7):
                days.append({"on": bool(day_vars[i].get()),
                             "ranges": parse_ranges_text(range_vars[i].get())})
            r["schedule"] = normalize_schedule({
                "enabled": True, "auto_start": True,
                "days": days, "exceptions": sched["exceptions"],
            })
            self.v_rule_sched.set(True)
            self.engine.sync(self.rules)
            self._refresh_rule_sched_label()
            self._refresh_tree()
            self._reconcile()
            self._schedule_save()
            self._log("规则「%s」的独立计划已更新。" % r["name"], "ok")
            top.destroy()

        ttk.Button(foot, text="确定", command=ok).pack(side="right", padx=(0, 6))
        top.update_idletasks()
        try:
            top.grab_set()
        except Exception:
            pass
        self.root.wait_window(top)
        self.v_rule_sched.set(isinstance(r.get("schedule"), dict))
        self._refresh_rule_sched_label()

    def _edit_rule_day(self, range_var, dialog=None):
        vals = self._ask_ranges("设置时间段", parse_ranges_text(range_var.get()))
        if vals is not None:
            range_var.set(format_ranges(vals))
        if dialog is not None and dialog.winfo_exists():
            try:
                dialog.grab_set()   # 子对话框关闭后恢复本对话框的模态
            except Exception:
                pass

    def _build_tab_history(self, f):
        top = ttk.Frame(f)
        top.grid(row=0, column=0, sticky="ew", pady=(0, 9))
        st = self.cfg.get("settings") or {}
        self.v_merge = tk.BooleanVar(value=bool(st.get("merge_popups", True)))
        ttk.Checkbutton(top, text="多条规则同时触发时合并为一个弹窗",
                        variable=self.v_merge,
                        command=self._on_merge_setting).pack(side="left")
        ttk.Label(top, text="合并窗口").pack(side="left", padx=(14, 4))
        self.v_merge_win = tk.StringVar(value=str(st.get("merge_window_s", 8)))
        ttk.Spinbox(top, from_=1, to=120, width=5, textvariable=self.v_merge_win,
                    command=self._on_merge_setting).pack(side="left")
        self.v_merge_win.trace_add("write", lambda *a: self._on_merge_setting())
        ttk.Label(top, text="秒").pack(side="left", padx=(2, 0))

        cols = ("time", "name", "value", "pct", "acts", "mode")
        self.hist_tree = ttk.Treeview(f, columns=cols, show="headings", height=14)
        heads = {"time": "时间", "name": "规则", "value": "色差",
                 "pct": "变化%", "acts": "动作", "mode": "模式"}
        widths = {"time": 128, "name": 150, "value": 58, "pct": 66,
                  "acts": 210, "mode": 60}
        for c in cols:
            self.hist_tree.heading(c, text=heads[c])
            self.hist_tree.column(c, width=widths[c],
                                  anchor="center" if c in ("value", "pct", "mode") else "w",
                                  stretch=(c in ("name", "acts")))
        hsb = ttk.Scrollbar(f, orient="horizontal", command=self.hist_tree.xview)
        vsb = ttk.Scrollbar(f, orient="vertical", command=self.hist_tree.yview)
        self.hist_tree.configure(xscrollcommand=hsb.set, yscrollcommand=vsb.set)
        self.hist_tree.grid(row=1, column=0, sticky="nsew")
        vsb.grid(row=1, column=1, sticky="ns")
        hsb.grid(row=2, column=0, sticky="ew")
        f.rowconfigure(1, weight=1)
        f.columnconfigure(0, weight=1)

        bar = ttk.Frame(f)
        bar.grid(row=3, column=0, sticky="ew", pady=(8, 0))
        self.lbl_hist_count = ttk.Label(bar, text="", foreground="#555")
        self.lbl_hist_count.pack(side="left")
        ttk.Button(bar, text="清空历史", command=self._clear_history).pack(side="right")

        ttk.Label(f, text="每次真实触发、试运行、演练都会记录（最多保留 200 条，写入 config.json）。\n"
                          "弹窗合并开启后，若多条规则在合并窗口内先后触发，屏幕上只保留一个弹窗并列出涉及的规则，"
                          "避免弹窗互相覆盖。",
                  foreground="#777", justify="left", wraplength=700).grid(
            row=4, column=0, sticky="w", pady=(8, 0))
        self._refresh_history_tree()

    def _on_dry_change(self):
        if self.v_dry.get():
            self._log("🧪 演练模式已开启：仍会检测/记录，但不会弹窗、发声、点击或发送按键。", "warn")
        else:
            self._log("演练模式已关闭，触发将执行真实动作。")

    def _on_merge_setting(self):
        st = self.cfg.setdefault("settings", {})
        st["merge_popups"] = bool(self.v_merge.get())
        try:
            st["merge_window_s"] = max(1, min(120, int(_num(self.v_merge_win, 8))))
        except Exception:
            st["merge_window_s"] = 8
        self._schedule_save()

    def _refresh_history_tree(self):
        tree = getattr(self, "hist_tree", None)
        if tree is None:
            return
        for iid in tree.get_children():
            tree.delete(iid)
        for it in self.history:
            try:
                ts = time.strftime("%m-%d %H:%M:%S", time.localtime(it["ts"]))
            except Exception:
                ts = "—"
            mode = "演练" if it.get("dry") else ("试运行" if it.get("test") else "真实")
            tree.insert("", "end", values=(ts, it.get("name", ""),
                                           "%.1f" % float(it.get("value", 0)),
                                           "%.2f" % float(it.get("pct", 0)),
                                           it.get("acts", ""), mode))
        try:
            self.lbl_hist_count.configure(text="共 %d 条" % len(self.history))
        except Exception:
            pass

    def _clear_history(self):
        if not self.history:
            self._log("触发历史已经是空的。")
            return
        self.history = []
        self.cfg["history"] = []
        self._refresh_history_tree()
        if self._save_job:
            try:
                self.root.after_cancel(self._save_job)
            except Exception:
                pass
            self._save_job = None
        self._save_config()
        self._log("已清空触发历史。")

    def _record_trigger(self, rule, value, ratio, acts, test=False):
        dry = bool(getattr(self, "v_dry", None) and self.v_dry.get())
        now = time.time()
        entry = {"ts": now, "name": rule.get("name", ""),
                 "value": float(value), "pct": float(ratio) * 100.0,
                 "acts": " / ".join(acts), "dry": dry, "test": bool(test)}
        self.history.insert(0, entry)
        if len(self.history) > 200:
            del self.history[200:]
        self.cfg["history"] = self.history
        tree = getattr(self, "hist_tree", None)
        if tree is not None:
            try:
                ts = time.strftime("%m-%d %H:%M:%S", time.localtime(now))
                mode = "演练" if dry else ("试运行" if test else "真实")
                tree.insert("", 0, values=(ts, entry["name"], "%.1f" % entry["value"],
                                           "%.2f" % entry["pct"], entry["acts"], mode))
                kids = tree.get_children()
                for extra in kids[200:]:
                    tree.delete(extra)
                self.lbl_hist_count.configure(text="共 %d 条" % len(self.history))
            except Exception:
                pass
        self._schedule_save()

    def _sched_quick(self, start, end):
        for i, v in enumerate(getattr(self, "v_day_on", [])):
            v.set(start <= i < end)
            if start <= i < end and not self.v_day_ranges[i].get().strip():
                self.v_day_ranges[i].set("09:00:00-18:00:00")
        self._on_form_change()

    def _write_day_ranges(self, day, ranges):
        self._loading = True
        try:
            self.v_day_ranges[day].set(format_ranges(ranges))
        finally:
            self._loading = False
        self._on_form_change()

    def _hms_picker(self, parent, h, m, sec):
        fr = ttk.Frame(parent)
        hv = tk.StringVar(value="%02d" % h)
        mv = tk.StringVar(value="%02d" % m)
        sv = tk.StringVar(value="%02d" % sec)
        ttk.Combobox(fr, textvariable=hv, values=HOUR_CHOICES, state="readonly",
                     width=3).pack(side="left")
        ttk.Label(fr, text=":").pack(side="left")
        ttk.Combobox(fr, textvariable=mv, values=MINUTE_CHOICES, state="readonly",
                     width=3).pack(side="left")
        ttk.Label(fr, text=":").pack(side="left")
        ttk.Combobox(fr, textvariable=sv, values=SECOND_CHOICES, state="readonly",
                     width=3).pack(side="left")
        return fr, (hv, mv, sv)

    def _ask_ranges(self, title, ranges):
        """通用时间段编辑对话框（时/分/秒下拉）；确定返回列表，取消返回 None。"""
        cur = []
        for r in ranges or []:
            nr = normalize_range(r)
            if nr:
                cur.append(nr)
        if not cur:
            cur = [["09:00:00", "18:00:00"]]
        top = tk.Toplevel(self.root)
        top.title(title)
        top.transient(self.root)
        top.resizable(False, False)
        body = ttk.Frame(top, padding=14)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="时、分、秒分别用下拉框选择；开始晚于结束表示跨夜，起止相同表示全天。",
                  foreground="#555").pack(anchor="w", pady=(0, 10))
        rows_box = ttk.Frame(body)
        rows_box.pack(fill="x")
        rows = []

        def add_row(start="09:00:00", end="18:00:00"):
            st = parse_hms(start) or (9, 0, 0)
            en = parse_hms(end) or (18, 0, 0)
            fr = ttk.Frame(rows_box)
            fr.pack(fill="x", pady=3)
            sfr, svars = self._hms_picker(fr, *st)
            sfr.pack(side="left")
            ttk.Label(fr, text="至").pack(side="left", padx=8)
            efr, evars = self._hms_picker(fr, *en)
            efr.pack(side="left")
            item = {"frame": fr, "start": svars, "end": evars}

            def remove():
                try:
                    rows.remove(item)
                except ValueError:
                    pass
                fr.destroy()

            ttk.Button(fr, text="删除", width=6, command=remove).pack(side="left", padx=(10, 0))
            rows.append(item)

        for r in cur[:8]:
            add_row(r[0], r[1])

        bar = ttk.Frame(body)
        bar.pack(fill="x", pady=(10, 0))
        ttk.Button(bar, text="＋ 添加时段", command=lambda: add_row()).pack(side="left")

        def clear_all():
            for r in list(rows):
                r["frame"].destroy()
            rows.clear()

        ttk.Button(bar, text="清空", width=6, command=clear_all).pack(side="left", padx=(8, 0))
        result = {"val": None}

        def ok():
            vals = []
            for r in rows:
                a = ":".join(v.get() for v in r["start"])
                b = ":".join(v.get() for v in r["end"])
                if parse_hms(a) and parse_hms(b):
                    vals.append([a, b])
            vals.sort(key=lambda x: x[0])
            result["val"] = vals[:8]
            top.destroy()

        foot = ttk.Frame(body)
        foot.pack(fill="x", pady=(12, 0))
        ttk.Button(foot, text="取消", command=top.destroy).pack(side="right")
        ttk.Button(foot, text="确定", command=ok).pack(side="right", padx=(0, 6))
        top.update_idletasks()
        try:
            top.wait_visibility()
        except Exception:
            pass
        try:
            top.grab_set()
        except Exception:
            pass
        self.root.wait_window(top)
        return result["val"]

    def _edit_day_ranges(self, day):
        cur = parse_ranges_text(self.v_day_ranges[day].get())
        vals = self._ask_ranges("设置%s的监控时间段" % DAY_NAMES[day], cur)
        if vals is not None:
            self._write_day_ranges(day, vals)

    def _uniform_time_dialog(self):
        top = tk.Toplevel(self.root)
        top.title("统一设置时间段")
        top.transient(self.root)
        top.resizable(False, False)
        body = ttk.Frame(top, padding=14)
        body.pack()
        ttk.Label(body, text="把这个时间段应用到所有已勾选的星期。",
                  foreground="#555").grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 10))
        p1, svars = self._hms_picker(body, 9, 0, 0)
        p1.grid(row=1, column=0)
        ttk.Label(body, text="至").grid(row=1, column=1, padx=8)
        p2, evars = self._hms_picker(body, 18, 0, 0)
        p2.grid(row=1, column=2)

        def ok():
            a = ":".join(v.get() for v in svars)
            b = ":".join(v.get() for v in evars)
            targets = [i for i in range(7) if self.v_day_on[i].get()]
            if not targets:
                messagebox.showinfo("提示", "请先勾选要应用的星期。", parent=top)
                return
            self._loading = True
            try:
                for i in targets:
                    self.v_day_ranges[i].set(format_ranges([[a, b]]))
            finally:
                self._loading = False
            top.destroy()
            self._on_form_change()
            self._log("已把 %s 至 %s 应用到 %d 天。" % (a, b, len(targets)))

        foot = ttk.Frame(body)
        foot.grid(row=2, column=0, columnspan=3, sticky="e", pady=(12, 0))
        ttk.Button(foot, text="取消", command=top.destroy).pack(side="right")
        ttk.Button(foot, text="应用", command=ok).pack(side="right", padx=(0, 6))
        top.update_idletasks()
        try:
            top.wait_visibility()
        except Exception:
            pass
        try:
            top.grab_set()
        except Exception:
            pass
        self.root.wait_window(top)

    def _exceptions_dialog(self, title, exceptions):
        """日期例外编辑框；确定返回列表，取消返回 None。"""
        sched = {"exceptions": [dict(e) for e in (exceptions or [])
                                if isinstance(e, dict)]}
        top = tk.Toplevel(self.root)
        top.title(title)
        top.transient(self.root)
        top.resizable(False, False)
        body = ttk.Frame(top, padding=14)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="例外优先于星期/时间段：当天暂停 = 节假日不监测；"
                             "当天强制监控 = 忽略星期/时段整天监测。",
                  foreground="#555", wraplength=520, justify="left").pack(
            anchor="w", pady=(0, 8))
        tree = ttk.Treeview(body, columns=("date", "mode"), show="headings",
                            height=6, selectmode="browse")
        for col, head, w in (("date", "日期", 130), ("mode", "行为", 160)):
            tree.heading(col, text=head)
            tree.column(col, width=w, anchor="w")
        tree.pack(fill="x")

        def refresh():
            for iid in tree.get_children():
                tree.delete(iid)
            for e in sched["exceptions"]:
                tree.insert("", "end", values=(
                    e["date"], "当天暂停" if e.get("mode") == "off" else "当天强制监控"))

        refresh()
        row = ttk.Frame(body)
        row.pack(fill="x", pady=(8, 0))
        ttk.Label(row, text="日期").pack(side="left")
        date_var = tk.StringVar(value=time.strftime("%Y-%m-%d"))
        ttk.Entry(row, textvariable=date_var, width=12).pack(side="left", padx=(4, 8))
        mode_var = tk.StringVar(value="当天暂停")
        ttk.Combobox(row, textvariable=mode_var, state="readonly", width=14,
                     values=["当天暂停", "当天强制监控"]).pack(side="left")

        def add():
            nd = normalize_date(date_var.get())
            if not nd:
                messagebox.showinfo("日期格式", "请输入 YYYY-MM-DD 格式的日期，例如 2026-10-01。",
                                    parent=top)
                return
            ds = "%04d-%02d-%02d" % nd
            mode = "on" if mode_var.get().startswith("当天强制") else "off"
            sched["exceptions"] = [e for e in sched["exceptions"] if e.get("date") != ds]
            sched["exceptions"].append({"date": ds, "mode": mode, "note": ""})
            sched["exceptions"].sort(key=lambda x: x["date"])
            refresh()

        def delete():
            sel = tree.selection()
            if not sel:
                return
            ds = tree.item(sel[0], "values")[0]
            sched["exceptions"] = [e for e in sched["exceptions"] if e.get("date") != ds]
            refresh()

        ttk.Button(row, text="＋ 添加", width=8, command=add).pack(side="left", padx=(8, 0))
        ttk.Button(row, text="删除选中", width=9, command=delete).pack(side="left", padx=(6, 0))

        result = {"val": None}
        foot = ttk.Frame(body)
        foot.pack(fill="x", pady=(12, 0))
        ttk.Button(foot, text="取消", command=top.destroy).pack(side="right")

        def ok():
            result["val"] = list(sched["exceptions"])
            top.destroy()

        ttk.Button(foot, text="确定", command=ok).pack(side="right", padx=(0, 6))
        top.update_idletasks()
        try:
            top.grab_set()
        except Exception:
            pass
        self.root.wait_window(top)
        return result["val"]

    def _edit_global_exceptions(self):
        cur = (self.cfg.get("schedule") or {}).get("exceptions") or []
        res = self._exceptions_dialog("全局日期例外", cur)
        if res is None:
            return
        sched = normalize_schedule(self.cfg.get("schedule") or {})
        sched["exceptions"] = res
        self.cfg["schedule"] = normalize_schedule(sched)
        self._next_cache_ts = 0.0
        self.engine.set_schedule(self.cfg["schedule"])
        self._reconcile()
        self._schedule_save()
        self._log("全局日期例外已更新（%d 条）。" % len(res), "ok")

    # ---------------- 抓取方式 / 窗口 ----------------
    def _set_rect_vars(self, x, y, w, h):
        self._loading = True
        try:
            self.v_x.set(str(int(x)))
            self.v_y.set(str(int(y)))
            self.v_w.set(str(int(w)))
            self.v_h.set(str(int(h)))
        finally:
            self._loading = False

    def _apply_picked_rect(self, x, y, w, h):
        r = self.rules[self.current] if self.current is not None else None
        if r and r.get("capture") == "window":
            hwnd = int((r.get("window") or {}).get("hwnd") or 0)
            o = client_origin(hwnd)
            cw, ch = client_size(hwnd)
            if o and cw > 1 and ch > 1:
                nx = max(0, min(x - o[0], cw - 1))
                ny = max(0, min(y - o[1], ch - 1))
                self._set_rect_vars(nx, ny, max(1, min(w, cw - nx)),
                                    max(1, min(h, ch - ny)))
                return
        self._set_rect_vars(x, y, w, h)

    def _update_window_label(self):
        try:
            r = self.rules[self.current] if self.current is not None else None
            win = (r or {}).get("window") or {}
            hwnd = int(win.get("hwnd") or 0)
            if hwnd and user32.IsWindow(hwnd):
                title = win.get("title") or ("窗口 %d" % hwnd)
                if len(title) > 40:
                    title = title[:39] + "…"
                self.lbl_window.configure(text=title, foreground="#222")
            else:
                self.lbl_window.configure(text="（未选择窗口）", foreground="#555")
        except Exception:
            pass

    def _on_capture_change(self):
        if self._loading or self.current is None:
            return
        new = _combo_key(self.v_capture, CAPTURE_OPTS, "screen")
        r = self.rules[self.current]
        hwnd = int((r.get("window") or {}).get("hwnd") or 0)
        x = int(_num(self.v_x, 0))
        y = int(_num(self.v_y, 0))
        w = max(1, int(_num(self.v_w, 100)))
        h = max(1, int(_num(self.v_h, 100)))
        if new == "window" and hwnd:
            o = client_origin(hwnd)
            cw, ch = client_size(hwnd)
            if o and cw > 1 and ch > 1:
                nx = max(0, min(x - o[0], cw - 1))
                ny = max(0, min(y - o[1], ch - 1))
                self._set_rect_vars(nx, ny, max(1, min(w, cw - nx)),
                                    max(1, min(h, ch - ny)))
        elif new == "screen" and hwnd:
            o = client_origin(hwnd)
            if o:
                self._set_rect_vars(x + o[0], y + o[1], w, h)
        self._apply_form()
        self._update_window_label()
        self._log("抓取方式：%s" % ("指定窗口（坐标相对客户区）"
                                    if new == "window" else "屏幕区域（绝对坐标）"))

    def _try_rebind_windows(self):
        """窗口句柄失效后（程序重启/窗口被重建），按标题+类名自动找回同一个窗口。"""
        now = time.monotonic()
        if now - getattr(self, "_rebind_ts", 0.0) < 2.0:
            return
        self._rebind_ts = now
        pending = [r for r in self.rules
                   if r.get("capture") == "window"
                   and (r.get("window") or {}).get("auto_rebind", True)]
        if not pending:
            return
        broken = []
        for r in pending:
            win = r.get("window") or {}
            hwnd = int(win.get("hwnd") or 0)
            want_cls = (win.get("class") or "").strip()
            if not hwnd or not user32.IsWindow(hwnd):
                broken.append(r)
            elif want_cls and window_class(hwnd) != want_cls:
                # 句柄被系统复用给了别的窗口：按类名判定为失效，重新找回
                broken.append(r)
        if not broken:
            return
        try:
            wins = list_top_windows()
        except Exception:
            return
        changed = False
        for r in broken:
            win = r.get("window") or {}
            title = (win.get("title") or "").strip()
            cls = (win.get("class") or "").strip()
            if not title and not cls:
                continue
            same = [w for w in wins if cls and w[2] == cls]
            exact = [w for w in wins if title and w[1] == title]
            if len(exact) == 1:
                # 标题完全一致优先（即使句柄被复用、类名记录有偏差）
                cand = exact[0]
            elif not exact and len(same) == 1:
                # 标题变了（例如浏览器换了标签页），类名唯一时也能找回
                cand = same[0]
            else:
                continue
            h, t, c = cand
            cw, ch = client_size(h)
            if cw < 2 or ch < 2:
                continue
            r["window"] = {"hwnd": int(h), "title": t, "class": c,
                           "auto_rebind": bool(win.get("auto_rebind", True))}
            x, y, w, hgt = [int(v) for v in r["rect"]]
            r["rect"] = [max(0, min(x, cw - 1)), max(0, min(y, ch - 1)),
                         max(1, min(w, cw)), max(1, min(hgt, ch))]
            changed = True
            self._log("🪟 窗口「%s」重新出现，已自动重绑到新句柄 0x%X。" % (t or c, int(h)), "ok")
        if changed:
            self.engine.sync(self.rules)
            self._update_window_label()
            if self.current is not None and 0 <= self.current < len(self.rules):
                if self.rules[self.current].get("capture") == "window":
                    self._loading = True
                    try:
                        self._set_rect_vars(*self.rules[self.current]["rect"])
                    finally:
                        self._loading = False
            self._schedule_save()

    def _pick_window(self):
        wins = list_top_windows()
        if not wins:
            self._log("没有找到可选择的窗口。", "warn")
            return
        top = tk.Toplevel(self.root)
        top.title("选择要监测的窗口")
        top.geometry("760x460")
        top.transient(self.root)
        top.grab_set()
        lb = tk.Listbox(top, font=("Microsoft YaHei UI", 10))
        lb.pack(fill="both", expand=True, padx=10, pady=(10, 6))
        for hwnd, title, cls in wins:
            lb.insert("end", "%s    [%s]   0x%X" % (title[:80], cls, hwnd))
        lb.selection_set(0)
        chosen = {"idx": None}

        def ok():
            sel = lb.curselection()
            if sel:
                chosen["idx"] = int(sel[0])
            top.destroy()

        btns = ttk.Frame(top)
        btns.pack(fill="x", padx=10, pady=(0, 10))
        ttk.Button(btns, text="确定", command=ok).pack(side="right")
        ttk.Button(btns, text="取消", command=top.destroy).pack(side="right", padx=(0, 6))
        ttk.Label(btns, text="双击列表项也可选择", foreground="#777").pack(side="left")
        lb.bind("<Double-1>", lambda e: ok())
        self.root.wait_window(top)
        if chosen["idx"] is None or self.current is None:
            return

        hwnd, title, cls = wins[chosen["idx"]]
        r = self.rules[self.current]
        win = r.setdefault("window", {})
        win.update({"hwnd": int(hwnd), "title": title, "class": cls})
        win.setdefault("auto_rebind", True)
        was_screen = r.get("capture") != "window"
        self._loading = True
        try:
            self.v_capture.set(_combo_label(CAPTURE_OPTS, "window"))
        finally:
            self._loading = False
        if was_screen:
            o = client_origin(hwnd)
            cw, ch = client_size(hwnd)
            x = int(_num(self.v_x, 0))
            y = int(_num(self.v_y, 0))
            w = max(1, int(_num(self.v_w, 100)))
            h = max(1, int(_num(self.v_h, 100)))
            if o and cw > 1 and ch > 1:
                nx = max(0, min(x - o[0], cw - 1))
                ny = max(0, min(y - o[1], ch - 1))
                nw = max(1, min(w, cw - nx))
                nh = max(1, min(h, ch - ny))
            else:
                nx, ny, nw, nh = 0, 0, min(200, max(40, cw)), min(100, max(30, ch))
            self._set_rect_vars(nx, ny, nw, nh)
        self._apply_form()
        self._update_window_label()
        self._log("已选择窗口「%s」，抓取方式：指定窗口。" % title)

    # ---------------- 点击步骤编辑 ----------------
    def _click_plans(self):
        if self.current is None or not (0 <= self.current < len(self.rules)):
            return []
        return normalize_click(self.rules[self.current]["actions"]["click"])["plans"]

    def _current_click(self):
        plans = self._click_plans()
        if not plans:
            return None
        i = max(0, min(int(getattr(self, "_click_plan_idx", 0)), len(plans) - 1))
        self._click_plan_idx = i
        return plans[i]

    def _refresh_plan_tree(self, select=None):
        tree = getattr(self, "click_plans_tree", None)
        if tree is None:
            return
        plans = self._click_plans()
        if not plans:
            return
        if select is None:
            select = int(getattr(self, "_click_plan_idx", 0))
        select = max(0, min(select, len(plans) - 1))
        self._loading = True
        try:
            tree.delete(*tree.get_children())
            for i, p in enumerate(plans):
                tree.insert("", "end", iid=str(i), values=(
                    "✓" if p.get("enabled") else "",
                    p.get("name", ""), str(len(p.get("steps") or [])),
                    str(p.get("loop", 1))))
            tree.selection_set(str(select))
            self._click_plan_idx = select
            self._load_plan_editor(plans[select])
        finally:
            self._loading = False

    def _load_plan_editor(self, plan):
        self.v_click.set(bool(plan.get("enabled", True)))
        self.v_cname.set(plan.get("name", ""))
        self.v_cdelay.set(str(plan.get("delay_ms", 300)))
        self.v_cloop.set(str(plan.get("loop", 1)))
        self.v_silent.set(bool(plan.get("silent", True)))
        self.v_crel.set(bool(plan.get("relative", False)))
        steps = plan.get("steps") or []
        self._fill_steps_tree(steps)
        if steps:
            self.steps_tree.selection_set("0")
            self._load_step_editor(steps[0])

    def _on_plan_select(self, event=None):
        if self._loading:
            return
        sel = self.click_plans_tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        if idx == getattr(self, "_click_plan_idx", -1):
            # 程序化刷新选中当前方案：编辑器已加载，不需要回写
            return
        # 先把上一个方案未保存的编辑落盘，再切换
        if self._apply_job:
            try:
                self.root.after_cancel(self._apply_job)
            except Exception:
                pass
            self._apply_job = None
        try:
            self._apply_form()
        except Exception:
            pass
        self._click_plan_idx = idx
        plans = self._click_plans()
        if 0 <= self._click_plan_idx < len(plans):
            self._loading = True
            try:
                self._load_plan_editor(plans[self._click_plan_idx])
            finally:
                self._loading = False

    def _sync_click_mirror(self, ck):
        """方案列表变化后，先把顶层镜像字段指向新的第一方案，再规范化。"""
        plans = ck.get("plans") or []
        if not plans:
            return
        p0 = plans[0]
        for k in ("steps", "loop", "delay_ms", "silent", "relative"):
            ck[k] = p0.get(k)
        ck["enabled"] = any(p.get("enabled") for p in plans)

    def _add_plan(self):
        plans = self._click_plans()
        if self.current is None or not plans:
            return
        self._apply_form()
        plans = self._click_plans()
        cur = get_cursor_pos() or (0, 0)
        p = normalize_click_plan({
            "name": "方案 %d" % (len(plans) + 1),
            "enabled": False, "delay_ms": 300, "loop": 1, "silent": True,
            "relative": False,
            "steps": [{"x": int(cur[0]), "y": int(cur[1]), "button": "left",
                       "double": False, "times": 1, "wait_ms": 200}],
        })
        ck = normalize_click(self.rules[self.current]["actions"]["click"])
        ck["plans"].append(p)
        self._sync_click_mirror(ck)
        normalize_click(ck)
        self._refresh_plan_tree(select=len(plans))
        self._schedule_save()
        self._log("已新增点击方案「%s」。" % p["name"])

    def _copy_plan(self):
        if self.current is None:
            return
        self._apply_form()
        i = int(getattr(self, "_click_plan_idx", 0))
        ck = normalize_click(self.rules[self.current]["actions"]["click"])
        plans = ck["plans"]
        if not (0 <= i < len(plans)):
            return
        p = json.loads(json.dumps(plans[i]))
        p["id"] = "ck-" + uuid.uuid4().hex[:8]
        p["name"] = (p.get("name") or "方案")[:30] + " 副本"
        p["enabled"] = False
        plans.insert(i + 1, normalize_click_plan(p))
        self._sync_click_mirror(ck)
        normalize_click(ck)
        self._refresh_plan_tree(select=i + 1)
        self._schedule_save()
        self._log("已复制点击方案「%s」。" % p["name"])

    def _del_plan(self):
        if self.current is None:
            return
        ck = normalize_click(self.rules[self.current]["actions"]["click"])
        plans = ck["plans"]
        if len(plans) <= 1:
            self._log("至少要保留一个点击方案；不想点击可以取消勾选「启用本方案」。", "warn")
            return
        i = int(getattr(self, "_click_plan_idx", 0))
        if 0 <= i < len(plans):
            name = plans[i].get("name", "")
            plans.pop(i)
            self._sync_click_mirror(ck)
            normalize_click(ck)
            self._refresh_plan_tree(select=max(0, i - 1))
            self._schedule_save()
            self._log("已删除点击方案「%s」。" % name)

    def _move_plan(self, delta):
        if self.current is None:
            return
        self._apply_form()
        i = int(getattr(self, "_click_plan_idx", 0))
        ck = normalize_click(self.rules[self.current]["actions"]["click"])
        plans = ck["plans"]
        j = i + delta
        if 0 <= i < len(plans) and 0 <= j < len(plans):
            plans[i], plans[j] = plans[j], plans[i]
            self._sync_click_mirror(ck)
            normalize_click(ck)
            self._refresh_plan_tree(select=j)
            self._schedule_save()

    def _update_plan_row(self):
        tree = getattr(self, "click_plans_tree", None)
        if tree is None:
            return
        i = int(getattr(self, "_click_plan_idx", 0))
        plans = self._click_plans()
        if not (0 <= i < len(plans)) or str(i) not in tree.get_children():
            return
        p = plans[i]
        try:
            tree.item(str(i), values=("✓" if p.get("enabled") else "",
                                      p.get("name", ""),
                                      str(len(p.get("steps") or [])),
                                      str(p.get("loop", 1))))
        except Exception:
            pass

    def _steps(self):
        c = self._current_click()
        return c["steps"] if c else []

    def _fill_steps_tree(self, steps):
        self.steps_tree.delete(*self.steps_tree.get_children())
        for i, st in enumerate(steps):
            btn = _combo_label(BTN_OPTS, st.get("button", "left"))
            if st.get("double"):
                btn += "·双击"
            self.steps_tree.insert("", "end", iid=str(i), values=(
                str(i + 1), "(%d, %d)" % (st.get("x", 0), st.get("y", 0)),
                btn, str(st.get("times", 1)), str(st.get("wait_ms", 200))))

    def _load_step_editor(self, st):
        self.v_sx.set(str(st.get("x", 0)))
        self.v_sy.set(str(st.get("y", 0)))
        self.v_sbtn.set(_combo_label(BTN_OPTS, st.get("button", "left")))
        self.v_sdbl.set(bool(st.get("double", False)))
        self.v_stimes.set(str(st.get("times", 1)))
        self.v_swait.set(str(st.get("wait_ms", 200)))

    def _step_from_editor(self):
        return normalize_step({
            "x": int(_num(self.v_sx, 0)),
            "y": int(_num(self.v_sy, 0)),
            "button": _combo_key(self.v_sbtn, BTN_OPTS, "left"),
            "double": bool(self.v_sdbl.get()),
            "times": int(_num(self.v_stimes, 1)),
            "wait_ms": int(_num(self.v_swait, 200)),
        })

    def _on_step_select(self, event=None):
        if self._loading:
            return
        sel = self.steps_tree.selection()
        if not sel:
            return
        try:
            i = int(sel[0])
        except Exception:
            return
        steps = self._steps()
        if 0 <= i < len(steps):
            self._loading = True
            try:
                self._load_step_editor(steps[i])
            finally:
                self._loading = False

    def _add_step(self):
        c = self._current_click()
        if c is None:
            return
        c["steps"].append(self._step_from_editor())
        self._after_step_change(select=len(c["steps"]) - 1)
        self._log("已添加点击步骤 #%d。" % len(c["steps"]))

    def _update_step(self):
        c = self._current_click()
        sel = self.steps_tree.selection()
        if c is None or not sel:
            self._log("先在步骤列表里选中一行，再点「应用到选中」。", "warn")
            return
        i = int(sel[0])
        if 0 <= i < len(c["steps"]):
            c["steps"][i] = self._step_from_editor()
            self._after_step_change(select=i)
            self._log("步骤 #%d 已更新。" % (i + 1))

    def _del_step(self):
        c = self._current_click()
        sel = self.steps_tree.selection()
        if c is None or not sel:
            return
        if len(c["steps"]) <= 1:
            self._log("至少要保留一个步骤；不想点击可以取消勾选「启用」。", "warn")
            return
        i = int(sel[0])
        if 0 <= i < len(c["steps"]):
            c["steps"].pop(i)
            self._after_step_change(select=min(i, len(c["steps"]) - 1))

    def _move_step(self, delta):
        c = self._current_click()
        sel = self.steps_tree.selection()
        if c is None or not sel:
            return
        i = int(sel[0])
        j = i + delta
        if 0 <= j < len(c["steps"]):
            c["steps"][i], c["steps"][j] = c["steps"][j], c["steps"][i]
            self._after_step_change(select=j)

    def _after_step_change(self, select=None):
        self._apply_form()
        c = self._current_click()
        if c is None:
            return
        self._loading = True
        try:
            self._fill_steps_tree(c["steps"])
            if select is not None and 0 <= select < len(c["steps"]):
                self.steps_tree.selection_set(str(select))
                self._load_step_editor(c["steps"][select])
        finally:
            self._loading = False
        self._update_plan_row()

    # ---------------- 键盘步骤编辑 ----------------
    def _current_keys(self):
        if self.current is None or not (0 <= self.current < len(self.rules)):
            return None
        k = self.rules[self.current]["actions"].get("keys")
        if not isinstance(k, dict):
            k = self.rules[self.current]["actions"]["keys"] = {}
        return normalize_keys(k)

    def _key_steps(self):
        k = self._current_keys()
        return k["steps"] if k else []

    def _fill_keys_tree(self, steps):
        tree = getattr(self, "keys_tree", None)
        if tree is None:
            return
        tree.delete(*tree.get_children())
        for i, st in enumerate(steps):
            tree.insert("", "end", iid=str(i), values=(
                str(i + 1), st.get("combo", ""), str(st.get("wait_ms", 200))))

    def _load_keditor(self, st):
        self.v_kcombo.set(st.get("combo", ""))
        self.v_kwait.set(str(st.get("wait_ms", 200)))

    def _kstep_from_editor(self):
        combo = self.v_kcombo.get().strip()
        if not combo:
            self._log("请先填写组合键，例如 f5 或 ctrl+s。", "warn")
            return None
        try:
            validate_key_combo(combo)
        except Exception as e:
            self._log("组合键无效：%s" % e, "err")
            return None
        return {"combo": combo,
                "wait_ms": max(0, min(600000, int(_num(self.v_kwait, 200))))}

    def _on_ksel(self, event=None):
        if self._loading:
            return
        tree = getattr(self, "keys_tree", None)
        if tree is None:
            return
        sel = tree.selection()
        if not sel:
            return
        steps = self._key_steps()
        i = int(sel[0])
        if 0 <= i < len(steps):
            self._loading = True
            try:
                self._load_keditor(steps[i])
            finally:
                self._loading = False

    def _kadd(self):
        st = self._kstep_from_editor()
        if st is None:
            return
        k = self._current_keys()
        if len(k["steps"]) >= 20:
            self._log("键盘步骤最多 20 步。", "warn")
            return
        k["steps"].append(st)
        self._kafter(select=len(k["steps"]) - 1)
        self._log("已添加键盘步骤 #%d。" % len(k["steps"]))

    def _kupdate(self):
        tree = getattr(self, "keys_tree", None)
        sel = tree.selection() if tree is not None else ()
        if not sel:
            self._log("先在按键列表里选中一行，再点「应用到选中」。", "warn")
            return
        st = self._kstep_from_editor()
        if st is None:
            return
        i = int(sel[0])
        k = self._current_keys()
        if 0 <= i < len(k["steps"]):
            k["steps"][i] = st
            self._kafter(select=i)

    def _kdel(self):
        tree = getattr(self, "keys_tree", None)
        sel = tree.selection() if tree is not None else ()
        if not sel:
            return
        i = int(sel[0])
        k = self._current_keys()
        if 0 <= i < len(k["steps"]):
            k["steps"].pop(i)
            self._kafter(select=min(i, max(0, len(k["steps"]) - 1)))

    def _kmove(self, delta):
        tree = getattr(self, "keys_tree", None)
        sel = tree.selection() if tree is not None else ()
        if not sel:
            return
        i = int(sel[0])
        k = self._current_keys()
        j = i + delta
        if 0 <= i < len(k["steps"]) and 0 <= j < len(k["steps"]):
            k["steps"][i], k["steps"][j] = k["steps"][j], k["steps"][i]
            self._kafter(select=j)

    def _kafter(self, select=None):
        self._apply_form()
        k = self._current_keys()
        if k is None:
            return
        self._loading = True
        try:
            self._fill_keys_tree(k["steps"])
            if select is not None and 0 <= select < len(k["steps"]):
                self.keys_tree.selection_set(str(select))
                self._load_keditor(k["steps"][select])
        finally:
            self._loading = False

    def _test_key_steps(self):
        k = self._current_keys()
        steps = (k or {}).get("steps") or []
        if not steps:
            self._log("还没有键盘步骤，先填写组合键并点「＋ 添加步骤」。", "warn")
            return
        total = len(steps)
        if not messagebox.askyesno(
                "试跑键盘序列",
                "将按顺序向当前前台窗口发送 %d 步真实按键。\n请先确认焦点在目标窗口。继续？" % total,
                parent=self.root):
            return
        self._apply_form()
        seq = getattr(self, "_key_seq", None)
        if seq is not None and seq.is_alive():
            self._log("上一段键盘序列仍在执行。", "warn")
            return
        cfg = self._current_keys()
        seq = KeySequence(self, self.rules[self.current].get("id"), cfg)
        self._key_seq = seq
        seq.start()

    def _pick_point_add(self):
        pt = self._pick_point()
        if not pt:
            return
        rx, ry = pt
        if self.v_crel.get() and self.current is not None:
            r = self.rules[self.current]
            if r.get("capture") == "window":
                o = client_origin(int((r.get("window") or {}).get("hwnd") or 0))
                if o:
                    rx, ry = pt[0] - o[0], pt[1] - o[1]
                    self._log("拾取点 (%d,%d) 已换算为窗口客户区坐标 (%d,%d)。" % (
                        pt[0], pt[1], rx, ry))
                else:
                    self._log("目标窗口不存在，本步骤按绝对坐标保存。", "warn")
            else:
                self._log("当前规则不是「指定窗口」抓取，相对坐标无意义；请先切换抓取方式。", "warn")
        self.v_sx.set(str(rx))
        self.v_sy.set(str(ry))
        self._add_step()

    def _test_keys(self):
        combo = self.v_kcombo.get().strip()
        if not combo:
            self._log("还没有填写组合键，例如 ctrl+shift+s。", "warn")
            return
        try:
            vks = validate_key_combo(combo)
        except Exception as e:
            self._log("组合键无效：%s" % e, "err")
            return
        if not messagebox.askyesno(
                "发送测试按键",
                "将向当前前台窗口发送真实按键：%s\n请先点一下目标窗口，再回来点“是”。继续？" % combo,
                parent=self.root):
            return
        try:
            ok = send_keys(combo)
        except Exception as e:
            self._log("发送按键失败：%s" % e, "err")
            return
        self._log("⌨ 已发送 %s（%d 个键）。" % (combo, len(vks)) if ok else
                  "⌨ 按键发送被中止。", "ok" if ok else "warn")

    def _test_sequence(self):
        c = self._current_click()
        if c is None:
            return
        steps = c.get("steps") or []
        if not steps:
            self._log("还没有点击步骤。", "warn")
            return
        total = sum(int(s.get("times", 1)) for s in steps) * max(1, int(c.get("loop", 1)))
        if not messagebox.askyesno(
                "试跑点击方案",
                "将执行当前方案「%s」：%d 个步骤（共约 %d 次点击）。\n"
                "开始前请确认目标位置安全。继续？" % (c.get("name", ""), len(steps), total),
                parent=self.root):
            return
        self._apply_form()
        rule = self.rules[self.current]
        plan = self._current_click()
        if plan is None or not plan.get("steps"):
            return
        with self._click_lock:
            seq = getattr(self, "_click_seq", None)
            if seq is not None and seq.is_alive():
                self._log("上一段点击序列仍在执行。", "warn")
                return
            hwnd = int((rule.get("window") or {}).get("hwnd") or 0)
            if rule.get("capture") != "window":
                hwnd = 0
            seq = ClickSequence(self, rule.get("id"), [plan], False, hwnd)
            self._click_seq = seq
            self._active_click_token = seq.token
            self._active_click_points = self._click_points_of(rule)
            seq.start()

    # ---------------- 屏幕框选 / 坐标拾取 ----------------
    def _overlay(self, alpha, cursor, hint):
        vx, vy, vw, vh = virtual_rect()
        top = tk.Toplevel(self.root)
        top.overrideredirect(True)
        top.geometry("%dx%d+%d+%d" % (vw, vh, vx, vy))
        top.attributes("-topmost", True)
        top.attributes("-alpha", alpha)
        top.configure(bg="black")
        cv = tk.Canvas(top, bg="black", highlightthickness=0, cursor=cursor)
        cv.pack(fill="both", expand=True)
        cv.create_text(vw // 2, 36, text=hint, fill="#7dffb0",
                       font=("Microsoft YaHei UI", 15, "bold"))
        # 必须等窗口真正可见后再 grab_set，否则 TclError: grab failed: window not viewable
        try:
            top.update_idletasks()
            top.deiconify()
            top.lift()
            top.wait_visibility()
        except Exception:
            pass
        try:
            top.grab_set()
        except Exception:
            pass  # 抓取失败也允许继续，只是鼠标可能点到其他窗口
        try:
            top.focus_force()
        except Exception:
            pass
        return top, cv, (vx, vy, vw, vh)

    def _pick_rect_raw(self, hint="按住左键拖动框选区域 · Esc 取消", alpha=0.30):
        """通用框选：返回绝对屏幕矩形 (x, y, w, h) 或 None。"""
        try:
            top, cv, (vx, vy, vw, vh) = self._overlay(alpha, "crosshair", hint)
        except Exception as e:
            self._log("无法打开框选层：%s" % e, "err")
            return None
        st = {"x0": None, "y0": None, "rect": None, "item": None, "txt": None}

        def press(e):
            st["x0"], st["y0"] = e.x, e.y
            if st["item"]:
                cv.delete(st["item"])
            st["item"] = cv.create_rectangle(e.x, e.y, e.x, e.y,
                                             outline="#00ff88", width=3)
            if st["txt"]:
                cv.delete(st["txt"])
            st["txt"] = cv.create_text(e.x + 10, e.y + 10, anchor="nw", text="0 × 0",
                                       fill="#00ff88", font=("Consolas", 13, "bold"))

        def drag(e):
            if st["x0"] is None:
                return
            x0, y0 = st["x0"], st["y0"]
            cv.coords(st["item"], x0, y0, e.x, e.y)
            cv.coords(st["txt"], min(x0, e.x) + 10, min(y0, e.y) + 10)
            cv.itemconfigure(st["txt"], text="%d × %d" % (abs(e.x - x0), abs(e.y - y0)))

        def release(e):
            if st["x0"] is None:
                return
            x0, y0 = st["x0"], st["y0"]
            left, top_ = min(x0, e.x), min(y0, e.y)
            w, h = abs(e.x - x0), abs(e.y - y0)
            st["rect"] = (vx + left, vy + top_, w, h) if w >= 2 and h >= 2 else None
            try:
                top.destroy()
            except Exception:
                pass

        cv.bind("<ButtonPress-1>", press)
        cv.bind("<B1-Motion>", drag)
        cv.bind("<ButtonRelease-1>", release)
        top.bind("<Escape>", lambda e: top.destroy())
        self.root.wait_window(top)
        return st["rect"]

    def _pick_rect(self):
        rect = self._pick_rect_raw()
        if rect:
            x, y, w, h = rect
            self._apply_picked_rect(x, y, w, h)
            self._apply_form()
            self._log("已设定监测区域：%d,%d  %d×%d" % (x, y, w, h))
            self.engine.set_baseline(self.rules[self.current]["id"])
        else:
            self._log("已取消框选。")

    def _pick_popup_rect(self):
        rect = self._pick_rect_raw("拖动框选弹窗显示区域 · Esc 取消")
        if not rect:
            self._log("已取消弹窗框选。")
            return
        x, y, w, h = rect
        self._loading = True
        try:
            self.v_pop_area.set(_combo_label(POPUP_AREA_OPTS, "custom"))
            self.v_px.set(str(x))
            self.v_py.set(str(y))
            self.v_pw.set(str(w))
            self.v_ph.set(str(h))
        finally:
            self._loading = False
        self._toggle_pop_area()
        self._apply_form()
        self._log("已设定弹窗区域：%d,%d  %d×%d（覆盖范围已切到「自定义区域」）" % (x, y, w, h))

    def _preview_popup(self):
        if self.current is None:
            return
        self._apply_form()
        rule = self.rules[self.current]
        p = rule["actions"]["popup"]
        if not p.get("enabled"):
            self._log("弹窗未启用，先勾选「启用」再预览。", "warn")
            return
        rect = popup_rect_for(rule)
        self._log("预览弹窗：区域 %d,%d  %d×%d" % rect)
        self.popups.show(rule, 0.0, 0.0, rect=rect)

    def _toggle_pop_area(self):
        try:
            custom = _combo_key(self.v_pop_area, POPUP_AREA_OPTS, "screen") == "custom"
            state = "normal" if custom else "disabled"
            for e in getattr(self, "_pop_entries", []):
                e.configure(state=state)
        except Exception:
            pass

    def _pick_point(self):
        try:
            top, cv, (vx, vy, vw, vh) = self._overlay(
                0.12, "crosshair", "移动鼠标到目标位置后单击拾取 · Esc 取消")
        except Exception as e:
            self._log("无法打开拾取层：%s" % e, "err")
            return
        hline = cv.create_line(0, 0, vw, 0, fill="#00ff88", dash=(6, 4))
        vline = cv.create_line(0, 0, 0, vh, fill="#00ff88", dash=(6, 4))
        label = cv.create_text(0, 0, anchor="nw", text="", fill="#00ff88",
                               font=("Consolas", 13, "bold"))
        got = {"pt": None}

        def motion(e):
            cv.coords(hline, 0, e.y, vw, e.y)
            cv.coords(vline, e.x, 0, e.x, vh)
            tx, ty = e.x + 16, e.y + 16
            if tx > vw - 220:
                tx = e.x - 220
            if ty > vh - 40:
                ty = e.y - 40
            cv.coords(label, tx, ty)
            cv.itemconfigure(label, text="X=%d  Y=%d" % (vx + e.x, vy + e.y))

        def click(e):
            got["pt"] = (vx + e.x, vy + e.y)
            try:
                top.destroy()
            except Exception:
                pass

        cv.bind("<Motion>", motion)
        cv.bind("<ButtonPress-1>", click)
        top.bind("<Escape>", lambda e: top.destroy())
        self.root.wait_window(top)
        if got["pt"]:
            x, y = got["pt"]
            self._log("已拾取点击坐标：(%d, %d)" % (x, y))
            return (x, y)
        self._log("已取消坐标拾取。")
        return None

    def _choose_color(self):
        cur = self.v_pop_color.get() or "#ff1f1f"
        try:
            rgb, hexv = colorchooser.askcolor(color=cur, title="选择弹窗颜色",
                                              parent=self.root)
        except Exception:
            return
        if hexv:
            self.v_pop_color.set(hexv)
            self.sw_color.configure(bg=hexv)

    def _pick_shot_dir(self):
        cur = screenshot_dir({"dir": self.v_shot_dir.get().strip()})
        init = str(cur) if cur.exists() else str(app_dir())
        p = filedialog.askdirectory(title="选择截图保存文件夹", parent=self.root,
                                    initialdir=init, mustexist=False)
        if not p:
            return
        self.v_shot_dir.set(os.path.normpath(p))
        self.v_shot.set(True)
        self._log("触发截图将保存到：%s" % os.path.normpath(p))

    def _open_shot_dir(self):
        folder = screenshot_dir({"dir": self.v_shot_dir.get().strip()})
        try:
            folder.mkdir(parents=True, exist_ok=True)
            os.startfile(str(folder))
        except Exception as e:
            self._log("打开截图文件夹失败：%s" % e, "err")

    def _pick_wav(self):
        p = filedialog.askopenfilename(
            title="选择 WAV 文件", parent=self.root,
            filetypes=[("WAV 音频", "*.wav"), ("所有文件", "*.*")])
        if not p:
            return
        self._loading = True
        try:
            self.v_snd_kind.set(_combo_label(SOUND_OPTS, "wav"))
        finally:
            self._loading = False
        self.rules[self.current]["actions"]["sound"]["wav"] = p
        self.lbl_wav.configure(text=p)
        self._apply_form()
        self._log("提示音已设为：%s" % p)

    def _refresh_preview(self):
        if self.current is None:
            return
        rid = self.rules[self.current]["id"]
        self.engine.sync(self.rules)
        self.engine.request_sample(rid)
        self._log("已请求刷新预览（单次采样）。")

    def _capture_baseline(self):
        if self.current is None:
            return
        rid = self.rules[self.current]["id"]
        self.engine.sync(self.rules)
        self.engine.set_baseline(rid)
        self.engine.request_sample(rid)
        self._log("已把当前画面设为「%s」的基准。" % self.rules[self.current]["name"])

    # ---------------- 热键 / 日志 ----------------
    def _start_hotkeys(self):
        mapping = {1: (0, _VK["F9"]), 2: (0, _VK["F12"])}
        self.hotkeys = HotkeyThread(mapping, lambda hid: self.events.put({"kind": "hotkey", "id": hid}))
        self.hotkeys.start()
        self._after(300, self._check_hotkeys)

    def _check_hotkeys(self):
        if self.hotkeys:
            names = {1: "F9", 2: "F12"}
            if self.hotkeys.fallbacks:
                for hid in self.hotkeys.fallbacks:
                    self._log("%s 被其他程序占用，已改用 Ctrl+Alt+%s。" % (
                        names.get(hid, hid), names.get(hid, hid)), "warn")
                self.hotkeys.fallbacks = []
            if self.hotkeys.failed:
                self._log("热键注册失败（可能被其他程序占用）：%s；界面按钮仍可使用。" % (
                    self.hotkeys.failed,), "warn")
                self.hotkeys.failed = []
        self._after(1000, self._check_hotkeys)

    def _on_hotkey(self, hid):
        if hid == 1:
            self._toggle_monitor()
        elif hid == 2:
            self._emergency_stop()

    def _log(self, msg, tag=None):
        log_to_file((("[%s] " % tag) if tag else "") + str(msg))
        ts = time.strftime("%H:%M:%S")
        self.log_text.configure(state="normal")
        self.log_text.insert("end", "[%s] %s\n" % (ts, msg), tag or ())
        lines = int(self.log_text.index("end-1c").split(".")[0])
        if lines > 600:
            self.log_text.delete("1.0", "%d.0" % (lines - 500))
        self.log_text.configure(state="disabled")
        self.log_text.see("end")

    def _test_sound(self):
        if self.current is None:
            return
        self._apply_form()
        self._log("试听提示音…")
        self._play_sound(self.rules[self.current]["actions"]["sound"])

    def _open_log(self):
        try:
            p = log_path()
            if not p.exists():
                log_to_file("日志文件已创建")
            os.startfile(str(p))
        except Exception as e:
            self._log("无法打开日志文件：%s" % e, "err")

    def _help(self):
        messagebox.showinfo("使用帮助", (
            "① 点「＋ 新增规则」，再点「框选屏幕区域…」在屏幕上拖出要监测的方块。\n"
            "② 选好对比模式和阈值，点「立即试运行一次」把弹窗/声音/点击调顺手。\n"
            "③ 点「▶ 开始监控」。以开始那一刻的画面为基准，之后出现差异就会触发。\n"
            "④ 「触发动作」页里勾选提醒方式；自动点击可添加多个步骤，按顺序执行。\n\n"
            "小技巧\n"
            "· 阈值调低更灵敏，调高更抗噪；平均色差模式下一般 6~15 比较合适。\n"
            "· 怕误报：把「变化持续未恢复」设为 1~5 分钟，画面短暂闪一下就不会告警。\n"
            "· 只看某个位置是否变色：区域拉到 1×1 即可。\n"
            "· 弹窗默认「点击穿透」，所以既能提醒你，也不会挡住自动点击。\n"
            "· 冷却时间用来防止连续触发；「持续告警重复」可让异常一直存在时定时再提醒。\n"
            "· 多步点击：可以建多个具名「方案」，勾选的方案按列表从上到下依次执行；\n"
            "  每个方案里「＋ 添加步骤」逐个添加，「拾取坐标并添加」最快；每步可设点击次数和「后等待」。\n"
            "· 键盘动作支持多步：单键写 f / f5 / enter，组合键写 ctrl+shift+s；每步可设后等待。\n"
            "· 「触发后延迟」只影响点击开始时间；弹窗/声音会立即出现。\n"
            "· 停止点击 / 暂停监控 / F12 都能中止点击序列并停止提示音。\n"
            "· F9 开始/暂停，F12 紧急停止（暂停 + 关弹窗 + 停声音 + 停点击 + 5 秒禁点）。\n"
            "· 点窗口 X 会缩到托盘继续监控；要彻底退出请右键托盘图标 → 退出。\n"
            "· 「触发动作」里还能发键盘组合键（如 ctrl+s）、弹 Windows 通知。\n"
            "· 「触发截图」可以在每次告警时把监测区域保存成 PNG，目录可自定义（留空=程序目录\\screenshots）。\n"
            "· 工具栏「演练模式」只检测和记录，不弹窗/不发声/不点击/不发键。\n"
            "· 「监控计划」页可给当前规则单独设计划；支持日期例外（节假日暂停或强制监控）。\n"
            "· 「触发历史」页保留最近 200 次触发，可清空；可合并多条规则的弹窗。\n"
            "· 「选择窗口」后可在点击设置里勾选「坐标相对目标窗口客户区」，窗口移动也能点对位置；\n"
            "  窗口关闭后再打开，会按标题+类名自动重绑。\n"
            "· 配置自动保存在同目录 config.json。"
        ), parent=self.root)

    # ---------------- 托盘 / 窗口 ----------------
    def _on_window_close(self):
        """点窗口右上角 X：缩到托盘继续跑；托盘不可用时直接退出。"""
        if getattr(self, "tray_ok", False):
            self.hide_to_tray()
        else:
            self.quit_app()

    def hide_to_tray(self):
        try:
            self.root.withdraw()
        except Exception:
            pass
        self._log("窗口已缩到托盘，监控继续在后台运行。双击托盘图标恢复；右键 → 退出 才会彻底关闭。")
        if not self._tray_hint_shown and getattr(self, "tray", None):
            self._tray_hint_shown = True
            self.tray.show_balloon(
                "Pixel Watch 仍在运行",
                "窗口已缩到托盘，监控继续。双击托盘图标恢复，右键可暂停或退出。")

    def start_minimized(self):
        """开机自启时直接进托盘，不弹主窗口。"""
        try:
            self.root.withdraw()
        except Exception:
            pass
        self._log("已开机自启，窗口缩在托盘后台运行。双击托盘图标打开界面。")

    def show_window(self):
        try:
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()
            if getattr(self, "notebook", None):
                self.root.update_idletasks()
        except Exception:
            pass

    def _on_tray(self, cmd):
        if cmd == "show":
            self.show_window()
        elif cmd == "toggle":
            self._toggle_monitor()
        elif cmd == "quit":
            self.quit_app()

    def on_close(self):
        """兼容旧调用：直接彻底退出。"""
        self.quit_app()

    def quit_app(self):
        self._closing = True
        for jid in (self._apply_job, self._save_job):
            if jid:
                try:
                    self.root.after_cancel(jid)
                except Exception:
                    pass
        for jid in list(self._after_jobs):
            try:
                self.root.after_cancel(jid)
            except Exception:
                pass
        self._after_jobs.clear()
        try:
            self._stop_click_sequence()
            self._stop_sound()
            if self.hotkeys:
                self.hotkeys.stop()
            self.engine.stop()
            self.popups.close_all()
            if getattr(self, "tray", None):
                self.tray.stop()
            self._save_config()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass


# ----------------------------------------------------------------------------
# H. 自检 / 入口
# ----------------------------------------------------------------------------

def selftest():
    set_dpi_aware()
    print("virtual rect:", virtual_rect())
    g = ScreenGrab()
    try:
        x, y, w, h = 0, 0, 160, 100
        a = g.grab(x, y, w, h)
        time.sleep(0.2)
        b = g.grab(x, y, w, h)
        print("grab len:", len(a), "expected:", w * h * 4)
        assert len(a) == w * h * 4
        print("distinct byte values in sample:", len(set(a[:8000])))
        md, ratio, rgb = compute_diff(b, a, w, h, 16)
        print("diff vs previous frame: mean=%.3f ratio=%.4f rgb=%s" % (md, ratio, rgb))
        data, tw, th = make_thumb(b, w, h)
        assert data and tw > 0 and th > 0
        print("thumb:", tw, "x", th)
        tmp = Path(tempfile.gettempdir()) / "pixel_watch_selftest.ppm"
        tmp.write_bytes(b"P6\n%d %d\n255\n" % (tw, th) + data)
        print("thumb written:", tmp)
        selfdiff, selfratio, _ = compute_diff(buf := g.grab(x, y, w, h), buf, w, h, 16)
        assert abs(selfdiff) < 1e-6 and abs(selfratio) < 1e-6
        print("identical-frame diff:", selfdiff, selfratio, "(should be 0/0)")
    finally:
        g.close()

    p = Path(tempfile.gettempdir()) / "pixel_watch_cfg_test.json"
    cfg = default_config()
    cfg["rules"][0]["name"] = "测试中文规则"
    save_config(p, cfg)
    back = load_config(p)
    assert back["rules"][0]["name"] == "测试中文规则"
    assert back["rules"][0]["actions"]["popup"]["color"] == "#ff1f1f"
    print("config roundtrip: OK")
    p.unlink(missing_ok=True)
    print("SELFTEST OK")


MUTEX_NAME = "Local\\PixelWatch_SingleInstance_7F3A"


def _ensure_single_instance():
    """已有实例在跑时，把它的窗口唤出来并返回 False。"""
    try:
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        user32.FindWindowW.restype = ctypes.c_void_p
        user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        ctypes.set_last_error(0)
        handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
        if not handle:
            return True
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            hwnd = user32.FindWindowW(TrayIcon.CLASS_NAME, None)
            if hwnd:
                user32.PostMessageW(hwnd, WM_SHOW_EXISTING, 0, 0)
            else:
                _fatal_dialog("Pixel Watch 已经在运行了。\n请查看桌面右下角的系统托盘图标。")
            return False
        return True
    except Exception:
        return True


def main():
    set_dpi_aware()
    args = [a for a in sys.argv[1:]]
    if "--selftest" in args:
        selftest()
        return 0
    if "--smoke" not in args and not _ensure_single_instance():
        return 0

    def _excepthook(t, v, tb):
        log_to_file("未捕获异常：" + "".join(traceback.format_exception(t, v, tb)))
        try:
            _fatal_dialog("程序发生异常：%s。详情见 pixel_watch.log" % v)
        except Exception:
            pass

    sys.excepthook = _excepthook
    threading.excepthook = lambda a: log_to_file(
        "线程异常：" + "".join(traceback.format_exception(
            a.exc_type, a.exc_value, a.exc_traceback)))

    cfg_path = app_dir() / CONFIG_NAME
    if "--config" in args:
        try:
            cfg_path = Path(args[args.index("--config") + 1]).resolve()
        except Exception:
            pass

    root = tk.Tk()
    app = App(root, cfg_path)
    app._bind_form()
    if "--minimized" in args and getattr(app, "tray_ok", False):
        root.after(300, app.start_minimized)
    if "--smoke" in args:
        root.after(2500, app.on_close)
    try:
        root.mainloop()
    except KeyboardInterrupt:
        app.on_close()
    return 0


def _fatal_dialog(msg):
    try:
        ctypes.windll.user32.MessageBoxW(
            None, str(msg), "Pixel Watch 启动失败", 0x00000010)
    except Exception:
        pass


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:
        _fatal_dialog("程序启动失败：\n\n" + traceback.format_exc())
        raise
