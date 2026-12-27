"""Windows上の貼り付け先と、その入力フォーカスを追跡する。"""
from __future__ import annotations

import ctypes
import os
import sys
from ctypes import wintypes as w
from dataclasses import dataclass
from functools import cache


EVENT_SYSTEM_FOREGROUND = 0x0003
EVENT_OBJECT_FOCUS = 0x8005
WINEVENT_OUTOFCONTEXT = 0
GA_ROOT = 2
GA_ROOTOWNER = 3
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x80
DWMWA_CLOAKED = 14
SW_RESTORE = 9
GUI_MENU_FLAGS = 0x1C
MODIFIER_KEYS = (0x10, 0x11, 0x12, 0x5B, 0x5C)
VK_CONTROL = 0x11
VK_V = 0x56
KEYEVENTF_KEYUP = 0x0002
INPUT_KEYBOARD = 1

_SHELL_CLASSES = frozenset({
    "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "NotifyIconOverflowWindow",
    "TopLevelWindowForOverflowXamlIsland", "Progman", "WorkerW",
    "EdgeUiInputWndClass", "Windows.UI.Core.CoreWindow", "ForegroundStaging",
    "XamlExplorerHostIslandWindow", "MultitaskingViewFrame", "TaskSwitcherWnd",
})
_WIN_EVENT_PROC = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)(
    None, w.HANDLE, w.DWORD, w.HWND, w.LONG, w.LONG, w.DWORD, w.DWORD,
)


class _GuiThreadInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", w.DWORD), ("flags", w.DWORD), ("hwndActive", w.HWND),
        ("hwndFocus", w.HWND), ("hwndCapture", w.HWND), ("hwndMenuOwner", w.HWND),
        ("hwndMoveSize", w.HWND), ("hwndCaret", w.HWND), ("rcCaret", w.RECT),
    ]


class _KeyboardInput(ctypes.Structure):
    _fields_ = [
        ("wVk", w.WORD), ("wScan", w.WORD), ("dwFlags", w.DWORD),
        ("time", w.DWORD), ("dwExtraInfo", ctypes.c_size_t),
    ]


class _MouseInput(ctypes.Structure):
    _fields_ = [
        ("dx", w.LONG), ("dy", w.LONG), ("mouseData", w.DWORD),
        ("dwFlags", w.DWORD), ("time", w.DWORD), ("dwExtraInfo", ctypes.c_size_t),
    ]


class _HardwareInput(ctypes.Structure):
    _fields_ = [("uMsg", w.DWORD), ("wParamL", w.WORD), ("wParamH", w.WORD)]


class _InputData(ctypes.Union):
    _fields_ = [("ki", _KeyboardInput), ("mi", _MouseInput), ("hi", _HardwareInput)]


class _Input(ctypes.Structure):
    _fields_ = [("type", w.DWORD), ("data", _InputData)]


@cache
def _user32():
    api = ctypes.WinDLL("user32", use_last_error=True)
    signatures = {
        "SetWinEventHook": (w.HANDLE, w.DWORD, w.DWORD, w.HMODULE, _WIN_EVENT_PROC, w.DWORD, w.DWORD, w.DWORD),
        "UnhookWinEvent": (w.BOOL, w.HANDLE),
        "GetForegroundWindow": (w.HWND,),
        "SetForegroundWindow": (w.BOOL, w.HWND),
        "GetWindowThreadProcessId": (w.DWORD, w.HWND, ctypes.POINTER(w.DWORD)),
        "GetGUIThreadInfo": (w.BOOL, w.DWORD, ctypes.POINTER(_GuiThreadInfo)),
        "GetClassNameW": (ctypes.c_int, w.HWND, w.LPWSTR, ctypes.c_int),
        "GetWindowTextW": (ctypes.c_int, w.HWND, w.LPWSTR, ctypes.c_int),
        "GetWindowTextLengthW": (ctypes.c_int, w.HWND),
        "GetWindowLongW": (w.LONG, w.HWND, ctypes.c_int),
        "GetAncestor": (w.HWND, w.HWND, w.UINT),
        "IsWindow": (w.BOOL, w.HWND),
        "IsWindowVisible": (w.BOOL, w.HWND),
        "IsWindowEnabled": (w.BOOL, w.HWND),
        "IsChild": (w.BOOL, w.HWND, w.HWND),
        "IsIconic": (w.BOOL, w.HWND),
        "ShowWindowAsync": (w.BOOL, w.HWND, ctypes.c_int),
        "AttachThreadInput": (w.BOOL, w.DWORD, w.DWORD, w.BOOL),
        "SetFocus": (w.HWND, w.HWND),
        "GetAsyncKeyState": (w.SHORT, ctypes.c_int),
        "GetClipboardSequenceNumber": (w.DWORD,),
        "GetOpenClipboardWindow": (w.HWND,),
        "SendInput": (w.UINT, w.UINT, ctypes.POINTER(_Input), ctypes.c_int),
    }
    for name, (restype, *argtypes) in signatures.items():
        function = getattr(api, name)
        function.restype = restype
        function.argtypes = argtypes
    return api


