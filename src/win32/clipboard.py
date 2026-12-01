"""`CF_HDROP` 文件剪贴板读写（纯 Win32 ctypes 实现）。

为什么必须用 `CF_HDROP`
-----------------------
向 QQ / 微信 / Discord 等桌面聊天框贴图时，若用 ``CF_DIB`` 或
``QClipboard.setImage()`` 写入位图，接收端只能拿到"一张静态位图"：
GIF 会失去动画、PNG 会丢失 Alpha 透明通道。把磁盘上的**真实文件路径**以
``CF_HDROP``（文件拖放列表）写入剪贴板后，接收端会按"粘贴文件"处理，
从而完整保留动画与透明背景。因此本模块只提供 `CF_HDROP` 路径，
不提供任何写入 ``CF_DIB`` 的入口。

Win32 关键坑
------------
1. ``DROPFILES`` 结构固定 20 字节（5 个 DWORD），``pFiles`` 必须等于它，
   ``fWide = 1`` 表示紧随其后的是 UTF-16LE 宽字符路径。
2. 路径列表必须以**双** NUL 结尾：每个路径自身 1 个 ``\\0``，整个列表再 1 个 ``\\0``。
3. ``SetClipboardData`` 成功后内存块归系统所有，**严禁**再 ``GlobalFree``，
   否则会破坏剪贴板堆（这里用 ``_OwnedMemory`` 显式表达所有权转移）。
4. ``OpenClipboard`` 会被其他软件瞬时占用而返回 0，需要短重试循环（5 次 / 20ms）。
5. ``OpenClipboard(NULL)`` 之后必须 ``CloseClipboard()``，且中间不能有其它线程
   打开剪贴板，因此所有写操作都在同一线程内完成（本模块为同步调用）。
"""

from __future__ import annotations

import ctypes
import os
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from typing import Iterable, Optional, Sequence

__all__ = [
    "CF_HDROP",
    "CF_UNICODETEXT",
    "ClipboardError",
    "ClipboardFormatError",
    "DROPFILES",
    "build_hdrop_blob",
    "cancel_scheduled_text_restore",
    "clipboard_sequence_number",
    "describe_clipboard",
    "get_text",
    "has_files",
    "has_text",
    "parse_dropfiles_blob",
    "read_files",
    "read_raw_hdrop",
    "schedule_text_restore",
    "set_text",
    "snapshot_text",
    "write_files",
]

# --------------------------------------------------------------------------- #
# Win32 常量 / 结构体
# --------------------------------------------------------------------------- #

CF_UNICODETEXT = 13
CF_HDROP = 15

GMEM_MOVEABLE = 0x0002
GMEM_ZEROINIT = 0x0040

#: DROPFILES 是 5 个 4 字节字段，x86 / x64 布局一致，均为 20 字节。
DROPFILES_SIZE = 20

#: 打开剪贴板失败时的重试次数与间隔（见模块文档第 4 条）。
_OPEN_RETRIES = 5
_OPEN_RETRY_DELAY_S = 0.020

#: 剪贴板文字延迟还原的默认延迟：QQ 读取文件数据需要时间，过早还原会打断粘贴。
DEFAULT_RESTORE_DELAY_MS = 600


class DROPFILES(ctypes.Structure):
    """Win32 ``DROPFILES`` 结构（``wingdi.h``）。

    x86 / x64 下均为 20 字节：4 + 4 + 4 + 4 + 4，无填充。
    """

    _fields_ = [
        ("pFiles", wintypes.DWORD),  # 路径数据相对于结构体起始的字节偏移
        ("pt", wintypes.POINT),      # 拖放时的鼠标坐标，粘贴场景填 0
        ("fNC", wintypes.BOOL),      # 是否来自非客户区，填 0
        ("fWide", wintypes.BOOL),    # 1 = UTF-16LE 宽字符路径
    ]


