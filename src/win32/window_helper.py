"""Win32 窗口焦点 / 窗口层级 / 进程权限辅助函数。

本模块是贴纸面板的底层支撑：面板悬浮在 QQ、微信之上时绝不能抢走聊天窗口的
键盘焦点，因此要在弹出面板的瞬间记住“当前前台窗口”作为粘贴目标，并在注入
Ctrl+V 之前把焦点还回去。这里同时负责发现 UIPI（完整性级别不匹配）导致合成
按键被系统静默丢弃的情况。

实现约束：
* 只用 ctypes + ctypes.wintypes，不依赖 pywin32 / PySide6；
* 所有 Win32 函数都显式声明 argtypes / restype，保证 64 位下指针不被截断；
* 导入本模块没有任何副作用；句柄失效时返回文档规定的失败值，不抛异常。
"""

from __future__ import annotations

import ctypes
import time
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any

__all__ = [
    "WS_EX_NOACTIVATE", "WS_EX_TOOLWINDOW", "UiAccessReport",
    "own_process_id", "get_foreground_window", "remember_target_window",
    "get_remembered_target_window", "set_no_activate", "is_no_activate",
    "restore_foreground", "is_window", "get_window_process_id",
    "get_window_process_name", "get_window_title", "get_integrity_rid",
    "is_elevated", "check_ui_access", "get_cursor_pos", "get_window_rect",
    "use_dark_titlebar",
]

# ---------------------------------------------------------------- 常量与类型别名

WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOOLWINDOW = 0x00000080

_GWL_EXSTYLE = -20
_GA_ROOT = 2
_SW_RESTORE = 9

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TOKEN_QUERY = 0x0008
_TOKEN_INTEGRITY_LEVEL = 25  # TOKEN_INFORMATION_CLASS.TokenIntegrityLevel
_SECURITY_MANDATORY_HIGH_RID = 0x3000  # 高完整性（管理员）级别
_IMAGE_NAME_CAPACITY = 32768  # 长路径可能超过 MAX_PATH(260)

_LONG_PTR = ctypes.c_ssize_t  # Windows LONG_PTR：64 位下 8 字节
_HWND_TYPE = wintypes.HWND
_PSID = wintypes.LPVOID

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

# ------------------ Win32 原型声明：不显式声明 argtypes 时 ctypes 按 C int 传参，
# ------------------ 64 位句柄会被截断成 32 位


def _bind(function: Any, argtypes: list[Any], restype: Any) -> Any:
    """给 Win32 函数绑定参数与返回类型，并原样返回该函数以便链式赋值。"""
    function.argtypes = argtypes
    function.restype = restype
    return function


