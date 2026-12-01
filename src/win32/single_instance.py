"""单实例运行锁：防止用户重复双击开出多个托盘图标。

规格书 §6.1 要求用命名互斥量 ``CreateMutexW`` 实现。但"检测到已运行"之后还有第二半需求：
**要能唤起已有实例**（而不是只弹个"已在运行"就退出）。常见做法有三种：

1. 按窗口标题 ``FindWindowW`` 找窗口再 ``PostMessage`` —— 脆弱：面板可能是隐藏的，
   标题也可能被改，而且隐藏窗口收不到某些消息；
2. 用 ``WM_COPYDATA`` 传参 —— 需要对方有窗口过程，同样受上面限制；
3. **命名事件（``CreateEventW``）+ 监听线程** —— 不依赖任何窗口状态，
   第二个实例 ``SetEvent`` 一下，第一个实例的等待线程立刻醒来执行回调。

这里用第 3 种：互斥量负责"唯一性判定"，命名事件负责"唤起"。

为什么必须是**命名**内核对象且要显式关闭句柄
--------------------------------------------
* 未命名对象只在进程内可见，跨进程判断不了"是否已有实例"；
* 句柄不关的话进程退出时内核对象可能残留（虽然 Windows 会回收，但显式关闭更干净，
  也便于我们自己在测试里反复 acquire/release）。
"""

from __future__ import annotations

import ctypes
import threading
import time
from ctypes import wintypes
from typing import Callable, Optional

__all__ = [
    "ACTIVATE_EVENT_NAME",
    "MUTEX_NAME",
    "SingleInstance",
    "SingleInstanceError",
]

#: 互斥量名（规格书 §6.1 指定）
MUTEX_NAME = "TG2QQ_StickerPanel_SingleInstance"

#: 唤起事件名（与互斥量配套）
ACTIVATE_EVENT_NAME = "TG2QQ_StickerPanel_Activate"

_ERROR_ALREADY_EXISTS = 183
_EVENT_MODIFY_STATE = 0x0002
_SYNCHRONIZE = 0x00100000

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
_kernel32.CreateMutexW.restype = wintypes.HANDLE
_kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
_kernel32.CreateEventW.restype = wintypes.HANDLE
_kernel32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
_kernel32.OpenEventW.restype = wintypes.HANDLE
_kernel32.SetEvent.argtypes = [wintypes.HANDLE]
_kernel32.SetEvent.restype = wintypes.BOOL
_kernel32.ResetEvent.argtypes = [wintypes.HANDLE]
_kernel32.ResetEvent.restype = wintypes.BOOL
_kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_kernel32.WaitForSingleObject.restype = wintypes.DWORD
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL


class SingleInstanceError(RuntimeError):
    """单实例机制初始化失败（例如内核对象创建被拒绝）。"""


class SingleInstance:
    """命名互斥量 + 命名事件的单实例封装。

    :param mutex_name: 互斥量名，默认 :data:`MUTEX_NAME`。
    :param event_name: 唤起事件名，默认 :data:`ACTIVATE_EVENT_NAME`。

    典型用法::

        guard = SingleInstance()
        if not guard.acquire():
            guard.signal_existing()      # 已有实例 → 唤醒它，然后自己退出
            return 1
        guard.start_listener(lambda: panel.show_at_cursor())
        ...
        guard.release()
    """

    def __init__(
        self,
        mutex_name: str = MUTEX_NAME,
        event_name: str = ACTIVATE_EVENT_NAME,
    ) -> None:
        self._mutex_name = mutex_name
        self._event_name = event_name
        self._mutex: Optional[int] = None
        self._event: Optional[int] = None
        self._listener: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._acquired = False

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #

    def acquire(self) -> bool:
        """申请成为唯一实例。

        :returns: ``True`` 表示本进程是第一个实例；``False`` 表示已有实例在运行。
        :raises SingleInstanceError: 内核对象创建失败（极少见，通常是权限问题）。
        """
        if self._acquired:
            return True

        ctypes.set_last_error(0)
        mutex = _kernel32.CreateMutexW(None, False, self._mutex_name)
        error = ctypes.get_last_error()
        if not mutex:
            raise SingleInstanceError(f"创建互斥量失败（Win32 错误码 {error}）")

        if error == _ERROR_ALREADY_EXISTS:
            # 别的进程已经持有同名互斥量 → 我们不是唯一实例
            _kernel32.CloseHandle(mutex)
            return False

        # 我们是第一个实例：顺手把唤起事件建出来，供后续实例触发
        event = _kernel32.CreateEventW(None, False, False, self._event_name)
        if not event:
            error = ctypes.get_last_error()
            _kernel32.CloseHandle(mutex)
            raise SingleInstanceError(f"创建唤起事件失败（Win32 错误码 {error}）")

        self._mutex = int(mutex)
        self._event = int(event)
        self._acquired = True
        return True

    def release(self) -> None:
        """停止监听并关闭内核对象（幂等）。"""
        self._stop.set()
        listener = self._listener
        self._listener = None
        if listener is not None and listener.is_alive():
            # 用一个"假触发"把 wait 唤醒，避免要等超时
            self.signal_existing()
            listener.join(timeout=2.0)

        for handle_attr in ("_event", "_mutex"):
            handle = getattr(self, handle_attr)
            if handle:
                _kernel32.CloseHandle(wintypes.HANDLE(handle))
                setattr(self, handle_attr, None)
        self._acquired = False

    # ------------------------------------------------------------------ #
    # 唤起
    # ------------------------------------------------------------------ #

    def signal_existing(self) -> bool:
        """通知已有实例"用户又启动了一次"，让它把面板弹出来。

        第二个实例自己并不持有事件句柄（它没 acquire 成功），所以这里用
        ``OpenEventW`` 按名字打开再 ``SetEvent``。
        """
        handle = self._event
        opened = False
        if not handle:
            handle = _kernel32.OpenEventW(_EVENT_MODIFY_STATE | _SYNCHRONIZE, False, self._event_name)
            opened = bool(handle)
        if not handle:
            return False
        try:
            return bool(_kernel32.SetEvent(wintypes.HANDLE(handle)))
        finally:
            if opened:
                _kernel32.CloseHandle(wintypes.HANDLE(handle))

    def start_listener(self, callback: Callable[[], None]) -> None:
        """在后台线程等待唤起事件；每次被触发就调用 ``callback``。

        用 ``WaitForSingleObject`` 阻塞等待 + 有限超时，既不是忙轮询，
        也能在 :meth:`release` 时因 ``_stop`` 置位而尽快退出。
        """
        if not self._acquired or not self._event:
            return
        if self._listener is not None and self._listener.is_alive():
            return

        event_handle = self._event

        def _loop() -> None:
            while not self._stop.is_set():
                # 500ms 超时只为能及时响应 _stop；不是轮询，绝大多数时间都阻塞在内核里
                result = _kernel32.WaitForSingleObject(wintypes.HANDLE(event_handle), 500)
                if self._stop.is_set():
                    return
                if result == 0:  # WAIT_OBJECT_0：事件被触发
                    try:
                        callback()
                    except Exception:  # noqa: BLE001 - 回调异常不能杀死监听线程
                        pass

        listener = threading.Thread(target=_loop, name="tg2qq-single-instance", daemon=True)
        listener.start()
        self._listener = listener

    # ------------------------------------------------------------------ #
    # 诊断
    # ------------------------------------------------------------------ #

    @property
    def is_acquired(self) -> bool:
        """本对象是否已成功持有唯一实例锁。"""
        return self._acquired

    def __enter__(self) -> "SingleInstance":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()
        return None