if ctypes.sizeof(DROPFILES) != DROPFILES_SIZE:  # pragma: no cover - 只会因编译器 ABI 异常触发
    raise RuntimeError(
        f"DROPFILES 结构大小异常：期望 {DROPFILES_SIZE} 字节，实际 {ctypes.sizeof(DROPFILES)} 字节"
    )


# --------------------------------------------------------------------------- #
# Win32 函数绑定（显式声明 argtypes/restypes，避免 64 位句柄被截断）
# --------------------------------------------------------------------------- #

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_shell32 = ctypes.WinDLL("shell32", use_last_error=True)

_user32.OpenClipboard.argtypes = [wintypes.HWND]
_user32.OpenClipboard.restype = wintypes.BOOL

_user32.CloseClipboard.argtypes = []
_user32.CloseClipboard.restype = wintypes.BOOL

_user32.EmptyClipboard.argtypes = []
_user32.EmptyClipboard.restype = wintypes.BOOL

_user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
_user32.SetClipboardData.restype = wintypes.HANDLE

_user32.GetClipboardData.argtypes = [wintypes.UINT]
_user32.GetClipboardData.restype = wintypes.HANDLE

_user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
_user32.IsClipboardFormatAvailable.restype = wintypes.BOOL

_user32.GetClipboardSequenceNumber.argtypes = []
_user32.GetClipboardSequenceNumber.restype = wintypes.DWORD

_kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
_kernel32.GlobalAlloc.restype = wintypes.HGLOBAL

_kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalLock.restype = wintypes.LPVOID

_kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalUnlock.restype = wintypes.BOOL

_kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalFree.restype = wintypes.HGLOBAL

_kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalSize.restype = ctypes.c_size_t

_shell32.DragQueryFileW.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
_shell32.DragQueryFileW.restype = wintypes.UINT


# --------------------------------------------------------------------------- #
# 异常类型
# --------------------------------------------------------------------------- #


class ClipboardError(RuntimeError):
    """剪贴板操作失败（打不开、写入被拒等）。``message`` 为可直接展示给用户的中文。"""

    def __init__(self, message: str, winerror: Optional[int] = None) -> None:
        self.message = message
        self.winerror = winerror
        detail = f"{message}（Win32 错误码 {winerror}）" if winerror else message
        super().__init__(detail)


class ClipboardFormatError(ClipboardError):
    """剪贴板里的 ``CF_HDROP`` 数据格式非法。"""


# --------------------------------------------------------------------------- #
# 纯函数：DROPFILES 序列化 / 反序列化（可在无剪贴板环境下单测）
# --------------------------------------------------------------------------- #


def _normalize_paths(paths: Iterable[os.PathLike[str] | str]) -> list[str]:
    """把传入路径规范化为绝对、反斜杠分隔的 Windows 路径列表。

    ``CF_HDROP`` 里必须是接收端可直接打开的绝对路径；相对路径会让
    QQ 之类按自己的当前目录解析而失败，因此统一 ``abspath + normpath``。
    """
    result: list[str] = []
    for raw in paths:
        text = os.fspath(raw)
        if not isinstance(text, str):
            text = text.decode("utf-8", "surrogateescape")
        text = text.strip().strip('"')
        if not text:
            continue
        absolute = os.path.normpath(os.path.abspath(text))
        result.append(absolute)
    if not result:
        raise ValueError("write_files() 至少需要一个文件路径")
    return result


def build_hdrop_blob(paths: Sequence[os.PathLike[str] | str]) -> bytes:
    """构造 ``CF_HDROP`` 所需的完整字节块（``DROPFILES`` 头 + UTF-16LE 路径列表）。

    返回的内存布局即为 ``SetClipboardData(CF_HDROP, hGlobal)`` 期望的内容：
    ``DROPFILES | path1 \\0 path2 \\0 \\0``（宽字符）。
    本函数不做磁盘存在性校验，纯字节构造，便于单元测试。
    """
    normalized = _normalize_paths(paths)

    header = DROPFILES()
    header.pFiles = DROPFILES_SIZE
    header.pt.x = 0
    header.pt.y = 0
    header.fNC = 0
    header.fWide = 1  # 1 = 紧随其后的是 UTF-16LE 路径

    # 双 NUL 结尾：第一个 NUL 结束最后一个路径，第二个 NUL 结束整个列表。
    payload = ("\0".join(normalized) + "\0\0").encode("utf-16-le")
    header_bytes = ctypes.string_at(ctypes.byref(header), ctypes.sizeof(header))
    return header_bytes + payload


