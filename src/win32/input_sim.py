"""底层键鼠模拟：``SendInput`` 粘贴与发送。

为什么不用 ``pyautogui`` / ``keyboard``
--------------------------------------
这两类库在 Electron（NTQQ 就是 Electron）与高 DPI / 多屏环境下坐标与扫描码
处理不稳定，而且它们的钩子会与其它常驻软件冲突。这里直接用
``user32.SendInput`` 提交标准 ``INPUT`` 数组，等价于真实硬件输入，可靠性最高。

三个必须处理的坑
----------------
1. **修饰键残留**：用户用 ``Alt+E`` 之类的快捷键呼出面板时，手指可能还没松开
   Alt / Shift。此时注入 ``Ctrl+V`` 会变成 ``Ctrl+Shift+V``（QQ 里等于"粘贴纯文本"，
   图片贴不进去）。因此粘贴前必须检测并显式释放残留修饰键。
2. **UIPI 拦截**：若目标进程（如以管理员身份运行的 QQ）完整性级别高于本进程，
   Windows 会静默丢弃注入的按键，``SendInput`` 返回 0 且 ``GetLastError`` 为 5。
   本模块把这种情况转成带中文提示的 :class:`SendInputBlockedError`。
3. **时序**：粘贴后必须等待 ``paste_to_send_delay_ms``（默认 220ms）让 NTQQ 把贴图
   渲染进输入框，再发 Enter，否则 Enter 会先于图片插入。

线程约束：本模块内部使用 ``time.sleep`` 做时序等待，**只能在后台线程/工作线程**
调用（UI 主线程调用会卡顿界面）。Stage 3 的面板会把发送动作放进 ``QThreadPool``。
"""

from __future__ import annotations

import ctypes
import os
import time
from ctypes import wintypes
from dataclasses import dataclass
from typing import Optional, Sequence

from . import clipboard

__all__ = [
    "FOCUS_RESTORE_DELAY_MS",
    "INPUT",
    "KEYBDINPUT",
    "MODIFIER_VKS",
    "PASTE_TO_SEND_DELAY_MS",
    "SendInputBlockedError",
    "SendInputError",
    "SendOutcome",
    "is_key_down",
    "key_down",
    "key_up",
    "press_key",
    "release_lingering_modifiers",
    "send_ctrl_v",
    "send_shortcut_key",
    "send_sticker_file",
    "verify_input_layout",
]

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #

INPUT_KEYBOARD = 1

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_SCANCODE = 0x0008

VK_TAB = 0x09
VK_RETURN = 0x0D
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12  # Alt
VK_ESCAPE = 0x1B
VK_SPACE = 0x20
VK_LWIN = 0x5B
VK_RWIN = 0x5C
VK_V = 0x56
VK_LSHIFT = 0xA0
VK_RSHIFT = 0xA1
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_LMENU = 0xA4
VK_RMENU = 0xA5

#: 可能在呼出面板时仍被按住的修饰键（含左右键与 Win 键）。
#: 值为 ``True`` 表示该键需要带 KEYEVENTF_EXTENDEDKEY 标志。
MODIFIER_VKS: tuple[tuple[int, bool], ...] = (
    (VK_LSHIFT, False),
    (VK_RSHIFT, False),
    (VK_LCONTROL, False),
    (VK_RCONTROL, True),
    (VK_LMENU, False),
    (VK_RMENU, True),
    (VK_LWIN, True),
    (VK_RWIN, True),
)

#: 焦点回切后等待目标窗口就绪的时间（规格书 §5.3.1 要求 60ms）。
FOCUS_RESTORE_DELAY_MS = 60

#: 粘贴后到发送前的默认等待（规格书默认 220ms，供 NTQQ 渲染贴图缩略图）。
PASTE_TO_SEND_DELAY_MS = 220

#: 同一组合键内按下/抬起之间的小间隔（毫秒）。Chromium/Electron 的输入队列
#: 在极端情况下会合并同一批事件，留 8ms 间隙最稳，同时几乎不影响"秒发"体感。
_KEY_EVENT_GAP_MS = 8.0


