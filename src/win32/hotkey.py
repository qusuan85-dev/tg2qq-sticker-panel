"""Windows 全局热键模块（RegisterHotKey + QAbstractNativeEventFilter 桥接）。
用途：用户正在 QQ 里打字时，用全局热键（默认 Alt+E）呼出/收起贴纸面板。

Win32 关键坑位（改代码前务必逐条理解）：
1. 只用 ``RegisterHotKey`` + ``WM_HOTKEY``，不做键盘轮询、不装低级键盘钩子：空闲 0 CPU，
   也不会被 QQ / 杀毒软件当成键盘记录器。
2. ``RegisterHotKey(hwnd=None, ...)`` 的 ``WM_HOTKEY`` 投递到 **调用注册函数的那个线程**
   的消息队列。所以 :class:`HotkeyListener` 必须在自己线程内部注册；Qt 场景必须在 GUI
   线程（QApplication 所在线程）注册，让热键绑定到 GUI 线程队列。
3. ``UnregisterHotKey`` 也必须在注册的同一线程执行；每个 id 只注销一次，``stop()`` /
   ``unregister()`` 可重复调用且绝不抛异常。
4. 个别兼容层（Wine / 老系统）不支持 ``MOD_NOREPEAT``（ERROR_INVALID_PARAMETER）时自动
   回退重试；组合键已被占用返回 1409（ERROR_HOTKEY_ALREADY_REGISTERED），统一映射为中文
   :class:`HotkeyError`，供设置对话框直接展示。

导入本模块 **不会导入 PySide6**、无副作用；只有 :func:`create_qt_native_filter` 内部才延迟导入 PySide6。
"""
from __future__ import annotations

import ctypes
import threading
import traceback
from ctypes import wintypes
from dataclasses import dataclass
from typing import Callable, Final

# 公共常量：RegisterHotKey 的 fsModifiers 标志 / WM_HOTKEY 消息号
MOD_ALT: Final = 0x0001
MOD_CONTROL: Final = 0x0002
MOD_SHIFT: Final = 0x0004
MOD_WIN: Final = 0x0008
MOD_NOREPEAT: Final = 0x4000
WM_HOTKEY: Final = 0x0312

_WM_QUIT: Final = 0x0012  # 线程消息：唤醒阻塞的 GetMessageW，让监听线程干净退出
_PM_NOREMOVE: Final = 0x0000  # PeekMessageW 标志：只探测队列、不取走消息
_ERROR_HOTKEY_ALREADY_REGISTERED: Final = 1409  # ERROR_HOTKEY_ALREADY_REGISTERED
_ERROR_INVALID_PARAMETER: Final = 87  # ERROR_INVALID_PARAMETER
# Win32 绑定：64 位下 HWND/HANDLE/WPARAM/LPARAM 都是指针宽度，必须显式声明原型
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

class _MSG(ctypes.Structure):
    """显式声明 MSG（hwnd/message/wParam/lParam/time/pt），保证 64 位布局与 wintypes 一致。"""
    _fields_ = [("hwnd", wintypes.HWND), ("message", wintypes.UINT),
                ("wParam", wintypes.WPARAM), ("lParam", wintypes.LPARAM),
                ("time", wintypes.DWORD), ("pt", wintypes.POINT)]