_bind(_user32.GetForegroundWindow, [], _HWND_TYPE)
_bind(_user32.IsWindow, [_HWND_TYPE], wintypes.BOOL)
_bind(_user32.SetForegroundWindow, [_HWND_TYPE], wintypes.BOOL)
_bind(_user32.BringWindowToTop, [_HWND_TYPE], wintypes.BOOL)
_bind(_user32.IsIconic, [_HWND_TYPE], wintypes.BOOL)
_bind(_user32.ShowWindow, [_HWND_TYPE, ctypes.c_int], wintypes.BOOL)
_bind(_user32.GetAncestor, [_HWND_TYPE, wintypes.UINT], _HWND_TYPE)
_bind(_user32.GetWindowThreadProcessId, [_HWND_TYPE, wintypes.LPDWORD], wintypes.DWORD)
_bind(_user32.AttachThreadInput, [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL], wintypes.BOOL)
_bind(_user32.GetWindowTextLengthW, [_HWND_TYPE], ctypes.c_int)
_bind(_user32.GetWindowTextW, [_HWND_TYPE, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int)
_bind(_user32.GetWindowRect, [_HWND_TYPE, ctypes.POINTER(wintypes.RECT)], wintypes.BOOL)
_bind(_user32.GetCursorPos, [ctypes.POINTER(wintypes.POINT)], wintypes.BOOL)

_bind(_kernel32.GetCurrentProcessId, [], wintypes.DWORD)
_bind(_kernel32.GetCurrentThreadId, [], wintypes.DWORD)
_bind(_kernel32.OpenProcess, [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE)
_bind(_kernel32.CloseHandle, [wintypes.HANDLE], wintypes.BOOL)
_bind(
    _kernel32.QueryFullProcessImageNameW,
    [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, wintypes.LPDWORD],
    wintypes.BOOL,
)

_bind(_advapi32.OpenProcessToken,
      [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)], wintypes.BOOL)
_bind(_advapi32.GetTokenInformation,
      [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, wintypes.LPDWORD],
      wintypes.BOOL)
_bind(_advapi32.GetSidSubAuthorityCount, [_PSID], ctypes.POINTER(ctypes.c_ubyte))
_bind(_advapi32.GetSidSubAuthority, [_PSID, wintypes.DWORD], ctypes.POINTER(wintypes.DWORD))

# 64 位 user32 才有 GetWindowLongPtrW / SetWindowLongPtrW；32 位系统只有
# GetWindowLongW / SetWindowLongW（那里 LONG_PTR 与 LONG 同宽，同样不会丢信息）。
try:
    _get_window_long = _bind(_user32.GetWindowLongPtrW, [_HWND_TYPE, ctypes.c_int], _LONG_PTR)
    _set_window_long = _bind(_user32.SetWindowLongPtrW,
                             [_HWND_TYPE, ctypes.c_int, _LONG_PTR], _LONG_PTR)
except AttributeError:  # pragma: no cover - 只有 32 位 Windows 会走到
    _get_window_long = _bind(_user32.GetWindowLongW, [_HWND_TYPE, ctypes.c_int], wintypes.LONG)
    _set_window_long = _bind(_user32.SetWindowLongW,
                             [_HWND_TYPE, ctypes.c_int, wintypes.LONG], wintypes.LONG)

# ---------------------------------------------------------------------- 结构体


class _SidAndAttributes(ctypes.Structure):
    _fields_ = [("Sid", _PSID), ("Attributes", wintypes.DWORD)]


class _TokenMandatoryLabel(ctypes.Structure):
    _fields_ = [("Label", _SidAndAttributes)]


# ------------------------------------------------------------------ UIPI 报告


@dataclass(frozen=True)
class UiAccessReport:
    """一次“能否向目标窗口注入按键”的判定结果。

    ok 为 True 表示权限一致，自动按键可以送达；否则 reason 给出原因
    （ok / target_elevated / access_denied / not_a_window），message 是可直接
    显示在界面上的中文提示。
    """

    ok: bool
    reason: str
    message: str


_MSG_OK = "权限一致，可以向目标窗口发送按键"
_MSG_TARGET_ELEVATED = "目标程序以管理员权限运行，系统会拦截自动按键，请让本程序与目标程序权限一致"
_MSG_ACCESS_DENIED = "无法读取目标程序的权限信息，它可能被系统保护，自动按键可能失败"
_MSG_NOT_A_WINDOW = "目标窗口已失效，请重新打开聊天窗口后再试"


# ------------------------------------------------------------------ 内部工具


def _as_hwnd(value: int | None) -> int:
    """把外部传入的句柄归一化为正整数；任何无效输入都折成 0。"""
    try:
        hwnd = int(value) if value else 0
    except (TypeError, ValueError):
        return 0
    return hwnd if hwnd > 0 else 0


def _get_ex_style(hwnd: int) -> int | None:
    """读取 GWL_EXSTYLE；句柄无效时返回 None。

    GetWindowLongW 系函数失败时返回 0，而 0 也可能是合法的样式值，所以要先清空
    线程错误码，调用失败后再看 GetLastError 才能区分二者。
    """
    ctypes.set_last_error(0)
    style = _get_window_long(_HWND_TYPE(hwnd), _GWL_EXSTYLE)
    if style == 0 and ctypes.get_last_error() != 0:
        return None
    return int(style) & 0xFFFFFFFF  # 扩展样式本来就是 32 位 DWORD


def _set_ex_style(hwnd: int, style: int) -> None:
    """写入 GWL_EXSTYLE；调用方随后会重新读取样式确认写入结果。"""
    _set_window_long(_HWND_TYPE(hwnd), _GWL_EXSTYLE, style & 0xFFFFFFFF)


def _window_thread_id(hwnd: int) -> int:
    """取窗口所属线程 ID；句柄无效时返回 0。"""
    if not hwnd:
        return 0
    pid = wintypes.DWORD(0)
    return int(_user32.GetWindowThreadProcessId(_HWND_TYPE(hwnd), ctypes.byref(pid)))


def _foreground_matches(hwnd: int) -> bool:
    """前台窗口是否就是 hwnd，或者是 hwnd 的子窗口（取其根祖先比较）。"""
    foreground = get_foreground_window()
    if not foreground:
        return False
    if foreground == hwnd:
        return True
    return _user32.GetAncestor(_HWND_TYPE(foreground), _GA_ROOT) == hwnd


def _force_foreground(hwnd: int) -> None:
    """SetForegroundWindow 被前台锁拒绝后的强制激活流程。

    Windows 只允许“当前持有前台的线程”调用 SetForegroundWindow 改前台，后台
    进程直接调用通常静默失败。AttachThreadInput 把我们线程的输入队列临时挂到
    前台线程上，从而借用它的前台权限；必须成对解除，否则两个线程的键盘状态会
    长期共享。
    """
    handle = _HWND_TYPE(hwnd)
    if _user32.IsIconic(handle):
        # 最小化窗口必须先还原，否则 SetForegroundWindow 只改 Z 序不真正激活
        _user32.ShowWindow(handle, _SW_RESTORE)

    our_tid = int(_kernel32.GetCurrentThreadId())
    foreground_tid = _window_thread_id(get_foreground_window())
    attached = False
    if foreground_tid and foreground_tid != our_tid:
        attached = bool(_user32.AttachThreadInput(our_tid, foreground_tid, True))
    try:
        _user32.SetForegroundWindow(handle)
        _user32.BringWindowToTop(handle)
    finally:
        if attached:
            _user32.AttachThreadInput(our_tid, foreground_tid, False)


def _token_integrity_rid(token: wintypes.HANDLE) -> int:
    """从令牌里解析完整性级别 SID 的最后一个子权威值（即 RID）。"""
    size = wintypes.DWORD(0)
    # 第一次调用只为拿缓冲区大小，必然返回 FALSE + ERROR_INSUFFICIENT_BUFFER
    _advapi32.GetTokenInformation(token, _TOKEN_INTEGRITY_LEVEL, None, 0, ctypes.byref(size))
    if not size.value:
        return -1
    buffer = ctypes.create_string_buffer(size.value)
    # 传地址而不是 buffer 对象本身：LPVOID 参数只接受整数/None，避免隐式转换歧义
    if not _advapi32.GetTokenInformation(
        token, _TOKEN_INTEGRITY_LEVEL, ctypes.addressof(buffer), size, ctypes.byref(size)
    ):
        return -1
    label = ctypes.cast(buffer, ctypes.POINTER(_TokenMandatoryLabel)).contents
    sid = label.Label.Sid
    if not sid:
        return -1
    count = _advapi32.GetSidSubAuthorityCount(sid)
    if not count or not count.contents.value:
        return -1
    sub_authority = _advapi32.GetSidSubAuthority(sid, count.contents.value - 1)
    if not sub_authority:
        return -1
    return int(sub_authority.contents.value)


# ---------------------------------------------------- 公共 API：进程 / 前台窗口

# 模块级缓存：最近一次观察到的“非本进程”前台窗口（粘贴目标）
_remembered_target_hwnd: int = 0


def own_process_id() -> int:
    """返回当前进程 ID。"""
    return int(_kernel32.GetCurrentProcessId())


def get_foreground_window() -> int:
    """返回当前前台窗口句柄；没有前台窗口（如全屏切换中）时返回 0。"""
    hwnd = _user32.GetForegroundWindow()
    return int(hwnd) if hwnd else 0


def remember_target_window() -> int:
    """记住并返回粘贴目标窗口（在面板弹出的瞬间调用）。

    前台窗口属于本进程（例如面板自己刚被点击）时不能当粘贴目标，此时返回之前
    缓存的外部窗口；只有观察到合法的外部前台窗口才会刷新缓存。
    """
    global _remembered_target_hwnd

    foreground = get_foreground_window()
    if (
        foreground
        and is_window(foreground)
        and get_window_process_id(foreground) != own_process_id()
    ):
        _remembered_target_hwnd = foreground
        return foreground
    return _remembered_target_hwnd


def get_remembered_target_window() -> int:
    """返回缓存的目标窗口；缓存为空或窗口已销毁时返回 0。"""
    if _remembered_target_hwnd and is_window(_remembered_target_hwnd):
        return _remembered_target_hwnd
    return 0


# ---------------------------------------------------- 公共 API：窗口样式 / 激活


def set_no_activate(hwnd: int, enable: bool = True) -> bool:
    """开关 WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW，返回操作后的“不激活”状态。

    WS_EX_NOACTIVATE 让点击面板不会激活它（点不焦点），WS_EX_TOOLWINDOW 让它
    不出现在任务栏和 Alt+Tab 列表里。两者都是窗口的扩展样式，只能通过
    SetWindowLongPtr 修改；WS_EX_TOOLWINDOW 的任务栏效果要等窗口下一次隐藏/
    显示才完全生效，所以应在 show() 之前调用。

    返回值是操作完成后的实际状态（等同于 is_no_activate(hwnd)）：开启成功得到
    True，关闭成功得到 False；句柄无效或修改失败时也返回 False。
    """
    target = _as_hwnd(hwnd)
    if not target or not is_window(target):
        return False

    style = _get_ex_style(target)
    if style is None:
        return False

    flags = WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
    desired = (style | flags) if enable else (style & ~flags)
    if desired != style:
        _set_ex_style(target, desired)
    return is_no_activate(target)


def is_no_activate(hwnd: int) -> bool:
    """判断窗口是否同时具备 WS_EX_NOACTIVATE 与 WS_EX_TOOLWINDOW。"""
    target = _as_hwnd(hwnd)
    if not target:
        return False
    style = _get_ex_style(target)
    if style is None:
        return False
    return bool(style & WS_EX_NOACTIVATE) and bool(style & WS_EX_TOOLWINDOW)


def restore_foreground(hwnd: int, delay_ms: int = 60) -> bool:
    """把键盘焦点交还给缓存的聊天窗口，成功返回 True。

    流程：先直接 SetForegroundWindow；失败时还原最小化窗口并借助
    AttachThreadInput 借用前台权限，再补一次 SetForegroundWindow。激活之后才
    sleep，让目标窗口的输入框准备好接收紧接着的 Ctrl+V。
    """
    target = _as_hwnd(hwnd)
    if not target or not is_window(target):
        return False

    # 前台锁定（foreground lock）默认拒绝后台进程直接抢前台，这一句经常失败
    _user32.SetForegroundWindow(_HWND_TYPE(target))
    if not _foreground_matches(target):
        _force_foreground(target)
    # AttachThreadInput 也可能失败（比如跨完整性级别），最后再普通地补一次
    if not _foreground_matches(target):
        _user32.SetForegroundWindow(_HWND_TYPE(target))

    # 必须放在激活之后：目标窗口要等焦点切换完成，注入的按键才不会被丢掉
    time.sleep(max(int(delay_ms), 0) / 1000.0)
    return _foreground_matches(target)


# ------------------------------------------------------------ 公共 API：窗口信息


def is_window(hwnd: int) -> bool:
    """判断句柄是否仍指向一个有效窗口（窗口可能已随目标程序退出而销毁）。"""
    target = _as_hwnd(hwnd)
    return bool(target) and bool(_user32.IsWindow(_HWND_TYPE(target)))


def get_window_process_id(hwnd: int) -> int:
    """返回窗口所属进程 ID；句柄无效时返回 0。"""
    target = _as_hwnd(hwnd)
    if not target:
        return 0
    pid = wintypes.DWORD(0)
    _user32.GetWindowThreadProcessId(_HWND_TYPE(target), ctypes.byref(pid))
    return int(pid.value)


def get_window_process_name(hwnd: int) -> str:
    """返回窗口所属进程的可执行文件名（如 "QQ.exe"），失败返回空串。

    用 PROCESS_QUERY_LIMITED_INFORMATION 而不是 PROCESS_QUERY_INFORMATION：
    前者对同用户的高完整性进程也能打开，能避免“看起来是权限问题”的假失败。
    """
    pid = get_window_process_id(hwnd)
    if not pid:
        return ""
    process = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not process:
        return ""
    try:
        buffer = ctypes.create_unicode_buffer(_IMAGE_NAME_CAPACITY)
        size = wintypes.DWORD(_IMAGE_NAME_CAPACITY)
        if not _kernel32.QueryFullProcessImageNameW(process, 0, buffer, ctypes.byref(size)):
            return ""
        full_path = buffer.value
    finally:
        _kernel32.CloseHandle(process)
    return full_path.rsplit("\\", 1)[-1] if full_path else ""


def get_window_title(hwnd: int) -> str:
    """返回窗口标题文本；句柄无效或没有标题时返回空串。"""
    target = _as_hwnd(hwnd)
    if not target or not is_window(target):
        return ""
    handle = _HWND_TYPE(target)
    length = int(_user32.GetWindowTextLengthW(handle))
    if length <= 0:
        return ""
    buffer = ctypes.create_unicode_buffer(length + 1)
    _user32.GetWindowTextW(handle, buffer, length + 1)
    return buffer.value


# -------------------------------------------------- 公共 API：完整性级别 / UIPI


def get_integrity_rid(pid: int | None = None) -> int:
    """返回进程令牌的完整性级别 RID；pid 为 None 表示本进程，失败返回 -1。

    典型值：0x1000 低、0x2000 中、0x3000 高（管理员）、0x4000 系统。
    """
    try:
        target_pid = own_process_id() if pid is None else int(pid)
    except (TypeError, ValueError):
        return -1
    if not target_pid or target_pid < 0:
        return -1

    process = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, target_pid)
    if not process:
        return -1
    token = wintypes.HANDLE()
    try:
        if not _advapi32.OpenProcessToken(process, _TOKEN_QUERY, ctypes.byref(token)):
            return -1
        try:
            return _token_integrity_rid(token)
        finally:
            _kernel32.CloseHandle(token)
    finally:
        _kernel32.CloseHandle(process)


