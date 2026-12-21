"""程序入口：高 DPI 配置 → 托盘 → 悬浮面板 → 全局热键。

启动顺序是有讲究的，几条硬约束：

1. **高 DPI 设置必须在 ``QApplication`` 创建之前**（Qt 文档明确要求），否则
   Per-Monitor DPI Awareness 不生效，多屏不同缩放下鼠标坐标与面板位置会偏移；
2. **托盘/面板创建前必须先 ``ensure_data_dirs()``**，否则首次运行 save_config 会失败；
3. **热键必须在 GUI 线程注册**：``RegisterHotKey(hwnd=NULL)`` 把 ``WM_HOTKEY`` 投递到
   *注册它所在线程* 的消息队列，子线程注册的话 GUI 永远收不到（见 ``hotkey.py``）；
4. **``setQuitOnLastWindowClosed(False)``**：面板隐藏、设置窗口关闭都不该退出程序，
   只有托盘"退出"才真正结束。

本文件在阶段 3 只负责把 UI 接起来；单实例互斥锁、多屏防溢出细化、打包配置属于阶段 4。
"""

from __future__ import annotations

import sys
import time
import traceback
from pathlib import Path
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

APP_NAME = "TG2QQ 贴纸面板"


def _configure_high_dpi() -> None:
    """在 QApplication 之前配置高 DPI 行为（规格书 §6.5）。

    Qt 6 起高 DPI 缩放与高分辨率 pixmap 默认就是开启的
    （``AA_EnableHighDpiScaling`` / ``AA_UseHighDpiPixmaps`` 已废弃且恒为真），
    因此这里只需设置**缩放取整策略**：默认会把 125%/150% 四舍五入成 100%/200%，
    导致多屏不同缩放下面板尺寸与鼠标坐标对不上，``PassThrough`` 保留真实缩放比。
    """
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QGuiApplication

    QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )


def _resource_icon():
    """加载应用图标；缺失时返回 None（Qt 会用默认空图标，不崩溃）。"""
    from PySide6.QtGui import QIcon

    from src import config as app_config

    icon_path = app_config.resources_dir() / "icons" / "app.ico"
    if icon_path.is_file():
        icon = QIcon(str(icon_path))
        if not icon.isNull():
            return icon
    return None