@cache
def _dwm_get_window_attribute():
    function = ctypes.WinDLL("dwmapi").DwmGetWindowAttribute
    function.restype = w.LONG
    function.argtypes = [w.HWND, w.DWORD, ctypes.c_void_p, w.DWORD]
    return function


def _is_cloaked(hwnd: int) -> bool:
    cloaked = w.DWORD()
    result = _dwm_get_window_attribute()(hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
    return result == 0 and bool(cloaked.value)


def window_class(hwnd: int) -> str:
    if not hwnd:
        return ""
    buffer = ctypes.create_unicode_buffer(256)
    _user32().GetClassNameW(hwnd, buffer, len(buffer))
    return buffer.value


def window_title(hwnd: int) -> str:
    if not hwnd:
        return ""
    api = _user32()
    length = api.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buffer = ctypes.create_unicode_buffer(length + 1)
    api.GetWindowTextW(hwnd, buffer, len(buffer))
    return buffer.value


def _thread_and_pid(hwnd: int) -> tuple[int, int]:
    pid = w.DWORD()
    thread = _user32().GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(thread), pid.value


def _eligible_window(hwnd: int) -> bool:
    api = _user32()
    return bool(
        hwnd
        and api.IsWindow(hwnd)
        and api.IsWindowVisible(hwnd)
        and api.GetAncestor(hwnd, GA_ROOT) == hwnd
        and window_class(hwnd) not in _SHELL_CLASSES
        and not api.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW
        and not _is_cloaked(hwnd)
    )


@dataclass(frozen=True)
class PasteTarget:
    hwnd: int
    pid: int
    focus_hwnd: int = 0
    focus_thread: int = 0


def _target_for_window(hwnd: int, own_pid: int) -> PasteTarget | None:
    if not _eligible_window(hwnd):
        return None
    _, foreground_pid = _thread_and_pid(hwnd)
    if not foreground_pid or foreground_pid == own_pid:
        return None
    owner = int(_user32().GetAncestor(hwnd, GA_ROOTOWNER) or 0)
    if owner != hwnd and not _eligible_window(owner):
        return None
    _, owner_pid = _thread_and_pid(owner)
    if not owner_pid or owner_pid == own_pid:
        return None
    return PasteTarget(owner, owner_pid)


def _gui_info(hwnd: int) -> _GuiThreadInfo:
    info = _GuiThreadInfo()
    info.cbSize = ctypes.sizeof(info)
    thread, _ = _thread_and_pid(hwnd)
    if thread and _user32().GetGUIThreadInfo(thread, ctypes.byref(info)):
        return info
    return _GuiThreadInfo()


def foreground_window() -> int:
    return int(_user32().GetForegroundWindow() or 0)


def _focused_target(target: PasteTarget, window: int) -> PasteTarget:
    focus = int(_gui_info(window).hwndFocus or 0)
    if focus and _user32().IsChild(target.hwnd, focus):
        thread, _ = _thread_and_pid(focus)
        if thread:
            return PasteTarget(target.hwnd, target.pid, focus, thread)
    return target


class ForegroundTracker:
    """除外対象を飛ばし、直前のアプリとその入力欄を保持する。"""

    def __init__(self) -> None:
        self.last_target: PasteTarget | None = None
        self._current_fg = 0
        self._own_pid = os.getpid()
        self._foreground_hook = 0
        self._focus_hook = 0
        if sys.platform == "win32":
            self._proc = _WIN_EVENT_PROC(self._on_event)
            self._foreground_hook = _user32().SetWinEventHook(
                EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_FOREGROUND,
                None, self._proc, 0, 0, WINEVENT_OUTOFCONTEXT,
            )
            self._focus_hook = _user32().SetWinEventHook(
                EVENT_OBJECT_FOCUS, EVENT_OBJECT_FOCUS,
                None, self._proc, 0, 0, WINEVENT_OUTOFCONTEXT,
            )
            self._record_foreground(foreground_window())

    def _on_event(self, hook, event, hwnd, id_object, id_child, thread, time_ms) -> None:  # noqa: N803
        if event == EVENT_OBJECT_FOCUS:
            self._record_focus(int(hwnd or 0))
        else:
            self._record_foreground(int(hwnd or 0))

    def _record_focus(self, event_window: int) -> None:
        target = self.last_target
        if not event_window or target is None or self._current_fg != foreground_window():
            return
        if _user32().GetAncestor(event_window, GA_ROOT) != self._current_fg:
            return
        # アドレス欄など、前面窓が変わらない操作で選ばれた入力欄も記録する。
        self.last_target = _focused_target(target, self._current_fg)

    def _record_foreground(self, window: int) -> None:
        if not window or window == self._current_fg:
            return
        if self._current_fg:
            previous = _target_for_window(self._current_fg, self._own_pid)
            if previous is not None:
                recorded = self.last_target
                # 非アクティブ化で別のコントロールに戻ることがある。
                # 前面だった間に観測した子を優先する。
                if recorded is None or (recorded.hwnd, recorded.pid) != (previous.hwnd, previous.pid) or not recorded.focus_hwnd:
                    focused = _focused_target(previous, self._current_fg)
                    if focused.focus_hwnd:
                        self.last_target = focused

        current = _target_for_window(window, self._own_pid)
        if current is not None:
            self.last_target = _focused_target(current, window)
        self._current_fg = window

    def stop(self) -> None:
        for hook in (self._focus_hook, self._foreground_hook):
            if hook:
                _user32().UnhookWinEvent(hook)
        self._focus_hook = 0
        self._foreground_hook = 0


def target_is_valid(target: PasteTarget) -> bool:
    return _eligible_window(target.hwnd) and _thread_and_pid(target.hwnd)[1] == target.pid


def target_is_foreground(target: PasteTarget, foreground: int) -> bool:
    if not foreground or not target_is_valid(target):
        return False
    return foreground == target.hwnd or (
        _eligible_window(foreground)
        and _thread_and_pid(foreground)[1] == target.pid
        and _user32().GetAncestor(foreground, GA_ROOTOWNER) == target.hwnd
    )


def activate_window(target: PasteTarget) -> bool:
    """Coppyのボタン操作の直後に、対象の前面化を要求する。"""
    if not target_is_valid(target):
        return False
    api = _user32()
    if api.IsIconic(target.hwnd):
        api.ShowWindowAsync(target.hwnd, SW_RESTORE)
    return bool(api.SetForegroundWindow(target.hwnd))


def current_focus_and_menu(foreground: int) -> tuple[int, bool]:
    info = _gui_info(foreground)
    return int(info.hwndFocus or 0), bool(info.flags & GUI_MENU_FLAGS)


def focus_belongs_to_window(foreground: int, focus: int) -> bool:
    return bool(focus and (focus == foreground or _user32().IsChild(foreground, focus)))


def focus_is_ready(target: PasteTarget, foreground: int, focus: int) -> bool:
    if target.focus_hwnd:
        return (
            focus == target.focus_hwnd
            and bool(_user32().IsChild(foreground, focus))
            and _thread_and_pid(focus)[0] == target.focus_thread
        )
    return focus_belongs_to_window(foreground, focus)


def restore_child_focus(target: PasteTarget, foreground: int) -> None:
    """前面窓の子に限り、記録した入力フォーカスに戻す。"""
    api = _user32()
    child = target.focus_hwnd
    if not child or not api.IsChild(foreground, child):
        return
    if not api.IsWindowVisible(child) or not api.IsWindowEnabled(child):
        return
    thread, _ = _thread_and_pid(child)
    if thread != target.focus_thread or not thread or foreground_window() != foreground:
        return

    current_thread = int(ctypes.windll.kernel32.GetCurrentThreadId())
    needs_attachment = thread != current_thread
    if needs_attachment and not api.AttachThreadInput(current_thread, thread, True):
        return
    try:
        if foreground_window() == foreground:
            api.SetFocus(child)
    finally:
        if needs_attachment:
            api.AttachThreadInput(current_thread, thread, False)


def clipboard_sequence() -> int:
    return int(_user32().GetClipboardSequenceNumber())


def clipboard_has_open_window() -> bool:
    return bool(_user32().GetOpenClipboardWindow())


def modifier_keys_down() -> bool:
    api = _user32()
    return any(api.GetAsyncKeyState(key) & 0x8000 for key in MODIFIER_KEYS)


def _keyboard_input(key: int, flags: int = 0) -> _Input:
    return _Input(INPUT_KEYBOARD, _InputData(ki=_KeyboardInput(key, 0, flags, 0, 0)))


def send_paste() -> int:
    inputs = (_Input * 4)(
        _keyboard_input(VK_CONTROL),
        _keyboard_input(VK_V),
        _keyboard_input(VK_V, KEYEVENTF_KEYUP),
        _keyboard_input(VK_CONTROL, KEYEVENTF_KEYUP),
    )
    api = _user32()
    sent = int(api.SendInput(len(inputs), inputs, ctypes.sizeof(_Input)))
    if 0 < sent < len(inputs):
        # 部分送信で押下だけが届いたキーを離す。貼り付け操作自体は再試行しない。
        releases = inputs[2:] if sent == 2 else [inputs[3]]
        cleanup = (_Input * len(releases))(*releases)
        api.SendInput(len(cleanup), cleanup, ctypes.sizeof(_Input))
    return sent