def is_elevated(pid: int | None = None) -> bool:
    """判断进程是否以管理员（高完整性）权限运行；pid 为 None 表示本进程。"""
    return get_integrity_rid(pid) >= _SECURITY_MANDATORY_HIGH_RID


def check_ui_access(target_hwnd: int) -> UiAccessReport:
    """判断能否向目标窗口注入合成按键，并给出可展示的中文原因。

    UIPI 只允许完整性级别不低于目标进程的进程向它发送输入；目标级别更高时按键
    会被系统静默吞掉，因此这里比较双方 RID，而不是只看“对方是不是管理员”。
    """
    target = _as_hwnd(target_hwnd)
    if not target or not is_window(target):
        return UiAccessReport(False, "not_a_window", _MSG_NOT_A_WINDOW)

    target_rid = get_integrity_rid(get_window_process_id(target))
    own_rid = get_integrity_rid()
    if target_rid < 0 or own_rid < 0:
        return UiAccessReport(False, "access_denied", _MSG_ACCESS_DENIED)
    if target_rid > own_rid:
        return UiAccessReport(False, "target_elevated", _MSG_TARGET_ELEVATED)
    return UiAccessReport(True, "ok", _MSG_OK)


# ------------------------------------------------------------ 公共 API：几何信息


def get_cursor_pos() -> tuple[int, int]:
    """返回鼠标光标在屏幕坐标系中的位置；获取失败时返回 (0, 0)。"""
    point = wintypes.POINT()
    if not _user32.GetCursorPos(ctypes.byref(point)):
        return (0, 0)
    return (int(point.x), int(point.y))