# --------------------------------------------------------------------------- #
# WIN32INPUT 结构体（x64 下 INPUT 必须是 40 字节，x86 下 28 字节）
# --------------------------------------------------------------------------- #


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", wintypes.WPARAM),  # ULONG_PTR：x64 下 8 字节
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", wintypes.WPARAM),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [
        ("ki", KEYBDINPUT),
        ("mi", MOUSEINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [
        ("type", wintypes.DWORD),
        ("u", _INPUTUNION),
    ]


_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
_user32.SendInput.restype = wintypes.UINT
_user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
_user32.GetAsyncKeyState.restype = ctypes.c_short


def verify_input_layout() -> None:
    """校验 ``INPUT`` 结构大小与当前进程位数匹配，防止 ctypes 定义写错导致按键错乱。"""
    expected = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
    actual = ctypes.sizeof(INPUT)
    if actual != expected:
        raise RuntimeError(f"INPUT 结构大小异常：期望 {expected} 字节，实际 {actual} 字节")


# --------------------------------------------------------------------------- #
# 异常
# --------------------------------------------------------------------------- #


class SendInputError(RuntimeError):
    """``SendInput`` 提交失败。``message`` 为可直接展示的中文。"""

    def __init__(self, message: str, winerror: Optional[int] = None) -> None:
        self.message = message
        self.winerror = winerror
        detail = f"{message}（Win32 错误码 {winerror}）" if winerror else message
        super().__init__(detail)


class SendInputBlockedError(SendInputError):
    """被 UIPI 拦截：目标窗口权限高于本进程，系统丢弃了注入按键。"""


# --------------------------------------------------------------------------- #
# 基础按键
# --------------------------------------------------------------------------- #


def _make_key_input(vk: int, flags: int) -> INPUT:
    event = INPUT(type=INPUT_KEYBOARD)
    event.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0)
    return event


def _send_inputs(events: Sequence[INPUT]) -> None:
    count = len(events)
    if count == 0:
        return
    array = (INPUT * count)(*events)
    sent = int(_user32.SendInput(count, array, ctypes.sizeof(INPUT)))
    if sent == count:
        return

    error = ctypes.get_last_error()
    if error == 5:  # ERROR_ACCESS_DENIED：UIPI 丢弃了输入
        raise SendInputBlockedError(
            "系统拦截了自动按键：目标程序权限高于本程序，请让两者以相同权限运行", error
        )
    raise SendInputError(f"发送模拟按键失败（{sent}/{count} 条被接受）", error)


def is_key_down(vk: int) -> bool:
    """物理键当前是否处于按下状态（``GetAsyncKeyState`` 高位标志）。"""
    return bool(int(_user32.GetAsyncKeyState(vk)) & 0x8000)


def key_down(vk: int, *, extended: bool = False) -> None:
    """按下单个虚拟键。"""
    flags = KEYEVENTF_EXTENDEDKEY if extended else 0
    _send_inputs([_make_key_input(vk, flags)])


def key_up(vk: int, *, extended: bool = False) -> None:
    """抬起单个虚拟键。"""
    flags = KEYEVENTF_KEYUP | (KEYEVENTF_EXTENDEDKEY if extended else 0)
    _send_inputs([_make_key_input(vk, flags)])


def press_key(vk: int, *, extended: bool = False, hold_ms: float = 0.0) -> None:
    """完整敲击一个键（按下 + 抬起）。"""
    key_down(vk, extended=extended)
    if hold_ms > 0:
        time.sleep(hold_ms / 1000.0)
    key_up(vk, extended=extended)


# --------------------------------------------------------------------------- #
# 修饰键残留清理（规格书 §5.3.3 关键防坑）
# --------------------------------------------------------------------------- #