class Application:
    """把配置、贴纸库、面板、托盘、热键组装成一个可运行的应用。"""

    def __init__(self) -> None:
        from PySide6.QtWidgets import QApplication

        from src import config as app_config
        from src.models import AppConfig
        from src.storage.library import PackStore
        from src.ui.floating_panel import FloatingPanel

        # 数据目录 + 便携标记（首次运行时自动创建）
        app_config.ensure_portable_flag()
        app_config.ensure_data_dirs()

        self.qt_app = QApplication(sys.argv)
        self.qt_app.setApplicationName(APP_NAME)
        self.qt_app.setApplicationDisplayName(APP_NAME)
        self.qt_app.setQuitOnLastWindowClosed(False)

        # 统一视觉层：Fusion + 暗色调色板 + 全局 QSS + 字体。
        # 必须在任何窗口创建之前装好，否则先建出来的控件会用系统默认样式快照。
        from src.ui import theme

        theme.install(self.qt_app)

        icon = _resource_icon()
        if icon is not None:
            self.qt_app.setWindowIcon(icon)

        self.config: AppConfig = app_config.load_config()
        self.store = PackStore()
        self.panel = FloatingPanel(self.config, self.store)
        if icon is not None:
            self.panel.setWindowIcon(icon)

        self._manager = None
        self._tray = None
        self._hotkey = None
        self._capture_hotkey = None          # V2：Alt+S 随手收图热键
        self._capture_ctl = None             # V2：剪贴板收图控制器
        self._sync_dialog = None             # V3：同步到手机弹窗

        self._build_tray()
        self._install_hotkey()
        self._install_capture_hotkey()
        self._wire_panel()
        self._schedule_first_run()
        self._check_environment_async()

    # ------------------------------------------------------------------ #
    # 组件装配
    # ------------------------------------------------------------------ #

    def _build_tray(self) -> None:
        """创建托盘图标（失败不影响主流程，只是没有托盘）。"""
        from src.ui.tray import TrayIcon

        icon = _resource_icon()
        try:
            self._tray = TrayIcon(
                self.config,
                on_toggle_panel=self.panel.toggle,
                on_open_manager=self.open_manager,
                on_sync_to_phone=self.open_sync_dialog,
            )
            if icon is not None:
                self._tray.setIcon(icon)
            self._tray.show()
            if getattr(sys, "frozen", False):
                from src.updater import Updater
                self._updater = Updater(self._tray)
        except Exception:  # noqa: BLE001 - 托盘不可用时仅记录
            traceback.print_exc()
            self._tray = None

    def _schedule_first_run(self) -> None:
        """首次启动引导：没有贴纸也没有 Token 时，自动打开"导入贴纸"页。

        否则新用户双击后只看到一个托盘图标，完全不知道该做什么。
        """
        try:
            has_packs = bool(self.store.list_packs())
            has_token = self.config.has_token
        except Exception:  # noqa: BLE001
            return
        if has_packs or has_token:
            return
        from PySide6.QtCore import QTimer

        QTimer.singleShot(600, self._open_manager_first_run)

    def _open_manager_first_run(self) -> None:
        """打开管理窗口并停在"导入贴纸"页。"""
        try:
            self.open_manager()
            if self._manager is not None:
                self._manager.open_import_tab()
        except Exception:  # noqa: BLE001
            traceback.print_exc()

    def _check_environment_async(self) -> None:
        """后台体检 ffmpeg（规格书 §6.2 要求启动时校验，缺失给明确指引）。

        为什么放后台线程：``check_ffmpeg()`` 要起 4 次 ffmpeg 子进程（version /
        encoders / decoders / filters），同步跑会让冷启动多 0.3~0.5 秒，
        与"3 秒内出现在托盘"的验收指标冲突。
        """
        import threading

        def _probe() -> None:
            try:
                from src.core import converter

                info = converter.check_ffmpeg()
            except Exception as exc:  # noqa: BLE001 - 缺 ffmpeg 时抛 ConversionError
                message = getattr(exc, "message", None) or str(exc)
                self._notify("转码组件缺失", message, ok=False)
                return
            if not info.ok:
                self._notify("转码组件异常", info.summary(), ok=False)

        threading.Thread(target=_probe, name="tg2qq-envcheck", daemon=True).start()

    def activate_from_second_instance(self) -> None:
        """用户重复启动程序时被唤起：把面板弹出来。

        这个方法**运行在单实例监听线程**里，所以不能直接操作控件，
        必须用 ``QMetaObject.invokeMethod`` 排队到 GUI 线程（同 hotkey_bridge 的处理）。
        """
        from PySide6.QtCore import QMetaObject, Qt

        try:
            # request_show 是 @Slot() 无参槽，不加 Q_ARG 才能匹配上
            QMetaObject.invokeMethod(
                self.panel, "request_show", Qt.ConnectionType.QueuedConnection
            )
        except Exception:  # noqa: BLE001
            pass

    def _install_hotkey(self) -> None:
        """注册全局热键。

        用 :class:`HotkeyBridge`（独立线程 + 阻塞 GetMessageW）而不是
        ``QAbstractNativeEventFilter``：Qt 在"没有可见顶层窗口"时不会把
        ``WM_HOTKEY`` 交给原生事件过滤器，而本产品平时只有托盘图标、面板隐藏，
        正是那个场景（详见 ``src/ui/hotkey_bridge.py`` 的实测矩阵）。
        注册失败（组合键被占用）只提示、不终止启动。
        """
        from src.ui.hotkey_bridge import HotkeyBridge

        # 注意：不能把 Application（纯 Python 对象）当 QObject 父对象传进去
        self._hotkey = HotkeyBridge(self.config.hotkey)
        self._hotkey.pressed.connect(self._on_hotkey_pressed)
        self._hotkey.error.connect(
            lambda message: self._notify("快捷键注册失败", f"{message}（可在设置里换一个组合）")
        )
        self._hotkey.start()
        if self._tray is not None:
            self._tray.set_hotkey_text(self.config.hotkey)

    def _on_hotkey_pressed(self, _hotkey_id: int) -> None:
        """热键回调（已在主线程）：切换面板显示。"""
        self.panel.toggle()

    # ------------------------------------------------------------------ #
    # V2：随手收图（Alt+S）
    # ------------------------------------------------------------------ #
    def _install_capture_hotkey(self) -> None:
        """注册「随手收图」全局热键（默认 Alt+S）。留空/none 表示关闭。"""
        from src.ui.capture_controller import CaptureController
        from src.ui.hotkey_bridge import HotkeyBridge

        self._capture_ctl = CaptureController(self.config, self.store)
        self._capture_ctl.captured.connect(self._on_capture_done)
        self._capture_ctl.failed.connect(lambda msg: self._notify("收图失败", msg, ok=False))
        self._capture_ctl.skipped.connect(lambda msg: self._notify("随手收图", msg))

        spec = (self.config.capture_hotkey or "").strip()
        if not spec or spec.lower() == "none":
            return
        self._capture_hotkey = HotkeyBridge(spec)
        self._capture_hotkey.pressed.connect(self._on_capture_pressed)
        self._capture_hotkey.error.connect(
            lambda message: self._notify(
                "收图快捷键注册失败", f"{message}（可在设置里换一个组合）"),)
        if not self._capture_hotkey.start():
            self._capture_hotkey = None

    def _on_capture_pressed(self, _hotkey_id: int) -> None:
        """收图热键回调（已在主线程）：读剪贴板并触发导入。"""
        if self._capture_ctl is not None:
            self._capture_ctl.capture()

    def _on_capture_done(self, outcome) -> None:
        """收图导入完成：提示结果并刷新面板/管理窗口。"""
        if outcome is None:
            return
        if outcome.added > 0:
            self._notify("已收录", f"已收录到【{outcome.pack_name}】：新增 {outcome.added} 张")
            try:
                self.panel.refresh()
            except Exception:  # noqa: BLE001
                pass
            if self._manager is not None:
                try:
                    self._manager.refresh()
                except Exception:  # noqa: BLE001
                    pass
        elif outcome.skipped_dup > 0:
            self._notify("随手收图", "表情已存在，已跳过")
        else:
            self._notify("随手收图", "没有可收录的图片")

    def _wire_panel(self) -> None:
        """面板信号连线。"""
        self.panel.open_manager_requested.connect(self.open_manager)
        self.panel.settings_requested.connect(self.open_settings)
        self.panel.config_changed.connect(self._on_panel_config_changed)
        self.panel.send_failed.connect(lambda msg: self._notify("发送失败", msg, ok=False))

    def _on_panel_config_changed(self, config) -> None:
        """面板内改了单击模式：同步给托盘并落盘。"""
        self.config = config
        if self._tray is not None:
            self._tray.set_config(config)

    # ------------------------------------------------------------------ #
    # 窗口
    # ------------------------------------------------------------------ #

    def open_settings(self) -> None:
        try:
            self.open_manager(settings=True)
        except Exception as exc:
            from PySide6.QtWidgets import QMessageBox
            QMessageBox.warning(None, "无法打开设置", f"{type(exc).__name__}: {exc}"[:300])

    def open_manager(self, *, settings=False) -> None:
        """懒创建并显示"导入与设置"窗口。"""
        from src.ui.manager_dialog import ManagerDialog

        if self._manager is None:
            self._manager = ManagerDialog(self.config, self.store)
            self._manager.config_saved.connect(self._on_config_saved)
            self._manager.packs_changed.connect(self._on_packs_changed)
        else:
            self._manager.set_config(self.config)
            self._manager.refresh()

        from PySide6.QtCore import Qt
        from PySide6.QtGui import QGuiApplication, QCursor

        if settings:
            self._manager.open_settings_tab()
        if self.panel.isVisible():
            self.panel.hide_panel()
        if self._manager.isMinimized():
            self._manager.setWindowState(self._manager.windowState() & ~Qt.WindowState.WindowMinimized)
        self._manager.show()
        frame = self._manager.frameGeometry()
        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        if screen and not any(s.availableGeometry().contains(frame.center()) for s in QGuiApplication.screens()):
            frame.moveCenter(screen.availableGeometry().center())
            self._manager.move(frame.topLeft())
        self._manager.raise_()
        self._manager.activateWindow()
        # Qt can report visible even when Windows has kept the native window hidden.
        from PySide6.QtCore import QTimer
        self._ensure_manager_visible()
        QTimer.singleShot(100, self._ensure_manager_visible)

    def _ensure_manager_visible(self):
        dialog = self._manager
        if not dialog or not dialog.isVisible() or dialog.isMinimized() or sys.platform != "win32":
            return
        import ctypes
        from src.win32 import window_helper
        user = ctypes.windll.user32
        hwnd = int(dialog.winId())
        handle = ctypes.c_void_p(hwnd)
        if not user.IsWindowVisible(handle) or user.IsIconic(handle):
            user.ShowWindow(handle, 9)  # SW_RESTORE
            if not user.IsWindowVisible(handle):
                user.ShowWindow(handle, 5)  # SW_SHOW
        from PySide6.QtWidgets import QApplication
        if window_helper.get_foreground_window() != hwnd and QApplication.activeModalWidget() is None:
            dialog.raise_()
            window_helper.restore_foreground(hwnd, delay_ms=0)

    def open_sync_dialog(self) -> None:
        """打开「同步到手机」弹窗（V3：局域网 StickerVault 同步）。"""
        from src.ui.sync_dialog import SyncDialog

        if self._sync_dialog is None:
            self._sync_dialog = SyncDialog(self.config, self.store)
        self._sync_dialog.show()
        self._sync_dialog.raise_()
        self._sync_dialog.activateWindow()

    def _on_config_saved(self, config) -> None:
        """设置保存后：同步面板、托盘，并重新注册热键。"""
        self.config = config
        self.panel.set_config(config)
        if self._tray is not None:
            self._tray.set_config(config)
        if self._capture_ctl is not None:
            self._capture_ctl.set_config(config)
        self._reregister_hotkey(config.hotkey)
        self._reregister_capture_hotkey(config.capture_hotkey)

    def _reregister_capture_hotkey(self, spec_text: str) -> None:
        """收图热键变更后重新绑定；留空/none 表示关闭（销毁监听）。"""
        from src.ui.hotkey_bridge import HotkeyBridge

        spec = (spec_text or "").strip()
        if not spec or spec.lower() == "none":
            if self._capture_hotkey is not None:
                try:
                    self._capture_hotkey.stop()
                except Exception:  # noqa: BLE001
                    pass
                self._capture_hotkey = None
            return
        if self._capture_hotkey is None:
            self._capture_hotkey = HotkeyBridge(spec)
            self._capture_hotkey.pressed.connect(self._on_capture_pressed)
            self._capture_hotkey.error.connect(
                lambda message: self._notify("收图快捷键注册失败", message))
        if not self._capture_hotkey.rebind(spec):
            self._notify("收图快捷键注册失败", f"{self._capture_hotkey.last_error}（收图热键已失效）")

    def _reregister_hotkey(self, spec_text: str) -> None:
        """热键变更后重新绑定（失败要告诉用户，旧热键已失效）。"""
        if self._hotkey is None:
            return
        if self._hotkey.rebind(spec_text):
            if self._tray is not None:
                self._tray.set_hotkey_text(spec_text)
        else:
            self._notify("快捷键注册失败", f"{self._hotkey.last_error}（面板热键已失效，请重新设置）")

    def _on_packs_changed(self) -> None:
        """贴纸包有增删改：刷新面板。"""
        self.panel.refresh()

    # ------------------------------------------------------------------ #
    # 通知
    # ------------------------------------------------------------------ #

    def _notify(self, title: str, message: str, *, ok: bool = True) -> None:
        """优先走托盘气泡，托盘不可用时打印到控制台。"""
        if self._tray is not None:
            try:
                self._tray.notify(title, message)
                return
            except Exception:  # noqa: BLE001
                pass
        print(f"[{title}] {message}", file=sys.stderr)

    # ------------------------------------------------------------------ #
    # 运行
    # ------------------------------------------------------------------ #

    def run(self) -> int:
        """启动事件循环；``--show-panel`` 参数用于调试时直接弹出面板。"""
        if "--settings" in sys.argv:
            from PySide6.QtCore import QTimer
            QTimer.singleShot(250, self.open_settings)
        elif "--show-panel" in sys.argv:
            from PySide6.QtCore import QTimer

            QTimer.singleShot(300, self.panel.show_at_cursor)
        return int(self.qt_app.exec())

    def shutdown(self) -> None:
        """退出前清理热键与后台资源，避免残留（热键残留会让下一实例注册失败）。"""
        if self._hotkey is not None:
            try:
                self._hotkey.stop()
            except Exception:  # noqa: BLE001
                pass
        if self._capture_hotkey is not None:
            try:
                self._capture_hotkey.stop()
            except Exception:  # noqa: BLE001
                pass
        if self._sync_dialog is not None:
            try:
                self._sync_dialog.stop_service()
            except Exception:  # noqa: BLE001
                pass
        if self._tray is not None:
            try:
                self._tray.shutdown()
            except Exception:  # noqa: BLE001
                pass
        # 账号同步模块内部有一个常驻 asyncio 事件循环线程，必须显式关闭
        try:
            from src.core import account_sync

            account_sync.shutdown()
        except Exception:  # noqa: BLE001
            pass