_user32.RegisterHotKey.argtypes = (wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT)
_user32.RegisterHotKey.restype = wintypes.BOOL
_user32.UnregisterHotKey.argtypes = (wintypes.HWND, ctypes.c_int)
_user32.UnregisterHotKey.restype = wintypes.BOOL
_user32.GetMessageW.argtypes = (ctypes.POINTER(_MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT)
_user32.GetMessageW.restype = wintypes.BOOL
_user32.PeekMessageW.argtypes = (ctypes.POINTER(_MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT)
_user32.PeekMessageW.restype = wintypes.BOOL
_user32.PostThreadMessageW.argtypes = (wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
_user32.PostThreadMessageW.restype = wintypes.BOOL
_kernel32.GetCurrentThreadId.argtypes = ()
_kernel32.GetCurrentThreadId.restype = wintypes.DWORD
# 按键 / 修饰键名称表（解析与规范化显示共用）
_NAMED_KEYS: Final[dict[str, int]] = {
    "space": 0x20, "tab": 0x09, "enter": 0x0D, "return": 0x0D, "esc": 0x1B, "escape": 0x1B,
    "backspace": 0x08, "delete": 0x2E, "del": 0x2E, "insert": 0x2D, "ins": 0x2D,
    "home": 0x24, "end": 0x23, "pageup": 0x21, "pgup": 0x21, "pagedown": 0x22, "pgdn": 0x22,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
}
_KEY_NAMES: Final[dict[int, str]] = {
    0x20: "SPACE", 0x09: "TAB", 0x0D: "ENTER", 0x1B: "ESC", 0x08: "BACKSPACE", 0x2E: "DELETE",
    0x2D: "INSERT", 0x24: "HOME", 0x23: "END", 0x21: "PAGEUP", 0x22: "PAGEDOWN",
    0x26: "UP", 0x28: "DOWN", 0x25: "LEFT", 0x27: "RIGHT",
}
_MODIFIER_ALIASES: Final[dict[str, int]] = {
    "ctrl": MOD_CONTROL, "control": MOD_CONTROL, "alt": MOD_ALT, "shift": MOD_SHIFT,
    "win": MOD_WIN, "windows": MOD_WIN, "super": MOD_WIN, "meta": MOD_WIN,
}
_MODIFIER_LABELS: Final[tuple[tuple[int, str], ...]] = (  # 规范化顺序：CTRL、ALT、SHIFT、WIN
    (MOD_CONTROL, "CTRL"), (MOD_ALT, "ALT"), (MOD_SHIFT, "SHIFT"), (MOD_WIN, "WIN"),
)

def _parse_key(token: str) -> int | None:
    """把单个按键文本（字母/数字/F1-F24/功能键名）解析为虚拟键码，未知返回 None。"""
    low = token.lower()
    if low in _NAMED_KEYS:
        return _NAMED_KEYS[low]
    if len(low) == 1 and low.isascii() and (low.isdigit() or "a" <= low <= "z"):
        return ord(low.upper())
    if low.startswith("f") and low[1:].isdigit() and 1 <= int(low[1:]) <= 24:
        return 0x70 + int(low[1:]) - 1
    return None

def _vk_label(vk: int) -> str | None:
    """虚拟键码 -> 规范显示名（字母/数字/F1-F24/功能键），未知返回 None。"""
    if vk in _KEY_NAMES:
        return _KEY_NAMES[vk]
    if 0x70 <= vk <= 0x87:
        return f"F{vk - 0x6F}"
    return chr(vk) if 0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A else None

@dataclass(frozen=True)
class HotkeySpec:
    """一条热键的不可变描述：修饰键位掩码、虚拟键码、规范显示文本。"""

    modifiers: int
    vk: int
    text: str

def format_hotkey(spec: HotkeySpec) -> str:
    """返回规范化的显示文本，例如 ``"CTRL+ALT+E"``（修饰键顺序 CTRL/ALT/SHIFT/WIN）。"""
    label = _vk_label(spec.vk)
    if label is None:
        return spec.text or f"0x{spec.vk:02X}"
    parts = [text for flag, text in _MODIFIER_LABELS if spec.modifiers & flag]
    return "+".join(parts + [label]) if parts else label

def parse_hotkey(text: str) -> HotkeySpec:
    """解析 ``"Alt+E"`` / ``"ctrl+shift+f1"`` / ``"Win+Space"`` 等文本。

    ``.text`` 归一化为 CTRL/ALT/SHIFT/WIN 顺序的大写形式；不合法时抛出带中文提示的 ``ValueError``。
    """
    if not isinstance(text, str) or not text.strip():
        raise ValueError("快捷键不能为空")
    modifiers = 0
    key_vk: int | None = None
    for raw in text.split("+"):
        token = raw.strip()
        if not token:
            raise ValueError(f"快捷键格式错误（存在空的按键片段）：{text!r}")
        modifier = _MODIFIER_ALIASES.get(token.lower())
        if modifier is not None:
            modifiers |= modifier
            continue
        vk = _parse_key(token)
        if vk is None:
            raise ValueError(f"无法识别的按键：{token}（{text}）")
        if key_vk is not None:
            raise ValueError(f"快捷键只能包含一个普通按键，但出现了多个：{text}")
        key_vk = vk
    if modifiers == 0:
        raise ValueError(f"快捷键必须包含至少一个修饰键（Ctrl/Alt/Shift/Win）：{text}")
    if key_vk is None:
        raise ValueError(f"快捷键缺少普通按键（字母、数字、F1-F24 等）：{text}")
    return HotkeySpec(modifiers, key_vk, format_hotkey(HotkeySpec(modifiers, key_vk, "")))

class HotkeyError(Exception):
    """热键注册失败；``winerror`` 为原始 Win32 错误码（无则 ``None``）。"""

    def __init__(self, message: str, winerror: int | None = None) -> None:
        super().__init__(message)
        self.message: str = message
        self.winerror: int | None = winerror

def _register_hotkey(hwnd: int | None, hotkey_id: int, spec: HotkeySpec) -> None:
    """调用 RegisterHotKey；成功返回，失败抛出中文 :class:`HotkeyError`。"""
    # 先带 MOD_NOREPEAT 注册：按住组合键时不重复触发
    if _user32.RegisterHotKey(hwnd, hotkey_id, spec.modifiers | MOD_NOREPEAT, spec.vk):
        return
    winerror = ctypes.get_last_error()
    # 不支持 MOD_NOREPEAT 时报 ERROR_INVALID_PARAMETER：去掉该标志重试一次；其余错误（含 1409）不重试
    if winerror == _ERROR_INVALID_PARAMETER:
        if _user32.RegisterHotKey(hwnd, hotkey_id, spec.modifiers, spec.vk):
            return
        winerror = ctypes.get_last_error()
    if winerror == _ERROR_HOTKEY_ALREADY_REGISTERED:
        raise HotkeyError("该快捷键已被其他程序占用，请换一个组合", winerror)
    raise HotkeyError(f"注册快捷键 {spec.text} 失败（Win32 错误码 {winerror}）", winerror)

class HotkeyManager:
    """管理一组全局热键；所有方法必须在 **同一个线程** 调用（注册/注销线程必须一致）。"""

    def __init__(self, hwnd: int | None = None) -> None:
        """``hwnd=None`` 时 ``WM_HOTKEY`` 投递到调用本对象方法的线程的消息队列。"""
        self._hwnd: int | None = hwnd
        self._registered: dict[int, HotkeySpec] = {}

    def register(self, spec: HotkeySpec | str, id: int | None = None) -> int:
        """注册热键并返回 id；``spec`` 可为文本。同一 id 已注册时先注销旧绑定再重绑。"""
        parsed = spec if isinstance(spec, HotkeySpec) else parse_hotkey(spec)
        if not parsed.modifiers & (MOD_ALT | MOD_CONTROL | MOD_SHIFT | MOD_WIN):
            raise HotkeyError(f"快捷键必须包含至少一个修饰键（Ctrl/Alt/Shift/Win）：{parsed.text}")
        if not 1 <= parsed.vk <= 0xFF:
            raise HotkeyError(f"无效的虚拟键码：0x{parsed.vk:X}")
        # 自动 id 落在应用自定义范围 0xB000-0xBFFF（避开 DLL 保留区 0xC000-0xFFFF）
        hotkey_id = int(id) if id is not None else max(0xB000, max(self._registered, default=0) + 1)
        self.unregister(hotkey_id)  # 同一 id 重复注册 = 重新绑定：先注销旧绑定
        _register_hotkey(self._hwnd, hotkey_id, parsed)
        self._registered[hotkey_id] = parsed
        return hotkey_id

    def unregister(self, id: int) -> None:
        """注销一个热键：先摘除记录再调用 Win32，保证每个 id 只注销一次、绝不抛异常。"""
        if self._registered.pop(id, None) is None:
            return
        try:
            # 必须与 RegisterHotKey 在同一线程执行；失败（如线程已退出）直接忽略
            _user32.UnregisterHotKey(self._hwnd, id)
        except Exception:  # noqa: BLE001 - 幂等语义要求吞掉所有异常
            pass

    def unregister_all(self) -> None:
        """注销本管理器注册的所有热键（幂等，绝不抛异常）。"""
        for hotkey_id in list(self._registered):
            self.unregister(hotkey_id)

    def current(self) -> dict[int, HotkeySpec]:
        """返回当前已注册热键的快照副本 ``{id: spec}``。"""
        return dict(self._registered)

class HotkeyListener(threading.Thread):
    """独立线程版热键监听器（不依赖 Qt，供 Stage-1 CLI 宿主使用）。

    热键在本线程内部注册；线程用 ``GetMessageW`` 阻塞等待（空闲 0 CPU），``stop()`` 通过
    ``PostThreadMessageW(WM_QUIT)`` 唤醒线程并在退出前注销热键。
    """

    def __init__(self, spec: HotkeySpec | str, callback: Callable[[int], None], *,
                 name: str = "tg2qq-hotkey") -> None:
        super().__init__(name=name, daemon=True)
        self._spec = spec if isinstance(spec, HotkeySpec) else parse_hotkey(spec)
        self._callback = callback
        self._thread_id = 0
        self._error: HotkeyError | None = None
        # 不能命名为 _started：threading.Thread 内部就用 _started(Event)，覆盖会让 start()/is_alive() 崩溃
        self._start_guard = False
        self._quit_posted = False
        self._ready = threading.Event()
        self._stop_event = threading.Event()
        self._cond = threading.Condition()
        self._press_count = 0

    def start(self) -> None:
        """启动监听线程；注册失败时把 :class:`HotkeyError` 抛到调用者线程。"""
        if self._start_guard:
            return
        self._start_guard = True
        super().start()
        self._ready.wait(3.0)
        if self._error is not None:
            raise self._error

    def run(self) -> None:
        """线程主体：建队列 -> 注册热键 -> GetMessageW 循环 -> 退出前注销。"""
        self._thread_id = _kernel32.GetCurrentThreadId()
        # 先 PeekMessageW 强制创建本线程消息队列：队列不存在时 PostThreadMessageW 会失败，
        # 建好队列才能保证 stop() 的 WM_QUIT 一定投递成功。
        msg = _MSG()
        _user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, _PM_NOREMOVE)
        manager = HotkeyManager()
        try:
            hotkey_id = manager.register(self._spec)
        except HotkeyError as exc:
            self._error = exc
            self._ready.set()
            return
        self._ready.set()
        try:
            while not self._stop_event.is_set():
                # 阻塞等待本线程消息队列：WM_HOTKEY 由 RegisterHotKey(hwnd=NULL) 投递至此
                ret = _user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret == 0 or ret == -1:  # 0 = WM_QUIT，-1 = 取消息出错
                    break
                if msg.message == WM_HOTKEY:
                    self._dispatch_press(int(msg.wParam))
        finally:
            # 必须在注册它的同一线程注销，且每个 id 只注销一次
            manager.unregister(hotkey_id)

    def _dispatch_press(self, hotkey_id: int) -> None:
        """记录一次按下并调用回调；回调异常不能杀死消息循环。"""
        with self._cond:
            self._press_count += 1
            self._cond.notify_all()
        try:
            self._callback(hotkey_id)
        except Exception:  # noqa: BLE001 - 用户回调的 bug 不应终止热键线程
            traceback.print_exc()

    def wait_pressed(self, timeout: float | None = None) -> bool:
        """阻塞等待下一次按下，超时返回 False（CLI 便捷用法）。"""
        with self._cond:
            baseline = self._press_count
            return self._cond.wait_for(lambda: self._press_count != baseline, timeout)

    def stop(self, timeout: float = 2.0) -> None:
        """线程安全、幂等地停止监听：投递 WM_QUIT 并等待线程退出；绝不抛异常。"""
        try:
            self._stop_event.set()
            if self.is_alive() and not self._quit_posted:
                thread_id = self._thread_id
                if not thread_id:  # 线程刚启动、还没记录 tid：等它完成注册
                    self._ready.wait(1.0)
                    thread_id = self._thread_id
                if thread_id:
                    self._quit_posted = True
                    _user32.PostThreadMessageW(thread_id, _WM_QUIT, 0, 0)
            if self.is_alive() and threading.current_thread() is not self:
                self.join(timeout)
        except Exception:  # noqa: BLE001 - stop() 的幂等语义要求绝不抛出
            pass

def _msg_from_native(message: object) -> _MSG | None:
    """把 nativeEventFilter 的 ``void*`` 参数转成 ``_MSG`` 视图（拿不到返回 None）。

    PySide6 版本差异：``message`` 可能是整数地址（6.x 常见），也可能是指向 MSG 的 PyCapsule。
    """
    address = 0
    try:
        address = int(message)  # 整数地址；sip.voidptr 之类也支持 int()
    except (TypeError, ValueError):
        # PyCapsule 版本：用 CPython C API 先读真实 capsule 名，再取裸指针，避免猜名字
        pythonapi = ctypes.pythonapi
        try:
            pythonapi.PyCapsule_GetName.argtypes = (ctypes.py_object,)
            pythonapi.PyCapsule_GetName.restype = ctypes.c_char_p
            pythonapi.PyCapsule_GetPointer.argtypes = (ctypes.py_object, ctypes.c_char_p)
            pythonapi.PyCapsule_GetPointer.restype = ctypes.c_void_p
            name = pythonapi.PyCapsule_GetName(message)
            address = int(pythonapi.PyCapsule_GetPointer(message, name) or 0)
        except (AttributeError, TypeError, ValueError):
            return None
    try:
        return _MSG.from_address(address) if address else None
    except (ValueError, OSError, TypeError):
        return None

def create_qt_native_filter(callback: Callable[[int], None],
                            spec: HotkeySpec | str | None = None) -> object:
    """创建 PySide6 原生事件过滤器（把 WM_HOTKEY 桥接到 ``callback``）。

    必须在 GUI 线程调用并安装（原因见模块文档第 2 条）::

        filt = create_qt_native_filter(on_hotkey, "Alt+E")
        QCoreApplication.instance().installNativeEventFilter(filt)

    返回对象提供 ``.register(spec)``（重绑）、``.unregister()``、``.spec`` 与 ``.set_spec_callback(cb)``，
    供设置对话框刷新界面；PySide6 在本函数内部才延迟导入。
    """
    from PySide6.QtCore import QAbstractNativeEventFilter, QByteArray

    class _QtHotkeyFilter(QAbstractNativeEventFilter):
        """WM_HOTKEY -> Python 回调的 QAbstractNativeEventFilter 实现。"""

        def __init__(self) -> None:
            super().__init__()
            # hwnd=None：WM_HOTKEY 投递到创建本对象的 GUI 线程队列（故必须在 GUI 线程创建）
            self._manager = HotkeyManager()
            self._hotkey_id = 0
            self._spec: HotkeySpec | None = None
            self._callback = callback
            self.spec_changed_callback: Callable[[HotkeySpec | None], None] | None = None

        @property
        def spec(self) -> HotkeySpec | None:
            """当前绑定的热键；未绑定时为 ``None``。"""
            return self._spec

        def set_spec_callback(self, callback_: Callable[[HotkeySpec | None], None] | None) -> None:
            """设置热键变化通知回调；设置后立即以当前规格回调一次，便于 UI 同步。"""
            self.spec_changed_callback = callback_
            if callback_ is not None:
                callback_(self._spec)

        def register(self, spec_: HotkeySpec | str) -> int:
            """（重新）绑定热键并返回 id；旧热键先注销，组合键被占用则抛 HotkeyError。"""
            parsed = spec_ if isinstance(spec_, HotkeySpec) else parse_hotkey(spec_)
            self.unregister()
            self._hotkey_id = self._manager.register(parsed)
            self._spec = parsed
            if self.spec_changed_callback is not None:
                self.spec_changed_callback(parsed)
            return self._hotkey_id

        def unregister(self) -> None:
            """注销当前热键（幂等，绝不抛异常）。"""
            self._manager.unregister_all()
            self._hotkey_id = 0
            self._spec = None

        def nativeEventFilter(self, eventType: QByteArray, message: object) -> bool:
            """PySide6 回调：只消费 WM_HOTKEY（返回 True），其余消息一律返回 False。"""
            try:
                event_type = bytes(eventType)
            except Exception:  # noqa: BLE001 - 异常的事件类型视为不处理
                return False
            # Windows 平台 Qt 以这两种 eventType 派发原生消息
            if event_type not in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
                return False
            msg = _msg_from_native(message)
            if msg is None or msg.message != WM_HOTKEY:
                return False
            try:
                self._callback(int(msg.wParam))
            except Exception:  # noqa: BLE001 - 回调异常不应影响 Qt 事件循环
                traceback.print_exc()
            return True

    filt = _QtHotkeyFilter()
    if spec is not None:
        filt.register(spec)
    return filt