def parse_dropfiles_blob(blob: bytes) -> list[str]:
    """解析 ``CF_HDROP`` 字节块，返回路径列表。

    与 :func:`build_hdrop_blob` 互逆；供自检脚本与诊断使用
    （读取剪贴板时优先用它，因为能同时校验 ``pFiles`` / ``fWide`` 是否正确）。
    """
    if len(blob) < DROPFILES_SIZE:
        raise ClipboardFormatError(f"CF_HDROP 数据过短：{len(blob)} 字节")

    header = DROPFILES.from_buffer_copy(blob[:DROPFILES_SIZE])
    offset = int(header.pFiles)
    if offset < DROPFILES_SIZE or offset > len(blob):
        raise ClipboardFormatError(f"DROPFILES.pFiles 偏移非法：{offset}")

    data = blob[offset:]
    if header.fWide:
        text = data.decode("utf-16-le", errors="replace")
    else:
        # 极少见：ANSI 路径列表（fWide == 0），本地代码页解码即可。
        text = data.decode("mbcs", errors="replace")

    return [part for part in text.split("\0") if part]


# --------------------------------------------------------------------------- #
# 剪贴板打开/关闭：带重试的上下文管理器
# --------------------------------------------------------------------------- #


class _ClipboardSession:
    """``OpenClipboard`` / ``CloseClipboard`` 的上下文管理器，内置占用重试。

    其它软件（输入法、剪贴板管理器）会瞬时占用剪贴板，``OpenClipboard``
    失败时等待 20ms 重试，最多 5 次，仍失败才抛 :class:`ClipboardError`。
    """

    __slots__ = ("_opened",)

    def __init__(self) -> None:
        self._opened = False

    def __enter__(self) -> "_ClipboardSession":
        last_error = 0
        for attempt in range(_OPEN_RETRIES):
            if _user32.OpenClipboard(None):
                self._opened = True
                return self
            last_error = ctypes.get_last_error()
            if attempt < _OPEN_RETRIES - 1:
                time.sleep(_OPEN_RETRY_DELAY_S)
        raise ClipboardError("无法打开剪贴板，可能有其它程序正在占用，请稍后重试", last_error)

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._opened:
            _user32.CloseClipboard()
            self._opened = False
        return None


def _alloc_moveable(blob: bytes) -> int:
    """把字节块拷入 ``GMEM_MOVEABLE`` 全局内存，返回句柄（失败抛 :class:`ClipboardError`）。"""
    handle = _kernel32.GlobalAlloc(GMEM_MOVEABLE | GMEM_ZEROINIT, len(blob))
    if not handle:
        raise ClipboardError("剪贴板内存分配失败（GlobalAlloc）", ctypes.get_last_error())

    pointer = _kernel32.GlobalLock(handle)
    if not pointer:
        error = ctypes.get_last_error()
        _kernel32.GlobalFree(handle)
        raise ClipboardError("剪贴板内存锁定失败（GlobalLock）", error)

    try:
        ctypes.memmove(pointer, blob, len(blob))
    finally:
        _kernel32.GlobalUnlock(handle)
    return int(handle)


def _read_global_bytes(handle: int) -> Optional[bytes]:
    """从剪贴板返回的全局内存句柄读出全部字节；失败返回 ``None``。"""
    if not handle:
        return None
    pointer = _kernel32.GlobalLock(handle)
    if not pointer:
        return None
    try:
        size = int(_kernel32.GlobalSize(handle))
        if size <= 0:
            return None
        return ctypes.string_at(pointer, size)
    finally:
        _kernel32.GlobalUnlock(handle)


