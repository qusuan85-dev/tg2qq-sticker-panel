"""托盘图标与右键菜单（Windows 桌面端常驻入口）。

职责边界：只做"系统托盘"这一层（图标 / 右键菜单 / 开机自启注册表读写），**不 import**
``floating_panel`` / ``manager_dialog`` —— 面板与设置窗口由 ``main.py`` 通过构造参数传入的
回调接入。因此本模块可以在 headless（``QT_QPA_PLATFORM=offscreen``）环境里单独实例化、
直接断言菜单结构，不需要拉起整套 UI。

Windows 关键坑（改代码前逐条确认）：
1. ``QSystemTrayIcon.isSystemTrayAvailable()`` 在无桌面会话时返回 False（CI / offscreen /
   explorer.exe 重启中）。此时 ``show()`` 不报错但图标不出现，``__init__`` 必须照常建好
   菜单 —— 否则主窗口还活着，用户却连"退出"都点不到。
2. ``HKCU\\...\\Run`` 的值是**一整条命令行字符串**，Windows 只按空格切分，含空格的路径
   必须用双引号包住，否则路径被空格截断、开机报"找不到文件"（自启最常见的一类 bug）。
3. ``QAction`` 的 ``toggled`` 会因**程序化**改状态而发射；"自启写入失败要回滚勾选"必须用
   ``blockSignals()`` 包住，否则回滚再次触发槽函数，形成开关死循环（并反复弹失败提示）。
4. "退出"不能在菜单槽里直接 ``QApplication.quit()``：此刻菜单正在析构、托盘图标销毁时机
   不可控，容易残留任务栏幽灵图标。用 ``QTimer.singleShot(0, ...)`` 推到本轮事件循环之后，
   先摘图标再 quit。
"""

from __future__ import annotations

import sys
import traceback
import winreg
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QObject, Qt, QTimer, QUrl
from PySide6.QtGui import (QAction, QBrush, QColor, QDesktopServices, QIcon, QPainter,
                           QPen, QPixmap)
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from ..config import data_dir, is_frozen, program_dir, resources_dir
from ..models import AppConfig
from ..win32.hotkey import parse_hotkey
from .theme import C, icon

__all__ = ["AUTOSTART_KEY_PATH", "AUTOSTART_VALUE_NAME", "TrayIcon",
           "autostart_command", "is_autostart_enabled", "set_autostart"]

#: 开机自启键：HKCU 分支不需要管理员权限，也不影响其它用户
AUTOSTART_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
#: Run 键下的值名（ASCII，避免中文值名在部分系统工具里显示异常）
AUTOSTART_VALUE_NAME = "TG2QQ_StickerPanel"
#: 热键文本兜底值（与 models.CONFIG_DEFAULTS["hotkey"] 一致）
_DEFAULT_HOTKEY = "Alt+E"
#: 菜单里修饰键的大小写：parse_hotkey 输出全大写（CTRL+ALT+Q），全大写标签太吵
_MODIFIER_CASE = {"CTRL": "Ctrl", "ALT": "Alt", "SHIFT": "Shift", "WIN": "Win"}


def _quote(value: str | Path) -> str:
    """把路径包进双引号 —— 含空格的路径不加引号是自启失败的头号原因。"""
    return f'"{value}"'


def autostart_command() -> str:
    """返回要写进 Run 键的完整命令行，必须与"当前进程是怎么起来的"完全一致。

    * 打包后（PyInstaller，``sys.frozen``）：直接启动 exe 自身；
    * 源码运行：用**同一个**解释器再带上 ``main.py`` 的绝对路径，
      否则开机时 PATH 里的 python 可能不是装了依赖的那一个。
    """
    if is_frozen():
        return _quote(str(Path(sys.executable).resolve()))
    entry = (program_dir() / "main.py").resolve()
    return f"{_quote(str(Path(sys.executable).resolve()))} {_quote(str(entry))}"


def is_autostart_enabled() -> bool:
    """当前用户是否已启用开机自启；任何读取失败都视为"未启用"，绝不抛异常。"""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY_PATH, 0,
                            winreg.KEY_READ) as key:
            value, _kind = winreg.QueryValueEx(key, AUTOSTART_VALUE_NAME)
    except OSError:  # 键/值不存在、无权读取、注册表被策略锁定
        return False
    return bool(str(value).strip())


def set_autostart(enabled: bool) -> bool:
    """开启/关闭开机自启，返回是否成功；不抛异常，失败由调用方提示用户。

    关闭时"值本来就不存在"不算失败（幂等），否则用户连点两次开关就会看到误报。
    """
    try:
        if enabled:
            command = autostart_command()
            # CreateKeyEx：极精简的系统镜像里 Run 键可能不存在，不能假设它一定在
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY_PATH, 0,
                                    winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, AUTOSTART_VALUE_NAME, 0, winreg.REG_SZ, command)
        else:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY_PATH, 0,
                                    winreg.KEY_SET_VALUE) as key:
                    try:
                        winreg.DeleteValue(key, AUTOSTART_VALUE_NAME)
                    except FileNotFoundError:
                        pass  # 值不存在 = 已经是"未启用"状态
            except FileNotFoundError:
                pass  # 连 Run 键都没有，同样等价于未启用
        return True
    except OSError:
        return False


