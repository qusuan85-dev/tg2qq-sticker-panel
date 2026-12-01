"""全局热键桥：把 Win32 热键线程的回调安全地接到 Qt 主线程。

为什么不用 ``QAbstractNativeEventFilter``
----------------------------------------
规格书 §5.3.4 建议用 ``QAbstractNativeEventFilter`` 消费 ``WM_HOTKEY``。
但实测（Qt 6.12 / Windows 11）发现一个**致命平台限制**：

    当应用不存在"当前可见的顶层窗口"时，Qt 的 Windows 事件调度器
    根本不会把线程消息交给 nativeEventFilter。

实测矩阵（同一份代码、同一组合键 Alt+E）：

==========================  ==========================
场景                        是否收到 WM_HOTKEY
==========================  ==========================
只有 QApplication（无窗口）   ❌
有窗口但隐藏（winId 已建）    ❌
只有托盘图标                  ❌
窗口 show 过又 hide           ❌
窗口可见                      ✅
窗口挪到屏幕外但可见          ✅
==========================  ==========================

这正是本产品的**主场景**：程序常驻托盘、面板平时隐藏，靠热键呼出。
若依赖 nativeEventFilter，用户会发现"热键完全没反应"——而且没有任何报错。

方案
----
改用一个独立线程跑 ``HotkeyListener``（``RegisterHotKey`` + 阻塞式 ``GetMessageW``）。
阻塞等待不消耗 CPU（不是轮询），且与窗口是否可见完全解耦；
按键回调通过 Qt 信号发回主线程，由 ``Qt.QueuedConnection`` 自动完成线程封送。

``hotkey.create_qt_native_filter`` 仍然保留：如果将来程序常驻一个可见窗口
（例如改成主窗口形态），它依然是更省一个线程的方案。只是不能作为唯一依赖。
"""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import Q_ARG, QMetaObject, QObject, Qt, Signal, Slot

from ..win32 import hotkey as win_hotkey

__all__ = ["HotkeyBridge"]


class HotkeyBridge(QObject):
    """把全局热键封装成一个可 start/stop/rebind 的 Qt 对象。

    信号：
      * :attr:`pressed` —— 热键被按下，携带 hotkey id
      * :attr:`error` —— 注册失败，携带中文原因（不抛异常，避免打断启动）
    """

    pressed = Signal(int)
    error = Signal(str)

    def __init__(self, spec_text: str, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._spec_text = spec_text
        self._listener: Optional[win_hotkey.HotkeyListener] = None
        self._last_error: str = ""

    # ------------------------------------------------------------------ #
    # 属性
    # ------------------------------------------------------------------ #

    @property
    def spec_text(self) -> str:
        """当前绑定/尝试绑定的热键文本。"""
        return self._spec_text

    @property
    def last_error(self) -> str:
        """最近一次注册失败的中文原因（成功时为空串）。"""
        return self._last_error

    @property
    def is_running(self) -> bool:
        """监听线程是否存活。"""
        return self._listener is not None and self._listener.is_alive()

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #

    def start(self, spec_text: Optional[str] = None) -> bool:
        """启动（或更换组合键后重启）热键监听。

        :returns: 是否注册成功。失败时发出 :attr:`error` 信号并返回 False，
            调用方应继续运行（用户多半只需要换一个组合键）。
        """
        if spec_text is not None:
            self._spec_text = spec_text
        self.stop()

        try:
            spec = win_hotkey.parse_hotkey(self._spec_text)
        except ValueError as exc:
            self._last_error = str(exc)
            self.error.emit(self._last_error)
            return False

        listener = win_hotkey.HotkeyListener(spec, self._on_pressed)
        try:
            listener.start()
        except win_hotkey.HotkeyError as exc:
            self._last_error = getattr(exc, "message", str(exc))
            self.error.emit(self._last_error)
            return False
        except Exception as exc:  # noqa: BLE001 - 兜底，绝不让启动崩溃
            self._last_error = f"{type(exc).__name__}: {exc}"
            self.error.emit(self._last_error)
            return False

        self._listener = listener
        self._last_error = ""
        return True

    def stop(self) -> None:
        """停止监听并注销热键（幂等，绝不抛异常）。"""
        listener = self._listener
        self._listener = None
        if listener is not None:
            try:
                listener.stop()
            except Exception:  # noqa: BLE001 - stop 的幂等语义
                pass

    def rebind(self, spec_text: str) -> bool:
        """设置页改快捷键后重新绑定（等价于 ``start(spec_text)``）。"""
        return self.start(spec_text)

    # ------------------------------------------------------------------ #
    # 内部
    # ------------------------------------------------------------------ #

    def _on_pressed(self, hotkey_id: int) -> None:
        """在热键线程里被调用：把事件"排队"投递到 GUI 线程，绝不直接碰控件。

        为什么不能在这里直接 ``self.pressed.emit(...)``：
        ``Signal.emit`` 的执行线程取决于**接收方**。若调用方写成
        ``bridge.pressed.connect(lambda: panel.toggle())``，这个 lambda 没有 QObject
        上下文，Qt 会按 DirectConnection 处理 —— 于是 ``panel.toggle()`` 会在**热键线程**
        里执行。跨线程操作 Qt 控件是未定义行为，实测表现是"不报错、窗口也不出现"。
        ``QMetaObject.invokeMethod`` 是显式排队调用（QueuedConnection），执行线程固定为
        ``self`` 所在的 GUI 线程，从根上避免该问题。
        """
        QMetaObject.invokeMethod(
            self, "_emit_pressed", Qt.ConnectionType.QueuedConnection, Q_ARG(int, int(hotkey_id))
        )

    @Slot(int)
    def _emit_pressed(self, hotkey_id: int) -> None:
        """在 GUI 线程里真正发射信号。"""
        self.pressed.emit(hotkey_id)