def get_window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    """返回窗口的屏幕矩形 (left, top, right, bottom)；句柄无效时返回 None。"""
    target = _as_hwnd(hwnd)
    if not target:
        return None
    rect = wintypes.RECT()
    if not _user32.GetWindowRect(_HWND_TYPE(target), ctypes.byref(rect)):
        return None
    return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))


# ------------------------------------------------------ 公共 API：窗口外观


def use_dark_titlebar(hwnd: int) -> bool:
    """把窗口标题栏切成深色（Win10 1809+ / Win11），失败返回 False。

    为什么需要它：主界面走的是全暗色 QSS，但窗口边框与标题栏由 DWM 绘制 ——
    不显式声明的话，暗色内容配一条亮白标题栏，割裂感非常明显。

    实现细节：
    * Windows 10 1809~1909 用属性号 19，20H1 之后是 20，两个都试（失败不算错）；
    * ``dwmapi`` 在极老系统上可能不存在，所以是延迟加载、异常一律吞掉 ——
      标题栏颜色属于"锦上添花"，绝不能因此影响窗口创建；
    * 必须在窗口句柄创建之后、显示之前调用（Qt 里是 ``showEvent`` 或 ``winId()`` 之后）。
    """
    target = _as_hwnd(hwnd)
    if not target:
        return False
    try:
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
    except OSError:
        return False
    enabled = ctypes.c_int(1)
    for attribute in (20, 19):
        try:
            result = dwmapi.DwmSetWindowAttribute(
                _HWND_TYPE(target),
                ctypes.c_int(attribute),
                ctypes.byref(enabled),
                ctypes.sizeof(enabled),
            )
        except Exception:  # noqa: BLE001 - 属性不支持时继续试下一个
            continue
        if result == 0:
            return True
    return False