def _install_exception_hook() -> None:
    """兜底异常钩子：未捕获异常不静默消失，至少落到 stderr（打包后无控制台则写日志）。

    托盘/热键/导入都在事件循环与工作线程里跑，任何一处漏网的异常若只进
    ``sys.excepthook`` 的默认路径，``--windowed`` 打包后用户什么也看不到。
    """
    log_file = None
    try:
        from src import config as app_config

        app_config.ensure_data_dirs()
        log_file = app_config.data_dir() / "crash.log"
    except Exception:  # noqa: BLE001
        log_file = None

    def _hook(exc_type, exc_value, exc_tb) -> None:  # noqa: ANN001
        text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        print(text, file=sys.stderr)
        if log_file is not None:
            try:
                with open(log_file, "a", encoding="utf-8") as handle:
                    handle.write(f"=== {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n{text}\n")
            except Exception:  # noqa: BLE001
                pass
        # 托盘还在的话给用户一个可见提示
        try:
            from PySide6.QtWidgets import QApplication

            app = QApplication.instance()
            if app is not None:
                for widget in app.topLevelWidgets():
                    notify = getattr(widget, "notify", None)
                    if callable(notify):
                        notify("程序异常", f"{exc_type.__name__}: {exc_value}"[:200])
                        break
        except Exception:  # noqa: BLE001
            pass

    sys.excepthook = _hook