# --------------------------------------------------------------------------- #
# 写：CF_HDROP
# --------------------------------------------------------------------------- #


def write_files(paths: Sequence[os.PathLike[str] | str]) -> None:
    """把若干本地文件以 ``CF_HDROP`` 写入剪贴板（鲜活动图/透明 PNG 的唯一正确写法）。

    :param paths: 一个或多个已存在的本地文件（``.png`` / ``.gif``）。
    :raises FileNotFoundError: 路径不存在（接收端会静默失败，故提前拦截）。
    :raises ClipboardError: 剪贴板被占用或内存分配失败。
    """
    normalized = _normalize_paths(paths)
    missing = [p for p in normalized if not os.path.isfile(p)]
    if missing:
        raise FileNotFoundError(f"待写入剪贴板的文件不存在：{missing[0]}")

    blob = build_hdrop_blob(normalized)
    handle = _alloc_moveable(blob)

    with _ClipboardSession():
        if not _user32.EmptyClipboard():
            error = ctypes.get_last_error()
            _kernel32.GlobalFree(handle)
            raise ClipboardError("清空剪贴板失败（EmptyClipboard）", error)

        # 成功时所有权转移给系统，此句柄之后不得再 GlobalFree。
        if not _user32.SetClipboardData(CF_HDROP, handle):
            error = ctypes.get_last_error()
            _kernel32.GlobalFree(handle)
            raise ClipboardError("写入文件列表失败（SetClipboardData CF_HDROP）", error)


# --------------------------------------------------------------------------- #
# 读：CF_HDROP / CF_UNICODETEXT
# --------------------------------------------------------------------------- #


def has_files() -> bool:
    """剪贴板当前是否含 ``CF_HDROP``（文件列表）。"""
    return bool(_user32.IsClipboardFormatAvailable(CF_HDROP))


def has_text() -> bool:
    """剪贴板当前是否含 ``CF_UNICODETEXT``（纯文本）。"""
    return bool(_user32.IsClipboardFormatAvailable(CF_UNICODETEXT))


def read_raw_hdrop() -> Optional[bytes]:
    """读取剪贴板中 `CF_HDROP` 的原始字节块（自检/诊断用，已做拷贝可安全解析）。"""
    with _ClipboardSession():
        handle = _user32.GetClipboardData(CF_HDROP)
        if not handle:
            return None
        return _read_global_bytes(int(handle))


def read_files() -> list[str]:
    """读取剪贴板中的 ``CF_HDROP`` 路径列表；无该格式时返回空列表。"""
    blob = read_raw_hdrop()
    if blob is None:
        return []
    return parse_dropfiles_blob(blob)


def read_files_via_shell() -> list[str]:
    """用 ``shell32.DragQueryFileW`` 再读一次，作为手工解析的交叉校验。"""
    with _ClipboardSession():
        handle = _user32.GetClipboardData(CF_HDROP)
        if not handle:
            return []
        count = int(_shell32.DragQueryFileW(wintypes.HANDLE(handle), 0xFFFFFFFF, None, 0))
        paths: list[str] = []
        for index in range(count):
            length = int(_shell32.DragQueryFileW(wintypes.HANDLE(handle), index, None, 0))
            if length <= 0:
                continue
            buffer = ctypes.create_unicode_buffer(length + 1)
            _shell32.DragQueryFileW(wintypes.HANDLE(handle), index, buffer, length + 1)
            paths.append(buffer.value)
        return paths


def get_text() -> Optional[str]:
    """读取剪贴板纯文本；不存在 ``CF_UNICODETEXT`` 时返回 ``None``。"""
    with _ClipboardSession():
        if not _user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return None
        handle = _user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return None
        pointer = _kernel32.GlobalLock(int(handle))
        if not pointer:
            return None
        try:
            return ctypes.wstring_at(pointer)
        finally:
            _kernel32.GlobalUnlock(int(handle))