def release_lingering_modifiers() -> list[int]:
    """**无条件**抬起 Shift / Ctrl / Alt / Win，返回其中检测到确实被按住的键（仅用于日志）。

    场景：用户按着 ``Alt`` 触发全局快捷键，此时注入 ``Ctrl+V`` 会被目标程序解释成
    ``Ctrl+Alt+V``（QQ 里等于"什么也没粘贴"）；按住 ``Shift`` 时则是
    ``Ctrl+Shift+V``（粘贴为纯文本，贴图变成一串文件名）。因此粘贴前必须先清空修饰键。

    为什么是"无条件抬起"而不是"检测到再抬起"：
    ``GetAsyncKeyState`` 在前台窗口属于**其它进程**时会返回 0（Windows 文档明确列出
    该情形），而呼出面板的瞬间前台窗口正是 QQ 进程 —— 检测结果因此不可信。
    对未按下的键发送一次 ``KEYEVENTF_KEYUP`` 完全无副作用：系统只记录一次 up 事件，
    用户稍后真正松开手指时再补一次 up 仍然平衡，不会出现"粘键"。
    所以策略是：尽力检测（供日志/诊断），但**始终**注入抬起批次。
    """
    detected = [vk for vk, _ in MODIFIER_VKS if is_key_down(vk)]

    events: list[INPUT] = []
    for vk, extended in MODIFIER_VKS:
        flags = KEYEVENTF_KEYUP | (KEYEVENTF_EXTENDEDKEY if extended else 0)
        events.append(_make_key_input(vk, flags))
    # 通用 VK_*（左右聚合键）也补一次抬起，覆盖"只识别聚合键"的老式输入法。
    for generic in (VK_SHIFT, VK_CONTROL, VK_MENU):
        events.append(_make_key_input(generic, KEYEVENTF_KEYUP))

    # 一次性提交，避免与用户真实输入交错产生半按状态。
    _send_inputs(events)
    return detected


# --------------------------------------------------------------------------- #
# 组合键：Ctrl+V / Enter / Ctrl+Enter
# --------------------------------------------------------------------------- #


def _send_combo(modifiers: Sequence[int], vk: int, *, extended_key: bool = False) -> None:
    """发送"修饰键 + 单键"的组合，事件之间留少量间隙以保证目标程序按顺序处理。"""
    gap = _KEY_EVENT_GAP_MS / 1000.0
    for modifier in modifiers:
        key_down(modifier)
        time.sleep(gap)
    key_down(vk, extended=extended_key)
    time.sleep(gap)
    key_up(vk, extended=extended_key)
    time.sleep(gap)
    for modifier in reversed(modifiers):
        key_up(modifier)
        time.sleep(gap)


def send_ctrl_v() -> list[int]:
    """注入 ``Ctrl+V``（标准粘贴），返回被清理掉的残留修饰键。"""
    released = release_lingering_modifiers()
    _send_combo([VK_CONTROL], VK_V)
    return released


def send_shortcut_key(shortcut: str) -> None:
    """按配置发送"发送键"。

    :param shortcut: ``"Enter"``（默认）、``"Ctrl+Enter"``；``"none"`` 表示不发送，
        仅把表情留在聊天框里（等价于右键"仅上屏"模式）。
    """
    normalized = (shortcut or "Enter").strip().lower().replace(" ", "")
    if normalized in ("none", "off", ""):
        return
    if normalized in ("enter", "return"):
        press_key(VK_RETURN)
        return
    if normalized in ("ctrl+enter", "ctrl+return", "control+enter"):
        _send_combo([VK_CONTROL], VK_RETURN)
        return
    raise ValueError(f"不支持的发送键设置：{shortcut!r}（可选 Enter / Ctrl+Enter / none）")


# --------------------------------------------------------------------------- #
# 完整发送时序（规格书 §5.3.3）
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class SendOutcome:
    """一次"贴纸上屏/发送"的执行结果，供 UI 日志与自检脚本使用。"""

    file: str
    action: str                 # "send" | "paste_only"
    focus_restored: bool        # 是否成功把焦点交还给目标聊天窗口
    released_modifiers: tuple[int, ...]
    sent: bool                  # 是否真的发出了发送键
    elapsed_ms: float
    ui_access_ok: bool
    ui_access_message: str