def run_selftest() -> int:
    """``--selftest``：无需界面地验证"打包后的运行环境"，结果写入 data/selftest_report.txt。

    为什么需要它：``--windowed`` 打包后没有控制台，用户在**纯净机器**上跑起来如果缺 DLL、
    缺 ffmpeg、rlottie 加载失败，界面上只会表现为"点导入没反应"或直接闪退，极难排查。
    这个自检把关键依赖逐项打勾并落盘，既能在交付前验证打包产物，也让用户能一键提供诊断信息。
    """
    import tempfile

    lines: list[str] = []
    failures = 0

    def record(name: str, ok: bool, detail: str = "") -> None:
        nonlocal failures
        mark = "PASS" if ok else "FAIL"
        if not ok:
            failures += 1
        lines.append(f"[{mark}] {name}" + (f"  — {detail}" if detail else ""))

    lines.append(f"TG2QQ 贴纸面板 环境自检   frozen={getattr(sys, 'frozen', False)}")
    lines.append(f"Python {sys.version.split()[0]}  executable={sys.executable}")

    # 1) 路径与可写性
    try:
        from src import config as app_config

        app_config.ensure_data_dirs()
        paths = app_config.describe_paths()
        lines.append("路径：" + " | ".join(f"{k}={v}" for k, v in paths.items()))
        probe = app_config.data_dir() / "_selftest_probe.txt"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        record("数据目录可写", True, str(app_config.data_dir()))
    except Exception as exc:  # noqa: BLE001
        record("数据目录可写", False, f"{type(exc).__name__}: {exc}")

    # 2) PySide6
    try:
        import PySide6
        from PySide6.QtCore import qVersion

        record("PySide6 / Qt", True, f"PySide6 {PySide6.__version__} / Qt {qVersion()}")
    except Exception as exc:  # noqa: BLE001
        record("PySide6 / Qt", False, f"{type(exc).__name__}: {exc}")

    # 3) Pillow / httpx
    for module_name in ("PIL", "httpx"):
        try:
            module = __import__(module_name)
            record(module_name, True, getattr(module, "__version__", ""))
        except Exception as exc:  # noqa: BLE001
            record(module_name, False, f"{type(exc).__name__}: {exc}")

    # 4) ffmpeg（含 libvpx-vp9 编解码器）
    try:
        from src.core import converter

        info = converter.check_ffmpeg(refresh=True)
        record("ffmpeg 存在", info.path.is_file(), str(info.path))
        record("ffmpeg 能力（libvpx-vp9 + palette）", info.ok, info.summary())
    except Exception as exc:  # noqa: BLE001
        record("ffmpeg 能力", False, getattr(exc, "message", str(exc)))

    # 5) rlottie（.tgs 解码用，最易漏 DLL）
    try:
        from rlottie_python import LottieAnimation  # noqa: F401

        record("rlottie-python 导入", True)
        # 真正跑一次渲染：只导入不够，DLL 缺失往往在调用时才炸
        import gzip
        import json

        lottie = {
            "v": "5.5.0", "fr": 30, "ip": 0, "op": 30, "w": 128, "h": 128, "nm": "p",
            "ddd": 0, "assets": [], "layers": [{
                "ddd": 0, "ind": 1, "ty": 4, "nm": "s", "sr": 1,
                "ks": {"o": {"a": 0, "k": 100}, "r": {"a": 0, "k": 0},
                       "p": {"a": 0, "k": [64, 64, 0]}, "a": {"a": 0, "k": [0, 0, 0]},
                       "s": {"a": 0, "k": [100, 100, 100]}},
                "ao": 0,
                "shapes": [{"ty": "gr", "it": [
                    {"ty": "el", "p": {"a": 0, "k": [0, 0]}, "s": {"a": 0, "k": [80, 80]}},
                    {"ty": "fl", "c": {"a": 0, "k": [1, 0, 0, 1]}, "o": {"a": 0, "k": 100}},
                    {"ty": "tr", "p": {"a": 0, "k": [0, 0]}, "a": {"a": 0, "k": [0, 0]},
                     "s": {"a": 0, "k": [100, 100]}, "r": {"a": 0, "k": 0}, "o": {"a": 0, "k": 100}},
                ]}],
                "ip": 0, "op": 30, "st": 0, "bm": 0,
            }],
        }
        with tempfile.TemporaryDirectory() as tmp:
            tgs_path = Path(tmp) / "probe.tgs"
            tgs_path.write_bytes(gzip.compress(json.dumps(lottie).encode("utf-8")))
            animation = LottieAnimation.from_tgs(str(tgs_path))
            try:
                size = animation.lottie_animation_get_size()
                image = animation.render_pillow_frame(frame_num=0)
                image.close()
            finally:
                animation.lottie_animation_destroy()
        record("rlottie 实际渲染 .tgs", True, f"尺寸 {size}")
    except Exception as exc:  # noqa: BLE001
        record("rlottie 实际渲染 .tgs", False, f"{type(exc).__name__}: {exc}")

    # 6) 剪贴板 CF_HDROP 往返（发送链路的根）
    try:
        from src.win32 import clipboard

        with tempfile.TemporaryDirectory() as tmp:
            probe_file = Path(tmp) / "probe.gif"
            probe_file.write_bytes(b"GIF89a")
            clipboard.write_files([probe_file])
            round_trip = clipboard.read_files()
        ok = bool(round_trip) and Path(round_trip[0]).name == "probe.gif"
        record("剪贴板 CF_HDROP 往返", ok, round_trip[0] if round_trip else "读取为空")
    except Exception as exc:  # noqa: BLE001
        record("剪贴板 CF_HDROP 往返", False, f"{type(exc).__name__}: {exc}")

    # 6.5) V2 模块导入（验证打包时新模块被收集；缺了会导致「导入」页/收图热键崩溃）
    try:
        from src.core import onebot_importer, qq_importer, sync_server, vault
        from src.ui import (  # noqa: F401
            capture_controller, category_tab, import_preview_dialog, qq_import_tab, sync_dialog,
        )

        ok = (
            callable(qq_importer.detect_qq_accounts)
            and hasattr(qq_importer, "build_sources_from_paths")
            and callable(qq_importer.list_emoji_subdirs)
            and callable(qq_importer.scan_candidates)
            and hasattr(qq_importer, "keeps_hash_name")
            and callable(onebot_importer.OneBotClient)
            and callable(vault.VaultExporter)
            and callable(sync_server.SyncServer)
        )
        record("V2 模块（导入/收图/分类/预览/OneBot/同步）", ok)
    except Exception as exc:  # noqa: BLE001
        record("V2 模块（导入/收图/分类/预览/OneBot/同步）", False, f"{type(exc).__name__}: {exc}")

    # 同步二维码依赖 qrcode（惰性导入，必须确认已打包，否则「同步到手机」无法出码）
    try:
        import qrcode  # noqa: F401

        record("同步二维码库 qrcode", True, getattr(qrcode, "__version__", ""))
    except Exception as exc:  # noqa: BLE001
        record("同步二维码库 qrcode", False, f"{type(exc).__name__}: {exc}")

    # 7) 账号同步链路：Telethon + 代理支持（国内网络必须能走代理，否则登录必失败）
    try:
        import telethon

        record("Telethon（账号同步）", True, telethon.__version__)
        try:
            import python_socks

            record("python-socks（Telethon 代理支持）", True, python_socks.__version__)
        except Exception as exc:  # noqa: BLE001
            record("python-socks（Telethon 代理支持）", False,
                   f"{type(exc).__name__}: {exc} —— 账号登录将无法走代理")
        try:
            from src.core.account_sync import _telethon_proxy

            proxy = _telethon_proxy()
            record("账号登录代理", True, f"{proxy}" if proxy else "无（直连 Telegram DC）")
            if proxy is None:
                lines.append(
                    "[INFO] 未配置代理。若登录报“无法连接 Telegram 服务器”，"
                    "请在「基础设置」配置代理（登录与下载共用同一份代理设置）"
                )
        except Exception as exc:  # noqa: BLE001
            record("账号登录代理", False, getattr(exc, "message", str(exc)))
        try:
            from src.core import account_sync as _acc

            # 未配置 api_id/api_hash 属于"用户还没填"，不是环境故障 → 只做提示不计失败
            if _acc.load_credentials() is not None:
                lines.append("[INFO] api_id / api_hash：已保存（账号同步可用）")
            else:
                lines.append("[INFO] api_id / api_hash：未保存 —— 账号同步需要（my.telegram.org 申请）")
        except Exception as exc:  # noqa: BLE001
            lines.append(f"[INFO] 凭据读取失败：{exc}")
    except Exception:  # noqa: BLE001
        lines.append("[INFO] Telethon 未安装 — 账号同步功能不可用（其余功能正常）")

    # 8) 可选：Bot Token 与本地库
    try:
        from src import config as app_config
        from src.storage.library import PackStore

        config = app_config.load_config()
        lines.append(f"[INFO] Bot Token：{'已配置 ' + config.masked_token() if config.has_token else '未配置'}")
        stats = PackStore().stats()
        lines.append(f"[INFO] 本地库：{stats['packs']} 个套图 / {stats['stickers']} 张贴纸 / {stats['bytes']} 字节")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"[INFO] 本地库读取失败：{exc}")

    lines.append("")
    lines.append(f"结论：{'全部通过' if failures == 0 else f'{failures} 项失败'}")

    report = "\n".join(lines)
    try:
        from src import config as app_config

        target = app_config.data_dir() / "selftest_report.txt"
        target.write_text(report, encoding="utf-8")
        lines.append(f"报告已写入：{target}")
    except Exception:  # noqa: BLE001
        pass

    # windowed 打包后 sys.stdout 可能是 None，打印要容错
    try:
        print("\n".join(lines), flush=True)
    except Exception:  # noqa: BLE001
        pass
    return 0 if failures == 0 else 1