def set_text(text: str) -> None:
    """写入剪贴板纯文本（仅用于"还原用户原剪贴板文字"，不用于发送图片）。"""
    blob = (text + "\0").encode("utf-16-le")
    handle = _alloc_moveable(blob)
    with _ClipboardSession():
        if not _user32.EmptyClipboard():
            error = ctypes.get_last_error()
            _kernel32.GlobalFree(handle)
            raise ClipboardError("清空剪贴板失败（EmptyClipboard）", error)
        if not _user32.SetClipboardData(CF_UNICODETEXT, handle):
            error = ctypes.get_last_error()
            _kernel32.GlobalFree(handle)
            raise ClipboardError("写入文本失败（SetClipboardData CF_UNICODETEXT）", error)


def snapshot_text() -> Optional[str]:
    """按配置备份当前剪贴板文字；仅当存在 ``CF_UNICODETEXT`` 时返回内容。"""
    try:
        return get_text()
    except ClipboardError:
        return None


# --------------------------------------------------------------------------- #
# 剪贴板文字延迟还原
# --------------------------------------------------------------------------- #

_restore_timer: Optional[threading.Timer] = None
_restore_lock = threading.Lock()


def schedule_text_restore(
    text: Optional[str],
    delay_ms: int = DEFAULT_RESTORE_DELAY_MS,
    *,
    expected_sequence: Optional[int] = None,
) -> Optional[threading.Timer]:
    """在 ``delay_ms`` 之后把剪贴板文字还原（异步，不阻塞调用方线程）。

    延迟是必需的：QQ 收到 ``Ctrl+V`` 后需要时间**异步**读取 ``CF_HDROP`` 指向的文件，
    过早改写剪贴板会让它读到空内容，表现为"粘贴了一个空气泡"。

    还原前会用剪贴板序号做一次守卫：若期间剪贴板被**其它程序或用户**改写
    （序号变化），说明用户又复制了新东西，此时放弃还原以免覆盖用户数据。
    注意不能用"剪贴板里还有 CF_HDROP"作为判断依据 —— 那个 CF_HDROP 正是我们自己
    刚写进去的，会永远命中而导致还原永远不执行。

    :param expected_sequence: 期望的剪贴板序号（默认取当前序号，应在写入 CF_HDROP 之后调用）。
    :returns: 定时器对象（可取消）；``text`` 为 ``None`` 时不安排任务并返回 ``None``。
    """
    global _restore_timer
    if text is None:
        return None

    baseline = clipboard_sequence_number() if expected_sequence is None else expected_sequence

    def _restore() -> None:
        try:
            if clipboard_sequence_number() != baseline:
                return  # 剪贴板已被改写，放弃还原
            set_text(text)
        except ClipboardError:
            pass  # 还原失败不影响主流程

    with _restore_lock:
        cancel_scheduled_text_restore()
        timer = threading.Timer(max(0, delay_ms) / 1000.0, _restore)
        timer.daemon = True
        _restore_timer = timer
        timer.start()
        return timer


def cancel_scheduled_text_restore() -> None:
    """取消尚未执行的剪贴板还原任务（幂等）。"""
    global _restore_timer
    if _restore_timer is not None:
        _restore_timer.cancel()
        _restore_timer = None


# --------------------------------------------------------------------------- #
# 诊断
# --------------------------------------------------------------------------- #


def clipboard_sequence_number() -> int:
    """剪贴板变化序号（每次被写入都会 +1），可用于确认本次写入真的生效。"""
    return int(_user32.GetClipboardSequenceNumber())


def describe_clipboard() -> dict[str, object]:
    """返回剪贴板状态摘要，供 CLI 自检与问题排查打印。"""
    info: dict[str, object] = {
        "sequence": clipboard_sequence_number(),
        "has_hdrop": has_files(),
        "has_text": has_text(),
    }
    try:
        info["files"] = read_files()
    except ClipboardError as exc:
        info["files"] = []
        info["files_error"] = str(exc)
    try:
        info["text"] = get_text()
    except ClipboardError:
        info["text"] = None
    return info