def send_sticker_file(
    media_path: os.PathLike[str] | str,
    *,
    action: str = "send",
    send_shortcut: str = "Enter",
    paste_to_send_delay_ms: int = PASTE_TO_SEND_DELAY_MS,
    target_hwnd: Optional[int] = None,
    target_pid: Optional[int] = None,
    restore_clipboard_text: bool = False,
    focus_restore_delay_ms: int = FOCUS_RESTORE_DELAY_MS,
) -> SendOutcome:
    """把本地贴纸文件"粘贴并（可选）发送"到当前聊天窗口。

    写入剪贴板前确认目标进程、窗口权限和前台焦点。
    发送组合键前重新检查窗口。只能确认系统收到了按键，不能确认聊天消息送达。

    :param target_pid: 面板打开时记录的目标进程，用来识别失效后被重用的窗口句柄。
    :param target_hwnd: 呼出面板时缓存的聊天窗口句柄；``None`` 时改用当前前台窗口。
    :param restore_clipboard_text: 是否在发送后还原用户原本复制的文字。
    :raises FileNotFoundError: 贴纸文件不存在。
    :raises RuntimeError: 目标无效、权限不符或窗口切换。
    :raises ValueError: ``action`` 或 ``send_shortcut`` 取值非法。
    """
    if action not in ("send", "paste_only"):
        raise ValueError(f"不支持的点击动作：{action!r}（仅支持 send / paste_only）")

    started = time.perf_counter()
    path = os.path.normpath(os.path.abspath(os.fspath(media_path)))
    if not os.path.isfile(path):
        raise FileNotFoundError(f"贴纸文件不存在：{path}")

    from . import window_helper as win

    hwnd = target_hwnd if target_hwnd is not None else win.get_foreground_window()
    if not hwnd or not win.is_window(hwnd):
        raise RuntimeError("目标已失效，请在聊天窗口重新打开面板")
    pid = win.get_window_process_id(hwnd)
    if not pid or pid == win.own_process_id() or (target_pid is not None and pid != target_pid):
        raise RuntimeError("目标进程已改变，请重新选择聊天窗口")

    def require_target():
        if win.get_foreground_window() != hwnd or win.get_window_process_id(hwnd) != pid:
            raise RuntimeError("前台窗口已切换，已停止操作，请检查输入框")

    report = win.check_ui_access(hwnd)
    if not report.ok:
        raise RuntimeError(report.message)
    foreground = win.get_foreground_window()
    if foreground != hwnd:
        # 只允许从本程序的搜索框切回原窗口，不能抢回用户已切走的窗口。
        if (not foreground or win.get_window_process_id(foreground) != win.own_process_id()
                or not win.restore_foreground(hwnd, delay_ms=focus_restore_delay_ms)):
            raise RuntimeError("无法确认目标窗口，已取消粘贴")
    require_target()
    saved_text = clipboard.snapshot_text() if restore_clipboard_text else None
    clipboard.write_files([path])
    clipboard_sequence = clipboard.clipboard_sequence_number()
    sent = False
    try:
        released = release_lingering_modifiers()
        require_target()
        if clipboard.clipboard_sequence_number() != clipboard_sequence:
            raise RuntimeError("剪贴板已改变，已取消粘贴")
        _send_combo([VK_CONTROL], VK_V)
        if action == "send" and send_shortcut.strip().lower() not in ("", "none", "off"):
            time.sleep(max(0, paste_to_send_delay_ms) / 1000.0)
            require_target()
            send_shortcut_key(send_shortcut)
            sent = True
    finally:
        if saved_text is not None:
            clipboard.schedule_text_restore(
                saved_text, clipboard.DEFAULT_RESTORE_DELAY_MS,
                expected_sequence=clipboard_sequence,
            )

    return SendOutcome(
        file=path,
        action=action,
        focus_restored=True,
        released_modifiers=tuple(released),
        sent=sent,
        elapsed_ms=(time.perf_counter() - started) * 1000.0,
        ui_access_ok=report.ok,
        ui_access_message=report.message,
    )