def main(argv: Optional[list[str]] = None) -> int:
    """程序入口：单实例锁 → 高 DPI → 装配 → 事件循环。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except Exception:
            pass

    if len(sys.argv) == 4 and sys.argv[1] == "--finish-update" and getattr(sys, "frozen", False):
        from src.updater import finish
        return finish()

    from src.win32.single_instance import SingleInstance

    # ⓪ 环境自检模式：不建界面、不抢单实例锁，结果写文件后退出
    if "--selftest" in sys.argv:
        return run_selftest()

    # ① 单实例锁：必须在建 QApplication 之前，第二个实例要快速退出
    guard = SingleInstance()
    try:
        acquired = guard.acquire()
    except Exception:  # noqa: BLE001 - 锁机制异常不该阻止程序启动
        acquired = True
    if not acquired:
        # 已有实例在跑：把它唤起（弹出面板），然后自己安静退出
        guard.signal_existing()
        time.sleep(0.15)  # 给已有实例一点时间响应事件，避免提示还没显示就退出
        print("TG2QQ 贴纸面板已在运行，已唤出面板。", file=sys.stderr)
        return 0

    _install_exception_hook()
    _configure_high_dpi()
    application = Application()
    # 第二个进程被启动时 → 弹出面板
    guard.start_listener(application.activate_from_second_instance)
    try:
        return application.run()
    finally:
        application.shutdown()
        guard.release()


if __name__ == "__main__":
    raise SystemExit(main())