def _fallback_icon() -> QIcon:
    """代码内绘制占位图标（资源缺失时兜底，绝不返回空 QIcon）。"""
    size = 64
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(QColor("#2AABEE")))  # Telegram 品牌蓝
        painter.drawRoundedRect(2, 2, size - 4, size - 4, 16, 16)
        painter.setBrush(QBrush(QColor("#FFFFFF")))
        painter.drawRoundedRect(14, 14, 28, 28, 8, 8)  # 白色"贴纸"方块
        painter.setPen(QPen(QColor("#FFFFFF"), 6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawLine(36, 47, 52, 47)  # 右下角"可撕下"的折角提示
    finally:
        painter.end()
    return QIcon(pixmap)


def _load_tray_icon() -> QIcon:
    """加载 ``resources/icons/app.ico``；文件缺失或损坏时用绘制图标兜底。"""
    try:
        icon_path = resources_dir() / "icons" / "app.ico"
        if icon_path.is_file():
            icon = QIcon(str(icon_path))
            if not icon.isNull():
                return icon
    except Exception:  # noqa: BLE001 - 图标问题绝不能让托盘构造失败
        traceback.print_exc()
    return _fallback_icon()


def _tray_available() -> bool:
    """系统托盘当前是否可用（独立函数便于测试打补丁，不影响真实逻辑）。"""
    try:
        return QSystemTrayIcon.isSystemTrayAvailable()
    except Exception:  # noqa: BLE001 - 平台插件异常时按"不可用"处理
        return False


def _hotkey_display(text: str) -> str:
    """热键文本 -> 菜单展示文本：``"ctrl+alt+q"`` 显示为 ``"Ctrl+Alt+Q"``。

    合法文本走 :func:`parse_hotkey` 的规范化结果（统一按键别名与修饰键顺序），只把修饰键
    改回 Title 大小写以贴合中文界面观感；非法文本原样返回 —— config.json 被手工改坏时由
    设置窗口给出中文报错，托盘标签不应跟着崩掉。
    """
    raw = (text or "").strip()
    if not raw:
        return _DEFAULT_HOTKEY
    try:
        canonical = parse_hotkey(raw).text
    except ValueError:
        return raw
    return "+".join(_MODIFIER_CASE.get(part, part) for part in canonical.split("+"))


def _call_safely(callback: Callable[[], None]) -> None:
    """调用外部回调；回调抛异常只打印堆栈，不让托盘和 Qt 事件循环一起挂掉。"""
    try:
        callback()
    except Exception:  # noqa: BLE001 - 用户回调的 bug 不应终止事件循环
        traceback.print_exc()


class TrayIcon(QSystemTrayIcon):
    """系统托盘图标 + 右键菜单。

    菜单顺序固定：呼出面板 / 导入与设置… / 打开数据目录 / 开机自启 / 退出。
    所有回调都在 GUI 线程**同步**执行，回调里只应"投递任务"（例如显示窗口），
    本模块自身不做任何耗时操作 —— Qt 事件循环一旦被堵住，托盘与热键会一起失去响应。
    """

    def __init__(
        self,
        config: AppConfig,
        *,
        on_toggle_panel: Callable[[], None],
        on_open_manager: Callable[[], None],
        on_sync_to_phone: Callable[[], None] | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._on_toggle_panel = on_toggle_panel
        self._on_open_manager = on_open_manager
        self._on_sync_to_phone = on_sync_to_phone
        self._shutdown = False
        self._hotkey_text = _hotkey_display(config.hotkey)
        self._menu = QMenu()
        self._build_menu()
        self.setIcon(_load_tray_icon())
        self._update_tooltip()
        self.setContextMenu(self._menu)
        # 菜单弹出前再同步一次：数据目录可能刚被导入流程创建、自启可能被外部工具改过
        self._menu.aboutToShow.connect(self._sync_actions)
        self.activated.connect(self._on_activated)
        # 托盘不可用（offscreen/headless）时不 show：Qt 会打印告警，而菜单依旧可测
        if _tray_available():
            self.show()

    def _build_menu(self) -> None:
        """按规格顺序建菜单；QAction 以 self 为父对象，避免被 Python GC 提前回收。"""
        self._action_toggle = self._add_action(
            f"呼出面板 ({self._hotkey_text})", self._on_toggle_panel, "grid")
        self._menu.addSeparator()
        self._action_manager = self._add_action("导入与设置…", self._on_open_manager, "settings")
        if self._on_sync_to_phone is not None:
            self._action_sync = self._add_action("同步到手机…", self._on_sync_to_phone, "phone")
        self._action_data_dir = self._add_action("打开数据目录", self._open_data_dir, "folder_open")
        self._action_autostart = QAction("开机自启", self)
        self._action_autostart.setCheckable(True)
        self._action_autostart.setIcon(icon("bolt", C.TEXT_2, 14))
        self._action_autostart.toggled.connect(self._on_autostart_toggled)
        self._menu.addAction(self._action_autostart)
        self._menu.addSeparator()
        self._action_quit = self._add_action("退出", self._quit, "close")
        self._sync_actions()

    def _add_action(self, text: str, callback: Callable[[], None],
                    glyph: str = "") -> QAction:
        """追加一条普通动作；信号带 ``checked`` 参数，用默认参数吞掉。

        图标是"菜单里唯一的视觉锚点"：暗色托盘菜单如果全是纯文字，扫读全靠猜。
        """
        action = QAction(text, self)
        if glyph:
            action.setIcon(icon(glyph, C.TEXT_2, 14))
        action.triggered.connect(lambda _checked=False: _call_safely(callback))
        self._menu.addAction(action)
        return action

    def _sync_actions(self) -> None:
        """刷新"打开数据目录"可用性与"开机自启"勾选状态（与注册表实时对齐）。"""
        target = data_dir()
        exists = target.is_dir()
        self._action_data_dir.setEnabled(exists)
        hint = "" if exists else f"数据目录尚不存在：{target}（导入一套贴纸后会自动创建）"
        self._action_data_dir.setToolTip(hint)
        self._action_data_dir.setStatusTip(hint)
        # blockSignals：程序化设置勾选不能触发 toggled，否则会反向写注册表
        self._action_autostart.blockSignals(True)
        self._action_autostart.setChecked(is_autostart_enabled())
        self._action_autostart.blockSignals(False)

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        """托盘左键单击（Trigger）等同"呼出面板"；右键由 contextMenu 负责。"""
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            _call_safely(self._on_toggle_panel)

    def _open_data_dir(self) -> None:
        """用资源管理器打开数据目录；目录不存在时给中文提示而不弹空窗口。"""
        target = data_dir()
        if not target.is_dir():
            self.notify("数据目录不存在", f"未找到 {target}，请先导入一套贴纸。")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def _on_autostart_toggled(self, checked: bool) -> None:
        """用户点了"开机自启"：写注册表；失败则回滚勾选并明确告知用户。"""
        if set_autostart(checked):
            return
        self._action_autostart.blockSignals(True)
        self._action_autostart.setChecked(not checked)
        self._action_autostart.blockSignals(False)
        self.notify(
            "开机自启设置失败",
            "无法写入注册表 HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run，"
            "请检查安全软件拦截或当前用户权限后重试。",
        )

    def _quit(self) -> None:
        """"退出"：不写盘（配置已随设置页保存），延迟到事件循环下一轮再退出。"""
        QTimer.singleShot(0, self._request_quit)

    def _request_quit(self) -> None:
        """延时执行：先摘掉托盘图标再 quit，避免任务栏残留幽灵图标。"""
        self.shutdown()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def set_config(self, config: AppConfig) -> None:
        """设置窗口保存后刷新托盘：热键标签、tooltip、菜单状态都跟着 config 走。"""
        self.set_hotkey_text(config.hotkey)
        self._sync_actions()

    def set_hotkey_text(self, text: str) -> None:
        """更新"呼出面板 (…)"标签与 tooltip；非法文本原样展示，绝不抛异常。"""
        self._hotkey_text = _hotkey_display(text)
        self._action_toggle.setText(f"呼出面板 ({self._hotkey_text})")
        self._update_tooltip()

    def notify(self, title: str, message: str, *, ms: int = 3000) -> None:
        """弹一条托盘气泡；托盘不可用或系统关闭通知时静默跳过，绝不抛异常。"""
        try:
            if _tray_available():
                self.showMessage(title, message, QSystemTrayIcon.MessageIcon.Information,
                                 max(int(ms), 0))
        except Exception:  # noqa: BLE001 - 通知失败不应影响主流程
            traceback.print_exc()

    def shutdown(self) -> None:
        """幂等清理：隐藏图标、断开信号、清空菜单（重复调用安全，绝不抛异常）。"""
        if self._shutdown:
            return
        self._shutdown = True
        try:
            self.activated.disconnect(self._on_activated)
        except (RuntimeError, TypeError):
            pass
        try:
            self.hide()
        except Exception:  # noqa: BLE001 - 退出路径上的异常一律吞掉
            pass
        try:
            self.setContextMenu(None)
            self._menu.clear()
        except Exception:  # noqa: BLE001
            pass

    def _update_tooltip(self) -> None:
        """按当前热键文本刷新托盘 tooltip。"""
        self.setToolTip(f"TG2QQ 贴纸面板 — 呼出快捷键 {self._hotkey_text}")
